"""
trend_engine.py - محرك خطوط الاتجاه + المؤشرات المساعدة (بدون تسريب مستقبلي)
يعتمد على numpy/pandas فقط (لا يستورد indicators.py حتى لا يتأثر بتوقيعاتها).

المبادئ:
- القمة/القاع لا تُعتمد إلا بعد مرور k شموع مغلقة عليها (confirmed pivots).
- شموع 4h المستخدمة هي المغلقة فقط حتى لحظة إغلاق آخر شمعة 1h.
- الخطوط معرّفة بالزمن (ms) فتُسقَط من 4h على 1h بدقة.
"""
import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

TF_MS = {"1h": 3_600_000, "4h": 14_400_000}
CFG = {
    "1h": dict(k=4, min_gap=6, sep=3, max_span=200, max_age=60, lookback=240, npiv=9, W=12),
    "4h": dict(k=3, min_gap=4, sep=2, max_span=110, max_age=30, lookback=160, npiv=9, W=6),
}
EVAL_W = {"1h": 12, "4h": 24}          # نافذة البحث عن الكسر (بشموع 1h)
PARAMS = dict(min_touch=3, filters=True, max_slope_atr=2.5, tol_touch=0.3, tol_wick=0.5,
              tol_close=0.2, brk_buf=0.25, spike=1.2, min_prom=0.6, isolated=2.5)


# ---------------- مؤشرات أساسية ----------------
def atr_series(df, n=14):
    h, l, c = df["high"], df["low"], df["close"]
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def vwap_session(df):
    """VWAP يومي يعاد ضبطه عند 00:00 UTC."""
    tp = (df.high + df.low + df.close) / 3
    pv, v = tp * df.volume, df.volume
    day = (pd.to_numeric(df["t"]).astype("int64") // 86_400_000).values
    cpv, cv = pv.groupby(day).cumsum(), v.groupby(day).cumsum()
    return cpv / cv.replace(0, np.nan)


def anchored_vwap(df, i0):
    """VWAP مرتكز على الشمعة i0 (قاع مؤكد أو شمعة كسر). قبل i0 = NaN."""
    tp = ((df.high + df.low + df.close) / 3).values
    v = df.volume.values
    out = np.full(len(df), np.nan)
    cv = np.cumsum(v[i0:])
    cpv = np.cumsum((tp * v)[i0:])
    with np.errstate(divide="ignore", invalid="ignore"):
        out[i0:] = np.where(cv > 0, cpv / cv, np.nan)
    return pd.Series(out, index=df.index)


def adx_di(df, n=14):
    h, l = df.high, df.low
    up, dn = h.diff(), -l.diff()
    plus = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    a = atr_series(df, n)
    pdi = 100 * plus.ewm(alpha=1 / n, adjust=False).mean() / a
    mdi = 100 * minus.ewm(alpha=1 / n, adjust=False).mean() / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False).mean(), pdi, mdi


def squeeze_state(df, n=20, bb_k=2.0, kc_k=1.5):
    """TTM Squeeze: بولينجر داخل كلتنر = انضغاط. fired = انتهى الانضغاط خلال آخر 6 شموع."""
    c, h, l = df.close, df.high, df.low
    ma, sd = c.rolling(n).mean(), c.rolling(n).std(ddof=0)
    bb_u, bb_l = ma + bb_k * sd, ma - bb_k * sd
    mid, a = c.ewm(span=n, adjust=False).mean(), atr_series(df, n)
    kc_u, kc_l = mid + kc_k * a, mid - kc_k * a
    on = ((bb_u < kc_u) & (bb_l > kc_l)).fillna(False)
    val = (c - ((h.rolling(n).max() + l.rolling(n).min()) / 2 + ma) / 2).values
    mom = []
    for j in (2, 1, 0):
        end = len(val) - j
        w = val[end - n:end]
        if len(w) == n and not np.isnan(w).any():
            b, a0 = np.polyfit(np.arange(n), w, 1)
            mom.append(a0 + b * (n - 1))
    m_now = mom[-1] if mom else 0.0
    m_up = bool(len(mom) >= 2 and mom[-1] > mom[-2])
    on_now = bool(on.iloc[-1])
    fired = bool((not on_now) and on.iloc[-7:-1].any())
    return {"on": on_now, "fired": fired, "mom": float(m_now), "mom_up": m_up,
            "bars_on": int(on.iloc[-20:].sum())}


