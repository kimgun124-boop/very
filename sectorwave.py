"""🌊 SECTOR WAVE(파도타기): 산업이 주도 섹터로 태어나고 퍼지고 약해지는 과정을 단계로 판정해요.

  ⓪ 잠복 → ① 선행 강세 → ② 집단 강세 출현 → ③ 조정 및 검증 → ④ 주도력 확산 → ⑤ 주도 섹터 정착 → ⑥ 주도력 약화
  갈림길: 개별 강세 지속(S) · 산업 강세 소멸(X) / 위험 표시: 시세 분출 · 단기 약화 경고 · 일부 주도주 집중

- 계산만 하는 파일이에요(화면·네트워크 없음). 전 종목 일봉 배열을 읽기만 하고 고치지 않아요.
- 단계는 '개인 관심종목'이 아니라 산업별 분석 종목군(wave_map.json) 전체로 판정해요.
- 기준 숫자는 wave_rules.json에서 바꿔요. 매일 점수를 새로 매기는 게 아니라 어제 상태에서 한 칸씩 움직이는 방식(상태 전이)이에요.
- 거래대금은 종가×거래량으로 구한 '추정' 거래대금이에요.

전이표(하루에 한 칸, 위에서부터 먼저 맞는 것)
  ⓪·① → ②   그날 집단 강세가 나옴(①을 건너뛰어도 됨)             S·X → ②   새 집단 강세 = 새 주기
  ⓪   → ①   선행 강세 기업이 있음                                 ①   → ⓪   선행 강세가 5일 연속 없음
  ②·③ → ④   확산 경로가 (첫 집단 강세일부터) 최근 3일 중 2일 이상 켜짐 + 오늘도 켜짐 + 오늘 산업이 내리지 않음
  ②   → ③   조정 조건 하나 이상
  ④   → ⑤   정착 핵심 조건이 최근 5일 중 3일 이상 + 추가 조건 하나 + 오늘 단기 약화 경고 없음
  ④   → ③   두 경로가 3일 연속 꺼짐 + 조정 조건(재조정)
  ⑤   → ⑥   단기 약화 경고가 최근 5일 중 3일 이상 + 20일 추세 훼손 하나
  ⑥   → ④   ④ 조건을 다시 채움(재확산)
  ②·③·④·⑥ → S·X   소멸 후보(조건 3개 이상이 최근 5일 중 3일 이상)이면서, 지수가 첫 집단 강세 전보다 낮거나 첫 집단 강세 뒤 20거래일이 지남
                     → 살아남은 강한 종목이 있으면 S, 없으면 X
겹칠 때의 규칙
  · 집단 강세가 나온 날에는 단계를 내리지 않아요(③·⑥·S·X로 가지 않음)
  · ③ 조건과 ④ 조건이 같은 날 겹치면: 산업이 내린 날(평균 하락 또는 참여율 40% 이하)은 ③, 오른 날은 ④
  · 단기 약화 경고가 켜진 날에는 ⑤로 올리지 않아요
  · 20일 지표는 첫 집단 강세 뒤 20거래일까지 급등 전 하락분이 섞여 있어서, 그동안은 지수가 급등 전보다 낮아져야만 소멸로 봐요
  · ⑥으로 바뀐 뒤의 재확산·소멸은 ⑥에 들어온 뒤의 날만 세요
  · 시세가 있는 종목이 70% 미만인 날은 단계를 움직이지 않고 직전 판정을 둬요
"""
from __future__ import annotations

import copy
import json
import os

import numpy as np

WAVE_VERSION = "2027-01-01-sw2"
FORMAT = 1
DIR = os.path.dirname(os.path.abspath(__file__))
H_WIN = 250                                    # 장기 신고가: 직전 250거래일 장중 고가
NXT_FROM = np.datetime64("2026-09-14")         # 이날부터 네이버 일봉 종가에 시간외·넥장 마감가가 섞여요(정규장 종가와 1~2% 차이)
STAGES = {0: ("⓪", "잠복"), 1: ("①", "선행 강세"), 2: ("②", "집단 강세 출현"), 3: ("③", "조정 및 검증"), 4: ("④", "주도력 확산"),
          5: ("⑤", "주도 섹터 정착"), 6: ("⑥", "주도력 약화"), "S": ("", "개별 강세 지속"), "X": ("", "산업 강세 소멸")}
# 단계 색: (바탕, 테두리, 글자)
COLORS = {0: ("#F1F1F1", "#C4C8CF", "#5B6573"), 1: ("#E8EDF2", "#AAB4C0", "#3F4B5A"), 2: ("#FFF0C9", "#D49A18", "#7A5200"), 3: ("#FFF5DF", "#D9AE55", "#7A5A14"),
          4: ("#DCECFF", "#5389CB", "#1F4F8F"), 5: ("#DBF4DF", "#429657", "#1E6B33"), 6: ("#EEE6F7", "#9876C4", "#5E3F8C"),
          "S": ("#F1F1F1", "#AAAAAA", "#4B5563"), "X": ("#F1F1F1", "#AAAAAA", "#6B7280"), "B": ("#FFE1DC", "#D36653", "#A33A28")}
ASK = {0: "의미 있는 강세가 아직 나타나지 않았는가?", 1: "누가 먼저 움직이는가?", 2: "산업 전체가 반응하기 시작했는가?", 3: "첫 상승 이후에도 힘이 남아 있는가?",
       4: "더 많은 기업으로 강세가 확산되는가?", 5: "시장을 지속적으로 주도하는가?", 6: "산업 전체의 상승 동력이 둔화되는가?",
       "S": "산업은 약해졌지만 일부 기업의 추세는 살아 있는가?", "X": "집단 상승 동력이 사라졌는가?"}


def label(s) -> str:
    a, b = STAGES[s]
    return f"{a} {b}".strip()


# ─────────────────────────── 설정 · 분석 종목군 ───────────────────────────
def load_rules(path: str | None = None) -> dict:
    """기준 숫자. 파일이 깨졌거나 숫자가 아니면 그 항목은 저장소에 적힌 처음 값(DEFAULTS)을 써요."""
    out = dict(DEFAULTS)
    try:
        with open(path or os.path.join(DIR, "wave_rules.json"), encoding="utf-8") as f:
            js = json.load(f)
        out["v"] = str(js.get("v") or out["v"])
        for k, v in (js.get("rules") or {}).items():
            x = v[0] if isinstance(v, list) and v else v
            if k in out and isinstance(x, (int, float)) and not isinstance(x, bool) and np.isfinite(x):
                out[k] = type(DEFAULTS[k])(x)
    except (OSError, ValueError):
        pass
    return out


