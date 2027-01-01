"""🌊 SECTOR WAVE 처음 이력·검증 만들기(앱은 결과 파일만 읽어요 — 앱에서는 돌리지 않아요).

  python wave_check.py scan.npz      전 종목 일봉 묶음(warm 브랜치 scan.npz)으로 지난 이력을 한 번에 계산해
    → wave_seed.json   산업별 마지막 상태(앱이 그다음 날부터 이어서 계산)
    → wave_check.json  가이드 수치 대조 · 단계별 전환 비율 · 이후 수익률
성과는 두 가지로 재요: 그날 종가에 산 셈(관찰) · 다음 날 시가에 산 셈(실행). 세금·수수료·미끄러짐은 빼지 않은 값이에요.
"""
from __future__ import annotations

import json
import sys

import numpy as np

import sectorwave as sw
import warm

HOR = (5, 10, 20, 40, 60)
# 가이드(SECTOR_WAVE_Guide.pdf · 개발 요청서)에 적힌 값: (산업, 날짜, 산업 평균, 상승, 표본, 당일 신고가, 10일 신고가)
GUIDE = [("증권", "2026-01-05", .86, 13, 21, 1, 1), ("증권", "2026-01-06", 4.0, 21, 21, 2, 2), ("증권", "2026-01-23", 6.8, 21, 21, 6, 6), ("증권", "2026-01-29", 8.8, 21, 21, 10, 10),
         ("증권", "2026-02-13", 10.94, 21, 21, 21, 21), ("증권", "2026-02-19", 16.87, 21, 21, 20, None), ("증권", "2026-02-23", -4.4, 2, 21, 4, None),
         ("보안", "2026-11-13", .5, 15, 28, 1, None), ("보안", "2026-11-25", 7.2, 25, 28, 3, 3), ("보안", "2026-11-26", -1.2, None, 28, None, None),
         ("보안", "2026-11-30", 9.0, 24, 28, 1, 3), ("보안", "2026-12-03", 9.6, 25, 28, 1, 4), ("보안", "2026-12-04", 5.2, 18, 28, 9, 9)]


def segments(rows):
    """[(지표, 단계, 표시, 경로)] → [(단계, 시작 순번, 길이, 경로)]"""
    out = []
    for i, r in enumerate(rows):
        if out and out[-1][0] == r[1]:
            out[-1][2] += 1
        else:
            out.append([r[1], i, 1, r[3]])
    return out


def fwd(M, t, ix, n, nxt):
    """t일에 산업 종목을 같은 비중으로 사서 n거래일 들고 있었을 때(%) — 산업 · 전 종목 평균."""
    if t + n >= len(M["d"]):
        return None
    base = M["O"][t + 1] if nxt else M["F"][t]
    ok = M["traded"][t] & np.isfinite(base) & (base > 0) & (M["traded"][t + 1] if nxt else True)
    with np.errstate(all="ignore"):
        r = np.where(ok, (M["F"][t + n] / base - 1) * 100, np.nan)
    a, b = r[ix], r
    return (float(np.nanmean(a)), float(np.nanmean(b))) if np.isfinite(a).any() else None


def swing(M, t, ix, n):
    """n거래일 동안 산업 묶음의 가장 불리·유리한 종가(%)."""
    k = min(n, len(M["d"]) - 1 - t)
    if k < n:
        return None
    p = np.nanmean(M["F"][t + 1:t + n + 1, ix] / M["F"][t, ix], axis=1)
    return float((p.min() - 1) * 100), float((p.max() - 1) * 100)


def study(M, mp, log):
    """단계에 '처음 들어간 날'만 세요(같은 주기 안에서 다시 들어간 건 따로)."""
    ent, trans, dur = [], {}, {}
    for ind in mp["industries"]:
        rows = log[ind["name"]]
        ix = np.array([M["pos"][s[0]] for s in ind["stocks"] if s[0] in M["pos"]], int)
        seg, seen = segments(rows), set()
        for i, (s, k, ln, via) in enumerate(seg):
            if s in (0, "X", "S") or (s == 1) or (s == 2 and (i == 0 or seg[i - 1][0] != 1)):
                seen = set()
            done = i < len(seg) - 1
            if done:
                dur.setdefault(str(s), []).append(ln)
                trans.setdefault(str(s), {}).setdefault(str(seg[i + 1][0]), 0)
                trans[str(s)][str(seg[i + 1][0])] += 1
            first = s not in seen
            seen.add(s)
            if i == 0 or s in (0, "X"):
                continue
            t = int(np.searchsorted(M["d"], np.datetime64(rows[k][0]["d"])))
            m = rows[k][0]
            e = {"ind": ind["name"], "s": str(s), "d": m["d"], "first": first, "via": via, "vr": m["VR20"]}
            for n in HOR:
                for nxt in (0, 1):
                    x = fwd(M, t, ix, n, nxt)
                    if x:
                        e[f"r{n}{'o' if nxt else ''}"], e[f"x{n}{'o' if nxt else ''}"] = x[0], x[0] - x[1]
            w = swing(M, t, ix, 20)
            if w:
                e["mae"], e["mfe"] = w
            # 이 주기 안에서 다음 단계까지 갔는지
            rest = []
            for q in seg[i + 1:]:
                if q[0] in (0, 1, "X", "S"):
                    rest.append(q[0])
                    break
                if q[0] == 2:
                    break
                rest.append(q[0])
            e["open"] = not (rest and rest[-1] in (0, 1, "X", "S"))
            e["to"] = [str(x) for x in rest]
            ent.append(e)
    return ent, trans, dur


