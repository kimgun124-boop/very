"""🌊 SECTOR WAVE 처음 이력·검증 만들기(앱은 결과 파일만 읽어요 — 앱에서는 돌리지 않아요).

  python wave_check.py fetch 폴더    전 종목 약 9년 일봉 + 2026-09부터의 정규장 종가 받기(네이버·야후가 열리는 컴퓨터에서, 3~5분)
  python wave_check.py build 폴더    계산(2~3분) → wave_seed.json(산업별 마지막 상태) · wave_check.json(검증 결과)

정규장 종가: 2026-09-14부터 네이버 일봉 종가에는 시간외·넥장 마감가가 섞여 있어요. 일별 시세의 '전일 대비'는 정규장 종가 기준이라
  (그날 값 − 전일 대비 = 전날 정규장 종가)로 되찾고, 야후 일봉으로 다시 맞춰 봐요.
성과는 네 가지로 재요: 산 뒤 수익률 · 시장(전 종목 평균) 대비 · '평소' 대비(같은 산업을 아무 날 산 경우를 뺀 값) · 다음 날 시가에 산 경우.
  지금 잘나가는 종목으로 만든 분류라 아무 날 사도 시장을 이기게 나와요 → '평소' 대비가 단계가 정말 보탠 만큼이에요.
"""
from __future__ import annotations

import gzip
import json
import os
import sys
import time

import numpy as np

import sectorwave as sw

HOR = (5, 10, 20, 40, 60)
BARS = 2250
FROM = "2018-12-01"                              # 이날부터 성과를 재요(250일 고점이 처음으로 판정되는 때)
S0 = np.datetime64("2026-09-14")
# 가이드(SECTOR_WAVE_Guide.pdf · 개발 요청서)에 적힌 값: (산업, 날짜, 산업 평균, 상승, 표본, 당일 신고가, 10일 신고가)
GUIDE = [("증권", "2026-01-05", .86, 13, 21, 1, 1), ("증권", "2026-01-06", 4.0, 21, 21, 2, 2), ("증권", "2026-01-23", 6.8, 21, 21, 6, 6), ("증권", "2026-01-29", 8.8, 21, 21, 10, 10),
         ("증권", "2026-02-13", 10.94, 21, 21, 21, 21), ("증권", "2026-02-19", 16.87, 21, 21, 20, None), ("증권", "2026-02-23", -4.4, 2, 21, 4, None),
         ("보안", "2026-11-13", .5, 15, 28, 1, None), ("보안", "2026-11-25", 7.2, 25, 28, 3, 3), ("보안", "2026-11-26", -1.2, None, 28, None, None),
         ("보안", "2026-11-30", 9.0, 24, 28, 1, 3), ("보안", "2026-12-03", 9.6, 25, 28, 1, 4), ("보안", "2026-12-04", 5.2, 18, 28, 9, 9)]
# 과거 사례: (우리 산업, 가이드 이름, 시작일, 거래일 또는 끝 날짜, 가이드 수익률, 가이드 글). 글은 cases()가 같은 항목을 다시 세어 옆에 적어요
CASES = [("증권", "증권 2월", "2026-01-30", "2026-02-27", 36.0, "월간 평균"), ("증권", "증권 3월", "2026-02-27", "2026-03-31", -18.2, "월간 평균"),
         ("전력기기·전선", "전력기기", "2024-04-04", 20, 41.15, "9거래일 뒤 다시 21/21 상승"), ("로봇", "로봇", "2022-09-13", 20, -19.4, "5거래일 뒤 다시 21/21 상승했지만 실패"),
         ("의료기기·미용", "의료기기", "2023-06-20", 20, 36.94, "재급등 없이 상승"), ("방산", "방산", "2021-01-11", 10, 12.2, "10일 안 신고가 7/13"),
         ("MLCC·전자부품", "전자부품", "2025-09-09", 10, 15.0, "10일 안 신고가 11/20"), ("우주항공", "우주항공", "2025-12-18", "2026-01-20", 86.4, "12/12 상승"),
         ("우주항공", "우주항공", "2026-01-20", 10, 22.4, "10일 안 신고가 8/12"), ("통신장비·광통신", "통신장비", "2026-03-12", 10, 17.3, "10일 안 신고가 16/20")]