DEFAULTS = {"v": "SW-1.0", "lead_h_days": 5, "lead_h_ex20": 5.0, "lead_p_r5": 15.0, "lead_p_rs": 90.0, "lead_p_tvx": 1.5, "lead_quiet": 5,
            "ev_r1": 3.0, "ev_med1": 2.0, "ev_b1": 70.0, "ev_rs1": 2.0, "ev2_r1": 5.0, "ev2_med1": 3.0,
            "adj_dd": 3.0, "adj_b1": 40.0, "adj_stall": 3, "adj_vol": 0.5, "adj_win": 20,
            "sp_hr10": 20.0, "sp_h10": 3, "sp_new5": 1, "sp_r5": 5.0, "sp_med5": 3.0, "sp_b5": 65.0, "sp_rs5": 3.0, "sp_need": 2, "sp_win": 3, "sp_off": 3,
            "st_r20": 10.0, "st_med20": 0.0, "st_b20": 65.0, "st_rs20": 5.0, "st_need": 3, "st_win": 5, "st_hr10": 20.0, "st_ma20": 70.0, "st_ev10": 2,
            "wk_b5": 40.0, "wk_rs5": -3.0, "wk_ma20": 50.0, "wk_hdrop": 50.0, "wk_dd": 8.0, "wk_n": 2, "wk_need": 3, "wk_win": 5, "wk_b20": 50.0,
            "bl_r1": 8.0, "bl_b1": 85.0, "bl_hr1": 40.0, "bl_r5": 15.0, "bl_gap": 20.0, "bl_n": 3,
            "cc_r20": 5.0, "cc_b20": 50.0, "cc_top": 10.0, "cc_drop": 50.0, "so_near": 10.0, "so_days": 20, "so_gone": 5,
            "ex_b20": 40.0, "ex_n": 3, "ex_need": 3, "ex_win": 5, "ex_age": 20, "ex_show": 5, "n_solo": 2, "n_small": 5, "n_warn": 9, "min_cov": 70.0}


def load_map(path: str | None = None) -> dict:
    with open(path or os.path.join(DIR, "wave_map.json"), encoding="utf-8") as f:
        return json.load(f)


def members(ind: dict, d: str) -> list[str]:
    """그날 산업에 들어 있던 종목(편입일·제외일을 지켜요)."""
    return [s[0] for s in ind["stocks"] if (not s[2] or s[2] <= d) and (not s[3] or d < s[3])]


def match(section: str, codes, mp: dict) -> str | None:
    """관심종목 칸 이름 → 산업. ① 이름이 같거나 별칭 ② 그 칸 종목의 절반 넘게 든 산업. 애매하면 None(억지로 붙이지 않아요)."""
    key = "".join(str(section or "").split()).lower()
    for ind in mp["industries"]:
        if key and key in {"".join(x.split()).lower() for x in [ind["name"], *ind["alias"]]}:
            return ind["name"]
    codes, best = set(codes or []), (0, 0, None)
    for ind in mp["industries"]:
        k = len(codes & {s[0] for s in ind["stocks"] if not s[3]})
        best = max(best, (k, -len(ind["stocks"]), ind["name"]), key=lambda x: x[:2])
    return best[2] if best[0] >= 2 and best[0] * 2 > len(codes) else None


# ─────────────────────────── 전 종목 일봉 → 날짜×종목 표 ───────────────────────────
def matrix(arrs: dict, krx: dict | None = None, last=None, opens: bool = False) -> dict:
    """{코드: (날짜, 시, 고, 저, 종, 거래량)} → 날짜×종목 표. krx = {날짜: {코드: 정규장 종가}}가 있으면 그 종가를 써요.
    거래정지(거래량 0)는 보합이 아니라 '그날 값 없음', 상장 전은 빈칸, 기업행위로 가격이 끊긴 날은 앞 가격을 이어 붙이고 그날 등락은 빼요."""
    codes = sorted(c for c, a in arrs.items() if a is not None and len(a[0]))
    if not codes:
        raise ValueError("일봉이 없어요")
    ds = [np.asarray(arrs[c][0], dtype="datetime64[D]") for c in codes]
    u, cnt = np.unique(np.concatenate(ds), return_counts=True)
    d = u[(cnt >= cnt.max() * 0.3) & (True if last is None else u <= np.datetime64(last))]
    T, N = len(d), len(codes)
    C, H, V = (np.full((T, N), np.nan, dtype="float32") for _ in range(3))
    O = np.full((T, N), np.nan, dtype="float32") if opens else None
    first = np.full(N, T)
    for j, c in enumerate(codes):
        a, dd = arrs[c], ds[j]
        i = np.searchsorted(d, dd)
        ok = (i < T) & (d[np.minimum(i, T - 1)] == dd)
        i = i[ok]
        if not len(i):
            continue
        H[i, j], C[i, j], V[i, j] = (np.asarray(a[k])[ok] for k in (2, 4, 5))
        if opens:
            O[i, j] = np.asarray(a[1])[ok]
        first[j] = i[0] if dd[0] >= d[0] else 0
    pos = {c: j for j, c in enumerate(codes)}
    fixed = np.zeros(T, bool)
    for day, row in (krx or {}).items():
        t = int(np.searchsorted(d, np.datetime64(day)))
        if t < T and d[t] == np.datetime64(day):
            js = [(pos[c], float(p)) for c, p in row.items() if c in pos and p]
            fixed[t] = len(js) >= 0.3 * N
            for j, p in js:
                if np.isfinite(C[t, j]) and abs(C[t, j] / p - 1) < 0.35:
                    C[t, j] = p
    C[~(C > 0)] = np.nan
    traded = np.isfinite(C) & (np.nan_to_num(V) > 0)
    F = C                                                   # 빈 날은 직전 종가로 이어요(기간 수익률의 기준값)
    for t in range(1, T):
        m = np.isnan(F[t])
        F[t, m] = F[t - 1, m]
    with np.errstate(all="ignore"):
        R = F[1:] / F[:-1] - 1
    halted = np.zeros((T, N), bool)
    halted[1:] = ~traded[:-1] & np.isfinite(F[:-1])
    brk = np.zeros((T, N), bool)
    late = (d >= NXT_FROM)[:, None]
    brk[1:] = (np.abs(R) > 0.45) | ((np.abs(R) > 0.31) & (~late[1:] | halted[1:]))
    for t, j in zip(*np.nonzero(brk)):
        k = F[t, j] / F[t - 1, j]
        for X in (F, H, O):
            if X is not None:
                X[:t, j] *= k
    return {"d": d, "codes": codes, "pos": pos, "O": O, "F": F, "H": H, "V": V, "traded": traded, "brk": brk, "first": first, "fixed": fixed, "memo": {}}


def pack_krx(k: dict) -> dict:
    """정규장 종가 장부 {날짜: {코드: 값}} → 저장용 {"d": 날짜들, "c": {코드: [날짜 순 값]}}(값 없음은 0). 전 종목이라 이렇게 묶어야 작아요."""
    ds = sorted(k or {})
    num = lambda v: 0 if not v else int(v) if v == int(v) else round(float(v), 2)  # noqa: E731
    return {"d": ds, "c": {c: [num(k[d].get(c)) for d in ds] for c in sorted({c for d in ds for c in k[d]})}}


def unpack_krx(k: dict | None) -> dict:
    """묶은 장부를 풀어요. 이미 풀린 장부(예전 형식)는 그대로 돌려줘요."""
    if not k or "c" not in k or "d" not in k:
        return dict(k or {})
    return {d: {c: v[i] for c, v in k["c"].items() if v[i]} for i, d in enumerate(k["d"])}


