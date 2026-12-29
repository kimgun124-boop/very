"""🧪 원칙 검증(백테스트): 내 돌파매매 원칙을 실제 과거 일봉에 그대로 돌려 성적을 내요.

- 만들기: `python bt.py build bt.json.gz` (GitHub Actions .github/workflows/bt.yml — 매주 토요일, lab 브랜치에 저장)
- 쓰기: 앱은 결과 파일만 받아 보여줘요(앱에서는 계산 안 함 → 느려지지 않아요)
- 정직하게 재려고 지킨 것
  · 신호는 그날 종가까지의 자료로만, 매수는 '다음 날 시가'(미래 자료를 쓰지 않아요)
  · 같은 날 손절가와 익절가를 다 스쳤으면 손절로 처리, 갭하락이면 손절가가 아니라 시가에 팔림
  · 세금·수수료·미끄러짐 COST%를 모든 거래에서 뺌
  · '아무 날 산 경우'(같은 종목들·같은 청산)를 나란히 재서, 원칙이 정말 보탠 만큼만 봐요
- 한계: 지금 상장된 종목만 있어서(상장폐지 종목 없음) 성적이 실제보다 좋게 나와요. 영업이익 정배열·업종 분류는 그때 자료가 없어
  영업이익 조건과 '섹터 대장주' 조건은 빼고, 업종은 지금 분류를 써요.
⚠️ FREEZE(규칙을 굳힌 날) 뒤 거래만 '진짜 실전 성적'이에요. 규칙(RULE)을 바꾸면 FREEZE도 그날로 바꿔요.
"""
from __future__ import annotations

import gzip
import json
import os
import sys
import time

import numpy as np
import pandas as pd

URL = os.environ.get("BT_URL") or "https://raw.githubusercontent.com/kimgun124-boop/very/lab/bt.json.gz"
FORMAT = 1
FREEZE = "2026-12-27"
COST = 0.5                     # 왕복 세금·수수료·미끄러짐(%)
BARS = 2700                    # 약 11년
RULE = {"vol": 1.5, "chg": 3.0, "dcr": 60.0, "tv20": 30e8, "ext": 20.0, "rs": 70.0, "sec_n": 2, "sec_days": 5,
        "stop": 8.0, "risk": 1.5, "max_pos": 8}
STEPS = [("rand", "아무 날 산 경우"), ("a", "52주 신고가 돌파만"), ("b", "+ 거래량 1.5배·장대양봉"), ("c", "+ 지수 60일선 위"),
         ("d", "+ RS 70↑·지수보다 강함"), ("e", "+ 같은 업종 2종목↑ 신고가 = 내 원칙")]


# ─────────────────────────── 지표 ───────────────────────────
def _prev_max(x: np.ndarray, n: int, minp: int) -> np.ndarray:
    return pd.Series(x).rolling(n, min_periods=minp).max().shift(1).to_numpy()


def _ma(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x).rolling(n, min_periods=n).mean().to_numpy()


def _ret(c: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(c), np.nan)
    if len(c) > n:
        out[n:] = (c[n:] / c[:-n] - 1) * 100
    return out


def rs_raw(c: np.ndarray) -> np.ndarray:
    """보드의 RS 원점수와 같은 식(data.rs_raw_score): 3개월 0.4 · 6·9·12개월 0.2씩."""
    return 0.4 * _ret(c, 63) + 0.2 * _ret(c, 126) + 0.2 * _ret(c, 189) + 0.2 * _ret(c, 250)


def feats(a) -> dict:
    """한 종목 일봉 (d,o,h,l,c,v) → 날마다의 조건 값."""
    d, o, h, l, c, v = a
    with np.errstate(all="ignore"):
        pc = np.r_[np.nan, c[:-1]]
        tr = np.nanmax(np.vstack([h - l, np.abs(h - pc), np.abs(l - pc)]), axis=0)
        ph = _prev_max(h, 250, 240)
        vx = v / pd.Series(v).rolling(20, min_periods=15).mean().shift(1).to_numpy()
        tv20 = pd.Series(c * v).rolling(20, min_periods=15).mean().shift(1).to_numpy()
        rng = h - l
        dcr = np.where(rng > 0, (c - l) / np.where(rng > 0, rng, 1) * 100, 50.0)
        return {"ph": ph, "vx": vx, "tv20": tv20, "dcr": dcr, "chg": (c / pc - 1) * 100, "ext": (c / _ma(c, 20) - 1) * 100,
                "atr": _ma(tr, 20) / c * 100, "raw": rs_raw(c), "ma5": _ma(c, 5), "ma50": _ma(c, 50)}


# ─────────────────────────── 한 번의 매매 ───────────────────────────
def trade(a, f: dict, i: int, rule: dict = RULE) -> dict | None:
    """i일 종가에 신호 → i+1일 시가 매수. 손절 8%(ATR이 크면 ATR) · 3R에서 절반 · 나머지는 5일선이 50일선 아래로 갈 때.
    고점이 +2R이면 손절을 본절로, +4R이면 +1R, +5R이면 +2R … 로 올려요."""
    d, o, h, l, c, v = a
    n = len(c)
    k = i + 1
    if k >= n or not (o[k] > 0) or not (v[k] > 0):
        return None
    if h[k] == l[k] and c[k] > c[i]:                 # 종일 상한가로 잠겨 살 수 없던 날
        return None
    e = float(o[k])
    atr = f["atr"][i]
    s = max(rule["stop"], float(atr) if atr == atr else 0.0)
    s = min(s, 25.0)
    stop, tgt, peak, half, out, fills = e * (1 - s / 100), e * (1 + 3 * s / 100), e, False, None, []
    for j in range(k, n):
        if not (v[j] > 0) or not (o[j] > 0):         # 거래정지일은 팔 수 없어요
            continue
        left = 0.5 if half else 1.0
        if out == "ma":                               # 어제 종가에 5일선 < 50일선 → 오늘 시가에 정리
            fills.append((j, left, float(o[j])))
            break
        if j > k and o[j] <= stop:
            fills.append((j, left, float(o[j])))
            out = "stop"
            break
        if l[j] <= stop:
            fills.append((j, left, float(stop)))
            out = "stop"
            break
        if not half and h[j] >= tgt:
            fills.append((j, 0.5, float(max(tgt, o[j]))))
            half = True
        peak = max(peak, float(h[j]))
        r = (peak / e - 1) * 100 / s
        if r >= 4:
            stop = max(stop, e * (1 + (np.floor(r) - 3) * s / 100))
        elif r >= 2:
            stop = max(stop, e)
        if half and f["ma5"][j] < f["ma50"][j]:
            out = "ma"
    done = abs(sum(q for _, q, _ in fills) - 1) < 1e-9
    if not done:
        fills.append((n - 1, 1 - sum(q for _, q, _ in fills), float(c[-1])))
    ret = sum(q * (p / e - 1) for _, q, p in fills) * 100 - COST
    return {"i": i, "k": k, "x": fills[-1][0], "e": e, "s": s, "ret": ret, "R": ret / s, "half": half, "open": not done,
            "why": "보유 중" if not done else ("5일선 이탈" if out == "ma" else "손절" if ret < -COST - 0.01 else "본전" if ret <= 0 else "이익 보호"), "fills": fills}


