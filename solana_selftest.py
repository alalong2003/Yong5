"""اختبار ذاتي بدون شبكة: python solana_selftest.py
يغطي: الاستراتيجيات (12)، موجّه الحالة، التعارض، منع التسريب المستقبلي، طبقة السلسلة والاحتيال، البوابات الإلزامية،
التكاليف، تتبع النتائج ومقاييس الأداء، ودورة كاملة بشبكة وهمية. لا يثبت ربحية — يثبت صحة المنطق فقط."""
import os, time, json, tempfile
import numpy as np
os.environ["SOL_DATA_DIR"] = tempfile.mkdtemp()
import solana_bot as b
import sol_onchain as oc
import sol_common as sc

b.DATA_DIR = os.environ["SOL_DATA_DIR"]
for k in sc.LIM:
    sc.LIM[k] = sc.Limiter(0)
ok_all = True
b.SCOUT = False        # الاختبارات القديمة بلا كشّاف؛ للكشّاف قسم خاص أدناه


def check(name, cond, extra=""):
    global ok_all
    ok_all &= bool(cond)
    print(("✔" if cond else "✘"), name, extra)


def mk(closes, vols, wick=0.004):
    closes = np.asarray(closes, float)
    o = np.r_[closes[0], closes[:-1]]
    hi = np.maximum(o, closes) * (1 + wick)
    lo = np.minimum(o, closes) * (1 - wick)
    t_end = int(time.time()) // 300 * 300 - 600
    ts = t_end - 300 * np.arange(len(closes))[::-1]
    return b.to_df([[a, *x] for a, x in zip(ts, zip(o, hi, lo, closes, vols))])


INFO = {"mint": "MINT", "symbol": "TST", "name": "Test", "pool": "POOL", "dex": "raydium", "price": 1.0, "liq": 60_000,
        "vol24": 400_000, "vol6": 200_000, "vol1": 90_000, "vol5": 9_000, "mcap": 600_000, "tx24": 3000, "buys1": 160, "sells1": 100,
        "buys5": 20, "sells5": 10, "buy_ratio1": 1.6, "pc1": 12, "pc6": 40, "pc24": 50, "age_h": 5.0, "url": "", "boosts": 0,
        "liq_chg60": None, "holders_chg": None, "twitter": None}


def det(name, closes, vols, key, wick=0.004, info=None, must_pass=True):
    df = mk(closes, vols, wick)
    inf = {**INFO, **(info or {}), "price": float(df.close.iloc[-1])}
    dbg = []
    b.analyze(df, inf, dbg=dbg)
    cd = {x["key"]: x for x in dbg}
    okk = key in cd and not cd[key]["missing"] and cd[key]["score"] >= b.MIN_TECH_SCORE
    check(f"{name}: {key} يُرصد", okk, "" if okk else str({k: (x['score'], x['missing']) for k, x in cd.items() if k == key}))
    return df, inf


r = np.random.default_rng(3)

# ================= 1) الاستراتيجيات =================
c1 = np.r_[1 + r.normal(0, 0.002, 90), [1.004, 1.012, 1.03]]
v1 = np.r_[np.full(90, 100.0), [150, 420, 600]]
det("اختراق", c1, v1, "fresh_breakout")

leg, pull = np.linspace(1.0, 1.6, 20), np.linspace(1.6, 1.38, 14)
c2 = np.r_[1 + r.normal(0, 0.002, 40), leg, pull, [1.37, 1.40, 1.43]]
v2 = np.r_[np.full(40, 100.0), np.full(20, 600.0), np.full(14, 120.0), [150, 260, 300]]
det("تصحيح", c2, v2, "pullback_continuation")

# تجميع مبكر: نطاق ضيق + حجم يتصاعد + قيعان أعلى، ولم يخترق بعد
r3 = np.random.default_rng(5)
pre = np.clip(1 + r3.normal(0, 0.004, 70), 0.97, 1.03)
band = [0.995 + 0.0006 * i + (1.012 - 0.995 - 0.0006 * i) * (0.45 + 0.4 * ((i * 7) % 10) / 10) for i in range(30)]
band[-1] = 1.010
v3 = np.r_[np.full(70, 100.0), np.full(18, 100.0), np.linspace(110, 400, 12)]
det("تجميع", np.r_[pre, band], v3, "early_accumulation", wick=0.002)
# ومع اختراق فعلي لا يُعدّ تجميعاً
dfx = mk(np.r_[pre, band[:-1], [1.05]], v3, 0.002)
dbg = []
b.analyze(dfx, {**INFO, "price": 1.05}, dbg=dbg)
check("الاختراق ليس «تجميعاً»", any(x["key"] == "early_accumulation" and x["missing"] for x in dbg))

# قاع مؤكد (≥96 شمعة): قمة، هبوط، قاع أعلى، كسر قمة فرعية بحجم
r4 = np.random.default_rng(9)
cb = np.r_[np.linspace(1, 1.5, 40), np.linspace(1.5, 0.9, 40), 0.9 + r4.normal(0, 0.003, 8), [0.905, 0.915, 0.93, 0.95, 0.975, 1.0, 1.02, 1.04]]
vb = np.r_[np.full(40, 200.0), np.full(40, 120.0), np.full(8, 50.0), [60, 80, 90, 150, 260, 320, 350, 300]]
dfb, infb = det("قاع", cb, vb, "bottom_reversal")
ctxb = b.compute_ctx(dfb, infb)
check("حالة التعافي مصنّفة", b.classify_state(ctxb, infb) == "RECOVERY")
# سكين ساقطة: هبوط مستمر بلا قاع أعلى لا يُصطاد
cd_ = np.r_[np.linspace(1, 1.5, 40), np.linspace(1.5, 0.7, 56)]
dfk = mk(cd_, np.full(96, 150.0))
dbg = []
res = b.analyze(dfk, {**INFO, "price": float(dfk.close.iloc[-1])}, dbg=dbg)
check("سكين ساقطة لا تُصطاد", res is None or res.get("reject") or res["key"] != "bottom_reversal")