def with_quotes(M: dict, day, quotes: dict) -> dict:
    """표 + 그 세션의 실시간 시세 한 줄. 시세의 기준가(KRX 전일 종가)로 바로 앞날 종가도 바로잡아서, 오늘 등락률이 KRX 공식 등락률과 같아져요.
    (일봉 종가에는 시간외·넥장 마감가가 섞여 있어요.) 시세를 못 받은 종목은 '값 없음'이에요."""
    day = np.datetime64(day, "D")
    d = M["d"]
    keep = int(np.searchsorted(d, day))                      # day 앞까지만 남기고 그날 줄은 시세로 새로 써요
    N = len(M["codes"])
    F, H, V = (np.vstack([M[k][:keep], np.full((1, N), np.nan, dtype="float32")]) for k in ("F", "H", "V"))
    tr, brk = (np.vstack([M[k][:keep], np.zeros((1, N), bool)]) for k in ("traded", "brk"))
    first = np.minimum(M["first"], keep)
    t = keep
    for c, q in quotes.items():
        j = M["pos"].get(c)
        p = (q or {}).get("price")
        if j is None or not p or not p > 0:
            continue
        base = q.get("base") or q.get("prev")
        if t and base and base > 0 and F[t - 1, j] > 0:
            k = base / F[t - 1, j]
            if abs(k - 1) < 0.35:
                F[t - 1, j] = base
            else:                                            # 액면분할·병합: 앞 가격 전체를 오늘 기준으로 맞춰요
                F[:t, j] *= k
                H[:t, j] *= k
        v = q.get("volume") or 0
        F[t, j], H[t, j], V[t, j] = p, max(float(q.get("high") or 0), float(p)), v
        tr[t, j] = v > 0
    m = np.isnan(F[t])
    F[t, m] = F[t - 1, m] if t else np.nan
    fx = np.append(M["fixed"][:keep], True)
    if keep:
        fx[keep - 1] = True
    return {"d": np.append(d[:keep], day), "codes": M["codes"], "pos": M["pos"], "O": None, "F": F, "H": H, "V": V, "traded": tr, "brk": brk, "first": first, "fixed": fx,
            "memo": {k: v for k, v in M["memo"].items() if isinstance(k, tuple) and k[1] < keep}}


def _pct(a, b):
    with np.errstate(all="ignore"):
        return (a / b - 1) * 100


def stock_day(M: dict, t: int) -> dict:
    """t번째 날의 종목별 값(그날까지의 자료만 써요)."""
    hit = M["memo"].get(t)
    if hit is not None:
        return hit
    F, H, tr, first = M["F"], M["H"], M["traded"], M["first"]
    N = F.shape[1]
    nan = np.full(N, np.nan)

    def ret(n):
        if t < n:
            return nan
        r = _pct(F[t].astype(float), F[t - n].astype(float))
        return np.where(tr[t] & (first <= t - n), r, np.nan)
    r1 = np.where(M["brk"][t], np.nan, ret(1))

    def high(k):                                             # k번째 날 250일 신고가(1/0), 판정 불가는 nan
        h = M["memo"].get(("h", k))
        if h is None:
            if k < H_WIN:
                h = nan
            else:
                pm = np.nanmax(np.where(np.isfinite(H[k - H_WIN:k]), H[k - H_WIN:k], -np.inf), axis=0)
                h = np.where(first <= k - H_WIN, (tr[k] & (H[k] > pm)).astype(float), np.nan)
            M["memo"][("h", k)] = h
        return h

    def highs(a, b):                                         # a~b일 사이 한 번이라도 신고가
        xs = [high(k) for k in range(a, b + 1)] if a >= H_WIN else None
        return np.where(np.isfinite(xs[-1]), (np.nan_to_num(np.array(xs)).sum(0) > 0).astype(float), np.nan) if xs else nan

    def ma(n):
        return np.where(first <= t - n + 1, F[t - n + 1:t + 1].mean(0), np.nan) if t >= n - 1 else nan
    m20, m60, m120 = ma(20), ma(60), ma(120)
    p = F[t]
    tv = np.where(tr[t], p * M["V"][t], np.nan)
    with np.errstate(all="ignore"):
        past = np.nan_to_num(F[t - 20:t] * M["V"][t - 20:t]).mean(0) if t >= 20 else nan
        tvx = np.where((past > 0) & (first <= t - 20), tv / np.where(past > 0, past, 1), np.nan)
        pk = np.nanmax(np.where(np.isfinite(H[max(0, t - H_WIN):t + 1]), H[max(0, t - H_WIN):t + 1], -np.inf), axis=0)
        near = (p / pk - 1) * 100
        pc120 = np.nanmax(F[t - 120:t], axis=0) if t >= 120 else nan
    raw, w = np.zeros(N), np.zeros(N)                        # RS: 보드와 같은 식(3개월 0.4 · 6·9·12개월 0.2씩, 있는 기간만)
    for wt, n in ((0.4, 63), (0.2, 126), (0.2, 189), (0.2, 250)):
        r = ret(n)
        g = np.isfinite(r)
        raw[g] += wt * r[g]
        w[g] += wt
    raw = np.where(w > 0, raw / np.where(w > 0, w, 1), np.nan)
    rs, g = nan.copy(), np.flatnonzero(np.isfinite(raw))
    if len(g) > 20:
        rs[g] = (np.argsort(np.argsort(raw[g], kind="stable"), kind="stable") + 1) / len(g) * 100
    out = {"r1": r1, "r5": ret(5), "r20": ret(20), "h1": high(t), "h5": highs(t - 4, t), "h5p": highs(t - 9, t - 5), "h10": highs(t - 9, t), "h20": highs(t - 19, t),
           "a20": np.where(tr[t] & np.isfinite(m20), p > m20, np.nan), "a60": np.where(tr[t] & np.isfinite(m60), p > m60, np.nan),
           "al": np.where(tr[t] & np.isfinite(m120), (p > m20) & (m20 > m60) & (m60 > m120), np.nan),
           "b120": np.where(tr[t] & (first <= t - 120), p > pc120, np.nan) if t >= 120 else nan, "tv": tv, "tvx": tvx, "rs": rs, "near": near, "on": tr[t], "listed": first <= t}
    mk = {}
    for k in ("r1", "r5", "r20"):
        x = out[k][np.isfinite(out[k])]
        mk[k] = float(x.mean()) if len(x) > 20 else None
    out["mk"], out["mtv"] = mk, float(np.nansum(tv))
    M["memo"][t] = out
    return out


def _mean(x):
    x = x[np.isfinite(x)]
    return float(x.mean()) if len(x) else None


def _med(x):
    x = x[np.isfinite(x)]
    return float(np.median(x)) if len(x) else None


def _share(x):
    x = x[np.isfinite(x)]
    return float((x > 0).mean() * 100) if len(x) else None


def _cnt(x):
    return int(np.nansum(x)) if np.isfinite(x).any() else None