# ─────────────────────────── 전체 돌리기 ───────────────────────────
def run(arrs: dict, group: dict, names: dict, idx: dict, rule: dict = RULE, seed: int = 7) -> dict:
    """arrs {코드: (d,o,h,l,c,v)} · group {코드: 업종} · idx {'코스피': arr, '코스닥': arr}"""
    codes = [c for c in sorted(arrs) if len(arrs[c][0]) > 270]
    F = {c: feats(arrs[c]) for c in codes}
    cal = idx["코스피"][0]
    pos = {c: np.searchsorted(cal, arrs[c][0]) for c in codes}
    T = len(cal)
    # 지수: 60일선 위 · 지수의 RS 원점수
    ok_idx, raw_idx = np.ones(T, bool), np.full(T, -np.inf)
    for a in idx.values():
        up, rr = a[4] > _ma(a[4], 60), rs_raw(a[4])
        at = np.searchsorted(a[0], cal)
        at = np.clip(at, 0, len(a[0]) - 1)
        same = a[0][at] == cal
        ok_idx &= np.where(same, up[at], False)
        raw_idx = np.fmax(raw_idx, np.where(same, rr[at], np.nan))
    # 날마다 전 종목 RS 순위(백분위)
    M = np.full((T, len(codes)), np.nan, dtype="float32")
    for j, c in enumerate(codes):
        p = pos[c]
        g = (p < T) & (cal[np.minimum(p, T - 1)] == arrs[c][0])
        M[p[g], j] = F[c]["raw"][g]
    rank = pd.DataFrame(M).rank(axis=1, pct=True).to_numpy(dtype="float32") * 100
    # 업종별 최근 5거래일 신고가 종목 수(거래대금 30억↑)
    gs = {g: k for k, g in enumerate(sorted({group.get(c) or "" for c in codes}))}
    nh = np.zeros((T, len(gs)), dtype="int16")
    for c in codes:
        g = group.get(c) or ""
        if not g:
            continue
        f = F[c]
        hit = (arrs[c][2] > f["ph"]) & (f["tv20"] >= rule["tv20"])
        s = np.zeros(T, bool)
        q = pos[c][hit]
        s[q[q < T]] = True
        nh[:, gs[g]] += (np.convolve(s, np.ones(rule["sec_days"]), "full")[:T] > 0)
    rng = np.random.default_rng(seed)
    out = {k: [] for k, _ in STEPS}
    for j, c in enumerate(codes):
        a, f, p = arrs[c], F[c], np.minimum(pos[c], T - 1)
        live = f["tv20"] >= rule["tv20"]
        A = live & (a[4] > f["ph"])
        B = A & (f["vx"] >= rule["vol"]) & (a[4] > a[1]) & (f["chg"] >= rule["chg"]) & (f["dcr"] >= rule["dcr"]) & (f["ext"] <= rule["ext"])
        C = B & ok_idx[p]
        rk = rank[p, j]
        D = C & (rk >= rule["rs"]) & (f["raw"] > raw_idx[p])
        g = group.get(c) or ""
        E = D & (nh[p, gs[g]] >= rule["sec_n"]) if g else np.zeros(len(D), bool)
        Z = live & np.isfinite(f["ph"]) & (rng.random(len(live)) < 0.012)
        for key, S in (("rand", Z), ("a", A), ("b", B), ("c", C), ("d", D), ("e", E)):
            busy = -1
            for i in np.flatnonzero(S):
                if i <= busy:
                    continue
                t = trade(a, f, int(i), rule)
                if t is None:
                    if i + 1 >= len(a[0]) and key == "e":
                        out.setdefault("next", []).append({"code": c, "name": names.get(c, c), "d": str(a[0][i])})
                    continue
                busy = t["x"]
                t.update(code=c, d0=a[0][t["k"]], d1=a[0][t["x"]], rs=float(rk[i]) if rk[i] == rk[i] else 0.0)
                out[key].append(t)
    out["_n"], out["_cal"] = len(codes), cal
    out["_ctx"] = {"codes": codes, "F": F, "pos": pos, "ok_idx": ok_idx, "raw_idx": raw_idx, "rank": rank, "nh": nh, "gs": gs}
    return out


def stat(ts: list[dict], boot: int = 400) -> dict:
    if not ts:
        return {"n": 0}
    r, R = np.array([t["ret"] for t in ts]), np.array([t["R"] for t in ts])
    order = np.argsort([t["d1"] for t in ts], kind="stable")
    streak = best = 0
    for x in R[order]:
        streak = streak + 1 if x <= 0 else 0
        best = max(best, streak)
    w, ls = R > 0, R <= 0
    # 같은 달에 산 거래는 서로 닮아서, 달 단위로 묶어 뽑기를 되풀이해 평균 R의 95% 범위를 내요
    mon = np.array([str(t["d0"])[:7] for t in ts])
    u, inv = np.unique(mon, return_inverse=True)
    sm, ct = np.bincount(inv, R), np.bincount(inv)
    g = np.random.default_rng(3).integers(0, len(u), (boot, len(u)))
    bs = sm[g].sum(1) / ct[g].sum(1)
    loss = -R[ls].sum()
    f = lambda v, k=2: round(float(v), k)  # noqa: E731
    return {"n": len(ts), "win": f(w.mean() * 100, 1), "even": f(((r >= -COST - 0.01) & (r <= 0)).mean() * 100, 1), "ret": f(r.mean()), "R": f(R.mean(), 3), "med": f(np.median(R)),
            "aw": f(R[w].mean()) if w.any() else None, "al": f(R[ls].mean()) if ls.any() else None,
            "pf": f(R[w].sum() / loss) if loss > 0 else None, "streak": int(best), "half": f(np.mean([t["half"] for t in ts]) * 100, 1),
            "hold": int(np.median([t["x"] - t["k"] + 1 for t in ts])), "open": int(sum(t["open"] for t in ts)),
            "lo": f(np.percentile(bs, 2.5), 3), "hi": f(np.percentile(bs, 97.5), 3), "months": len(u)}


def portfolio(ts: list[dict], arrs: dict, cal: np.ndarray, rule: dict = RULE) -> dict:
    """내 자금 규칙으로 굴린 계좌: 종목당 위험 1.5%, 최대 8종목, 현금 안에서만. 같은 날 신호가 많으면 RS 높은 순."""
    if not ts:
        return {}
    by = {}
    for t in ts:
        by.setdefault(t["d0"], []).append(t)
    cal = cal[cal >= min(by)]
    cash, held, curve, took = 1.0, [], [], 0
    last = 1.0
    for d in cal:
        for t in sorted(by.get(d, []), key=lambda t: -t["rs"]):          # 시가 매수(어제 평가액 기준)
            amt = min(last * rule["risk"] / t["s"], cash)
            if len(held) >= rule["max_pos"] or amt < last * 0.02:
                continue
            cash -= amt
            took += 1
            held.append({"t": t, "q": amt / t["e"], "left": 1.0, "fi": 0, "px": t["e"]})
        keep = []
        val = 0.0
        for p in held:
            t = p["t"]
            a = arrs[t["code"]]
            while p["fi"] < len(t["fills"]):
                j, q, px = t["fills"][p["fi"]]
                if a[0][j] != d or (t["open"] and p["fi"] == len(t["fills"]) - 1):
                    break
                cash += p["q"] * q * px * (1 - COST / 100)
                p["left"] -= q
                p["fi"] += 1
            if p["left"] > 1e-9:
                j = np.searchsorted(a[0], d)
                if j < len(a[0]) and a[0][j] == d:
                    p["px"] = float(a[4][j])
                val += p["q"] * p["left"] * p["px"]
                keep.append(p)
        held = keep
        last = cash + val
        curve.append(last)
    eq = np.array(curve)
    yrs = (cal[-1] - cal[0]).astype(int) / 365.25
    dd = eq / np.maximum.accumulate(eq) - 1
    return {"d": cal, "eq": eq, "took": took, "cagr": round((eq[-1] ** (1 / yrs) - 1) * 100, 1) if yrs > 0.5 else None,
            "mdd": round(float(dd.min()) * 100, 1), "total": round((eq[-1] - 1) * 100, 1)}


