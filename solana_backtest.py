"""
solana_backtest.py — اختبار تاريخي «سائر للأمام» (walk-forward) للاستراتيجيات الفنية على شموع 5m الحقيقية من GeckoTerminal.

ما يقيسه: أداء الإشارات الفنية فقط (12 استراتيجية + موجّه الحالة + التعارض + R:R بعد التكاليف) بوحدات R:
  نسبة TP1، نسبة الربح/الخسارة، متوسط الربح/الخسارة، التوقّع، PF، أكبر تراجع، تفصيل لكل استراتيجية،
  تقسيم زمني (تدريب 60% / اختبار 40%)، ومجموعة ضابطة بدخول عشوائي بنفس المخاطرة والأهداف، وفاصل ثقة للتوقّع.

ما لا يستطيع قياسه (ويجب عدم الادعاء بغيره):
  • طبقة السلسلة (حيتان/حاملون/RugCheck/Jupiter/سحب السيولة) — لا توجد لقطات تاريخية لها؛ فالنتيجة هنا «قبل بوابات الأمان».
  • الاتجاه الشرائي الحقيقي: نستعمل بديلاً من الشموع (حجم الشموع الصاعدة/الهابطة) ومعلَّم صراحةً.
  • السيولة التاريخية: نثبّت السيولة الحالية (تحيّز البقاء: العملات التي ماتت لا تظهر). كل نتيجة حقيقية هنا متفائلة على الأرجح.
  • الانزلاق الفعلي: نموذج AMM بسيولة اليوم.

التشغيل: python solana_backtest.py [--pools 20] [--pages 4] [--out sol_bt]      (يحتاج إنترنت: يعمل في GitHub Actions)
          python solana_backtest.py --synthetic      (يتحقق من سلامة الأنبوب فقط. نتائجه لا تعني شيئاً عن السوق الحقيقي)
"""
import os, sys, json, time, argparse, csv, collections
import numpy as np
import pandas as pd
import solana_bot as b

HOLD_BARS = int(b.MAX_HOLD_H * 12)
STEP_BARS = 3                 # نقيّم كل 15 دقيقة
WARMUP = 120
MAX_WIN = 300


def fetch_history(pool, pages=4):
    """يجلب حتى pages×1000 شمعة 5m للخلف عبر before_timestamp. يرجع DataFrame مرتباً أو None."""
    rows, before = [], None
    for _ in range(pages):
        params = {"aggregate": 5, "limit": 1000, "currency": "usd"}
        if before:
            params["before_timestamp"] = int(before)
        j = b.get(f"{b.GECKO}/networks/solana/pools/{pool}/ohlcv/minute", "gecko", params)
        got = j["data"]["attributes"]["ohlcv_list"]
        if not got:
            break
        rows += got
        oldest = min(r[0] for r in got)
        if len(got) < 1000 or (before and oldest >= before):
            break
        before = oldest
    return b.to_df(rows)


def proxy_info(df_win, base):
    """بديل من الشموع لحقول DexScreener التي لا تُحفظ تاريخياً (معلَّم كبديل في التقرير)."""
    c, o, v = df_win.close.values, df_win.open.values, df_win.volume.values
    up = v[-12:][c[-12:] >= o[-12:]].sum()
    dn = v[-12:][c[-12:] < o[-12:]].sum()
    r5 = float(v[-1])
    inf = dict(base)
    inf.update({"price": float(c[-1]), "vol1": float(v[-12:].sum()), "vol5": r5, "vol6": float(v[-72:].sum()),
                "buy_ratio1": float(min(max(up / max(dn, 1e-9), 0.2), 5.0)),
                "buys5": 1 if c[-1] >= o[-1] else 0, "sells5": 0 if c[-1] >= o[-1] else 1,
                "buys1": 0, "sells1": 0, "pc1": float((c[-1] / c[-13] - 1) * 100), "pc6": float((c[-1] / c[-73] - 1) * 100) if len(c) > 73 else 0.0,
                "liq_chg60": None, "holders_chg": None})
    inf["buys1"], inf["sells1"] = int(inf["buy_ratio1"] * 100), 100
    inf["buys5"] *= 10
    inf["sells5"] *= 10
    return inf


def make_sig(plan, info, ts_ms, key, state):
    return {"entry": plan["entry"], "stop": plan["stop"], "stop_now": plan["stop"], "risk": plan["risk"], "tp1": plan["tp1"],
            "tp2": plan["tp2"], "tp3": plan["tp3"], "cost_r": plan.get("cost_r", 0.0), "ts_ms": ts_ms, "last_ms": ts_ms,
            "status": "open", "tp1_hit": False, "key": key, "state": state}


def simulate(sig, df, i0):
    """يمرّر شموع ما بعد الدخول على step(). لا يرى شيئاً قبل i0 ولا يستخدم نتيجة قبل وقوعها."""
    hh, ll, cc, tt = df.high.values, df.low.values, df.close.values, df["t"].values
    for k in range(i0, min(len(df), i0 + HOLD_BARS + 1)):
        b.step(sig, float(hh[k]), float(ll[k]), float(cc[k]), int(tt[k]))
        if sig["status"] == "closed":
            sig["bars"] = k - i0 + 1
            return sig
    if sig["status"] == "open":                      # لم تُغلق ضمن البيانات المتاحة: تُهمل (لا نحسبها نجاحاً ولا فشلاً)
        sig["status"] = "unfinished"
    return sig


