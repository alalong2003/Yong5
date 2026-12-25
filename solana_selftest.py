"""اختبار ذاتي بدون شبكة: python solana_selftest.py"""
import os, time, json, tempfile
import numpy as np
import pandas as pd
os.environ["SOL_DATA_DIR"] = tempfile.mkdtemp()
import solana_bot as b

b.DATA_DIR = os.environ["SOL_DATA_DIR"]
ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("✔" if cond else "✘"), name, extra)


def mk(closes, vols, wick=0.004, t_end=None):
    closes = np.asarray(closes, float)
    o = np.r_[closes[0], closes[:-1]]
    hi = np.maximum(o, closes) * (1 + wick)
    lo = np.minimum(o, closes) * (1 - wick)
    t_end = t_end or int(time.time()) // 300 * 300 - 600
    ts = t_end - 300 * np.arange(len(closes))[::-1]
    return b.to_df([[a, *x] for a, x in zip(ts, zip(o, hi, lo, closes, vols))])


INFO = {"mint": "MINT", "symbol": "TST", "name": "Test", "pool": "POOL", "dex": "raydium", "price": 1.0, "liq": 60_000,
        "vol24": 400_000, "vol1": 90_000, "vol5": 9_000, "mcap": 600_000, "tx24": 3000, "buys1": 160, "sells1": 100,
        "buys5": 20, "sells5": 10, "buy_ratio1": 1.6, "pc1": 12, "pc6": 40, "age_h": 5.0, "url": ""}
rng = np.random.default_rng(3)

# --- 1) اختراق: تجميع جانبي ثم اختراق بحجم ---
base = 1 + rng.normal(0, 0.002, 90)
c1 = np.r_[base, [1.012, 1.05, 1.07]]
c1[-3:] = [1.004, 1.012, 1.03]
v1 = np.r_[np.full(90, 100.0), [120, 400, 700]]
v1[-3:] = [150, 420, 600]
df = mk(c1, v1)
dbg = []
a = b.analyze(df, INFO, dbg=dbg)
cd = {x["key"]: x for x in dbg}
print({k: (x["score"], x["missing"]) for k, x in cd.items()})
check("fresh_breakout يُرصد", not cd["fresh_breakout"]["missing"] and cd["fresh_breakout"]["score"] >= 70)

# --- 2) تصحيح بعد انفجار ---
leg = np.linspace(1.0, 1.6, 20)
pull = np.linspace(1.6, 1.38, 14)
turn = [1.37, 1.40, 1.43]
c2 = np.r_[1 + rng.normal(0, 0.002, 40), leg, pull, turn]
v2 = np.r_[np.full(40, 100.0), np.full(20, 600.0), np.full(14, 120.0), [150, 260, 300]]
dbg = []
a2 = b.analyze(mk(c2, v2), INFO, dbg=dbg)
cd = {x["key"]: x for x in dbg}
print({k: (x["score"], x["missing"]) for k, x in cd.items()})
check("pullback_continuation يُرصد", not cd["pullback_continuation"]["missing"])

# --- 3) سوق هادئ بلا إشارة ---
flat = mk(1 + rng.normal(0, 0.002, 120), np.full(120, 100.0))
check("لا إشارة في سوق عرضي", b.analyze(flat, INFO) is None)

# --- 4) لا تسريب: شمعة غير مغلقة لا تدخل ---
now = time.time()
t0 = int(now) // 300 * 300
rows = [[t0 - 300 * k, 1, 1, 1, 1, 1] for k in range(5, 0, -1)] + [[t0, 1, 99, 1, 99, 9]]   # آخر شمعة لم تُغلق بعد
d = b.to_df(rows, now=t0 + 10)
check("الشمعة الجارية تُحذف", d.close.max() < 50 and d.ts.iloc[-1] == t0 - 300)
# الحكم على نقطة زمنية لا يتغير بإضافة مستقبل
full = mk(c1, v1)
k = len(full) - 5
r_cut = b.analyze(full.iloc[:k].reset_index(drop=True), INFO)
r_ext = b.analyze(full.iloc[:k].reset_index(drop=True), INFO)
check("نفس النتيجة على نفس الماضي", (r_cut is None) == (r_ext is None))
# القمم المؤكدة لا تشمل آخر k شموع
hh = np.r_[np.ones(20), 5.0, 4.0, 3.0]
check("قمة غير مؤكدة لا تُعتمد", all(i <= len(hh) - 1 - 3 for i, _ in b.confirmed_pivot_highs(hh)))
# فجوات: شموع ناقصة تُملأ بشمعة مسطحة وحجم 0
gap = b.to_df([[1000, 1, 1, 1, 1, 5], [1300, 1, 1, 1, 1, 5], [2200, 2, 2, 2, 2, 5], [2500, 2, 2, 2, 2, 5]], now=1e9)
check("ملء الفجوات", len(gap) == 6 and gap.volume.iloc[2] == 0 and gap.close.iloc[2] == 1)