def volume_pressure(df, n=20):
    """OBV فوق متوسطه وصاعد + ضغط حجم تقريبي (CLV*حجم). يرجع (obv_up, pressure في [-1,1])."""
    c, h, l, v = df.close, df.high, df.low, df.volume
    obv = (np.sign(c.diff().fillna(0)) * v).cumsum()
    obv_up = bool(obv.iloc[-1] > obv.ewm(span=n, adjust=False).mean().iloc[-1] and obv.iloc[-1] > obv.iloc[-10])
    rng = (h - l).replace(0, np.nan)
    clv = ((c - l) - (h - c)) / rng
    vs = v.iloc[-n:].sum()
    press = float((clv * v).iloc[-n:].sum() / vs) if vs > 0 else 0.0
    return obv_up, press


# ---------------- تحضير البيانات ----------------
def _prep(df, tf):
    df = df.tail(CFG[tf]["lookback"]).reset_index(drop=True)
    n = len(df)
    if n < 40:
        return None
    t = pd.to_numeric(df["t"], errors="coerce").values.astype("float64") if "t" in df else np.full(n, np.nan)
    if np.isnan(t).any() or (np.diff(t) <= 0).any():
        t = np.arange(n, dtype="float64") * TF_MS[tf]
    a = atr_series(df).values
    vol = df.volume.rolling(20).mean().values
    with np.errstate(divide="ignore", invalid="ignore"):
        volr = df.volume.values / vol
    return {"df": df, "n": n, "t": t, "x": (t - t[0]) / TF_MS[tf], "a": a, "tf": tf,
            "o": df.open.values, "h": df.high.values, "l": df.low.values, "c": df.close.values,
            "volr": np.nan_to_num(volr, nan=1.0)}


def _align_4h(h1, h4):
    """شموع 4h التي أُغلقت فعلاً قبل إغلاق آخر شمعة 1h (يمنع أي تسريب حتى لو جُلبت متأخرة)."""
    try:
        close_1h = int(pd.to_numeric(h1["t"]).iloc[-1]) + TF_MS["1h"]
        m = (pd.to_numeric(h4["t"]).astype("int64") + TF_MS["4h"]) <= close_1h
        return h4[m.values].reset_index(drop=True)
    except Exception:
        return h4


# ---------------- القمم والقيعان المؤكدة ----------------
def confirmed_pivots(pv, k=None):
    """(highs, lows): قوائم (index, price). كل قمة i مؤكدة فقط إذا i+k <= n-1.
    تفلتر: القمم الضحلة (prominence)، وظلال الشموع الشاذة (تُقرَّب لحافة الجسم)، والقمم المعزولة."""
    cfg = CFG[pv["tf"]]
    k = k or cfg["k"]
    n, a = pv["n"], pv["a"]
    h, l, o, c = pv["h"], pv["l"], pv["o"], pv["c"]
    if n < 2 * k + 3:
        return [], []
    out = {}
    for sgn, arr in ((1, h), (-1, l)):
        w = sliding_window_view(arr, 2 * k + 1)
        ctr, left, right = w[:, k], w[:, :k], w[:, k + 1:]
        if sgn > 0:
            is_p = (ctr > left.max(1)) & (ctr >= right.max(1))
        else:
            is_p = (ctr < left.min(1)) & (ctr <= right.min(1))
        res = []
        for i in np.nonzero(is_p)[0] + k:
            ai = a[i]
            if not ai > 0:
                continue
            if sgn > 0:
                prom = h[i] - max(l[i - k:i + 1].min(), l[i:i + k + 1].min())
                edge, wick = max(o[i], c[i]), h[i] - max(o[i], c[i])
                price = h[i]
            else:
                prom = min(h[i - k:i + 1].max(), h[i:i + k + 1].max()) - l[i]
                edge, wick = min(o[i], c[i]), min(o[i], c[i]) - l[i]
                price = l[i]
            if PARAMS["filters"]:
                if prom < PARAMS["min_prom"] * ai:
                    continue
                if wick > PARAMS["spike"] * ai and wick > 2 * abs(c[i] - o[i]):
                    price = edge + sgn * 0.3 * wick           # ظل شاذ: لا نبني الخط على ذروة الظل
            res.append((int(i), float(price)))
        if PARAMS["filters"]:
            res = _drop_isolated(res, a, sgn)
        out[sgn] = res
    return out[1], out[-1]