def metrics(M: dict, t: int, codes, rules: dict) -> dict:
    """산업 하나의 그날 지표. 판정 못 하는 값은 0이 아니라 None이에요."""
    S = stock_day(M, t)
    ix = np.array([M["pos"][c] for c in codes if c in M["pos"]], int)
    ix = ix[S["listed"][ix]] if len(ix) else ix
    d = str(M["d"][t])
    m: dict = {"d": d, "n_all": len(codes), "n": int(S["on"][ix].sum()) if len(ix) else 0, "n_list": len(ix), "krx": bool(M["fixed"][t] or M["d"][t] < NXT_FROM)}
    if not len(ix):
        return m | {"ok": False}
    g = {k: S[k][ix] for k in ("r1", "r5", "r20", "h1", "h5", "h5p", "h10", "h20", "a20", "a60", "al", "b120", "tv", "tvx", "rs", "near")}
    name = [M["codes"][i] for i in ix]
    mk = S["mk"]
    m["cov"] = m["n"] / len(ix) * 100
    m["ok"] = m["cov"] >= rules["min_cov"] and np.isfinite(g["r1"]).any()
    for k, a in (("1", "r1"), ("5", "r5"), ("20", "r20")):
        m["R" + k], m["MED" + k], m["B" + k] = _mean(g[a]), _med(g[a]), _share(g[a])
        m["RS" + k] = m["R" + k] - mk[a] if m["R" + k] is not None and mk[a] is not None else None
        m["U" + k] = [int((g[a] > 0).sum()), int(np.isfinite(g[a]).sum())]
    hv = int(np.isfinite(g["h1"]).sum())
    m["nh"] = hv                                             # 250일 신고가를 판정할 수 있는 종목 수
    m["H1"], m["H5"], m["H5P"], m["H10"], m["H20"] = (_cnt(g[k]) for k in ("h1", "h5", "h5p", "h10", "h20"))
    m["HR1"] = m["H1"] / hv * 100 if hv else None
    hv10 = int(np.isfinite(g["h10"]).sum())
    m["HR10"] = m["H10"] / hv10 * 100 if hv10 else None
    new = np.isfinite(g["h5"]) & (g["h5"] > 0) & ~(np.nan_to_num(g["h5p"]) > 0) & np.isfinite(g["h5p"])
    m["NEW5"] = int(new.sum()) if np.isfinite(g["h5p"]).any() else None
    m["new5"], m["h1c"], m["h10c"] = ([name[i] for i in np.flatnonzero(x)] for x in (new, np.nan_to_num(g["h1"]) > 0, np.nan_to_num(g["h10"]) > 0))
    m["A20"], m["A60"], m["AL"] = (_share(g[k]) for k in ("a20", "a60", "al"))
    m["N120"] = _cnt(g["b120"])
    m["V1"] = float(np.nansum(g["tv"])) / 1e8
    tvs = [float(np.nansum(M["F"][k, ix] * np.where(M["traded"][k, ix], M["V"][k, ix], 0))) / 1e8 for k in range(max(0, t - 20), t)]
    m["V5"] = float(np.mean([*tvs[-4:], m["V1"]])) if len(tvs) >= 4 else None
    m["V20"] = float(np.mean(tvs)) if len(tvs) == 20 else None
    m["VR20"] = m["V1"] / m["V20"] if m["V20"] else None
    m["VS"] = m["V1"] * 1e8 / S["mtv"] * 100 if S["mtv"] > 0 else None
    # ① 선행 강세 기업
    ex20 = g["r20"] - mk["r20"] if mk["r20"] is not None else np.full(len(ix), np.nan)
    hl = np.nan_to_num(_high_any(M, t, rules["lead_h_days"])[ix]) > 0
    A = hl & (np.nan_to_num(ex20, nan=-999) >= rules["lead_h_ex20"])
    P = (np.nan_to_num(g["r5"], nan=-999) >= rules["lead_p_r5"]) & (np.nan_to_num(g["rs"], nan=-1) >= rules["lead_p_rs"]) & (np.nan_to_num(g["tvx"], nan=-1) >= rules["lead_p_tvx"])
    lead = []
    for i in np.flatnonzero(A | P):
        why = ([f"{rules['lead_h_days']}일 안 250일 신고가 · 시장보다 20일 {ex20[i]:+.1f}%p"] if A[i] else []) + \
              ([f"5일 {g['r5'][i]:+.1f}% · RS {g['rs'][i]:.0f} · 거래대금 {g['tvx'][i]:.1f}배"] if P[i] else [])
        lead.append([name[i], "H" if A[i] and not P[i] else "P" if P[i] and not A[i] else "HP", " / ".join(why), float(np.nan_to_num(ex20[i]))])
    m["lead"] = sorted(lead, key=lambda x: -x[3])
    # 개별 강세: 20·60일선 위 + 시장보다 강함 + 신고가 또는 고점 근접
    so = (np.nan_to_num(g["a20"]) > 0) & (np.nan_to_num(g["a60"]) > 0) & (np.nan_to_num(ex20, nan=-1) > 0) & ((np.nan_to_num(g["h10"]) > 0) | (np.nan_to_num(g["near"], nan=-99) >= -rules["so_near"]))
    m["solo"] = [name[i] for i in sorted(np.flatnonzero(so), key=lambda i: -ex20[i])]
    m["below20"] = [name[i] for i in np.flatnonzero(g["a20"] == 0)]
    # 일부 주도주 집중
    r = g["r20"][np.isfinite(g["r20"])]
    k = max(1, int(np.ceil(len(r) * rules["cc_top"] / 100))) if len(r) else 0
    m["R20X"] = float(np.sort(r)[:-k].mean()) if len(r) > k else None
    top = np.argsort(-np.nan_to_num(g["r20"], nan=-1e9))[:3]
    m["top20"] = [[name[i], float(g["r20"][i])] for i in top if np.isfinite(g["r20"][i])]
    m["conc"] = bool(m["R20"] is not None and m["B20"] is not None and m["R20X"] is not None and m["R20"] >= rules["cc_r20"] and m["B20"] < rules["cc_b20"]
                     and (m["R20"] - m["R20X"]) >= m["R20"] * rules["cc_drop"] / 100)
    m["ok"] = bool(m["ok"])
    return m


def _high_any(M, t, n):
    """최근 n일 안에 250일 신고가를 낸 종목(1/0/판정 불가)."""
    stock_day(M, t)
    S = M["memo"][t]
    if n == 5:
        return S["h5"]
    xs = [stock_day(M, k)["h1"] for k in range(max(0, t - n + 1), t + 1)]
    return np.where(np.isfinite(xs[-1]), (np.nan_to_num(np.array(xs)).sum(0) > 0).astype(float), np.nan)


# ─────────────────────────── 조건 ───────────────────────────
def _ge(a, b):
    return None if a is None else a >= b


def _all(xs):
    """하나라도 거짓이면 거짓, 거짓은 없지만 모르는 게 있으면 모름(None)."""
    return False if any(x is False for x in xs) else None if any(x is None for x in xs) else True


def event(m: dict, R: dict) -> int:
    """0 없음 · 1 일반 집단 강세 · 2 강한 집단 급등."""
    if not m.get("ok"):
        return 0
    base = m["B1"] is not None and m["B1"] >= R["ev_b1"] and m["RS1"] is not None and m["RS1"] >= R["ev_rs1"]
    if base and m["R1"] >= R["ev2_r1"] and m["MED1"] >= R["ev2_med1"]:
        return 2
    return 1 if base and m["R1"] >= R["ev_r1"] and m["MED1"] >= R["ev_med1"] else 0


