"""
Solana new-coin signal scanner (عملات Phantom / DEX)  ->  Telegram        (تنبيهات فقط، لا ينفذ صفقات)
بوت مستقل تماماً عن بوت باينس: توكن تيليجرام خاص، ملفات حالة خاصة (مجلد sol_data).

المصادر (كلها مجانية بدون مفاتيح):
  اكتشاف:  DexScreener (profiles / boosts) + GeckoTerminal (new_pools / trending_pools)
  بيانات:  DexScreener (سيولة، حجم، عدد الصفقات، عمر الزوج) + GeckoTerminal (شموع 5 دقائق)
  أمان:    Solana RPC (صلاحية الـ mint والـ freeze) + RugCheck (مخاطر العقد)

Run:  pip install requests pandas numpy
      export SOL_TELEGRAM_TOKEN=xxx SOL_TELEGRAM_CHAT_ID=yyy
      python solana_bot.py            # حلقة مستمرة كل SCAN_EVERY ثانية
      python solana_bot.py --once     # دورة واحدة (لـ GitHub Actions / cron)
      python solana_bot.py --report   # إحصاء نتائج الإشارات (TP1/TP2/SL)
متغيرات اختيارية: MAX_AGE_H=72 (0 = بدون حد عمر) MIN_LIQ=20000 MIN_VOL24=50000 MIN_SCORE=70
      PORTFOLIO_USD=1000 RISK_PCT=1 EXIT_AT_TP1=1 SOL_RPC=https://... MAX_WORKERS=6
"""
import os, sys, time, json, math, traceback, threading, collections
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import numpy as np
import pandas as pd
from requests.adapters import HTTPAdapter


def _f(name, default):
    try:
        return float(os.getenv(name, default) or default)
    except ValueError:
        return float(default)


# ---------------- الإعدادات ----------------
TOKEN = os.getenv("SOL_TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("SOL_TELEGRAM_CHAT_ID", "")
DATA_DIR = os.getenv("SOL_DATA_DIR", "sol_data")
SCAN_EVERY = int(_f("SCAN_EVERY", 300))
MAX_WORKERS = int(_f("MAX_WORKERS", 6))
MAX_ANALYZE = int(_f("MAX_ANALYZE", 40))      # أقصى عدد عملات تُجلب شموعها في الدورة (حد GeckoTerminal ~30 طلب/دقيقة)

# فلتر الاكتشاف (قبل جلب الشموع)
MAX_AGE_H = _f("MAX_AGE_H", 72)               # الفلتر الرئيسي «عملات جديدة». 0 = كل الأعمار
MIN_AGE_MIN = _f("MIN_AGE_MIN", 45)           # أصغر عمر: أول دقائق الإطلاق فخاخ وتلاعب
MIN_LIQ = _f("MIN_LIQ", 20_000)               # سيولة الزوج بالدولار
MIN_VOL24 = _f("MIN_VOL24", 50_000)
MIN_LIQ_MCAP = _f("MIN_LIQ_MCAP", 0.04)       # سيولة/قيمة سوقية: أقل منها = سعر سهل التلاعب
MIN_TXNS24 = _f("MIN_TXNS24", 200)
MAX_MCAP = _f("MAX_MCAP", 300_000_000)
QUOTES = {"SOL", "WSOL", "USDC", "USDT"}

# الإشارة والمخاطرة
MIN_SCORE = _f("MIN_SCORE", 70)
MIN_BARS = 48                                  # 4 ساعات من شموع 5m (العملات الحديثة قصيرة التاريخ)
MIN_RISK_PCT, MAX_RISK_PCT = 0.02, 0.15        # أضيق/أوسع وقف كنسبة من الدخول
TP1_R, TP2_R = _f("TP1_R", 1.2), _f("TP2_R", 2.5)
HEADROOM_MIN_R = _f("HEADROOM_MIN_R", 0.6)     # أقل مسافة للمقاومة بوحدات المخاطرة
MIN_REAL_RR1 = _f("MIN_REAL_RR1", 0.8)         # أقل R:R فعلي للهدف 1 بعد الرسوم والانزلاق
FEE_SIDE_PCT = _f("FEE_SIDE_PCT", 0.35)        # رسوم DEX + أولوية لكل اتجاه (%)
TRADE_USD = _f("TRADE_USD", 100)               # مبلغ الصفقة المفترض لحساب الانزلاق عند عدم ضبط PORTFOLIO_USD
IMPACT_MAX_PCT = _f("IMPACT_MAX_PCT", 1.5)     # أقصى تأثير سعري مسموح لمبلغ الشراء
RISK_PCT = _f("RISK_PCT", 1.0)
MAX_POS_PCT = _f("MAX_POS_PCT", 5.0)           # سقف المركز كنسبة من المحفظة (عملات عالية المخاطر)
PORTFOLIO_USD = _f("PORTFOLIO_USD", 0)
COOLDOWN_H = _f("COOLDOWN_H", 6)
EXIT_AT_TP1 = os.getenv("EXIT_AT_TP1", "1") == "1"   # 1 = الخروج الكامل عند الهدف 1 (يطابق أسلوبك)؛ 0 = نصف المركز ثم وقف تعادل
TRACK_OUTCOMES = os.getenv("TRACK_OUTCOMES", "1") == "1"
OUTCOME_ALERTS = os.getenv("OUTCOME_ALERTS", "1") == "1"
MAX_HOLD_H = 24
SCAN_BUDGET_S = _f("SCAN_BUDGET_S", 420)      # أقصى زمن لتحليل الشموع في الدورة (يحمي من مهلة GitHub Actions)
DAILY_REPORT = os.getenv("DAILY_REPORT", "1") == "1"   # ملخص النتائج + zip السجلات إلى تيليجرام كل 24 ساعة

# الأمان
RPC_URL = os.getenv("SOL_RPC", "https://api.mainnet-beta.solana.com")
CHECK_AUTHORITIES = os.getenv("CHECK_AUTHORITIES", "1") == "1"
LP_FATAL = os.getenv("LP_FATAL", "0") == "1"   # 1 = رفض إذا كانت السيولة غير مقفلة/محروقة (<30%)
REQUIRE_SAFETY = os.getenv("REQUIRE_SAFETY", "0") == "1"   # 1 = رفض إذا تعذر الفحص تماماً (الافتراضي: إرسال بنصف الحجم مع تحذير)
FATAL_WORDS = ("honeypot", "rugged", "freeze authority", "mint authority")

DEX = "https://api.dexscreener.com"
GECKO = "https://api.geckoterminal.com/api/v2"
RUG = "https://api.rugcheck.xyz/v1"

STRAT_LABEL = {"fresh_breakout": "اختراق عملة جديدة بحجم",
               "pullback_continuation": "تصحيح صحي بعد انفجار",
               "squeeze_breakout": "انفجار الانضغاط"}

S = requests.Session()
S.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=32))


