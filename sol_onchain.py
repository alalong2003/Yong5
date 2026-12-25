"""
sol_onchain.py — طبقة السلسلة والحماية من الاحتيال لبوت سولانا.

المصادر (كلها بلا مفتاح إلا Helius):
  • Solana RPC            : صلاحيات mint/freeze + إضافات Token-2022 (رسوم تحويل، permanent delegate)
  • RugCheck (/report)    : كبار الحاملون (insider)، المطوّر، السيولة المقفلة، rugged، عدد الحاملين
  • Jupiter lite-api      : محاكاة شراء ثم بيع بالدولار → مسار بيع موجود؟ وكم تكلف الدورة كاملة (رسوم+انزلاق) فعلاً
  • Helius (اختياري)      : صفقات الحوض المُحلَّلة → محافظ كبيرة، wash trading، بيع المطوّر/المطلعين
  • ذاكرة السوق (محلية)   : لقطات السيولة/الحاملين عبر الدورات → سحب سيولة، نمو الحاملين، دخول سيولة

لا بيانات وهمية: ما لا يمكن التحقق منه يُسجَّل في unverified ولا يُخمَّن.
"""
import os
import json
import math
import time
from sol_common import request, get, env_f, env_b

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
RUG = "https://api.rugcheck.xyz/v1"
HELIUS_KEY = os.getenv("HELIUS_API_KEY", "")
RPC_URL = os.getenv("SOL_RPC") or (f"https://mainnet.helius-rpc.com/?api-key={HELIUS_KEY}" if HELIUS_KEY
                                   else "https://api.mainnet-beta.solana.com")
JUP_KEY = os.getenv("JUP_API_KEY", "")
JUP_BASE = os.getenv("JUP_BASE") or ("https://api.jup.ag/swap/v1" if JUP_KEY else "https://lite-api.jup.ag/swap/v1")

# عناوين برامج/صلاحيات AMM وعناوين الحرق: لا تُحتسب «تركّزاً» لأنها حوض السيولة لا مستثمر
AMM_AUTH = {"5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",   # Raydium AMM v4 authority
            "GpMZbSM2GgvTKHJirzeGfMFoaZ8UR2X7F4v8vHTvxFbL",   # Raydium CPMM authority
            "1nc1nerator11111111111111111111111111111111", "11111111111111111111111111111111"}

# عتبات (قابلة للضبط بالبيئة)
TOP1_MAX = env_f("TOP1_MAX", 15)            # أكبر حامل (بعد استبعاد الحوض/الحرق) %
TOP10_MAX = env_f("TOP10_MAX", 55)
INSIDER_MAX = env_f("INSIDER_MAX", 25)      # مجموع المطلعين %
CREATOR_MAX = env_f("CREATOR_MAX", 10)      # ما يملكه المطوّر %
MAX_ROUNDTRIP = env_f("MAX_ROUNDTRIP", 12)  # أقصى خسارة (شراء ثم بيع فوراً) %
LIQ_PULL_PCT = env_f("LIQ_PULL_PCT", 35)    # هبوط سيولة خلال ساعة يُعدّ سحباً
LP_FATAL = env_b("LP_FATAL", True)          # سيولة غير مقفلة/محروقة (<30%) = رفض
WHALE_USD = env_f("WHALE_USD", 1500)
WHALE_LIQ_PCT = env_f("WHALE_LIQ_PCT", 1.5)
REQUIRE_SELL_QUOTE = env_b("REQUIRE_SELL_QUOTE", True)
FATAL_WORDS = ("honeypot", "rugged", "freeze authority", "mint authority")


def scale(x, lo, hi):
    """0..100 خطياً بين lo و hi."""
    if x is None or hi == lo:
        return 0.0
    return max(0.0, min(1.0, (x - lo) / (hi - lo))) * 100.0