def _drop_isolated(piv, a, sgn):
    keep = []
    for j, (i, p) in enumerate(piv):
        if 0 < j < len(piv) - 1:
            nb = max(piv[j - 1][1], piv[j + 1][1]) if sgn > 0 else min(piv[j - 1][1], piv[j + 1][1])
            if sgn * (p - nb) > PARAMS["isolated"] * a[i]:
                continue
        keep.append((i, p))
    return keep


# ---------------- الخط ----------------
class Line:
    def __init__(self, kind, tf, t0, p0, slope_ms, touches, anchors, score, slope_atr, age):
        self.kind, self.tf, self.t0, self.p0, self.slope_ms = kind, tf, t0, p0, slope_ms
        self.touches, self.anchors, self.score, self.slope_atr, self.age = touches, anchors, score, slope_atr, age
        self.n_touch = len(touches)

    def at(self, t_ms):
        return self.p0 + self.slope_ms * (np.asarray(t_ms, dtype="float64") - self.t0)

    def brief(self):
        return {"kind": self.kind, "tf": self.tf, "touches": self.n_touch,
                "slope_atr": round(float(self.slope_atr), 3), "score": round(float(self.score), 2)}


def _find_line(piv, kind, pv):
    tf = pv["tf"]
    cfg = CFG[tf]
    n, x, a, h, l, c, t = pv["n"], pv["x"], pv["a"], pv["h"], pv["l"], pv["c"], pv["t"]
    sgn = 1 if kind == "resistance" else -1
    ext = h if sgn > 0 else l
    a_now = a[-1]
    if not a_now > 0:
        return None
    valid_end = n - cfg["W"]
    pts = piv[-cfg["npiv"]:]
    best = None
    for ia in range(len(pts) - 1):
        i1, p1 = pts[ia]
        for ib in range(ia + 1, len(pts)):
            i2, p2 = pts[ib]
            gap = x[i2] - x[i1]
            if gap < cfg["min_gap"] or gap > cfg["max_span"]:
                continue
            slope = (p2 - p1) / gap
            slope_atr = slope * 10 / a_now
            if abs(slope_atr) > PARAMS["max_slope_atr"]:
                continue
            m = valid_end - i1
            if m < 3:
                continue
            lv = p1 + slope * (x[i1:] - x[i1])
            sa = a[i1:]
            cs = sgn * (c[i1:] - lv) / sa               # موجب = الإغلاق خلف الخط (اختراق)
            es = sgn * (ext[i1:] - lv) / sa              # موجب = الذيل تجاوز الخط
            vc = int((cs[:m] > PARAMS["tol_close"]).sum())
            vw = int((es[:m] > 1.0).sum())
            if PARAMS["filters"] and (vc > 0 or vw > 1):
                continue
            reach = (es >= -PARAMS["tol_touch"]) & (es <= PARAMS["tol_wick"]) & (cs <= PARAMS["tol_close"])
            touches = [i1, i2]
            for idx in (i1 + np.nonzero(reach)[0]):
                if all(abs(idx - tt) >= cfg["sep"] for tt in touches):
                    touches.append(int(idx))
            touches.sort()
            nt = len(touches)
            if nt < PARAMS["min_touch"]:
                continue
            tx = x[touches]
            span = tx[-1] - tx[0]
            if PARAMS["filters"] and nt >= 3 and np.diff(tx).max() > 0.7 * span:
                continue                                  # لمسات متكتلة: فارق زمني غير منطقي
            age = (n - 1) - touches[-1]
            if age > cfg["max_age"]:
                continue
            dev = float(np.abs(es[np.array(touches) - i1]).mean())
            score = (3 * nt + 2 * min(span / (cfg["max_span"] / 2), 1.0) + 2 * (1 - min(age / cfg["max_age"], 1.0))
                     - dev - 0.5 * vw - 0.5 * max(0.0, abs(slope_atr) - 1.2))
            if best is None or score > best.score:
                best = Line(kind, tf, float(t[i1]), float(p1), slope / TF_MS[tf], touches, (i1, i2),
                            float(score), float(slope_atr), int(age))
    return best