# ─────────────────────────── 받기 ───────────────────────────
def fetch(out: str):
    import datetime as dt
    from concurrent.futures import ThreadPoolExecutor

    import pandas as pd
    import requests

    import data
    os.makedirs(out, exist_ok=True)
    t0, uni = time.time(), data.fetch_krx_universe()
    mk = {u["code"]: u["market"] for u in uni}
    codes, kst = sorted(mk), dt.timezone(dt.timedelta(hours=9))
    num = lambda s: float(str(s).replace(",", ""))  # noqa: E731

    def bars(c):
        for k in range(3):
            h = data.fetch_history(c, BARS)[1]
            if h is not None and not h.empty:
                return c, h
            time.sleep(1.5 * (k + 1))
        return c, None

    def naver(c):
        rows = []
        for page in (1, 2):
            js = None
            for k in range(3):
                try:
                    r = data.session.get(f"https://m.stock.naver.com/api/stock/{c}/price", params={"pageSize": 60, "page": page}, timeout=10)
                    r.raise_for_status()
                    js = r.json()
                    break
                except (requests.RequestException, ValueError):
                    time.sleep(1 + k)
            rows += [(x["localTradedAt"][:10], num(x["closePrice"]), num(x["compareToPreviousClosePrice"])) for x in js or [] if x.get("closePrice")]
            if not js or len(js) < 60:
                break
        return c, {rows[i + 1][0]: rows[i][1] - rows[i][2] for i in range(len(rows) - 1)}

    def yahoo(c):
        for k in range(4):
            try:
                r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{c}.{'KS' if mk[c] == '코스피' else 'KQ'}", params={"range": "6mo", "interval": "1d"}, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
                if r.status_code == 404:
                    break
                if r.status_code == 200:
                    x = r.json()["chart"]["result"][0]
                    return c, {dt.datetime.fromtimestamp(t, kst).strftime("%Y-%m-%d"): v for t, v in zip(x["timestamp"], x["indicators"]["quote"][0]["close"]) if v}
            except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
                pass
            time.sleep(2 * (k + 1))
        return c, {}
    with ThreadPoolExecutor(6) as ex:
        A = {c: h for c, h in ex.map(bars, codes) if h is not None}
        nv, yh = dict(ex.map(naver, codes)), dict(ex.map(yahoo, codes))
    ks = sorted(A)
    cat = lambda k: np.concatenate([pd.to_numeric(A[c][k], errors="coerce").fillna(0).to_numpy() for c in ks])  # noqa: E731
    np.savez_compressed(f"{out}/px.npz", codes=np.array(ks), offs=np.cumsum([0] + [len(A[c]) for c in ks]), dates=np.concatenate([A[c]["date"].values.astype("datetime64[D]").astype("int32") for c in ks]),
                        **{k: cat(k).round().astype("int32") for k in ("open", "high", "close")})
    np.savez_compressed(f"{out}/vol.npz", volume=cat("volume").round().astype("int64"))
    with gzip.open(f"{out}/krx.json.gz", "wt") as f:
        json.dump({"naver": nv, "yahoo": yh}, f, separators=(",", ":"))
    print(f"{len(ks)}/{len(codes)}종목 · 정규장 종가 네이버 {sum(map(bool, nv.values()))} · 야후 {sum(map(bool, yh.values()))} · {time.time() - t0:.0f}초")


def load(src: str) -> dict:
    z, v = np.load(f"{src}/px.npz"), np.load(f"{src}/vol.npz")["volume"].astype("float32")
    o, cs, d = z["offs"], z["codes"].tolist(), z["dates"].astype("datetime64[D]")
    O, H, C = (z[k].astype("float32") for k in ("open", "high", "close"))
    O = np.where(O > 0, O, C)
    H = np.maximum(np.where(H > 0, H, C), C)
    return {c: tuple(x[o[i]:o[i + 1]] for x in (d, O, H, C, C, v)) for i, c in enumerate(cs)}