# ─────────────────────────── 언제 사면 좋았나 · 추세는 언제 꺾였나 ───────────────────────────
# 같은 신호를 여러 방식으로 사 보고(진입 시점), 신호가 뜬 날의 상황별로 나눠 보고(조건), 오른 추세가 어떤 신호 뒤에 꺾였는지 셉니다.
# 청산 규칙은 위 trade()와 똑같아요(손절 8%·ATR, 3R 절반, 5일선<50일선 정리, R 단계 손절 올림).
TREND_UP_R = 2.0       # 손절 폭의 2배(+2R)까지 올라야 '추세가 생겼다'고 봐요(본절 손절로 올리는 자리)
TREND_DROP = 20.0      # 고점(종가) 대비 이만큼 빠지면 '추세가 꺾였다'
LOOK = 120             # 신호 뒤 결과를 보는 최대 거래일
IA_RULE = {"vol": 1.5, "chg": 3.0, "min_n": 2, "near": 5.0, "pot": 10.0, "dcr": 60.0, "rs": 70.0, "ext": 20.0}   # data.IA_DEFAULTS와 같은 숫자


def trade_at(a, f: dict, x: int, e: float, day: int, j0: int, intraday: bool = False, rule: dict = RULE) -> dict | None:
    """원하는 때·값에 샀다고 치고 trade()와 똑같이 관리해요.
    x = 손절 폭(ATR)을 잰 날 · e = 산 값 · day = 산 날 · j0 = 관리 시작일(종가에 샀으면 다음 날) · intraday = 장중에 걸려 산 날(그날 고가는 안 씀)."""
    d, o, h, l, c, v = a
    n = len(c)
    if j0 >= n or not (e > 0):
        return None
    atr = f["atr"][x]
    s = min(max(rule["stop"], float(atr) if atr == atr else 0.0), 25.0)
    stop, tgt, peak, half, out, fills = e * (1 - s / 100), e * (1 + 3 * s / 100), e, False, None, []
    for j in range(j0, n):
        if not (v[j] > 0) or not (o[j] > 0):
            continue
        left = 0.5 if half else 1.0
        if out == "ma":
            fills.append((j, left, float(o[j])))
            break
        if j > day and o[j] <= stop:
            fills.append((j, left, float(o[j])))
            out = "stop"
            break
        if l[j] <= stop:
            fills.append((j, left, float(stop)))
            out = "stop"
            break
        if not (intraday and j == day):
            if not half and h[j] >= tgt:
                fills.append((j, 0.5, float(max(tgt, o[j]))))
                half = True
            peak = max(peak, float(h[j]))
        r = (peak / e - 1) * 100 / s
        if r >= 4:
            stop = max(stop, e * (1 + (np.floor(r) - 3) * s / 100))
        elif r >= 2:
            stop = max(stop, e)
        if half and f["ma5"][j] < f["ma50"][j]:
            out = "ma"
    done = abs(sum(q for _, q, _ in fills) - 1) < 1e-9
    if not done:
        fills.append((n - 1, 1 - sum(q for _, q, _ in fills), float(c[-1])))
    ret = sum(q * (p / e - 1) for _, q, p in fills) * 100 - COST
    return {"i": x, "k": day, "x": fills[-1][0], "e": e, "s": s, "ret": ret, "R": ret / s, "half": half, "open": not done}


def _locked(a, j: int) -> bool:
    """종일 상한가로 잠겨(고가=저가, 상승) 살 수 없던 날."""
    h, l, c = a[2], a[3], a[4]
    return bool(h[j] == l[j] and j > 0 and c[j] > c[j - 1])


def entries(sigs: list, arrs: dict, F: dict, pb_name: str, pb_days: int, pb_level, rule: dict = RULE) -> list[dict]:
    """같은 신호(code, i)를 여덟 가지 방식으로 사 봐요. 못 산 신호(눌림이 안 옴 등)는 '산 비율'에서 빠져요."""
    plan = [("c0", "신호 당일 종가"), ("o1", "다음 날 시가"), ("c1", "다음 날 종가"), ("c3", "3거래일 뒤 종가"), ("c5", "5거래일 뒤 종가"),
            ("c10", "10거래일 뒤 종가"), ("pb", pb_name), ("up", "신호 날 고가를 넘을 때(5일 안)")]
    got = {k: [] for k, _ in plan}
    for c, i in sigs:
        a, f = arrs[c], F[c]
        d, o, h, l, cl, v = a
        n = len(cl)

        def add(key, t):
            if t is not None:
                t.update(code=c, d0=d[t["k"]], d1=d[t["x"]])
                got[key].append(t)
        for key, w in (("c0", 0), ("c1", 1), ("c3", 3), ("c5", 5), ("c10", 10)):
            x = i + w
            if x < n - 1 and v[x] > 0 and not _locked(a, x):
                add(key, trade_at(a, f, x, float(cl[x]), x, x + 1, rule=rule))
        k = i + 1
        if k < n and o[k] > 0 and v[k] > 0 and not _locked(a, k):
            add("o1", trade_at(a, f, i, float(o[k]), k, k, rule=rule))
        lv = pb_level(a, f, i)
        for j in range(i + 1, min(n, i + 1 + pb_days)):
            if v[j] > 0 and lv == lv and l[j] <= lv:
                add("pb", trade_at(a, f, j - 1, float(min(o[j], lv)), j, j, intraday=True, rule=rule))
                break
        for j in range(i + 1, min(n, i + 6)):
            if v[j] > 0 and h[j] > h[i] and not _locked(a, j):
                add("up", trade_at(a, f, j - 1, float(max(o[j], h[i])), j, j, intraday=True, rule=rule))
                break
    out = []
    for key, name in plan:
        s = stat(got[key], 300)
        fill = len(got[key]) / len(sigs) * 100 if sigs else 0.0
        out.append({"k": key, "name": name, "sig": len(sigs), "fill": round(fill, 1),
                    "ev": None if not s.get("n") else round(s["R"] * fill / 100, 3), **_slim(s)})
    return out


def _slim(s: dict) -> dict:
    return {k: s.get(k) for k in ("n", "win", "R", "lo", "hi", "ret", "pf", "hold", "even")} if s.get("n") else {"n": 0}


def _cut(x: float, edges: list, labels: list):
    if x is None or x != x:
        return None
    for e, lab in zip(edges, labels):
        if x < e:
            return lab
    return labels[-1]


