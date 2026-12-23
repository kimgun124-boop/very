"""🎛️ 시장 계기판 자료: 증시 자금·변동성·쏠림(테마와 놀자 공개 계기판) + 금리·환율·원자재(야후).

- 신용잔고·예탁금·VKOSPI·2종목 집중도·회전율은 네이버에서 더는 안정적으로 못 받아서, 공개 통계를 모아 보여주는
  themeknow.com/market-gauge.php 의 표를 10분에 한 번만 읽어요(출처·기준일을 화면에 항상 표시).
- 🔒 사실 확인: 그 표의 코스피가 우리가 네이버에서 직접 받은 코스피 일봉과 다르면(같은 날짜, 0.5% 초과) 값을 쓰지 않아요.
- 지어낸 값은 없어요. 못 받은 칸은 빈칸이에요.
- 매수·매도 판정에는 쓰지 않아요(판정은 내 원칙 그대로). 시장 온도를 보는 참고 숫자예요.
"""
from __future__ import annotations

import html as _html
import re

import pandas as pd
import requests

import data

GAUGE_VERSION = "2026-12-23-g1"
URL = "https://themeknow.com/market-gauge.php"
SRC = "테마와 놀자 시장 계기판"
UA = {"User-Agent": "Mozilla/5.0 (valuechain-board; +https://hyoseok.streamlit.app)", "Accept-Language": "ko"}

# 거시 지표: (이름, 야후 기호, 단위, 소수 자리, 종류)
MACRO = [
    ("S&P500", "^GSPC", "", 2, "미국 시장"), ("다우", "^DJI", "", 2, "미국 시장"),
    ("필라델피아 반도체", "^SOX", "", 2, "미국 시장"), ("러셀2000", "^RUT", "", 2, "미국 시장"),
    ("VIX(미국 공포지수)", "^VIX", "", 2, "미국 시장"),
    ("미 국채 10년", "^TNX", "%", 3, "금리·달러"), ("달러인덱스", "DX-Y.NYB", "", 2, "금리·달러"),
    ("금(온스)", "GC=F", "$", 1, "원자재"), ("은(온스)", "SI=F", "$", 2, "원자재"),
    ("구리(파운드)", "HG=F", "$", 3, "원자재"), ("천연가스", "NG=F", "$", 3, "원자재"),
]
COLS = {"코스피": "kospi", "신용잔고(조)": "credit", "신용/시총": "credit_cap", "예탁금(조)": "deposit",
        "원/달러": "usdkrw", "VKOSPI": "vkospi", "집중도": "top2"}


def _f(x) -> float | None:
    m = re.search(r"[+-]?[\d,]*\.?\d+", str(x or "").replace("−", "-"))
    return float(m.group(0).replace(",", "")) if m else None


def _text(raw: str) -> str:
    raw = re.sub(r"<(script|style)\b[\s\S]*?</\1>", " ", raw, flags=re.I)
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", raw)))


def parse(raw: str) -> dict:
    """계기판 HTML → {hist: 일별 표, turnover: {...}, pension: [...]}. 못 읽은 칸은 비워요."""
    hist = []
    for tb in re.findall(r"<table[\s\S]*?</table>", raw, flags=re.I):
        rows = [[_text(c).strip() for c in re.findall(r"<t[hd]\b[^>]*>([\s\S]*?)</t[hd]>", tr, flags=re.I)]
                for tr in re.findall(r"<tr\b[\s\S]*?</tr>", tb, flags=re.I)]
        head = next((r for r in rows if "날짜" in r and "코스피" in r), None)
        if not head:
            continue
        for r in rows:
            if len(r) != len(head) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", r[head.index("날짜")]):
                continue
            row = {"date": pd.Timestamp(r[head.index("날짜")])}
            for name, key in COLS.items():
                row[key] = _f(r[head.index(name)]) if name in head else None      # '발표 전' → 빈칸
            hist.append(row)
        break
    h = pd.DataFrame(hist, columns=["date", *COLS.values()])
    for c in COLS.values():
        h[c] = pd.to_numeric(h[c], errors="coerce")
    h = h.drop_duplicates("date").sort_values("date").reset_index(drop=True)
    t = _text(raw)
    out = {"hist": h, "turnover": None, "pension": []}
    m = re.search(r"회전율 (\d{2}-\d{2}) ([\d.]+)% ?([▲▼]) ?([\d.]+)%p", t)
    if m:
        out["turnover"] = {"date": m.group(1), "v": float(m.group(2)), "d": float(m.group(4)) * (1 if m.group(3) == "▲" else -1)}
    for lab in ("국내주식", "해외주식"):
        m = re.search(rf"연기금 {lab} ([\d.]+)% (\d{{2}}-\d{{2}}-\d{{2}}) 추정 ([\d.]+)% (\d{{2}}-\d{{2}}-\d{{2}}) 공식.{{0,20}}?목표 ([\d.]+)%", t)
        if m:
            out["pension"].append({"name": lab, "est": float(m.group(1)), "est_date": m.group(2), "off": float(m.group(3)),
                                   "off_date": m.group(4), "target": float(m.group(5))})
    return out