def official(A: dict, src: str) -> tuple[dict, dict]:
    """2026-09-14부터의 정규장 종가 {날짜: {코드: 값}}. 종목마다 섞이기 전(9/1~9/11) 일봉과 값이 똑같은 출처만 써요.
    권리락·분할이 낀 종목은 섞이기 전 종가에서 정규장 일별 등락을 이어 붙여요. 그래도 안 맞으면 쓰지 않아요."""
    with gzip.open(f"{src}/krx.json.gz", "rt") as f:
        J = json.load(f)
    out: dict = {}
    how = {"그대로": 0, "이어 붙임": 0, "못 씀": 0}
    near = lambda a, b: abs(a / b - 1) < 2e-4  # noqa: E731
    for c, a in A.items():
        n = J["naver"].get(c) or {}
        n = dict(n[0] if isinstance(n, list) else n)
        y = {d: float(v) for d, v in (J["yahoo"].get(c) or {}).items()}
        last = str(a[0][-1])
        if last in y:
            n.setdefault(last, y[last])                      # 마지막 날은 다음 날 값이 없어 야후로
        pre = {str(a[0][i]): float(a[4][i]) for i in range(len(a[0])) if np.datetime64("2026-09-01") <= a[0][i] < S0 and a[5][i] > 0}
        i0 = int(np.searchsorted(a[0], S0))
        agree = all(near(n[d], y[d]) for d in n if d in y and d >= str(S0))
        use = next((x for x in (n, y) if x and (all(near(x[d], pre[d]) for d in pre if d in x) and sum(d in x for d in pre) >= min(3, len(pre))) and (agree or x is y)), None)
        if use and all(abs(use[str(a[0][i])] / a[4][i] - 1) < .3 for i in range(i0, len(a[0])) if str(a[0][i]) in use and a[5][i] > 0):
            got, k = {d: v for d, v in use.items() if d >= str(S0)}, "그대로"
        else:
            s_, p, got, k = (y if len(y) > 20 else n), float(a[4][i0 - 1]) if 0 < i0 < len(a[0]) else 0.0, {}, "이어 붙임"
            for i in range(max(1, i0), len(a[0])) if p else ():
                d0, d1, r = str(a[0][i - 1]), str(a[0][i]), a[4][i] / a[4][i - 1] - 1
                if s_.get(d0) and s_.get(d1) and abs(s_[d1] / s_[d0] - 1 - r) < .15:
                    r = s_[d1] / s_[d0] - 1
                p *= 1 + r
                got[d1] = float(p)
            if not got or abs(p / a[4][-1] - 1) > .08:
                got, k = {}, "못 씀"
        how[k] += 1
        for d, v in got.items():
            out.setdefault(d, {})[c] = v
    return out, how


# ─────────────────────────── 재기 ───────────────────────────
def segments(rows):
    """[(지표, 단계, 표시, 경로)] → [(단계, 시작 순번, 길이, 경로)]"""
    out = []
    for i, r in enumerate(rows):
        if out and out[-1][0] == r[1]:
            out[-1][2] += 1
        else:
            out.append([r[1], i, 1, r[3]])
    return out


def excess(M, mp) -> tuple[dict, dict, dict]:
    """날마다 산업을 같은 비중으로 사서 n거래일 들고 있었을 때: {n: {산업: 수익률}}, {n: 시장}, {n: {산업: 평소 초과}}. n에 'o'가 붙으면 다음 날 시가."""
    F, O, tr, t0 = M["F"].astype("float64"), M["O"].astype("float64"), M["traded"], int(np.searchsorted(M["d"], np.datetime64(FROM)))
    ix = {i["name"]: [M["pos"][s[0]] for s in i["stocks"] if s[0] in M["pos"]] for i in mp["industries"]}
    ret, mkt, base = {}, {}, {}
    for n in HOR:
        for nxt in (False, True):
            k = f"{n}{'o' if nxt else ''}"
            b = O[1:len(F) - n + 1] if nxt else F[:-n]
            ok = tr[:-n] & np.isfinite(b) & (b > 0) & (tr[1:len(F) - n + 1] if nxt else True)
            with np.errstate(all="ignore"):
                r = np.where(ok, (F[n:] / np.where(b > 0, b, np.nan) - 1) * 100, np.nan)
                mkt[k] = np.nanmean(r, axis=1)
                ret[k] = {c: np.nanmean(r[:, x], axis=1) for c, x in ix.items()}
            base[k] = {c: float(np.nanmean((v - mkt[k])[t0:])) for c, v in ret[k].items()}
    return ret, mkt, base