def run_pool(pool, df, base_info, rng, ctrl=True):
    sigs, ctrls = [], []
    n = len(df)
    cool_until = -1
    for i in range(WARMUP, n - 2, STEP_BARS):
        if i < cool_until:
            continue
        win = df.iloc[max(0, i + 1 - MAX_WIN):i + 1].reset_index(drop=True)      # حتى الشمعة i فقط
        info = proxy_info(win, base_info)
        try:
            a = b.analyze(win, info)
        except Exception:
            continue
        if not a or a.get("reject"):
            continue
        # التنفيذ: افتح الشمعة التالية (لا نشتري بسعر إغلاق لم نكن نعرفه)
        entry = float(df.open.iloc[i + 1])
        if abs(entry / a["price"] - 1) > 0.015:
            continue
        a = dict(a)
        shift = entry - a["price"]
        for kx in ("stop", "tp1", "tp2", "tp3"):
            a[kx] += shift
        a["entry"], a["risk"] = entry, entry - a["stop"]
        if a["risk"] <= 0:
            continue
        ok, code, _ = b.finalize(a, info, {"warn": [], "roundtrip_loss": None}, None)
        if not ok:
            continue
        sig = make_sig(a, info, int(df["t"].iloc[i + 1]), a["key"], a["state"])
        sig["cost_r"] = a["cost_r"]
        sig["pool"] = pool
        sig["risk_pct"] = a["risk"] / entry
        sig["m1"], sig["m2"] = (a["tp1"] - entry) / a["risk"], (a["tp2"] - entry) / a["risk"]
        simulate(sig, df, i + 1)
        if sig["status"] == "closed":
            sigs.append(sig)
            cool_until = i + 1 + int(b.COOLDOWN_H * 12)
        if ctrl:                                      # ضابط: دخول عشوائي، نفس المخاطرة والأهداف، نفس الأسلوب
            j = int(rng.integers(WARMUP, n - 2))
            e2 = float(df.open.iloc[j + 1])
            risk2 = e2 * sig["risk_pct"]
            c2 = {"entry": e2, "stop": e2 - risk2, "stop_now": e2 - risk2, "risk": risk2, "tp1": e2 + sig["m1"] * risk2,
                  "tp2": e2 + sig["m2"] * risk2, "tp3": e2 + 4 * risk2, "cost_r": sig["cost_r"], "ts_ms": int(df["t"].iloc[j + 1]),
                  "last_ms": 0, "status": "open", "tp1_hit": False, "key": "random", "state": "-"}
            simulate(c2, df, j + 1)
            if c2["status"] == "closed":
                ctrls.append(c2)
    return sigs, ctrls


def boot_ci(rs, iters=2000, seed=1):
    if len(rs) < 5:
        return None
    g = np.random.default_rng(seed)
    a = np.asarray(rs, float)
    m = [g.choice(a, len(a)).mean() for _ in range(iters)]
    return float(np.percentile(m, 2.5)), float(np.percentile(m, 97.5))


def report(sigs, ctrls, label, synthetic):
    L = []
    if synthetic:
        L += ["⚠️ بيانات اصطناعية: هذا اختبار لسلامة الأنبوب فقط. لا يقيس ولا يثبت شيئاً عن أداء البوت في السوق الحقيقي.", ""]
    else:
        L += ["تنبيه: نتائج قبل بوابات الأمان (السلسلة)، بسيولة اليوم، مع بديل للضغط الشرائي، وتحيّز بقاء (عملات ماتت غير ممثلة) — اعتبرها حداً أعلى متفائلاً.", ""]
    if not sigs:
        return "\n".join(L + [f"{label}: لا إشارات مكتملة."])
    sigs = sorted(sigs, key=lambda s: s["closed_ms"])
    L.append(f"=== {label} ===")
    L.append(b.stats_line("كل الإشارات", b.perf_stats(sigs)))
    ci = boot_ci([s["r"] for s in sigs])
    if ci:
        verdict = "الفاصل يحتوي الصفر: لا دليل إحصائي على ميزة" if ci[0] <= 0 <= ci[1] else ("الفاصل فوق الصفر" if ci[0] > 0 else "الفاصل تحت الصفر: خسارة محتملة")
        L.append(f"فاصل ثقة 95% للتوقّع (bootstrap): [{ci[0]:+.2f}R, {ci[1]:+.2f}R] — {verdict}")
    if len(sigs) < 30:
        L.append(f"⚠️ العينة صغيرة (n={len(sigs)}<30): لا تعتمد على الأرقام.")
    cut = int(len(sigs) * 0.6)
    if cut >= 5 and len(sigs) - cut >= 5:
        L.append(b.stats_line("تدريب (أقدم 60%)", b.perf_stats(sigs[:cut])))
        L.append(b.stats_line("اختبار خارج العيّنة (أحدث 40%)", b.perf_stats(sigs[cut:])))
    if ctrls:
        L.append(b.stats_line("ضابط: دخول عشوائي", b.perf_stats(ctrls)))
        d = b.perf_stats(sigs)["expectancy"] - b.perf_stats(ctrls)["expectancy"]
        L.append(f"الفرق عن العشوائي: {d:+.2f}R لكل صفقة")
    L.append("— حسب الاستراتيجية:")
    grp = collections.defaultdict(list)
    for s in sigs:
        grp[s["key"]].append(s)
    for k, v in sorted(grp.items(), key=lambda kv: -len(kv[1])):
        L.append("  " + b.stats_line(f"{k}", b.perf_stats(v)) + ("  ⚠️ n<10" if len(v) < 10 else ""))
    L.append("— حسب حالة العملة:")
    grp = collections.defaultdict(list)
    for s in sigs:
        grp[s["state"]].append(s)
    for k, v in sorted(grp.items(), key=lambda kv: -len(kv[1])):
        L.append("  " + b.stats_line(f"{k}", b.perf_stats(v)))
    causes = collections.Counter()
    for s in sigs:
        if s["result"] == "sl":
            causes["انعكاس سريع (≤6 شموع)" if s["bars"] <= 6 else "نزيف بطيء (≥36 شمعة)" if s["bars"] >= 36 else "وقف عادي"] += 1
    if causes:
        L.append("— أسباب الخسائر: " + " | ".join(f"{k}:{v}" for k, v in causes.most_common()))
    return "\n".join(L)


