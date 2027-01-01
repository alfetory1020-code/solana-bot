import html
import json
import os
import random
import time
from pathlib import Path

import requests

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
IS_MANUAL = os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"

# ذاكرة التنبيهات المرسلة (حتى لا تتكرر العملة)
STATE_PATH = Path(__file__).resolve().parent / "solana_state.json"
KEEP_DAYS = 120
# قياس النتيجة: (الاسم، بعد كم ساعة، آخر مهلة مقبولة للقياس)
HORIZONS = (("1h", 1, 2), ("6h", 6, 9), ("24h", 24, 30))
MAX_ALERTS_PER_RUN = 10

# محاكاة الخروج من شموع 5 دقائق (GeckoTerminal) بعد مرور 24 ساعة على التنبيه
COST_PCT = 4.0             # تقدير الرسوم + الانزلاق للشراء والبيع معاً
MAX_SIMS_PER_RUN = 5       # حتى لا نتجاوز حد الطلبات المجاني
MAX_SIM_TRIES = 5
SIM_VERSION = 2            # رفعه يعيد حساب المحاكاة للسجلات القديمة
CHECKPOINTS = (("15m", 15), ("30m", 30), ("2h", 120))

# تتبع صامت للعملات المرفوضة (بلا تنبيهات) لمعرفة هل الفلاتر مفيدة
SHADOW_KEEP_DAYS = 45
SHADOW_PER_RUN = 2            # لكل مجموعة في كل تشغيل
SHADOW_PER_DAY = 10           # لكل مجموعة خلال 24 ساعة
SHADOW_MIN_LIQUIDITY = 10_000 # نتجاهل العملات التي لا يمكن تداولها أصلاً
SHADOW_GROUPS = (("market", "رفضتها فلاتر السوق"), ("rug", "رفضها فحص الأمان"))
# (المفتاح، الاسم، هدف الربح %، وقف الخسارة %، أقصى مدة بالساعات)
STRATEGIES = (
    ("t30_s20", "هدف +30 / وقف -20", 30, 20, 24),
    ("t50_s25", "هدف +50 / وقف -25", 50, 25, 24),
    ("t100_s30", "هدف +100 / وقف -30", 100, 30, 24),
    ("hold6h", "بيع بعد 6 ساعات بلا وقف", None, None, 6),
)

# =========================================================
# 1) فلاتر السوق والسيولة (DexScreener) — للتتبع الورقي المبكر
# =========================================================
MIN_LIQUIDITY_USD = 25_000        # حد أدنى للسيولة ($)
MIN_VOLUME_H24_USD = 50_000       # حد أدنى للحجم اليومي ($)
MIN_MARKET_CAP_USD = 80_000       # حد أدنى للقيمة السوقية ($)
MAX_MARKET_CAP_USD = 2_000_000    # حد أقصى للقيمة السوقية ($)
MIN_PAIR_AGE_HOURS = 2            # لا يقل عن ساعتين (يتجنب ثواني الإطلاق)
MAX_PAIR_AGE_HOURS = 72           # لا يزيد عن 3 أيام (يستبعد العملات القديمة)
MIN_TXNS_H1 = 25                  # نشاط فعلي في آخر ساعة
MIN_BUY_RATIO_H1 = 1.05           # الشراء أعلى من البيع قليلاً
MAX_PRICE_CHANGE_H1_PCT = 100.0   # تجنّب القفزات الجنونية المتأخرة
MIN_LIQ_TO_MC_RATIO = 0.08        # السيولة ≥ 8% من القيمة السوقية
MIN_AVG_TRADE_USD = 15            # متوسط الصفقة (يستبعد النشاط الوهمي الصغير)

# =========================================================
# 2) فلاتر أمان العقد الصارمة (RugCheck)
# =========================================================
MAX_RUGCHECK_SCORE = 25           # صارم جداً (من 0 إلى 100؛ الأقل أفضل)
MIN_LP_LOCKED_PCT = 90.0          # نسبة قفل/حرق السيولة لا تقل عن 90%
BLOCK_ON_DANGER = True            # رفض أي تحذير خطير (danger)
BLOCKED_KEYWORDS = (
    "mint authority",
    "freeze authority",
    "lp unlocked",
    "low amount of lp",
    "single holder",
    "high ownership",
    "mutable metadata",
)