def check(h: pd.DataFrame, kospi: pd.DataFrame | None, tol: float = 0.005) -> tuple[bool | None, str]:
    """마감된 날짜의 코스피를 네이버 일봉과 대조. (True=일치, False=다름, None=비교 못 함, 설명)"""
    if h is None or h.empty or kospi is None or len(kospi) < 5:
        return None, "대조할 코스피 일봉이 없음"
    k = pd.Series(pd.to_numeric(kospi["close"], errors="coerce").to_numpy(float),
                  index=pd.to_datetime(kospi["date"]).dt.normalize())
    k = k[~k.index.duplicated(keep="last")]
    today = pd.Timestamp(data.now_kst().date())
    p = h[(h["date"] < today) & h["kospi"].notna()].set_index("date")["kospi"].tail(20)
    j = pd.concat([p, k], axis=1, join="inner").dropna()
    if len(j) < 3:
        return None, "겹치는 날짜가 모자람"
    bad = int(((j.iloc[:, 0] / j.iloc[:, 1] - 1).abs() > tol).sum())
    return bad == 0, (f"네이버 코스피와 최근 {len(j)}일 모두 일치" if bad == 0 else f"네이버 코스피와 {len(j)}일 중 {bad}일이 달라요")


def fetch() -> dict:
    if data.MOCK:
        d = pd.bdate_range(end=data.now_kst().date(), periods=60)
        import numpy as np
        r = np.random.default_rng(3)
        w = lambda a, s: a + np.cumsum(r.normal(0, s, len(d)))  # noqa: E731
        h = pd.DataFrame({"date": d, "kospi": w(5300, 60), "credit": w(28, .2), "credit_cap": w(.56, .005), "deposit": w(90, 1),
                          "usdkrw": w(1335, 4), "vkospi": w(45, 1), "top2": w(42, .3)})
        h.loc[h.index[-2:], ["credit", "credit_cap", "deposit"]] = float("nan")
        return {"hist": h, "turnover": {"date": "12-22", "v": .4, "d": -.09},
                "pension": [{"name": "국내주식", "est": 21.3, "est_date": "26-12-23", "off": 26.2, "off_date": "26-09-30", "target": 20.8}]}
    r = requests.get(URL, headers=UA, timeout=10)
    r.raise_for_status()
    out = parse(r.content.decode("utf-8", "ignore"))
    if out["hist"].empty:
        raise ValueError("계기판 표를 못 읽었어요")
    return out


def fetch_macro() -> dict[str, pd.DataFrame]:
    """야후 일봉(약 15분 지연) {기호: 표}. 못 받은 지표는 빠져요."""
    if data.MOCK:
        return {s: data.mock_history(s, 260) for _, s, *_ in MACRO}
    got = data._yf_batch([s for _, s, *_ in MACRO], "13mo", "1d")
    if not got:
        raise ValueError("야후 응답 없음")
    return got


def macro_rows(got: dict) -> list[dict]:
    out = []
    for name, sym, unit, dec, kind in MACRO:
        df = got.get(sym)
        if df is None or len(df) < 2:
            continue
        c = pd.to_numeric(df["close"], errors="coerce").dropna()
        if len(c) < 2:
            continue
        last, prev = float(c.iloc[-1]), float(c.iloc[-2])
        y = c.tail(250)
        rate = unit == "%"           # 금리는 %가 아니라 %p로 비교
        ago = lambda k: float(c.iloc[-1 - k]) if len(c) > k else None  # noqa: E731
        d = lambda b: None if b is None or not b else ((last - b) if rate else (last / b - 1) * 100)  # noqa: E731
        lo, hi = float(y.min()), float(y.max())
        out.append({"name": name, "unit": unit, "dec": dec, "kind": kind, "last": last, "chg": d(prev), "m1": d(ago(21)),
                    "rate": rate, "pos": (last - lo) / (hi - lo) * 100 if hi > lo else 50.0,
                    "date": pd.Timestamp(df["date"].iloc[-1]), "spark": [float(x) for x in c.tail(60)]})
    return out
