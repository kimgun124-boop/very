"""📅 매매 캘린더 · 복기 계산 (화면 없이 계산과 HTML 글만 만들어요. 불러오기·저장은 app.py가 해요).

- 장부(ports.py의 암호화 장부)에 적힌 매수·매도를 그대로 써요. 이름 같은 개인 정보는 코드에 없어요.
- walk(): 한 사람의 매매 → 매매마다 평단·손익, 종목별 '한 번 들어갔다 나온 묶음(trip)'.
- build_ctx(): 그 날짜의 종목·지수·시장 거래대금·외국인/기관 수급·환율·나스닥. 장부에 같이 저장해 두면
  (수급은 네이버가 최근 날짜만 줘요) 몇 달 뒤에도 그날의 수급을 비교할 수 있어요.
- review(): 한 건씩 '더 좋았을 자리'와 고칠 점. habits(): 기록이 쌓일수록 내 습관이 숫자로 나와요.
- 사후(hindsight) 계산이에요. 저점·고점을 맞히라는 뜻이 아니라, 같은 규칙으로 다음 감시주문을 어디에 걸지 고르는 용도예요.
"""
from __future__ import annotations

import calendar
import html
import math
from datetime import date, timedelta

import numpy as np
import pandas as pd

TRADECAL_VERSION = "2027-01-01-tc1"
BASE_STOP = 8.0                       # ports.BASE_STOP 과 같은 값(손절 기본 -8%)
WD = "월화수목금토일"
MIN_N = 3                             # 조건별 비교는 이 건수부터 말해요
GOAL_N = 30                           # '통계로 믿을 만한' 기록 수(안내용)


# ─────────────────────────── 표 다루기 ───────────────────────────
def prep(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """일봉·지수·수급 표의 날짜를 정리(시각 없는 날짜, 오래된 것부터). 비어 있으면 None."""
    if df is None or len(df) == 0 or "date" not in df:
        return None
    d = df.copy()
    d["date"] = pd.to_datetime(d["date"]).dt.normalize()
    return d.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)


def _pos(df: pd.DataFrame | None, d, slack: int = 6) -> int | None:
    """날짜 d 이하 마지막 줄의 순번. 표가 d보다 slack일 넘게 옛날에서 끝나면(못 받은 것) None."""
    if df is None or len(df) == 0:
        return None
    ts = pd.Timestamp(d).normalize()
    i = int(df["date"].searchsorted(ts, side="right")) - 1
    if i < 0 or (ts - df["date"].iloc[i]).days > slack:
        return None
    return i


def _row(df: pd.DataFrame | None, d) -> pd.Series | None:
    """날짜가 정확히 d인 줄(수급은 그날 줄만 써요)."""
    if df is None or len(df) == 0:
        return None
    ts = pd.Timestamp(d).normalize()
    i = int(df["date"].searchsorted(ts, side="left"))
    return df.iloc[i] if i < len(df) and df["date"].iloc[i] == ts else None