# 조건 이름 · 칸 (값 → 칸 이름). 칸은 화면에 나오는 순서 그대로.
BUCKETS = {
    "mkt": ("지수 60일선", ["코스피·코스닥 둘 다 위", "하나라도 아래"]),
    "k20": ("코스피 20일선(시장 유닛)", ["위", "아래"]),
    "d20": ("20일선 아래 종목 비율(20 DOWN)", ["30% 미만(뜨거움)", "30~50%", "50~70%", "70~90%", "90%↑(과매도)"]),
    "fresh": ("신선도: 직전 52주 신고가가 언제였나", ["1~5일 전(연속 신고가)", "6~20일 전", "21~60일 전", "61일↑ 전이거나 처음"]),
    "depth": ("돌파 전 60일 동안 고가에서 가장 깊이 빠진 폭", ["15% 안", "15~25%", "25~40%", "40%↑"]),
    "vx": ("그날 거래량(직전 20일 평균의 몇 배)", ["1.5배 미만", "1.5~2배", "2~3배", "3~5배", "5배↑"]),
    "chg": ("그날 등락률", ["3% 미만", "3~6%", "6~10%", "10~20%", "20%↑"]),
    "dcr": ("종가 강도(그날 고저 범위 안 종가 위치)", ["60% 미만", "60~80%", "80%↑"]),
    "ext": ("20일선과 떨어진 거리", ["5% 안", "5~10%", "10~20%", "20%↑"]),
    "rs": ("RS(전 종목 중 순위)", ["70 미만", "70~85", "85~95", "95↑"]),
    "sec": ("같은 업종 최근 5일 신고가 종목 수", ["0~1개(혼자)", "2개", "3~4개", "5개↑"]),
    "liq": ("20일 평균 거래대금(종목 크기)", ["30~100억", "100~300억", "300~1,000억", "1,000억↑"]),
    "atr": ("ATR(하루 평균 흔들림)", ["3% 미만", "3~5%", "5~8%", "8%↑"]),
    "ian": ("그날 같은 업종에서 액션 나온 종목 수", ["2개", "3개", "4~5개", "6개↑"]),
    "lvl": ("자리", ["52주 고가 종가 돌파", "저항 5% 안(돌파 전)", "저항까지 5% 넘음"]),
    "iaf": ("업종 액션 신선도", ["20거래일 만에 첫 액션", "최근 20거래일 안에 또 액션"]),
    "pot": ("주도섹터 가능성(업종에 52주 고가 10% 안 종목 2개↑)", ["맞음", "아님"]),
}
BRK_KEYS = ["mkt", "k20", "d20", "fresh", "depth", "vx", "chg", "dcr", "ext", "rs", "sec", "liq", "atr"]
IA_KEYS = ["mkt", "k20", "d20", "ian", "lvl", "iaf", "pot", "vx", "chg", "dcr", "ext", "rs", "liq"]


def _feat(a, f: dict, i: int, ctx: dict, c: str, extra: dict | None = None) -> dict:
    """신호가 뜬 날(i)의 상황을 칸 이름으로."""
    p = min(int(ctx["pos"][c][i]), len(ctx["cal"]) - 1)
    L = {k: v[1] for k, v in BUCKETS.items()}
    d, o, h, l, cl, v = a
    lo60 = np.nanmin(l[max(0, i - 60):i]) if i > 0 else np.nan
    ph = f["ph"][i]
    last = ctx["brkday"][c][:i]
    gap = i - int(np.flatnonzero(last)[-1]) if last[max(0, i - 250):].any() else 999
    rk = ctx["rank"][p, ctx["col"][c]]
    g = ctx["group"].get(c) or ""
    nh = int(ctx["nh"][p, ctx["gs"][g]]) if g in ctx["gs"] else 0
    out = {
        "mkt": L["mkt"][0] if ctx["ok_idx"][p] else L["mkt"][1],
        "k20": L["k20"][0] if ctx["k20"][p] else L["k20"][1],
        "d20": _cut(ctx["down20"][p], [30, 50, 70, 90], L["d20"]),
        "fresh": _cut(gap, [6, 21, 61], L["fresh"]),
        "depth": _cut((1 - lo60 / ph) * 100 if ph == ph and ph > 0 else np.nan, [15, 25, 40], L["depth"]),
        "vx": _cut(f["vx"][i], [1.5, 2, 3, 5], L["vx"]),
        "chg": _cut(f["chg"][i], [3, 6, 10, 20], L["chg"]),
        "dcr": _cut(f["dcr"][i], [60, 80], L["dcr"]),
        "ext": _cut(f["ext"][i], [5, 10, 20], L["ext"]),
        "rs": _cut(rk, [70, 85, 95], L["rs"]),
        "sec": _cut(nh, [2, 3, 5], L["sec"]),
        "liq": _cut(f["tv20"][i] / 1e8, [100, 300, 1000], L["liq"]),
        "atr": _cut(f["atr"][i], [3, 5, 8], L["atr"]),
    }
    return {**out, **(extra or {})}


def buckets(rows: list, keys: list, me_rows: list | None = None) -> list[dict]:
    """조건마다 칸별 성적. rows = [(거래, 상황)] · me_rows = 내 원칙을 통과한 것만(같은 칸으로)."""
    out = []
    for key in keys:
        name, labels = BUCKETS[key]
        cells = []
        for lab in labels:
            a = [t for t, ft in rows if ft.get(key) == lab]
            m = [t for t, ft in (me_rows or []) if ft.get(key) == lab]
            cells.append({"b": lab, "a": _slim(stat(a, 200)), "e": _slim(stat(m, 200)) if me_rows is not None else None})
        out.append({"k": key, "name": name, "rows": cells})
    return out


# 추세 꺾임 신호(그날 종가까지 아는 것만). 상태형 신호는 '처음 바뀐 날'만 세요.
SIGNALS = [("ma5", "5일선 아래로 마감"), ("ma20", "20일선 아래로 마감"), ("ma50", "50일선 아래로 마감"),
           ("x550", "5일선이 50일선 아래로(내 청산 규칙)"), ("v20", "거래량 실린 20일선 이탈(1.5배↑)"),
           ("big", "대량 음봉(-5%↓ · 거래량 2배↑)"), ("crash", "장대음봉 -10%↓(거래량 1.5배↑)"),
           ("climax", "클라이맥스(1년 최대 거래량 + 윗꼬리, 고가 근처)"), ("rev", "신고가 찍고 밀린 음봉(종가 강도 25%↓)"),
           ("gap", "갭하락 -3%↓"), ("dist", "20일 안 거래량 늘어난 하락일 4번↑"), ("off10", "고점(종가) 대비 -10%"),
           ("rs70", "RS 70 아래로"), ("mkt", "코스피·코스닥 60일선 이탈")]


def _signals(a, f: dict, ctx: dict, c: str) -> dict:
    d, o, h, l, cl, v = a
    T = len(ctx["cal"])
    p = np.minimum(ctx["pos"][c], T - 1)
    with np.errstate(all="ignore"):
        ma20 = _ma(cl, 20)
        pc = np.r_[np.nan, cl[:-1]]
        pv = np.r_[np.nan, v[:-1]]
        vmax = pd.Series(v).rolling(250, min_periods=120).max().shift(1).to_numpy()
        down = (f["chg"] <= -2) & (v > pv)
        raw = {
            "ma5": cl < f["ma5"], "ma20": cl < ma20, "ma50": cl < f["ma50"], "x550": f["ma5"] < f["ma50"],
            "v20": (cl < ma20) & (f["vx"] >= 1.5), "big": (f["chg"] <= -5) & (f["vx"] >= 2), "crash": (f["chg"] <= -10) & (f["vx"] >= 1.5),
            "climax": (v > vmax) & (f["dcr"] < 40) & (h >= f["ph"] * 0.97), "rev": (h > f["ph"]) & (cl < o) & (f["dcr"] <= 25),
            "gap": o <= pc * 0.97, "dist": pd.Series(down.astype(float)).rolling(20, min_periods=1).sum().to_numpy() >= 4,
            "rs70": ctx["rank"][p, ctx["col"][c]] < 70, "mkt": ~ctx["ok_idx"][p],
        }
    out = {}
    for k, x in raw.items():
        x = np.nan_to_num(np.asarray(x, dtype=float)) > 0
        out[k] = x & ~np.r_[False, x[:-1]]            # 처음 바뀐 날만
    return out