def paths(m: dict, R: dict) -> tuple:
    """④ 확산 경로 (신고가 확산형, 가격 강세 확산형). 모르면 None."""
    a = _all([_ge(m.get("HR10"), R["sp_hr10"]), _ge(m.get("H10"), R["sp_h10"]), _ge(m.get("NEW5"), R["sp_new5"]), None if m.get("MED5") is None else m["MED5"] > 0])
    b = _all([_ge(m.get("R5"), R["sp_r5"]), _ge(m.get("MED5"), R["sp_med5"]), _ge(m.get("B5"), R["sp_b5"]), _ge(m.get("RS5"), R["sp_rs5"])])
    return a, b


def core5(m: dict, R: dict):
    return _all([_ge(m.get("R20"), R["st_r20"]), None if m.get("MED20") is None else m["MED20"] > R["st_med20"], _ge(m.get("B20"), R["st_b20"]), _ge(m.get("RS20"), R["st_rs20"])])


def _ix(st: dict) -> tuple[list, list]:
    return [x[1] for x in st["ix"]], [x[2] for x in st["ix"]]


def drawdown(st: dict, win: int, since: str | None = None):
    """(최근 win일 고점 대비 %, 고점에서 지난 거래일). since가 있으면 그날부터만 봐요."""
    xs = [x for x in st["ix"][-win:] if since is None or x[0] >= since]
    if not xs:
        return None, None
    lv = [x[1] for x in xs]
    k = max(range(len(lv)), key=lambda i: (lv[i], i))
    return (lv[-1] / lv[k] - 1) * 100, len(lv) - 1 - k


def adjust(st: dict, m: dict, R: dict) -> list:
    """③ 조정 조건 [(이름, 값, 충족)]. 집단 강세 이력이 있을 때만."""
    ev = st.get("ev1")
    if not ev:
        return []
    dd, ago = drawdown(st, R["adj_win"] + 1, ev["d"])
    r = [abs(x) for x in _ix(st)[1]]
    a, b = (np.mean(r[-3:]), np.mean(r[-13:-3])) if len(r) >= 13 else (None, None)
    sq = a / b if a is not None and b else None
    return [(f"단기 고점 대비 {R['adj_dd']:g}% 이상 하락", _f(dd, "%"), None if dd is None else dd <= -R["adj_dd"]),
            (f"당일 상승 참여율 {R['adj_b1']:g}% 이하", _f(m.get("B1"), "%", 0, False), None if m.get("B1") is None else m["B1"] <= R["adj_b1"]),
            (f"{R['adj_stall']}거래일 이상 고점을 못 넘고 변동 폭이 줄어듦", f"고점 {ago}일 전 · 변동 폭 {sq:.1f}배" if sq is not None and ago is not None else "-",
             None if sq is None or ago is None else ago >= R["adj_stall"] and sq <= R["adj_vol"])]


def weak(st: dict, m: dict, R: dict) -> list:
    """⑥ 단기 약화 경고 조건."""
    dd, _ = drawdown(st, 21)
    p, q = m.get("H5P"), m.get("H5")
    drop = (1 - q / p) * 100 if p and q is not None else None
    return [(f"5일 상승 참여율 {R['wk_b5']:g}% 미만", _f(m.get("B5"), "%", 0, False), None if m.get("B5") is None else m["B5"] < R["wk_b5"]),
            (f"시장 대비 5일 {R['wk_rs5']:g}%p 이하", _f(m.get("RS5"), "%p"), None if m.get("RS5") is None else m["RS5"] <= R["wk_rs5"]),
            (f"20일선 위 기업 {R['wk_ma20']:g}% 미만", _f(m.get("A20"), "%", 0, False), None if m.get("A20") is None else m["A20"] < R["wk_ma20"]),
            (f"5일 신고가 기업 수 {R['wk_hdrop']:g}% 이상 감소", f"{p}개 → {q}개" if p and q is not None else "비교 안 함(직전 0개)" if p == 0 else "판정 불가", None if drop is None else drop >= R["wk_hdrop"]),
            (f"산업 지수 20일 고점 대비 {R['wk_dd']:g}% 이상 하락", _f(dd, "%"), None if dd is None else dd <= -R["wk_dd"])]


def broken(m: dict, R: dict) -> list:
    """⑥ 확정에 필요한 20일 추세 훼손(하나 이상)."""
    return [("20일 수익률 중앙값 음수", _f(m.get("MED20"), "%"), None if m.get("MED20") is None else m["MED20"] < 0),
            (f"20일 상승 참여율 {R['wk_b20']:g}% 미만", _f(m.get("B20"), "%", 0, False), None if m.get("B20") is None else m["B20"] < R["wk_b20"]),
            ("시장 대비 20일 음수", _f(m.get("RS20"), "%p"), None if m.get("RS20") is None else m["RS20"] < 0)]


def fade(st: dict, m: dict, R: dict) -> list:
    """산업 강세 소멸 조건 여섯 개."""
    ev = st.get("ev1")
    k = keep_rate(st)
    ls = [x[0] for x in st.get("leads", [])]
    bad = [c for c in ls if c in set(m.get("below20") or [])]
    return [(f"20일 상승 참여율 {R['ex_b20']:g}% 미만", _f(m.get("B20"), "%", 0, False), None if m.get("B20") is None else m["B20"] < R["ex_b20"]),
            ("20일 수익률 중앙값 음수", _f(m.get("MED20"), "%"), None if m.get("MED20") is None else m["MED20"] < 0),
            ("시장 대비 20일 음수", _f(m.get("RS20"), "%p"), None if m.get("RS20") is None else m["RS20"] < 0),
            ("최근 10일 신고가 기업 없음", "판정 불가" if m.get("H10") is None else f"{m['H10']}개", None if m.get("H10") is None else m["H10"] == 0),
            ("첫 집단 강세 전 지수 아래", "-" if k is None else f"첫 상승분 유지율 {k:,.0f}%", None if not ev or k is None else k < 0),
            ("먼저 오른 기업 다수가 20일선 아래", f"{len(bad)}/{len(ls)}" if ls else "-", None if not ls else len(bad) * 2 > len(ls))]


def keep_rate(st: dict):
    """최초 상승분 유지율(%) = (현재 지수 − 급등 전일) ÷ (급등 당일 − 급등 전일). 100을 넘거나 음수여도 그대로 둬요."""
    ev = st.get("ev1")
    if not ev or not st["ix"] or ev["i1"] == ev["i0"]:
        return None
    return (st["ix"][-1][1] - ev["i0"]) / (ev["i1"] - ev["i0"]) * 100