# ---------------- أحداث الكسر وإعادة الاختبار والارتداد (تُقاس على شموع 1h) ----------------
def _res_events(line, p1, a_tol, W):
    n = p1["n"]
    c, h, l, o, t, volr = p1["c"], p1["h"], p1["l"], p1["o"], p1["t"], p1["volr"]
    lv = line.at(t)
    d = (c - lv) / a_tol
    ev = {"state": "under", "dist": float(d[-1]), "line_now": float(lv[-1])}
    lo = n - W
    idx = np.nonzero(d[lo:] > PARAMS["brk_buf"])[0]
    if len(idx) == 0:
        if -0.6 <= d[-1] < 0:
            ev["state"] = "pressing"
        return ev
    j0 = lo + int(idx[0])
    ev.update(j0=j0, bars_since=n - 1 - j0, brk_vol=bool(volr[j0:j0 + 2].max() >= 1.3))
    if j0 + 1 < n and (d[j0 + 1:] < -0.3).any():
        ev["state"] = "failed"                            # كسر كاذب
        return ev
    jr = None
    if j0 + 1 < n:
        rt = (l[j0 + 1:] <= lv[j0 + 1:] + 0.35 * a_tol[j0 + 1:]) & \
             (l[j0 + 1:] >= lv[j0 + 1:] - 0.6 * a_tol[j0 + 1:]) & (d[j0 + 1:] >= -0.1)
        r = np.nonzero(rt)[0]
        if len(r):
            jr = j0 + 1 + int(r[-1])
    confirm = bool(d[-1] >= 0.1 and (c[-1] > o[-1] or c[-1] > h[-2]))
    if jr is not None:
        ev["retest_low"] = float(l[jr:].min())
        ev["state"] = "retest_ok" if (confirm and d[-1] <= 1.5) else ("retesting" if d[-1] <= 1.5 else "extended")
    elif 0 < d[-1] <= 2.0:
        ev["state"] = "fresh"
    else:
        ev["state"] = "extended"
    return ev


def _sup_events(line, p1, a_tol, W):
    n = p1["n"]
    c, h, l, o, t = p1["c"], p1["h"], p1["l"], p1["o"], p1["t"]
    lv = line.at(t)
    d = (c - lv) / a_tol
    ev = {"state": "above", "dist": float(d[-1]), "line_now": float(lv[-1])}
    lo = n - W
    idx = np.nonzero(d[lo:] < -PARAMS["brk_buf"])[0]
    if len(idx):
        j0 = lo + int(idx[0])
        ev.update(j0=j0, bars_since=n - 1 - j0)
        if d[-1] >= -0.1:
            ev["state"] = "reclaimed"                      # استعادة بعد كسر (فخ هبوطي)
        else:
            back = j0 + 1 < n and bool(((h[j0 + 1:] >= lv[j0 + 1:] - 0.35 * a_tol[j0 + 1:]) & (d[j0 + 1:] <= 0.1)).any())
            ev["state"] = "broken_retested" if back else "broken"
        return ev
    s3 = slice(n - 3, n)
    touched = bool(((l[s3] <= lv[s3] + 0.3 * a_tol[s3]) & (l[s3] >= lv[s3] - 0.6 * a_tol[s3]) & (c[s3] >= lv[s3])).any())
    confirm = bool(d[-1] >= 0.05 and (c[-1] > o[-1] or c[-1] > h[-2]))
    if touched and confirm and d[-1] <= 1.5:
        ev["state"] = "bounce"
    elif 0 <= d[-1] <= 0.6:
        ev["state"] = "testing"
    return ev