class Limiter:
    def __init__(self, rps):
        self.gap, self.nxt, self.lock = (1.0 / rps if rps > 0 else 0.0), 0.0, threading.Lock()

    def wait(self):
        if not self.gap:
            return
        with self.lock:
            now = time.time()
            w = self.nxt - now
            self.nxt = max(now, self.nxt) + self.gap
        if w > 0:
            time.sleep(w)


LIM = {"dex": Limiter(4), "gecko": Limiter(_f("GECKO_RPS", 0.45)), "rug": Limiter(2), "rpc": Limiter(5)}


def get(url, host, params=None, tries=3):
    for i in range(tries):
        try:
            LIM[host].wait()
            r = S.get(url, params=params, timeout=15)
            if r.status_code == 429:
                try:
                    wait = float(r.headers.get("Retry-After", 2 ** (i + 2)))
                except ValueError:
                    wait = 2 ** (i + 2)
                wait = min(wait, 60)
                with LIM[host].lock:                       # أوقف كل الخيوط على هذا المضيف، لا هذا الخيط وحده
                    LIM[host].nxt = max(LIM[host].nxt, time.time() + wait)
                continue
            if r.status_code >= 500:
                time.sleep(2 ** i)
                continue
            r.raise_for_status()
            return r.json()
        except (requests.ConnectionError, requests.Timeout):
            if i == tries - 1:
                raise
            time.sleep(2 ** i)
    raise RuntimeError(f"فشل الطلب: {url}")


# ---------------- الاكتشاف ----------------
def discover():
    """قائمة عناوين mint مرشحة من عدة مصادر (مع إزالة التكرار)."""
    mints, src = collections.OrderedDict(), collections.Counter()

    def add(m, s):
        if m and m not in mints:
            mints[m] = s
            src[s] += 1

    for path, tag in (("/token-profiles/latest/v1", "profiles"), ("/token-boosts/latest/v1", "boosts"),
                      ("/token-boosts/top/v1", "top_boosts")):
        try:
            for it in get(DEX + path, "dex"):
                if it.get("chainId") == "solana":
                    add(it.get("tokenAddress"), tag)
        except Exception as e:
            print(f"discover {tag}: {e}")
    for path, tag in (("/networks/solana/new_pools?page=1", "new_pools"), ("/networks/solana/new_pools?page=2", "new_pools"),
                      ("/networks/solana/trending_pools?duration=1h", "trending")):
        try:
            for p in get(GECKO + path, "gecko")["data"]:
                tid = p["relationships"]["base_token"]["data"]["id"]          # "solana_<mint>"
                add(tid.split("_", 1)[1], tag)
        except Exception as e:
            print(f"discover {tag}: {e}")
    return list(mints), src


def fetch_pairs(mints):
    """DexScreener: أفضل زوج (أعلى سيولة) لكل mint. 30 عنوان في الطلب."""
    best = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            pairs = get(f"{DEX}/latest/dex/tokens/{','.join(chunk)}", "dex").get("pairs") or []
        except Exception as e:
            print("pairs error:", e)
            continue
        for p in pairs:
            if p.get("chainId") != "solana":
                continue
            q = (p.get("quoteToken") or {}).get("symbol", "").upper()
            if q not in QUOTES:
                continue
            m = p["baseToken"]["address"]
            liq = float((p.get("liquidity") or {}).get("usd") or 0)
            if m not in best or liq > best[m]["liq"]:
                best[m] = parse_pair(p, liq)
    return best