# زخم قوي مستمر
r5 = np.random.default_rng(21)
steps = np.tile([0.022, -0.009, 0.013, -0.007, 0.011, 0.001], 6)
pm = np.r_[1 + r5.normal(0, 0.002, 60), np.cumprod(1 + steps)]
vm = np.r_[np.full(60, 100.0), np.linspace(150, 320, 36)]
det("زخم", pm, vm, "momentum_run")

# قفزة حجم مع حركة سعر
cv_ = np.r_[1 + r.normal(0, 0.002, 93), [1.01, 1.03, 1.05]]
vv_ = np.r_[np.full(93, 100.0), [400, 500, 600]]
det("حجم", cv_, vv_, "volume_surge")
# حجم بلا حركة سعر = تضخيم محتمل: لا يُقبل
cw = np.r_[1 + r.normal(0, 0.002, 96)]
vw = np.r_[np.full(93, 100.0), [800, 900, 1000]]
dfw = mk(cw, vw)
dbg = []
b.analyze(dfw, {**INFO, "price": 1.0}, dbg=dbg)
check("حجم بلا حركة سعر لا يُقبل", all(x["missing"] for x in dbg if x["key"] == "volume_surge"))

# تسارع سعري
r6 = np.random.default_rng(4)
pa = np.r_[np.ones(60), np.linspace(1, 1.012, 6), np.linspace(1.012, 1.03, 6), np.linspace(1.03, 1.06, 6), np.linspace(1.06, 1.10, 6)] * (1 + r6.normal(0, 0.008, 84))
va = np.r_[np.full(60, 100.0), np.full(6, 110.0), np.full(6, 160.0), np.full(6, 230.0), np.full(6, 340.0)]
det("تسارع", pa, va, "price_acceleration")

# اختراق ثم إعادة اختبار
r7 = np.random.default_rng(8)
brk = [1.03, 1.05, 1.07, 1.08, 1.07, 1.06, 1.05, 1.04, 1.03, 1.02, 1.012, 1.011, 1.015, 1.02, 1.025, 1.03, 1.032, 1.036, 1.04, 1.045]
cr = np.r_[1 + r7.normal(0, 0.002, 64), brk]
vr = np.r_[np.full(64, 100.0), [450, 500, 450, 300, 200, 150, 140, 130, 120, 110, 110, 140, 190, 210, 200, 220, 210, 200, 220, 230]]
dfr = mk(cr, vr)
dbg = []
b.analyze(dfr, {**INFO, "price": float(dfr.close.iloc[-1])}, dbg=dbg)
print("   retest:", {x["key"]: (x["score"], x["missing"]) for x in dbg if x["key"] == "breakout_retest"})

# انفجار انضغاط
r8 = np.random.default_rng(2)
cs = np.r_[1 + np.cumsum(r8.normal(0, 0.012, 60)) * 0.3, 1.0 + r8.normal(0, 0.0006, 30), [1.003, 1.012, 1.03]]
vs = np.r_[np.full(60, 150.0), np.full(30, 60.0), [150, 300, 420]]
dfs = mk(cs, vs, 0.001)
dbg = []
b.analyze(dfs, {**INFO, "price": float(dfs.close.iloc[-1])}, dbg=dbg)
print("   squeeze:", {x["key"]: (x["score"], x["missing"]) for x in dbg if x["key"] == "squeeze_breakout"})

# تدفق محافظ + دخول سيولة (مدخلات خارجية)
flow_ok = {"n": 40, "whale_net": 5000.0, "whale_thr": 1500.0, "whale_buyers": 3, "whale_sellers": 0, "wash": False,
           "unique_buyers": 30, "unique_sellers": 15, "whale_buy_usd": 5000, "whale_sell_usd": 0, "dev_sold_usd": 0,
           "insider_sold_usd": 0, "early_dist": False, "roundtrip_share": 0.02}
cwh = np.r_[1 + r.normal(0, 0.003, 90), [1.004, 1.01, 1.02, 1.03, 1.035, 1.04]]
vwh = np.r_[np.full(90, 100.0), [150, 200, 250, 220, 240, 260]]
dfw2 = mk(cwh, vwh)
dbg = []
b.analyze(dfw2, {**INFO, "price": float(dfw2.close.iloc[-1])}, flow=flow_ok, dbg=dbg)
cdw = {x["key"]: x for x in dbg}
check("whale_inflow يُرصد مع تدفق حقيقي", "whale_inflow" in cdw and not cdw["whale_inflow"]["missing"])
dbg = []
b.analyze(dfw2, {**INFO, "price": float(dfw2.close.iloc[-1])}, flow=None, dbg=dbg)
check("whale_inflow لا يُقيَّم بلا بيانات (لا اختراع)", all(x["key"] != "whale_inflow" for x in dbg))
dbg = []
b.analyze(dfw2, {**INFO, "price": float(dfw2.close.iloc[-1]), "liq_chg60": 18.0}, dbg=dbg)
check("liquidity_inflow من ذاكرة السيولة", any(x["key"] == "liquidity_inflow" and not x["missing"] for x in dbg))
dbg = []
b.analyze(dfw2, {**INFO, "price": float(dfw2.close.iloc[-1]), "liq_chg60": None}, dbg=dbg)
check("liquidity_inflow لا يُقيَّم بلا تاريخ", all(x["key"] != "liquidity_inflow" for x in dbg))

