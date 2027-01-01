"""네이버 금융에서 시세와 일봉을 가져와 52주 지표를 계산합니다.

- 실시간 시세: polling.finance.naver.com (여러 종목을 한 번에 조회)
- 일봉(약 1년치): fchart.stock.naver.com, 실패하면 api.finance.naver.com/siseJson
- 해외 종목(코드가 6자리 숫자가 아닌 것): 야후 파이낸스(yfinance) 일봉, 15분 안팎 지연
- 시가총액: 상장주식수(하루 한 번 조회) × 현재가로 실시간 계산. 해외는 환율로 원화 환산도 함께
- 코스피·코스닥 요약(지수·상승/보합/하락 종목 수·투자자별 순매수): stock.naver.com 지수 API
- 투자자별 매매동향: 시장 전체는 기관 세부(연기금·투신 등)까지, 종목별은 개인·외국인·기관
  (2026년 9월 네이버 PC 금융 페이지 개편으로 예전 HTML 페이지 대신 JSON API를 씁니다)

개인 참고용입니다. 네이버 응답 형식이 바뀌면 parse_* 함수만 고치면 됩니다.
환경변수 STOCK_MOCK=1 로 실행하면 인터넷 없이 가짜 데이터로 화면을 확인할 수 있어요.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import time as _time
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone

import numpy as np
import pandas as pd
import requests

KST = timezone(timedelta(hours=9))
MOCK = os.environ.get("STOCK_MOCK") == "1"

FCHART_URL = "https://fchart.stock.naver.com/sise.nhn"
SISEJSON_URL = "https://api.finance.naver.com/siseJson.naver"
POLLING_URL = "https://polling.finance.naver.com/api/realtime"
AUTOCOMPLETE_URL = "https://ac.stock.naver.com/ac"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Referer": "https://finance.naver.com/",
}
# app.py가 이 값으로 서버에 남아 있는 예전 data.py를 알아채고 새로 읽어요. data.py를 고칠 때마다 올려요.
DATA_VERSION = "2027-01-01-hol1"
COLUMNS = ["date", "open", "high", "low", "close", "volume"]

class _GuardedSession(requests.Session):
    """사이트가 아예 응답하지 않을 때(서버 IP 차단·장애) 수천 번 다시 두드리며 앱이 멈추지 않게,
    한 사이트에서 연결 실패가 연달아 8번 나면 60초 동안은 바로 실패로 돌려요. 한 번이라도 되면 바로 풀려요."""
    FAIL_LIMIT, COOL = 8, 60.0

    def __init__(self):
        super().__init__()
        import threading
        self._lock = threading.Lock()
        self._fails: dict[str, list] = {}       # host → [연속 실패 수, 막은 시각]

    def request(self, method, url, *args, **kwargs):
        host = requests.utils.urlparse(url).hostname or ""
        with self._lock:
            n, since = self._fails.get(host, [0, 0.0])
            if n >= self.FAIL_LIMIT and _time.time() - since < self.COOL:
                raise requests.ConnectionError(f"{host} 연결이 계속 실패해 잠시 쉬는 중이에요")
        kwargs.setdefault("timeout", 10)
        try:
            r = super().request(method, url, *args, **kwargs)
        except (requests.ConnectionError, requests.Timeout):
            with self._lock:
                n = self._fails.get(host, [0, 0.0])[0] + 1
                self._fails[host] = [n, _time.time()]
            raise
        with self._lock:
            self._fails.pop(host, None)
        return r


session = _GuardedSession()
session.headers.update(HEADERS)


# ─────────────────────────── 공통 도우미 ───────────────────────────
# 한국거래소 휴장일(평일만, 주말은 따로 빠져요) — 해마다 거래소 공지를 보고 더해 주세요.
# (2027.01.01) 휴장일을 몰라서 신정·연말처럼 평일에 쉬는 날을 '장이 열린 날'로 봤어요 → 마지막 세션(12/30) 봉을 '오늘 전'으로 보거나,
# 전 종목 일봉을 계속 다시 받거나, 오늘 봉을 지어 붙이는 일이 생길 수 있었어요.
KRX_HOLIDAYS = frozenset({
    # 2026
    "2026-01-01", "2026-02-16", "2026-02-17", "2026-02-18", "2026-03-02", "2026-05-01", "2026-05-05", "2026-05-25", "2026-06-03",
    "2026-07-17", "2026-08-17", "2026-09-24", "2026-09-25", "2026-10-05", "2026-10-09", "2026-12-25", "2026-12-31",
    # 2027
    "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-03", "2027-05-05", "2027-05-13", "2027-07-19", "2027-08-16",
    "2027-09-14", "2027-09-15", "2027-09-16", "2027-10-04", "2027-10-11", "2027-12-27", "2027-12-31",
})
KRX_HOL = np.array(sorted(KRX_HOLIDAYS), dtype="datetime64[D]")


def is_trading_day(d) -> bool:
    """한국 증시가 열리는 날인지(주말·거래소 휴장일이면 False)."""
    try:
        d = pd.Timestamp(d).date()
    except Exception:  # noqa: BLE001
        return True
    return d.weekday() < 5 and d.isoformat() not in KRX_HOLIDAYS


def now_kst() -> datetime:
    return datetime.now(KST)


def decode(raw: bytes) -> str:
    for enc in ("utf-8", "cp949"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def to_num(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        try:
            v = float(str(value).replace(",", "").strip())
        except ValueError:
            return None
    return v if math.isfinite(v) else None          # NaN·무한대 같은 깨진 값은 받지 않아요


_EMPTY_FRAME = None


def empty_frame() -> pd.DataFrame:
    """(속도) 빈 표는 하나만 만들어 같이 써요(만들 때마다 느려서). 고치지 말고 읽기만 해요."""
    global _EMPTY_FRAME
    if _EMPTY_FRAME is None:
        _EMPTY_FRAME = pd.DataFrame(columns=COLUMNS)
    return _EMPTY_FRAME


def rows_to_frame(rows) -> pd.DataFrame:
    df = pd.DataFrame(list(rows), columns=COLUMNS)
    if df.empty:
        return empty_frame()
    df["date"] = pd.to_datetime(df["date"], format="%Y%m%d", errors="coerce")
    for col in COLUMNS[1:]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["date", "close", "high", "low"])
    df = df[df["close"] > 0]
    df = fix_bars(df.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True))
    return slim(df)


def slim(df: pd.DataFrame) -> pd.DataFrame:
    """(메모리) 가격·거래량을 float32로 — 계산할 땐 float로 다시 바꿔 써서 결과는 같아요."""
    if df is None or df.empty:
        return df
    for col in ("open", "high", "low", "close", "volume"):
        if col in df:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("float32")
    return df


def fix_bars(df: pd.DataFrame) -> pd.DataFrame:
    """거래정지·신규상장 날처럼 시가·고가·저가가 0으로 오는 봉을 종가로 채워요(0으로 나누기 오류 방지)."""
    if df is None or df.empty or "close" not in df:
        return df
    c = pd.to_numeric(df["close"], errors="coerce")
    bad = False
    for col in ("open", "high", "low"):
        if col in df:
            v = pd.to_numeric(df[col], errors="coerce")
            m = ~(v > 0)
            if m.any():
                bad = True
                df[col] = v.where(~m, c)
    if bad:
        df["high"] = np.fmax(pd.to_numeric(df["high"], errors="coerce"), c)
        df["low"] = np.fmin(pd.to_numeric(df["low"], errors="coerce"), c)
    return df


def chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i : i + size]


_KR_CODE = re.compile(r"\d[0-9A-Z]{5}")


def is_kr(code: str) -> bool:
    """6자리 국내 코드(005930, 새 형식 0009K0 포함)면 국내, 그 외(NVDA, 6857.T 등)는 해외."""
    return bool(code) and bool(_KR_CODE.fullmatch(code))


_SUFFIX_MARKET = {".T": ("JP", "JPY"), ".PA": ("FR", "EUR"), ".AS": ("NL", "EUR"),
                  ".DE": ("DE", "EUR"), ".AX": ("AU", "AUD"), ".HK": ("HK", "HKD"), ".TW": ("TW", "TWD"),
                  ".HE": ("FI", "EUR"), ".L": ("GB", "GBp"), ".SZ": ("CN", "CNY"), ".SS": ("CN", "CNY"),
                  ".SW": ("CH", "CHF")}


def market_of(code: str) -> tuple[str, str]:
    """(시장, 통화)"""
    if is_kr(code):
        return "KR", "KRW"
    for suffix, info in _SUFFIX_MARKET.items():
        if code.upper().endswith(suffix):
            return info
    return "US", "USD"


def quote_url(code: str) -> str:
    if is_kr(code):
        return f"https://m.stock.naver.com/domestic/stock/{code}/total"
    return f"https://finance.yahoo.com/quote/{code}"


# ─────────────────────────── 응답 해석 ───────────────────────────
def parse_fchart(text: str) -> tuple[str | None, pd.DataFrame]:
    """fchart XML → (종목명, 일봉). item 형식: 날짜|시가|고가|저가|종가|거래량"""
    m = re.search(r'<chartdata[^>]*\bname="([^"]*)"', text)
    name = m.group(1).strip() if m else None
    rows = []
    for item in re.findall(r'<item\s+data="([^"]+)"', text):
        parts = item.split("|")
        if len(parts) >= 6:
            rows.append(parts[:6])
    return name, rows_to_frame(rows)


def parse_sisejson(text: str) -> pd.DataFrame:
    """siseJson 응답 → 일봉. 행 형식: ["20240102", 시가, 고가, 저가, 종가, 거래량, ...]"""
    num = r"\s*,\s*([\d.]+)"
    pattern = r"\[\s*[\"'](\d{8})[\"']" + num * 5
    return rows_to_frame(re.findall(pattern, text))


def parse_polling(text: str) -> dict[str, dict]:
    """polling 실시간 응답 → {코드: {price, prev, high, low, status}}"""
    data = json.loads(text)
    out: dict[str, dict] = {}
    areas = (data.get("result") or {}).get("areas") or []
    for area in areas:
        for item in area.get("datas") or []:
            code = str(item.get("cd", "")).strip().zfill(6)
            price = to_num(item.get("nv"))
            if not code.strip("0") or not price:
                continue
            if price <= 0:
                continue
            out[code] = q = {
                "price": price,
                "prev": to_num(item.get("pcv")) or to_num(item.get("sv")),
                "base": to_num(item.get("sv")),        # 기준가(권리락·액면분할 날엔 전일 종가와 달라요)
                "high": to_num(item.get("hv")),
                "low": to_num(item.get("lv")),
                "open": to_num(item.get("ov")),
                "volume": to_num(item.get("aq")),
                "value": to_num(item.get("aa")),      # 누적 거래대금(단위가 응답마다 달라 쓸 때 점검)
                "status": item.get("ms"),
            }
            _check_quote(q)
    return out


KRX_LIMIT = 0.30      # 한국 주식 하루 가격제한폭 ±30%


def _check_quote(q: dict) -> None:
    """🔒 사실 확인: 말이 안 되는 시세는 표시해 두고(suspect) 계산에 쓰지 않아요.
    - 전일 대비 ±30%(가격제한폭)를 넘는 값 → 상장 첫날이 아니면 잘못 받은 값
    - 고가 < 저가, 또는 현재가가 그날 고가·저가 밖 → 고가·저가만 버려요(현재가는 그대로)"""
    p = q.get("price")
    bases = [b for b in (q.get("prev"), q.get("base")) if b and b > 0]
    if bases and not any(b * (1 - KRX_LIMIT) - 1 <= p <= b * (1 + KRX_LIMIT) + 1 for b in bases):
        q["suspect"] = "±30% 밖"          # 전일 종가·기준가 어느 쪽으로 봐도 가격제한폭 밖
    hi, lo = q.get("high"), q.get("low")
    if hi and lo and (hi < lo or not (lo * 0.999 <= p <= hi * 1.001)):
        q["high"] = q["low"] = None
    for k in ("high", "low", "open", "volume", "value"):
        if q.get(k) is not None and q[k] < 0:
            q[k] = None


# ─────────────────────────── 네트워크 조회 ───────────────────────────
HIST_COUNT = 340     # (메모리) 52주(250일) + 돌파 추적 90일이면 충분. 차트 탭은 따로 길게 받아요.


def fetch_history(code: str, count: int = HIST_COUNT) -> tuple[str | None, pd.DataFrame, str | None]:
    """(네이버 종목명, 일봉, 오류메시지)"""
    if MOCK:
        return None, slim(mock_history(code, count)), None
    error = None
    try:
        r = session.get(
            FCHART_URL,
            params={"symbol": code, "timeframe": "day", "count": count, "requestType": 0},
            timeout=8,
        )
        r.raise_for_status()
        name, df = parse_fchart(decode(r.content))
        if not df.empty:
            return name, apply_bar_fix(code, df), None
        error = "fchart 응답에 일봉이 없음"
    except requests.RequestException as exc:
        error = f"fchart 실패: {exc.__class__.__name__}"

    try:
        end = now_kst().date()
        start = end - timedelta(days=int(count * 1.6))
        r = session.get(
            SISEJSON_URL,
            params={
                "symbol": code,
                "requestType": 1,
                "startTime": start.strftime("%Y%m%d"),
                "endTime": end.strftime("%Y%m%d"),
                "timeframe": "day",
            },
            timeout=8,
        )
        r.raise_for_status()
        df = parse_sisejson(decode(r.content))
        if not df.empty:
            return None, apply_bar_fix(code, df), None
        error = (error or "") + " / siseJson 응답에 일봉이 없음"
    except requests.RequestException as exc:
        error = (error or "") + f" / siseJson 실패: {exc.__class__.__name__}"
    return None, empty_frame(), error


def normalize_yf(hist: pd.DataFrame) -> pd.DataFrame:
    """yfinance history() 결과 → 공통 일봉 형식(date, open, high, low, close, volume)."""
    if hist is None or hist.empty:
        return empty_frame()
    if isinstance(hist.columns, pd.MultiIndex):
        hist = hist.copy()
        hist.columns = [c[0] if c[0] in ("Open", "High", "Low", "Close", "Volume") else c[-1]
                        for c in hist.columns]
    idx = pd.DatetimeIndex(hist.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    df = pd.DataFrame({
        "date": idx.normalize(),
        "open": pd.to_numeric(hist.get("Open"), errors="coerce").values,
        "high": pd.to_numeric(hist.get("High"), errors="coerce").values,
        "low": pd.to_numeric(hist.get("Low"), errors="coerce").values,
        "close": pd.to_numeric(hist.get("Close"), errors="coerce").values,
        "volume": pd.to_numeric(hist.get("Volume"), errors="coerce").values,
    })
    df = df.dropna(subset=["close", "high", "low"])
    df = df[df["close"] > 0]
    return df.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)


def fetch_history_overseas(ticker: str, count: int = HIST_COUNT) -> tuple[str | None, pd.DataFrame, str | None]:
    """야후 파이낸스 일봉. (종목명은 확인하지 않으므로 None)"""
    if MOCK:
        return None, mock_history(ticker, count), None
    try:
        import yfinance as yf
    except ImportError:
        return None, empty_frame(), "yfinance가 설치되지 않음(requirements.txt 확인)"
    try:
        hist = yf.Ticker(ticker).history(period="26mo", interval="1d", auto_adjust=False)
    except Exception as exc:  # 야후 쪽 일시 오류·요청 제한
        return None, empty_frame(), f"야후 조회 실패: {exc.__class__.__name__}"
    df = normalize_yf(hist)
    return (None, df, None) if not df.empty else (None, df, "야후 응답에 일봉이 없음(티커 확인)")


# 시장 지표. kind: index(60일선 배지), fx·commodity(20일 변화율). scale: 표시 배율(100엔 기준 등)
INDEXES = [
    {"name": "코스피", "symbol": "KOSPI", "source": "naver", "kind": "index"},
    {"name": "코스닥", "symbol": "KOSDAQ", "source": "naver", "kind": "index"},
    {"name": "나스닥", "symbol": "^IXIC", "source": "yahoo", "kind": "index"},
    {"name": "니케이225", "symbol": "^N225", "source": "yahoo", "kind": "index"},
    {"name": "원/달러", "symbol": "USDKRW=X", "source": "yahoo", "kind": "fx"},
    {"name": "원/엔(100엔)", "symbol": "JPYKRW=X", "source": "yahoo", "kind": "fx", "scale": 100},
    {"name": "WTI 유가", "symbol": "CL=F", "source": "yahoo", "kind": "commodity", "unit": "$"},
    {"name": "브렌트 유가", "symbol": "BZ=F", "source": "yahoo", "kind": "commodity", "unit": "$"},
]


def _date_val_rows(node) -> list[tuple]:
    """JSON 어디에 있든 {날짜, 종가} 모양 항목을 모아요(네이버 응답 모양이 바뀌어도 버티게)."""
    out = []

    def walk(n):
        if isinstance(n, dict):
            dk = next((k for k in ("localTradedAt", "localDate", "bizdate", "tradeDate", "date", "dt") if n.get(k)), None)
            vk = next((k for k in ("closePrice", "close", "closeValue", "value", "nv", "rate") if n.get(k) not in (None, "")), None)
            if dk and vk:
                try:
                    d = pd.Timestamp(str(n[dk])[:10].replace(".", "-") if len(str(n[dk])) != 8 else str(n[dk])).normalize()
                    v = float(str(n[vk]).replace(",", ""))
                    out.append((d, v))
                except (ValueError, TypeError):
                    pass
            for x in n.values():
                walk(x)
        elif isinstance(n, list):
            for x in n:
                walk(x)
    walk(node)
    return out


def fetch_ktb10(days: int = 400) -> tuple[pd.DataFrame, str | None]:
    """국고채 10년 금리 일별(%) → (date, close). 네이버 모바일 API 두 곳 → 예전 네이버 금리 일별 시세 순서로 시도."""
    if MOCK:
        rng = random.Random(10)
        dates = pd.bdate_range(end=now_kst().date(), periods=days)
        v, rows = 3.0, []
        for d in dates:
            v = max(1.5, v + rng.gauss(0.002, 0.03))
            rows.append((d, round(v, 3)))
        return pd.DataFrame(rows, columns=["date", "close"]), None
    hdr = {**HEADERS, **JSON_HEADERS}
    urls = [
        lambda p: ("https://m.stock.naver.com/front-api/marketIndex/prices",
                   {"category": "bond", "reutersCode": "KR10YT=RR", "page": p, "pageSize": 60}),
        lambda p: ("https://api.stock.naver.com/marketindex/bond/KR10YT=RR/prices", {"page": p, "pageSize": 60}),
    ]
    errs = []
    for mk in urls:
        rows = []
        try:
            for p in range(1, 9):
                url, params = mk(p)
                r = requests.get(url, params=params, headers=hdr, timeout=8)
                r.raise_for_status()
                got = _date_val_rows(r.json())
                if not got:
                    break
                rows += got
                if len({d for d, _ in rows}) >= days * 0.7 or len(got) < 30:
                    break
        except (requests.RequestException, ValueError) as e:
            errs.append(type(e).__name__)
        if len(rows) >= 20:
            break
        rows = []
    if not rows:                     # 예전 네이버 금융 HTML(금리 일별 시세)
        try:
            for p in range(1, 30):
                r = requests.get("https://finance.naver.com/marketindex/interestDailyQuote.naver",
                                 params={"marketindexCd": "IRR_GOVT10Y", "page": p}, headers=HEADERS, timeout=8)
                got = re.findall(r"(\d{4}\.\d{2}\.\d{2})\s*</td>\s*<td[^>]*>\s*([\d.]+)", r.text)
                if not got:
                    break
                rows += [(pd.Timestamp(d.replace(".", "-")), float(v)) for d, v in got]
                if len(rows) >= days * 0.7:
                    break
        except (requests.RequestException, ValueError) as e:
            errs.append(type(e).__name__)
    if not rows:
        return pd.DataFrame(columns=["date", "close"]), "국고채 10년 금리를 받지 못했어요" + (f"({', '.join(errs)})" if errs else "")
    df = (pd.DataFrame(rows, columns=["date", "close"]).drop_duplicates("date").sort_values("date")
          .reset_index(drop=True))
    df = df[(df["close"] > 0) & (df["close"] < 20)]          # 금리(%)가 아닌 값이 섞이면 빼요
    return df.tail(days).reset_index(drop=True), None


def fetch_index_histories() -> dict[str, tuple[pd.DataFrame, str | None]]:
    """코스피·코스닥은 네이버 일봉(장중 갱신), 나머지는 야후 일봉(15분 안팎 지연)."""

    def one(idx):
        if idx["source"] == "naver":
            _, df, err = fetch_history(idx["symbol"], count=320)
        else:
            _, df, err = fetch_history_overseas(idx["symbol"])
        scale = idx.get("scale", 1)
        if scale != 1 and not df.empty:
            df = df.copy()
            df[["open", "high", "low", "close"]] = df[["open", "high", "low", "close"]] * scale
        return idx["symbol"], (df, err)

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(pool.map(one, INDEXES))


def index_summary(df: pd.DataFrame) -> dict | None:
    """현재 지수, 등락률, 60일선과의 거리."""
    if df is None or len(df) < 2:
        return None
    close = df["close"].astype(float)
    last, prev = float(close.iloc[-1]), float(close.iloc[-2])
    ma60 = float(close.tail(60).mean()) if len(close) >= 60 else None
    chg20 = (last / float(close.iloc[-21]) - 1) * 100 if len(close) > 21 else None
    return {
        "chg20": chg20,
        "last": last,
        "change": (last / prev - 1) * 100,
        "ma60": ma60,
        "above60": (last > ma60) if ma60 else None,
        "ma20": float(close.tail(20).mean()) if len(close) >= 20 else None,
        "above20": (last > float(close.tail(20).mean())) if len(close) >= 20 else None,
        "dist60": (last / ma60 - 1) * 100 if ma60 else None,
        "date": df["date"].iloc[-1],
    }


def _mt_prune() -> None:
    """(메모리 누수) yfinance가 병렬로 받을 때 쓰는 multitasking 라이브러리는 만든 스레드를 전부 config["TASKS"]에
    넣고 지우지 않아요(실제 서버에서 끝난 스레드 880여 개가 쌓여 있었음) → 끝난 스레드는 목록에서 빼요."""
    try:
        import multitasking
        tasks = multitasking.config.get("TASKS")
        if isinstance(tasks, list) and tasks:
            tasks[:] = [t for t in tasks if getattr(t, "is_alive", lambda: False)()]
    except Exception:
        pass


def _yf_batch(tickers, period: str, interval: str) -> dict[str, pd.DataFrame]:
    """야후 여러 종목을 한 번에 받아요(yfinance가 안에서 병렬로 받음). 못 받은 티커는 결과에서 빠져요."""
    tickers = list(tickers)
    if not tickers or MOCK:
        return {}
    try:
        import yfinance as yf
    except ImportError:
        return {}
    out: dict[str, pd.DataFrame] = {}
    for part in chunks(tickers, 60):
        try:
            raw = yf.download(part, period=period, interval=interval, group_by="ticker", auto_adjust=False,
                              threads=True, progress=False)
        except Exception:  # 야후 일시 오류·요청 제한 → 아래에서 하나씩 다시
            raw = None
        finally:
            _mt_prune()
        if raw is None or raw.empty:
            if not out:      # 첫 묶음부터 하나도 못 받으면 야후가 막힌 것 → 나머지 묶음도 두드리지 않아요
                break
            continue
        for t in part:
            if isinstance(raw.columns, pd.MultiIndex):
                if t not in raw.columns.get_level_values(0):
                    continue
                sub = raw[t]
            elif len(part) == 1:
                sub = raw
            else:
                continue
            df = normalize_yf(sub)
            if not df.empty:
                out[t] = df
    return out


def fetch_histories(codes, workers: int = 12) -> dict[str, tuple]:
    """국내·해외 섞인 코드 목록을 받아 각각 알맞은 곳에서 일봉을 가져옵니다.

    (속도) 국내는 12개씩 동시에, 해외는 야후에서 한 번에 받고 빠진 종목만 하나씩 다시 받아요.
    """
    codes = list(codes)
    kr = [c for c in codes if is_kr(c)]
    os_ = [c for c in codes if not is_kr(c)]
    out: dict[str, tuple] = {}
    if kr:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            out.update(zip(kr, pool.map(fetch_history, kr)))
        # 한꺼번에 많이 받으면 네이버가 잠깐 막아서 빈 종목이 생겨요 → 빠진 종목만 천천히 두 번 더 받아요
        for wait, w in ((2.0, 4), (5.0, 2)):
            miss = [c for c in kr if out.get(c) is None or out[c][1] is None or out[c][1].empty]
            if not miss or MOCK or len(miss) == len(kr) > 20:      # 전부 실패 = 네이버 장애 → 다시 받기는 다음 새로고침에
                break
            _time.sleep(wait)
            with ThreadPoolExecutor(max_workers=w) as pool:
                for c, res in zip(miss, pool.map(fetch_history, miss)):
                    if res[1] is not None and not res[1].empty:
                        out[c] = res
    if os_:
        got = _yf_batch(os_, "26mo", "1d")
        out.update({t: (None, df, None) for t, df in got.items()})
        rest = [t for t in os_ if t not in got]
        # 야후가 아예 안 될 때(하나도 못 받음) 종목마다 다시 두드리면 수 분씩 멈춰요 → 몇 개만 빠졌을 때만 하나씩 다시
        if rest and (got or len(rest) <= 10):
            with ThreadPoolExecutor(max_workers=4) as pool:
                out.update(zip(rest, pool.map(fetch_history_overseas, rest)))
    return {c: out.get(c) or (None, empty_frame(), "조회 실패") for c in codes}


def fetch_quotes(codes) -> tuple[dict[str, dict], str | None]:
    """({코드: 시세}, 오류메시지). 일부 실패해도 받은 만큼 돌려줍니다."""
    codes = [c for c in codes if is_kr(c)]
    if MOCK:
        return {c: mock_quote(c) for c in codes}, None
    out: dict[str, dict] = {}
    errors = []

    def one(part):
        try:
            r = session.get(POLLING_URL, params={"query": "SERVICE_ITEM:" + ",".join(part)}, timeout=8)
            r.raise_for_status()
            return parse_polling(decode(r.content)), None
        except (requests.RequestException, ValueError) as exc:
            return {}, exc.__class__.__name__

    # (속도) 500여 종목 = 40개씩 13번 요청. 예전엔 차례로 보내서 몇 초씩 걸렸는데 이제 동시에 보내요.
    # (2026.12.30) 전 종목(약 2,600 = 65번)은 16개씩 동시에 보내서 1~2초 안에 받아요.
    parts = list(chunks(codes, 40))
    with ThreadPoolExecutor(max_workers=16 if len(parts) > 20 else 8) as pool:
        for got, err in pool.map(one, parts):
            out.update(got)
            if err:
                errors.append(err)
    _verify_suspects(out)
    return out, ("실시간 시세 조회 실패: " + ", ".join(sorted(set(errors)))) if errors else None


def _verify_suspects(out: dict) -> None:
    """🔒 가격제한폭(±30%) 밖 시세는 다른 창구(일봉 차트)의 오늘 봉과 맞춰 봐요.
    같으면(상장 첫날·액면분할 등 진짜 큰 움직임) 그대로 쓰고, 다르면 잘못 받은 값이라 버려요(→ 확인된 일봉 종가를 써요)."""
    sus = [c for c, q in out.items() if q.get("suspect")]
    if not sus:
        return
    if len(sus) > 30:                   # 한꺼번에 많이 이상함 = 시세 창구 고장 → 전부 버려요
        for c in sus:
            out.pop(c, None)
        return
    today = now_kst().strftime("%Y%m%d")

    def check(c):
        try:
            _, h, _ = fetch_history(c, count=5)
            if h is not None and not h.empty:
                last = h.iloc[-1]
                d = pd.Timestamp(last["date"]).strftime("%Y%m%d")
                if d == today and abs(float(last["close"]) / out[c]["price"] - 1) < 0.005:
                    return c, True
        except Exception:  # noqa: BLE001
            pass
        return c, False

    with ThreadPoolExecutor(max_workers=6) as pool:
        for c, ok in pool.map(check, sus):
            if ok:
                out[c].pop("suspect", None)
                out[c]["verified"] = "일봉과 맞춰 봄"
            else:
                out.pop(c, None)


# ─────────────────────────── 지표 계산 ───────────────────────────
def _arrays(hist: pd.DataFrame):
    """일봉 DataFrame → (날짜 datetime64[D], 고가, 저가, 종가) numpy 배열. 계산은 전부 이 배열로 해서 빨라요."""
    d = hist["date"].values.astype("datetime64[D]")
    c = hist["close"].to_numpy(dtype=float)
    h, l = hist["high"].to_numpy(dtype=float), hist["low"].to_numpy(dtype=float)
    if not ((h > 0).all() and (l > 0).all()):        # 서버에 예전에 받아 둔 일봉에도 0이 섞여 있을 수 있어요
        h = np.where(h > 0, h, c)
        l = np.where(l > 0, l, c)
    return d, h, l, c


def _memo_of(hist) -> dict:
    """일봉 표에 붙여 두는 계산 기억(표가 사라지면 같이 사라져요 — 따로 창고를 두면 옛 표가 메모리에 쌓여요)."""
    m = hist.__dict__.get("_vh_memo")
    if m is None or m.get("n") != len(hist):
        m = {"n": len(hist)}
        object.__setattr__(hist, "_vh_memo", m)
    return m


def _hist_arrays(hist: pd.DataFrame) -> dict:
    """(속도 2026.12.30) 일봉 표 → 넘파이 배열(날짜·시가·고가·저가·종가·거래량)을 표마다 한 번만 꺼내 기억해요.
    전 종목(약 2,700)을 30초마다 다시 계산할 때 표에서 열을 꺼내는 데만 0.3초가 들었어요. 값은 _arrays와 똑같고 읽기 전용이에요."""
    m = _memo_of(hist)
    out = m.get("arr")
    if out is not None:
        return out
    d, h, l, c = _arrays(hist)
    n = len(hist)
    v = hist["volume"].to_numpy(dtype=float) if "volume" in hist else np.full(n, np.nan)
    o = hist["open"].to_numpy(dtype=float) if "open" in hist else None
    for x in (d, h, l, c, v, o):
        if x is not None:
            try:
                x.flags.writeable = False          # 누가 실수로 고쳐 쓰면 바로 오류가 나게(기억한 값이 바뀌지 않게)
            except ValueError:
                pass
    out = m["arr"] = {"d": d, "h": h, "l": l, "c": c, "v": v, "o": o}
    return out


def _prior_cached(hist, dts: np.ndarray, high: np.ndarray, minp: int) -> np.ndarray:
    """직전 달력 52주 최고가 배열(_rolling_prior_max_cal)을 일봉 표마다 기억해요.
    prior[t]는 t 이전 날들의 고가만 써서, 오늘 봉(마지막)이 실시간 시세로 바뀌거나 하나 붙어도 앞부분 값은 똑같아요
    → (minp, 배열 길이, 마지막 날짜)가 같으면 다시 계산하지 않아요(마지막 날의 prior도 그 전 고가로만 정해져요)."""
    m = _memo_of(hist)
    key = ("prior", int(minp), len(high), str(dts[-1]) if len(dts) else "")
    pr = m.get(key)
    if pr is None:
        pr = _rolling_prior_max_cal(dts, high, minp)
        try:
            pr.flags.writeable = False
        except ValueError:
            pass
        m[key] = pr
    return pr


def compute_metrics(hist: pd.DataFrame, quote: dict | None, today: date | None = None, bo_mode: str = "line",
                    monthly: pd.DataFrame | None = None, official: dict | None = None) -> dict:
    """현재가·등락률·52주 최고/최저·괴리율·신고가 경과일·정배열 여부.

    (속도) 600종목을 30초마다 다시 계산하므로 pandas 대신 numpy 배열로 계산해요. 결과는 예전과 같아요.
    """
    today = today or now_kst().date()
    res = {
        "price": None, "prev": None, "change": None, "high52": None, "low52": None,
        "gap": None, "to_high": None, "pos": None, "days_since_high": None,
        "aligned": None, "above60": None, "source": None,
        "nh_cnt20": None, "nh_cnt60": None, "nh_streak": None, "day_open": None, "day_high": None, "day_low": None,
        "high52_calc": None, "low52_calc": None, "h52_diff": None, "h52_fixed": False, "h52_src": None,
        "atr_pct": None, "ret_1m": None, "ret_3m": None, "ret_6m": None, "rs_raw": None,
        **{k: None for k in BO_KEYS},
        **{k: None for k in NH_KEYS},
        **{k: None for k in EXTRA_KEYS},
    }
    if hist is None or hist.empty:
        return res

    A = _hist_arrays(hist)
    dts, highs, lows, closes0, vols = A["d"], A["h"], A["l"], A["c"], A["v"]
    today64 = np.datetime64(today, "D")
    last_is_today = dts[-1] == today64

    if quote and quote.get("suspect") and len(closes0) >= 2:
        quote = None          # 🔒 ±30%를 넘는 시세(상장 첫날 아님) = 잘못 받은 값 → 확인된 일봉 종가를 써요
    if quote and quote.get("price"):
        price = float(quote["price"])
        prev = quote.get("prev")
        if not prev:
            prev = closes0[-2] if (last_is_today and len(closes0) > 1) else closes0[-1]
        source = "실시간"
    else:
        price = float(closes0[-1])
        prev = closes0[-2] if len(closes0) > 1 else None
        source = "일봉"
    if prev is not None:
        prev = float(prev)

    # 52주 창은 '지금 세션' 기준(주말·휴장일엔 마지막 거래일 기준) — 🏁 신고가 후보(win52_start)·네이버 공식값과 같게.
    # 예전엔 달력 오늘 기준이라 토·일에 1년 전 그 주 봉이 빠져 공식 52주 최고가와 어긋났어요(원익홀딩스 1/2: 48,150 vs 50,200).
    anchor64 = today64
    if not last_is_today:
        try:
            anchor64 = min(today64, np.datetime64(last_session_day(today), "D"))
        except Exception:  # noqa: BLE001
            anchor64 = today64
    wmask = dts >= anchor64 - np.timedelta64(364, "D")
    if not wmask.any():
        wmask = np.zeros(len(dts), dtype=bool)
        wmask[-250:] = True
    w_d, w_hi, w_lo = dts[wmask], highs[wmask], lows[wmask]
    hi_i = int(np.nanargmax(w_hi))
    high52 = float(w_hi[hi_i])
    days_since = int((w_d > w_d[hi_i]).sum())
    low52 = float(np.nanmin(w_lo))

    q_high = quote.get("high") if quote else None
    q_low = quote.get("low") if quote else None
    if q_high and q_high > high52:
        high52, days_since = float(q_high), 0
    if price > high52:
        high52, days_since = price, 0
    if q_low and q_low < low52:
        low52 = float(q_low)
    low52 = min(low52, price)

    # 네이버 공식 52주 최고·최저와 대조. 차이가 H52_TOL%를 넘으면 공식값으로 고치고 표시해 둬요.
    high52_calc, low52_calc = high52, low52
    h52_diff, h52_fixed, h52_src = None, False, "일봉 계산"
    off_hi = (official or {}).get("high52")
    off_lo = (official or {}).get("low52")
    if off_hi:
        live_hi = max([float(x) for x in (q_high, price) if x] or [0.0])
        final_hi = max(float(off_hi), live_hi)      # 공식값이 늦게 바뀌는 장중 신고가는 실시간 값이 우선
        h52_diff = (high52_calc / final_hi - 1) * 100
        # (2026.10.28) 네이버 공식 52주 값은 KRX·NXT 일봉 어디에도 없는 가격일 때가 많아요(117종목, 최대 +20%:
        # 삼성SDI 공식 820,000 vs 일봉·다음 723,000). 일봉에 같은 값(0.3% 안) 고가가 실제로 있을 때만 공식값을 써요(1.5%로 두면 삼성전자 380,000처럼 1%대 어긋난 값이 들어왔어요).
        backed_hi = live_hi >= final_hi or bool(np.any(np.abs(w_hi[np.isfinite(w_hi)] / final_hi - 1) * 100 <= H52_TOL))
        if abs(h52_diff) > H52_TOL and not backed_hi:
            h52_src = f"일봉 계산(네이버 공식 {final_hi:,.0f}은 일봉에 없음)"
        elif abs(h52_diff) > H52_TOL:
            h52_fixed, h52_src = True, "네이버 공식(교정)"
            high52 = final_hi
            if live_hi >= final_hi:
                days_since = 0
            else:
                near = np.where(np.abs(w_hi / final_hi - 1) * 100 <= H52_TOL)[0]
                days_since = int((w_d > w_d[near[-1]]).sum()) if len(near) else None
        else:
            h52_src = "네이버 공식과 일치"
    if off_lo:
        live_lo = min([float(x) for x in (q_low, price) if x] or [float(off_lo)])
        final_lo = min(float(off_lo), live_lo)
        backed_lo = live_lo <= final_lo or bool(np.any(np.abs(w_lo[np.isfinite(w_lo)] / final_lo - 1) * 100 <= H52_TOL))
        if abs(low52_calc / final_lo - 1) * 100 > H52_TOL and backed_lo:
            low52 = final_lo
            h52_fixed = True
            if h52_src != "네이버 공식(교정)":
                h52_src = "네이버 공식(최저가 교정)"

    # 현재가·장중 고가를 오늘 일봉에 반영한 사본으로 정배열·ATR·수익률·돌파 유지를 계산해요.
    cc, hh, ll = closes0.copy(), highs.copy(), lows.copy()
    if last_is_today:
        cc[-1] = price
        if q_high:
            hh[-1] = max(hh[-1], float(q_high))
        if q_low:
            ll[-1] = min(ll[-1], float(q_low))
    aligned = None
    above60 = bool(price > float(cc[-60:].mean())) if len(cc) >= 60 else None   # 60일선 위 종목 비율(시장 카드)용
    if len(cc) >= 120:
        ma20, ma60, ma120 = (float(cc[-n:].mean()) for n in (20, 60, 120))
        aligned = bool(price > ma20 > ma60 > ma120)

    res.update(
        price=price,
        prev=prev,
        change=(price / prev - 1) * 100 if prev else None,
        high52=high52,
        low52=low52,
        gap=(price / high52 - 1) * 100,
        to_high=(high52 / price - 1) * 100,
        pos=((price - low52) / (high52 - low52) * 100) if high52 > low52 else 100.0,
        days_since_high=days_since,
        aligned=aligned,
        above60=above60,
        source=source,
        high52_calc=high52_calc,
        low52_calc=low52_calc,
        h52_diff=h52_diff,
        h52_fixed=h52_fixed,
        h52_src=h52_src,
    )

    res["atr_pct"] = _atr_np(hh, ll, cc, ATR_DAYS)
    # 신고가 갱신 흐름: 최근 20·60거래일 중 장중 고가가 직전 52주(250일) 최고가를 넘은 날 수, 최근부터 끊기지 않은 갱신 일수
    if len(hh) >= 120:
        prior = _prior_cached(hist, dts, hh, min(200, len(hh) - 20))         # 직전 달력 52주(오늘 봉은 안 써서 기억해 둔 값 그대로)
        hit = np.nan_to_num(hh > prior, nan=0).astype(bool) & ~np.isnan(prior)
        res["nh_cnt20"], res["nh_cnt60"] = int(hit[-20:].sum()), int(hit[-60:].sum())
        k = 0
        for v in hit[::-1]:
            if not v:
                break
            k += 1
        res["nh_streak"] = k
    # 오늘(마지막 거래일) 봉: 미니 캔들용
    try:
        o = (quote or {}).get("open") if last_is_today else None
        o = o or (float(A["o"][-1]) if A["o"] is not None and last_is_today else None)
        res.update(day_open=float(o) if o else None, day_high=float(hh[-1]), day_low=float(ll[-1]))
    except (TypeError, ValueError):
        pass
    rets = {}
    for key, n in (("ret_1m", 21), ("ret_3m", 63), ("ret_6m", 126), ("ret_9m", 189), ("ret_12m", 250)):
        rets[key] = (price / float(cc[-1 - n]) - 1) * 100 if len(cc) > n else None
    res.update(ret_1m=rets["ret_1m"], ret_3m=rets["ret_3m"], ret_6m=rets["ret_6m"], ret_12m=rets["ret_12m"])
    res["rs_raw"] = rs_raw_score(rets)
    bd, bh, bc = dts, hh, cc
    if not last_is_today and quote and quote.get("price"):
        # (12/11 점검) 일봉에 오늘 봉이 아직 없을 때(아침 묶음·일봉 갱신 전 30분) 돌파 판정이 어제 봉으로 돼서
        # 오늘 52주 최고가를 넘은 종목이 '찍고 밀림'으로 보였어요 → 지금 세션 봉을 붙인 배열로 판정해요
        try:
            op_ = A["o"] if A["o"] is not None else closes0
            sd, _so, sh, _sl, sc, _sv = _session_arrays(dts, op_, highs, lows, closes0, vols, quote, today)
            if len(sd) == len(dts) + 1 or (len(sd) == len(dts) and sc[-1] != closes0[-1]):
                bd, bh, bc = sd, sh, sc
        except Exception:  # noqa: BLE001
            pass
    n_bo = len(bc)
    res.update(_breakout_np(bd, bh, bc, bo_mode,
                            prior=_prior_cached(hist, bd, bh, 200 if n_bo >= 250 + 20 else 60) if n_bo >= 60 else None))
    res.update(_newhigh_np(dts, hh, _monthly_arrays(monthly)))
    vv = vols.copy()
    q_vol = quote.get("volume") if quote else None
    if last_is_today and q_vol and not (vv[-1] >= q_vol):
        vv[-1] = float(q_vol)                          # 일봉(30분마다)보다 실시간 누적 거래량이 더 최신
    # (속도) ADX는 일봉이 바뀔 때만 다시 계산해요(장중 몇 분 사이엔 거의 안 변해요)
    # (메모리) 일봉 표 자체를 붙잡지 않고 '길이·마지막 날짜·마지막 종가'로만 같은 일봉인지 확인해요.
    # 예전엔 표를 붙잡아 둬서 새로 받을 때마다 옛 표가 메모리에 쌓였어요(리소스 초과 원인).
    key = id(hist)
    sig = (len(hh), str(dts[-1]) if len(dts) else "", float(cc[-2]) if len(cc) > 1 else 0.0)
    hit = _ADX_CACHE.get(key)
    if hit is not None and hit[0] == sig:
        adx = hit[1]
    else:
        adx = _adx(hh, ll, cc)
        if len(_ADX_CACHE) > 4000:
            _ADX_CACHE.clear()
        _ADX_CACHE[key] = (sig, adx)
    res.update(_extras(dts, hh, ll, cc, vv, price, res.get("bo_date") if res.get("bo_status") == "유지" else None,
                       last_is_today, adx=adx))
    return res


_ADX_CACHE: dict = {}


# ─────────────────────────── 매수 후보 판정용 추가 지표 ───────────────────────────
EXTRA_KEYS = ("ma20", "dist_ma20", "adx", "bo_vol_ratio", "bo_dcr", "htf", "ma5", "ma50", "ma5_vs_50", "tv20",
              "vol_today", "dcr_today", "tv5", "tvp20")


def _wilder(x: np.ndarray, n: int) -> np.ndarray:
    """와일더 평활(첫 값 = 처음 n개 평균, 이후 (앞값×(n-1)+새값)/n). 판다스 ewm으로 한 번에 계산해요."""
    seed = np.concatenate([[x[:n].mean()], x[n:]])
    return pd.Series(seed).ewm(alpha=1 / n, adjust=False).mean().to_numpy()


def _adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int = 14) -> float | None:
    """ADX(14), 와일더 방식. 20 미만 = 추세 약함/횡보, 20~40 = 추세, 40 이상 = 강한 추세.
    (속도) 예전 파이썬 반복문과 같은 값을 넘파이·판다스로 한 번에 계산해요."""
    m = len(close)
    if m < 2 * n + 1:
        return None
    h, l, c = (np.asarray(x, dtype=float) for x in (high, low, close))
    up, dn = h[1:] - h[:-1], l[:-1] - l[1:]
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = np.maximum(h[1:], c[:-1]) - np.minimum(l[1:], c[:-1])
    if not (np.isfinite(tr).all() and np.isfinite(pdm).all() and np.isfinite(mdm).all()):
        tr, pdm, mdm = np.nan_to_num(tr), np.nan_to_num(pdm), np.nan_to_num(mdm)
    s_tr, s_p, s_m = _wilder(tr, n), _wilder(pdm, n), _wilder(mdm, n)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi, mdi = 100 * s_p / s_tr, 100 * s_m / s_tr
        dx = np.where((s_tr > 0) & ((pdi + mdi) > 0), 100 * np.abs(pdi - mdi) / (pdi + mdi), 0.0)
    if len(dx) < n:
        return None
    return float(_wilder(dx, n)[-1])


def _extras(dts, high, low, close, vol, price: float, bo_date, last_is_today: bool = False, adx="calc") -> dict:
    """20일선 이격, ADX, 돌파일 거래량 배수(직전 50일 평균 대비)·종가 위치(DCR), HTF 여부,
    끌고 가기 점검용 5일선·50일선, 주도주 판정용 20일 평균 거래대금(원)."""
    out = {k: None for k in EXTRA_KEYS}
    n = len(close)
    if n >= 50:
        ma5, ma50 = float(close[-5:].mean()), float(close[-50:].mean())
        out.update(ma5=ma5, ma50=ma50, ma5_vs_50=(ma5 / ma50 - 1) * 100 if ma50 else None)
    # 거래대금 = 종가 × 거래량. 오늘 장중 봉은 덜 쌓였으니 빼고 직전 20거래일 평균
    end = n - 1 if last_is_today else n
    tv = close[max(0, end - 20):end] * vol[max(0, end - 20):end]
    tv = tv[np.isfinite(tv)]
    out["tv20"] = float(tv.mean()) if len(tv) >= 10 else None
    # 돈의 방향: 최근 5거래일 평균 거래대금 vs 그 전 20거래일 평균(오늘 장중 봉은 빼요)
    tv_all = close[:end] * vol[:end]
    if len(tv_all) >= 25:
        a5, p20 = tv_all[-5:], tv_all[-25:-5]
        a5, p20 = a5[np.isfinite(a5)], p20[np.isfinite(p20)]
        out["tv5"] = float(a5.mean()) if len(a5) >= 3 else None
        out["tvp20"] = float(p20.mean()) if len(p20) >= 10 else None
    # 오늘(마지막) 봉: 거래량 배수(직전 50일 평균 대비)·종가 위치(DCR)
    if n >= 21:
        base = vol[max(0, n - 51):n - 1]
        base = base[np.isfinite(base)]
        if len(base) >= 20 and base.mean() > 0 and np.isfinite(vol[-1]):
            out["vol_today"] = float(vol[-1] / base.mean())
        rng = high[-1] - low[-1]
        out["dcr_today"] = float((close[-1] - low[-1]) / rng * 100) if rng > 0 else 100.0
    if n >= 20:
        ma20 = float(close[-20:].mean())
        out["ma20"] = ma20
        out["dist_ma20"] = (price / ma20 - 1) * 100 if ma20 else None
    out["adx"] = _adx(high, low, close) if adx == "calc" else adx
    if bo_date is not None:
        idx = np.nonzero(dts == np.datetime64(bo_date, "D"))[0]
        if len(idx):
            t = int(idx[0])
            base = vol[max(0, t - 50):t]
            base = base[~np.isnan(base)]
            if len(base) >= 20 and base.mean() > 0 and vol[t] == vol[t]:
                out["bo_vol_ratio"] = float(vol[t] / base.mean())
            rng = high[t] - low[t]
            out["bo_dcr"] = float((close[t] - low[t]) / rng * 100) if rng > 0 else 100.0
    # HTF: 최근 60거래일 안에, 그 전 40거래일 최저가 대비 종가가 100% 넘게 오른 적이 있으면
    if n >= 60:
        # 판다스 rolling(40, min_periods=20).min().shift(1)과 같은 값을 마지막 60일만 넘파이로(종목마다 0.1ms 안쪽)
        pad = np.concatenate([np.full(40, np.nan), np.asarray(low, dtype=float)])
        W = np.lib.stride_tricks.sliding_window_view(pad, 40)[n - 60:n]          # 행 t = low[t-40 … t-1]
        ok = ~np.isnan(W)
        lows_min = np.where(ok.sum(axis=1) >= 20, np.where(ok, W, np.inf).min(axis=1), np.nan)
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = close[-60:] / lows_min
        out["htf"] = bool(np.nanmax(ratio) >= 2.0) if np.isfinite(ratio).any() else False
    return out


# ─────────────────────────── RS · ATR · 신고가 돌파 유지 ───────────────────────────
ATR_DAYS = 20          # 20거래일 ATR
BO_KEYS = ("bo_date", "bo_level", "bo_days", "bo_status", "bo_vs", "bo_break_date", "bo_held", "bo_history", "bo_nth")
BO_MODES = {
    "line": "돌파선(직전 52주 최고가)",
    "close": "첫 신고가일 종가",
}


def _atr_np(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int = ATR_DAYS) -> float | None:
    if len(close) < n + 1:
        return None
    prev = np.empty_like(close)
    prev[0] = np.nan
    prev[1:] = close[:-1]
    tr = np.fmax(high, prev) - np.fmin(low, prev)      # fmax/fmin은 빈 값(NaN)을 건너뛰어요
    atr = np.nanmean(tr[-n:])
    last = close[-1]
    return float(atr / last * 100) if last else None


def atr_pct(h: pd.DataFrame, n: int = ATR_DAYS) -> float | None:
    """최근 n거래일 평균 진폭(ATR)을 현재가 대비 %로. 진폭 = max(고가, 전일종가) − min(저가, 전일종가)."""
    return _atr_np(h["high"].to_numpy(dtype=float), h["low"].to_numpy(dtype=float),
                   h["close"].to_numpy(dtype=float), n)


def rs_raw_score(rets: dict) -> float | None:
    """종합 RS 원점수. 오닐(IBD) 방식: 최근 3개월 가중 2배 + 6·9·12개월.
    분기 수익률 기준 = 0.4×3M + 0.2×6M + 0.2×9M + 0.2×12M. 1년이 안 된 종목은 있는 기간만으로 가중치를 나눠요."""
    parts = [(0.4, rets.get("ret_3m")), (0.2, rets.get("ret_6m")), (0.2, rets.get("ret_9m")), (0.2, rets.get("ret_12m"))]
    parts = [(w, r) for w, r in parts if r is not None]
    if not parts:
        return None
    wsum = sum(w for w, _ in parts)
    return sum(w * r for w, r in parts) / wsum


def add_rs_ranks(df: pd.DataFrame) -> pd.DataFrame:
    """RS 점수(1~99). 국내는 보드의 국내 종목끼리, 해외는 해외 종목끼리 수익률 순위를 백분위로 바꿔요."""
    df = df.copy()
    kr = df["code"].map(is_kr)
    for col, raw in (("rs", "rs_raw"), ("rs_1m", "ret_1m"), ("rs_3m", "ret_3m"), ("rs_6m", "ret_6m"), ("rs_12m", "ret_12m")):
        if raw not in df:
            df[col] = np.nan
            continue
        df[col] = None
        for mask in (kr, ~kr):
            vals = pd.to_numeric(df.loc[mask, raw], errors="coerce")
            if vals.notna().sum() >= 2:
                pct = vals.rank(pct=True, method="average")
                df.loc[mask, col] = (pct * 98 + 1).round().where(vals.notna())
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _rolling_prior_max(high: np.ndarray, lookback: int, minp: int) -> np.ndarray:
    """prior[t] = t 이전 lookback거래일 고가의 최고값(값이 minp개 미만이면 NaN). pandas rolling과 같은 결과.

    (속도 2026.11.12) 시세가 바뀔 때마다 보드 전 종목 × 2번 불려서 pandas Series를 만들지 않고 numpy 창(window)으로
    계산해요 — 결과는 pandas shift(1).rolling(lookback, min_periods=minp).max()와 똑같고 2~3배 빨라요."""
    high = np.asarray(high, dtype=float)
    n = len(high)
    if n == 0:
        return np.full(0, np.nan)
    x = np.empty(n)
    x[0] = np.nan
    x[1:] = high[:-1]
    ok = ~np.isnan(x)
    pad = np.concatenate([np.full(lookback - 1, -np.inf), np.where(ok, x, -np.inf)])
    m = np.lib.stride_tricks.sliding_window_view(pad, lookback).max(axis=1)
    c = np.concatenate([[0], np.cumsum(ok)])
    cnt = c[1:] - c[np.maximum(0, np.arange(1, n + 1) - lookback)]
    return np.where(cnt >= max(int(minp), 1), m, np.nan)


def _rolling_prior_max_cal(dts, high: np.ndarray, minp: int = 1) -> np.ndarray:
    """prior[t] = t 이전 '달력 52주'(d[t]−364일 ~ 전날) 고가의 최고값. 값이 minp개 미만이면 NaN.
    250봉 고정창(_rolling_prior_max)은 1년+1주를 봐서 네이버·🏔️ 탭과 52주 고가가 달랐어요(예: 알테오젠).
    희소 표(sparse table)로 한 번에 계산해서 빨라요. 날짜를 못 읽으면 예전 250봉 방식으로 돌아가요."""
    a = np.asarray(high, dtype=float)
    n = len(a)
    try:
        dd = np.asarray(dts).astype("datetime64[D]")
        if len(dd) != n:
            raise ValueError
    except Exception:  # noqa: BLE001
        return _rolling_prior_max(a, 250, minp)
    if n == 0:
        return np.full(0, np.nan)
    lo = np.searchsorted(dd, dd - np.timedelta64(364, "D"))      # 창 시작(포함)
    hi = np.arange(n)                                             # 창 끝(제외) = 그날 전까지
    fin = np.isfinite(a)
    cnt = np.concatenate([[0], np.cumsum(fin)])
    m = np.where(fin, a, -np.inf)
    table = [m]
    k = 1
    while (1 << k) <= n:
        prev = table[-1]
        half = 1 << (k - 1)
        table.append(np.maximum(prev[:-half], prev[half:]))
        k += 1
    out = np.full(n, np.nan)
    length = hi - lo
    ok = (length > 0) & ((cnt[hi] - cnt[lo]) >= max(1, minp))
    if ok.any():
        L = length[ok]
        kk = np.floor(np.log2(L)).astype(int)
        l0, h0 = lo[ok], hi[ok]
        res = np.empty(len(L))
        for lev in np.unique(kk):
            sel = kk == lev
            t = table[lev]
            res[sel] = np.maximum(t[l0[sel]], t[h0[sel] - (1 << lev)])
        res[~np.isfinite(res)] = np.nan
        out[ok] = res
    return out


def _breakout_np(dts: np.ndarray, high: np.ndarray, close: np.ndarray, mode: str = "line",
                 lookback: int = 250, prior=None) -> dict:
    out = {k: None for k in BO_KEYS}
    n = len(close)
    if n < 60:
        return out
    minp = 200 if n >= lookback + 20 else 60
    prior = (_rolling_prior_max_cal(dts, high, minp) if prior is None else prior).tolist()      # 직전 52주 = 달력 1년
    cl = close.tolist()

    runs = []          # 유지 구간: 돌파일, 돌파선, 이탈일
    cur = None
    for t in range(n):
        if cur is not None:
            if cl[t] < cur["level"]:
                cur["broken"] = t
                runs.append(cur)
                cur = None
            continue
        p = prior[t]
        if p == p and cl[t] > p:                       # 종가로 직전 52주 최고가 돌파
            cur = {"start": t, "level": float(p), "broken": None}
    if cur is not None:
        runs.append(cur)

    def day(i):
        return dts[i].astype(object)                   # datetime64[D] → datetime.date

    last = n - 1
    hist_rows = [{
        "돌파일": day(r["start"]),
        "돌파한 직전 52주 최고가": r["level"],
        "유지": f"{(last - r['start'] + 1) if r['broken'] is None else (r['broken'] - r['start'])}일",
        "이탈일": "-" if r["broken"] is None else day(r["broken"]),
    } for r in runs[-6:]][::-1]

    if cur is not None:                                   # 지금 유지 중
        # 몇 번째 돌파인지: 지금 돌파 전 250거래일(52주) 안에 다른 돌파(유지 구간)가 있었으면 2번째 이상
        out["bo_nth"] = 1 + sum(1 for r in runs[:-1] if r["start"] >= cur["start"] - lookback)
        out.update(
            bo_status="유지", bo_level=cur["level"], bo_date=day(cur["start"]),
            bo_days=last - cur["start"] + 1, bo_held=last - cur["start"] + 1,
            bo_vs=(cl[-1] / cur["level"] - 1) * 100 if cur["level"] else None,
        )
    else:                                                 # 지금의 52주 최고가 아래
        w0 = win52_start(dts, n, lookback) if n > 1 else 0     # 오늘 포함 달력 52주
        win = high[w0:]
        ref = float(win[int(np.nanargmax(win))])
        same = np.nonzero(win >= ref)[0]                  # 같은 최고가가 여러 번이면 가장 최근 날
        peak_i = int(same[-1]) + w0 if len(same) else int(np.nanargmax(win)) + w0
        above = np.nonzero(close[peak_i:] >= ref)[0]
        first_below = (int(above[-1]) + peak_i + 1) if len(above) else peak_i
        out.update(
            bo_status="이탈", bo_level=ref, bo_date=day(peak_i),
            bo_days=max(1, last - first_below + 1),
            bo_vs=(cl[-1] / ref - 1) * 100 if ref else None,
            bo_break_date=day(min(first_below, last)),
            bo_held=(runs[-1]["broken"] - runs[-1]["start"]) if runs and runs[-1]["broken"] is not None else None,
        )
    out["bo_history"] = hist_rows
    return out


def breakout_hold(h: pd.DataFrame, mode: str = "line", lookback: int = 250) -> dict:
    """직전 52주 최고가를 기준으로 '유지' 또는 '이탈'이 며칠째인지.

    - 유지: 종가가 직전 52주 최고가(그날 이전 250거래일 최고가)를 넘어선 날(돌파일)을 1일째로,
      그 뒤 종가가 한 번도 그 가격 아래로 내려가지 않은 거래일 수. 기준가 = 돌파한 직전 52주 최고가
    - 이탈: 유지 중이 아니면 기준가 = 지금의 52주 최고가. 그 가격 위에서 마감한 마지막 날 다음 날
      (위에서 마감한 적이 없으면 최고가를 찍은 날)을 1일째로 센 거래일 수
    """
    if h is None or len(h) < 60:
        return {k: None for k in BO_KEYS}
    return _breakout_np(h["date"].values.astype("datetime64[D]"), h["high"].to_numpy(dtype=float),
                        h["close"].to_numpy(dtype=float), mode, lookback)


def normalize_name(name: str | None) -> str:
    return re.sub(r"[\s()㈜·.&-]", "", name or "").lower()


def name_matches(expected: str, naver_name: str | None) -> bool | None:
    if not naver_name:
        return None
    a, b = normalize_name(expected), normalize_name(naver_name)
    return a in b or b in a


# ─────────────────────────── 시가총액 ───────────────────────────
MARKET_SUM_URL = "https://finance.naver.com/sise/sise_market_sum.naver"
ITEM_MAIN_URL = "https://finance.naver.com/item/main.naver"
FX_TICKERS = {"USD": "USDKRW=X", "JPY": "JPYKRW=X", "EUR": "EURKRW=X", "AUD": "AUDKRW=X",
              "GBP": "GBPKRW=X", "HKD": "HKDKRW=X", "TWD": "TWDKRW=X", "CNY": "CNYKRW=X", "CHF": "CHFKRW=X"}


def _strip_tags(html_text: str) -> str:
    return re.sub(r"<[^>]+>", "", html_text).replace("&nbsp;", " ").strip()


def parse_market_sum(text: str) -> tuple[dict[str, int], int]:
    """네이버 시가총액 순위 페이지 → ({코드: 상장주식수}, 마지막 페이지 번호)."""
    last = re.search(r'class="pgRR".*?page=(\d+)', text, re.S)
    last_page = int(last.group(1)) if last else 1
    table = re.search(r'<table[^>]*class="type_2"[^>]*>(.*?)</table>', text, re.S)
    if table:
        text = table.group(1)
    header = [_strip_tags(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", text, re.S)]
    idx = next((i for i, h in enumerate(header) if "상장주식수" in h), None)
    if idx is None:
        return {}, last_page
    out: dict[str, int] = {}
    for row in re.split(r"<tr[\s>]", text):
        m = re.search(r"code=(\d{6})", row)
        if not m:
            continue
        tds = [_strip_tags(t) for t in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(tds) <= idx:
            continue
        shares = to_num(tds[idx])
        if shares:
            out[m.group(1)] = int(shares * 1000)  # 표 단위: 천주
    return out, last_page


def _market_sum_page(sosok: int, page: int) -> tuple[dict[str, int], int]:
    try:
        r = session.get(MARKET_SUM_URL, params={"sosok": sosok, "page": page}, timeout=8)
        r.raise_for_status()
        return parse_market_sum(decode(r.content))
    except requests.RequestException:
        return {}, 1


def _shares_from_item_page(code: str) -> int | None:
    """종목 메인 페이지의 '상장주식수' (순위 페이지에 없을 때만 사용)."""
    try:
        r = session.get(ITEM_MAIN_URL, params={"code": code}, timeout=8)
        r.raise_for_status()
        m = re.search(r"상장주식수[\s\S]{0,300}?<em[^>]*>\s*([\d,]{4,})\s*</em>", decode(r.content))
        return int(m.group(1).replace(",", "")) if m else None
    except requests.RequestException:
        return None


NAVER_MOBILE = "https://m.stock.naver.com/api/stock"
SEC_HEADERS = {
    "User-Agent": os.environ.get("SEC_CONTACT", "ValueChainBoard personal-research contact@example.com"),
    "Accept-Encoding": "gzip, deflate",
}
ADR_RATIO = {"TSM": 5.0, "NGG": 5.0, "LI": 2.0, "NTES": 5.0}  # 미국 ADR 1주 = 원주 N주. 원주 수를 ADR 수로 환산


def parse_korean_amount(text: str | None) -> float | None:
    """'472조 7,478억' / '8,718억' → 원."""
    if not text:
        return None
    jo = re.search(r"([\d,.]+)\s*조", text)
    eok = re.search(r"([\d,.]+)\s*억", text)
    total = (to_num(jo.group(1)) or 0) * 1e12 if jo else 0.0
    total += (to_num(eok.group(1)) or 0) * 1e8 if eok else 0.0
    return total or None


def _naver_mobile_shares(code: str) -> int | None:
    """네이버 모바일 API의 시가총액 ÷ 종가로 상장주식수를 역산 (순위표·종목페이지 실패 시)."""
    try:
        info = session.get(f"{NAVER_MOBILE}/{code}/integration", timeout=8).json()
        mv = next((i.get("value") for i in info.get("totalInfos", []) if i.get("code") == "marketValue"), None)
        cap = parse_korean_amount(mv)
        basic = session.get(f"{NAVER_MOBILE}/{code}/basic", timeout=8).json()
        price = to_num(basic.get("closePrice"))
        return int(round(cap / price)) if cap and price else None
    except (requests.RequestException, ValueError, AttributeError):
        return None


def _detail_api_shares(code: str) -> int | None:
    """stock.naver.com 종목 상세 API의 상장주식수(listedStockCnt). 2026년 9월 개편 뒤 가장 확실한 출처예요."""
    info = _get_json([f"{STOCK_API}/domestic/detail/{code}/detail"], params={"codeType": "KRX"}, timeout=8)
    if not isinstance(info, dict):
        return None
    n = _num(info.get("listedStockCnt"))
    return int(n) if n and n > 0 else None


# ─────────────────────────── 네이버 공식 52주 최고·최저 (대조·교정용) ───────────────────────────
H52_TOL = 0.3   # %. 일봉으로 계산한 값과 네이버 공식값이 이보다 더 차이 나면 '다르다'로 보고 공식값으로 고쳐요


def _pick_52w_items(items, found: dict):
    """[{code, key, value}, ...] 형식(integration의 totalInfos)에서 52주 최고·최저를 찾아요."""
    for it in items or []:
        if not isinstance(it, dict):
            continue
        lab = f'{it.get("code") or ""} {it.get("key") or ""} {it.get("title") or ""}'
        if "52" not in lab:
            continue
        v = _num(it.get("value"))
        if not v or v <= 0:
            continue
        if re.search(r"high|최고", lab, re.I):
            found.setdefault("high52", v)
        elif re.search(r"low|최저", lab, re.I):
            found.setdefault("low52", v)


def _find_52w_keys(node, found: dict):
    """필드 이름에 52와 high/low가 들어간 값을 찾아요(응답 모양이 바뀌어도 되도록)."""
    if isinstance(node, dict):
        if "value" in node and ("code" in node or "key" in node):
            _pick_52w_items([node], found)
        for k, v in node.items():
            kl = str(k).lower()
            if isinstance(v, (dict, list)):
                _find_52w_keys(v, found)
            elif "52" in kl:
                n = _num(v)
                if n and n > 0:
                    if "high" in kl or "max" in kl:
                        found.setdefault("high52", n)
                    elif "low" in kl or "min" in kl:
                        found.setdefault("low52", n)
    elif isinstance(node, list):
        for v in node:
            _find_52w_keys(v, found)


def _official_52w_one(code: str) -> dict:
    """한 종목의 네이버 공식 52주 최고·최저. ① 모바일 integration ② 종목 메인 페이지 ③ 종목 상세 API 순서."""
    found: dict = {}
    info = _get_json([f"{NAVER_MOBILE}/{code}/integration"], timeout=6)
    if isinstance(info, dict):
        _pick_52w_items(info.get("totalInfos"), found)
        if "high52" not in found:
            _find_52w_keys(info, found)
    if "high52" not in found:
        try:
            r = session.get(ITEM_MAIN_URL, params={"code": code}, timeout=6)
            r.raise_for_status()
            m = re.search(r"52주최고[\s\S]{0,300}?<em[^>]*>\s*([\d,]+)\s*</em>[\s\S]{0,200}?<em[^>]*>\s*([\d,]+)\s*</em>",
                          decode(r.content))
            if m:
                found["high52"], found["low52"] = to_num(m.group(1)), to_num(m.group(2))
        except requests.RequestException:
            pass
    if "high52" not in found:
        info = _get_json([f"{STOCK_API}/domestic/detail/{code}/detail"], params={"codeType": "KRX"}, timeout=6)
        if isinstance(info, dict):
            _find_52w_keys(info, found)
    return {k: float(v) for k, v in found.items() if v}


def fetch_official_52w(codes) -> dict[str, dict]:
    """국내 종목의 네이버 공식 52주 최고·최저 {코드: {high52, low52}}. 못 받은 종목은 빠져요(일봉 계산값을 그대로 써요)."""
    codes = [c for c in codes if is_kr(c)]
    if MOCK:
        return {}
    out: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        for code, got in zip(codes, pool.map(_official_52w_one, codes)):
            if got.get("high52"):
                out[code] = got
    return out


def fetch_kr_shares(codes) -> tuple[dict[str, int], dict]:
    """국내 상장주식수: ① 네이버 종목 상세 API ② 시가총액 순위표 ③ 종목 페이지 ④ 모바일 API 순서로 채워요.
    (결과, 출처별 개수) 를 돌려줘요."""
    codes = [c for c in codes if is_kr(c)]
    diag = {"total": len(codes), "상세API": 0, "순위표": 0, "종목페이지": 0, "모바일": 0}
    if MOCK:
        return {c: _rng(c).randint(10_000_000, 900_000_000) for c in codes}, {**diag, "순위표": len(codes)}
    result: dict[str, int] = {}
    many = len(codes) > 300           # (속도) 종목이 많으면 순위표(약 60쪽)로 한 번에 받고, 빠진 것만 종목별로
    detail_codes = [] if many else codes
    with ThreadPoolExecutor(max_workers=8) as pool:
        for code, n in zip(detail_codes, pool.map(_detail_api_shares, detail_codes)):
            if n:
                result[code] = n
    diag["상세API"] = len(result)
    missing = [c for c in codes if c not in result]
    if len(missing) > 20:  # 순위표는 페이지를 많이 받아야 해서, 많이 비었을 때만
        shares: dict[str, int] = {}
        jobs = []
        for sosok in (0, 1):  # 0: 코스피, 1: 코스닥
            first, last = _market_sum_page(sosok, 1)
            shares.update(first)
            jobs += [(sosok, p) for p in range(2, last + 1)] if first else []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for part, _ in pool.map(lambda job: _market_sum_page(*job), jobs):
                shares.update(part)
        for c in missing:
            if c in shares:
                result[c] = shares[c]
                diag["순위표"] += 1
    if many:
        missing = [c for c in codes if c not in result]
        with ThreadPoolExecutor(max_workers=8) as pool:
            for code, n in zip(missing, pool.map(_detail_api_shares, missing)):
                if n:
                    result[code] = n
                    diag["상세API"] += 1
    for label, fn in (("종목페이지", _shares_from_item_page), ("모바일", _naver_mobile_shares)):
        missing = [c for c in codes if c not in result]
        if not missing:
            break
        with ThreadPoolExecutor(max_workers=6) as pool:
            for code, n in zip(missing, pool.map(fn, missing)):
                if n:
                    result[code] = n
                    diag[label] += 1
    return result, diag


def _sec_ticker_map() -> dict[str, str]:
    r = requests.get("https://www.sec.gov/files/company_tickers.json", headers=SEC_HEADERS, timeout=15)
    r.raise_for_status()
    return {str(v["ticker"]).upper(): f"{int(v['cik_str']):010d}" for v in r.json().values()}


def _sec_concept(cik: str, taxonomy: str, concept: str) -> list[dict]:
    url = f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/{taxonomy}/{concept}.json"
    try:
        r = requests.get(url, headers=SEC_HEADERS, timeout=15)
        if r.status_code != 200:
            return []
        units = r.json().get("units", {})
        return units.get("shares") or []
    except (requests.RequestException, ValueError):
        return []


def _sec_shares(cik: str) -> int | None:
    """SEC 공시(XBRL)의 최신 발행주식수. 표지(dei) 값 → 희석 가중평균 주식수 순으로 시도."""
    recent = (now_kst() - timedelta(days=500)).strftime("%Y-%m-%d")
    vals = [v for v in _sec_concept(cik, "dei", "EntityCommonStockSharesOutstanding") if v.get("end", "") >= recent]
    if vals:
        latest = max(vals, key=lambda v: (v.get("filed", ""), v["end"]))
        # 같은 공시·같은 날짜에 주식 종류(Class A/B/C)별로 따로 적힌 경우 합쳐요
        same = {v["val"] for v in vals if v.get("accn") == latest.get("accn") and v["end"] == latest["end"]}
        return int(sum(same))
    for concept in ("WeightedAverageNumberOfDilutedSharesOutstanding", "CommonStockSharesOutstanding"):
        vals = [v for v in _sec_concept(cik, "us-gaap", concept) if v.get("end", "") >= recent]
        if vals:
            # 같은 날짜면 기간이 짧은(분기) 값을 우선
            latest = max(vals, key=lambda v: (v["end"], v.get("start") or "", v.get("filed", "")))
            return int(latest["val"])
    return None


def _parse_amount(text) -> tuple[float | None, bool]:
    """'4조 3,211억 USD' / '350.2B' / 12345 → (값, 원화 여부)."""
    if text is None:
        return None, False
    if isinstance(text, (int, float)):
        return float(text), False
    t = str(text)
    krw = "원" in t or "KRW" in t
    if "조" in t or "억" in t:
        return parse_korean_amount(t), krw
    m = re.search(r"([\d,.]+)\s*([TBMK])\b", t, re.I)
    if m:
        mult = {"T": 1e12, "B": 1e9, "M": 1e6, "K": 1e3}[m.group(2).upper()]
        return (to_num(m.group(1)) or 0) * mult or None, krw
    return _num(t), krw


def _find_fields(node, found: dict):
    """해외 기본정보 응답 안에서 상장주식수·시가총액·현재가를 찾아요(필드 위치가 바뀌어도 되도록)."""
    if isinstance(node, dict):
        code = str(node.get("code") or node.get("key") or "")
        if code in ("marketValue", "marketCap", "시가총액", "시총") and "value" in node:
            found.setdefault("cap", node.get("value"))
        for k, v in node.items():
            kl = k.lower()
            if kl in ("countoflistedstock", "listedstockcnt", "listedshares", "sharesoutstanding"):
                found.setdefault("shares", v)
            elif kl in ("marketvalue", "marketcap", "marketsum") and not isinstance(v, (dict, list)):
                found.setdefault("cap", v)
            elif kl == "closeprice" and "price" not in found:
                found["price"] = v
            else:
                _find_fields(v, found)
    elif isinstance(node, list):
        for v in node:
            _find_fields(v, found)


def _naver_codes(ticker: str) -> list[str]:
    """야후 티커 → 네이버 해외주식 로이터 코드 후보. 네이버는 미국·일본·중국·홍콩(·베트남)만 다뤄요."""
    t = ticker.upper()
    if t.endswith((".T", ".HK", ".SZ", ".SS")):
        return [t]
    if "." not in t:
        return [f"{t}.O", t, f"{t}.N", f"{t}.K"]
    return []


def _naver_foreign_shares(ticker: str, fx: dict | None = None) -> int | None:
    for rc in _naver_codes(ticker):
        info = _get_json([f"{STOCK_API}/securityService/stock/{rc}/basic"], timeout=6)
        if not isinstance(info, dict) or not info:
            continue
        found: dict = {}
        _find_fields(info, found)
        n = _num(found.get("shares"))
        if n and n > 1000:
            return int(n)
        cap, is_krw = _parse_amount(found.get("cap"))
        price = _num(found.get("price"))
        if cap and price:
            if is_krw:
                rate = (fx or {}).get(market_of(ticker)[1])
                if not rate:
                    continue
                cap = cap / rate
            return int(round(cap / price))
    return None


def _yahoo_shares(ticker: str) -> int | None:
    """야후 발행주식수(클라우드 서버에서는 막히는 경우가 많아 마지막에 시도)."""
    def job():
        import yfinance as yf
        n = yf.Ticker(ticker).fast_info.get("shares")
        return int(n) if n else None
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(job).result(timeout=12)
    except Exception:  # 차단·시간 초과·미지원 모두 '없음'으로
        return None


def fetch_overseas_shares(tickers) -> tuple[dict[str, int], dict]:
    """해외 발행주식수: ① 미국 상장은 SEC 공시 ② 네이버 해외주식(미국·일본·중국·홍콩) ③ 야후 순서로 채워요."""
    tickers = [t for t in tickers if not is_kr(t)]
    us = [t for t in tickers if market_of(t)[0] == "US"]
    diag = {"total": len(tickers), "SEC": 0, "네이버": 0, "야후": 0, "미국 외": len(tickers) - len(us)}
    if MOCK:
        return {t: _rng(t).randint(50_000_000, 5_000_000_000) for t in tickers}, {**diag, "SEC": len(us)}
    result: dict[str, int] = {}
    try:
        cik_map = _sec_ticker_map()
    except (requests.RequestException, ValueError):
        cik_map = {}
    targets = [(t, cik_map[t.upper()]) for t in us if t.upper() in cik_map]

    def one(item):
        t, cik = item
        n = _sec_shares(cik)
        return (t, n / ADR_RATIO.get(t, 1.0) if n else None)

    with ThreadPoolExecutor(max_workers=4) as pool:  # SEC 요청 제한(초당 10회) 안쪽으로
        for t, n in pool.map(one, targets):
            if n:
                result[t] = int(n)
    diag["SEC"] = len(result)

    missing = [t for t in tickers if t not in result]
    fx = fetch_fx() if any(_naver_codes(t) for t in missing) else {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for t, n in zip(missing, pool.map(lambda t: _naver_foreign_shares(t, fx), missing)):
            if n:
                result[t] = n
                diag["네이버"] += 1
    missing = [t for t in tickers if t not in result]
    # 야후는 클라우드에서 자주 막혀요: 먼저 3개만 해 보고 하나도 안 되면 나머지는 건너뛰어요(종목당 12초씩 멈추지 않게)
    probe, rest = missing[:3], missing[3:]
    with ThreadPoolExecutor(max_workers=3) as pool:
        for t, n in zip(probe, pool.map(_yahoo_shares, probe)):
            if n:
                result[t] = n
                diag["야후"] += 1
        if diag["야후"] and rest:
            for t, n in zip(rest, pool.map(_yahoo_shares, rest)):
                if n:
                    result[t] = n
                    diag["야후"] += 1
    return result, diag


def fetch_fx() -> dict[str, float]:
    """통화별 원화 환율. GBp(펜스)는 파운드의 1/100."""
    if MOCK:
        rates = {"USD": 1380.0, "JPY": 9.3, "EUR": 1500.0, "AUD": 900.0, "GBP": 1750.0, "HKD": 177.0, "TWD": 43.0,
                 "CNY": 190.0, "CHF": 1560.0}
    else:
        rates = {}
        got = _yf_batch(list(FX_TICKERS.values()), "5d", "1d")
        for cur, t in FX_TICKERS.items():
            if t in got and not got[t].empty:
                rates[cur] = float(got[t]["close"].iloc[-1])
        missing = [c for c in FX_TICKERS if c not in rates]
        if missing:
            try:  # 야후가 막히면 공개 환율 API로 보충
                j = requests.get("https://open.er-api.com/v6/latest/KRW", timeout=8).json()
                for cur in missing:
                    per_krw = (j.get("rates") or {}).get(cur)
                    if per_krw:
                        rates[cur] = 1.0 / float(per_krw)
            except (requests.RequestException, ValueError):
                pass
    rates["KRW"] = 1.0
    if "GBP" in rates:
        rates["GBp"] = rates["GBP"] / 100
    return rates


def format_krw(won: float | None) -> str:
    """원 단위 금액 → '1,569.7조' / '8,718억'."""
    if won is None or pd.isna(won):
        return "-"
    eok = won / 1e8
    return f"{eok / 1e4:,.1f}조" if eok >= 1e4 else f"{eok:,.0f}억"


def format_local_cap(value: float | None, currency: str) -> str:
    if value is None or pd.isna(value):
        return "-"
    if currency == "KRW":
        return format_krw(value)
    if currency == "GBp":
        value, currency = value / 100, "GBP"
    for unit, div in (("T", 1e12), ("B", 1e9), ("M", 1e6)):
        if value >= div:
            return f"{value / div:,.2f}{unit} {currency}"
    return f"{value:,.0f} {currency}"


# ─────────────────────────── 네이버 새 JSON API ───────────────────────────
STOCK_API = "https://stock.naver.com/api"
M_API = "https://m.stock.naver.com/api"
INDEX_POLLING_URL = "https://polling.finance.naver.com/api/realtime/domestic/index"
AUTOCOMPLETE_M_URL = "https://m.stock.naver.com/front-api/search/autoComplete"
JSON_HEADERS = {"Accept": "application/json", "Referer": "https://stock.naver.com/"}


def _get_json(urls, params=None, timeout: int = 8):
    """주소 여러 개를 차례로 시도해 처음 성공한 JSON을 돌려줘요. 모두 실패하면 None."""
    for url in urls:
        try:
            r = session.get(url, params=params, headers=JSON_HEADERS, timeout=timeout)
            if r.status_code != 200:
                continue
            return r.json()
        except (requests.RequestException, ValueError):
            continue
    return None


def _num(v) -> float | None:
    """'+2,746,972' / '-4,822' / '1,234억' 같은 네이버 문자열 숫자 → float."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"[+-]?[\d,]*\.?\d+", str(v))
    return to_num(m.group(0)) if m else None


# ─────────────────────────── 코스피·코스닥 요약 ───────────────────────────
MARKETS = {"코스피": "KOSPI", "코스닥": "KOSDAQ"}


def parse_index_overview(basic: dict | None, integ: dict | None, polling: dict | None = None) -> dict:
    """지수 basic·integration(·polling) 응답 → 화면용 요약."""
    basic = basic or {}
    integ = integ or {}
    pol = ((polling or {}).get("datas") or [{}])[0] if polling else {}
    last = _num(basic.get("closePrice")) or _num(pol.get("closePrice"))
    diff = _num(basic.get("compareToPreviousClosePrice"))
    if diff is None:
        diff = _num(pol.get("compareToPreviousClosePrice"))
    rate = _num(basic.get("fluctuationsRatio"))
    if rate is None:
        rate = _num(pol.get("fluctuationsRatio"))
    direction = ((basic.get("compareToPreviousPrice") or pol.get("compareToPreviousPrice") or {}).get("name") or "")
    if diff is not None and direction == "FALLING" and diff > 0:  # 부호 없이 오는 경우
        diff, rate = -diff, -abs(rate or 0)
    ud = integ.get("upDownStockInfo") or {}
    breadth = {k: _num(ud.get(f)) for k, f in (("상한", "upperCount"), ("상승", "riseCount"), ("보합", "steadyCount"),
                                                ("하락", "fallCount"), ("하한", "lowerCount"))}
    if all(v is None for v in breadth.values()):
        breadth = None
    dt = integ.get("dealTrendInfo") or {}
    deal = {"개인": _num(dt.get("personalValue")), "외국인": _num(dt.get("foreignValue")),
            "기관": _num(dt.get("institutionalValue")), "bizdate": dt.get("bizdate")}
    if all(deal[k] is None for k in INVESTORS):
        deal = None
    elif max(abs(deal[k] or 0) for k in INVESTORS) > 5e6:  # 백만원 단위로 오면 억원으로
        deal.update({k: (deal[k] / 100 if deal[k] is not None else None) for k in INVESTORS})
    pt = integ.get("programTrendInfo") or {}
    program = _num(pt.get("indexTotalReal"))
    status = basic.get("marketStatus") or pol.get("marketStatus")
    raw_vol = _num(basic.get("accumulatedTradingVolume")) or _num(pol.get("accumulatedTradingVolume"))
    raw_val = _num(basic.get("accumulatedTradingValue")) or _num(pol.get("accumulatedTradingValue"))
    return {"last": last, "diff": diff, "rate": rate, "time": basic.get("localTradedAt") or pol.get("localTradedAt"),
            "breadth": breadth, "deal": deal, "program": program, "status": status,
            "raw_vol": raw_vol, "raw_val": raw_val}


# ─────────────────────────── 코스피·코스닥 시장 거래대금 · 거래량 (평소 대비) ───────────────────────────
INDEX_DAY_URL = "https://finance.naver.com/sise/sise_index_day.naver"


def parse_index_day(text: str) -> list[dict]:
    """일별 지수 표 → [{date, close, vol(천주), val(백만원)}]."""
    rows = []
    for tr in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", text):
        tds = re.findall(r"<td[^>]*>([\s\S]*?)</td>", tr)
        if len(tds) < 6:
            continue
        cells = [re.sub(r"<[^>]+>", "", t).strip() for t in tds]
        m = re.fullmatch(r"(\d{4})\.(\d{2})\.(\d{2})", cells[0])
        if not m:
            continue
        rows.append({"date": pd.Timestamp(f"{m.group(1)}-{m.group(2)}-{m.group(3)}"), "close": to_num(cells[1]),
                     "vol": to_num(cells[4]), "val": to_num(cells[5])})
    return rows


def fetch_index_turnover(code: str, pages: int = 11) -> pd.DataFrame:
    """지수의 일별 거래량(주)·거래대금(원) 약 60거래일. 오늘 행은 장중이면 지금까지 누적이에요."""
    if MOCK:
        rng = _rng(code + "turn")
        dates = pd.bdate_range(end=now_kst().date(), periods=66)
        base_v, base_a = (560e6, 14e12) if code == "KOSPI" else (1050e6, 9.5e12)
        rows = [{"date": d, "close": 0.0, "vol": base_v * rng.uniform(0.6, 1.5), "val": base_a * rng.uniform(0.6, 1.5)}
                for d in dates]
        return pd.DataFrame(rows)

    def one(page):
        try:
            r = session.get(INDEX_DAY_URL, params={"code": code, "page": page}, timeout=8)
            r.raise_for_status()
            return parse_index_day(decode(r.content))
        except requests.RequestException:
            return []

    with ThreadPoolExecutor(max_workers=6) as pool:
        rows = [x for part in pool.map(one, range(1, pages + 1)) for x in part]
    if not rows:
        return pd.DataFrame(columns=["date", "close", "vol", "val"])
    df = pd.DataFrame(rows).drop_duplicates("date").sort_values("date").reset_index(drop=True)
    df["vol"] = df["vol"] * 1e3      # 천주 → 주
    df["val"] = df["val"] * 1e6      # 백만원 → 원
    return df


def _fit_unit(raw: float | None, ref: float | None, mults=(1.0, 1e3, 1e6)) -> float | None:
    """실시간 값의 단위를 모를 때 평소 값과 비슷한 자릿수가 되는 배수를 골라요."""
    if not raw or not ref:
        return None
    frac = session_frac()
    for m in mults:
        x = raw * m / (ref * frac)
        if 0.15 <= x <= 6:
            return raw * m
    return None


def market_turnover(hist: pd.DataFrame, live: dict | None, today: date | None = None) -> dict | None:
    """오늘(지금까지) 거래대금·거래량과 5·20·60일 평균, 같은 시각 평소 대비, 마감 예상."""
    if hist is None or hist.empty:
        return None
    today = today or now_kst().date()
    h = hist.copy()
    is_today = h["date"].dt.date == today
    past = h[~is_today].tail(60)
    if len(past) < 5:
        return None
    frac = session_frac()
    out = {"frac": frac, "open": frac < 1 and is_trading_day(now_kst().date()), "date": today}
    for key in ("val", "vol"):
        s_ = past[key]
        a5, a20, a60 = s_.tail(5).mean(), s_.tail(20).mean(), s_.mean()
        now_v = None
        raw = (live or {}).get("raw_val" if key == "val" else "raw_vol")
        if raw:
            now_v = _fit_unit(raw, a20)
        if now_v is None and is_today.any():
            now_v = float(h.loc[is_today, key].iloc[-1])
        if now_v is None and not out["open"]:        # 장 마감·주말: 마지막 거래일
            now_v = float(h[key].iloc[-1])
        proj = now_v / frac if now_v else None
        out[key] = {"now": now_v, "a5": a5, "a20": a20, "a60": a60,
                    "same_time": a20 * frac, "x_now": (now_v / (a20 * frac)) if now_v else None,
                    "proj": proj, "vs5": (proj / a5 - 1) * 100 if proj else None,
                    "vs20": (proj / a20 - 1) * 100 if proj else None, "vs60": (proj / a60 - 1) * 100 if proj else None,
                    "last20": past[["date", key]].tail(20).rename(columns={key: "v"}).to_dict("records")}
    return out


def fetch_market_turnover_hist() -> dict[str, pd.DataFrame]:
    with ThreadPoolExecutor(max_workers=2) as pool:
        return dict(zip(MARKETS, pool.map(fetch_index_turnover, MARKETS.values())))


# ─────────────────────────── 코스피·코스닥 전체 종목 목록 ───────────────────────────
KIND_LIST_URL = "https://kind.krx.co.kr/corpgeneral/corpList.do"
MARKET_SUM_URL = "https://finance.naver.com/sise/sise_market_sum.naver"


def _kind_market(mt: str) -> list[dict]:
    try:
        r = session.get(KIND_LIST_URL, params={"method": "download", "searchType": "13", "marketType": mt}, timeout=20)
        r.raise_for_status()
        text = r.content.decode("cp949", errors="ignore")
    except requests.RequestException:
        return []
    rows = []
    for tr in re.findall(r"<tr>([\s\S]*?)</tr>", text):
        tds = [re.sub(r"<[^>]+>", "", t).strip() for t in re.findall(r"<td[^>]*>([\s\S]*?)</td>", tr)]
        if len(tds) >= 4 and re.fullmatch(r"[0-9A-Z]{1,6}", tds[2] or ""):
            rows.append({"name": tds[0], "code": tds[2].zfill(6), "industry": tds[3], "product": tds[4] if len(tds) > 4 else ""})
    return rows


def _naver_market(sosok: int, max_pages: int = 60) -> list[dict]:
    """KIND가 막혔을 때: 네이버 시가총액 순위 페이지에서 이름·코드."""
    rows, seen = [], set()
    for page in range(1, max_pages + 1):
        try:
            r = session.get(MARKET_SUM_URL, params={"sosok": sosok, "page": page}, timeout=8)
            text = decode(r.content)
        except requests.RequestException:
            break
        got = re.findall(r'href="/item/main\.naver\?code=(\w{6})" class="tltle">([^<]+)</a>', text)
        new = [(c, n) for c, n in got if c not in seen]
        if not new:
            break
        for c, n in new:
            seen.add(c)
            rows.append({"name": n.strip(), "code": c, "industry": "", "product": ""})
    return rows


UNIVERSE_DIAG: dict = {}       # 어디서 몇 개 받았는지(못 받았을 때 화면에 이유를 보여줘요)


def _naver_mobile_market(market: str, page_size: int = 100, max_pages: int = 40) -> list[dict]:
    """네이버 모바일 시가총액 순위 API(가장 잘 되는 곳). market = KOSPI / KOSDAQ."""
    rows, seen = [], set()
    for page in range(1, max_pages + 1):
        try:
            r = session.get(f"https://m.stock.naver.com/api/stocks/marketValue/{market}",
                            params={"page": page, "pageSize": page_size}, headers=JSON_HEADERS, timeout=10)
            r.raise_for_status()
            j = r.json()
        except (requests.RequestException, ValueError):
            break
        got = []

        def pick(d):
            code = d.get("itemCode") or d.get("reutersCode") or d.get("code")
            name = d.get("stockName") or d.get("itemName") or d.get("name")
            if code and name and re.fullmatch(r"\w{6}", str(code)):
                kind = str(d.get("stockEndType") or "stock").lower()
                got.append({"code": str(code), "name": str(name).strip(), "kind": kind,
                            "industry": str(d.get("industryCodeName") or d.get("sosokName") or ""), "product": ""})

        def walk(n):
            if isinstance(n, dict):
                pick(n)
                for v in n.values():
                    walk(v)
            elif isinstance(n, list):
                for v in n:
                    walk(v)
        walk(j)
        new = [x for x in got if x["code"] not in seen]
        if not new:
            break
        for x in new:
            seen.add(x["code"])
            rows.append(x)
        if len(got) < page_size:
            break
    return [x for x in rows if x["kind"] in ("stock", "")]


def fetch_upjong_map() -> dict[str, str]:
    """네이버 업종 분류 {코드: 업종명}. 전체 종목에 세부 분류를 붙일 때 써요(업종 80여 개 페이지)."""
    try:
        r = session.get("https://finance.naver.com/sise/sise_group.naver", params={"type": "upjong"}, timeout=10)
        text = decode(r.content)
    except requests.RequestException:
        return {}
    groups = re.findall(r'href="/sise/sise_group_detail\.naver\?type=upjong&(?:amp;)?no=(\d+)"[^>]*>([^<]+)</a>', text)

    def one(g):
        no, name = g
        try:
            r = session.get("https://finance.naver.com/sise/sise_group_detail.naver",
                            params={"type": "upjong", "no": no}, timeout=10)
            codes = set(re.findall(r'/item/main\.naver\?code=(\w{6})', decode(r.content)))
            return name.strip(), codes
        except requests.RequestException:
            return name.strip(), set()

    out: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, codes in pool.map(one, groups):
            for c in codes:
                out.setdefault(c, name)
    return out


# 공식 업종 이름(네이버 업종 · 한국거래소 업종) → 앱의 산업 칸. 위에서부터 먼저 맞는 규칙을 써요.
# 반도체·조선·화장품·건설·바이오·금융처럼 원래 있던 산업과 뜻이 똑같을 때만 원래 칸에 넣고,
# 2차전지·원전·OLED처럼 '업종'이 아니라 '테마'인 것은 업종으로 추측하지 않아요(테마는 네이버 테마 태그로 따로 붙여요).
INDUSTRY_RULES = [
    (r"반도체", "반도체"),
    (r"디스플레이", "디스플레이"),
    (r"조선|선박", "조선"),
    (r"우주항공|국방|항공기|무기", "방산·우주항공"),
    (r"화장품", "화장품"),
    (r"건설|건축|토목", "건설"),
    (r"제약|의약|생물공학|바이오|건강관리|생명과학|의료", "바이오·헬스케어"),
    (r"은행|증권|보험|카드|창업투자|금융|신탁|복합기업|지주", "금융·지주"),
    (r"전기유틸리티|가스유틸리티|복합유틸리티|유틸리티|석유|가스|에너지|전기업|발전", "에너지·유틸리티"),
    (r"전기장비|전기제품|전기 장비|전동기|발전기|전선|절연|축전지|일차전지", "전기·전자장비"),
    (r"통신장비|통신 및 방송 장비|핸드셋|컴퓨터|주변기기|전자장비|전자제품|전자부품|사무용전자|전자기기|계측|하드웨어", "IT하드웨어"),
    (r"카탈로그소매|전자상거래|통신판매|온라인 소매", "유통·무역"),
    (r"소프트웨어|IT서비스|정보서비스|자료처리|호스팅|포털|인터넷|양방향미디어", "소프트웨어·인터넷"),
    (r"게임|방송|엔터테인먼트|광고|출판|영화|미디어|음악|오디오물", "미디어·엔터·게임"),
    (r"무선통신|다각화된통신|전기 통신|통신서비스|통신업", "통신"),
    (r"화학|고무|플라스틱|비료|합성", "화학"),
    (r"철강|비철금속|금속|1차 철강|주조", "철강·금속"),
    (r"종이|목재|포장|펄프", "종이·포장"),
    (r"자동차|타이어|트레일러", "자동차"),
    (r"가정용품|섬유|의류|신발|호화품|레저용|가구|문구|가방|귀금속|완구|생활용품", "소비재"),
    (r"기계|장비", "기계"),
    (r"항공사|해운|운송|물류|철도|도로|창고", "운송·물류"),
    (r"식품|음료|담배|식료품|도축|곡물", "음식료"),
    (r"가정용품|섬유|의류|신발|호화품|레저용|가구|문구|가방|귀금속|완구|생활용품", "소비재"),
    (r"호텔|레스토랑|레저|교육|다각화된소비자|여행|숙박|음식점|오락", "소비자 서비스"),
    (r"백화점|판매업체|소매|도매|무역|상품 중개|유통|전문소매", "유통·무역"),
    (r"상업서비스|사업지원|인력|경비|전문 서비스|연구개발|엔지니어링", "상업서비스"),
    (r"부동산|리츠", "부동산"),
    (r"자본재", "산업재"),
    (r"내구소비재", "소비재"),
    (r"^소재$|소재 ", "화학"),
]


def classify_industry(industry: str) -> str:
    """공식 업종 이름을 앱의 산업 칸으로 옮겨요. 맞는 규칙이 없으면 '기타 업종'."""
    name = industry or ""
    for pat, sector in INDUSTRY_RULES:
        if re.search(pat, name):
            return sector
    return "기타 업종"


def fetch_theme_map(max_pages: int = 10) -> dict[str, list[str]]:
    """네이버 테마 {테마 이름: [종목코드]}. 2차전지·원전·방산처럼 업종으로 안 나뉘는 흐름을 태그로 붙일 때 써요."""
    if MOCK:
        return {"2차전지(소재/부품)": ["900001", "900004", "042700"], "원자력발전": ["900002", "900005"],
                "방위산업/전쟁 및 테러": ["900003", "012450"]}
    themes = []
    for page in range(1, max_pages + 1):
        try:
            r = session.get("https://finance.naver.com/sise/theme.naver", params={"page": page}, timeout=10)
            got = re.findall(r'href="/sise/sise_group_detail\.naver\?type=theme&(?:amp;)?no=(\d+)"[^>]*>([^<]+)</a>', decode(r.content))
        except requests.RequestException:
            break
        new = [g for g in got if g not in themes]
        if not new:
            break
        themes += new

    def one(g):
        no, name = g
        try:
            r = session.get("https://finance.naver.com/sise/sise_group_detail.naver", params={"type": "theme", "no": no},
                            timeout=10)
            return _html_unescape(name.strip()), sorted(set(re.findall(r'/item/main\.naver\?code=(\w{6})', decode(r.content))))
        except requests.RequestException:
            return _html_unescape(name.strip()), []

    out = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, codes in pool.map(one, themes):
            if codes:
                out[name] = codes
    return out if len(out) >= 30 else (_naver_mobile_theme_map() or out)     # 옛 네이버 금융 페이지가 막히면 모바일 API로


THEME_DIAG: dict = {}


def _naver_mobile_theme_map() -> dict[str, list[str]]:
    """네이버 모바일 테마 API {테마: [코드]} — 목록을 끝쪽까지 받고, 테마마다 구성 종목을 받아요."""
    base, groups = "https://m.stock.naver.com/api/stocks/theme", {}

    def walk(n):
        if isinstance(n, dict):
            no = n.get("no") or n.get("themeCode") or n.get("groupCode")
            name = n.get("name") or n.get("themeName") or n.get("groupName")
            if no and name and not n.get("itemCode"):
                groups[str(no)] = _html_unescape(str(name).strip())
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    for page in range(1, 21):
        have = len(groups)
        try:
            r = session.get(base, params={"page": page, "pageSize": 100}, headers=JSON_HEADERS, timeout=10)
            THEME_DIAG.update(status=r.status_code, pages=page)
            walk(r.json())
        except (requests.RequestException, ValueError) as e:
            THEME_DIAG["error"] = type(e).__name__
            break
        if len(groups) == have:
            break

    def one(g):
        no, name = g
        codes = set()
        for page in range(1, 6):
            try:
                j = session.get(f"{base}/{no}", params={"page": page, "pageSize": 100}, headers=JSON_HEADERS, timeout=10).json()
            except (requests.RequestException, ValueError):
                break
            found = set(re.findall(r'"itemCode"\s*:\s*"(\w{6})"', json.dumps(j)))
            new = found - codes
            codes |= found
            if not new or len(found) < 20:
                break
        return name, sorted(codes)
    out = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for name, codes in pool.map(one, list(groups.items())):
            if codes:
                out[name] = codes
    THEME_DIAG.update(groups=len(groups), themes=len(out))
    return out


def _html_unescape(t: str) -> str:
    import html as _h
    return _h.unescape(t)


WICS_MID = {"G1010": "에너지", "G1510": "소재", "G2010": "자본재", "G2020": "상업서비스와공급품", "G2030": "운송",
            "G2510": "자동차와부품", "G2520": "내구소비재와의류", "G2530": "호텔,레스토랑,레저 등", "G2550": "소매(유통)",
            "G2560": "교육서비스", "G3010": "식품과기본식료품소매", "G3020": "식품,음료,담배", "G3030": "가정용품과개인용품",
            "G3510": "건강관리장비와서비스", "G3520": "제약과생물공학", "G4010": "은행", "G4020": "증권",
            "G4030": "다각화된금융", "G4040": "보험", "G4050": "부동산", "G4510": "소프트웨어와서비스",
            "G4520": "기술하드웨어와장비", "G4530": "반도체와반도체장비", "G4535": "전자와 전기제품", "G4540": "디스플레이",
            "G5010": "전기통신서비스", "G5020": "미디어와엔터테인먼트", "G5510": "유틸리티"}


def _wics_map() -> dict[str, str]:
    """WICS(에프앤가이드 산업분류) 중분류 {코드: 업종}. 네이버 업종을 못 받을 때 쓰는 두 번째 공식 분류."""
    out: dict[str, str] = {}
    day = now_kst().date()
    for back in range(0, 8):                         # 가장 가까운 영업일 자료
        dt = (day - timedelta(days=back)).strftime("%Y%m%d")

        def one(item):
            cd, name = item
            try:
                r = session.get("https://www.wiseindex.com/Index/GetIndexComponets",
                                params={"ceil_yn": 0, "dt": dt, "sec_cd": cd}, timeout=10)
                j = r.json()
            except (requests.RequestException, ValueError):
                return name, []
            rows = j.get("list") if isinstance(j, dict) else None
            return name, [str(x.get("CMP_CD")) for x in rows or [] if x.get("CMP_CD")]

        with ThreadPoolExecutor(max_workers=6) as pool:
            for name, codes in pool.map(one, WICS_MID.items()):
                for c in codes:
                    out.setdefault(c.zfill(6), name)
        if len(out) > 300:
            break
    return out


def _naver_mobile_industry_map() -> dict[str, str]:
    """네이버 모바일 업종 API {코드: 업종}(응답 모양이 바뀌어도 되게 넓게 찾아요)."""
    try:
        j = session.get("https://m.stock.naver.com/api/stocks/industry", headers=JSON_HEADERS, timeout=10).json()
    except (requests.RequestException, ValueError):
        return {}
    groups = []

    def walk(n):
        if isinstance(n, dict):
            no = n.get("no") or n.get("industryCode") or n.get("groupCode")
            name = n.get("name") or n.get("industryName") or n.get("groupName")
            if no and name and not n.get("itemCode"):
                groups.append((str(no), str(name)))
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(j)

    def one(g):
        no, name = g
        codes = set()
        for page in range(1, 6):
            try:
                jj = session.get(f"https://m.stock.naver.com/api/stocks/industry/{no}",
                                 params={"page": page, "pageSize": 100}, headers=JSON_HEADERS, timeout=10).json()
            except (requests.RequestException, ValueError):
                break
            found = set(re.findall(r'"itemCode"\s*:\s*"(\w{6})"', json.dumps(jj)))
            if not found - codes:
                break
            codes |= found
        return name, codes

    out: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, codes in pool.map(one, groups[:120]):
            for c in codes:
                out.setdefault(c, name)
    return out


def fetch_industry_map(codes=None) -> tuple[dict[str, str], dict]:
    """전 종목 업종 {코드: 공식 업종 이름}과 출처별 개수.
    ① 네이버 업종(PC) ② 네이버 모바일 업종 ③ WICS 순서로, 앞에서 빠진 종목만 다음 출처로 채워요."""
    if MOCK:
        names = ["반도체와반도체장비", "제약", "소프트웨어", "증권", "화학", "자동차부품", "조선", "디스플레이장비및부품",
                 "식품", "전기제품", "게임엔터테인먼트", "기계", "우주항공과국방", "해운사", "호텔,레스토랑,레저"]
        got = {c: names[int(c[-3:]) % len(names)] for c in (codes or [])}
        return got, {"네이버 업종": len(got)}
    want = set(codes or [])
    out: dict[str, str] = {}
    diag: dict[str, int] = {}
    for label, fn in (("네이버 업종", fetch_upjong_map), ("네이버 모바일 업종", _naver_mobile_industry_map),
                      ("WICS", _wics_map)):
        try:
            got = fn()
        except Exception:
            got = {}
        n0 = len(out)
        for c, name in got.items():
            if c not in out and name:
                out[c] = name.strip()
        diag[label] = len(out) - n0
        if want and len(want - set(out)) <= max(20, len(want) * 0.02):
            break
    miss = [c for c in want if c not in out][:1500]
    if miss:                                          # 남은 종목은 종목 페이지의 '업종' 링크에서 하나씩
        with ThreadPoolExecutor(max_workers=8) as pool:
            got = dict(zip(miss, pool.map(_item_page_industry, miss)))
        n0 = len(out)
        out.update({c: n for c, n in got.items() if n})
        diag["종목 페이지"] = len(out) - n0
    return out, diag


def _item_page_industry(code: str) -> str:
    try:
        r = session.get(ITEM_MAIN_URL, params={"code": code}, timeout=8)
        m = re.search(r'type=upjong&(?:amp;)?no=\d+"[^>]*>([^<]+)</a>', decode(r.content))
        return _html_unescape(m.group(1).strip()) if m else ""
    except requests.RequestException:
        return ""


# ─────────────────────────── 국내 상장 ETF(한국·미국) ───────────────────────────
ETF_LIST_URL = "https://finance.naver.com/api/sise/etfItemList.nhn"
KRX_JSON_URL = "http://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd"
ETF_TABS = {1: "국내 시장지수", 2: "국내 업종·테마", 3: "국내 파생", 4: "해외 주식", 5: "원자재", 6: "채권", 7: "기타"}
ETF_KINDS = ["시장 대표지수", "업종·테마", "배당·리츠", "커버드콜·인컴", "레버리지·인버스", "채권·금리", "통화"]
_ETF_US = re.compile(r"미국|S&P|나스닥|NASDAQ|다우|필라델피아|러셀|뉴욕|(?<![A-Za-z])US(?![A-Za-z])|테슬라|엔비디아|애플|마이크로소프트|아마존|"
                     r"알파벳|구글|메타플랫폼|팔란티어|브로드컴|버크셔|빅테크|FANG|팡플러스|월가|매그니피센트|M7", re.I)
_ETF_NONUS = re.compile(r"중국|차이나|China|CSI|홍콩|항셍|HSCEI|일본|니케이|Nikkei|토픽스|TOPIX|인도|Nifty|니프티|베트남|VN30|유럽|유로스톡스|"
                        r"독일|대만|인도네시아|브라질|멕시코|호주|캐나다|영국|글로벌|Global|선진국|신흥국|이머징|아시아|월드|World|ACWI|유로스탁스|STOXX|TDF|TRF|자산배분|멀티에셋|"
                        r"금현물|금선물|골드|Gold|KRX금|은선물|실버|구리|원유|WTI|천연가스|농산물|옥수수|팔라듐|백금|비트코인|이더리움|"
                        r"엔선물|엔화|유로화|위안", re.I)
_ETF_KR_HINT = re.compile(r"코리아|Korea|한국|K-|코스피|코스닥|KRX|(?<!\d)200(?!\d)")   # 다우존스·S&P가 '지수 회사' 이름으로만 쓰인 한국 ETF
_ETF_US_INDEX = re.compile(r"(S&P\s?500|나스닥\s?100|NASDAQ\s?100|다우존스(\s?30)?|러셀\s?(2000|1000)|토탈마켓|나스닥종합)"
                           r"(TR)?\s*(\(H\)|\(합성[^)]*\))?\s*$", re.I)


def classify_etf(name: str, tab: int | None = None) -> tuple[str, str] | None:
    """이름(+네이버 분류)으로 (지역, 종류). 한국·미국 말고(중국·일본·원자재·글로벌 등)는 None.
    네이버 분류: 1 국내 시장지수 · 2 국내 업종/테마 · 3 국내 파생 · 4 해외 주식 · 5 원자재 · 6 채권 · 7 기타."""
    n = str(name or "")
    tab = int(tab or 0)
    us = bool(_ETF_US.search(n))
    if us and "미국" not in n and _ETF_KR_HINT.search(n):     # 예: TIGER 코리아배당다우존스, HK S&P코리아로우볼 → 한국
        us = False
    nonus = bool(_ETF_NONUS.search(n))
    if tab in (1, 2):                    # 네이버가 '국내 시장지수·업종/테마'로 둔 건 국내(예: TIGER 중국소비테마 = 중국 소비 수혜 한국 종목)
        region = "미국" if "미국" in n else "국내"
    elif us and (not nonus or "미국" in n):
        region = "미국"
    elif nonus or tab in (4, 5):
        return None
    else:
        region = "국내"
    if re.search(r"레버리지|인버스|2X|곱버스", n, re.I):                  # (울트라 = 미국 30년 국채 '울트라 선물', 레버리지 아님)
        kind = "레버리지·인버스"
    elif tab == 6 or re.search(r"국채|국고채|채권|회사채|통안채|단기채|크레딧|금리|(?<![A-Za-z])CD|KOFR|SOFR|머니마켓|MMF|단기자금|하이일드|"
                               r"투자등급|은행채|금융채|특수채|물가채|TIPS|국공채|종합채", n, re.I):
        kind = "채권·금리"
    elif re.search(r"달러선물|엔선물|엔화선물|유로선물|위안선물", n):
        kind = "통화"
    elif re.search(r"커버드콜|프리미엄|타겟위클리|인컴|옵션|위클리", n):
        kind = "커버드콜·인컴"
    elif re.search(r"배당|리츠|REIT", n, re.I):
        kind = "배당·리츠"
    elif tab == 1 or (region == "미국" and _ETF_US_INDEX.search(n)):
        kind = "시장 대표지수"
    else:
        kind = "업종·테마"
    return region, kind


def _etf_naver() -> list[dict]:
    r = session.get(ETF_LIST_URL, params={"etfType": 0, "targetColumn": "market_sum", "sortOrder": "desc"}, timeout=12)
    r.raise_for_status()
    js = json.loads(decode(r.content))
    out = []
    for it in ((js.get("result") or {}).get("etfItemList") or []):
        code = str(it.get("itemcode") or "").strip().upper()
        if not _KR_CODE.fullmatch(code):
            continue
        out.append({"code": code, "name": str(it.get("itemname") or code).strip(), "tab": int(it.get("etfTabCode") or 0),
                    "price": to_num(it.get("nowVal")), "chg": to_num(it.get("changeRate")), "nav": to_num(it.get("nav")),
                    "ret3m": to_num(it.get("threeMonthEarnRate")), "vol": to_num(it.get("quant")),
                    "value_m": to_num(it.get("amonut")), "aum": to_num(it.get("marketSum"))})
    return out


def _etf_krx() -> list[dict]:
    """(대신) KRX 정보데이터시스템 'ETF 전종목 시세'. 네이버 분류(탭)는 없어서 이름으로만 나눠요."""
    day = last_session_day()
    for back in range(6):
        d = np.busday_offset(np.datetime64(day, "D"), -back, roll="backward", holidays=KRX_HOL)
        r = session.post(KRX_JSON_URL, timeout=15, headers={"Referer": "http://data.krx.co.kr/contents/MDC/MDI/mdiLoader/index.cmd"},
                         data={"bld": "dbms/MDC/STAT/standard/MDCSTAT04301", "locale": "ko_KR", "trdDd": str(d).replace("-", ""),
                               "share": "1", "money": "1", "csvxls_isNo": "false"})
        r.raise_for_status()
        rows = (r.json() or {}).get("output") or []
        out = []
        for it in rows:
            code = str(it.get("ISU_SRT_CD") or "").strip().upper()
            if not _KR_CODE.fullmatch(code):
                continue
            num = lambda k: to_num(str(it.get(k) or "").replace(",", ""))  # noqa: E731
            tv = num("ACC_TRDVAL")
            cap = num("MKTCAP")
            out.append({"code": code, "name": str(it.get("ISU_ABBRV") or code).strip(), "tab": 0, "price": num("TDD_CLSPRC"),
                        "chg": num("FLUC_RT"), "nav": num("NAV"), "ret3m": None, "vol": num("ACC_TRDVOL"),
                        "value_m": tv / 1e6 if tv else None, "aum": cap / 1e8 if cap else None})
        if len(out) > 300:
            return out
    return []


def fetch_etf_list() -> tuple[list[dict], dict]:
    """국내 상장 ETF 전체 → 한국·미국만 골라 [{code, name, tab, region, kind, price, chg, nav, ret3m, vol, value(억원), aum(억원)}].
    네이버 금융 ETF 목록(한 번에 전부·실시간) → 안 되면 KRX. 진단: {"src", "all", "keep", "dropped": {분류: 개수}, "err"}."""
    diag = {"src": None, "all": 0, "keep": 0, "dropped": {}, "err": []}
    if MOCK:
        rng = np.random.default_rng(3)
        base = [("069500", "KODEX 200", 1), ("229200", "KODEX 코스닥150", 1), ("122630", "KODEX 레버리지", 3), ("091160", "KODEX 반도체", 2),
                ("360750", "TIGER 미국S&P500", 4), ("133690", "TIGER 미국나스닥100", 4), ("411060", "ACE KRX금현물", 5),
                ("305720", "KODEX 2차전지산업", 2), ("458730", "TIGER 미국배당다우존스", 4), ("192090", "TIGER 차이나CSI300", 4),
                ("114260", "KODEX 국고채3년", 6), ("261240", "KODEX 미국달러선물", 3), ("409820", "KODEX 미국나스닥100레버리지(합성 H)", 4)]
        items = [{"code": c, "name": n, "tab": tb, "price": float(rng.uniform(5e3, 5e4)), "chg": float(rng.normal(0, 1.5)), "nav": None,
                  "ret3m": float(rng.normal(3, 8)), "vol": float(rng.uniform(1e4, 1e7)), "value_m": float(rng.uniform(100, 5e5)),
                  "aum": float(rng.uniform(50, 7e4))} for c, n, tb in base]
        diag["src"] = "MOCK"
    else:
        items = []
        for src, fn in (("네이버", _etf_naver), ("KRX", _etf_krx)):
            try:
                items = fn()
            except Exception as exc:  # noqa: BLE001
                diag["err"].append(f"{src}: {exc.__class__.__name__}: {exc}"[:160])
                items = []
            if len(items) > 300:
                diag["src"] = src
                break
    out = []
    for it in items:
        cl = classify_etf(it["name"], it.get("tab"))
        if cl is None:
            k = ETF_TABS.get(it.get("tab"), "이름상 해외·원자재")
            diag["dropped"][k] = diag["dropped"].get(k, 0) + 1
            continue
        v = it.get("value_m")
        out.append({**{k: x for k, x in it.items() if k != "value_m"}, "region": cl[0], "kind": cl[1],
                    "value": v / 100 if v is not None else None})
    diag["all"], diag["keep"] = len(items), len(out)
    return out, diag


def fetch_etf_names() -> list[dict]:
    """국내 상장 ETF 전부 [{code, name}] — 관심종목 검색용. fetch_etf_list와 달리 한국·미국으로 거르지 않아요
    (중국·일본·인도·원자재 ETF도 관심종목에 넣고 싶을 수 있어서). 네이버 → 안 되면 KRX. 둘 다 안 되면 빈 목록."""
    if MOCK:
        return [{"code": x["code"], "name": x["name"]} for x in fetch_etf_list()[0]]
    for fn in (_etf_naver, _etf_krx):
        try:
            items = fn()
        except Exception:  # noqa: BLE001
            items = []
        if len(items) > 300:                      # 한두 개만 온 건 반쪽 응답이라 믿지 않아요
            return [{"code": x["code"], "name": x["name"]} for x in items]
    return []


def etf_frame(items: list[dict], arrs: dict, quotes: dict, today: date | None = None) -> pd.DataFrame:
    """ETF 한 줄씩: 현재가·등락·거래대금·순자산·NAV 괴리 + 일봉(아침 묶음)으로 52주 고가 거리·오늘 신고가·기간 수익률·이평선 추세.
    오늘 값은 실시간 시세(없으면 ETF 목록 값)로 붙여요."""
    today = today or now_kst().date()
    t64 = np.datetime64(today, "D")
    rows = []
    for it in items:
        c = it["code"]
        q = quotes.get(c) or {}
        price = q.get("price") or it.get("price")
        a = arrs.get(c)
        r = {"code": c, "name": it["name"], "region": it["region"], "kind": it["kind"], "price": price, "aum": it.get("aum"),
             "nav": it.get("nav"), "ret3m_nv": it.get("ret3m")}
        prev = q.get("prev")
        if a is not None and len(a[0]):
            d, o, h, l, cl, v = (np.asarray(x) for x in a)
            keep = d < t64                                   # 오늘 봉은 실시간 값으로
            d, h, l, cl, v = d[keep], h[keep].astype(float), l[keep].astype(float), cl[keep].astype(float), v[keep].astype(float)
        else:
            d = h = l = cl = v = np.zeros(0)
        if not prev and len(cl):
            prev = float(cl[-1])
        chg = (price / prev - 1) * 100 if price and prev else it.get("chg")
        vol = q.get("volume") if q.get("volume") is not None else it.get("vol")
        r.update(chg=chg, volume=vol, value=(price * vol / 1e8) if price and vol else it.get("value"))
        n = len(cl)
        r["bars"] = n
        if n and price:
            yr = d >= t64 - np.timedelta64(364, "D")
            prior = float(np.nanmax(h[yr])) if yr.any() else None
            hi_today = float(q.get("high") or price)
            r["high52"] = max(prior or 0, hi_today, float(price)) or None
            r["to_high"] = (r["high52"] / price - 1) * 100 if r["high52"] else None
            r["new_high"] = bool(prior and hi_today >= prior and n >= 60)
            if prior:
                idx = np.flatnonzero(yr)
                last_hi = idx[np.argmax(h[yr])] if len(idx) else None
                r["days_since_high"] = 0 if r["new_high"] else (int(n - 1 - last_hi) + 1 if last_hi is not None else None)
            lo = float(np.nanmin(l[yr])) if yr.any() else None
            r["from_low"] = (price / min(lo, float(q.get("low") or price)) - 1) * 100 if lo else None
            for k, w in (("r1w", 5), ("r1m", 21), ("r3m", 63), ("r6m", 126), ("r1y", 250)):
                r[k] = (price / cl[-w] - 1) * 100 if n >= w and cl[-w] > 0 else None
            cc = np.append(cl, float(price))
            ma = {w: float(cc[-w:].mean()) if len(cc) >= w else None for w in (20, 60, 120)}
            r["above20"] = bool(ma[20] and price > ma[20]) if ma[20] else None
            r["above60"] = bool(ma[60] and price > ma[60]) if ma[60] else None
            r["aligned"] = bool(ma[20] and ma[60] and ma[120] and price > ma[20] > ma[60] > ma[120]) if ma[120] else None
            vv = v[-20:]
            avg = float(np.nanmean(vv)) if len(vv) and np.isfinite(vv).any() else None
            r["vol_x"] = (vol / avg) if vol and avg else None
        nav = it.get("nav")
        r["gap"] = (price / nav - 1) * 100 if price and nav else None
        rows.append(r)
    cols = ["code", "name", "region", "kind", "price", "chg", "volume", "value", "aum", "nav", "gap", "high52", "to_high", "new_high",
            "days_since_high", "from_low", "r1w", "r1m", "r3m", "r6m", "r1y", "ret3m_nv", "above20", "above60", "aligned", "vol_x", "bars"]
    return pd.DataFrame(rows).reindex(columns=cols)


def fetch_krx_universe() -> list[dict]:
    """코스피·코스닥 상장 종목 전체 [{code, name, market, industry, product}]. 스팩·ETF·ETN·우선주는 빼요.
    네이버 모바일 → 한국거래소 KIND → 네이버 PC 순서로 시도해요(해외 서버에서 막히는 곳이 있어서)."""
    if MOCK:
        rng = _rng("universe")
        return [{"code": f"9{i:05d}", "name": f"테스트{'피' if i % 3 else '닥'}{i}", "market": "코스피" if i % 3 else "코스닥",
                 "industry": "" if i % 2 == 0 else rng.choice(["반도체와반도체장비", "제약", "소프트웨어", "증권", "화학", "자동차부품", "조선",
                                         "디스플레이장비및부품", "식품", "전기제품", "게임엔터테인먼트", "기계"]),
                 "product": "테스트 제품"} for i in range(1, int(os.environ.get("MOCK_UNIVERSE", "300")) + 1)]
    out = []
    UNIVERSE_DIAG.clear()
    for label, mob, mt, sosok in (("코스피", "KOSPI", "stockMkt", 0), ("코스닥", "KOSDAQ", "kosdaqMkt", 1)):
        rows, src = [], ""
        for src, fn in (("네이버 모바일", lambda: _naver_mobile_market(mob)), ("한국거래소 KIND", lambda: _kind_market(mt)),
                        ("네이버 PC", lambda: _naver_market(sosok))):
            try:
                rows = fn()
            except Exception:
                rows = []
            if len(rows) >= 50:
                break
        UNIVERSE_DIAG[label] = f"{src} {len(rows)}개" if rows else "못 받음"
        for x in rows:
            if "스팩" in x["name"] or re.search(r"(ETF|ETN|리츠|클래스)$", x["name"]) or not x["code"].endswith("0"):
                continue                      # 우선주(코드 끝이 0이 아님)·스팩·ETF·상장 공모펀드(…X클래스) 빼기
            out.append({k: v for k, v in x.items() if k != "kind"} | {"market": label})
    if out and sum(1 for x in out if x.get("industry")) < len(out) * 0.5:     # 업종이 비었으면 네이버 업종으로 채워요
        up = fetch_upjong_map()
        UNIVERSE_DIAG["업종"] = f"네이버 업종 {len(set(up.values()))}개" if up else "업종 못 받음"
        for x in out:
            if not x.get("industry"):
                x["industry"] = up.get(x["code"], "")
    uniq = {}
    for x in out:
        uniq.setdefault(x["code"], x)
    return list(uniq.values())


def fetch_market_overview() -> dict[str, dict]:
    """{'코스피': {...}, '코스닥': {...}} — 지수, 전일대비, 등락률, 상승·보합·하락 종목 수, 투자자별 순매수(억원)."""
    if MOCK:
        out = {}
        for name, code in MARKETS.items():
            rng = _rng(code + now_kst().strftime("%Y%m%d%H"))
            last = 7080.92 if code == "KOSPI" else 844.48
            diff = round(last * rng.uniform(-0.015, 0.015), 2)
            total = 930 if code == "KOSPI" else 1770
            rise = rng.randint(int(total * 0.25), int(total * 0.6))
            steady = rng.randint(40, 90)
            f, i = rng.randint(-8000, 8000), rng.randint(-6000, 6000)
            out[name] = {"last": last, "diff": diff, "rate": diff / (last - diff) * 100, "time": now_kst().isoformat(),
                         "breadth": {"상한": rng.randint(0, 5), "상승": rise, "보합": steady,
                                     "하락": total - rise - steady, "하한": rng.randint(0, 2)},
                         "deal": {"개인": -(f + i) + rng.randint(-500, 500), "외국인": f, "기관": i,
                                  "bizdate": now_kst().strftime("%Y%m%d")},
                         "program": rng.randint(-3000, 3000), "status": "OPEN",
                         "raw_vol": (560_000 if code == "KOSPI" else 1_050_000) * session_frac() * rng.uniform(0.7, 1.5),
                         "raw_val": (14_000_000 if code == "KOSPI" else 9_500_000) * session_frac() * rng.uniform(0.7, 1.6)}
        return out

    def one(item):
        name, code = item
        basic = _get_json([f"{STOCK_API}/securityFe/api/index/{code}/basic", f"{M_API}/index/{code}/basic"])
        integ = _get_json([f"{STOCK_API}/securityFe/api/index/{code}/integration", f"{M_API}/index/{code}/integration"])
        polling = None
        if not basic or basic.get("closePrice") is None:
            polling = _get_json([f"{INDEX_POLLING_URL}/{code}"])
        return name, parse_index_overview(basic, integ, polling)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return dict(pool.map(one, MARKETS.items()))


def market_mood(overview: dict) -> tuple[str, float] | None:
    """코스피+코스닥 상승 종목 비율로 매긴 '오늘의 시장' 분위기. (문구, 0~1)"""
    up = down = 0.0
    for sm in overview.values():
        b = (sm or {}).get("breadth") or {}
        up += (b.get("상승") or 0) + (b.get("상한") or 0)
        down += (b.get("하락") or 0) + (b.get("하한") or 0)
    if up + down == 0:
        return None
    ratio = up / (up + down)
    for cut, label in ((0.3, "안 좋아요"), (0.43, "조금 안 좋아요"), (0.57, "보통이에요"), (0.7, "좋아요")):
        if ratio < cut:
            return label, ratio
    return "아주 좋아요", ratio


# ─────────────────────────── 투자자별 매매동향(시장 전체) ───────────────────────────
INVESTOR_URL = "https://finance.naver.com/sise/investorDealTrendDay.naver"   # 예전 페이지(대비용)
INVESTOR_MARKETS = {"코스피": "01", "코스닥": "02"}
INVESTORS = ["개인", "외국인", "기관"]
INST_DETAIL = ["금융투자", "보험", "투신(사모)", "은행", "기타금융", "연기금", "기타법인"]
_GUBUN = {"1000": "금융투자", "2000": "보험", "3000": "투신(사모)", "3100": "투신(사모)", "4000": "은행",
          "5000": "기타금융", "6000": "연기금", "7000": "기타법인", "7100": "기타법인",
          "8000": "개인", "9000": "외국인", "9001": "외국인"}


def parse_market_trend(payload) -> pd.DataFrame:
    """stock.naver.com 시장 투자자별 매매동향 → date, 개인, 외국인, 기관, 금융투자 … 기타법인 (원 단위 그대로)."""
    content = (payload or {}).get("content") if isinstance(payload, dict) else payload
    rows = []
    for c in content or []:
        bd = str(c.get("bizdate") or "")
        if not re.fullmatch(r"\d{8}", bd):
            continue
        row = {"date": pd.Timestamp(int(bd[:4]), int(bd[4:6]), int(bd[6:]))}
        for k in ["개인", "외국인"] + INST_DETAIL:
            row[k] = 0.0
        seen = False
        for a in c.get("netAmounts") or []:
            key = _GUBUN.get(str(a.get("investorGubun")))
            v = _num(a.get("diffValue"))
            if key and v is not None:
                row[key] += v
                seen = True
        if seen:
            row["기관"] = sum(row[k] for k in INST_DETAIL if k != "기타법인")
            rows.append(row)
    cols = ["date"] + INVESTORS + INST_DETAIL
    return pd.DataFrame(rows, columns=cols).sort_values("date").drop_duplicates("date").reset_index(drop=True)


def _scale_to_eok(df: pd.DataFrame, ref: dict | None) -> pd.DataFrame:
    """API 금액 단위를 억원으로 맞춰요. 지수 요약의 당일 순매수(억원)가 있으면 그걸로 단위를 맞추고,
    없으면 크기로 짐작해요(원 → ÷1억, 백만원 → ÷100)."""
    if df.empty:
        return df
    cols = INVESTORS + INST_DETAIL
    div = None
    if ref and ref.get("bizdate"):
        hit = df[df["date"] == pd.to_datetime(str(ref["bizdate"]), format="%Y%m%d", errors="coerce")]
        if not hit.empty:
            ratios = [abs(hit.iloc[0][k] / ref[k]) for k in INVESTORS if ref.get(k) and hit.iloc[0][k]]
            if ratios:
                r = sorted(ratios)[len(ratios) // 2]
                div = min((1, 100, 1e8), key=lambda d: abs((r / d) - 1) if r else 9e9)
    if div is None:
        med = max(df[k].abs().median() for k in INVESTORS)
        div = 1e8 if med > 1e9 else (100 if med > 5e4 else 1)
    out = df.copy()
    out[cols] = out[cols] / div
    return out


def parse_investor_trend(text: str) -> list[dict]:
    """(예전) 네이버 투자자별 매매동향 HTML(일별, 억원) → [{date, 개인, 외국인, 기관}, ...]"""
    header = [_strip_tags(h).replace(" ", "") for h in re.findall(r"<th[^>]*>(.*?)</th>", text, re.S)]

    def col(name, default):
        for i, h in enumerate(header):
            if h.startswith(name):
                return i
        return default

    idx = {"개인": col("개인", 1), "외국인": col("외국인", 2), "기관": col("기관", 3)}
    rows = []
    for tr in re.split(r"<tr[\s>]", text):
        tds = [_strip_tags(t) for t in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if not tds:
            continue
        m = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{2})", tds[0].strip())
        if not m:
            continue
        row = {"date": pd.Timestamp(2000 + int(m.group(1)), int(m.group(2)), int(m.group(3)))}
        for name, i in idx.items():
            row[name] = to_num(tds[i]) if i < len(tds) else None
        if all(row[n] is not None for n in INVESTORS):
            rows.append(row)
    return rows


def fetch_investor_flows(overview: dict | None = None) -> dict[str, pd.DataFrame]:
    """코스피·코스닥 일별 투자자별 순매수(억원): 개인·외국인·기관 + 기관 세부(금융투자·투신·연기금 등)."""
    cols = ["date"] + INVESTORS + INST_DETAIL
    out = {}
    for market, code in MARKETS.items():
        if MOCK:
            rng = _rng(market)
            rows = []
            for dt in pd.bdate_range(end=now_kst().date(), periods=20):
                det = {k: float(rng.randint(-2500, 2500)) for k in INST_DETAIL}
                inst = sum(v for k, v in det.items() if k != "기타법인")
                f = float(rng.randint(-8000, 8000))
                rows.append({"date": dt, "개인": -(f + inst + det["기타법인"]), "외국인": f, "기관": inst, **det})
            out[market] = pd.DataFrame(rows, columns=cols)
            continue
        payload = _get_json([f"{STOCK_API}/domestic/market/trend/daily"],
                            params={"tradeType": "KRX", "marketType": code, "bizdate": now_kst().strftime("%Y%m%d"),
                                    "startIdx": 0, "pageSize": 30})
        df = parse_market_trend(payload)
        if not df.empty:
            out[market] = _scale_to_eok(df, ((overview or {}).get(market) or {}).get("deal"))
            continue
        rows = []   # 새 API가 안 되면 예전 HTML 페이지로 한 번 더
        for page in (1, 2):
            try:
                r = session.get(INVESTOR_URL, params={"bizdate": now_kst().strftime("%Y%m%d"),
                                                      "sosok": INVESTOR_MARKETS[market], "page": page}, timeout=8)
                r.raise_for_status()
                rows += parse_investor_trend(decode(r.content))
            except requests.RequestException:
                break
        df = pd.DataFrame(rows, columns=["date"] + INVESTORS)
        for k in INST_DETAIL:
            df[k] = float("nan")
        out[market] = df[cols].drop_duplicates("date").sort_values("date").reset_index(drop=True)
    return out


# ─────────────────────────── 투자자별 매매동향(종목별) ───────────────────────────
TREND_COLS = ["date", "close", "개인", "외국인", "기관", "외국인보유율", "개인금액", "외국인금액", "기관금액"]
_trend_cache: dict[str, tuple[float, pd.DataFrame]] = {}
TREND_TTL = 600


def parse_stock_trend(payload) -> pd.DataFrame:
    """종목 trend 응답(배열) → date, close, 개인·외국인·기관 순매수 수량(주), 외국인보유율, 금액 추정(억원)."""
    items = payload if isinstance(payload, list) else ((payload or {}).get("content") or (payload or {}).get("result") or [])
    rows = []
    for it in items or []:
        bd = re.sub(r"\D", "", str(it.get("bizdate") or it.get("localTradedAt") or ""))[:8]
        if len(bd) != 8:
            continue
        close = _num(it.get("closePrice"))
        row = {"date": pd.Timestamp(int(bd[:4]), int(bd[4:6]), int(bd[6:])), "close": close,
               "개인": _num(it.get("individualPureBuyQuant")), "외국인": _num(it.get("foreignerPureBuyQuant")),
               "기관": _num(it.get("organPureBuyQuant")), "외국인보유율": _num(it.get("frgnHoldRatio") or it.get("foreignerHoldRatio"))}
        if row["개인"] is None and row["외국인"] is not None and row["기관"] is not None:
            row["개인"] = None  # 개인이 없는 응답도 있어요(기타법인 때문에 역산하지 않음)
        for k in INVESTORS:
            row[f"{k}금액"] = row[k] * close / 1e8 if (row[k] is not None and close) else None
        rows.append(row)
    df = pd.DataFrame(rows, columns=TREND_COLS)
    return df.sort_values("date").drop_duplicates("date").reset_index(drop=True)


def mock_trend(code: str, days: int = 20) -> pd.DataFrame:
    rng = _rng("trend" + code)
    hist = mock_history(code).tail(days)
    rows = []
    hold = rng.uniform(2, 50)
    for d, c in zip(hist["date"], hist["close"]):
        f, i = rng.randint(-300_000, 300_000), rng.randint(-200_000, 200_000)
        hold = max(0.1, hold + rng.uniform(-0.3, 0.3))
        rows.append({"date": d, "close": c, "개인": -(f + i), "외국인": f, "기관": i, "외국인보유율": hold,
                     "개인금액": -(f + i) * c / 1e8, "외국인금액": f * c / 1e8, "기관금액": i * c / 1e8})
    return pd.DataFrame(rows, columns=TREND_COLS)


_bg_pool = ThreadPoolExecutor(max_workers=6)     # 화면을 멈추지 않고 뒤에서 새로 받는 일꾼
_trend_refreshing: set[str] = set()


def _refresh_trend(code: str, days: int):
    old = _trend_cache.get(code)
    try:
        df = _fetch_stock_trend_now(code, days)
        if df.empty and old is not None and not old[1].empty:   # 새로 받기 실패 → 예전 값 두고 1분 뒤 다시
            _trend_cache[code] = (_time.time() - TREND_TTL + 60, old[1])
    finally:
        _trend_refreshing.discard(code)


def fetch_stock_trend(code: str, days: int = 20) -> pd.DataFrame:
    """종목 하나의 최근 일별 개인·외국인·기관 순매수. 10분 동안 기억해요.

    (속도) 10분이 지난 종목은 기다리지 않고 예전 값을 먼저 보여준 뒤, 뒤에서 새로 받아요.
    """
    hit = _trend_cache.get(code)
    if hit:
        if _time.time() - hit[0] >= TREND_TTL and code not in _trend_refreshing:
            _trend_refreshing.add(code)
            _bg_pool.submit(_refresh_trend, code, days)
        return hit[1]
    return _fetch_stock_trend_now(code, days)


def _fetch_stock_trend_now(code: str, days: int = 20) -> pd.DataFrame:
    if MOCK:
        df = mock_trend(code, days)
    else:
        payload = _get_json([f"{STOCK_API}/domestic/detail/{code}/trend", f"{M_API}/stock/{code}/trend"],
                            params={"tradeType": "KRX", "startIdx": 0, "pageSize": days}, timeout=6)
        df = parse_stock_trend(payload)
    # 못 받은 종목(빈 표)은 10분이 아니라 1분 뒤에 다시 받아요
    _trend_cache[code] = (_time.time() - (TREND_TTL - 60 if df is None or df.empty else 0), df)
    return df


def fetch_stock_trends(codes, workers: int = 12) -> dict[str, pd.DataFrame]:
    codes = [c for c in codes if is_kr(c)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        out = dict(zip(codes, pool.map(fetch_stock_trend, codes)))
    miss = [c for c, d in out.items() if d is None or d.empty]
    if miss and not MOCK and len(miss) < len(codes):        # 일부만 빠졌으면(네이버가 잠깐 막음) 천천히 한 번 더
        _time.sleep(1.5)
        with ThreadPoolExecutor(max_workers=4) as pool:
            out.update(zip(miss, pool.map(_fetch_stock_trend_now, miss)))
    return out


_TS_MEMO: dict = {}


def trend_summary(df: pd.DataFrame | None) -> dict:
    """표에 넣을 값(_trend_summary_calc). ⚡ 같은 수급 표(같은 객체·같은 길이)면 지난 계산을 그대로 써요
    (리스트·급상승·종가배팅 탭이 새로고침마다 수백 종목을 다시 계산했어요)."""
    if df is None or df.empty:
        return _trend_summary_calc(df)
    k = id(df)
    hit = _TS_MEMO.get(k)
    if hit is not None and hit[0] is df and hit[1] == len(df):
        return dict(hit[2])
    out = _trend_summary_calc(df)
    if len(_TS_MEMO) > 6000:
        _TS_MEMO.clear()
    _TS_MEMO[k] = (df, len(df), out)
    return dict(out)


def _trend_summary_calc(df: pd.DataFrame | None) -> dict:
    """표에 넣을 값: 최근 거래일 순매수 금액(억원), 5일 누적, 외국인·기관 연속 순매수 일수."""
    out = {"flow_date": None, **{f"flow_{k}": None for k in INVESTORS}, **{f"flow5_{k}": None for k in INVESTORS},
           "streak_외국인": None, "streak_기관": None}
    if df is None or df.empty:
        return out
    last = df.iloc[-1]
    out["flow_date"] = last["date"]
    for k in INVESTORS:
        out[f"flow_{k}"] = last[f"{k}금액"]
        s5 = df.tail(5)[f"{k}금액"].dropna()
        out[f"flow5_{k}"] = float(s5.sum()) if not s5.empty else None
    for k in ("외국인", "기관"):
        n = 0
        for v in reversed(df[k].tolist()):
            if v is None or pd.isna(v) or v == 0:
                break
            if n == 0:
                sign = v > 0
            elif (v > 0) != sign:
                break
            n += 1
        out[f"streak_{k}"] = (n if sign else -n) if n else 0
    return out


# ─────────────────────────── 이름으로 코드 찾기 ───────────────────────────
def search_stock(name: str) -> list[tuple[str, str]]:
    """네이버 검색 자동완성 → [(코드, 이름), ...] (국내 종목만)."""
    found: list[tuple[str, str]] = []

    def walk(node):
        if isinstance(node, dict):
            code, nm = node.get("code"), node.get("name")
            if isinstance(code, str) and isinstance(nm, str) and is_kr(code) and (code, nm) not in found:
                found.append((code, nm))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(_get_json([AUTOCOMPLETE_M_URL], params={"query": name, "target": "stock"}, timeout=6))
    if not found:
        walk(_get_json([AUTOCOMPLETE_URL], params={"q": name, "target": "stock"}, timeout=6))
    return found


def resolve_codes(names) -> tuple[dict[str, str], dict[str, list[tuple[str, str]]]]:
    """이름이 똑같은(공백·괄호 무시) 국내 종목만 코드로 인정해요. (찾은 것, 못 찾은 것의 후보)"""
    names = list(names)
    if MOCK:
        return {n: f"9{int(hashlib.md5(n.encode()).hexdigest()[:5], 16) % 100000:05d}" for n in names}, {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(search_stock, names))
    ok, miss = {}, {}
    for n, cands in zip(names, results):
        exact = [c for c, nm in cands if normalize_name(nm) == normalize_name(n)]
        if exact:
            ok[n] = exact[0]
        else:
            miss[n] = cands[:3]
    return ok, miss


_metrics_memo: dict[str, tuple] = {}


def _metrics_cached(code: str, hist, quote, monthly, bo_mode: str, official: dict | None = None) -> dict:
    """일봉·월봉이 같은 객체이고 시세(현재가·전일·고가·저가)도 그대로면 지난 계산 결과를 다시 써요.
    장 마감 뒤나 거래가 뜸한 종목은 30초마다 다시 계산하지 않아도 돼요."""
    qkey = (quote.get("price"), quote.get("prev"), quote.get("high"), quote.get("low")) if quote else None
    today = now_kst().date()
    okey = (official.get("high52"), official.get("low52")) if official else None
    m = _metrics_memo.get(code)
    if (m and m[0] is hist and m[1] is monthly and m[2] == qkey and m[3] == today and m[4] == bo_mode
            and m[5] == okey):
        return m[6]
    res = compute_metrics(hist, quote, today=today, bo_mode=bo_mode, monthly=monthly, official=official)
    _metrics_memo[code] = (hist, monthly, qkey, today, bo_mode, okey, res)
    return res


# ─────────────────────────── 실시간 거래량 · 섹터 거래대금 쏠림 ───────────────────────────
SESSION_MIN = 390   # 09:00~15:30


def session_frac(now: datetime | None = None) -> float:
    """정규장 중 지금까지 지난 비율(0.05~1). 장 전·장 뒤·주말은 1(하루치 전체)."""
    now = now or now_kst()
    if not is_trading_day(now.date()):
        return 1.0
    t = now.hour * 60 + now.minute - 9 * 60
    if t <= 0 or t >= SESSION_MIN:
        return 1.0
    return max(0.05, t / SESSION_MIN)


def live_volume(hist: pd.DataFrame | None, quote: dict | None, metrics: dict) -> dict:
    """오늘(또는 최근 거래일) 거래량·거래대금과 평소(직전 20일 평균, 지금 시각까지로 환산) 대비 배수."""
    out = {"vol_live": None, "tv_live": None, "tv_x": None, "vol_src": None}
    price = metrics.get("price")
    vol, val, src = None, None, None
    if quote and quote.get("volume"):
        vol, val, src = float(quote["volume"]), quote.get("value"), "실시간"
    elif hist is not None and not hist.empty and "volume" in hist:
        v = hist["volume"].iloc[-1]
        if v == v:
            vol, src = float(v), "최근 거래일"
            price = float(hist["close"].iloc[-1])
    if not vol or not price:
        return out
    est = price * vol
    tv = est
    if val:   # 네이버 누적 거래대금: 원 단위면 그대로, 백만원 단위면 환산. 어긋나면 현재가×거래량
        for mult in (1.0, 1e6):
            if 0.5 <= val * mult / est <= 2.0:
                tv = val * mult
                break
    tv20 = metrics.get("tv20")
    frac = session_frac() if src == "실시간" else 1.0
    out.update(vol_live=vol, tv_live=tv, vol_src=src,
               tv_x=(tv / (tv20 * frac)) if tv20 else None)
    return out


def sector_money(df: pd.DataFrame, by: str = "group", top_names: int = 3) -> pd.DataFrame:
    """섹터(세부 분류 또는 산업)별 지금 거래대금 합계, 비중, 평소 대비 배수, 등락, 거래대금 상위 종목."""
    d = df[pd.to_numeric(df.get("tv_live"), errors="coerce").notna()].copy() if "tv_live" in df else df.iloc[0:0]
    if d.empty:
        return pd.DataFrame(columns=["sector", "tv", "share", "x", "chg", "n", "up", "down", "top"])
    d["tv_live"] = pd.to_numeric(d["tv_live"], errors="coerce")
    d["tv_base"] = pd.to_numeric(d["tv_live"] / d["tv_x"], errors="coerce")
    total = d["tv_live"].sum()
    rows = []
    for key, g in d.groupby(by):
        tv = g["tv_live"].sum()
        has = g["tv_base"].notna() & (g["tv_base"] > 0)
        base = g.loc[has, "tv_base"].sum() if has.any() else None
        tv_b = g.loc[has, "tv_live"].sum() if has.any() else None
        chg = pd.to_numeric(g["change"], errors="coerce")
        w = (chg * g["tv_live"]).sum() / g.loc[chg.notna(), "tv_live"].sum() if chg.notna().any() else None
        top = g.sort_values("tv_live", ascending=False).head(top_names)
        rows.append({
            "sector": key, "tv": tv, "share": tv / total * 100 if total else None,
            "x": (tv_b / base) if base else None, "chg": w,
            "n": len(g), "up": int((chg > 0).sum()), "down": int((chg < 0).sum()),
            "top": " · ".join(f"{r['name']}({r['change']:+.1f}%)" if r["change"] == r["change"] else r["name"]
                              for _, r in top.iterrows()),
        })
    return pd.DataFrame(rows).sort_values("tv", ascending=False).reset_index(drop=True)


def is_halted(hist: pd.DataFrame | None, quote: dict | None, days: int = 5) -> bool:
    """거래정지(또는 사실상 거래가 없는) 종목: 최근 5거래일 거래량이 모두 0이고 오늘도 거래가 없어요.
    이런 종목은 가격이 멈춰 있어서 52주 최고 = 현재가, 신고가까지 0%처럼 보이지만 실제로는 살 수 없어요."""
    if hist is None or len(hist) < days or "volume" not in hist:
        return False
    # (2026.10.28) 상장폐지·장기 정지: 실시간 시세가 없고 마지막 일봉이 30일 넘게 지났으면(예: 연우, 2024.3에 멈춤)
    A = _hist_arrays(hist) if "date" in hist and "close" in hist and "high" in hist and "low" in hist else None
    if not (quote and quote.get("price")):
        try:
            last = A["d"][-1].astype(object) if A is not None else pd.Timestamp(hist["date"].iloc[-1]).date()
            if (now_kst().date() - last).days > 30:
                return True
        except (KeyError, ValueError, TypeError):
            pass
    v = A["v"][-days:] if A is not None else hist["volume"].to_numpy()[-days:]
    try:
        if (np.nan_to_num(v.astype(float)) > 0).any():
            return False
    except (TypeError, ValueError):
        return False
    return not (quote and (quote.get("volume") or 0) > 0)


def build_table(stocks: list[dict], histories: dict, quotes: dict,
                shares: dict | None = None, fx: dict | None = None, bo_mode: str = "line",
                monthlies: dict | None = None, official52: dict | None = None) -> pd.DataFrame:
    rows = []
    for s in stocks:
        naver_name, hist, error = histories.get(s["code"], (None, empty_frame(), "조회 안 됨"))
        metrics = _metrics_cached(s["code"], hist, quotes.get(s["code"]), (monthlies or {}).get(s["code"]), bo_mode,
                                  (official52 or {}).get(s["code"]))
        market, currency = market_of(s["code"])
        n_shares = (shares or {}).get(s["code"])
        cap_local = metrics["price"] * n_shares if (metrics["price"] and n_shares) else None
        rate = (fx or {}).get(currency)
        live = live_volume(hist, quotes.get(s["code"]), metrics)
        rows.append({
            **s,
            **metrics,
            **live,
            "halted": is_halted(hist, quotes.get(s["code"])),
            "market": market,
            "currency": currency,
            "url": quote_url(s["code"]),
            "shares": n_shares,
            "cap_local": cap_local,
            "cap_krw": cap_local * rate if (cap_local and rate) else None,
            "naver_name": naver_name,
            "name_ok": name_matches(s["name"], naver_name),
            "error": error if metrics["price"] is None else None,
        })
    # (메모리) 계산 기억에는 일봉 표가 같이 붙어 있어요. 화면에서 빠진 종목 것은 지워야 일봉 메모리가 실제로 비워져요
    live = {s["code"] for s in stocks}
    for c in [c for c in _metrics_memo if c not in live]:
        _metrics_memo.pop(c, None)
    return add_leader_ranks(add_rs_ranks(pd.DataFrame(rows)))


LEADER_RS_MIN = 70


def add_leader_ranks(df: pd.DataFrame) -> pd.DataFrame:
    """섹터(세부 분류) 안 주도주 순위. 원칙: 그 섹터에서 가장 강하고(RS) 시총이 크고 거래량이 많은(거래대금) 종목.

    국내 종목끼리 분류마다 RS·시가총액·20일 평균 거래대금을 각각 백분위로 바꿔 똑같이 1/3씩 더해요.
    값이 없는 항목은 그 분류에서 가장 낮은 것으로 쳐요(모르는 걸 좋게 보지 않기). 1위 = 대장주.
    단, '가장 강한 종목'이 먼저라서 RS 70 미만은 시총·거래대금이 아무리 커도 RS 70 이상 종목들 뒤로 가요.
    분류에 RS 70 이상이 하나도 없으면 대장주가 없어요(lead_ok=False).
    """
    df = df.copy()
    for col in ("lead_rank", "lead_n", "lead_score", "lead_rs_rank", "lead_cap_rank", "lead_tv_rank"):
        df[col] = np.nan
    df["lead_ok"] = False
    if df.empty:
        return df
    kr = df["code"].map(is_kr) & df["price"].notna()
    sub = df.loc[kr, ["group", "rs", "cap_krw", "tv20"]].copy()
    if sub.empty:
        return df
    # (속도) 분류별 순위를 groupby로 한 번에 계산해요(예전엔 분류마다 반복)
    g = sub.groupby("group")
    score = pd.Series(0.0, index=sub.index)
    for key, col in (("lead_rs_rank", "rs"), ("lead_cap_rank", "cap_krw"), ("lead_tv_rank", "tv20")):
        vals = pd.to_numeric(sub[col], errors="coerce")
        sub[col] = vals
        df.loc[sub.index, key] = vals.groupby(sub["group"]).rank(ascending=False, method="min", na_option="bottom")
        score += vals.groupby(sub["group"]).rank(pct=True, method="average").fillna(0.0) / 3
    rs = sub["rs"].fillna(-1)
    strong = rs >= LEADER_RS_MIN
    tmp = pd.DataFrame({"group": sub["group"], "weak": ~strong, "neg_score": -score.round(9), "neg_rs": -rs},
                       index=sub.index).sort_values(["group", "weak", "neg_score", "neg_rs"], kind="mergesort")
    df.loc[tmp.index, "lead_rank"] = tmp.groupby("group").cumcount().to_numpy() + 1
    df.loc[sub.index, "lead_score"] = score
    df.loc[sub.index, "lead_ok"] = strong.to_numpy()
    df.loc[sub.index, "lead_n"] = g["group"].transform("size").to_numpy()
    return df


def sector_leaders(df: pd.DataFrame, groups) -> pd.DataFrame:
    """분류마다 주도주 1위 행."""
    d = df[df["group"].isin(list(groups)) & (df["lead_rank"] == 1) & (df["lead_ok"] == True)]  # noqa: E712
    return d.sort_values("lead_score", ascending=False)


# 주도섹터 판정 기준(효석 원칙: 주도섹터 = 52주 신고가 종목 2개↑ — 여기에 '진짜' 조건을 깐깐하게 더해요)
LEAD_RULES = {
    "hold_pct": 8.0,       # 신고가를 찍은 뒤 지금도 고가에서 8%(1R) 안에 있어야 '살아 있는' 신고가
    "min_cap": 3000e8,     # 시총 3,000억↑ (아주 작은 종목은 섹터를 대표 못 함)
    "min_tv20": 30e8,      # 20일 평균 거래대금 30억↑ (거래 안 되는 종목 제외)
    "min_ratio": 0.15,     # 섹터(시총 3,000억↑ 종목) 중 신고가 비율 15%↑ …
    "ratio_free_n": 4,     # … 단, 신고가 종목이 4개↑면 비율은 안 봐요(큰 섹터)
    "min_med_rs": 60,      # 섹터 RS 중앙값 60↑ (섹터 전체가 시장보다 강해야)
    "leader_tv20": 100e8,  # 대장주: 신고가 종목 중 1개↑가 20일 평균 거래대금 100억↑ 또는 시총 1조↑
    "leader_cap": 1e12,
}
_FAKE_GROUP_WORDS = ("확인 중", "기타", "스팩", "리포트")


def _real_group(g) -> bool:
    g = str(g or "")
    return bool(g) and g not in NON_SECTOR_GROUPS and not any(w in g for w in _FAKE_GROUP_WORDS)


def leading_report(df: pd.DataFrame, recent_days: int, min_count: int = 2, rules: dict | None = None, dedup: bool = True) -> dict:
    """섹터별 주도섹터 판정 근거. {섹터: {ok, n, n_sec, ratio, med_rs, leader, why[], sub}} — 신고가 1개↑ 섹터만."""
    r_ = {**LEAD_RULES, **(rules or {})}
    if df is None or df.empty or "days_since_high" not in df:
        return {}
    d = df[df["code"].map(is_kr)]
    if dedup:                       # 테마처럼 한 종목이 여러 묶음에 드는 표는 dedup=False(줄 번호는 겹치지 않게)
        d = d.drop_duplicates("code")
    if "halted" in d:
        d = d[d["halted"] != True]  # noqa: E712
    d = d[d["group"].map(_real_group)]
    num = lambda c: pd.to_numeric(d[c], errors="coerce") if c in d else pd.Series(np.nan, index=d.index)  # noqa: E731
    cap, tv20, rs, toh, dsh = num("cap_krw"), num("tv20"), num("rs"), num("to_high"), num("days_since_high")
    tv20 = tv20.fillna(num("tv_live"))          # 20일 평균이 없으면 오늘 거래대금으로
    big = cap >= r_["min_cap"]
    hit = (dsh <= recent_days) & big & (tv20.fillna(0) >= r_["min_tv20"]) & (toh.fillna(99) <= r_["hold_pct"])
    out = {}
    where = d.groupby("group", sort=False).indices
    alld = (d, cap, tv20, rs, dsh, big, hit)
    for g in d.loc[dsh <= recent_days, "group"].unique():
        d, cap, tv20, rs, dsh, big, hit = (x.iloc[where[g]] for x in alld)      # 이 섹터 줄만 꺼내서 계산(전체 표를 섹터마다 훑지 않게)
        in_g = pd.Series(True, index=d.index)
        sub = d[hit]
        n, n_sec = len(sub), int((in_g & big).sum())
        ratio = n / n_sec if n_sec else 0.0
        mrs = rs[in_g & big].median()
        med_rs = None if mrs != mrs else float(mrs)
        lead = None
        if n:
            t = sub.assign(_k=tv20[sub.index].fillna(0)).sort_values("_k", ascending=False)
            top = t.iloc[0]
            if t["_k"].iloc[0] >= r_["leader_tv20"] or (cap[top.name] or 0) >= r_["leader_cap"]:
                lead = str(top["name"])
        why = []
        n_raw = int((in_g & (dsh <= recent_days)).sum())
        if n < min_count:
            why.append(f"살아 있는 신고가 {n}개(기준 {min_count}개↑)" + (f" · 소형·거래 적음·밀림 제외 {n_raw - n}개" if n_raw > n else ""))
        if n < r_["ratio_free_n"] and ratio < r_["min_ratio"]:
            why.append(f"섹터 {n_sec}종목 중 {ratio * 100:.0f}%만 신고가(기준 {r_['min_ratio'] * 100:.0f}%↑)")
        if med_rs is not None and med_rs < r_["min_med_rs"]:
            why.append(f"섹터 RS 중앙값 {med_rs:.0f}(기준 {r_['min_med_rs']}↑)")
        if n and lead is None:
            why.append("거래대금 100억↑·시총 1조↑ 대장주 없음")
        out[g] = {"ok": not why, "n": n, "n_raw": n_raw, "n_sec": n_sec, "ratio": ratio, "med_rs": med_rs,
                  "leader": lead, "why": why, "sub": sub}
    return out


def leading_groups(df: pd.DataFrame, recent_days: int, min_count: int = 2, rules: dict | None = None):
    """주도섹터: 최근 recent_days 거래일 안 52주 신고가를 쓰고 지금도 고가 8% 안에서 버티는 시총 3,000억↑·
    거래대금 30억↑ 종목이 min_count개↑ + 섹터 안 신고가 비율 15%↑(4개↑면 면제) + 섹터 RS 중앙값 60↑ + 대장주(거래대금 100억↑ 또는 시총 1조↑).
    반환: [(섹터, 신고가 종목 표)] — 종목 수 많은 순."""
    rep = leading_report(df, recent_days, min_count, rules)
    out = [(g, x["sub"].sort_values("gap", ascending=False) if "gap" in x["sub"] else x["sub"])
           for g, x in rep.items() if x["ok"]]
    out.sort(key=lambda x: (-len(x[1]), x[0]))
    return out


def market_status(quotes: dict) -> str:
    statuses = [q.get("status") for q in quotes.values() if q.get("status")]
    if statuses:
        top = max(set(statuses), key=statuses.count)
        return {"OPEN": "장중", "CLOSE": "장 마감"}.get(top, top)
    now = now_kst()
    if is_trading_day(now.date()) and time(9, 0) <= now.time() <= time(15, 30):
        return "장중(추정)"
    return "장 마감(추정)"


# ─────────────────────────── 가짜 데이터(테스트용) ───────────────────────────
def _rng(code: str) -> random.Random:
    return random.Random(int(hashlib.md5(code.encode()).hexdigest()[:8], 16))


def mock_history(code: str, count: int = 520) -> pd.DataFrame:
    rng = _rng(code)
    dates = pd.bdate_range(end=now_kst().date(), periods=count)
    price = rng.uniform(3_000, 200_000)
    drift = rng.uniform(-0.002, 0.004)
    rows = []
    for d in dates:
        o = price
        c = max(100.0, price * (1 + rng.gauss(drift, 0.025)))
        hi = max(o, c) * (1 + abs(rng.gauss(0, 0.01)))
        lo = min(o, c) * (1 - abs(rng.gauss(0, 0.01)))
        rows.append((d.strftime("%Y%m%d"), round(o), round(hi), round(lo), round(c), rng.randint(10_000, 5_000_000)))
        price = c
    if rng.random() < 0.12:        # 거래량 폭발 탭 확인용: 몇 달 조용하다가 최근 며칠 터진 모양
        k = rng.randint(1, 4)
        base = rng.randint(50_000, 300_000)
        for i in range(len(rows) - 110, len(rows)):
            r = list(rows[i])
            r[5] = int(base * rng.uniform(0.6, 1.4)) if i < len(rows) - k else int(base * rng.uniform(3, 9))
            rows[i] = tuple(r)
    return rows_to_frame(rows)


_mock_hist: dict[str, pd.DataFrame] = {}


def mock_quote(code: str) -> dict:
    hist = _mock_hist.get(code)
    if hist is None:
        hist = _mock_hist[code] = mock_history(code)
    last = hist.iloc[-1]
    return {"price": float(last["close"]), "prev": float(hist.iloc[-2]["close"]),
            "high": float(last["high"]), "low": float(last["low"]), "status": "OPEN",
            "volume": float(last["volume"]) * _rng(code + "v").uniform(0.3, 2.5)}


# ─────────────────────────── 실적(영업이익·EPS) 정배열 ───────────────────────────
FIN_TTL = 12 * 3600          # 실적은 자주 안 바뀌어서 종목마다 12시간 기억
_fin_cache: dict[str, tuple[float, dict | None]] = {}
FIN_ROWS = {"영업이익": "op", "EPS": "eps", "매출액": "sales"}


def _fin_label(title: str) -> str | None:
    t = re.sub(r"\s+", "", title or "")
    if t.startswith("영업이익") and "률" not in t and "증가" not in t:
        return "op"
    if t.startswith("EPS"):
        return "eps"
    if t.startswith("매출액") and "증가" not in t:
        return "sales"
    return None


def _period_label(title: str, is_est: bool) -> str:
    m = re.search(r"(\d{4})[.\-/]?(\d{1,2})?", title or "")
    if not m:
        return title
    return m.group(1) + ("(E)" if is_est else "")


def parse_fin_mobile(obj) -> pd.DataFrame:
    """네이버 모바일 finance/annual JSON → period·is_est·op·eps·sales 표."""
    info = (obj or {}).get("financeInfo") or obj or {}
    titles = info.get("trTitleList") or []
    rows = info.get("rowList") or []
    if not titles or not rows:
        return pd.DataFrame()
    recs = []
    for t in titles:
        key = t.get("key")
        is_est = str(t.get("isConsensus", "N")).upper() == "Y" or "(E)" in str(t.get("title", ""))
        rec = {"key": key, "period": _period_label(str(t.get("title", key)), is_est), "is_est": is_est}
        for row in rows:
            lab = _fin_label(row.get("title", ""))
            if not lab or lab in rec:
                continue
            cell = (row.get("columns") or {}).get(key) or {}
            rec[lab] = _num(cell.get("value") if isinstance(cell, dict) else cell)
        recs.append(rec)
    return pd.DataFrame(recs).sort_values("key").reset_index(drop=True)


def parse_fin_html(text: str) -> pd.DataFrame:
    """네이버 PC 종목 메인의 '기업실적분석' 표에서 연간 열만 뽑아요(앞 4열이 연간)."""
    m = re.search(r'class="section cop_analysis".*?</table>', text or "", re.S)
    if not m:
        return pd.DataFrame()
    block = m.group(0)
    thead = re.search(r"<thead>(.*?)</thead>", block, re.S)
    tbody = re.search(r"<tbody>(.*?)</tbody>", block, re.S)
    if not thead or not tbody:
        return pd.DataFrame()
    heads = [_strip_tags(h).strip() for h in re.findall(r"<th[^>]*>(.*?)</th>", thead.group(1), re.S)]
    periods = [h for h in heads if re.match(r"\d{4}\.\d{2}", h)]
    annual = periods[:4]
    if not annual:
        return pd.DataFrame()
    recs = [{"key": re.sub(r"\D", "", p)[:6], "period": _period_label(p, "(E)" in p), "is_est": "(E)" in p}
            for p in annual]
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tbody.group(1), re.S):
        th = re.search(r"<th[^>]*>(.*?)</th>", tr, re.S)
        if not th:
            continue
        lab = _fin_label(_strip_tags(th.group(1)))
        if not lab or lab in recs[0]:
            continue
        tds = [_strip_tags(td).strip() for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        for i, rec in enumerate(recs):
            rec[lab] = _num(tds[i]) if i < len(tds) else None
    return pd.DataFrame(recs)


def fetch_financials(code: str) -> pd.DataFrame | None:
    """연간 매출액·영업이익(억원)·EPS(원), 실적과 컨센서스(E). 모바일 API → PC 페이지 순서로 시도."""
    if not is_kr(code):
        return None
    now = _time.time()
    hit = _fin_cache.get(code)
    if hit and now - hit[0] < FIN_TTL:
        return hit[1]
    if MOCK:
        df = mock_financials(code)
    else:
        df = pd.DataFrame()
        obj = _get_json([f"https://m.stock.naver.com/api/stock/{code}/finance/annual"])
        if obj:
            try:
                df = parse_fin_mobile(obj)
            except Exception:  # 응답 형식이 바뀐 경우
                df = pd.DataFrame()
        if df.empty or df.get("op") is None or df["op"].isna().all():
            try:
                r = session.get("https://finance.naver.com/item/main.naver", params={"code": code}, timeout=8)
                df = parse_fin_html(decode(r.content))
            except requests.RequestException:
                df = pd.DataFrame()
    df = df if (df is not None and not df.empty) else None
    _fin_cache[code] = (now, df)
    return df


def fetch_financials_many(codes, workers: int = 8) -> dict[str, pd.DataFrame | None]:
    codes = [c for c in codes if is_kr(c)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(zip(codes, pool.map(fetch_financials, codes)))


def _earnings_trend_pd(df: pd.DataFrame | None, actual_years: int = 3) -> dict:
    """영업이익·EPS가 최근 실적 N년 + 컨센서스(E) 전 구간에서 해마다 증가(정배열)하는지.

    - 실적 연도는 최근 actual_years년, 전망(E)은 있는 만큼 전부
    - 전망(E)이 하나도 없으면 판정 불가(None) — 앞으로도 우상향인지 확인할 수 없어서
    - 마지막 실적 연도 값이 0 이하(적자)면 정배열로 보지 않아요
    """
    out = {"earn_ok": None, "op_ok": None, "eps_ok": None, "earn_span": None, "n_est": 0}
    if df is None or df.empty or "op" not in df or "eps" not in df:
        return out
    act = df[~df["is_est"]].dropna(subset=["op", "eps"], how="all").tail(actual_years)
    est = df[df["is_est"]]
    out["n_est"] = int(est[["op", "eps"]].notna().any(axis=1).sum())
    seq = pd.concat([act, est])

    def rising(col):
        vals = seq[col].dropna().tolist()
        n_act = act[col].notna().sum()
        n_est = est[col].notna().sum()
        if n_act < actual_years or n_est == 0:
            return None
        if act[col].dropna().iloc[-1] <= 0:
            return False
        return all(b > a for a, b in zip(vals, vals[1:]))

    out["op_ok"], out["eps_ok"] = rising("op"), rising("eps")
    out["earn_ok"] = out["op_ok"]          # 효석 원칙(12/5): 판정은 영업이익 정배열만 — EPS는 참고로만 보여 줘요
    periods = seq["period"].tolist()
    out["earn_span"] = f"{periods[0]}~{periods[-1]}" if periods else None
    return out


def earnings_trend(df: pd.DataFrame | None, actual_years: int = 3) -> dict:
    """영업이익 정배열 판정(EPS는 참고 표시, _earnings_trend_pd와 똑같은 규칙). ⚡ pandas 대신 배열로 계산해서 수십 배 빨라요
    (매수 신호·후보 탭이 새로고침마다 수백 종목을 판정해요)."""
    out = {"earn_ok": None, "op_ok": None, "eps_ok": None, "earn_span": None, "n_est": 0}
    if df is None or df.empty or "op" not in df or "eps" not in df:
        return out
    est_m = df["is_est"].to_numpy(dtype=bool)
    op = pd.to_numeric(df["op"], errors="coerce").to_numpy(dtype=float)
    eps = pd.to_numeric(df["eps"], errors="coerce").to_numpy(dtype=float)
    per = df["period"].tolist() if "period" in df else [None] * len(df)
    n = len(df)
    act = [i for i in range(n) if not est_m[i] and not (op[i] != op[i] and eps[i] != eps[i])][-actual_years:] if actual_years > 0 else []
    est = [i for i in range(n) if est_m[i]]
    out["n_est"] = sum(1 for i in est if op[i] == op[i] or eps[i] == eps[i])
    seq = act + est

    def rising(a):
        n_act = sum(1 for i in act if a[i] == a[i])
        n_e = sum(1 for i in est if a[i] == a[i])
        if n_act < actual_years or n_e == 0:
            return None
        last = [a[i] for i in act if a[i] == a[i]][-1]
        if last <= 0:
            return False
        vals = [a[i] for i in seq if a[i] == a[i]]
        return all(b > x for x, b in zip(vals, vals[1:]))

    out["op_ok"], out["eps_ok"] = rising(op), rising(eps)
    out["earn_ok"] = out["op_ok"]          # 효석 원칙(12/5): 판정은 영업이익 정배열만 — EPS는 참고로만 보여 줘요
    periods = [per[i] for i in seq]
    out["earn_span"] = f"{periods[0]}~{periods[-1]}" if periods else None
    return out


def mock_financials(code: str) -> pd.DataFrame:
    rng = _rng(code + "fin")
    op, eps, base = rng.uniform(100, 5000), rng.uniform(300, 8000), 2023
    recs = []
    for i in range(6):
        g = rng.uniform(-0.15, 0.4)
        op, eps = op * (1 + g), eps * (1 + g + rng.uniform(-0.05, 0.05))
        recs.append({"key": f"{base + i}12", "period": f"{base + i}" + ("(E)" if i >= 3 else ""),
                     "is_est": i >= 3, "op": round(op), "eps": round(eps), "sales": round(op * 12)})
    return pd.DataFrame(recs)


# ─────────────────────────── 일·주·월봉 신고가(52주 · 역대) ───────────────────────────
NH_KEYS = ("nh52_d", "nh52_w", "nh52_m", "ath_d", "ath_w", "ath_m", "ath_price", "ath_ok")


def fetch_monthly(code: str, count: int = 600) -> pd.DataFrame:
    """상장 이후 전체 월봉(역대 최고가 계산용). 국내는 네이버, 해외는 야후."""
    if MOCK:
        d = mock_history(code, 520)
        return d.groupby(d["date"].dt.to_period("M")).agg(date=("date", "first"), high=("high", "max")).reset_index(drop=True)
    try:
        if is_kr(code):
            r = session.get(FCHART_URL, params={"symbol": code, "timeframe": "month", "count": count, "requestType": 0},
                            timeout=8)
            r.raise_for_status()
            return parse_fchart(decode(r.content))[1]
        import yfinance as yf
        return normalize_yf(yf.Ticker(code).history(period="max", interval="1mo", auto_adjust=False))
    except Exception:
        return empty_frame()


# ─────────────────────────── 앱 안 캔들 차트(일·주·월봉) ───────────────────────────
CHART_TF = {"일봉": ("day", 800, "5y", "1d"), "주봉": ("week", 520, "10y", "1wk"), "월봉": ("month", 400, "max", "1mo")}


def _resample(d: pd.DataFrame, rule: str) -> pd.DataFrame:
    g = d.set_index("date").resample(rule)
    out = pd.DataFrame({"open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
                        "close": g["close"].last(), "volume": g["volume"].sum()}).dropna(subset=["close"])
    first_day = d.set_index("date")["close"].resample(rule).apply(lambda x: x.index.min() if len(x) else pd.NaT)
    out.index = first_day.loc[out.index].values
    return out.rename_axis("date").reset_index()


def fetch_chart(code: str, tf: str = "일봉") -> pd.DataFrame:
    """캔들 차트용 봉(날짜·시가·고가·저가·종가·거래량). 국내는 네이버, 해외는 야후. 못 받으면 빈 표."""
    kind, count, period, interval = CHART_TF.get(tf, CHART_TF["일봉"])
    if MOCK:
        d = mock_history(code, 520)
        return d if tf == "일봉" else _resample(d, "W-FRI" if tf == "주봉" else "MS")
    try:
        if is_kr(code) or code in ("KOSPI", "KOSDAQ", "KPI200"):       # 국내 종목 · 코스피·코스닥 지수
            r = session.get(FCHART_URL, params={"symbol": code, "timeframe": kind, "count": count, "requestType": 0},
                            timeout=8)
            r.raise_for_status()
            return parse_fchart(decode(r.content))[1]
        got = _yf_batch([code], period, interval)
        if code in got and not got[code].empty:
            return got[code]
        import yfinance as yf
        return normalize_yf(yf.Ticker(code).history(period=period, interval=interval, auto_adjust=False))
    except Exception:
        return empty_frame()


def fetch_chart_full(code: str) -> pd.DataFrame:
    """상장 이후 전체 일봉(수정주가) — 홈 관심종목 차트가 6개월~전체 기간·일/주/월봉을 브라우저에서 바로 바꾸게.
    국내는 네이버 fchart(count를 넉넉히 → 있는 만큼 다 와요), 해외는 야후 max. 못 받으면 3년 일봉이라도."""
    if MOCK:
        return mock_history(code, 900)
    try:
        if is_kr(code) or code in ("KOSPI", "KOSDAQ", "KPI200"):
            r = session.get(FCHART_URL, params={"symbol": code, "timeframe": "day", "count": 12000, "requestType": 0},
                            timeout=12)
            r.raise_for_status()
            d = parse_fchart(decode(r.content))[1]
        else:
            import yfinance as yf
            d = normalize_yf(yf.Ticker(code).history(period="max", interval="1d", auto_adjust=False))
        if d is not None and len(d):
            return d
    except Exception:
        pass
    return fetch_chart(code, "일봉")


def chart_with_live(bars: pd.DataFrame, quote: dict | None, tf: str, today: date | None = None) -> pd.DataFrame:
    """실시간 시세로 마지막 봉을 고치거나(오늘·이번 주·이번 달), 장중인데 봉이 없으면 새로 붙여요."""
    if bars is None or bars.empty or not quote or not quote.get("price"):
        return bars
    today = today or now_kst().date()
    price = float(quote["price"])
    hi = max(float(quote.get("high") or price), price)
    lo = min(float(quote.get("low") or price), price)
    vol = quote.get("volume")
    b = bars.copy()
    for c in ("open", "high", "low", "close", "volume"):
        b[c] = pd.to_numeric(b[c], errors="coerce").astype(float)
    last = pd.Timestamp(b["date"].iloc[-1]).date()
    same = {"일봉": last == today,
            "주봉": last.isocalendar()[:2] == today.isocalendar()[:2],
            "월봉": (last.year, last.month) == (today.year, today.month)}.get(tf, False)
    if same:
        i = b.index[-1]
        b.loc[i, "close"] = price
        b.loc[i, "high"] = max(b.loc[i, "high"], hi)
        b.loc[i, "low"] = min(b.loc[i, "low"], lo)
        if tf == "일봉" and vol and not (b.loc[i, "volume"] >= vol):
            b.loc[i, "volume"] = float(vol)
    elif quote.get("status") == "OPEN" and _is_session_now(today):
        b = pd.concat([b, pd.DataFrame([{"date": pd.Timestamp(today), "open": price, "high": hi, "low": lo,
                                         "close": price, "volume": float(vol) if vol else np.nan}])],
                      ignore_index=True)
    return b


def fetch_monthlies(codes, workers: int = 12) -> dict[str, pd.DataFrame]:
    codes = list(codes)
    kr = [c for c in codes if is_kr(c)]
    os_ = [c for c in codes if not is_kr(c)]
    out: dict[str, pd.DataFrame] = {}
    if kr:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            out.update(zip(kr, pool.map(fetch_monthly, kr)))
    if os_:
        got = _yf_batch(os_, "max", "1mo")
        out.update(got)
        rest = [t for t in os_ if t not in out]
        if rest and (got or len(rest) <= 10):      # 야후가 아예 막혔으면 하나씩 다시 두드리지 않아요
            with ThreadPoolExecutor(max_workers=4) as pool:
                out.update(zip(rest, pool.map(fetch_monthly, rest)))
    return {c: out.get(c) for c in codes}


def _monthly_arrays(monthly: pd.DataFrame | None):
    if monthly is None or monthly.empty:
        return None
    return monthly["date"].values.astype("datetime64[D]"), monthly["high"].to_numpy(dtype=float)


def _newhigh_np(dts: np.ndarray, high: np.ndarray, mon) -> dict:
    out = {k: None for k in NH_KEYS}
    if len(dts) == 0:
        return out
    today = dts[-1]
    t = today.astype(object)                               # datetime.date
    starts = {
        "d": today,
        "w": today - np.timedelta64(t.weekday(), "D"),
        "m": np.datetime64(t.replace(day=1), "D"),
    }
    mon_ok = mon is not None
    old_max = None
    if mon_ok:
        old = mon[1][mon[0] < starts["m"]]
        old_max = float(np.nanmax(old)) if len(old) else None
    for k, st_ in starts.items():
        bar = dts >= st_
        if not bar.any():
            continue
        before = ~bar
        n_before = int(before.sum())
        bar_high = float(np.nanmax(high[bar]))
        w52 = before & (dts >= st_ - np.timedelta64(364, "D"))
        if n_before >= 200 and w52.any():
            out[f"nh52_{k}"] = bool(bar_high > float(np.nanmax(high[w52])))
        # 역대: 일봉에 있는 과거 + 월봉에 있는 그 이전 전체
        cands = [float(np.nanmax(high[before]))] if n_before else []
        if old_max is not None:
            cands.append(old_max)
        if cands and (mon_ok or n_before < 200):
            out[f"ath_{k}"] = bool(bar_high > max(cands))
    hist_max = float(np.nanmax(high))
    if mon_ok:
        hist_max = max(hist_max, float(np.nanmax(mon[1])))
    out["ath_price"] = hist_max
    out["ath_ok"] = mon_ok
    return out


def newhigh_flags(h: pd.DataFrame, monthly: pd.DataFrame | None = None) -> dict:
    """지금 봉(오늘 일봉·이번 주 주봉·이번 달 월봉)의 고가가 52주 신고가인지, 역대 신고가인지.

    - 52주: 그 봉이 시작되기 전 52주(364일) 최고가를 그 봉 고가가 넘었는지
    - 역대: 그 봉이 시작되기 전 상장 이후 전체 최고가를 넘었는지(월봉으로 과거 전체를 봐요)
    """
    if h is None or h.empty:
        return {k: None for k in NH_KEYS}
    return _newhigh_np(pd.to_datetime(h["date"]).values.astype("datetime64[D]"),
                       h["high"].to_numpy(dtype=float), _monthly_arrays(monthly))


# ─────────────────────────── 시장신호(지수 신호등 · 지수 RS) ───────────────────────────
SIGNAL_TEXT = {"G": "상승 추세", "Y": "경계", "R": "하락 추세"}


def ma_signal(df: pd.DataFrame | None, n: int = 20, slope_days: int = 5) -> dict | None:
    """지수와 n일선으로 매긴 신호등.

    - 초록(G): 지수가 n일선 위 + n일선이 올라가는 중(5거래일 전보다 높음)
    - 빨강(R): 지수가 n일선 아래 + n일선이 내려가는 중
    - 노랑(Y): 둘 중 하나만 맞을 때(선 위인데 선이 꺾였거나, 선 아래인데 선은 아직 올라가는 중)
    """
    if df is None or len(df) < n + slope_days:
        return None
    close = df["close"].astype(float)
    ma = close.rolling(n).mean()
    last, ma_now, ma_prev = float(close.iloc[-1]), float(ma.iloc[-1]), float(ma.iloc[-1 - slope_days])
    above, rising = last >= ma_now, ma_now >= ma_prev
    code = "G" if (above and rising) else ("R" if (not above and not rising) else "Y")
    return {"code": code, "text": SIGNAL_TEXT[code], "ma": ma_now, "dist": (last / ma_now - 1) * 100,
            "above": above, "rising": rising}


def index_rs(index_df: pd.DataFrame | None, board: pd.DataFrame) -> dict:
    """지수의 RS: 지수 수익률을 보드 국내 종목들 수익률 분포에 놓고 1~99로. 종목 RS와 같은 잣대."""
    out = {"rs": None, "rs_1m": None, "rs_3m": None, "rs_6m": None, "rs_12m": None}
    if index_df is None or len(index_df) < 30 or board is None or board.empty:
        return out
    close = index_df["close"].astype(float).reset_index(drop=True)
    last = float(close.iloc[-1])
    rets = {}
    for key, n in (("ret_1m", 21), ("ret_3m", 63), ("ret_6m", 126), ("ret_9m", 189), ("ret_12m", 250)):
        rets[key] = (last / float(close.iloc[-1 - n]) - 1) * 100 if len(close) > n else None
    mine = {"rs": rs_raw_score(rets), "rs_1m": rets["ret_1m"], "rs_3m": rets["ret_3m"], "rs_6m": rets["ret_6m"], "rs_12m": rets["ret_12m"]}
    kr = board[board["code"].map(is_kr)]
    for col, raw in (("rs", "rs_raw"), ("rs_1m", "ret_1m"), ("rs_3m", "ret_3m"), ("rs_6m", "ret_6m"), ("rs_12m", "ret_12m")):
        v = mine[col]
        vals = pd.to_numeric(kr.get(raw), errors="coerce").dropna() if raw in kr else pd.Series(dtype=float)
        if v is None or len(vals) < 2:
            continue
        pct = ((vals < v).sum() + 0.5 * (vals == v).sum()) / len(vals)
        out[col] = round(pct * 98 + 1)
    return out


# ─────────────────────────── 매수 후보(효석 매매 원칙) ───────────────────────────
# 원칙(내가 정한 규칙) — 바꾸지 않는 조건
#   시장: 코스피·코스닥이 60일선 이하면 쉰다 / 주도섹터(분류 안 52주 신고가 2종목 이상)가 있을 때만 돌파매매
#   종목: 1stage = 정배열 + 52주 신고가 돌파, RS 70 이상, 단기 과열(이평선 이격 과다) 피하기, ADX 20 이상(추세),
#         3stage 돌파봉 = 큰 거래량 + 강한 종가(DCR), 너무 작은 종목 제외, 매출·영업이익·순이익 균형 성장
#   리스크: 1R 손절 8%(ATR이 8% 이상이면 ATR까지), 1회 위험 계좌의 1.5%, 최대 8종목, 3R에서 절반 익절
# 숫자로 정해 주지 않은 기준(돌파 후 며칠, 20일선 이격 %, 거래량 배수, DCR %, 최소 시총)은 기본값이고 앱에서 바꿀 수 있어요.
BUY_DEFAULTS = {
    "rs_min": 70,          # 원칙
    "adx_min": 20,         # 원칙
    "fresh_days": 5,       # 기본값: 돌파(유지 1일) 후 5거래일 이내만
    "max_ext": 15.0,       # 기본값: 20일선 대비 +15% 넘게 뜬 종목은 과열로 제외
    "vol_mult": 1.5,       # 기본값: 돌파일 거래량 ≥ 직전 50일 평균 × 1.5
    "dcr_min": 70.0,       # 기본값: 돌파일 종가가 그날 고저 범위의 위쪽 30% 안
    "min_cap": 3000.0,     # 기본값: 시총 3,000억원 이상(억원)
    "top_n": 1,            # 원칙: 섹터에서 가장 강한 주도주(1위)만. 2~3으로 넓힐 수 있어요
    "first_only": False,   # 켜면 52주 안 첫 돌파만(원칙: 첫 돌파가 가장 좋음 → 기본은 첫 돌파를 맨 위로 정렬)
    "stop_pct": 8.0,       # 원칙
    "risk_pct": 1.5,       # 원칙
    "max_pos": 8,          # 원칙
    "units": 3,            # 원칙: 한 종목 최대 비중(위험 1.5% ÷ 손절 8% ≈ 19%)을 3유닛(약 6% · 12% · 18%)으로 나눠 점진 배팅
    "unit_level": 1,       # 지금 단계: 성공하면 한 칸 올리고, 손절하면 한 칸 내려요(1~3)
}

BUY_RULES = [   # (키, 표시 이름)
    ("market", "지수 60일선 위(코스피·코스닥)"),
    ("leader", "주도섹터 소속"),
    ("top", "섹터 주도주(RS·시총·거래대금 종합 순위)"),
    ("breakout", "52주 신고가 돌파 유지(최근)"),
    ("aligned", "정배열(강한 종목은 면제)"),
    ("rs", "RS(70↑ · 코스피·코스닥 RS보다 위)"),
    ("ext", "과열 아님(20일선 이격)"),
    ("adx", "ADX 추세"),
    ("volume", "돌파일 거래량"),
    ("dcr", "돌파일 종가 강도(DCR)"),
    ("cap", "시가총액"),
    ("earn", "실적 정배열(영업이익, EPS는 참고)"),
]


def buy_checks(r, market_ok: bool | None, market_text: str, leaders: set, p: dict, earn=None,
               idx_rs: dict | None = None) -> dict:
    """한 종목의 조건별 (통과 True/False/모름 None, 설명)."""
    def num(v):
        return None if v is None or (isinstance(v, float) and v != v) else v

    c = {}
    c["market"] = (market_ok, market_text)
    c["leader"] = (r["group"] in leaders, "주도섹터" if r["group"] in leaders else "주도섹터 아님")
    lr, ln = num(r.get("lead_rank")), num(r.get("lead_n"))
    if lr is None:
        c["top"] = (None, "순위 모름")
    else:
        parts = [f"{lab} {int(num(r.get(k)))}위" for lab, k in (("RS", "lead_rs_rank"), ("시총", "lead_cap_rank"),
                                                              ("거래대금", "lead_tv_rank")) if num(r.get(k)) is not None]
        ok = bool(r.get("lead_ok"))
        head = ("👑 대장주" if lr == 1 else f"섹터 {int(lr)}위") if ok else f"섹터 {int(lr)}위(RS 70 미만)"
        c["top"] = (ok and lr <= p.get("top_n", 1), f"{head}/{int(ln)}종목 ({', '.join(parts)})")
    days = num(r.get("bo_days"))
    if r.get("h52_fixed") is True and num(r.get("h52_diff")) is not None:
        c["breakout"] = (None, f"판정 보류 — 일봉 최고가가 네이버 52주 최고가와 {r.get('h52_diff'):+.1f}% 달라요(HTS 확인)")
    elif r.get("bo_status") == "유지" and days is not None:
        nth = num(r.get("bo_nth"))
        nth_txt = (" · 52주 안 첫 돌파" if nth == 1 else f" · 52주 안 {int(nth)}번째 돌파") if nth else ""
        ok = days <= p["fresh_days"] and (nth == 1 or not p.get("first_only"))
        c["breakout"] = (ok, f"돌파 유지 {int(days)}일째{nth_txt}")
    else:
        c["breakout"] = (False, f"이탈 {int(days)}일" if r.get("bo_status") == "이탈" and days else "돌파 아님")
    # RS: 70 이상 + 코스피·코스닥 지수 RS보다 모두 높아야(시장보다 강한 종목). 지수 RS를 모르면 통과 아님
    rs = num(r.get("rs"))
    idx_rs = idx_rs or {}
    known = {k: v for k, v in idx_rs.items() if v is not None}
    if rs is None:
        c["rs"] = (None, "RS 없음")
    elif len(known) < len(idx_rs) or not idx_rs:
        c["rs"] = (None, f"RS {rs:.0f} · 지수 RS 모름")
    else:
        beat = all(rs > v for v in known.values())
        idx_txt = " · ".join(f"{k} {v:.0f}" for k, v in known.items())
        c["rs"] = (rs >= p["rs_min"] and beat, f"RS {rs:.0f} (지수 {idx_txt})")
    # 정배열: 강한 종목(RS 조건 통과) + 52주 신고가 돌파면 정배열이 아니어도 괜찮아요
    if r.get("aligned") is True:
        c["aligned"] = (True, "정배열")
    elif c["rs"][0] is True and r.get("bo_status") == "유지":
        c["aligned"] = (True, "정배열 아님 — 강한 종목 + 신고가 돌파라 허용")
    else:
        c["aligned"] = (False, "정배열 아님(RS 조건·돌파 중 하나가 안 돼서 면제 안 됨)")
    ext = num(r.get("dist_ma20"))
    c["ext"] = (None if ext is None else ext <= p["max_ext"], f"20일선 {ext:+.1f}%" if ext is not None else "-")
    adx = num(r.get("adx"))
    c["adx"] = (None if adx is None else adx >= p["adx_min"], f"ADX {adx:.0f}" if adx is not None else "-")
    vr = num(r.get("bo_vol_ratio"))
    c["volume"] = (None if vr is None else vr >= p["vol_mult"], f"거래량 {vr:.1f}배" if vr is not None else "돌파일 없음")
    dcr = num(r.get("bo_dcr"))
    c["dcr"] = (None if dcr is None else dcr >= p["dcr_min"], f"DCR {dcr:.0f}%" if dcr is not None else "돌파일 없음")
    cap = num(r.get("cap_krw"))
    c["cap"] = (None if cap is None else cap / 1e8 >= p["min_cap"], format_krw(cap) + "원" if cap is not None else "시총 모름")
    if earn is None:
        c["earn"] = (None, "실적 미확인")
    else:
        ok = earn.get("earn_ok")
        c["earn"] = (ok, {True: "정배열", False: "정배열 아님", None: "판정 불가(전망 없음)"}[ok])
    return c


def position_plan(price: float, atr: float | None, equity: float | None, p: dict) -> dict:
    """1R 손절(8%, ATR이 8% 이상이면 ATR), 3R 목표가, 수량.
    수량: 계좌 1.5% 위험 기준 '최대' 수량(≈19%)을 3유닛으로 나눠, 지금 유닛 단계만큼만 사요(1유닛 ≈6%, 2유닛 ≈12%, 3유닛 ≈18%)."""
    stop_pct = p["stop_pct"]
    if atr is not None and atr == atr and atr >= p["stop_pct"]:
        stop_pct = float(atr)
    out = {"stop_pct": stop_pct, "stop_price": price * (1 - stop_pct / 100),
           "target_price": price * (1 + 3 * stop_pct / 100), "shares": None, "amount": None, "weight": None,
           "mkt_unit": p.get("mkt_up20") is True}
    if equity and price:
        risk_won = equity * p["risk_pct"] / 100
        shares = int(risk_won // (price * stop_pct / 100))
        shares = min(shares, int(equity // price))           # 계좌보다 크게는 못 사요
        units = max(1, int(p.get("units", 3)))
        level = min(max(1, int(p.get("unit_level", units))), units)
        # 원칙: 진입 때 지수가 20일선 위면 시장 유닛 +1(종목당 위험 1.5%는 넘지 않게 최대 유닛까지만)
        if p.get("mkt_up20") is True:
            level = min(units, level + 1)
        full = shares
        shares = int(full * level / units)
        scout_pct = p.get("scout_pct")
        if scout_pct:
            # 원칙(12/5): 코스피·코스닥이 60일선 아래면 본매매(유닛)는 쉬고 정찰병 크기(계좌 약 scout_pct%)만
            shares = min(full, int(equity * float(scout_pct) / 100 // price))
            level = None
        out.update(shares=shares, amount=shares * price, weight=shares * price / equity * 100,
                   full_shares=full, full_weight=full * price / equity * 100, unit_level=level, units=units,
                   scout=bool(scout_pct))
    return out


def buy_screen(df: pd.DataFrame, market_ok: bool | None, market_text: str, leaders: set, p: dict,
               fins: dict | None = None, intraday: bool = False, idx_rs: dict | None = None) -> pd.DataFrame:
    """국내 종목만. tier: 매수 가능 / 종가 확인 / 1개 미충족. 나머지는 빼요."""
    rows = []
    for _, r in df[df["code"].map(is_kr) & df["price"].notna()].iterrows():
        earn = earnings_trend(fins.get(r["code"]), p.get("earn_years", 3)) if fins is not None else None
        c = buy_checks(r, market_ok, market_text, leaders, p, earn, idx_rs)
        # fins=None(1차 거르기)일 때는 실적을 아직 안 봤으니 빼고 세요. 실적은 남은 후보만 받아서 2차로 확인해요.
        fails = [k for k, _ in BUY_RULES if (k != "earn" or fins is not None) and c[k][0] is not True]
        stock_fails = [k for k in fails if k != "market"]
        if len(stock_fails) > 1:
            continue
        if not stock_fails:
            if market_ok is not True:
                tier = "시장 대기"
            elif intraday and r.get("bo_days") == 1:
                tier = "종가 확인"
            else:
                tier = "매수 가능"
        else:
            tier = "1개 미충족"
        rows.append({"code": r["code"], "name": r["name"], "group": r["group"], "tier": tier,
                     "fails": stock_fails, "checks": c, "row": r})
    order = {"매수 가능": 0, "종가 확인": 1, "시장 대기": 2, "1개 미충족": 3}
    # 같은 등급 안에서는 52주 안 첫 돌파 → 돌파가 최근일수록 → RS 높은 순
    def nth(x):
        v = x["row"].get("bo_nth")
        return 99 if v is None or v != v else int(v)
    def lr(x):
        v = x["row"].get("lead_rank")
        return 99 if v is None or v != v else int(v)
    # 같은 등급 안에서는 대장주(섹터 순위) → 52주 안 첫 돌파 → 최근 돌파 → RS 높은 순
    rows.sort(key=lambda x: (order[x["tier"]], lr(x), nth(x), x["row"].get("bo_days") or 99,
                             -(x["row"].get("rs") or 0)))
    return pd.DataFrame(rows, columns=["code", "name", "group", "tier", "fails", "checks", "row"])



# ─────────────────────────── 섹터 안 급상승 엔진 · 차기 주도섹터 ───────────────────────────
NON_SECTOR_GROUPS = {"스팩", "기타(동전주·정리매매 등)", "신규상장"}   # 업종이 아니라서 섹터 비교에서 빼요(신규상장 = 상장 시기로 묶은 칸)
_flow_memo: dict = {}


def _flow_table(trends: dict | None) -> pd.DataFrame:
    """종목별 외국인·기관 순매수(억원) 5일·20일 합과 연속일수. 같은 수급 묶음이면 한 번만 계산."""
    key = id(trends)
    hit = _flow_memo.get("v")
    if hit is not None and hit[0] == key and hit[1] is trends:
        return hit[2]
    out = _flow_table_now(trends)
    _flow_memo["v"] = (key, trends, out)
    return out


def _flow_table_now(trends: dict | None) -> pd.DataFrame:
    rows = []
    for code, t in (trends or {}).items():
        if t is None or t.empty:
            continue
        sm = trend_summary(t)
        r = {"code": code, "streak_f": sm["streak_외국인"], "streak_i": sm["streak_기관"]}
        for k, lab in (("외국인", "f"), ("기관", "i")):
            col = t[f"{k}금액"]
            r[f"{lab}5"] = float(col.tail(5).dropna().sum()) if col.tail(5).notna().any() else np.nan
            r[f"{lab}20"] = float(col.tail(20).dropna().sum()) if col.tail(20).notna().any() else np.nan
        rows.append(r)
    return pd.DataFrame(rows, columns=["code", "streak_f", "streak_i", "f5", "f20", "i5", "i20"])


MOM_WEIGHTS = {"flow": 0.30, "rs": 0.25, "candle": 0.20, "break": 0.25}


def op_growth(fin: pd.DataFrame | None, year: int | None = None) -> dict:
    """올해(E 포함) 영업이익이 작년 실적보다 늘었는지. 원칙: 영업이익이 늘지 않는 종목은 강해도 배제.

    - 증가: 올해 > 작년이고 올해가 흑자(적자에서 흑자로 바뀐 것도 증가로 봐요)
    - 올해 값이 없거나 작년 값이 없으면 판정 불가(None) → 배제 쪽으로 처리
    """
    year = year or now_kst().year
    yo = _year_op(fin)
    a, b = yo.get(year - 1), yo.get(year)
    if a is None or b is None:
        return {"op_up": None, "op_g": None, "op_txt": "영업이익 확인 불가"}
    up = bool(b > a and b > 0)
    if a > 0:
        g = (b / a - 1) * 100
        txt = f"영업익 {g:+.0f}%"
    else:
        g = None
        txt = "흑자전환" if b > 0 else "적자"
    return {"op_up": up, "op_g": g, "op_txt": txt}


def momentum_engine(df: pd.DataFrame, trends: dict | None, fresh_days: int = 5,
                    fins: dict | None = None, require_op: bool = False) -> pd.DataFrame:
    """섹터 안에서 가장 빠르게 치고 올라오는 종목 점수(0~100).

    국내 종목 전체를 기준으로 네 가지를 각각 백분위로 바꿔 가중 평균해요.
    - 수급(30%): 외국인+기관 5일 순매수 ÷ 시가총액
    - RS(25%): 1개월 RS 수준 + RS 가속(1개월 RS − 종합 RS, 최근이 더 강할수록 +)
    - 캔들(20%): 오늘 거래량 배수(50일 평균 대비) + 오늘 종가 위치(DCR)
    - 저항 돌파(25%): 52주 신고가 돌파 fresh_days일 이내면 만점, 아니면 52주 고가에 가까울수록 높게
    수급 데이터가 없는 종목은 나머지 셋으로만 계산해요(mom_noflow=True).
    섹터 순위(mom_rank)는 같은 분류 국내 종목끼리 점수 순서예요.
    """
    d = df[df["code"].map(is_kr) & df["price"].notna() & ~df["group"].isin(NON_SECTOR_GROUPS)].copy()
    if d.empty:
        return d
    ft = _flow_table(trends)
    d = d.merge(ft, on="code", how="left")
    cap = pd.to_numeric(d["cap_krw"], errors="coerce")
    d["fi5"] = d[["f5", "i5"]].sum(axis=1, min_count=1)
    d["fi20"] = d[["f20", "i20"]].sum(axis=1, min_count=1)
    d["fi5_pct"] = d["fi5"] * 1e8 / cap * 100

    def pct(col):
        v = pd.to_numeric(col, errors="coerce")
        return v.rank(pct=True, method="average") * 100

    d["rs_accel"] = pd.to_numeric(d["rs_1m"], errors="coerce") - pd.to_numeric(d["rs"], errors="coerce")
    d["s_flow"] = pct(d["fi5_pct"])
    d["s_rs"] = (pct(d["rs_1m"]) + pct(d["rs_accel"])) / 2
    d["s_candle"] = (pct(d["vol_today"]) + pct(d["dcr_today"])) / 2
    fresh = (d["bo_status"] == "유지") & (pd.to_numeric(d["bo_days"], errors="coerce") <= fresh_days)
    d["s_break"] = (pct(d["gap"]) * 0.9).where(~fresh, 100.0)
    parts = {"flow": "s_flow", "rs": "s_rs", "candle": "s_candle", "break": "s_break"}
    num = sum(d[c].fillna(0) * MOM_WEIGHTS[k] for k, c in parts.items())
    den = sum(d[c].notna() * MOM_WEIGHTS[k] for k, c in parts.items())
    d["mom"] = (num / den.where(den > 0)).round(1)
    d["mom_noflow"] = d["s_flow"].isna()
    yr = now_kst().year
    og = [op_growth((fins or {}).get(c), yr) for c in d["code"]]
    d["op_up"] = [x["op_up"] for x in og]
    d["op_g"] = [x["op_g"] for x in og]
    d["op_txt"] = [x["op_txt"] for x in og]
    if require_op:   # 점수는 전체 기준 그대로, 순위는 영업이익이 늘어나는 종목끼리
        d = d[d["op_up"] == True].copy()  # noqa: E712
        if d.empty:
            return d
    d["mom_rank"] = d.groupby("group")["mom"].rank(ascending=False, method="first")
    d["mom_n"] = d.groupby("group")["code"].transform("count")
    return d


def _year_op(fin: pd.DataFrame | None) -> dict:
    if fin is None or fin.empty or "op" not in fin:
        return {}
    out = {}
    for k, v in zip(fin["key"].astype(str), fin["op"]):
        if len(k) >= 4 and k[:4].isdigit() and v is not None and v == v:
            out[int(k[:4])] = float(v)
    return out


_yo_memo: dict = {}


def _year_ops(fins: dict | None) -> dict:
    """{종목: {연도: 영업이익}}. 같은 실적 묶음이면 한 번만 계산."""
    hit = _yo_memo.get("v")
    if hit is not None and hit[0] is fins:
        return hit[1]
    out = {c: _year_op(f) for c, f in (fins or {}).items()}
    _yo_memo["v"] = (fins, out)
    return out


# ─────────────────────────── 👑 주도주 찾기 — 깡토 4강 RS(2026.11.18 학습) ───────────────────────────
# 주도주 = 반에서 제일 잘한 우등생. 다만 기준은 '등수'가 아니라 '반 평균(시장 RS)보다 잘했나'.
#   ① RS line(2분법): 지수보다 강한가 O/X — 지수 RS보다 낮으면 관심종목에서 뺀다
#   ② RS 점수(100분율)는 시장 RS만 넘으면 같은 후보 — 95와 80을 숫자로 경쟁시키지 않는다(너무 높으면 단기 고점일 수도)
#   ③ 깡토 가중 RS = 12개월 RS × 0.2 + 6개월 RS × 0.3 + 3개월 RS × 0.5 (최근에 무게) — 가장 좋은 흐름: 12M 높음 → 6M 쉼 → 3M 다시 높음
#   ④ 섹터 1등보다 시장 대비가 먼저 — 섹터 1등이어도 지수보다 약하면 탈락, 섹터 3등이어도 지수보다 강하면 후보
#   ⑤ 트리거가 한 방향으로 모일 때: RS(지수보다 강함) · 수급(외국인+기관) · 섹터 동반(인더스트리 액션) · 주간 차트 우상향
#   ⑥ RS가 높아도 개인 위주로 혼자 급등한 테마주(작은 종목)는 '보류'
RSL_DEFAULTS = {"w12": 0.2, "w6": 0.3, "w3": 0.5, "hot": 97, "theme_cap": 5000e8, "flow_hi": 70, "flow_lo": 60,
                "sec_beat": 0.5, "min_trig": 3}
RSL_TIERS = ["주도주 후보", "지켜보기", "보류(테마 의심)", "관심 제외"]


def kt_rs(r12, r6, r3, p: dict | None = None) -> float | None:
    """깡토 가중 RS: (12M×0.2)+(6M×0.3)+(3M×0.5). 없는 기간은 빼고 가중치를 다시 나눠요."""
    p = {**RSL_DEFAULTS, **(p or {})}
    parts = [(p["w12"], r12), (p["w6"], r6), (p["w3"], r3)]
    parts = [(w, float(v)) for w, v in parts if v is not None and v == v]
    if not parts:
        return None
    return sum(w * v for w, v in parts) / sum(w for w, _ in parts)


def rs_flow_tag(r12, r6, r3, idx: float | None = None, p: dict | None = None) -> str:
    """RS 흐름 이름: 12M·6M·3M RS 모양."""
    p = {**RSL_DEFAULTS, **(p or {})}
    ok = [v is not None and v == v for v in (r12, r6, r3)]
    if not ok[2]:
        return ""
    hi, lo = p["flow_hi"], p["flow_lo"]
    if ok[0] and ok[1] and r12 >= hi and r6 <= min(lo, r12 - 15) and r3 >= hi:
        return "🔁 쉬었다 다시 강세"
    if ok[0] and ok[1] and min(r12, r6, r3) >= hi:
        return "📈 꾸준히 강함"
    if ok[1] and r6 < lo and r3 >= hi:
        return "🌱 새로 강해짐"
    if ok[0] and r12 >= hi and idx is not None and r3 < idx:
        return "🥶 식는 중"
    return ""


def _weekly_up(hist: pd.DataFrame | None) -> bool | None:
    """주간 차트 우상향: 주봉 종가 > 10주선, 10주선이 4주 전보다 높고, 10주선 ≥ 30주선(30주가 없으면 생략)."""
    if isinstance(hist, tuple):                      # (이름, 표, 오류) 모양도 받아요
        hist = hist[1] if len(hist) > 1 else None
    if hist is None or len(hist) < 60 or "close" not in hist or "date" not in hist:
        return None
    try:
        # ⚡ pandas resample 대신 numpy로: 날짜를 주 번호로 바꿔 주마다 마지막 종가(같은 결과, 수십 배 빠름)
        d = pd.to_datetime(hist["date"]).values.astype("datetime64[D]").astype("int64")
        c = pd.to_numeric(hist["close"], errors="coerce").to_numpy(dtype=float)
        ok = np.isfinite(c)
        d, c = d[ok], c[ok]
        wk = (d + 3) // 7                            # 1970-01-01(목) 기준 → 월~일을 한 주로
        last = np.r_[wk[1:] != wk[:-1], True]
        w = c[last]
    except Exception:  # noqa: BLE001
        return None
    if len(w) < 15:
        return None
    m10 = np.convolve(w, np.ones(10) / 10, mode="valid")
    up = bool(w[-1] > m10[-1] and m10[-1] > m10[-5])
    if len(w) >= 30:
        up = up and bool(m10[-1] >= w[-30:].mean())
    return up


def rs_leader_scan(df: pd.DataFrame, histories: dict | None, trends: dict | None, idx_rs: dict,
                   leaders: set | None = None, p: dict | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """👑 주도주 찾기(깡토 4강). idx_rs = {"코스피": {"rs", "rs_3m", "rs_6m", "rs_12m"}, "코스닥": {...}}.
    반환: (종목표, 섹터표). 종목표는 국내 종목 전부(티어로 나눠요), 섹터표는 '섹터 1등 vs 시장'."""
    p = {**RSL_DEFAULTS, **(p or {})}
    leaders = leaders or set()
    d = df[df["code"].map(is_kr) & df["price"].notna() & ~df["group"].isin(NON_SECTOR_GROUPS)].copy()
    if d.empty:
        return pd.DataFrame(), pd.DataFrame()
    num = lambda c: pd.to_numeric(d[c], errors="coerce") if c in d else pd.Series(np.nan, index=d.index)  # noqa: E731
    rs, r3, r6, r12 = num("rs"), num("rs_3m"), num("rs_6m"), num("rs_12m")
    # 종목이 속한 시장의 지수 RS(모르면 두 지수 중 높은 쪽 — 엄하게)
    known = {k: v for k, v in (idx_rs or {}).items() if v and v.get("rs") is not None}
    def idx_of(mk, key="rs"):
        v = (known.get(mk) or {}).get(key)
        if v is not None:
            return v
        vals = [x.get(key) for x in known.values() if x.get(key) is not None]
        return max(vals) if vals else None
    mk = d["market"] if "market" in d else pd.Series("", index=d.index)
    d["idx_rs"] = [idx_of(m) for m in mk]
    d["idx_kt"] = [kt_rs(idx_of(m, "rs_12m"), idx_of(m, "rs_6m"), idx_of(m, "rs_3m"), p) for m in mk]
    d["kt_rs"] = [kt_rs(a, b, c, p) for a, b, c in zip(r12, r6, r3)]
    ix = pd.to_numeric(d["idx_rs"], errors="coerce")
    d["beat"] = np.where(rs.notna() & ix.notna(), rs > ix, np.nan)
    d["flow_tag"] = [rs_flow_tag(a, b, c, i, p) for a, b, c, i in zip(r12, r6, r3, ix)]
    d["hot"] = rs >= p["hot"]
    # ② 수급: 외국인+기관(스마트머니) 20일·5일 순매수 · 개인 20일
    ft = _flow_table(trends).set_index("code") if trends else pd.DataFrame()
    def g(col):
        return d["code"].map(ft[col]) if (not ft.empty and col in ft) else pd.Series(np.nan, index=d.index)
    f5, i5, f20, i20 = g("f5"), g("i5"), g("f20"), g("i20")
    have = f20.notna() | i20.notna()
    d["fi5"] = (f5.fillna(0) + i5.fillna(0)).where(f5.notna() | i5.notna())
    d["fi20"] = (f20.fillna(0) + i20.fillna(0)).where(have)
    d["f20"], d["i20"] = f20, i20
    def ind20(code):
        t = (trends or {}).get(code)
        if t is None or getattr(t, "empty", True) or "개인금액" not in t:
            return np.nan
        col = t["개인금액"].tail(20)
        return float(col.dropna().sum()) if col.notna().any() else np.nan
    d["p20"] = d["code"].map(ind20)
    d["t_flow"] = np.where(have, (d["fi20"] > 0) & (d["fi5"].fillna(0) > 0), np.nan)
    # ③ 섹터 동반: 주도섹터이거나, 섹터 종목 절반 이상이 지수보다 강하고 섹터 1개월 수익률 중앙값이 플러스
    gb = d.groupby("group")
    sec_beat = gb["beat"].apply(lambda s: pd.to_numeric(s, errors="coerce").mean())
    sec_ret = gb["ret_1m"].median() if "ret_1m" in d else pd.Series(dtype=float)
    sec_ok = {grp: bool(grp in leaders or ((sec_beat.get(grp) or 0) >= p["sec_beat"] and (sec_ret.get(grp, np.nan) or 0) > 0))
              for grp in sec_beat.index}
    d["sec_beat"] = d["group"].map(sec_beat)
    d["t_sector"] = d["group"].map(sec_ok)
    # ④ 주간 차트
    d["t_week"] = d["code"].map(lambda c: _weekly_up((histories or {}).get(c)))
    # 트리거 합계
    def tv(v):
        return v is True or v == 1 or v is np.True_
    trig = ["beat", "t_flow", "t_sector", "t_week"]
    d["n_trig"] = d[trig].apply(lambda r: sum(1 for v in r if tv(v)), axis=1)
    cap = num("cap_krw")
    d["theme"] = (rs >= 70) & (d["p20"] > 0) & (d["fi20"] < 0) & (cap < p["theme_cap"])
    def tier(r):
        if not tv(r["beat"]):
            return "관심 제외"
        if r["theme"]:
            return "보류(테마 의심)"
        return "주도주 후보" if r["n_trig"] >= p["min_trig"] else "지켜보기"
    d["rsl_tier"] = d.apply(tier, axis=1)
    order = {k: i for i, k in enumerate(RSL_TIERS)}
    d["_o"] = d["rsl_tier"].map(order)
    d = d.sort_values(["_o", "n_trig", "kt_rs"], ascending=[True, False, False]).drop(columns="_o")
    # 섹터 1등 vs 시장: 섹터 안 RS 1등이 지수보다 약하면 '섹터 1등이어도 탈락'
    srows = []
    for grp, sub in d.groupby("group"):
        if len(sub) < 2:
            continue
        sr = pd.to_numeric(sub["rs"], errors="coerce")
        if sr.notna().sum() == 0:
            continue
        top = sub.loc[sr.idxmax()]
        strong = sub[sub["beat"] == True]  # noqa: E712
        srows.append({"group": grp, "n": len(sub), "top": top["name"], "top_rs": top.get("rs"), "idx_rs": top.get("idx_rs"),
                      "top_beat": tv(top.get("beat")), "n_beat": len(strong), "beat_ratio": len(strong) / len(sub),
                      "sector_ok": sec_ok.get(grp, False), "leading": grp in leaders,
                      "beat_names": ", ".join(strong.sort_values("rs", ascending=False)["name"].head(5))})
    sec = pd.DataFrame(srows)
    if not sec.empty:
        sec = sec.sort_values(["sector_ok", "beat_ratio", "n_beat"], ascending=False).reset_index(drop=True)
    return d.reset_index(drop=True), sec


NEXT_DEFAULTS = {"near_pct": 10.0, "near_rs": 70, "min_near": 3, "min_cover": 0.5}


def next_leader_sectors(df: pd.DataFrame, fins: dict | None, trends: dict | None, leaders: set,
                        p: dict | None = None, year: int | None = None, include_all: bool = False) -> pd.DataFrame:
    """차기 주도섹터 후보. 세 조건(효석 원칙):
    1) 업종 이익증가율 상승: 분류 국내 종목 영업이익 합으로 올해(E) 증가율 > 작년 증가율, 그리고 올해 증가율 > 0
       (세 해 값이 모두 있는 종목만 더해요. 분류 종목의 절반 이상·3종목 이상이어야 판정)
    2) 수급: 외국인+기관 순매수 합이 20일·5일 모두 플러스
    3) 52주 신고가를 갈 수 있는 종목 다수: 52주 고가 대비 near_pct% 이내 + RS near_rs 이상 종목이 min_near개 이상
    """
    p = {**NEXT_DEFAULTS, **(p or {})}
    year = year or now_kst().year
    d = df[df["code"].map(is_kr) & df["price"].notna() & ~df["group"].isin(NON_SECTOR_GROUPS)]
    d = d.merge(_flow_table(trends), on="code", how="left")
    yo_all = _year_ops(fins)
    rows = []
    for g, sub in d.groupby("group"):
        n = len(sub)
        if n < 3:
            continue
        # 1) 이익증가율
        ys = [year - 2, year - 1, year, year + 1]
        sums = {y: 0.0 for y in ys}
        cover = 0
        cover_next = 0
        nxt = 0.0
        for c in sub["code"]:
            yo = yo_all.get(c, {})
            if all(y in yo for y in ys[:3]):
                cover += 1
                for y in ys[:3]:
                    sums[y] += yo[y]
                if ys[3] in yo:
                    cover_next += 1
        def growth(a, b):
            return (b / a - 1) * 100 if a and a > 0 else None
        g_prev = growth(sums[ys[0]], sums[ys[1]]) if cover else None
        g_now = growth(sums[ys[1]], sums[ys[2]]) if cover else None
        # 내년(E) 증가율: 내년 값까지 있는 종목만 따로
        s2 = s3 = 0.0
        for c in sub["code"]:
            yo = yo_all.get(c, {})
            if ys[2] in yo and ys[3] in yo and all(y in yo for y in ys[:3]):
                s2 += yo[ys[2]]
                s3 += yo[ys[3]]
        g_next = growth(s2, s3) if cover_next else None
        enough = cover >= 3 and cover / n >= p["min_cover"]
        if not enough or g_prev is None or g_now is None:
            earn_ok = None
        else:
            earn_ok = bool(g_now > g_prev and g_now > 0)
        # 2) 수급
        f5, i5 = sub["f5"].sum(min_count=1), sub["i5"].sum(min_count=1)
        f20, i20 = sub["f20"].sum(min_count=1), sub["i20"].sum(min_count=1)
        have_flow = sub["f20"].notna().sum()
        if have_flow < max(2, n // 2):
            flow_ok = None
        else:
            fi5 = (0 if pd.isna(f5) else f5) + (0 if pd.isna(i5) else i5)
            fi20 = (0 if pd.isna(f20) else f20) + (0 if pd.isna(i20) else i20)
            flow_ok = bool(fi20 > 0 and fi5 > 0)
        # 3) 52주 신고가 갈 수 있는 종목
        gap = pd.to_numeric(sub["gap"], errors="coerce")
        rs = pd.to_numeric(sub["rs"], errors="coerce")
        near = sub[(gap >= -p["near_pct"]) & (rs >= p["near_rs"])]
        near_ok = len(near) >= p["min_near"]
        oks = [earn_ok, flow_ok, near_ok]
        n_ok = sum(1 for o in oks if o is True)
        if n_ok == 3:
            tier = "주도 유지" if g in leaders else "차기 주도 후보"
        elif n_ok == 2:
            tier = "관찰"
        elif include_all:
            tier = "해당 없음"
        else:
            continue
        cap = pd.to_numeric(sub["cap_krw"], errors="coerce").sum(min_count=1)
        fi20 = (0 if pd.isna(f20) else f20) + (0 if pd.isna(i20) else i20)
        rows.append({
            "group": g, "tier": tier, "leading": g in leaders, "n": n, "n_ok": n_ok,
            "accel": (g_now - g_prev) if (earn_ok is not None) else None,
            "flow_cap": (fi20 * 1e8 / cap * 100) if (flow_ok is not None and cap and cap > 0) else None,
            "near_ratio": len(near) / n,
            "earn_ok": earn_ok, "g_prev": g_prev, "g_now": g_now, "g_next": g_next, "cover": cover,
            "flow_ok": flow_ok, "f5": f5, "i5": i5, "f20": f20, "i20": i20,
            "both20": bool((f20 or 0) > 0 and (i20 or 0) > 0) if flow_ok is not None else None,
            "near_ok": near_ok, "n_near": len(near),
            "near_names": ", ".join(near.sort_values("gap", ascending=False)["name"].head(6)),
            "years": ys,
        })
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    # 가능성 점수(0~100): 섹터끼리 백분위 — 이익 가속 40% · 수급(시총 대비 외+기 20일) 30% · 신고가 근처 강한 종목 비율 30%
    def pr(col):
        return pd.to_numeric(out[col], errors="coerce").rank(pct=True) * 100
    w = {"accel": 0.4, "flow_cap": 0.3, "near_ratio": 0.3}
    num = sum(pr(c).fillna(0) * v for c, v in w.items())
    den = sum(pr(c).notna() * v for c, v in w.items())
    out["score"] = (num / den.where(den > 0)).round(0)
    order = {"차기 주도 후보": 0, "주도 유지": 1, "관찰": 2, "해당 없음": 3}
    out["_o"] = out["tier"].map(order)
    out = out.sort_values(["_o", "score", "n_near"], ascending=[True, False, False]).drop(columns="_o")
    return out.reset_index(drop=True)



# ─────────────────────────── 로테이션 시나리오(두 바스켓) ───────────────────────────
SCENARIO_PRESETS = {
    "반도체 후공정 vs 전공정": {
        "a_name": "후공정", "b_name": "전공정",
        "a_groups": ["OSAT", "후공정 테스트 부품", "후공정 테스트 장비", "후공정 패키징·검사 장비", "패키징 소재"],
        "b_groups": ["전공정 장비", "전공정 부품", "전공정 소재", "전공정 계측"],
    },
}
SCN_WINDOWS = {"오늘": 1.0, "이번 주": 2.0, "5거래일": 2.0, "20거래일": 4.0}   # 창별 기본 기준(%)


def _closes_frame_slow(df: pd.DataFrame, histories: dict, codes) -> pd.DataFrame:
    """종목별 종가를 날짜로 맞춘 표. 오늘 봉은 현재가로 바꿔요."""
    today = pd.Timestamp(now_kst().date())
    cols = {}
    idx = df.set_index("code")
    for c in codes:
        h = histories.get(c, (None, None, None))[1]
        if h is None or h.empty:
            continue
        sr = pd.Series(h["close"].to_numpy(dtype=float), index=pd.to_datetime(h["date"]).dt.normalize())
        sr = sr[~sr.index.duplicated(keep="last")]
        p = idx["price"].get(c)
        live = idx["source"].get(c) == "실시간"
        if p is not None and p == p and live:
            if sr.index[-1] == today:
                sr.iloc[-1] = float(p)            # 일봉에 오늘이 있으면 현재가로
            elif is_trading_day(today):
                sr.loc[today] = float(p)          # 평일 장중인데 일봉에 오늘이 아직 없으면 붙여요(주말엔 안 붙임)
        cols[c] = sr
    if not cols:
        return pd.DataFrame()
    return pd.DataFrame(cols).sort_index().ffill()


_CF_BASE: dict = {}


def _closes_frame(df: pd.DataFrame, histories: dict, codes) -> pd.DataFrame:
    """종목별 종가를 날짜로 맞춘 표. 오늘 봉은 현재가로 바꿔요(_closes_frame_slow와 같은 결과).
    ⚡ 일봉 부분(하루 한 번 바뀜)은 기억해 두고, 새로고침마다 현재가만 덮어써요(800종목 표를 매번 새로 만들지 않게)."""
    today = pd.Timestamp(now_kst().date())
    use, sig = [], []
    for c in codes:
        h = histories.get(c, (None, None, None))[1]
        if h is None or h.empty:
            continue
        use.append((c, h))
        sig.append((c, len(h), h["date"].iat[-1], float(h["close"].iat[-1]), id(h)))
    if not use:
        return pd.DataFrame()
    key = (today, hash(tuple(sig)))
    base = _CF_BASE.get(key)
    if base is None:
        cols = {}
        for c, h in use:
            sr = pd.Series(h["close"].to_numpy(dtype=float), index=pd.to_datetime(h["date"]).dt.normalize())
            cols[c] = sr[~sr.index.duplicated(keep="last")]
        base = pd.DataFrame(cols).sort_index()
        has_today = {c for c, sr in cols.items() if sr.index[-1] == today}
        base = (base, has_today)
        if len(_CF_BASE) > 6:
            _CF_BASE.clear()
        _CF_BASE[key] = base
    frame, has_today = base
    idx = df.set_index("code")
    idx = idx[~idx.index.duplicated(keep="first")]
    pr = pd.to_numeric(idx["price"], errors="coerce") if "price" in idx else pd.Series(dtype=float)
    live = idx["source"].eq("실시간") if "source" in idx else pd.Series(dtype=bool)
    weekday = is_trading_day(today)
    upd = {}
    for c in frame.columns:
        p = pr.get(c)
        if p is not None and p == p and bool(live.get(c, False)) and (c in has_today or weekday):
            upd[c] = float(p)
    out = frame.copy()
    if upd:
        if today not in out.index:
            out.loc[today] = np.nan
            out = out.sort_index()
        out.loc[today, list(upd)] = list(upd.values())
    return out.ffill()


def basket_stats(df: pd.DataFrame, histories: dict, groups, window: str, trends: dict | None = None) -> dict:
    """바스켓(분류 묶음) 수익률: 시총가중(판정 기준)·동일가중·상승 종목 비율, 외국인·기관 수급, 최근 5거래일 일별."""
    sub = df[df["group"].isin(list(groups)) & df["code"].map(is_kr) & df["price"].notna()]
    out = {"n": len(sub), "ret_cap": None, "ret_eq": None, "breadth": None, "f5": None, "i5": None,
           "f20": None, "i20": None, "daily": pd.Series(dtype=float), "top": [], "codes": list(sub["code"])}
    if sub.empty:
        return out
    cl = _closes_frame(df, histories, sub["code"])
    if cl.empty or len(cl) < 3:
        return out
    last = cl.index[-1]
    if window == "오늘":
        base_i = len(cl) - 2
    elif window == "이번 주":
        monday = last - pd.Timedelta(days=last.weekday())
        before = cl.index[cl.index < monday]
        base_i = cl.index.get_loc(before[-1]) if len(before) else 0
    else:
        n = int(window.replace("거래일", ""))
        base_i = max(0, len(cl) - 1 - n)
    rets = (cl.iloc[-1] / cl.iloc[base_i] - 1) * 100
    caps = pd.to_numeric(sub.set_index("code")["cap_krw"], errors="coerce").reindex(rets.index)
    ok = rets.notna()
    w = caps.where(caps > 0)
    if w[ok].notna().sum() >= max(1, ok.sum() // 2):
        w = w.fillna(w[ok].median())
        out["ret_cap"] = float((rets[ok] * w[ok]).sum() / w[ok].sum())
    else:
        out["ret_cap"] = float(rets[ok].mean())                     # 시총을 모르면 동일가중
    out["ret_eq"] = float(rets[ok].mean())
    out["breadth"] = float((rets[ok] > 0).mean() * 100)
    daily = cl.pct_change().iloc[-5:] * 100
    wd = w.reindex(daily.columns).fillna(1.0) if w is not None else pd.Series(1.0, index=daily.columns)
    out["daily"] = (daily.mul(wd, axis=1).sum(axis=1) / daily.notna().mul(wd, axis=1).sum(axis=1)).round(2)
    names = sub.set_index("code")["name"]
    top = rets[ok].sort_values(ascending=False)
    out["top"] = [(names[c], float(top[c])) for c in top.index[:3]]
    out["bottom"] = [(names[c], float(top[c])) for c in top.index[-3:][::-1]]
    ft = _flow_table(trends)
    ft = ft[ft["code"].isin(sub["code"])]
    if not ft.empty:
        for k in ("f5", "i5", "f20", "i20"):
            out[k] = float(ft[k].sum(min_count=1)) if ft[k].notna().any() else None
    return out


def _state(r: float | None, t: float, crash: float) -> str | None:
    if r is None or r != r:
        return None
    if r >= t:
        return "강세"
    if r > -t:
        return "보합"
    if r > -crash * t:
        return "약세"
    return "급락"


# (A 상태, B 상태) → (시나리오 번호, 한 줄 판정). A = 지금 들고 있는/주도 쪽, B = 다음 후보 쪽
_SCN_MATRIX = {
    ("강세", "강세"): (3, "{A}도 가고 {B}도 간다"), ("보합", "강세"): (3, "{A} 쪽이 버티고 {B} 쪽이 간다 — 3번 쪽"),
    ("약세", "강세"): (2.5, "{A} 쪽이 덜 빠지고 {B} 쪽이 간다 — 2번 신호지만 3번 가능성"),
    ("급락", "강세"): (2, "{A} 쪽이 과하게 빠지고 {B} 쪽이 간다 — 완전한 로테이션"),
    ("강세", "보합"): (1, "{A}만 간다"), ("강세", "약세"): (1, "{A}만 간다"), ("강세", "급락"): (1, "{A}만 간다"),
    ("보합", "보합"): (0, "둘 다 방향 없음"), ("보합", "약세"): (0, "{B} 쪽이 밀리는 중 — {A} 쪽이 버티는지 확인"),
    ("보합", "급락"): (0, "{B} 쪽 급락 — {A} 쪽이 버티는지 확인"),
    ("약세", "보합"): (4, "{A} 쪽이 빠지는데 {B} 쪽도 못 간다 — 4번 초기"),
    ("급락", "보합"): (4, "{A} 쪽이 급락하고 {B} 쪽도 못 간다"),
    ("약세", "약세"): (4, "{A}·{B} 동반 약세"), ("약세", "급락"): (4, "{A}·{B} 동반 약세"),
    ("급락", "약세"): (4, "{A}·{B} 동반 약세"), ("급락", "급락"): (4, "{A}·{B} 동반 급락"),
}

SCN_INFO = {   # 번호 → (이름, 시장 해석, 행동). 효석 메모(9/27) 기준. {A}·{B}는 바스켓 이름으로 바뀌어요
    1: ("1번 · {A}만 계속", "{B} 쪽에 시간이 필요한 시장", "{A} 보유 유지(유리). {B} 쪽은 매수 후보 원칙이 뜰 때까지 관찰"),
    2: ("2번 · {A} 빠지고 {B} 감", "수급이 부족한 시장(로테이션)",
        "{A} 일부를 팔아서라도 {B} 담기. {A} 쪽이 과하게 빠지면 완벽한 섹터 로테이션장으로 보고 비중 이동"),
    2.5: ("2번 신호 · 3번 가능성", "{A} 쪽이 덜 빠지면 수급 개선(3번)일 수 있음",
          "{A} 쪽을 급하게 다 팔지 말고, {B} 쪽은 원칙 통과 종목부터 일부 선진입 검토. {A} 쪽이 과하게 빠지면 2번 확정"),
    3: ("3번 · {A}도 {B}도 감", "수급이 개선되는 시장", "{A} 유지(유리) + {B} 쪽도 원칙 통과 종목 추가"),
    4: ("4번 · 전체 Risk-off", "{A}도 빠지고 {B}도 못 가는 장",
        "{A} 팔아 {B} 사는 게 아니라 현금 확대"),
    0: ("관망 · 방향 미정", "아직 어느 시나리오도 아님", "포지션 유지, 다음 신호 대기(아래 경우의 수 기준선 확인)"),
}


def classify_scenario(ra: float | None, rb: float | None, t: float, crash: float = 2.5) -> dict:
    sa, sb = _state(ra, t, crash), _state(rb, t, crash)
    if sa is None or sb is None:
        return {"id": None, "a_state": sa, "b_state": sb, "text": "데이터 부족"}
    sid, text = _SCN_MATRIX[(sa, sb)]
    return {"id": sid, "a_state": sa, "b_state": sb, "text": text}


def scenario_paths(ra: float | None, rb: float | None, t: float, crash: float = 2.5) -> list[dict]:
    """경우의 수: 각 시나리오가 되려면 A·B가 어디까지 가야 하는지(지금 값과의 거리)."""
    if ra is None or rb is None:
        return []
    def need(cur, lo=None, hi=None):
        """cur를 [lo, hi) 범위로 넣으려면 몇 %p 움직여야 하는지. 이미 안이면 0."""
        if lo is not None and cur < lo:
            return lo - cur
        if hi is not None and cur >= hi:
            return hi - cur
        return 0.0
    rows = [
        (3, "{A} ≥ +{t} · {B} ≥ +{t}", need(ra, lo=t), need(rb, lo=t)),
        (1, "{A} ≥ +{t} · {B} < +{t}", need(ra, lo=t), need(rb, hi=t)),
        (2.5, "−{c} < {A} ≤ −{t} · {B} ≥ +{t}", need(ra, lo=-crash * t + 1e-9, hi=-t), need(rb, lo=t)),
        (2, "{A} ≤ −{c} · {B} ≥ +{t}", need(ra, hi=-crash * t), need(rb, lo=t)),
        (4, "{A} ≤ −{t} · {B} < +{t}", need(ra, hi=-t), need(rb, hi=t)),
    ]
    out = []
    for sid, cond, da, db in rows:
        out.append({"id": sid, "cond": cond.replace("{t}", f"{t:g}%").replace("{c}", f"{crash * t:g}%"),
                    "move_a": da, "move_b": db, "dist": abs(da) + abs(db)})
    return sorted(out, key=lambda r: r["dist"])



# ─────────────────────────── 돈의 방향(일당백 관점: 예측보다 확인) ───────────────────────────
# 진짜 로테이션 = 기존 리더의 약세 + 새 리더의 강세가 같이 나와야 해요.
#   새 리더 쪽: 거래대금이 늘고, 돌파가 나오고, 한두 종목이 아니라 여러 종목의 상대강도가 같이 올라와야
#   기존 리더 쪽: 조정 때 20일선이나 기존 돌파가격을 지키는지
#   아무도 돈을 못 받아가면 로테이션이 아니라 섹터에서 돈이 빠지는 것 → 현금도 선택지
MONEY_DEFAULTS = {"tv_up": 1.2, "tv_down": 0.85, "min_break": 2, "rs_up": 0.5, "fresh_days": 5}


def money_stats(sub: pd.DataFrame, fresh_days: int = 5) -> dict:
    """종목 묶음의 돈 흐름: 거래대금 5일/이전 20일, 신규 돌파 수, 돌파 유지 수, RS 동반 상승 비율, 20일선 위 비율."""
    sub = sub[sub["price"].notna()]
    n = len(sub)
    out = {"n": n, "tv5": None, "tvp20": None, "tv_ratio": None, "n_break": 0, "n_hold": 0,
           "rs_up": None, "above20": None, "rs1m_med": None}
    if not n:
        return out
    tv5 = pd.to_numeric(sub["tv5"], errors="coerce")
    tvp = pd.to_numeric(sub["tvp20"], errors="coerce")
    ok = tv5.notna() & tvp.notna()
    if ok.any():
        out["tv5"], out["tvp20"] = float(tv5[ok].sum()), float(tvp[ok].sum())
        out["tv_ratio"] = out["tv5"] / out["tvp20"] if out["tvp20"] > 0 else None
    hold = sub["bo_status"] == "유지"
    days = pd.to_numeric(sub["bo_days"], errors="coerce")
    out["n_hold"] = int(hold.sum())
    out["n_break"] = int((hold & (days <= fresh_days)).sum())
    r1, r = pd.to_numeric(sub["rs_1m"], errors="coerce"), pd.to_numeric(sub["rs"], errors="coerce")
    both = r1.notna() & r.notna()
    if both.any():
        out["rs_up"] = float((r1[both] > r[both]).mean())
        out["rs1m_med"] = float(r1[both].median())
    ma20 = pd.to_numeric(sub["ma20"], errors="coerce")
    has = ma20.notna()
    if has.any():
        out["above20"] = float((sub.loc[has, "price"] >= ma20[has]).mean())
    return out


def leaders_defense(sub: pd.DataFrame, top: int = 3) -> list[dict]:
    """기존 리더들이 20일선이나 기존 돌파가격을 지키는지. 리더 = 분류별 섹터 순위 상위(RS 70↑)."""
    d = sub[(sub["lead_ok"] == True) & (pd.to_numeric(sub["lead_rank"], errors="coerce") <= 1)]  # noqa: E712
    if d.empty:
        d = sub[sub["lead_ok"] == True]  # noqa: E712
    d = d.sort_values("lead_score", ascending=False).head(top)
    rows = []
    for _, r in d.iterrows():
        p, ma20 = r["price"], r.get("ma20")
        on20 = ma20 is not None and not pd.isna(ma20) and p >= ma20
        on_bo = r.get("bo_status") == "유지"          # 유지 = 돌파가격 위에서 계속 마감
        lvl = r.get("bo_level")
        rows.append({"name": r["name"], "group": r["group"], "ok": bool(on20 or on_bo),
                     "on20": bool(on20), "on_bo": bool(on_bo),
                     "vs20": (p / ma20 - 1) * 100 if (ma20 is not None and not pd.isna(ma20) and ma20) else None,
                     "bo_level": lvl if on_bo else None})
    return rows


def rotation_confirm(df: pd.DataFrame, a_groups, b_groups, p: dict | None = None) -> dict:
    """가격이 아니라 돈으로 확인. B(새 리더 후보) 네 가지, A(기존 리더) 두 가지를 봐요."""
    p = {**MONEY_DEFAULTS, **(p or {})}
    kr = df[df["code"].map(is_kr) & df["price"].notna() & ~df["group"].isin(NON_SECTOR_GROUPS)]
    A = kr[kr["group"].isin(list(a_groups))]
    B = kr[kr["group"].isin(list(b_groups))]
    ma, mb, mall = money_stats(A, p["fresh_days"]), money_stats(B, p["fresh_days"]), money_stats(kr, p["fresh_days"])

    def share(m):
        return (m["tv5"] / mall["tv5"], m["tvp20"] / mall["tvp20"]) if (m["tv5"] and mall["tv5"] and m["tvp20"]
                                                                         and mall["tvp20"]) else (None, None)
    bs_now, bs_prev = share(mb)
    b_checks = [
        ("거래대금이 실제로 들어오는지", None if mb["tv_ratio"] is None else mb["tv_ratio"] >= p["tv_up"],
         "-" if mb["tv_ratio"] is None else f"최근 5일 거래대금 = 이전 20일 평균의 {mb['tv_ratio']:.2f}배"),
        ("보드 안 거래대금 비중이 느는지", None if bs_now is None else bs_now > bs_prev,
         "-" if bs_now is None else f"비중 {bs_prev * 100:.1f}% → {bs_now * 100:.1f}%"),
        ("돌파 성공 종목이 여러 개인지", mb["n_break"] >= p["min_break"],
         f"최근 {p['fresh_days']}거래일 신규 돌파 {mb['n_break']}개 · 돌파 유지 {mb['n_hold']}개"),
        ("여러 종목의 상대강도가 같이 오르는지", None if mb["rs_up"] is None else mb["rs_up"] >= p["rs_up"],
         "-" if mb["rs_up"] is None else f"1개월 RS가 종합 RS보다 높은 종목 {mb['rs_up'] * 100:.0f}%"),
    ]
    defense = leaders_defense(A)
    a_checks = [
        ("상대강도가 유지되는지", None if ma["rs1m_med"] is None else ma["rs1m_med"] >= 60,
         "-" if ma["rs1m_med"] is None else f"1개월 RS 중앙값 {ma['rs1m_med']:.0f}"),
        ("리더들이 20일선·기존 돌파가격을 지키는지",
         None if not defense else sum(x["ok"] for x in defense) * 2 > len(defense),   # 과반이 지키면 통과
         " · ".join(f"{x['name']} {'✅' if x['ok'] else '❌'}" for x in defense) or "리더 없음"),
    ]
    b_ok = sum(1 for _, v, _ in b_checks if v is True)
    b_known = sum(1 for _, v, _ in b_checks if v is not None)
    # 기존 리더 판정의 중심은 '리더들이 20일선·돌파가격을 지키는지'. 상대강도는 함께 보여주되 약해지면 경고만
    a_ok = a_checks[1][1] is True
    a_rs_weak = a_checks[0][1] is False
    b_conf = b_ok >= 3
    if b_known < 3:
        verdict = ("확인 불가", "데이터가 부족해서 돈의 방향을 확인할 수 없어요", "기다리기")
    elif b_conf and a_ok:
        verdict = ("섹터 확장", "새 돈이 섹터 전체로 들어오는 그림(3번 확인)",
                   "기존 승자는 추세가 살아 있는 동안 보유 · 새로 강해지는 쪽은 작은 비중부터 · 돌파 성공이 늘면 조금씩 비중 확대")
    elif b_conf:
        verdict = ("로테이션 확인", "기존 리더 약세 + 새 리더 강세가 같이 나옴(2번 확인)",
                   "기존 리더 일부를 줄이고 새 리더 쪽 원칙 통과 종목으로 이동 — 시장이 증명하는 만큼만")
    elif a_ok:
        verdict = ("기존 리더 유지", "새 쪽으로 돈이 넘어간 증거는 아직 없음 — 강한 종목도 쉬어감(1번)"
                   + (" · 단, 바스켓 전체 상대강도는 약해지는 중" if a_rs_weak else ""),
                   "미리 팔고 갈아타지 않기 · 기존 리더 보유, 새 쪽은 확인될 때까지 관찰"
                   + (" · 리더가 20일선을 깨면 비중 줄이기" if a_rs_weak else ""))
    else:
        verdict = ("돈이 빠지는 중", "기존 리더도 약하고 받아가는 쪽도 없음 — 로테이션이 아니라 이탈(4번)",
                   "종목 이름만 바꾸지 말고 현금 확대 · 새 종목을 찾아 헤매지 않기")
    return {"b_checks": b_checks, "a_checks": a_checks, "b_ok": b_ok, "b_known": b_known, "a_ok": a_ok,
            "a_rs_weak": a_rs_weak, "b_share": (bs_prev, bs_now),
            "verdict": verdict, "A": ma, "B": mb, "ALL": mall, "defense": defense}


def sector_money_radar(df: pd.DataFrame, leaders: set, p: dict | None = None) -> tuple[pd.DataFrame, dict]:
    """섹터 간 돈의 이동(와리가리) 레이더. 섹터마다 거래대금 비중 변화·돌파 수·RS 동반 상승으로 상태를 붙여요."""
    p = {**MONEY_DEFAULTS, **(p or {})}
    kr = df[df["code"].map(is_kr) & df["price"].notna() & ~df["group"].isin(NON_SECTOR_GROUPS)]
    mall = money_stats(kr, p["fresh_days"])
    rows = []
    for g, sub in kr.groupby("group"):
        if len(sub) < 2:
            continue
        m = money_stats(sub, p["fresh_days"])
        if not (m["tv5"] and mall["tv5"] and m["tvp20"] and mall["tvp20"]):
            continue
        s_now, s_prev = m["tv5"] / mall["tv5"] * 100, m["tvp20"] / mall["tvp20"] * 100
        share_ratio = s_now / s_prev if s_prev > 0 else None
        lead = g in leaders
        rs_up = m["rs_up"] or 0
        strong_in = (share_ratio or 0) >= p["tv_up"] and (m["n_break"] >= p["min_break"] or rs_up >= p["rs_up"])
        weak_out = (share_ratio or 9) <= p["tv_down"] and rs_up < 0.4
        if strong_in:
            state = "🔥 리더 강화" if lead else "💰 돈 들어오는 중"
        elif weak_out:
            state = "📉 리더 약화(돈 빠짐)" if lead else "🧊 돈 빠지는 중"
        else:
            state = "👑 리더 유지" if lead else "· 변화 없음"
        rows.append({"group": g, "state": state, "leading": lead, "n": m["n"],
                     "share_prev": s_prev, "share_now": s_now, "share_chg": s_now - s_prev, "share_ratio": share_ratio,
                     "tv_ratio": m["tv_ratio"], "n_break": m["n_break"], "n_hold": m["n_hold"],
                     "rs_up": m["rs_up"], "above20": m["above20"]})
    out = pd.DataFrame(rows)
    summary = {"all_tv_ratio": mall["tv_ratio"], "gainers": [], "losers": []}
    if not out.empty:
        out = out.sort_values("share_chg", ascending=False).reset_index(drop=True)
        summary["gainers"] = out[out["state"].isin(["🔥 리더 강화", "💰 돈 들어오는 중"])]["group"].head(4).tolist()
        summary["losers"] = out[out["state"].isin(["📉 리더 약화(돈 빠짐)", "🧊 돈 빠지는 중"])] \
            .sort_values("share_chg")["group"].head(4).tolist()
    return out, summary


# ─────────────────────────── 🏁 신고가 후보 · 💥 거래량 폭발 ───────────────────────────
NHC_DEFAULTS = {"imminent": 2.0, "near": 7.0, "watch": 15.0, "tv_min": 1.5, "rs_min": 70, "fresh_days": 60,
                "recent_peak": 10, "fade_warn": 3.0, "tv20_min": 10e8, "pull_max": 7.0}
# (2026.10.17) 네 칸(신선·돌파권·돌파 중·찍고 밀림) 모두 '거래대금 20일 평균대비 1.5배↑ + RS 70↑ + 20일 평균 거래대금 10억↑'.
# 예전엔 돌파 중·찍고 밀림에 이 조건이 없어 거래 없는 종목까지 섞였고, RS는 80이라 원칙(RS 70↑)보다 빡빡했어요.
# 찍고 밀림 칸은 고점에서 pull_max% 안쪽만(더 밀린 건 아래 리스트에서). 칸끼리 겹치지 않아요(돌파 중 > 찍고 밀림 > 신선 > 돌파권).
# 돌파 = 오늘 신고가를 쓰고 현재가가 기준가 위 · 터치 = 오늘 고가는 넘었지만 현재가는 아래(오늘 찍고 밀림)
# 밀림 = 최근 recent_peak거래일 안에 52주 고점을 찍었고 지금은 그 아래(예전에 찍고 밀림) · 임박/근접/관찰 = 기준가까지 남은 %
NHC_STATES = ("돌파", "터치", "밀림", "임박", "근접", "관찰")
NXT_POLL_URL = "https://polling.finance.naver.com/api/realtime/domestic/stock/"


def _is_session_now(today: date) -> bool:
    """오늘이 평일이고 9시가 지났으면 '오늘 봉이 생겼어야 하는' 시간이에요(주말·장 전엔 일봉 마지막 봉이 지금 세션)."""
    now = now_kst()
    return now.date() == today and is_trading_day(today) and now.time() >= time(9, 0)


def _near(a, b, tol: float = 0.006) -> bool:
    return bool(a and b and a > 0 and b > 0 and abs(a / b - 1) <= tol)


def last_session_day(today: date | None = None) -> np.datetime64:
    """지금 기준 가장 최근 거래 세션 날짜: 장이 열리는 날 9시 이후면 오늘, 아니면 그 전 거래일(주말·거래소 휴장일은 건너뜀)."""
    today = today or now_kst().date()
    t64 = np.datetime64(today, "D")
    if _is_session_now(today):
        return t64
    return (np.busday_offset(t64, -1, roll="forward", holidays=KRX_HOL) if np.is_busday(t64, holidays=KRX_HOL)
            else np.busday_offset(t64, 0, roll="backward", holidays=KRX_HOL))


def _quote_same_session(q: dict, c: np.ndarray) -> bool:
    """시세가 일봉 마지막 봉과 같은 세션 것인지: 시세의 전일 종가가 일봉 끝에서 두 번째 종가와 맞거나, 전일 종가를 모르면 가격이 가까움."""
    if len(c) < 2:
        return False
    if q.get("prev"):
        return _near(q["prev"], c[-2], 0.003)
    return _near(q.get("price"), c[-1], 0.15)


def _quote_is_new_day(q: dict, c: np.ndarray, h: np.ndarray, v: np.ndarray) -> bool:
    """일봉에 오늘 봉이 없을 때, 실시간 시세가 '일봉 마지막 날 다음 거래일' 것인지.

    시세의 전일 종가 = 일봉 마지막 종가이고, 시세가 마지막 봉과 똑같지 않으면(휴일엔 같은 값이 다시 와요) 오늘 봉이 빠진 거예요.
    장 마감 뒤 일봉이 늦게 들어오면 예전엔 며칠 전 봉을 '지금'으로 봤어요 → 이 확인으로 오늘 봉을 붙여요."""
    price, prev = q.get("price"), q.get("prev")
    if not price or not len(c):
        return False
    if not _near(prev, c[-1]):
        return False
    same_bar = _near(price, c[-1], 0.0005) and _near(q.get("high") or price, h[-1], 0.0005) \
        and (not q.get("volume") or not np.isfinite(v[-1]) or _near(q.get("volume"), v[-1], 0.001))
    return not same_bar


def _session_bars(hist: pd.DataFrame, quote: dict | None, today: date | None = None):
    """일봉 + 실시간 시세 → 마지막 칸이 '지금 세션'인 배열 (날짜, 시가, 고가, 저가, 종가, 거래량).

    - 일봉 마지막이 오늘이면 그 봉에 현재가·장중 고가·누적 거래량을 덮어써요.
    - 일봉에 오늘 봉이 없는데 장중(OPEN)이거나, 장이 끝났어도 시세가 일봉 다음 날 것이면 오늘 봉을 새로 붙여요.
    - 그 밖(주말·장 전·휴일)이면 일봉 마지막 봉이 지금 세션이에요.
    """
    d = hist["date"].values.astype("datetime64[D]")
    o = hist["open"].to_numpy(dtype=float) if "open" in hist else hist["close"].to_numpy(dtype=float)
    h, l, c = (hist[k].to_numpy(dtype=float) for k in ("high", "low", "close"))
    v = hist["volume"].to_numpy(dtype=float) if "volume" in hist else np.full(len(d), np.nan)
    return _session_arrays(d, o, h, l, c, v, quote, today)


def _session_arrays(d, o, h, l, c, v, quote: dict | None, today: date | None = None):
    """_session_bars와 같은 일을 배열로 바로(전 종목 스캔에서 표를 만들지 않으려고)."""
    today = today or now_kst().date()
    o, h, l, c, v = (np.asarray(x, dtype=float) for x in (o, h, l, c, v))
    if not ((h > 0).all() and (l > 0).all() and (o > 0).all()):
        h, l, o = np.where(h > 0, h, c), np.where(l > 0, l, c), np.where(o > 0, o, c)
    q = quote or {}
    price, qh, ql, qv = q.get("price"), q.get("high"), q.get("low"), q.get("volume")
    t64 = np.datetime64(today, "D")
    if len(d) and d[-1] == t64:
        o, h, l, c, v = (x.copy() for x in (o, h, l, c, v))
        if price:
            c[-1] = float(price)
            h[-1] = max(h[-1], float(qh or price), float(price))
            l[-1] = min(l[-1], float(ql or price), float(price))
        if qv and not (v[-1] >= qv):
            v[-1] = float(qv)
    elif price and len(d) and d[-1] == last_session_day(today) and not _is_session_now(today) \
            and q.get("status") != "OPEN" and _quote_same_session(q, c):
        # 주말·장 전: 일봉 마지막 봉이 장중에 받아 둔 '덜 끝난 봉'일 수 있어요 → 그 세션의 최종 시세로 덮어써요
        o, h, l, c, v = (x.copy() for x in (o, h, l, c, v))
        c[-1] = float(price)
        if qh:
            h[-1] = max(float(qh), float(price))
        if ql:
            l[-1] = min(float(ql), float(price))
        if qv and not (v[-1] >= qv):
            v[-1] = float(qv)
    elif price and len(d) and not _is_session_now(today) and q.get("status") != "OPEN" \
            and d[-1] < last_session_day(today) and _quote_is_new_day(q, c, h, v):
        # 주말·장 전인데 일봉에 마지막 세션 봉이 빠졌고, 시세가 그 세션 것(전일 종가 = 일봉 마지막 종가)이면 그 봉을 붙여요
        ls = last_session_day(today)
        d = np.append(d, ls)
        o = np.append(o, float(q.get("open") or price))
        h = np.append(h, max(float(qh or price), float(price)))
        l = np.append(l, min(float(ql or price), float(price)))
        c = np.append(c, float(price))
        v = np.append(v, float(qv) if qv else np.nan)
    elif price and len(d) and d[-1] < t64 and _is_session_now(today) and (
            q.get("status") == "OPEN" or _quote_is_new_day(q, c, h, v)):
        d = np.append(d, t64)
        o = np.append(o, float(q.get("open") or price))
        h = np.append(h, max(float(qh or price), float(price)))
        l = np.append(l, min(float(ql or price), float(price)))
        c = np.append(c, float(price))
        v = np.append(v, float(qv) if qv else np.nan)
    return d, o, h, l, c, v


# ─────────────────────────── 넥스트레이드(NXT) 프리·애프터마켓 시세 ───────────────────────────
def _pick(node: dict, *keys):
    for k in keys:
        if isinstance(node, dict) and node.get(k) not in (None, "", "-"):
            return node.get(k)
    return None


def _parse_ts(s) -> datetime | None:
    if not s:
        return None
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t.astimezone(KST) if t.tzinfo else t.replace(tzinfo=KST)
    except ValueError:
        return None


def parse_nxt_polling(text: str) -> dict[str, dict]:
    """네이버 실시간(domestic/stock) 응답 → {코드: {krx_price, krx_time, krx_status, nxt_price, nxt_high, nxt_low,
    nxt_session(PRE_MARKET/AFTER_MARKET), nxt_status, nxt_time}}. 모양이 조금 바뀌어도 되게 여러 이름을 봐요."""
    try:
        js = json.loads(text)
    except ValueError:
        return {}
    items = js.get("datas") if isinstance(js, dict) else None
    if items is None and isinstance(js, dict):
        items = (js.get("result") or {}).get("datas")
    out: dict[str, dict] = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        code = str(_pick(it, "itemCode", "cd", "symbolCode") or "").strip()
        if not (len(code) == 6 and code.isalnum()):
            continue
        rec = {
            "krx_price": to_num(_pick(it, "closePrice", "nv")),
            "krx_high": to_num(_pick(it, "highPrice", "hv")),
            "krx_status": _pick(it, "marketStatus", "ms"),
            "krx_time": _parse_ts(_pick(it, "localTradedAt", "tradedAt")),
        }
        om = it.get("overMarketPriceInfo") or it.get("overMarketInfo") or {}
        if isinstance(om, dict) and om:
            rec.update(
                nxt_price=to_num(_pick(om, "overPrice", "closePrice", "price")),
                nxt_high=to_num(_pick(om, "highPrice", "overHighPrice")),
                nxt_low=to_num(_pick(om, "lowPrice", "overLowPrice")),
                nxt_session=_pick(om, "tradingSessionType", "sessionType"),
                nxt_status=_pick(om, "overMarketStatus", "marketStatus"),
                nxt_time=_parse_ts(_pick(om, "localTradedAt", "tradedAt")),
            )
        out[code] = rec
    return out


def fetch_nxt_quotes(codes) -> tuple[dict[str, dict], str | None]:
    """신고가 후보 종목의 넥스트레이드(프리·애프터마켓) 시세. 못 받으면 빈 값 + 오류 메시지(KRX 시세로만 판정해요)."""
    codes = [c for c in codes if is_kr(c)]
    if MOCK or not codes:
        return {}, None
    out: dict[str, dict] = {}
    errors = []

    def one(part):
        try:
            r = session.get(NXT_POLL_URL + ",".join(part), timeout=6)
            r.raise_for_status()
            return parse_nxt_polling(decode(r.content)), None
        except (requests.RequestException, ValueError) as exc:
            return {}, exc.__class__.__name__

    with ThreadPoolExecutor(max_workers=6) as pool:
        for got, err in pool.map(one, list(chunks(codes, 20))):
            out.update(got)
            if err:
                errors.append(err)
    return out, ("넥장 시세 조회 실패: " + ", ".join(sorted(set(errors)))) if errors else None


def _live_price(quote: dict | None, nxt: dict | None, today: date) -> tuple[float | None, str, float | None]:
    """(지금 가격, 출처, 넥장 고가). 넥장이 KRX 마감 뒤(애프터)나 개장 전(프리)에 더 최근 체결이면 넥장 가격을 써요."""
    q = quote or {}
    price = float(q["price"]) if q.get("price") else None
    src = "KRX"
    nx = nxt or {}
    npx, nt = nx.get("nxt_price"), nx.get("nxt_time")
    if npx and nt and nt.date() == today:
        kt = nx.get("krx_time")
        sess = str(nx.get("nxt_session") or "").upper()
        if (kt is None or nt > kt) and (sess.startswith("AFTER") or sess.startswith("PRE") or kt is None or kt.date() < today):
            return float(npx), ("넥장(프리)" if sess.startswith("PRE") else "넥장(애프터)"), nx.get("nxt_high")
    return price, src, (nx.get("nxt_high") if nt and nt.date() == today else None)


def win52_start(d, n: int, lookback: int = 250) -> int:
    """일봉 날짜 배열 d(앞 n개)에서 '오늘(n-1번째 봉)을 뺀 직전 52주'가 시작하는 위치.
    52주 = 오늘부터 364일 전까지(달력 기준, compute_metrics·네이버와 같아요). 날짜를 못 읽으면 예전처럼 lookback봉."""
    lo = max(0, n - 1 - lookback)
    try:
        dd = np.asarray(d[:n - 1]).astype("datetime64[D]")
        t0 = np.datetime64(np.asarray(d)[n - 1], "D") - np.timedelta64(364, "D")
        lo = max(lo, int(np.searchsorted(dd, t0)))
    except Exception:  # noqa: BLE001
        pass
    return lo


def nh_candidate(hist: pd.DataFrame, quote: dict | None, today: date | None = None, lookback: int = 250,
                 spark_n: int = 120, p: dict | None = None, ref_override: float | None = None,
                 nxt: dict | None = None, official_high: float | None = None, monthly: pd.DataFrame | None = None) -> dict:
    """신고가 후보 상태 (실제 52주 고점과 비교해 '진짜 돌파인지 · 찍고 밀렸는지'를 가려요).

    기준가 = 지금 세션을 뺀 직전 250거래일 최고가(장중 고가). 네이버 공식 52주 최고가가 더 높고 오늘 쓴 값이 아니면 공식값을 써요.
    현재가 = KRX 실시간 시세, 넥스트레이드 애프터·프리마켓이 더 최근 체결이면 넥장 가격.
    상태:
      돌파 = 오늘 고가가 기준가를 넘었고 현재가도 위 (장 마감 뒤 KRX 종가도 위면 '종가 확정')
      터치 = 오늘 고가는 기준가를 넘었지만 현재가는 아래(오늘 찍고 밀림 · 넥장에서 밀린 것도 여기)
      밀림 = 최근 recent_peak거래일 안에 52주 고점을 찍었고 지금은 그 고점 아래(예전에 찍고 밀림)
      임박/근접/관찰 = 기준가까지 남은 %가 imminent/near/watch 이내
    신고가 구분 = 기준가가 상장 이후 최고가(월봉+일봉)와 같으면 '역사적', 아니면 '52주'. 월봉이 없으면 '확인 중'.
    """
    p = {**NHC_DEFAULTS, **(p or {})}
    out = {k: None for k in NH_OUT_KEYS}
    # (2027.01.01) 예전엔 일봉 60개 미만(상장 3달 안)이면 아예 안 봐서, 상장 뒤 신고가를 쓴 종목(엠비디 등)이 목록에서 빠졌어요.
    # 이제 20거래일(약 한 달)부터 '상장 뒤 최고가'를 기준가로 봐요(상장 첫 며칠의 널뛰기는 빼려고 20일).
    if hist is None or hist.empty or len(hist) < NH_MIN_BARS:
        return out
    today = today or now_kst().date()
    d, o, h, l, c, v = _session_bars(hist, quote, today)
    n = len(c)
    if n < NH_MIN_BARS + 1:
        return out
    q = quote or {}
    # ── 데이터 점검: 일봉이 하루 넘게 늦으면(시세의 전일 종가가 일봉의 마지막·그 앞 종가 어디와도 안 맞음) 판정을 믿지 않아요
    # (2026.10.17) 예전엔 가격만 비교해서, 장중에 받아 둔 덜 끝난 봉이 남은 급등주(주말)까지 '지연'으로 빠졌어요.
    # 이제 ① 일봉 마지막 날짜가 가장 최근 세션보다 이르고 ② 시세 가격·전일 종가도 일봉과 안 맞을 때만 지연이에요(공휴일은 가격이 같아 괜찮아요).
    lag = False
    if q.get("price") and n >= 3 and d[-1] < last_session_day(today):
        lag = not _near(q["price"], c[-1])        # 빠진 봉을 시세로 못 메웠고 가격도 다름 = 이틀 이상 늦은 일봉
    lo = win52_start(d, n, lookback)          # 52주 = 달력 1년(네이버·🏔️ 신고가 탭과 같은 기준). 예전 250봉은 1년+1주였어요
    prior = h[lo:n - 1]
    okp = np.isfinite(prior)
    if not okp.any():
        return out
    pidx = int(np.flatnonzero(okp)[np.argmax(prior[okp])])
    ref = float(prior[pidx])
    ref_date = d[lo + pidx]
    ref_src = "일봉"
    live, live_src, nxt_hi = _live_price(q, nxt, today)
    price = float(live) if live else float(c[-1])
    krx_close = float(c[-1])
    hi_now = max(float(h[-1]), float(nxt_hi or 0), price)
    # 네이버 공식 52주 최고가는 일봉에 같은 고가(0.3% 안)가 실제로 있을 때만 써요.
    # (2026.10.17) HMM처럼 일봉 어디에도 없는 공식값(27,000 vs 일봉 최고 약 25,000)이 기준가가 되면 '신고가까지'가 엉뚱하게 멀어졌어요.
    def _backed(x):
        return bool(len(prior[okp])) and bool(np.any(np.abs(prior[okp] / x - 1) <= 0.003))
    if official_high and official_high > ref * 1.003 and official_high > hi_now * 1.001 and _backed(official_high):
        ref, ref_src = float(official_high), "네이버 공식"
    if ref_override and ref_override > ref * 1.003 and ref_override > hi_now * 1.001 and _backed(ref_override):
        ref, ref_src = float(ref_override), "네이버 공식"
    # ── 52주 고점(오늘 포함)과 그 날짜
    if hi_now > ref:
        peak, peak_ago, peak_date = hi_now, 0, d[-1]
    else:
        peak, peak_date = ref, ref_date
        peak_ago = int((d > ref_date).sum()) if ref_src == "일봉" else None
        if ref_src != "일봉":       # 공식값 기준이면 일봉에서 가장 가까운 날을 찾아 경과일을 어림
            near_i = np.flatnonzero(np.abs(h[:-1] / ref - 1) <= 0.01)
            if len(near_i):
                peak_date = d[near_i[-1]]
                peak_ago = int((d > peak_date).sum())
    dist = (ref / price - 1) * 100
    fade = (hi_now - price) / hi_now * 100 if hi_now > 0 else 0.0
    if price > ref and hi_now > ref:
        state = "돌파"
    elif hi_now >= ref:
        state = "터치"
    elif peak_ago is not None and 1 <= peak_ago <= int(p["recent_peak"]) and dist <= p["watch"]:
        state = "밀림"
    elif dist <= p["imminent"]:
        state = "임박"
    elif dist <= p["near"]:
        state = "근접"
    elif dist <= p["watch"]:
        state = "관찰"
    else:
        state = None
    _now = now_kst()
    in_session = _now.date() == today and is_trading_day(today) and time(9, 0) <= _now.time() < time(15, 30)
    closed = q.get("status") not in (None, "OPEN") and not in_session     # 장 마감 뒤·주말·장 전 = 마지막 세션 종가로 확정
    confirm = None
    if state == "돌파":
        if closed and krx_close > ref:
            confirm = "종가 확정" if live_src == "KRX" else "종가 확정·넥장 유지"
        else:
            confirm = "장중(미확정)"
    elif state == "터치" and closed and krx_close > ref:
        confirm = "종가는 돌파·넥장 이탈"
    # ── 역사적 신고가인지 52주 신고가인지
    ath_prior, ath_ok = None, False
    hist_all = h[:-1][np.isfinite(h[:-1])]
    if monthly is not None and not monthly.empty:
        md = monthly["date"].values.astype("datetime64[D]")
        mh = pd.to_numeric(monthly["high"], errors="coerce").to_numpy(dtype=float)
        first_day = d[0]
        old = mh[(md < first_day) & np.isfinite(mh)]          # 일봉보다 앞선 달들
        cands = [float(hist_all.max())] if len(hist_all) else []
        if len(old):
            cands.append(float(old.max()))
        if cands:
            ath_prior, ath_ok = max(cands), True
    elif n < lookback + 30 and len(hist_all):                   # 상장 1년 남짓 → 일봉이 상장 이후 전체
        ath_prior, ath_ok = float(hist_all.max()), True
    if ath_ok and ath_prior:
        ath_prior = max(ath_prior, ref) if ref_src != "일봉" else ath_prior
        # 오늘 역사적 고점을 넘었으면(돌파·터치) 직전 52주 고점이 역사적 고점보다 낮아도 '역사적'이에요
        kind = ("역사적" if (state in ("돌파", "터치") and hi_now > ath_prior) or ref >= ath_prior * 0.999
                else "52주")
        ath_gap = max(0.0, (ath_prior / price - 1) * 100)      # 이미 넘었으면 0(남은 거리 없음)
    else:
        kind, ath_gap = "52주(역사 확인 중)", None
    tv = c * v
    base = tv[max(0, n - 21):n - 1]
    base = base[np.isfinite(base)]
    tv20 = float(base.mean()) if len(base) >= 10 else None
    tv_today = float(tv[-1]) if np.isfinite(tv[-1]) else None
    pm = _rolling_prior_max_cal(d, h, 120)
    fd = int(p["fresh_days"])
    seg_h, seg_pm = h[max(0, n - 1 - fd):n - 1], pm[max(0, n - 1 - fd):n - 1]
    ok = np.isfinite(seg_pm)
    out.update(
        n_bars=n,
        ref_high=ref, ref_date=pd.Timestamp(ref_date).date() if ref_src == "일봉" else None, ref_src=ref_src,
        nh_state=state, nh_dist=dist, nh_brk=(price / ref - 1) * 100,
        nh_price=price, price_src=live_src, krx_close=krx_close, day_high=hi_now, fade=fade,
        peak=peak, peak_ago=peak_ago, peak_date=pd.Timestamp(peak_date).date() if peak_ago is not None else None,
        peak_gap=(price / peak - 1) * 100, confirm=confirm,
        nh_kind=kind, ath_prior=ath_prior, ath_gap=ath_gap, data_lag=lag,
        tv_today=tv_today, tv_ratio=(tv_today / tv20) if (tv_today and tv20) else None,
        nh_recent=int((seg_h[ok] > seg_pm[ok]).sum()),
        spark=[round(float(x), 2) for x in c[-spark_n:] if np.isfinite(x)],
    )
    return out


NH_OUT_KEYS = ("ref_high", "ref_date", "ref_src", "nh_state", "nh_dist", "nh_brk", "nh_price", "price_src", "krx_close",
               "day_high", "fade", "peak", "peak_ago", "peak_date", "peak_gap", "confirm", "nh_kind", "ath_prior",
               "ath_gap", "data_lag", "tv_today", "tv_ratio", "nh_recent", "spark", "n_bars")
NH_MIN_BARS = 20        # 신고가 판정에 필요한 일봉 수(상장 약 한 달)


def nh_prefilter(df: pd.DataFrame, p: dict | None = None) -> list[str]:
    """(속도) 신고가 후보가 될 수 있는 국내 종목만 먼저 골라요. 52주 고가(오늘 포함)까지 watch%보다 멀고
    오늘 신고가도 아니면 기준가(오늘 뺀 52주 고가)까지는 더 멀어서 후보가 될 수 없어요."""
    p = {**NHC_DEFAULTS, **(p or {})}
    if df.empty:
        return []
    f = df[df["code"].map(is_kr)]
    price = pd.to_numeric(f["price"], errors="coerce")
    hi = pd.to_numeric(f["high52"], errors="coerce")
    dsh = pd.to_numeric(f.get("days_since_high"), errors="coerce")
    gap = (hi / price - 1) * 100
    keep = price.notna() & (hi.isna() | (gap <= p["watch"] + 1.0) | (dsh == 0))
    return f.loc[keep, "code"].tolist()


def nh_candidates(df: pd.DataFrame, histories: dict, quotes: dict, p: dict | None = None,
                  nxt: dict | None = None, official: dict | None = None, monthlies: dict | None = None,
                  codes: list[str] | None = None) -> pd.DataFrame:
    """보드의 국내 종목 중 신고가 후보(돌파·터치·밀림·임박·근접·관찰)만 골라 섹션을 붙여요."""
    p = {**NHC_DEFAULTS, **(p or {})}
    today = now_kst().date()
    nxt, official, monthlies = nxt or {}, official or {}, monthlies or {}
    codes = codes if codes is not None else nh_prefilter(df, p)
    info = df.drop_duplicates("code").set_index("code")
    rows = []
    for code in codes:
        if code not in info.index:
            continue
        r = info.loc[code]
        hist = (histories.get(code) or (None, None, None))[1]
        ref = None
        if bool(r.get("h52_fixed") == True) and r.get("high52") == r.get("high52"):  # noqa: E712
            ref = float(r["high52"])
        res = nh_candidate(hist, quotes.get(code), today=today, p=p, ref_override=ref, nxt=nxt.get(code),
                           official_high=(official.get(code) or {}).get("high52"), monthly=monthlies.get(code))
        if res["nh_state"] is None:
            continue
        rows.append({"code": code, **res})
    cand = pd.DataFrame(rows, columns=["code", *NH_OUT_KEYS])
    if cand.empty:
        return cand.assign(section=[], fresh=[])
    keep = [k for k in ("name", "group", "sector", "market", "price", "change", "atr_pct", "rs", "rs_1m", "url",
                        "cap_krw", "tv20") if k in df.columns]
    cand = cand.merge(df[["code", *keep]].drop_duplicates("code"), on="code", how="left")
    # 등락률은 판정에 쓴 가격(넥장 포함) 기준으로 다시 계산해요
    prev = cand["code"].map(lambda c: (quotes.get(c) or {}).get("prev"))
    prev = pd.to_numeric(prev, errors="coerce")
    cand["change"] = np.where(prev > 0, (cand["nh_price"] / prev - 1) * 100, cand["change"])
    rs = pd.to_numeric(cand["rs"], errors="coerce").fillna(0)
    tvr = pd.to_numeric(cand["tv_ratio"], errors="coerce").fillna(0)
    tv20 = pd.to_numeric(cand["tv20"], errors="coerce") if "tv20" in cand else pd.Series(np.nan, index=cand.index)
    liquid = tv20.isna() | (tv20 >= float(p.get("tv20_min") or 0))
    strong = (rs >= p["rs_min"]) & (tvr >= p["tv_min"]) & liquid
    st_ = cand["nh_state"]
    good = ~cand["data_lag"].fillna(False).astype(bool)
    first = cand["nh_recent"].fillna(1) == 0
    pull_ok = pd.to_numeric(cand["peak_gap"], errors="coerce").fillna(-99) >= -float(p.get("pull_max") or 99)
    cand["strong"] = strong
    cand["section"] = None
    cand.loc[st_.isin(["임박", "근접"]) & strong & good, "section"] = "돌파권"
    cand.loc[st_.isin(["임박", "근접"]) & strong & good & first, "section"] = "신선 후보"
    cand.loc[st_.isin(["터치", "밀림"]) & strong & good & pull_ok, "section"] = "찍고 밀림"
    cand.loc[(st_ == "돌파") & strong & good, "section"] = "돌파 중"
    cand["fresh"] = first & st_.isin(["돌파", "터치", "임박", "근접"])          # ⭐ 최근 fresh_days거래일 첫 신고가 자리
    order = {s: i for i, s in enumerate(NHC_STATES)}
    cand["_o"] = cand["nh_state"].map(order)
    cand["_k"] = np.where(cand["nh_state"] == "돌파", -cand["nh_brk"],
                          np.where(cand["nh_state"] == "밀림", -cand["peak_gap"], cand["nh_dist"]))
    cand["_l"] = cand["data_lag"].fillna(False).astype(bool)          # 일봉 지연 종목은 맨 아래로
    return cand.sort_values(["_l", "_o", "_k"]).drop(columns=["_l", "_o", "_k"]).reset_index(drop=True)


PB_DEFAULTS = {"rs_min": 70, "depth_min": 3.0, "depth_max": 25.0, "retr_max": 0.5, "near_atr": 1.0,
               "rr_min": 2.0, "min_tv": 20e8, "min_cap": 3000.0, "run_min": 15.0}


def pullback_setup(d, o, h, l, c, v, p: dict | None = None) -> dict | None:
    """눌림목 매수 자리 하나 판정 (일봉 배열, 마지막 칸 = 지금 세션).

    추세: 60일선이 120일선 위에서 올라가는 중 + 20일선 > 60일선 (모멘텀 살아 있음)
    눌림: 최근 20일 고점에서 2일 이상 지나 depth_min~depth_max% 쉬었고, 직전 상승폭의 절반 넘게 되돌리지 않음
    지지: 아직 올라가는 10·20·50일선, 상승 전 매물대(돌파 자리) 중 지금가 바로 아래(ATR × near_atr 안) — 가장 가까운 것
    손절: 지지선과 눌림 저점 중 낮은 것 − 0.5 ATR (구조 손절). 1차 목표: 전고점. 손익비 = (전고점−지금가) ÷ (지금가−손절)
    """
    p = {**PB_DEFAULTS, **(p or {})}
    n = len(c)
    if n < 130 or not (c[-1] > 0):
        return None
    cs = pd.Series(c)
    ma = {k: cs.rolling(k).mean().to_numpy() for k in (10, 20, 50, 60, 120)}
    if np.isnan(ma[120][-1]) or np.isnan(ma[60][-6]):
        return None
    trend = ma[60][-1] > ma[120][-1] and ma[60][-1] > ma[60][-6] and ma[20][-1] > ma[60][-1]
    if not trend:
        return None
    win = 20
    k_hi = int(np.argmax(h[-win:]))                    # 0 = 20일 전, win-1 = 오늘
    days_since = win - 1 - k_hi
    hi = float(h[-win:][k_hi])
    if days_since < 2:                                 # 오늘·어제 고점이면 아직 눌림이 아님
        return None
    price = float(c[-1])
    depth = (hi - price) / hi * 100
    if not (p["depth_min"] <= depth <= p["depth_max"]):
        return None
    hi_idx = n - win + k_hi
    base_lo = float(np.min(l[max(0, hi_idx - 60):hi_idx + 1]))   # 고점 전 60일 안 저점 = 이번 상승의 출발점
    run = (hi / base_lo - 1) * 100 if base_lo > 0 else 0
    if run < p["run_min"]:
        return None
    retr = (hi - price) / (hi - base_lo) if hi > base_lo else 1.0
    if retr > p["retr_max"]:
        return None
    prev = np.r_[np.nan, c[:-1]]
    tr = np.fmax(h, prev) - np.fmin(l, prev)
    atr = float(np.nanmean(tr[-20:]))
    if not atr > 0:
        return None
    pull_lo = float(np.min(l[hi_idx + 1:])) if hi_idx + 1 < n else float(l[-1])
    # 지지 후보: 이평선 + 상승 전 매물대(고점 전 60~20일 구간의 최고가 = 돌파한 자리)
    # 이평선은 아직 올라가는 중일 때만 지지로 봐요(꺾여 내려오는 이평선은 저항)
    cands = [(f"{k}일선", ma[k][-1]) for k in (10, 20, 50) if ma[k][-1] >= ma[k][-6]]
    seg = h[max(0, hi_idx - 60):max(0, hi_idx - 15)]
    if len(seg):
        cands.append(("돌파 자리", float(np.max(seg))))
    near = [(nm, float(s)) for nm, s in cands
            if s == s and s <= price * 1.01 and price - s <= p["near_atr"] * atr and s >= price - 2.0 * atr]
    if not near:
        return None
    sup_name, sup = max(near, key=lambda x: x[1])      # 지금가 바로 아래 지지
    stop = min(sup, pull_lo) - 0.5 * atr
    risk = price - stop
    if risk <= 0:
        return None
    rr = (hi - price) / risk
    stop_pct = risk / price * 100
    # 거래량: 눌리는 동안 줄었는지(최근 눌림 최대 5일 ÷ 50일 평균), 20일 오른 날 vs 내린 날 거래량
    vol50 = float(np.nanmean(v[-51:-1])) if n > 51 else float(np.nanmean(v))
    kk = min(days_since, 5)
    dry = float(np.nanmean(v[-kk:]) / vol50) if vol50 else np.nan
    up = c[-20:] > prev[-20:]
    dn = c[-20:] < prev[-20:]
    ud = float(np.nansum(v[-20:][up]) / np.nansum(v[-20:][dn])) if np.nansum(v[-20:][dn]) else np.nan
    rng = h[-1] - l[-1]
    dcr = (c[-1] - l[-1]) / rng * 100 if rng > 0 else 50.0
    bounce = bool((c[-1] > o[-1] and dcr >= 60 and c[-1] > c[-2]) or c[-1] > h[-2])
    return {"pb_support": sup_name, "pb_sup": sup, "pb_hi": hi, "pb_days": days_since, "pb_depth": depth,
            "pb_retr": retr * 100, "pb_run": run, "pb_stop": stop, "pb_stop_pct": stop_pct, "pb_rr": rr,
            "pb_t3": price + 3 * risk, "pb_dry": dry, "pb_ud": ud, "pb_dcr": dcr, "pb_bounce": bounce,
            "pb_trigger": float(max(h[-1], h[-2])) if not bounce else price, "pb_atr": atr / price * 100,
            "pb_low": pull_lo, "pb_ma20": float(ma[20][-1]), "pb_ma50": float(ma[50][-1])}


def pullback_screen(df: pd.DataFrame, histories: dict, quotes: dict, p: dict | None = None) -> pd.DataFrame:
    """보드 국내 종목 중 눌림 자리 (차트만 보는 1차 거르기 — 실적·수급은 화면에서 후보만 따로 받아요)."""
    p = {**PB_DEFAULTS, **(p or {})}
    today = now_kst().date()
    rows = []
    for _, r in df.iterrows():
        code = r["code"]
        if not is_kr(code) or r.get("halted"):
            continue
        rs = r.get("rs")
        if not (rs == rs and rs is not None and rs >= p["rs_min"]):
            continue
        if (r.get("tv20") or 0) < p["min_tv"] or (r.get("cap_krw") or 0) / 1e8 < p["min_cap"]:
            continue
        hist = (histories.get(code) or (None, None, None))[1]
        if hist is None or hist.empty:
            continue
        try:
            d_, o_, h_, l_, c_, v_ = _session_bars(hist, quotes.get(code), today)
            res = pullback_setup(d_, o_, h_, l_, c_, v_, p)
        except Exception:
            res = None
        if res and res["pb_rr"] >= p["rr_min"]:
            rows.append({"code": code, **res})
    if not rows:
        return pd.DataFrame(columns=["code"])
    out = pd.DataFrame(rows)
    keep = [k for k in ("name", "group", "sector", "price", "change", "rs", "rs_1m", "atr_pct", "cap_krw", "tv20",
                        "lead_rank", "lead_ok", "url", "high52", "to_high") if k in df.columns]
    return out.merge(df[["code", *keep]].drop_duplicates("code"), on="code", how="left")


VS_DEFAULTS = {"quiet": 90, "recent": 5, "mult": 3.0, "quiet_cap": 2.0, "min_tv": 10e8}


def volume_surge(hist: pd.DataFrame, quote: dict | None, today: date | None = None, p: dict | None = None,
                 spark_n: int = 160) -> dict:
    """몇 달 조용하다가 최근 거래량이 갑자기 터진 종목(일진전기형) 판정용 수치.

    - 조용한 기간 = 최근 recent거래일을 뺀 그 앞 quiet거래일. 기준 거래량 = 그 기간 거래량의 중앙값
    - 폭발 배수 = 최근 recent거래일 중 가장 큰 거래량 ÷ 기준 거래량
    - 조용함 = 조용한 기간의 5일 평균 거래량이 기준의 quiet_cap배를 한 번도 안 넘었는지(한두 날 튄 건 괜찮아요)
    - 거래 수준 = 조용한 기간 중앙값 ÷ 그 앞 1년 중앙값 (1보다 작을수록 평소보다 더 말라 있던 것)
    """
    p = {**VS_DEFAULTS, **(p or {})}
    keys = ("vs_mult", "vs_days", "vs_peak_date", "vs_peak_up", "vs_peak_tv", "vs_avg_mult", "vs_quiet_ok",
            "vs_quiet_max", "vs_dry", "vs_ret", "vs_range", "vs_since", "vs_vol", "vs_close", "vs_split")
    out = {k: None for k in keys}
    if hist is None or hist.empty:
        return out
    d, o, h, l, c, v = _session_bars(hist, quote, today)
    q, rcn = int(p["quiet"]), int(p["recent"])
    n = len(v)
    if n < q + rcn + 5:
        return out
    base = v[n - rcn - q:n - rcn]
    base = base[np.isfinite(base) & (base > 0)]
    if len(base) < q * 0.7:
        return out
    med = float(np.median(base))
    if med <= 0:
        return out
    rec = v[n - rcn:]
    rec = np.where(np.isfinite(rec), rec, 0)
    ratios = rec / med
    pk = int(np.argmax(ratios))
    pk_i = n - rcn + pk
    roll5 = pd.Series(v[n - rcn - q:n - rcn]).rolling(5, min_periods=3).mean().to_numpy() / med
    quiet_max = float(np.nanmax(roll5)) if np.isfinite(roll5).any() else None
    older = v[max(0, n - rcn - q - 250):n - rcn - q]
    older = older[np.isfinite(older) & (older > 0)]
    seg_c = c[n - rcn - q:n - rcn]
    seg_c = seg_c[np.isfinite(seg_c)]
    hit = np.nonzero(ratios >= p["mult"])[0]
    out.update(
        vs_mult=float(ratios[pk]),
        vs_days=int(len(hit)),
        vs_peak_date=pd.Timestamp(d[pk_i]).date(),
        vs_peak_up=bool(c[pk_i] >= o[pk_i]) if np.isfinite(o[pk_i]) else None,
        vs_peak_tv=float(c[pk_i] * v[pk_i]) if np.isfinite(v[pk_i]) else None,
        vs_avg_mult=float(rec.mean() / med),
        vs_quiet_ok=bool(quiet_max is not None and quiet_max <= p["quiet_cap"]),
        vs_quiet_max=quiet_max,
        vs_dry=float(med / np.median(older)) if len(older) >= 60 else None,
        vs_ret=float((c[-1] / c[n - rcn - 1] - 1) * 100) if c[n - rcn - 1] > 0 else None,
        vs_range=float((seg_c.max() / seg_c.min() - 1) * 100) if len(seg_c) and seg_c.min() > 0 else None,
        vs_since=int(n - 1 - (n - rcn + int(hit[0]))) if len(hit) else None,
        vs_vol=[0.0 if not np.isfinite(x) else round(float(x)) for x in v[-spark_n:]],
        vs_close=[round(float(x), 2) for x in c[-spark_n:]],
        vs_split=int(min(spark_n, n) - rcn - q) ,
    )
    return out


def volume_surges(df: pd.DataFrame, histories: dict, quotes: dict, p: dict | None = None,
                  only_quiet: bool = True) -> pd.DataFrame:
    """보드의 국내 종목 중 거래량 폭발 종목. 조건: 폭발 배수 ≥ mult · 폭발일 거래대금 ≥ min_tv · (조용함)."""
    p = {**VS_DEFAULTS, **(p or {})}
    today = now_kst().date()
    rows = []
    for _, r in df.iterrows():
        code = r["code"]
        if not is_kr(code):
            continue
        hist = (histories.get(code) or (None, None, None))[1]
        res = volume_surge(hist, quotes.get(code), today=today, p=p)
        if res["vs_mult"] is None or res["vs_mult"] < p["mult"]:
            continue
        if (res["vs_peak_tv"] or 0) < p["min_tv"]:
            continue
        if only_quiet and not res["vs_quiet_ok"]:
            continue
        rows.append({"code": code, **res})
    out = pd.DataFrame(rows, columns=["code", *volume_surge(None, None).keys()])
    if out.empty:
        return out
    keep = [k for k in ("name", "group", "sector", "market", "price", "change", "to_high", "rs", "rs_1m", "url",
                        "aligned", "cap_krw") if k in df.columns]
    out = out.merge(df[["code", *keep]].drop_duplicates("code"), on="code", how="left")
    return out.sort_values("vs_mult", ascending=False).reset_index(drop=True)


# ─────────────────────────── 🔊 52주 최대 거래량 ───────────────────────────
# 최근 recent거래일 안에 '직전 250거래일(52주) 중 가장 많은 거래량'을 넘어선 날이 있는 종목.
# 얼마나 터졌나 = 직전 52주 최대 대비 · 직전 20일 평균 대비 배수 / 왜 터졌나 = 뉴스 키워드 + 캔들·신고가·섹터 동반 사실.
V52_DEFAULTS = {"recent": 3, "lookback": 250, "min_tv": 30e8, "spark": 120}


def _krx_prev_close(quote: dict | None, d, i: int, today: date | None = None) -> float | None:
    """오늘 세션 봉(i = 마지막, 날짜 = 오늘)의 등락률용 KRX 전일 종가.
    (12/18 점검) 일봉 종가는 넥스트레이드(넥장) 마감값이 들어 있어 KRX 종가와 1~2% 다를 때가 있어요
    (예: 12/17 삼성전자 일봉 180,800 vs KRX 종가 179,000). 그래서 오늘 등락률은 시세의 전일 종가(KRX)로 계산해요."""
    q = quote or {}
    if i != len(d) - 1 or not q.get("price") or not q.get("prev"):
        return None
    if d[i] != np.datetime64(today or now_kst().date(), "D"):
        return None
    try:
        v = float(q["prev"])
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def vol52_max(hist: pd.DataFrame | None, quote: dict | None, today: date | None = None,
              p: dict | None = None) -> dict:
    """한 종목: 최근 recent거래일 중 52주 최대 거래량을 새로 쓴 날(여러 날이면 거래량이 가장 큰 날)의 수치."""
    p = {**V52_DEFAULTS, **(p or {})}
    keys = ("v52_date", "v52_since", "v52_vol", "v52_prev_max", "v52_prev_date", "v52_x_prev", "v52_x20",
            "v52_chg", "v52_up", "v52_dcr", "v52_tv", "v52_brk", "v52_to_high", "v52_ret", "v52_hits",
            "v52_short", "v52_upper", "v52_spark", "v52_spark_up", "v52_spark_pk", "v52_spark_prev")
    out = {k: None for k in keys}
    if hist is None or hist.empty or len(hist) < 80:
        return out
    d, o, h, l, c, v = _session_bars(hist, quote, today)
    n, rcn, lb = len(v), int(p["recent"]), int(p["lookback"])
    hits = []
    for i in range(max(60, n - rcn), n):
        if not np.isfinite(v[i]) or v[i] <= 0:
            continue
        prior = v[win52_start(d, i + 1, lb):i]          # (12/11 점검) 달력 52주(오늘−364일) — 다른 탭과 같은 기준
        prior = prior[np.isfinite(prior)]
        if len(prior) < 60 or v[i] <= prior.max():
            continue
        hits.append(i)
    if not hits:
        return out
    i = max(hits, key=lambda k: v[k])
    s0 = win52_start(d, i + 1, lb)
    prior = np.where(np.isfinite(v[s0:i]), v[s0:i], 0)
    j = s0 + int(np.argmax(prior))
    base20 = v[max(0, i - 20):i]
    base20 = base20[np.isfinite(base20) & (base20 > 0)]
    prev_c = _krx_prev_close(quote, d, i, today) or c[i - 1]
    chg = float((c[i] / prev_c - 1) * 100) if prev_c > 0 else None
    rng = h[i] - l[i]
    ph = h[s0:i]
    ph = ph[np.isfinite(ph)]
    prior_high = float(ph.max()) if len(ph) else None
    sn = int(p["spark"])
    sv = v[-sn:]
    out.update(
        v52_date=pd.Timestamp(d[i]).date(), v52_since=int(n - 1 - i), v52_vol=float(v[i]),
        v52_prev_max=float(v[j]), v52_prev_date=pd.Timestamp(d[j]).date(),
        v52_x_prev=float(v[i] / v[j]) if v[j] > 0 else None,
        v52_x20=float(v[i] / base20.mean()) if len(base20) >= 10 else None,
        v52_chg=chg, v52_up=bool(c[i] >= o[i]),
        v52_dcr=float((c[i] - l[i]) / rng * 100) if rng > 0 else (100.0 if (chg or 0) > 0 else 50.0),
        v52_tv=float(c[i] * v[i]),
        v52_brk=bool(prior_high and h[i] > prior_high),
        v52_to_high=float((prior_high / c[i] - 1) * 100) if prior_high and c[i] > 0 else None,
        v52_ret=float((c[-1] / c[i] - 1) * 100) if c[i] > 0 and i < n - 1 else 0.0,
        v52_hits=len(hits), v52_short=bool(i < lb), v52_upper=bool(chg is not None and chg >= 29.0),
        v52_spark=[0.0 if not np.isfinite(x) else float(x) for x in sv],
        v52_spark_up=[bool(c[k] >= o[k]) for k in range(max(0, n - sn), n)],
        v52_spark_pk=int(len(sv) - (n - i)),
        v52_spark_prev=int(len(sv) - (n - j)) if n - j <= len(sv) else None,
    )
    return out


def vol52_scan(df: pd.DataFrame, histories: dict, quotes: dict, p: dict | None = None) -> pd.DataFrame:
    """보드의 국내 종목 중 최근 recent거래일 안에 52주 최대 거래량을 새로 쓴 종목(그날 거래대금 ≥ min_tv)."""
    p = {**V52_DEFAULTS, **(p or {})}
    today = now_kst().date()
    rows = []
    base = df[df["code"].map(is_kr)]
    if "halted" in base:
        base = base[base["halted"] != True]  # noqa: E712
    for code in base["code"].drop_duplicates():
        hist = (histories.get(code) or (None, None, None))[1]
        res = vol52_max(hist, quotes.get(code), today=today, p=p)
        if res["v52_vol"] is None or (res["v52_tv"] or 0) < p["min_tv"]:
            continue
        rows.append({"code": code, **res})
    out = pd.DataFrame(rows, columns=["code", *vol52_max(None, None).keys()])
    if out.empty:
        return out
    keep = [k for k in ("name", "group", "sector", "price", "change", "to_high", "rs", "rs_1m", "aligned",
                        "cap_krw", "dist_ma20", "days_since_high", "tv_live") if k in df.columns]
    out = out.merge(df[["code", *keep]].drop_duplicates("code"), on="code", how="left")
    if "group" in out:      # 같은 세부 분류에서 같은 기간에 52주 최대 거래량이 같이 나온 종목 수(섹터 동반)
        g = out[~out["group"].isin(list(NON_SECTOR_GROUPS))].groupby("group")["code"].transform("count")
        out["v52_peers"] = g.reindex(out.index).fillna(1).astype(int)
    else:
        out["v52_peers"] = 1
    return out.sort_values("v52_x_prev", ascending=False).reset_index(drop=True)


# 뉴스 제목 키워드 → 거래량이 터진 이유 분류(앞에 있을수록 우선). 악재는 따로 표시해요.
V52_REASONS = [
    ("실적", "earn", ("실적", "영업이익", "어닝", "서프라이즈", "흑자", "최대 매출", "사상 최대", "호실적", "분기 매출", "잠정")),
    ("수주·계약", "deal", ("수주", "공급계약", "공급 계약", "계약 체결", "납품", "수출", "협약", "MOU", "파트너십", "단일판매")),
    ("M&A·지분", "mna", ("인수", "합병", "지분", "최대주주", "매각", "경영권", "공개매수", "투자 유치", "블록딜")),
    ("신기술·승인", "tech", ("개발", "승인", "허가", "FDA", "임상", "특허", "출시", "양산", "세계 최초", "국산화", "기술이전")),
    ("정책·테마", "policy", ("정부", "정책", "법안", "규제", "관세", "대통령", "수혜", "테마", "급등주", "관련주", "특징주")),
    ("리포트", "report", ("목표가", "목표주가", "상향", "매수 의견", "커버리지", "리포트", "증권사")),
    ("주주환원", "share", ("자사주", "배당", "소각", "밸류업", "주주환원")),
]
V52_BAD = ("유상증자", "전환사채", "CB 발행", "오버행", "급락", "하락", "약세", "상장폐지", "횡령", "배임", "적자 전환",
           "거래정지", "감자", "매도 폭탄", "보호예수 해제")


def v52_reasons(titles: list[str]) -> tuple[list[tuple[str, str]], bool]:
    """뉴스 제목들 → [(이유, css키)], 악재 여부."""
    txt = " ".join(titles)
    found = [(lab, k) for lab, k, words in V52_REASONS if any(w in txt for w in words)]
    return found, any(w in txt for w in V52_BAD)


def v52_kind(r) -> tuple[str, str, str]:
    """캔들·자리로 본 거래량 성격 → (라벨, css키, 설명). 효석 원칙: 신고가에서 기록적 거래량 + 윗꼬리 = 클라이맥스 주의."""
    up, chg, dcr = r.get("v52_up"), r.get("v52_chg") or 0, r.get("v52_dcr") or 50
    brk, toh = r.get("v52_brk"), r.get("v52_to_high")
    ext = r.get("dist_ma20")
    ext = float(ext) if ext is not None and ext == ext else 0.0
    near = brk or (toh is not None and toh <= 3)
    if not up and chg < 0:
        return "투매·물량", "dump", "대량 음봉 — 누군가 크게 던진 날. 바닥 확인 전까지는 매수 보류"
    if near and (dcr < 40 or ext >= 30):
        return "클라이맥스 주의", "climax", "고점 근처 기록적 거래량" + (" + 윗꼬리" if dcr < 40 else " + 20일선 과열") + " — 비중 줄이기 신호일 수 있음"
    if up and dcr >= 60 and near:
        return "돌파형", "brk", "52주 고가 부근을 대량 양봉으로 뚫음 — 다음 날 고가 근처에서 버티는지 확인"
    if up and chg >= 3:
        return "바닥 깨움", "wake", "신고가와 거리는 있지만 대량 양봉 — 추세 전환 초입인지 지켜보기"
    return "관찰", "watch", "거래량은 터졌지만 캔들이 애매 — 다음 봉으로 방향 확인"


# ─────────────────────────── 🏭 인더스트리 액션 · 시장 과매도(20 DOWN) ───────────────────────────
# 관점(효석 매매 복기 2026.10): 주도섹터 가능성이 있는 섹터에서 여러 종목이 '같은 날' 평소보다 거래량이 크게(1.5배↑)
# 붙으며 장대양봉이 나오면 = 인더스트리 액션. 그날 신고가·저항 근처를 돌파하는 종목을 아침·종가 분할 매수.
# 3R(+24%)에서 1/3 익절 → 손절 본절(+1%)로 올리기. 숫자 기준은 앱에서 바꿀 수 있는 기본값이에요.
IA_DEFAULTS = {
    "vol_mult": 1.5,     # 평소(직전 20거래일 평균) 거래량의 몇 배
    "min_chg": 3.0,      # 장대양봉: 등락률 % 이상 + 양봉
    "min_n": 2,          # 섹터 안 같은 날 액션 종목 수
    "near_pct": 5.0,     # 직전 52주 고가(저항)까지 % 이내면 '저항 근처'
    "dcr_min": 60.0,     # 종가 강도(고저 범위 안 위치 %)
    "rs_min": 70,        # 원칙
    "min_cap": 3000.0,   # 억원
    "max_ext": 20.0,     # 20일선 이격 최대 %
    "days": 10,          # 최근 며칠 기록
}
IA_AVG_DAYS = 20
IA_HIGH_DAYS = 250


def ia_stock_days(hist: pd.DataFrame | None, quote: dict | None, today: date | None = None,
                  days: int = 10, frac: float = 1.0) -> list[dict]:
    """한 종목의 최근 days거래일 각각: 거래량 배수(직전 20일 평균 대비), 등락률, 양봉, DCR, 직전 52주 고가 대비.
    오늘이 장중이면 오늘 거래량 배수는 지금 시각까지로 환산(frac)해요."""
    if hist is None or hist.empty or len(hist) < IA_AVG_DAYS + days + 2:
        return []
    d, o, h, l, c, v = _session_bars(hist, quote, today)
    n = len(c)
    t64 = np.datetime64(today or now_kst().date(), "D")
    out = []
    for i in range(max(IA_AVG_DAYS + 1, n - days), n):
        base = v[i - IA_AVG_DAYS:i]
        base = base[np.isfinite(base) & (base > 0)]
        if len(base) < IA_AVG_DAYS * 0.7 or not np.isfinite(v[i]):
            continue
        f = frac if (i == n - 1 and d[i] == t64) else 1.0
        vx = float(v[i] / (base.mean() * f))
        prev_c = _krx_prev_close(quote, d, i, today) or c[i - 1]
        chg = float((c[i] / prev_c - 1) * 100) if prev_c > 0 else None
        rng = h[i] - l[i]
        dcr = float((c[i] - l[i]) / rng * 100) if rng > 0 else (100.0 if chg and chg > 0 else 50.0)
        ph = h[max(win52_start(d, i + 1, IA_HIGH_DAYS), 0):i]            # 그날 전 달력 52주
        ph = ph[np.isfinite(ph)]
        prior_high = float(ph.max()) if len(ph) else None
        out.append({
            "date": pd.Timestamp(d[i]).date(), "vx": vx, "chg": chg, "up": bool(c[i] > o[i]), "dcr": dcr,
            "close": float(c[i]), "high": float(h[i]), "prior_high": prior_high,
            "to_res": (prior_high / c[i] - 1) * 100 if prior_high and c[i] > 0 else None,
            "brk_close": bool(prior_high and c[i] > prior_high),
            "brk_touch": bool(prior_high and h[i] > prior_high),
            "tv": float(c[i] * v[i]),
        })
    return out


def industry_action_scan(df: pd.DataFrame, histories: dict, quotes: dict, p: dict | None = None) -> pd.DataFrame:
    """국내 종목 × 최근 days거래일 기록. act = 거래량 배수 ≥ vol_mult & 양봉 & 등락률 ≥ min_chg."""
    p = {**IA_DEFAULTS, **(p or {})}
    today = now_kst().date()
    frac = session_frac()
    rows = []
    base = df[df["code"].map(is_kr) & df["price"].notna()]
    if "halted" in base:
        base = base[base["halted"] != True]  # noqa: E712
    for code, group in zip(base["code"], base["group"]):
        if group in NON_SECTOR_GROUPS:
            continue
        hist = (histories.get(code) or (None, None, None))[1]
        for x in ia_stock_days(hist, quotes.get(code), today, int(p["days"]), frac):
            rows.append({"code": code, "group": group, **x})
    cols = ["code", "group", "date", "vx", "chg", "up", "dcr", "close", "high", "prior_high", "to_res",
            "brk_close", "brk_touch", "tv", "act"]
    if not rows:
        return pd.DataFrame(columns=cols)
    out = pd.DataFrame(rows)
    out["act"] = (out["vx"] >= p["vol_mult"]) & out["up"] & (pd.to_numeric(out["chg"], errors="coerce") >= p["min_chg"])
    return out


def industry_action_sectors(scan: pd.DataFrame, day, p: dict | None = None) -> pd.DataFrame:
    """그날 섹터별: 종목 수, 거래량 1.5배↑ 종목 수, 액션(장대양봉+거래량) 종목 수, 섹터 거래대금 배수(합계 기준), 평균 등락."""
    p = {**IA_DEFAULTS, **(p or {})}
    s = scan[scan["date"] == day]
    if s.empty:
        return pd.DataFrame(columns=["group", "n", "n_vol", "n_act", "sec_vx", "chg", "ia"])
    s = s.assign(tv_base=s["tv"] / s["vx"])
    rows = []
    for g, sub in s.groupby("group"):
        base = sub["tv_base"].replace([np.inf, -np.inf], np.nan).sum()
        rows.append({"group": g, "n": len(sub), "n_vol": int((sub["vx"] >= p["vol_mult"]).sum()),
                     "n_act": int(sub["act"].sum()),
                     "sec_vx": float(sub["tv"].sum() / base) if base else None,
                     "chg": float(pd.to_numeric(sub["chg"], errors="coerce").mean())})
    out = pd.DataFrame(rows)
    out["ia"] = out["n_act"] >= int(p["min_n"])
    return out.sort_values(["ia", "n_act", "sec_vx"], ascending=False).reset_index(drop=True)


def potential_groups(df: pd.DataFrame, leaders: set, near: float = 10.0, min_count: int = 2) -> dict:
    """주도섹터 가능성: 주도섹터(leading_groups 깐깐한 기준) + 시총 3,000억↑ 중 52주 고가 near% 이내 종목이 min_count개↑인 섹터.
    {섹터: '주도섹터' | '신고가 근접 N'}"""
    out = {g: "주도섹터" for g in leaders}
    d = df[df["code"].map(is_kr) & (pd.to_numeric(df["to_high"], errors="coerce") <= near)
           & (pd.to_numeric(df.get("cap_krw"), errors="coerce") >= LEAD_RULES["min_cap"])].drop_duplicates("code")
    for g, n in d.groupby("group").size().items():
        if g not in out and n >= min_count and _real_group(g):
            out[g] = f"신고가 근접 {n}"
    return out


def ia_candidates(df: pd.DataFrame, scan: pd.DataFrame, day, ia_groups: set, p: dict | None = None,
                  idx_rs: dict | None = None, fins: dict | None = None) -> pd.DataFrame:
    """인더스트리 액션 섹터 안에서 그날 거래량이 평소보다 높게 터진 종목 + 매수 조건 점검.
    조건: 거래량 배수 · 장대양봉 · 돌파/저항 근처 · 종가 강도 · RS(70↑ & 지수 RS 위) · 시총 · 20일선 이격"""
    p = {**IA_DEFAULTS, **(p or {})}
    s = scan[(scan["date"] == day) & scan["group"].isin(list(ia_groups)) & (scan["vx"] >= p["vol_mult"])]
    if s.empty:
        return pd.DataFrame()
    keep = [k for k in ("name", "price", "change", "rs", "rs_1m", "cap_krw", "atr_pct", "dist_ma20", "aligned",
                        "lead_rank", "lead_ok", "lead_n", "bo_nth", "to_high") if k in df.columns]
    s = s.merge(df[["code", *keep]].drop_duplicates("code"), on="code", how="left")
    known = {k: v for k, v in (idx_rs or {}).items() if v is not None}
    rows = []
    for _, r in s.iterrows():
        def num(v):
            return None if v is None or (isinstance(v, float) and v != v) else v
        c = {}
        c["vol"] = (True, f"거래량 {r['vx']:.1f}배")
        chg = num(r["chg"])
        c["candle"] = (bool(r["up"] and chg is not None and chg >= p["min_chg"]),
                       f"{'양봉' if r['up'] else '음봉'} {chg:+.1f}%" if chg is not None else "-")
        if r["brk_close"]:
            c["level"] = (True, "52주 고가 종가 돌파")
        elif r["to_res"] is not None and r["to_res"] <= p["near_pct"]:
            c["level"] = (True, f"저항까지 {r['to_res']:.1f}%" + (" · 장중 돌파" if r["brk_touch"] else ""))
        else:
            c["level"] = (False, f"저항까지 {r['to_res']:.1f}%" if r["to_res"] is not None else "고가 모름")
        c["dcr"] = (r["dcr"] >= p["dcr_min"], f"종가 강도 {r['dcr']:.0f}%")
        rs = num(r.get("rs"))
        if rs is None:
            c["rs"] = (None, "RS 없음")
        elif not known or len(known) < len(idx_rs or {}):   # 지수 RS를 하나라도 모르면 매수 후보 탭처럼 '모름'(통과 아님)
            c["rs"] = (None, f"RS {rs:.0f} · 지수 RS 모름")
        else:
            beat = all(rs > v for v in known.values())
            c["rs"] = (rs >= p["rs_min"] and beat, f"RS {rs:.0f}" + ("" if beat else " (지수보다 약함)"))
        cap = num(r.get("cap_krw"))
        c["cap"] = (None if cap is None else cap / 1e8 >= p["min_cap"], format_krw(cap) + "원" if cap else "시총 모름")
        ext = num(r.get("dist_ma20"))
        c["ext"] = (None if ext is None else ext <= p["max_ext"], f"20일선 {ext:+.1f}%" if ext is not None else "-")
        # 원칙: 강하게 치고 나가도 영업이익이 늘지 않으면 배제 → 영업이익 정배열(매수 후보 탭과 같은 판정)
        if fins is not None:
            e = earnings_trend(fins.get(r["code"]), int(p.get("earn_years", 3))).get("earn_ok")
            c["earn"] = (e, {True: "실적 정배열", False: "영업이익 정배열 아님", None: "실적 판정 불가(전망 없음)"}[e])
        fails = [k for k, (ok, _) in c.items() if ok is not True]
        tier = "매수 가능" if not fails else ("1개 미충족" if len(fails) == 1 else "관찰")
        rows.append({"code": r["code"], "group": r["group"], "tier": tier, "fails": fails, "checks": c,
                     **{k: r.get(k) for k in ("name", "vx", "chg", "dcr", "to_res", "brk_close", "close", "rs", "cap_krw",
                                              "atr_pct", "lead_rank", "lead_ok", "bo_nth", "tv")}})
    out = pd.DataFrame(rows)
    order = {"매수 가능": 0, "1개 미충족": 1, "관찰": 2}
    out["_o"] = out["tier"].map(order)
    out["_lr"] = pd.to_numeric(out["lead_rank"], errors="coerce").fillna(99)
    return out.sort_values(["_o", "_lr", "vx"], ascending=[True, True, False]).drop(columns=["_o", "_lr"]).reset_index(drop=True)


_breadth_memo: dict = {}


def _roll_tail(c: np.ndarray, w: int, k: int) -> np.ndarray:
    """마지막 k일의 w일 평균(빈 값이 섞인 날·날이 모자란 날은 NaN)."""
    n, out = len(c), np.full(k, np.nan)
    if n < w:
        return out
    ok = np.isfinite(c)
    cs = np.concatenate(([0.0], np.cumsum(np.where(ok, c, 0.0))))
    ct = np.concatenate(([0], np.cumsum(ok)))
    m = min(k, n - w + 1)
    e = np.arange(n - m + 1, n + 1)
    out[k - m:] = np.where(ct[e] - ct[e - w] == w, (cs[e] - cs[e - w]) / w, np.nan)
    return out


def _health_tail(hist: pd.DataFrame, quote: dict | None, today: date, k: int):
    """한 종목의 마지막 k일: (날짜, 20일선 아래, 200일선 아래, 52주 종가 신고가, 신저가, 상승, 하락) — 1/0, 모르면 NaN."""
    d, _o, _h, _l, c, _v = _session_bars(hist, quote, today)
    d, c = np.asarray(d).astype("datetime64[D]"), np.asarray(c, float)
    if len(d) > 1 and (d[1:] <= d[:-1]).any():         # 같은 날이 두 번이면 뒤 것만(정렬도)
        o = np.argsort(d, kind="stable")
        d, c = d[o], c[o]
        keep = np.append(d[1:] != d[:-1], True)
        d, c = d[keep], c[keep]
    k = min(k, len(c))
    t = c[-k:]
    flag = lambda x, ref: np.where(np.isfinite(ref), x.astype(float), np.nan)  # noqa: E731
    m20, m200 = _roll_tail(c, 20, k), _roll_tail(c, 200, k)
    W = np.lib.stride_tricks.sliding_window_view(np.concatenate((np.full(max(0, 250 + k - len(c)), np.nan), c))[-(250 + k):-1], 250)
    n_ok = np.isfinite(W).sum(axis=1) >= 240
    hi = np.where(n_ok, np.where(np.isfinite(W), W, -np.inf).max(axis=1), np.nan)
    lo = np.where(n_ok, np.where(np.isfinite(W), W, np.inf).min(axis=1), np.nan)
    ch = np.diff(np.concatenate(([np.nan], c)))[-k:]
    with np.errstate(invalid="ignore"):
        return d[-k:], (flag(t < m20 - 1e-9, m20), flag(t < m200 - 1e-9, m200), flag(t > hi, hi), flag(t < lo, lo),
                        flag(ch > 0, ch), flag(ch < 0, ch))


def _health_grid(histories: dict, quotes: dict, today: date, k: int):
    """보드 국내 종목 전체의 날짜별 합계 → (날짜, 합 6줄, 셈 6줄). 표를 만들지 않고 배열로 바로 더해요(예전보다 약 15배 빨라요)."""
    rows = []
    for code, item in list(histories.items()):
        if not is_kr(code) or not item:
            continue
        hist = item[1]
        if hist is None or len(hist) < 60:
            continue
        rows.append(_health_tail(hist, quotes.get(code), today, k))
    if not rows:
        return None
    days = np.unique(np.concatenate([r[0] for r in rows]))
    tot, cnt = np.zeros((6, len(days))), np.zeros((6, len(days)))
    for d, fs in rows:
        ix = np.searchsorted(days, d)
        F = np.array(fs)
        ok = np.isfinite(F)
        tot[:, ix] += np.where(ok, F, 0.0)
        cnt[:, ix] += ok
    return days, tot, cnt


def breadth_series(histories: dict, quotes: dict, days: int = 120) -> pd.DataFrame:
    """보드 국내 종목 중 20일선·200일선 아래에 있는 종목 비율(%)을 날짜별로. 20 DOWN = 20일선 아래 비율.
    (전체 상장사가 아니라 보드에 올라온 종목 기준 근사치예요)"""
    today = now_kst().date()
    key = (today, now_kst().hour * 12 + now_kst().minute // 5, len(histories))
    if key in _breadth_memo:
        return _breadth_memo[key]
    g = _health_grid(histories, quotes, today, days)
    if g is None:
        return pd.DataFrame(columns=["date", "down20", "down200", "n20", "n200"])
    dd, tot, cnt = g
    with np.errstate(invalid="ignore", divide="ignore"):
        out = pd.DataFrame({"date": pd.DatetimeIndex(dd), "down20": tot[0] / cnt[0] * 100, "down200": tot[1] / cnt[1] * 100,
                            "n20": cnt[0].astype(int), "n200": cnt[1].astype(int)})
    out = out[out["n20"] >= max(30, out["n20"].max() * 0.5)].reset_index(drop=True)
    _breadth_memo.clear()
    _breadth_memo[key] = out
    return out


_health_memo: dict = {}


def market_health(histories: dict, quotes: dict, days: int = 120) -> pd.DataFrame:
    """시장 체력(날짜별, 보드 국내 종목 기준 — 전체 상장사가 아니라 보드에 올라온 종목으로 계산한 근사치):
    down20/down200 = 20·200일선 아래 종목 비율(%) · nh/nl = 52주(250거래일) 종가 신고가·신저가 종목 수 ·
    nh_pct/nl_pct = 그 비율(%) · net = 신고가 − 신저가 · adv/dec = 오른·내린 종목 수 · adr = 20일 ADR(상승 합 ÷ 하락 합 × 100)."""
    today = now_kst().date()
    key = (today, now_kst().hour * 12 + now_kst().minute // 5, len(histories))
    if key in _health_memo:
        return _health_memo[key]
    cols = ["date", "down20", "down200", "nh", "nl", "nh_pct", "nl_pct", "net", "adv", "dec", "adr", "n"]
    g = _health_grid(histories, quotes, today, days + 20)
    if g is None:
        return pd.DataFrame(columns=cols)
    dd, tot, cnt = g
    nhl = np.where(cnt[2] > 0, cnt[2], np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = pd.DataFrame({
            "date": pd.DatetimeIndex(dd), "down20": tot[0] / cnt[0] * 100, "down200": tot[1] / cnt[1] * 100,
            "nh": tot[2], "nl": tot[3], "nh_pct": tot[2] / nhl * 100, "nl_pct": tot[3] / nhl * 100, "adv": tot[4], "dec": tot[5]})
    out["adr"] = out["adv"].rolling(20).sum() / out["dec"].rolling(20).sum().replace(0, np.nan) * 100
    out["n"] = cnt[0].astype(int)
    out["net"] = out["nh"] - out["nl"]
    out.loc[np.isnan(nhl), ["nh", "nl", "net", "nh_pct", "nl_pct"]] = np.nan
    out = out[out["n"] >= max(30, out["n"].max() * 0.5)].iloc[-days:].reset_index(drop=True)
    _health_memo.clear()
    _health_memo[key] = out[cols]
    return out[cols]


DEPOSIT_URL = "https://finance.naver.com/sise/sise_deposit.naver"
DEPOSIT_DIAG: dict = {}


def fetch_deposits(pages: int = 3) -> pd.DataFrame:
    """증시 자금(네이버 금융 '증시자금동향', 억원): 날짜 · 투자자예탁금 · 신용잔고. 실패하면 빈 표.
    credit_ratio = 신용잔고 ÷ 예탁금(%) · credit_osc = 신용잔고 5일 평균 ÷ 20일 평균 − 1(%)."""
    cols = ["date", "deposit", "credit", "credit_ratio", "credit_osc"]
    if MOCK:
        rng = np.random.default_rng(7)
        d = pd.bdate_range(end=now_kst().date(), periods=60)
        dep = 900_000 + np.cumsum(rng.normal(0, 8000, len(d)))
        cr = 300_000 + np.cumsum(rng.normal(0, 2500, len(d)))
        t = pd.DataFrame({"date": d, "deposit": dep, "credit": cr})
    else:
        rows = []
        for pg in range(1, pages + 1):
            try:
                r = requests.get(DEPOSIT_URL, params={"page": pg}, timeout=8,
                                 headers={**HEADERS, "Referer": "https://finance.naver.com/sise/"})
                txt = r.content.decode("euc-kr", "ignore")
                DEPOSIT_DIAG.update(status=r.status_code, size=len(txt), url=r.url, trs=txt.count("<tr"),
                                    head=re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", txt))[:300])
            except Exception as exc:  # noqa: BLE001
                DEPOSIT_DIAG.update(error=f"{type(exc).__name__}: {exc}"[:200])
                break
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", txt, flags=re.S):
                m = re.search(r"(\d{2})\.(\d{2})\.(\d{2})", tr)
                if not m:
                    continue
                cells = [re.sub(r"<[^>]+>|\s|&nbsp;", "", x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S)]
                nums = [float(x.replace(",", "")) for x in cells[1:] if x and re.fullmatch(r"-?[\d,]+(\.\d+)?", x)]
                if len(nums) >= 3:        # 예탁금, 증감, 신용잔고, 증감, ...
                    rows.append({"date": pd.Timestamp(2000 + int(m.group(1)), int(m.group(2)), int(m.group(3))),
                                 "deposit": nums[0], "credit": nums[2]})
        DEPOSIT_DIAG["rows"] = len(rows)
        if not rows:
            return pd.DataFrame(columns=cols)
        t = pd.DataFrame(rows).drop_duplicates("date").sort_values("date")
    t = t.reset_index(drop=True)
    t["credit_ratio"] = t["credit"] / t["deposit"] * 100
    t["credit_osc"] = (t["credit"].rolling(5).mean() / t["credit"].rolling(20).mean() - 1) * 100
    return t[cols]


# IBD 공식 노출 5단계(0-20 · 20-40 · 40-60 · 60-80 · 80-100%) — FTD 직후는 20-40%, 상승이 이어지면 40-60%,
# 80-100%는 '상승 추세가 자리 잡았을 때'만(Investor's Business Daily, 'How To Invest After A Follow-Through Day' ·
# 'Risk Management In The Stock Market: How Much Money To Invest Now'). 그 위에 내 원칙(60일선 아래 = 정찰병만, ≤20%)을 씌워요.
IBD_LADDER = {
    "corr": ((0, 20), "조정 국면 — IBD 가장 낮은 단계"),
    "rally12": ((0, 20), "반등 시도(FTD 전) — IBD 가장 낮은 단계"),
    "day3": ((0, 20), "반등 3일차 강세(FTD 전) — 스승님 정찰병, IBD 기준은 아직 0-20%"),
    "susp_ftd": ((0, 20), "의심스러운 FTD(IBD 기준 미달) — 정찰병, IBD 기준은 0-20%"),
    "ftd_new": ((20, 40), "FTD 직후 — IBD 첫 단계 20-40%"),
    "ftd_hold": ((40, 60), "FTD 뒤 상승 지속(랠리 저점 안 깸) — IBD 40-60%"),
    "press": ((40, 60), "상승 둔화(분산일 평소보다 많음) — 노출 줄이기"),
    "up": ((60, 80), "상승 추세 — 분산일·이평 조건이 다 좋으면 80-100%"),
    "up_strong": ((80, 100), "상승 추세가 자리 잡음(60일선 위 · 분산일 평소 이하) — IBD 최고 단계"),
}


def exposure_for(phase: str | None, above60: bool | None, n_after: int | None = None, dd: int | None = None,
                 q50: float | None = None) -> dict:
    """국면 → IBD 기준 권장 노출 + 내 원칙(60일선) 적용 결과.
    {'ibd': '20-40%', 'ibd_why': ..., 'mine': '0-20%' | None, 'final': '0-20%', 'key': 단계}"""
    key = phase or "corr"
    if key == "ftd":
        key = "ftd_new" if (n_after is None or n_after <= 5) else "ftd_hold"
    elif key == "up":
        key = "up_strong" if (above60 and dd is not None and q50 is not None and dd <= q50) else "up"
    (lo, hi), why = IBD_LADDER.get(key, IBD_LADDER["corr"])
    ibd = f"{lo}-{hi}%"
    mine = None
    if above60 is False and hi > 20:
        mine = "0-20%"
    return {"ibd": ibd, "ibd_why": why, "mine": mine, "final": mine or ibd, "key": key, "hi": 20 if mine else hi}


def breadth_zone(down20: float | None) -> tuple[str, str]:
    """20 DOWN 구간 → (이름, 설명)."""
    if down20 is None:
        return "모름", "데이터가 부족해요."
    if down20 >= 90:
        return "과매도권", "20일선 아래 90%↑ — 통상 과매도권. 준비한 유닛을 지표 보며 분할 투입하는 구간이에요."
    if down20 >= 80:
        return "과매도 접근", "80~90% — 과매도에 가까워요. 1차 유닛 투입을 검토할 수 있는 구간이에요."
    if down20 >= 60:
        return "약세", "절반 넘게 20일선 아래 — 신고가 돌파매매는 쉬거나 비중을 줄이는 구간이에요."
    if down20 <= 20:
        return "과열권", "20일선 아래 20% 이하 — 대부분 종목이 단기 추세 위. 저가 매수분은 비중을 줄일 때예요."
    return "보통", "중립 구간이에요."


def ia_buy_signals(df: pd.DataFrame, histories: dict, quotes: dict, idx_hist: dict, p: dict | None = None,
                   recent_days: int = 5, min_count: int = 2, scope_all: bool = False) -> dict:
    """'매수하세요' 신호: 오늘 인더스트리 액션 섹터 안에서 매수 조건을 모두 통과한 종목 + 시장 60일선 위.
    앱 상단 알림과 휴대폰 알림(alert_ia.py)이 같은 판정을 써요."""
    p = {**IA_DEFAULTS, **(p or {})}
    out = {"market_ok": None, "market_text": "", "d20": None, "signals": [], "watch": [], "sectors": {}, "day": None,
           "scan": None, "ia_all": []}
    oks, parts = [], []
    for name, sym in MARKETS.items():
        sm = index_summary((idx_hist.get(sym) or (empty_frame(), None))[0])
        ok = None if not sm or sm.get("above60") is None else bool(sm["above60"])
        oks.append(ok)
        parts.append(f"{name} " + ("?" if ok is None else ("✓" if ok else "✕") + f" {sm['dist60']:+.1f}%"))
    out["market_ok"] = None if None in oks else all(oks)
    out["market_text"] = " · ".join(parts)
    idx_rs = {name: index_rs((idx_hist.get(sym) or (empty_frame(), None))[0], df).get("rs") for name, sym in MARKETS.items()}
    try:
        bs = breadth_series(histories, quotes)
        out["d20"] = float(bs["down20"].iloc[-1]) if len(bs) else None
    except Exception:  # noqa: BLE001 — 과매도 비율은 참고값이라 실패해도 신호 판정은 계속
        out["d20"] = None
    scan = industry_action_scan(df, histories, quotes, {**p, "days": 2})
    if scan.empty:
        return out
    today = now_kst().date()
    day = scan["date"].max()
    out["day"] = day
    out["scan"] = scan[scan["date"] == day].reset_index(drop=True)      # 정찰병 신호(scout.py)가 같이 써요
    secs = industry_action_sectors(scan, day, p)
    out["ia_all"] = list(secs.loc[secs["ia"], "group"])
    leaders = {g for g, _ in leading_groups(df, recent_days, min_count)}
    pot = potential_groups(df, leaders)
    # 원칙: 인더스트리 액션은 '주도섹터 가능성' 섹터에서만 → 판단 보드·정찰병도 이 거른 목록을 써요
    out["ia_pot"] = [g for g in out["ia_all"] if g in pot]
    if day != today:          # 오늘 봉이 없으면(주말·휴일·장 전) 신호 없음
        return out
    if not scope_all:
        secs = secs[secs["group"].isin(list(pot))]
    ia = secs[secs["ia"]]
    if ia.empty:
        return out
    names = scan[(scan["date"] == day) & scan["act"]].merge(df[["code", "name"]], on="code", how="left")
    for g in ia["group"]:
        sub = names[names["group"] == g].sort_values("vx", ascending=False)
        out["sectors"][g] = {"label": pot.get(g, ""), "names": [f"{r.name}" for r in sub.itertuples()],
                             "sec_vx": float(ia.loc[ia["group"] == g, "sec_vx"].iloc[0] or 0)}
    pre = ia_candidates(df, scan, day, set(ia["group"]), p, idx_rs)
    if pre.empty:
        return out
    try:          # 실적은 후보만 받아서 확인(영업이익이 안 느는 종목은 '매수하세요'에서 빼요)
        fins = fetch_financials_many(tuple(pre["code"]))
    except Exception:  # noqa: BLE001 — 실적을 못 받으면 '확인 못 함 = 통과 아님'(영업이익 검사를 건너뛰지 않아요)
        fins = {}
    cand = ia_candidates(df, scan, day, set(ia["group"]), p, idx_rs, fins or {})
    bp = dict(BUY_DEFAULTS)
    for r in cand.itertuples():
        plan = position_plan(float(r.close), r.atr_pct, None, bp)
        lead = None
        if r.lead_ok is True and r.lead_rank == r.lead_rank and r.lead_rank is not None:
            lead = "👑 대장주" if int(r.lead_rank) == 1 else f"섹터 {int(r.lead_rank)}위"
        item = {"code": r.code, "name": r.name, "group": r.group, "price": float(r.close), "chg": r.chg, "vx": r.vx,
                "dcr": r.dcr, "brk": bool(r.brk_close), "to_res": r.to_res, "first": bool(r.brk_close and r.bo_nth == 1),
                "lead": lead, "stop": plan["stop_price"], "stop_pct": plan["stop_pct"], "target": plan["target_price"],
                "fails": [r.checks[k][1] for k in r.fails]}
        if r.tier == "매수 가능":
            out["signals" if out["market_ok"] is True else "watch"].append(item)
        elif r.tier == "1개 미충족":
            out["watch"].append(item)
    return out


def ia_signal_text(sig: dict, title: str) -> str:
    """디스코드·알림용 한글 메시지."""
    lines = [f"🔔 **{title}**  ({now_kst():%m/%d %H:%M})"]
    more = len(sig["signals"]) - 8
    for s in sig["signals"][:8]:            # 최대 8종목(원칙: 최대 8포지션) — 대장주·순위 높은 순
        tags = " · ".join(x for x in (s["lead"], "⭐ 첫 돌파" if s["first"] else None,
                                      "52주 고가 돌파" if s["brk"] else f"저항까지 {s['to_res']:.1f}%") if x)
        sec = sig["sectors"].get(s["group"], {})
        lines += [f"\n**{s['name']}** ({s['code']}) {s['price']:,.0f}원  {s['chg']:+.1f}%",
                  f"  거래량 평소 {s['vx']:.1f}배 · 종가강도 {s['dcr']:.0f}% · {tags}",
                  f"  손절 {s['stop']:,.0f} (-{s['stop_pct']:.1f}%) · 3R {s['target']:,.0f} (+{3 * s['stop_pct']:.0f}%)",
                  f"  🏭 {s['group']} 액션: {', '.join(sec.get('names', [])[:6])}"]
    if more > 0:
        lines.append(f"\n…외 {more}종목은 앱 🏭 인더스트리 액션 탭에서")
    d20 = sig.get("d20")
    lines.append(f"\n시장: {sig['market_text']}" + ("" if d20 is None else f" · 20 DOWN {d20:.0f}%"))
    if d20 is not None and d20 >= 60:
        lines.append("⚠️ 20일선 아래 종목이 절반 넘음 — 정찰병 비중으로만")
    lines.append("원칙: 아침·종가 나눠 사기 · 손절 -8%(ATR) · 3R에서 1/3 익절 → 손절 본절(+1%)")
    return "\n".join(lines)


# ─────────────────────────── 🏁 신고가 후보: 코스피·코스닥 전 종목 스캔 ───────────────────────────
SCAN_BARS = 300        # 직전 52주(250일) + 신선(60일) 판단에 필요한 만큼만


def bars_to_arr(hist: pd.DataFrame | None, keep: int = SCAN_BARS):
    """일봉 표 → 가벼운 배열 묶음 (날짜, 시가, 고가, 저가, 종가, 거래량). 표보다 메모리를 훨씬 덜 써요."""
    if hist is None or hist.empty:
        return None
    h = hist.tail(keep)
    d = h["date"].values.astype("datetime64[D]")
    cols = [pd.to_numeric(h[k], errors="coerce").to_numpy(dtype=np.float32) if k in h else
            pd.to_numeric(h["close"], errors="coerce").to_numpy(dtype=np.float32)
            for k in ("open", "high", "low", "close", "volume")]
    return (d, *cols)


def merge_arr(old, new, keep: int = SCAN_BARS):
    """예전 배열 + 새로 받은 최근 며칠 → 새 날짜부터는 새 값으로 바꿔 붙여요."""
    if old is None:
        return new
    if new is None or not len(new[0]):
        return old
    cut = old[0] < new[0][0]
    return tuple(np.concatenate([o[cut], n])[-keep:] for o, n in zip(old, new))


def arr_df(arr) -> pd.DataFrame:
    d, o, h, l, c, v = arr
    return pd.DataFrame({"date": pd.to_datetime(d), "open": o, "high": h, "low": l, "close": c, "volume": v})


def scan_frame(arrs: dict, quotes: dict, uni: dict, board: pd.DataFrame | None = None,
               today: date | None = None) -> pd.DataFrame:
    """전 종목 배열 + 실시간 시세 → 신고가 후보 계산용 표.
    RS·RS1M은 보드 종목끼리가 아니라 코스피·코스닥 전 종목 안에서의 백분위(오닐 가중: 3M 0.4 · 6·9·12M 0.2씩)예요."""
    today = today or now_kst().date()
    binfo = {r["code"]: r for r in board.drop_duplicates("code")[["code", "name", "group", "sector"]].to_dict("records")} \
        if board is not None and len(board) else {}
    rows = []
    for code, arr in arrs.items():
        # (2026.11.12) 예전엔 숫자 코드만 남겨 0153R0·0011T0 같은 새 형식 코드(2024년 이후 신규상장 대부분)가 통째로 빠졌어요.
        # uni(전 종목 목록)가 이미 주식만(ETF·ETN·스팩·우선주 제외) 담고 있어서 코드 모양으로 거르지 않아요.
        if arr is None or len(arr[0]) < 60 or (uni and code not in uni):
            continue
        q = quotes.get(code) or {}
        vv = arr[5][-5:]
        if not (np.nan_to_num(vv.astype(float)) > 0).any() and not (q.get("volume") or 0) > 0:
            continue                                                       # 거래정지(최근 5일 거래량 0) 빼기
        d, o, h, l, c, v = _session_arrays(*arr, q, today)
        n = len(c)
        price = float(c[-1])
        if not price > 0:
            continue
        w0 = win52_start(d, n, 250)                                    # 달력 52주(네이버·🏔️ 탭과 같은 기준)
        prior = h[w0:n - 1]
        prior = prior[np.isfinite(prior)]
        hi52 = float(max(prior.max() if len(prior) else 0, h[-1]))
        hh = h[w0:]
        dsh = int(np.nanargmax(hh[::-1])) if len(hh) and np.isfinite(hh).any() else None   # 마지막 52주 고점이 며칠 전인지
        rets = {}
        for key, k in (("ret_1m", 21), ("ret_3m", 63), ("ret_6m", 126), ("ret_9m", 189), ("ret_12m", 250)):
            rets[key] = (price / float(c[-1 - k]) - 1) * 100 if n > k and c[-1 - k] > 0 else None
        tv = (c * v)[:-1][-20:]
        tv = tv[np.isfinite(tv)]
        prev = q.get("prev") or (float(c[-2]) if n >= 2 else None)
        b = binfo.get(code)
        u = uni.get(code) or {}
        rows.append({
            "code": code, "name": (b["name"] if b is not None else u.get("name")) or code,
            # (12/11 점검) 업종을 모를 때 '코스피·코스닥'을 섹터로 쓰면 수백 종목이 한 섹터로 묶여 '섹터 동반'이 늘 켜졌어요 → 빈칸(판정 안 함)
            "group": (b["group"] if b is not None else (u.get("industry") or "")),
            "sector": (b["sector"] if b is not None else ""), "market": u.get("market") or "",
            "price": price, "change": (price / prev - 1) * 100 if prev else None,
            "high52": hi52, "days_since_high": dsh, "h52_fixed": False,
            "atr_pct": _atr_np(h[-41:], l[-41:], c[-41:], ATR_DAYS) if n >= 25 else None,
            "ret_1m": rets["ret_1m"], "rs_raw": rs_raw_score(rets),
            "tv20": float(tv.mean()) if len(tv) >= 10 else None, "cap_krw": None,
            "url": quote_url(code), "in_board": b is not None})
    f = pd.DataFrame(rows)
    if f.empty:
        return f
    for col, raw in (("rs", "rs_raw"), ("rs_1m", "ret_1m")):
        vals = pd.to_numeric(f[raw], errors="coerce")
        f[col] = (vals.rank(pct=True, method="average") * 98 + 1).round().where(vals.notna())
    return f


# ─────────────────────────── ⚖️ 1:2:6 매매 (후지모토 시게루 방식) ───────────────────────────
# 핵심: 가격이 떨어져서 더 사는 게 아니라, 내 판단이 맞다는 '새 증거'가 생길 때마다 비중을 늘린다.
#   1  = RSI가 30 아래로 내려갔다가 다시 30 위로 올라온 날 (탐색전, 작게)
#   +2 = 그 뒤 MACD선이 시그널선을 아래→위로 돌파(골든크로스) → 누적 3
#   +6 = 그 뒤 가격이 일목 구름대를 뚫고 올라간 다음, 다시 구름대까지 내려와도 무너지지 않고 버티다 위로 → 누적 9
#   정리도 1:2:6 = MACD 데드크로스에 1 · RSI까지 약해지면 2 · 구름대 아래로 무너지면 남은 6
#   증거 없이 가격이 내려서 더 사면 = 그냥 물타기(금지). 손실을 먼저 정하고 그 안에서 금액을 정한다(1회 위험 계좌 2%).
T126_DEFAULTS = {
    "rsi_n": 14, "rsi_low": 30.0, "rsi_weak": 50.0,
    "macd_fast": 12, "macd_slow": 26, "macd_sig": 9,
    "tenkan": 9, "kijun": 26, "senkou_b": 52, "shift": 26,
    "retest_tol": 2.0,     # 구름대 윗선의 몇 % 위까지 내려오면 '구름대까지 눌림'으로 볼지
    "lookback": 120,       # 최근 며칠 안의 신호만 추적
    "risk_pct": 2.0,       # 영상 예시: 한 번 거래 최대 손실 = 계좌의 2%
}
T126_STAGE = {0: "대기", 1: "1 진입(탐색)", 2: "2 추가(누적 3)", 3: "구름 돌파 · 눌림 대기", 4: "6 추가(누적 9)"}


def _rsi_np(c: np.ndarray, n: int = 14) -> np.ndarray:
    d = np.diff(c, prepend=np.nan)
    up, dn = np.where(d > 0, d, 0.0), np.where(d < 0, -d, 0.0)
    up[0] = dn[0] = 0.0
    au = pd.Series(up).ewm(alpha=1 / n, adjust=False, min_periods=n).mean().to_numpy()
    ad = pd.Series(dn).ewm(alpha=1 / n, adjust=False, min_periods=n).mean().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = au / ad
        out = 100 - 100 / (1 + rs)
    out = np.where(ad == 0, 100.0, out)
    out[:n] = np.nan
    return out


def _t126_indicators_pd(hist: pd.DataFrame, quote: dict | None = None, today: date | None = None,
                    p: dict | None = None) -> pd.DataFrame:
    """일봉(+오늘 실시간) → RSI · MACD · 일목(전환·기준·구름대). 구름대는 26일 앞으로 밀어 그린 값(그날 머리 위 구름)."""
    p = {**T126_DEFAULTS, **(p or {})}
    d, o, h, l, c, v = _session_bars(hist, quote, today)
    df = pd.DataFrame({"date": pd.to_datetime(d), "open": o, "high": h, "low": l, "close": c, "volume": v})
    cs = df["close"]
    df["rsi"] = _rsi_np(c, p["rsi_n"])
    ema_f = cs.ewm(span=p["macd_fast"], adjust=False).mean()
    ema_s = cs.ewm(span=p["macd_slow"], adjust=False).mean()
    df["macd"] = ema_f - ema_s
    df["signal"] = df["macd"].ewm(span=p["macd_sig"], adjust=False).mean()
    hh, ll = df["high"], df["low"]
    tenkan = (hh.rolling(p["tenkan"]).max() + ll.rolling(p["tenkan"]).min()) / 2
    kijun = (hh.rolling(p["kijun"]).max() + ll.rolling(p["kijun"]).min()) / 2
    span_a = ((tenkan + kijun) / 2).shift(p["shift"])
    span_b = ((hh.rolling(p["senkou_b"]).max() + ll.rolling(p["senkou_b"]).min()) / 2).shift(p["shift"])
    df["tenkan"], df["kijun"], df["span_a"], df["span_b"] = tenkan, kijun, span_a, span_b
    df["cloud_top"] = np.fmax(span_a, span_b)
    df["cloud_bot"] = np.fmin(span_a, span_b)
    df.loc[df["macd"].index[:p["macd_slow"]], ["macd", "signal"]] = np.nan
    return df


_T126_IND: dict = {}


def _shift_np(x: np.ndarray, k: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if k <= 0:
        return x.astype(float).copy()
    if k < len(x):
        out[k:] = x[:len(x) - k]
    return out


def t126_indicators(hist: pd.DataFrame, quote: dict | None = None, today: date | None = None,
                    p: dict | None = None) -> pd.DataFrame:
    """일봉(+오늘 실시간) → RSI · MACD · 일목(전환·기준·구름대). _t126_indicators_pd와 같은 값.
    ⚡ 배열로 한 번에 계산하고, 같은 일봉·같은 시세면 지난 계산을 그대로 써요(1:2:6 탭이 수백 종목을 매번 계산했어요)."""
    p = {**T126_DEFAULTS, **(p or {})}
    q = quote or {}
    try:
        key = (id(hist), len(hist), hist["date"].iat[-1] if len(hist) else None, float(hist["close"].iat[-1]) if len(hist) else None,
               q.get("price"), q.get("prev"), q.get("high"), q.get("low"), q.get("open"), q.get("volume"), today,
               tuple(sorted((k2, v2) for k2, v2 in p.items() if isinstance(v2, (int, float)))))
    except Exception:  # noqa: BLE001
        key = None
    if key is not None:
        hit = _T126_IND.get(key)
        if hit is not None and hit[0] is hist:
            return hit[1].copy()
    d, o, h, l, c, v = _session_bars(hist, quote, today)
    c = np.asarray(c, dtype=float)
    cs = pd.Series(c)
    rsi = _rsi_np(c, p["rsi_n"])
    macd = (cs.ewm(span=p["macd_fast"], adjust=False).mean() - cs.ewm(span=p["macd_slow"], adjust=False).mean()).to_numpy().copy()
    signal = pd.Series(macd).ewm(span=p["macd_sig"], adjust=False).mean().to_numpy().copy()
    hh, ll = pd.Series(np.asarray(h, dtype=float)), pd.Series(np.asarray(l, dtype=float))
    tenkan = ((hh.rolling(p["tenkan"]).max() + ll.rolling(p["tenkan"]).min()) / 2).to_numpy()
    kijun = ((hh.rolling(p["kijun"]).max() + ll.rolling(p["kijun"]).min()) / 2).to_numpy()
    span_a = _shift_np((tenkan + kijun) / 2, p["shift"])
    span_b = _shift_np(((hh.rolling(p["senkou_b"]).max() + ll.rolling(p["senkou_b"]).min()) / 2).to_numpy(), p["shift"])
    ms = int(p["macd_slow"])
    macd[:ms] = np.nan
    signal[:ms] = np.nan
    df = pd.DataFrame({"date": pd.to_datetime(d), "open": o, "high": h, "low": l, "close": c, "volume": v,
                       "rsi": rsi, "macd": macd, "signal": signal, "tenkan": tenkan, "kijun": kijun,
                       "span_a": span_a, "span_b": span_b,
                       "cloud_top": np.fmax(span_a, span_b), "cloud_bot": np.fmin(span_a, span_b)})
    if key is not None:
        if len(_T126_IND) > 4000:
            _T126_IND.clear()
        _T126_IND[key] = (hist, df)
    return df.copy()


def t126_scan_one(ind: pd.DataFrame, p: dict | None = None) -> dict:
    """1:2:6 단계를 날짜 순서대로 따라가요. 반드시 1 → 2 → 6 순서(앞 증거 없이 다음 단계 없음)."""
    p = {**T126_DEFAULTS, **(p or {})}
    n = len(ind)
    out = {"stage": 0, "events": [], "stop": None, "os_now": False, "rsi": None, "macd_gap": None,
           "near_gc": False, "near_cloud": None, "exits": [], "entry1": None, "last_event": None, "last_event_ago": None}
    if n < p["senkou_b"] + p["shift"] + 10:
        return out
    r, m, s = ind["rsi"].to_numpy(), ind["macd"].to_numpy(), ind["signal"].to_numpy()
    c, lo = ind["close"].to_numpy(), ind["low"].to_numpy()
    top, bot = ind["cloud_top"].to_numpy(), ind["cloud_bot"].to_numpy()
    dates = ind["date"].dt.date.to_numpy()
    start = max(1, n - int(p["lookback"]))
    state, stop, os_low, in_os, touched, exits = 0, None, None, False, False, set()
    events = []

    def ev(i, kind, label, w=None):
        events.append({"i": i, "date": dates[i], "kind": kind, "label": label, "w": w, "price": float(c[i])})

    for i in range(start, n):
        if not (np.isfinite(r[i]) and np.isfinite(r[i - 1])):
            continue
        if r[i] < p["rsi_low"]:                     # 과매도 구간: 그 구간 최저가 = 탐색 매수의 손절 기준
            os_low = lo[i] if not in_os else min(os_low, lo[i])
            in_os = True
        gc = np.isfinite(m[i - 1]) and m[i - 1] <= s[i - 1] and m[i] > s[i]
        dc = np.isfinite(m[i - 1]) and m[i - 1] >= s[i - 1] and m[i] < s[i]
        if state in (1, 2, 3) and stop is not None and c[i] < stop:
            ev(i, "fail", f"손절 — 과매도 저점 {stop:,.0f} 아래로 마감(증거가 틀림)")
            state, stop, in_os, os_low, touched = 0, None, False, None, False
            continue
        if state == 0:
            if in_os and r[i - 1] < p["rsi_low"] <= r[i]:
                stop = float(os_low)
                ev(i, "buy1", "1 매수 — RSI 30 아래 → 다시 30 위", 1)
                events[-1]["stop"] = stop
                state, in_os, exits = 1, False, set()
        elif state == 1:
            if gc:
                ev(i, "buy2", "2 추가 — MACD 골든크로스(누적 3)", 2)
                state = 2
                if np.isfinite(top[i]) and c[i] > top[i]:
                    ev(i, "break", "구름대 위 — 눌림 확인 대기")
                    state, touched = 3, False
        elif state == 2:
            if np.isfinite(top[i]) and c[i] > top[i]:
                ev(i, "break", "구름대 돌파 — 바로 6 안 넣고 눌림 확인 대기")
                state, touched = 3, False
        elif state == 3:
            if np.isfinite(bot[i]) and c[i] < bot[i]:
                ev(i, "fake", "가짜 돌파 — 구름대 아래로 다시 무너짐")
                state, touched = 2, False
                continue
            if np.isfinite(top[i]) and lo[i] <= top[i] * (1 + p["retest_tol"] / 100):
                touched = True
            if touched and c[i] > c[i - 1] and np.isfinite(top[i]) and c[i] > top[i] and lo[i] > bot[i]:
                ev(i, "buy6", "6 추가 — 구름대가 바닥으로 받쳐 주고 다시 상승(누적 9)", 6)
                state, stop = 4, float(bot[i])
        elif state == 4:
            if np.isfinite(bot[i]):
                stop = float(bot[i])
            if dc and "s1" not in exits:
                ev(i, "sell1", "1 정리 — MACD 데드크로스(경고등 하나)", 1)
                exits.add("s1")
            if r[i - 1] >= p["rsi_weak"] > r[i] and "s2" not in exits:
                ev(i, "sell2", f"2 정리 — RSI {p['rsi_weak']:.0f} 아래로 약해짐(하락 근거 하나 더)", 2)
                exits.add("s2")
            if np.isfinite(bot[i]) and c[i] < bot[i]:
                ev(i, "sell6", "남은 6 정리 — 구름대 아래로 무너짐(상승 구조 깨짐)", 6)
                state, stop, exits = 0, None, set()
    last = n - 1
    out.update(stage=state, events=events, stop=stop, exits=sorted(exits))
    out["rsi"] = float(r[last]) if np.isfinite(r[last]) else None
    out["os_now"] = bool(out["rsi"] is not None and out["rsi"] < p["rsi_low"])
    gap = (m[last] - s[last]) if np.isfinite(m[last]) and np.isfinite(s[last]) else None
    out["macd_gap"] = float(gap) if gap is not None else None
    if gap is not None and gap < 0 and n > 4 and np.all(np.diff(m[-4:] - s[-4:]) > 0):
        out["near_gc"] = True                        # 히스토그램이 3일 연속 줄어듦 → 골든크로스 임박
    if np.isfinite(top[last]) and c[last] > 0:
        out["near_cloud"] = float((top[last] / c[last] - 1) * 100)   # +면 구름대 윗선까지 남은 %, -면 위
    out["cloud_top"] = float(top[last]) if np.isfinite(top[last]) else None
    out["cloud_bot"] = float(bot[last]) if np.isfinite(bot[last]) else None
    entries = [e for e in events if e["kind"] == "buy1"]
    out["entry1"] = entries[-1] if entries and state in (1, 2, 3, 4) else None
    if events:
        out["last_event"] = events[-1]
        out["last_event_ago"] = last - events[-1]["i"]
    return out


def t126_screen(df: pd.DataFrame, histories: dict, quotes: dict, p: dict | None = None) -> pd.DataFrame:
    """국내 종목 1:2:6 상태표."""
    p = {**T126_DEFAULTS, **(p or {})}
    today = now_kst().date()
    rows = []
    base = df[df["code"].map(is_kr) & df["price"].notna()]
    if "halted" in base:
        base = base[base["halted"] != True]  # noqa: E712
    for code in base["code"]:
        hist = (histories.get(code) or (None, None, None))[1]
        if hist is None or len(hist) < 100:
            continue
        try:
            st_ = t126_scan_one(t126_indicators(hist, quotes.get(code), today, p), p)
        except Exception:  # noqa: BLE001 — 한 종목 계산 실패가 표 전체를 막지 않게
            continue
        le = st_["last_event"]
        rows.append({"code": code, "stage": st_["stage"], "os_now": st_["os_now"], "rsi": st_["rsi"],
                     "macd_gap": st_["macd_gap"], "near_gc": st_["near_gc"], "near_cloud": st_["near_cloud"],
                     "cloud_top": st_.get("cloud_top"), "cloud_bot": st_.get("cloud_bot"), "stop": st_["stop"],
                     "exits": st_["exits"], "entry1_price": (st_["entry1"] or {}).get("price"),
                     "entry1_date": (st_["entry1"] or {}).get("date"),
                     "ev_kind": le["kind"] if le else None, "ev_label": le["label"] if le else None,
                     "ev_date": le["date"] if le else None, "ev_ago": st_["last_event_ago"],
                     "events": st_["events"]})
    cols = ["code", "stage", "os_now", "rsi", "macd_gap", "near_gc", "near_cloud", "cloud_top", "cloud_bot", "stop",
            "exits", "entry1_price", "entry1_date", "ev_kind", "ev_label", "ev_date", "ev_ago", "events"]
    out = pd.DataFrame(rows, columns=cols)
    if out.empty:
        return out
    keep = [k for k in ("name", "group", "price", "change", "cap_krw", "rs", "to_high", "atr_pct") if k in df.columns]
    return out.merge(df[["code", *keep]].drop_duplicates("code"), on="code", how="left")


# ─────────────────────────── 1:2:6 모의 계좌(시드 1천만 원, 스스로 매매) ───────────────────────────
# 시작일부터 하루씩 넘기며 1:2:6 신호대로 사고팔아요. 고르는 기준은 세 가지:
#   원칙   = 1 → +2 → +6 순서로만 늘림(물타기 없음) · 1회 위험 = 계좌 × 위험% · 한 종목 최대 비중 · 동시 보유 최대 N
#   펀더멘털 = 올해 영업이익이 작년보다 늘어난 종목만 (영업이익이 늘지 않으면 신호가 좋아도 안 삼)
#   내러티브 = 공부 자료·리포트에 들어 있는 종목(투자 이야기가 있는 종목)만 · 같은 날 신호가 겹치면 영업이익 증가율·시총 큰 순
# 체결 = 신호가 나온 날 종가 · 수수료 0.015%(사고팔 때) · 거래세 0.20%(팔 때)
T126_SIM_DEFAULTS = {"seed": 10_000_000, "risk_pct": 1.5, "max_pos": 8, "max_weight": 19.0,
                     "fee": 0.00015, "tax": 0.0020, "min_cap": 3000e8}


def t126_sim(df: pd.DataFrame, histories: dict, quotes: dict, start: date, meta: dict,
             index_df: pd.DataFrame | None = None, p: dict | None = None, sim: dict | None = None) -> dict:
    """meta = {코드: {"op_txt", "op_g", "narr"}} — 펀더멘털·내러티브를 통과한 종목만 넣어 주세요."""
    p = {**T126_DEFAULTS, **(p or {})}
    s = {**T126_SIM_DEFAULTS, **(sim or {})}
    today = now_kst().date()
    start_ts = pd.Timestamp(start)
    info = df.drop_duplicates("code").set_index("code")
    closes, evs = {}, []
    for code in meta:
        if code not in info.index:
            continue
        hist = (histories.get(code) or (None, None, None))[1]
        if hist is None or len(hist) < 100:
            continue
        cap = info.at[code, "cap_krw"] if "cap_krw" in info.columns else None
        if cap is None or pd.isna(cap) or float(cap) < s["min_cap"]:
            continue
        try:
            ind = t126_indicators(hist, quotes.get(code), today, p)
            nb = int((ind["date"] >= start_ts).sum())
            if nb < 2:
                continue
            st_ = t126_scan_one(ind, {**p, "lookback": nb})
        except Exception:  # noqa: BLE001
            continue
        closes[code] = pd.Series(ind["close"].to_numpy(), index=ind["date"].dt.normalize()).groupby(level=0).last()
        for e in st_["events"]:
            if e["kind"] in ("buy1", "buy2", "buy6", "sell1", "sell2", "sell6", "fail"):
                evs.append({**e, "code": code, "date": pd.Timestamp(e["date"])})
    if not closes:
        return {"ok": False}
    days = sorted({d for sr in closes.values() for d in sr.index if d >= start_ts})
    px = pd.DataFrame(closes).reindex(sorted(set().union(*[sr.index for sr in closes.values()]))).ffill()
    order = {"fail": 0, "sell6": 1, "sell2": 2, "sell1": 3, "buy6": 4, "buy2": 5, "buy1": 6}
    by_day: dict = {}
    for e in evs:
        by_day.setdefault(e["date"], []).append(e)

    cash, pos, trades, curve, closed = float(s["seed"]), {}, [], [], []

    def name(c):
        return str(info.at[c, "name"]) if "name" in info.columns and c in info.index else c

    def equity_on(d):
        row = px.loc[d] if d in px.index else None
        v = cash
        for c, h in pos.items():
            pr = row[c] if row is not None and c in row and pd.notna(row[c]) else h["last"]
            v += h["qty"] * pr
        return v

    def sell(c, d, price, qty, why):
        nonlocal cash
        h = pos[c]
        qty = min(qty, h["qty"])
        if qty <= 0:
            return
        gross = qty * price
        net = gross * (1 - s["fee"] - s["tax"])
        cost = h["cost"] * qty / h["qty"]
        pnl = net - cost
        cash += net
        h["qty"] -= qty
        h["cost"] -= cost
        h["realized"] += pnl
        trades.append({"date": d, "code": c, "name": name(c), "side": "매도", "why": why, "price": price,
                       "qty": qty, "amount": gross, "pnl": pnl})
        if h["qty"] <= 0:
            closed.append({"code": c, "name": name(c), "pnl": h["realized"], "opened": h["opened"], "closed": d})
            del pos[c]

    def buy(c, d, price, amt, why, w):
        nonlocal cash
        amt = min(amt, cash / (1 + s["fee"]))
        qty = int(amt // price)
        if qty <= 0:
            return 0
        cost = qty * price * (1 + s["fee"])
        cash -= cost
        h = pos.setdefault(c, {"qty": 0, "cost": 0.0, "realized": 0.0, "units": 0, "peak": 0, "opened": d,
                               "plan": 0.0, "stop": None, "last": price, "why": []})
        h["qty"] += qty
        h["cost"] += cost
        h["units"] += w
        h["peak"] = max(h["peak"], h["qty"])
        h["why"].append(why)
        trades.append({"date": d, "code": c, "name": name(c), "side": "매수", "why": why, "price": price,
                       "qty": qty, "amount": qty * price, "pnl": None})
        return qty

    for d in days:
        for e in sorted(by_day.get(d, []), key=lambda x: (order[x["kind"]], -(meta[x["code"]].get("op_g") or 0),
                                                           -float(info.at[x["code"], "cap_krw"] or 0))):
            c, k, price = e["code"], e["kind"], float(e["price"])
            if k in ("fail", "sell6") and c in pos:
                sell(c, d, price, pos[c]["qty"], e["label"])
            elif k in ("sell1", "sell2") and c in pos:
                sell(c, d, price, max(1, round(pos[c]["peak"] * (1 if k == "sell1" else 2) / 9)), e["label"])
            elif k == "buy1" and c not in pos and len(pos) < s["max_pos"]:
                eq = equity_on(d)
                stop = e.get("stop")
                dist = (price - stop) / price if stop and stop < price else 0.08
                dist = max(dist, 0.03)                 # 손절 거리가 너무 짧으면 금액이 과해져서 최소 3%로 봐요
                plan = min(eq * s["risk_pct"] / 100 / dist, eq * s["max_weight"] / 100)
                if buy(c, d, price, plan / 9, e["label"], 1):
                    pos[c].update(plan=plan, stop=stop)
            elif k == "buy2" and c in pos and pos[c]["units"] == 1:
                buy(c, d, price, pos[c]["plan"] * 2 / 9, e["label"], 2)
            elif k == "buy6" and c in pos and pos[c]["units"] == 3:
                buy(c, d, price, pos[c]["plan"] * 6 / 9, e["label"], 6)
        row = px.loc[d] if d in px.index else None
        for c, h in pos.items():
            if row is not None and pd.notna(row.get(c)):
                h["last"] = float(row[c])
        curve.append({"date": d, "equity": equity_on(d), "cash": cash})

    cv = pd.DataFrame(curve)
    if index_df is not None and len(index_df) and len(cv):
        ix = index_df.assign(date=pd.to_datetime(index_df["date"]).dt.normalize()).set_index("date")["close"]
        ix = pd.to_numeric(ix, errors="coerce").groupby(level=0).last().reindex(cv["date"]).ffill().bfill()
        if ix.notna().any() and ix.iloc[0]:
            cv["kospi"] = (ix / ix.iloc[0] * s["seed"]).to_numpy()
    eq_now = float(cv["equity"].iloc[-1]) if len(cv) else s["seed"]
    peak = cv["equity"].cummax() if len(cv) else pd.Series([s["seed"]])
    mdd = float(((cv["equity"] / peak - 1) * 100).min()) if len(cv) else 0.0
    hold = []
    for c, h in pos.items():
        val = h["qty"] * h["last"]
        hold.append({"code": c, "name": name(c), "units": h["units"], "qty": h["qty"], "avg": h["cost"] / h["qty"],
                     "price": h["last"], "value": val, "ret": (val / h["cost"] - 1) * 100 if h["cost"] else 0.0,
                     "pnl": val - h["cost"], "opened": h["opened"], "why": h["why"], **meta.get(c, {})})
    wins = sum(1 for x in closed if x["pnl"] > 0)
    return {"ok": True, "curve": cv, "hold": sorted(hold, key=lambda x: -x["value"]), "trades": trades[::-1],
            "cash": cash, "equity": eq_now, "seed": s["seed"], "ret": (eq_now / s["seed"] - 1) * 100,
            "pnl": eq_now - s["seed"], "realized": sum(x["pnl"] for x in trades if x["pnl"] is not None),
            "closed": len(closed), "wins": wins, "mdd": mdd,
            "kospi_ret": (float(cv["kospi"].iloc[-1]) / s["seed"] - 1) * 100 if "kospi" in cv else None,
            "universe": len(closes), "start": days[0] if days else start_ts}


# ─────────────────────────── 🪃 눌림 타점 모의 계좌(시드 1천만 원, 스스로 매매) ───────────────────────────
# 시작일부터 하루씩 넘기며 '그날까지의 일봉만' 보고 눌림 타점(pullback_setup)이 뜨면 사고, 내 원칙대로 팔아요.
#   진입  = 시장(코스피·코스닥 둘 다 60일선 위) + 그날 기준 RS(오닐식, 보드 국내 종목끼리) ≥ rs_min
#           + 눌림 자리(추세·눌림 폭·지지선) + 손익비(전고점까지) ≥ rr_min + 반등 캔들 → 그날 종가 매수
#   금액  = 계좌 × 위험% ÷ (매수가 − 손절가) · 한 종목 최대 비중 · 동시 보유 최대 N · 현금 한도
#   청산  = 손절가 터치(갭이면 시가) 전부 · 3R 도달 절반 익절 → 손절 본절 · +4R부터 손절 +1R, +5R → +2R …
#           나머지는 5일선이 50일선에 닿으면 종가 정리
#   펀더멘털·내러티브 = 올해 영업이익 증가 + (선택) 공부 자료 종목 — meta로 넘겨 주세요
PB_SIM_DEFAULTS = {"seed": 10_000_000, "risk_pct": 1.5, "max_pos": 8, "max_weight": 19.0, "rr_min": 3.0,
                   "fee": 0.00015, "tax": 0.0020, "min_cap": 3000e8, "market_filter": True}


def _rs_matrix(px: pd.DataFrame) -> pd.DataFrame:
    """날짜 × 종목 종가 → 그날 기준 RS(1~99). 0.4×3M + 0.2×6M + 0.2×9M + 0.2×12M, 있는 기간만으로 가중치를 나눠요."""
    num = pd.DataFrame(0.0, index=px.index, columns=px.columns)
    den = pd.DataFrame(0.0, index=px.index, columns=px.columns)
    for w, k in ((0.4, 63), (0.2, 126), (0.2, 189), (0.2, 252)):
        r = px / px.shift(k) - 1
        ok = r.notna()
        num += r.fillna(0) * w
        den += ok * w
    raw = (num / den.where(den > 0)).where(den >= 0.4)          # 3개월치도 없으면 RS 없음
    return (raw.rank(axis=1, pct=True) * 98 + 1).round()


def pb_sim(df: pd.DataFrame, histories: dict, quotes: dict, start: date, meta: dict,
           indexes: dict | None = None, p: dict | None = None, sim: dict | None = None) -> dict:
    """meta = {코드: {"op_txt", "op_g", "narr"}}, indexes = {"KOSPI": 일봉, "KOSDAQ": 일봉}."""
    p = {**PB_DEFAULTS, **(p or {})}
    s = {**PB_SIM_DEFAULTS, **(sim or {})}
    today = now_kst().date()
    start_ts = pd.Timestamp(start)
    info = df.drop_duplicates("code").set_index("code")

    def name(c):
        return str(info.at[c, "name"]) if "name" in info.columns and c in info.index else c

    # 1) 일봉(마지막 칸 = 지금 세션) — RS는 보드 국내 종목 전체끼리, 매매는 meta 종목만
    bars, closes = {}, {}
    for code in info.index:
        if not is_kr(code):
            continue
        hist = (histories.get(code) or (None, None, None))[1]
        if hist is None or len(hist) < 80:
            continue
        try:
            d_, o_, h_, l_, c_, v_ = _session_bars(hist, quotes.get(code), today)
        except Exception:  # noqa: BLE001
            continue
        idx = pd.DatetimeIndex(pd.to_datetime(d_))
        closes[code] = pd.Series(c_, index=idx).groupby(level=0).last()
        if code in meta and len(c_) >= 200:
            cap = info.at[code, "cap_krw"] if "cap_krw" in info.columns else None
            if cap is None or pd.isna(cap) or float(cap) < s["min_cap"]:
                continue
            cs = pd.Series(c_)
            ma = {k: cs.rolling(k).mean().to_numpy() for k in (5, 20, 50, 60, 120)}
            prev_c = np.r_[np.nan, c_[:-1]]
            prev_h = np.r_[np.nan, h_[:-1]]
            rng = h_ - l_
            dcr = np.where(rng > 0, (c_ - l_) / np.where(rng > 0, rng, 1) * 100, 50.0)
            bounce = ((c_ > o_) & (dcr >= 60) & (c_ > prev_c)) | (c_ > prev_h)
            trend = (ma[60] > ma[120]) & (ma[60] > np.r_[np.full(5, np.nan), ma[60][:-5]]) & (ma[20] > ma[60])
            tv20 = pd.Series(c_ * v_).rolling(20, min_periods=10).mean().to_numpy()
            bars[code] = {"d": idx, "pos": {dt: i for i, dt in enumerate(idx)}, "o": o_, "h": h_, "l": l_, "c": c_,
                          "v": v_, "dd": d_, "ma5": ma[5], "ma50": ma[50], "pre": trend & bounce, "tv20": tv20}
    if not bars:
        return {"ok": False}
    px = pd.DataFrame(closes).sort_index().ffill(limit=5)
    rs = _rs_matrix(px)
    days = [d for d in px.index if d >= start_ts and any(d in b["pos"] for b in bars.values())]
    if not days:
        return {"ok": False}

    # 2) 시장: 코스피·코스닥 둘 다 그날 종가가 60일선 위여야 신규 매수 (원칙: 60일선 아래면 쉼)
    mk_ok = pd.Series(True, index=px.index)
    mk_known = False
    for nm, idf in (indexes or {}).items():
        if idf is None or len(idf) < 61:
            continue
        cl = pd.to_numeric(idf.set_index(pd.to_datetime(idf["date"]).dt.normalize())["close"], errors="coerce")
        cl = cl.groupby(level=0).last()
        ok = (cl > cl.rolling(60).mean()).reindex(px.index).ffill().fillna(False).astype(bool)
        mk_ok &= ok
        mk_known = True
    if not s["market_filter"]:
        mk_ok[:] = True

    cash, pos, trades, curve, book = float(s["seed"]), {}, [], [], []

    def equity_on(d):
        v = cash
        for c, hd in pos.items():
            b = bars[c]
            i = b["pos"].get(d)
            v += hd["qty"] * (float(b["c"][i]) if i is not None else hd["last"])
        return v

    def sell(c, d, price, qty, why):
        nonlocal cash
        hd = pos[c]
        qty = min(int(qty), hd["qty"])
        if qty <= 0:
            return
        gross = qty * price
        net = gross * (1 - s["fee"] - s["tax"])
        cost = hd["cost"] * qty / hd["qty"]
        pnl = net - cost
        cash += net
        hd["qty"] -= qty
        hd["cost"] -= cost
        hd["realized"] += pnl
        hd["exits"].append((d, price, qty, why))
        r_mult = pnl / (hd["risk_ps"] * qty) if hd["risk_ps"] > 0 else None
        trades.append({"date": d, "code": c, "name": name(c), "side": "매도", "why": why, "price": price, "qty": qty,
                       "amount": gross, "pnl": pnl, "r": r_mult})
        if hd["qty"] <= 0:
            j = hd["journal"]
            sold = sum(x[2] for x in hd["exits"])
            j.update(status="청산", exit_date=d, exit_px=sum(x[1] * x[2] for x in hd["exits"]) / sold,
                     exit_why=" → ".join(dict.fromkeys(x[3] for x in hd["exits"])), pnl=hd["realized"],
                     ret=hd["realized"] / hd["cost0"] * 100,
                     r=hd["realized"] / hd["risk0"] if hd["risk0"] > 0 else None,
                     days=len([x for x in days if hd["opened"] < x <= d]))
            del pos[c]

    for d in days:
        exited_today = set()
        # ── 보유 종목: 손절 → 3R 절반 → 5일선·50일선 → 손절가 끌어올리기
        for c in list(pos):
            hd, b = pos[c], bars[c]
            i = b["pos"].get(d)
            if i is None or d <= hd["opened"]:
                continue
            o, h, l, cl = (float(b[k][i]) for k in ("o", "h", "l", "c"))
            hd["last"] = cl
            if l <= hd["stop"]:
                fill = o if o < hd["stop"] else hd["stop"]
                lock = (hd["stop"] - hd["entry"]) / hd["risk_ps"]
                why = "손절(지지선 이탈)" if lock < -0.05 else ("본절 정리" if lock < 0.5 else f"+{lock:.0f}R 잠금 정리")
                sell(c, d, fill, hd["qty"], why)
                exited_today.add(c)
                continue
            if not hd["half"] and h >= hd["t3"]:
                sell(c, d, max(o, hd["t3"]), max(1, hd["qty"] // 2), "3R 도달 — 절반 익절")
                hd["half"] = True
                hd["stop"] = max(hd["stop"], hd["entry"])
                if c not in pos:
                    exited_today.add(c)
                    continue
            if hd["half"] and b["ma5"][i] == b["ma5"][i] and b["ma5"][i] <= b["ma50"][i]:
                sell(c, d, cl, hd["qty"], "5일선이 50일선 터치 — 나머지 정리")
                exited_today.add(c)
                continue
            hd["peak"] = max(hd["peak"], h)
            peak_r = (hd["peak"] - hd["entry"]) / hd["risk_ps"]
            if peak_r >= 4:
                hd["stop"] = max(hd["stop"], hd["entry"] + (int(peak_r) - 3) * hd["risk_ps"])
            elif peak_r >= 2:
                hd["stop"] = max(hd["stop"], hd["entry"])
        # ── 신규 매수
        if mk_ok.get(d, True) and len(pos) < s["max_pos"]:
            rs_row = rs.loc[d] if d in rs.index else None
            cands = []
            for c, b in bars.items():
                if c in pos or c in exited_today:
                    continue
                i = b["pos"].get(d)
                if i is None or i < 130 or not b["pre"][i]:
                    continue
                r_ = rs_row.get(c) if rs_row is not None else None
                if not (r_ == r_ and r_ is not None and r_ >= p["rs_min"]):
                    continue
                if not (b["tv20"][i] >= p["min_tv"]):
                    continue
                lo = max(0, i - 259)
                try:
                    res = pullback_setup(b["dd"][lo:i + 1], b["o"][lo:i + 1], b["h"][lo:i + 1], b["l"][lo:i + 1],
                                         b["c"][lo:i + 1], b["v"][lo:i + 1], p)
                except Exception:  # noqa: BLE001
                    res = None
                if not res or res["pb_rr"] < s["rr_min"] or not res["pb_bounce"]:
                    continue
                score = (min(res["pb_rr"], 6) / 6 * 40 + (15 if res["pb_dry"] == res["pb_dry"] and res["pb_dry"] <= 0.9 else 0)
                         + float(r_) / 99 * 20 + (10 if (res.get("pb_ud") or 0) >= 1.2 else 0)
                         + min(meta[c].get("op_g") or 0, 100) / 10)
                cands.append((score, c, i, float(r_), res))
            for score, c, i, r_, res in sorted(cands, key=lambda x: -x[0]):
                if len(pos) >= s["max_pos"]:
                    break
                b = bars[c]
                price = float(b["c"][i])
                stop = float(res["pb_stop"])
                risk_ps = price - stop
                if risk_ps <= 0:
                    continue
                eq = equity_on(d)
                qty = int(min(eq * s["risk_pct"] / 100 / risk_ps, eq * s["max_weight"] / 100 / price,
                              cash / (price * (1 + s["fee"]))))
                if qty <= 0:
                    continue
                cost = qty * price * (1 + s["fee"])
                cash -= cost
                why = (f"눌림 매수 · {res['pb_support']} {res['pb_sup']:,.0f} 지지 · 고점 대비 -{res['pb_depth']:.1f}% "
                       f"{res['pb_days']}일 · 손익비 {res['pb_rr']:.1f} · RS {r_:.0f}")
                jr = {"code": c, "name": name(c), "status": "보유", "entry_date": d, "entry_px": price, "qty": qty,
                      "stop0": stop, "stop_pct": risk_ps / price * 100, "t3": price + 3 * risk_ps, "target": res["pb_hi"],
                      "rr": res["pb_rr"], "support": f"{res['pb_support']} {res['pb_sup']:,.0f}",
                      "depth": res["pb_depth"], "pb_days": res["pb_days"], "dry": res["pb_dry"], "rs": r_,
                      "weight": qty * price / eq * 100, "risk_won": qty * risk_ps, **meta.get(c, {})}
                book.append(jr)
                pos[c] = {"qty": qty, "cost": cost, "cost0": cost, "realized": 0.0, "entry": price, "stop": stop,
                          "risk_ps": risk_ps, "risk0": qty * risk_ps, "t3": price + 3 * risk_ps, "half": False,
                          "peak": price, "last": price, "opened": d, "exits": [], "journal": jr}
                trades.append({"date": d, "code": c, "name": name(c), "side": "매수", "why": why, "price": price,
                               "qty": qty, "amount": qty * price, "pnl": None, "r": None})
        curve.append({"date": d, "equity": equity_on(d), "cash": cash})

    cv = pd.DataFrame(curve)
    kospi = (indexes or {}).get("KOSPI")
    if kospi is not None and len(kospi) and len(cv):
        ix = kospi.assign(date=pd.to_datetime(kospi["date"]).dt.normalize()).set_index("date")["close"]
        ix = pd.to_numeric(ix, errors="coerce").groupby(level=0).last().reindex(cv["date"]).ffill().bfill()
        if ix.notna().any() and ix.iloc[0]:
            cv["kospi"] = (ix / ix.iloc[0] * s["seed"]).to_numpy()
    eq_now = float(cv["equity"].iloc[-1])
    mdd = float(((cv["equity"] / cv["equity"].cummax() - 1) * 100).min())
    hold = []
    for c, hd in pos.items():
        val = hd["qty"] * hd["last"]
        j = hd["journal"]
        j.update(cur_px=hd["last"], cur_stop=hd["stop"], half=hd["half"], pnl=hd["realized"] + val - hd["cost"],
                 ret=(hd["realized"] + val - hd["cost"]) / hd["cost0"] * 100,
                 r=(hd["realized"] + val - hd["cost"]) / hd["risk0"] if hd["risk0"] > 0 else None,
                 days=len([x for x in days if x > hd["opened"]]))
        hold.append({"code": c, "name": name(c), "qty": hd["qty"], "avg": hd["entry"], "price": hd["last"],
                     "value": val, "ret": (hd["last"] / hd["entry"] - 1) * 100, "pnl": val - hd["cost"],
                     "stop": hd["stop"], "t3": hd["t3"], "half": hd["half"], "opened": hd["opened"], **meta.get(c, {})})
    closed = [j for j in book if j["status"] == "청산"]
    wins = [j for j in closed if j["pnl"] > 0]
    losses = [j for j in closed if j["pnl"] <= 0]
    rs_ = [j["r"] for j in closed if j.get("r") is not None]
    gross_w, gross_l = sum(j["pnl"] for j in wins), -sum(j["pnl"] for j in losses)
    return {"ok": True, "curve": cv, "hold": sorted(hold, key=lambda x: -x["value"]), "trades": trades[::-1],
            "journal": book[::-1], "cash": cash, "equity": eq_now, "seed": s["seed"],
            "ret": (eq_now / s["seed"] - 1) * 100, "pnl": eq_now - s["seed"],
            "realized": sum(x["pnl"] for x in trades if x["pnl"] is not None),
            "closed": len(closed), "wins": len(wins), "mdd": mdd,
            "avg_r": float(np.mean(rs_)) if rs_ else None,
            "avg_win": gross_w / len(wins) if wins else None, "avg_loss": -gross_l / len(losses) if losses else None,
            "pf": gross_w / gross_l if gross_l > 0 else None,
            "kospi_ret": (float(cv["kospi"].iloc[-1]) / s["seed"] - 1) * 100 if "kospi" in cv else None,
            "universe": len(bars), "start": days[0], "end": days[-1], "market_known": mk_known,
            "market_off_days": int((~mk_ok.reindex(days).fillna(True)).sum())}


def t126_size(equity: float | None, price: float | None, stop: float | None, risk_pct: float, weight: int) -> dict:
    """손실 먼저: 손절까지 거리로 '이번 거래 최대 금액'(계좌 × 위험% ÷ 손절 거리)을 정하고 1:2:6으로 나눠요."""
    out = {"stop_pct": None, "total": None, "amount": None, "shares": None}
    if not price or not stop or stop >= price:
        return out
    dist = (price - stop) / price * 100
    out["stop_pct"] = dist
    if equity:
        total = min(equity * risk_pct / 100 / (dist / 100), equity)
        amt = total * weight / 9
        out.update(total=total, amount=amt, shares=int(amt // price))
    return out


# ─────────────────────────── 깨진 일봉 거르기(네이버 데이터 오류) ───────────────────────────
# (2026.10.18) 에스원 10/14 일봉이 네이버 모든 출처에서 고가 106,500·종가 96,300으로 왔는데, 다음 날(10/15)의
# '전일 대비 +12,800 → 98,500'으로 보면 10/14 진짜 종가는 85,700(HTS도 8만원대 작은 봉) → 깨진 봉이 52주 최고가가 됐어요.
# 모바일 일별 시세(종가 + 전일 대비)로 '그날 종가 = 다음 날 종가 − 다음 날 전일 대비'가 맞는지 확인해요.
# 넥장 때문에 전일 대비 기준이 조금 달라 평소에도 1% 안쪽은 어긋나요 → BAR_BAD_PCT(4%)보다 크면 깨진 봉으로 봐요.
BAR_BAD_PCT = 4.0
BAR_FIX: dict[str, dict] = {}          # {코드: {날짜(YYYY-MM-DD): {"close": 진짜 종가, "high": 고친 고가, "low": 고친 저가}}}
_bar_chk_cache: dict[tuple, tuple] = {}


def daily_prices(code: str, pages: int = 1, size: int = 60) -> list[dict]:
    """모바일 일별 시세 [{date, open, high, low, close, chg}] (최근부터)."""
    out = []
    for page in range(1, pages + 1):
        js = _get_json([f"{M_API}/stock/{code}/price"], params={"pageSize": size, "page": page}, timeout=6)
        if not isinstance(js, list) or not js:
            break
        for d in js:
            try:
                out.append({"date": str(d.get("localTradedAt"))[:10], "open": _num(d.get("openPrice")),
                            "high": _num(d.get("highPrice")), "low": _num(d.get("lowPrice")),
                            "close": _num(d.get("closePrice")), "chg": _num(d.get("compareToPreviousClosePrice"))})
            except Exception:
                continue
    return out


def bar_chain_check(rows: list[dict]) -> dict[str, dict]:
    """일별 시세(최근부터)에서 '종가 ≠ 다음 날 종가 − 전일 대비'가 BAR_BAD_PCT보다 큰 날 → 고칠 값."""
    bad = {}
    rows = [r for r in rows if r.get("close") and r.get("date")]
    for nxt, cur in zip(rows, rows[1:]):          # nxt = 다음 거래일, cur = 그 전날
        if nxt.get("chg") is None:
            continue
        implied = nxt["close"] - nxt["chg"]
        if implied > 0 and abs(cur["close"] / implied - 1) * 100 > BAR_BAD_PCT:
            lo = min(x for x in (cur.get("low"), implied, cur.get("open")) if x)
            hi = max(x for x in (cur.get("open"), implied) if x)
            bad[cur["date"]] = {"close": implied, "high": hi, "low": lo, "was_high": cur.get("high"),
                                "was_close": cur["close"]}
    return bad


def check_bars(code: str, dates, ttl: int = 43200) -> dict[str, dict]:
    """dates(YYYY-MM-DD) 중 깨진 봉을 찾아 BAR_FIX에 적고 돌려줘요. 종목별 12시간 기억."""
    if MOCK or not is_kr(code):
        return {}
    dates = sorted({str(x)[:10] for x in dates if x is not None})
    if not dates:
        return {}
    now = _time.time()
    oldest = min(dates)
    hit = _bar_chk_cache.get(code)
    if hit and now - hit[0] < ttl and hit[1] <= oldest:
        return {d: v for d, v in hit[2].items() if d in dates}
    days_back = (now_kst().date() - date.fromisoformat(oldest)).days
    pages = min(5, max(1, int(days_back * 0.7 / 60) + 1))       # 60거래일씩, 최대 300거래일
    rows = daily_prices(code, pages=pages)
    bad = bar_chain_check(rows)
    covered = rows[-1]["date"] if rows else "9999-12-31"
    _bar_chk_cache[code] = (now, covered, bad)
    return {d: v for d, v in bad.items() if d in dates}


def confirm_bar_fix(code: str, hist: pd.DataFrame | None, fixes: dict[str, dict]) -> dict[str, dict]:
    """check_bars 후보 중 '앱 일봉의 그날 종가도 다음 날 기준(진짜 종가)과 2% 넘게 다른' 것만 깨진 봉으로 적어요.
    (권리락·분할처럼 기준가가 바뀐 날은 수정주가 일봉이 이미 맞춰져 있어 여기서 걸러져요.)"""
    if not fixes or hist is None or hist.empty:
        return {}
    ds = pd.to_datetime(hist["date"]).dt.strftime("%Y-%m-%d").to_numpy()
    cl = pd.to_numeric(hist["close"], errors="coerce").to_numpy(dtype=float)
    hi = pd.to_numeric(hist["high"], errors="coerce").to_numpy(dtype=float)
    ok = {}
    for d, f in fixes.items():
        idx = np.flatnonzero(ds == d)
        if not len(idx):
            continue
        c, h = cl[idx[-1]], hi[idx[-1]]
        if c > 0 and abs(c / f["close"] - 1) * 100 > 2.0 and h > f["high"] * 1.005:
            ok[d] = {**f, "was_high": float(h), "was_close": float(c)}
    if ok:
        BAR_FIX.setdefault(code, {}).update(ok)
    return ok


def apply_bar_fix(code: str, df: pd.DataFrame | None) -> pd.DataFrame | None:
    """BAR_FIX에 적힌 깨진 봉을 고친 새 표(없으면 그대로)."""
    fx = BAR_FIX.get(code)
    if not fx or df is None or df.empty:
        return df
    ds = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    hit = ds.isin(list(fx))
    if not hit.any():
        return df
    df = df.copy()
    for i in df.index[hit]:
        f = fx[ds[i]]
        for col in ("close", "high", "low"):
            if col in df and f.get(col):
                df.loc[i, col] = f[col]
        if "open" in df and f.get("high"):
            df.loc[i, "open"] = min(float(df.loc[i, "open"]), f["high"])
    return df


# ─────────────────────────── 🆕 신규상장(최근 1년) ───────────────────────────
IPO_BASE_MIN_DAYS = 15     # 상장 후 이만큼(약 3주) 지나야 '상장 후 고점 돌파'를 베이스 돌파로 봐요(오닐 IPO 베이스)
IPO_NEAR_PCT = 15          # 상장 후 고점에서 이 % 안이면 '고점 근처'


def ipo_row(info: dict, hist: pd.DataFrame | None, quote: dict | None, today: date | None = None) -> dict:
    """신규상장 종목 하나의 사실 지표. 일봉은 상장일부터라 '상장 후 최고가' = 일봉 전체 최고가예요.

    공모가·시초가(상장일 시가)는 한국거래소 KIND 값, 현재가·고가는 네이버 실시간(오늘 봉에 반영)."""
    today = today or now_kst().date()
    o = info.get("offer")
    out = {"code": info.get("code"), "name": info.get("name"), "market": info.get("market"),
           "list_date": info.get("list_date"), "offer": o, "open1": info.get("open1"),
           "industry": info.get("industry"), "product": info.get("product"), "broker": info.get("broker"),
           "days": None, "price": None, "change": None, "vs_offer": None, "open1_vs_offer": None,
           "ipo_high": None, "ipo_high_date": None, "from_high": None, "ipo_low": None, "from_low": None,
           "prior_high": None, "tv20": None, "vol_x20": None, "state": "일봉 없음", "state_key": "none"}
    if o and info.get("open1"):
        out["open1_vs_offer"] = (info["open1"] / o - 1) * 100
    if hist is None or hist.empty:
        q = quote or {}
        if q.get("price"):
            out.update(price=float(q["price"]), vs_offer=(q["price"] / o - 1) * 100 if o else None)
        return out
    try:
        ld = np.datetime64(info.get("list_date"), "D")
        hist = hist[hist["date"].values.astype("datetime64[D]") >= ld]       # 상장 전(재상장 등) 봉은 빼요
    except (TypeError, ValueError):
        pass
    if hist.empty:
        return out
    d = hist["date"].values.astype("datetime64[D]")
    arr = [hist[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close", "volume")]
    d, op, hi, lo, cl, vo = _session_arrays(d, *arr, quote, today)
    n = len(cl)
    price = float(cl[-1])
    q = quote or {}
    prev = q.get("prev") or (float(cl[-2]) if n >= 2 else (o or None))
    i_hi = int(np.nanargmax(hi))
    ipo_high = float(hi[i_hi])
    prior = hi[:-1]
    prior_high = float(np.nanmax(prior)) if len(prior) else None
    tv = (cl * vo)[:-1][-20:]
    tv = tv[np.isfinite(tv)]
    v20 = vo[:-1][-20:]
    v20 = v20[np.isfinite(v20) & (v20 > 0)]
    out.update(
        days=n, price=price, change=(price / prev - 1) * 100 if prev else None,
        vs_offer=(price / o - 1) * 100 if o else None,
        ipo_high=ipo_high, ipo_high_date=d[i_hi].astype(object), from_high=(price / ipo_high - 1) * 100,
        ipo_low=float(np.nanmin(lo)), prior_high=prior_high,
        tv20=float(tv.mean()) if len(tv) else None,
        vol_x20=float(vo[-1] / v20.mean()) if len(v20) and vo[-1] == vo[-1] else None,
    )
    out["from_low"] = (price / out["ipo_low"] - 1) * 100 if out["ipo_low"] else None
    # 상태(사실 조건만): 상장 초기 → 상장 후 고점 돌파 → 고점 근처(베이스) → 조정 중 / 공모가 아래
    if n < IPO_BASE_MIN_DAYS:
        st_, key = f"상장 초기({n}일째) — 베이스 전", "early"
    elif prior_high and price > prior_high:
        st_, key = "상장 후 고점 돌파(종가 기준 확인 필요)", "brk"
    elif out["from_high"] >= -IPO_NEAR_PCT:
        st_, key = f"상장 후 고점 {IPO_NEAR_PCT}% 안 — 베이스 관찰", "near"
    elif o and price < o:
        st_, key = "공모가 아래", "below"
    else:
        st_, key = "고점 대비 조정 중", "pull"
    out.update(state=st_, state_key=key)
    return out


def ipo_scan(items: list[dict], histories: dict, quotes: dict, today: date | None = None) -> pd.DataFrame:
    """ipo_list.json 항목 → 신규상장 표(상장일 최신순)."""
    rows = [ipo_row(x, (histories.get(x["code"]) or (None, None, None))[1], quotes.get(x["code"]), today)
            for x in items or [] if x.get("code")]
    out = pd.DataFrame(rows, columns=list(ipo_row({}, None, None).keys()))
    return out.sort_values("list_date", ascending=False).reset_index(drop=True) if len(out) else out