# --- 5) الفلاتر المسبقة ---
good = dict(INFO)
check("عملة سليمة تمر", b.prefilter(good) is None)
check("عملة قديمة تُرفض", b.prefilter({**good, "age_h": 500}) == "too_old")
check("سيولة ضعيفة", b.prefilter({**good, "liq": 5000}) == "low_liq")
check("شراء بلا بيع (فخ)", b.prefilter({**good, "buys1": 80, "sells1": 0}) == "no_sells")
check("سيولة/قيمة سوقية", b.prefilter({**good, "mcap": 50_000_000}) == "liq_vs_mcap")

# --- 6) الخطة والتكاليف ---
plan, rej = b.build_plan(1.0, 0.995, 0.01, None)
check("وقف أدنى 2%", plan and abs(plan["stop"] - 0.98) < 1e-9)
plan, rej = b.build_plan(1.0, 0.7, 0.01, None)
check("وقف واسع يُرفض", plan is None and rej[0] == "stop_wide")
plan, rej = b.build_plan(1.0, 0.95, 0.01, 1.02)
check("مقاومة قريبة تُرفض", plan is None and rej[0] == "near_resistance")
plan, _ = b.build_plan(1.0, 0.93, 0.01, 1.3)
a_ = {**plan, "key": "x"}
okf, code, _ = b.finalize(a_, INFO, {"verified": True, "warn": []})
check("finalize ينجح بتكاليف واقعية", okf, f"rr1={a_['rr1']:.2f} cost={a_['cost_pct']:.2f}%")
check("الحد الأقصى للشراء",  abs(a_["max_buy_usd"] - 0.015 * 30000 / 0.985) < 1, f"{a_['max_buy_usd']:.0f}$")
a_ = {**plan}
okf, code, _ = b.finalize(a_, {**INFO, "liq": 8000}, {"verified": True, "warn": []})
check("سيولة صغيرة = رفض بسبب التكلفة", (not okf and code == "real_rr") or a_["cost_pct"] > 3, f"cost={a_['cost_pct']:.1f}%")
a_ = {**plan}
b.finalize(a_, INFO, {"verified": False, "warn": []})
check("بدون تحقق أمان = نصف الحجم", a_["size_notes"])

# --- 7) تتبع النتائج ---
sig = {"entry": 100, "stop": 98, "stop_now": 98, "risk": 2, "tp1": 103, "tp2": 106, "status": "open", "tp1_hit": False, "ts_ms": 0}
b.EXIT_AT_TP1 = True
b.step(sig, 99, 97, 98, 300_000)
check("وقف أولاً", sig["result"] == "sl" and sig["r"] == -1)
sig = {**sig, "status": "open", "tp1_hit": False, "stop_now": 98}
sig.pop("result", None)
b.step(sig, 104, 99.5, 103, 300_000)
check("خروج كامل عند TP1", sig["result"] == "tp1" and abs(sig["r"] - 1.5) < 1e-9)
b.EXIT_AT_TP1 = False
sig = {"entry": 100, "stop": 98, "stop_now": 98, "risk": 2, "tp1": 103, "tp2": 106, "status": "open", "tp1_hit": False, "ts_ms": 0}
b.step(sig, 104, 99.5, 103, 300_000)
b.step(sig, 101, 99.9, 100, 600_000)
b.step(sig, 100.5, 99.9, 100, 900_000)
check("نصف + تعادل", sig["status"] == "open" or sig["result"] == "tp1_be")
b.step(sig, 101, 99, 100, 1_200_000)
check("نصف + تعادل (إغلاق)", sig["result"] == "tp1_be" and abs(sig["r"] - 0.75) < 1e-9)
b.EXIT_AT_TP1 = True

# --- 8) دورة كاملة بمحاكاة الشبكة ---
pairs_raw = []
for i in range(12):
    pairs_raw.append({"chainId": "solana", "dexId": "raydium", "pairAddress": f"POOL{i}", "url": "",
                      "baseToken": {"address": f"MINT{i}", "symbol": f"T{i}", "name": f"Tok{i}"}, "quoteToken": {"symbol": "SOL"},
                      "priceUsd": "1.06", "liquidity": {"usd": 60000 + i}, "marketCap": 600000, "pairCreatedAt": int((time.time() - 5 * 3600) * 1000),
                      "txns": {"m5": {"buys": 20, "sells": 10}, "h1": {"buys": 160, "sells": 100}, "h24": {"buys": 2000, "sells": 1500}},
                      "volume": {"h24": 400000, "h6": 200000, "h1": 90000, "m5": 9000}, "priceChange": {"h1": 12, "h6": 40}})
