"""🗺️ 테마 지도 계산: 네이버 테마 구성 종목 × 전 종목 일봉 + 실시간 시세 → 테마별 등락·돈·신고가·원칙 판정.

- 등락 = 테마 종목 같은 비중 평균(거래정지 제외) · 돈 = 최근 5거래일(어제까지) 하루 평균 거래대금
- 👑 주도 = 보드의 주도섹터 규칙(data.leading_report)을 테마에 그대로 적용해 전부 통과한 테마만
"""
from __future__ import annotations

import html
import math

import numpy as np
import pandas as pd

import data

THEME_VERSION = "2026-12-23-t2"
PERIODS = [("오늘", "chg"), ("5일", "r5"), ("20일", "r20"), ("60일", "r60"), ("120일", "r120"), ("1년", "r250")]
_K = {"r5": 5, "r20": 20, "r60": 60, "r120": 120, "r250": 250}
MARKET_IDX = ("005930", "000660")     # 삼성전자·SK하이닉스는 시장 자체라 테마의 돈(크기·비중)에서 빼요(등락 평균에는 넣어요)
HOT_DIST = 20.0         # 테마 중앙값이 20일선에서 이만큼 떨어지면 '과열'(추격 금지)


def stock_stats(arrs: dict, quotes: dict, codes, today=None) -> pd.DataFrame:
    """종목별 기간 수익률·거래대금·20일선 거리(오늘 봉은 실시간 시세)."""
    today = today or data.now_kst().date()
    td = np.datetime64(today, "D")
    rows = []
    for c in codes:
        a = arrs.get(c)
        if a is None or len(a[0]) < 25:
            continue
        q = quotes.get(c) or {}
        try:
            d, _o, _h, _l, cl, v = data._session_arrays(*a, q, today)
        except Exception:  # noqa: BLE001
            continue
        cl, v = np.asarray(cl, float), np.asarray(v, float)
        n, p = len(cl), float(cl[-1])
        if not p > 0:
            continue
        r = {"code": c, "n_bar": n}
        for k, m in _K.items():
            r[k] = (p / cl[-1 - m] - 1) * 100 if n > m and cl[-1 - m] > 0 else np.nan
        done = slice(None, -1) if d[-1] == td else slice(None)          # 완성된 봉만(오늘 장중 거래대금은 빼요)
        tv = (cl * v)[done]
        r["tv5"], r["tv5p"] = float(np.nanmean(tv[-5:])), float(np.nanmean(tv[-10:-5])) if len(tv) >= 10 else np.nan
        ma = float(np.nanmean(cl[-20:]))
        r["d20"] = (p / ma - 1) * 100 if ma > 0 else np.nan
        rows.append(r)
    return pd.DataFrame(rows)


def judge(t: dict, idx20: float | None) -> tuple[str, str]:
    """테마 → (판정, 이유). 원칙 규칙만 씀."""
    if t["lead"]:
        why = f"살아 있는 신고가 {t['lead_n']}개 · 대장 {t['leader']}"
        return "주도", why + (f" · 20일선 +{t['d20']:.0f}% 과열, 추격 금지" if t["hot"] else "")
    if t["hot"]:
        return "과열", f"20일선에서 +{t['d20']:.0f}% — 추격하지 않기"
    strong = (t["rs"] or 0) >= 60 and (idx20 is None or (t["r20"] or -999) > idx20)
    if strong and t["nh"] >= 1:
        return "후보", f"RS {t['rs']:.0f} · 5일 안 신고가 {t['nh']}개 — 주도 조건까지: {t['miss'] or '확인 중'}"
    if strong:
        return "관심", f"RS {t['rs']:.0f}로 시장보다 강하지만 신고가 종목이 아직 없음"
    if t["rs"] is None:
        return "제외", "RS 계산 불가"
    if t["rs"] < 60:
        return "제외", f"RS {math.floor(t['rs'])} — 기준 60에 못 미침"
    return "제외", f"RS {math.floor(t['rs'])}이지만 20일 수익률이 코스피보다 낮음"


