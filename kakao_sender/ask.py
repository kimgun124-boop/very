"""💬 카톡방에 종목명을 적으면 답해요: 지씨지놈 / 지씨지놈 프로티나 안랩 / 지씨지놈 분석 · 매수 가능? · 차트.

판단 문구의 기준은 전 종목 일봉으로 확인했어요(2026-04-07~12-15, 20일 평균 거래대금 10억↑, 16만 6천여 건, 이후 10거래일을 같은 날 전체 평균과 비교):
- 과열(5일선 +15%↑ · 20일선 +40%↑ · 5일선 +8%↑이면서 거래대금 3배↑): 평균 2.9%p 뒤졌고 기간을 반으로 나눠도 둘 다 마이너스. 97%는 5거래일 안에 5일선에 닿았어요
- 상승 추세 + 52주 고가 10% 이내 + 과열 아님: 평균 3.1%p 앞섰지만 앞 기간 +4.0, 뒤 기간 0.0이라 늘 그렇진 않아요
- 상승 추세지만 고가에서 10% 넘게 아래: 평균 0.9%p 뒤졌어요
- 10일선 이탈 · 숨 고르기 · 20일선 아래: 시장과 차이가 거의 없었어요 → '더 떨어진다'고 쓰지 않고, 추세추종 원칙(보류·지지 확인)으로만 말해요
하락장이 낀 8개월치라 확률을 답장에 숫자로 적지는 않아요.
"""
from __future__ import annotations

import io
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

import ports

ASK_VERSION = "2027-01-02-a1"
RAW = f"https://raw.githubusercontent.com/{ports.REPO}"
MAX_STOCKS = 5
HOT5, HOT20, HOT5_TV, HOT_TV = 15.0, 40.0, 8.0, 3.0
NEAR_HIGH = -10.0
MARKET_MOVE = 2.0                       # 지수가 이만큼(%) 넘게 움직인 날은 시장 이야기를 붙여요
IA_VOL, IA_CHG, IA_N = 1.5, 3.0, 3      # 보드 인더스트리 액션 기준(data.IA_DEFAULTS)과 같아요
IA_SHARE = 0.15                         # 산업 전체 종목(20~40개)으로 세니까 15% 이상이 함께 터졌을 때만
SHORT = {"삼전": "삼성전자", "하이닉스": "SK하이닉스", "하닉": "SK하이닉스", "현차": "현대차", "엔솔": "LG에너지솔루션", "LG엔솔": "LG에너지솔루션", "삼바": "삼성바이오로직스",
         "에코비엠": "에코프로비엠", "한화에어로": "한화에어로스페이스", "두에빌": "두산에너빌리티", "레인보우": "레인보우로보틱스", "네이버": "NAVER", "LG CNS": "LG씨엔에스", "LIG넥스원": "LIG디펜스앤에어로스페이스", "엔씨소프트": "NC", "포스코홀딩스": "POSCO홀딩스"}
# 이름이 흔한 말과 같은 종목은 한 단어만 적었을 때 대답하지 않아요('대상 분석'처럼 뒤에 붙이거나 다른 종목과 같이 적으면 대답해요)
COMMON = {"원", "대상", "전방", "남성", "진도", "태양", "노을", "영광", "신흥", "우성", "성우", "대원", "레몬", "삼일", "채비", "핑거", "나노", "대교", "동서", "동양", "카스", "화신", "선진",
          "서원", "신원", "동방", "백산", "대동", "흥국", "진영", "서산", "유신", "태광", "미래산업", "오늘이엔엠", "캐리", "포톤", "딜리", "디오", "하스", "베셀"}
_TAIL = re.compile(r"\s*(분석|차트|매수\s*가능(?:해|한가|할까|한가요|해요)?|매수\s*각|사도\s*(?:돼|되나|될까|되나요|돼요))\s*[?？]*$")
won = lambda v: f"{v:,.0f}원"  # noqa: E731


# ─────────────────────────── 이름 찾기 ───────────────────────────
_N: dict = {"at": 0.0, "map": {}}


def names() -> dict:
    """{띄어쓰기 뺀 이름: (코드, 이름, 시장)}. 아침 묶음(6시간마다)에서 만들어요. 카톡 글마다 네이버에 묻지 않아요."""
    if time.time() - _N["at"] < (6 * 3600 if _N["map"] else 300):
        return _N["map"]
    _N["at"] = time.time()
    p = ports._pack()
    m = {}
    try:
        import numpy as np
        r = requests.get(f"{RAW}/warm/etf.npz", timeout=60)
        r.raise_for_status()
        for u in json.loads(str(np.load(io.BytesIO(r.content), allow_pickle=False)["uni"])):
            m[ports.norm(u["name"])] = (u["code"], u["name"], "ETF")
    except Exception:  # noqa: BLE001 — ETF 이름은 못 받아도 돼요
        pass
    for c, n in p.get("names") or []:
        m[ports.norm(n)] = (c, n, (p.get("market") or {}).get(c, ""))
    for a, n in SHORT.items():
        if ports.norm(n) in m:
            m.setdefault(ports.norm(a), m[ports.norm(n)])
    if p.get("names"):
        _N["map"] = m
    return _N["map"]


