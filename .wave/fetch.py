"""시험용: 2026-09-01부터 전 종목 정규장(KRX) 종가. 네이버 일별 시세의 '전일 대비'로 역산 + 마지막 날과 교차 확인은 야후."""
import gzip, json, sys, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor
import requests
sys.path.insert(0, ".")
import data
out = sys.argv[1]; t0 = time.time()
uni = data.fetch_krx_universe(); mk = {u["code"]: u["market"] for u in uni}; codes = sorted(mk)
num = lambda s: float(str(s).replace(",", ""))
def naver(c):
    rows = []
    for page in (1, 2):
        for k in range(3):
            try:
                r = data.session.get(f"https://m.stock.naver.com/api/stock/{c}/price", params={"pageSize": 60, "page": page}, timeout=10); r.raise_for_status(); js = r.json(); break
            except Exception: js = None; time.sleep(1 + k)
        if not js: break
        rows += [(x["localTradedAt"][:10], num(x["closePrice"]), num(x["compareToPreviousClosePrice"])) for x in js if x.get("closePrice")]
        if len(js) < 60: break
    return c, {rows[i + 1][0]: rows[i][1] - rows[i][2] for i in range(len(rows) - 1) if rows[i + 1][0] >= "2026-09-01"}, (rows[0][:2] if rows else None)
Y = requests.Session(); Y.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"}); KST = dt.timezone(dt.timedelta(hours=9))
def yahoo(c):
    u = f"https://query1.finance.yahoo.com/v8/finance/chart/{c}.{'KS' if mk[c] == '코스피' else 'KQ'}"
    for k in range(4):
        try:
            r = Y.get(u, params={"range": "6mo", "interval": "1d"}, timeout=12)
            if r.status_code == 404: return c, None
            if r.status_code != 200: time.sleep(3 * (k + 1)); continue
            x = r.json()["chart"]["result"][0]; cl = x["indicators"]["quote"][0]["close"]
            return c, {dt.datetime.fromtimestamp(t, KST).strftime("%Y-%m-%d"): v for t, v in zip(x["timestamp"], cl) if v}
        except Exception: time.sleep(1 + k)
    return c, None
with ThreadPoolExecutor(8) as ex: N = {c: (a, b) for c, a, b in ex.map(naver, codes)}
print("네이버", len(N), sum(bool(v[0]) for v in N.values()), round(time.time() - t0), flush=True)
with ThreadPoolExecutor(6) as ex: YH = dict(ex.map(yahoo, codes))
print("야후", sum(bool(v) for v in YH.values()), round(time.time() - t0), flush=True)
json.dump({"naver": N, "yahoo": {c: {d: v for d, v in (x or {}).items() if d >= "2026-09-01"} for c, x in YH.items()}}, gzip.open(f"{out}/krx.json.gz", "wt"), separators=(",", ":"))