# ---------------- السياق الكامل ----------------
def trend_context(h1, h4):
    """يحلل 1h و4h. يرجع None إذا البيانات قصيرة. لا يستخدم أي شمعة غير مغلقة ولا قمة غير مؤكدة."""
    h4 = _align_4h(h1, h4)
    p1, p4 = _prep(h1, "1h"), _prep(h4, "4h")
    if p1 is None or p4 is None:
        return None
    n1, price, t_ref = p1["n"], float(p1["c"][-1]), float(p1["t"][-1])
    a1, a4 = float(p1["a"][-1]), float(p4["a"][-1])
    if not (a1 > 0 and a4 > 0):
        return None
    a_tol = {"1h": p1["a"], "4h": np.full(n1, a4)}
    lines, evs = [], []
    for tf, pv in (("1h", p1), ("4h", p4)):
        hi, lo = confirmed_pivots(pv)
        for kind, piv in (("resistance", hi), ("support", lo)):
            ln = _find_line(piv, kind, pv)
            if ln is None:
                continue
            fn = _res_events if kind == "resistance" else _sup_events
            ev = fn(ln, p1, a_tol[tf], EVAL_W[tf])
            lines.append(ln)
            evs.append((ln, ev))

    dyn_res, dyn_sup, flags = [], [], set()
    for ln, ev in evs:
        v, st = ev["line_now"], ev["state"]
        if ln.kind == "resistance":
            if st in ("under", "pressing") and v > price * 1.002:
                dyn_res.append(v)
            if st in ("retest_ok", "fresh", "retesting", "extended") and v < price:
                dyn_sup.append(v)
            if st == "failed":
                flags.add(f"failed_break_{ln.tf}")
        else:
            if st in ("broken", "broken_retested"):
                flags.add(f"support_broken_{ln.tf}")
                if v > price * 1.002:
                    dyn_res.append(v)
            elif st in ("above", "testing", "bounce", "reclaimed") and v < price:
                dyn_sup.append(v)

    def pick(kind, states, bonus_4h=1.3):
        c = [(ln, ev) for ln, ev in evs if ln.kind == kind and ev["state"] in states]
        if not c:
            return None
        c.sort(key=lambda x: (states.index(x[1]["state"]), -(x[0].score * (bonus_4h if x[0].tf == "4h" else 1.0))))
        ln, ev = c[0]
        return {"tf": ln.tf, "line": ln, "ev": ev, "touches": ln.n_touch, "slope_atr": ln.slope_atr,
                "state": ev["state"], "line_now": ev["line_now"], "age": ln.age}

    brk = pick("resistance", ["retest_ok", "fresh"])
    bounce = None
    b = pick("support", ["bounce"])
    if b and b["slope_atr"] >= -0.05:                      # لا نشتري ارتداداً من دعم هابط
        bounce = b

    ind = indicator_pack(p1["df"], p4["df"], brk["ev"].get("j0") if brk else None)
    ctx = {"price": price, "a1": a1, "a4": a4, "t_ref": t_ref, "brk": brk, "bounce": bounce,
           "dyn_res": min(dyn_res) if dyn_res else None, "dyn_sup": max(dyn_sup) if dyn_sup else None,
           "flags": sorted(flags), "ind": ind, "lines": evs}
    return ctx