def parse(text: str) -> dict | None:
    """카톡 글 → {'kind': 'info'|'full'|'buy'|'chart', 'stocks': [(코드, 이름, 시장)]} / {'kind': 'miss', ...} / 종목 얘기가 아니면 None."""
    text = (text or "").strip()
    if not text or "\n" in text or len(text) > 60 or text.startswith((ports.BOT, "📸", "📊")):
        return None
    m = names()
    if not m:
        return None
    t = _TAIL.search(text)
    kind = "info" if not t else {"분": "full", "차": "chart"}.get(t[1][0], "buy")
    body = re.sub(r"[?？!~]+$", "", text[:t.start()] if t else text).strip()
    if not body:
        return None
    one = m.get(ports.norm(body))
    if one:
        return None if not t and body in COMMON else {"kind": kind, "stocks": [one]}
    toks, out, i = [x for x in re.split(r"[\s,/]+", body) if x], [], 0
    while i < len(toks):                                 # 'SK 하이닉스'처럼 띄어 쓴 이름은 긴 쪽부터 맞춰 봐요
        for j in range(min(len(toks), i + 4), i, -1):
            hit = m.get(ports.norm("".join(toks[i:j])))
            if hit:
                if hit not in out:
                    out.append(hit)
                i = j
                break
        else:
            if t and len(toks) == 1 and len(body) >= 2:
                near = list(dict.fromkeys(v[1] for k, v in m.items() if ports.norm(body) in k and v[2] != "ETF"))[:4]
                return {"kind": "miss", "name": body, "near": near, "stocks": []} if near else None
            return None                                  # 종목이 아닌 말이 섞이면 그냥 대화
    if not t and all(x[1] in COMMON for x in out):
        return None
    return {"kind": kind, "stocks": out[:MAX_STOCKS], "more": max(0, len(out) - MAX_STOCKS)}


# ─────────────────────────── 시세 ───────────────────────────
def bars(code: str, count: int = 320) -> tuple[list[dict], bool]:
    """([{d,o,h,l,c,v}] 오래된 것부터, 실시간인지). 네이버가 막혔으면 아침 묶음(지난 종가)."""
    try:
        r = requests.get("https://fchart.stock.naver.com/sise.nhn", headers=ports.UA, timeout=10,
                         params={"symbol": code, "timeframe": "day", "count": count, "requestType": 0})
        out = []
        for row in re.findall(r'data="([^"]+)"', r.text):
            d, o, h, l, c, v = row.split("|")
            o, h, l, c, v = (float(x or 0) for x in (o, h, l, c, v))
            if c > 0:
                out.append({"d": f"{d[:4]}-{d[4:6]}-{d[6:8]}", "o": o or c, "h": h or c, "l": l or c, "c": c, "v": v})
        if out:
            return out, True
    except (requests.RequestException, ValueError):
        pass
    return pack_bars(code, count), False


def pack_bars(code: str, count: int = 320) -> list[dict]:
    p = ports._pack()
    i = p["at"].get(code) if p else None
    if i is None or "volume" not in p:
        return []
    a, b = int(p["offs"][i]), int(p["offs"][i + 1])
    out = []
    for d, o, h, l, c, v in zip(*(p[k][max(a, b - count):b].tolist() for k in ("dates", "open", "high", "low", "close", "volume"))):
        if c > 0:
            out.append({"d": datetime.fromordinal(719163 + d).strftime("%Y-%m-%d"), "o": o or c, "h": h or c, "l": l or c, "c": c, "v": v})
    return out


def quotes(codes: list[str]) -> dict[str, dict]:
    """지금 시세 {코드: {c, o, base, v, tv}}. 못 받으면 {}."""
    out = {}
    for k in range(0, len(codes), 40):
        try:
            r = requests.get("https://polling.finance.naver.com/api/realtime", headers=ports.UA, timeout=8, params={"query": "SERVICE_ITEM:" + ",".join(codes[k:k + 40])})
            try:
                j = json.loads(r.content.decode("utf-8"))
            except UnicodeDecodeError:
                j = json.loads(r.content.decode("cp949", "replace"))
            for a in (j.get("result") or {}).get("areas") or []:
                for x in a.get("datas") or []:
                    c, v, aa = float(x.get("nv") or 0), float(x.get("aq") or 0), float(x.get("aa") or 0)
                    if c > 0:
                        est = c * v
                        tv = min((aa * u for u in (1, 1e3, 1e6)), key=lambda t: abs(t - est)) if aa and est else est      # 거래대금 단위가 응답마다 달라요
                        out[str(x.get("cd")).zfill(6)] = {"c": c, "o": float(x.get("ov") or 0), "base": float(x.get("sv") or x.get("pcv") or 0), "v": v,
                                                          "tv": tv if est and 0.6 < tv / est < 1.6 else est}
        except (requests.RequestException, ValueError, AttributeError, TypeError):
            continue
    return out