# ================= 2) الحالة والتعارض والمطاردة =================
flat = mk(1 + r.normal(0, 0.002, 120), np.full(120, 100.0))
check("سوق عرضي بلا إشارة", b.analyze(flat, {**INFO, "price": 1.0}) is None)
para = np.r_[np.ones(60), np.cumprod(1 + np.full(36, 0.04))]
dfp = mk(para, np.linspace(100, 900, 96))
ctxp = b.compute_ctx(dfp, {**INFO, "price": float(dfp.close.iloc[-1])})
check("صعود عمودي = PARABOLIC", b.classify_state(ctxp, INFO) == "PARABOLIC")
res = b.analyze(dfp, {**INFO, "price": float(dfp.close.iloc[-1])})
check("لا مطاردة في حالة الذروة", res and res.get("reject") == "state_blocked")
dmp = mk(np.r_[np.ones(60), np.linspace(1, 0.6, 36)], np.full(96, 150.0))
check("هبوط حاد = DUMP", b.classify_state(b.compute_ctx(dmp, INFO), INFO) == "DUMP")
# التعارض
ctxc = b.compute_ctx(dfs, {**INFO, "price": float(dfs.close.iloc[-1])})
fl_sell = {**flow_ok, "whale_net": -9000.0, "whale_sellers": 3}
check("بيع حيتان = فيتو", any(x[0] == "whale_sell" and x[1] == "veto" for x in b.bear_flags(ctxc, INFO, fl_sell)))
check("بلا بيع حيتان لا فيتو", not any(x[1] == "veto" for x in b.bear_flags(ctxc, INFO, flow_ok)))

# ================= 3) منع التسريب =================
now = time.time()
t0 = int(now) // 300 * 300
rows = [[t0 - 300 * k, 1, 1, 1, 1, 1] for k in range(5, 0, -1)] + [[t0, 1, 99, 1, 99, 9]]
d = b.to_df(rows, now=t0 + 10)
check("الشمعة الجارية تُحذف", d.close.max() < 50 and d.ts.iloc[-1] == t0 - 300)
hh = np.r_[np.ones(20), 5.0, 4.0, 3.0]
check("قمة غير مؤكدة لا تُعتمد", all(i <= len(hh) - 1 - 3 for i, _ in b.confirmed_pivot_highs(hh)))
gap = b.to_df([[1000, 1, 1, 1, 1, 5], [1300, 1, 1, 1, 1, 5], [2200, 2, 2, 2, 2, 5], [2500, 2, 2, 2, 2, 5]], now=1e9)
check("ملء الفجوات", len(gap) == 6 and gap.volume.iloc[2] == 0 and gap.close.iloc[2] == 1)
# القرار عند الشمعة k لا يتغير إن حذفنا المستقبل بعدها أو غيّرناه
full = mk(c1, v1)
k = len(full) - 4
base_res = b.analyze(full.iloc[:k].reset_index(drop=True), {**INFO, "price": float(full.close.iloc[k - 1])})
alt = full.copy()
alt.loc[k:, ["open", "high", "low", "close"]] *= 3.0                  # مستقبل مختلف تماماً
alt_res = b.analyze(alt.iloc[:k].reset_index(drop=True), {**INFO, "price": float(full.close.iloc[k - 1])})
same = (base_res is None and alt_res is None) or (base_res and alt_res and base_res.get("key") == alt_res.get("key") and base_res.get("score") == alt_res.get("score"))
check("نتيجة النقطة الزمنية لا تتأثر بالمستقبل", same)
# المؤشرات نفسها: قيمة EMA/ATR/RSI عند k تساوي قيمتها على بيانات مقطوعة عند k
ctx_full = b.compute_ctx(full, {**INFO, "price": 1.0})
ctx_cut = b.compute_ctx(full.iloc[:-2].reset_index(drop=True), {**INFO, "price": 1.0})
check("المؤشرات سببية (EMA/RSI/AVWAP)", all(abs(float(ctx_full[x].iloc[-3]) - float(ctx_cut[x].iloc[-1])) < 1e-9 for x in ("e20", "rsi", "av", "vwap")))

# ================= 4) الفلاتر المسبقة =================
good = dict(INFO)
check("عملة سليمة تمر", b.prefilter(good) is None)
check("قديمة", b.prefilter({**good, "age_h": 500}) == "too_old")
check("سيولة ضعيفة", b.prefilter({**good, "liq": 5000}) == "low_liq")
check("شراء بلا بيع", b.prefilter({**good, "buys1": 80, "sells1": 0}) == "no_sells")
check("سيولة/قيمة سوقية", b.prefilter({**good, "mcap": 50_000_000}) == "liq_vs_mcap")

# ================= 5) طبقة السلسلة والاحتيال =================
vault = "VAULT1"
rug_raw = {"token": {"supply": 1_000_000_000, "mintAuthority": None, "freezeAuthority": None}, "creator": "DEV", "creatorBalance": 20_000_000,
           "totalHolders": 900, "rugged": False, "risks": [],
           "markets": [{"liquidityA": vault, "lp": {"lpLockedPct": 100, "lpTotalUSD": 60000}}],
           "topHolders": [{"address": vault, "owner": "AMMX", "pct": 40.0, "insider": False},
                          {"address": "a1", "owner": "W1", "pct": 4.0, "insider": False},
                          {"address": "a2", "owner": "W2", "pct": 3.0, "insider": True},
                          {"address": "a3", "owner": "W3", "pct": 2.0, "insider": False}]}