def blow(st: dict, m: dict, R: dict) -> list:
    """시세 분출 조건 다섯 개(3개 이상이면 배지)."""
    lv = _ix(st)[0]
    gap = (lv[-1] / np.mean(lv[-20:]) - 1) * 100 if len(lv) >= 20 else None
    return [(f"당일 평균 {R['bl_r1']:g}% 이상", _f(m.get("R1"), "%"), _ge(m.get("R1"), R["bl_r1"])),
            (f"당일 상승 참여율 {R['bl_b1']:g}% 이상", _f(m.get("B1"), "%", 0, False), _ge(m.get("B1"), R["bl_b1"])),
            (f"당일 신고가 기업 {R['bl_hr1']:g}% 이상", _f(m.get("HR1"), "%", 0, False), _ge(m.get("HR1"), R["bl_hr1"])),
            (f"5일 평균 {R['bl_r5']:g}% 이상", _f(m.get("R5"), "%"), _ge(m.get("R5"), R["bl_r5"])),
            (f"산업 지수 20일선 이격 {R['bl_gap']:g}% 이상", _f(gap, "%"), _ge(gap, R["bl_gap"]))]


def _f(v, u="", d=1, sign=True) -> str:
    if v is None or v != v:
        return "판정 불가"
    return (f"{v:+.{d}f}" if sign else f"{v:.{d}f}") + u


def _n(conds) -> int:
    return sum(1 for c in conds if c[2] is True)


# ─────────────────────────── 상태 전이 ───────────────────────────
def new_state(name: str) -> dict:
    return {"name": name, "stage": 0, "prev": None, "since": None, "days": 0, "last": None, "ix": [], "quiet": 0, "gone": 0,
            "q": {"a": [], "b": [], "c": [], "w": [], "x": []}, "cyc": None, "leads": [], "ev1": None, "evs": [], "seen": [], "via": "", "re": 0, "hist": [], "cycles": [], "hold": None}


def _push(st, k, v, n=10):
    st["q"][k] = [*st["q"][k], v][-n:]


def _go(st: dict, to, d: str, why: str):
    st["hist"] = [*st["hist"], {"d": d, "a": st["stage"], "b": to, "why": why}][-24:]
    st["prev"], st["stage"], st["since"], st["days"] = st["stage"], to, d, 1
    st["via"] = ""
    if isinstance(to, int):
        st["seen"] = sorted({*st["seen"], to})


def _open(st: dict, d: str):
    """새 주기 시작."""
    st["cyc"] = {"id": f"{st['name']}-{d}", "start": d, "i0": st["ix"][-2][1] if len(st["ix"]) > 1 else st["ix"][-1][1], "top": 0.0}
    st["leads"], st["ev1"], st["evs"], st["seen"], st["re"], st["quiet"], st["gone"] = [], None, [], [], 0, 0, 0
    for k in ("a", "b", "c", "w", "x"):
        st["q"][k] = []


def _close(st: dict, d: str, how: str):
    """주기 마감 기록(시작·최고 단계·최고 수익률·끝)."""
    c = st["cyc"]
    if c:
        ld = st["leads"][0] if st["leads"] else None
        st["cycles"] = [*st["cycles"], {"id": c["id"], "start": c["start"], "ev": (st["ev1"] or {}).get("d"), "end": d, "max": max([s for s in st["seen"] if isinstance(s, int)] or [0]),
                                        "top": round(c["top"], 1), "how": how, "lead": ld[0] if ld else None, "n_ev": len(st["evs"]), "re": st["re"]}][-6:]
    st["cyc"] = None


KEEP = 90                                      # 산업마다 남겨 두는 날 수(차트·고점 계산)


def step(st0: dict, m: dict, R: dict) -> dict:
    """어제 상태 + 오늘 지표 → 오늘 상태(원본은 안 고쳐요). 같은 날을 두 번 넣으면 그대로 돌려줘요."""
    st = _step(st0, m, R)
    if st is not st0 and st["last"] == m["d"] and st["ix"] and st["ix"][-1][0] == m["d"]:
        st["ix"][-1][8] = st["stage"]
        if st["hist"] and st["hist"][-1]["d"] == m["d"]:
            st["hist"][-1]["rv"] = R["v"]                    # 어떤 기준판으로 판정했는지
    return st