def _outcome(cl: np.ndarray, j: int, top: float) -> tuple[str, float, float]:
    """j일 뒤: 고점(top) 대비 -20%가 먼저(꺾임)인지, top 위 종가가 먼저(신고가 회복)인지 + 20·60거래일 뒤 수익률."""
    seg = cl[j + 1:j + 1 + LOOK]
    dn = np.flatnonzero(seg <= top * (1 - TREND_DROP / 100))
    up = np.flatnonzero(seg > top)
    a, b = (dn[0] if len(dn) else 10 ** 9), (up[0] if len(up) else 10 ** 9)
    res = "down" if a < b else ("up" if b < a else "none")
    r20 = (cl[j + 20] / cl[j] - 1) * 100 if j + 20 < len(cl) else np.nan
    r60 = (cl[j + 60] / cl[j] - 1) * 100 if j + 60 < len(cl) else np.nan
    return res, r20, r60


def trend_study(trades: list, arrs: dict, F: dict, ctx: dict, seed: int = 11) -> dict:
    """52주 신고가 돌파(다음 날 시가 매수) 뒤 250거래일을 따라가요.
    추세 = 종가 고점이 +2R 넘게 오른 것 · 꺾임 = 그 뒤 고점(종가) 대비 -20%."""
    rng = np.random.default_rng(seed)
    sig_keys = [k for k, _ in SIGNALS]
    fire = {k: [] for k in sig_keys}          # 고점 근처에서 처음 뜬 신호의 결과
    rec = {k: [] for k in sig_keys}           # 꺾인 추세에서 고점 뒤·꺾이기 전에 먼저 떴는지
    base, ladder = [], []
    n_all = n_trend = n_break = 0
    peak_days, peak_R, alive = [], [], 0
    sig_cache = {}
    for t in trades:
        c = t["code"]
        a, f = arrs[c], F[c]
        cl = np.asarray(a[4], dtype="float64")
        n = len(cl)
        k, e, s = t["k"], t["e"], t["s"]
        W = min(n - 1, k + 250)
        if W - k < 20:
            continue
        n_all += 1
        seg = cl[k:W + 1]
        rp = np.maximum.accumulate(seg)
        hit = np.flatnonzero(rp >= e * (1 + TREND_UP_R * s / 100))
        if not len(hit):
            continue
        ts = int(hit[0])
        if (seg[:ts] <= e * (1 - s / 100)).any():      # +2R 전에 손절가(종가)를 먼저 깼으면 추세로 안 쳐요(실제로는 이미 손절)
            continue
        n_trend += 1
        brk = np.flatnonzero((seg <= rp * (1 - TREND_DROP / 100)) & (np.arange(len(seg)) > ts))
        if c not in sig_cache:
            if len(sig_cache) > 400:
                sig_cache.clear()
            sig_cache[c] = _signals(a, f, ctx, c)
        S = sig_cache[c]
        # (1) 고점 근처에서 처음 뜬 신호 → 그 뒤
        newhigh = np.r_[False, seg[1:] > rp[:-1]]
        leg = np.cumsum(newhigh)
        near = np.r_[False, seg[:-1] >= rp[:-1] * 0.9]
        idx = np.arange(ts + 1, len(seg))
        for key in sig_keys:
            if key == "off10":
                fx = (seg <= rp * 0.9) & near
            else:
                fx = S[key][k:W + 1] & near
            fx = idx[fx[ts + 1:]]
            seen = set()
            for q in fx:
                if leg[q] in seen:
                    continue
                seen.add(leg[q])
                res, r20, r60 = _outcome(cl, k + q, float(rp[q]))
                fire[key].append((res, r20, r60, (seg[q] / rp[q] - 1) * 100))
        for q in idx[near[ts + 1:]]:
            if rng.random() < 0.1:
                base.append((*_outcome(cl, k + int(q), float(rp[q])), (seg[q] / rp[q] - 1) * 100))
        end = int(brk[0]) if len(brk) else len(seg)
        for q in range(ts + 1, end):                   # 고점에서 얼마나 빠졌을 때 꺾일 확률(꺾이기 전 날들)
            if rng.random() < 0.05:
                ladder.append((*_outcome(cl, k + q, float(rp[q])), (seg[q] / rp[q] - 1) * 100))
        # (2) 꺾인 추세: 고점 뒤 ~ -20% 날 사이에 먼저 떴나
        if len(brk):
            n_break += 1
            b = int(brk[0])
            P = int(np.argmax(seg[:b + 1]))
            peak_days.append(P)
            peak_R.append((seg[P] / e - 1) * 100 / s)
            trough = float(np.min(cl[k + b:min(n, k + b + 61)]))
            for key in sig_keys:
                if key == "off10":
                    fx = np.flatnonzero(seg[P + 1:b + 1] <= seg[P] * 0.9)
                else:
                    fx = np.flatnonzero(S[key][k + P + 1:k + b + 1])
                if len(fx):
                    q = P + 1 + int(fx[0])
                    rec[key].append((q - P, (seg[q] / seg[P] - 1) * 100, (trough / seg[q] - 1) * 100, b - q))
                else:
                    rec[key].append(None)
        else:
            alive += 1

    # 같은 자리 평소: 이미 고점에서 많이 빠진 뒤 뜨는 신호는 -20%까지 남은 거리가 짧아 '꺾임'이 저절로 많아 보여요
    # → 고점에서 비슷하게 빠져 있던 아무 날(평소)의 꺾임 비율과 견줘요.
    edges = [-15, -10, -6, -3]
    bdd = np.array([x[3] for x in base], dtype=float)
    bdn = np.array([x[0] == "down" for x in base])
    bb = np.digitize(bdd, edges)
    rate = {b: float(bdn[bb == b].mean()) for b in range(len(edges) + 1) if (bb == b).sum() >= 50}

    def exp_rate(dds):
        if not rate or not len(dds):
            return None
        ks = np.array(sorted(rate))
        got = [rate[int(ks[np.argmin(np.abs(ks - b))])] for b in np.digitize(np.asarray(dds, dtype=float), edges)]
        return round(float(np.mean(got)) * 100, 1)

    def summ(xs):
        if not xs:
            return {"n": 0}
        r = np.array([x[0] for x in xs])
        r20 = np.array([x[1] for x in xs], dtype=float)
        r60 = np.array([x[2] for x in xs], dtype=float)
        dd = np.array([x[3] for x in xs], dtype=float)
        f = lambda v: None if v != v else round(float(v), 2)  # noqa: E731
        return {"n": len(xs), "down": round(float((r == "down").mean() * 100), 1), "up": round(float((r == "up").mean() * 100), 1),
                "r20": f(np.nanmedian(r20)) if np.isfinite(r20).any() else None, "r20m": f(np.nanmean(r20)) if np.isfinite(r20).any() else None,
                "r60": f(np.nanmedian(r60)) if np.isfinite(r60).any() else None, "ddf": f(np.nanmedian(dd)), "exp": exp_rate(dd)}
    sig = []
    for key, name in SIGNALS:
        got = [x for x in rec[key] if x is not None]
        m = lambda i: round(float(np.median([x[i] for x in got])), 1) if got else None  # noqa: E731
        sig.append({"k": key, "name": name, **summ(fire[key]),
                    "recall": round(len(got) / len(rec[key]) * 100, 1) if rec[key] else None,
                    "lead": m(0), "dd": m(1), "more": m(2), "early": m(3)})
    lad = []
    if ladder:
        ld = np.array([x[3] for x in ladder], dtype=float)
        lr = np.array([x[0] for x in ladder])
        l20 = np.array([x[1] for x in ladder], dtype=float)
        for lo, hi, nm in ((-3, 0.01, "고점 0~3% 아래"), (-6, -3, "3~6% 아래"), (-10, -6, "6~10% 아래"), (-15, -10, "10~15% 아래"), (-20, -15, "15~20% 아래")):
            m = (ld > lo) & (ld <= hi)
            if m.sum() >= 30:
                lad.append({"b": nm, "n": int(m.sum()), "down": round(float((lr[m] == "down").mean() * 100), 1),
                            "up": round(float((lr[m] == "up").mean() * 100), 1),
                            "r20": round(float(np.nanmean(l20[m])), 2) if np.isfinite(l20[m]).any() else None})
    pdays = np.array(peak_days)
    pr = np.array(peak_R)
    dbins = [(1, 10), (11, 20), (21, 40), (41, 60), (61, 120), (121, 250)]
    rbins = [(2, 3), (3, 5), (5, 10), (10, 1e9)]
    return {"n": n_all, "trend": n_trend, "broke": n_break, "alive": alive, "up_r": TREND_UP_R, "drop": TREND_DROP, "look": LOOK,
            "base": summ(base), "sig": sig, "ladder": lad,
            "days": [{"b": f"{lo}~{hi}일", "n": int(((pdays >= lo) & (pdays <= hi)).sum())} for lo, hi in dbins] if len(pdays) else [],
            "peakR": [{"b": (f"{lo:.0f}~{hi:.0f}R" if hi < 1e8 else f"{lo:.0f}R↑"), "n": int(((pr >= lo) & (pr < hi)).sum())} for lo, hi in rbins] if len(pr) else [],
            "days_med": int(np.median(pdays)) if len(pdays) else None, "R_med": round(float(np.median(pr)), 1) if len(pr) else None}


