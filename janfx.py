"""📅 1월 효과: 1월에 가장 강했던 업종이 그해 상반기(2~6월)에도 강한지 지켜봐요.

근거(하나증권 리서치센터 투자전략, t.me/HANAStrategy):
  1) 2007~2026년 매년 1월 코스피 업종 수익률 최상위 2개는 2~6월에도 높은 수익률을 유지했어요.
  2) 2~3월엔 좀 쉬더라도 4~6월에 다시 좋은 흐름을 보이는 경우가 많았어요.
  3) 1월 수익률 최하위 2개 업종은 2~6월에도 절대·상대 수익률이 모두 낮았어요.

계산 방식(사실만 써요):
  - 기준가 = 직전 해 마지막 거래일 종가, 1월 수익률 = 1월 마지막 거래일 종가(1월 중이면 실시간 현재가) ÷ 기준가.
  - 2~6월 수익률 = 6월 마지막 거래일 종가(그 전이면 현재가) ÷ 1월 마지막 거래일 종가.
  - 업종 수익률 = 기준일 시가총액 가중 평균(현재 시총 × 기준가/현재가 → 기준일 시총). 업종지수 계산과 같은 방식이에요.
  - 종목 수가 MIN_N 미만이거나 기준일 종가가 없는 종목은 빼요.
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

SRC = "하나증권 리서치센터 투자전략(t.me/HANAStrategy)"
MIN_N = 5           # 업종(테마)에 종목이 이만큼은 있어야 순위에 넣어요
TOP = 2             # 하나증권 통계: 상위·하위 2개


def phase(today: date) -> dict:
    """지금 어느 구간인지. year = 지켜볼 1월이 속한 해."""
    m = today.month
    if m == 12:
        return {"key": "pre", "year": today.year, "label": f"{today.year + 1}년 1월 시작 전 — 지난 1월({today.year}년) 결과를 복습해요"}
    if m == 1:
        return {"key": "jan", "year": today.year, "label": f"{today.year}년 1월 진행 중 — 실시간 1월 수익률 순위"}
    if m <= 3:
        return {"key": "rest", "year": today.year, "label": f"2~3월: 1월 강세 업종이 쉬어 가기 쉬운 구간 — 무너지는지만 확인"}
    if m <= 6:
        return {"key": "run", "year": today.year, "label": f"4~6월: 1월 강세 업종이 다시 힘을 내는 경우가 많던 구간"}
    return {"key": "done", "year": today.year, "label": f"{today.year}년 상반기 결과(1월 순위 → 2~6월 성과)"}


def _last_close_on_or_before(d: np.ndarray, c: np.ndarray, day: np.datetime64):
    i = np.searchsorted(d, day, side="right") - 1
    if i < 0 or not (c[i] == c[i]) or c[i] <= 0:
        return None, None
    return float(c[i]), d[i]


def stock_returns(arrs: dict, quotes: dict, year: int, today: date) -> pd.DataFrame:
    """종목별 (기준가, 1월 말 종가, 6월 말 종가, 현재가, 1월·2~6월 수익률)."""
    base_day = np.datetime64(f"{year - 1}-12-31")
    jan_day = np.datetime64(f"{year}-01-31")
    jun_day = np.datetime64(f"{year}-06-30")
    t = np.datetime64(today)
    rows = []
    for code, a in arrs.items():
        if a is None:
            continue
        d, c = a[0], a[4]
        if not len(d) or d[0] > base_day:              # 기준일 이전 일봉이 없으면(신규상장 등) 비교 못 해요
            continue
        base, bd = _last_close_on_or_before(d, c, base_day)
        if base is None or (base_day - bd).astype(int) > 10:   # 기준일 근처에 거래가 없었으면(거래정지) 빼요
            continue
        q = quotes.get(code) or {}
        live = float(q["price"]) if q.get("price") else None
        last, _ = _last_close_on_or_before(d, c, t)
        now = live or last
        if not now:
            continue
        if t <= jan_day:
            jan_end, post_end = now, None
        else:
            jan_end, _ = _last_close_on_or_before(d, c, jan_day)
            if jan_end is None:
                continue
            post_end = now if t <= jun_day else _last_close_on_or_before(d, c, jun_day)[0]
        rows.append({"code": code, "base": base, "jan_end": jan_end, "post_end": post_end, "now": now,
                     "jan": (jan_end / base - 1) * 100,
                     "post": (post_end / jan_end - 1) * 100 if post_end else np.nan})
    return pd.DataFrame(rows)


def group_table(R: pd.DataFrame, groups: dict, caps: dict, min_n: int = MIN_N) -> pd.DataFrame:
    """{그룹: [코드]} → 그룹별 시총가중 1월·2~6월 수익률. 한 종목이 여러 테마에 들어가도 괜찮아요."""
    if R.empty:
        return pd.DataFrame()
    R = R.set_index("code")
    out = []
    for g, codes in groups.items():
        x = R.loc[R.index.intersection(list(codes))]
        if len(x) < min_n:
            continue
        cap_now = pd.Series({c: caps.get(c) for c in x.index}, dtype=float)
        w0 = cap_now * x["base"] / x["now"]                   # 기준일 시가총액
        if w0.notna().sum() < min_n:                          # 시총을 모르는 종목이 많으면 동일가중
            w0 = pd.Series(1.0, index=x.index)
        w0 = w0.fillna(w0.median())
        wj = w0 * x["jan_end"] / x["base"]                    # 1월 말 시가총액(2~6월 가중치)

        def wavg(v, w):
            ok = v.notna() & w.notna()
            return float((v[ok] * w[ok]).sum() / w[ok].sum()) if ok.any() and w[ok].sum() > 0 else np.nan
        lead = x.assign(w=wj).sort_values("w", ascending=False).index[:3].tolist()
        out.append({"group": g, "n": len(x), "jan": wavg(x["jan"], w0), "post": wavg(x["post"], wj),
                    "jan_up": float((x["jan"] > 0).mean() * 100), "leaders": lead})
    T = pd.DataFrame(out)
    if T.empty:
        return T
    T = T.sort_values("jan", ascending=False).reset_index(drop=True)
    T["rank"] = np.arange(1, len(T) + 1)
    return T


def market_return(R: pd.DataFrame, codes, caps: dict) -> dict:
    """비교 기준(코스피 전 종목 시총가중) 1월·2~6월 수익률."""
    T = group_table(R, {"시장": list(codes)}, caps, min_n=1)
    return T.iloc[0].to_dict() if len(T) else {"jan": np.nan, "post": np.nan}


def verdict(T: pd.DataFrame, mkt: dict, ph: dict) -> list[dict]:
    """상위·하위 2개 업종의 지금 상태를 사실로만 적어요."""
    if T.empty:
        return []
    out = []
    picks = [("상위", r) for r in T.head(TOP).to_dict("records")] + [("하위", r) for r in T.tail(TOP).iloc[::-1].to_dict("records")]
    for side, r in picks:
        if ph["key"] in ("pre", "jan"):
            note = "1월 진행 중" if ph["key"] == "jan" else ""
        else:
            p, m = r["post"], mkt.get("post")
            if p != p:
                note = "2~6월 자료 없음"
            elif m == m:
                note = f"2~6월 {p:+.1f}% · 시장 대비 {p - m:+.1f}%p"
            else:
                note = f"2~6월 {p:+.1f}%"
        out.append({**r, "side": side, "note": note})
    return out