def parse_pair(p, liq):
    tx, vol, pc = p.get("txns") or {}, p.get("volume") or {}, p.get("priceChange") or {}
    b1, s1 = (tx.get("h1") or {}).get("buys", 0), (tx.get("h1") or {}).get("sells", 0)
    b5, s5 = (tx.get("m5") or {}).get("buys", 0), (tx.get("m5") or {}).get("sells", 0)
    created = p.get("pairCreatedAt")
    return {"mint": p["baseToken"]["address"], "symbol": p["baseToken"].get("symbol", "?"),
            "name": p["baseToken"].get("name", ""), "pool": p["pairAddress"], "dex": p.get("dexId", ""),
            "price": float(p.get("priceUsd") or 0), "liq": liq,
            "vol24": float(vol.get("h24") or 0), "vol1": float(vol.get("h1") or 0), "vol5": float(vol.get("m5") or 0),
            "mcap": float(p.get("marketCap") or p.get("fdv") or 0),
            "tx24": sum(((tx.get("h24") or {}).get(k, 0) for k in ("buys", "sells"))),
            "buys1": b1, "sells1": s1, "buys5": b5, "sells5": s5,
            "buy_ratio1": b1 / max(s1, 1), "pc1": float(pc.get("h1") or 0), "pc6": float(pc.get("h6") or 0),
            "age_h": ((time.time() * 1000 - created) / 3.6e6) if created else None,
            "url": p.get("url", "")}


def prefilter(info):
    """يرجع سبب الرفض أو None. يعتمد على بيانات DexScreener فقط (بدون طلبات إضافية)."""
    if info["price"] <= 0:
        return "no_price"
    age = info["age_h"]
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
        return "no_sells"                          # شراء بلا بيع: علامة فخ (honeypot) محتملة
    return None


def rank_key(info):
    boost = 1.0 if info["pc1"] > 0 else 0.5
    return info["vol1"] * boost * min(info["buy_ratio1"], 3)


# ---------------- الشموع والمؤشرات ----------------
def to_df(rows, now=None):
    """rows: [[ts_sec, o, h, l, c, v], ...] بأي ترتيب. شموع مغلقة فقط + ملء الفجوات (لا تداول = شمعة مسطحة بحجم 0)."""
    now = now or time.time()
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).astype(float)
    df = df.drop_duplicates("ts").sort_values("ts")
    df = df[df.ts + 300 <= now]
    if len(df) < 2:
        return None
    idx = np.arange(df.ts.iloc[0], df.ts.iloc[-1] + 1, 300.0)
    df = df.set_index("ts").reindex(idx)
    df["close"] = df.close.ffill()
    for k in ("open", "high", "low"):
        df[k] = df[k].fillna(df.close)
    df["volume"] = df.volume.fillna(0.0)
    df.index.name = "ts"
    df = df.reset_index()
    df["t"] = (df.ts * 1000).astype("int64")
    return df


def fetch_candles(pool):
    j = get(f"{GECKO}/networks/solana/pools/{pool}/ohlcv/minute", "gecko",
            {"aggregate": 5, "limit": 300, "currency": "usd"})
    return to_df(j["data"]["attributes"]["ohlcv_list"])


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def atr(df, n=14):
    pc = df.close.shift(1)
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def rsi(c, n=14):
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return (100 - 100 / (1 + up / dn.replace(0, np.nan))).fillna(50)