def _step(st0: dict, m: dict, R: dict) -> dict:
    if st0["last"] and m["d"] <= st0["last"]:
        return st0
    st = copy.deepcopy(st0)
    d = m["d"]
    if not m.get("ok"):                                       # 시세가 모자란 날: 단계를 움직이지 않고 직전 판정을 그대로 둬요
        st["hold"] = d
        return st
    st["last"], st["hold"] = d, None
    lv = st["ix"][-1][1] if st["ix"] else 100.0
    r = lambda v, n: None if v is None else round(float(v), n)  # noqa: E731
    # [날짜, 산업 지수, 당일 평균, 당일 참여율, 20일 참여율, 10일 신고가 수, 추정 거래대금(억), 시장 대비 20일, 단계]
    st["ix"] = [*st["ix"], [d, round(lv * (1 + m["R1"] / 100), 4), r(m["R1"], 3), r(m["B1"], 1), r(m["B20"], 1), m["H10"], r(m["V1"], 0), r(m["RS20"], 1), None]][-KEEP:]
    st["days"] += 1
    ev, ld = event(m, R), m["lead"]
    s = st["stage"]
    if st["cyc"]:
        st["cyc"]["top"] = max(st["cyc"]["top"], (st["ix"][-1][1] / st["cyc"]["i0"] - 1) * 100)

    def add_leads():
        have = {x[0] for x in st["leads"]}
        st["leads"] = [*st["leads"], *([c, d, why] for c, _k, why, _e in ld if c not in have)][:12]

    def add_event():
        st["evs"] = [*st["evs"], [d, ev]][-40:]
        if not st["ev1"]:
            st["ev1"] = {"d": d, "k": ev, "i0": lv, "i1": st["ix"][-1][1], "tv": m["V1"]}
    txt = f"평균 {m['R1']:+.1f}% · 중앙값 {m['MED1']:+.1f}% · {m['U1'][0]}/{m['U1'][1]} 상승"
    # ── 집단 강세: 어디서든 바로 기록. ⓪①SX에서는 ②로
    if ev and s in (0, 1, "S", "X"):
        if s in ("S", "X") or not st["cyc"]:
            _open(st, d)
        add_leads()
        add_event()
        _go(st, 2, d, ("강한 집단 급등" if ev == 2 else "집단 강세") + f" ({txt})")
        pa, pb = paths(m, R)
        for k, v in (("a", pa), ("b", pb), ("c", core5(m, R)), ("w", _n(weak(st, m, R)) >= R["wk_n"]), ("x", False)):
            _push(st, k, v)
        return st
    if ev:
        add_event()
    if s == 0:
        if ld:
            _open(st, d)
            add_leads()
            _go(st, 1, d, f"먼저 오른 기업 {len(ld)}개")
        return st
    if s == 1:
        add_leads()
        st["quiet"] = 0 if ld else st["quiet"] + 1
        if st["quiet"] >= R["lead_quiet"]:
            _close(st, d, "선행 강세가 이어지지 않음")
            _go(st, 0, d, f"선행 강세 기업이 {R['lead_quiet']}일 연속 없음")
        return st
    if s == "X":
        if st["days"] > R["ex_show"]:
            _go(st, 0, d, "새 주기를 기다림")
        return st
    if s == "S":
        st["gone"] = 0 if m["solo"] else st["gone"] + 1
        if st["gone"] >= R["so_gone"]:
            _go(st, "X", d, "남아 있던 강한 종목도 추세가 꺾임")
        elif st["days"] > R["so_days"]:
            _go(st, 0, d, "새 주기를 기다림")
        return st
    # ── ②~⑥
    pa, pb = paths(m, R)
    wk, br, fd, aj = weak(st, m, R), broken(m, R), fade(st, m, R), adjust(st, m, R)
    warn = _n(wk) >= R["wk_n"]
    for k, v in (("a", pa), ("b", pb), ("c", core5(m, R)), ("w", warn), ("x", _n(fd) >= R["ex_n"])):
        _push(st, k, v)
    q = st["q"]
    adj = _n(aj) > 0
    on = [bool(a) or bool(b) for a, b in zip(q["a"], q["b"])]
    fell = m["R1"] < 0 or m["B1"] <= R["adj_b1"]
    spread = bool(pa or pb) and sum(on[-R["sp_win"]:]) >= R["sp_need"] and not fell
    kind = "동반 확산형" if pa and pb else "신고가 확산형" if pa else "가격 강세 확산형"
    cand = sum(1 for x in q["x"][-R["ex_win"]:] if x) >= R["ex_need"]
    k, age = keep_rate(st), sum(1 for x in st["ix"] if x[0] > st["ev1"]["d"])
    end = cand and not ev and (age >= R["ex_age"] or (k is not None and k < 0))

    def finish():
        why = "소멸 조건 " + " · ".join(c[0] for c in fd if c[2] is True)
        if m["solo"]:
            _close(st, d, "개별 강세 지속")
            _go(st, "S", d, why + f" / 남은 강한 종목 {len(m['solo'])}개")
        else:
            _close(st, d, "산업 강세 소멸")
            _go(st, "X", d, why)
    aw = " · ".join(f"{c[0]}({c[1]})" for c in aj if c[2] is True)
    if s in (2, 3):
        if spread:
            _go(st, 4, d, f"{kind} · 최근 {R['sp_win']}일 중 {sum(on[-R['sp_win']:])}일")
            st["via"] = kind
        elif s == 2 and adj and not ev:
            _go(st, 3, d, aw)
        elif end:
            finish()
        return st
    if s == 4:
        ex = [_ge(m.get("HR10"), R["st_hr10"]), _ge(m.get("A20"), R["st_ma20"]), len([1 for x in st["evs"] if x[0] >= _ago(st, 10)]) >= R["st_ev10"]]
        cn = sum(1 for x in q["c"][-R["st_win"]:] if x)
        if pa or pb:
            st["via"] = kind
        if cn >= R["st_need"] and any(x is True for x in ex) and not warn:
            _go(st, 5, d, f"정착 핵심 조건 최근 {R['st_win']}일 중 {cn}일 · 20일 {m['R20']:+.1f}%(시장보다 {m['RS20']:+.1f}%p)")
        elif end:
            finish()
        elif adj and not ev and len(on) >= R["sp_off"] and not any(on[-R["sp_off"]:]):
            _go(st, 3, d, "재조정: " + aw)
        return st
    if s == 5:
        wn = sum(1 for x in q["w"][-R["wk_win"]:] if x)
        if wn >= R["wk_need"] and _n(br) and not ev:
            _go(st, 6, d, f"약화 경고 최근 {R['wk_win']}일 중 {wn}일 · " + " · ".join(f"{c[0]}({c[1]})" for c in br if c[2] is True))
            q["a"], q["b"], q["x"] = [], [], []               # 재확산·소멸은 약화로 바뀐 뒤의 날만 세요
        return st
    if s == 6:
        if spread:
            st["re"] += 1
            _go(st, 4, d, f"재확산: {kind}")
            st["via"] = kind
        elif end:
            finish()
    return st


def _ago(st: dict, n: int) -> str:
    return st["ix"][-n][0] if len(st["ix"]) >= n else (st["ix"][0][0] if st["ix"] else "")


def flags(st: dict, m: dict, R: dict) -> dict:
    """그날의 위험·예외 표시."""
    if not m.get("ok") or not st["ix"]:
        return {}
    out = {}
    if _n(blow(st, m, R)) >= R["bl_n"]:
        out["blow"] = True
    if st["stage"] in (2, 3, 4, 5, 6) and _n(weak(st, m, R)) >= R["wk_n"]:
        out["warn"] = True
    if m.get("conc"):
        out["conc"] = True
    if st["stage"] in (2, 3, 4, 6) and sum(1 for x in st["q"]["x"][-R["ex_win"]:] if x) >= R["ex_need"]:
        out["fade"] = True                                    # 소멸 후보(아직 확정은 아님)
    return out


def trust(m: dict, R: dict) -> tuple[str, str]:
    """표본 크기에 따른 신뢰도 (키, 글)."""
    n = m.get("n") or 0
    return ("solo", "개별 종목 관찰만") if n <= R["n_solo"] else ("small", "소표본 참고") if n <= R["n_small"] else ("warn", "신뢰도 주의") if n <= R["n_warn"] else ("ok", "")


# ─────────────────────────── 여러 날 · 여러 산업 ───────────────────────────
def run(M: dict, mp: dict, R: dict, states: dict | None = None, start: int | None = None, keep: bool = False):
    """날짜 순서대로 판정. states가 있으면 그다음 날부터만 이어서 해요(증분). → (상태, {산업: [(지표, 단계, 표시, 경로), ...]})"""
    T = len(M["d"])
    st = {i["name"]: (states or {}).get(i["name"]) or new_state(i["name"]) for i in mp["industries"]}
    log: dict = {k: [] for k in st}
    t0 = {k: int(np.searchsorted(M["d"], np.datetime64(s["last"]), side="right")) if s["last"] else (21 if start is None else start) for k, s in st.items()}
    for t in range(min(t0.values(), default=T), T):
        d = str(M["d"][t])
        for ind in mp["industries"]:
            k = ind["name"]
            if t < t0[k]:
                continue
            m = metrics(M, t, members(ind, d), R)
            st[k] = step(st[k], m, R)
            if keep:
                log[k].append((m, st[k]["stage"], flags(st[k], m, R), st[k]["via"]))
        for x in [x for x in M["memo"] if (x[1] if isinstance(x, tuple) else x) < t - 30]:      # (메모리) 지난 날의 중간값은 버려요
            del M["memo"][x]
    return st, log


# ─────────────────────────── 화면용 설명 ───────────────────────────
def _row(name, val, ok):
    return [name, val, None if ok is None else bool(ok)]


def cond_event(m, R) -> list:
    return [_row(f"당일 평균 +{R['ev_r1']:g}% 이상", _f(m.get("R1"), "%"), _ge(m.get("R1"), R["ev_r1"])), _row(f"당일 중앙값 +{R['ev_med1']:g}% 이상", _f(m.get("MED1"), "%"), _ge(m.get("MED1"), R["ev_med1"])),
            _row(f"당일 상승 참여율 {R['ev_b1']:g}% 이상", _f(m.get("B1"), "%", 0, False), _ge(m.get("B1"), R["ev_b1"])), _row(f"시장 대비 당일 +{R['ev_rs1']:g}%p 이상", _f(m.get("RS1"), "%p"), _ge(m.get("RS1"), R["ev_rs1"]))]