SOURCES = [
    "https://api.dexscreener.com/token-profiles/latest/v1",
    "https://api.dexscreener.com/token-boosts/latest/v1",
    "https://api.dexscreener.com/token-boosts/top/v1",
]

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "SolanaScanner/3.5"})


def send_telegram(text: str) -> bool:
    """True إذا وصلت الرسالة. الفشل لا يوقف البوت."""
    if not TOKEN or not CHAT_ID:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        return False
    try:
        resp = SESSION.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json={
                "chat_id": CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if resp.status_code != 200:
            print("Telegram HTTP error:", resp.status_code)
            return False
        return True
    except requests.RequestException as e:
        # لا نطبع الخطأ كاملاً لأنه قد يحتوي على التوكن
        print("Telegram error:", type(e).__name__)
        return False


def load_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        print("State file is damaged, starting fresh")
        return {}


def save_state(state: dict) -> None:
    limit = time.time() - KEEP_DAYS * 86400
    shadow_limit = time.time() - SHADOW_KEEP_DAYS * 86400
    shadow = {k: v for k, v in state.get("_shadow", {}).items() if v["time"] >= shadow_limit}
    state = {k: v for k, v in state.items() if k == "_meta" or v.get("time", 0) >= limit}
    state["_shadow"] = shadow
    STATE_PATH.write_text(json.dumps(state, indent=1), encoding="utf-8")


def to_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def esc(v) -> str:
    return html.escape(str(v)[:200], quote=True)


def check_rugcheck_strict(mint: str):
    """فحص صارم للعقد وقفل السيولة عبر RugCheck API (للقراءة فقط)."""
    url = f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"
    try:
        r = SESSION.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            return False, "no_data"
    except Exception as e:
        print("RugCheck error:", mint, e)
        return False, "api_error"

    risks = data.get("risks") or []
    score_norm = data.get("score_normalised")
    score_raw = data.get("score")
    score = to_float(score_norm if score_norm is not None else score_raw, 999.0)

    if score_norm is not None and score > MAX_RUGCHECK_SCORE:
        return False, "high_score"

    warnings = []
    for item in risks:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        level = str(item.get("level") or "").strip().lower()
        name_l = name.lower()

        if BLOCK_ON_DANGER and level == "danger":
            return False, "danger_flag"
        if level in ("danger", "warn") and any(k in name_l for k in BLOCKED_KEYWORDS):
            return False, "contract_or_lp_flag"
        if name and level == "warn":
            warnings.append(name)

    lp_locked = data.get("lpLockedPct")
    if lp_locked is None:
        return False, "lp_unknown"
    lp_val = to_float(lp_locked, 0.0)
    if lp_val < MIN_LP_LOCKED_PCT:
        return False, "lp_not_locked"

    return True, {
        "score": score,
        "lp_locked": lp_val,
        "warnings": warnings[:3],
        "is_norm": score_norm is not None,
    }


def fetch_prices(addrs: list):
    """سعر كل عملة من أعلى أزواجها سيولة. العملات التي فشل جلبها لا تظهر."""
    prices = {}
    for i in range(0, len(addrs), 30):
        chunk = addrs[i : i + 30]
        try:
            r = SESSION.get(
                f"https://api.dexscreener.com/tokens/v1/solana/{','.join(chunk)}",
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            if not isinstance(data, list):
                continue
        except Exception as e:
            print("Price error:", e)
            continue
        best = {}
        for p in data:
            addr = str((p.get("baseToken") or {}).get("address") or "")
            liq = to_float((p.get("liquidity") or {}).get("usd"))
            price = to_float(p.get("priceUsd"))
            if addr in chunk and price > 0 and liq >= best.get(addr, (-1, 0))[0]:
                best[addr] = (liq, price)
        for addr in chunk:
            # None = لم يعد لها زوج تداول
            prices[addr] = best[addr][1] if addr in best else None
        time.sleep(0.4)
    return prices


def track_results(state: dict) -> None:
    now = time.time()
    due = []
    for addr, rec in state.items():
        if addr == "_meta" or "results" not in rec:
            continue
        age = (now - rec["time"]) / 3600
        if any(h <= age <= last and name not in rec["results"] for name, h, last in HORIZONS):
            due.append(addr)
    if not due:
        return
    prices = fetch_prices(due)
    for addr in due:
        if addr not in prices:
            continue
        rec = state[addr]
        age = (now - rec["time"]) / 3600
        entry = to_float(rec.get("price"))
        for name, h, last in HORIZONS:
            if h <= age <= last and name not in rec["results"] and entry > 0:
                price = prices[addr]
                # اختفاء الزوج يُحسب خسارة كاملة
                change = -100.0 if price is None else (price / entry - 1) * 100
                rec["results"][name] = round(change, 1)


def add_shadow(state: dict, group: str, items: list) -> int:
    """يسجل عينة عشوائية من العملات المرفوضة بسعرها الحالي."""
    now = time.time()
    shadow = state.setdefault("_shadow", {})
    today = sum(1 for v in shadow.values() if v["group"] == group and now - v["time"] < 86400)
    items = [i for i in items if i["addr"] not in shadow and i["addr"] not in state
             and to_float(i["price"]) > 0 and i["liq"] >= SHADOW_MIN_LIQUIDITY]
    count = max(0, min(SHADOW_PER_RUN, SHADOW_PER_DAY - today, len(items)))
    for i in random.sample(items, count):
        shadow[i["addr"]] = {"group": group, "price": i["price"], "time": int(now), "results": {}}
    return count


def shadow_lines(state: dict) -> list:
    """مقارنة المرسلة بالمرفوضة خلال نفس الفترة."""
    shadow = list(state.get("_shadow", {}).values())
    if not shadow:
        return []
    since = min(r["time"] for r in shadow)
    sent = [v for k, v in state.items()
            if not k.startswith("_") and v.get("time", 0) >= since]
    groups = [("المرسلة لك", sent)]
    groups += [(label, [r for r in shadow if r["group"] == key]) for key, label in SHADOW_GROUPS]
    lines = ["<b>اختبار الفلاتر (نفس الفترة):</b>"]
    for name, _, _ in HORIZONS:
        lines.append(f"<b>بعد {name}:</b>")
        lines.extend(f"• {label}: {summarize(group, name)}" for label, group in groups)
    return lines


def find_pool(addr: str):
    """أعلى زوج سيولة للعملة (للسجلات القديمة التي لم تحفظ الزوج)."""
    try:
        r = SESSION.get(f"https://api.dexscreener.com/tokens/v1/solana/{addr}", timeout=15)
        r.raise_for_status()
        pairs = [p for p in r.json() if (p.get("baseToken") or {}).get("address") == addr]
        best = max(pairs, key=lambda p: to_float((p.get("liquidity") or {}).get("usd")))
        return best.get("pairAddress")
    except Exception as e:
        print("Pool error:", type(e).__name__)
        return None


def fetch_candles(pool: str, mint: str, start: int):
    """شموع 5 دقائق خلال 24 ساعة بعد التنبيه، من الأقدم إلى الأحدث. None عند الفشل."""
    end = start + 86400
    try:
        r = SESSION.get(
            f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute",
            params={"aggregate": 5, "limit": 300, "before_timestamp": end,
                    "currency": "usd", "token": mint},
            timeout=20,
        )
        r.raise_for_status()
        rows = r.json()["data"]["attributes"]["ohlcv_list"]
    except Exception as e:
        print("Candles error:", type(e).__name__)
        return None
    # نتجاهل الشمعة التي بدأت قبل التنبيه
    return sorted(c for c in rows if start <= c[0] < end)


def simulate(candles: list, entry: float, start: int) -> dict:
    out = {
        "max_pct": round((max(c[2] for c in candles) / entry - 1) * 100, 1),
        "min_pct": round((min(c[3] for c in candles) / entry - 1) * 100, 1),
    }
    peak = max(candles, key=lambda c: c[2])
    out["peak_min"] = int((peak[0] - start) / 60)
    # السعر بعد 15 و30 دقيقة وساعتين (إغلاق آخر شمعة انتهت قبل الوقت المطلوب)
    for name, mins in CHECKPOINTS:
        closed = [c for c in candles if c[0] + 300 <= start + mins * 60]
        if closed:
            out[name] = round((closed[-1][4] / entry - 1) * 100, 1)
    # أقصى صعود وهبوط خلال أول 6 ساعات
    first6 = [c for c in candles if c[0] < start + 6 * 3600]
    if first6:
        out["max6"] = round((max(c[2] for c in first6) / entry - 1) * 100, 1)
        out["min6"] = round((min(c[3] for c in first6) / entry - 1) * 100, 1)
    out["v"] = SIM_VERSION
    for key, _, target, stop, hours in STRATEGIES:
        window = [c for c in candles if c[0] < start + hours * 3600]
        if not window:
            continue
        result = None
        for _, o, high, low, _close, _v in window:
            # إذا لمست الشمعة الوقف والهدف معاً نفترض الأسوأ (الوقف أولاً)
            if stop is not None and low <= entry * (1 - stop / 100):
                # إذا فتحت الشمعة تحت الوقف فالبيع بسعر الفتح
                result = min(-stop, (o / entry - 1) * 100)
                break
            if target is not None and high >= entry * (1 + target / 100):
                result = target
                break
        if result is None:
            result = (window[-1][4] / entry - 1) * 100
        out[key] = round(result - COST_PCT, 1)
    return out


def run_simulations(state: dict) -> None:
    now = time.time()
    done = 0
    for addr, rec in state.items():
        if done >= MAX_SIMS_PER_RUN:
            break
        if (addr == "_meta" or rec.get("sim", {}).get("v") == SIM_VERSION
                or rec.get("sim_tries", 0) >= MAX_SIM_TRIES):
            continue
        entry = to_float(rec.get("price"))
        if entry <= 0 or now - rec["time"] < 86400 + 600:
            continue
        done += 1
        pool = rec.get("pool") or find_pool(addr)
        candles = fetch_candles(pool, addr, rec["time"]) if pool else None
        if candles:
            rec["pool"] = pool
            rec["sim"] = simulate(candles, entry, rec["time"])
        else:
            rec["sim_tries"] = rec.get("sim_tries", 0) + 1
        time.sleep(2.5)


def strategy_lines(records: list) -> list:
    lines = []
    for key, label, *_ in STRATEGIES:
        values = sorted((r["sim"][key] for r in records if key in r.get("sim", {})), reverse=True)
        if not values:
            continue
        n = len(values)
        win = sum(1 for v in values if v > 0) * 100 / n
        text = f"• {label}: {n} | رابحة {win:.0f}% | متوسط الصافي {sum(values) / n:+.1f}%"
        if n > 5:
            text += f" | بدون أفضل 2: {sum(values[2:]) / (n - 2):+.1f}%"
        lines.append(text)
    return lines


def median_of(values: list) -> float:
    values = sorted(values)
    n = len(values)
    return (values[(n - 1) // 2] + values[n // 2]) / 2


def detail_lines(records: list) -> list:
    """متى تكون القمة، وبماذا تختلف العملات الرابحة عن الخاسرة."""
    done = [r for r in records if r.get("sim", {}).get("v") == SIM_VERSION]
    if not done:
        return []
    sims = [r["sim"] for r in done]
    lines = ["<b>حركة السعر بعد التنبيه (الوسيط):</b>"]
    for key, label in (("15m", "بعد 15 دقيقة"), ("30m", "بعد 30 دقيقة"), ("2h", "بعد ساعتين"),
                       ("max6", "أقصى صعود خلال 6 ساعات"), ("min6", "أقصى هبوط خلال 6 ساعات")):
        values = [x[key] for x in sims if key in x]
        if values:
            lines.append(f"• {label}: {median_of(values):+.1f}% ({len(values)} عملة)")
    lines.append(f"• وقت القمة خلال 24 ساعة: {median_of([x['peak_min'] for x in sims]):.0f} دقيقة")

    lines.append("")
    lines.append("<b>رابحة مقابل خاسرة (بيع بعد 6 ساعات):</b>")
    held = [r for r in done if "hold6h" in r["sim"]]
    for label, group in (("رابحة", [r for r in held if r["sim"]["hold6h"] > 0]),
                         ("خاسرة", [r for r in held if r["sim"]["hold6h"] <= 0])):
        parts = []
        for key, name, fmt in (("liq", "السيولة $", ",.0f"), ("age_h", "العمر (ساعة) ", ".1f"),
                               ("vol1", "حجم الساعة $", ",.0f")):
            values = [r[key] for r in group if key in r]
            if values:
                parts.append(f"{name}{median_of(values):{fmt}}")
        if parts:
            lines.append(f"• {label} ({len(group)}): " + " | ".join(parts))
    return lines


def summarize(records: list, name: str) -> str:
    values = sorted(r["results"][name] for r in records if name in r["results"])
    if not values:
        return "لا بيانات بعد"
    n = len(values)
    median = (values[(n - 1) // 2] + values[n // 2]) / 2
    up = sum(1 for v in values if v > 0)
    return f"{n} عملة | صعدت {up * 100 / n:.0f}% | الوسيط {median:+.1f}%"


def daily_report(state: dict) -> None:
    today = time.strftime("%Y-%m-%d", time.gmtime())
    meta = state.get("_meta") or {}
    records = [v for k, v in state.items() if not k.startswith("_") and v.get("results")]
    if (meta.get("report") == today and not IS_MANUAL) or not records:
        return
    lines = [f"📊 <b>تقرير نتائج سولانا (آخر {KEEP_DAYS} يوم)</b>", ""]
    for name, _, _ in HORIZONS:
        lines.append(f"<b>بعد {name}:</b> {summarize(records, name)}")
    lines.append("")
    lines.append("<b>حسب المصدر (بعد 6h):</b>")
    for key, label in (("boost", "Boost مدفوع"), ("profile", "ملف تعريفي")):
        group = [r for r in records if r.get("source") == key]
        lines.append(f"• {label}: {summarize(group, '6h')}")
    sim_lines = strategy_lines(records)
    if sim_lines:
        lines.append("")
        lines.append(f"<b>محاكاة الخروج (بعد خصم {COST_PCT:.0f}% تكاليف):</b>")
        lines.extend(sim_lines)
    details = detail_lines(records)
    if details:
        lines.append("")
        lines.extend(details)
    filters = shadow_lines(state)
    if filters:
        lines.append("")
        lines.extend(filters)
    lines.append("\n⚠️ <i>قبل 100 عملة تقريباً لا تعتمد على الأرقام.</i>")
    if send_telegram("\n".join(lines)):
        state["_meta"] = {"report": today}


def main():
    state = load_state()
    track_results(state)
    track_results(state.get("_shadow", {}))
    save_state(state)
    run_simulations(state)
    save_state(state)
    addresses = set()
    boosted = set()
    for url in SOURCES:
        try:
            r = SESSION.get(url, timeout=15)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item.get("chainId") == "solana":
                        addr = (item.get("tokenAddress") or "").strip()
                        if addr:
                            addresses.add(addr)
                            if "token-boosts" in url:
                                boosted.add(addr)
        except Exception as e:
            print("Source error:", url, e)

    addrs = sorted(addresses)
    pairs = []
    for i in range(0, len(addrs), 30):
        chunk = addrs[i : i + 30]
        try:
            r = SESSION.get(
                f"https://api.dexscreener.com/tokens/v1/solana/{','.join(chunk)}",
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list):
                pairs.extend(p for p in data if isinstance(p, dict))
        except Exception as e:
            print("Tokens error:", e)
        time.sleep(0.4)

    candidates = []
    seen = set()
    for p in pairs:
        if p.get("chainId") != "solana":
            continue
        base = p.get("baseToken") or {}
        addr = str(base.get("address") or "").strip()
        if not addr or addr in seen:
            continue

        liq = to_float((p.get("liquidity") or {}).get("usd"))
        mc = to_float(p.get("marketCap") or p.get("fdv"))
        vol24 = to_float((p.get("volume") or {}).get("h24"))
        vol1 = to_float((p.get("volume") or {}).get("h1"))
        chg1 = to_float((p.get("priceChange") or {}).get("h1"))
        chg24 = to_float((p.get("priceChange") or {}).get("h24"))
        tx1 = (p.get("txns") or {}).get("h1") or {}
        buys = int(to_float(tx1.get("buys")))
        sells = int(to_float(tx1.get("sells")))
        ratio = (buys / sells) if sells > 0 else float(buys)
        created = p.get("pairCreatedAt")
        if not created:
            continue
        age_h = (time.time() * 1000 - float(created)) / (1000 * 3600)

        if (
            liq < MIN_LIQUIDITY_USD
            or vol24 < MIN_VOLUME_H24_USD
            or mc < MIN_MARKET_CAP_USD
            or mc > MAX_MARKET_CAP_USD
            or age_h < MIN_PAIR_AGE_HOURS
            or age_h > MAX_PAIR_AGE_HOURS
            or (buys + sells) < MIN_TXNS_H1
            or ratio < MIN_BUY_RATIO_H1
            or chg1 > MAX_PRICE_CHANGE_H1_PCT
            or chg1 < 0
            or (vol1 / (buys + sells)) < MIN_AVG_TRADE_USD
            or (mc > 0 and liq / mc < MIN_LIQ_TO_MC_RATIO)
        ):
            continue

        seen.add(addr)
        candidates.append({
            "name": str(base.get("name") or "Unknown"),
            "symbol": str(base.get("symbol") or "???"),
            "addr": addr,
            "dex": str(p.get("dexId") or "unknown"),
            "pool": str(p.get("pairAddress") or ""),
            "price": str(p.get("priceUsd") or "0"),
            "liq": liq,
            "mc": mc,
            "vol24": vol24,
            "vol1": vol1,
            "chg1": chg1,
            "chg24": chg24,
            "buys": buys,
            "sells": sells,
            "ratio": ratio,
            "age_h": age_h,
            "url": str(p.get("url") or f"https://dexscreener.com/solana/{addr}"),
        })

    # نتجاوز ما أُرسل سابقاً قبل فحص RugCheck
    fresh = [c for c in candidates if c["addr"] not in state]

    # العملات التي لم تجتز فلاتر السوق (أعلى زوج سيولة لكل عملة)
    rejected = {}
    for p in pairs:
        addr = str((p.get("baseToken") or {}).get("address") or "").strip()
        if p.get("chainId") != "solana" or addr not in addresses or addr in seen:
            continue
        liq = to_float((p.get("liquidity") or {}).get("usd"))
        if liq >= rejected.get(addr, {}).get("liq", 0):
            rejected[addr] = {"addr": addr, "liq": liq, "price": str(p.get("priceUsd") or "0")}
    shadowed = add_shadow(state, "market", list(rejected.values()))

    passed = []
    rug_failed = []
    rejected_rug = 0
    for info in fresh:
        ok, res = check_rugcheck_strict(info["addr"])
        time.sleep(0.5)
        if not ok:
            rejected_rug += 1
            # خطأ الاتصال ليس رفضاً حقيقياً
            if res not in ("api_error", "no_data"):
                rug_failed.append(info)
            continue
        info["rug"] = res
        passed.append(info)

    shadowed += add_shadow(state, "rug", rug_failed)
    save_state(state)

    sent = 0
    for info in passed[:MAX_ALERTS_PER_RUN]:
        liq_pct = (info["liq"] / info["mc"] * 100) if info["mc"] > 0 else 0
        rug = info["rug"]
        score_label = f"{rug['score']:.0f}/100" if rug["is_norm"] else f"{rug['score']:.0f}"
        warn_text = "، ".join(rug["warnings"]) if rug["warnings"] else "لا توجد تحذيرات"
        rug_url = f"https://rugcheck.xyz/tokens/{info['addr']}"

        msg = (
            f"🛡️ <b>مرشّح مراقبة صارم (ورقي) — Solana</b>\n"
            f"العملة: <b>{esc(info['name'])} (${esc(info['symbol'])})</b> | <code>{esc(info['dex'])}</code>\n"
            f"💵 السعر: <code>${esc(info['price'])}</code>\n"
            f"💧 السيولة: <b>${info['liq']:,.0f}</b> ({liq_pct:.1f}% من السوقية)\n"
            f"📊 القيمة السوقية: <b>${info['mc']:,.0f}</b>\n"
            f"🔄 الحجم (24س): <b>${info['vol24']:,.0f}</b> | (1س): <b>${info['vol1']:,.0f}</b>\n"
            f"📈 التغير: ساعة <b>{info['chg1']:+.1f}%</b> | يوم <b>{info['chg24']:+.1f}%</b>\n"
            f"🛒 صفقات آخر ساعة: شراء <b>{info['buys']}</b> / بيع <b>{info['sells']}</b> ({info['ratio']:.2f}x)\n"
            f"⏱️ عمر الزوج: <b>{info['age_h']:.1f} ساعة</b>\n\n"
            f"🔐 <b>فحص الأمان الصارم (RugCheck):</b>\n"
            f"• درجة المخاطرة: <b>{score_label}</b>\n"
            f"• السيولة المقفلة: <b>{rug['lp_locked']:.1f}%</b> ✅\n"
            f"• ملاحظات: {esc(warn_text)}\n\n"
            f"📋 العقد:\n<code>{esc(info['addr'])}</code>\n"
            f"🔗 <a href=\"{esc(info['url'])}\">DexScreener</a> | <a href=\"{esc(rug_url)}\">تقرير RugCheck</a>\n"
            f"⚠️ <i>للتتبع الورقي فقط — وليست توصية شراء.</i>"
        )
        if send_telegram(msg):
            sent += 1
            state[info["addr"]] = {
                "symbol": info["symbol"],
                "price": info["price"],
                "time": int(time.time()),
                "source": "boost" if info["addr"] in boosted else "profile",
                "liq": round(info["liq"]),
                "mc": round(info["mc"]),
                "age_h": round(info["age_h"], 1),
                "results": {},
                # بيانات لحظة التنبيه، لمقارنة الرابحة بالخاسرة لاحقاً
                "pool": info["pool"],
                "dex": info["dex"],
                "vol1": round(info["vol1"]),
                "vol24": round(info["vol24"]),
                "buys": info["buys"],
                "sells": info["sells"],
                "chg1": info["chg1"],
                "chg24": info["chg24"],
                "rug_score": rug["score"],
                "lp_locked": round(rug["lp_locked"], 1),
            }
            save_state(state)
        time.sleep(1)

    daily_report(state)
    save_state(state)

    if IS_MANUAL:
        send_telegram(
            f"✅ <b>النسخة v3.5 تعمل بنجاح!</b>\n"
            f"• عملات Solana المفحوصة: <b>{len(addrs)}</b>\n"
            f"• اجتازت شروط DexScreener المبكرة: <b>{len(candidates)}</b>\n"
            f"• أُرسلت سابقاً وتم تجاوزها: <b>{len(candidates) - len(fresh)}</b>\n"
            f"• رُفضت بصرامة (عقد/قفل سيولة/مخاطرة): <b>{rejected_rug}</b>\n"
            f"• تنبيهات أُرسلت: <b>{sent}</b>\n"
            f"• أضيفت للتتبع الصامت: <b>{shadowed}</b>"
        )


if __name__ == "__main__":
    main()