def anchored_vwap(df, i0=0):
    tp = ((df.high + df.low + df.close) / 3).values
    v = df.volume.values
    cv, cpv = np.cumsum(v[i0:]), np.cumsum((tp * v)[i0:])
    out = np.full(len(df), np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        out[i0:] = np.where(cv > 0, cpv / cv, np.nan)
    return pd.Series(out, index=df.index).ffill()


def squeeze_on(df, n=20):
    """بولينجر داخل كلتنر = انضغاط (سلسلة منطقية)."""
    c = df.close
    ma, sd = c.rolling(n).mean(), c.rolling(n).std(ddof=0)
    a = atr(df, n)
    mid = ema(c, n)
    return ((ma + 2 * sd < mid + 1.5 * a) & (ma - 2 * sd > mid - 1.5 * a)).fillna(False), ma


def confirmed_pivot_highs(h, k=3):
    """قمم مؤكدة فقط: القمة i لا تُعتمد إلا إذا مرّت k شموع مغلقة بعدها."""
    out = []
    for i in range(k, len(h) - k):
        if h[i] >= h[i - k:i + k + 1].max() and h[i] > h[i - k:i].max():
            out.append((i, float(h[i])))
    return out


def reversal_candle(o, h, l, c):
    body = abs(c[-1] - o[-1])
    lower = min(o[-1], c[-1]) - l[-1]
    hammer = c[-1] > o[-1] and lower >= 2 * max(body, 1e-12) and (h[-1] - max(o[-1], c[-1])) <= body
    engulf = c[-2] < o[-2] and c[-1] > o[-1] and c[-1] > o[-2] and o[-1] <= c[-2]
    return bool(hammer or engulf)


# ---------------- الاستراتيجيات ----------------
def analyze(df, info, only=None, dbg=None):
    """df: شموع 5m مغلقة فقط (آخر صف = آخر شمعة مغلقة). يرجع None / {"reject"...} / خطة صفقة."""
    n = len(df)
    if df is None or n < MIN_BARS:
        return None
    c, o, h, l, v = (df[k].values for k in ("close", "open", "high", "low", "volume"))
    price = float(c[-1])
    a_s = atr(df)
    a = float(a_s.iloc[-1]) if not np.isnan(a_s.iloc[-1]) else 0.0
    if not (a > 0 and price > 0):
        return None
    e9, e21 = ema(df.close, 9), ema(df.close, 21)
    r = rsi(df.close)
    volr = (df.volume / df.volume.rolling(24, min_periods=12).mean().shift(1)).replace([np.inf, -np.inf], np.nan).fillna(1.0)
    av = anchored_vwap(df, 0)
    above_av = bool(price > av.iloc[-1])
    rev = reversal_candle(o, h, l, c)
    bp = bool(info["buy_ratio1"] >= 1.1)
    bp5 = bool(info["buys5"] >= info["sells5"])
    ph = [p for i, p in confirmed_pivot_highs(h) if p > price * 1.003 and n - i <= 150]
    resistance = min(ph) if ph else None

    cands = []

    def add(key, conds, must, stop):
        cands.append({"key": key, "score": sum(w for ok, w, _ in conds if ok),
                      "reasons": [t for ok, _, t in conds if ok],
                      "missing": [t for ok, t in must if not ok], "stop": float(stop)})

    # 1) اختراق عملة جديدة: قمة آخر 3 ساعات تُكسر بإغلاق وحجم، والكسر طازج وغير ممتد
    rng_hi = float(h[-38:-2].max())
    brk = bool(price > rng_hi * 1.002 and c[-3] <= rng_hi * 1.003)
    ext = (price - rng_hi) / a
    spike = bool(volr.iloc[-3:].max() >= 2.5)
    strong = bool(c[-1] > o[-1] and (h[-1] - l[-1]) > 0 and (h[-1] - c[-1]) <= 0.35 * (h[-1] - l[-1]))
    add("fresh_breakout",
        [(brk, 30, "اختراق قمة آخر 3 ساعات"), (spike, 20, "حجم الاختراق ×2.5 أو أكثر"),
         (strong, 10, "شمعة اختراق قوية بإغلاق قرب القمة"), (above_av, 10, "فوق AVWAP (المشترون رابحون)"),
         (bool(price > e21.iloc[-1]), 5, "فوق EMA21"), (bool(55 <= r.iloc[-1] <= 82), 10, "زخم RSI قوي غير منهار"),
         (bp, 10, f"ضغط شراء في آخر ساعة ({info['buy_ratio1']:.1f}×)"), (bp5, 5, "المشترون يتفوقون آخر 5 دقائق")],
        [(brk, "لا اختراق طازج"), (spike, "حجم الاختراق ضعيف"), (ext <= 2.5, "الاختراق ممتد (مطاردة)")],
        stop=min(float(l[-4:].min()), rng_hi - 0.8 * a) - 0.3 * a)

    # 2) تصحيح صحي بعد انفجار: دفعة ≥25% ثم تراجع 20–50% بحجم جاف وارتداد
    w = min(n, 72)
    seg_h, seg_l, seg_v = h[-w:], l[-w:], v[-w:]
    pk = int(np.argmax(seg_h[:-3]))
    if pk > 0:
        peak, sidx = float(seg_h[pk]), int(np.argmin(seg_l[:pk + 1]))
        start = float(seg_l[sidx])
        impulse = peak / start - 1 if start > 0 else 0
        retr = (peak - price) / (peak - start) if peak > start else 9
        bars_since = (w - 1) - pk
        pl = float(seg_l[pk + 1:].min())
        hold = bool(pl >= start + 0.35 * (peak - start))
        leg_v = float(seg_v[sidx:pk + 1].mean()) if pk >= sidx else 0
        dry = bool(leg_v > 0 and float(seg_v[pk + 1:].mean()) < 0.8 * leg_v)
        turn = bool(rev or (c[-1] > o[-1] and price > e9.iloc[-1]))
        add("pullback_continuation",
            [(impulse >= 0.25, 25, f"دفعة صاعدة {impulse * 100:.0f}%"), (0.2 <= retr <= 0.5, 20, f"تراجع صحي {retr * 100:.0f}% من الدفعة"),
             (hold, 15, "القاع فوق 35% من الدفعة"), (dry, 10, "حجم التصحيح جاف"), (turn, 15, "شمعة/إغلاق ارتداد"),
             (above_av or price > e21.iloc[-1], 10, "فوق AVWAP أو EMA21"), (bp5, 5, "المشترون يتفوقون آخر 5 دقائق")],
            [(impulse >= 0.25, "لا دفعة سابقة كافية"), (0.2 <= retr <= 0.5, "عمق التصحيح خارج النطاق"),
             (3 <= bars_since <= 36, "توقيت القمة غير مناسب"), (hold, "التصحيح كسر هيكل الدفعة"), (turn, "لا تأكيد ارتداد")],
            stop=pl - 0.3 * a)

    # 3) انفجار الانضغاط: BB داخل KC لفترة ثم انتهاؤه صعوداً بحجم
    on, ma = squeeze_on(df)
    prior = bool(on.iloc[-16:-3].sum() >= 6)
    fired = bool((not on.iloc[-1]) and on.iloc[-4:-1].any())
    up = bool(price > ma.iloc[-1] and price > c[-4] and price > e21.iloc[-1])
    add("squeeze_breakout",
        [(prior, 25, "انضغاط واضح قبل الانطلاق"), (fired, 25, "انتهاء الانضغاط حديثاً"), (up, 15, "الاتجاه صاعد بعد الانتهاء"),
         (bool(volr.iloc[-4:].max() >= 1.8), 15, "حجم داعم"), (above_av, 10, "فوق AVWAP"), (bp, 10, "ضغط شراء")],
        [(prior, "لا انضغاط سابق"), (fired, "لم ينطلق بعد"), (up, "الاتجاه غير صاعد")],
        stop=float(l[-16:].min()) - 0.3 * a)

    if dbg is not None:
        dbg.extend(cands)
    elig = [cd for cd in cands if not cd["missing"] and cd["score"] >= MIN_SCORE and (not only or cd["key"] in only)]
    if not elig:
        return None
    elig.sort(key=lambda x: -x["score"])
    first_rej = None
    for cd in elig:
        plan, rej = build_plan(price, cd["stop"], a, resistance)
        if plan is None:
            first_rej = first_rej or (cd, rej)
            continue
        return {"key": cd["key"], "strategy": STRAT_LABEL[cd["key"]], "score": int(cd["score"]), "reasons": cd["reasons"],
                "price": price, "resistance": resistance, "avwap": float(av.iloc[-1]), "rsi": float(r.iloc[-1]),
                "atr_pct": a / price * 100, **plan}
    cd, (code, why) = first_rej
    return {"reject": code, "reason": why, "key": cd["key"], "score": int(cd["score"])}


def build_plan(entry, stop, a, resistance):
    stop = min(stop, entry * (1 - MIN_RISK_PCT))
    risk = entry - stop
    if risk <= 0 or risk / entry > MAX_RISK_PCT:
        return None, ("stop_wide", f"الوقف بعيد ({risk / entry * 100:.1f}%)")
    headroom = None
    tp2 = entry + TP2_R * risk
    if resistance is not None:
        headroom = (resistance - entry) / risk
        if headroom < HEADROOM_MIN_R:
            return None, ("near_resistance", f"مقاومة قريبة ({headroom:.2f}R)")
        tp2 = min(tp2, resistance - 0.1 * a)
    if tp2 <= entry:
        return None, ("near_resistance", "لا مساحة للهدف")
    tp1 = min(entry + TP1_R * risk, entry + 0.6 * (tp2 - entry))
    return {"entry": entry, "stop": stop, "risk": risk, "tp1": tp1, "tp2": tp2, "headroom_r": headroom}, None


def finalize(a, info, safety):
    """تكاليف حقيقية: رسوم + تأثير سعري ناتج عن سيولة الزوج (AMM). يرجع (ok, code, reason)."""
    liq = info["liq"]
    max_buy = IMPACT_MAX_PCT / 100 * (liq / 2) / (1 - IMPACT_MAX_PCT / 100)   # أقصى شراء بتأثير ≤ الحد
    a["max_buy_usd"] = max_buy
    a["size_notes"] = []
    trade = min((PORTFOLIO_USD * MAX_POS_PCT / 100) if PORTFOLIO_USD > 0 else TRADE_USD, max_buy)
    impact = trade / (liq / 2 + trade) * 100                                 # تأثير سعري لعملية AMM بسيطة
    cost_pct = 2 * (FEE_SIDE_PCT + impact)
    cost = a["entry"] * cost_pct / 100
    risk_net = a["risk"] + cost
    a["rr1"], a["rr2"] = (a["tp1"] - a["entry"] - cost) / risk_net, (a["tp2"] - a["entry"] - cost) / risk_net
    a["cost_pct"], a["impact_pct"] = cost_pct, impact
    if a["rr1"] < MIN_REAL_RR1:
        return False, "real_rr", f"R:R الفعلي للهدف 1 = {a['rr1']:.2f} بعد التكاليف ({cost_pct:.1f}%)"
    risk_frac = risk_net / a["entry"]
    size = min(RISK_PCT / 100 / risk_frac * 100, MAX_POS_PCT)
    if not safety["verified"] or safety["warn"]:
        size *= 0.5
        a["size_notes"].append("نصف الحجم بسبب نقص/تحذيرات فحص الأمان")
    a["size_pct"] = size
    a["risk_pct_actual"] = size * risk_frac
    a["size_usd"] = PORTFOLIO_USD * size / 100 if PORTFOLIO_USD > 0 else None
    if a["size_usd"]:
        a["size_usd"] = min(a["size_usd"], max_buy)
    return True, "ok", "استوفى كل الشروط"


# ---------------- الأمان ----------------
RPC_DEAD = [False]


def check_safety(mint):
    """يرجع {verified, fatal, warn[], lp, notes[]}. أي فشل شبكي = غير مُتحقق (لا يعني آمن)."""
    res = {"verified": False, "fatal": None, "warn": [], "lp": None, "notes": []}
    got = 0
    rpc_ok = False
    if CHECK_AUTHORITIES and not RPC_DEAD[0]:
        try:
            LIM["rpc"].wait()
            r = S.post(RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                                      "params": [mint, {"encoding": "jsonParsed"}]}, timeout=12)
            val = r.json()["result"]["value"]
            inf = val["data"]["parsed"]["info"]
            got += 1
            rpc_ok = True
            if inf.get("mintAuthority"):
                res["fatal"] = "صلاحية الإصدار (mint) ما زالت مفعّلة: يمكن طباعة عملات جديدة"
            elif inf.get("freezeAuthority"):
                res["fatal"] = "صلاحية التجميد (freeze) مفعّلة: يمكن تجميد محفظتك"
            else:
                res["notes"].append("mint وfreeze ملغاة ✔")
        except Exception as e:
            RPC_DEAD[0] = True                              # RPC العام يُحجب كثيراً من عناوين GitHub: لا نعيد المحاولة في هذه الدورة
            print(f"RPC غير متاح ({type(e).__name__}): نعتمد على RugCheck للصلاحيات. ضع SOL_RPC لمزوّد خاص.")
    try:
        j = get(f"{RUG}/tokens/{mint}/report/summary", "rug")
        got += 1
        risks = j.get("risks") or []
        for rk in risks:
            nm = str(rk.get("name", ""))
            if any(w in nm.lower() for w in FATAL_WORDS) and not res["fatal"]:
                res["fatal"] = f"RugCheck: {nm}"
            elif rk.get("level") in ("danger", "warn"):
                res["warn"].append(nm)
        lp = j.get("lpLockedPct")
        if lp is not None:
            res["lp"] = float(lp)
            if res["lp"] < 30:
                if LP_FATAL and not res["fatal"]:
                    res["fatal"] = f"السيولة غير مقفلة/محروقة ({res['lp']:.0f}%)"
                else:
                    res["warn"].append(f"السيولة المقفلة {res['lp']:.0f}% فقط")
    except Exception as e:
        res["notes"].append(f"تعذر فحص RugCheck ({type(e).__name__})")
    res["verified"] = got > 0
    if got and not rpc_ok:
        res["notes"].append("الصلاحيات عبر RugCheck فقط")
    return res