def timing(res: dict, arrs: dict, group: dict, idx: dict, rule: dict = RULE) -> dict:
    """화면 '언제 사면 좋았나 · 언제 꺾였나'에 쓰는 숫자 묶음."""
    X = res["_ctx"]
    codes, F, pos, cal = X["codes"], X["F"], X["pos"], res["_cal"]
    T = len(cal)
    ctx = {**X, "cal": cal, "group": group, "col": {c: j for j, c in enumerate(codes)}}
    k = idx["코스피"]
    at = np.clip(np.searchsorted(k[0], cal), 0, len(k[0]) - 1)
    ctx["k20"] = np.where(k[0][at] == cal, (k[4] > _ma(k[4], 20))[at], False)
    up, cnt = np.zeros(T), np.zeros(T)
    ctx["brkday"] = {}
    G = X["gs"]
    act_n, near_n = np.zeros((T, len(G)), dtype="int16"), np.zeros((T, len(G)), dtype="int16")
    act = {}
    for c in codes:
        a, f = arrs[c], F[c]
        p = pos[c]
        ok = (p < T) & (cal[np.minimum(p, T - 1)] == a[0])
        m20 = _ma(a[4], 20)
        g = ok & np.isfinite(m20)
        up[p[g]] += a[4][g] > m20[g]
        cnt[p[g]] += 1
        ctx["brkday"][c] = np.nan_to_num(a[2] > f["ph"]).astype(bool)
        gname = group.get(c) or ""
        live = f["tv20"] >= rule["tv20"]
        with np.errstate(all="ignore"):
            ac = live & (f["vx"] >= IA_RULE["vol"]) & (a[4] > a[1]) & (f["chg"] >= IA_RULE["chg"])
            nr = live & ((f["ph"] / a[4] - 1) * 100 <= IA_RULE["pot"])
        act[c] = ac
        if gname and gname in G:
            act_n[p[ok & ac], G[gname]] += 1
            near_n[p[ok & nr], G[gname]] += 1
    ctx["down20"] = np.where(cnt >= 200, 100 - up / np.maximum(cnt, 1) * 100, np.nan)
    ia_day = act_n >= IA_RULE["min_n"]
    cs = np.cumsum(np.vstack([np.zeros((1, len(G)), dtype="int32"), ia_day.astype("int32")]), axis=0)
    prev20 = (cs[np.arange(T)] - cs[np.maximum(np.arange(T) - 20, 0)]) > 0     # 그 전 20거래일 안에 액션이 있었나
    # ── 52주 신고가 돌파: 모든 돌파(a) vs 내 원칙(e) ──
    A = [(t, _feat(arrs[t["code"]], F[t["code"]], t["i"], ctx, t["code"])) for t in res["a"]]
    E = [(t, _feat(arrs[t["code"]], F[t["code"]], t["i"], ctx, t["code"])) for t in res["e"]]
    brk = {"base": {"a": _slim(stat(res["a"], 300)), "e": _slim(stat(res["e"], 300))},
           "cond": buckets(A, BRK_KEYS, E),
           "entry": entries([(t["code"], t["i"]) for t in res["e"]], arrs, F, "돌파 가격까지 눌리면(10일 안)", 10, lambda a, f, i: f["ph"][i], rule),
           "entry_b": entries([(t["code"], t["i"]) for t in res["b"]], arrs, F, "돌파 가격까지 눌리면(10일 안)", 10, lambda a, f, i: f["ph"][i], rule)}
    # ── 인더스트리 액션: 액션 종목 전부 vs 내 원칙 통과 ──
    allr, mer, n_days = [], [], int(ia_day.sum())
    for j, c in enumerate(codes):
        gname = group.get(c) or ""
        if not gname or gname not in G:            # 업종을 모르는 종목은 섹터 액션을 셀 수 없어요
            continue
        a, f = arrs[c], F[c]
        p = np.minimum(pos[c], T - 1)
        gi = G[gname]
        n_act = act_n[p, gi]
        cand = act[c] & (n_act >= IA_RULE["min_n"])
        with np.errstate(all="ignore"):
            to_res = (f["ph"] / a[4] - 1) * 100
            lvl_ok = (a[4] > f["ph"]) | (to_res <= IA_RULE["near"])
            rk = X["rank"][p, j]
            me = (cand & (near_n[p, gi] >= 2) & lvl_ok & (f["dcr"] >= IA_RULE["dcr"]) & (rk >= IA_RULE["rs"])
                  & (f["raw"] > X["raw_idx"][p]) & (f["ext"] <= IA_RULE["ext"]))
        busy_a = busy_m = -1
        for i in np.flatnonzero(cand):
            if i <= busy_a and i <= busy_m:
                continue
            t = trade(a, f, int(i), rule)
            if t is None:
                continue
            t.update(code=c, d0=a[0][t["k"]], d1=a[0][t["x"]])
            L = BUCKETS
            lvl = L["lvl"][1][0] if a[4][i] > f["ph"][i] else (L["lvl"][1][1] if to_res[i] <= IA_RULE["near"] else L["lvl"][1][2])
            ex = {"ian": _cut(int(n_act[i]), [3, 4, 6], L["ian"][1]), "lvl": lvl,
                  "iaf": L["iaf"][1][1] if prev20[p[i], gi] else L["iaf"][1][0],
                  "pot": L["pot"][1][0] if near_n[p[i], gi] >= 2 else L["pot"][1][1]}
            ft = _feat(a, f, int(i), ctx, c, ex)
            if i > busy_a:
                allr.append((t, ft))
                busy_a = t["x"]
            if me[i] and i > busy_m:
                mer.append((t, ft))
                busy_m = t["x"]
    ia = {"days": n_days, "base": {"a": _slim(stat([t for t, _ in allr], 300)), "e": _slim(stat([t for t, _ in mer], 300))},
          "cond": buckets(allr, IA_KEYS, mer),
          "entry": entries([(t["code"], t["i"]) for t, _ in mer], arrs, F, "장대양봉 절반까지 눌리면(5일 안)", 5,
                           lambda a, f, i: (a[1][i] + a[4][i]) / 2, rule)}
    # ── 추세 꺾임 ──
    tr = trend_study(res["a"], arrs, F, ctx)
    return {"brk": brk, "ia": ia, "trend": tr, "rule_ia": IA_RULE}