def table(ent):
    def agg(xs):
        r = {"n": len(xs)}
        for n in HOR:
            for sfx in ("", "o"):
                v, x = ([e[f"{k}{n}{sfx}"] for e in xs if f"{k}{n}{sfx}" in e] for k in ("r", "x"))
                if v:
                    r[f"{n}{sfx}"] = {"n": len(v), "avg": round(float(np.mean(v)), 2), "med": round(float(np.median(v)), 2), "up": round(float(np.mean(np.array(v) > 0) * 100), 1),
                                      "ex": round(float(np.mean(x)), 2), "win": round(float(np.mean(np.array(x) > 0) * 100), 1)}
        for k in ("mae", "mfe"):
            v = [e[k] for e in xs if k in e]
            if v:
                r[k] = round(float(np.mean(v)), 2)
        return r
    f = [e for e in ent if e["first"]]
    out = {s: agg([e for e in f if e["s"] == s]) for s in ("1", "2", "3", "4", "5", "6", "S")}
    four = [e for e in f if e["s"] == "4"]
    out["4:가격"], out["4:신고가"] = agg([e for e in four if e["via"] == "가격 강세 확산형"]), agg([e for e in four if e["via"] != "가격 강세 확산형"])
    two = [e for e in f if e["s"] in ("2", "4") and e.get("vr")]
    out["거래대금 증가"], out["거래대금 감소"] = agg([e for e in two if e["vr"] >= 1]), agg([e for e in two if e["vr"] < 1])
    return out


def rates(ent):
    """전환 비율(끝난 주기만)."""
    def r(s, hit):
        xs = [e for e in ent if e["s"] == s and e["first"] and (not e["open"] or hit(e["to"]))]
        return [sum(hit(e["to"]) for e in xs), len(xs)]
    two = [e["to"][0] for e in ent if e["s"] == "2" and e["first"] and e["to"]]      # ② 바로 다음 단계
    up = r("4", lambda t: "5" in t)
    return {"2→3(바로)": [two.count("3"), len(two)], "2→4(바로)": [two.count("4"), len(two)], "3→4": r("3", lambda t: "4" in t),
            "4→5": up, "4 실패": [up[1] - up[0], up[1]], "5→6": r("5", lambda t: "6" in t), "6→4(재확산)": r("6", lambda t: "4" in t)}


def main(path):
    with open(path, "rb") as f:
        g = warm.unpack_scan(f.read())
    nm = {u["code"]: u["name"] for u in g["uni"]}
    M, R, mp = sw.matrix(g["arr"], opens=True), sw.load_rules(), sw.load_map()
    st, log = sw.run(M, mp, R, keep=True)
    by = {i["name"]: {r[0]["d"]: r for r in log[i["name"]]} for i in mp["industries"]}
    gd = []
    for k, d, av, up, n, h1, h10 in GUIDE:
        m, s, fl, _ = by[k][d]
        gd.append({"ind": k, "d": d, "g": [av, up, n, h1, h10], "v": [round(m["R1"], 2), m["U1"][0], m["U1"][1], m["H1"], m["H10"]], "ev": sw.event(m, R), "stage": s, "blow": bool(fl.get("blow"))})
    ent, trans, dur = study(M, mp, log)
    ones = [sg for i in mp["industries"] for sg in [segments(log[i["name"]])]]
    a = sum(1 for sg in ones for x, y in zip(sg, sg[1:]) if x[0] == 1 and y[0] == 2)
    b = sum(1 for sg in ones for x, y in zip(sg, sg[1:]) if x[0] == 1)
    rt = rates(ent)
    rt["1→2"] = [a, b]
    hd = [r[0]["d"] for r in log[mp["industries"][0]["name"]] if r[0]["nh"]]
    chk = {"v": sw.WAVE_VERSION, "rules": R["v"], "map": mp["v"], "from": by["증권"] and min(by["증권"]), "to": str(M["d"][-1]), "h_from": hd[0] if hd else None, "n_ind": len(mp["industries"]),
           "guide": gd, "stage": table(ent), "rate": rt, "dur": {k: [round(float(np.mean(v)), 1), len(v)] for k, v in dur.items()}, "trans": trans,
           "blow": blow_stat(M, mp, log)}
    last = {i["name"]: next((r[0] for r in reversed(log[i["name"]]) if r[0].get("ok")), None) for i in mp["industries"]}
    json.dump({"format": sw.FORMAT, "v": sw.WAVE_VERSION, "seed": f"{sw.WAVE_VERSION}|{R['v']}|{mp['v']}|{M['d'][-1]}", "rules": R["v"], "map": mp["v"], "thru": str(M["d"][-1]),
               "states": st, "m": last, "krx": {}, "edit": {}}, open("wave_seed.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    json.dump(chk, open("wave_check.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    return chk, st, log, M, nm, ent


def blow_stat(M, mp, log):
    """시세 분출 배지가 처음 켜진 날 뒤 20거래일."""
    v = []
    for ind in mp["industries"]:
        rows, ix, last = log[ind["name"]], np.array([M["pos"][s[0]] for s in ind["stocks"] if s[0] in M["pos"]], int), -99
        for i, r in enumerate(rows):
            if r[2].get("blow"):
                if i - last > 20:
                    x = fwd(M, int(np.searchsorted(M["d"], np.datetime64(r[0]["d"]))), ix, 20, 0)
                    if x:
                        v.append((x[0], x[0] - x[1]))
                last = i
    return {"n": len(v), "avg": round(float(np.mean([x[0] for x in v])), 2), "up": round(float(np.mean([x[0] > 0 for x in v]) * 100), 1), "ex": round(float(np.mean([x[1] for x in v])), 2)} if v else {"n": 0}


if __name__ == "__main__":
    c = main(sys.argv[1] if len(sys.argv) > 1 else "scan.npz")[0]
    print(json.dumps({k: c[k] for k in ("from", "to", "h_from", "rate", "dur", "blow")}, ensure_ascii=False))