def study(M, mp, log, E):
    """단계에 '처음 들어간 날'만 세요(같은 주기 안에서 다시 들어간 건 따로)."""
    ret, mkt, base = E
    ent, dur = [], {}
    for ind in mp["industries"]:
        k_, rows = ind["name"], log[ind["name"]]
        ix = [M["pos"][s[0]] for s in ind["stocks"] if s[0] in M["pos"]]
        seg, seen = segments(rows), set()
        for i, (s, k, ln, via) in enumerate(seg):
            if s in (0, 1, "X", "S") or (s == 2 and (i == 0 or seg[i - 1][0] != 1)):
                seen = set()
            if i < len(seg) - 1:
                dur.setdefault(str(s), []).append(ln)
            first = s not in seen
            seen.add(s)
            m = rows[k][0]
            if i == 0 or s in (0, "X") or m["d"] < FROM:
                continue
            t = int(np.searchsorted(M["d"], np.datetime64(m["d"])))
            e = {"ind": k_, "s": str(s), "d": m["d"], "first": first, "via": via, "vr": m["VR20"]}
            for n in ret:
                if t < len(mkt[n]) and np.isfinite(ret[n][k_][t]):
                    e["r" + n] = float(ret[n][k_][t])
                    e["x" + n] = e["r" + n] - float(mkt[n][t])
                    e["z" + n] = e["x" + n] - base[n][k_]
            if t + 20 < len(M["d"]):
                p = np.nanmean(M["F"][t + 1:t + 21, ix] / M["F"][t, ix], axis=1)
                e["mae"], e["mfe"] = float((p.min() - 1) * 100), float((p.max() - 1) * 100)
            rest = []                                        # 이 주기 안에서 그 뒤에 지난 단계들
            for q in seg[i + 1:]:
                if q[0] == 2:
                    break
                rest.append(q[0])
                if q[0] in (0, 1, "X", "S"):
                    break
            e["open"], e["to"] = not (rest and rest[-1] in (0, 1, "X", "S")), [str(x) for x in rest]
            ent.append(e)
    return ent, dur


def tval(xs) -> float | None:
    """같은 달에 몰린 신호를 한 번으로 묶어 잰 t값(2를 넘어야 우연이 아니라고 볼 만해요)."""
    g: dict = {}
    for d, v in xs:
        g.setdefault(d[:7], []).append(v)
    a = np.array([np.mean(v) for v in g.values()])
    return round(float(a.mean() / (a.std(ddof=1) / len(a) ** .5)), 2) if len(a) > 5 else None


def agg(xs) -> dict:
    r = {"n": len(xs)}
    for n in [f"{h}{o}" for h in HOR for o in ("", "o")]:
        f = [e for e in xs if "r" + n in e]
        if f:
            g = lambda k: float(np.mean([e[k + n] for e in f]))  # noqa: E731,B023
            r[n] = {"n": len(f), "avg": round(g("r"), 2), "med": round(float(np.median([e["r" + n] for e in f])), 2), "ex": round(g("x"), 2), "win": round(float(np.mean([e["x" + n] > 0 for e in f]) * 100), 1),
                    "up": round(float(np.mean([e["r" + n] > 0 for e in f]) * 100), 1), "z": round(g("z"), 2), "t": tval([(e["d"], e["z" + n]) for e in f])}
    for k in ("mae", "mfe"):
        v = [e[k] for e in xs if k in e]
        if v:
            r[k] = round(float(np.mean(v)), 2)
    return r


def table(ent) -> dict:
    f = [e for e in ent if e["first"]]
    out = {s: agg([e for e in f if e["s"] == s]) for s in ("1", "2", "3", "4", "5", "6", "S")}
    four, two = [e for e in f if e["s"] == "4"], [e for e in f if e["s"] in ("2", "4") and e.get("vr")]
    for k, v in (("4:가격", "가격 강세 확산형"), ("4:신고가", "신고가 확산형"), ("4:동반", "동반 확산형")):
        out[k] = agg([e for e in four if e["via"] == v])
    out["거래대금 증가"], out["거래대금 감소"] = agg([e for e in two if e["vr"] >= 1]), agg([e for e in two if e["vr"] < 1])
    return out


