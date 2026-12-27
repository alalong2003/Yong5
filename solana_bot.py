"""
بوت توصيات سولانا (عملات Phantom / الميم / الجديدة)  ->  Telegram        (تنبيهات فقط، لا ينفذ أي صفقة)

الطبقات:
  1) اكتشاف: DexScreener + GeckoTerminal (+ قائمة مراقبة)        2) تحليل فني 5m: 12 استراتيجية يختارها «موجّه حالة العملة»
  3) طبقة السلسلة والحماية (sol_onchain.py): صلاحيات، حاملون، RugCheck، مسار بيع Jupiter، صفقات الحوض (Helius)
  4) محرك قرار: بوابات إلزامية + تعارض الإشارات + درجة /100 من 4 محاور + R:R بعد التكاليف الحقيقية
  5) تتبع النتائج (TP1/TP2/TP3/SL) + تحليل أسباب الفشل + تقرير يومي

Run:  python solana_bot.py [--once] | --report
المفاتيح: SOL_TELEGRAM_TOKEN, SOL_TELEGRAM_CHAT_ID (إلزامي) — HELIUS_API_KEY, JUP_API_KEY, X_BEARER_TOKEN, SOL_RPC (اختياري)
"""
import os, sys, time, json, math, traceback, threading, collections
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import numpy as np
import pandas as pd
from sol_common import S, LIM, request, get, env_f as _f, env_b as _b
import sol_onchain as oc

try:                                  # محرك خطوط الاتجاه (اختياري): يعمل على شموع 15m المجمَّعة من 5m
    import trend_engine as te
    te.TF_MS["15m"] = 900_000
    te.CFG["15m"] = dict(k=3, min_gap=4, sep=2, max_span=120, max_age=48, lookback=240, npiv=9, W=8)
    te.EVAL_W["15m"] = 16
except Exception as _e:               # pragma: no cover
    te = None

# ---------------- الإعدادات ----------------
TOKEN = os.getenv("SOL_TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("SOL_TELEGRAM_CHAT_ID", "")
DATA_DIR = os.getenv("SOL_DATA_DIR", "sol_data")
SCAN_EVERY = int(_f("SCAN_EVERY", 300))
MAX_WORKERS = int(_f("MAX_WORKERS", 4))
MAX_ANALYZE = int(_f("MAX_ANALYZE", 30))        # أقصى عدد عملات تُجلب شموعها (حدّ GeckoTerminal)
SCAN_BUDGET_S = _f("SCAN_BUDGET_S", 420)
HOLDER_TRACK = int(_f("HOLDER_TRACK", 10))      # عدد العملات التي نسجّل عدد حاملينها كل دورة (لحساب النمو)
HELIUS_MAX_CALLS = int(_f("HELIUS_MAX_CALLS", 4))   # صفقات الحوض/الدورة (يحمي كريدت Helius المجاني)

# الاكتشاف
MAX_AGE_H = _f("MAX_AGE_H", 72)                 # 0 = كل الأعمار
MIN_AGE_MIN = _f("MIN_AGE_MIN", 45)
MIN_LIQ = _f("MIN_LIQ", 20_000)
MIN_VOL24 = _f("MIN_VOL24", 50_000)
MIN_LIQ_MCAP = _f("MIN_LIQ_MCAP", 0.04)
MIN_TXNS24 = _f("MIN_TXNS24", 200)
MAX_MCAP = _f("MAX_MCAP", 300_000_000)
QUOTES = {"SOL", "WSOL", "USDC", "USDT"}
WATCHLIST = [m for m in os.getenv("WATCHLIST", "").replace(" ", "").split(",") if m]
SOL_CRASH_1H = _f("SOL_CRASH_1H", -4.0)         # انهيار SOL: إيقاف كل التوصيات
SOL_DROP_1H = _f("SOL_DROP_1H", -2.0)           # هبوط: لا اصطياد قيعان + حجم ×0.7

# الإشارة والقرار
MIN_BARS = 48
MIN_TECH_SCORE = _f("MIN_TECH_SCORE", 70)       # حدّ الاستراتيجية نفسها
MIN_FINAL_SCORE = _f("MIN_FINAL_SCORE", 75)     # الدرجة النهائية /100 (بعد دمج السلسلة والحماية) — شرط لا يكفي وحده
W_TECH, W_FLOW, W_SAFE, W_LIQ = 0.40, 0.25, 0.20, 0.15
CONFLICT_PENALTY = _f("CONFLICT_PENALTY", 5)
LIQ_INFLOW_PCT = _f("LIQ_INFLOW_PCT", 10)
MIN_RISK_PCT, MAX_RISK_PCT = 0.02, 0.15
TP1_R, TP2_R, TP3_R = _f("TP1_R", 1.2), _f("TP2_R", 2.5), _f("TP3_R", 4.0)
HEADROOM_MIN_R = _f("HEADROOM_MIN_R", 0.6)
MIN_REAL_RR1 = _f("MIN_REAL_RR1", 0.8)
FEE_SIDE_PCT = _f("FEE_SIDE_PCT", 0.35)
TRADE_USD = _f("TRADE_USD", 100)
IMPACT_MAX_PCT = _f("IMPACT_MAX_PCT", 1.5)
RISK_PCT = _f("RISK_PCT", 1.0)
MAX_POS_PCT = _f("MAX_POS_PCT", 5.0)
PORTFOLIO_USD = _f("PORTFOLIO_USD", 0)
COOLDOWN_H = _f("COOLDOWN_H", 6)
EXIT_AT_TP1 = _b("EXIT_AT_TP1", True)
TRACK_OUTCOMES = _b("TRACK_OUTCOMES", True)
OUTCOME_ALERTS = _b("OUTCOME_ALERTS", True)
DAILY_REPORT = _b("DAILY_REPORT", True)
REQUIRE_SAFETY = _b("REQUIRE_SAFETY", True)     # أي معلومة أساسية تعذّر التحقق منها = لا توصية
MAX_HOLD_H = 24
X_BEARER = os.getenv("X_BEARER_TOKEN", "")

# ---- وضع الكشّاف: عملات جديدة جداً (لا شموع كافية للتحليل الفني) ----
SCOUT = _b("SCOUT", True)
SCOUT_MIN_AGE_MIN = _f("SCOUT_MIN_AGE_MIN", 10)
SCOUT_MAX_AGE_H = _f("SCOUT_MAX_AGE_H", 6)
SCOUT_MIN_LIQ = _f("SCOUT_MIN_LIQ", 8_000)
SCOUT_MIN_VOL1 = _f("SCOUT_MIN_VOL1", 3_000)
SCOUT_MIN_TX24 = _f("SCOUT_MIN_TX24", 60)
SCOUT_MAX_MCAP = _f("SCOUT_MAX_MCAP", 5_000_000)
SCOUT_MAX_PC1 = _f("SCOUT_MAX_PC1", 120)          # لا نطارد: ارتفاع >120% في ساعة = متأخر
SCOUT_MIN_SCORE = _f("SCOUT_MIN_SCORE", 55)
SCOUT_MAX_ANALYZE = int(_f("SCOUT_MAX_ANALYZE", 8))
SCOUT_MAX_SEND = int(_f("SCOUT_MAX_SEND", 4))
SCOUT_COOLDOWN_H = _f("SCOUT_COOLDOWN_H", 12)
SCOUT_STOP_PCT = _f("SCOUT_STOP_PCT", 12)          # خطة نسب ثابتة (لا تحليل شموع): وقف -12%، أهداف +15/+30/+60
SCOUT_TP_PCT = (15.0, 30.0, 60.0)
SCOUT_MAX_POS_PCT = _f("SCOUT_MAX_POS_PCT", 2.0)   # سقف حجم المركز للكشّاف
X_SPIKE_MULT, X_MIN_MENTIONS, X_BONUS = _f("X_SPIKE_MULT", 3.0), _f("X_MIN_MENTIONS", 10), _f("X_BONUS", 5)

STRAT_LABEL = {
    "fresh_breakout": "اختراق عملة جديدة بحجم", "breakout_retest": "اختراق وإعادة اختبار",
    "pullback_continuation": "تصحيح صحي بعد انفجار", "squeeze_breakout": "انفجار الانضغاط",
    "early_accumulation": "تجميع مبكر قبل الاختراق", "bottom_reversal": "اصطياد قاع بعد التأكيد",
    "momentum_run": "زخم قوي مستمر", "volume_surge": "ارتفاع غير طبيعي في الحجم",
    "price_acceleration": "تسارع سعري", "liquidity_inflow": "بداية دخول السيولة",
    "whale_inflow": "تدفق أموال المحافظ الكبيرة", "trendline_break": "كسر خط اتجاه"}
STATE_AR = {"ACCUMULATION": "تجميع", "BREAKOUT": "اختراق", "TREND_UP": "اتجاه صاعد", "PULLBACK": "تصحيح داخل اتجاه",
            "RECOVERY": "تعافٍ من قاع", "DUMP": "هبوط حاد", "CHOP": "عرضي", "PARABOLIC": "صعود عمودي (ذروة)",
            "DISTRIBUTION": "توزيع (تصريف)"}
# موجّه الاستراتيجيات: أي الاستراتيجيات مناسبة لكل حالة (الذروة والتوزيع محظوران: لا مطاردة)
ROUTER = {
    "ACCUMULATION": {"early_accumulation", "liquidity_inflow", "volume_surge", "squeeze_breakout", "whale_inflow"},
    "BREAKOUT": {"fresh_breakout", "breakout_retest", "momentum_run", "squeeze_breakout", "price_acceleration",
                 "trendline_break", "volume_surge", "whale_inflow"},
    "TREND_UP": {"momentum_run", "pullback_continuation", "price_acceleration", "volume_surge", "whale_inflow",
                 "breakout_retest", "trendline_break", "liquidity_inflow"},
    "PULLBACK": {"pullback_continuation", "breakout_retest", "trendline_break", "liquidity_inflow", "whale_inflow"},
    "RECOVERY": {"bottom_reversal", "liquidity_inflow", "whale_inflow"},
    "DUMP": {"bottom_reversal"},
    "CHOP": {"early_accumulation", "squeeze_breakout", "volume_surge", "liquidity_inflow", "whale_inflow",
             "bottom_reversal", "trendline_break", "pullback_continuation", "breakout_retest"},
    "PARABOLIC": set(), "DISTRIBUTION": set()}

DEX = "https://api.dexscreener.com"
GECKO = "https://api.geckoterminal.com/api/v2"
_mem_lock = threading.Lock()


# ---------------- الاكتشاف ----------------
def discover():
    mints, src = collections.OrderedDict(), collections.Counter()

    def add(m, s):
        if m and m not in mints:
            mints[m] = s
            src[s] += 1

    for m in WATCHLIST:
        add(m, "watchlist")
    for path, tag in (("/token-profiles/latest/v1", "profiles"), ("/token-boosts/latest/v1", "boosts"),
                      ("/token-boosts/top/v1", "top_boosts")):
        try:
            for it in get(DEX + path, "dexlist"):
                if it.get("chainId") == "solana":
                    add(it.get("tokenAddress"), tag)
        except Exception as e:
            print(f"discover {tag}: {e}")
    for path, tag in (("/networks/solana/new_pools?page=1", "new_pools"), ("/networks/solana/trending_pools?duration=1h", "trending")):
        try:
            for p in get(GECKO + path, "gecko")["data"]:
                add(p["relationships"]["base_token"]["data"]["id"].split("_", 1)[1], tag)
        except Exception as e:
            print(f"discover {tag}: {e}")
    return list(mints), src


def parse_pair(p, liq):
    tx, vol, pc = p.get("txns") or {}, p.get("volume") or {}, p.get("priceChange") or {}
    g = lambda k, s: (tx.get(k) or {}).get(s, 0)
    created = p.get("pairCreatedAt")
    inf = p.get("info") or {}
    twitter = next((x.get("url") for x in (inf.get("socials") or []) if x.get("type") == "twitter"), None)
    return {"twitter": twitter, "has_site": bool(inf.get("websites")), "boosts": int((p.get("boosts") or {}).get("active", 0) or 0),
            "mint": p["baseToken"]["address"], "symbol": p["baseToken"].get("symbol", "?"), "name": p["baseToken"].get("name", ""),
            "pool": p["pairAddress"], "dex": p.get("dexId", ""), "price": float(p.get("priceUsd") or 0), "liq": liq,
            "vol24": float(vol.get("h24") or 0), "vol6": float(vol.get("h6") or 0), "vol1": float(vol.get("h1") or 0),
            "vol5": float(vol.get("m5") or 0), "mcap": float(p.get("marketCap") or p.get("fdv") or 0),
            "tx24": g("h24", "buys") + g("h24", "sells"), "buys1": g("h1", "buys"), "sells1": g("h1", "sells"),
            "buys5": g("m5", "buys"), "sells5": g("m5", "sells"), "buy_ratio1": g("h1", "buys") / max(g("h1", "sells"), 1),
            "pc5": float(pc.get("m5") or 0), "pc1": float(pc.get("h1") or 0), "pc6": float(pc.get("h6") or 0),
            "pc24": float(pc.get("h24") or 0),
            "age_h": ((time.time() * 1000 - created) / 3.6e6) if created else None, "url": p.get("url", "")}


def fetch_pairs(mints):
    best = {}
    for i in range(0, len(mints), 30):
        try:
            pairs = get(f"{DEX}/latest/dex/tokens/{','.join(mints[i:i + 30])}", "dex").get("pairs") or []
        except Exception as e:
            print("pairs error:", e)
            continue
        for p in pairs:
            if p.get("chainId") != "solana" or (p.get("quoteToken") or {}).get("symbol", "").upper() not in QUOTES:
                continue
            liq = float((p.get("liquidity") or {}).get("usd") or 0)
            m = p["baseToken"]["address"]
            if m not in best or liq > best[m]["liq"]:
                best[m] = parse_pair(p, liq)
    return best


def sol_context():
    """حالة سوق سولانا (لا فلتر EMA200): انهيار حاد = إيقاف، هبوط = تشديد. بيانات DexScreener لزوج SOL الأعمق."""
    try:
        pairs = fetch_pairs([oc.SOL_MINT])
        p = pairs.get(oc.SOL_MINT)
        if not p:
            return {"level": "unknown", "pc1": 0.0, "pc6": 0.0}
        lvl = "crash" if p["pc1"] <= SOL_CRASH_1H else "drop" if p["pc1"] <= SOL_DROP_1H or p["pc6"] <= -8 else "ok"
        return {"level": lvl, "pc1": p["pc1"], "pc6": p["pc6"]}
    except Exception as e:
        print("sol_context:", e)
        return {"level": "unknown", "pc1": 0.0, "pc6": 0.0}


def prefilter(info):
    if info["price"] <= 0:
        return "no_price"
    age = info["age_h"]
    if info["mint"] not in WATCHLIST:
        if age is None:
            return "no_age"
        if age * 60 < MIN_AGE_MIN:
            return "too_young"
        if MAX_AGE_H > 0 and age > MAX_AGE_H:
            return "too_old"
    if info["liq"] < MIN_LIQ:
        return "low_liq"
    if info["vol24"] < MIN_VOL24:
        return "low_vol"
    if info["mcap"] > MAX_MCAP:
        return "mcap_big"
    if info["mcap"] > 0 and info["liq"] / info["mcap"] < MIN_LIQ_MCAP:
        return "liq_vs_mcap"
    if info["tx24"] < MIN_TXNS24:
        return "few_txns"
    if info["sells1"] < 3 and info["buys1"] > 30:
        return "no_sells"
    return None


def rank_key(info):
    return info["vol1"] * (1.0 if info["pc1"] > 0 else 0.5) * min(info["buy_ratio1"], 3)


# ---------------- الشموع والمؤشرات ----------------
def to_df(rows, now=None):
    now = now or time.time()
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).astype(float)
    df = df.drop_duplicates("ts").sort_values("ts")
    df = df[df.ts + 300 <= now]                               # مغلقة فقط
    if len(df) < 2:
        return None
    df = df.set_index("ts")
    df = df.reindex(np.arange(df.index[0], df.index[-1] + 1, 300.0))
    df["close"] = df.close.ffill()
    for k in ("open", "high", "low"):
        df[k] = df[k].fillna(df.close)
    df["volume"] = df.volume.fillna(0.0)
    df.index.name = "ts"
    df = df.reset_index()
    df["t"] = (df.ts * 1000).astype("int64")
    return df