def synthetic_pools(k=12, n=2500, seed=5):
    """سلاسل ميم اصطناعية (تبدّل أنظمة + قفزات). لفحص الأنبوب فقط."""
    g = np.random.default_rng(seed)
    out = []
    for p in range(k):
        px, rows = 1.0, []
        regime, left = 0, 0
        t0 = int(time.time()) // 300 * 300 - 300 * n - 600
        for i in range(n):
            if left <= 0:
                regime, left = int(g.integers(0, 4)), int(g.integers(20, 120))
            left -= 1
            mu = (0.0, 0.0025, -0.002, 0.0)[regime]
            sg = (0.004, 0.008, 0.01, 0.002)[regime]
            ret = g.normal(mu, sg) + (g.normal(0, 0.04) if g.random() < 0.01 else 0)
            o = px
            px = max(px * (1 + ret), 1e-6)
            hi, lo = max(o, px) * (1 + abs(g.normal(0, 0.003))), min(o, px) * (1 - abs(g.normal(0, 0.003)))
            vol = 100 * (1 + 3 * (regime == 1) + 2 * abs(ret) * 100) * g.lognormal(0, 0.4)
            rows.append([t0 + 300 * i, o, hi, lo, px, vol])
        out.append((f"SYN{p}", b.to_df(rows)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pools", type=int, default=20)
    ap.add_argument("--pages", type=int, default=4)
    ap.add_argument("--out", default="sol_bt")
    ap.add_argument("--synthetic", action="store_true")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    rng = np.random.default_rng(7)
    data = []
    if args.synthetic:
        data = [(p, d, {"liq": 60_000, "mcap": 600_000, "symbol": p, "mint": p, "pool": p, "age_h": 24.0, "vol24": 400_000, "tx24": 3000,
                        "dex": "syn", "name": p, "url": "", "boosts": 0, "twitter": None, "boosts": 0}) for p, d in synthetic_pools()]
    else:
        mints, _ = b.discover()
        pairs = b.fetch_pairs(mints)
        chosen = [i for i in pairs.values() if i["liq"] >= b.MIN_LIQ and i["vol24"] >= b.MIN_VOL24 and i["tx24"] >= b.MIN_TXNS24]
        chosen.sort(key=lambda i: -i["vol24"])
        for info in chosen[:args.pools]:
            try:
                df = fetch_history(info["pool"], args.pages)
            except Exception as e:
                print(f"{info['symbol']}: {e}")
                continue
            if df is not None and len(df) >= WARMUP + 200:
                data.append((info["pool"], df, info))
                print(f"{info['symbol']}: {len(df)} شمعة")
    allsig, allctl = [], []
    for pool, df, info in data:
        s, c = run_pool(pool, df, info, rng)
        allsig += s
        allctl += c
        print(f"{pool[:8]}: {len(s)} إشارة مكتملة")
    txt = report(allsig, allctl, "SYNTHETIC" if args.synthetic else "REAL (GeckoTerminal 5m)", args.synthetic)
    print("\n" + txt)
    with open(os.path.join(args.out, "report.txt"), "w", encoding="utf-8") as f:
        f.write(txt)
    with open(os.path.join(args.out, "trades.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["pool", "strategy", "state", "ts_ms", "result", "r", "bars"])
        for s in allsig:
            w.writerow([s["pool"], s["key"], s["state"], s["ts_ms"], s["result"], s["r"], s.get("bars")])
    return allsig, allctl


if __name__ == "__main__":
    main()