# ---------------- تيليجرام / الحالة / السجلات ----------------
def _p(name):
    os.makedirs(DATA_DIR, exist_ok=True)
    return os.path.join(DATA_DIR, name)


def tg(text):
    for attempt in range(2):
        try:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                              json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                                    "disable_web_page_preview": True}, timeout=15)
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
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendDocument",
                              data={"chat_id": CHAT_ID, "caption": caption[:1000]},
                              files={"document": (os.path.basename(path), f)}, timeout=60)
        return bool(r.ok and r.json().get("ok"))
    except Exception as e:
        print("تعذر إرسال الملف:", e)
        return False


def daily_report(state, now):
    """كل 24 ساعة: ملخص النتائج + zip السجلات (لتراجعها وتعدّل البوت بناءً عليها)."""
    if not DAILY_REPORT or now - state.get("_last_report", now) < 86400:
        state.setdefault("_last_report", now)
        return
    import zipfile
    z = _p("logs.zip")
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in ("decisions.jsonl", "outcomes.jsonl", "open_signals.json"):
            if os.path.exists(_p(name)):
                zf.write(_p(name), name)
    if tg("📊 <b>تقرير يومي — بوت سولانا</b>\n" + summary_text()):
        tg_document(z, "سجلات آخر الفترة (decisions / outcomes)")
        state["_last_report"] = now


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
    d = max(2, min(12, -int(math.floor(math.log10(x))) + 3))
    return f"{x:.{d}f}"


