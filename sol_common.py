"""
sol_common.py — أدوات مشتركة: قراءة الإعدادات + HTTP بحدّ معدل لكل مضيف.
(منفصل حتى تستعمله solana_bot.py و sol_onchain.py و solana_backtest.py دون استيراد دائري)
"""
import os
import time
import threading
import requests
from requests.adapters import HTTPAdapter


def env_f(name, default):
    try:
        return float(os.getenv(name, default) or default)
    except ValueError:
        return float(default)


def env_b(name, default):
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return bool(default)
    return v.strip().lower() in ("1", "true", "yes", "on")


S = requests.Session()
S.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=32))


class Limiter:
    """حدّ معدل مشترك بين الخيوط. penalize() يوقف الجميع بعد 429."""

    def __init__(self, rps):
        self.gap = 1.0 / rps if rps and rps > 0 else 0.0
        self.nxt = 0.0
        self.lock = threading.Lock()

    def wait(self):
        if not self.gap:
            with self.lock:
                w = self.nxt - time.time()
            if w > 0:
                time.sleep(w)
            return
        with self.lock:
            now = time.time()
            w = self.nxt - now
            self.nxt = max(now, self.nxt) + self.gap
        if w > 0:
            time.sleep(w)

    def penalize(self, seconds):
        with self.lock:
            self.nxt = max(self.nxt, time.time() + seconds)


# حدود موثّقة (تحقق 2026-12): DexScreener 300/د للأزواج و60/د للقوائم، GeckoTerminal 10–30/د (متعارض بين وثائقهم → نبدأ متحفظين)،
# Helius المجاني 2 طلب/ث للـ Enhanced و10 للـ RPC، Jupiter lite بلا مفتاح بحدّ منخفض.
LIM = {"x": Limiter(0.5), "dex": Limiter(4), "dexlist": Limiter(0.5),
       "gecko": Limiter(env_f("GECKO_RPS", 0.3)), "rug": Limiter(env_f("RUG_RPS", 1.5)),
       "rpc": Limiter(env_f("RPC_RPS", 5)), "jup": Limiter(env_f("JUP_RPS", 1.0)),
       "helius": Limiter(env_f("HELIUS_RPS", 1.5))}


def request(url, host, params=None, headers=None, tries=3, method="GET", json_body=None):
    """يرجع (status, json|None). يعيد المحاولة عند 429/5xx/أخطاء الشبكة. 4xx الأخرى تُرجَع كما هي."""
    for i in range(tries):
        try:
            LIM[host].wait()
            r = S.request(method, url, params=params, headers=headers, json=json_body, timeout=15)
            if r.status_code == 429:
                try:
                    wait = float(r.headers.get("Retry-After", 2 ** (i + 2)))
                except ValueError:
                    wait = 2 ** (i + 2)
                LIM[host].penalize(min(wait, 60))
                continue
            if r.status_code >= 500:
                time.sleep(2 ** i)
                continue
            try:
                data = r.json()
            except ValueError:
                data = None
            return r.status_code, data
        except (requests.ConnectionError, requests.Timeout):
            if i == tries - 1:
                raise
            time.sleep(2 ** i)
    raise RuntimeError(f"فشل الطلب بعد {tries} محاولات: {url.split('?')[0]}")


def get(url, host, params=None, headers=None, tries=3):
    st, data = request(url, host, params=params, headers=headers, tries=tries)
    if st >= 400:
        raise requests.HTTPError(f"{st} {url.split('?')[0]}")
    return data