# ---------------- Solana RPC ----------------
def rpc(method, params):
    st, d = request(RPC_URL, "rpc", method="POST",
                    json_body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if st != 200 or not d or "result" not in d:
        raise RuntimeError(f"rpc {method}: {st}")
    return d["result"]


def mint_info(mint):
    """صلاحيات العقد من السلسلة مباشرة (أوثق مصدر)."""
    v = rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])["value"]
    inf = v["data"]["parsed"]["info"]
    out = {"mint_auth": inf.get("mintAuthority"), "freeze_auth": inf.get("freezeAuthority"),
           "supply": int(inf.get("supply") or 0), "decimals": inf.get("decimals"),
           "token2022": v.get("owner") == TOKEN_2022, "transfer_fee_pct": 0.0, "perm_delegate": None}
    for e in inf.get("extensions") or []:
        name, st = e.get("extension"), e.get("state") or {}
        if name == "transferFeeConfig":
            nf = st.get("newerTransferFee") or st.get("olderTransferFee") or {}
            out["transfer_fee_pct"] = float(nf.get("transferFeeBasisPoints") or 0) / 100.0
        elif name == "permanentDelegate":
            out["perm_delegate"] = st.get("delegate")
    return out


# ---------------- RugCheck ----------------
def parse_rugcheck(d):
    """يطبّع تقرير RugCheck الكامل أو الملخّص. الحقول الناقصة تبقى None (لا تخمين)."""
    tok = d.get("token") or {}
    supply = float(tok.get("supply") or 0)
    vaults = set()
    best_lp, best_liq = None, -1.0
    for m in d.get("markets") or []:
        for k in ("liquidityA", "liquidityB", "pubkey", "liquidityAAccount", "liquidityBAccount"):
            if isinstance(m.get(k), str):
                vaults.add(m[k])
        lp = m.get("lp") or {}
        if lp.get("lpLockedPct") is not None:
            liq = float(lp.get("lpTotalUSD") or lp.get("lpLockedUSD") or 0)
            if liq > best_liq:
                best_lp, best_liq = float(lp["lpLockedPct"]), liq
    top, rows = [], d.get("topHolders")
    for h in rows or []:
        addr, owner = h.get("address") or "", h.get("owner") or ""
        if addr in vaults or owner in vaults or owner in AMM_AUTH or addr in AMM_AUTH:
            continue                                       # حوض السيولة/الحرق ليس مستثمراً
        top.append({"owner": owner or addr, "pct": float(h.get("pct") or 0), "insider": bool(h.get("insider"))})
    top.sort(key=lambda x: -x["pct"])
    creator_pct = None
    if supply > 0 and d.get("creatorBalance") is not None:
        creator_pct = float(d["creatorBalance"]) / supply * 100.0
    lp = d.get("lpLockedPct")
    lp = float(lp) if lp is not None else best_lp
    ins = d.get("insiderNetworks")
    ins_n = len(ins) if isinstance(ins, list) else (int(ins) if isinstance(ins, (int, float)) else None)
    tf = d.get("transferFee") or {}
    known = ("mintAuthority" in d) or ("mintAuthority" in tok)
    return {"ok": True, "score": d.get("score_normalised"),
            "risks": [{"name": str(r.get("name", "")), "level": r.get("level", ""), "desc": r.get("description", "")}
                      for r in d.get("risks") or []],
            "total_holders": d.get("totalHolders"), "top": top,
            "has_holders": rows is not None and len(rows) > 0,
            "top1": top[0]["pct"] if top else None,
            "top5": sum(x["pct"] for x in top[:5]) if top else None,
            "top10": sum(x["pct"] for x in top[:10]) if top else None,
            "insider_pct": sum(x["pct"] for x in top if x["insider"]) if top else None,
            "insider_owners": {x["owner"] for x in top if x["insider"]},
            "creator": d.get("creator"), "creator_pct": creator_pct, "lp_locked_pct": lp,
            "rugged": bool(d.get("rugged")), "insider_networks": ins_n,
            "transfer_fee_pct": float(tf.get("pct") or 0) if isinstance(tf, dict) else 0.0,
            "auth_known": known,
            "mint_auth": d.get("mintAuthority") or tok.get("mintAuthority"),
            "freeze_auth": d.get("freezeAuthority") or tok.get("freezeAuthority")}


def rugcheck(mint):
    try:
        return parse_rugcheck(get(f"{RUG}/tokens/{mint}/report", "rug"))
    except Exception:
        d = get(f"{RUG}/tokens/{mint}/report/summary", "rug")          # احتياط: ملخّص بلا كبار الحاملين
        r = parse_rugcheck(d)
        r["partial"] = True
        return r