def usd(x):
    return f"${x / 1e6:.2f}M" if x >= 1e6 else f"${x / 1e3:.0f}K" if x >= 1e3 else f"${x:.0f}"


def message(info, a, safety):
    pct = lambda v: (v / a["entry"] - 1) * 100
    age = info["age_h"]
    age_s = f"{age * 60:.0f} دقيقة" if age < 2 else f"{age:.1f} ساعة" if age < 48 else f"{age / 24:.1f} يوم"
    L = [f"🟢 <b>فرصة شراء: {info['symbol']}</b> ({info['name'][:24]})",
         f"الاستراتيجية: {a['strategy']} | النقاط: {a['score']}/100",
         f"🕒 عمر العملة: {age_s} | DEX: {info['dex']}",
         f"💧 السيولة {usd(info['liq'])} | حجم 24س {usd(info['vol24'])} | القيمة السوقية {usd(info['mcap'])}",
         f"📈 تغيّر 1س: {info['pc1']:+.0f}% | 6س: {info['pc6']:+.0f}%", "",
         f"💰 الدخول: <code>{fmt(a['entry'])}</code> $",
         f"🛑 الوقف: <code>{fmt(a['stop'])}</code> ({pct(a['stop']):.1f}%)",
         f"🎯 الهدف 1: <code>{fmt(a['tp1'])}</code> (+{pct(a['tp1']):.1f}%)" + (" ← خروج كامل" if EXIT_AT_TP1 else ""),
         f"🎯 الهدف 2: <code>{fmt(a['tp2'])}</code> (+{pct(a['tp2']):.1f}%)",
         f"📐 R:R الفعلي بعد الرسوم والانزلاق ({a['cost_pct']:.1f}%): الهدف 1 = {a['rr1']:.2f} | الهدف 2 = {a['rr2']:.2f}"]
    size = f"📦 حجم استرشادي: {a['size_pct']:.1f}% من المحفظة (مخاطرة ≈ {a['risk_pct_actual']:.2f}%)"
    if a.get("size_usd"):
        size += f" ≈ ${a['size_usd']:,.0f}"
    L.append(size)
    L.append(f"⚠️ لا تشترِ بأكثر من <b>{usd(a['max_buy_usd'])}</b> (فوقها يتجاوز تأثير السعر {IMPACT_MAX_PCT:g}%)")
    for nt in a.get("size_notes", []):
        L.append(f"• {nt}")
    if a["resistance"]:
        L.append(f"مقاومة قريبة: {fmt(a['resistance'])}" + (f" (مسافة {a['headroom_r']:.1f}R)" if a.get("headroom_r") else ""))
    L += ["", "🛡 الأمان: " + (" | ".join(safety["notes"]) if safety["notes"] else "—")]
    if not safety["verified"]:
        L.append("❗ لم يتم التحقق من العقد: افحصه يدوياً (RugCheck) قبل الشراء")
    for w in safety["warn"][:4]:
        L.append(f"⚠️ {w}")
    L += ["", "الأسباب:"] + [f"• {r}" for r in a["reasons"]]
    L += ["", "العنوان (انسخه والصقه في بحث Phantom):", f"<code>{info['mint']}</code>",
          f"https://dexscreener.com/solana/{info['pool']}", f"https://rugcheck.xyz/tokens/{info['mint']}", "",
          "⚠️ تحليل آلي وليس نصيحة مالية. عملات المِيم عالية المخاطر وقد تخسر كامل المبلغ."]
    return "\n".join(L)