def indicator_pack(h1, h4, brk_j0=None):
    c = h1.close
    price = float(c.iloc[-1])
    vw = vwap_session(h1).iloc[-1]
    ind = {"vwap": None if pd.isna(vw) else float(vw)}
    ind["above_vwap"] = bool(ind["vwap"] is not None and price > ind["vwap"])
    # AVWAP من أقوى قاع مؤكد خلال آخر 120 شمعة (مؤكد = لا تسريب)
    pv = _prep(h1, "1h")
    anchor = None
    if pv is not None:
        _, lows = confirmed_pivots(pv)
        lows = [(i, p) for i, p in lows if pv["n"] - i <= 120]
        if lows:
            anchor = min(lows, key=lambda z: z[1])[0]
    if anchor is not None:
        av = anchored_vwap(h1, anchor).iloc[-1]
        ind["avwap_low"] = None if pd.isna(av) else float(av)
    else:
        ind["avwap_low"] = None
    ind["above_avwap_low"] = bool(ind["avwap_low"] is not None and price > ind["avwap_low"])
    if brk_j0 is not None:
        av = anchored_vwap(h1, int(brk_j0)).iloc[-1]
        ind["avwap_brk"] = None if pd.isna(av) else float(av)
    else:
        ind["avwap_brk"] = None
    ind["above_avwap_brk"] = bool(ind["avwap_brk"] is not None and price >= ind["avwap_brk"])
    adx, pdi, mdi = adx_di(h1)
    ind.update(adx1=float(adx.iloc[-1]), adx1_rising=bool(adx.iloc[-1] > adx.iloc[-4]),
               di1_up=bool(pdi.iloc[-1] > mdi.iloc[-1]))
    adx4, pdi4, mdi4 = adx_di(h4)
    ind.update(adx4=float(adx4.iloc[-1]), di4_up=bool(pdi4.iloc[-1] > mdi4.iloc[-1]))
    ind["sq1"], ind["sq4"] = squeeze_state(h1), squeeze_state(h4)
    ind["obv_up"], ind["vol_pressure"] = volume_pressure(h1)
    ind["vol_ok"] = bool(ind["obv_up"] or ind["vol_pressure"] > 0.1)
    return ind


# ---------------- مساعدات للبوت ----------------
def describe(ctx, sig_key):
    """أسطر عربية قصيرة للرسالة."""
    if not ctx:
        return []
    ind, out = ctx["ind"], []
    s = ctx["brk"] if sig_key == "trendline_break_retest" else ctx["bounce"]
    if s:
        sl = "هابط" if s["slope_atr"] < -0.05 else "صاعد" if s["slope_atr"] > 0.05 else "أفقي"
        out.append(f"📈 خط {sl} على {s['tf']} | لمسات {s['touches']} | ميل {s['slope_atr']:+.2f} ATR/10 شموع")
    bits = [f"ADX1h {ind['adx1']:.0f}" + ("↑" if ind["adx1_rising"] else ""),
            "فوق VWAP" if ind["above_vwap"] else "تحت VWAP"]
    if ind["sq1"]["fired"]:
        bits.append("Squeeze انطلق")
    elif ind["sq1"]["on"]:
        bits.append("Squeeze مضغوط")
    bits.append("OBV داعم" if ind["vol_ok"] else "OBV ضعيف")
    out.append("📊 " + " | ".join(bits))
    return out


def signal_stop(ctx, key, a1):
    """وقف مقترح للإشارة (يُستخدم أيضاً في الباك تست). يرجع (stop, entry|None, etype)."""
    price = ctx["price"]
    if key == "trendline_break_retest" and ctx["brk"]:
        b = ctx["brk"]
        ln = b["line_now"]
        if b["state"] == "retest_ok":
            return min(ln, b["ev"].get("retest_low", ln)) - 0.4 * a1, price, "immediate"
        return ln - 0.5 * a1, ln + 0.25 * a1, "wait_retest"
    if key == "trendline_bounce" and ctx["bounce"]:
        ln = ctx["bounce"]["line_now"]
        return ln - 0.5 * a1, price, "immediate"
    return None, None, None