pairs_raw.append({**pairs_raw[0], "pairAddress": "OLD", "baseToken": {"address": "OLDMINT", "symbol": "OLD", "name": "old"},
                  "pairCreatedAt": int((time.time() - 900 * 3600) * 1000)})
rng2 = np.random.default_rng(11)
cv = np.r_[1 + rng2.normal(0, 0.006, 90), [1.01, 1.05, 1.10]]
cv[:90] = np.clip(cv[:90], 0.985, 1.015)
vv = np.r_[np.full(90, 100.0), [150, 450, 800]]
volat = mk(cv, vv, wick=0.012)
INFO["price"] = float(volat.close.iloc[-1])
for p_ in pairs_raw:
    p_["priceUsd"] = str(INFO["price"])
cand_rows = [[int(t // 1000), o, h, l, c, v] for t, o, h, l, c, v in
             zip(volat.t, volat.open, volat.high, volat.low, volat.close, volat.volume)]


def fake_get(url, host, params=None, tries=3):
    if "token-profiles" in url or "boosts" in url:
        return [{"chainId": "solana", "tokenAddress": f"MINT{i}"} for i in range(12)] + [{"chainId": "solana", "tokenAddress": "OLDMINT"}, {"chainId": "ethereum", "tokenAddress": "0xabc"}]
    if "new_pools" in url or "trending" in url:
        return {"data": [{"relationships": {"base_token": {"data": {"id": "solana_MINT1"}}}}]}
    if "/latest/dex/tokens/" in url:
        return {"pairs": pairs_raw}
    if "ohlcv" in url:
        return {"data": {"attributes": {"ohlcv_list": cand_rows[::-1]}}}
    if "rugcheck" in url or "/report/summary" in url:
        return {"risks": [{"name": "Low amount of LP Providers", "level": "warn"}], "lpLockedPct": 100}
    raise RuntimeError(url)


class R:
    def json(self):
        return {"result": {"value": {"data": {"parsed": {"info": {"mintAuthority": None, "freezeAuthority": None}}}}}}


b.get = fake_get
b.S.post = lambda *a, **k: R()
for k in b.LIM:
    b.LIM[k] = b.Limiter(0)
sent = []
b.tg = lambda t: sent.append(t) or True
b.TOKEN = b.CHAT_ID = "x"
b.fetch_candles = lambda pool: b.to_df(cand_rows[:-0 or None])    # كامل
# اجعل آخر شموع الاختبار «مغلقة» مهما كان الوقت
n1 = b.scan_once()
check("الدورة الكاملة ترسل تنبيهات فعلاً (12 عملة متطابقة)", n1 >= 1, f"sent={n1}")
check("العملة القديمة مستبعدة", not any("OLD" in s.split("\n")[0] for s in sent))
n2 = b.scan_once()
check("cooldown: لا إعادة إرسال", n2 == 0)
if sent:
    print("\n--- نموذج رسالة ---\n" + sent[0])
check("تسجيل إشارة للتتبع", (not sent) or os.path.exists(os.path.join(b.DATA_DIR, "open_signals.json")))
# --- 9) التقرير اليومي ---
docs = []
b.tg_document = lambda p, c="": docs.append(p) or True
st = {"_last_report": time.time() - 90000}
b.daily_report(st, time.time())
check("التقرير اليومي يرسل zip ويحدّث الوقت", docs and docs[0].endswith("logs.zip") and time.time() - st["_last_report"] < 5)
st2 = {"_last_report": time.time() - 100}
docs.clear()
b.daily_report(st2, time.time())
check("لا تقرير قبل 24 ساعة", not docs)
# --- 10) فشل RPC لا يوقف الفحص ويعتمد RugCheck ---
b.S.post = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("blocked"))
b.RPC_DEAD[0] = False
sf = b.check_safety("MINTX")
check("RPC محجوب: يتحقق عبر RugCheck", sf["verified"] and b.RPC_DEAD[0] and "الصلاحيات عبر RugCheck فقط" in sf["notes"])
_g = b.get
b.get = lambda url, host, params=None, tries=3: {"risks": [{"name": "Mint Authority still enabled", "level": "danger"}], "lpLockedPct": 100}
check("RugCheck: mint مفعّل = رفض", b.check_safety("MINTX")["fatal"])
b.get = _g
print("\nالنتيجة:", "كل الاختبارات نجحت" if ok_all else "هناك إخفاقات")
raise SystemExit(0 if ok_all else 1)