# ---------------- Jupiter: مسار البيع والتكلفة الحقيقية ----------------
def jupiter_roundtrip(mint, usd=100.0):
    """يحاكي شراء `usd` ثم بيع الكمية نفسها. يرجع ok/buy_ok/sell_ok/loss_pct/routes أو error (للتعذّر الشبكي)."""
    hdr = {"x-api-key": JUP_KEY} if JUP_KEY else None
    amt = int(usd * 1_000_000)

    def quote(i, o, a):
        st, d = request(f"{JUP_BASE}/quote", "jup", headers=hdr,
                        params={"inputMint": i, "outputMint": o, "amount": a, "slippageBps": 300,
                                "restrictIntermediateTokens": "true"})
        return st, d

    try:
        st, d = quote(USDC, mint, amt)
    except Exception as e:
        return {"ok": False, "error": type(e).__name__}
    if st != 200 or not d or "outAmount" not in d:
        if st in (400, 404) and d:                       # لا مسار = قرار قاطع وليس تعذّراً
            return {"ok": False, "buy_ok": False, "sell_ok": False, "no_route": True, "msg": str(d.get("error", ""))[:80]}
        return {"ok": False, "error": f"http {st}"}
    out_tokens = int(d["outAmount"])
    routes = [(p.get("swapInfo") or {}).get("label", "") for p in d.get("routePlan") or []]
    try:
        st2, d2 = quote(mint, USDC, out_tokens)
    except Exception as e:
        return {"ok": False, "buy_ok": True, "error": type(e).__name__}
    if st2 != 200 or not d2 or "outAmount" not in d2:
        if st2 in (400, 404) and d2:
            return {"ok": False, "buy_ok": True, "sell_ok": False, "no_route": True, "msg": str(d2.get("error", ""))[:80]}
        return {"ok": False, "buy_ok": True, "error": f"http {st2}"}
    back = int(d2["outAmount"])
    return {"ok": True, "buy_ok": True, "sell_ok": True, "loss_pct": (amt - back) / amt * 100.0,
            "routes": [r for r in routes if r][:3]}


# ---------------- صفقات الحوض (Helius) ----------------
def fetch_swaps(pool):
    if not HELIUS_KEY:
        return None
    d = get(f"https://api.helius.xyz/v0/addresses/{pool}/transactions", "helius",
            params={"api-key": HELIUS_KEY, "limit": 100, "type": "SWAP"})
    return d if isinstance(d, list) else None