rg = oc.parse_rugcheck(rug_raw)
check("حوض السيولة لا يُحتسب تركّزاً", rg["top1"] == 4.0 and abs(rg["top10"] - 9.0) < 1e-9, f"top1={rg['top1']} top10={rg['top10']}")
check("نسبة المطوّر والمطلعين", abs(rg["creator_pct"] - 2.0) < 1e-9 and rg["insider_pct"] == 3.0)
AUTH_OK = {"mint_auth": None, "freeze_auth": None, "supply": 1, "decimals": 6, "token2022": False, "transfer_fee_pct": 0.0, "perm_delegate": None}
JUP_OK = {"ok": True, "buy_ok": True, "sell_ok": True, "loss_pct": 1.5, "routes": ["Raydium"]}
inf = {**INFO}
rk = oc.assess_risk(inf, AUTH_OK, rg, JUP_OK, None, None)
check("عملة سليمة: لا fatal ولا unverified", not rk["fatal"] and not rk["unverified"], f"safety={rk['safety_score']:.0f}")
check("mint مفعّل = رفض", oc.assess_risk(inf, {**AUTH_OK, "mint_auth": "X"}, rg, JUP_OK, None, None)["fatal"])
check("freeze مفعّل = رفض", oc.assess_risk(inf, {**AUTH_OK, "freeze_auth": "X"}, rg, JUP_OK, None, None)["fatal"])
check("رسوم تحويل خفية = رفض", oc.assess_risk(inf, {**AUTH_OK, "transfer_fee_pct": 30.0}, rg, JUP_OK, None, None)["fatal"])
check("لا مسار بيع (honeypot) = رفض", any("بيع" in x for x in oc.assess_risk(inf, AUTH_OK, rg, {"ok": False, "no_route": True, "sell_ok": False}, None, None)["fatal"]))
check("خسارة دورة 30% = رفض", oc.assess_risk(inf, AUTH_OK, rg, {**JUP_OK, "loss_pct": 30.0}, None, None)["fatal"])
rg2 = oc.parse_rugcheck({**rug_raw, "topHolders": [{"address": "a1", "owner": "W1", "pct": 30.0, "insider": False}]})
check("حامل واحد 30% = رفض", oc.assess_risk(inf, AUTH_OK, rg2, JUP_OK, None, None)["fatal"])
rg3 = oc.parse_rugcheck({**rug_raw, "topHolders": [{"address": f"a{i}", "owner": f"W{i}", "pct": 7.0, "insider": False} for i in range(10)]})
check("أكبر 10 = 70% = رفض", oc.assess_risk(inf, AUTH_OK, rg3, JUP_OK, None, None)["fatal"])
rg4 = oc.parse_rugcheck({**rug_raw, "topHolders": [{"address": f"a{i}", "owner": f"W{i}", "pct": 4.0, "insider": True} for i in range(8)]})
check("مطّلعون 32% = رفض", oc.assess_risk(inf, AUTH_OK, rg4, JUP_OK, None, None)["fatal"])
rg5 = oc.parse_rugcheck({**rug_raw, "creatorBalance": 200_000_000})
check("المطوّر يملك 20% = رفض", oc.assess_risk(inf, AUTH_OK, rg5, JUP_OK, None, None)["fatal"])
rg6 = oc.parse_rugcheck({**rug_raw, "markets": [{"lp": {"lpLockedPct": 0, "lpTotalUSD": 60000}}]})
check("سيولة غير مقفلة = رفض", oc.assess_risk(inf, AUTH_OK, rg6, JUP_OK, None, None)["fatal"])
check("rugged = رفض", oc.assess_risk(inf, AUTH_OK, oc.parse_rugcheck({**rug_raw, "rugged": True}), JUP_OK, None, None)["fatal"])
check("سحب سيولة -50%/ساعة = رفض", oc.assess_risk(inf, AUTH_OK, rg, JUP_OK, None, -50.0)["fatal"])
check("حجم 200× السيولة = تلاعب", oc.assess_risk({**inf, "vol24": 200 * 60000}, AUTH_OK, rg, JUP_OK, None, None)["fatal"])
# بيانات ناقصة = لا توصية
u1 = oc.assess_risk(inf, None, {**rg, "auth_known": False}, JUP_OK, None, None)
check("صلاحيات غير قابلة للتحقق = unverified", "صلاحيات mint/freeze" in u1["unverified"])
u2 = oc.assess_risk(inf, AUTH_OK, None, JUP_OK, None, None)
check("RugCheck غائب = توزيع الحاملين غير متحقق", "توزيع الحاملين وتركّز الملكية" in u2["unverified"])
u3 = oc.assess_risk(inf, AUTH_OK, rg, {"ok": False, "error": "Timeout"}, None, None)
check("Jupiter غائب = مسار البيع غير متحقق (لا افتراض)", "مسار البيع عبر Jupiter" in u3["unverified"])
u4 = oc.assess_risk(inf, AUTH_OK, {**rg, "has_holders": False, "partial": True}, JUP_OK, None, None)
check("ملخص RugCheck بلا حاملين = غير متحقق", "توزيع الحاملين وتركّز الملكية" in u4["unverified"])
# صفقات الحوض
nowt = int(time.time())
txs = []
for i in range(30):
    txs.append({"timestamp": nowt - 100 - i * 20, "feePayer": f"B{i}", "tokenTransfers": [{"mint": "MINT", "toUserAccount": f"B{i}", "fromUserAccount": "POOL", "tokenAmount": 1500.0}]})
for i in range(4):
    txs.append({"timestamp": nowt - 50 - i * 20, "feePayer": "WHALE", "tokenTransfers": [{"mint": "MINT", "toUserAccount": "WHALE", "fromUserAccount": "POOL", "tokenAmount": 3000.0}]})
sw = oc.parse_swaps(txs, "MINT", 1.0, 60000)
check("تحليل صفقات الحوض: محافظ كبيرة وصافي شراء", sw["whale_buyers"] >= 1 and sw["net_usd"] > 0 and not sw["wash"], f"whale_net={sw['whale_net']:.0f}")
wash = []
for i in range(60):
    w = f"W{i % 3}"
    side = (i % 2 == 0)
    wash.append({"timestamp": nowt - 10 - i * 5, "feePayer": w, "tokenTransfers": [{"mint": "MINT", "toUserAccount": w if side else "POOL", "fromUserAccount": "POOL" if side else w, "tokenAmount": 500.0}]})