def fetch_candles(pool, limit=300, before=None):
    params = {"aggregate": 5, "limit": limit, "currency": "usd"}
    if before:
        params["before_timestamp"] = int(before)
    j = get(f"{GECKO}/networks/solana/pools/{pool}/ohlcv/minute", "gecko", params)
    return to_df(j["data"]["attributes"]["ohlcv_list"])


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def atr(df, n=14):
    pc = df.close.shift(1)
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def rsi(c, n=14):
    d = c.diff()
    up, dn = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean(), (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return (100 - 100 / (1 + up / dn.replace(0, np.nan))).fillna(50)


def macd_hist(c):
    m = ema(c, 12) - ema(c, 26)
    return m - ema(m, 9)


def anchored_vwap(df, i0=0):
    tp, v = ((df.high + df.low + df.close) / 3).values, df.volume.values
    cv, cpv = np.cumsum(v[i0:]), np.cumsum((tp * v)[i0:])
    out = np.full(len(df), np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        out[i0:] = np.where(cv > 0, cpv / cv, np.nan)
    return pd.Series(out, index=df.index).ffill()


def rolling_vwap(df, n=48):
    tp = (df.high + df.low + df.close) / 3
    return (tp * df.volume).rolling(n, min_periods=12).sum() / df.volume.rolling(n, min_periods=12).sum().replace(0, np.nan)


def squeeze_on(df, n=20):
    c = df.close
    ma, sd = c.rolling(n).mean(), c.rolling(n).std(ddof=0)
    a, mid = atr(df, n), ema(c, n)
    return ((ma + 2 * sd < mid + 1.5 * a) & (ma - 2 * sd > mid - 1.5 * a)).fillna(False), ma


def volume_profile(df, bins=24, lookback=288):
    """POC / VAH / VAL من حجم الشموع (يُستخدم فقط عند توفر ≥96 شمعة)."""
    d = df.iloc[-lookback:]
    if len(d) < 96:
        return None
    lo, hi = float(d.low.min()), float(d.high.max())
    if hi <= lo:
        return None
    edges = np.linspace(lo, hi, bins + 1)
    tp = ((d.high + d.low + d.close) / 3).values
    idx = np.clip(np.digitize(tp, edges) - 1, 0, bins - 1)
    vol = np.bincount(idx, weights=d.volume.values, minlength=bins)
    if vol.sum() <= 0:
        return None
    poc = int(vol.argmax())
    lo_i = hi_i = poc
    acc = vol[poc]
    while acc < 0.7 * vol.sum() and (lo_i > 0 or hi_i < bins - 1):
        up = vol[hi_i + 1] if hi_i < bins - 1 else -1
        dn = vol[lo_i - 1] if lo_i > 0 else -1
        if up >= dn:
            hi_i += 1
            acc += vol[hi_i]
        else:
            lo_i -= 1
            acc += vol[lo_i]
    mid = lambda i: (edges[i] + edges[i + 1]) / 2
    return {"poc": mid(poc), "vah": edges[hi_i + 1], "val": edges[lo_i]}


def confirmed_pivot_highs(h, k=3):
    return [(i, float(h[i])) for i in range(k, len(h) - k) if h[i] >= h[i - k:i + k + 1].max() and h[i] > h[i - k:i].max()]


def reversal_candle(o, h, l, c):
    body = abs(c[-1] - o[-1])
    lower = min(o[-1], c[-1]) - l[-1]
    return bool((c[-1] > o[-1] and lower >= 2 * max(body, 1e-12) and (h[-1] - max(o[-1], c[-1])) <= body) or
                (c[-2] < o[-2] and c[-1] > o[-1] and c[-1] > o[-2] and o[-1] <= c[-2]))


def resample15(df):
    g = (df.ts // 900).astype("int64")
    d = df.groupby(g).agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
                          volume=("volume", "sum"), cnt=("ts", "count"), ts=("ts", "first"))
    d = d[d.cnt == 3].drop(columns="cnt").reset_index(drop=True)
    d["t"] = (d.ts * 1000).astype("int64")
    return d


def tl_context(df):
    """خط مقاومة هابط على 15m: كسر/إعادة اختبار (يتطلب ≥70 شمعة 15m أي ≈17 ساعة؛ وإلا لا يُستخدم)."""
    if te is None or len(df) < 240:
        return None
    try:
        d15 = resample15(df)
        if len(d15) < 70:
            return None
        p = te._prep(d15, "15m")
        if p is None:
            return None
        hi, _ = te.confirmed_pivots(p)
        ln = te._find_line(hi, "resistance", p)
        if ln is None:
            return None
        ev = te._res_events(ln, p, p["a"], te.EVAL_W["15m"])
        return {"state": ev["state"], "touches": ln.n_touch, "line_now": ev["line_now"], "brk_vol": bool(ev.get("brk_vol")),
                "slope_atr": float(ln.slope_atr), "retest_low": ev.get("retest_low")}
    except Exception as e:
        print("trendline:", e)
        return None


# ---------------- الحالة والتعارض والاستراتيجيات ----------------
def compute_ctx(df, info):
    n = len(df)
    if df is None or n < MIN_BARS:
        return None
    c, o, h, l, v = (df[k].values for k in ("close", "open", "high", "low", "volume"))
    price = float(c[-1])
    a_s = atr(df)
    a = float(a_s.iloc[-1]) if not np.isnan(a_s.iloc[-1]) else 0.0
    if not (a > 0 and price > 0):
        return None
    ctx = {"df": df, "n": n, "c": c, "o": o, "h": h, "l": l, "v": v, "price": price, "a": a,
           "e9": ema(df.close, 9), "e20": ema(df.close, 20), "e50": ema(df.close, 50),
           "e200": ema(df.close, 200) if n >= 210 else None,              # لا نستخدم EMA200 بلا بيانات كافية
           "rsi": rsi(df.close), "hist": macd_hist(df.close), "av": anchored_vwap(df, 0), "vwap": rolling_vwap(df),
           "volr": (df.volume / df.volume.rolling(24, min_periods=12).mean().shift(1)).replace([np.inf, -np.inf], np.nan).fillna(1.0)}
    ctx["above_av"] = bool(price > ctx["av"].iloc[-1])
    ctx["rev"] = reversal_candle(o, h, l, c)
    ctx["obv"] = (np.sign(df.close.diff().fillna(0)) * df.volume).cumsum()
    ctx["obv_up"] = bool(ctx["obv"].iloc[-1] > ctx["obv"].iloc[-12] and ctx["obv"].iloc[-1] > ctx["obv"].ewm(span=20, adjust=False).mean().iloc[-1])
    ctx["bp"], ctx["bp5"] = bool(info["buy_ratio1"] >= 1.1), bool(info["buys5"] >= info["sells5"])
    ctx["vp"] = volume_profile(df)
    ctx["tl"] = tl_context(df)
    piv = [p for i, p in confirmed_pivot_highs(h) if p > price * 1.003 and n - i <= 150]
    res = list(piv)
    if ctx["vp"]:
        res += [x for x in (ctx["vp"]["poc"], ctx["vp"]["vah"]) if x > price * 1.003]     # عقدة حجم عالية فوق السعر = مقاومة
    if ctx["tl"] and ctx["tl"]["state"] in ("under", "pressing") and ctx["tl"]["line_now"] > price * 1.002:
        res.append(ctx["tl"]["line_now"])
    ctx["resistance"] = min(res) if res else None
    return ctx


def classify_state(ctx, info):
    c, h, l, o, price, a, n = ctx["c"], ctx["h"], ctx["l"], ctx["o"], ctx["price"], ctx["a"], ctx["n"]
    r12 = c[-1] / c[-13] - 1
    r36 = c[-1] / c[-37] - 1 if n >= 37 else r12
    peak = float(h[-48:].max())
    dd = price / peak - 1
    e9, e20, e50, av = (float(ctx[k].iloc[-1]) for k in ("e9", "e20", "e50", "av"))
    rng_w = (h[-6:] - l[-6:])
    uw = float(np.mean((h[-6:] - np.maximum(o[-6:], c[-6:])) / np.where(rng_w > 0, rng_w, np.nan)) if (rng_w > 0).all() else 0)
    obv_dn = bool(ctx["obv"].iloc[-1] < ctx["obv"].iloc[-24])
    if r12 >= 0.45 or (r36 >= 1.2 and r12 >= 0.2):
        return "PARABOLIC"
    if r12 <= -0.18 or (price < e20 < e50 and price < av * 0.92 and r12 < -0.06):
        return "DUMP"
    if dd >= -0.08 and obv_dn and uw >= 0.40 and float(ctx["rsi"].iloc[-1]) > 60 and float(ctx["volr"].iloc[-12:].mean()) >= 1.3:
        return "DISTRIBUTION"
    pk96, tr96 = float(h[-96:].max()), float(l[-96:].min())
    if tr96 / pk96 - 1 <= -0.35 and price < pk96 * 0.85 and price > e9 and float(l[-6:].min()) > float(l[-36:].min()) * 1.005:
        return "RECOVERY"
    if price > float(h[-38:-2].max()) * 1.002:
        return "BREAKOUT"
    if e9 > e20 > e50 and price > float(ctx["vwap"].iloc[-1]):
        return "TREND_UP"
    if e20 > e50 and price > e50 * 0.99 and -0.35 <= dd <= -0.08 and price > av * 0.97:
        return "PULLBACK"
    rl, rh = float(l[-24:].min()), float(h[-24:].max())
    if rh - rl <= 6 * a and (price - rl) >= 0.45 * (rh - rl):
        return "ACCUMULATION"
    return "CHOP"


def bear_flags(ctx, info, flow=None):
    """إشارات معاكسة للشراء. veto = تمنع التوصية، penalty = تخصم من الدرجة. تُقارَن مع الاستراتيجية قبل الإرسال."""
    c, h, l, o = ctx["c"], ctx["h"], ctx["l"], ctx["o"]
    out = []
    r12 = c[-1] / c[-13] - 1
    rng = max(h[-1] - l[-1], 1e-12)
    uw = (h[-1] - max(o[-1], c[-1])) / rng
    rs = float(ctx["rsi"].iloc[-1])
    if r12 >= 0.6 and (uw > 0.45 or rs > 85):
        out.append(("blowoff", "veto", "ذروة شراء: صعود حاد مع ذيل علوي طويل (خطر قمة محلية)"))
    ph = confirmed_pivot_highs(h)[-3:]
    if len(ph) == 3 and ph[0][1] > ph[1][1] > ph[2][1] and not ctx["above_av"]:
        out.append(("lower_highs", "penalty", "قمم أدنى متتالية والسعر تحت AVWAP"))
    if info["sells5"] > 1.5 * max(info["buys5"], 1) and info["sells1"] > info["buys1"]:
        out.append(("sell_pressure", "penalty", "ضغط بيع في آخر 5 دقائق وساعة"))
    if len(h) >= 48 and h[-6:].max() >= h[-48:].max() * 0.998:
        rsi_s = ctx["rsi"]
        if float(rsi_s.iloc[-6:].max()) < float(rsi_s.iloc[-48:-6].max()) - 8 and not ctx["obv_up"]:
            out.append(("bear_div", "penalty", "دايفرجنس هابط: قمة سعرية جديدة بزخم أضعف وOBV غير داعم"))
    if info.get("holders_chg") is not None and info["holders_chg"] <= -3:
        out.append(("holders_down", "penalty", f"عدد الحاملين ينخفض {info['holders_chg']:.1f}%"))
    if flow and flow.get("n", 0) >= 15:
        if flow["whale_net"] < -max(flow["whale_thr"], 0.02 * info["liq"]):
            out.append(("whale_sell", "veto", f"صافي بيع محافظ كبيرة ${-flow['whale_net']:,.0f}"))
    return out


def build_plan(entry, stop, a, resistance, tps=None):
    stop = min(stop, entry * (1 - MIN_RISK_PCT))
    risk = entry - stop
    if risk <= 0 or risk / entry > MAX_RISK_PCT:
        return None, ("stop_wide", f"الوقف بعيد ({risk / entry * 100:.1f}%)")
    headroom = None
    if tps:                                       # استراتيجيات أهدافها مقاسة (نطاق/فيبوناتشي): المقاومة القريبة جزء من الخطة
        tp1, tp2 = tps[0], tps[1]
        tp3 = tps[2] if len(tps) > 2 else max(tp2 + risk, entry + TP3_R * risk)
        if tp1 <= entry or (tp1 - entry) / risk < 1.0:
            return None, ("near_resistance", "العائد المتوقع للهدف 1 أقل من 1R")
        return {"entry": entry, "stop": stop, "risk": risk, "tp1": tp1, "tp2": tp2, "tp3": max(tp3, tp2 * 1.005), "headroom_r": None}, None
    tp2 = entry + TP2_R * risk
    if resistance is not None:
        headroom = (resistance - entry) / risk
        if headroom < HEADROOM_MIN_R:
            return None, ("near_resistance", f"مقاومة قريبة ({headroom:.2f}R)")
        tp2 = min(tp2, resistance - 0.1 * a)
    if tp2 <= entry:
        return None, ("near_resistance", "لا مساحة للهدف")
    tp1 = min(entry + TP1_R * risk, entry + 0.6 * (tp2 - entry))
    tp3 = max(entry + TP3_R * risk, tp2 * 1.005)
    return {"entry": entry, "stop": stop, "risk": risk, "tp1": tp1, "tp2": tp2, "tp3": tp3, "headroom_r": headroom}, None


def build_candidates(ctx, info, flow=None):
    c, o, h, l, v = ctx["c"], ctx["o"], ctx["h"], ctx["l"], ctx["v"]
    n, price, a, df = ctx["n"], ctx["price"], ctx["a"], ctx["df"]
    e9, e20, e50 = ctx["e9"], ctx["e20"], ctx["e50"]
    r, volr, av, above_av, bp, bp5, rev, obv_up = ctx["rsi"], ctx["volr"], ctx["av"], ctx["above_av"], ctx["bp"], ctx["bp5"], ctx["rev"], ctx["obv_up"]
    cands = []

    def add(key, conds, must, stop, tps=None):
        cands.append({"key": key, "tps": tps, "score": min(100, sum(w for ok, w, _ in conds if ok)),
                      "reasons": [t for ok, _, t in conds if ok], "missing": [t for ok, t in must if not ok], "stop": float(stop)})

    strong = bool(c[-1] > o[-1] and (h[-1] - l[-1]) > 0 and (h[-1] - c[-1]) <= 0.35 * (h[-1] - l[-1]))
    # 1) اختراق عملة جديدة
    rng_hi = float(h[-38:-2].max())
    brk = bool(price > rng_hi * 1.002 and c[-3] <= rng_hi * 1.003)
    spike = bool(volr.iloc[-3:].max() >= 2.5)
    add("fresh_breakout",
        [(brk, 30, "اختراق قمة آخر 3 ساعات"), (spike, 20, "حجم الاختراق ×2.5 أو أكثر"), (strong, 10, "شمعة اختراق قوية بإغلاق قرب القمة"),
         (above_av, 10, "فوق AVWAP (المشترون رابحون)"), (bool(price > e20.iloc[-1]), 5, "فوق EMA20"),
         (bool(55 <= r.iloc[-1] <= 82), 10, "زخم RSI قوي غير منهار"), (bp, 10, f"ضغط شراء في آخر ساعة ({info['buy_ratio1']:.1f}×)"),
         (bp5, 5, "المشترون يتفوقون آخر 5 دقائق")],
        [(brk, "لا اختراق طازج"), (spike, "حجم الاختراق ضعيف"), ((price - rng_hi) / a <= 2.5, "الاختراق ممتد (مطاردة)")],
        stop=min(float(l[-4:].min()), rng_hi - 0.8 * a) - 0.3 * a)

    # 2) اختراق ثم إعادة اختبار ناجحة (المستوى = قمة آخر 40 شمعة قبل شمعة الاختراق، فلا يتلوث بالاختراق نفسه)
    lvl = bj = None
    for j in range(max(40, n - 34), n - 5):
        prior = float(h[j - 40:j].max())
        if c[j] > prior * 1.01:
            lvl, bj = prior, j
            break
    b_ok = lvl is not None
    if b_ok:
        touch = bool(l[max(bj + 1, n - 8):].min() <= lvl + 0.4 * a and price >= lvl)
        hold = touch and bool(c[-1] > o[-1] or rev or price > e9.iloc[-1])
        bvol = bool(volr.iloc[max(bj - 1, 0):bj + 4].max() >= 2.0)
        ext = (price - lvl) / a
        low8 = float(l[max(bj + 1, n - 8):].min())
    else:
        hold = bvol = False
        ext, low8 = 0.0, price
    add("breakout_retest",
        [(b_ok, 30, "اختراق مستوى سابق"), (hold, 30, "إعادة اختبار ناجحة والسعر ثابت فوق المستوى"),
         (bvol, 15, "حجم قوي عند الاختراق"), (above_av, 10, "فوق AVWAP"),
         (bool(price > e20.iloc[-1]), 5, "فوق EMA20"), (bp5, 5, "المشترون يتفوقون آخر 5 دقائق"), (bp, 5, "ضغط شراء")],
        [(b_ok, "لا اختراق سابق"), (hold, "لا إعادة اختبار ناجحة"), (ext <= 3.0, "السعر ممتد عن المستوى")],
        stop=min(lvl if b_ok else price, low8) - 0.4 * a)

    # 3) تصحيح صحي بعد انفجار
    w = min(n, 72)
    seg_h, seg_l, seg_v = h[-w:], l[-w:], v[-w:]
    pk = int(np.argmax(seg_h[:-3]))
    if pk > 0:
        peak, sidx = float(seg_h[pk]), int(np.argmin(seg_l[:pk + 1]))
        start = float(seg_l[sidx])
        impulse = peak / start - 1 if start > 0 else 0
        retr = (peak - price) / (peak - start) if peak > start else 9
        bars_since, pl = (w - 1) - pk, float(seg_l[pk + 1:].min())
        hold2 = bool(pl >= start + 0.35 * (peak - start))
        leg_v = float(seg_v[sidx:pk + 1].mean()) if pk >= sidx else 0
        dry = bool(leg_v > 0 and float(seg_v[pk + 1:].mean()) < 0.8 * leg_v)
        turn = bool(rev or (c[-1] > o[-1] and price > e9.iloc[-1]))
        add("pullback_continuation",
            [(impulse >= 0.25, 25, f"دفعة صاعدة {impulse * 100:.0f}%"), (0.2 <= retr <= 0.5, 20, f"تراجع صحي {retr * 100:.0f}% من الدفعة"),
             (hold2, 15, "القاع فوق 35% من الدفعة"), (dry, 10, "حجم التصحيح جاف"), (turn, 15, "شمعة/إغلاق ارتداد"),
             (bool(above_av or price > e20.iloc[-1]), 10, "فوق AVWAP أو EMA20"), (bp5, 5, "المشترون يتفوقون آخر 5 دقائق")],
            [(impulse >= 0.25, "لا دفعة سابقة كافية"), (0.2 <= retr <= 0.5, "عمق التصحيح خارج النطاق"),
             (3 <= bars_since <= 36, "توقيت القمة غير مناسب"), (hold2, "التصحيح كسر هيكل الدفعة"), (turn, "لا تأكيد ارتداد")],
            stop=pl - 0.3 * a)

    # 4) انفجار الانضغاط
    on, ma = squeeze_on(df)
    prior = bool(on.iloc[-16:-3].sum() >= 6)
    fired = bool((not on.iloc[-1]) and on.iloc[-4:-1].any())
    up = bool(price > ma.iloc[-1] and price > c[-4] and price > e20.iloc[-1])
    add("squeeze_breakout",
        [(prior, 25, "انضغاط واضح قبل الانطلاق"), (fired, 25, "انتهاء الانضغاط حديثاً"), (up, 15, "الاتجاه صاعد بعد الانتهاء"),
         (bool(volr.iloc[-4:].max() >= 1.8), 15, "حجم داعم"), (above_av, 10, "فوق AVWAP"), (bp, 10, "ضغط شراء")],
        [(prior, "لا انضغاط سابق"), (fired, "لم ينطلق بعد"), (up, "الاتجاه غير صاعد")],
        stop=float(l[-16:].min()) - 0.3 * a)

    # 5) تجميع مبكر قبل الاختراق
    rl, rh = float(l[-25:-1].min()), float(h[-25:-1].max())      # النطاق قبل الشمعة الحالية: الاختراق ليس «تجميعاً»
    rng = rh - rl
    if rng > 0:
        tight = bool(rng <= 6 * a)
        inside = bool(0.55 <= (price - rl) / rng and price <= rh * 1.003)
        vol_up = bool(v[-6:].mean() >= 1.5 * max(v[-30:-6].mean(), 1e-9))
        hl = bool(l[-8:].min() > l[-24:-8].min())
        add("early_accumulation",
            [(tight, 20, "نطاق ضيق (تجميع)"), (vol_up, 20, "الحجم يتصاعد قبل حركة السعر"), (hl, 15, "قيعان أعلى"),
             (obv_up, 15, "OBV صاعد (تجميع)"), (bool(on.iloc[-12:].sum() >= 4), 10, "انضغاط BB/KC"), (above_av, 10, "فوق AVWAP"),
             (bp, 5, "ضغط شراء"), (bp5, 5, "المشترون يتفوقون آخر 5 دقائق")],
            [(tight, "النطاق واسع"), (inside, "السعر ليس في أعلى النطاق أو اخترقه"), (vol_up, "لا تصاعد حجم"), (obv_up, "OBV غير صاعد")],
            stop=rl - 0.3 * a, tps=(rh + 0.5 * rng, rh + 1.5 * rng, rh + 2.5 * rng))

    # 6) اصطياد قاع بعد التأكيد (لا سكين ساقطة: يشترط قاع أعلى + كسر قمة فرعية + حجم)
    if n >= 96:
        peak = float(h[-96:].max())
        pk_i = int(np.argmax(h[-96:]))
        tr_i = int(np.argmin(l[-48:]))
        trough, tr_ago = float(l[-48:][tr_i]), 47 - tr_i
        dd = trough / peak - 1
        order_ok = pk_i < 48 + tr_i
        hl2 = bool(l[-6:].min() > trough * 1.003 and tr_ago >= 4)
        confirm = bool(price > float(h[-8:-1].max()) and price > e9.iloc[-1] and c[-1] > o[-1])
        rsi_turn = bool(r.iloc[-30:].min() < 35 and r.iloc[-1] > r.iloc[-4])
        volb = bool(volr.iloc[-8:].max() >= 1.8)
        d = peak - trough
        add("bottom_reversal",
            [(dd <= -0.35 and order_ok, 25, f"هبوط {abs(dd) * 100:.0f}% من القمة"), (hl2, 15, "قاع أعلى مؤكَّد"),
             (confirm, 20, "كسر قمة فرعية + إغلاق فوق EMA9"), (rsi_turn, 10, "RSI يتعافى من التشبع البيعي"),
             (volb, 15, "حجم تأكيد"), (bp, 5, "ضغط شراء"), (bp5, 5, "المشترون يتفوقون آخر 5 دقائق"), (rev, 5, "شمعة انعكاس")],
            [(dd <= -0.35 and order_ok, "لا هبوط سابق كافٍ"), (hl2, "لم يتكوّن قاع أعلى بعد"), (confirm, "لا تأكيد بعد"),
             (volb, "حجم التأكيد ضعيف")],
            stop=trough - 0.3 * a, tps=(trough + 0.382 * d, trough + 0.5 * d, trough + 0.618 * d))

    # 7) زخم قوي مستمر
    stack = bool(e9.iloc[-1] > e20.iloc[-1] > e50.iloc[-1] and price > ctx["vwap"].iloc[-1])
    roc = c[-1] / c[-13] - 1
    shallow = bool((np.maximum.accumulate(h[-24:]) - l[-24:]).max() <= 4.5 * a)
    rs_ok = bool(58 <= r.iloc[-1] <= 80)
    add("momentum_run",
        [(stack, 20, "ترتيب EMA9>20>50 وفوق VWAP"), (0.06 <= roc <= 0.55, 15, f"زخم ساعة +{roc * 100:.0f}% (غير مفرط)"),
         (shallow, 15, "تصحيحات ضحلة"), (rs_ok, 10, "RSI قوي غير مشبع"), (obv_up, 10, "OBV صاعد"),
         (bool(v[-12:].mean() >= v[-36:-12].mean()), 10, "الحجم يتصاعد"), (bp, 10, "ضغط شراء"), (above_av, 10, "فوق AVWAP")],
        [(stack, "ترتيب EMA غير صاعد"), (0.06 <= roc <= 0.55, "الزخم ضعيف أو مفرط"), (shallow, "تصحيحات عميقة"), (rs_ok, "RSI خارج النطاق الصحي")],
        stop=min(float(l[-8:].min()), float(e20.iloc[-1]) - 0.5 * a) - 0.3 * a)

    # 8) ارتفاع غير طبيعي في الحجم (مع منع التضخيم الوهمي: ضغط شراء + سعر يتحرك معه)
    base = float(v[-30:-3].mean())
    surge = bool(v[-3:].mean() >= 3 * max(base, 1e-9))
    up3 = bool(0.03 <= c[-1] / c[-4] - 1 <= 0.30)
    add("volume_surge",
        [(surge, 35, "حجم ×3 أو أكثر عن المعتاد"), (up3, 20, "السعر يتحرك مع الحجم (+3% إلى +30%)"), (strong, 10, "شمعة قوية"),
         (bp, 15, "ضغط شراء"), (above_av, 10, "فوق AVWAP"), (bp5, 10, "المشترون يتفوقون آخر 5 دقائق")],
        [(surge, "لا ارتفاع حجم غير طبيعي"), (up3, "الحجم بلا حركة سعر مناسبة (تضخيم محتمل أو مطاردة)"), (bp, "لا ضغط شراء")],
        stop=float(l[-6:].min()) - 0.3 * a)

    # 9) تسارع سعري (مشتقة ثانية موجبة مع حجم)
    r1, r2, r3 = c[-1] / c[-7] - 1, c[-7] / c[-13] - 1, c[-13] / c[-19] - 1
    acc = bool(r1 > r2 > r3 > 0 and r1 >= 0.04)
    vblocks = bool(v[-6:].mean() > v[-12:-6].mean() > v[-18:-12].mean())
    not_blow = bool(r1 < 0.35 and r.iloc[-1] < 82)
    add("price_acceleration",
        [(acc, 35, f"تسارع: +{r3 * 100:.0f}% ثم +{r2 * 100:.0f}% ثم +{r1 * 100:.0f}%"), (vblocks, 20, "الحجم يتصاعد مع التسارع"),
         (bool(price > e20.iloc[-1]), 10, "فوق EMA20"), (not_blow, 10, "غير مفرط (ليس ذروة)"), (above_av, 10, "فوق AVWAP"),
         (bp, 10, "ضغط شراء"), (obv_up, 5, "OBV صاعد")],
        [(acc, "لا تسارع سعري"), (not_blow, "تسارع مفرط (ذروة)"), (vblocks, "الحجم لا يدعم التسارع")],
        stop=float(l[-6:].min()) - 0.3 * a)

    # 10) بداية دخول السيولة (من ذاكرة السوق عبر الدورات)
    li = info.get("liq_chg60")
    if li is not None:
        add("liquidity_inflow",
            [(li >= LIQ_INFLOW_PCT, 35, f"سيولة الحوض +{li:.0f}% خلال ساعة"), (info["pc1"] < 30, 10, "السعر لم ينفجر بعد"),
             (above_av, 10, "فوق AVWAP"), (bool(price > e20.iloc[-1]), 10, "فوق EMA20"),
             (bool(volr.iloc[-6:].max() >= 1.5), 15, "الحجم يرتفع"), (bp, 10, "ضغط شراء"), (obv_up, 10, "OBV صاعد")],
            [(li >= LIQ_INFLOW_PCT, "لا دخول سيولة كافٍ"), (info["pc1"] < 30, "السعر ارتفع كثيراً (مطاردة)"), (above_av, "تحت AVWAP")],
            stop=float(l[-12:].min()) - 0.3 * a)

    # 11) تدفق أموال المحافظ الكبيرة (يحتاج صفقات الحوض من Helius)
    if flow and flow.get("n", 0) >= 15:
        ok_net = bool(flow["whale_net"] >= max(flow["whale_thr"], 0.015 * info["liq"]) and flow["whale_buyers"] >= 2)
        add("whale_inflow",
            [(ok_net, 35, f"صافي شراء محافظ كبيرة ${flow['whale_net']:,.0f} ({flow['whale_buyers']} محافظ)"),
             (not flow["wash"], 10, "لا مؤشرات تداول وهمي"), (above_av, 10, "فوق AVWAP"), (bool(price > e20.iloc[-1]), 10, "فوق EMA20"),
             ((price - e20.iloc[-1]) / a <= 3.0, 10, "غير ممتد"), (bp, 10, "ضغط شراء"),
             (flow["unique_buyers"] >= flow["unique_sellers"], 5, "المشترون المنفردون ≥ البائعين"),
             (bool(volr.iloc[-6:].max() >= 1.5), 10, "حجم داعم")],
            [(ok_net, "لا تدفق كافٍ من المحافظ الكبيرة"), (not flow["wash"], "تداول وهمي"), ((price - e20.iloc[-1]) / a <= 3.0, "ممتد")],
            stop=min(float(l[-12:].min()), float(e20.iloc[-1]) - a) - 0.3 * a)

    # 12) كسر خط اتجاه هابط (15m)
    tl = ctx["tl"]
    if tl and tl["state"] in ("retest_ok", "fresh"):
        add("trendline_break",
            [(tl["state"] == "retest_ok", 30, "إعادة اختبار ناجحة لخط الاتجاه المكسور"), (tl["state"] == "fresh", 15, "كسر طازج لخط هابط"),
             (tl["touches"] >= 3, 15, f"خط واضح ({tl['touches']} لمسات)"), (tl["brk_vol"], 15, "كسر بحجم"), (above_av, 10, "فوق AVWAP"),
             (bool(price > e20.iloc[-1]), 5, "فوق EMA20"), (bp, 10, "ضغط شراء")],
            [(tl["touches"] >= 3, "الخط غير واضح"), ((price - tl["line_now"]) / a <= 4, "ممتد عن الخط")],
            stop=min(tl["line_now"], tl["retest_low"] or tl["line_now"], float(l[-4:].min())) - 0.4 * a)
    return cands


def analyze(df, info, flow=None, only=None, dbg=None, sol=None):
    """تحليل فني (شموع 5m مغلقة فقط). يرجع None / {"reject"..} / خطة. flow=صفقات الحوض إن توفرت.
    only: تقييد الاستراتيجيات (باك تست/اختبار). لا يستخدم أي بيانات بعد آخر شمعة."""
    ctx = compute_ctx(df, info)
    if ctx is None:
        return None
    state = classify_state(ctx, info)
    if not only and not ROUTER[state]:
        return {"reject": "state_blocked", "reason": f"حالة العملة: {STATE_AR[state]} — لا مطاردة", "key": "-", "state": state, "score": 0}
    cands = build_candidates(ctx, info, flow)
    if dbg is not None:
        dbg.extend(cands)
    drop = (sol or {}).get("level") == "drop"
    elig = [cd for cd in cands if not cd["missing"] and cd["score"] >= MIN_TECH_SCORE
            and ((only and cd["key"] in only) or (not only and cd["key"] in ROUTER[state]))
            and not (drop and cd["key"] == "bottom_reversal")]
    if not elig:
        return None
    conflicts = bear_flags(ctx, info, flow)
    elig.sort(key=lambda x: -x["score"])
    first_rej = None
    for cd in elig:
        veto = [x for x in conflicts if x[1] == "veto" and not (x[0] == "blowoff" and cd["key"] == "bottom_reversal")]
        if veto:
            first_rej = first_rej or (cd, ("conflict", veto[0][2]))
            continue
        plan, rej = build_plan(ctx["price"], cd["stop"], ctx["a"], ctx["resistance"], cd["tps"])
        if plan is None:
            first_rej = first_rej or (cd, rej)
            continue
        pen = [x for x in conflicts if x[1] == "penalty"]
        return {"key": cd["key"], "strategy": STRAT_LABEL[cd["key"]], "state": state, "score": int(cd["score"]),
                "reasons": cd["reasons"], "conflicts": [x[2] for x in conflicts], "n_penalty": len(pen),
                "price": ctx["price"], "resistance": ctx["resistance"], "avwap": float(ctx["av"].iloc[-1]),
                "rsi": float(ctx["rsi"].iloc[-1]), "atr_pct": ctx["a"] / ctx["price"] * 100,
                "vp": ctx["vp"], "ema200_used": ctx["e200"] is not None, "tl": ctx["tl"], **plan}
    cd, (code, why) = first_rej
    return {"reject": code, "reason": why, "key": cd["key"], "state": state, "score": int(cd["score"])}


# ---------------- X (اختياري) ----------------
def x_mentions(info):
    if not X_BEARER:
        return None
    sym = info["symbol"]
    qs = ([f'({info["mint"]} OR "${sym}") -is:retweet'] if len(sym) >= 3 else []) + [f'{info["mint"]} -is:retweet']
    for q in qs:
        try:
            LIM["x"].wait()
            r = S.get("https://api.twitter.com/2/tweets/counts/recent", params={"query": q, "granularity": "hour"},
                      headers={"Authorization": f"Bearer {X_BEARER}"}, timeout=15)
            if r.status_code == 400:
                continue
            r.raise_for_status()
            counts = [int(d["tweet_count"]) for d in r.json()["data"]]
            if len(counts) < 6:
                return None
            recent = max(counts[-2], counts[-1])
            base = float(np.mean(counts[-26:-2])) if len(counts) >= 26 else float(np.mean(counts[:-2]))
            mult = recent / max(base, 1.0)
            return {"recent": recent, "base": base, "mult": mult, "spike": bool(recent >= X_MIN_MENTIONS and mult >= X_SPIKE_MULT)}
        except Exception as e:
            print(f"X API ({sym}): {type(e).__name__}")
            return None
    return None


# ---------------- القرار النهائي ----------------
def finalize(a, info, risk, jup, sol_level="ok"):
    """التكلفة الحقيقية: خسارة دورة Jupiter المقاسة إن وُجدت وإلا نموذج AMM. ثم R:R وحجم المركز. يرجع (ok, code, reason)."""
    liq = info["liq"]
    max_buy = IMPACT_MAX_PCT / 100 * (liq / 2) / (1 - IMPACT_MAX_PCT / 100)
    a["max_buy_usd"] = max_buy
    a["size_notes"] = []
    trade = min((PORTFOLIO_USD * MAX_POS_PCT / 100) if PORTFOLIO_USD > 0 else TRADE_USD, max_buy)
    model = 2 * (FEE_SIDE_PCT + trade / (liq / 2 + trade) * 100)
    measured = risk.get("roundtrip_loss")
    cost_pct = max(measured, 0.0) if measured is not None else model
    a["cost_pct"], a["cost_source"] = cost_pct, ("Jupiter" if measured is not None else "نموذج AMM")
    cost = a["entry"] * cost_pct / 100
    risk_net = a["risk"] + cost
    a["cost_r"] = cost / a["risk"]
    for k in ("tp1", "tp2", "tp3"):
        a["rr_" + k] = (a[k] - a["entry"] - cost) / risk_net
    a["rr1"], a["rr2"] = a["rr_tp1"], a["rr_tp2"]
    if a["rr1"] < MIN_REAL_RR1:
        return False, "real_rr", f"R:R الفعلي للهدف 1 = {a['rr1']:.2f} بعد التكاليف ({cost_pct:.1f}%)"
    risk_frac = risk_net / a["entry"]
    size = min(RISK_PCT / 100 / risk_frac * 100, MAX_POS_PCT)
    if risk["warn"]:
        size *= 0.75
        a["size_notes"].append("×0.75 بسبب تحذيرات الأمان")
    if a["n_penalty"]:
        size *= 0.8
        a["size_notes"].append("×0.8 بسبب إشارات معاكسة")
    if sol_level == "drop":
        size *= 0.7
        a["size_notes"].append("×0.7 هبوط في SOL")
    a["size_pct"], a["risk_pct_actual"] = size, size * risk_frac
    a["size_usd"] = min(PORTFOLIO_USD * size / 100, max_buy) if PORTFOLIO_USD > 0 else None
    return True, "ok", "استوفى كل الشروط"


def decide(info, a, risk, flowsc, gaps, flow_why, liqq, xm):
    """الدرجة /100 (تقني 40 + تدفق/اهتمام 25 + أمان 20 + جودة سيولة 15) ناقص عقوبات التعارض. الدرجة وحدها لا تكفي: البوابات أولاً."""
    score = W_TECH * a["score"] + W_FLOW * flowsc + W_SAFE * risk["safety_score"] + W_LIQ * liqq
    score -= CONFLICT_PENALTY * a["n_penalty"]
    if xm and xm["spike"]:
        score += X_BONUS
    a["final_score"] = int(round(max(0, min(100, score))))
    a["parts"] = {"tech": a["score"], "flow": round(flowsc), "safety": round(risk["safety_score"]), "liq": round(liqq)}
    a["flow_why"], a["data_gaps"] = flow_why, gaps
    # بوابات إلزامية (مستقلة عن الدرجة)
    if risk["fatal"]:
        return False, "unsafe", risk["fatal"][0]
    if REQUIRE_SAFETY and risk["unverified"]:
        return False, "unverified", "تعذّر التحقق من: " + "، ".join(risk["unverified"])
    if a["final_score"] < MIN_FINAL_SCORE:
        return False, "low_score", f"الدرجة النهائية {a['final_score']} < {MIN_FINAL_SCORE:g}"
    return True, "ok", "اجتاز كل البوابات"


# ---------------- تيليجرام / الحالة / السجلات ----------------
def _p(name):
    os.makedirs(DATA_DIR, exist_ok=True)
    return os.path.join(DATA_DIR, name)


def tg(text):
    for attempt in range(2):
        try:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                              json={"chat_id": CHAT_ID, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=15)
            if r.status_code == 429 and attempt == 0:
                time.sleep(min(int(r.json().get("parameters", {}).get("retry_after", 3)), 60))
                continue
            if r.ok and r.json().get("ok"):
                return True
            print("خطأ تيليجرام:", r.status_code, r.text[:200])
            return False
        except Exception as e:
            print("تعذر الإرسال:", e)
            return False
    return False


def tg_document(path, caption=""):
    try:
        with open(path, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendDocument", data={"chat_id": CHAT_ID, "caption": caption[:1000]},
                              files={"document": (os.path.basename(path), f)}, timeout=60)
        return bool(r.ok and r.json().get("ok"))
    except Exception as e:
        print("تعذر إرسال الملف:", e)
        return False


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def log(path, rec):
    rec["ts"] = int(time.time())
    try:
        with open(_p(path), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        print("log error:", e)


def fmt(x):
    if x <= 0:
        return "0"
    return f"{x:.{max(2, min(12, -int(math.floor(math.log10(x))) + 3))}f}"


def usd(x):
    return f"${x / 1e6:.2f}M" if x >= 1e6 else f"${x / 1e3:.0f}K" if x >= 1e3 else f"${x:.0f}"


def message(info, a, risk, jup, sol):
    pct = lambda v: (v / a["entry"] - 1) * 100
    age = info["age_h"]
    age_s = "غير معروف" if age is None else f"{age * 60:.0f} دقيقة" if age < 2 else f"{age:.1f} ساعة" if age < 48 else f"{age / 24:.1f} يوم"
    rp = a["risk"] / a["entry"] * 100
    L = [f"🟢 <b>توصية شراء: {info['symbol']}</b> ({info['name'][:24]})",
         f"الدرجة: <b>{a['final_score']}/100</b> (فني {a['parts']['tech']} | تدفق {a['parts']['flow']} | أمان {a['parts']['safety']} | سيولة {a['parts']['liq']})",
         f"🎯 الاستراتيجية: {a['strategy']} | حالة العملة: {STATE_AR[a['state']]}",
         f"🕒 العمر: {age_s} | {info['dex']}" + (f" | 🚀 إعلانات مدفوعة {info['boosts']}" if info.get("boosts") else ""),
         f"💧 السيولة {usd(info['liq'])} | 📊 حجم 24س {usd(info['vol24'])} | القيمة السوقية {usd(info['mcap']) if info['mcap'] else 'غير متوفرة'}",
         f"📈 تغيّر 1س {info['pc1']:+.0f}% | 6س {info['pc6']:+.0f}%", "",
         f"💰 الدخول: <code>{fmt(a['entry'])}</code> $",
         f"🛑 الوقف: <code>{fmt(a['stop'])}</code> ({pct(a['stop']):.1f}%) ← المخاطرة {rp:.1f}%",
         f"🎯 الهدف 1: <code>{fmt(a['tp1'])}</code> (+{pct(a['tp1']):.1f}%) | R:R {a['rr_tp1']:.2f}" + (" ← خروج كامل" if EXIT_AT_TP1 else ""),
         f"🎯 الهدف 2: <code>{fmt(a['tp2'])}</code> (+{pct(a['tp2']):.1f}%) | R:R {a['rr_tp2']:.2f}",
         f"🎯 الهدف 3: <code>{fmt(a['tp3'])}</code> (+{pct(a['tp3']):.1f}%) | R:R {a['rr_tp3']:.2f}",
         f"📐 R:R بعد التكاليف الفعلية ({a['cost_pct']:.1f}% عبر {a['cost_source']})"]
    sz = f"📦 حجم استرشادي: {a['size_pct']:.1f}% من المحفظة (مخاطرة ≈ {a['risk_pct_actual']:.2f}%)"
    if a.get("size_usd"):
        sz += f" ≈ ${a['size_usd']:,.0f}"
    L += [sz, f"⚠️ لا تشترِ بأكثر من <b>{usd(a['max_buy_usd'])}</b> (تأثير سعري ≤ {IMPACT_MAX_PCT:g}%)"] + [f"• {x}" for x in a["size_notes"]]
    if a["resistance"]:
        L.append(f"مقاومة قريبة: {fmt(a['resistance'])}" + (f" ({a['headroom_r']:.1f}R)" if a.get("headroom_r") else ""))
    L += ["", "✅ <b>عوامل القوة:</b>"] + [f"• {x}" for x in (a["reasons"][:6] + a["flow_why"][:3] + risk["strong"][:4])]
    L += ["", "⚠️ <b>المخاطر:</b>"]
    rk = risk["warn"][:4] + a["conflicts"][:3] + [f"بيانات ناقصة: {g}" for g in a["data_gaps"][:3]]
    L += [f"• {x}" for x in rk] or ["• لا مخاطر ملحوظة بعد الفحوص (لا يعني خلوّها)"]
    L.append("• عملة ميم شديدة التقلب: قد تخسر كامل المبلغ")
    xm = a.get("x")
    if xm:
        L.append(f"🐦 X: {xm['recent']} تغريدة/ساعة ({xm['mult']:.1f}× المتوسط)" + (" ⚡" if xm["spike"] else ""))
    L += ["", f"🪙 العقد (انسخه والصقه في Phantom):", f"<code>{info['mint']}</code>",
          f"🔗 Jupiter: https://jup.ag/swap/SOL-{info['mint']}", f"📊 {info['url'] or 'https://dexscreener.com/solana/' + info['pool']}",
          f"🛡 https://rugcheck.xyz/tokens/{info['mint']}"]
    if info.get("twitter"):
        L.append(info["twitter"])
    L += ["", "⚠️ تحليل آلي وليس نصيحة مالية. تنبيهات فقط."]
    return "\n".join(L)


# ---------------- تتبع النتائج ----------------
def _r(sig, price):
    return (price - sig["entry"]) / sig["risk"]


def step(sig, h, l, c, t_ms):
    ev = []
    r1, r2 = _r(sig, sig["tp1"]), _r(sig, sig["tp2"])

    def close(res, r):
        sig.update(status="closed", result=res, r=round(r - sig.get("cost_r", 0), 3), r_gross=round(r, 3), closed_ms=int(t_ms))

    if not sig["tp1_hit"]:
        if l <= sig["stop_now"]:
            close("sl", -1.0)
            ev.append("sl")
        elif h >= sig["tp1"]:
            sig["tp1_hit"] = True
            ev.append("tp1")
            if EXIT_AT_TP1:
                close("tp1", r1)
            else:
                sig["stop_now"] = sig["entry"]
                if h >= sig["tp2"]:
                    close("tp2", 0.5 * r1 + 0.5 * r2)
                    ev.append("tp2")
    else:
        if l <= sig["stop_now"]:
            close("tp1_be", 0.5 * r1)
            ev.append("be")
        elif h >= sig["tp2"]:
            close("tp2", 0.5 * r1 + 0.5 * r2)
            ev.append("tp2")
    if sig["status"] == "open" and h >= sig.get("tp3", float("inf")) and not sig.get("tp3_hit"):
        sig["tp3_hit"] = True
    if sig["status"] == "open" and t_ms - sig["ts_ms"] > MAX_HOLD_H * 3600_000:
        rc = _r(sig, c)
        close("expired", (0.5 * r1 + 0.5 * rc) if sig["tp1_hit"] else rc)
        ev.append("expired")
    return ev


def register(info, a, now=None):
    now = now or time.time()
    sigs = _load(_p("open_signals.json"), [])
    sigs.append({"id": f"{info['mint']}:{int(now)}", "mint": info["mint"], "pool": info["pool"], "name": info["symbol"],
                 "key": a["key"], "strategy": a["strategy"], "state": a["state"], "score": a["final_score"],
                 "entry": a["entry"], "stop": a["stop"], "stop_now": a["stop"], "risk": a["risk"], "tp1": a["tp1"], "tp2": a["tp2"],
                 "tp3": a["tp3"], "cost_r": round(a.get("cost_r", 0), 4), "entry_liq": info["liq"], "ts_ms": int(now * 1000),
                 "last_ms": int(now * 1000), "status": "open", "tp1_hit": False})
    _save(_p("open_signals.json"), sigs)


# ---------------- وضع الكشّاف ----------------
def scout_ok(info):
    """مرشّح كشّاف؟ يرجع None إن صلح وإلا سبب الرفض. بلا أي تحليل فني (لا شموع كافية للعملات الحديثة)."""
    if info["price"] <= 0:
        return "no_price"
    age = info["age_h"]
    if age is None:
        return "no_age"
    if age * 60 < SCOUT_MIN_AGE_MIN or age > SCOUT_MAX_AGE_H:
        return "age"
    if info["liq"] < SCOUT_MIN_LIQ:
        return "low_liq"
    if info["vol1"] < SCOUT_MIN_VOL1:
        return "low_vol"
    if info["tx24"] < SCOUT_MIN_TX24:
        return "few_txns"
    if info["mcap"] > SCOUT_MAX_MCAP:
        return "mcap_big"
    if info["mcap"] > 0 and info["liq"] / info["mcap"] < 0.03:
        return "liq_vs_mcap"
    if info["sells1"] < 3 and info["buys1"] > 30:
        return "no_sells"
    if info["pc1"] > SCOUT_MAX_PC1:
        return "already_pumped"
    if info["pc5"] < -8:
        return "falling"
    if info["buy_ratio1"] < 1.05:
        return "weak_buy"
    return None


def scout_plan(info):
    e = info["price"]
    stop = e * (1 - SCOUT_STOP_PCT / 100)
    risk = e - stop
    return {"entry": e, "stop": stop, "risk": risk, "tp1": e * (1 + SCOUT_TP_PCT[0] / 100), "tp2": e * (1 + SCOUT_TP_PCT[1] / 100),
            "tp3": e * (1 + SCOUT_TP_PCT[2] / 100), "headroom_r": None}


def scout_message(info, a, risk, rug):
    pct = lambda v: (v / a["entry"] - 1) * 100
    age = info["age_h"]
    age_s = f"{age * 60:.0f} دقيقة" if age < 2 else f"{age:.1f} ساعة"
    L = [f"🔭 <b>عملة جديدة للمراقبة: {info['symbol']}</b> ({info['name'][:24]})",
         f"الدرجة: <b>{a['final_score']}/100</b> | وضع الكشّاف: لا تحليل فني (الشموع غير كافية)",
         f"🕒 العمر: {age_s} | {info['dex']}" + (f" | 🚀 إعلانات مدفوعة {info['boosts']}" if info.get("boosts") else ""),
         f"💧 السيولة {usd(info['liq'])} | 📊 حجم ساعة {usd(info['vol1'])} | القيمة السوقية {usd(info['mcap']) if info['mcap'] else 'غير متوفرة'}",
         f"📈 5د {info['pc5']:+.0f}% | 1س {info['pc1']:+.0f}% | شراء/بيع (ساعة): {info['buys1']}/{info['sells1']}"]
    if rug and rug.get("total_holders"):
        L.append(f"👥 الحاملون: {rug['total_holders']}" + (f" | أكبر 10 = {rug['top10']:.0f}%" if rug.get("top10") is not None else ""))
    L += ["", f"💰 سعر الدخول: <code>{fmt(a['entry'])}</code> $",
          f"🛑 الوقف: <code>{fmt(a['stop'])}</code> ({pct(a['stop']):.0f}%)",
          f"🎯 الأهداف: <code>{fmt(a['tp1'])}</code> (+{pct(a['tp1']):.0f}%) | <code>{fmt(a['tp2'])}</code> (+{pct(a['tp2']):.0f}%) | <code>{fmt(a['tp3'])}</code> (+{pct(a['tp3']):.0f}%)",
          f"📐 R:R للهدف 1 بعد التكاليف: {a['rr_tp1']:.2f} (تكلفة {a['cost_pct']:.1f}% عبر {a['cost_source']})",
          "ℹ️ مستويات بنسب ثابتة وليست من تحليل شموع (لا توجد شموع كافية).",
          f"📦 حجم استرشادي: لا يزيد عن {a['size_pct']:.1f}% من المحفظة | لا تشترِ بأكثر من <b>{usd(a['max_buy_usd'])}</b>"]
    L += ["", "✅ <b>الفحوص التي اجتازتها:</b>"] + [f"• {x}" for x in (risk["strong"][:5] + a["flow_why"][:3])]
    L += ["", "⚠️ <b>المخاطر:</b>"] + [f"• {x}" for x in (risk["warn"][:4] + [f"بيانات ناقصة: {g}" for g in a["data_gaps"][:3]])]
    L += ["• عملة حديثة جداً: أعلى درجات المخاطرة، ادخل بحجم صغير فقط"]
    L += ["", f"🪙 العقد:", f"<code>{info['mint']}</code>", f"🔗 Jupiter: https://jup.ag/swap/SOL-{info['mint']}",
          f"📊 {info['url'] or 'https://dexscreener.com/solana/' + info['pool']}", f"🛡 https://rugcheck.xyz/tokens/{info['mint']}"]
    if info.get("twitter"):
        L.append(info["twitter"])
    L += ["", "⚠️ تحليل آلي وليس نصيحة مالية. تنبيهات فقط."]
    return "\n".join(L)


def run_scout(scouts, mem, state, sol, now, stats):
    """فحص الأمان الكامل (نفس البوابات) لأحدث العملات، ثم رسالة «مراقبة» لمن يجتاز. يرجع عدد المرسَل."""
    sent = 0
    scouts = sorted(scouts, key=rank_key, reverse=True)[:SCOUT_MAX_ANALYZE]
    for info in scouts:
        if sent >= SCOUT_MAX_SEND or time.time() > DEADLINE[0] + 120:
            break
        m = info["mint"]
        try:
            try:
                rug = oc.rugcheck(m)
                mem.add(m, now, holders=rug.get("total_holders"))
            except Exception as e:
                rug = None
                print(f"scout rugcheck {info['symbol']}: {type(e).__name__}")
            try:
                auth = oc.mint_info(m)
            except Exception:
                auth = None
            try:
                jup = oc.jupiter_roundtrip(m, TRADE_USD)
            except Exception as e:
                jup = {"ok": False, "error": type(e).__name__}
            risk = oc.assess_risk(info, auth, rug, jup, None, info.get("liq_chg60"), info.get("holders_chg"))
            fs, gaps, why = oc.flow_score(info, info.get("liq_chg60"), info.get("holders_chg"), None, None)
            lq = oc.liquidity_quality(info, risk["roundtrip_loss"])
            score = 0.5 * fs + 0.3 * risk["safety_score"] + 0.2 * lq
            a = {**scout_plan(info), "key": "scout", "strategy": "كشّاف عملة جديدة", "state": "NEW", "score": 0, "n_penalty": 0,
                 "reasons": [], "conflicts": [], "resistance": None, "final_score": int(round(score)), "flow_why": why, "data_gaps": gaps}
            rec = {"mint": m, "symbol": info["symbol"], "key": "scout", "final": a["final_score"], "fatal": risk["fatal"][:3],
                   "unverified": risk["unverified"], "age_h": info["age_h"], "liq": info["liq"]}
            code = reason = None
            if risk["fatal"]:
                code, reason = "unsafe", risk["fatal"][0]
            elif risk["unverified"]:
                code, reason = "unverified", "تعذّر التحقق من: " + "، ".join(risk["unverified"])
            elif a["final_score"] < SCOUT_MIN_SCORE:
                code, reason = "low_score", f"الدرجة {a['final_score']} < {SCOUT_MIN_SCORE:g}"
            else:
                ok, code2, reason2 = finalize(a, info, risk, jup, sol["level"])
                if not ok:
                    code, reason = code2, reason2
            if code:
                stats["scout_" + code] += 1
                log("decisions.jsonl", {**rec, "status": "scout_rejected_" + code, "reason": reason})
                continue
            a["size_pct"] = min(a["size_pct"], SCOUT_MAX_POS_PCT)
            if not tg(scout_message(info, a, risk, rug)):
                stats["telegram_fail"] += 1
                continue
            log("decisions.jsonl", {**rec, "status": "scout_sent", "reason": "اجتاز كل بوابات الأمان"})
            state["scout:" + m] = now
            _save(_p("sent.json"), state)
            sent += 1
            if TRACK_OUTCOMES:
                register(info, a)
        except Exception as e:
            print(f"scout {info['symbol']}: {e}")
    return sent


MSG = {"tp1": "🎯 الهدف 1 تحقق", "tp2": "🏆 الهدف 2 تحقق", "sl": "🛑 ضُرب وقف الخسارة", "be": "↩️ رجع للدخول بعد الهدف 1",
       "expired": "⌛ انتهت مدة المتابعة (24 ساعة)"}


def post_mortem(sig, now_info):
    """سبب الفشل التقريبي لتوصية ضُرب وقفها (يُسجَّل لتحسين البوت)."""
    bars = (sig["closed_ms"] - sig["ts_ms"]) / 300_000
    if now_info and now_info["liq"] < 0.5 * sig.get("entry_liq", 0):
        return "liquidity_pull"
    if now_info and now_info["price"] < sig["entry"] * 0.5:
        return "rug_dump"
    if bars <= 6:
        return "fast_reversal"
    if bars >= 36:
        return "slow_bleed"
    return "normal_stop"


def update_outcomes(fetch=None, notify=None):
    fetch = fetch or fetch_candles
    sigs = _load(_p("open_signals.json"), [])
    keep, closed = [], 0
    for sig in sigs:
        try:
            df = fetch(sig["pool"])
            events = []
            if df is not None:
                for t, h, l, c in zip(df["t"].values, df["high"].values, df["low"].values, df["close"].values):
                    t = int(t)
                    if t + 300_000 <= sig["last_ms"] or t < sig["ts_ms"] - 300_000:
                        continue
                    events += step(sig, float(h), float(l), float(c), t)
                    sig["last_ms"] = t + 300_000
                    if sig["status"] == "closed":
                        break
            if sig["status"] == "closed" and sig["result"] == "sl":
                try:
                    sig["cause"] = post_mortem(sig, fetch_pairs([sig["mint"]]).get(sig["mint"]))
                except Exception:
                    sig["cause"] = post_mortem(sig, None)
            if notify:
                for e in events:
                    if e in MSG:
                        extra = f" | R = {sig['r']}" + (f" | السبب: {sig.get('cause')}" if sig.get("cause") else "") if sig["status"] == "closed" else ""
                        notify(f"{MSG[e]}\n{sig['name']} | {sig['strategy']}{extra}")
        except Exception as e:
            print(f"outcome {sig.get('id')}: {e}")
        if sig["status"] == "closed":
            closed += 1
            with open(_p("outcomes.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(sig, ensure_ascii=False) + "\n")
        else:
            keep.append(sig)
    _save(_p("open_signals.json"), keep)
    return closed


def perf_stats(rows):
    """مقاييس الأداء: نسبة TP1، نجاح/خسارة، متوسط الربح والخسارة، التوقّع، معامل الربح، أكبر تراجع (بوحدات R)."""
    if not rows:
        return None
    rows = sorted(rows, key=lambda r: r.get("closed_ms", 0))
    rs = [float(r["r"]) for r in rows]
    wins, losses = [x for x in rs if x > 0], [x for x in rs if x < 0]
    eq, peak, dd = 0.0, 0.0, 0.0
    for x in rs:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    n = len(rows)
    return {"n": n, "tp1_rate": sum(r["result"] in ("tp1", "tp2", "tp1_be") for r in rows) / n,
            "win_rate": len(wins) / n, "loss_rate": len(losses) / n, "avg_win": float(np.mean(wins)) if wins else 0.0,
            "avg_loss": float(np.mean(losses)) if losses else 0.0, "expectancy": float(np.mean(rs)),
            "profit_factor": (sum(wins) / abs(sum(losses))) if losses else float("inf"), "max_dd_r": dd, "total_r": sum(rs)}


def stats_line(name, s):
    return (f"{name}: n={s['n']} | TP1 {s['tp1_rate']:.0%} | ربح {s['win_rate']:.0%}/خسارة {s['loss_rate']:.0%} | "
            f"متوسط الربح {s['avg_win']:+.2f}R / الخسارة {s['avg_loss']:+.2f}R | توقّع {s['expectancy']:+.2f}R | "
            f"PF {s['profit_factor']:.2f} | أكبر تراجع {s['max_dd_r']:.1f}R")


def summary_text():
    rows = []
    try:
        with open(_p("outcomes.jsonl"), encoding="utf-8") as f:
            rows = [json.loads(x) for x in f if x.strip()]
    except Exception:
        pass
    if not rows:
        return "لا توجد نتائج مغلقة بعد"
    out = [stats_line("الكل", perf_stats(rows))]
    for fld, title in (("key", "الاستراتيجية"), ("state", "حالة العملة")):
        grp = collections.defaultdict(list)
        for r in rows:
            grp[r.get(fld, "?")].append(r)
        out += [f"— حسب {title}:"] + [stats_line("  " + k, perf_stats(v)) for k, v in sorted(grp.items())]
    causes = collections.Counter(r.get("cause") for r in rows if r.get("cause"))
    if causes:
        out.append("— أسباب الخسائر: " + " | ".join(f"{k}:{v}" for k, v in causes.most_common()))
    return "\n".join(out)


def daily_report(state, now):
    if not DAILY_REPORT:
        return
    if now - state.setdefault("_last_report", now) < 86400:
        return
    import zipfile
    z = _p("logs.zip")
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in ("decisions.jsonl", "outcomes.jsonl", "open_signals.json"):
            if os.path.exists(_p(name)):
                zf.write(_p(name), name)
    if tg("📊 <b>تقرير يومي — بوت سولانا</b>\n" + summary_text()):
        tg_document(z, "السجلات (decisions / outcomes)")
        state["_last_report"] = now


# ---------------- الدورة الرئيسية ----------------
DEADLINE = [float("inf")]


def _work(info):
    if time.time() > DEADLINE[0]:
        raise TimeoutError("تجاوز ميزانية الدورة")
    return info, fetch_candles(info["pool"])


def tg_check():
    """فحص تيليجرام في بداية كل تشغيل: يطبع سبب الفشل بوضوح (دون طباعة التوكن)، ويرسل رسالة اختبار إن TG_TEST=1."""
    if not TOKEN or not CHAT_ID:
        print("❌ تيليجرام: SOL_TELEGRAM_TOKEN أو SOL_TELEGRAM_CHAT_ID فارغ")
        return False
    tk = TOKEN.strip()
    if tk != TOKEN or tk.lower().startswith("bot") or ":" not in tk:
        print("❌ تيليجرام: شكل التوكن خاطئ (يجب أن يكون مثل 123456789:ABC... بلا كلمة bot وبلا مسافات أو أسطر)")
        return False
    try:
        r = requests.get(f"https://api.telegram.org/bot{tk}/getMe", timeout=15)
        if not (r.ok and r.json().get("ok")):
            print(f"❌ تيليجرام getMe: {r.status_code} — التوكن غير صالح (انسخه من BotFather من جديد)")
            return False
        print("✅ تيليجرام: التوكن صالح — البوت @" + str(r.json()["result"].get("username")))
    except Exception as e:
        print("تيليجرام getMe تعذّر:", type(e).__name__)
        return False
    if _b("TG_TEST", False):
        ok = tg("✅ اختبار: بوت سولانا متصل ويرسل إلى هذه المحادثة.")
        print("اختبار الإرسال:", "نجح" if ok else "فشل (راجع SOL_TELEGRAM_CHAT_ID، وتأكد أنك ضغطت Start على البوت)")
        return ok
    return True


def scan_once():
    t0 = time.time()
    now = t0
    if TRACK_OUTCOMES:
        try:
            n = update_outcomes(notify=tg if OUTCOME_ALERTS else None)
            if n:
                print(f"نتائج جديدة: {n}\n{summary_text()}")
        except Exception as e:
            print("outcomes error:", e)
    tg_check()
    sol = sol_context()
    print(f"SOL 1س {sol['pc1']:+.1f}% | 6س {sol['pc6']:+.1f}% | الحالة: {sol['level']}")
    if sol["level"] == "crash":
        print("انهيار حاد في SOL: إيقاف كل التوصيات في هذه الدورة")
        return 0
    state = _load(_p("sent.json"), {})
    try:
        daily_report(state, now)
    except Exception as e:
        print("daily report error:", e)
    _save(_p("sent.json"), state)
    mints, src = discover()
    pairs = fetch_pairs(mints)
    mem = oc.Memory(_p("memory.json"))
    stats, cands, scouts = collections.Counter(), [], []
    for m, info in pairs.items():
        why = prefilter(info)
        if why:
            stats[why] += 1
        if SCOUT and scout_ok(info) is None and now - state.get("scout:" + m, 0) >= SCOUT_COOLDOWN_H * 3600 \
                and now - state.get(m, 0) >= COOLDOWN_H * 3600:
            mem.add(m, now, liq=info["liq"], price=info["price"], vol1=info["vol1"])
            info["liq_chg60"] = mem.change_pct(m, "liq", 60, now)
            info["holders_chg"] = mem.change_pct(m, "holders", 60, now)
            scouts.append(info)
        if why:
            continue
        mem.add(m, now, liq=info["liq"], price=info["price"], vol1=info["vol1"])
        info["liq_chg60"] = mem.change_pct(m, "liq", 60, now)
        info["holders_chg"] = mem.change_pct(m, "holders", 60, now)
        if now - state.get(m, 0) < COOLDOWN_H * 3600:
            stats["cooldown"] += 1
            continue
        cands.append(info)
    cands.sort(key=rank_key, reverse=True)
    cands = cands[:MAX_ANALYZE]
    print(f"اكتشاف: {len(mints)} عنوان {dict(src)} | أزواج {len(pairs)} | بعد الفلتر {len(cands)}")

    rug_cache = {}

    def get_rug(m):
        if m not in rug_cache:
            try:
                rug_cache[m] = oc.rugcheck(m)
                with _mem_lock:
                    mem.add(m, now, holders=rug_cache[m].get("total_holders"))
            except Exception as e:
                rug_cache[m] = None
                print(f"rugcheck {m[:6]}: {type(e).__name__}")
        return rug_cache[m]

    DEADLINE[0] = time.time() + SCAN_BUDGET_S
    work = {}
    with ThreadPoolExecutor(max_workers=max(1, MAX_WORKERS)) as ex:
        futs = {ex.submit(_work, i): i for i in cands}
        for f in as_completed(futs):
            i = futs[f]
            try:
                info, df = f.result()
            except Exception as e:
                print(f"{i['symbol']}: {e}")
                continue
            if df is not None:
                work[info["mint"]] = (info, df)
    # تسجيل أعداد الحاملين لأعلى العملات (لحساب النمو عبر الدورات)
    for info in cands[:HOLDER_TRACK]:
        if info["mint"] in work:
            get_rug(info["mint"])
            info["holders_chg"] = mem.change_pct(info["mint"], "holders", 60, now)

    # المرحلة 1: تحليل فني
    tech = {}
    for m, (info, df) in work.items():
        try:
            a = analyze(df, info, sol=sol)
        except Exception as e:
            print(f"analyze {info['symbol']}: {e}")
            continue
        if a:
            tech[m] = a
        else:
            stats["no_setup"] += 1
    if _b("DIAG", False):
        for m in [i["mint"] for i in cands if i["mint"] in work][:3]:
            info = work[m][0]
            try:
                rug = oc.rugcheck(m)
            except Exception as e:
                rug = None
                print(f"DIAG {info['symbol']}: RugCheck فشل ({type(e).__name__})")
            try:
                auth = oc.mint_info(m)
            except Exception as e:
                auth = None
                print(f"DIAG {info['symbol']}: RPC فشل ({type(e).__name__})")
            try:
                jup = oc.jupiter_roundtrip(m, TRADE_USD)
            except Exception as e:
                jup = {"ok": False, "error": type(e).__name__}
            rk = oc.assess_risk(info, auth, rug, jup, None, info.get("liq_chg60"), info.get("holders_chg"))
            print(f"DIAG {info['symbol']}: rug={'نعم' if rug else 'لا'} holders={'نعم' if rug and rug.get('has_holders') else 'لا'} "
                  f"auth={'نعم' if auth else 'لا'} jup={'ok' if jup.get('ok') else jup.get('error') or ('no_route' if jup.get('no_route') else '?')} "
                  f"loss={rk['roundtrip_loss']} fatal={rk['fatal'][:1]} unverified={rk['unverified']}")
    # المرحلة 2: صفقات الحوض (ميزانية Helius) لأقوى المرشحين + أعلى العملات نشاطاً (لاستراتيجية المحافظ الكبيرة)
    flows = {}
    if oc.HELIUS_KEY and HELIUS_MAX_CALLS > 0:
        order = sorted([m for m, a in tech.items() if not a.get("reject")], key=lambda m: -tech[m]["score"])
        order += [i["mint"] for i in cands if i["mint"] in work and i["mint"] not in order]
        for m in order[:HELIUS_MAX_CALLS]:
            info, df = work[m]
            rug = get_rug(m)
            try:
                txs = oc.fetch_swaps(info["pool"])
                flows[m] = oc.parse_swaps(txs, m, info["price"], info["liq"], creator=(rug or {}).get("creator"),
                                          insiders=(rug or {}).get("insider_owners") or ())
            except Exception as e:
                print(f"helius {info['symbol']}: {type(e).__name__}")
            if m in flows:
                a2 = analyze(df, info, flow=flows[m], sol=sol)
                if a2 and (not tech.get(m) or tech[m].get("reject") or (not a2.get("reject") and a2["score"] > tech[m]["score"])):
                    tech[m] = a2
    found = []
    for m, a in tech.items():
        info = work[m][0]
        if a.get("reject"):
            stats[a["reject"]] += 1
            log("decisions.jsonl", {"mint": m, "symbol": info["symbol"], "status": "rejected_" + a["reject"], "reason": a["reason"],
                                    "key": a["key"], "state": a.get("state"), "score": a["score"]})
        else:
            found.append((info, a))
    found.sort(key=lambda z: -z[1]["score"])

    sent = 0
    for info, a in found:
        m = info["mint"]
        try:
            flow = flows.get(m)
            rug = get_rug(m)
            try:
                auth = oc.mint_info(m)
            except Exception as e:
                auth = None
                print(f"RPC {info['symbol']}: {type(e).__name__} (نعتمد على RugCheck)")
            try:
                jup = oc.jupiter_roundtrip(m, TRADE_USD)
            except Exception as e:
                jup = {"ok": False, "error": type(e).__name__}
            xm = x_mentions(info)
            if xm:
                a["x"] = xm
            risk = oc.assess_risk(info, auth, rug, jup, flow, info.get("liq_chg60"), info.get("holders_chg"))
            fs, gaps, why = oc.flow_score(info, info.get("liq_chg60"), info.get("holders_chg"), flow, xm)
            lq = oc.liquidity_quality(info, risk["roundtrip_loss"])
            ok, code, reason = decide(info, a, risk, fs, gaps, why, lq, xm)
            if ok:
                ok, code, reason = finalize(a, info, risk, jup, sol["level"])
            rec = {"mint": m, "symbol": info["symbol"], "key": a["key"], "state": a["state"], "tech": a["score"],
                   "final": a.get("final_score"), "parts": a.get("parts"), "fatal": risk["fatal"][:3], "unverified": risk["unverified"],
                   "conflicts": a["conflicts"], "age_h": info["age_h"], "liq": info["liq"]}
            if not ok:
                stats[code] += 1
                log("decisions.jsonl", {**rec, "status": "rejected_" + code, "reason": reason})
                continue
            if not tg(message(info, a, risk, jup, sol)):
                stats["telegram_fail"] += 1
                log("decisions.jsonl", {**rec, "status": "telegram_fail", "reason": "فشل الإرسال"})
                continue
            log("decisions.jsonl", {**rec, "status": "sent", "rr1": a["rr1"], "reason": reason})
            state[m] = now
            _save(_p("sent.json"), state)
            sent += 1
            if TRACK_OUTCOMES:
                register(info, a)
        except Exception as e:
            print(f"{info['symbol']}: {e}")
            traceback.print_exc()
    if SCOUT and scouts:
        try:
            n_sc = run_scout([i for i in scouts if time.time() - state.get(i["mint"], 0) > 60], mem, state, sol, now, stats)
            sent += n_sc
            print(f"الكشّاف: {len(scouts)} مرشحة، أُرسل {n_sc}")
        except Exception as e:
            print("scout error:", e)
    try:
        mem.save()
    except Exception as e:
        print("memory save:", e)
    rej = " | ".join(f"{k}:{v}" for k, v in stats.most_common()) or "لا شيء"
    print(f"انتهى المسح: {len(pairs)} عملة، {sent} توصية، مستبعد ({rej}) خلال {time.time() - t0:.0f}ث")
    return sent


if __name__ == "__main__":
    if "--report" in sys.argv:
        raise SystemExit(summary_text())
    if not TOKEN or not CHAT_ID:
        raise SystemExit("ضع SOL_TELEGRAM_TOKEN و SOL_TELEGRAM_CHAT_ID في متغيرات البيئة (بوت تيليجرام جديد منفصل)")
    while True:
        start = time.time()
        try:
            scan_once()
        except Exception:
            traceback.print_exc()
        if "--once" in sys.argv:
            break
        time.sleep(max(30, SCAN_EVERY - (time.time() - start)))