def flows(code: str) -> list[dict]:
    """[{d, f, i}] 최근 것부터, 순매수 억원(수량 × 그날 종가로 어림). 못 받으면 []."""
    num = lambda v: float(re.sub(r"[^\d.+-]", "", str(v)) or 0)  # noqa: E731
    for u in (f"https://stock.naver.com/api/domestic/detail/{code}/trend", f"https://m.stock.naver.com/api/stock/{code}/trend"):
        try:
            j = requests.get(u, headers=ports.UA, timeout=7, params={"tradeType": "KRX", "startIdx": 0, "pageSize": 10}).json()
            ls = j if isinstance(j, list) else (j.get("content") or j.get("result") or [])
            out = []
            for x in ls:
                b = re.sub(r"\D", "", str(x.get("bizdate") or x.get("localTradedAt") or ""))[:8]
                if len(b) == 8 and x.get("foreignerPureBuyQuant") is not None and x.get("organPureBuyQuant") is not None:
                    c = num(x.get("closePrice"))
                    out.append({"d": f"{b[:4]}-{b[4:6]}-{b[6:]}", "f": num(x["foreignerPureBuyQuant"]) * c / 1e8, "i": num(x["organPureBuyQuant"]) * c / 1e8})
            if out:
                return sorted(out, key=lambda x: x["d"], reverse=True)
        except (requests.RequestException, ValueError, AttributeError, TypeError):
            continue
    return []


_C: dict = {}


def _cached(key: str, sec: float, fn):
    hit = _C.get(key)
    if hit and time.time() - hit[0] < sec:
        return hit[1]
    try:
        v = fn()
    except Exception:  # noqa: BLE001 — 곁들이는 정보라 못 받으면 빼고 답해요
        v = None
    _C[key] = (time.time() if v else time.time() - sec + 60, v)
    return v


def index_bars(name: str) -> list[dict]:
    return _cached("idx" + name, 60, lambda: bars({"코스피": "KOSPI", "코스닥": "KOSDAQ"}[name], 130)[0]) or []


def industry_map() -> dict:
    def get():
        r = requests.get(f"{RAW}/main/wave_map.json", timeout=20)
        r.raise_for_status()
        j = r.json()
        by: dict = {}
        mem = {i["name"]: [x[0] for x in i["stocks"] if not x[3]] for i in j["industries"]}
        for n, cs in mem.items():
            for c in cs:
                by.setdefault(c, []).append(n)
        for c, n in (j.get("main") or {}).items():          # 여러 산업에 든 종목의 대표 산업
            if c in by and n in by[c]:
                by[c] = [n] + [x for x in by[c] if x != n]
        return {"by": by, "mem": mem}
    return _cached("map", 6 * 3600, get) or {"by": {}, "mem": {}}