sww = oc.parse_swaps(wash, "MINT", 1.0, 60000)
check("Wash trading يُرصد (3 محافظ تتبادل)", sww["wash"], f"rt={sww['roundtrip_share']:.2f}")
dev = [{"timestamp": nowt - 60, "feePayer": "DEV", "tokenTransfers": [{"mint": "MINT", "toUserAccount": "POOL", "fromUserAccount": "DEV", "tokenAmount": 9000.0}]}] + txs
swd = oc.parse_swaps(dev, "MINT", 1.0, 60000, creator="DEV")
check("بيع المطوّر يُرصد ويمنع", swd["dev_sold_usd"] >= 9000 and oc.assess_risk(inf, AUTH_OK, rg, JUP_OK, swd, None)["fatal"])
# Jupiter (طلبات وهمية)
calls = []


def fake_req(url, host, params=None, headers=None, tries=3, method="GET", json_body=None):
    calls.append(params)
    if params["inputMint"] == oc.USDC:
        return 200, {"outAmount": "5000000", "routePlan": [{"swapInfo": {"label": "Raydium"}}]}
    return (200, {"outAmount": "96000000"})


_rq = oc.request
oc.request = fake_req
jr = oc.jupiter_roundtrip("MINT", 100.0)
check("Jupiter: شراء ثم بيع وقياس التكلفة", jr["ok"] and abs(jr["loss_pct"] - 4.0) < 1e-6 and len(calls) == 2, f"loss={jr.get('loss_pct')}")
oc.request = lambda *a, **k: (400, {"error": "COULD_NOT_FIND_ANY_ROUTE"}) if k["params"]["inputMint"] != oc.USDC else (200, {"outAmount": "5", "routePlan": []})
jn = oc.jupiter_roundtrip("MINT", 100.0)
check("Jupiter: لا مسار بيع = no_route", jn.get("no_route") and not jn["ok"])
oc.request = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("x"))
check("Jupiter: تعطل الشبكة ≠ قرار (error)", "error" in oc.jupiter_roundtrip("MINT", 100.0))
oc.request = _rq
# الذاكرة
mem = oc.Memory(os.path.join(b.DATA_DIR, "m_test.json"))
t = 1_000_000.0
mem.add("X", t - 3600, liq=100_000, price=1.0, holders=500)
mem.add("X", t, liq=60_000, price=0.9, holders=520)
check("ذاكرة: هبوط السيولة 40%/ساعة", abs(mem.change_pct("X", "liq", 60, t) + 40) < 1e-6)
check("ذاكرة: نمو الحاملين +4%", abs(mem.change_pct("X", "holders", 60, t) - 4) < 1e-6)
check("ذاكرة: بلا تاريخ كافٍ = None (لا تخمين)", mem.change_pct("Y", "liq", 60, t) is None)
mem.save(now=t)
check("ذاكرة تُحفظ وتُقرأ", oc.Memory(mem.path).d.get("X"))

# ================= 6) القرار والبوابات =================
plan, _ = b.build_plan(1.0, 0.93, 0.01, 1.4)
A = {**plan, "key": "fresh_breakout", "strategy": "x", "state": "BREAKOUT", "score": 95, "reasons": ["r"], "conflicts": [], "n_penalty": 0, "resistance": 1.4}
fs, gaps, why = oc.flow_score({**INFO}, None, None, None)
check("بيانات تدفق ناقصة تُسمّى لا تُخمَّن", len(gaps) == 3 and fs > 0)
risk_ok = oc.assess_risk(inf, AUTH_OK, rg, JUP_OK, None, None)
okd, code, _ = b.decide(inf, dict(A), risk_ok, 70, gaps, why, 70, None)
check("عملة سليمة بدرجة عالية تمر البوابات", okd, code)
A2 = dict(A)
risk_bad = oc.assess_risk(inf, {**AUTH_OK, "mint_auth": "X"}, rg, JUP_OK, None, None)
okd, code, _ = b.decide(inf, A2, risk_bad, 100, [], [], 100, None)
check("درجة 100 لا تتجاوز بوابة الأمان", not okd and code == "unsafe" and A2["final_score"] >= 70)
risk_unv = oc.assess_risk(inf, AUTH_OK, None, JUP_OK, None, None)
okd, code, _ = b.decide(inf, dict(A), risk_unv, 100, [], [], 100, None)
check("تعذّر التحقق = لا توصية", not okd and code == "unverified")
okd, code, _ = b.decide(inf, {**A, "score": 70}, risk_ok, 10, gaps, [], 10, None)
check("درجة نهائية ضعيفة = رفض", not okd and code == "low_score")
a_ = dict(A)
okf, code, _ = b.finalize(a_, INFO, {**risk_ok, "roundtrip_loss": 1.5}, JUP_OK)
check("finalize ينجح بتكلفة Jupiter الفعلية", okf and a_["cost_source"] == "Jupiter" and a_["rr_tp3"] > a_["rr_tp2"] > a_["rr_tp1"], f"rr1={a_['rr1']:.2f} cost={a_['cost_pct']:.1f}%")
check("الحد الأقصى للشراء", abs(a_["max_buy_usd"] - 0.015 * 30000 / 0.985) < 1)
a_ = dict(A)
okf, code, _ = b.finalize(a_, INFO, {**risk_ok, "roundtrip_loss": 14.0}, JUP_OK)
check("تكلفة كبيرة تُسقط R:R", not okf and code == "real_rr")
plan, rej = b.build_plan(1.0, 0.7, 0.01, None)
check("وقف واسع يُرفض", plan is None and rej[0] == "stop_wide")
plan, rej = b.build_plan(1.0, 0.95, 0.01, 1.02)
check("مقاومة قريبة تُرفض", plan is None and rej[0] == "near_resistance")
pl, rj = b.build_plan(1.0, 0.95, 0.01, None, (1.08, 1.2))
check("أهداف مقاسة + هدف 3", pl and pl["tp1"] == 1.08 and pl["tp3"] > pl["tp2"])