# ---------------- تتبع النتائج ----------------
def _r(sig, price):
    return (price - sig["entry"]) / sig["risk"]


def step(sig, h, l, c, t_ms):
    """يعالج شمعة 5m واحدة. محافظ: الوقف أولاً عند التعارض. يرجع قائمة أحداث."""
    ev = []
    r1, r2 = _r(sig, sig["tp1"]), _r(sig, sig["tp2"])

    def close(res, r):
        sig.update(status="closed", result=res, r=round(r, 3), closed_ms=int(t_ms))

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
    if sig["status"] == "open" and t_ms - sig["ts_ms"] > MAX_HOLD_H * 3600_000:
        rc = _r(sig, c)
        close("expired", (0.5 * r1 + 0.5 * rc) if sig["tp1_hit"] else rc)
        ev.append("expired")
    return ev


def register(info, a, now=None):
    now = now or time.time()
    sigs = _load(_p("open_signals.json"), [])
    sigs.append({"id": f"{info['mint']}:{int(now)}", "mint": info["mint"], "pool": info["pool"], "name": info["symbol"],
                 "key": a["key"], "strategy": a["strategy"], "score": a["score"], "entry": a["entry"], "stop": a["stop"],
                 "stop_now": a["stop"], "risk": a["risk"], "tp1": a["tp1"], "tp2": a["tp2"], "ts_ms": int(now * 1000),
                 "last_ms": int(now * 1000), "status": "open", "tp1_hit": False})
    _save(_p("open_signals.json"), sigs)


MSG = {"tp1": "🎯 الهدف 1 تحقق", "tp2": "🏆 الهدف 2 تحقق", "sl": "🛑 ضُرب وقف الخسارة",
       "be": "↩️ رجع للدخول بعد الهدف 1", "expired": "⌛ انتهت مدة المتابعة (24 ساعة)"}


def update_outcomes(fetch=None, notify=None, now=None):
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
                        continue           # شموع انتهت قبل لحظة الإشارة أو عولجت سابقاً
                    events += step(sig, float(h), float(l), float(c), t)
                    sig["last_ms"] = t + 300_000
                    if sig["status"] == "closed":
                        break
            if notify:
                for e in events:
                    if e in MSG:
                        extra = f" | R = {sig['r']}" if sig["status"] == "closed" else ""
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