def build(themes: dict, sf: pd.DataFrame, arrs: dict, quotes: dict, caps: dict, idx20: float | None,
          recent_days: int = 5, min_count: int = 2, min_n: int = 5) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(테마 표, 종목 표). sf = data.scan_frame 결과(전 종목 RS·52주 고가·등락)."""
    if sf is None or sf.empty or not themes:
        return pd.DataFrame(), pd.DataFrame()
    codes = {c for cs in themes.values() for c in cs}
    s = sf[[c in codes for c in sf["code"]]].drop_duplicates("code").copy()
    st_ = stock_stats(arrs, quotes, s["code"])
    if st_.empty:
        return pd.DataFrame(), pd.DataFrame()
    s = s.merge(st_, on="code", how="inner")
    s["chg"] = pd.to_numeric(s["change"], errors="coerce")
    s["to_high"] = (pd.to_numeric(s["high52"], errors="coerce") / s["price"] - 1).clip(lower=0) * 100
    own = pd.to_numeric(s["cap_krw"], errors="coerce") if "cap_krw" in s else np.nan
    s["cap_krw"] = s["code"].map(caps).astype(float).fillna(own)
    s = s.set_index("code", drop=False)
    pos, num = {c: i for i, c in enumerate(s.index)}, lambda k: pd.to_numeric(s[k], errors="coerce").to_numpy(float).copy()
    A = {k: num(k) for k in ("chg", "r5", "r20", "r60", "r120", "r250", "tv5", "tv5p", "d20", "rs", "days_since_high", "to_high")}

    A["tv5"][s.index.isin(MARKET_IDX)] = A["tv5p"][s.index.isin(MARKET_IDX)] = 0.0

    def mean(x):
        x = x[np.isfinite(x)]
        return float(x.mean()) if len(x) else None

    def med(x):
        x = x[np.isfinite(x)]
        return float(np.median(x)) if len(x) else None
    gname = lambda name: "T" + name.replace("기타", "").replace("리포트", "")  # noqa: E731
    # 신고가가 하나라도 있는 테마만 모아 주도섹터 규칙을 한 번에 판정(테마마다 따로 부르면 느려요)
    fresh_all = (A["days_since_high"] <= recent_days) & (A["to_high"] <= data.LEAD_RULES["hold_pct"])
    gi, gn = [], []
    for name, cs in themes.items():
        ix = sorted({pos[c] for c in cs if c in pos})
        if ix and fresh_all[ix].any():
            gi += ix
            gn += [gname(name)] * len(ix)
    reps = {}
    if gi:
        need = [c for c in ("code", "name", "halted", "cap_krw", "tv20", "tv_live", "rs", "to_high", "days_since_high") if c in s]
        reps = data.leading_report(s[need].iloc[gi].reset_index(drop=True).assign(group=gn), recent_days, min_count, dedup=False)
    rows = []
    for name, cs in themes.items():
        if "밸류업" in name:                 # 산업이 아니라 공시·지수 명단(90종목 안팎)이라 테마 흐름이 아니에요
            continue
        ix = np.array(sorted({pos[c] for c in cs if c in pos}), int)
        ch = A["chg"][ix] if len(ix) else np.array([])
        if np.isfinite(ch).sum() < min_n:
            continue
        t = {"theme": name, "n": len(ix), "up": int((ch > 0).sum()), "dn": int((ch < 0).sum())}
        for k in ("chg", "r5", "r20", "r60", "r120", "r250"):
            t[k] = mean(A[k][ix])
        t["tv5"], t["tv5p"] = float(np.nansum(A["tv5"][ix])), float(np.nansum(A["tv5p"][ix]))
        t["rs"], t["d20"] = med(A["rs"][ix]), med(A["d20"][ix])
        fresh = (A["days_since_high"][ix] <= recent_days) & (A["to_high"][ix] <= data.LEAD_RULES["hold_pct"])
        t["nh"] = int(fresh.sum())
        t["hot"] = bool(t["d20"] is not None and t["d20"] >= HOT_DIST)
        t.update(lead=False, lead_n=0, leader=None, miss="")
        if t["nh"]:
            rep = reps.get(gname(name))
            if rep:
                t.update(lead=bool(rep["ok"]), lead_n=rep["n"], leader=rep["leader"], miss=(rep["why"][0].split(" · ")[0] if rep["why"] else ""))
        t["state"], t["why"] = judge(t, idx20)
        rows.append(t)
    T = pd.DataFrame(rows)
    if len(T):
        tot, totp = T["tv5"].sum(), T["tv5p"].sum()
        T["share"] = T["tv5"] / tot * 100 if tot else np.nan
        T["dshare"] = T["share"] - (T["tv5p"] / totp * 100 if totp else np.nan)
        T["tvx"] = T["tv5"] / T["tv5p"].where(T["tv5p"] > 0)
        T = T.sort_values("tv5", ascending=False).reset_index(drop=True)
    return T, s.reset_index(drop=True)


# ─────────────── 그림(HTML) ───────────────
def squarify(vals: list[float], x: float, y: float, w: float, h: float) -> list[tuple]:
    """값(큰 순) → 정사각형에 가까운 칸들 [(x, y, w, h)]."""
    vals = [max(float(v), 1e-9) for v in vals]
    k = w * h / sum(vals) if vals else 0
    a, out = [v * k for v in vals], []

    def worst(row, side):
        t = sum(row)
        return max(max(side * side * r / (t * t), t * t / (side * side * r)) for r in row)
    i = 0
    while i < len(a):
        side = min(w, h)
        row = [a[i]]
        j = i + 1
        while j < len(a) and worst(row + [a[j]], side) <= worst(row, side):
            row.append(a[j])
            j += 1
        th = sum(row) / side
        off = 0.0
        for r in row:
            ln = r / th
            out.append((x + off, y, ln, th) if w < h else (x, y + off, th, ln))
            off += ln
        if w < h:
            y, h = y + th, h - th
        else:
            x, w = x + th, w - th
        i = j
    return out


def color(v: float | None, full: float) -> tuple[str, str]:
    """등락 → (바탕색, 글자색). 한국식 빨강=상승·파랑=하락, full%에서 가장 진함."""
    if v is None or v != v:
        return "#E9ECF2", "#4B5563"
    t = min(1.0, abs(v) / full) ** 0.75
    base, lo = ((214, 51, 59), (252, 236, 237)) if v > 0 else ((31, 102, 201), (233, 241, 252))
    if abs(v) < 0.005:
        return "#E9ECF2", "#374151"
    c = tuple(round(lo[i] + (base[i] - lo[i]) * t) for i in range(3))
    return "#%02X%02X%02X" % c, ("#FFFFFF" if t > 0.62 else ("#8F1D24" if v > 0 else "#17468C"))


FULL = {"chg": 4, "r5": 10, "r20": 20, "r60": 35, "r120": 50, "r250": 80}


def map_html(T: pd.DataFrame, key: str, link, n: int = 50, find: str = "", hits: set | None = None) -> str:
    """테마 지도: 크기 = 5일 평균 거래대금(제곱근으로 완만하게), 색 = 고른 기간 등락. PC·휴대폰 배치를 따로 만들어요."""
    out = []
    for cls, k, W, H in (("pc", n, 100.0, 38.0), ("mo", min(n, 28), 100.0, 128.0)):
        d = T.head(k)
        base = d["theme"].map(lambda t: t.split("(")[0].strip() or t)
        dup = set(base[base.duplicated(keep=False)])            # 괄호 앞 이름이 겹치면(2차전지 …) 괄호까지 보여줘요
        cells = []
        for (x, y, w, h), r in zip(squarify([math.sqrt(v) for v in d["tv5"]], 0, 0, W, H), d.to_dict("records")):
            v = r[key]
            bg, fg = color(v, FULL[key])
            on = bool(hits and r["theme"] in hits)
            nm = r["theme"].split("(")[0].strip() or r["theme"]
            nm = html.escape(r["theme"] if nm in dup else nm)
            tip = html.escape(f"{r['theme']} · 오른 종목 {r['up']}/{r['n']} · RS {r['rs'] or 0:.0f} · {r['state']}: {r['why']}")
            px = w * (12.0 if cls == "pc" else 3.6)         # 칸의 대략 가로 px → 글자 크기
            fs = max(9.5, min(15.5 if cls == "pc" else 13.5, px / max(3.2, len(nm) * .62)))
            cells.append(f'<a class="tm-c{" on" if on else ""}{" dim" if find and not on else ""}" href="{link(r["theme"])}" target="_self" title="{tip}" '
                         f'style="left:{x / W * 100:.3f}%;top:{y / H * 100:.3f}%;width:{w / W * 100:.3f}%;height:{h / H * 100:.3f}%;'
                         f'background:{bg};color:{fg};font-size:{fs:.1f}px">'
                         f'<b>{"👑 " if r["lead"] else ""}{nm}</b><span>{"-" if v is None or v != v else format(v, "+.2f" if key == "chg" else "+.1f") + "%"}</span></a>')
        out.append(f'<div class="tm {cls}">{"".join(cells)}</div>')
    return "".join(out)