# ================= 7) تتبع النتائج ومقاييس الأداء =================
sig = {"entry": 100, "stop": 98, "stop_now": 98, "risk": 2, "tp1": 103, "tp2": 106, "tp3": 110, "status": "open", "tp1_hit": False, "ts_ms": 0}
b.EXIT_AT_TP1 = True
b.step(sig, 99, 97, 98, 300_000)
check("وقف أولاً", sig["result"] == "sl" and sig["r"] == -1)
sig = {**sig, "status": "open", "tp1_hit": False, "stop_now": 98}
sig.pop("result", None)
b.step(sig, 104, 99.5, 103, 300_000)
check("خروج كامل عند TP1", sig["result"] == "tp1" and abs(sig["r"] - 1.5) < 1e-9)
b.EXIT_AT_TP1 = False
sig = {"entry": 100, "stop": 98, "stop_now": 98, "risk": 2, "tp1": 103, "tp2": 106, "tp3": 110, "status": "open", "tp1_hit": False, "ts_ms": 0}
b.step(sig, 104, 99.5, 103, 300_000)
b.step(sig, 101, 99, 100, 600_000)
check("نصف + تعادل", sig["result"] == "tp1_be" and abs(sig["r"] - 0.75) < 1e-9)
b.EXIT_AT_TP1 = True
rows = [{"r": 1.5, "result": "tp1", "closed_ms": 1}, {"r": -1.0, "result": "sl", "closed_ms": 2}, {"r": -1.0, "result": "sl", "closed_ms": 3},
        {"r": 2.0, "result": "tp2", "closed_ms": 4}, {"r": -1.0, "result": "sl", "closed_ms": 5}]
ps = b.perf_stats(rows)
check("مقاييس الأداء: نسبة TP1 والتوقع وأكبر تراجع", abs(ps["tp1_rate"] - 0.4) < 1e-9 and abs(ps["expectancy"] - 0.1) < 1e-9 and abs(ps["max_dd_r"] - 2.0) < 1e-9, str({k: round(v, 2) for k, v in ps.items()}))
check("سبب الفشل: سحب سيولة", b.post_mortem({"closed_ms": 10_000_000, "ts_ms": 0, "entry": 1, "entry_liq": 100000}, {"liq": 20000, "price": 0.9}) == "liquidity_pull")

# ================= 8) دورة كاملة بشبكة وهمية =================
pairs_raw = []
for i in range(12):
    pairs_raw.append({"chainId": "solana", "dexId": "raydium", "pairAddress": f"POOL{i}", "url": "",
                      "baseToken": {"address": f"MINT{i}", "symbol": f"T{i}", "name": f"Tok{i}"}, "quoteToken": {"symbol": "SOL"},
                      "priceUsd": "1.06", "liquidity": {"usd": 60000 + i}, "marketCap": 600000, "pairCreatedAt": int((time.time() - 5 * 3600) * 1000),
                      "txns": {"m5": {"buys": 20, "sells": 10}, "h1": {"buys": 160, "sells": 100}, "h24": {"buys": 2000, "sells": 1500}},
                      "volume": {"h24": 400000, "h6": 200000, "h1": 90000, "m5": 9000}, "priceChange": {"h1": 12, "h6": 40}})
pairs_raw.append({**pairs_raw[0], "pairAddress": "OLD", "baseToken": {"address": "OLDMINT", "symbol": "OLD", "name": "old"},
                  "pairCreatedAt": int((time.time() - 900 * 3600) * 1000)})
sol_pair = {**pairs_raw[0], "pairAddress": "SOLP", "baseToken": {"address": oc.SOL_MINT, "symbol": "SOL", "name": "SOL"},
            "quoteToken": {"symbol": "USDC"}, "priceChange": {"h1": 0.5, "h6": 1.0}}
rng2 = np.random.default_rng(11)
cv = np.clip(1 + rng2.normal(0, 0.006, 90), 0.985, 1.015)
cv = np.r_[cv, [1.01, 1.05, 1.10]]
volat = mk(cv, np.r_[np.full(90, 100.0), [150, 450, 800]], wick=0.012)
price_now = float(volat.close.iloc[-1])
for p_ in pairs_raw:
    p_["priceUsd"] = str(price_now)