# ─────────────────────────── 지금이 과거에 있던 상황인가 ───────────────────────────
SIT = [("chg", "하루 등락", "%"), ("r5", "5일 등락", "%"), ("r20", "20일 등락", "%"), ("r60", "60일 등락", "%"),
       ("d60", "60일선 거리", "%"), ("vol", "변동성(20일, 연 환산)", "%"), ("dd", "52주 고점 대비", "%")]


def sit_feats(c: np.ndarray) -> np.ndarray:
    """지수 종가 → 날마다 7가지 숫자 (T×7)."""
    c = np.asarray(c, dtype="float64")
    r = _ret(c, 1)
    vol = pd.Series(r).rolling(20, min_periods=20).std().to_numpy() * np.sqrt(250)
    hi = pd.Series(c).rolling(250, min_periods=60).max().to_numpy()
    return np.column_stack([r, _ret(c, 5), _ret(c, 20), _ret(c, 60), (c / _ma(c, 60) - 1) * 100, vol, (c / hi - 1) * 100])


def situation(now: np.ndarray, S: dict, k: int = 30, gap: int = 20) -> dict | None:
    """오늘 숫자(now, 7개)가 과거 분포의 어디쯤인지 + 가장 닮은 과거 k일의 그 뒤 20일."""
    X, fwd = np.asarray(S["x"], dtype="float64"), np.asarray([np.nan if v is None else v for v in S["f20"]], dtype="float64")
    now = np.asarray(now, dtype="float64")
    if not np.isfinite(now).all() or len(X) < 500:
        return None
    pct = [float((X[:, i] < now[i]).mean() * 100) for i in range(X.shape[1])]
    odd = [i for i, p in enumerate(pct) if p < 1 or p > 99]
    use = [1, 2, 3, 4, 5, 6]
    sd = X[:, use].std(0)
    ok = np.isfinite(fwd)
    D = np.sqrt((((X[:, use] - now[use]) / sd) ** 2).mean(1))
    pick = []
    for j in np.argsort(np.where(ok, D, np.inf)):
        if len(pick) >= k or not ok[j]:
            break
        if all(abs(j - q) >= gap for q in pick):          # 붙어 있는 날은 사실상 같은 날이라 하나만
            pick.append(int(j))
    y, ally = fwd[pick], fwd[ok]
    # 평소 두 날 사이 거리에 견줘 얼마나 닮았는지(하루마다 가장 가까운 '다른 때'까지의 거리)
    return {"pct": pct, "odd": odd, "near": [(S["d"][j], round(float(D[j]), 2), float(fwd[j])) for j in pick], "dist": float(np.mean(D[pick[:10]])),
            "far": float(np.mean(D[pick[:10]])) > float(S.get("near_p95") or 9), "up": int((y > 0).sum()), "n": len(pick),
            "lo": float(np.percentile(y, 10)), "mid": float(np.median(y)), "hi": float(np.percentile(y, 90)),
            "all_up": float((ally > 0).mean() * 100), "all_mid": float(np.median(ally)), "years": len(X) / 247}


def sit_table(a) -> dict:
    d, c = a[0], np.asarray(a[4], dtype="float64")
    X = sit_feats(c)
    f20 = np.full(len(c), np.nan)
    f20[:-20] = (c[20:] / c[:-20] - 1) * 100
    g = np.isfinite(X).all(1)
    X, f20, d = X[g], f20[g], d[g]
    use = [1, 2, 3, 4, 5, 6]
    Z = X[:, use] / X[:, use].std(0)
    near = []
    for j in range(300, len(Z), 23):                   # 과거 여러 날에서 '그때까지의 과거'와 얼마나 닮았는지 재 둬요
        D = np.sort(np.sqrt(((Z[:max(j - 60, 1)] - Z[j]) ** 2).mean(1)))[::20][:10]
        near.append(D.mean())
    return {"d": [str(x) for x in d], "x": np.round(X, 2).tolist(), "f20": [None if v != v else round(float(v), 2) for v in f20],
            "near_p95": round(float(np.percentile(near, 95)), 3) if near else None}


# ─────────────────────────── 결과 묶기 ───────────────────────────
def result(res: dict, arrs: dict, names: dict, group: dict, idx: dict) -> dict:
    E, cal = res["e"], res["_cal"]
    fz = np.datetime64(FREEZE)
    yr = lambda t: str(t["d0"])[:4]  # noqa: E731
    row = lambda t: {"code": t["code"], "name": names.get(t["code"], t["code"]), "group": group.get(t["code"]) or "", "d0": str(t["d0"]),  # noqa: E731
                     "d1": None if t["open"] else str(t["d1"]), "e": round(t["e"]), "s": round(t["s"], 1), "ret": round(t["ret"], 1), "R": round(t["R"], 2), "why": t["why"]}
    pf = portfolio(E, arrs, cal)
    k = idx["코스피"]
    if pf:
        at = np.searchsorted(k[0], pf["d"])
        ks = k[4][at] / k[4][at[0]]
        kdd = float((ks / np.maximum.accumulate(ks) - 1).min() * 100)
        ii = np.unique(np.r_[np.arange(0, len(pf["d"]), 5), len(pf["d"]) - 1])
        pf = {**{x: pf[x] for x in ("cagr", "mdd", "total", "took")}, "k_total": round(float(ks[-1] - 1) * 100, 1), "k_mdd": round(kdd, 1),
              "d": [str(x) for x in pf["d"][ii]], "eq": np.round(pf["eq"][ii], 4).tolist(), "ks": np.round(ks[ii], 4).tolist()}
    years = sorted({yr(t) for t in E + res["rand"]})
    return {"format": FORMAT, "built": time.time(), "built_kst": time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 9 * 3600)),
            "freeze": FREEZE, "cost": COST, "rule": RULE, "n_codes": res["_n"], "from": str(min(t["d0"] for t in res["rand"])) if res["rand"] else None, "to": str(cal[-1]),
            "steps": [{"k": key, "name": nm, **stat(res[key])} for key, nm in STEPS],
            "years": [{"y": y, "e": stat([t for t in E if yr(t) == y], 1), "r": stat([t for t in res["rand"] if yr(t) == y], 1)} for y in years],
            "pf": pf, "hist": np.histogram(np.clip([t["R"] for t in E], -2, 9.99), bins=np.arange(-2, 10.5, 0.5))[0].tolist() if E else [],
            "live": {"stat": stat([t for t in E if t["d0"] > fz]), "rows": [row(t) for t in sorted((t for t in E if t["d0"] > fz), key=lambda t: t["d0"], reverse=True)][:60]},
            "recent": [row(t) for t in sorted(E, key=lambda t: t["d0"], reverse=True)[:30]],
            "gap": {"n": len(E), "over": int(sum(t["ret"] < -(t["s"] + COST) - 1 for t in E)), "worst": round(min((t["ret"] for t in E), default=0), 1)},
            "sit": sit_table(k)}