def rates(ent) -> dict:
    """전환 비율(결과가 나온 것만)."""
    def r(s, hit):
        xs = [e for e in ent if e["s"] == s and e["first"] and (not e["open"] or hit(e["to"]))]
        return [sum(hit(e["to"]) for e in xs), len(xs)]
    one = [e for e in ent if e["s"] == "1"]
    two = [e["to"][0] for e in ent if e["s"] == "2" and e["first"] and e["to"]]
    up = r("4", lambda t: "5" in t)
    return {"1→2": [sum(not e["to"] and not e["last"] for e in one), sum(not e["last"] for e in one)], "2→3(바로)": [two.count("3"), len(two)], "2→4(바로)": [two.count("4"), len(two)], "3→4": r("3", lambda t: "4" in t),
            "4→5": up, "4 실패": [up[1] - up[0], up[1]], "5→6": r("5", lambda t: "6" in t), "6→4(재확산)": r("6", lambda t: "4" in t)}


def cases(M, mp, log, R) -> list:
    out, D = [], M["d"]
    for k, gname, a, b, g, txt in CASES:
        ind = next(i for i in mp["industries"] if i["name"] == k)
        ix = [M["pos"][s[0]] for s in ind["stocks"] if s[0] in M["pos"]]
        t = int(np.searchsorted(D, np.datetime64(a), side="right")) - 1
        u = t + b if isinstance(b, int) else int(np.searchsorted(D, np.datetime64(b), side="right")) - 1
        r = np.where(M["traded"][t, ix], (M["F"][u, ix].astype(float) / M["F"][t, ix] - 1) * 100, np.nan)
        rows = {x[0]["d"]: x for x in log[k]}
        x = rows[str(D[t])]
        win = [rows[str(D[j])][1] for j in range(t, u + 1)]
        path = [s for i, s in enumerate(win) if i == 0 or s != win[i - 1]]
        ms = [rows[str(D[j])][0] for j in range(t, u + 1)]
        ev = {j: m["U1"] for j, m in enumerate(ms) if j and sw.event(m, R)}          # 첫날 뒤에 다시 나온 집단 강세
        if "거래일 뒤" in txt:
            j = int(txt.split("거래일")[0])
            mine = f"{j}거래일 뒤 다시 {ev[j][0]}/{ev[j][1]} 상승" if j in ev else "그날 집단 강세 없음"
        elif "재급등 없이" in txt:
            mine = "집단 강세가 다시 있었음" if ev else "재급등 없음"
        elif "신고가" in txt:
            mine = f"10일 안 신고가 {ms[10]['H10']}/{ms[10]['nh']}"
        else:
            mine = f"{int(np.nansum(r > 0))}/{int(np.isfinite(r).sum())} 상승" if "상승" in txt else ""
        out.append({"mine": mine, "k": k, "g": gname, "d": str(D[t]), "to": str(D[u]), "gv": g, "txt": txt, "v": round(float(np.nanmean(r)), 1), "med": round(float(np.nanmedian(r)), 1), "up": [int(np.nansum(r > 0)), int(np.isfinite(r).sum())],
                    "stage": x[1], "day": [round(x[0]["R1"], 1), *x[0]["U1"]], "path": path})
    return out


def blow_stat(mp, log, E, D) -> dict:
    """시세 분출 배지가 처음 켜진 날 뒤 20거래일."""
    ret, mkt, base = E
    v = []
    for ind in mp["industries"]:
        last = -99
        for i, r in enumerate(log[ind["name"]]):
            if r[2].get("blow"):
                t = int(np.searchsorted(D, np.datetime64(r[0]["d"])))
                if i - last > 20 and t < len(mkt["20"]) and r[0]["d"] >= FROM:
                    x = float(ret["20"][ind["name"]][t])
                    v.append((x, x - float(mkt["20"][t]) - base["20"][ind["name"]]))
                last = i
    return {"n": len(v), "avg": round(float(np.mean([x[0] for x in v])), 2), "up": round(float(np.mean([x[0] > 0 for x in v]) * 100), 1), "z": round(float(np.mean([x[1] for x in v])), 2)} if v else {"n": 0}