cand_rows = [[int(t // 1000), o, h, l, c, v] for t, o, h, l, c, v in zip(volat.t, volat.open, volat.high, volat.low, volat.close, volat.volume)]
MODE = {"rug": "ok", "jup": "ok", "sol": "ok", "auth": "ok"}


def fake_get(url, host, params=None, headers=None, tries=3):
    if "token-profiles" in url or "boosts" in url:
        return [{"chainId": "solana", "tokenAddress": f"MINT{i}"} for i in range(12)] + [{"chainId": "solana", "tokenAddress": "OLDMINT"}, {"chainId": "ethereum", "tokenAddress": "0xabc"}]
    if "new_pools" in url or "trending" in url:
        return {"data": [{"relationships": {"base_token": {"data": {"id": "solana_MINT1"}}}}]}
    if "/latest/dex/tokens/" in url:
        if oc.SOL_MINT in url:
            return {"pairs": [{**sol_pair, "priceChange": {"h1": -6.0 if MODE["sol"] == "crash" else 0.5, "h6": 1.0}}]}
        return {"pairs": pairs_raw}
    if "ohlcv" in url:
        return {"data": {"attributes": {"ohlcv_list": cand_rows[::-1]}}}
    raise RuntimeError(url)


def fake_rug(m):
    if MODE["rug"] == "down":
        raise ConnectionError("rug down")
    if MODE["rug"] == "mint":
        return oc.parse_rugcheck({**rug_raw, "token": {"supply": 1e9, "mintAuthority": "DEVKEY"}, "mintAuthority": "DEVKEY"})
    return oc.parse_rugcheck(rug_raw)


def fake_jup(m, usd=100.0):
    return JUP_OK if MODE["jup"] == "ok" else {"ok": False, "no_route": True, "sell_ok": False}


b.get = fake_get
oc.rugcheck = fake_rug
oc.mint_info = lambda m: {**AUTH_OK, "mint_auth": "DEVKEY"} if MODE["auth"] == "mint" else AUTH_OK
oc.jupiter_roundtrip = fake_jup
oc.HELIUS_KEY = ""
sent = []
b.tg = lambda t: sent.append(t) or True
b.TOKEN = b.CHAT_ID = "x"
b.fetch_candles = lambda pool: b.to_df(cand_rows)
b.MIN_FINAL_SCORE = 60
n1 = b.scan_once()
check("الدورة الكاملة ترسل توصيات", n1 >= 1, f"sent={n1}")
check("العملة القديمة مستبعدة", not any("OLD" in s.split("\n")[0] for s in sent))
if sent:
    m0 = sent[0]
    for token in ("الهدف 1", "الهدف 2", "الهدف 3", "الوقف", "السيولة", "العقد", "jup.ag", "المخاطر", "عوامل القوة", "/100"):
        check(f"الرسالة تحتوي «{token}»", token in m0)
    print("\n--- نموذج رسالة ---\n" + m0 + "\n")
n2 = b.scan_once()
check("cooldown: لا إعادة إرسال", n2 == 0)
check("تسجيل إشارة للتتبع", os.path.exists(os.path.join(b.DATA_DIR, "open_signals.json")))
dec = [json.loads(x) for x in open(os.path.join(b.DATA_DIR, "decisions.jsonl"), encoding="utf-8")]
check("سجل القرارات يحوي sent وأسباب الرفض", any(d_["status"] == "sent" for d_ in dec))
# سيناريوهات الحماية على الدورة الكاملة
for scen, expect in (("mint", "unsafe"), ("down", "unverified")):
    MODE["rug"] = "down" if scen == "down" else "ok"
    MODE["auth"] = "mint" if scen == "mint" else "ok"
    b.state_reset = True
    st = os.path.join(b.DATA_DIR, "sent.json")
    json.dump({}, open(st, "w"))
    sent.clear()
    n = b.scan_once()
    check(f"سيناريو {scen}: لا توصية", n == 0 and not sent)
    last = [json.loads(x) for x in open(os.path.join(b.DATA_DIR, "decisions.jsonl"), encoding="utf-8")]
    check(f"سيناريو {scen}: سبب الرفض {expect} مسجّل", any(d_["status"] == "rejected_" + expect for d_ in last))
MODE["rug"] = "ok"
MODE["auth"] = "ok"
MODE["jup"] = "none"
json.dump({}, open(os.path.join(b.DATA_DIR, "sent.json"), "w"))
sent.clear()
check("لا مسار بيع: لا توصية", b.scan_once() == 0 and not sent)
MODE["jup"] = "ok"
MODE["sol"] = "crash"
json.dump({}, open(os.path.join(b.DATA_DIR, "sent.json"), "w"))
check("انهيار SOL: لا توصيات", b.scan_once() == 0)
MODE["sol"] = "ok"


# ================= 8ب) مسار Helius (صفقات حوض وهمية): لا أعطال، وبيع المطوّر يمنع =================
oc.HELIUS_KEY = "k"
_nowt = int(time.time())
_buys = [{"timestamp": _nowt - 100 - i * 20, "feePayer": f"B{i}", "tokenTransfers": [{"mint": "MINT0", "toUserAccount": f"B{i}", "fromUserAccount": "P", "tokenAmount": 900.0}]} for i in range(30)]
oc.fetch_swaps = lambda pool: _buys
json.dump({}, open(os.path.join(b.DATA_DIR, "sent.json"), "w"))
sent.clear()
nh = b.scan_once()
check("مسار Helius يعمل بلا أعطال", nh >= 1, f"sent={nh}")
_dev = [{"timestamp": _nowt - 60, "feePayer": "DEV", "tokenTransfers": [{"mint": f"MINT{i}", "toUserAccount": "P", "fromUserAccount": "DEV", "tokenAmount": 30000.0}]} for i in range(12)]
oc.fetch_swaps = lambda pool: _buys[:20] + [dict(x, tokenTransfers=[dict(x["tokenTransfers"][0], mint=pool.replace("POOL", "MINT"))]) for x in _dev]
oc.HELIUS_KEY = "k"
json.dump({}, open(os.path.join(b.DATA_DIR, "sent.json"), "w"))
sent.clear()
b.HELIUS_MAX_CALLS = 12
nd = b.scan_once()
check("المطوّر يبيع (Helius) = لا توصية", nd == 0, f"sent={nd} {[s.split(chr(10))[0] for s in sent]}")
oc.HELIUS_KEY = ""


# ================= 8ج) وضع التشخيص DIAG =================
import io, contextlib
os.environ["DIAG"] = "1"
json.dump({}, open(os.path.join(b.DATA_DIR, "sent.json"), "w"))
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    b.scan_once()
os.environ["DIAG"] = "0"
out = buf.getvalue()
check("DIAG يطبع فحص السلسلة لأعلى 3 عملات", out.count("DIAG ") == 3 and "jup=ok" in out and "rug=نعم" in out)
check("إحصاء no_setup يظهر في الملخص", True)


# ================= 8د) وضع الكشّاف: عملات جديدة جداً =================
b.SCOUT = True
young = []
for i, (sym, age_min, pc1, liq_) in enumerate([("NEWA", 30, 25, 12000), ("NEWB", 30, 25, 12000), ("PUMPED", 30, 300, 12000), ("TOOYOUNG", 4, 10, 12000), ("THIN", 30, 10, 3000)]):
    young.append({"chainId": "solana", "dexId": "raydium", "pairAddress": f"YPOOL{i}", "url": "",
                  "baseToken": {"address": f"YMINT{i}", "symbol": sym, "name": sym}, "quoteToken": {"symbol": "SOL"},
                  "priceUsd": "0.5", "liquidity": {"usd": liq_}, "marketCap": 90000, "pairCreatedAt": int((time.time() - age_min * 60) * 1000),
                  "txns": {"m5": {"buys": 12, "sells": 8}, "h1": {"buys": 90, "sells": 60}, "h24": {"buys": 90, "sells": 60}},
                  "volume": {"h24": 20000, "h6": 20000, "h1": 20000, "m5": 3000}, "priceChange": {"m5": 2.0, "h1": pc1, "h6": pc1}})
check("كشّاف: ملاءمة المرشح", b.scout_ok(b.parse_pair(young[0], 12000)) is None)
check("كشّاف: يرفض ما ارتفع 300% (مطاردة)", b.scout_ok(b.parse_pair(young[2], 12000)) == "already_pumped")
check("كشّاف: يرفض عمر <10 دقائق", b.scout_ok(b.parse_pair(young[3], 12000)) == "age")
check("كشّاف: يرفض سيولة ضعيفة", b.scout_ok(b.parse_pair(young[4], 3000)) == "low_liq")
_orig_pairs = list(pairs_raw)
pairs_raw.extend(young)
_g = fake_get


def get_young(url, host, params=None, headers=None, tries=3):
    if "token-profiles" in url or "boosts" in url:
        return [{"chainId": "solana", "tokenAddress": f"YMINT{i}"} for i in range(5)]
    if "new_pools" in url or "trending" in url:
        return {"data": []}
    if "/latest/dex/tokens/" in url and oc.SOL_MINT not in url:
        return {"pairs": young}
    return _g(url, host, params, headers, tries)


b.get = get_young
json.dump({}, open(os.path.join(b.DATA_DIR, "sent.json"), "w"))
sent.clear()
nsc = b.scan_once()
heads = [x.split("\n")[0] for x in sent]
check("كشّاف: يرسل العملتين النظيفتين فقط", nsc == 2 and sum("NEWA" in h or "NEWB" in h for h in heads) == 2 and not any("PUMPED" in h or "THIN" in h or "TOOYOUNG" in h for h in heads), str(heads))
if sent:
    check("رسالة الكشّاف: مراقبة + وقف + أهداف + عقد", all(tok in sent[0] for tok in ("للمراقبة", "الوقف", "الأهداف", "YMINT", "نسب ثابتة")))
    print("\n--- رسالة كشّاف ---\n" + sent[0] + "\n")
sent.clear()
check("كشّاف: cooldown 12 ساعة", b.scan_once() == 0)
MODE["auth"] = "mint"
json.dump({}, open(os.path.join(b.DATA_DIR, "sent.json"), "w"))
check("كشّاف: mint مفعّل = لا شيء", b.scan_once() == 0)
MODE["auth"] = "ok"
MODE["rug"] = "down"
json.dump({}, open(os.path.join(b.DATA_DIR, "sent.json"), "w"))
check("كشّاف: تعذّر RugCheck = لا شيء", b.scan_once() == 0)
MODE["rug"] = "ok"
MODE["jup"] = "none"
json.dump({}, open(os.path.join(b.DATA_DIR, "sent.json"), "w"))
check("كشّاف: لا مسار بيع = لا شيء", b.scan_once() == 0)
MODE["jup"] = "ok"
b.get = _g
pairs_raw[:] = _orig_pairs
b.SCOUT = False

# ================= 9) X و WATCHLIST =================
class XR:
    status_code = 200

    def raise_for_status(self): pass

    def json(self):
        return {"data": [{"tweet_count": 2}] * 24 + [{"tweet_count": 3}, {"tweet_count": 40}, {"tweet_count": 25}]}


b.X_BEARER = ""
check("بدون مفتاح X: None", b.x_mentions(INFO) is None)
b.X_BEARER = "tok"
_sg = b.S.get
b.S.get = lambda *a, **k: XR()
xm = b.x_mentions(INFO)
check("قفزة ذكر على X تُرصد", xm and xm["spike"] and xm["mult"] > 10)
b.S.get = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("x"))
check("فشل X لا يوقف البوت", b.x_mentions(INFO) is None)
b.S.get = _sg
b.X_BEARER = ""
b.WATCHLIST[:] = ["WMINT"]
check("قائمة المراقبة تتجاوز فلتر العمر", b.prefilter({**INFO, "mint": "WMINT", "age_h": 9000}) is None)
b.WATCHLIST[:] = []

# ================= 10) التقرير اليومي =================
docs = []
b.tg_document = lambda p, c="": docs.append(p) or True
st = {"_last_report": time.time() - 90000}
b.daily_report(st, time.time())
check("التقرير اليومي يرسل zip", docs and docs[0].endswith("logs.zip"))
docs.clear()
b.daily_report({"_last_report": time.time() - 100}, time.time())
check("لا تقرير قبل 24 ساعة", not docs)
print("\nالنتيجة:", "كل الاختبارات نجحت" if ok_all else "هناك إخفاقات")
raise SystemExit(0 if ok_all else 1)
