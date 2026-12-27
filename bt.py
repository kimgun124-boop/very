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
    out = result(run(arrs, group, names, short), arrs, names, group, short)
    out["sit"] = sit_table(idx["코스피"])                                    # 닮은 과거는 지수 전체 기간으로
    out["diag"] = {"n_uni": len(codes), "n_arr": len(arrs), "n_group": len({g for g in group.values() if g}), "cut": int(cut),
                   "secs": [round(t1 - t0), round(time.time() - t1)], "bars": int(np.median([len(a[0]) for a in arrs.values()]))}
    raw = gzip.compress(json.dumps(out, ensure_ascii=False).encode(), 9)
    with open(path, "wb") as f:
        f.write(raw)
    show = {k: v for k, v in out.items() if k not in ("sit", "recent")}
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