def clean(df: pd.DataFrame, thru) -> tuple | None:
    """일봉 표 → 배열. 이상한 줄(0원·고가<저가)은 빼고, 하루 ±31%를 넘는 끊김(수정주가 오류)이 있으면 그 뒤부터만 써요."""
    if df is None or df.empty:
        return None
    d = pd.to_datetime(df["date"]).values.astype("datetime64[D]")
    o, h, l, c, v = (pd.to_numeric(df[k], errors="coerce").to_numpy(dtype="float64") for k in ("open", "high", "low", "close", "volume"))
    halt = (o <= 0) | (h <= 0) | (l <= 0)                                  # 거래정지일: 시·고·저가 0 → 종가로 채우고 거래량 0
    o, h, l, v = (np.where(halt, c, o), np.where(halt, c, h), np.where(halt, c, l), np.where(halt, 0.0, v))
    g = np.isfinite(c) & (c > 0) & (h >= l) & (d <= thru)
    d, o, h, l, c, v = (x[g] for x in (d, o, h, l, c, v))
    if len(c) < 2:
        return None
    lim = np.where(d[1:] < np.datetime64("2015-06-15"), 0.16, 0.31)
    cut = np.flatnonzero(np.abs(c[1:] / c[:-1] - 1) > lim)
    s = int(cut[-1]) + 1 if len(cut) else 0
    return tuple(x[s:] for x in (d, o, h, l, c, v))


def build(path: str):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from concurrent.futures import ThreadPoolExecutor
    import data
    t0 = time.time()
    uni = data.fetch_krx_universe()
    codes = sorted({u["code"] for u in uni})
    names, group = {u["code"]: u["name"] for u in uni}, {u["code"]: u.get("industry") or "" for u in uni}
    if sum(bool(v) for v in group.values()) < len(codes) * 0.6:
        ind = data.fetch_industry_map(codes)[0] or {}
        group = {c: group.get(c) or ind.get(c, "") for c in codes}
    now = data.now_kst()
    thru = np.datetime64(data.last_session_day(), "D")
    if now.weekday() < 5 and 9 <= now.hour < 16:                            # 장중이면 오늘 봉은 아직 완성 전
        thru = min(thru, np.datetime64(now.date()) - 1)

    def one(c, n=BARS):
        for k in range(3):
            h = data.fetch_history(c, n)[1]
            if h is not None and not h.empty:
                return c, h
            time.sleep(1.5 * (k + 1))
        return c, None

    def long_index(sym):
        """지수는 1990년대부터(외환위기·금융위기까지 비교하려고). 두 자료의 겹치는 날 종가가 다르면 안 써요."""
        base = clean(one(sym, 10000)[1], thru)
        try:
            r = data.session.get(data.SISEJSON_URL, timeout=40, params={"symbol": sym, "requestType": 1, "startTime": "19950101",
                                                                         "endTime": now.strftime("%Y%m%d"), "timeframe": "day"})
            r.raise_for_status()
            far = clean(data.parse_sisejson(data.decode(r.content)), thru)
            x, i, j = np.intersect1d(base[0], far[0], return_indices=True)
            if len(far[0]) > len(base[0]) and len(x) > 500 and np.nanmax(np.abs(far[4][j] / base[4][i] - 1)) < 0.002:
                return far
            print("지수 긴 자료 안 씀", sym, len(far[0]), len(x))
        except Exception as e:  # noqa: BLE001
            print("지수 긴 자료 실패", sym, type(e).__name__, e)
        return base
    idx, cut = {}, 0
    for nm, sym in data.MARKETS.items():
        a = long_index(sym)
        idx[nm] = a
    if any(a is None or len(a[0]) < 1000 for a in idx.values()):
        raise SystemExit("지수 일봉을 못 받아서 저장 안 해요")
    arrs = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for c, h in pool.map(one, codes):
            a = clean(h, thru)
            if a is not None:
                cut += len(h) - len(a[0]) > 5
                arrs[c] = a
    if len(arrs) < 0.9 * len(codes) or len(codes) < 1500:
        raise SystemExit(f"받은 게 너무 적어서 저장 안 해요: {len(arrs)}/{len(codes)}")
    t1 = time.time()
    first = min(a[0][0] for a in arrs.values())
    short = {k: tuple(x[a[0] >= first] for x in a) for k, a in idx.items()}
    res = run(arrs, group, names, short)
    out = result(res, arrs, names, group, short)
    t2 = time.time()
    try:                                                                    # 실패해도 원래 검증 결과는 저장해요
        out["timing"] = timing(res, arrs, group, short)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        out["timing_err"] = f"{type(e).__name__}: {e}"[:300]
    out["sit"] = sit_table(idx["코스피"])                                    # 닮은 과거는 지수 전체 기간으로
    out["diag"] = {"n_uni": len(codes), "n_arr": len(arrs), "n_group": len({g for g in group.values() if g}), "cut": int(cut),
                   "secs": [round(t1 - t0), round(t2 - t1), round(time.time() - t2)], "bars": int(np.median([len(a[0]) for a in arrs.values()]))}
    raw = gzip.compress(json.dumps(out, ensure_ascii=False).encode(), 9)
    with open(path, "wb") as f:
        f.write(raw)
    show = {k: v for k, v in out.items() if k not in ("sit", "recent", "timing")}
    if out.get("timing"):
        tm = out["timing"]
        show["timing"] = {"brk_entry": [(x["name"], x.get("n"), x.get("fill"), x.get("R"), x.get("ev")) for x in tm["brk"]["entry"]],
                          "ia_base": tm["ia"]["base"], "ia_days": tm["ia"]["days"],
                          "trend": {k: tm["trend"][k] for k in ("n", "trend", "broke", "alive", "days_med", "R_med", "base")},
                          "sig": [(x["name"], x.get("n"), x.get("down"), x.get("recall")) for x in tm["trend"]["sig"]]}
    if show.get("pf"):
        show["pf"] = {k: v for k, v in show["pf"].items() if k not in ("d", "eq", "ks")}
    print(json.dumps({**show, "bytes": len(raw), "sit_n": len(out["sit"]["d"]), "sit_from": out["sit"]["d"][0]}, ensure_ascii=False, indent=1))


def load(timeout: float = 15.0) -> dict:
    """결과 파일 받기. 못 받으면 {'error': 이유}."""
    try:
        import warm
        if URL.startswith("file://"):
            with open(URL[7:], "rb") as f:
                raw = f.read()
        else:
            raw = warm._download(URL, timeout)
        got = json.loads(gzip.decompress(raw))
        if got.get("format") != FORMAT:
            raise ValueError("검증 결과 형식이 달라요")
        s = got["sit"]
        s["x"] = np.asarray(s["x"], dtype="float32")
        return got
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{exc.__class__.__name__}: {exc}"[:200]}


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "build":
        build(sys.argv[2] if len(sys.argv) > 2 else "bt.json.gz")
    else:
        print(__doc__)