def stages() -> dict:
    """장 마감 작업이 남긴 산업별 섹터 파도 단계 {asof, items: {산업: {label, stage, blow, warn}}}"""
    def get():
        r = requests.get(f"{RAW}/wavecard/stage.json", params={"t": int(time.time() // 600)}, timeout=15)
        r.raise_for_status()
        return r.json()
    return _cached("stage", 1800, get) or {"items": {}}


def frac(now) -> float:
    t = now.hour * 60 + now.minute - 540
    return 1.0 if t <= 0 or t >= 390 else max(0.05, t / 390)


def industry_action(ind: str, live_day: str | None, now) -> dict | None:
    """지금 이 산업에서 '거래량 1.5배↑ + 3%↑ 양봉'이 몇 종목인지. 장이 열린 날 시세가 있을 때만."""
    def get():
        cs = industry_map()["mem"].get(ind) or []
        q, rows, act = quotes(cs), [], 0
        for c in cs:
            x, b = q.get(c), [y for y in pack_bars(c, 21) if y["d"] < live_day][-20:]
            if not x or not x["base"] or len(b) < 20:
                continue
            avg, chg = sum(y["v"] for y in b) / 20, (x["c"] / x["base"] - 1) * 100
            rows.append(chg)
            act += bool(avg and x["v"] / (avg * frac(now)) >= IA_VOL and chg >= IA_CHG and x["o"] and x["c"] > x["o"])
        return {"n": len(rows), "up": sum(v > 0 for v in rows), "chg": sum(rows) / len(rows), "act": act} if len(rows) >= 5 else None
    return _cached("ia" + ind, 60, get) if live_day else None


# ─────────────────────────── 계산 ───────────────────────────
def calc(b: list[dict]) -> dict | None:
    """일봉 → 추세 숫자. 상장한 지 얼마 안 됐으면 있는 이평선만."""
    if len(b) < 2:
        return None
    c = [x["c"] for x in b]
    ma = lambda k, e=None: sum(c[:e][-k:]) / k if len(c[:e]) >= k else None  # noqa: E731
    p = c[-1]
    yr = f"{int(b[-1]['d'][:4]) - 1}{b[-1]['d'][4:]}"
    year = [x for x in b if x["d"] >= yr]
    prev = [x for x in year[:-1]]
    tv = [x["c"] * x["v"] for x in b]
    t5 = sum(tv[-6:-1]) / 5 if len(tv) >= 6 else None
    o = {"p": p, "chg": (p / c[-2] - 1) * 100, "m": {k: ma(k) for k in (5, 10, 20, 60, 120)}, "m20p": ma(20, -5), "tv": tv[-1], "tv5": t5,
         "r5": (p / c[-6] - 1) * 100 if len(c) > 5 else None, "r20": (p / c[-21] - 1) * 100 if len(c) > 20 else None, "r60": (p / c[-61] - 1) * 100 if len(c) > 60 else None,
         "hi": max(x["h"] for x in year), "hi_prev": max((x["h"] for x in prev), default=None), "low10": min(x["l"] for x in b[-10:]), "yhigh": b[-2]["h"],
         "v20": sum(x["v"] for x in b[-21:-1]) / 20 if len(b) > 20 else None, "v": b[-1]["v"], "n": len(b), "d": b[-1]["d"], "halt": b[-1]["v"] == 0}
    o["gap"] = {k: (p / v - 1) * 100 if v else None for k, v in o["m"].items()}
    m = o["m"]
    o["align"] = bool(p > m[20] > m[60] > m[120]) if m[120] else None
    o["toh"] = (p / o["hi"] - 1) * 100
    o["brk"] = bool(o["hi_prev"] and p > o["hi_prev"])
    o["touch"] = bool(o["hi_prev"] and b[-1]["h"] > o["hi_prev"] and not o["brk"])
    o["up"] = bool(m[20] and o["m20p"] and p > m[5] > m[10] > m[20] > o["m20p"])
    return o


def stage(o: dict, tx: float | None) -> str:
    """추세 단계(파일 맨 위의 검증과 같은 정의)."""
    m, g = o["m"], o["gap"]
    if not m[20] or not o["m20p"]:
        return "new"
    if o["p"] <= m[20]:
        return "below20"
    if o["p"] < m[10]:
        return "below10"
    if o["up"]:
        if g[5] >= HOT5 or g[20] >= HOT20 or (g[5] >= HOT5_TV and (tx or 0) >= HOT_TV):
            return "hot"
        return "strong" if o["toh"] >= NEAR_HIGH else "far"
    return "rest"


LABEL = {"strong": "강한 상승 추세", "hot": "상승 추세지만 과열", "far": "상승 추세, 고점까지는 멂", "rest": "상승 추세 숨 고르기", "below10": "10일선 아래, 단기 추세 약화",
         "below20": "20일선 아래, 상승 추세 아님", "new": "상장 초기, 판단 보류"}


def judge(s: str, o: dict, tx: float | None) -> tuple[list[str], str, str]:
    """(판단 문장들, 무효화 기준, 다음 확인 포인트)"""
    m, g = o["m"], o["gap"]
    nxt_hi = "52주 신고가 위 종가 안착 여부" if o["brk"] else "52주 신고가 돌파 여부"
    if s == "strong":
        t = ["추세 강도가 높고 52주 고가와 가까움.", "보유자는 추세를 따라갈 수 있는 구간."]
        t.append(f"신규 진입은 {'돌파가 종가까지 유지되는지' if o['brk'] else '5일선 지지 또는 신고가 돌파'} 확인 후가 유리함." if g[5] < 8
                 else f"5일선보다 {g[5]:.0f}% 높아 신규 진입은 눌림 확인이 유리함.")
        return t, f"10일선({won(m[10])}) 종가 이탈", f"거래대금 유지와 {nxt_hi}"
    if s == "hot":
        why = [f"5일선 대비 {g[5]:+.0f}%"] * (g[5] >= HOT5_TV) + [f"20일선 대비 {g[20]:+.0f}%"] * (g[20] >= HOT20) + [f"거래대금 평소의 {tx:.1f}배"] * ((tx or 0) >= HOT_TV)
        return ([f"상승 추세는 유지되지만 단기 과열({', '.join(why)}).", "보유자는 분할 대응을 생각할 구간.", "신규 진입은 추격보다 5일선 수렴 확인이 우선."],
                f"10일선({won(m[10])}) 종가 이탈", "5일선까지 쉬어 갈 때 거래대금이 줄어드는지")
    if s == "far":
        return (["단기 상승 추세지만 52주 고가까지 거리가 있음.", "위에 매물이 남아 있을 수 있어 신고가 돌파보다 힘이 약한 자리.", "신규 진입은 고점을 좁혀 가는지 확인 후 대응."],
                f"10일선({won(m[10])}) 종가 이탈", "거래대금이 붙으며 52주 고가에 가까워지는지")
    if s == "rest":
        weak = o["toh"] >= NEAR_HIGH and tx is not None and tx < 0.8
        return ([("고점 부근이나 거래대금이 줄며 상승세가 둔화됨." if weak else "20일선 위에서 숨을 고르는 구간."), "보유자는 10일선 이탈 여부를 관찰.", "신규 진입은 5일선 회복을 확인하고 대응."],
                f"10일선({won(m[10])}) 종가 이탈", f"5일선({won(m[5])}) 회복과 거래대금 증가")
    if s == "below10":
        return (["10일선 아래로 내려와 단기 상승 구조가 약해짐.", "신규 매수는 보류.", f"보유자는 20일선({won(m[20])})과 최근 10일 저점({won(o['low10'])}) 지지를 확인할 것."],
                f"20일선({won(m[20])}) 종가 이탈", f"10일선({won(m[10])}) 회복 여부")
    if s == "below20":
        return (["20일선 아래라 추세추종 진입 조건이 아님.", "신규 매수는 보류.", f"보유자는 정해 둔 손절가와 최근 10일 저점({won(o['low10'])})을 확인할 것."],
                f"최근 10일 저점({won(o['low10'])}) 이탈", f"20일선({won(m[20])}) 회복 여부")
    return ["상장한 지 얼마 안 돼 이평선으로 판단하기 이름."], "상장 뒤 저점 이탈", "거래대금 유지 여부"


def gather(code: str, name: str, market: str, full: bool = True) -> dict | None:
    now = ports.now_kst()
    with ThreadPoolExecutor(4) as ex:
        fb, fq, ff = ex.submit(bars, code), ex.submit(quotes, [code]), ex.submit(flows, code)
        b, live = fb.result()
        q, fl = fq.result().get(code), ff.result()
    if not b:
        return None
    today = now.strftime("%Y-%m-%d")
    open_ = live and b[-1]["d"] == today and now.hour * 60 + now.minute < 15 * 60 + 30
    hm, tv, base = now.hour * 60 + now.minute, None, None
    if live and q and not 470 <= hm < 540:                                  # 7:50~9:00은 시세가 오늘 것으로 바뀌는 중이라 안 써요
        if b[-1]["d"] == today and abs(q["c"] / b[-1]["c"] - 1) < 0.31:       # 더 새로운 시세로(장 마감 뒤에는 정규장 종가)
            b[-1].update(c=q["c"], h=max(b[-1]["h"], q["c"]), l=min(b[-1]["l"], q["c"]), v=max(q["v"], b[-1]["v"]))
            tv, base = q["tv"], q["base"]
        elif abs(q["c"] / b[-1]["c"] - 1) < 0.0005:                          # 쉬는 날: 마지막 거래일 시세와 같은 것이 확인될 때만
            tv, base = q["tv"], q["base"]
    o = calc(b)
    if not o:
        return None
    if tv:
        o["tv"] = tv
    if base:                                                                # 등락률은 거래소 기준가로(일봉의 전날 값에는 넥장 가격이 섞일 수 있어요)
        o["chg"] = (o["p"] / base - 1) * 100
    o["tx"] = o["tv"] / o["tv5"] if o["tv5"] else None
    o.update(code=code, name=name, market=market, live=live, open=open_, bars=b, flows=[x for x in fl if x["d"] <= o["d"]], now=now)
    o["stage"] = stage(o, o["tx"])
    o["inds"] = industry_map()["by"].get(code) or []
    if full:
        o["ia"] = industry_action(o["inds"][0], o["d"], now) if o["inds"] and live and o["d"] == today else None
        ix = index_bars(market) if market in ("코스피", "코스닥") else []
        o["idx"] = calc(ix) if live and ix else None
    return o


# ─────────────────────────── 글 ───────────────────────────
pct = lambda v: "-" if v is None else f"{v:+.1f}%"  # noqa: E731
eok = lambda v: f"{v / 1e12:.2f}조 원" if v >= 1e12 else f"{v / 1e8:,.0f}억 원" if v >= 1e9 else f"{v / 1e8:.1f}억 원"  # noqa: E731


def when(o: dict) -> str:
    d = o["d"].replace("-", ".")
    return f"{d} {o['now']:%H:%M} 장중" if o["open"] else f"{d} 종가"


def arrow(v: float) -> str:
    return f"▲{v:.1f}%" if v > 0.049 else f"▼{-v:.1f}%" if v < -0.049 else "보합"


def flow_lines(o: dict) -> list[str]:
    f = o["flows"]
    if not f:
        return ["외국인·기관: 지금은 못 받았어요"]
    say = lambda v: f"순매수 {v:,.1f}억" if v > 0.05 else f"순매도 {-v:,.1f}억" if v < -0.05 else "거의 없음"  # noqa: E731
    d = "" if f[0]["d"] == o["d"] else f" ({f[0]['d'][5:].replace('-', '/')} 기준)"
    a, b = sum(x["f"] for x in f[:5]), sum(x["i"] for x in f[:5])
    last = ("외국인·기관 모두 순매수" if a > 0 and b > 0 else "외국인·기관 모두 순매도" if a < 0 and b < 0 else "외국인 순매수 우위" if a + b > 0 and a > b else
            "기관 순매수 우위" if a + b > 0 else "외국인 순매도 우위" if a < b else "기관 순매도 우위")
    return [f"외국인: {say(f[0]['f'])}{d}", f"기관: {say(f[0]['i'])}{d}", f"최근 {min(5, len(f))}일: {last} (합계 {a + b:+,.0f}억)"]


def context_lines(o: dict) -> list[str]:
    """산업·시장에 말할 거리가 있을 때만."""
    out = []
    ia = o.get("ia")
    if ia and ia["act"] >= max(IA_N, ia["n"] * IA_SHARE):
        out.append(f"인더스트리 액션: {o['inds'][0]} {ia['n']}종목 중 {ia['act']}종목이 거래량 1.5배 이상 터진 양봉. 산업이 함께 움직이는 중")
    elif ia and ia["chg"] <= -IA_CHG:
        out.append(f"{o['inds'][0]} 산업 평균 {ia['chg']:+.1f}%로 함께 밀리는 중")
    ix = o.get("idx")
    if ix and ix["d"] == o["d"] and abs(ix["chg"]) >= MARKET_MOVE:
        out.append(f"{o['market']} {ix['chg']:+.1f}% {'급등' if ix['chg'] > 0 else '급락'}. " + ("시장이 함께 오른 날이라 종목만의 힘인지 구분 필요" if ix["chg"] > 0 and o["chg"] > 0 else "시장이 오르는데 못 따라가는 중" if ix["chg"] > 0 else "이런 날 버티는 종목이 강한 종목"
                   if o["chg"] > 0 else "시장 영향이 커서 신규 매수는 서두르지 않기"))
    if ix and ix["m"][60] and ix["p"] < ix["m"][60] and o["stage"] in ("strong", "hot", "far", "rest"):
        out.append(f"{o['market']} 지수가 60일선 아래. 원칙상 신규 매수는 정찰병 크기까지만")
    return out


def checklist(o: dict) -> tuple[list[str], int, int, list[str]]:
    """원칙 점검 → (줄들, 채운 수, 확인된 수, 못 채운 것)"""
    ix, g, rows = o.get("idx"), o["gap"], []
    add = lambda name, ok, why: rows.append((name, ok, why))  # noqa: E731
    add("시장 60일선 위", None if not ix or not ix["m"][60] else ix["p"] > ix["m"][60], f"{o['market']} {pct(ix['gap'][60])}" if ix else "지수를 못 받음")
    rs = None if not ix or ix["r60"] is None or o["r60"] is None else o["r60"] - ix["r60"]
    add("시장보다 강함", None if rs is None else rs > 0, f"60일 {o['market']} 대비 {rs:+.0f}%p" if rs is not None else "확인 못 함")
    st = stages()
    it = next(((n, st["items"][n]) for n in o["inds"] if n in st["items"]), None)
    add("주도 산업", None if not it else it[1]["stage"] in (4, 5), f"{it[0]} {it[1]['label']}" if it else "분류된 산업 없음")
    add("52주 신고가 5% 이내", o["brk"] or o["toh"] >= -5, "돌파 중" if o["brk"] else f"고가까지 {-o['toh']:.1f}%")
    vx = o["v"] / (o["v20"] * (frac(o["now"]) if o["open"] else 1)) if o["v20"] else None
    add("거래량 1.5배 이상", None if vx is None else vx >= IA_VOL, f"20일 평균의 {vx:.1f}배" if vx is not None else "확인 못 함")
    add("과열되지 않음", o["stage"] not in ("hot", "new"), f"5일선 {pct(g[5])}, 20일선 {pct(g[20])}")
    return ([f"{'O' if ok else '?' if ok is None else 'X'} {n} ({w})" for n, ok, w in rows], sum(ok is True for _, ok, _ in rows), sum(ok is not None for _, ok, _ in rows),
            [n for n, ok, _ in rows if ok is not True])


def buy_lines(o: dict) -> list[str]:
    ls, n, _known, lack = checklist(o)
    atr = ports.atr20([{k: x[k] for k in ("d", "h", "l", "c")} for x in o["bars"]], o["d"])
    sp = max(ports.BASE_STOP, atr or 0)
    out = [f"[원칙 점검 {n}/{len(ls)}]", *ls]
    if not lack:
        out.append("→ 기술 조건을 모두 채운 자리")
    elif lack == ["시장 60일선 위"]:
        out.append("→ 종목 조건은 채웠지만 시장이 60일선 아래. 들어가도 정찰병 크기까지만")
    else:
        out.append(f"→ 아직 기다릴 자리. 부족한 것: {', '.join(lack)}")
    out.append(f"지금 가격 기준 손절선 {won(ports._up(o['p'] * (1 - sp / 100)))} (-{sp:.1f}%)")
    out.append("영업이익 정배열은 여기서 못 봐요. 보드에서 확인")
    return out


def text_full(o: dict, kind: str) -> str:
    g, m = o["gap"], o["m"]
    ind = " · ".join(x for x in (o["market"], o["inds"][0] if o["inds"] else "") if x)
    it = stages()["items"].get(o["inds"][0]) if o["inds"] else None
    out = [f"📊 {o['name']} | {when(o)}", "", f"현재가 {won(o['p'])} {arrow(o['chg'])}" if o["open"] else f"종가 {won(o['p'])} {arrow(o['chg'])}"]
    if o["halt"]:
        out.append("오늘 거래가 없어요(거래정지일 수 있어요)")
    if kind == "buy":
        return "\n".join(out + [f"추세: {LABEL[o['stage']]}", "", *buy_lines(o)] + (["", "[참고]", *c] if (c := context_lines(o)) else []) + tail(o))
    out.append(f"거래대금 {eok(o['tv'])}" + (f" · 최근 5일 평균의 {o['tx']:.1f}배" + ("(장중 누적)" if o["open"] else "") if o["tx"] else ""))
    if ind:
        out.append(ind + (f" ({it['label']}{', 시세 분출' if it.get('blow') else ''})" if it else ""))
    out += ["", "[추세]"] + [f"{k}일선 {won(m[k])} · 이격 {pct(g[k])}" for k in (5, 10, 20) if m[k]]
    out += ["", f"정배열: {'O' if o['align'] else 'X' if o['align'] is False else '상장 120일 전이라 판정 전'}", f"단계: {LABEL[o['stage']]}"]
    out.append(f"5일 수익률 {pct(o['r5'])} · 20일 수익률 {pct(o['r20'])}")
    out.append("52주 신고가: 돌파 중" if o["brk"] else f"52주 신고가까지 {-o['toh']:.1f}%" + (" (장중 찍고 밀림)" if o["touch"] else ""))
    if o["market"] != "ETF":
        out += ["", "[수급]", *flow_lines(o)]
    t, stop, nxt = judge(o["stage"], o, o["tx"])
    out += ["", "[판단]", *t]
    c = context_lines(o)
    if c:
        out += ["", "[산업·시장]", *c]
    out += ["", f"무효화 기준: {stop}", f"다음 확인: {nxt}"]
    if kind == "full" and o["market"] != "ETF":
        out += ["", *buy_lines(o)]
    return "\n".join(out + tail(o))


def tail(o: dict) -> list[str]:
    return [] if o["live"] else ["", f"※ 이 PC는 네이버가 막혀 {o['d'][5:].replace('-', '/')} 종가로 계산했어요"]


def text_short(o: dict) -> str:
    g = o["gap"]
    hi = "52주 신고가 돌파 중" if o["brk"] else f"신고가까지 {-o['toh']:.1f}%"
    return (f"▪ {o['name']} {won(o['p'])} {arrow(o['chg'])}\n  5일선 {pct(g[5])} · 10일선 {pct(g[10])} · 20일선 {pct(g[20])}\n"
            f"  {LABEL[o['stage']]} · {hi}" + (f"\n  거래대금 {eok(o['tv'])} (5일 평균의 {o['tx']:.1f}배)" if o["tx"] else ""))


def answer(cmd: dict) -> list:
    """보낼 것들: 글(str) 또는 사진(bytes)."""
    if cmd["kind"] == "miss":
        return [f"📊 '{cmd['name']}' 종목을 못 찾았어요. 혹시 {' · '.join(cmd['near'])}?"]
    ss = cmd["stocks"]
    one = len(ss) == 1
    with ThreadPoolExecutor(MAX_STOCKS) as ex:
        got = list(ex.map(lambda s: gather(*s, full=one and cmd["kind"] != "chart"), ss))
    bad = [s[1] for s, o in zip(ss, got) if not o]
    ok = [o for o in got if o]
    if not ok:
        return [f"📊 {' · '.join(bad)} 시세를 지금 못 받았어요. 잠시 뒤 다시 적어 주세요"]
    if cmd["kind"] == "chart":
        return [chart(o) for o in ok[:2]]
    if one:
        return [text_full(ok[0], cmd["kind"])]
    out = f"📊 {len(ok)}종목 | {when(ok[0])}\n\n" + "\n\n".join(text_short(o) for o in ok)
    if bad:
        out += f"\n\n못 받은 종목: {' · '.join(bad)}"
    if cmd.get("more"):
        out += f"\n\n한 번에 {MAX_STOCKS}종목까지 답해요"
    return [out + "\n".join(tail(ok[0]))]


# ─────────────────────────── 차트 그림 ───────────────────────────
MA_COL = {5: "#E07B00", 10: "#C2379B", 20: "#1E9E5A", 60: "#5B62D6"}


def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    for f in (("malgunbd.ttf", "NotoSansCJK-Bold.ttc") if bold else ("malgun.ttf", "NotoSansCJK-Regular.ttc")):
        for d in ("", "C:/Windows/Fonts/", "/usr/share/fonts/opentype/noto/"):
            try:
                return ImageFont.truetype(d + f, size, index=1 if f.endswith(".ttc") else 0)
            except OSError:
                continue
    return ImageFont.load_default()


def chart(o: dict, n: int = 120) -> bytes:
    """일봉 캔들 + 5·10·20·60일선 + 거래량 (PNG)."""
    from PIL import Image, ImageDraw
    W, H, L, R, T, PB, VT, VB = 1400, 1120, 40, 150, 210, 820, 860, 1040
    b = o["bars"]
    c = [x["c"] for x in b]
    k0 = max(0, len(b) - n)
    v = b[k0:]
    ma = {k: [sum(c[i - k + 1:i + 1]) / k if i >= k - 1 else None for i in range(k0, len(b))] for k in MA_COL}
    vals = [y for x in v for y in (x["h"], x["l"])] + [y for m in ma.values() for y in m if y]
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.05 or hi * 0.05
    lo, hi = lo - pad, hi + pad
    im = Image.new("RGB", (W, H), "#FFFFFF")
    d = ImageDraw.Draw(im)
    step = (W - L - R) / max(len(v), 30)
    X = lambda i: L + step * (i + 0.5)  # noqa: E731
    Y = lambda p: PB - (p - lo) / (hi - lo) * (PB - T)  # noqa: E731
    up, dn = "#D2342B", "#2B62D2"
    f, fs, fb = _font(26), _font(24), _font(50, True)
    d.text((L, 26), o["name"], fill="#14181F", font=fb)
    x = L + d.textlength(o["name"], font=fb) + 24
    d.text((x, 34), f"{won(o['p'])} {arrow(o['chg'])}", fill=up if o["chg"] > 0 else dn if o["chg"] < 0 else "#4B5563", font=_font(40, True))
    d.text((L, 100), f"{when(o)} · 일봉 · {LABEL[o['stage']]}", fill="#4B5563", font=f)
    x = L
    for k, col in MA_COL.items():
        if o["m"].get(k):
            s = f"{k}일선 {o['m'][k]:,.0f}"
            d.line((x, 166, x + 26, 166), fill=col, width=5)
            d.text((x + 34, 148), s, fill="#14181F", font=f)
            x += 34 + d.textlength(s, font=f) + 34
    for i in range(5):
        p = lo + (hi - lo) * (i + 0.5) / 5
        d.line((L, Y(p), W - R, Y(p)), fill="#E8EAEE", width=1)
        d.text((W - R + 12, Y(p) - 16), f"{p:,.0f}", fill="#4B5563", font=fs)
    vm = max(x["v"] for x in v) or 1
    w = max(1, step * 0.34)
    for i, x in enumerate(v):
        col = up if x["c"] >= x["o"] else dn
        cx = X(i)
        d.line((cx, Y(x["h"]), cx, Y(x["l"])), fill=col, width=2)
        y0, y1 = sorted((Y(x["o"]), Y(x["c"])))
        d.rectangle((cx - w, y0, cx + w, max(y1, y0 + 1)), fill=col)
        d.rectangle((cx - w, VB - (VB - VT) * x["v"] / vm, cx + w, VB), fill=col)
        if i and x["d"][:7] != v[i - 1]["d"][:7] and X(i) < W - R - 60:
            d.text((cx - 10, VB + 14), f"{int(x['d'][5:7])}월", fill="#4B5563", font=fs)
    for k, col in MA_COL.items():
        pts = [(X(i), Y(y)) for i, y in enumerate(ma[k]) if y]
        if len(pts) > 1:
            d.line(pts, fill=col, width=3, joint="curve")
    if lo < o["hi"] < hi:
        for x0 in range(L, W - R, 16):
            d.line((x0, Y(o["hi"]), x0 + 8, Y(o["hi"])), fill="#8A6D00", width=2)
        d.text((L + 6, Y(o["hi"]) - 36), f"52주 고가 {o['hi']:,.0f}", fill="#8A6D00", font=fs)
    y = Y(o["p"])
    d.rectangle((W - R + 4, y - 20, W - 6, y + 20), fill=up if o["chg"] >= 0 else dn)
    d.text((W - R + 12, y - 17), f"{o['p']:,.0f}", fill="#FFFFFF", font=fs)
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return buf.getvalue()