def parse_swaps(txs, mint, price, liq, creator=None, insiders=(), now=None, window_s=3600):
    """تحليل صفقات الحوض. الاتجاه يُستنتج من دافع الرسوم (feePayer) — تقريب موثوق لمعظم المسارات المباشرة وعبر Jupiter."""
    now = now or time.time()
    trades = []
    for tx in txs or []:
        ts = tx.get("timestamp") or 0
        if now - ts > window_s:
            continue
        payer = tx.get("feePayer")
        for tr in tx.get("tokenTransfers") or []:
            if tr.get("mint") != mint:
                continue
            usd = float(tr.get("tokenAmount") or 0) * price
            if tr.get("toUserAccount") == payer:
                trades.append((ts, payer, "buy", usd))
                break
            if tr.get("fromUserAccount") == payer:
                trades.append((ts, payer, "sell", usd))
                break
    n = len(trades)
    out = {"n": n, "covered_s": 0, "truncated": bool(txs and len(txs) >= 100)}
    if n == 0:
        return out
    w = {}
    for ts, p, side, usd in sorted(trades):
        r = w.setdefault(p, {"b": 0.0, "s": 0.0, "nb": 0, "ns": 0, "first": ts, "side": side})
        if side == "buy":
            r["b"] += usd
            r["nb"] += 1
        else:
            r["s"] += usd
            r["ns"] += 1
    thr = max(WHALE_USD, WHALE_LIQ_PCT / 100.0 * liq)
    buy_usd = sum(r["b"] for r in w.values())
    sell_usd = sum(r["s"] for r in w.values())
    tot = max(buy_usd + sell_usd, 1e-9)
    wb = [(p, r["b"]) for p, r in w.items() if r["b"] >= thr]
    ws = [(p, r["s"]) for p, r in w.items() if r["s"] >= thr]
    rt = sum(r["b"] + r["s"] for r in w.values()
             if r["nb"] >= 2 and r["ns"] >= 2 and min(r["b"], r["s"]) / max(r["b"], r["s"], 1e-9) >= 0.6)
    uniq = len(w)
    wallets = sorted(w.items(), key=lambda kv: kv[1]["first"])
    k = max(3, len(wallets) // 3)
    early, late = wallets[:k], wallets[k:]
    e_buy = sum(r["b"] for p, r in early if r["side"] == "buy")
    e_sell = sum(r["s"] for p, r in early if r["side"] == "buy")
    l_buy, l_sell = sum(r["b"] for _, r in late), sum(r["s"] for _, r in late)
    ins = set(insiders or ())
    out.update({
        "covered_s": max(t[0] for t in trades) - min(t[0] for t in trades),
        "unique_buyers": sum(1 for r in w.values() if r["nb"]), "unique_sellers": sum(1 for r in w.values() if r["ns"]),
        "buy_usd": buy_usd, "sell_usd": sell_usd, "net_usd": buy_usd - sell_usd, "whale_thr": thr,
        "whale_buy_usd": sum(x for _, x in wb), "whale_sell_usd": sum(x for _, x in ws),
        "whale_buyers": len(wb), "whale_sellers": len(ws),
        "whale_net": sum(x for _, x in wb) - sum(x for _, x in ws),
        "largest_buy_usd": max((r["b"] for r in w.values()), default=0.0),
        "roundtrip_share": rt / tot, "uniq_ratio": uniq / n,
        "wash": bool(rt / tot >= 0.35 or (n >= 40 and uniq / n < 0.25)),
        "dev_sold_usd": w[creator]["s"] if creator in w else 0.0,
        "insider_sold_usd": sum(r["s"] for p, r in w.items() if p in ins),
        "early_dist": bool(e_buy > 0 and e_sell >= 0.5 * e_buy and e_sell >= 300 and l_buy > l_sell and len(late) >= 3)})
    out["largest_buy_pct_liq"] = out["largest_buy_usd"] / liq * 100.0 if liq > 0 else 0.0
    return out


def wash_proxy(info, total_holders):
    """بدون صفقات: مؤشرات تلاعب بالحجم من DexScreener + RugCheck. يرجع (severity 0/1/2, نص)."""
    liq, vol, tx = max(info["liq"], 1), info["vol24"], max(info["tx24"], 1)
    notes, sev = [], 0
    if vol / liq > 150:
        sev, notes = 2, [f"حجم 24س = {vol / liq:.0f}× السيولة (غير طبيعي)"]
    elif vol / liq > 60:
        sev, notes = max(sev, 1), [f"حجم 24س = {vol / liq:.0f}× السيولة (مرتفع جداً)"]
    avg = vol / tx
    if avg > 0.04 * liq and tx >= 100:
        sev = max(sev, 1)
        notes.append(f"متوسط الصفقة ${avg:,.0f} كبير مقارنة بالسيولة")
    if total_holders and total_holders > 0 and tx / total_holders > 25:
        sev = max(sev, 1)
        notes.append(f"{tx / total_holders:.0f} صفقة لكل حامل (نشاط دائري محتمل)")
    return sev, "؛ ".join(notes)


# ---------------- ذاكرة السوق ----------------
class Memory:
    """لقطات [ts, liq, price, holders, vol1] لكل عملة عبر الدورات (تُحفظ في sol_data/memory.json)."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                self.d = json.load(f)
        except Exception:
            self.d = {}

    def add(self, mint, ts, liq=None, price=None, holders=None, vol1=None):
        s = self.d.setdefault(mint, [])
        if s and ts - s[-1][0] < 120:                      # لا لقطتان خلال دقيقتين
            if holders is not None and s[-1][3] is None:
                s[-1][3] = holders
            return
        s.append([ts, liq, price, holders, vol1])
        del s[:-400]

    def _ref(self, mint, idx, minutes, now):
        s = [r for r in self.d.get(mint, []) if r[idx] is not None]
        if len(s) < 2:
            return None
        cur = s[-1]
        target = now - minutes * 60
        ref = min(s[:-1], key=lambda r: abs(r[0] - target))
        if abs(ref[0] - target) > minutes * 60 * 0.5 or cur[0] - ref[0] < minutes * 60 * 0.4:
            return None
        return cur, ref

    def change_pct(self, mint, field, minutes, now=None):
        idx = {"liq": 1, "price": 2, "holders": 3, "vol1": 4}[field]
        r = self._ref(mint, idx, minutes, now or time.time())
        if not r or not r[1][idx]:
            return None
        return (r[0][idx] / r[1][idx] - 1) * 100.0

    def save(self, keep_h=48, now=None):
        now = now or time.time()
        self.d = {m: s for m, s in self.d.items() if s and now - s[-1][0] < keep_h * 3600}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.d, f)
        os.replace(tmp, self.path)


# ---------------- التقييم الإلزامي للمخاطر ----------------
def assess_risk(info, auth, rug, jup, swaps, liq_chg60, holders_chg=None):
    """يرجع dict: fatal/high/warn/strong/unverified/safety_score. أي fatal أو high≥2 أو unverified-أساسي = لا توصية."""
    fatal, high, warn, strong, unv = [], [], [], [], []
    # 1) الصلاحيات (RPC أولاً ثم RugCheck)
    ma = fa = None
    known = False
    if auth:
        ma, fa, known = auth["mint_auth"], auth["freeze_auth"], True
    elif rug and rug.get("auth_known"):
        ma, fa, known = rug["mint_auth"], rug["freeze_auth"], True
    if not known:
        unv.append("صلاحيات mint/freeze")
    else:
        if ma:
            fatal.append("صلاحية الإصدار (Mint) مفعّلة: يمكن طباعة كمية جديدة وإغراق السعر")
        if fa:
            fatal.append("صلاحية التجميد (Freeze) مفعّلة: يمكن تجميد محفظتك ومنع البيع")
        if not ma and not fa:
            strong.append("Mint وFreeze ملغاتان")
    if auth:
        if auth.get("perm_delegate"):
            fatal.append("Permanent Delegate: جهة قادرة على نقل/حرق رصيدك")
        if auth.get("transfer_fee_pct", 0) > 5:
            fatal.append(f"رسوم تحويل على التوكن {auth['transfer_fee_pct']:.1f}%")
    # 2) RugCheck: rugged/honeypot/توزيع الملكية/المطوّر/السيولة
    holders_ok = False
    if rug:
        if rug["rugged"]:
            fatal.append("RugCheck: العملة مُعلَّمة rugged")
        for r in rug["risks"]:
            if any(w in r["name"].lower() for w in FATAL_WORDS) and r["level"] in ("danger", "warn", ""):
                if "authority" not in r["name"].lower() or not known:
                    fatal.append(f"RugCheck: {r['name']}")
        if rug.get("transfer_fee_pct", 0) > 5:
            fatal.append(f"رسوم تحويل {rug['transfer_fee_pct']:.1f}%")
        if rug["has_holders"] and not rug.get("partial"):
            holders_ok = True
            t1, t10, ip, cp = rug["top1"], rug["top10"], rug["insider_pct"], rug["creator_pct"]
            if t1 is not None and t1 > TOP1_MAX:
                fatal.append(f"أكبر حامل يملك {t1:.1f}% (الحد {TOP1_MAX:g}%)")
            elif t1 is not None and t1 > TOP1_MAX * 0.55:
                warn.append(f"أكبر حامل {t1:.1f}%")
            if t10 is not None and t10 > TOP10_MAX:
                fatal.append(f"أكبر 10 حاملين يملكون {t10:.0f}% (الحد {TOP10_MAX:g}%)")
            elif t10 is not None and t10 > TOP10_MAX * 0.72:
                warn.append(f"تركّز مرتفع: أكبر 10 = {t10:.0f}%")
            if ip is not None and ip > INSIDER_MAX:
                fatal.append(f"محافظ مطّلعين (insiders) تملك {ip:.0f}%")
            elif ip:
                warn.append(f"مطّلعون يملكون {ip:.0f}%")
            if cp is not None and cp > CREATOR_MAX:
                fatal.append(f"المطوّر ما زال يملك {cp:.1f}%")
            elif cp:
                warn.append(f"المطوّر يملك {cp:.1f}%")
            if t10 is not None and t10 <= TOP10_MAX * 0.6 and (t1 or 0) <= TOP1_MAX * 0.5:
                strong.append(f"توزيع جيد (أكبر 10 = {t10:.0f}%)")
        if rug.get("insider_networks"):
            high.append(f"شبكات محافظ مترابطة (insider networks): {rug['insider_networks']}")
        lp = rug.get("lp_locked_pct")
        if lp is None:
            warn.append("نسبة قفل السيولة غير معروفة")
        elif lp < 30:
            (fatal if LP_FATAL else high).append(f"السيولة غير مقفلة/محروقة ({lp:.0f}%): خطر سحب السيولة (Rug Pull)")
        elif lp >= 90:
            strong.append(f"السيولة مقفلة/محروقة {lp:.0f}%")
        for r in rug["risks"]:
            if r["level"] == "danger" and not any(w in r["name"].lower() for w in FATAL_WORDS):
                warn.append(f"RugCheck: {r['name']}")
    if not holders_ok:
        unv.append("توزيع الحاملين وتركّز الملكية")
    # 3) Jupiter: مسار بيع + تكلفة الدورة
    loss = None
    if jup:
        if jup.get("no_route"):
            fatal.append("لا يوجد مسار بيع/شراء على Jupiter (مخاطر Honeypot أو تعذّر البيع)")
        elif jup.get("ok"):
            loss = jup["loss_pct"]
            if loss > MAX_ROUNDTRIP:
                fatal.append(f"خسارة شراء ثم بيع فوراً {loss:.1f}% (الحد {MAX_ROUNDTRIP:g}%): انزلاق/ضريبة خفية")
            elif loss > MAX_ROUNDTRIP * 0.6:
                warn.append(f"تكلفة دورة الشراء والبيع مرتفعة {loss:.1f}%")
            else:
                strong.append(f"مسار بيع مؤكَّد (تكلفة الدورة {loss:.1f}%)")
        else:
            if REQUIRE_SELL_QUOTE:
                unv.append("مسار البيع عبر Jupiter")
    elif REQUIRE_SELL_QUOTE:
        unv.append("مسار البيع عبر Jupiter")
    # 4) سحب السيولة
    if liq_chg60 is not None:
        if liq_chg60 <= -LIQ_PULL_PCT:
            fatal.append(f"سيولة الحوض هبطت {liq_chg60:.0f}% خلال ساعة (سحب سيولة)")
        elif liq_chg60 <= -15:
            high.append(f"سيولة الحوض هبطت {liq_chg60:.0f}% خلال ساعة")
        elif liq_chg60 >= 10:
            strong.append(f"سيولة تدخل الحوض (+{liq_chg60:.0f}%/ساعة)")
    # 5) تداول وهمي
    th = rug.get("total_holders") if rug else None
    sev, note = wash_proxy(info, th)
    if sev == 2:
        fatal.append("تلاعب محتمل بحجم التداول: " + note)
    elif sev == 1:
        warn.append("تحذير حجم: " + note)
    # 6) صفقات الحوض (إن وُجد Helius). بيع المطوّر/المطلعين خطر مهما قلّت العيّنة؛ التلاعب والحيتان تحتاج ≥15 صفقة
    if swaps and swaps.get("n", 0) >= 1:
        if swaps["dev_sold_usd"] >= max(500, 0.03 * info["liq"]):
            fatal.append(f"المطوّر يبيع الآن (${swaps['dev_sold_usd']:,.0f} آخر ساعة)")
        if swaps["insider_sold_usd"] >= max(500, 0.03 * info["liq"]):
            fatal.append(f"مطّلعون يبيعون (${swaps['insider_sold_usd']:,.0f} آخر ساعة)")
    if swaps and swaps.get("n", 0) >= 15:
        if swaps["wash"]:
            fatal.append(f"Wash Trading: {swaps['roundtrip_share'] * 100:.0f}% من الحجم محافظ تشتري وتبيع لنفسها")
        if swaps["early_dist"]:
            fatal.append("محافظ دخلت مبكراً تبيع الآن على المشترين الجدد (نمط توزيع)")
        if swaps["whale_net"] < -max(swaps["whale_thr"], 0.02 * info["liq"]):
            high.append(f"صافي بيع من محافظ كبيرة (${-swaps['whale_net']:,.0f})")
    # 7) الحاملون
    if holders_chg is not None and holders_chg <= -3:
        high.append(f"عدد الحاملين ينخفض ({holders_chg:.1f}%)")
    if len(high) >= 2:
        fatal.append("تعدد إشارات الخطر العالي: " + " + ".join(high[:3]))
    sc = 100.0 - 10 * len(warn) - 25 * len(high)
    if rug and rug.get("top10") is not None:
        sc -= max(0.0, rug["top10"] - 35) * 0.6
    if rug and rug.get("insider_pct"):
        sc -= rug["insider_pct"] * 0.8
    if loss:
        sc -= max(0.0, loss) * 2
    sc = 0.0 if fatal else max(0.0, min(100.0, sc))
    return {"fatal": fatal, "high": high, "warn": warn, "strong": strong, "unverified": unv,
            "safety_score": sc, "roundtrip_loss": loss}


# ---------------- درجة تدفق الأموال والاهتمام ----------------
def flow_score(info, liq_chg60, holders_chg, swaps, xm=None):
    """0..100 + قائمة بيانات ناقصة. المكوّنات الناقصة لا تُخمَّن بل يُعاد توزيع الأوزان على المتاح."""
    parts, gaps, why = [], [], []
    base = max(info.get("vol6", 0) / 6.0, 1.0)
    accel = info["vol1"] / base
    parts.append((25, scale(accel, 1.0, 4.0)))
    if accel >= 2:
        why.append(f"تسارع حجم التداول {accel:.1f}× متوسط 6 ساعات")
    parts.append((20, scale(info["buy_ratio1"], 1.0, 2.0)))
    if info["buy_ratio1"] >= 1.3:
        why.append(f"ضغط شراء {info['buy_ratio1']:.1f}×")
    if liq_chg60 is not None:
        parts.append((20, scale(liq_chg60, 0, 25)))
        if liq_chg60 >= 10:
            why.append(f"دخول سيولة +{liq_chg60:.0f}%/ساعة")
    else:
        gaps.append("نمو السيولة (يحتاج دورات متتالية)")
    if holders_chg is not None:
        parts.append((15, scale(holders_chg, 0, 8)))
        if holders_chg >= 3:
            why.append(f"نمو الحاملين +{holders_chg:.1f}%/ساعة")
    else:
        gaps.append("نمو الحاملين (يحتاج دورات متتالية)")
    if swaps and swaps.get("n", 0) >= 15:
        parts.append((20, scale(swaps["whale_net"] / max(info["liq"], 1) * 100, -2, 3)))
        if swaps["whale_net"] > 0 and swaps["whale_buyers"] >= 2:
            why.append(f"دخول أموال محافظ كبيرة (${swaps['whale_net']:,.0f} صافي، {swaps['whale_buyers']} محافظ)")
    else:
        gaps.append("حركة المحافظ الكبيرة (تحتاج HELIUS_API_KEY)")
    if xm:
        parts.append((10, scale(xm["mult"], 1.0, 6.0)))
    tw = sum(w for w, _ in parts)
    return (sum(w * v for w, v in parts) / tw if tw else 0.0), gaps, why


def liquidity_quality(info, loss):
    p = [(40, scale(math.log10(max(info["liq"], 1)), math.log10(20_000), math.log10(400_000)))]
    if info["mcap"] > 0:
        p.append((20, scale(info["liq"] / info["mcap"], 0.04, 0.25)))
    if loss is not None:
        p.append((40, scale(-loss, -8.0, -1.0)))
    tw = sum(w for w, _ in p)
    return sum(w * v for w, v in p) / tw