def _f(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _r(v, n: int = 2):
    x = _f(v)
    return None if x is None else round(x, n)


# ─────────────────────────── 매매 → 평단·손익·묶음 ───────────────────────────
def walk(trades: list[dict]) -> tuple[dict[str, dict], list[dict]]:
    """한 사람의 매매(적은 순서) → ({매매 id: 정보}, [trip]).
    정보: tag(첫 진입·불타기·물타기·추가·일부 매도·정리), avg(그 뒤 평단), pnl·ret(매도일 때 실현손익 원·%), trip.
    trip: 한 종목을 0주에서 사서 0주가 될 때까지(아직 들고 있으면 open)."""
    by: dict[str, list[dict]] = {}
    for t in trades:
        by.setdefault(t["code"], []).append(t)
    per: dict[str, dict] = {}
    trips: list[dict] = []
    for code, rows in by.items():
        rows = sorted(rows, key=lambda t: str(t["date"]))            # 같은 날은 적은 순서 그대로(ports.position과 같게)
        q, avg, trip = 0, 0.0, None
        for t in rows:
            px, n = float(t["price"]), int(t["qty"])
            if t["side"] == "buy":
                if q <= 0:
                    trip = {"code": code, "name": t["name"], "first": str(t["date"]), "last": None, "open": True, "buys": [], "sells": [],
                            "cost": 0.0, "sold_cost": 0.0, "realized": 0.0, "first_id": t["id"], "first_px": px, "qty": 0, "avg": 0.0}
                    trips.append(trip)
                    tag = "첫 진입"
                else:
                    tag = "불타기" if px > avg else "물타기" if px < avg else "추가"
                avg = (avg * q + px * n) / (q + n)
                q += n
                trip["buys"].append(t["id"])
                trip["cost"] += px * n
                per[t["id"]] = {"tag": tag, "avg": avg, "qty_after": q, "trip": trip}
            else:
                n = min(n, q)
                if n <= 0 or trip is None:
                    per[t["id"]] = {"tag": "기록 확인", "avg": avg, "qty_after": q, "trip": trip, "pnl": 0.0, "ret": None}
                    continue
                pnl = (px - avg) * n
                per[t["id"]] = {"tag": "일부 매도", "avg_before": avg, "pnl": pnl, "ret": (px / avg - 1) * 100, "trip": trip}
                q -= n
                trip["sells"].append(t["id"])
                trip["realized"] += pnl
                trip["sold_cost"] += avg * n
                per[t["id"]]["qty_after"] = q
                if q <= 0:
                    per[t["id"]]["tag"] = "정리"
                    trip.update(open=False, last=str(t["date"]))
                    avg = 0.0
        if trip is not None and trip["open"]:
            trip.update(qty=q, avg=avg)
    for tr in trips:
        tr["ret"] = (tr["realized"] / tr["sold_cost"] * 100) if (not tr["open"] and tr["sold_cost"] > 0) else None
    return per, trips


def by_day(trades: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for t in trades:
        out.setdefault(str(t["date"]), []).append(t)
    return out


def month_summary(trades: list[dict], per: dict[str, dict], y: int, m: int) -> dict:
    """그 달 숫자: 매수·매도 건수, 거래 종목, 실현손익(원·%), 이긴 매도 비율."""
    key = f"{y:04d}-{m:02d}"
    ms = [t for t in trades if str(t["date"]).startswith(key)]
    sells = [per[t["id"]] for t in ms if t["side"] == "sell" and t["id"] in per and per[t["id"]].get("ret") is not None]
    pnl = sum(x["pnl"] for x in sells)
    basis = sum(x["avg_before"] * t["qty"] for t, x in ((t, per[t["id"]]) for t in ms if t["side"] == "sell" and t["id"] in per and per[t["id"]].get("ret") is not None))
    buy_amt = sum(float(t["price"]) * int(t["qty"]) for t in ms if t["side"] == "buy")
    return {"buy": sum(1 for t in ms if t["side"] == "buy"), "sell": sum(1 for t in ms if t["side"] == "sell"),
            "codes": len({t["code"] for t in ms}), "pnl": pnl, "ret": (pnl / basis * 100) if basis > 0 else None,
            "win": (sum(1 for x in sells if x["ret"] > 0), len(sells)), "buy_amt": buy_amt}


# ─────────────────────────── 그날의 주변 상황(맥락) ───────────────────────────
def stock_feat(df: pd.DataFrame | None, d) -> dict:
    """종목: 20·60일선 이격(%), 직전 20일 고점 대비(%), 거래량(50일 평균 대비 배), 거래대금(억), 그날 등락, 5일 등락."""
    i = _pos(df, d)
    if i is None or i < 20:
        return {}
    c, h, v = (df[k].astype(float).values for k in ("close", "high", "volume"))
    out = {"bar": str(df["date"].iloc[i].date()), "chg": _r((c[i] / c[i - 1] - 1) * 100 if c[i - 1] else None, 1),
           "g20": _r((c[i] / c[i - 19:i + 1].mean() - 1) * 100, 1), "h20": _r((c[i] / h[i - 20:i].max() - 1) * 100, 1),
           "d5": _r((c[i] / c[i - 5] - 1) * 100, 1), "val": _r(c[i] * v[i] / 1e8, 1)}
    if i >= 59:
        out["g60"] = _r((c[i] / c[i - 59:i + 1].mean() - 1) * 100, 1)
    base = v[max(0, i - 50):i]
    if len(base) >= 20 and base.mean() > 0:
        out["volx"] = _r(v[i] / base.mean(), 2)
    return {k: x for k, x in out.items() if x is not None}


def index_feat(df: pd.DataFrame | None, d, slack: int = 6) -> dict:
    """지수·환율 같은 한 줄 시계열: 그날 등락, 5일 등락, 20·60일선 이격, 60일선 위 여부, 종가."""
    i = _pos(df, d, slack)
    if i is None or i < 5:
        return {}
    c = df["close"].astype(float).values
    out = {"c": _r(c[i], 2), "chg": _r((c[i] / c[i - 1] - 1) * 100, 2), "d5": _r((c[i] / c[i - 5] - 1) * 100, 2)}
    if i >= 19:
        out["g20"] = _r((c[i] / c[i - 19:i + 1].mean() - 1) * 100, 1)
    if i >= 59:
        g60 = (c[i] / c[i - 59:i + 1].mean() - 1) * 100
        out["g60"], out["up60"] = _r(g60, 1), bool(g60 >= 0)
    return {k: x for k, x in out.items() if x is not None}


def turn_feat(df: pd.DataFrame | None, d) -> dict:
    """시장 거래대금(조원)과 직전 20일 평균 대비 배수."""
    i = _pos(df, d, 4)
    if i is None or i < 10 or "val" not in df:
        return {}
    v = df["val"].astype(float).values
    base = v[max(0, i - 20):i]
    base = base[base > 0]
    if not len(base) or v[i] <= 0:
        return {}
    return {"jo": _r(v[i] / 1e12, 2), "r20": _r(v[i] / base.mean(), 2)}


def flow_feat(df: pd.DataFrame | None, d, cols: dict[str, str], five: bool = False) -> dict:
    """수급(억원). 그날 줄이 있어야 해요. five=True면 그날까지 5거래일 누적도(외5·기5)."""
    r = _row(df, d)
    if r is None:
        return {}
    out = {k: _r(r.get(c), 1) for k, c in cols.items()}
    if five:
        sub = df[df["date"] <= pd.Timestamp(d).normalize()].tail(5)
        if len(sub) >= 3:
            for k in ("외", "기"):
                if k in cols and cols[k] in sub:
                    out[k + "5"] = _r(pd.to_numeric(sub[cols[k]], errors="coerce").sum(), 1)
    return {k: x for k, x in out.items() if x is not None}


def build_ctx(d, stock=None, index=None, turn=None, mflow=None, sflow=None, macro: dict | None = None, partial: bool = False) -> dict:
    """그 날짜의 맥락 한 덩어리. 넣은 표에서 못 구한 칸은 빼요.
    s 종목 · ix 시장 지수 · mt 시장 거래대금 · mf 시장 수급(억) · sf 종목 수급(억) · ma 나스닥·환율."""
    ts = pd.Timestamp(d).normalize()
    macro = macro or {}
    ma = {}
    nq = index_feat(macro.get("nq"), ts - timedelta(days=1), 5)         # 한국 장이 끝난 뒤 열리는 미국장이라 전날까지
    if nq:
        ma["nq"], ma["nq5"] = nq.get("chg"), nq.get("d5")
    fx = index_feat(macro.get("fx"), ts, 5)
    if fx:
        ma["fx"], ma["fx5"] = fx.get("c"), fx.get("d5")
    out = {"s": stock_feat(stock, ts), "ix": index_feat(index, ts), "mt": turn_feat(turn, ts),
           "mf": flow_feat(mflow, ts, {"외": "외국인", "기": "기관", "개": "개인"}),
           "sf": flow_feat(sflow, ts, {"외": "외국인금액", "기": "기관금액", "개": "개인금액"}, five=True), "ma": ma}
    if partial:                       # 장이 끝나기 전의 오늘: 거래량·거래대금·수급·환율은 아직 '중간 값'이라 빼요(장부에 남으면 계속 틀려요)
        out["mt"], out["mf"], out["sf"], out["ma"] = {}, {}, {}, {}
        out["s"] = {k: v for k, v in out["s"].items() if k not in ("volx", "val")}
    return {k: v for k, v in out.items() if v}


PERSIST = ("mt", "mf", "sf", "ma")     # 장부에 저장할 것: 나중에 다시 못 받는 수급·그날 시장 거래대금(종목·지수 자체는 언제든 다시 계산돼요)


def pack_ctx(ctx: dict) -> dict:
    """장부에 같이 저장할 작은 덩어리(수십 글자)."""
    return {k: ctx[k] for k in PERSIST if ctx.get(k)}


def merge_ctx(live: dict, saved: dict | None) -> dict:
    """지금 다시 계산한 값 + 그때 저장해 둔 수급. 수급·시장 거래대금은 저장해 둔 값을 먼저 써요."""
    out = dict(live)
    for k in PERSIST:
        if (saved or {}).get(k):
            out[k] = saved[k]
    return out


# ─────────────────────────── 한 건씩 복기 ───────────────────────────
def _won(v: float) -> str:
    a = abs(v)
    s = f"{a / 1e8:,.1f}억" if a >= 1e8 else f"{a / 1e4:,.0f}만" if a >= 1e4 else f"{a:,.0f}"
    return ("-" if v < 0 else "") + s + "원"


def px_text(code: str, v: float) -> str:
    return f"{v:,.0f}원" if code.isdigit() else f"{v:,.2f}"


def _eok(v: float | None) -> str:
    if v is None:
        return "-"
    return f"{v:+,.0f}억"


def _flow_both(sf: dict) -> int:
    """외국인·기관이 같은 방향이면 +1(같이 삼) / -1(같이 팜) / 0(엇갈림·없음)."""
    a, b = sf.get("외"), sf.get("기")
    if a is None or b is None:
        return 0
    return 1 if a > 0 and b > 0 else -1 if a < 0 and b < 0 else 0


def _ma20(df: pd.DataFrame) -> pd.Series:
    return df["close"].astype(float).rolling(20).mean()


def _atr_at(df: pd.DataFrame | None, j: int | None) -> float | None:
    """j번째 봉까지의 ATR20(%) — 보드(holdings._atr_at)와 같은 식."""
    if df is None or j is None or j < 20:
        return None
    try:
        hi, lo, cl = (df[k].astype(float).values[j - 20:j + 1] for k in ("high", "low", "close"))
        tr = np.maximum(hi[1:], cl[:-1]) - np.minimum(lo[1:], cl[:-1])
        v = float(np.nanmean(tr) / cl[-1] * 100) if cl[-1] > 0 else None
        return v if v is not None and np.isfinite(v) else None
    except Exception:  # noqa: BLE001
        return None


def rule_exit(df: pd.DataFrame | None, first: str) -> tuple[str, float] | None:
    """내 원칙의 나머지 정리: 처음 산 날 이후, 일봉 5일선이 50일선에 닿은(위에서 내려와 같거나 아래가 된) 첫날 (날짜, 종가).
    (예전엔 '20일선 종가 이탈'로 복기해서 원칙과 다른 기준으로 '더 좋았을 때'를 말했어요.)"""
    if df is None or len(df) < 55:
        return None
    j = _pos(df, first)
    if j is None:
        return None
    c = df["close"].astype(float)
    m5, m50 = c.rolling(5).mean().values, c.rolling(50).mean().values
    cv = c.values
    for k in range(max(j + 1, 50), len(df)):
        if m5[k] <= m50[k] and m5[k - 1] > m50[k - 1]:
            return str(df["date"].iloc[k].date()), float(cv[k])
    return None


def review(t: dict, info: dict, df: pd.DataFrame | None, ctx: dict) -> dict:
    """한 건의 복기: chips(맥락 꼬리표) · facts(표로 볼 숫자) · tips(더 좋았을 방법) · grade/gain(아쉬움 정도, 클수록 아쉬움)."""
    side, code, px = t["side"], t["code"], float(t["price"])
    s, ix, sf, mf, mt = (ctx.get(k) or {} for k in ("s", "ix", "sf", "mf", "mt"))
    out = {"chips": [], "facts": [], "tips": [], "grade": None, "tone": "n", "gain": 0.0}
    chip = out["chips"].append
    tip = out["tips"].append

    if ix:
        chip((f"시장 60일선 {'위' if ix.get('up60') else '아래'} ({ix['g60']:+.1f}%)", "g" if ix.get("up60") else "w") if "g60" in ix else (f"시장 {ix['chg']:+.1f}%", "n"))
    if mt.get("r20") is not None:
        chip((f"시장 거래대금 평소의 {mt['r20']:.1f}배", "g" if mt["r20"] >= 1.1 else "w" if mt["r20"] <= 0.8 else "n"))
    if sf:
        k = _flow_both(sf)
        chip((f"외국인·기관 {'같이 순매수' if k > 0 else '같이 순매도' if k < 0 else '엇갈림'}", "g" if k > 0 else "w" if k < 0 else "n"))
    elif mf:
        chip((f"시장 외국인 {_eok(mf.get('외'))} · 기관 {_eok(mf.get('기'))}", "n"))
    if s.get("volx") is not None:
        chip((f"거래량 50일 평균의 {s['volx']:.1f}배", "g" if s["volx"] >= 1.5 else "w" if s["volx"] < 0.8 else "n"))

    f = out["facts"].append
    if s:
        if "g20" in s:
            f(("20일선 이격", f"{s['g20']:+.1f}%"))
        if "h20" in s:
            f(("직전 20일 고점 대비", f"{s['h20']:+.1f}%"))
        if "val" in s:
            f(("그날 거래대금", f"{s['val']:,.0f}억"))
    if ix.get("chg") is not None:
        f(("그날 지수", f"{ix['chg']:+.2f}%"))
    if sf:
        f(("종목 외국인·기관(억)", f"{_eok(sf.get('외'))} · {_eok(sf.get('기'))}"))
        if "외5" in sf and "기5" in sf:
            f(("5일 누적(억)", f"{_eok(sf['외5'])} · {_eok(sf['기5'])}"))
    ma = ctx.get("ma") or {}
    if ma.get("nq") is not None:
        f(("전날 나스닥", f"{ma['nq']:+.1f}%"))
    if ma.get("fx") is not None:
        f(("원/달러", f"{ma['fx']:,.0f}원" + (f" (5일 {ma['fx5']:+.1f}%)" if ma.get("fx5") is not None else "")))

    i = _pos(df, t["date"]) if df is not None else None
    trip = info.get("trip") or {}
    if side == "buy":
        _review_buy(t, info, trip, df, i, px, s, ix, sf, out, tip)
    else:
        _review_sell(t, info, trip, df, i, px, s, ix, sf, out, tip)
    return out


def _review_buy(t, info, trip, df, i, px, s, ix, sf, out, tip):
    code = t["code"]
    sp = max(BASE_STOP, float(t.get("atr") or 0))
    dip = up10 = c10 = None
    if df is not None and i is not None:
        fwd = df.iloc[i + 1:i + 11]
        if len(fwd) >= 3:
            lo = float(fwd["low"].astype(float).min())
            dip, up10 = (lo / px - 1) * 100, (float(fwd["high"].astype(float).max()) / px - 1) * 100
            c10 = (float(fwd["close"].astype(float).iloc[-1]) / px - 1) * 100
            out["facts"].append(("산 뒤 10거래일", f"최저 {dip:+.1f}% · 최고 {up10:+.1f}% · 마지막 {c10:+.1f}%"))
        end = df.index[df["date"] <= pd.Timestamp(trip["last"])].max() if trip.get("last") else len(df) - 1
        hold = df.iloc[i + 1:end + 1] if end is not None and end > i else None
        if hold is not None and len(hold) >= 1:
            mfe, mae = (float(hold["high"].astype(float).max()) / px - 1) * 100, (float(hold["low"].astype(float).min()) / px - 1) * 100
            out["facts"].append(("보유 중 최고·최저", f"{mfe:+.1f}% · {mae:+.1f}%"))
            out["mae"], out["mfe"] = mae, mfe
    out["dip"], out["fwd10"] = dip, c10
    # 등급(사후): 싸게 살 자리가 있었나
    if dip is None:
        out["grade"], out["tone"] = "지켜보는 중", "n"
    elif dip <= -6:
        out["grade"], out["tone"], out["gain"] = "더 눌린 뒤 사도 됐어요", "w", -dip
    elif c10 is not None and c10 < 0 and dip <= -3:
        out["grade"], out["tone"], out["gain"] = "추격 매수였을 수 있어요", "w", -dip
    elif dip >= -2.5 and (up10 or 0) >= 5:
        out["grade"], out["tone"] = "바로 오른 좋은 자리", "g"
    else:
        out["grade"], out["tone"] = "무난한 진입", "n"

    if dip is not None and dip <= -3:
        out["best"] = (px * (1 + dip / 100), f"눌림 {dip:+.1f}%")
    if dip is not None and dip <= -4:
        lo_px = px * (1 + dip / 100)
        tip(f"산 뒤 10거래일 안에 최저 {dip:+.1f}%({px_text(code, lo_px)})까지 내려왔어요. 그 근처(눌림 자리)에 감시주문을 걸었다면 평단이 약 {-dip:.1f}% 낮아졌어요. "
            "한 번에 다 사지 말고 절반은 눌림 가격에 걸어 두는 방법이 있어요.")
    if s.get("g20", 0) >= 10:
        tip(f"20일선보다 {s['g20']:.0f}% 위에서 샀어요. 이렇게 벌어진 자리는 쉬어 가기 쉬워서, 20일선 쪽으로 눌릴 때 들어가는 편이 손절폭을 줄여 줘요.")
    if s.get("h20", -99) >= -1 and s.get("volx") is not None and s["volx"] < 1.0:
        tip(f"고점 돌파 자리인데 거래량이 50일 평균의 {s['volx']:.1f}배로 약했어요. 돌파는 거래량이 1.5배 안팎으로 붙을 때만 믿고, 약하면 다음 날 확인 뒤에 사는 쪽이 안전했어요.")
    if ix.get("up60") is False:
        tip(f"지수가 60일선 아래({ix['g60']:+.1f}%)일 때 샀어요. 내 원칙상 이런 날은 본매매를 쉬고 정찰병 크기로만 사요.")
    if sf and _flow_both(sf) < 0:
        tip(f"그날 외국인({_eok(sf.get('외'))})·기관({_eok(sf.get('기'))})이 같이 팔고 있었어요. 두 수급이 같이 받쳐 줄 때 사면 실패가 덜했을 자리예요.")
    if out.get("mae") is not None and out["mae"] <= -sp:
        tip(f"보유하는 동안 최저 {out['mae']:+.1f}%까지 밀려 손절선(-{sp:.0f}%)에 닿았어요. 진입가를 낮추거나, 손절 감시주문을 같이 걸어 두세요.")
    if not out["tips"] and out["tone"] == "g":
        tip("진입 자리가 좋았어요. 같은 조건(지수 위치·거래량·수급)을 기록해 두고 다음에도 같은 자리에서만 감시주문을 걸어 보세요.")


def _review_sell(t, info, trip, df, i, px, s, ix, sf, out, tip):
    code = t["code"]
    ret = info.get("ret")
    up = dn = None
    if df is not None and i is not None:
        aft = df.iloc[i + 1:i + 21]
        if len(aft) >= 3:
            hi, lo = float(aft["high"].astype(float).max()), float(aft["low"].astype(float).min())
            up, dn = (hi / px - 1) * 100, (lo / px - 1) * 100
            out["facts"].append(("판 뒤 20거래일", f"최고 {up:+.1f}% · 최저 {dn:+.1f}%" + (f" (지금까지 {len(aft)}일)" if len(aft) < 20 else "")))
            out["hi_px"] = hi
            if up >= 5:
                out["best"] = (hi, f"이후 최고 {up:+.1f}%")
    out["up"] = up
    if ret is not None:
        out["facts"].insert(0, ("평단 대비", f"{ret:+.1f}%  ({_won(info.get('pnl', 0))})"))
    if up is None or ret is None:
        out["grade"], out["tone"] = "지켜보는 중", "n"
    elif ret >= 0 and up >= 10:
        out["grade"], out["tone"], out["gain"] = "더 들고 갈 수 있었어요", "w", up
    elif ret < 0 and up >= 8:
        out["grade"], out["tone"], out["gain"] = "손절 뒤 반등", "w", up
    elif dn <= -6 and ret >= 0:
        out["grade"], out["tone"] = "잘 판 매도", "g"
    elif dn <= -5 and ret < 0:
        out["grade"], out["tone"] = "손절이 맞았어요", "g"
    else:
        out["grade"], out["tone"] = "무난한 매도", "n"

    if out["tone"] == "w" and up is not None:
        if ret is not None and ret >= 0:
            tip(f"판 뒤 20거래일 안에 최고 {up:+.1f}%({px_text(code, out.get('hi_px', px))})까지 더 올랐어요. 원칙대로 3R에서 절반만 팔고 나머지는 '5일선이 50일선에 닿을 때' 정리하면 오르는 구간을 더 가져갈 수 있었어요.")
        else:
            tip(f"손절 뒤 20거래일 안에 {up:+.1f}%까지 반등했어요. 손절선은 유지하되, 같은 종목이 20일선을 되찾고 거래량이 붙으면 다시 진입하는 감시주문(재진입)을 같이 세워 두세요.")
    sp = max(BASE_STOP, _atr_at(df, _pos(df, trip["first"]) if (df is not None and trip.get("first")) else None) or 0)   # ATR이 8%보다 크면 손절폭도 ATR
    if ret is not None and ret < -sp:
        tip(f"평단 대비 {ret:+.1f}%에서 팔았어요. 손절 기준(-{sp:.0f}%, 산 날 ATR 반영)보다 깊어요. 손절 감시주문을 매수 직후 같이 걸어 두면 이 폭을 막을 수 있어요.")
    if info.get("tag") == "정리" and trip.get("first"):
        rx = rule_exit(df, trip["first"])
        if rx:
            rd, rp = rx
            better = (rp / px - 1) * 100                      # 규칙 가격이 실제 매도가보다 얼마나 높았나(+면 규칙이 나았어요)
            word = "먼저" if str(t["date"]) < rd else "늦게" if str(t["date"]) > rd else "같은 날"
            md = rd[5:].replace("-", "/")
            out["facts"].append(("5일선·50일선 규칙", f"{md} 5일선이 50일선에 닿음(종가 {px_text(code, rp)}) · 실제는 {word} 팔았고 규칙가 대비 {(px / rp - 1) * 100:+.1f}%"))
            if better >= 1 and out["tone"] != "g":
                if str(t["date"]) < rd:
                    tip(f"5일선이 50일선에 닿은 건 {md}(종가 {px_text(code, rp)})이에요. 원칙대로 그날까지 들고 갔다면 실제 매도가보다 {better:.1f}% 더 받았어요.")
                elif str(t["date"]) > rd:
                    tip(f"{md}에 5일선이 50일선에 닿았을 때 원칙대로 정리했다면 {better:.1f}% 더 지켰어요.")
        elif df is not None and i is not None and i > 20:
            out["facts"].append(("5일선·50일선 규칙", "판 뒤에도 5일선이 50일선 위예요" if i == len(df) - 1 or up is not None else "아직 닿지 않음"))
    if sf and _flow_both(sf) > 0 and ret is not None and ret >= 0:
        tip(f"외국인({_eok(sf.get('외'))})·기관({_eok(sf.get('기'))})이 같이 사던 날 팔았어요. 수급이 같이 들어오는 날은 한 템포 더 들고 가는 규칙도 볼 만해요.")
    if not out["tips"] and out["tone"] == "g":
        tip("좋은 매도였어요. 이 기록이 쌓이면 어떤 조건에서 잘 팔았는지 숫자로 나와요.")


# ─────────────────────────── 한 건의 가격 그림(SVG) ───────────────────────────
def trade_svg(t: dict, df: pd.DataFrame | None, idx_df: pd.DataFrame | None, best: tuple[float, str] | None, before: int = 15, after: int = 20) -> str:
    """산(판) 날 앞 15거래일~뒤 20거래일: 종가선 · 시장 지수(그날 종가에 맞춤) · 거래량 막대 · 내 체결가 · 더 좋았던 가격선."""
    i = _pos(df, t["date"])
    if df is None or i is None:
        return ""
    a, b = max(0, i - before), min(len(df) - 1, i + after)
    w = df.iloc[a:b + 1]
    n = len(w)
    if n < 8:
        return ""
    c, v = w["close"].astype(float).values, w["volume"].astype(float).values
    k0, px, buy = i - a, float(t["price"]), t["side"] == "buy"
    col = "#E5484D" if buy else "#3B82E0"
    line2 = None
    if idx_df is not None and len(idx_df):
        m = []
        for d in w["date"]:
            j = _pos(idx_df, d, 4)
            m.append(float(idx_df["close"].iloc[j]) if j is not None else None)
        if m[k0] and all(x for x in m):
            line2 = [x * c[k0] / m[k0] for x in m]
    vals = list(c) + [px] + ([best[0]] if best else []) + (line2 or [])
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.10 or hi * 0.02
    lo, hi = lo - pad, hi + pad
    W, H, T, B, VB = 640, 176, 12, 118, 160
    X = lambda k: 10 + k * (W - 20) / (n - 1)                       # noqa: E731
    Y = lambda p_: T + (hi - p_) / (hi - lo) * (B - T)              # noqa: E731
    pts = lambda arr: " ".join(f"{X(k):.1f},{Y(x):.1f}" for k, x in enumerate(arr))          # noqa: E731
    vmax = max(v.max(), 1.0)
    bw = max(1.6, (W - 20) / n * 0.62)
    bars = "".join(f'<rect x="{X(k) - bw / 2:.1f}" y="{VB - v[k] / vmax * 30:.1f}" width="{bw:.1f}" height="{v[k] / vmax * 30:.1f}" rx="1" fill="{col if k == k0 else "#9AA4B5"}" opacity="{.75 if k == k0 else .4}"/>'
                   for k in range(n))
    x0, y0 = X(k0), Y(px)
    parts = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{_e(t["name"])} {"매수" if buy else "매도"} 전후 가격">',
             f'<line x1="{x0:.1f}" y1="{T - 4}" x2="{x0:.1f}" y2="{VB}" stroke="{col}" stroke-width="1" stroke-dasharray="3 4" opacity=".5"/>']
    if line2:
        parts.append(f'<polyline points="{pts(line2)}" fill="none" stroke="#A996FF" stroke-width="1.6" stroke-dasharray="5 4" stroke-linejoin="round"/>')
    parts.append(f'<polyline points="{pts(c)}" fill="none" stroke="#2A3445" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>')
    if best:
        yb = Y(best[0])
        parts.append(f'<line x1="{x0:.1f}" y1="{yb:.1f}" x2="{W - 10}" y2="{yb:.1f}" stroke="#F59E0B" stroke-width="1.6" stroke-dasharray="6 4"/>'
                     f'<text x="{W - 12}" y="{yb - 5 if yb > y0 else yb + 15:.1f}" text-anchor="end" font-size="12" font-weight="800" fill="#B86E00" paint-order="stroke" stroke="#fff" stroke-width="4" stroke-linejoin="round">{_e(best[1])} · {_e(px_text(t["code"], best[0]))}</text>')
    tx = x0 + 10 if k0 < n * 0.6 else x0 - 10
    parts.append(f'<circle cx="{x0:.1f}" cy="{y0:.1f}" r="6" fill="{col}" stroke="#fff" stroke-width="2.5"/>'
                 f'<text x="{tx:.1f}" y="{y0 - 10 if buy else y0 + 22:.1f}" text-anchor="{"start" if k0 < n * 0.6 else "end"}" font-size="12" font-weight="800" fill="{col}" paint-order="stroke" stroke="#fff" stroke-width="4" stroke-linejoin="round">'
                 f'{"매수" if buy else "매도"} {_e(px_text(t["code"], px))}</text>')
    parts.append(bars)
    parts.append(f'<text x="10" y="{H - 2}" font-size="11" fill="#8A94A6">{w["date"].iloc[0]:%m/%d}</text>'
                 f'<text x="{W - 10}" y="{H - 2}" text-anchor="end" font-size="11" fill="#8A94A6">{w["date"].iloc[-1]:%m/%d}{"" if b - i >= after else " (지금까지)"}</text>')
    parts.append("</svg>")
    leg = ('<div class="tc-lgd"><span><i style="background:#2A3445"></i>종가</span>'
           + ('<span><i class="dash" style="border-color:#A996FF"></i>시장 지수(그날 맞춤)</span>' if line2 else "")
           + f'<span><i style="background:{col}"></i>내 {"매수" if buy else "매도"}</span>'
           + (f'<span><i class="dash" style="border-color:#F59E0B"></i>더 좋았던 가격 {_e(px_text(t["code"], best[0]))} ({_e(best[1])})</span>' if best else "")
           + '<span><i style="background:#9AA4B5;opacity:.5"></i>거래량</span></div>')
    return f'<div class="tc-sv">{"".join(parts)}{leg}</div>'


# ─────────────────────────── 쌓인 기록에서 습관 찾기 ───────────────────────────
def _avg(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def habits(rows: list[dict]) -> dict:
    """rows: 진입(trip 첫 매수) 하나당 {ctx, fwd10(산 뒤 10거래일 마지막 %), ret(정리한 묶음의 실현 %)}.
    → {groups: [{title, items: [{label, n, fwd10, ret_n, ret, win}]}], lines: [말], n, closed}"""
    def key_ix(r):
        u = (r["ctx"].get("ix") or {}).get("up60")
        return None if u is None else ("지수가 60일선 위" if u else "지수가 60일선 아래")

    def key_flow(r):
        sf = r["ctx"].get("sf") or {}
        k = _flow_both(sf) if sf else None
        return None if k is None else ("외국인·기관 같이 순매수" if k > 0 else "외국인·기관 같이 순매도" if k < 0 else "수급 엇갈림")

    def key_vol(r):
        v = (r["ctx"].get("s") or {}).get("volx")
        return None if v is None else ("거래량 1.5배 이상" if v >= 1.5 else "거래량 1.5배 미만")

    def key_gap(r):
        g = (r["ctx"].get("s") or {}).get("g20")
        return None if g is None else ("20일선 이격 5% 미만" if g < 5 else "20일선 이격 5~10%" if g < 10 else "20일선 이격 10% 이상")

    def key_brk(r):
        h = (r["ctx"].get("s") or {}).get("h20")
        return None if h is None else ("20일 고점 돌파 자리" if h >= -1 else "돌파 전·눌림 자리")

    specs = [("시장 위치", key_ix), ("수급", key_flow), ("거래량", key_vol), ("20일선 이격", key_gap), ("자리", key_brk)]
    groups, lines = [], []
    for title, fn in specs:
        bucket: dict[str, list[dict]] = {}
        for r in rows:
            k = fn(r)
            if k:
                bucket.setdefault(k, []).append(r)
        if not bucket:
            continue
        items = []
        for label in sorted(bucket):
            rs = bucket[label]
            f10 = [r["fwd10"] for r in rs if r.get("fwd10") is not None]
            rt = [r["ret"] for r in rs if r.get("ret") is not None]
            items.append({"label": label, "n": len(rs), "fwd10": _avg(f10), "f_n": len(f10), "ret_n": len(rt), "ret": _avg(rt),
                          "win": (sum(1 for x in rt if x > 0) / len(rt) * 100) if rt else None})
        groups.append({"title": title, "items": items})
        ok = [x for x in items if x["f_n"] >= MIN_N]
        if len(ok) >= 2:
            ok.sort(key=lambda x: -x["fwd10"])
            a, b = ok[0], ok[-1]
            if a["fwd10"] - b["fwd10"] >= 2:
                lines.append(f"{title}: '{a['label']}'에서 산 것이 '{b['label']}'보다 10거래일 뒤 평균 {a['fwd10'] - b['fwd10']:.1f}%p 좋았어요 "
                             f"({a['n']}건 vs {b['n']}건). 다음 감시주문은 '{a['label']}'일 때만 켜 보세요.")
    return {"groups": groups, "lines": lines, "n": len(rows), "closed": sum(1 for r in rows if r.get("ret") is not None)}


# ─────────────────────────── 화면 글(HTML) ───────────────────────────
def kr_day(d) -> str:
    x = pd.Timestamp(d)
    return f"{x.month}월 {x.day}일 ({WD[x.weekday()]})"


def _e(s) -> str:
    return html.escape(str(s))


def _pl(v: float | None, pct: bool = True) -> str:
    if v is None:
        return ""
    return f'<span class="tc-pl {"up" if v > 0 else "dn" if v < 0 else ""}">{v:+.1f}%</span>'


def month_weeks(y: int, m: int) -> list[list[date]]:
    return calendar.Calendar(firstweekday=6).monthdatescalendar(y, m)      # 일요일부터


def calendar_html(y: int, m: int, days: dict[str, list[dict]], per: dict[str, dict], today: date) -> str:
    head = "".join(f'<div class="tc-w {"sun" if k == 0 else "sat" if k == 6 else ""}">{n}</div>' for k, n in enumerate("일월화수목금토"))
    cells = []
    for wk in month_weeks(y, m):
        for d in wk:
            rows = days.get(d.isoformat(), []) if d.month == m else []
            cls = ["tc-c"]
            if d.month != m:
                cls.append("out")
            if d == today:
                cls.append("today")
            if d.weekday() >= 5:
                cls.append("we")
            sells = [(t, per.get(t["id"])) for t in rows if t["side"] == "sell" and per.get(t["id"], {}).get("ret") is not None]
            basis = sum(x["avg_before"] * t["qty"] for t, x in sells)
            day_ret = (sum(x["pnl"] for _, x in sells) / basis * 100) if basis > 0 else None
            chips = "".join(
                f'<span class="tc-ch {"b" if t["side"] == "buy" else "s"}" title="{_e(t["name"])} {"매수" if t["side"] == "buy" else "매도"} {px_text(t["code"], float(t["price"]))} × {int(t["qty"]):,}주">'
                f'<b><i>{"매수" if t["side"] == "buy" else "매도"}</i><em>{_e(t["name"])}</em></b>'
                f'<small>{_e(px_text(t["code"], float(t["price"])).replace("원", ""))} × {int(t["qty"]):,}</small></span>'
                for t in rows[:3])
            more = f'<span class="tc-more">+{len(rows) - 3}건</span>' if len(rows) > 3 else ""
            nb, ns = sum(1 for t in rows if t["side"] == "buy"), sum(1 for t in rows if t["side"] == "sell")
            dots = (f'<span class="tc-dots">{"<b class=b></b>" * min(nb, 3)}{"<b class=s></b>" * min(ns, 3)}</span>' if rows else "")
            inner = (f'<div class="tc-top"><span class="tc-n">{d.day}</span>{_pl(day_ret)}</div>'
                     f'<div class="tc-ls">{chips}{more}</div>{dots}')
            if rows:
                cells.append(f'<a class="{" ".join(cls + ["has"])}" href="#tcd-{d:%Y%m%d}" target="_self">{inner}</a>')
            else:
                cells.append(f'<div class="{" ".join(cls)}">{inner}</div>')
    return (f'<div class="tc"><div class="tc-g">{head}{"".join(cells)}</div>'
            '<div class="tc-lg"><span><b class="b"></b>매수</span><span><b class="s"></b>매도</span>'
            '<span class="pl">매도한 날의 % = 평단 대비 실현 수익률</span></div></div>')


def kpi_html(ms: dict) -> str:
    def box(label, val, cls="", sub=""):
        return f'<div><span>{label}</span><b class="{cls}">{val}</b>{f"<small>{sub}</small>" if sub else ""}</div>'
    ret = ms["ret"]
    w, n = ms["win"]
    return ('<div class="tc-k">'
            + box("매수", f'{ms["buy"]}건', "b", f'{_won(ms["buy_amt"])}' if ms["buy"] else "")
            + box("매도", f'{ms["sell"]}건', "s", f'{ms["codes"]}종목 거래')
            + box("실현손익", (_won(ms["pnl"]) if n else "-"), "up" if ms["pnl"] > 0 else "dn" if ms["pnl"] < 0 else "", f"{ret:+.1f}%" if ret is not None else "매도 기록 없음")
            + box("이긴 매도", (f"{w}/{n}" if n else "-"), "", f"{w / n * 100:.0f}%" if n else "")
            + '</div>')


def _chips_html(chips: list[tuple[str, str]]) -> str:
    return "".join(f'<span class="tc-cp {c}">{_e(s)}</span>' for s, c in chips)


def card_html(t: dict, info: dict, rv: dict | None, live_px: float | None = None) -> str:
    buy = t["side"] == "buy"
    code = t["code"]
    px, qty = float(t["price"]), int(t["qty"])
    tag = info.get("tag", "")
    sub = [tag] + ([f'감시주문'] if str(t.get("src") or "") == "감시주문" else [])
    res = ""
    if not buy and info.get("ret") is not None:
        res = f'<span class="tc-res {"up" if info["ret"] > 0 else "dn"}">{info["ret"]:+.1f}%<small>실현 {_won(info["pnl"])}</small></span>'
    elif buy and live_px and info.get("trip") and info["trip"].get("open"):
        r = (live_px / px - 1) * 100
        res = f'<span class="tc-res {"up" if r > 0 else "dn"}">지금 {r:+.1f}%<small>산 가격 대비</small></span>'
    note = f'<div class="tc-note">“{_e(t["note"])}”</div>' if t.get("note") else ""
    tm = f' · {_e(t["time"])}' if t.get("time") else ""
    body = ""
    if rv:
        grade = f'<span class="tc-gr {rv["tone"]}">{_e(rv["grade"])}</span>' if rv.get("grade") else ""
        facts = "".join(f'<div><span>{_e(k)}</span><b>{_e(v)}</b></div>' for k, v in rv["facts"])
        tips = "".join(f'<li>{_e(x)}</li>' for x in rv["tips"])
        body = (f'<details class="tc-rv"><summary><span class="tc-sm">복기 · 더 좋았을 타이밍</span>{grade}</summary>'
                f'<div class="tc-cps">{_chips_html(rv["chips"]) or "<small>그날 시장 자료를 못 받았어요</small>"}</div>'
                + rv.get("svg", "")
                + (f'<div class="tc-fa">{facts}</div>' if facts else "")
                + (f'<ul class="tc-tp">{tips}</ul>' if tips else "")
                + '</details>')
    return (f'<div class="tc-t {"b" if buy else "s"}"><div class="tc-tr"><span class="tc-sd {"b" if buy else "s"}">{"매수" if buy else "매도"}</span>'
            f'<div class="tc-nm"><b>{_e(t["name"])}</b><small>{_e(code)} · {" · ".join(_e(x) for x in sub if x)}</small></div>'
            f'<div class="tc-pr"><b>{px_text(code, px)}</b><small>× {qty:,}주 · {_won(px * qty)}{tm}</small></div>{res}</div>{note}{body}</div>')


def day_html(d: str, rows: list[dict], per: dict[str, dict], rvs: dict[str, dict], lives: dict[str, float], anchor: bool = True) -> str:
    nb, ns = sum(1 for t in rows if t["side"] == "buy"), sum(1 for t in rows if t["side"] == "sell")
    cards = "".join(card_html(t, per.get(t["id"], {}), rvs.get(t["id"]), lives.get(t["code"])) for t in rows)
    ident = f' id="tcd-{d.replace("-", "")}"' if anchor else ""          # 달력에서 눌러 오는 자리는 한 번만(같은 날이 복기 목록에 또 나와도 id는 겹치지 않게)
    return (f'<div class="tcd"{ident}><div class="tcd-h"><b>{kr_day(d)}</b>'
            f'<span>{"매수 " + str(nb) + "건" if nb else ""}{" · " if nb and ns else ""}{"매도 " + str(ns) + "건" if ns else ""}</span></div>{cards}</div>')


def habits_html(h: dict) -> str:
    n, closed = h["n"], h["closed"]
    pct = min(100, n / GOAL_N * 100)
    head = (f'<div class="tc-pg"><div><b>쌓인 매매 {n}건</b><small>한 종목을 사서 다 팔 때까지를 1건으로 세요 · 정리까지 끝난 것 {closed}건 · {GOAL_N}건쯤 쌓이면 조건별 비교가 믿을 만해져요</small></div>'
            f'<div class="bar"><i style="width:{pct:.0f}%"></i></div></div>')
    lines = "".join(f"<li>{_e(x)}</li>" for x in h["lines"]) or "<li class='mute'>아직 조건별로 비교할 만큼(한 조건에 3건 이상) 기록이 쌓이지 않았어요. 계속 적으면 여기에 '어떤 조건에서 샀을 때 더 좋았는지'가 나와요.</li>"
    tabs = []
    for g in h["groups"]:
        body = []
        for x in g["items"]:
            f10 = "-" if x["fwd10"] is None else "%+.1f%%" % x["fwd10"]
            f10 += "" if x["f_n"] >= MIN_N else "<em>표본 적음</em>"
            rt = "-" if x["ret"] is None else "%+.1f%% · %.0f%%" % (x["ret"], x["win"])
            rt += "<em>%d건</em>" % x["ret_n"] if x["ret_n"] else ""
            body.append("<tr><td>%s</td><td>%d</td><td>%s</td><td>%s</td></tr>" % (_e(x["label"]), x["n"], f10, rt))
        tabs.append('<div class="tc-hg"><h5>%s</h5><table><thead><tr><th>조건</th><th>건수</th><th>산 뒤 10일</th><th>정리 수익·승률</th></tr></thead><tbody>%s</tbody></table></div>'
                    % (_e(g["title"]), "".join(body)))
    return f'{head}<ul class="tc-ln">{lines}</ul><div class="tc-hgs">{"".join(tabs)}</div>'


# ─────────────────────────── 스타일 ───────────────────────────
CSS = """<style>
.tc,.tc *,.tcd,.tcd *,.tc-k,.tc-k *,.tc-pg,.tc-pg *,.tc-hgs,.tc-hgs *{box-sizing:border-box;font-variant-numeric:tabular-nums;letter-spacing:-.015em}
.tc{background:var(--card);border:1px solid var(--line);border-radius:22px;padding:.9rem .9rem .7rem;box-shadow:0 6px 22px rgba(60,50,120,.05)}
.tc-g{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:6px}
.tc-w{text-align:center;font-size:.86rem;font-weight:800;color:var(--sub);padding:.25rem 0 .35rem}.tc-w.sun{color:#D6333B}.tc-w.sat{color:#1F66C9}
.tc-c{display:flex;flex-direction:column;gap:.3rem;min-height:112px;padding:.42rem .45rem .45rem;border-radius:14px;background:rgba(110,122,145,.05);border:1.5px solid transparent;text-decoration:none!important;color:var(--ink)!important;min-width:0}
.tc-c.we{background:rgba(110,122,145,.08)}.tc-c.out{opacity:.35}
.tc-c.has{background:var(--card);border-color:var(--line);box-shadow:0 1px 0 rgba(60,50,120,.04);transition:transform .12s,box-shadow .12s,border-color .12s}
.tc-c.has:hover{transform:translateY(-2px);border-color:var(--pri);box-shadow:0 8px 18px rgba(91,71,245,.14)}
.tc-top{display:flex;align-items:center;justify-content:space-between;gap:.3rem;min-height:1.5rem}
.tc-n{font-size:.95rem;font-weight:800;line-height:1.5rem;min-width:1.5rem;text-align:center;border-radius:999px}
.tc-c.today .tc-n{background:var(--pri);color:#fff}
.tc-pl{font-size:.78rem;font-weight:800;border-radius:7px;padding:.02rem .35rem;white-space:nowrap}.tc-pl.up{background:#FDECEC;color:#D6333B}.tc-pl.dn{background:#EAF1FB;color:#1F66C9}
.tc-ls{display:flex;flex-direction:column;gap:3px;min-width:0}
.tc-ch{display:flex;flex-direction:column;gap:1px;border-radius:9px;padding:.2rem .45rem .22rem .4rem;min-width:0;line-height:1.25;border-left:3px solid}
.tc-ch b{display:flex;align-items:center;gap:.3rem;font-size:.84rem;font-weight:800;min-width:0}
.tc-ch i{font-style:normal;font-size:.68rem;font-weight:800;opacity:.85;flex:none}.tc-ch em{font-style:normal;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.tc-ch small{font-size:.72rem;font-weight:600;opacity:.8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tc-ch.b{background:#FDECEC;color:#B4232A;border-color:#E5484D}.tc-ch.s{background:#EAF1FB;color:#1B559F;border-color:#3B82E0}
.tc-more{font-size:.76rem;font-weight:800;color:var(--sub);padding-left:.2rem}
.tc-dots{display:none}
.tc-lg{display:flex;gap:1rem;align-items:center;flex-wrap:wrap;color:var(--sub);font-size:.84rem;font-weight:600;padding:.7rem .3rem .1rem}
.tc-lg b,.tc-dots b{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:.35rem}.tc-lg b.b,.tc-dots b.b{background:#E5484D}.tc-lg b.s,.tc-dots b.s{background:#3B82E0}
.tc-lg .pl{margin-left:auto}
.tc-k{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:.7rem;margin:.2rem 0 .9rem}
.tc-k>div{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:.8rem 1rem;min-width:0}
.tc-k span{display:block;color:var(--sub);font-size:.85rem;font-weight:700}.tc-k b{display:block;font-size:1.45rem;font-weight:800;line-height:1.3;white-space:nowrap}
.tc-k b.b{color:#D6333B}.tc-k b.s{color:#1F66C9}.tc-k b.up{color:#D6333B}.tc-k b.dn{color:#1F66C9}.tc-k small{display:block;color:var(--sub);font-size:.82rem;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tcd{background:var(--card);border:1.5px solid var(--line);border-radius:18px;padding:.85rem 1rem .7rem;margin:.75rem 0;scroll-margin-top:5rem}
.tcd:target{border-color:var(--pri);box-shadow:0 0 0 4px rgba(91,71,245,.12)}
.tcd-h{display:flex;align-items:baseline;gap:.7rem;margin-bottom:.5rem}.tcd-h b{font-size:1.2rem;font-weight:800}.tcd-h span{color:var(--sub);font-size:.92rem;font-weight:700}
.tc-t{border-left:4px solid;border-radius:10px;padding:.55rem .2rem .55rem .8rem;margin:.45rem 0;background:rgba(110,122,145,.04)}
.tc-t.b{border-color:#E5484D}.tc-t.s{border-color:#3B82E0}
.tc-tr{display:flex;align-items:center;gap:.8rem;flex-wrap:wrap}
.tc-sd{font-weight:800;font-size:.85rem;border-radius:8px;padding:.18rem .6rem;flex:none}.tc-sd.b{background:#FDECEC;color:#D6333B}.tc-sd.s{background:#EAF1FB;color:#1F66C9}
.tc-nm{flex:1 1 9rem;min-width:0}.tc-nm b{font-size:1.1rem;font-weight:800;display:block;line-height:1.25}.tc-nm small,.tc-pr small,.tc-res small{display:block;color:var(--sub);font-size:.82rem;font-weight:600}
.tc-pr{text-align:right}.tc-pr b{font-size:1.08rem;font-weight:800;display:block}
.tc-res{font-size:1.15rem;font-weight:800;text-align:right;min-width:5.5rem}.tc-res.up{color:#D6333B}.tc-res.dn{color:#1F66C9}.tc-res small{font-size:.78rem}
.tc-note{margin:.4rem 0 0;color:var(--ink);font-size:.93rem;font-weight:600;opacity:.8}
.tc-rv{margin-top:.5rem}.tc-rv summary{cursor:pointer;list-style:none;display:flex;align-items:center;gap:.6rem;flex-wrap:wrap}.tc-rv summary::-webkit-details-marker{display:none}
.tc-sm{font-size:.86rem;font-weight:800;color:var(--pri-ink);background:var(--pri-soft);border-radius:999px;padding:.18rem .75rem}.tc-rv[open] .tc-sm{background:var(--pri);color:#fff}
.tc-gr{font-size:.85rem;font-weight:800;border-radius:7px;padding:.12rem .5rem}.tc-gr.g{background:#E6F6EC;color:#1E7A45}.tc-gr.w{background:#FFF3DE;color:#9A5B00}.tc-gr.n{background:rgba(110,122,145,.12);color:var(--sub)}
.tc-cps{display:flex;flex-wrap:wrap;gap:.35rem;margin:.6rem 0 .4rem}
.tc-cp{font-size:.82rem;font-weight:700;border-radius:999px;padding:.16rem .65rem;background:rgba(110,122,145,.12);color:var(--ink)}.tc-cp.g{background:#E6F6EC;color:#1E7A45}.tc-cp.w{background:#FFF3DE;color:#9A5B00}
.tc-sv{margin:.5rem 0 .3rem;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:.6rem .7rem .5rem}.tc-sv svg{width:100%;max-width:940px;height:auto;display:block}
.tc-lgd{display:flex;flex-wrap:wrap;gap:.3rem .9rem;color:var(--sub);font-size:.8rem;font-weight:600;margin-top:.35rem}.tc-lgd span{display:inline-flex;align-items:center;gap:.3rem}
.tc-lgd i{display:inline-block;width:14px;height:3px;border-radius:2px}.tc-lgd i.dash{background:none;border-top:2px dashed;height:0}
.tc-fa{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.3rem .9rem;margin:.4rem 0}
.tc-fa>div{display:flex;justify-content:space-between;gap:.6rem;font-size:.9rem;border-bottom:1px dashed var(--line);padding:.22rem 0}.tc-fa span{color:var(--sub)}.tc-fa b{font-weight:700;text-align:right}
.tc-tp{margin:.55rem 0 .2rem;padding:.7rem .9rem .7rem 1.6rem;background:var(--pri-soft);border-radius:12px;color:var(--ink)}.tc-tp li{margin:.3rem 0;font-size:.95rem;line-height:1.6;font-weight:600}
.tc-pg{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:.9rem 1.1rem;margin:.3rem 0 .6rem}.tc-pg b{font-size:1.1rem;font-weight:800}.tc-pg small{display:block;color:var(--sub);font-weight:600;font-size:.86rem}
.tc-pg .bar{height:8px;border-radius:99px;background:rgba(110,122,145,.15);margin-top:.6rem;overflow:hidden}.tc-pg .bar i{display:block;height:100%;background:linear-gradient(90deg,#8C7BFF,var(--pri))}
.tc-ln{margin:.3rem 0 .6rem;padding:.8rem 1rem .8rem 1.7rem;background:var(--pri-soft);border-radius:14px}.tc-ln li{margin:.35rem 0;font-size:.98rem;line-height:1.6;font-weight:600}.tc-ln li.mute{color:var(--sub)}
.tc-hgs{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.8rem}.tc-hg{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:.7rem .9rem;min-width:0;overflow-x:auto}
.stApp .tc-hg h5{margin:.1rem 0 .3rem!important;padding:0!important;font-size:1rem;font-weight:800}.tc-hg table{width:100%;border-collapse:collapse;font-size:.9rem;white-space:nowrap}
.stApp .tc-hg th,.stApp .tc-hg td{border:0;border-bottom:1px solid var(--line2);padding:.4rem .4rem;text-align:right;color:inherit}.stApp .tc-hg th:first-child,.stApp .tc-hg td:first-child{text-align:left}.tc-hg th{color:var(--sub);font-weight:700;font-size:.82rem}
.tc-hg em{display:block;font-style:normal;color:var(--sub);font-size:.72rem}
@media(max-width:760px){
.tc-sv text{display:none}.tc-sv{padding:.4rem .4rem .4rem}
.tc{padding:.5rem .4rem .5rem;border-radius:16px}.tc-g{gap:3px}.tc-c{min-height:62px;padding:.25rem .2rem;border-radius:9px;gap:.15rem}
.tc-w{font-size:.76rem}.tc-n{font-size:.8rem;min-width:1.2rem;line-height:1.2rem}.tc-top{min-height:1.2rem;justify-content:center;flex-direction:column;gap:.1rem}
.tc-pl{font-size:.62rem;padding:0 .2rem}.tc-ls{display:none}.tc-dots{display:flex;gap:2px;justify-content:center;flex-wrap:wrap}.tc-dots b{margin:0;width:8px;height:8px}
.tc-lg .pl{margin-left:0;width:100%}
.tc-k{grid-template-columns:repeat(2,minmax(0,1fr))}.tc-k b{font-size:1.2rem}
.tcd{padding:.7rem .7rem .5rem}.tc-t{padding-left:.6rem}.tc-pr{text-align:left;flex:1 1 100%}.tc-res{text-align:left}
.tc-fa{grid-template-columns:1fr}.tc-hgs{grid-template-columns:1fr}}
</style>"""