def summary_text():
    rows = []
    try:
        with open(_p("outcomes.jsonl"), encoding="utf-8") as f:
            rows = [json.loads(x) for x in f if x.strip()]
    except Exception:
        pass
    if not rows:
        return "لا توجد نتائج مغلقة بعد"
    by = collections.defaultdict(list)
    for r in rows:
        by[r["key"]].append(r)
        by["_all"].append(r)
    out = []
    for k in sorted(by, key=lambda z: (z != "_all", z)):
        v = by[k]
        n = len(v)
        out.append(f"{'الكل' if k == '_all' else k}: n={n} | نجاح(≥TP1) {sum(x['result'] in ('tp1', 'tp2', 'tp1_be') for x in v) / n:.0%}"
                   f" | SL {sum(x['result'] == 'sl' for x in v) / n:.0%} | متوسط R {sum(x['r'] for x in v) / n:+.2f}")
    return "\n".join(out)


# ---------------- الدورة الرئيسية ----------------
DEADLINE = [float("inf")]


def _work(info):
    if time.time() > DEADLINE[0]:
        raise TimeoutError("تجاوز ميزانية الدورة")
    df = fetch_candles(info["pool"])
    return info, (analyze(df, info) if df is not None else None)


def scan_once():
    t0, now = time.time(), time.time()
    if TRACK_OUTCOMES:
        try:
            n = update_outcomes(notify=tg if OUTCOME_ALERTS else None)
            if n:
                print(f"نتائج جديدة: {n}\n{summary_text()}")
        except Exception as e:
            print("outcomes error:", e)
    state = _load(_p("sent.json"), {})
    try:
        daily_report(state, now)
    except Exception as e:
        print("daily report error:", e)
    _save(_p("sent.json"), state)
    mints, src = discover()
    pairs = fetch_pairs(mints)
    stats, cands = collections.Counter(), []
    for m, info in pairs.items():
        if now - state.get(m, 0) < COOLDOWN_H * 3600:
            stats["cooldown"] += 1
            continue
        why = prefilter(info)
        if why:
            stats[why] += 1
        else:
            cands.append(info)
    cands.sort(key=rank_key, reverse=True)
    cands = cands[:MAX_ANALYZE]
    print(f"اكتشاف: {len(mints)} عنوان {dict(src)} | أزواج {len(pairs)} | بعد الفلتر {len(cands)}")

    found = []
    DEADLINE[0] = time.time() + SCAN_BUDGET_S
    with ThreadPoolExecutor(max_workers=max(1, MAX_WORKERS)) as ex:
        futs = {ex.submit(_work, i): i for i in cands}
        for f in as_completed(futs):
            i = futs[f]
            try:
                info, a = f.result()
            except Exception as e:
                print(f"{i['symbol']}: {e}")
                continue
            if not a:
                continue
            if a.get("reject"):
                stats[a["reject"]] += 1
                log("decisions.jsonl", {"mint": info["mint"], "symbol": info["symbol"], "status": "rejected_" + a["reject"],
                                        "reason": a["reason"], "key": a["key"], "score": a["score"]})
                continue
            found.append((info, a))

    found.sort(key=lambda z: -z[1]["score"])
    sent = 0
    for info, a in found:                           # الأمان والإرسال تسلسلياً للمرشحين فقط
        try:
            safety = check_safety(info["mint"])
            if safety["fatal"]:
                stats["unsafe"] += 1
                log("decisions.jsonl", {"mint": info["mint"], "symbol": info["symbol"], "status": "rejected_unsafe",
                                        "reason": safety["fatal"], "key": a["key"]})
                continue
            if REQUIRE_SAFETY and not safety["verified"]:
                stats["unverified"] += 1
                continue
            ok, code, why = finalize(a, info, safety)
            if not ok:
                stats[code] += 1
                log("decisions.jsonl", {"mint": info["mint"], "symbol": info["symbol"], "status": "rejected_" + code,
                                        "reason": why, "key": a["key"], "score": a["score"]})
                continue
            if not tg(message(info, a, safety)):
                stats["telegram_fail"] += 1
                continue
            log("decisions.jsonl", {"mint": info["mint"], "symbol": info["symbol"], "status": "sent", "key": a["key"],
                                    "score": a["score"], "rr1": a["rr1"], "age_h": info["age_h"], "liq": info["liq"]})
            state[info["mint"]] = now
            _save(_p("sent.json"), state)
            sent += 1
            if TRACK_OUTCOMES:
                register(info, a)
        except Exception as e:
            print(f"{info['symbol']}: {e}")
    rej = " | ".join(f"{k}:{v}" for k, v in stats.most_common()) or "لا شيء"
    print(f"انتهى المسح: {len(pairs)} عملة، {sent} تنبيه، مستبعد ({rej}) خلال {time.time() - t0:.0f}ث")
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