def cond_high(m, R) -> list:
    n = lambda k, u="개": "판정 불가" if m.get(k) is None else f"{m[k]}{u}"  # noqa: E731
    return [_row(f"10일 신고가 기업 비율 {R['sp_hr10']:g}% 이상", _f(m.get("HR10"), "%", 1, False), _ge(m.get("HR10"), R["sp_hr10"])), _row(f"10일 신고가 기업 {R['sp_h10']}개 이상", n("H10"), _ge(m.get("H10"), R["sp_h10"])),
            _row(f"5일 새 신고가 기업 {R['sp_new5']}개 이상", n("NEW5"), _ge(m.get("NEW5"), R["sp_new5"])), _row("5일 중앙값 양수", _f(m.get("MED5"), "%"), None if m.get("MED5") is None else m["MED5"] > 0)]


def cond_price(m, R) -> list:
    return [_row(f"5일 산업 평균 +{R['sp_r5']:g}% 이상", _f(m.get("R5"), "%"), _ge(m.get("R5"), R["sp_r5"])), _row(f"5일 중앙값 +{R['sp_med5']:g}% 이상", _f(m.get("MED5"), "%"), _ge(m.get("MED5"), R["sp_med5"])),
            _row(f"5일 참여율 {R['sp_b5']:g}% 이상", _f(m.get("B5"), "%", 1, False), _ge(m.get("B5"), R["sp_b5"])), _row(f"5일 상대강도 +{R['sp_rs5']:g}%p 이상", _f(m.get("RS5"), "%p"), _ge(m.get("RS5"), R["sp_rs5"]))]


def cond_core(m, R) -> list:
    return [_row(f"20일 평균 +{R['st_r20']:g}% 이상", _f(m.get("R20"), "%"), _ge(m.get("R20"), R["st_r20"])), _row("20일 중앙값 양수", _f(m.get("MED20"), "%"), None if m.get("MED20") is None else m["MED20"] > R["st_med20"]),
            _row(f"20일 참여율 {R['st_b20']:g}% 이상", _f(m.get("B20"), "%", 1, False), _ge(m.get("B20"), R["st_b20"])), _row(f"20일 상대강도 +{R['st_rs20']:g}%p 이상", _f(m.get("RS20"), "%p"), _ge(m.get("RS20"), R["st_rs20"]))]


def cond_extra(st, m, R) -> list:
    n = len([1 for x in st["evs"] if x[0] >= _ago(st, 10)])
    return [_row(f"10일 신고가 비율 {R['st_hr10']:g}% 이상", _f(m.get("HR10"), "%", 1, False), _ge(m.get("HR10"), R["st_hr10"])), _row(f"20일선 위 기업 {R['st_ma20']:g}% 이상", _f(m.get("A20"), "%", 1, False), _ge(m.get("A20"), R["st_ma20"])),
            _row(f"10일 안 집단 강세 {R['st_ev10']}회 이상", f"{n}회", n >= R["st_ev10"])]


def watch3(st, m) -> list:
    """③에서 지켜볼 값: (이름, 값, 양호/주의/위험)."""
    k = keep_rate(st)
    g = lambda v, a, b: None if v is None else "양호" if v >= a else "주의" if v >= b else "위험"  # noqa: E731
    return [["첫 상승분 유지율", "-" if k is None else f"{k:,.0f}%", g(k, 70, 40)], ["20일선 위 기업", _f(m.get("A20"), "%", 0, False), g(m.get("A20"), 60, 40)], ["시장 대비 5일", _f(m.get("RS5"), "%p"), g(m.get("RS5"), 3, 0)]]


def explain(st: dict, m: dict, R: dict) -> dict:
    """지금 단계의 근거 · 다음 단계 조건 · 위험 신호(실제 숫자와 충족 여부)."""
    s, q = st["stage"], st["q"]
    on = [bool(a) or bool(b) for a, b in zip(q["a"], q["b"])]
    c5, w5, x5 = (sum(1 for x in q[k][-5:] if x) for k in ("c", "w", "x"))
    sp = f"두 길 중 하나가 최근 {R['sp_win']}일 중 {R['sp_need']}일 이상 (지금 {sum(on[-R['sp_win']:])}일)"
    wk = [_row(*x) for x in weak(st, m, R)] if st["ix"] else []
    fd = [_row(*x) for x in fade(st, m, R)] if st["ev1"] else []
    G = lambda t, rows, note="": {"t": t, "rows": rows, "note": note}  # noqa: E731
    path = [G("길 1 · 가격 강세 확산", cond_price(m, R), "네 가지를 모두 채운 날"), G("길 2 · 신고가 확산", cond_high(m, R), "네 가지를 모두 채운 날")]
    core = [G("핵심 네 가지", cond_core(m, R), f"모두 채운 날이 최근 {R['st_win']}일 중 {R['st_need']}일 이상 (지금 {c5}일)"), G("추가 조건", cond_extra(st, m, R), "하나 이상")]
    ev = [G("집단 강세", cond_event(m, R), f"네 가지를 한날에 모두 (강한 급등은 평균 +{R['ev2_r1']:g}% · 중앙값 +{R['ev2_med1']:g}%)")]
    wkg = G("단기 약화 경고", wk, f"{R['wk_n']}개 이상이면 경고 · 최근 {R['wk_win']}일 중 {R['wk_need']}일이면 약화 후보 (지금 {w5}일)")
    fdg = G("산업 강세 소멸", fd, f"{R['ex_n']}개 이상인 날이 최근 {R['ex_win']}일 중 {R['ex_need']}일 (지금 {x5}일)")
    if s in (0, 1):
        now = [G("먼저 오른 기업", [], "신고가 선행 또는 가격 선행")]
        return {"now": now, "next": [2, ev], "risk": [None, []]}
    if s == 2:
        return {"now": ev, "next": [4, path], "sp": sp, "risk": ["③ 조정 및 검증", [G("조정 조건", [_row(*x) for x in adjust(st, m, R)], "하나 이상")]]}
    if s == 3:
        return {"now": [G("조정 조건", [_row(*x) for x in adjust(st, m, R)], "지금 걸려 있는 것")], "watch": watch3(st, m), "next": [4, path], "sp": sp, "risk": ["산업 강세 소멸", [fdg]]}
    if s == 4:
        return {"now": path, "next": [5, core], "sp": sp, "risk": ["③ 재조정 · 소멸", [wkg, fdg]]}
    if s == 5:
        return {"now": core, "next": [None, []], "risk": ["⑥ 주도력 약화", [wkg, G("20일 추세 훼손", [_row(*x) for x in broken(m, R)], "경고와 함께 하나 이상이면 약화 확정")]]}
    if s == 6:
        return {"now": [wkg, G("20일 추세 훼손", [_row(*x) for x in broken(m, R)], "")], "next": [4, path], "sp": sp, "risk": ["산업 강세 소멸", [fdg]]}
    return {"now": [fdg] if fd else [], "next": [2, ev], "risk": [None, []]}
