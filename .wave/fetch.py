"""시험용: 전 종목 긴 일봉 받기 + 정규장(KRX) 종가 출처 비교. 결과는 wave-dev-out 브랜치로만 보내요."""
import json, re, sys, time
from concurrent.futures import ThreadPoolExecutor
import numpy as np, pandas as pd, requests
sys.path.insert(0, ".")
import data
out = sys.argv[1]
# ── ① 종가 출처 비교(두 종목 · 12월 하순)
S = requests.Session(); S.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"})
P = {}
def t(k, f):
    try: P[k] = f()
    except Exception as e: P[k] = f"ERR {e.__class__.__name__} {str(e)[:160]}"
def raw(u, n=2200, **k):
    r = S.get(u, timeout=12, **k); return [r.status_code, r.content.decode("utf-8", "replace")[:n]]
for c, y in (("038290", "KQ"), ("005930", "KS")):
    t(c + " m.price", lambda: raw(f"https://m.stock.naver.com/api/stock/{c}/price", params={"pageSize": 10, "page": 1}))
    for tt in ("KRX", "NXT"):
        t(f"{c} chart {tt}", lambda: raw(f"https://api.stock.naver.com/chart/domestic/item/{c}/day", params={"startDateTime": "202612160000", "endDateTime": "202701010000", "tradeType": tt}))
    t(c + " sise_day", lambda: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", S.get("https://finance.naver.com/item/sise_day.naver", params={"code": c, "page": 1}, timeout=12).content.decode("euc-kr", "replace")))[:900])
    t(c + " yahoo", lambda: raw(f"https://query1.finance.yahoo.com/v8/finance/chart/{c}.{y}", 3500, params={"range": "1mo", "interval": "1d"}))
json.dump(P, open(f"{out}/probe.json", "w"), ensure_ascii=False, indent=1)
print({k: (v[0] if isinstance(v, list) else str(v)[:80]) for k, v in P.items()}, flush=True)
# ── ② 긴 일봉(앱과 같은 함수)
t0 = time.time(); uni = data.fetch_krx_universe(); codes = sorted({u["code"] for u in uni}); print("종목", len(codes), flush=True)
def one(c):
    for k in range(3):
        h = data.fetch_history(c, 2250)[1]
        if h is not None and not h.empty: return c, h
        time.sleep(1.5 * (k + 1))
    return c, None
A, miss = {}, []
with ThreadPoolExecutor(6) as ex:
    for i, (c, h) in enumerate(ex.map(one, codes)):
        if h is None: miss.append(c)
        else: A[c] = h
        if i % 500 == 0: print(i, round(time.time() - t0), flush=True)
ks = sorted(A); offs = np.cumsum([0] + [len(A[c]) for c in ks])
cat = lambda k: np.concatenate([pd.to_numeric(A[c][k], errors="coerce").fillna(0).to_numpy() for c in ks])
np.savez_compressed(f"{out}/px.npz", codes=np.array(ks), offs=offs, dates=np.concatenate([A[c]["date"].values.astype("datetime64[D]").astype("int32") for c in ks]),
                    **{k: cat(k).round().astype("int32") for k in ("open", "high", "close")})
np.savez_compressed(f"{out}/vol.npz", volume=cat("volume").round().astype("int64"))
json.dump({"n": len(ks), "miss": miss, "rows": int(offs[-1]), "secs": round(time.time() - t0), "names": {u["code"]: u["name"] for u in uni}}, open(f"{out}/meta.json", "w"), ensure_ascii=False)
print("끝", len(ks), len(miss), int(offs[-1]), round(time.time() - t0))