def build(src: str, here: str = sw.DIR):
    A = load(src)
    K, how = official(A, src)
    R, mp = sw.load_rules(), sw.load_map()
    M = sw.matrix(A, K, opens=True)
    st, log = sw.run(M, mp, R, keep=True)
    E = excess(M, mp)
    ent, dur = study(M, mp, log, E)
    ends = {i["name"]: log[i["name"]][-1][0]["d"] for i in mp["industries"]}
    nxt = {}                                                 # ① 다음이 무엇이었는지(① → ②는 새 구간이라 to가 비어 있어요)
    for i in mp["industries"]:
        sg = segments(log[i["name"]])
        for j, x in enumerate(sg):
            nxt[(i["name"], log[i["name"]][x[1]][0]["d"])] = j == len(sg) - 1
    for e in ent:
        e["last"] = nxt[(e["ind"], e["d"])]
    by = {i["name"]: {r[0]["d"]: r for r in log[i["name"]]} for i in mp["industries"]}
    gd = []
    for k, d, av, up, n, h1, h10 in GUIDE:
        m, s, fl, _ = by[k][d]
        gd.append({"ind": k, "d": d, "g": [av, up, n, h1, h10], "v": [round(m["R1"], 2), m["U1"][0], m["U1"][1], m["H1"], m["H10"]], "ev": sw.event(m, R), "stage": s, "blow": bool(fl.get("blow"))})
    t0, mk = int(np.searchsorted(M["d"], np.datetime64(FROM))), E[1]
    any_ = {n: {"ex": round(float(np.mean(list(E[2][n].values()))), 2), "win": round(float(np.nanmean(np.array([(v - mk[n])[t0:] > 0 for v in E[0][n].values()])) * 100), 1),
                "avg": round(float(np.nanmean(np.array([v[t0:] for v in E[0][n].values()]))), 2)} for n in E[0]}
    f = [e for e in ent if e["first"] and "z20" in e]
    yr = {y: {s: [round(float(np.mean(v)), 1), len(v)] for s in "23456" if (v := [e["z20"] for e in f if e["s"] == s and e["d"][:4] == y])} for y in sorted({e["d"][:4] for e in f})}
    th, last = str(M["d"][-1]), {i["name"]: next((r[0] for r in reversed(log[i["name"]]) if r[0].get("ok")), None) for i in mp["industries"]}
    chk = {"v": sw.WAVE_VERSION, "rules": R["v"], "map": mp["v"], "from": FROM, "to": th, "n_ind": len(mp["industries"]), "n_stock": len(A), "krx": how, "guide": gd, "cases": cases(M, mp, log, R), "any": any_,
           "stage": table(ent), "year": yr, "rate": rates(ent), "dur": {k: [round(float(np.mean(v)), 1), len(v)] for k, v in dur.items()}, "blow": blow_stat(mp, log, E, M["d"])}
    led = sw.pack_krx({d: K[d] for d in sorted(K)[-25:]})
    seed = {"format": sw.FORMAT, "v": sw.WAVE_VERSION, "seed": f"{sw.WAVE_VERSION}|{R['v']}|{mp['v']}|{th}", "rules": R["v"], "map": mp["v"], "thru": th, "states": st, "m": last, "krx": led, "edit": {}}
    for n, x in (("wave_seed.json", seed), ("wave_check.json", chk)):
        with open(os.path.join(here, n), "w", encoding="utf-8") as fh:
            json.dump(x, fh, ensure_ascii=False, separators=(",", ":"))
    return chk, st, log, M, ent, ends


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "fetch":
        fetch(sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == "build":
        c = build(sys.argv[2])[0]
        print(json.dumps({k: c[k] for k in ("from", "to", "krx", "any", "rate", "dur", "year", "blow")}, ensure_ascii=False))
    else:
        print(__doc__)
