"""밸류체인 신고가 보드.

실행: streamlit run app.py   (윈도우는 run.bat 더블클릭)
"""
from __future__ import annotations

import gc
import hashlib
import json
import warnings

# (11/02) Streamlit 서버가 Python 3.14 · pandas 3.1로 올라가면서 yfinance 안쪽 코드가
# 'inplace 곧 없어져요(Pandas4Warning)' 경고를 종목마다 수백 줄씩 로그에 찍어요 — 앱 동작과는 상관없는
# 경고라 끄고, 로그에서 진짜 에러·[MEM] 줄이 묻히지 않게 해요.
warnings.filterwarnings("ignore", message=r".*inplace keyword.*deprecated.*")
warnings.filterwarnings("ignore", category=FutureWarning, module=r"yfinance(\..*)?")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"yfinance(\..*)?")
import html
from urllib.parse import quote_plus
import re
import logging
import os
import sys

import altair as alt
import numpy as np
import pandas as pd
import streamlit as st

import importlib
import threading
import time
import uuid
from datetime import date, time as dtime, timedelta

# (메모리) 리눅스 메모리 할당기 설정 — 무거운 import 전에.
# 여러 스레드가 동시에 시세·일봉을 받으면 스레드마다 따로 메모리 칸(arena)을 만들어 쓰고 난 뒤에도 쥐고 있어요.
# 칸을 2개로 묶고(MALLOC_ARENA_MAX=2와 같음), 다 쓴 메모리는 malloc_trim으로 운영체제에 돌려줘요.
try:
    import ctypes as _ctypes
    _LIBC = _ctypes.CDLL("libc.so.6")
    _LIBC.mallopt(-8, 2)          # M_ARENA_MAX
except Exception:
    _LIBC = None


def malloc_trim() -> None:
    if _LIBC is not None:
        try:
            _LIBC.malloc_trim(0)
        except Exception:
            pass


_TRIM_T = [0.0]       # (주의) app.py는 새로고침마다 다시 실행돼요 → 아래 import data 뒤에서 data 모듈 값으로 바꿔 끼워요


def malloc_info() -> dict:
    """할당기 상태(MB): used = 실제로 쓰는 중, free_held = 비었지만 운영체제에 안 돌려주고 쥐고 있는 양."""
    if _LIBC is None:
        return {}
    try:
        class _MI2(_ctypes.Structure):
            _fields_ = [(n, _ctypes.c_size_t) for n in ("arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks",
                                                        "fsmblks", "uordblks", "fordblks", "keepcost")]
        _LIBC.mallinfo2.restype = _MI2
        m = _LIBC.mallinfo2()
        return {"heap": (m.arena + m.hblkhd) / 1e6, "used": (m.uordblks + m.hblkhd) / 1e6, "free_held": m.fordblks / 1e6}
    except Exception:
        return {}


def proc_mem() -> dict:
    """/proc/self/status: 지금(VmRSS)·최고점(VmHWM) MB."""
    out = {}
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith(("VmRSS", "VmHWM")):
                    out[line.split(":")[0]] = int(line.split()[1]) / 1e3
    except OSError:
        pass
    return out


def _prune_frame(o) -> int:
    """pandas 3는 표에서 열을 꺼낼 때마다 '복사 없이 같이 쓰기' 기록(약한 참조)을 표 안에 쌓아요.
    오래 들고 있는 표(일봉·월봉·수급·실적)를 1분마다 읽으면 이 기록이 끝없이 늘어서 메모리가 불어났어요.
    has_reference()를 부르면 pandas가 이미 사라진 기록을 지워요(살아 있는 건 그대로라 결과는 같아요)."""
    n = 0
    refs = []
    try:
        if hasattr(o, "_mgr"):                       # 표·열(DataFrame·Series): 값 칸들 + 행 이름표 + 열 이름표
            refs += [getattr(b, "refs", None) for b in o._mgr.blocks]
            for ix in (getattr(o, "index", None), getattr(o, "columns", None)):
                refs.append(getattr(ix, "_references", None))
        else:                                        # 행 이름표(Index) 자체
            refs.append(getattr(o, "_references", None))
    except Exception:
        return 0
    for r in refs:
        try:
            if r is not None and len(r.referenced_blocks) > 1:
                k = len(r.referenced_blocks)
                r.has_reference()
                n += k - len(r.referenced_blocks)
        except Exception:
            pass
    return n


def prune_pandas_refs(root, depth: int = 0, seen: set | None = None) -> int:
    """root(사전·목록·튜플) 안의 표를 찾아 쌓인 기록을 지워요. 지운 개수를 돌려줘요."""
    import pandas as _pd
    seen = set() if seen is None else seen
    if depth > 5 or id(root) in seen:
        return 0
    seen.add(id(root))
    if isinstance(root, (_pd.DataFrame, _pd.Series, _pd.Index)):
        return _prune_frame(root)
    n = 0
    if isinstance(root, dict):
        for v in list(root.values()):
            n += prune_pandas_refs(v, depth + 1, seen)
    elif isinstance(root, (list, tuple)):
        for v in list(root):
            n += prune_pandas_refs(v, depth + 1, seen)
    return n


_STORE_ROOTS: list = []     # 오래 들고 있는 창고들(아래에서 채워요)


def trim_maybe(every: float = 60.0) -> None:
    """(메모리) 쓰고 난 메모리를 운영체제에 돌려줘요. 서버 전체에서 every초에 한 번만(몇 ms 걸려요).
    1분마다 창고 속 표의 pandas 기록을 정리하고, 3분마다는 서버에 살아 있는 표 전부를 한 번 훑어요."""
    import gc as _gc
    import time as _t
    now = _t.time()
    every = float(os.environ.get("TRIM_EVERY") or every)       # (테스트용)
    if now - _TRIM_T[0] < every:
        return
    _TRIM_T[0] = now
    stat = _TRIM_T[1] if len(_TRIM_T) > 1 else None
    pruned = 0
    for get in ([] if os.environ.get("PRUNE_OFF") else list(_STORE_ROOTS)):
        try:
            pruned += prune_pandas_refs(get())
        except Exception:
            pass
    if len(_TRIM_T) > 2 and now - _TRIM_T[2] > float(os.environ.get("SWEEP_EVERY") or 180) and not os.environ.get("PRUNE_OFF"):
        _TRIM_T[2] = now
        import pandas as _pd
        for o in _gc.get_objects():
            if isinstance(o, (_pd.DataFrame, _pd.Series, _pd.Index)):
                pruned += _prune_frame(o)
    try:
        data._mt_prune()                         # 이미 쌓인 끝난 스레드 목록도 비워요
    except Exception:
        pass
    _gc.collect()
    malloc_trim()
    if isinstance(stat, dict):
        stat["pruned"] = stat.get("pruned", 0) + pruned
        stat["runs"] = stat.get("runs", 0) + 1


import data
import holdings
import ports
import security
import friends
import reports
import stocks as stock_list
import theme
import chart_draw
import gauge
import nav
import thememap
import newsfeed
import homeboard
import guard
import recovery
import tracker
import cashflow
import views
import market as msig
import scout
import bigpicture
import quotes as gq
import zongbae
import janfx
import bear_check
import kangto
import ipo as ipo_mod
import warm as warm_mod
import bt

_TRIM_T = data.__dict__.setdefault("_TRIM_T", [0.0, {}, 0.0])   # [마지막 정리 시각, 정리 통계, 마지막 전체 훑기 시각]
while len(_TRIM_T) < 3:                                            # 예전 코드가 만든 [시각]만 있는 경우
    _TRIM_T.append({} if len(_TRIM_T) == 1 else 0.0)

try:     # (원인 찾기) 서버가 켜지고 라이브러리만 올린 직후 메모리 — data 모듈에 한 번만 적어 둬요(새로고침마다 다시 안 재요)
    with open("/proc/self/statm") as _f:
        data.__dict__.setdefault("_BOOT_RSS", int(_f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6)
except (OSError, ValueError):
    pass

try:        # (보안) 오류가 나도 코드 내용·파일 위치를 접속자 화면에 보이지 않게
    st.set_option("client.showErrorDetails", "none")
except Exception:  # noqa: BLE001
    pass
st.set_page_config(page_title="밸류체인 신고가 보드", page_icon="📈", layout="wide", initial_sidebar_state="collapsed")

# 크롬 자동 번역이 화면 글자를 바꿔 끼우면 'removeChild' 오류로 앱이 멈춰요. 한국어 페이지로 알리고 번역을 막아요.
_NO_TRANSLATE_JS = """<script>
try { const d = (window.parent && window.parent.document) || document;
  d.documentElement.setAttribute('lang', 'ko'); d.documentElement.setAttribute('translate', 'no');
  d.documentElement.classList.add('notranslate'); d.body.classList.add('notranslate');
  if (!d.querySelector('meta[name=google][content=notranslate]')) {
    const m = d.createElement('meta'); m.name = 'google'; m.content = 'notranslate'; d.head.appendChild(m); }
} catch (e) {}
</script>"""
try:        # 새 Streamlit: st.html로 바로 실행(components.html은 곧 없어져요)
    with st.container(key="no_translate", height=1, border=False):
        st.html(_NO_TRANSLATE_JS, unsafe_allow_javascript=True)
except TypeError:
    import streamlit.components.v1 as _components
    _components.html(_NO_TRANSLATE_JS, height=0)

# 카드·표의 종목 링크(?chart=코드)로 들어오면 그 종목 차트를 바로 보여줘요
_qp_chart = st.query_params.get("chart")
if _qp_chart:
    st.session_state["chart_code"] = _qp_chart
    st.session_state["detail_code"] = _qp_chart
    st.session_state["main_tab_sel"] = "🕯️ 차트"       # 카드·신고가 후보에서 누르면 차트 탭으로 바로
    del st.query_params["chart"]

REQUIRED = ("is_kr", "fetch_etf_list", "fetch_etf_names", "etf_frame", "classify_etf", "rs_leader_scan", "kt_rs", "ipo_scan", "market_of", "quote_url", "INDEXES", "fetch_index_histories", "index_summary",
            "fetch_kr_shares", "fetch_fx", "format_krw", "fetch_investor_flows", "fetch_market_overview",
            "market_mood", "fetch_stock_trends", "trend_summary", "resolve_codes", "INST_DETAIL",
            "breakout_hold", "add_rs_ranks", "atr_pct", "BO_MODES",
            "fetch_financials", "fetch_financials_many", "earnings_trend",
            "fetch_monthlies", "newhigh_flags", "ma_signal", "index_rs",
            "buy_screen", "buy_checks", "position_plan", "BUY_RULES", "BUY_DEFAULTS", "EXTRA_KEYS",
            "add_leader_ranks", "sector_leaders", "momentum_engine", "next_leader_sectors", "NEXT_DEFAULTS",
            "nh_candidates", "nh_prefilter", "fetch_nxt_quotes", "fetch_official_52w", "NHC_DEFAULTS", "NHC_STATES", "volume_surges", "VS_DEFAULTS",
            "SCENARIO_PRESETS", "SCN_WINDOWS", "op_growth", "rotation_confirm", "sector_money_radar", "money_stats", "SCN_INFO", "basket_stats", "classify_scenario", "scenario_paths",
            "live_volume", "sector_money", "session_frac", "fetch_chart", "chart_with_live", "CHART_TF",
            "market_turnover", "fetch_market_turnover_hist", "fetch_krx_universe", "classify_industry", "fetch_theme_map", "fix_bars", "fetch_industry_map", "is_halted",
            "pullback_screen", "pullback_setup", "PB_DEFAULTS",
            "scan_frame", "bars_to_arr", "merge_arr", "arr_df", "last_session_day", "SCAN_BARS",
            "ia_buy_signals", "market_health", "fetch_deposits", "exposure_for", "IBD_LADDER",
            "vol52_scan", "V52_DEFAULTS", "v52_reasons", "v52_kind", "leading_report", "LEAD_RULES", "fetch_ktb10",
            "_rolling_prior_max", "_rolling_prior_max_cal")
DATA_VERSION = "2026-11-18-rs4"   # data.py의 DATA_VERSION과 같아야 해요


def _data_stale() -> bool:
    return any(not hasattr(data, n) for n in REQUIRED) or getattr(data, "DATA_VERSION", None) != DATA_VERSION


def _src_sig(mod):
    """모듈 파일의 (수정 시각, 크기) — GitHub에서 파일이 바뀌면 달라져요."""
    try:
        s_ = os.stat(mod.__file__)
        return (s_.st_mtime_ns, s_.st_size)
    except Exception:  # noqa: BLE001
        return None


# (안전장치) 이름 목록에 깜빡 안 넣은 새 함수가 있어도, 파일 자체가 바뀌었으면 무조건 새로 읽어요.
# data를 먼저 읽어야 kangto 등 data를 쓰는 모듈이 새 함수를 봐요.
for _alias in ("data", "stock_list", "kangto", "msig", "scout", "bigpicture", "views", "zongbae", "gq",
               "reports", "holdings", "chart_draw", "recovery", "tracker", "cashflow", "bear_check", "ipo_mod", "warm_mod",
               "nav", "gauge", "thememap", "newsfeed", "homeboard", "guard", "theme"):
    _mod = globals().get(_alias)
    if _mod is None:
        continue
    _sig = _src_sig(_mod)
    if _sig is not None and getattr(_mod, "_SRC_SIG", None) != _sig:
        try:
            # 처음 보는 모듈(서명 없음)은 보통 방금 import된 것 → 그대로 두고 서명만 기록(아래 버전 점검이 예전 파일을 잡아요)
            if hasattr(_mod, "_SRC_SIG"):
                _mod = importlib.reload(_mod)
            globals()[_alias] = _mod
            _mod._SRC_SIG = _sig
        except Exception:  # noqa: BLE001
            pass

if _data_stale():
    # GitHub에서 파일을 바꾼 직후, 서버가 예전 data.py를 기억하고 있는 경우가 있어 한 번 새로 읽어 봅니다.
    data = importlib.reload(data)
    stock_list = importlib.reload(stock_list)
_missing = [n for n in REQUIRED if not hasattr(data, n)]
if getattr(data, "DATA_VERSION", None) != DATA_VERSION:
    _missing.append(f"버전 {DATA_VERSION}")
# 새로 생긴 모듈도 서버가 예전 내용을 기억하면 새로 읽어요(GitHub에 올린 직후 '... has no attribute' 방지)
MARKET_VERSION = "2026-11-02-ftdbreak"
_MOD_REQ = {"msig": ("MARKET_VERSION", "analyze", "action_text"),
            "scout": ("index_phase", "combine", "resilient", "candidates", "pick", "early_buys", "volume_profile", "PLAYBOOK"),
            "bigpicture": ("summary", "bucket_summary", "tag", "BIG"),
            "views": ("NJ_VIEWS", "KQ_VIEWS", "KF_VIEWS", "ZB_VIEWS", "RS_VIEWS", "BF_VIEWS", "BO_VIEWS", "BO2_VIEWS", "AI_VIEWS"),
            "kangto": ("KT5_VERSION", "bf_market", "bf_scan", "bf_sim", "env_sim", "bo_quality", "bo_scan", "bo_reason", "weekly_trend"),
            "zongbae": ("ZB_VERSION", "VIEWS", "checks", "verdict", "candidates", "market_type", "summary_line"),
            "gq": ("QUOTES_VERSION", "today_quote", "load", "CAT_COLOR"),
            "nav": ("NAV_VERSION", "NAV", "WHERE", "path"), "ports": ("PORTS_VERSION", "Remote", "position", "atr20", "add_trade", "summary", "curve", "findings", "apply_edits"), "bt": ("FORMAT", "load", "situation", "sit_feats"), "gauge": ("GAUGE_VERSION", "fetch", "check", "macro_rows"),
            "newsfeed": ("NEWS_VERSION", "fetch", "html_view"), "homeboard": ("HOMEBOARD_VERSION", "index_pos", "day_posts", "ai_stories"), "guard": ("GUARD_VERSION", "kind", "hit", "JS"), "thememap": ("THEME_VERSION", "build", "map_html"), "theme": ("UI_VERSION", "header", "CSS")}
_MOD_VER = {"kangto": ("KT5_VERSION", "2026-12-09-kt6wk"), "gq": ("QUOTES_VERSION", "2026-11-03-guru"), "msig": ("MARKET_VERSION", MARKET_VERSION), "scout": ("SCOUT_VERSION", "2026-11-02-ftdbreak"),
            "nav": ("NAV_VERSION", "2026-12-31-nav13"), "homeboard": ("HOMEBOARD_VERSION", "2026-12-31-h3"), "ports": ("PORTS_VERSION", "2026-12-31-p9"), "gauge": ("GAUGE_VERSION", "2026-12-23-g1"),
            "newsfeed": ("NEWS_VERSION", "2026-12-23-n3"), "guard": ("GUARD_VERSION", "2026-12-23-g1"), "thememap": ("THEME_VERSION", "2026-12-23-t2"), "theme": ("UI_VERSION", "2026-12-23-ui9p2m")}


def _old_ver(alias, mod) -> bool:
    v = _MOD_VER.get(alias)
    return bool(v) and getattr(mod, v[0], None) != v[1]


for _alias, _attrs in _MOD_REQ.items():
    _mod = globals()[_alias]
    if any(not hasattr(_mod, a_) for a_ in _attrs) or _old_ver(_alias, _mod):
        globals()[_alias] = importlib.reload(_mod)
    _mod = globals()[_alias]
    if any(not hasattr(_mod, a_) for a_ in _attrs) or _old_ver(_alias, _mod):
        _missing.append(f"{_mod.__name__}.py 새 파일")
REPORTS_VERSION = "2026-10-06-autolearn"
if getattr(reports, "REPORTS_VERSION", None) != REPORTS_VERSION:
    reports = importlib.reload(reports)
if getattr(reports, "REPORTS_VERSION", None) != REPORTS_VERSION:
    _missing.append("reports.py 새 파일")
HOLDINGS_VERSION = "2026-10-29-zb"
if getattr(holdings, "HOLDINGS_VERSION", None) != HOLDINGS_VERSION:
    holdings = importlib.reload(holdings)
if getattr(holdings, "HOLDINGS_VERSION", None) != HOLDINGS_VERSION:
    _missing.append("holdings.py 새 파일")
if _missing:
    st.error("GitHub의 data.py가 예전 내용이에요. 저장소에서 data.py를 열어 새 파일 내용으로 바꿔 주세요. "
             "'data (1).py'처럼 이름이 바뀐 파일이 따로 올라가 있지 않은지도 확인해 주세요. "
             f"(없는 기능: {', '.join(_missing)})")
    st.stop()

# 🆕 신규상장 목록(ipo_list.json)은 GitHub Actions가 평일 저녁 새로 커밋해요. 서버가 예전 목록을 기억하면 다시 읽어요.
try:
    if (ipo_mod.load().get("updated") or "") != ((getattr(stock_list, "IPO", None) or {}).get("updated") or ""):
        stock_list = importlib.reload(stock_list)
except Exception:  # noqa: BLE001
    pass
STOCKS = stock_list.STOCKS
GROUP_ORDER = stock_list.GROUP_ORDER
SECTOR_ORDER = stock_list.SECTOR_ORDER
TAGS = getattr(stock_list, "TAGS", {})
for _s in STOCKS:
    _s.setdefault("tags", [])
    _s.setdefault("notes", [])


@st.cache_data(ttl=3600, show_spinner="새로 추가된 종목의 코드를 네이버에서 찾는 중이에요.")
def load_pending_codes(names: tuple[str, ...]):
    return data.resolve_codes(names)


# stocks.py에서 코드를 ""로 둔 종목은 네이버 검색으로 코드를 찾아 붙여요(1시간마다 다시 확인).
PENDING_NAMES = tuple(r[2] for r in getattr(stock_list, "PENDING", []))
PENDING_MISS: dict = {}
@st.cache_resource(show_spinner=False)
def _pending_box() -> dict:
    return {"names": None, "res": ({}, {}), "t": 0.0, "busy": False}


def pending_codes(names: tuple[str, ...]):
    """(속도 2026.11.13) 코드 모르는 종목 검색은 뒤에서 해요 — 예전엔 비밀번호 화면보다 먼저 몇 초씩 막혔어요.
    대부분은 stocks.KNOWN_CODES로 이미 코드가 붙어 있고, 남은 건 주로 비상장이라 검색해도 안 나와요."""
    box = _pending_box()
    if (box["names"] != names or time.time() - box["t"] > 3600) and not box["busy"]:
        box["busy"] = True

        def run():
            try:
                box["res"] = data.resolve_codes(names)
                box["names"] = names
            except Exception:  # noqa: BLE001
                pass
            finally:
                box["t"] = time.time()
                box["busy"] = False
        threading.Thread(target=run, daemon=True).start()
    return box["res"]


if PENDING_NAMES and hasattr(stock_list, "attach"):
    _resolved, PENDING_MISS = pending_codes(PENDING_NAMES)
    STOCKS = STOCKS + stock_list.attach(_resolved)

# 앱에서 직접 넣은 리포트(user_reports.json)의 종목을 보드에 합쳐요
@st.cache_resource
def _sync_from_github() -> str:
    """(Hugging Face 등 다른 서버용) 앱이 켜질 때 한 번, GitHub에 저장된 보유 종목·비밀번호·리포트를 받아와요.
    Streamlit 서버는 저장소를 그대로 받아 오지만, 다른 서버는 코드만 옮겨 오기 때문이에요."""
    def sec(k, d=""):
        try:
            v = st.secrets.get(k)
        except Exception:
            v = None
        return str(v or os.environ.get(k, d) or "")
    token = sec("GITHUB_TOKEN")
    if not token:
        return "GitHub 토큰 없음(이 서버의 파일만 사용)"
    repo, branch = sec("GITHUB_REPO", "kimgun124-boop/very"), sec("GITHUB_BRANCH") or None
    got = []
    base = os.path.dirname(os.path.abspath(__file__))
    for name in ("user_holdings.json", "user_settings.json", "user_reports.json", "user_tracker.json"):
        d = reports.fetch_github_json(name, token, repo, branch)
        if d is not None:
            try:
                with open(os.path.join(base, name), "w", encoding="utf-8") as f:
                    import json as _json
                    _json.dump(d, f, ensure_ascii=False, indent=1)
                got.append(name)
            except OSError:
                pass
    return "GitHub에서 받음: " + (", ".join(got) or "없음")


SYNC_STATUS = _sync_from_github()
USER_STORE = reports.load_local()
STOCKS, TAGS = reports.merge(STOCKS, TAGS, USER_STORE)
for _s in STOCKS:
    _s.setdefault("tags", [])
    _s.setdefault("notes", [])
if any(s["sector"] not in SECTOR_ORDER for s in STOCKS):
    SECTOR_ORDER = SECTOR_ORDER + sorted({s["sector"] for s in STOCKS} - set(SECTOR_ORDER))
if any(s["group"] not in GROUP_ORDER for s in STOCKS):
    GROUP_ORDER = GROUP_ORDER + sorted({s["group"] for s in STOCKS} - set(GROUP_ORDER))


def _secret(key: str, default: str = "") -> str:
    try:
        v = st.secrets.get(key)
    except Exception:
        v = None
    return str(v or os.environ.get(key, default) or "")


# ─────────────────────────── 🛡️ 보안: 차단 · 앱 전체 잠금 · 접속 기록 ───────────────────────────
SEC_MAX_FAIL = 5            # 한 IP가 연속 5번 틀리면
SEC_WAIT_SEC = 3600         # 1시간 못 들어와요
SEC_AUTOBAN = 15            # 하루에 15번 넘게 틀리면 영구 차단 목록에 올려요


@st.cache_resource
def _sec_store() -> dict:
    """모든 접속이 같이 쓰는 보안 기록(서버 메모리). 앱을 다시 켜면 비워져요(차단 목록은 파일에 저장)."""
    return {"fails": {}, "log": [], "lock": threading.Lock()}


def _client_ip() -> str:
    """(보안 2026.11.29) 위조할 수 없는 쪽 IP만 써요 — 자세한 규칙은 security.py."""
    try:
        fb = st.context.ip_address
    except Exception:
        fb = None
    try:
        return security.client_ip(st.context.headers, fb)
    except Exception:
        return fb if isinstance(fb, str) and fb else "알 수 없음"


def _alert_hook() -> str:
    return _secret("SECURITY_WEBHOOK_URL") or _secret("DISCORD_WEBHOOK_URL")


APP_UNLOCK_HOURS = 12      # 앱 전체 잠금을 연 뒤 이만큼(시간) 지나면 다시 비밀번호를 물어요


def _rehash_if_old(cfg: dict, pw: str) -> None:
    """예전 방식(반복 20만 번)으로 저장된 비밀번호를 맞게 넣었으면, 더 단단한 방식(60만 번)으로 다시 저장해요."""
    if not holdings.needs_rehash(cfg):
        return
    try:
        holdings.rehash_password(cfg, pw)
        holdings.save_settings_local(cfg)
        if _secret("GITHUB_TOKEN"):
            reports.save_github(cfg, _secret("GITHUB_TOKEN"), _secret("GITHUB_REPO", "kimgun124-boop/very"),
                                _secret("GITHUB_BRANCH") or None, path="user_settings.json")
    except Exception:
        pass


def _client_ua() -> str:
    try:
        ua = st.context.headers.get("User-Agent")
        return ua[:160] if isinstance(ua, str) else ""
    except Exception:
        return ""


def _phone() -> bool:
    """휴대폰으로 연 화면인지(차트 높이·칸 순서를 휴대폰에 맞추려고). 태블릿·PC는 False."""
    return bool(re.search(r"iPhone|iPod|Android.+Mobile|Mobile.+Android|Windows Phone", _client_ua()))


def _facts(cells: list[tuple[str, str, float | None]]) -> str:
    """(이름, 값, 색 기준) → 줄이 딱 맞는 숫자 칸. 색 기준이 숫자면 +는 빨강, -는 파랑."""
    return '<div class="fgx">' + "".join(
        f'<div><span>{k}</span><b{"" if not s or pd.isna(s) else f" style=color:{UP if s > 0 else DOWN}"}>{v}</b></div>' for k, v, s in cells) + "</div>"


def _pctf(v, d: int = 1) -> str:
    return "-" if v is None or pd.isna(v) else f"{v:+.{d}f}%"


def _sec_log(event: str, ip: str, ok: bool | None = None):
    store = _sec_store()
    with store["lock"]:
        store["log"].append({"시각": data.now_kst().strftime("%m/%d %H:%M:%S"), "IP": ip, "일": event,
                             "결과": "" if ok is None else ("성공" if ok else "실패"), "브라우저": _client_ua()})
        del store["log"][:-400]


def _blocked_ips(cfg: dict) -> set:
    sec = {x.strip() for x in _secret("BLOCKED_IPS").split(",") if x.strip()}
    return sec | {b.get("ip") for b in cfg.get("blocked_ips", []) if b.get("ip")}


GUEST_PW_MIN = 10          # 손님 비밀번호(GUEST_PASSWORD)는 이만큼 이상일 때만 받아요(짧으면 무시)


def _guest_ok(pw: str) -> bool:
    """손님 한 명용 비밀번호(Streamlit Secrets의 GUEST_PASSWORD). 저장소에는 절대 안 올라가요."""
    g = _secret("GUEST_PASSWORD")
    return len(g) >= GUEST_PW_MIN and security.same_secret(pw, g)


def _from_outside() -> bool:
    """인터넷에서 들어온 접속인지(프록시를 거치면 X-Forwarded-For가 붙어요). GitHub 캡처처럼 같은 컴퓨터 안이면 False."""
    try:
        return bool(st.context.headers.get("X-Forwarded-For"))
    except Exception:  # noqa: BLE001
        return False


def _guard_ip() -> str:
    try:
        return guard.key(_client_ip(), security.claimed_ip(st.context.headers))
    except Exception:  # noqa: BLE001
        return _client_ip()


PORT_IDLE_H = 12          # 간편 비밀번호로 한 번 열면 이 시간 동안 다시 묻지 않아요(새로 접속하면 다시 물어요)


def _pin_open() -> bool:
    """간편 비밀번호로 연 화면인지. 포트폴리오·내 보유는 보이지만, 비밀번호 바꾸기·보안·친구 관리는 주인 비밀번호가 따로 있어야 해요."""
    return time.time() - st.session_state.get("port_open", 0) < PORT_IDLE_H * 3600


def _is_owner() -> bool:
    """이 화면에서 앱 주인 비밀번호(내 보유·비상 열쇠)를 넣었는지."""
    return bool(st.session_state.get("hold_unlocked"))


def _guard_alert(ip: str, why: str) -> None:
    _sec_log("긁어가기 의심 차단", ip, False)
    threading.Thread(target=security.send_alert, args=(f"🧱 [신고가 보드] {ip} 잠시 막음 — {why}", _alert_hook()), daemon=True).start()


def _guard_stop(ip: str) -> None:
    w = guard.left(ip)
    if w and not _is_owner():
        st.error(f"너무 빠르게 많은 화면을 열어서 잠시 막혔어요. {w // 60 + 1}분 뒤에 다시 들어와 주세요.")
        st.stop()


def _app_gate():
    """(2026.12.06 완전 비공개) 모든 화면보다 먼저: 비밀번호 없이는 아무것도 안 보여요.
    - 잠금은 항상 켜져 있어요(설정·Secrets로 끌 수 없음). 비밀번호가 하나도 없으면 아무도 못 들어와요(안전한 쪽으로 닫힘).
    - 들어올 수 있는 사람: 앱 주인(내 보유 비밀번호 · 비상 열쇠 OWNER_KEY), 손님 한 명(GUEST_PASSWORD).
    - 손님은 보드만 보고, 💼 내 보유·보안 설정은 따로 주인 비밀번호가 있어야 열려요.
    - 친구 계정으로 첫 화면을 건너뛰는 길은 막았어요."""
    ip = _client_ip()
    cfg = holdings.load_settings()
    first = not st.session_state.get("_visit_logged")
    if first:
        st.session_state["_visit_logged"] = True
        _sec_log("접속", ip)
    if _from_outside():
        k = guard.kind(_client_ua())
        if k == "keep":
            st.session_state["_keep_only"] = True         # 앱 깨워 두기: 자료만 데우고 화면은 안 보여줘요
        elif k == "bot":
            if first:
                _sec_log("자동 수집 도구 차단", ip, False)
            st.error("자동 수집 도구는 볼 수 없어요. 이 앱의 내용은 수집·학습·재배포할 수 없어요.")
            st.stop()
        if not _is_owner():
            gip = _guard_ip()
            if first and guard.hit("open", gip):
                _guard_alert(gip, "새 화면을 너무 많이 엶")
            _guard_stop(gip)
    if ip in _blocked_ips(cfg):
        st.error("접근이 차단된 주소예요.")
        st.stop()
    now = time.time()
    if st.session_state.get("app_unlocked") and now - st.session_state.get("app_seen", now) > APP_UNLOCK_HOURS * 3600:
        st.session_state.update(app_unlocked=False, hold_unlocked=False, app_role="")   # 오래 열어 둔 화면은 다시 잠가요
    if st.session_state.get("app_unlocked"):
        return
    if _secret("APP_LOCK").lower() not in ("on", "true", "1", "yes"):     # (12/06) 기본은 누구나 보기 — Secrets에 APP_LOCK = "on"이면 다시 잠가요
        return
    st.markdown('<div class="gate-wrap"><div class="gate-card"><div class="gate-logo">🔒</div>'
                '<div class="gate-title">비공개</div>'
                '<div class="gate-sub">비밀번호가 있어야 볼 수 있어요.</div></div></div>',
                unsafe_allow_html=True)
    c = st.columns([1, 1.2, 1])[1]
    with c:
        ok_try, wait, why = security.status("gate", ip)
        if not ok_try:
            if why == "defense":
                st.warning("보안 점검 중이라 잠시 비밀번호를 받지 않아요. 잠시 뒤에 다시 시도해 주세요.")
            else:
                st.error(f"너무 많이 틀려서 잠시 막혔어요. {wait // 60 + 1}분 뒤에 다시 시도하세요.")
        with st.form("gate_form", clear_on_submit=True, border=False):
            pw = st.text_input("비밀번호", type="password", key="gate_pw", label_visibility="collapsed", placeholder="비밀번호")
            go = st.form_submit_button("들어가기", type="primary", width="stretch")
        if go and pw:
            if security.owner_key_ok(pw, _secret("OWNER_KEY")):        # 앱 주인 비상 열쇠: 방어 모드·차단과 상관없이
                security.success("gate", ip)
                _sec_log("비상 열쇠로 잠금 해제", ip, True)
                st.session_state.update(app_unlocked=True, hold_unlocked=True, hold_seen=now, app_seen=now, app_role="owner")
                st.rerun()
            if not ok_try:
                st.stop()
            if holdings.has_password(cfg) and holdings.check_password(cfg, pw):
                security.success("gate", ip)
                _sec_log("앱 잠금 해제(주인)", ip, True)
                _rehash_if_old(cfg, pw)
                st.session_state.update(app_unlocked=True, hold_unlocked=True, hold_seen=now, app_seen=now, app_role="owner")
                st.rerun()
            if _guest_ok(pw):
                security.success("gate", ip)
                _sec_log("앱 잠금 해제(손님)", ip, True)
                st.session_state.update(app_unlocked=True, hold_unlocked=False, app_seen=now, app_role="guest")
                st.rerun()
            _sec_log("앱 비밀번호", ip, False)
            msg = security.fail("gate", ip, _alert_hook(), "앱 비밀번호")
            if msg:
                st.error(msg)
                st.stop()
            st.error("비밀번호가 달라요.")
    st.stop()


# ─────────────────────────── 👥 친구 계정(로그인·저장) ───────────────────────────
@st.cache_resource(show_spinner=False)
def _local_key() -> str:
    """Secrets에 아무것도 없을 때 쓰는 이 서버만의 열쇠. 저장소에는 안 올라가요(서버 안 파일)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".friends_local_key")
    try:
        with open(path, encoding="utf-8") as f:
            k = f.read().strip()
            if k:
                return k
    except OSError:
        pass
    import secrets as _sc
    k = "local:" + _sc.token_urlsafe(24)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(k)
    except OSError:
        pass
    return k


def _friends_keys() -> list[str]:
    """계정 파일 암호화 열쇠 후보. 맨 앞이 지금 쓰는 열쇠예요.
    USERS_KEY가 있으면 그걸, 없으면 이미 Secrets에 있는 GITHUB_TOKEN으로 열쇠를 만들어요(따로 넣을 것 없음).
    나중에 USERS_KEY를 넣거나 토큰을 바꿔도, 예전 열쇠(USERS_KEY_OLD)로 한 번 열어서 새 열쇠로 다시 잠가요."""
    keys = []
    for k in (_secret("USERS_KEY"), ("gh:" + _secret("GITHUB_TOKEN")) if _secret("GITHUB_TOKEN") else "",
              _secret("USERS_KEY_OLD"), _local_key()):
        if k and k not in keys:
            keys.append(k)
    return keys


def _friends_key() -> str:
    ks = _friends_keys()
    return ks[0] if ks else ""


def _open_blob(blob, keys):
    for k in keys:
        d = friends.decrypt(blob, k)
        if d is not None:
            return d
    return None


def _friends_db() -> dict:
    """열쇠가 바뀌면(토큰을 넣거나 바꾸면) 기억해 둔 것을 버리고 다시 읽어요."""
    sig = hashlib.sha256("|".join(_friends_keys()).encode("utf-8")).hexdigest()[:16]
    return _friends_db_load(sig)


@st.cache_resource(show_spinner=False)
def _friends_db_load(sig: str) -> dict:
    """모든 접속이 같이 쓰는 친구 계정·관심종목(서버 메모리 한 벌). 켜질 때 GitHub에서 한 번 받아요.
    열쇠가 맞지 않으면 data=None으로 두고, 저장도 막아서 남의 자료를 덮어쓰지 않아요."""
    keys = _friends_keys()
    if not keys:
        return {"data": None, "err": "nokey"}
    token = _secret("GITHUB_TOKEN")
    if token:
        blob = reports.fetch_github_json(friends.GH_PATH, token, _secret("GITHUB_REPO", "kimgun124-boop/very"),
                                         _secret("GITHUB_BRANCH") or None)
        if blob is not None:
            d = _open_blob(blob, keys)
            if d is None:
                return {"data": None, "err": "badkey"}
            friends.save_local(d, keys[0])
            return {"data": d, "err": ""}
    try:
        with open(friends.FRIENDS_FILE, encoding="utf-8") as f:
            import json as _json
            d = _open_blob(_json.load(f), keys)
    except OSError:
        d = friends.empty()
    except ValueError:
        d = None
    return {"data": d, "err": "" if d is not None else "badkey"}


def _friends_save() -> tuple[bool, str]:
    db = _friends_db()
    if db["data"] is None:
        return False, "계정 저장소를 열 수 없어서 저장하지 않았어요."
    key = _friends_key()
    with friends._LOCK:
        blob = friends.save_local(db["data"], key)
    token = _secret("GITHUB_TOKEN")
    if not token:
        return True, "이 서버에만 임시로 저장했어요(GITHUB_TOKEN이 없어서 앱을 다시 켜면 사라질 수 있어요)."
    return reports.save_github(blob, token, _secret("GITHUB_REPO", "kimgun124-boop/very"),
                               _secret("GITHUB_BRANCH") or None, path=friends.GH_PATH)


SIGNUP_PER_IP_DAY = 3      # 한 IP에서 하루에 만들 수 있는 계정 수


def _login_limited(ip: str) -> tuple[dict, bool]:
    """로그인 실패 횟수(IP별). 막혔으면 (기록, True)."""
    store = _sec_store()
    now = time.time()
    rec = store["fails"].setdefault("wl:" + ip, {"n": 0, "day": 0, "until": 0.0, "t0": now})
    if now - rec["t0"] > 86400:
        rec.update(day=0, t0=now)
    return rec, rec["until"] > now


def _friend_login_form(prefix: str, after=None) -> None:
    """비밀번호 하나로 들어가기 + 처음이면 비밀번호 만들기. 앱 잠금 화면과 ⭐ 내 종목 탭이 같이 써요."""
    db = _friends_db()
    if db["data"] is None:
        if db["err"] == "nokey":
            st.info("친구 계정 기능을 쓰려면 앱 주인이 Streamlit Secrets에 GITHUB_TOKEN을 넣어야 해요.")
        else:
            st.error("계정 저장소의 열쇠가 맞지 않아요. 앱 주인에게 알려 주세요(GitHub 토큰을 바꿨다면 Secrets에 USERS_KEY_OLD = \"gh:예전토큰\").")
        return
    ip = _client_ip()

    def fail(rec, what: str):
        rec["n"] += 1
        rec["day"] += 1
        _sec_log(what, ip, False)
        msg = security.fail("friend", ip, _alert_hook(), what)      # 서버 공통 규칙(느려짐·방어 모드)
        if msg:
            rec.update(n=0, until=time.time() + SEC_WAIT_SEC)
            return msg
        if rec["n"] >= SEC_MAX_FAIL:
            rec.update(n=0, until=time.time() + SEC_WAIT_SEC)
            return f"{SEC_MAX_FAIL}번 틀려서 {SEC_WAIT_SEC // 60}분 동안 막았어요."
        return None

    def enter(uid: str, what: str):
        _sec_log(what, ip, True)
        st.session_state["friend_id"] = uid
        for k in ("my_sel", "my_view", "my_g"):
            st.session_state.pop(k, None)
        if after:
            after()

    t_in, t_up = st.tabs(["🔑 들어가기", "🆕 처음이면 비밀번호 만들기"])
    with t_in:
        rec, blocked = _login_limited(ip)
        _ok_f, _wait_f, _ = security.status("friend", ip)
        blocked = blocked or not _ok_f
        if blocked:
            _left = max(rec["until"] - time.time(), _wait_f)
            st.error(f"너무 많이 틀려서 잠시 막혔어요. {int(_left // 60) + 1}분 뒤에 다시 시도하세요.")
        else:
            with st.form(f"{prefix}_login", clear_on_submit=True, border=False):
                pw = st.text_input("내 비밀번호", type="password", key=f"{prefix}_pw", placeholder="내 비밀번호")
                go = st.form_submit_button("들어가기", type="primary", width="stretch")
            if go and pw:
                uid = friends.login(db["data"], pw)
                if uid:
                    rec.update(n=0)
                    security.success("friend", ip)
                    enter(uid, "친구 들어가기")
                    st.rerun()
                msg = fail(rec, "친구 비밀번호")
                st.error(msg or f"맞는 비밀번호가 없어요. ({rec['n']}/{SEC_MAX_FAIL})")
            st.caption("비밀번호를 잊었으면 앱 주인에게 임시 비밀번호를 받아서 들어온 뒤 바꾸세요.")
    with t_up:
        with st.form(f"{prefix}_signup", clear_on_submit=False, border=False):
            nick = st.text_input("이름(화면에 보일 이름, 선택)", key=f"{prefix}_nick", max_chars=20)
            npw = st.text_input(f"내 비밀번호({friends.MIN_PW}자 이상)", type="password", key=f"{prefix}_npw")
            npw2 = st.text_input("비밀번호 한 번 더", type="password", key=f"{prefix}_npw2")
            go = st.form_submit_button("만들고 바로 들어가기", type="primary", width="stretch")
        if go:
            rec, blocked = _login_limited(ip)
            store = _sec_store()
            day = data.now_kst().strftime("%Y%m%d")
            made = store.setdefault("signups", {}).get(f"{day}:{ip}", 0)
            if blocked:
                st.error("잠시 막혔어요. 나중에 다시 시도하세요.")
            elif made >= SIGNUP_PER_IP_DAY:          # 같은 곳에서 계정을 마구 만드는 것만 막아요
                st.error("오늘은 이 기기에서 더 만들 수 없어요. 내일 다시 하거나 앱 주인에게 말해 주세요.")
            elif npw != npw2:
                st.error("비밀번호 두 개가 달라요.")
            else:
                uid, err = friends.sign_up(db["data"], npw, nick)
                if err == "taken":       # 남의 비밀번호를 알아내는 데 쓰이지 않게 틀린 로그인처럼 세요
                    msg = fail(rec, "친구 만들기(쓰는 비밀번호)")
                    st.error(msg or "이 비밀번호는 쓸 수 없어요. 다른 비밀번호로 정해 주세요.")
                elif err:
                    st.error(err)
                else:
                    store["signups"][f"{day}:{ip}"] = made + 1
                    ok, msg = _friends_save()
                    enter(uid, "친구 만들기")
                    st.success("만들었어요! 다음부터는 이 비밀번호만 치면 들어와요." + ("" if ok else f" (주의: {msg})"))
                    time.sleep(0.6)
                    st.rerun()
        st.caption("아이디 없이 비밀번호로 내 계정을 찾아요. 그래서 남이 짐작하기 어렵게, 다른 사이트와 다른 비밀번호로 정하세요. "
                   "비밀번호는 암호화(해시)해서 저장돼서 앱 주인도 볼 수 없어요.")


UP, DOWN = "#D6333B", "#1F66C9"        # 한국식: 상승 빨강, 하락 파랑
NEW_HIGH_BG = "#FFF1C9"                # 신고가 행 강조
REFRESH = {"끄기": None, "30초": 30, "1분": 60, "5분": 300}
ALL_CODES = tuple(sorted({s["code"] for s in STOCKS}))
KR_CODES = tuple(c for c in ALL_CODES if data.is_kr(c))
OS_CODES = tuple(c for c in ALL_CODES if not data.is_kr(c))
UNIT = {"KRW": "원", "USD": "달러", "JPY": "엔", "EUR": "유로", "AUD": "호주달러", "HKD": "홍콩달러", "TWD": "대만달러", "GBp": "펜스",
        "CNY": "위안", "CHF": "스위스프랑"}


def fmt_price(value, currency: str) -> str:
    """원화는 정수, 외화는 소수 둘째 자리까지."""
    if value is None or pd.isna(value):
        return "-"
    return f"{value:,.0f}" if currency in ("KRW", "JPY") else f"{value:,.2f}"

st.markdown(
    """
<style>
@import url('https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css');
.stApp, .stApp p, .stApp label, .stApp h1, .stApp h2, .stApp h3, .stMarkdown {
  font-family: 'Pretendard Variable', Pretendard, 'Malgun Gothic', sans-serif;
}
.stApp h1 { font-weight: 800; letter-spacing: -0.025em; }
.status { color: #51616C; font-size: 0.88rem; margin: -0.4rem 0 0.9rem; }
.radar { background: #17232E; border-radius: 14px; padding: 1.1rem 1.25rem 1.2rem; margin: 0 0 1.2rem; }
.radar-title { color: #FFFFFF; font-size: 1.05rem; font-weight: 700; }
.radar-rule { color: #9FB0BA; font-size: 0.84rem; margin: 0.15rem 0 0.85rem; }
.chips { display: flex; flex-wrap: wrap; gap: 0.6rem; }
.chip { background: #213241; border: 1px solid #304657; border-radius: 10px;
        padding: 0.6rem 0.8rem; min-width: 11rem; max-width: 22rem; }
.chip-top { display: flex; justify-content: space-between; align-items: baseline; gap: 0.8rem; }
.chip-group { color: #FFFFFF; font-weight: 700; font-size: 0.95rem; }
.chip-count { white-space: nowrap; flex-shrink: 0; color: #F2B134; font-weight: 800; font-size: 1.35rem; font-variant-numeric: tabular-nums; }
.chip-count small { font-size: 0.72rem; font-weight: 600; margin-left: 0.1rem; }
.chip-names { color: #B9C7CF; font-size: 0.8rem; line-height: 1.45; margin-top: 0.2rem; }
.radar-empty { color: #9FB0BA; font-size: 0.9rem; }
/* ── 사이드바(보기 설정) ── */
[data-testid="stSidebar"] { background: #F6F8F9; border-right: 1px solid #E3E8EB; }
[data-testid="stSidebar"] .block-container, [data-testid="stSidebarUserContent"] { padding-top: 1.2rem; }
.sb-title { font-size: 1.15rem; font-weight: 800; color: #16212B; letter-spacing: -0.02em;
            padding-bottom: 0.55rem; margin-bottom: 0.4rem; border-bottom: 2px solid #16212B; }
[data-testid="stSidebar"] label p { font-size: 0.8rem !important; font-weight: 700 !important; color: #3A4852 !important; }
[data-testid="stSidebar"] [data-testid="stButtonGroup"] button { border-radius: 8px; }
[data-testid="stSidebar"] [role="radiogroup"]:has(> button[data-variant="segmented_control"]) {
  display: flex !important; flex-wrap: nowrap !important; width: 100%; }
[data-testid="stSidebar"] button[data-variant="segmented_control"] {
  flex: 1 1 0 !important; min-width: 0 !important; padding: 0.35rem 0.2rem !important; }
[data-testid="stSidebar"] [data-testid="stButtonGroup"] button[data-selected="true"] {
  background: #16212B !important; border-color: #16212B !important; }
[data-testid="stSidebar"] [data-testid="stButtonGroup"] button[data-selected="true"] p {
  color: #FFFFFF !important; font-weight: 700; }
[data-testid="stSidebar"] [data-testid="stExpander"] details { background: #FFFFFF; }
[data-testid="stSidebar"] [class*="st-key-sb_box_"] { background: #FFFFFF; border-radius: 12px !important;
  border: 1px solid #E3E8EB !important; padding: 0.75rem 0.75rem 0.8rem !important; gap: 0.45rem !important; }
.sb-head { display: flex; justify-content: space-between; align-items: baseline;
  padding-bottom: 0.35rem; border-bottom: 1px solid #EEF1F3; margin-bottom: 0.1rem; }
.sb-head span { font-size: 0.86rem; font-weight: 800; color: #16212B; }
.sb-head em { font-style: normal; font-size: 0.72rem; font-weight: 700; color: #7A8A94; }
.sb-cat { font-size: 0.7rem; font-weight: 800; color: #7A8A94; letter-spacing: 0.02em; margin: 0.45rem 0 0;
  display: flex; align-items: center; gap: 0.4rem; }
.sb-cat::after { content: ""; flex: 1; height: 1px; background: #EEF1F3; }
.sb-cat { line-height: 1.1rem; height: 1.1rem; }
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"]:has(.sb-cat),
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"]:has(.sb-head) { margin-bottom: 0 !important; overflow: visible !important; }
[data-testid="stSidebar"] [data-testid="stElementContainer"]:has(.sb-cat) { height: auto !important; min-height: 1.4rem; overflow: visible !important; }
[data-testid="stSidebarHeader"] { height: 2.2rem !important; min-height: 2.2rem !important; padding-top: 0.4rem !important; }
[data-testid="stSidebar"] .st-key-sb_box_sector [data-testid="stHorizontalBlock"] { gap: 0.35rem !important; }
[data-testid="stSidebar"] .st-key-sb_box_sector [data-testid="stColumn"] { min-width: 0 !important; }
[data-testid="stSidebar"] .st-key-sb_box_sector button {
  min-height: 2.05rem; height: 2.05rem; padding: 0 0.45rem !important; border-radius: 8px;
  justify-content: flex-start; border: 1px solid #DCE3E7; background: #F6F8F9; }
[data-testid="stSidebar"] .st-key-sb_box_sector button p {
  font-size: 0.78rem !important; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
[data-testid="stSidebar"] .st-key-sb_box_sector button[kind="primary"] { background: #16212B; border-color: #16212B; }
[data-testid="stSidebar"] .st-key-sb_box_sector button[kind="primary"] p { color: #FFFFFF !important; }
[data-testid="stSidebar"] .st-key-sb_box_sector button:hover { border-color: #16212B; }
[data-testid="stSidebar"] [data-testid="stExpander"] summary p { font-weight: 700; color: #16212B; }
.ch-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.35rem 0.7rem; margin: 0.3rem 0 0.4rem; }
.ch-head { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; padding: 0.8rem 1rem; margin: 0.6rem 0 0.7rem !important; }
.ch-head b { font-size: 1.7rem; font-weight: 800; color: #16212B; letter-spacing: -0.02em; }
.ch-code { font-size: 0.95rem; color: #7A8A94; }
.ch-px { font-size: 1.6rem; font-weight: 800; font-variant-numeric: tabular-nums; }
.ch-px small { font-size: 1.05rem; font-weight: 700; margin-left: 0.25rem; }
.ch-sub { font-size: 0.95rem; color: #51616C; flex-basis: 100%; }
[class*="st-key-"][class*="chart_bar"], .st-key-chart_search {
  background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; padding: 0.75rem 0.9rem 0.85rem; }
[class*="st-key-"][class*="chart_bar"] label p, .st-key-chart_search label p {
  font-size: 0.9rem !important; font-weight: 800 !important; color: #16212B !important; }
[class*="st-key-"][class*="chart_bar"] button[data-variant="segmented_control"] {
  min-height: 2.5rem; padding: 0.35rem 0.4rem !important; }
[class*="st-key-"][class*="chart_bar"] button p { font-size: 0.98rem !important; font-weight: 700; }
[class*="st-key-"][class*="chart_bar"] button[data-selected="true"] { background: #16212B !important; border-color: #16212B !important; }
[class*="st-key-"][class*="chart_bar"] button[data-selected="true"] p { color: #FFFFFF !important; }
.st-key-chart_search input { font-size: 1rem !important; min-height: 2.6rem; }
.st-key-chart_search [data-baseweb="select"] div { font-size: 1rem; }
.st-key-chart_search [data-testid="stButtonGroup"] button { min-height: 2.2rem; }
.st-key-chart_search [data-testid="stButtonGroup"] button p { font-size: 0.95rem !important; }
.st-key-chart_search [data-testid="stButtonGroup"] button[data-selected="true"] { background: #16212B !important; }
.st-key-chart_search [data-testid="stButtonGroup"] button[data-selected="true"] p { color: #FFFFFF !important; }
/* ── 코스피·코스닥 거래대금 ── */
.tv-box { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 14px; padding: 0.9rem 1rem 0.8rem; margin: 0.2rem 0 1rem; }
.tv-title { display: flex; justify-content: space-between; align-items: baseline; gap: 0.6rem; margin-bottom: 0.7rem; }
.tv-title b { font-size: 1.08rem; font-weight: 800; color: #16212B; }
.tv-title span { font-size: 0.8rem; color: #7A8A94; font-weight: 600; }
.tv-chips { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 0.6rem; margin-bottom: 0.8rem; }
.tv-chip { background: #F6F8F9; border: 1px solid #E3E8EB; border-radius: 12px; padding: 0.65rem 0.85rem; }
.tv-chip.tot { background: #16212B; border-color: #16212B; }
.tv-chip.tot .tv-chip-h, .tv-chip.tot .tv-chip-f { color: #9FB0BA; }
.tv-chip.tot .tv-chip-v, .tv-chip.tot .tv-chip-s { color: #FFFFFF !important; }
.tv-chip-h { font-size: 0.8rem; color: #6B7A84; font-weight: 700; }
.tv-chip-v { font-size: 1.6rem; font-weight: 800; color: #16212B; font-variant-numeric: tabular-nums; line-height: 1.25; }
.tv-chip-v small { font-size: 0.9rem; margin-left: 0.1rem; }
.tv-chip-s { font-size: 0.92rem; font-weight: 800; margin-top: 0.1rem; }
.tv-chip-f { font-size: 0.76rem; color: #7A8A94; margin-top: 0.2rem; }
.tv-wrap { overflow-x: auto; }
.tv-tbl { width: 100%; border-collapse: collapse; font-size: 0.88rem; font-variant-numeric: tabular-nums; white-space: nowrap; }
.tv-tbl th { font-size: 0.76rem; color: #6B7A84; font-weight: 700; text-align: right; padding: 0.45rem 0.55rem;
  border-bottom: 2px solid #E3E8EB; background: #F6F8F9; }
.tv-tbl td { text-align: right; padding: 0.5rem 0.55rem; border-bottom: 1px solid #EEF1F3; color: #16212B; }
.tv-tbl .l { text-align: left; }
.tv-tbl td.now { font-weight: 800; }
.tv-tbl tbody tr:nth-child(2n) td { border-bottom: 2px solid #E3E8EB; }
.tv-x { min-width: 11rem; }
.tv-bar { position: relative; height: 6px; background: #EEF1F3; border-radius: 3px; margin-bottom: 0.2rem; }
.tv-bar i { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 3px; }
.tv-bar b { position: absolute; left: 50%; top: -3px; bottom: -3px; width: 1.5px; background: #16212B; }
.tv-x span { font-size: 0.82rem; font-weight: 700; }
.tv-note { font-size: 0.74rem; color: #7A8A94; margin-top: 0.55rem; line-height: 1.5; }
.st-key-no_translate { display: none !important; }
.rp-badges { display: flex; flex-wrap: wrap; gap: 0.45rem; margin: 0 0 0.7rem; }
.rp-badge { font-size: 0.82rem; border-radius: 999px; padding: 0.3rem 0.75rem; border: 1px solid #E3E8EB; background: #FFFFFF; color: #51616C; }
.rp-badge b { margin-right: 0.25rem; }
.rp-badge.on { border-color: #2E9D5B; color: #1E7A45; background: #EEF8F2; }
.rp-badge.off { border-color: #E3C7A0; color: #9A6417; background: #FDF6EC; }
[class*="st-key-rp_box_"] { background: #FFFFFF; border-radius: 12px !important; }
/* 메인 탭 색칠이 탭 안쪽의 작은 탭(차트·실적·뉴스 등)에는 번지지 않게 */
.st-key-main_body [role="tab"], .st-key-main_body [role="tab"]:nth-child(n) {
  --gc: #16212B; --gt: transparent; background: transparent !important; border: none !important;
  border-bottom: 2px solid transparent !important; border-radius: 0 !important; margin-left: 0 !important;
  padding: 0.4rem 0.8rem !important; }
.st-key-main_body [role="tab"]::before { content: none !important; }
.st-key-main_body [role="tab"][aria-selected="true"] { background: transparent !important;
  border-bottom: 2px solid #16212B !important; }
.st-key-main_body [role="tab"][aria-selected="true"] p { color: #16212B !important; font-weight: 800; }
.st-key-main_body [role="tab"] p { font-size: 0.9rem !important; }
/* 잠금 화면 */
.st-key-lock_box { background: #FFFFFF; border-radius: 14px !important; max-width: 560px; }
.lk-title { font-size: 1.2rem; font-weight: 800; color: #16212B; }
.lk-sub { font-size: 0.88rem; color: #51616C; margin: 0.2rem 0 0.6rem; }
.lk-code { border: 2px dashed #16212B; border-radius: 12px; padding: 0.8rem 1rem; background: #FFFBEA; margin: 0.4rem 0; max-width: 560px; }
.lk-code b { display: block; font-size: 0.9rem; }
.lk-code span { display: block; font-size: 1.6rem; font-weight: 800; letter-spacing: 0.12em; font-family: ui-monospace, Consolas, monospace; margin: 0.2rem 0; }
.lk-code em { font-style: normal; font-size: 0.82rem; color: #7A5A00; }
/* 보유 종목 탭 · 한눈에 표 */
.st-key-hold_tabs [role="tablist"] { flex-wrap: wrap; gap: 0.35rem !important; border-bottom: none !important; }
.st-key-main_body .st-key-hold_tabs [role="tab"],
.st-key-main_body .st-key-hold_tabs [role="tab"]:nth-child(n) {
  border: 1px solid #DCE3E7 !important; border-radius: 999px !important; background: #FFFFFF !important;
  padding: 0.35rem 0.85rem !important; }
.st-key-main_body .st-key-hold_tabs [role="tab"][aria-selected="true"] {
  background: #16212B !important; border-color: #16212B !important; }
.st-key-main_body .st-key-hold_tabs [role="tab"][aria-selected="true"] p { color: #FFFFFF !important; }
.st-key-main_body .st-key-hold_tabs [role="tab"] p { font-size: 0.92rem !important; font-weight: 700; }
.ho-wrap { overflow-x: auto; background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 14px; padding: 0.3rem 0.5rem; }
.ho-tbl { width: 100%; border-collapse: collapse; font-size: 0.9rem; white-space: nowrap; font-variant-numeric: tabular-nums; }
.ho-tbl th { font-size: 0.76rem; color: #6B7A84; text-align: right; padding: 0.55rem 0.6rem; border-bottom: 2px solid #E3E8EB; }
.ho-tbl td { text-align: right; padding: 0.6rem; border-bottom: 1px solid #EEF1F3; color: #16212B; }
.ho-tbl .l { text-align: left; }
.ho-tbl tr:last-child td { border-bottom: none; }
.ho-code { font-size: 0.75rem; color: #7A8A94; margin-left: 0.35rem; }
.ho-badge { font-size: 0.8rem; font-weight: 800; padding: 0.2rem 0.6rem; border-radius: 999px; border: 1.5px solid; }
.ho-sd { min-width: 8rem; } .ho-sd span { font-weight: 800; font-size: 0.85rem; }
.ho-bar { height: 5px; background: #FDECEC; border-radius: 3px; margin-bottom: 0.2rem; }
.ho-bar i { display: block; height: 100%; background: #2E9D5B; border-radius: 3px; }
.ho-memo { color: #51616C; max-width: 16rem; overflow: hidden; text-overflow: ellipsis; }
/* 앱 전체 잠금 화면 */
.gate-wrap { display: flex; justify-content: center; margin: 12vh 0 1rem; }
.gate-card { text-align: center; }
.gate-logo { font-size: 2.6rem; }
.gate-title { font-size: 1.5rem; font-weight: 800; color: #16212B; margin-top: 0.3rem; }
.gate-sub { font-size: 0.92rem; color: #51616C; margin-top: 0.3rem; }
.cap-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 0.5rem; margin: 0.4rem 0; }
.cap-row > div { background: #F6F8F9; border: 1px solid #E3E8EB; border-radius: 10px; padding: 0.55rem 0.75rem; }
.cap-row em { display: block; font-style: normal; font-size: 0.76rem; color: #6B7A84; font-weight: 700; }
.cap-row b { font-size: 1.15rem; font-variant-numeric: tabular-nums; }
.cap-row span { display: block; font-size: 0.82rem; font-weight: 800; }
.pr-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 0.6rem; }
.pr-card { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; padding: 0.7rem 0.9rem; }
.pr-card b { font-size: 0.95rem; color: #16212B; }
.pr-card ul { margin: 0.3rem 0 0 1rem; padding: 0; font-size: 0.85rem; color: #33424C; }
.ho-acct { font-size: 0.72rem; margin-left: 0.35rem; color: #51616C; }
/* 깊은 분석 */
.dp-head { display: flex; flex-wrap: wrap; align-items: center; gap: 0.4rem; margin: 0.5rem 0 0.4rem; }
.dp-score { color: #FFFFFF; font-weight: 800; border-radius: 8px; padding: 0.25rem 0.6rem; font-size: 0.95rem; }
.dp-chip { border: 1.5px solid; border-radius: 999px; padding: 0.15rem 0.55rem; font-size: 0.8rem; font-weight: 700; background: #FFFFFF; }
.dp-head em { font-style: normal; font-size: 0.72rem; color: #7A8A94; margin-left: auto; }
.dp-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 0.5rem; margin-bottom: 0.5rem; }
.dp-block { border: 1px solid #E3E8EB; border-radius: 10px; padding: 0.55rem 0.7rem; background: #FFFFFF; }
.dp-block > b { font-size: 0.88rem; }
.dp-row { margin-top: 0.3rem; } .dp-row span { display: block; font-size: 0.82rem; font-weight: 800; }
.dp-row em { font-style: normal; font-size: 0.8rem; color: #51616C; }
.dp-row.bad span { color: #B3261E; } .dp-row.good span { color: #1E7A45; }
.dp-pyr { border: 1px dashed #6B3FC4; border-radius: 10px; padding: 0.55rem 0.7rem; background: #FAF7FF; margin-bottom: 0.5rem; }
.dp-pyr b { font-size: 0.88rem; color: #4B2A99; } .dp-pyr div { display: flex; flex-wrap: wrap; gap: 0.3rem; margin-top: 0.35rem; }
.dp-cond { font-size: 0.78rem; border-radius: 6px; padding: 0.15rem 0.45rem; }
.dp-cond.ok { background: #EEF8F2; color: #1E7A45; } .dp-cond.no { background: #F3F4F6; color: #7A8A94; }
.dp-plan { border-left: 4px solid #2E6B6F; background: #F4F9F9; border-radius: 6px; padding: 0.55rem 0.8rem; margin-bottom: 0.5rem; }
.dp-plan b { font-size: 0.88rem; } .dp-plan div { display: flex; gap: 0.6rem; margin-top: 0.3rem; font-size: 0.84rem; }
.dp-plan span { min-width: 5.5rem; font-weight: 800; } .dp-plan em { font-style: normal; color: #33424C; }
/* ── 💼 내 보유 ── */
[class*="st-key-hold_card_"] { background: #FFFFFF; border-radius: 14px !important; }
.hd-top { display: flex; justify-content: space-between; align-items: center; gap: 0.6rem; flex-wrap: wrap; }
.hd-name { font-size: 1.35rem; font-weight: 800; color: #16212B; }
.hd-code { font-size: 0.85rem; color: #7A8A94; margin: 0 0.5rem 0 0.35rem; }
.hd-px { font-size: 1.2rem; font-weight: 800; margin-right: 0.5rem; font-variant-numeric: tabular-nums; }
.hd-pnl { font-size: 1.05rem; font-weight: 800; }
.hd-verdict { font-size: 0.95rem; font-weight: 800; padding: 0.35rem 0.8rem; border-radius: 999px; border: 1.5px solid; }
.hd-sub { font-size: 0.85rem; color: #51616C; margin: 0.3rem 0 0.6rem; }
.hd-checks { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 0.4rem; }
.hd-chk { border: 1px solid #E3E8EB; border-radius: 10px; padding: 0.45rem 0.65rem; background: #F9FAFB; }
.hd-chk span { display: block; font-size: 0.84rem; font-weight: 800; color: #16212B; }
.hd-chk em { font-style: normal; font-size: 0.8rem; color: #51616C; }
.hd-chk.bad { border-color: #F2B8BB; background: #FDF3F3; }
.hd-chk.warn { border-color: #EED9A8; background: #FFFAEE; }
.hd-chk.good { border-color: #CBE7D5; background: #F4FBF6; }
.hd-act { margin: 0.6rem 0 0.4rem; padding: 0.55rem 0.8rem; border-left: 4px solid #16212B; background: #F6F8F9; border-radius: 6px; }
.hd-act b { font-size: 0.86rem; } .hd-act ul { margin: 0.2rem 0 0 1rem; padding: 0; font-size: 0.86rem; }
.hd-news { display: flex; flex-direction: column; gap: 0.3rem; }
.hd-news a { display: block; text-decoration: none; padding: 0.4rem 0.55rem; border: 1px solid #EEF1F3; border-radius: 8px; background: #FFFFFF; }
.hd-news a:hover { border-color: #16212B; }
.hd-news span { display: block; font-size: 0.88rem; color: #16212B; font-weight: 600; }
.hd-news em { font-style: normal; font-size: 0.74rem; color: #7A8A94; }
/* ── 공통 정리 ── */
[data-testid="stCaptionContainer"] p { color: #7A8A94 !important; font-size: 0.78rem !important; }
.stApp h4 { font-size: 1.05rem !important; font-weight: 800 !important; margin: 0.6rem 0 0.3rem !important; }
[data-testid="stTabs"] [role="tablist"] { gap: 0.2rem; border-bottom: 1px solid #DCE3E7; }
[data-testid="stTabs"] button[role="tab"] { padding: 0.45rem 0.8rem; border-radius: 8px 8px 0 0; }
[data-testid="stTabs"] button[role="tab"][aria-selected="true"] { background: #FFFFFF; }
[data-testid="stTabs"] button[role="tab"] p { font-weight: 700; }
[data-testid="stExpander"] details { border: 1px solid #E3E8EB !important; border-radius: 10px !important; background: #FFFFFF; }
[data-testid="stExpander"] summary p { font-size: 0.86rem; color: #51616C; }
[data-testid="stMetric"] { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; padding: 0.55rem 0.8rem; }
[data-testid="stMetricLabel"] p { font-size: 0.78rem !important; color: #6B7A84 !important; }
[data-testid="stMetricValue"] { font-size: 1.45rem !important; font-weight: 800 !important; }
[data-testid="stDataFrame"] { border-radius: 10px; overflow: hidden; }
.sec-h { display: flex; align-items: baseline; justify-content: space-between; gap: 0.6rem; margin: 0.2rem 0 0.5rem; }
.sec-h b { font-size: 1.12rem; font-weight: 800; color: #16212B; }
.sec-h span { font-size: 0.78rem; color: #7A8A94; }
/* 돈의 방향 */
.verdict { border-left: 6px solid var(--vc); background: #FFFFFF; border-radius: 12px; padding: 0.8rem 1rem;
  box-shadow: 0 1px 2px rgba(0,0,0,.04); margin-bottom: 0.7rem; }
.v-top { display: flex; justify-content: space-between; gap: 0.5rem; font-size: 0.76rem; color: #7A8A94; }
.v-lab { font-weight: 700; letter-spacing: .02em; }
.v-title { font-size: 1.55rem; font-weight: 900; color: var(--vc); line-height: 1.25; margin-top: 0.1rem; }
.v-act { font-size: 0.95rem; font-weight: 600; color: #26343E; margin-top: 0.15rem; }
.tiles-wrap { display: grid; grid-template-columns: 2fr 1fr; gap: 0.8rem; margin-bottom: 0.8rem; }
.tiles-h { font-size: 0.8rem; color: #51616C; margin-bottom: 0.3rem; font-weight: 600; }
.tiles-h b { color: #16212B; } .tiles-h small { color: #8A979F; font-weight: 500; }
.tiles { display: grid; grid-template-columns: repeat(4, 1fr); gap: 0.4rem; }
.tiles.t2 { grid-template-columns: repeat(2, 1fr); }
.tile { position: relative; background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 10px; padding: 0.45rem 0.55rem; }
.tile.ok { border-color: #9ED3B2; background: #F1FAF4; } .tile.no { border-color: #F0C2C4; background: #FDF4F4; }
.t-ic { position: absolute; top: 0.35rem; right: 0.5rem; font-weight: 900; font-size: 0.85rem; }
.tile.ok .t-ic { color: #1B8A4B; } .tile.no .t-ic { color: #C0262E; } .tile.na .t-ic { color: #8A979F; }
.t-lb { font-size: 0.7rem; color: #6B7A84; } .t-v { font-size: 1.05rem; font-weight: 800; color: #16212B;
  font-variant-numeric: tabular-nums; white-space: nowrap; }
.lead-chips { display: flex; flex-wrap: wrap; gap: 0.3rem; margin-top: 0.4rem; }
.lc { font-size: 0.72rem; font-weight: 700; padding: 0.12rem 0.45rem; border-radius: 999px; }
.lc.ok { background: #E3F4EA; color: #1B6B3E; } .lc.no { background: #FBE3E4; color: #A2343B; }
.mv-row { display: flex; flex-wrap: wrap; align-items: center; gap: 0.4rem 0.6rem; background: #FFFFFF;
  border: 1px solid #E3E8EB; border-radius: 10px; padding: 0.55rem 0.8rem; margin-bottom: 0.5rem; font-size: 0.88rem; }
.mv { font-weight: 800; } .mv.out { color: #1F66C9; } .mv.in { color: #D6333B; }
.mv-arrow { font-size: 1.1rem; color: #8A979F; font-weight: 800; }
.mv-total { margin-left: auto; font-size: 0.78rem; color: #6B7A84; }
.mini { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 10px; overflow: hidden; }
.mini-row { display: flex; justify-content: space-between; align-items: center; gap: 0.6rem; padding: 0.45rem 0.7rem;
  border-top: 1px solid #F0F3F5; font-size: 0.86rem; }
.mini-row:first-child { border-top: none; }
.mini-row small { display: block; color: #7A8A94; font-size: 0.72rem; margin-top: 0.05rem; }
.mini-row span { white-space: nowrap; font-weight: 700; font-size: 0.8rem; color: #26343E; }
@media (max-width: 640px) {
  .tiles-wrap { grid-template-columns: 1fr; }
  .tiles { grid-template-columns: repeat(2, 1fr); }
  .v-title { font-size: 1.3rem; }
  .v-top { flex-direction: column; gap: 0; }
  [data-testid="stMetric"] { padding: 0.4rem 0.55rem; }
  [data-testid="stMetricValue"] { font-size: 1.15rem !important; }
  [data-testid="stTabs"] button[role="tab"] { padding: 0.35rem 0.5rem; }
}
.st-key-mobile_view { display: none; }
.kcards { display: flex; flex-direction: column; gap: 0.45rem; }
.stApp a.kcard { display: block; background: #FFFFFF; border: 1px solid #DCE3E7; border-radius: 12px;
  padding: 0.65rem 0.8rem 0.6rem; text-decoration: none; color: #16212B; }
.stApp a.kcard.hot { background: #FFF8E3; border-color: #EFD48A; }
.k-top { display: flex; justify-content: space-between; align-items: baseline; gap: 0.5rem; }
.k-name { font-weight: 800; font-size: 1.02rem; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.k-crown { font-size: 0.68rem; font-weight: 800; background: #F2B134; color: #16212B; border-radius: 6px; padding: 0.05rem 0.35rem;
  vertical-align: 2px; }
.k-px { font-weight: 700; font-size: 0.95rem; white-space: nowrap; font-variant-numeric: tabular-nums; }
.k-chg { font-weight: 800; margin-left: 0.25rem; }
.k-keys { display: grid; grid-template-columns: 1fr 1.45fr 0.6fr; gap: 0.35rem; margin: 0.5rem 0 0.4rem; }
.k-keys div { background: #F2F5F7; border-radius: 8px; padding: 0.3rem 0.45rem; min-width: 0; }
.k-keys small { display: block; font-size: 0.64rem; color: #6B7A84; line-height: 1.2; }
.k-keys b { display: block; font-size: 0.92rem; font-weight: 800; color: #16212B; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; font-variant-numeric: tabular-nums; }
.k-keys b.hot { color: #D6333B; } .k-keys b.near { color: #C27C0E; }
.k-keys b.first { color: #D6333B; } .k-keys b.brk { color: #B8452C; } .k-keys b.off { color: #6B7A84; font-weight: 700; }
.k-keys b.rs { color: #D6333B; }
.k-sub { font-size: 0.74rem; color: #51616C; line-height: 1.45; }
.k-flow em { font-style: normal; white-space: nowrap; } .k-flow { display: grid; grid-template-columns: 1fr 1fr 1.25fr 1fr; gap: 0.3rem; font-size: 0.72rem; color: #51616C; margin-top: 0.15rem;
  font-variant-numeric: tabular-nums; }
@media (max-width: 640px) {
  [data-testid="stMainBlockContainer"] { padding-left: 0.7rem !important; padding-right: 0.7rem !important; }
  .st-key-mobile_view div[role="radiogroup"] { gap: 0.25rem 0.6rem; }
  .st-key-mobile_view div[role="radiogroup"] label p { font-size: 0.8rem; }
  [data-testid="stTabs"] button p { font-size: 0.85rem; }
}

.m-kpis { display: grid; grid-template-columns: repeat(4, 1fr); gap: 0.4rem; margin: 0 0 0.8rem; }
.m-kpis div { background: #E7EDEF; border-radius: 10px; padding: 0.5rem 0.3rem; text-align: center; }
.m-kpis span { display: block; font-size: 0.68rem; color: #51616C; line-height: 1.25; }
.m-kpis b { font-size: 1.15rem; font-weight: 800; color: #16212B; font-variant-numeric: tabular-nums; }
.cards { display: flex; flex-direction: column; gap: 0.5rem; }
.stApp a.card { display: block; background: #FFFFFF; border: 1px solid #DCE3E7; border-radius: 12px;
  padding: 0.7rem 0.85rem; text-decoration: none; color: #16212B; }
.stApp a.card.hot { background: #FFF6DA; border-color: #EFD48A; }
.c-top, .c-mid, .c-meta { display: flex; justify-content: space-between; align-items: baseline; gap: 0.6rem; }
.c-name, .c-price { font-weight: 700; font-size: 1.02rem; }
.c-price, .c-chg, .c-meta { font-variant-numeric: tabular-nums; }
.c-mid { font-size: 0.78rem; color: #51616C; margin-top: 0.1rem; }
.c-chg { font-weight: 700; }
.c-bar { height: 5px; background: #E3E9EC; border-radius: 3px; margin: 0.5rem 0 0.35rem; overflow: hidden; }
.c-bar i { display: block; height: 100%; background: #2E6B6F; border-radius: 3px; }
.c-meta { font-size: 0.78rem; color: #51616C; }
.c-meta b { color: #16212B; }
.c-desc { font-size: 0.76rem; color: #6B7A84; margin-top: 0.3rem; line-height: 1.4;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.c-tag { display: inline-block; font-size: 0.66rem; font-weight: 700; padding: 0.05rem 0.4rem;
  border-radius: 6px; margin-left: 0.35rem; vertical-align: 2px; }
.c-tag.new { background: #F2B134; color: #16212B; }
.c-tag.al { background: #D9E8E6; color: #2E6B6F; }
@media (max-width: 640px) {
  .st-key-desk_kpis, .st-key-desk_table { display: none !important; }
  .st-key-mobile_view { display: flex !important; }
  .stApp h1 { font-size: 1.6rem !important; }
  .radar { padding: 0.85rem 0.9rem; }
  .chip { flex: 1 1 calc(50% - 0.3rem); max-width: none; min-width: 0; padding: 0.5rem 0.6rem; }
  .chip-group { font-size: 0.85rem; }
  .chip-count { font-size: 1.1rem; }
  .chip-names { font-size: 0.72rem; }
  [data-testid="stMainBlockContainer"] { padding-top: 2.5rem; }
  [data-testid="stMetricValue"] { font-size: 1.35rem !important; }
}
.idx-row { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 0.6rem; margin: 0 0 0.5rem; }
.idx-badge.neutral { background: #E7EDEF; color: #51616C; }
.idx-row .idx-val { font-size: 1.15rem; }
.idx-row .idx-chg { display: block; margin-left: 0; }
.flow { background: #FFFFFF; border: 1px solid #DCE3E7; border-radius: 12px; padding: 0.7rem 0.9rem; margin: 0 0 0.5rem; }
.flow-title { font-size: 0.85rem; color: #51616C; margin-bottom: 0.35rem; }
.flow table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
.flow th { font-size: 0.78rem; color: #8A979F; font-weight: 600; text-align: right; padding: 0.15rem 0.3rem; }
.flow th:first-child, .flow td:first-child { text-align: left; }
.flow td { font-size: 0.92rem; font-weight: 700; text-align: right; padding: 0.25rem 0.3rem; border-top: 1px solid #EEF2F4; }
.flow td small { display: block; font-size: 0.7rem; font-weight: 500; color: #8A979F; }
.idx { background: #FFFFFF; border: 1px solid #DCE3E7; border-radius: 12px; padding: 0.7rem 0.9rem; }
.idx-name { font-size: 0.85rem; color: #51616C; }
.idx-name small { margin-left: 0.3rem; color: #8A979F; }
.idx-val { font-size: 1.35rem; font-weight: 800; color: #16212B; font-variant-numeric: tabular-nums; }
.idx-chg { font-size: 0.85rem; font-weight: 700; margin-left: 0.35rem; font-variant-numeric: tabular-nums; }
.idx-badge { display: inline-block; font-size: 0.72rem; font-weight: 700; padding: 0.1rem 0.45rem;
  border-radius: 6px; margin-top: 0.25rem; font-variant-numeric: tabular-nums; }
.idx-badge.on { background: #D9E8E6; color: #2E6B6F; }
.idx-badge.off { background: #F4E1E2; color: #A2343B; }
.idx-err { font-size: 0.85rem; color: #8A979F; margin-top: 0.3rem; }
@media (max-width: 640px) {
  .idx-row { gap: 0.35rem; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .flow { padding: 0.55rem 0.6rem; }
  .flow td { font-size: 0.8rem; }
  .idx { padding: 0.5rem 0.55rem; }
  .idx-name { font-size: 0.74rem; }
  .idx-name small { display: none; }
  .idx-val { font-size: 1.0rem; }
  .idx-chg { display: block; margin-left: 0; font-size: 0.76rem; }
  .idx-badge { font-size: 0.62rem; padding: 0.05rem 0.3rem; }
}
.sig { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; padding: 0.7rem 0.9rem;
       margin-bottom: 0.6rem; display: grid; grid-template-columns: repeat(2, 1fr); gap: 0.6rem 1.2rem; }
.sig-mk { display: flex; flex-wrap: wrap; align-items: center; gap: 0.35rem 0.9rem; }
.sig-name { font-weight: 800; font-size: 1rem; color: #16212B; min-width: 3.2rem; }
.sig-item { display: inline-flex; align-items: center; gap: 0.35rem; font-size: 0.8rem; color: #51616C; }
.tl { display: inline-flex; gap: 3px; background: #1C2530; border-radius: 999px; padding: 3px 6px; }
.tl i { width: 15px; height: 15px; border-radius: 50%; background: #D9DEE2; font-style: normal; font-size: 0.6rem;
        font-weight: 800; color: #FFFFFF; display: inline-flex; align-items: center; justify-content: center; }
.tl i.G { background: #1FA75A; } .tl i.Y { background: #F2B134; color: #3A2A00; } .tl i.R { background: #D6333B; }
.sig-txt.G { color: #1B8A4B; font-weight: 700; } .sig-txt.Y { color: #A87400; font-weight: 700; }
.sig-txt.R { color: #C0262E; font-weight: 700; }
.sig-rs { font-size: 0.8rem; color: #51616C; } .sig-rs b { color: #16212B; font-size: 0.92rem; }
@media (max-width: 640px) { .sig { grid-template-columns: 1fr; } }
.mk-row { display: grid; grid-template-columns: 1fr 1fr 1.05fr; gap: 0; background: #FFFFFF;
  border: 1px solid #E3E8EB; border-radius: 14px; overflow: hidden; margin: 0 0 0.6rem; }
.mk { padding: 0.95rem 1.2rem 0.85rem; border-right: 1px solid #EEF1F3; }
.mk-name { font-size: 0.98rem; font-weight: 700; color: #16212B; display: flex; justify-content: space-between; align-items: center; }
.mk-name small { font-size: 0.72rem; font-weight: 500; color: #8A979F; }
.mk-val { font-size: 1.55rem; font-weight: 800; color: #16212B; font-variant-numeric: tabular-nums; letter-spacing: -0.02em; }
.mk-chg { font-size: 0.95rem; font-weight: 700; margin-left: 0.45rem; font-variant-numeric: tabular-nums; }
.mk-bar { display: flex; height: 5px; border-radius: 3px; overflow: hidden; margin: 0.65rem 0 0.35rem; background: #E3E9EC; }
.mk-bar i { display: block; height: 100%; }
.mk-cnt { display: flex; justify-content: space-between; font-size: 0.8rem; font-variant-numeric: tabular-nums; color: #6B7A84; }
.mk-cnt .u { color: #D6333B; } .mk-cnt .d { color: #1F66C9; }
.mk-sub { display: flex; justify-content: space-between; gap: 0.4rem; margin-top: 0.45rem; font-size: 0.74rem; color: #8A979F;
  font-variant-numeric: tabular-nums; }
.mk-sub b { font-weight: 700; }
.mk-b60 { display: flex; justify-content: space-between; align-items: center; gap: 0.4rem; margin-top: 0.4rem;
  padding: 0.3rem 0.5rem; border-radius: 6px; background: #F3F6F7; font-size: 0.76rem; color: #51616C; }
.mk-b60 b { font-size: 0.92rem; font-weight: 800; }
.mk-b60 .gauge { flex: 1; height: 6px; border-radius: 3px; background: #E2E8EB; position: relative; overflow: hidden; min-width: 40px; }
.mk-b60 .gauge i { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 3px; }
.mood { background: #FFF6EC; padding: 0.9rem 1.1rem 0.8rem; }
.mood-top { display: flex; justify-content: space-between; align-items: center; font-weight: 700; color: #16212B; font-size: 0.95rem; }
.mood-top .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; background: #F29A18; margin-right: 0.35rem; }
.mood-top .lbl { color: #E0781A; font-weight: 800; }
.mood-gauge { position: relative; height: 4px; border-radius: 2px; margin: 0.6rem 0 0.7rem;
  background: linear-gradient(90deg, #1F66C9, #B9C4CC 50%, #D6333B); }
.mood-gauge i { position: absolute; top: -4px; width: 12px; height: 12px; margin-left: -6px; border-radius: 50%;
  background: #FFFFFF; border: 2px solid #F29A18; }
.mood-row { display: grid; grid-template-columns: 3.2rem 1fr 5.4rem; align-items: center; gap: 0.5rem;
  font-size: 0.8rem; color: #51616C; margin-top: 0.3rem; }
.mood-row .bar { position: relative; height: 5px; background: #ECE4DA; border-radius: 3px; }
.mood-row .bar i { position: absolute; top: 0; height: 100%; border-radius: 3px; }
.mood-row b { text-align: right; font-variant-numeric: tabular-nums; }
.mood-note { font-size: 0.68rem; color: #9A8F84; margin-top: 0.45rem; }
.inst { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; font-size: 0.85rem; }
.inst th { color: #8A979F; font-weight: 600; text-align: right; padding: 0.2rem 0.35rem; font-size: 0.76rem; white-space: nowrap; }
.inst td { text-align: right; padding: 0.25rem 0.35rem; border-top: 1px solid #EEF2F4; font-weight: 600; white-space: nowrap; }
.inst th:first-child, .inst td:first-child { text-align: left; }
.c-flow { font-size: 0.74rem; color: #51616C; margin-top: 0.2rem; font-variant-numeric: tabular-nums; }
.notes { margin: 0.2rem 0 0; padding-left: 1.2rem; font-size: 0.88rem; line-height: 1.55; color: #26343E; }
.notes li { margin: 0.12rem 0; }
@media (max-width: 640px) {
  .mk-row { grid-template-columns: 1fr 1fr; }
  .mood { grid-column: 1 / -1; border-top: 1px solid #F1E6D8; }
  .mk { padding: 0.7rem 0.75rem 0.65rem; }
  .mk-val { font-size: 1.2rem; }
  .mk-chg { display: block; margin-left: 0; font-size: 0.8rem; }
  .mk-sub { flex-direction: column; gap: 0.05rem; }
}
</style>
""",
    unsafe_allow_html=True,
)

theme.apply()    # 🎨 디자인(색·카드·글꼴)만 덮어써요. 지우면 예전 모습


@st.cache_resource(show_spinner=False)
def _warm_pack() -> dict:
    """⚡ 빠른 시작 묶음(warm.py): 서버가 켜질 때 딱 한 번, 뒤에서 받아요(비밀번호 화면도 막지 않게).
    GitHub Actions가 매일 아침 미리 받아 둔 보드 종목 일봉·상장주식수·공식 52주 값이에요.
    예전엔 서버가 새로 켜지면 이걸 네이버·야후에서 종목마다 받느라 첫 화면이 1~2분 걸렸어요."""
    box = {"ready": threading.Event(), "hist": {}, "shares": {}, "h52": {}, "meta": {}, "error": None, "t": 0.0}
    if (data.MOCK and not os.environ.get("WARM_FORCE")) or os.environ.get("WARM_OFF"):
        box["error"] = "꺼짐"
        box["ready"].set()
        return box

    def run():
        try:
            got = warm_mod.load()
            if got.get("hist"):
                t = float(got["meta"].get("built") or 0)
                box.update(hist=got["hist"], shares=got.get("shares") or {}, h52=got.get("h52") or {},
                           trends=got.get("trends") or {}, fins=got.get("fins") or {}, monthly=got.get("monthly") or {},
                           misc=got.get("misc") or {},
                           meta=got.get("meta") or {}, t=t)
                for c, v in box["trends"].items():          # 종목 수급 기억(오래된 값 → 볼 때 뒤에서 새로)
                    if v is not None:
                        data._trend_cache.setdefault(c, (t, v))
                for c, v in box["fins"].items():            # 연간 실적(12시간 기억)
                    data._fin_cache.setdefault(c, (t, v))
            else:
                box["error"] = got.get("error") or "비어 있음"
        except Exception as exc:  # noqa: BLE001
            box["error"] = repr(exc)[:200]
        finally:
            box["ready"].set()

    threading.Thread(target=run, daemon=True).start()
    return box


@st.cache_resource(show_spinner=False)
def _scan_pack() -> dict:
    """⚡ 전 종목 묶음(warm.py scan.npz): 코스피·코스닥 약 2,500종목 일봉 300일 + 네이버 공식 52주.
    GitHub Actions가 아침 7:2x에 만들어 둬요. 서버가 켜질 때 뒤에서 한 번 받아 첫 화면 전체 종목·🏁 신고가 후보 창고를 바로 채워요
    (예전엔 종목마다 네이버에서 받느라 몇 분 걸렸어요). 못 쓰면(없음·오래됨·버전 다름) 예전처럼 처음부터 받아요."""
    box = {"ready": threading.Event(), "arr": {}, "h52": {}, "uni": [], "thru": None, "t": 0.0, "error": None, "used": False}
    if (data.MOCK and not os.environ.get("WARM_FORCE")) or os.environ.get("WARM_OFF"):
        box["error"] = "꺼짐"
        box["ready"].set()
        return box

    def run():
        try:
            got = warm_mod.load_scan(data.DATA_VERSION) if hasattr(warm_mod, "load_scan") else {"error": "옛 warm.py"}
            if got.get("arr"):
                meta = got.get("meta") or {}
                box.update(arr=got["arr"], h52=got.get("h52") or {}, uni=got.get("uni") or [], t=float(meta.get("built") or 0),
                           thru=np.datetime64(meta["thru"], "D") if meta.get("thru") else None, meta=meta)
            else:
                box["error"] = got.get("error") or "비어 있음"
        except Exception as exc:  # noqa: BLE001
            box["error"] = repr(exc)[:200]
        finally:
            box["ready"].set()

    threading.Thread(target=run, daemon=True).start()
    return box


@st.cache_resource(show_spinner=False)
def _boot_t() -> float:
    return time.time()


def booting(sec: float = 45.0) -> bool:
    """서버가 막 켜진 뒤 sec초 동안은 True — 첫 화면 계산과 CPU를 다투지 않게 뒤쪽 새로 받기를 잠깐 미뤄요."""
    return time.time() - _boot_t() < sec


def warm_get(wait: float = 20.0) -> dict | None:
    """받아 둔 빠른 시작 묶음(아직 받는 중이면 wait초까지 기다려요). 못 쓰면 None."""
    box = _warm_pack()
    if not box["ready"].wait(max(0.0, wait)) or box["error"] or not box["t"]:
        return None
    return box


_boot_t()
_warm_pack()     # ⚡ 비밀번호 화면을 띄우는 동안에도 뒤에서 미리 받아요
_scan_pack()     # ⚡ 전 종목 묶음도 같이(첫 화면 전체 종목 · 🏁 신고가 후보)
st.markdown(guard.CSS, unsafe_allow_html=True)
_app_gate()      # 🛡️ 모든 화면보다 먼저(스타일만 입힌 뒤)


# ─────────────────────────── 데이터 기억(속도) ───────────────────────────
# 예전에는 기억 시간(30분·5분·2분…)이 지나면 그 순간 화면이 멈추고 수백 종목을 다시 받았어요.
# 이제는 처음 한 번만 기다리고, 그 뒤로는 지난 데이터를 바로 보여주면서 뒤에서 새로 받아 바꿔 끼워요.
# (여러 사람이 봐도 한 번만 받고, 복사 없이 같은 데이터를 같이 써서 메모리도 덜 써요.)
@st.cache_resource
def _bg_store() -> dict:
    return {"lock": threading.Lock(), "items": {}}


# Streamlit 무료 서버는 앱마다 메모리를 690MB~2.7GB 사이로 그때그때 나눠 줘요 → 가장 적을 때(690MB)에 맞춰요
IS_STREAMLIT_CLOUD = os.path.exists("/mount/src")
def _mem_limit_mb() -> float:
    """이 서버가 쓸 수 있는 메모리 한도(MB). 컨테이너 한도(cgroup) → 기계 전체 메모리 순서로 읽어요.
    Streamlit Community Cloud는 앱당 최대 2.7GB(최소 보장 690MB)라서 못 읽으면 2,700MB로 봐요."""
    if os.environ.get("MEM_LIMIT_MB"):
        return float(os.environ["MEM_LIMIT_MB"])
    vals = []
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path) as f:
                v = f.read().strip()
            if v.isdigit() and int(v) < 1 << 46:           # 'max'·엄청 큰 수 = 한도 없음
                vals.append(int(v) / 1e6)
        except OSError:
            pass
    try:
        with open("/proc/meminfo") as f:
            vals.append(int(f.readline().split()[1]) / 1e3)
    except (OSError, ValueError, IndexError):
        pass
    lim = min(vals) if vals else 0.0
    if IS_STREAMLIT_CLOUD:
        lim = min(lim or 2700.0, 2700.0)
    return lim or 2000.0


MEM_LIMIT = _mem_limit_mb()
# (2026.10.18) 예전 기준(Cloud 380/480MB)은 앱이 켜지기만 해도 넘는 값(라이브러리만 약 250MB, 평소 700MB대)이라
# 뒤에서 새로 받기·작은 종목·월봉이 늘 멈춰 있었어요 → 실제 한도의 비율로 정해요(Cloud 2.7GB면 약 1,200 / 1,600MB).
MEM_SOFT = int(os.environ.get("MEM_SOFT_MB") or MEM_LIMIT * 0.45)   # 넘으면 뒤쪽 새로 받기 멈춤
MEM_HARD = int(os.environ.get("MEM_HARD_MB") or MEM_LIMIT * 0.60)   # 넘으면 기억 비우기(차트·뉴스·화면 밖 일봉)
# (2026.12.23) 메모리가 0.45를 넘자 '뒤에서 새로 받기'가 전부 멈춰 지수·환율·일봉이 이틀 전 값으로 굳어 있었어요(60일선 판정까지 틀어짐).
# 새로 받기는 같은 칸을 바꿔 끼우는 일이라 메모리가 거의 안 늘어요 → 정말 위험할 때(0.80)만 멈춰요. 새 종목을 늘리는 일만 MEM_SOFT를 봐요.
MEM_STOP = int(os.environ.get("MEM_STOP_MB") or MEM_LIMIT * 0.80)
BIG_SERVER = int(os.environ.get("MEM_SOFT_MB") or 0) >= 2000         # Hugging Face(16GB)처럼 따로 크게 잡아 준 서버


def _mem_log(n_rows: int):
    """(원인 찾기) 5분마다 서버 로그에 메모리와 기억 창고 크기를 한 줄씩 남겨요 — Manage app → 로그에서 보여요."""
    now = time.time()
    if now - _GC.get("logt", 0) < 300:
        return
    _GC["logt"] = now
    try:
        S = _hist_store()
        from streamlit.runtime import get_instance
        rt = get_instance()
        n_sess = len(rt._session_mgr.list_active_sessions()) if hasattr(rt, "_session_mgr") else -1
    except Exception:
        S, n_sess = {"data": {}, "light": {}}, -1
    print(f"[MEM] {time.strftime('%m/%d %H:%M:%S')} rss={rss_mb():.0f}MB sessions={n_sess} "
          f"hist={len(S['data'])} light={len(S['light'])} swr={len(_bg_store()['items'])} rows={n_rows} "
          f"threads={threading.active_count()}", flush=True)


def _deep_bytes(obj, seen: set | None = None, depth: int = 0) -> int:
    """대략적인 메모리 크기(표·배열·사전·목록을 따라 들어가며 더해요). 같은 물건은 한 번만 세요."""
    import sys as _sys
    seen = set() if seen is None else seen
    if id(obj) in seen or depth > 6:
        return 0
    seen.add(id(obj))
    if isinstance(obj, pd.DataFrame):
        try:
            return int(obj.memory_usage(deep=True, index=True).sum()) + 2000
        except Exception:
            return 0
    if isinstance(obj, pd.Series):
        return int(obj.memory_usage(deep=True, index=True)) + 500
    if isinstance(obj, np.ndarray):
        return int(obj.nbytes) + 112
    if isinstance(obj, dict):
        return _sys.getsizeof(obj) + sum(_deep_bytes(k, seen, depth + 1) + _deep_bytes(v, seen, depth + 1)
                                         for k, v in list(obj.items()))
    if isinstance(obj, (list, tuple, set, frozenset)):
        return _sys.getsizeof(obj) + sum(_deep_bytes(v, seen, depth + 1) for v in list(obj))
    try:
        return _sys.getsizeof(obj)
    except TypeError:
        return 0


def mem_report() -> list[tuple[str, float]]:
    """(원인 찾기) 기억 창고별 대략 크기(MB). 사이드바 맨 아래 '서버 메모리'와 서버 로그에 나와요."""
    out = []
    S = _hist_store()
    out.append(("보드 일봉", _deep_bytes(S["data"])))
    out.append(("작은 종목 고가", _deep_bytes(S["light"])))
    try:
        out.append(("전 종목 일봉(🏁)", _deep_bytes(_scan_store()["arr"])))
    except Exception:
        pass
    out.append(("월봉", _deep_bytes(_monthly_store()["items"])))
    kinds: dict[str, int] = {}
    for k, v in list(_bg_store()["items"].items()):
        name = k[0] if isinstance(k, tuple) else str(k)
        kinds[name] = kinds.get(name, 0) + _deep_bytes(v.get("value"))
    for name, b in sorted(kinds.items(), key=lambda x: -x[1])[:6]:
        out.append((f"뒤에서 받은 {name}", b))
    for nm in ("_trend_cache", "_fin_cache", "_metrics_memo", "_ADX_CACHE", "_breadth_memo", "_flow_memo"):
        if hasattr(data, nm):
            out.append((f"data.{nm}", _deep_bytes(getattr(data, nm))))
    try:
        from streamlit.runtime.caching import get_data_cache_stats_provider
        per: dict[str, int] = {}
        stats = get_data_cache_stats_provider().get_stats()
        if isinstance(stats, dict):          # 새 Streamlit: {묶음 이름: [CacheStat, ...]}
            stats = [x for v in stats.values() for x in (v or [])]
        for stat in stats:
            nm = str(getattr(stat, "cache_name", "?")).split(".")[-1]
            per[nm] = per.get(nm, 0) + int(getattr(stat, "byte_length", 0) or 0)
        for nm, b in sorted(per.items(), key=lambda x: -x[1])[:6]:
            out.append((f"캐시 {nm}", b))
    except Exception:
        pass
    try:                                     # 접속 중인 화면(세션)마다 들고 있는 상태
        from streamlit.runtime import get_instance
        sm = get_instance()._session_mgr
        sess = sm.list_active_sessions() if hasattr(sm, "list_active_sessions") else []
        tot = 0
        for si in sess:
            ss = getattr(getattr(si, "session", None), "_session_state", None)
            if ss is not None:
                try:
                    tot += _deep_bytes({k: ss[k] for k in ss.filtered_state})
                except Exception:
                    pass
        out.append((f"접속 화면 {len(sess)}개 상태", tot))
    except Exception:
        pass
    return [(n, b / 1e6) for n, b in sorted(out, key=lambda x: -x[1])]


def rss_mb() -> float:
    """지금 앱 서버가 쓰는 메모리(MB)."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
    except (OSError, ValueError, IndexError):
        return 0.0


def bg_sim(store: dict, key: tuple, stable: tuple, fn, spinner: str):
    """⚡ 모의 계좌처럼 몇 초 걸리는 계산: 같은 설정(stable)으로 계산해 둔 게 있으면 그걸 바로 보여주고,
    시각·자료가 바뀐 새 계산(key)은 뒤에서 해요(끝나면 다음에 열 때 새 값). 처음 한 번만 기다려요.
    계산 재료는 모두 실제 일봉·시세라서 '조금 전 시각의 실제 계산'일 뿐 지어낸 값은 없어요(계산 시각을 같이 보여줘요)."""
    hit = store.get(key)
    if hit is not None:
        return hit, False
    last = store.get(("_last", stable))
    if last is not None:
        if not store.get(("_busy", stable)):
            store[("_busy", stable)] = True

            def work():
                try:
                    res = fn()
                    res = {**res, "_calc_at": data.now_kst().strftime("%H:%M")} if isinstance(res, dict) else res
                    for k in [k for k in store if not (isinstance(k, tuple) and k and k[0] in ("_last", "_busy"))]:
                        store.pop(k, None)
                    store[key] = res
                    store[("_last", stable)] = res
                except Exception as exc:  # noqa: BLE001
                    print(f"[bg_sim] {type(exc).__name__}: {exc}", flush=True)
                finally:
                    store.pop(("_busy", stable), None)
            threading.Thread(target=work, daemon=True).start()
        return last, True
    with st.spinner(spinner):
        res = fn()
    res = {**res, "_calc_at": data.now_kst().strftime("%H:%M")} if isinstance(res, dict) else res
    for k in [k for k in store if not (isinstance(k, tuple) and k and k[0] in ("_last", "_busy"))]:
        store.pop(k, None)
    for k in [k for k in store if isinstance(k, tuple) and k and k[0] == "_last" and k[1] != stable]:
        store.pop(k, None)                   # 다른 설정의 지난 값은 버려요(메모리)
    store[key] = res
    store[("_last", stable)] = res
    return res, False


_PC_STORES: dict = {}


def per_code_seed(name: str, items: dict, t: float) -> int:
    """⚡ 종목별 창고를 미리 받아 둔 값(빠른 시작 묶음)으로 채워요. 이미 있는 종목은 건드리지 않아요.
    t = 그 값을 받은 시각 → ttl이 지났으면 '오래된 값'이라 보여주면서 뒤에서 새로 받아요."""
    S = _PC_STORES.setdefault(name, {"items": {}, "busy": False, "lock": threading.Lock()})
    n = 0
    with S["lock"]:
        for c, v in (items or {}).items():
            if v is not None and c not in S["items"]:
                S["items"][c] = (t, v)
                n += 1
    return n


def per_code_swr(name: str, codes, ttl: float, fetch, cold_frac: float = 0.5, wait_miss: bool = False,
                 spinner: str | None = None) -> dict:
    """⚡ 종목별로 따로 기억하는 실시간 자료(넥장 시세·공식 52주·수급 등).
    - 가진 자료는 바로 돌려주고, 오래된(ttl 초 지남)·없는 종목만 뒤에서 받아요.
    - 처음이라 대부분 없으면(cold_frac 넘게) 그때만 기다려서 받아요.
    - 받다가 실패한 종목은 '없음'으로 둬요(지어낸 값을 넣지 않아요). fetch(codes) → {코드: 값}"""
    S = _PC_STORES.setdefault(name, {"items": {}, "busy": False, "lock": threading.Lock()})
    codes = list(codes)
    now = time.time()
    with S["lock"]:
        items = S["items"]
        miss = [c for c in codes if c not in items]
        old = [c for c in codes if c in items and now - items[c][0] > ttl]

    def run(need):
        try:
            got = fetch(tuple(need)) or {}
        except Exception as exc:  # noqa: BLE001
            print(f"[per_code_swr:{name}] {type(exc).__name__}: {exc}", flush=True)
            got = {}
        t = time.time()
        with S["lock"]:
            for c in need:
                v = got.get(c)
                if v is not None:
                    S["items"][c] = (t, v)
                elif c not in S["items"]:
                    S["items"][c] = (t - ttl + min(ttl, 60), None)     # 못 받음 → 1분 뒤 다시
            if len(S["items"]) > 6000:
                for c in sorted(S["items"], key=lambda k: S["items"][k][0])[:2000]:
                    S["items"].pop(c, None)

    if wait_miss and miss:
        # 없는 종목만 기다려서 받고(정확도), 가진 종목의 새로 받기는 뒤에서(속도)
        if spinner and len(miss) > 30:
            with st.spinner(spinner.format(n=len(miss))):
                run(miss)
        else:
            run(miss)
        miss = []
    if codes and len(miss) > len(codes) * cold_frac:
        run(miss + old)
    elif (miss or old) and not S["busy"] and rss_mb() < MEM_STOP:
        S["busy"] = True

        def work(need=miss + old):
            try:
                run(need)
            finally:
                S["busy"] = False
        threading.Thread(target=work, daemon=True).start()
    with S["lock"]:
        return {c: S["items"][c][1] for c in codes if c in S["items"] and S["items"][c][1] is not None}


def _free_extra():
    """(메모리) 모의 계좌·피어 계산 결과와 보드 밖 종목 일봉 기억을 비워요 — 다시 열면 새로 계산해요."""
    _memo_store().get("tab", {}).clear()
    for nm in ("_PB_SIM_MEMO", "_T126_SIM_MEMO", "_PEER_MEMO", "_MKT_MEMO", "_T126_MEMO"):
        d = globals().get(nm)
        if isinstance(d, dict):
            d.clear()
    for nm in ("load_hist_one", "load_surprises", "load_stakes"):
        f = globals().get(nm)
        if f is not None and hasattr(f, "clear"):
            try:
                f.clear()
            except Exception:
                pass


def mem_guard(keep: set | None = None):
    """(메모리) 한도에 가까우면 차트·뉴스 기억, 작은 종목 기록, 화면 밖 일봉, 옛 데이터를 비워요."""
    m = rss_mb()
    if m < MEM_HARD:
        return m
    try:
        load_chart_all.clear()
        load_evidence.clear()
    except Exception:
        pass
    _free_extra()
    S = _hist_store()
    with S["lock"]:
        S["light"].clear()
        if keep is not None:
            for c in [c for c in S["data"] if c not in keep]:
                S["data"].pop(c, None)
                S["t"].pop(c, None)
    store = _bg_store()
    with store["lock"]:
        latest = {}
        for k, v in store["items"].items():
            if isinstance(k, tuple) and (k[0] not in latest or v["t"] > store["items"][latest[k[0]]]["t"]):
                latest[k[0]] = k
        for k in [k for k in store["items"] if isinstance(k, tuple) and latest.get(k[0]) != k and not store["items"][k]["busy"]]:
            store["items"].pop(k, None)
    gc.collect()
    return rss_mb()


# 지금 화면을 그리는 중인 실행(모든 접속자): 실행 번호 → 시작 시각. 접속자마다 이 파일이 따로 돌아서 서버 공용 창고에 둬요
_UI = data.__dict__.setdefault("_UI_BUSY", {"run": {}, "wait": 0})
sys.setswitchinterval(0.001)      # 뒤 계산이 도는 동안에도 화면 쪽이 0.001초마다 차례를 받아요(기본 0.005초)


def ui_now(within: float = 30) -> bool:
    t = time.time()
    return any(t - x < within for x in list(_UI["run"].values()))


_SLOW = data.__dict__.setdefault("_SLOW_LOG", [])       # 화면이 1초 넘게 멈춘 자리(내 계좌 › 보안 패널에서 봐요)


def _slow_watch(rid: int, tid: int) -> None:
    """화면 그리기가 1.5초를 넘기면 어느 함수에서 기다리는지 0.5초마다 적어 둬요(함수 이름·줄 번호만)."""
    def work():
        time.sleep(1.5)
        t0, seen = _UI["run"].get(rid), {}
        while rid in _UI["run"] and time.time() - (t0 or 0) < 90:
            f, path = sys._current_frames().get(tid), []
            while f is not None:
                p = f.f_code.co_filename
                if "/very/" in p or "/mount/src/" in p or len(path) < 2:
                    path.append(f"{os.path.basename(p)}:{f.f_lineno} {f.f_code.co_name}")
                f = f.f_back
            k = " < ".join(path[:7])
            seen[k] = seen.get(k, 0) + 0.5
            time.sleep(0.5)
        if seen:
            _SLOW.append((data.now_kst().strftime("%H:%M:%S"), round(time.time() - (t0 or 0), 1),
                          sorted(seen.items(), key=lambda kv: -kv[1])[:8]))
            del _SLOW[:-25]
    threading.Thread(target=work, daemon=True).start()


class ui_busy:
    """화면을 그리는 동안 표시해 두면, 뒤에서 전 종목을 받는 일꾼들이 잠깐 비켜 줘요(파이썬은 한 번에 한 일만 해서
    뒤 작업이 바쁘면 탭 화면이 몇 초씩 늦게 떴어요)."""
    def __enter__(self):
        _UI["run"][id(self)] = time.time()
        _slow_watch(id(self), threading.get_ident())
        return self

    def __exit__(self, *a):
        _UI["run"].pop(id(self), None)


def ui_yield(max_wait: float = 6.0) -> None:
    """뒤 작업용: 누군가 화면을 그리는 중이면 끝날 때까지(최대 max_wait초) 잠깐 쉬어요."""
    t = time.time()
    while ui_now() and time.time() - t < max_wait:
        time.sleep(0.05)


def be_nice() -> None:
    """이 스레드(뒤 계산)를 '양보하는 일꾼'으로: 누가 화면을 그리는 동안엔 계산 도중에도 힘의 10%만 써요.
    화면이 이 계산 결과를 기다리는 중이면(wait) 양보하지 않고 끝까지 달려요."""
    last = [time.perf_counter()]

    def prof(frame, event, arg):
        n = time.perf_counter()
        if n - last[0] > 0.004:
            if _UI["run"] and _UI["wait"] <= 0 and ui_now(2.5):      # 그보다 오래 걸리면 화면이 이 계산을 기다리는 중일 수 있어요
                time.sleep(0.035)
            last[0] = time.perf_counter()
    sys.setprofile(prof)


def _swr_seed(key, make):
    """⚡ swr 창고가 비어 있으면 빠른 시작 묶음 값으로 먼저 채워요(오래된 값 → swr이 뒤에서 새로 받아요)."""
    store = _bg_store()
    if key in store["items"]:
        return
    box = warm_get()
    if not box:
        return
    try:
        value = make(box)
    except Exception:  # noqa: BLE001
        return
    if value is not None and len(value):
        with store["lock"]:
            store["items"].setdefault(key, {"value": value, "t": box["t"], "busy": False})


def swr(key, ttl: int, loader, spinner: str | None = None, first_wait: bool = True, empty=None):
    """key의 데이터를 돌려줘요. ttl초가 지났으면 지난 값을 먼저 주고 뒤에서 loader()로 새로 받아요.
    first_wait=False면 처음에도 기다리지 않고 empty를 준 뒤 뒤에서 받아요(없어도 화면이 되는 데이터용)."""
    store = _bg_store()
    with store["lock"]:
        if key not in store["items"] and isinstance(key, tuple):
            # (메모리) 종목 구성이 바뀔 때마다 새 키가 생겨 옛 데이터가 쌓였어요 → 같은 종류는 최근 2개만 남겨요
            same = [k for k, v in store["items"].items() if isinstance(k, tuple) and k[0] == key[0] and not v["busy"]]
            for k in sorted(same, key=lambda k: store["items"][k]["t"])[:-1]:
                store["items"].pop(k, None)
        item = store["items"].setdefault(key, {"value": None, "t": 0.0, "busy": False})
        has_value = item["value"] is not None
        need = (not has_value) or time.time() - item["t"] >= ttl
        start_bg = need and not item["busy"] and (has_value or not first_wait)
        if start_bg and (rss_mb() > MEM_STOP or booting()):   # 메모리가 빠듯하거나 막 켜졌으면 새로 받기는 다음으로
            start_bg = False
        if start_bg:
            item["busy"] = True

    def work():
        try:
            item.update(value=loader(), t=time.time())
        except Exception:   # 네트워크 오류: 지난 값을 두고 1분 뒤 다시
            item["t"] = time.time() - ttl + 60
        finally:
            item["busy"] = False

    if start_bg:
        threading.Thread(target=work, daemon=True).start()
    if has_value:
        return item["value"]
    if not first_wait:
        return empty
    with st.spinner(spinner or "데이터를 불러오는 중이에요."):
        with store["lock"]:
            mine = not item["busy"]
            if mine:
                item["busy"] = True
        if mine:
            try:
                item.update(value=loader(), t=time.time())
            finally:
                item["busy"] = False
        else:                       # 다른 사람이 이미 받는 중이면 끝날 때까지 기다려요
            while item["busy"] and item["value"] is None:
                time.sleep(0.3)
            if item["value"] is None:
                item.update(value=loader(), t=time.time())
    return item["value"]


def swr_clear(*prefixes: str):
    store = _bg_store()
    with store["lock"]:
        for k in [k for k in store["items"] if isinstance(k, tuple) and k[0] in prefixes]:
            store["items"].pop(k, None)


CORE_CAP = 3000e8          # 처음 화면: 시가총액 3,000억 이상
CORE_N = 500               # 최대 500종목(공부 자료 종목 먼저)
HIST_TTL = 1800


@st.cache_resource
def _hist_store() -> dict:
    """(속도) 일봉을 종목마다 따로 기억해요. 종목 구성이 바뀌어도 새로 들어온 종목만 받아요."""
    return {"data": {}, "t": {}, "light": {}, "lock": threading.Lock(),
            "bg": {"running": False, "queue": set(), "total": 0, "done": 0},
            "lbg": {"running": False, "queue": set(), "total": 0, "done": 0}}


def _hist_put(got: dict):
    S = _hist_store()
    now = time.time()
    with S["lock"]:
        for c, res in got.items():
            ok = res is not None and res[1] is not None and not res[1].empty
            if ok or c not in S["data"]:
                S["data"][c] = res
            S["t"][c] = now if ok else now - HIST_TTL + 120      # 못 받았으면 2분 뒤 다시


LIGHT_TTL = 3600


def _light_put(got: dict):
    """(메모리) 화면에 안 나오는 작은 종목은 일봉 표 대신 최근 260일 고가·종가만 가볍게 기억해요."""
    S = _hist_store()
    now = time.time()
    with S["lock"]:
        for c, res in got.items():
            df = res[1] if res else None
            if df is not None and not df.empty:
                S["light"][c] = (pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype="float32")[-260:], now)
            elif c not in S["light"]:
                S["light"][c] = (None, now - LIGHT_TTL + 300)


def _light_bg(codes):
    S = _hist_store()
    with S["lock"]:
        new = set(codes) - S["lbg"]["queue"]
        S["lbg"]["queue"].update(new)
        S["lbg"]["total"] += len(new)
        if S["lbg"]["running"] or not S["lbg"]["queue"]:
            return
        S["lbg"]["running"] = True

    def run():
        try:
            while True:
                with S["lock"]:
                    batch = list(S["lbg"]["queue"])[:100]
                    S["lbg"]["queue"].difference_update(batch)
                if not batch:
                    break
                _light_put(data.fetch_histories(batch, workers=4))
                with S["lock"]:
                    S["lbg"]["done"] += len(batch)
                trim_maybe(20)
                time.sleep(0.5)
        finally:
            with S["lock"]:
                S["lbg"]["running"] = False
                if not S["lbg"]["queue"]:
                    S["lbg"].update(total=0, done=0)
    threading.Thread(target=run, daemon=True).start()


def get_light(codes) -> dict:
    """작은 종목의 최근 260일 고가. 🏁 전 종목 창고에 있으면 거기서 바로 꺼내고(따로 안 받아요), 없는 종목만 받아요."""
    S = _hist_store()
    now = time.time()
    born = S.setdefault("born", now)
    try:
        arrs = _scan_store()["arr"]
    except NameError:
        arrs = {}
    from_scan = {c: arrs[c][2][-260:] for c in codes if c in arrs}
    codes = [c for c in codes if c not in from_scan]
    if from_scan:                                  # 창고에 있는 종목은 예전 가벼운 기록을 지워요(같은 걸 두 번 들고 있지 않게)
        with S["lock"]:
            for c in from_scan:
                S["light"].pop(c, None)
    need = [c for c in codes if c not in S["light"] or now - S["light"][c][1] > LIGHT_TTL]
    if need and now - born > 45 and rss_mb() < MEM_SOFT:   # (메모리) 켜진 직후·메모리 빠듯할 땐 작은 종목은 나중에
        _light_bg(need)
    return {**from_scan, **{c: S["light"][c][0] for c in codes if c in S["light"] and S["light"][c][0] is not None}}


def _hist_drop(keep: set):
    """(메모리) 화면에서 빠진 종목의 일봉 표는 비워요(다시 보이면 새로 받아요)."""
    S = _hist_store()
    with S["lock"]:
        for c in [c for c in S["data"] if c not in keep]:
            S["data"].pop(c, None)
            S["t"].pop(c, None)


def _hist_bg(codes):
    """뒤에서 천천히 받기(화면을 막지 않아요). 한 번에 하나의 작업만 돌아요."""
    S = _hist_store()
    with S["lock"]:
        new = set(codes) - S["bg"]["queue"]
        S["bg"]["queue"].update(new)
        S["bg"]["total"] += len(new)
        if S["bg"]["running"] or not S["bg"]["queue"]:
            return
        S["bg"]["running"] = True

    def run():
        try:
            while True:
                with S["lock"]:
                    batch = list(S["bg"]["queue"])[:150]
                    S["bg"]["queue"].difference_update(batch)
                if not batch:
                    break
                _hist_put(data.fetch_histories(batch, workers=6))
                with S["lock"]:
                    S["bg"]["done"] += len(batch)
                trim_maybe(20)
                time.sleep(0.3)
        finally:
            with S["lock"]:
                S["bg"]["running"] = False
                if not S["bg"]["queue"]:
                    S["bg"].update(total=0, done=0)
    threading.Thread(target=run, daemon=True).start()


def get_histories(codes, wait: bool = True, label: str = "") -> dict:
    """codes의 일봉. 처음 보는 종목은 wait=True면 받아서 보여주고, 오래된 종목은 뒤에서 새로 받아요."""
    S = _hist_store()
    now = time.time()
    missing = [c for c in codes if c not in S["data"]]
    if missing:
        # ⚡ 서버가 막 켜졌으면 아침에 받아 둔 묶음에서 먼저 꺼내요(오래된 값으로 표시 → 뒤에서 새로 받아 바꿔 끼움)
        box = warm_get(20.0 if wait else 0.0)
        if box:
            got = {c: box["hist"].pop(c) for c in missing if c in box["hist"]}
            if got:
                with S["lock"]:
                    for c, res in got.items():
                        if c not in S["data"]:
                            S["data"][c] = res
                            S["t"][c] = box["t"]
                missing = [c for c in missing if c not in S["data"]]
    elif not booting(180):
        _wb = _warm_pack()
        if _wb["hist"] or _wb.get("monthly"):           # (메모리) 켜지고 3분 지나도 안 쓴 묶음 일봉·월봉은 비워요
            _wb["hist"] = {}
            _wb["monthly"] = {}
    stale = [c for c in codes if c in S["data"] and now - S["t"].get(c, 0) > HIST_TTL]
    if missing and wait:
        with st.spinner(label or f"일봉 {len(missing):,}종목을 불러오는 중이에요(처음 한 번만)."):
            _hist_put(data.fetch_histories(missing, workers=8))
        missing = []
    if (stale or missing) and rss_mb() < MEM_STOP and (missing or not booting()):
        _hist_bg(stale + missing)
    d = S["data"]
    return {c: d[c] for c in codes if c in d}


def _recent_high(hist, quote, days: int) -> bool:
    """최근 days거래일 안에 52주 신고가를 썼는지(오늘 실시간 고가 포함). hist = 일봉 표 또는 고가 배열."""
    if hist is None or len(hist) < 60:
        return False
    if isinstance(hist, np.ndarray):
        h = np.asarray(hist, dtype=float)[-250:]
    else:                                   # 날짜가 있으면 달력 52주(네이버·🏔️ 탭과 같은 기준)
        h = pd.to_numeric(hist["high"], errors="coerce").to_numpy(dtype=float)
        if "date" in hist:
            dd = hist["date"].to_numpy().astype("datetime64[D]")
            h = h[dd >= dd[-1] - np.timedelta64(364, "D")]
        else:
            h = h[-250:]
    hi52 = np.nanmax(h)
    qh = max(float((quote or {}).get("high") or 0), float((quote or {}).get("price") or 0))
    if qh and qh >= hi52 * 0.999:
        return True
    last = len(h) - 1 - int(np.nanargmax(h[::-1]))
    return (len(h) - 1 - last) <= days


def _first_high_ago(hist, lookback: int = 20) -> int | None:
    """최근 lookback거래일 안에서 52주 신고가를 '처음' 쓴 날이 며칠 전인지(없으면 None)."""
    if hist is None or len(hist) < 260:
        return None
    h = pd.to_numeric(hist["high"], errors="coerce").to_numpy(dtype=float)
    prior = (data._rolling_prior_max_cal(hist["date"].to_numpy(), h, 200) if "date" in hist
             else data._rolling_prior_max(h, 250, 200))                    # 직전 달력 52주
    tail = np.arange(len(h) - lookback, len(h))
    hits = [i for i in tail if prior[i] == prior[i] and h[i] > prior[i]]
    return (len(h) - 1 - hits[0]) if hits else None


@st.cache_resource
def _memo_store() -> dict:
    """(속도) app.py는 새로고침마다 처음부터 다시 실행돼서 보통 변수는 사라져요 → 계산 기억은 여기에 둬요."""
    return {"first": {}, "leader": {}}


_DATA_VER = {"v": None}


def set_data_ver(df: pd.DataFrame, interval: int | None):
    """(속도) 이번 새로고침의 데이터 버전 = 새로고침 간격 단위 시각 + 보이는 종목 구성.
    같은 버전 안에서는 탭을 오가거나 버튼을 눌러도 무거운 계산을 다시 하지 않아요(다른 사람 화면과도 같이 써요)."""
    # ⚡ (2026.11.17) 시각이 아니라 '실제 값'으로 버전을 정해요: 시세가 그대로면(장 마감 뒤·주말) 탭 계산을 다시 하지 않아
    #   바로 열려요. 값이 하나라도 바뀌면 새로 계산해요(장중엔 새로고침마다). 그래도 5분마다 한 번은 새로 계산해요.
    try:
        cols = [c for c in ("code", "price", "change", "volume", "source", "high52") if c in df.columns]
        comp = int(pd.util.hash_pandas_object(df[cols], index=False).sum())
    except Exception:  # noqa: BLE001
        comp = hash((len(df), int(time.time() // max(20, int(interval or 60)))))
    _TL.ver = _DATA_VER["v"] = (int(time.time() // 300), len(df), comp)


def quotes_sig(q: dict | None) -> int:
    """시세 묶음의 지문(값이 같으면 같은 수) — 탭 계산을 다시 할지 정할 때 써요."""
    if not q:
        return 0
    try:
        return hash(tuple(sorted((k, v.get("price"), v.get("high"), v.get("low")) for k, v in q.items())))
    except Exception:  # noqa: BLE001
        return hash(len(q))


_TL = threading.local()          # 이 실행(화면 조각·일꾼)이 쓰는 데이터 버전 — 접속자마다 달라서 전역 하나로 두면 서로 계산을 버렸어요
_MEMO_BUSY: set = _memo_store().setdefault("tab_busy", set())
_MEMO_LOCKS: dict = _memo_store().setdefault("tab_locks", {})
STALE_OK = 900.0                 # 화면용 계산은 이만큼(초) 지난 값까지 바로 보여주고 뒤에서 새로 계산해요
# 매수 판정에 바로 쓰는 계산은 절대 지난 값을 안 써요(늘 지금 화면의 시세로 계산)
MEMO_STRICT = ("ia_buy", "scout_res", "scout_cands", "early_buys", "leading_report", "leading_groups", "breadth60")


def tab_memo(name: str, key, fn, stale: float | None = None):
    """같은 데이터 버전 + 같은 key면 지난 계산을 그대로 돌려줘요. 이름마다 최근 2개만 기억(메모리 작게).
    ⚡ 시세만 새로 바뀐 경우(key 같음)엔 stale초 안의 지난 계산을 바로 주고 새 계산은 뒤에서 해요 → 탭이 기다리지 않아요."""
    store = _memo_store().setdefault("tab2", {})
    ver = getattr(_TL, "ver", None) or _DATA_VER["v"]
    k = (ver, key)
    rows = store.get(name) or []
    for r in rows:
        if r[0] == k:
            return r[1]
    lim = 0.0 if name.startswith(MEMO_STRICT) else (STALE_OK if stale is None else stale)
    if getattr(_TL, "warm", False):                 # 미리 계산하는 일꾼: 새로 계산하되, 과거 매매 시험(20분짜리)은 10분에 한 번만
        r = next((r for r in rows if r[0][1] == key and stale and time.time() - r[2] < stale / 2), None)
        if r is not None:
            return r[1]
        lim = 0.0

    def calc():
        # 같은 계산을 화면과 일꾼이 동시에 하면 둘 다 두 배로 느려져요 → 먼저 시작한 쪽이 끝나면 그 값을 같이 써요
        lk, t_w = _MEMO_LOCKS.setdefault(name, threading.RLock()), time.time()
        got = lk.acquire(blocking=False)
        if not got:
            front = not getattr(_TL, "warm", False)
            _UI["wait"] += front
            try:
                while not (got := lk.acquire(timeout=0.2)) and time.time() - t_w < 40:
                    if front:
                        st.session_state.get("_tab_ver")      # 기다리는 동안 다른 탭을 누르면 바로 넘어가게(여기서 멈춤 신호를 확인해요)
            finally:
                _UI["wait"] -= front
        try:
            for r in store.get(name) or []:
                if r[0] == k:
                    return r[1]
            return calc_now()
        finally:
            if got:
                lk.release()

    def calc_now():
        t1 = time.time()
        val = fn()
        _perf("계산 " + name, t1)
        store[name] = [(k, val, time.time())] + [r for r in (store.get(name) or []) if r[0] != k][:1]
        return val
    old = max((r for r in rows if r[0][1] == key and time.time() - r[2] < lim), key=lambda r: r[2], default=None)
    if old is None:
        if getattr(_TL, "warm", False) or getattr(_TL, "helper", False) or not getattr(_TL, "front", False):
            return calc()
        # 화면 쪽 계산은 옆 스레드에서: 계산이 길어도 그동안 다른 탭을 누르면 바로 넘어가요(하던 계산은 끝까지 해서 기억해 둬요)
        box: dict = {}

        def side():
            _TL.ver, _TL.warm, _TL.helper, _TL.old, _TL.late = ver, False, True, 0.0, []
            try:
                box["v"] = calc()
            except Exception as e:  # noqa: BLE001 — 화면 쪽에서 다시 던져요
                box["e"] = e
            box["old"], box["late"] = _TL.old, _TL.late
        th = threading.Thread(target=side, daemon=True)
        th.start()
        while th.is_alive():
            th.join(0.1)
            st.session_state.get("_tab_ver")          # 여기서 '다른 탭 누름'을 확인해요
        _TL.old = max(getattr(_TL, "old", 0.0), box.get("old", 0.0))
        _TL.late = getattr(_TL, "late", []) + box.get("late", [])
        if "e" in box:
            raise box["e"]
        return box["v"]
    _TL.late = getattr(_TL, "late", []) + [name]
    _TL.old = max(getattr(_TL, "old", 0.0), time.time() - old[2])
    if name not in _MEMO_BUSY:
        _MEMO_BUSY.add(name)

        def work():
            _TL.ver, _TL.warm = ver, True
            be_nice()
            try:
                ui_yield()
                calc()
            except Exception as e:  # noqa: BLE001 — 뒤 계산이 실패하면 다음에 앞에서 다시
                _log_tab_err("뒤 계산 " + name, e)
            finally:
                _MEMO_BUSY.discard(name)
        threading.Thread(target=work, daemon=True).start()
    return old[1]


def lead_report(df: pd.DataFrame) -> dict:
    """섹터별 주도섹터 판정 근거(data.leading_report)를 데이터 버전마다 한 번만."""
    return tab_memo(f"leading_report_{len(df)}", (recent_days, min_count), lambda: data.leading_report(df, recent_days, min_count))


def lead_groups(df: pd.DataFrame):
    """주도섹터 [(섹터, 신고가 종목 표)] — lead_report에서 통과한 섹터만, 종목 많은 순."""
    def build():
        rep = lead_report(df)
        out = [(g, x["sub"].sort_values("gap", ascending=False) if "gap" in x["sub"] else x["sub"])
               for g, x in rep.items() if x["ok"]]
        return sorted(out, key=lambda x: (-len(x[1]), x[0]))
    return tab_memo(f"leading_groups_{len(df)}", (recent_days, min_count), build)


def lead_tip(rep: dict, g) -> str:
    """주도섹터 배지에 올릴 근거 한 줄."""
    x = rep.get(g)
    if not x:
        return ""
    s = (f"살아 있는 신고가 {x['n']}개 / 섹터 {x['n_sec']}종목({x['ratio'] * 100:.0f}%)"
         + (f" · RS 중앙값 {x['med_rs']:.0f}" if x["med_rs"] is not None else "")
         + (f" · 대장 {x['leader']}" if x["leader"] else ""))
    return s + ("" if x["ok"] else " · 탈락: " + " / ".join(x["why"]))


def mark_sector_first(df: pd.DataFrame, histories: dict) -> pd.DataFrame:
    """깡토: 변동성 장에선 섹터에서 '가장 먼저' 신고가를 쓴 종목을 우선 본다 → sector_first 표시."""
    if df.empty or "days_since_high" not in df:
        return df
    _FIRST_MEMO = _memo_store()["first"]
    recent = df[pd.to_numeric(df["days_since_high"], errors="coerce") <= 20]
    ago = {}
    for c in recent["code"]:
        res = histories.get(c)
        if res and res[1] is not None:
            m = _FIRST_MEMO.get(c)                 # (속도) 일봉이 그대로면 지난 계산을 다시 써요
            if m is not None and m[0] is res[1]:
                a = m[1]
            else:
                a = _first_high_ago(res[1])
                _FIRST_MEMO[c] = (res[1], a)
            if a is not None:
                ago[c] = a
    for c in [c for c in _FIRST_MEMO if c not in histories]:      # (메모리) 화면에서 빠진 종목은 정리
        _FIRST_MEMO.pop(c, None)
    df = df.assign(nh_first_ago=df["code"].map(ago), sector_first=False)
    sub = df[df["nh_first_ago"].notna()]
    for _, g in sub.groupby("group"):
        if len(g) >= 2:
            df.loc[g["nh_first_ago"].idxmax(), "sector_first"] = True
    return df


def core_view(quotes: dict, shares: dict) -> tuple[set, set, dict]:
    """주요 500(시총 3,000억↑, 공부 자료 종목 먼저) + 시총이 작아도 최근 신고가 종목."""
    board_kr = [x["code"] for x in STOCKS if data.is_kr(x["code"])]
    all_kr = board_kr + list(EXTRA_CODES)

    def cap(c):
        q, n = quotes.get(c) or {}, shares.get(c)
        return (q.get("price") or 0) * (n or 0)
    caps = {c: cap(c) for c in all_kr}
    known = sum(1 for v in caps.values() if v)
    if known < 100:                                   # 시가총액을 아직 못 받았으면 공부 자료 종목으로
        core = set(board_kr)
    else:
        b = sorted([c for c in board_kr if caps[c] >= CORE_CAP], key=lambda c: -caps[c])
        e = sorted([c for c in EXTRA_CODES if caps[c] >= CORE_CAP], key=lambda c: -caps[c])
        core = set((b + e)[:CORE_N])
    rest = [c for c in all_kr if c not in core]
    _scan_bg(tuple(sorted(set(all_kr))))              # 🏁 전 종목 창고를 채우면 작은 종목 고가도 거기서 꺼내 써요
    light = get_light(rest)                           # 작은 종목은 뒤에서, 고가만 가볍게
    small_hi = {c for c, hs in light.items() if _recent_high(hs, quotes.get(c), max(5, recent_days))}
    S = _hist_store()["lbg"]
    return core, small_hi, {"rest": len(rest), "loaded": len(light), "bg": dict(S)}


def load_histories(codes: tuple[str, ...]):
    return swr(("hist_kr", codes), 1800, lambda: data.fetch_histories(codes),
               "2년치 일봉을 불러오는 중이에요. 처음 한 번만 몇 초 걸려요.")


# (주의) app.py 변수는 새로고침마다 0으로 돌아가서 '2분 뒤 다시' 같은 간격이 지켜지지 않았어요 → 서버에 기억
_UNI_RETRY = _memo_store().setdefault("uni_retry", {"t": 0.0})


def _uni_seed() -> None:
    """⚡ 전 종목 목록을 아침 묶음 값으로 먼저 채우고(바로 보이게), 10분 뒤 뒤에서 오늘 목록으로 새로 받아요(신규상장 반영)."""
    store = _bg_store()
    if ("krx_universe", "v2") in store["items"]:
        return
    sp = _scan_pack()
    if not sp["ready"].wait(0.0 if not booting(20) else 8.0) or not sp.get("uni"):
        return
    with store["lock"]:
        uni = [u for u in sp["uni"] if not str(u.get("name", "")).endswith("클래스")]     # 상장 공모펀드(…X클래스)는 주식이 아니라 빼요
        store["items"].setdefault(("krx_universe", "v2"), {"value": uni, "t": time.time() - 86400 + 600, "busy": False})


def load_universe() -> list[dict]:
    """전체 종목 목록(하루 기억). 못 받았으면(빈 목록) 하루 동안 비워 두지 않고 2분마다 다시 시도해요."""
    _uni_seed()
    val = swr(("krx_universe", "v2"), 86400, data.fetch_krx_universe, "코스피·코스닥 전체 종목 목록을 불러오는 중이에요.")
    if not val and time.time() - _UNI_RETRY["t"] > 120:
        _UNI_RETRY["t"] = time.time()
        swr_clear("krx_universe")
    return val or []


def load_industry_map(codes: tuple[str, ...]) -> tuple[dict, dict]:
    """전 종목 공식 업종(하루 기억). 목록과 따로 받아서, 목록을 예전에 받아 뒀어도 업종은 새로 채워져요."""
    store = _bg_store()
    if ("industry_map", "v2") not in store["items"]:          # ⚡ 아침 전 종목 묶음의 업종으로 먼저(뒤에서 오늘 값으로 새로)
        sp = _scan_pack()
        ind = (sp.get("meta") or {}).get("ind") if sp["ready"].is_set() else None
        if ind:
            with store["lock"]:
                store["items"].setdefault(("industry_map", "v2"), {"value": (ind, (sp.get("meta") or {}).get("ind_diag") or {}),
                                                                   "t": time.time() - 86400 + 1800, "busy": False})
    got = swr(("industry_map", "v2"), 86400, lambda: data.fetch_industry_map(codes),
              "전 종목의 업종(네이버 업종 · WICS)을 확인하는 중이에요. 처음 한 번 10~30초 걸려요.")
    if not got or not got[0]:
        if time.time() - _UNI_RETRY.get("ind", 0) > 180:          # 못 받았으면 3분 뒤 다시
            _UNI_RETRY["ind"] = time.time()
            swr_clear("industry_map")
        return {}, (got[1] if got else {})
    return got


def load_themes() -> dict:
    """네이버 테마(하루 기억, 기다리지 않음 — 받는 동안은 테마 태그만 잠깐 비어 있어요)."""
    store = _bg_store()
    if ("naver_themes",) not in store["items"]:               # ⚡ 아침 전 종목 묶음에 든 테마로 먼저(30분 뒤 뒤에서 오늘 값으로)
        sp = _scan_pack()
        th = (sp.get("meta") or {}).get("themes") if sp["ready"].is_set() else None
        if th:
            with store["lock"]:
                store["items"].setdefault(("naver_themes",), {"value": th, "t": time.time() - 86400 + 1800, "busy": False})

    def fetch():
        got = data.fetch_theme_map()
        if not got:                                           # 빈 응답을 하루 동안 기억하지 않게(1분 뒤 다시)
            raise ValueError("테마 목록이 비었어요")
        return got
    return swr(("naver_themes",), 86400, fetch, first_wait=False, empty={}) or {}


def load_histories_extra(codes: tuple[str, ...]):
    """보드 밖 코스피·코스닥 종목 일봉(따로 기억해서 보드 종목은 다시 받지 않아요)."""
    return swr(("hist_all", codes), 1800, lambda: data.fetch_histories(codes, workers=16),
               f"코스피·코스닥 전체 {len(codes):,}종목의 일봉을 받는 중이에요. 처음 한 번은 1~3분 걸려요.")


def load_histories_overseas(codes: tuple[str, ...]):
    return swr(("hist_os", codes), 900, lambda: data.fetch_histories(codes), "해외 종목 일봉을 불러오는 중이에요.")


_OFF52_SEEDED: dict = {}


def _off52_seed() -> None:
    """⚡ 네이버 공식 52주 값을 빠른 시작 묶음(보드 종목 warm.npz + 전 종목 scan.npz)으로 미리 채워요(한 번씩)."""
    if not _OFF52_SEEDED.get("warm"):
        box = warm_get(wait=0.0)
        if box and box.get("h52"):
            per_code_seed("off52", box["h52"], box["t"])
            _OFF52_SEEDED["warm"] = True
    if not _OFF52_SEEDED.get("scan"):
        sp = _scan_pack()
        if sp["ready"].is_set():
            if sp.get("h52"):
                per_code_seed("off52", sp["h52"], sp["t"])
            _OFF52_SEEDED["scan"] = True


def load_official_52w(codes: tuple[str, ...]) -> dict:
    """네이버 공식 52주 최고·최저. 일봉으로 계산한 값과 대조해서 다르면 공식값으로 고쳐요.
    ⚡ (2026.11.18) 예전엔 종목 구성(코드 묶음)이 조금만 바뀌어도 전 종목을 처음부터 다시 받으며 기다렸어요(수백~2천여 종목).
    이제 종목별로 기억해서 ① 아침 묶음 값을 바로 쓰고 ② 처음 보는 종목만 기다려서 받고 ③ 10분 지난 값은 뒤에서 새로 받아요.
    장중에 새로 쓴 고가는 예전처럼 실시간 시세가 우선이고, 공식값은 일봉에 같은 값이 있을 때만 써요(정확도 그대로)."""
    _off52_seed()
    return per_code_swr("off52", codes, 600, data.fetch_official_52w, wait_miss=True,
                        spinner="네이버 공식 52주 최고·최저가와 대조하는 중이에요 — 처음 보는 {n}종목만 받아요.")


@st.cache_resource
def _monthly_store():
    return {"lock": threading.Lock(), "items": {}, "busy": False}


def _slim_monthly(df_):
    """(메모리) 월봉은 역대 최고가 계산에 날짜·고가만 써요 → 두 열만 float32로."""
    if df_ is None or df_.empty or "high" not in df_:
        return None
    return pd.DataFrame({"date": pd.to_datetime(df_["date"]).values,
                         "high": pd.to_numeric(df_["high"], errors="coerce").astype("float32").values})


def load_monthlies(codes: tuple[str, ...], trim: bool = True):
    """역대 최고가 계산용 월봉(종목별로 6시간 기억).
    예전엔 종목 구성이 조금만 바뀌어도(작은 신고가 종목 추가 등) 600종목 월봉을 처음부터 다시 받아서,
    그동안 '역사적 신고가'가 비고 서버도 바빴어요 → 이제 없는 종목·오래된 종목만 뒤에서 더 받아요."""
    ms = _monthly_store()
    now = time.time()
    box = warm_get(0.0) if any(c not in ms["items"] for c in codes) else None
    with ms["lock"]:
        items = ms["items"]
        if box and box.get("monthly"):                     # ⚡ 아침에 받아 둔 월봉으로 먼저 채워요
            for c in codes:
                if c not in items and c in box["monthly"]:
                    m = box["monthly"].pop(c)
                    items[c] = (box["t"], m) if m is not None else (box["t"] - 21600 + 1800, None)
        have = {c: items[c][1] for c in codes if c in items}
        need = tuple(c for c in codes if c not in items or now - items[c][0] > 21600)
        start = bool(need) and not ms["busy"] and rss_mb() <= MEM_STOP and not booting()
        if start:
            ms["busy"] = True
        if trim and len(items) > max(1500, len(codes) * 2):  # (메모리) 오래 안 본 종목은 정리(후보 탭처럼 일부만 볼 땐 안 지워요)
            keep = set(codes)
            for c in sorted((c for c in items if c not in keep), key=lambda c: items[c][0])[: len(items) - len(codes)]:
                items.pop(c, None)

    def work():
        try:
            for i in range(0, len(need), 120):                   # 120종목씩 나눠 받아서 받은 만큼 바로 쓰게
                part = need[i:i + 120]
                ui_yield()
                got = data.fetch_monthlies(part)
                t = time.time()
                with ms["lock"]:
                    for c in part:
                        df_ = _slim_monthly(got.get(c))
                        if df_ is not None:
                            ms["items"][c] = (t, df_)
                        elif c not in ms["items"]:
                            ms["items"][c] = (t - 21600 + 1800, None)   # 못 받은 종목은 30분 뒤 다시
        except Exception:
            pass
        finally:
            ms["busy"] = False

    if start:
        threading.Thread(target=work, daemon=True).start()
    return {c: v for c, v in have.items() if v is not None}


@st.cache_resource
def _shares_store():
    return {"t": 0.0, "t_retry": 0.0, "data": {}, "kr": {}, "os": {}, "fails": {}}


def _shares_fetch(store: dict, kr_t: tuple, os_t: tuple, full: bool, now: float):
    kr, kr_diag = data.fetch_kr_shares(kr_t) if kr_t else ({}, {})
    os_, os_diag = data.fetch_overseas_shares(os_t) if os_t else ({}, {})
    got = {**kr, **os_}
    if full:
        store["fails"] = {}
    for c in kr_t + os_t:
        if c not in got:
            store["fails"][c] = store["fails"].get(c, 0) + 1
    store["data"] = {**store["data"], **got}
    if kr_t:
        store["kr"] = kr_diag
    if os_t:
        store["os"] = os_diag
    store["t_retry"] = now
    if full:
        store["t"] = now if len(kr) >= 0.8 * max(1, len(kr_t)) else now - 43200 + 600


def load_shares() -> dict:
    """상장주식수: 12시간마다 전체를 다시 받고, 빠진 종목은 10분마다 그것만 다시 시도해요(종목당 3번까지).
    (속도 2026.11.13) 이미 가진 값이 있으면(빠른 시작 묶음 포함) 화면을 막지 않고 뒤에서 새로 받아요.
    상장주식수는 증자·감자 때만 바뀌어서 몇 시간 묵은 값으로 먼저 그려도 시가총액이 거의 같아요."""
    store = _shares_store()
    store.setdefault("fails", {})
    store.setdefault("t_retry", 0.0)
    store.setdefault("busy", False)
    if not store["data"]:
        box = warm_get()
        if box and box["shares"]:
            store["data"] = dict(box["shares"])
            store["t"] = box["t"]
            store["t_retry"] = time.time()          # 묶음에 없는 종목은 뒤에서 곧 따로 받아요
    if EXTRA_CODES and not store.get("scan_seeded"):
        sp = _scan_pack()                           # ⚡ 전 종목 묶음의 상장주식수(아침 값)로 보드 밖 종목 시가총액을 바로 채워요
        sh = (sp.get("meta") or {}).get("shares") if sp["ready"].wait(0.0 if store["data"] else 8.0) else None
        if sh:
            store["data"] = {**{c: int(v) for c, v in sh.items() if v}, **store["data"]}
            store["scan_seeded"] = True
            if not store["t"]:
                store["t"] = float(sp.get("t") or time.time())
    now = time.time()
    full = now - store["t"] >= 43200
    missing = [c for c in ALL_CODES + EXTRA_CODES if c not in store["data"] and store["fails"].get(c, 0) < 3]
    big_new = len(missing) > 200 and now - store.get("t_big", 0.0) >= 120     # 전체 종목을 막 켰을 때는 바로 받기
    if not full and not (missing and (now - store["t_retry"] >= 600 or big_new)):
        return store
    if store["busy"]:
        return store
    if big_new:
        store["t_big"] = now
    kr_t = KR_CODES + EXTRA_CODES if full else tuple(c for c in missing if data.is_kr(c))
    os_t = OS_CODES if full else tuple(c for c in missing if not data.is_kr(c))
    have = len(store["data"]) >= 0.5 * max(1, len(ALL_CODES))
    if have:
        if rss_mb() >= MEM_STOP or booting():   # 메모리가 빠듯하거나 막 켜졌으면 가진 값으로 그리고 다음에
            return store
        store["busy"] = True

        def work():
            try:
                _shares_fetch(store, kr_t, os_t, full, now)
            except Exception:  # noqa: BLE001
                store["t_retry"] = time.time()
            finally:
                store["busy"] = False
        threading.Thread(target=work, daemon=True).start()
        return store
    with st.spinner("시가총액 계산용 상장주식수를 불러오는 중이에요."):
        _shares_fetch(store, kr_t, os_t, full, now)
    return store


def load_fx():
    return swr(("fx",), 3600, data.fetch_fx, "환율을 불러오는 중이에요.")


def load_indexes():
    """지수·환율·유가 일봉(2분마다 새로).
    🔒 60일선 판정이 걸린 값이라: ① 코스피 일봉이 한 세션 넘게 묵었으면 뒤로 미루지 않고 바로 다시 받고(5분에 한 번),
    ② 오늘 봉의 종가는 화면 맨 위와 같은 실시간 지수로 맞춰요(두 숫자가 어긋나지 않게)."""
    v = swr(("indexes",), 120, data.fetch_index_histories, "지수·환율·유가를 불러오는 중이에요.")
    if data.MOCK:
        return v
    if index_stale(v) and time.time() - _IDX_TRY["t"] > 300:
        _IDX_TRY["t"] = time.time()
        try:
            got = data.fetch_index_histories()
            if len(got.get("KOSPI", (data.empty_frame(), None))[0]):
                with _bg_store()["lock"]:
                    _bg_store()["items"][("indexes",)] = {"value": got, "t": time.time(), "busy": False}
                v = got
        except Exception:  # noqa: BLE001 — 못 받으면 지난 값 + 화면에 '기준일' 경고
            pass
    try:
        ov, out = load_overview(), dict(v)
        for nm, sym in data.MARKETS.items():
            d, err = out.get(sym, (None, None))
            o = ov.get(nm) or {}
            last, t = o.get("last"), str(o.get("time") or "")
            day = pd.Timestamp(t[:8] if re.fullmatch(r"\d{12,14}", t) else t[:10]) if t else None
            if d is None or not len(d) or not last or day is None or pd.Timestamp(d["date"].iloc[-1]).normalize() != day:
                continue
            if abs(last / float(d["close"].iloc[-1]) - 1) > 0.12:          # 말이 안 되는 차이면 건드리지 않아요
                continue
            d = d.copy()
            i = d.index[-1]
            d.loc[i, "close"], d.loc[i, "high"], d.loc[i, "low"] = last, max(float(d.loc[i, "high"]), last), min(float(d.loc[i, "low"]), last)
            out[sym] = (d, err)
        return out
    except Exception:  # noqa: BLE001
        return v


_IDX_TRY = _memo_store().setdefault("idx_try", {"t": 0.0})


def index_stale(v: dict | None) -> str:
    """코스피·코스닥 일봉이 바로 전 세션보다 오래됐으면 그 날짜('12/21'), 괜찮으면 ''. (오늘이 공휴일이어도 하루는 봐줘요)"""
    try:
        need = np.busday_offset(data.last_session_day(), -1, roll="backward")
        old = [np.datetime64(pd.Timestamp((v or {})[s_][0]["date"].iloc[-1]).date(), "D") for s_ in data.MARKETS.values()]
        return f"{pd.Timestamp(min(old)):%m/%d}" if min(old) < need else ""
    except Exception:  # noqa: BLE001
        return "확인 안 됨"


@st.cache_data(ttl=30, show_spinner=False)
def load_overview():
    return data.fetch_market_overview()


def load_flows():
    overview = load_overview()
    return swr(("flows",), 300, lambda: data.fetch_investor_flows(overview), "투자자별 순매수를 불러오는 중이에요.")


def load_trends(codes: tuple[str, ...]) -> dict:
    """종목별 수급. data 쪽에서 종목마다 10분씩 기억해서 자동 새로고침 때는 거의 바로 나와요."""
    with st.spinner("종목별 개인·외국인·기관 수급을 불러오는 중이에요."):
        return data.fetch_stock_trends(codes)


def price_chart(chart: pd.DataFrame, colors: list[str], height: int = 260):
    """y축을 0부터 시작하지 않는 선 차트(주가·지수용)."""
    d = chart.copy()
    d.index.name = "날짜"
    long = d.reset_index().melt("날짜", var_name="구분", value_name="값").dropna()
    c = (
        alt.Chart(long)
        .mark_line(strokeWidth=1.7)
        .encode(
            x=alt.X("날짜:T", title=None, axis=alt.Axis(format="%y.%m", labelAngle=0, grid=False)),
            y=alt.Y("값:Q", title=None, scale=alt.Scale(zero=False)),
            color=alt.Color("구분:N", scale=alt.Scale(domain=list(chart.columns), range=colors),
                            legend=alt.Legend(orient="bottom", title=None)),
            tooltip=[alt.Tooltip("날짜:T", format="%Y-%m-%d"), alt.Tooltip("구분:N"),
                     alt.Tooltip("값:Q", format=",.2f")],
        )
        .properties(height=height, width="container")
    )
    st.altair_chart(c)


@st.cache_data(ttl=10, show_spinner=False, max_entries=20)
def load_quotes(codes: tuple[str, ...]):
    return data.fetch_quotes(codes)


NH_FILTERS = {
    "전체": None,
    "일봉 52주 신고가(오늘)": "nh52_d", "주봉 52주 신고가(이번 주)": "nh52_w", "월봉 52주 신고가(이번 달)": "nh52_m",
    "일봉 역대 신고가(오늘)": "ath_d", "주봉 역대 신고가(이번 주)": "ath_w", "월봉 역대 신고가(이번 달)": "ath_m",
}

# ─────────────────────────── 사이드바 ───────────────────────────
MARKETS = {"한국": "KR", "미국": "US", "기타": "OTHER"}
# 산업을 큰 묶음으로 나눠 칸으로 보여줘요. 여기 없는 산업은 '기타'로 가요.
SECTOR_CATS = [
    ("반도체 · IT", ["반도체", "글로벌 반도체", "AI·IT", "AI 인프라(해외)", "AI 소프트웨어(해외)", "OLED", "디스플레이",
                    "IT하드웨어", "소프트웨어·인터넷", "통신", "미디어·엔터·게임", "데이터센터 전력", "우주 데이터센터"]),
    ("에너지 · 산업재", ["2차전지", "전력·에너지", "풍력", "전기·전자장비", "에너지·유틸리티", "조선", "방산·우주항공",
                      "기계", "건설", "산업재", "자동차", "화학", "철강·금속", "종이·포장", "전략광물", "운송·물류", "상업서비스"]),
    ("소비 · 바이오 · 금융", ["화장품", "음식료", "소비재", "소비자 서비스", "유통·무역", "바이오·헬스케어", "금융·지주",
                           "부동산"]),
    ("🆕 신규상장", ["신규상장"]),
    ("기타", ["기타", "기타(리포트 스크린)", "해외 기타", "기타 업종"]),
]
SECTOR_SHORT = {"소프트웨어·인터넷": "SW·인터넷", "미디어·엔터·게임": "엔터·게임", "에너지·유틸리티": "에너지·유틸",
                "전기·전자장비": "전기장비", "방산·우주항공": "방산·우주", "소비자 서비스": "레저·교육",
                "바이오·헬스케어": "바이오·헬스", "기타(리포트 스크린)": "리포트", "AI 인프라(해외)": "AI 인프라", "AI 소프트웨어(해외)": "AI SW",
                "글로벌 반도체": "반도체", "해외 기타": "기타",
                "바이오·헬스케어": "바이오·헬스", "데이터센터 전력": "DC 전력", "우주 데이터센터": "우주 DC"}


def _mkt(code: str) -> str:
    m = data.market_of(code)[0]
    return m if m in ("KR", "US") else "OTHER"


def _sb_head(text: str, right: str = ""):
    st.markdown(f'<div class="sb-head"><span>{text}</span><em>{right}</em></div>', unsafe_allow_html=True)


def _toggle_sector(key: str, sec: str | None):
    cur = list(st.session_state.get(key, []))
    if sec is None:
        cur = []
    elif sec in cur:
        cur.remove(sec)
    else:
        cur.append(sec)
    st.session_state[key] = cur


with st.sidebar:
    st.markdown('<div class="sb-title">보기 설정</div>', unsafe_allow_html=True)

    # ① 시장
    with st.container(border=True, key="sb_box_market"):
        _sb_head("시장")
        market_label = st.segmented_control("시장", list(MARKETS), default="한국", required=True,
                                            key="sb_market2", width="stretch", label_visibility="collapsed") or "한국"
        market = MARKETS[market_label]
        scope_all = False
        scope_core = False
        if market == "KR":
            # (2026.12.30) 처음부터 코스피·코스닥 전 종목. 보드 밖 종목 일봉은 아침 전 종목 묶음(300일)을 그대로 써서 따로 안 받아요
            scope = st.segmented_control("종목 범위", ["전체", "내 보드"], default="전체", required=True,
                                         key="sb_scope4", width="stretch",
                                         format_func=lambda x: {"전체": "전체 종목", "내 보드": "내 보드만"}[x],
                                         help="전체 종목(기본): 코스피·코스닥 모든 종목 + 보드 해외 종목.\n"
                                              "내 보드만: 공부 자료 종목만 따로 보고 싶을 때.")
            scope_all = scope == "전체"
    # 전체 범위: 보드에 없는 상장 종목을 '코스피 전체 / 코스닥 전체' 산업으로 붙여요(세부 분류 = 한국거래소 업종)
    EXTRA_STOCKS = []
    IND_MAP, IND_DIAG = {}, {}
    if scope_all:
        _have = {x["code"] for x in STOCKS}
        _uni = load_universe()
        IND_MAP, IND_DIAG = load_industry_map(tuple(sorted(u["code"] for u in _uni if u["code"] not in _have)))
        for u in _uni:
            if u["code"] not in _have:
                ind = (u.get("industry") or IND_MAP.get(u["code"]) or "").strip()
                EXTRA_STOCKS.append({
                    "sector": data.classify_industry(ind) if ind else "기타 업종",
                    "group": ind or f"{u['market']} 업종 확인 중",
                    "name": u["name"], "code": u["code"],
                    "desc": u.get("product") or (f"{ind} 업종" if ind else ""),
                    "src": f"분류 근거: 공식 업종 '{ind}' (네이버 증권 업종 분류 · 없으면 한국거래소 업종)" if ind else
                           "분류 근거: 업종 정보를 아직 못 받았어요",
                    "tags": [], "notes": []})
    STOCKS_VIEW = STOCKS + EXTRA_STOCKS
    # 네이버 테마(2차전지·원전·방산 등 업종으로 안 나뉘는 흐름)를 '🏷️ 테마' 태그로 붙여요 — 원본 목록은 건드리지 않고 복사본에
    THEMES = load_themes() if scope_all else {}
    TAGS_VIEW = dict(TAGS)
    if THEMES:
        by_code: dict[str, list[str]] = {}
        for tname, codes in THEMES.items():
            tag = f"🏷️ {tname}"
            TAGS_VIEW[tag] = codes
            for c in codes:
                by_code.setdefault(c, []).append(tag)
        STOCKS_VIEW = [dict(x, tags=list(x.get("tags") or []) + by_code[x["code"]]) if x["code"] in by_code else x
                       for x in STOCKS_VIEW]
    EXTRA_CODES = tuple(sorted(x["code"] for x in EXTRA_STOCKS))
    for _x in EXTRA_STOCKS:
        if _x["sector"] not in SECTOR_ORDER:
            SECTOR_ORDER = SECTOR_ORDER + [_x["sector"]]
        if _x["group"] not in GROUP_ORDER:
            GROUP_ORDER = GROUP_ORDER + [_x["group"]]
    with st.sidebar:
        if scope_all and EXTRA_STOCKS:
            n_ind = sum(1 for x in EXTRA_STOCKS if x["sector"] != "기타 업종")
            st.caption(f"보드 {len(STOCKS):,} + 상장 종목 {len(EXTRA_STOCKS):,}개 = {len(STOCKS_VIEW):,}개 · "
                       f"업종 분류 {n_ind:,}/{len(EXTRA_STOCKS):,}"
                       + (" (" + ", ".join(f"{k} {v:,}" for k, v in IND_DIAG.items() if v) + ")" if IND_DIAG else ""))
            if n_ind < len(EXTRA_STOCKS) * 0.5 and st.button("업종 다시 확인하기", key="ind_retry", width="stretch"):
                swr_clear("industry_map")
                st.rerun()
        elif scope_all:
            diag = " · ".join(f"{k} {v}" for k, v in getattr(data, "UNIVERSE_DIAG", {}).items()) or "응답 없음"
            st.warning(f"코스피·코스닥 전체 목록을 아직 못 받았어요({diag}). 지금은 내 보드 종목만 보여요. "
                       "2분마다 자동으로 다시 시도해요.")
            if st.button("전체 목록 다시 받기", key="uni_retry", width="stretch"):
                _UNI_RETRY["t"] = 0.0
                swr_clear("krx_universe")
                st.rerun()
    mkt_stocks = [x for x in STOCKS_VIEW if _mkt(x["code"]) == market]

    # ② 산업 — 묶음별 2칸 격자. 아무것도 안 고르면 그 시장 전체
    sector_choices = [sec for sec in SECTOR_ORDER if any(x["sector"] == sec for x in mkt_stocks)]
    sector_choices += sorted({x["sector"] for x in mkt_stocks} - set(sector_choices))
    sec_count = {sec: sum(x["sector"] == sec for x in mkt_stocks) for sec in sector_choices}
    sel_key = f"sb_sel_{market}"
    st.session_state.setdefault(sel_key, [])
    sectors = [x for x in st.session_state[sel_key] if x in sector_choices]
    with st.container(border=True, key="sb_box_sector"):
        _sb_head("산업", f"{len(sectors)}개 선택" if sectors else "전체")
        st.button(f"전체  {len(mkt_stocks)}", key=f"sb_all_{market}", width="stretch",
                  type="primary" if not sectors else "secondary",
                  on_click=_toggle_sector, args=(sel_key, None))
        placed = set()
        cats = [(nm, [x for x in secs if x in sec_count]) for nm, secs in SECTOR_CATS]
        rest = [x for x in sector_choices if not any(x in secs for _, secs in cats)]
        if rest:
            cats[-1] = (cats[-1][0], cats[-1][1] + rest)
        for cat, secs in cats:
            if not secs:
                continue
            st.markdown(f'<div class="sb-cat">{cat}</div>', unsafe_allow_html=True)
            for i in range(0, len(secs), 2):
                cols = st.columns(2, gap="small")
                for col, sec in zip(cols, secs[i:i + 2]):
                    col.button(f"{SECTOR_SHORT.get(sec, sec)}  {sec_count[sec]}", key=f"sb_sec_{market}_{sec}",
                               width="stretch", type="primary" if sec in sectors else "secondary",
                               on_click=_toggle_sector, args=(sel_key, sec))
    active_sectors = sectors or sector_choices

    # ③ 종목 찾기 — 세부 분류 · 리포트 태그 · 검색
    with st.container(border=True, key="sb_box_find"):
        _sb_head("종목 찾기")
        group_choices = [g for g in GROUP_ORDER
                         if any(x["group"] == g and x["sector"] in active_sectors for x in mkt_stocks)]
        group_pick = st.selectbox("세부 분류", ["전체", *group_choices], key=f"sb_group_{market}")
        groups = [] if group_pick == "전체" else [group_pick]
        _have_tags = {t for x in mkt_stocks for t in (x.get("tags") or [])}
        tag_choices = [t for t in TAGS_VIEW if t in _have_tags]
        tags = st.multiselect("리포트 · 테마 태그", tag_choices, placeholder="선택 안 함 (예: 2차전지, 원자력)", key=f"sb_tags_{market}",
                              help="📥·리포트 태그 = 공부 자료, 🏷️ = 네이버 테마. 고르면 위의 산업·분류와 관계없이 그 태그 종목만 보여줘요.")
        query = st.text_input("종목 검색", placeholder="이름이나 코드", key="sb_query")

    # ④ 조건 필터 — 평소엔 접어 둬요
    with st.expander("📐 조건 필터", expanded=False):
        max_drop = st.slider("52주 최고가에서 몇 % 이내만 볼까요", 0, 90, 90, step=5,
                             help="10으로 두면 최고가 대비 -10% 이내 종목만 보여줘요. 90이면 전체.")
        min_rs = st.slider("종합 RS 이상", 0, 99, 0, step=5, help="0이면 전체. 70으로 두면 RS 70 이상만")
        nh_filter = st.selectbox("신고가 봉 필터", list(NH_FILTERS), index=0,
                                 help="지금 봉(오늘 일봉·이번 주 주봉·이번 달 월봉)의 고가가 52주 또는 역대(상장 이후) 최고가를 넘은 종목만")
        show_halted = st.toggle("거래정지 종목도 보기", value=False,
                                help="최근 5거래일 동안 거래가 한 주도 없는 종목(거래정지·상장폐지 절차 등)은 가격이 멈춰 있어서 "
                                     "'신고가까지 0%'처럼 보여요. 기본으로 빼 두고, 켜면 '⛔ 거래정지'로 표시해서 보여줘요.")
        only_aligned = st.toggle("정배열 종목만", help="현재가 > 20일선 > 60일선 > 120일선")
        only_holding = st.toggle("신고가 돌파 유지 종목만",
                                 help="직전 52주 최고가를 종가로 돌파한 뒤 한 번도 그 아래에서 마감하지 않은 종목만")
        only_earn = st.toggle("영업이익 정배열만",
                              help="최근 실적 연도부터 컨센서스(E)까지 영업이익이 해마다 증가한(정배열) 국내 종목만 — EPS는 참고로만 보여줘요. "
                                   "전망(E)이 없는 종목·적자 종목·해외 종목은 빠져요. 처음 켤 때 종목 수에 따라 30초~1분 걸려요.")
        earn_years = st.radio("실적 정배열 판정: 최근 실적 몇 년부터", [2, 3], index=1, horizontal=True,
                              format_func=lambda n: f"{n}년 + 전망(E)")
        show_flow = st.toggle("종목별 수급 열 보기", value=True, disabled=(market != "KR"),
                              help="국내 종목의 최근 거래일 개인·외국인·기관 순매수(억원, 종가로 환산한 추정치)와 5일 누적을 표에 붙여요. "
                                   "보고 있는 종목 중 앞쪽 150개까지만 불러와요.")
        show_flow = show_flow and market == "KR"   # 해외는 수급 자료가 없어서 열을 숨겨요

    with st.expander("🧭 주도섹터 기준", expanded=False):
        recent_days = st.slider("신고가로 인정할 기간(거래일)", 1, 20, 5)
        min_count = st.slider("분류 안 신고가 종목 수", 2, 5, 2)

    bo_mode = "line"   # 돌파선 = 돌파한 날 넘어선 직전 52주 최고가

    st.divider()
    refresh_label = st.segmented_control("자동 새로고침", list(REFRESH), default="1분", required=True,
                                         key="sb_refresh", width="stretch") or "1분"
    b1, b2 = st.columns(2)
    if b1.button("시세 새로고침", width="stretch"):
        st.session_state["_prod_force"] = True
        load_quotes.clear()
    if b2.button("일봉 다시 받기", width="stretch", help="52주 최고가가 이상해 보일 때 눌러요."):
        swr_clear("hist_kr", "hist_os", "monthly", "indexes")
        _shares_store().update(t=0.0, ok=False)
        st.session_state["_prod_force"] = True
        load_quotes.clear()


# ─────────────────────────── 화면 조각 ───────────────────────────
def apply_filters(df: pd.DataFrame) -> pd.DataFrame:
    df = df[df["code"].map(_mkt) == market]
    if "halted" in df and not show_halted:
        df = df[df["halted"] != True]  # noqa: E712
    if tags:
        f = df[df["tags"].apply(lambda ts: any(t in ts for t in tags))]
    else:
        f = df[df["sector"].isin(active_sectors)]
        if groups:
            f = f[f["group"].isin(groups)]
    if query.strip():
        q = query.strip().lower()
        f = f[f["name"].str.lower().str.contains(q, regex=False) | f["code"].str.contains(q, regex=False)]
    if max_drop < 90:
        f = f[f["gap"].notna() & (f["gap"] >= -max_drop)]
    if only_aligned:
        f = f[f["aligned"] == True]  # noqa: E712
    if only_holding:
        f = f[f["bo_status"] == "유지"]
    if NH_FILTERS[nh_filter]:
        f = f[f[NH_FILTERS[nh_filter]] == True]  # noqa: E712
    if min_rs > 0:
        f = f[f["rs"].notna() & (f["rs"] >= min_rs)]
    return f.sort_values("gap", ascending=False, na_position="last")


def _sign_color(v) -> str:
    if v is None or pd.isna(v) or v == 0:
        return "#51616C"
    return UP if v > 0 else DOWN


def _flow_cell(v, digits: int = 0) -> str:
    if v is None or pd.isna(v):
        return "-"
    return f'<span style="color:{_sign_color(v)}">{v:+,.{digits}f}</span>'


def _eok(v) -> str:
    """억원 값 → '+5,473억' / '-1.2조'."""
    if v is None or pd.isna(v):
        return "-"
    return f"{v / 1e4:+,.2f}조" if abs(v) >= 1e4 else f"{v:+,.0f}억"


def _breadth60(board: pd.DataFrame | None) -> dict:
    """코스피·코스닥별로 '60일선 위에 있는 종목 비율'. {'코스피': (비율%, 위 종목 수, 전체 수)}
    지금 보드에 올라온 종목(전체 종목 / 내 보드만) 기준이에요."""
    if board is None or board.empty or "above60" not in board.columns:
        return {}
    # (속도) 전체 종목 목록을 기다리지 않아요 — 아직 없으면 이번엔 비율을 빼고, 뒤에서 받은 뒤부터 보여줘요
    uni = swr(("krx_universe", "v2"), 86400, data.fetch_krx_universe, first_wait=False, empty=[]) or []
    mk = {x["code"]: x.get("market") for x in uni}
    b = board[board["code"].map(data.is_kr)][["code", "above60"]].copy()
    b["mk"] = b["code"].map(mk)
    b = b[b["above60"].notna()]
    out = {}
    for name in data.MARKETS:
        sub = b[b["mk"] == name]
        if len(sub) >= 10:
            up = int(sub["above60"].astype(bool).sum())
            out[name] = (up / len(sub) * 100, up, len(sub))
    return out


def _market_card(name: str, sm: dict | None, hist_sm: dict | None, b60: tuple | None = None) -> str:
    """네이버 증권 첫 화면처럼: 지수, 등락률·전일대비, 상승/보합/하락 막대, 투자자별 순매수."""
    sm = sm or {}
    last = sm.get("last") if sm.get("last") is not None else (hist_sm or {}).get("last")
    if last is None:
        return f'<div class="mk"><div class="mk-name">{name}</div><div class="idx-err">불러오지 못했어요</div></div>'
    rate = sm.get("rate") if sm.get("rate") is not None else (hist_sm or {}).get("change")
    diff = sm.get("diff")
    if diff is None and hist_sm and hist_sm.get("change") is not None:
        diff = last - last / (1 + hist_sm["change"] / 100)
    color = _sign_color(rate)
    arrow = "▲" if (diff or 0) > 0 else ("▼" if (diff or 0) < 0 else "")
    chg = (f'<span class="mk-chg" style="color:{color}">{rate:+.2f}% '
           f'<span style="font-weight:600">{arrow}{abs(diff):,.2f}</span></span>') if rate is not None and diff is not None else ""
    badge = ""
    if hist_sm and hist_sm.get("above60") is not None:
        cls, word = ("on", "위") if hist_sm["above60"] else ("off", "아래")
        badge = f'<small><span class="idx-badge {cls}" style="margin:0">지수 60일선 {word} {hist_sm["dist60"]:+.1f}%</span></small>'
    html_ = f'<div class="mk"><div class="mk-name">{name}{badge}</div><span class="mk-val">{last:,.2f}</span>{chg}'
    if b60:
        pct, up, tot60 = b60
        col = "#2E6B6F" if pct >= 60 else ("#C58A12" if pct >= 40 else "#A2343B")
        html_ += (f'<div class="mk-b60" title="60일 이동평균선 위에서 거래 중인 종목 비율 ({up:,}/{tot60:,}종목)">'
                  f'<span>60일선 위 종목<small style="color:#8A979F"> 보드</small></span><span class="gauge"><i style="width:{pct:.0f}%;background:{col}"></i></span>'
                  f'<b style="color:{col}">{pct:.0f}%</b><small>{up:,}/{tot60:,}</small></div>')
    b = sm.get("breadth")
    if b:
        up = (b.get("상승") or 0) + (b.get("상한") or 0)
        flat = b.get("보합") or 0
        down = (b.get("하락") or 0) + (b.get("하한") or 0)
        tot = max(1.0, up + flat + down)
        html_ += (f'<div class="mk-bar"><i style="width:{up / tot * 100:.1f}%;background:#EF7A80"></i>'
                  f'<i style="width:{flat / tot * 100:.1f}%;background:#C9D1D6"></i>'
                  f'<i style="width:{down / tot * 100:.1f}%;background:#6FA0E6"></i></div>'
                  f'<div class="mk-cnt"><span class="u">↗{up:,.0f}</span><span>{flat:,.0f}</span>'
                  f'<span class="d">↘{down:,.0f}</span></div>')
    d = sm.get("deal")
    if d:
        cells = "".join(f'<span>{k} <b style="color:{_sign_color(d.get(k))}">{_eok(d.get(k))}</b></span>'
                        for k in ("외국인", "기관", "개인"))
        html_ += f'<div class="mk-sub">{cells}</div>'
    return html_ + "</div>"


def _mood_card(overview: dict) -> str:
    mood = data.market_mood(overview)
    label, ratio = mood if mood else ("-", 0.5)
    tot = {k: 0.0 for k in data.INVESTORS}
    got = False
    for sm in overview.values():
        d = (sm or {}).get("deal") or {}
        for k in data.INVESTORS:
            if d.get(k) is not None:
                tot[k] += d[k]
                got = True
    rows = ""
    if got:
        mx = max(1.0, max(abs(v) for v in tot.values()))
        for k in ("외국인", "기관", "개인"):
            v = tot[k]
            w = abs(v) / mx * 50
            pos = f"left:50%;width:{w:.1f}%" if v >= 0 else f"left:{50 - w:.1f}%;width:{w:.1f}%"
            rows += (f'<div class="mood-row"><span>{k}</span><span class="bar"><i style="{pos};background:{_sign_color(v)}"></i></span>'
                     f'<b style="color:{_sign_color(v)}">{_eok(v)}</b></div>')
    else:
        rows = '<div class="mood-note">투자자별 순매수를 불러오지 못했어요.</div>'
    return (f'<div class="mood"><div class="mood-top"><span><span class="dot"></span>오늘의 시장</span>'
            f'<span class="lbl">{label}</span></div>'
            f'<div class="mood-gauge"><i style="left:{ratio * 100:.0f}%"></i></div>{rows}'
            f'<div class="mood-note">분위기는 코스피·코스닥 상승 종목 비율({ratio * 100:.0f}%) 기준, 순매수는 두 시장 합계예요.</div></div>')


def render_flows():
    """시장별 개인·외국인·기관 순매수(억원) + 기관 세부(연기금·투신 등)와 20일 추이."""
    flows = load_flows()
    latest = [df["date"].iloc[-1] for df in flows.values() if not df.empty]
    if not latest:
        st.caption("시장 전체 투자자별 일별 추이를 불러오지 못했어요. 잠시 뒤 자동으로 다시 시도해요.")
        return
    with st.expander(f"💰 투자자별 순매수 · 연기금·투신 ({max(latest):%m/%d}, 억원)"):
        cols = data.INVESTORS + data.INST_DETAIL
        head = "".join(f"<th>{c}</th>" for c in cols)
        body = ""
        for market, df in flows.items():
            if df.empty:
                continue
            last = df.iloc[-1]
            cum5 = df.tail(5)[cols].sum(min_count=1)
            body += f"<tr><td>{market} <small>{last['date']:%m/%d}</small></td>" + "".join(
                f"<td>{_flow_cell(last[c])}</td>" for c in cols) + "</tr>"
            body += f"<tr><td style='color:#8A979F'>{market} 5일</td>" + "".join(
                f"<td>{_flow_cell(cum5[c])}</td>" for c in cols) + "</tr>"
        st.markdown(f'<div style="overflow-x:auto"><table class="inst"><tr><th></th>{head}</tr>{body}</table></div>',
                    unsafe_allow_html=True)
        tabs = st.tabs(list(flows))
        for tab, (market, df) in zip(tabs, flows.items()):
            with tab:
                if df.empty:
                    st.caption("데이터를 불러오지 못했어요.")
                    continue
                pick = st.radio("보기", ["개인·외국인·기관", "기관 세부"], horizontal=True, key=f"flowpick_{market}",
                                label_visibility="collapsed")
                series = data.INVESTORS if pick == "개인·외국인·기관" else data.INST_DETAIL
                sub = df.tail(20).dropna(axis=1, how="all")
                series = [c for c in series if c in sub.columns]
                if not series:
                    st.caption("기관 세부는 새 네이버 API에서만 받아와요. 지금은 불러오지 못했어요.")
                    continue
                long = sub.melt("date", value_vars=series, var_name="투자자", value_name="순매수")
                palette = ["#9AA9B3", "#5B47F5", "#F2B134"] if len(series) == 3 else \
                    ["#5B47F5", "#A59BFA", "#F2B134", "#9AA9B3", "#C77D4B", "#D6333B", "#51616C"]
                chart = (
                    alt.Chart(long).mark_bar()
                    .encode(
                        x=alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", labelAngle=0, grid=False)),
                        xOffset=alt.XOffset("투자자:N", sort=series),
                        y=alt.Y("순매수:Q", title="억원"),
                        color=alt.Color("투자자:N", sort=series, scale=alt.Scale(domain=series, range=palette[:len(series)]),
                                        legend=alt.Legend(orient="bottom", title=None)),
                        tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), "투자자:N", alt.Tooltip("순매수:Q", format="+,.0f")],
                    )
                    .properties(height=240, width="container")
                )
                st.altair_chart(chart)
        st.caption("네이버 증권 투자자별 매매동향 기준. 기관 = 금융투자+보험+투신(사모)+은행+기타금융+연기금이고, "
                   "기타법인은 기관에 넣지 않아요. 장중 값은 잠정치예요.")


def _light(sig: dict | None) -> str:
    """G·Y·R 세 칸 신호등. 켜진 칸에만 색과 글자."""
    on = sig["code"] if sig else None
    return '<span class="tl">' + "".join(
        f'<i class="{c}">{c}</i>' if c == on else "<i></i>" for c in ("G", "Y", "R")) + "</span>"


def _sig_item(label: str, sig: dict | None, n: int) -> str:
    if not sig:
        return f'<span class="sig-item">{label} {_light(None)} <span>-</span></span>'
    slope = "상승" if sig["rising"] else "하락"
    return (f'<span class="sig-item" title="{n}일선 {sig["ma"]:,.2f}, {n}일선 기울기 {slope}">{label} {_light(sig)} '
            f'<span class="sig-txt {sig["code"]}">{sig["text"]}</span>'
            f'<span>{n}일선 {sig["dist"]:+.1f}%</span></span>')


def _signal_panel(hist: dict, board: pd.DataFrame | None) -> str:
    """시장신호: 코스피·코스닥 단기(20일선)·장기(60일선) 신호등 + 지수 RS."""
    cells = ""
    for name, sym in data.MARKETS.items():
        df = hist.get(sym, (data.empty_frame(), None))[0]
        s20, s60 = data.ma_signal(df, 20), data.ma_signal(df, 60)
        rs = data.index_rs(df, board) if board is not None else {}
        n = lambda v: "-" if v is None else f"{v:.0f}"  # noqa: E731
        cells += (f'<div class="sig-mk"><span class="sig-name">{name}</span>'
                  f'{_sig_item("단기", s20, 20)}{_sig_item("장기", s60, 60)}'
                  f'<span class="sig-rs">RS <b>{n(rs.get("rs"))}</b> · 1M {n(rs.get("rs_1m"))} · '
                  f'3M {n(rs.get("rs_3m"))} · 6M {n(rs.get("rs_6m"))}</span></div>')
    return f'<div class="sig">{cells}</div>'


def load_turnover_hist() -> dict:
    return swr(("turnover",), 1800, data.fetch_market_turnover_hist, first_wait=False, empty={})


def _shares_txt(v) -> str:
    if v is None or pd.isna(v):
        return "-"
    return f"{v / 1e8:,.2f}억주" if v >= 1e8 else f"{v / 1e4:,.0f}만주"


def _money_txt(v) -> str:
    return "-" if v is None or pd.isna(v) else data.format_krw(v)


def _ratio_cell(x) -> str:
    if x is None or pd.isna(x):
        return '<td class="tv-x">-</td>'
    pct = (x - 1) * 100
    col = UP if pct >= 10 else (DOWN if pct <= -10 else "#51616C")
    word = "많음" if pct >= 10 else ("적음" if pct <= -10 else "비슷")
    w = max(4, min(100, x / 2 * 100))
    return (f'<td class="tv-x"><div class="tv-bar"><i style="width:{w:.0f}%;background:{col}"></i><b></b></div>'
            f'<span style="color:{col}">{x:.2f}배 · {pct:+.0f}% {word}</span></td>')


def _pct_cell(v) -> str:
    if v is None or pd.isna(v):
        return "<td>-</td>"
    col = UP if v >= 10 else (DOWN if v <= -10 else "#51616C")
    return f'<td style="color:{col};font-weight:700">{v:+.0f}%</td>'


def render_turnover(overview: dict):
    """코스피·코스닥 오늘 거래대금·거래량(실시간)과 평소(5·20·60일 평균) 대비."""
    hist = load_turnover_hist()
    if not hist:
        st.caption("코스피·코스닥 거래대금 평균을 불러오는 중이에요. 잠시 뒤 새로고침하면 나와요.")
        return
    res = {m: data.market_turnover(hist.get(m), overview.get(m)) for m in data.MARKETS}
    res = {m: r for m, r in res.items() if r}
    if not res:
        st.caption("코스피·코스닥 거래대금 자료를 받지 못했어요.")
        return
    any_r = next(iter(res.values()))
    frac, is_open = any_r["frac"], any_r["open"]
    when = f"장 진행 {frac * 100:.0f}% · 실시간" if is_open else "장 마감 기준(오늘 또는 마지막 거래일)"

    # 요약 카드: 시장별 오늘 거래대금
    chips = []
    for m, r in res.items():
        v = r["val"]
        x = v["x_now"]
        col = UP if (x or 1) >= 1.1 else (DOWN if (x or 1) <= 0.9 else "#51616C")
        chips.append(
            f'<div class="tv-chip"><div class="tv-chip-h">{m} 거래대금</div>'
            f'<div class="tv-chip-v">{_money_txt(v["now"])}<small>원</small></div>'
            f'<div class="tv-chip-s" style="color:{col}">{"이 시각 평소" if is_open else "20일 평균"}의 '
            f'{(x if is_open else (v["now"] / v["a20"] if v["now"] else float("nan"))):.2f}배</div>'
            f'<div class="tv-chip-f">마감 예상 {_money_txt(v["proj"])} · 20일 평균 {_money_txt(v["a20"])}</div></div>')
    tot_now = sum((r["val"]["now"] or 0) for r in res.values())
    tot_same = sum(r["val"]["same_time"] for r in res.values())
    chips.append(
        f'<div class="tv-chip tot"><div class="tv-chip-h">두 시장 합계</div>'
        f'<div class="tv-chip-v">{_money_txt(tot_now)}<small>원</small></div>'
        f'<div class="tv-chip-s">{"이 시각 평소" if is_open else "20일 평균"}의 {tot_now / tot_same if tot_same else float("nan"):.2f}배</div>'
        f'<div class="tv-chip-f">{when}</div></div>')

    rows = []
    for m, r in res.items():
        for key, lab, fmt in (("val", "거래대금", _money_txt), ("vol", "거래량", _shares_txt)):
            v = r[key]
            rows.append(
                f'<tr><td class="l"><b>{m}</b></td><td class="l">{lab}</td>'
                f'<td class="now">{fmt(v["now"])}</td><td>{fmt(v["same_time"]) if is_open else "-"}</td>'
                f'{_ratio_cell(v["x_now"] if is_open else (v["now"] / v["a20"] if v["now"] else None))}'
                f'<td>{fmt(v["proj"]) if is_open else fmt(v["now"])}</td>'
                f'<td>{fmt(v["a5"])}</td><td>{fmt(v["a20"])}</td><td>{fmt(v["a60"])}</td>'
                f'{_pct_cell(v["vs5"])}{_pct_cell(v["vs20"])}{_pct_cell(v["vs60"])}</tr>')
    head = ("<tr><th class='l'>시장</th><th class='l'>항목</th><th>오늘 지금까지</th><th>같은 시각 평소</th>"
            "<th>평소 대비</th><th>마감 예상</th><th>5일 평균</th><th>20일 평균</th><th>60일 평균</th>"
            "<th>예상 vs 5일</th><th>예상 vs 20일</th><th>예상 vs 60일</th></tr>")
    st.markdown(
        f'<div class="tv-box"><div class="tv-title"><b>💵 코스피 · 코스닥 거래대금 · 거래량</b><span>{when}</span></div>'
        f'<div class="tv-chips">{"".join(chips)}</div>'
        f'<div class="tv-wrap"><table class="tv-tbl"><thead>{head}</thead><tbody>{"".join(rows)}</tbody></table></div>'
        f'<div class="tv-note">같은 시각 평소 = 20일 평균 × 장 진행 비율 · 마감 예상 = 지금 속도 그대로 15:30까지 갔을 때 · '
        f'장 초반·막판은 거래가 몰려서 예상이 크게 나올 수 있어요 · 평균은 30분마다, 오늘 값은 새로고침마다 갱신</div></div>',
        unsafe_allow_html=True)


HERO_CSS = """<style>
.hx-top{display:flex;justify-content:space-between;align-items:center;margin:.1rem 0 .5rem;font-size:.82rem;color:#5B6670}
.hx-top b{color:#1C2430;font-size:.95rem}
.hx-live{background:#F1F3F6;border-radius:8px;padding:4px 10px;font-weight:700;color:#26343E;white-space:nowrap}
.hx-live i{display:inline-block;width:8px;height:8px;border-radius:50%;background:#2EAD5B;margin-right:6px}
.hx-live.off i{background:#9AA4AE}.hx-live small{color:#8A93A0;font-weight:500;margin-left:6px}
.hx-row{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-bottom:12px}
.hx-card{background:#fff;border:1px solid #E7E9EE;border-radius:16px;padding:16px 20px 14px;box-shadow:0 1px 3px rgba(20,30,50,.04)}
.hx-name{font-size:.8rem;font-weight:700;color:#3A4450;letter-spacing:.02em}.hx-name span{color:#8A93A0;font-weight:500}
.hx-v{display:flex;align-items:baseline;gap:22px;margin:4px 0 2px;flex-wrap:wrap}
.hx-v b{font-size:2.1rem;font-weight:800;color:#141B24;letter-spacing:-.02em}
.hx-v span{font-size:.95rem;font-weight:700}
.hx-sub{font-size:.78rem;color:#7A8490;margin-bottom:8px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.hx-chip{border-radius:6px;padding:1px 7px;font-weight:700;font-size:.72rem}
.hx-chip.G{background:#E6F6EC;color:#1E8C4A}.hx-chip.Y{background:#FFF4D6;color:#A26B00}.hx-chip.R{background:#FDE8E9;color:#C0303A}
.hx-chip.n{background:#F1F3F6;color:#51616C}
.hx-br{height:8px;border-radius:5px;background:#EEF0F3;overflow:hidden;display:flex}
.hx-br i{display:block;height:100%}
.hx-brl{display:flex;justify-content:space-between;font-size:.7rem;color:#8A93A0;margin:3px 0 8px}
.hx-fl{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.hx-f{font-size:.78rem;color:#3A4450;font-weight:600}
.hx-f b{margin-left:4px}
.hx-fb{position:relative;height:6px;background:#F1F3F6;border-radius:3px;margin-top:4px}
.hx-fb i{position:absolute;top:0;bottom:0;border-radius:3px}
.hx-fb em{position:absolute;left:50%;top:-2px;bottom:-2px;width:1px;background:#B9C0C8}
.hx-today{display:flex;align-items:center;gap:18px;background:#fff;border:1px solid #E7E9EE;border-radius:14px;
padding:12px 20px;margin-bottom:12px;flex-wrap:wrap}
.hx-today .t{font-weight:800;color:#1C2430;font-size:.92rem;flex:none}
.hx-today .m{flex:1;min-width:200px;font-size:.82rem;color:#5B6670}
.hx-today .m b{color:#1C2430}
.hx-g{display:flex;align-items:center;gap:12px;flex:none}
.hx-gt{position:relative;width:190px;height:6px;border-radius:3px;background:linear-gradient(90deg,#6FA0E6,#E9ECF0 50%,#EF7A80)}
.hx-gt i{position:absolute;top:-5px;width:14px;height:14px;border-radius:50%;background:#fff;border:3px solid #D6333B;transform:translateX(-50%)}
.hx-gt i.dn{border-color:#1F66C9}
.hx-gl{font-weight:800;font-size:.95rem}
.hx-top em{font-style:normal}
@media (max-width:700px){.hx-d{display:none}.hx-row{grid-template-columns:1fr;gap:10px}.hx-card{padding:12px 14px}.hx-v b{font-size:1.7rem}
.hx-v{gap:12px}.hx-gt{width:130px}.hx-today{padding:10px 14px;gap:10px}}
</style>"""


def _hero_flow_cells(deal: dict | None) -> str:
    d = deal or {}
    vals = {k: d.get(k) for k in ("외국인", "기관", "개인")}
    mx = max([abs(v) for v in vals.values() if v is not None and v == v] or [1.0]) or 1.0
    out = ""
    for k, v in vals.items():
        if v is None or v != v:
            out += f'<div class="hx-f">{k} <b>-</b><div class="hx-fb"><em></em></div></div>'
            continue
        w = abs(v) / mx * 50
        col = _sign_color(v)
        pos = f"left:50%;width:{w:.1f}%" if v >= 0 else f"left:{50 - w:.1f}%;width:{w:.1f}%"
        out += (f'<div class="hx-f">{k} <b style="color:{col}">{_eok(v)}</b>'
                f'<div class="hx-fb"><i style="{pos};background:{col}"></i><em></em></div></div>')
    return f'<div class="hx-fl">{out}</div>'


def _hero_card(name: str, sm: dict | None, df: pd.DataFrame | None, board: pd.DataFrame | None, b60) -> str:
    sm = sm or {}
    hsm = data.index_summary(df) if df is not None else None
    last = sm.get("last") if sm.get("last") is not None else (hsm or {}).get("last")
    eng = {"코스피": "KOSPI", "코스닥": "KOSDAQ"}.get(name, name)
    if last is None:
        return f'<div class="hx-card"><div class="hx-name">{eng} <span>{name}</span></div><div class="idx-err">불러오지 못했어요</div></div>'
    rate = sm.get("rate") if sm.get("rate") is not None else (hsm or {}).get("change")
    diff = sm.get("diff")
    if diff is None and rate is not None:
        diff = last - last / (1 + rate / 100)
    col = _sign_color(rate)
    arrow = "▲" if (rate or 0) > 0 else ("▼" if (rate or 0) < 0 else "")
    chg = f'<span style="color:{col}">{arrow} {abs(rate or 0):.2f}% {diff:+,.2f}</span>' if rate is not None and diff is not None else ""
    s20, s60 = data.ma_signal(df, 20), data.ma_signal(df, 60)
    if s60:
        trend = {"G": "강한 상승 흐름", "Y": "방향을 고르는 중", "R": "하락 흐름"}[s60["code"]]
        sub = f'60일선 {"위" if s60["above"] else "아래"} {s60["dist"]:+.1f}% · {trend}'
    else:
        sub = "60일선 계산 중"
    chips = ""
    for lab, sg in (("단기 20일", s20), ("장기 60일", s60)):
        if sg:
            chips += f'<span class="hx-chip {sg["code"]}">{lab} {sg["text"]}</span>'
    try:
        rs = data.index_rs(df, board).get("rs") if board is not None else None
    except Exception:  # noqa: BLE001
        rs = None
    if rs is not None:
        chips += f'<span class="hx-chip n">지수 RS {rs:.0f}</span>'
    if b60:
        chips += f'<span class="hx-chip n" title="보드 종목 중 60일선 위 비율">60일선 위 종목 {b60[0]:.0f}%</span>'
    br = sm.get("breadth") or {}
    up = (br.get("상승") or 0) + (br.get("상한") or 0)
    flat = br.get("보합") or 0
    dn = (br.get("하락") or 0) + (br.get("하한") or 0)
    tot = up + flat + dn
    bar = ""
    if tot:
        bar = (f'<div class="hx-br"><i style="width:{up / tot * 100:.1f}%;background:#E5484D"></i>'
               f'<i style="width:{flat / tot * 100:.1f}%;background:#D5DAE0"></i>'
               f'<i style="width:{dn / tot * 100:.1f}%;background:#4C82D9"></i></div>'
               f'<div class="hx-brl"><span style="color:#D6333B">상승 {up:,.0f}</span><span>보합 {flat:,.0f}</span>'
               f'<span style="color:#1F66C9">하락 {dn:,.0f}</span></div>')
    return (f'<div class="hx-card"><div class="hx-name">{eng} <span>{name}</span></div>'
            f'<div class="hx-v"><b>{last:,.2f}</b>{chg}</div>'
            f'<div class="hx-sub">{sub}{chips}</div>{bar}{_hero_flow_cells(sm.get("deal"))}</div>')


def _hero_today(overview: dict, hist: dict) -> str:
    mood = data.market_mood(overview)
    ratio = mood[1] if mood else 0.5
    tot = {k: 0.0 for k in ("외국인", "기관", "개인")}
    got = False
    for sm in overview.values():
        d = (sm or {}).get("deal") or {}
        for k in tot:
            if d.get(k) is not None and d.get(k) == d.get(k):
                tot[k] += d[k]
                got = True
    if got and not any(tot.values()):   # (12/24) 장 시작 전엔 전부 0 → '동반 순매도'로 잘못 나왔어요
        flow = "오늘 수급은 아직 집계 전"
    elif got:
        buy = [k for k in ("외국인", "기관") if tot[k] > 0]
        if len(buy) == 2:
            flow = "수급은 <b>외국인·기관 동반 순매수</b>"
        elif buy:
            other = "기관" if buy[0] == "외국인" else "외국인"
            flow = f"수급은 <b>{buy[0]} 중심 순매수</b>({other} 매도)"
        else:
            flow = "수급은 <b>외국인·기관 동반 순매도</b>" + (" — 개인이 받는 중" if tot["개인"] > 0 else "")
    else:
        flow = "투자자별 수급을 불러오는 중"
    oks = []
    for sym in data.MARKETS.values():
        sm = data.index_summary(hist.get(sym, (data.empty_frame(), None))[0])
        oks.append(None if not sm else sm.get("above60"))
    if all(o is True for o in oks):
        rule = "코스피·코스닥 모두 60일선 위 — <b>돌파매매 가능 구간</b>"
    elif any(o is False for o in oks):
        rule = "60일선 아래 지수가 있어요 — <b>원칙상 신규 돌파매매 쉬는 구간</b>"
    else:
        rule = ""
    if ratio >= 0.57:
        lab, cls, col = "상승 우위", "", "#D6333B"
    elif ratio <= 0.43:
        lab, cls, col = "하락 우위", "dn", "#1F66C9"
    else:
        lab, cls, col = "팽팽", "", "#51616C"
    return (f'<div class="hx-today"><span class="t">오늘의 시장</span>'
            f'<span class="m">{flow}{" · " + rule if rule else ""}</span>'
            f'<span class="hx-g"><span class="hx-gt" title="상승 종목 비율 {ratio * 100:.0f}%"><i class="{cls}" style="left:{ratio * 100:.0f}%"></i></span>'
            f'<span class="hx-gl" style="color:{col}">{lab}</span></span></div>')


def _hero_live(overview: dict) -> str:
    sm = overview.get("코스피") or {}
    st_ = str(sm.get("status") or "")
    t = str(sm.get("time") or "")
    hm = data.now_kst().strftime("%H:%M")
    try:
        if re.fullmatch(r"\d{12,14}", t):                # 202610281000(00)
            hm = f"{t[8:10]}:{t[10:12]}"
        elif t:
            ts = pd.Timestamp(t)
            hm = ts.strftime("%H:%M")
    except (ValueError, TypeError):
        pass
    live = st_ == "OPEN"
    return (f'<div class="hx-top"><span><b>실시간 시장</b><em class="hx-d"> · 지수 · 수급 · 오늘 돈이 몰린 섹터</em></span>'
            f'<span class="hx-live{"" if live else " off"}"><i></i>{"장중 실시간" if live else "장 마감"}<small>{hm} 기준</small></span></div>')


def render_market(board: pd.DataFrame | None = None):
    """맨 위 시장 요약: 시장신호(신호등·지수 RS) → 코스피·코스닥 카드 + 오늘의 시장 → 해외 지수·환율·유가."""
    overview = load_overview()
    hist = load_indexes()
    hist_sm = {idx["name"]: data.index_summary(hist.get(idx["symbol"], (data.empty_frame(), None))[0])
               for idx in data.INDEXES}
    try:
        b60 = tab_memo("breadth60", len(board) if board is not None else 0, lambda: _breadth60(board))   # (속도) 데이터 버전마다 1번
    except Exception:
        b60 = {}
    cards = "".join(_hero_card(name, overview.get(name), hist.get(sym, (data.empty_frame(), None))[0], board, b60.get(name))
                    for name, sym in data.MARKETS.items())
    st.markdown(HERO_CSS + _hero_live(overview) + f'<div class="hx-row">{cards}</div>' + _hero_today(overview, hist),
                unsafe_allow_html=True)
    with st.expander("📊 거래대금 · 평소 대비(코스피·코스닥)"):
        render_turnover(overview)

    chips = []
    for idx in data.INDEXES:
        if idx["name"] in data.MARKETS:
            continue
        sm = hist_sm.get(idx["name"])
        if not sm:
            chips.append(f'<div class="idx"><div class="idx-name">{idx["name"]}</div>'
                         f'<div class="idx-err">불러오지 못했어요</div></div>')
            continue
        color = _sign_color(sm["change"])
        if idx.get("kind", "index") == "index":
            if sm["above60"] is None:
                badge = ""
            elif sm["above60"]:
                badge = f'<span class="idx-badge on">60일선 위 {sm["dist60"]:+.1f}%</span>'
            else:
                badge = f'<span class="idx-badge off">60일선 아래 {sm["dist60"]:+.1f}%</span>'
        else:
            badge = (f'<span class="idx-badge neutral">20일 {sm["chg20"]:+.1f}%</span>'
                     if sm.get("chg20") is not None else "")
        chips.append(
            f'<div class="idx"><div class="idx-name">{idx["name"]}<small>{sm["date"]:%m/%d}</small></div>'
            f'<span class="idx-val">{idx.get("unit", "")}{sm["last"]:,.2f}</span>'
            f'<span class="idx-chg" style="color:{color}">{sm["change"]:+.2f}%</span><br>{badge}</div>'
        )
    with st.expander("🌐 해외 지수 · 환율 · 유가 · 차트"):
        st.markdown('<div class="idx-row">' + "".join(chips) + "</div>", unsafe_allow_html=True)
        # (속도) 예전엔 탭 8개에 차트 8개를 매번(1분마다) 다 그렸어요 → 고른 1개만 그려요
        names = [i["name"] for i in data.INDEXES]
        pick = st.segmented_control("지표 차트", names, default=names[0], key="mk_idx_pick",
                                    label_visibility="collapsed") or names[0]
        idx = data.INDEXES[names.index(pick)]
        df, _err = hist.get(idx["symbol"], (data.empty_frame(), None))
        if df.empty:
            st.caption("지수 데이터를 불러오지 못했어요. 잠시 뒤 다시 열어 보세요.")
        else:
            h = df.set_index("date")["close"].astype(float)
            chart = pd.DataFrame({idx["name"]: h, "20일선": h.rolling(20).mean(), "60일선": h.rolling(60).mean()}).tail(180)
            price_chart(chart, ["#111827", "#5B47F5", "#F2B134"], height=240)
        st.caption("시장신호: 단기 20일선 · 장기 60일선 — 🟢 선 위 + 선 상승 · 🟡 하나만 · 🔴 선 아래 + 선 하락. "
                   "지수 RS = 보드 종목과 같은 잣대의 1~99. 해외는 야후(15분 지연), 유가는 근월물.")
    render_flows()


ECON_CSS = """<style>
.ec-hd{display:flex;align-items:center;justify-content:space-between;gap:.5rem;flex-wrap:wrap;margin:.9rem 0 .4rem}
.ec-hd b{font-size:1.12rem;font-weight:800;color:#16212B}
.ec-kpis{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.5rem;margin-bottom:.3rem}
.ec-kpi{background:#FFFFFF;border:1px solid #E3E8EB;border-radius:12px;padding:.5rem .7rem;border-left:4px solid var(--c)}
.ec-kpi span{display:block;font-size:.72rem;color:#6B7A84}
.ec-kpi b{font-size:1.15rem;font-weight:800;color:#16212B;font-variant-numeric:tabular-nums}
.ec-kpi em{font-style:normal;font-size:.74rem;font-weight:700;margin-left:.3rem}
.ec-kpi small{display:block;font-size:.68rem;color:#7A8A94;margin-top:.05rem}
.ec-note{font-size:.74rem;color:#6B7A84;margin-top:-.2rem}
@media(max-width:700px){.ec-kpis{gap:.3rem}.ec-kpi{padding:.4rem .45rem}.ec-kpi b{font-size:.95rem}.ec-kpi em{display:block;margin:0}}
</style>"""
ECON_SERIES = [("KOSPI", "#D6333B", "{:,.2f}", ""), ("원/달러", "#1E3A8A", "{:,.1f}", "원"), ("국고채(10년)", "#15803D", "{:.3f}", "%")]


def load_ktb10():
    return swr(("ktb10",), 1800, data.fetch_ktb10, first_wait=False, empty=(pd.DataFrame(columns=["date", "close"]), None))


def _econ_frame() -> pd.DataFrame:
    """KOSPI 날짜 기준으로 원/달러·국고채 10년을 맞춰 붙인 표(date, KOSPI, 원/달러, 국고채(10년))."""
    hist = load_indexes()
    kos = hist.get("KOSPI", (data.empty_frame(), None))[0]
    fx = hist.get("USDKRW=X", (data.empty_frame(), None))[0]
    ktb = (load_ktb10() or (None, None))[0]

    def ser(d, name):
        if d is None or len(d) == 0:
            return pd.Series(dtype=float, name=name)
        s = pd.Series(pd.to_numeric(d["close"], errors="coerce").to_numpy(dtype=float),
                      index=pd.to_datetime(d["date"]).dt.normalize(), name=name)
        return s[~s.index.duplicated(keep="last")].dropna()
    k = ser(kos, "KOSPI")
    if k.empty:
        return pd.DataFrame()
    out = pd.concat([k, ser(fx, "원/달러"), ser(ktb, "국고채(10년)")], axis=1, sort=False).sort_index()
    for _c in ("KOSPI", "원/달러", "국고채(10년)"):          # 실제로 값이 나온 날(타일의 등락·날짜는 이 날만 써요)
        out[f"_real_{_c}"] = out[_c].notna()
    out[["원/달러", "국고채(10년)"]] = out[["원/달러", "국고채(10년)"]].ffill()   # 휴일이 달라도 차트 선은 이어지게
    out = out[out["KOSPI"].notna()]
    return out.reset_index(names="date")


def _econ_chart(w: pd.DataFrame):
    """세 지표를 각자 축으로(KOSPI 왼쪽, 원/달러 오른쪽, 국고채 오른쪽 바깥) + 마우스/손가락을 대면 그날 세 값."""
    names = [n for n, *_ in ECON_SERIES]
    w = w.rename(columns={n: f"s{i}" for i, n in enumerate(names)})       # 한글·괄호 열 이름을 차트용 이름으로
    x = alt.X("date:T", title=None, axis=alt.Axis(format="%y.%m", labelAngle=0, grid=False, tickCount=6))
    base = alt.Chart(w).encode(x=x)
    color = alt.Color("k:N", scale=alt.Scale(domain=names, range=[c for _, c, *_ in ECON_SERIES]),
                      legend=alt.Legend(orient="top", title=None))
    layers = []
    for i, (name, col, _fmt, _u) in enumerate(ECON_SERIES):
        if w[f"s{i}"].notna().sum() < 2:
            continue
        orient, offset = ("left", 0) if i == 0 else ("right", 0 if i == 1 else 44)
        layers.append(base.transform_calculate(k=f"'{name}'").mark_line(strokeWidth=1.7).encode(
            y=alt.Y(f"s{i}:Q", title=None, scale=alt.Scale(zero=False),
                    axis=alt.Axis(orient=orient, offset=offset, labelColor=col, tickCount=6, grid=i == 0,
                                  format=",.0f" if i < 2 else ".2f")),
            color=color))
    if not layers:
        return None
    hover = alt.selection_point(fields=["date"], nearest=True, on="pointerover", empty=False, clear="pointerout")
    tips = [alt.Tooltip("date:T", format="%Y.%m.%d", title="날짜")] + [
        alt.Tooltip(f"s{i}:Q", title=n, format=".3f" if i == 2 else ",.2f")
        for i, n in enumerate(names) if w[f"s{i}"].notna().any()]
    rule = base.mark_rule(color="#9AA9B3", strokeWidth=1).encode(
        opacity=alt.condition(hover, alt.value(0.9), alt.value(0)), tooltip=tips).add_params(hover)
    return (alt.layer(*layers, rule).resolve_scale(y="independent")
            .properties(height=300, width="container", padding={"left": 4, "right": 48, "top": 4, "bottom": 4}))


HP_CSS = """<style>
.hp-sec{display:flex;align-items:center;gap:.4rem;margin:.3rem 0 .35rem;
  font-weight:800;font-size:1.02rem;color:#16212B}
</style>"""


def _hp_title(txt: str) -> None:
    st.markdown(HP_CSS + f'<div class="hp-sec">{txt}</div>', unsafe_allow_html=True)


def render_econ():
    """첫 화면: 일일 경제지표 — KOSPI · 원/달러 · 국고채 10년을 한 차트에(각자 축)."""
    st.markdown(ECON_CSS, unsafe_allow_html=True)
    _hp_title("📈 일일 경제지표 · KOSPI · 원/달러 · 국고채 10년")
    period = st.segmented_control("기간", ["3개월", "6개월", "1년"], default="1년", key="ec_period",
                                  label_visibility="collapsed") or "1년"
    w0 = tab_memo("econ_frame", (len(load_indexes()), id((load_ktb10() or (None,))[0])), _econ_frame)
    if w0 is None or w0.empty:
        st.caption("코스피 일봉을 아직 못 받았어요. 잠시 뒤 다시 보여줄게요.")
        return
    start = w0["date"].max() - pd.DateOffset(months={"3개월": 3, "6개월": 6, "1년": 12}[period])
    w = w0[w0["date"] >= start].reset_index(drop=True)
    kp = []
    for name, col, fmt, unit in ECON_SERIES:
        rk = f"_real_{name}"
        sw = w[w[rk]] if rk in w else w
        s = sw[name].dropna()          # 앞 값으로 채운 날은 빼요(어제 값이 오늘처럼 '+0.0bp'로 보이지 않게)
        s_date = pd.Timestamp(sw.loc[s.index[-1], "date"]) if len(s) else None
        if s.empty:
            kp.append(f'<div class="ec-kpi" style="--c:{col}"><span>{name}</span><b>-</b><small>불러오는 중</small></div>')
            continue
        last, first = float(s.iloc[-1]), float(s.iloc[0])
        prev = float(s.iloc[-2]) if len(s) >= 2 else last
        if name == "국고채(10년)":
            d1, dp = (last - prev) * 100, (last - first) * 100
            d1t, dpt = f"{d1:+.1f}bp", f"{period} {dp:+.0f}bp"
        else:
            d1, dp = (last / prev - 1) * 100 if prev else 0, (last / first - 1) * 100 if first else 0
            d1t, dpt = f"{d1:+.2f}%", f"{period} {dp:+.1f}%"
        c1 = UP if d1 > 0 else (DOWN if d1 < 0 else "#51616C")
        kp.append(f'<div class="ec-kpi" style="--c:{col}"><span>{name}</span><b>{fmt.format(last)}{unit}</b>'
                  f'<em style="color:{c1}">{d1t}</em><small>{s_date:%m/%d} 기준 · {dpt}</small></div>')
    st.markdown(f'<div class="ec-kpis">{"".join(kp)}</div>', unsafe_allow_html=True)
    ch = _econ_chart(w)
    if ch is not None:
        st.altair_chart(ch)
    ktb_err = (load_ktb10() or (None, None))[1]
    st.markdown('<div class="ec-note">원/달러↑(원화 약세)·국고채 금리↑는 보통 외국인 수급과 성장주 밸류에 부담, 반대면 우호적 — 참고 지표예요. '
                '코스피·국고채는 네이버, 원/달러는 야후(15분 지연).'
                + (f' ⚠️ {html.escape(ktb_err)}' if ktb_err else "") + '</div>', unsafe_allow_html=True)


def _chip_leader(df: pd.DataFrame, group: str) -> str:
    _LEADER_MEMO = _memo_store()["leader"]
    # (속도) 분류마다 표 전체를 다시 거르지 않고, 같은 표면 대장주 목록을 한 번만 만들어요
    memo = _LEADER_MEMO.get("v")
    if memo is None or memo[0] is not df:
        top = df[(df["lead_rank"] == 1) & (df["lead_ok"] == True)]  # noqa: E712
        memo = (df, dict(zip(top["group"], top["name"])) if len(top) else {})
        _LEADER_MEMO["v"] = memo
    name = memo[1].get(group)
    return f'<b style="color:#F2B134">👑 대장 {html.escape(str(name))}</b><br>' if name else ""


# ─────────────────────────── 🔥 섹터 강세 카드(첫 화면) ───────────────────────────
SM_CSS = """<style>
.sm-hd{display:flex;align-items:center;gap:10px;margin:.3rem 0 .2rem;font-size:.82rem;color:#5B6670;font-weight:700}
.sm-wrap{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:.3rem 0 .6rem}
.sm-card{background:#fff;border:1px solid #E7E9EE;border-radius:12px;overflow:hidden;box-shadow:0 1px 2px rgba(20,30,50,.05)}
.sm-head{display:flex;align-items:center;justify-content:space-between;padding:7px 10px;color:#fff;gap:6px}
.sm-head.r1{background:#C2185B}.sm-head.r2{background:#556B7A}.sm-head.r3{background:#6A55C2}.sm-head.rn{background:#3F4B57}
.sm-ttl{display:flex;align-items:center;gap:6px;font-weight:800;font-size:.92rem;min-width:0;line-height:1.15}
.sm-ttl span.nm{overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.sm-rk{background:#fff;color:#1C2430;border-radius:50%;min-width:20px;height:20px;display:inline-flex;align-items:center;
justify-content:center;font-size:.72rem;font-weight:800;flex:none}
.sm-pill{background:#fff;color:#1C2430;border-radius:6px;padding:2px 7px;text-align:center;font-weight:800;font-size:.8rem;flex:none}
.sm-sub{display:flex;justify-content:space-between;gap:6px;margin:6px 8px 2px;padding:3px 8px;background:#F2F4F7;border-radius:6px;
font-size:.68rem;font-weight:700;color:#3A4450;flex-wrap:wrap}
.sm-sub span:last-child{color:#7A8490;white-space:nowrap;font-weight:500}.sm-sub em{font-style:normal}.sm-sub em.nm2{display:none}
.sm-news{margin:2px 10px 2px;font-size:.66rem;color:#7A8490;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sm-news a{color:#5B6670;text-decoration:none}.sm-news .t{color:#6A55C2;font-weight:700;margin-right:5px}
a.sm-row{display:block;padding:5px 10px 4px;border-bottom:1px solid #F0F1F4;text-decoration:none;color:#1C2430}
a.sm-row:hover{background:#FAFAFD}
.sm-l1,.sm-l2{display:flex;justify-content:space-between;align-items:center;gap:5px}
.sm-nm{font-weight:700;font-size:.82rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.sm-nm.nh{color:#D6333B;text-decoration:underline}
.sm-chg{font-weight:800;font-size:.82rem;flex:none}.sm-chg em{font-style:normal}.sm-chg em.c1{display:none}
.sm-l2{font-size:.7rem;color:#7A8490;margin-top:1px}
.sm-tv.big{color:#D6333B;font-weight:800}
.sm-dot{width:6px;height:6px;border-radius:50%;background:#2EAD5B;display:inline-block;flex:none}
.sm-dot.off{background:#D5D9DE}
.sm-ic{display:flex;align-items:center;gap:4px;flex:none;font-size:.7rem}
.sm-bar{position:relative;height:5px;margin-top:3px;background:#EEF0F3;border-radius:2px}
.sm-bar i{position:absolute;top:0;bottom:0}
.sm-bar i.z{width:2px;background:#1C2430;top:-2px;bottom:-2px}
.sm-bar i.w{top:1.5px;bottom:1.5px}
.sm-bar i.b{top:0;bottom:0;border-radius:1px}
.sm-card details summary{list-style:none;cursor:pointer;text-align:center;font-size:.72rem;color:#8A93A0;padding:5px}
.sm-card details summary::-webkit-details-marker{display:none}
.sm-card details[open] summary .more{display:none}.sm-card details:not([open]) summary .less{display:none}
.sm-legend{font-size:.72rem;color:#8A93A0;margin:-.2rem 0 .5rem}
@media (max-width:1100px){.sm-nm,.sm-chg{font-size:.76rem}.sm-ttl{font-size:.84rem}.sm-sub{font-size:.62rem}}
@media (max-width:700px){.sm-wrap{gap:4px}.sm-card{border-radius:8px}
.sm-head{padding:4px 4px;gap:2px;flex-direction:column;align-items:stretch}
.sm-ttl{font-size:.66rem;gap:3px}.sm-rk{min-width:14px;height:14px;font-size:.55rem}
.sm-pill{font-size:.62rem;padding:0 3px;border-radius:4px}
.sm-sub,.sm-news,.sm-l2,.sm-ic{display:none}
.sm-chg em.c2{display:none}.sm-chg em.c1{display:inline}
a.sm-row{padding:3px 4px 2px}.sm-l1{gap:2px}.sm-nm{font-size:.62rem;letter-spacing:-.03em}.sm-chg{font-size:.6rem;letter-spacing:-.03em}
.sm-bar{height:3px;margin-top:2px}.sm-bar i.z{width:1px;top:-1px;bottom:-1px}.sm-bar i.w{top:1px;bottom:1px}
.sm-card details summary{font-size:.6rem;padding:3px}.sm-legend{font-size:.64rem}}
</style>"""


@st.cache_data(ttl=300, show_spinner=False, max_entries=4)
def _sm_news(codes: tuple[str, ...]) -> dict:
    """섹터 대표 종목의 가장 최근 뉴스 제목(5분 기억)."""
    from concurrent.futures import ThreadPoolExecutor as _TPE

    def one(c):
        try:
            return c, (holdings.naver_news(c, 3) or [None])[0]
        except Exception:  # noqa: BLE001
            return c, None
    with _TPE(max_workers=6) as ex:
        return dict(ex.map(one, codes))


def sector_movers(df: pd.DataFrame, by: str = "group", sort: str = "money", min_n: int = 3) -> list[dict]:
    """섹터(세부 분류·산업)별 오늘 강세: 구성 종목 등락·거래대금, 상승 종목 거래대금 순 또는 강도 순."""
    d = df[df["code"].map(data.is_kr) & pd.to_numeric(df["price"], errors="coerce").notna()].copy()
    if "halted" in d:
        d = d[d["halted"] != True]  # noqa: E712
    d = d[~d["group"].isin(list(data.NON_SECTOR_GROUPS))]
    d["chg"] = pd.to_numeric(d["change"], errors="coerce")
    d["tv"] = pd.to_numeric(d.get("tv_live"), errors="coerce").fillna(0)
    d = d.drop_duplicates("code")
    out = []
    for g, sub in d.groupby(by):
        sub = sub[sub["chg"].notna()]
        if len(sub) < min_n:
            continue
        w = sub["tv"].where(sub["tv"] > 0, 0)
        wchg = float((sub["chg"] * w).sum() / w.sum()) if w.sum() > 0 else float(sub["chg"].mean())
        up = sub[sub["chg"] > 0]
        out.append({"name": g, "chg": wchg, "tv": float(sub["tv"].sum()), "up_tv": float(up["tv"].sum()),
                    "n": len(sub), "n_up": len(up), "rows": sub.sort_values(["chg", "tv"], ascending=False)})
    key = {"money": lambda x: (-x["up_tv"] * (1 if x["chg"] > 0 else 0.01), -x["chg"]),
           "strength": lambda x: (-x["chg"], -x["tv"])}[sort]
    return sorted(out, key=key)


def _sm_bar(r, lo: float, hi: float) -> str:
    """가로 미니 캔들: 전일 종가(검은 선) 기준 저가~고가(꼬리) · 시가~현재가(몸통). 축은 카드 안에서 같아요."""
    prev = r.get("prev")
    price = r.get("price")
    if not prev or prev != prev or not price:
        return '<div class="sm-bar"></div>'
    pct = lambda v: (float(v) / float(prev) - 1) * 100  # noqa: E731
    span = (hi - lo) or 1.0
    x = lambda p: max(0.0, min(100.0, (p - lo) / span * 100))  # noqa: E731
    o = r.get("day_open")
    o = pct(o) if o and o == o else 0.0
    c = pct(price)
    dh, dl = r.get("day_high"), r.get("day_low")
    h = max(pct(dh), c, o) if dh and dh == dh else max(c, o)
    lw = min(pct(dl), c, o) if dl and dl == dl else min(c, o)
    parts = []
    if lw < 0:            # 전일 종가 아래로 내려간 꼬리 = 파랑
        parts.append(f'<i class="w" style="left:{x(lw):.1f}%;width:{x(min(0, h)) - x(lw):.1f}%;background:{DOWN}"></i>')
    if h > 0:             # 위 꼬리 = 빨강
        parts.append(f'<i class="w" style="left:{x(max(0, lw)):.1f}%;width:{x(h) - x(max(0, lw)):.1f}%;background:{UP}"></i>')
    b0, b1 = sorted((o, c))
    parts.append(f'<i class="b" style="left:{x(b0):.1f}%;width:{max(1.5, x(b1) - x(b0)):.1f}%;'
                 f'background:{UP if c >= o else DOWN}"></i>')
    parts.append(f'<i class="z" style="left:calc({x(0):.1f}% - 1px)"></i>')
    return f'<div class="sm-bar">{"".join(parts)}</div>'


def _sm_eok(v) -> str:
    if not v or v != v:
        return "-"
    return f"{v / 1e12:,.1f}조" if v >= 1e12 else f"{v / 1e8:,.0f}억"


def render_sector_movers(df: pd.DataFrame, quotes: dict):
    """첫 화면: 오늘 섹터별 강세 카드(순위 · 섹터 등락·거래대금 · 대표 뉴스 · 종목별 등락·거래대금·가로 캔들)."""
    _hp_title("🔥 주도 테마 · 오늘 돈이 몰린 섹터")
    with st.container(key="sm_box"):
        c1, c2, c3, c4 = st.columns([1.25, 1.25, 1, 1])
        by_lab = c1.segmented_control("묶기", ["세부 분류", "산업"], default="세부 분류", key="sm_by",
                                      label_visibility="collapsed") or "세부 분류"
        sort_lab = c2.segmented_control("정렬", ["돈 몰린 순", "상승률 순"], default="돈 몰린 순", key="sm_sort",
                                        label_visibility="collapsed",
                                        help="돈 몰린 순 = 오늘 오른 종목들의 거래대금 합계가 큰 섹터부터 · 상승률 순 = 거래대금 가중 평균 등락") or "돈 몰린 순"
        n_cards = c3.selectbox("카드", [4, 8, 12, 16], index=0, key="sm_n", label_visibility="collapsed",
                               format_func=lambda n: f"섹터 {n}개")
        n_rows = c4.selectbox("종목", [5, 8, 10], index=0, key="sm_rows", label_visibility="collapsed",
                              format_func=lambda n: f"먼저 {n}종목")
    by = "group" if by_lab == "세부 분류" else "sector"
    sort = "money" if sort_lab == "돈 몰린 순" else "strength"
    secs = tab_memo(f"sector_movers_{len(df)}", (by, sort), lambda: sector_movers(df, by, sort))[:int(n_cards)]
    if not secs:
        return
    lead_codes = []
    for s in secs:
        up = s["rows"][s["rows"]["chg"] > 0]
        top = (up if len(up) else s["rows"]).sort_values("tv", ascending=False).iloc[0]
        s["lead_code"] = top["code"]
        lead_codes.append(top["code"])
    news = _sm_news(tuple(lead_codes))
    status = data.market_status(quotes)
    upd = f'{"장중" if status.startswith("장중") else "마감"} {data.now_kst():%H:%M} 업데이트'
    cards = []
    for i, s in enumerate(secs, 1):
        rows = s["rows"]
        show = rows.head(15)
        lo = float(min(-2.0, *[min(_pctv(r, "day_low"), _pctv(r, "price")) for _, r in show.iterrows()]))
        hi = float(max(2.0, *[max(_pctv(r, "day_high"), _pctv(r, "price")) for _, r in show.iterrows()]))
        pad = (hi - lo) * 0.06
        lo, hi = lo - pad, hi + pad
        items = []
        for _, r in show.iterrows():
            chg, tv = r["chg"], r["tv"]
            nh = r.get("days_since_high") == 0
            rs_ok = (r.get("rs") or 0) >= 70 and r.get("aligned") is True
            hot = (r.get("dist_ma20") or 0) >= 30
            col = UP if chg > 0 else (DOWN if chg < 0 else "#26343E")
            wt = "800" if abs(chg) >= 10 else "700"
            items.append(
                f'<a class="sm-row" target="_self" href="?chart={html.escape(str(r["code"]))}">'
                f'<div class="sm-l1"><span class="sm-nm{" nh" if nh else ""}">{html.escape(str(r["name"]))}</span>'
                f'<span class="sm-ic"><span class="sm-dot{"" if rs_ok else " off"}"></span>{"⚠️" if hot else ""}'
                f'</span><span class="sm-chg" style="color:{col};font-weight:{wt}"><em class="c2">{chg:+.2f}%</em><em class="c1">{chg:+.1f}</em></span></div>'
                f'<div class="sm-l2"><span>{r["price"]:,.0f}</span>'
                f'<span class="sm-tv{" big" if tv >= 1e11 else ""}">{_sm_eok(tv)}</span></div>'
                f'{_sm_bar(r, lo, hi)}</a>')
        first, rest = items[:int(n_rows)], items[int(n_rows):]
        more = (f'<details><summary><span class="more">더보기 {len(rest)}</span><span class="less">접기</span></summary>'
                f'{"".join(rest)}</details>') if rest else ""
        nw = news.get(s["lead_code"])
        news_html = ""
        if nw:
            tm = str(nw.get("time") or "")[-5:]
            news_html = (f'<div class="sm-news"><span class="t">{html.escape(tm)}</span>'
                         f'<a href="{html.escape(nw["url"])}" target="_blank" title="{html.escape(nw["title"])}">'
                         f'{html.escape(nw["title"])}</a></div>')
        rk = "r1" if i == 1 else ("r2" if i == 2 else ("r3" if i == 3 else "rn"))
        cards.append(
            f'<div class="sm-card"><div class="sm-head {rk}"><div class="sm-ttl"><span class="sm-rk">{i}</span>'
            f'<span class="nm">{html.escape(str(s["name"]))}</span></div>'
            f'<span class="sm-pill" style="color:{UP if s["chg"] > 0 else (DOWN if s["chg"] < 0 else "#1C2430")}">{s["chg"]:+.1f}%</span></div>'
            f'<div class="sm-sub"><span><em class="nm2">{html.escape(str(s["name"]))} 강세 종목 · </em>거래대금 {_sm_eok(s["tv"])} · {s["n_up"]}/{s["n"]} 상승</span>'
            f'<span>{upd}</span></div>'
            f'{news_html}{"".join(first)}{more}</div>')
    st.markdown(SM_CSS + f'<div class="sm-wrap">{"".join(cards)}</div>'
                f'<div class="sm-legend">{html.escape(status)} · 섹터 등락 = 거래대금 가중 평균 · 거래대금 = 섹터 전체 합계 · '
                f'<span style="color:{UP};text-decoration:underline">빨간 이름</span> = 오늘 52주 신고가 · '
                f'<span class="sm-dot"></span> RS 70↑ + 정배열 · ⚠️ 20일선 +30%↑ 과열 · 빨간 거래대금 = 1,000억↑ · '
                f'막대 = 전일 종가(검은 선) 대비 저가~고가(꼬리)와 시가~현재가(몸통) · 이름을 누르면 차트 · 뉴스 = 섹터 대표(거래대금 1위 상승 종목)</div>',
                unsafe_allow_html=True)


# ─────────────────────────── 🧩 테마 쏠림 3열(첫 화면) ───────────────────────────
# 상승률 상위 · 거래대금 상위 · 외국인+기관 순매수 상위 — 열마다 '어느 테마에 몰렸나' 막대 + 요약 + 표
F3_PAL = ["#F28C0F", "#5B7083", "#E0457B", "#7C5CD6", "#159C88", "#2F7BE0"]
F3_MARKET_IDX = ("005930", "000660")          # 삼성전자·SK하이닉스 = 시장 지표(테마 비중에서 뺌)
F3_CSS = """<style>
.f3-wrap{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin:.3rem 0 .4rem}
.f3-col{min-width:0;display:flex;flex-direction:column}
.f3-ttl{display:flex;align-items:baseline;gap:6px;font-weight:800;font-size:.86rem;color:#1C2430;margin-bottom:6px}
.f3-ttl small{font-weight:500;font-size:.68rem;color:#8A93A0}
.f3-chip{display:inline-flex;align-items:center;gap:6px;background:#1C2430;color:#fff;border-radius:7px;padding:3px 10px;
font-size:.7rem;font-weight:700;margin-bottom:7px;align-self:flex-start}
.f3-chip b{color:#FFC04D}.f3-chip i{font-style:normal;opacity:.45}
.f3-bar{display:flex;height:22px;border-radius:7px;overflow:hidden;background:#E3E7EC}
.f3-bar span{display:flex;align-items:center;justify-content:center;color:#fff;font-size:.68rem;font-weight:800;
white-space:nowrap;overflow:hidden;min-width:0}
.f3-bar span.etc{background:#D5DBE2;color:#3A4450}
.f3-sum{font-size:.7rem;color:#5B6670;margin:5px 0 8px;min-height:1.1em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.f3-sum b{font-weight:800}
.f3-tbl{background:#fff;border:1px solid #E7E9EE;border-radius:10px;overflow:hidden}
.f3-h,.f3-r{display:grid;align-items:center;gap:6px;padding:0 10px}
.f3-tbl.c3 .f3-h,.f3-tbl.c3 .f3-r{grid-template-columns:minmax(0,1fr) 70px 58px 56px}
.f3-tbl.c4 .f3-h,.f3-tbl.c4 .f3-r{grid-template-columns:minmax(0,1fr) 50px 60px 50px 46px;gap:5px;padding:0 8px}
.f3-tbl.c4 .f3-tag{width:40px}
.f3-nb2{display:flex;flex-direction:column;align-items:flex-end;line-height:1.15;white-space:nowrap}
.f3-nb2 b{font-size:.72rem;font-weight:800}.f3-nb2 i{font-style:normal;font-size:.62rem;color:#8A93A0;font-weight:600}
.f3-px{display:flex;flex-direction:column;align-items:flex-end;line-height:1.15;white-space:nowrap}
.f3-px b{font-size:.76rem;font-weight:800;color:#1C2430}.f3-px i{font-style:normal;font-size:.66rem;font-weight:800}
.f3-bo{justify-self:end;font-size:.62rem;font-weight:800;border-radius:5px;padding:2px 5px;white-space:nowrap;line-height:1.3}
.f3-bo.brk{background:#D6333B;color:#fff}.f3-bo.hold{background:#FDE7E8;color:#D6333B}
.f3-bo.touch{background:#FFF1DC;color:#B26A00}.f3-bo.gap{color:#7A8490;font-weight:700;padding:2px 0}
.f3-bo.none{color:#B4BBC4;font-weight:600;padding:2px 0}
.f3-h{height:28px;font-size:.66rem;color:#8A93A0;font-weight:700;border-bottom:1px solid #EEF0F3;background:#FAFBFC}
.f3-h span:not(:first-child),.f3-r span.n{text-align:right}
a.f3-r{height:34px;text-decoration:none;color:#1C2430;border-bottom:1px solid #F2F3F6;border-left:3px solid transparent}
a.f3-r:hover{filter:brightness(.97)}
.f3-nm{display:flex;align-items:center;gap:5px;min-width:0}
.f3-nm b{font-weight:700;font-size:.8rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.f3-nm b.nh{color:#D6333B;text-decoration:underline}
.f3-dot{width:6px;height:6px;border-radius:50%;background:#2EAD5B;flex:none}.f3-dot.off{background:transparent}
.f3-tag{margin-left:auto;flex:none;font-size:.62rem;font-weight:700;border-radius:5px;padding:2px 0;width:58px;text-align:center;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.f3-tag.plain{background:#EEF1F4;color:#7A8490}
.f3-r span.n{font-size:.78rem;font-weight:800;white-space:nowrap}
.f3-r span.tv{font-size:.74rem;color:#7A8490;font-weight:600}.f3-r span.tv.big{color:#D6333B;font-weight:800}
.f3-r span.st{font-size:.68rem;color:#8A93A0;font-weight:600}
.f3-r span.nb{font-size:.72rem;font-weight:700}
.f3-r.dim b{color:#7A8490;font-weight:600}
.f3-read{margin-top:8px;border:1px solid #E7E9EE;border-radius:10px;background:#fff;padding:7px 10px;font-size:.66rem;color:#5B6670}
.f3-read p{margin:0 0 3px;font-weight:700;color:#8A93A0}
.f3-read div{display:grid;grid-template-columns:62px 1fr;gap:6px;line-height:1.55}
.f3-read div span:first-child{font-weight:700;color:#1C2430}
.f3-empty{padding:18px 10px;text-align:center;font-size:.72rem;color:#8A93A0}
@media (max-width:1000px){.f3-wrap{grid-template-columns:minmax(0,1fr)}}
@media (max-width:420px){.f3-tbl.c3 .f3-h,.f3-tbl.c3 .f3-r{grid-template-columns:minmax(0,1fr) 62px 52px 48px}
.f3-tbl.c4 .f3-h,.f3-tbl.c4 .f3-r{grid-template-columns:minmax(0,1fr) 50px 60px 50px 0}
.f3-tbl.c4 span.tv,.f3-tbl.c4 .f3-h span.tv{display:none}.f3-tag,.f3-tbl.c4 .f3-tag{width:46px}}
</style>"""


def _f3_frame(df: pd.DataFrame) -> pd.DataFrame:
    d = df[df["code"].map(data.is_kr) & pd.to_numeric(df["price"], errors="coerce").notna()].copy()
    if "halted" in d:
        d = d[d["halted"] != True]  # noqa: E712
    d = d.drop_duplicates("code")
    d["chg"] = pd.to_numeric(d["change"], errors="coerce")
    d["tv"] = pd.to_numeric(d.get("tv_live"), errors="coerce").fillna(0)
    op = pd.to_numeric(d.get("day_open"), errors="coerce")
    d["yang"] = (op.isna()) | (pd.to_numeric(d["price"], errors="coerce") >= op)      # 양봉(시가 없으면 통과)
    d["theme"] = d["group"].fillna("").astype(str)
    d.loc[d["code"].isin(F3_MARKET_IDX), "theme"] = "시장 지표"
    return d[d["chg"].notna()]


def _f3_share(sub: pd.DataFrame, w: str | None) -> list[tuple[str, float, float]]:
    """테마별 (이름, 비중, 값) — w=None이면 종목 수, 아니면 그 열의 합. 시장 지표·업종 아닌 칸은 비중에서 빼요."""
    s = sub[~sub["theme"].isin({"시장 지표", "", *data.NON_SECTOR_GROUPS})]
    if s.empty:
        return []
    v = s.groupby("theme").size() if w is None else s.groupby("theme")[w].sum()
    v = v[v > 0].sort_values(ascending=False)
    tot = float(sub["__base"].sum()) if "__base" in sub else float(v.sum())
    return [(k, float(x) / tot * 100 if tot else 0, float(x)) for k, x in v.items()]


def _f3_head(title: str, sub: str, chip: tuple[str, str], shares, cmap: dict, summary: str) -> str:
    segs, used = [], 0.0
    for k, p, _ in shares[:3]:
        if k in cmap and p >= 4:
            k_ = re.sub(r"\s*\(.*?\)\s*", "", k).strip() or k
            lab = f"{html.escape(k_)} {p:.0f}%" if p >= 14 else f"{p:.0f}%"
            segs.append(f'<span style="width:{p:.2f}%;background:{cmap[k]}" title="{html.escape(k)} {p:.1f}%">{lab}</span>')
            used += p
    rest = max(0.0, 100 - used)
    if rest > 0.5:
        segs.append(f'<span class="etc" style="width:{rest:.2f}%">{"기타 " if rest >= 14 else ""}{rest:.0f}%</span>')
    return (f'<div class="f3-ttl">▼ {title}<small>{sub}</small></div>'
            f'<div class="f3-chip"><b>{chip[0]}</b><i>|</i>{chip[1]}</div>'
            f'<div class="f3-bar">{"".join(segs)}</div><div class="f3-sum">{summary}</div>')


def _f3_name(r, cmap: dict) -> tuple[str, str]:
    """(이름 칸 HTML, 줄 배경 style)."""
    th = str(r["theme"])
    col = cmap.get(th)
    nh = r.get("days_since_high") == 0
    rs_ok = (r.get("rs") or 0) >= 70 and r.get("aligned") is True
    hot = (r.get("dist_ma20") or 0) >= 30
    short = re.sub(r"\s*\(.*?\)\s*", "", th).strip() or th            # '인바운드(카지노·면세…)' → '인바운드'
    tag = (f'<span class="f3-tag" style="background:{col};color:#fff" title="{html.escape(th)}">{html.escape(short)}</span>' if col else
           f'<span class="f3-tag plain" title="{html.escape(th)}">{html.escape(short or "-")}</span>')
    nm = (f'<span class="f3-nm"><b class="{"nh" if nh else ""}">{html.escape(str(r["name"]))}</b>'
          f'<i class="f3-dot{"" if rs_ok else " off"}"></i>{"⚠️" if hot else ""}{tag}</span>')
    style = f'background:{col}1A;border-left-color:{col}' if col else ""
    return nm, style


def _f3_chg(c: float) -> str:
    if c >= 29.5:
        return f'<span class="n" style="color:{UP}">상한가</span>'
    col = UP if c > 0 else (DOWN if c < 0 else "#1C2430")
    return f'<span class="n" style="color:{col}">{c:+.2f}%</span>'


def _f3_px(r) -> str:
    """현재가(위) + 등락률(아래) 한 칸."""
    c = float(r["chg"])
    col = UP if c > 0 else (DOWN if c < 0 else "#1C2430")
    ct = "상한가" if c >= 29.5 else f"{c:+.2f}%"
    return f'<span class="f3-px"><b>{fmt_price(r.get("price"), "KRW")}</b><i style="color:{col}">{ct}</i></span>'


def _f3_bo(r) -> str:
    """52주 신고가 돌파 여부 — 종가(장중엔 현재가) 기준, 직전 52주 최고가와 비교한 사실만.
    돌파 = 오늘 처음 넘음 · 돌파 N일 = 넘은 뒤 그 아래로 마감한 적 없음 · 찍고 밀림 = 오늘 장중엔 넘었는데 지금은 아래 ·
    -x% = 52주 최고가 대비 지금 위치(괴리율)."""
    get = r.get
    st_, days, nth = get("bo_status"), get("bo_days"), get("bo_nth")
    ath = bool(get("ath_d") == True)  # noqa: E712
    tip = ""
    if st_ == "유지" and days is not None and days == days:
        d = int(days)
        lv = get("bo_level")
        tip = f'직전 52주 최고가 {lv:,.0f} 돌파 · 그 뒤 그 아래 마감 없음' if lv and lv == lv else ""
        n_txt = f" · 52주 안 {int(nth)}번째 돌파" if nth is not None and nth == nth and int(nth) > 1 else ""
        if d <= 1:
            return f'<span class="f3-bo brk" title="오늘 돌파{n_txt} · {tip}">{"역대 돌파" if ath else "돌파"}</span>'
        return f'<span class="f3-bo hold" title="돌파 {d}거래일째{n_txt} · {tip}">돌파 {d}일</span>'
    th = get("to_high")
    if get("days_since_high") == 0:
        return (f'<span class="f3-bo touch" title="오늘 장중 52주 최고가를 넘었지만 지금 가격은 그 아래 — 아직 돌파 아님">'
                f'찍고 밀림</span>')
    gp = get("gap")
    if gp is not None and gp == gp:
        hi = get("high52")
        hi_t = f"52주 최고가 {hi:,.0f} 대비 {gp:+.1f}%" if hi and hi == hi else f"52주 최고가 대비 {gp:+.1f}%"
        up_t = f" · 신고가까지 +{th:.1f}% 올라야 함" if th is not None and th == th else ""
        return f'<span class="f3-bo gap" title="{hi_t}{up_t}">{gp:.1f}%</span>'
    return '<span class="f3-bo none" title="상장 1년 안 됐거나 일봉이 모자라 52주 판정 불가">-</span>'


def _f3_tv(v) -> str:
    return f'<span class="n tv{" big" if v >= 1e11 else ""}">{_sm_eok(v)}</span>'


def _f3_read(rows: list[tuple[str, str]]) -> str:
    return '<div class="f3-read"><p>읽는 법</p>' + "".join(f'<div><span>{a}</span><span>{b}</span></div>' for a, b in rows) + '</div>'


def render_flow3(df: pd.DataFrame, trends_all: dict | None):
    """첫 화면: 테마 쏠림 3열 — 오늘 어떤 테마에 '종목 수 · 돈 · 수급'이 몰렸는지 한눈에."""
    _hp_title("🧩 테마 쏠림 · 상승 확산 · 돈 · 수급")
    n_top = st.segmented_control("종목 수", [10, 20, 30], default=20, key="f3_n", label_visibility="collapsed",
                                 format_func=lambda n: f"상위 {n}") or 20
    d = tab_memo(f"f3_frame_{len(df)}", (), lambda: _f3_frame(df))
    if d is None or d.empty:
        st.caption("시세를 아직 못 받았어요.")
        return
    # ① 상승률 상위: 9%↑ · 양봉 · 거래대금 30억↑
    a = d[(d["chg"] >= 9) & d["yang"] & (d["tv"] >= 3e9)].sort_values(["chg", "tv"], ascending=False).head(int(n_top)).copy()
    a["__base"] = (~a["theme"].eq("시장 지표")).astype(float)   # (12/11 점검) ②·③처럼 신규상장·미분류도 분모에 — 예전엔 업종 있는 종목만 세서 %가 부풀었어요
    # ② 거래대금 상위(양봉)
    b = d[d["yang"] & (d["tv"] > 0)].sort_values("tv", ascending=False).head(int(n_top)).copy()
    b["__base"] = b["tv"].where(~b["theme"].eq("시장 지표"), 0)
    # ③ 외국인+기관 순매수 상위(최근 거래일)
    fl, fdate = [], None
    for c in d["code"]:
        t = (trends_all or {}).get(c)
        if t is None or getattr(t, "empty", True):
            continue
        s = data.trend_summary(t)
        f_, i_ = s.get("flow_외국인"), s.get("flow_기관")
        if f_ is None and i_ is None:
            continue
        # (12/11 점검) ▲/▽는 수급 날짜의 주가 변화로 — 예전엔 오늘 등락과 섞여 어제 수급에 오늘 화살표가 붙었어요
        tc = pd.to_numeric(t["close"], errors="coerce") if "close" in t else pd.Series(dtype=float)
        fchg = (float((tc.iloc[-1] / tc.iloc[-2] - 1) * 100)
                if len(tc) > 1 and tc.iloc[-2] > 0 and tc.iloc[-1] == tc.iloc[-1] else None)
        if s.get("flow_date") is not None:
            fl.append((c, float(f_ or 0), float(i_ or 0), fchg, pd.Timestamp(s["flow_date"]).normalize()))
    if fl:   # (12/24) 한 날짜끼리만: 절반 넘게 들어온 가장 최근 날짜 — 예전엔 한 종목만 새 날짜여도 옛 숫자에 새 날짜가 붙었어요
        fcnt = pd.Series([x[4] for x in fl]).value_counts()
        full = [k for k, n in fcnt.items() if n * 2 >= len(fl)]
        fdate = max(full) if full else fcnt.index[0]
        fl = [x for x in fl if x[4] == fdate]
    c3 = pd.DataFrame()
    if fl:
        fd = pd.DataFrame(fl, columns=["code", "f", "i", "fchg", "fdate"])
        fd["net"] = fd["f"] + fd["i"]
        c3 = d.merge(fd, on="code")
        c3 = c3[c3["net"] > 0].sort_values("net", ascending=False).head(int(n_top)).copy()
        c3["__base"] = c3["net"].where(~c3["theme"].eq("시장 지표"), 0)
    sa, sb_, sc = _f3_share(a, None), _f3_share(b, "tv"), (_f3_share(c3, "net") if len(c3) else [])
    # 테마 색: 세 열을 합쳐 비중이 큰 테마부터 같은 색(열이 달라도 같은 테마 = 같은 색)
    score: dict = {}
    for sh in (sa, sb_, sc):
        for k, p, _ in sh[:4]:
            score[k] = score.get(k, 0) + p
    cmap = {k: F3_PAL[i] for i, k in enumerate(sorted(score, key=lambda k: -score[k])[:len(F3_PAL)])}

    def summ(sh, total_txt, unit):
        parts = [f'<b style="color:{cmap.get(k, "#1C2430")}">{html.escape(k)} {unit(v)} ({p:.0f}%)</b>' if i == 0 else
                 f'{html.escape(k)} {unit(v)} ({p:.0f}%)' for i, (k, p, v) in enumerate(sh[:2])]
        return total_txt + (" 중 " + " · ".join(parts) if parts else "")

    # ① 열
    rows = []
    for _, r in a.iterrows():
        nm, sty = _f3_name(r, cmap)
        rows.append(f'<a class="f3-r" target="_self" href="?chart={html.escape(str(r["code"]))}" style="{sty}">'
                    f'{nm}{_f3_px(r)}{_f3_bo(r)}{_f3_tv(r["tv"])}</a>')
    col1 = (_f3_head("상승률 상위 주요 종목", "9%↑ · 양봉 · 30억↑", ("확산", "종목 수로 잼"), sa, cmap,
                     summ(sa, f"{len(a)}종목", lambda v: f"{v:.0f}종목"))
            + '<div class="f3-tbl c3"><div class="f3-h"><span>종목명 + 테마</span><span>현재가</span><span>신고가</span><span>거래대금</span></div>'
            + ("".join(rows) or '<div class="f3-empty">조건에 맞는 종목이 아직 없어요</div>') + '</div>'
            + _f3_read([("재는 것", "조건 맞는 종목 수"), ("뜻", "오른 종목이 한 테마에 몰렸나(확산)"),
                        ("조건", "등락 9%↑ · 양봉 · 거래대금 30억↑")]))
    # ② 열
    rows = []
    for _, r in b.iterrows():
        nm, sty = _f3_name(r, cmap)
        dim = " dim" if r["theme"] == "시장 지표" else ""
        rows.append(f'<a class="f3-r{dim}" target="_self" href="?chart={html.escape(str(r["code"]))}" style="{sty}">'
                    f'{nm}{_f3_px(r)}{_f3_bo(r)}{_f3_tv(r["tv"])}</a>')
    col2 = (_f3_head("거래대금 상위", "양봉", ("자금", "거래대금으로 잼"), sb_, cmap,
                     summ(sb_, f"전체 {_sm_eok(b['__base'].sum())}", _sm_eok))
            + '<div class="f3-tbl c3"><div class="f3-h"><span>종목명 + 테마</span><span>현재가</span><span>신고가</span><span>거래대금</span></div>'
            + "".join(rows) + '</div>'
            + _f3_read([("재는 것", "거래대금 합"), ("뜻", "테마에 돈이 쏠렸나"),
                        ("뺀 것", "시장 지표 2종목(삼성전자 · SK하이닉스)")]))
    # ③ 열
    _f3_price_day = pd.Timestamp(data.last_session_day()).date()
    rows = []
    for _, r in c3.iterrows():
        nm, sty = _f3_name(r, cmap)
        net, fchg, tv = r["net"], r["fchg"], r["tv"]
        arrow = ("" if fchg is None or fchg != fchg or fchg == 0 else
                 f'<span style="color:{UP}">▲</span>' if fchg > 0 else f'<span style="color:{DOWN}">▽</span>')
        same_day = r["fdate"] is not None and r["fdate"] == r["fdate"] and pd.Timestamp(r["fdate"]).date() == _f3_price_day
        strength = (net * 1e8 / tv * 100) if tv and same_day else None   # 강도는 수급 날짜 = 오늘 거래대금 날짜일 때만
        rows.append(f'<a class="f3-r" target="_self" href="?chart={html.escape(str(r["code"]))}" style="{sty}" '
                    f'title="외국인 {r["f"]:+,.0f}억 · 기관 {r["i"]:+,.0f}억">'
                    f'{nm}<span class="f3-nb2"><b style="color:{UP}">+{net:,.0f}억</b>'
                    f'<i>{arrow}{"" if strength is None else f" {min(strength, 999):.0f}%"}</i></span>'
                    f'{_f3_px(r)}{_f3_bo(r)}{_f3_tv(tv)}</a>')
    fd_txt = f"{pd.Timestamp(fdate):%m/%d} 기준" if fdate is not None else "불러오는 중"
    col3 = (_f3_head("외국인+기관 순매수 상위", fd_txt, ("수급", "순매수로 잼"), sc, cmap,
                     summ(sc, f"순매수 합계 {c3['__base'].sum():,.0f}억" if len(c3) else "수급 자료를 뒤에서 받는 중",
                          lambda v: f"{v:,.0f}억"))
            + '<div class="f3-tbl c4"><div class="f3-h"><span>종목명 + 테마</span><span title="위: 순매수 · 아래: ▲끌어올림/▽받치기 + 강도">순매수</span>'
              '<span>현재가</span><span>신고가</span><span class="tv">거래대금</span></div>'
            + ("".join(rows) or '<div class="f3-empty">수급 자료를 받는 중이에요(잠시 뒤 새로고침)</div>') + '</div>'
            + _f3_read([("재는 것", "외국인+기관 순매수 금액 합(최근 거래일)"), ("뜻", "큰손 돈이 어느 테마로 들어갔나"),
                        ("▲ 끌어올림", "순매수 + 그날 주가 상승"), ("▽ 받치기", "순매수인데 그날 주가 하락"),
                        ("강도", "순매수 칸 아래 % = 순매수 ÷ 그날 거래대금 — 수급 날짜가 오늘일 때만 보여요")]))
    st.markdown(F3_CSS + f'<div class="f3-wrap"><div class="f3-col">{col1}</div><div class="f3-col">{col2}</div>'
                f'<div class="f3-col">{col3}</div></div>'
                f'<div class="sm-legend">같은 테마 = 세 열 모두 같은 색 · 테마 = 세부 분류 · '
                f'<span style="color:{UP};text-decoration:underline">빨간 이름</span> = 오늘 52주 신고가 · '
                f'<span class="sm-dot"></span> RS 70↑ + 정배열 · ⚠️ 20일선 +30%↑ 과열 · 빨간 거래대금 = 1,000억↑ · '
                f'수급은 네이버 일별 집계(장중엔 전 거래일일 수 있어요) · 이름을 누르면 차트</div>'
                f'<div class="sm-legend"><b>신고가 칸</b> — 직전 52주 최고가와 현재가(장 마감 뒤엔 종가) 비교 · '
                f'<span class="f3-bo brk">돌파</span> 오늘 넘음(역대 돌파 = 상장 뒤 최고가도 넘음) · '
                f'<span class="f3-bo hold">돌파 N일</span> 넘은 뒤 N거래일째, 그 아래로 마감한 적 없음 · '
                f'<span class="f3-bo touch">찍고 밀림</span> 오늘 장중엔 넘었지만 지금은 아래(아직 돌파 아님) · '
                f'<b>-x%</b> 52주 최고가 대비 지금 위치(괴리율, -50% = 고점의 절반) · <b>-</b> 상장 1년 미만 등 판정 불가</div>',
                unsafe_allow_html=True)


def _pctv(r, k) -> float:
    prev, v = r.get("prev"), r.get(k)
    try:
        if prev and v and prev == prev and v == v:
            return (float(v) / float(prev) - 1) * 100
    except (TypeError, ValueError):
        pass
    return 0.0


def render_radar(df: pd.DataFrame):
    _hp_title("🧭 주도섹터 레이더")
    leaders = lead_groups(df)
    if leaders:
        body = "".join(
            f'<div class="chip"><div class="chip-top">'
            f'<span class="chip-group">{html.escape(g)}</span>'
            f'<span class="chip-count">{len(sub)}<small>종목</small></span></div>'
            f'<div class="chip-names">{_chip_leader(df, g)}{html.escape(", ".join(sub["name"]))}</div></div>'
            for g, sub in leaders
        )
    else:
        body = ('<div class="radar-empty">지금은 깐깐한 기준을 모두 통과한 주도섹터가 없어요 — 원칙상 신고가 돌파매매는 쉬는 구간. '
                '아래 \'아깝게 빠진 섹터\'에서 무엇이 모자란지 볼 수 있어요.</div>')
    rep = lead_report(df)
    miss = sorted(((g, x) for g, x in rep.items() if not x["ok"] and x["n"] >= 1), key=lambda t: (-t[1]["n"], -t[1]["n_raw"]))[:8]
    miss_html = ""
    if miss:
        miss_html = ('<details class="radar-miss"><summary>아깝게 빠진 섹터 ' + str(len(miss)) + '</summary>'
                     + "".join(f'<div><b>{html.escape(str(g))}</b> — {html.escape(" / ".join(x["why"]))}</div>' for g, x in miss)
                     + '</details>')
    r_ = data.LEAD_RULES
    st.markdown(
        f'<div class="radar"><div class="radar-title">주도섹터 레이더</div>'
        f'<div class="radar-rule">최근 {recent_days}거래일 52주 신고가 + 지금도 고가 {r_["hold_pct"]:.0f}% 안 · 시총 3,000억↑ · '
        f'거래대금 30억↑ 종목 {min_count}개↑ · 섹터 안 신고가 비율 {r_["min_ratio"] * 100:.0f}%↑(4개↑면 면제) · '
        f'섹터 RS 중앙값 {r_["min_med_rs"]}↑ · 대장주(거래대금 100억↑ 또는 시총 1조↑)</div>'
        f'<div class="chips">{body}</div>{miss_html}</div>',
        unsafe_allow_html=True,
    )
    st.markdown('<style>.radar-miss{margin-top:.5rem;font-size:.78rem;color:#51616C}.radar-miss summary{cursor:pointer;font-weight:700}'
                '.radar-miss div{margin:.15rem 0 0 .4rem}</style>', unsafe_allow_html=True)


def fmt_vol(v) -> str:
    """거래량 → '449만' / '3.5만' / '1.2억' / '8,512'."""
    if v is None or pd.isna(v):
        return "-"
    if v >= 1e8:
        return f"{v / 1e8:,.1f}억"
    if v >= 1e5:
        return f"{v / 1e4:,.0f}만"
    if v >= 1e4:
        return f"{v / 1e4:,.1f}만"
    return f"{v:,.0f}"


def _x_color(v) -> str:
    if v is None or pd.isna(v):
        return ""
    if v >= 2:
        return f"color: {UP}; font-weight: 800"
    if v >= 1.3:
        return f"color: {UP}; font-weight: 600"
    if v < 0.7:
        return f"color: {DOWN}"
    return ""


def _eok_num(v) -> str:
    """억원 값: 10억 미만은 소수 첫째 자리까지."""
    if v is None or pd.isna(v):
        return "-"
    return f"{v:+,.1f}" if abs(v) < 10 else f"{v:+,.0f}"


FLOW_HELP = ("네이버 종목별 투자자 매매동향의 순매수 수량 × 그날 종가로 환산한 추정 금액(억원). "
             "최근 거래일 값이고, 장중에는 전 거래일 값일 수 있어요. 5일은 최근 5거래일 합계예요.")


RS_HELP = ("종합 RS(1~99). 오닐 방식 가중 수익률(3개월 40% + 6·9·12개월 각 20%)을 보드 안 국내 종목끼리 순위 매긴 백분위. "
           "해외 종목은 해외 종목끼리. 전 종목 기준 사이트 RS와는 숫자가 다를 수 있어요")


def _bo_text(r) -> str | None:
    if r.get("bo_status") in ("유지", "이탈"):
        return f"{r['bo_status']} {int(r['bo_days'])}일"
    return None


def _bo_full(r) -> str:
    """돌파 상태 한 줄: '⭐ 첫 돌파 3일째' / '2번째 돌파 5일째' / '미돌파 · 이탈 4일'."""
    get = r.get if isinstance(r, dict) else (lambda k, d=None: getattr(r, k, d))
    st_, days, nth = get("bo_status"), get("bo_days"), get("bo_nth")
    if days is None or pd.isna(days):
        return "-"
    if st_ == "유지":
        if nth is not None and not pd.isna(nth) and int(nth) > 1:
            return f"{int(nth)}번째 돌파 {int(days)}일째"
        return f"⭐ 첫 돌파 {int(days)}일째"
    if st_ == "이탈":
        return f"미돌파 · 이탈 {int(days)}일"
    return "-"


BO_FULL_HELP = ("⭐ 첫 돌파 N일째 = 최근 52주 안에서 처음으로 종가가 직전 52주 최고가를 넘은 뒤 N거래일째(돌파일 = 1일째), "
                "그 뒤 한 번도 그 가격 아래에서 마감하지 않음. 2번째 돌파 = 52주 안에 한 번 돌파했다가 밀린 뒤 다시 돌파. "
                "미돌파 · 이탈 N일 = 지금의 52주 최고가 아래에서 마감한 지 N거래일")


def _bo_color(v):
    if not isinstance(v, str):
        return ""
    if v.startswith("⭐"):
        return f"color: {UP}; font-weight: 800"
    if "번째 돌파" in v:
        return f"color: {UP}; font-weight: 600"
    if v.startswith("미돌파"):
        return "color: #6B7A84"
    return ""


def _to_high_color(v):
    """신고가까지 남은 %: 3% 이내 진하게, 10% 이내 주황."""
    if v is None or pd.isna(v):
        return ""
    if v <= 3:
        return f"color: {UP}; font-weight: 800"
    if v <= 10:
        return "color: #C27C0E; font-weight: 700"
    return ""


def _nh_text(r, kind: str) -> str | None:
    """지금 봉이 신고가인 봉만 모아서 '일·주·월'처럼. 아무것도 아니면 None."""
    hit = [lab for k, lab in (("d", "일"), ("w", "주"), ("m", "월")) if r.get(f"{kind}_{k}") == True]  # noqa: E712
    return "·".join(hit) if hit else None


def _rs_color(v):
    if pd.isna(v):
        return ""
    if v >= 80:
        return f"color: {UP}; font-weight: 600"
    if v < 40:
        return f"color: {DOWN}"
    return ""


def render_table(f: pd.DataFrame):
    view = pd.DataFrame({
        "종목": [("⛔ " if h is True else "") + ("🥇 " if sf is True else "") + n
               for n, h, sf in zip(f["name"], f["halted"] if "halted" in f else [None] * len(f),
                                   f["sector_first"] if "sector_first" in f else [None] * len(f))],
        "코드": f["code"],
        "시장": f["market"],
        "분류": f["group"],
        "통화": f["currency"].map(lambda c: UNIT.get(c, c)),
        "현재가": f["price"],
        "시가총액(원)": f["cap_krw"],
        "등락률": f["change"],
        "거래량": f.get("vol_live"),
        "거래대금": f.get("tv_live"),
        "평소 대비": f.get("tv_x"),
        **({"외국인(억원)": f["flow_외국인"], "기관(억원)": f["flow_기관"], "개인(억원)": f["flow_개인"],
            "외국인 5일(억원)": f["flow5_외국인"], "기관 5일(억원)": f["flow5_기관"],
            "개인 5일(억원)": f["flow5_개인"]} if show_flow else {}),
        "52주 최고": f["high52"],
        "괴리율": f["gap"],
        "신고가까지": f["to_high"],
        "52주 위치": f["pos"],
        "신고가 후": f["days_since_high"],
        "돌파": f.apply(_bo_full, axis=1),
        "52주 신고가(일·주·월)": f.apply(lambda r: _nh_text(r, "nh52"), axis=1),
        "역대 신고가(일·주·월)": f.apply(lambda r: _nh_text(r, "ath"), axis=1),
        "섹터 순위": f.apply(lambda r: "-" if pd.isna(r["lead_rank"]) else
                         (f"👑 1/{int(r['lead_n'])}" if r["lead_rank"] == 1 and r["lead_ok"] else f"{int(r['lead_rank'])}/{int(r['lead_n'])}"), axis=1),
        "RS": f["rs"],
        "RS(1M)": f["rs_1m"],
        "RS(3M)": f["rs_3m"],
        "RS(6M)": f["rs_6m"],
        "ATR%(20일)": f["atr_pct"],
        "정배열": f["aligned"],
        "설명": f["desc"],
    })

    simple = st.toggle("간단히 보기", key="tbl_simple", help="꼭 볼 열만: 신고가까지 · 돌파 · RS · 섹터 순위 · 5일 수급")
    if simple:
        keep = ["종목", "현재가", "등락률", "거래량", "평소 대비", "신고가까지", "돌파", "RS", "섹터 순위", "분류", "시가총액(원)",
                "외국인 5일(억원)", "기관 5일(억원)", "52주 위치"]
        view = view[[c for c in keep if c in view.columns]]
    hot_mask = (pd.to_numeric(f["days_since_high"], errors="coerce") <= recent_days).values
    whole_rows = view.index[f["currency"].isin(["KRW", "JPY"]).values]
    flow_cols = [c for c in view.columns if c.endswith("(억원)")]
    for c in flow_cols:
        view[c] = pd.to_numeric(view[c], errors="coerce")

    def color_sign(v):
        if pd.isna(v) or v == 0:
            return ""
        return f"color: {UP}; font-weight: 600" if v > 0 else f"color: {DOWN}; font-weight: 600"

    pos_of = {ix: i for i, ix in enumerate(view.index)}

    def mark_new_high(row):
        hit = bool(hot_mask[pos_of[row.name]])
        return [f"background-color: {NEW_HIGH_BG}" if hit else ""] * len(row)

    _fmt = {
            "현재가": "{:,.2f}", "52주 최고": "{:,.2f}",
            "등락률": "{:+.2f}%", "괴리율": "{:.1f}%", "신고가까지": "{:+.1f}%",
            "시가총액(원)": data.format_krw,
            "신고가 후": "{:.0f}일", "52주 위치": "{:.0f}",
            "RS": "{:.0f}", "RS(1M)": "{:.0f}", "RS(3M)": "{:.0f}", "RS(6M)": "{:.0f}",
            "ATR%(20일)": "{:.1f}%",
            "거래량": fmt_vol, "거래대금": data.format_krw, "평소 대비": "{:.1f}배",
        }
    styled = (
        view.style
        .format({k: v for k, v in _fmt.items() if k in view.columns}, na_rep="-")
        .format("{:,.0f}", subset=pd.IndexSlice[whole_rows, [c for c in ("현재가", "52주 최고") if c in view.columns]], na_rep="-")
        .format(_eok_num, subset=flow_cols, na_rep="-")
        .map(color_sign, subset=["등락률"] + flow_cols)
        .map(lambda _: "font-weight: 600", subset=["종목", "RS"])
        .map(_rs_color, subset=[c for c in ("RS", "RS(1M)", "RS(3M)", "RS(6M)") if c in view.columns])
        .map(_bo_color, subset=["돌파"])
        .map(_to_high_color, subset=["신고가까지"])
        .map(_x_color, subset=[c for c in ("평소 대비",) if c in view.columns])
        .map(lambda v: f"color: {UP}; font-weight: 700" if isinstance(v, str) else "",
             subset=[c for c in ("52주 신고가(일·주·월)", "역대 신고가(일·주·월)") if c in view.columns])
        .apply(mark_new_high, axis=1)
    )
    codes_in_view = list(f["code"])

    def _pick_row():
        """한 번 누르면 아래 자세히 보기, 같은 종목을 한 번 더 누르면 🕯️ 차트 탭으로."""
        sel = st.session_state.get("list_table")
        rows = getattr(getattr(sel, "selection", None), "rows", None) or (sel or {}).get("selection", {}).get("rows", [])
        now = time.time()
        last = st.session_state.get("_list_last")
        code = codes_in_view[rows[0]] if rows and rows[0] < len(codes_in_view) else None
        # 선택된 줄을 한 번 더 누르면 선택이 풀리면서 여기로 와요 → 그게 '두 번 누르기'. (앱이 계산 중이면 늦게 올 수 있어서 넉넉히 30초)
        again = last is not None and now - last[1] < 30 and (code is None or code == last[0])
        if again:
            st.session_state["chart_code"] = last[0]
            st.session_state["main_tab_sel"] = "🕯️ 차트"
            st.session_state.pop("_list_last", None)
            return
        if code:
            st.session_state["detail_code"] = code
            st.session_state["chart_code"] = code
            st.session_state["_list_last"] = (code, now)

    st.caption("👆 종목 줄을 한 번 누르면 아래 '종목 자세히 보기', 같은 줄을 한 번 더 누르면 ‘종목 차트’ 탭으로 넘어가요. "
               "🥇 = 섹터에서 가장 먼저 신고가")
    st.dataframe(
        styled,
        hide_index=True,
        key="list_table", on_select=_pick_row, selection_mode="single-row",
        height=min(720, 36 * (len(view) + 1) + 4),
        column_config={
            "52주 위치": st.column_config.ProgressColumn(
                "52주 위치", min_value=0, max_value=100, format="%.0f",
                help="52주 최저가를 0, 최고가를 100으로 봤을 때 현재가 위치"),
            "괴리율": st.column_config.Column(help="현재가가 52주 최고가보다 몇 % 낮은지"),
            "신고가까지": st.column_config.Column(help="52주 최고가를 넘으려면 필요한 상승률"),
            "신고가 후": st.column_config.Column(help="52주 최고가를 찍은 뒤 지난 거래일 수. 0이면 오늘"),
            "시가총액(원)": st.column_config.Column(help="상장주식수 × 현재가, 원화 기준(조·억). 해외 종목은 환율로 환산. "
                                                           "상장주식수를 못 받은 종목은 '-'이고, 10분마다 다시 시도해요."),
            "통화": st.column_config.Column(help="현재가·52주 최고가의 단위. 국내는 원, 해외는 각 시장 통화"),
            "현재가": st.column_config.Column(help="통화 열의 단위예요"),
            "정배열": st.column_config.CheckboxColumn(help="현재가 > 20일선 > 60일선 > 120일선"),
            "종목": st.column_config.Column(pinned=True),
            "돌파": st.column_config.Column(help=BO_FULL_HELP),
            "52주 신고가(일·주·월)": st.column_config.Column(
                help="오늘 일봉·이번 주 주봉·이번 달 월봉 중 고가가 그 봉 직전 52주 최고가를 넘은 봉"),
            "역대 신고가(일·주·월)": st.column_config.Column(
                help="오늘 일봉·이번 주 주봉·이번 달 월봉 중 고가가 상장 이후 전체 최고가(월봉 기준)를 넘은 봉"),
            "RS": st.column_config.Column(help=RS_HELP),
            "RS(1M)": st.column_config.Column(help="단기 RS. 최근 1개월(21거래일) 수익률 순위(1~99)"),
            "RS(3M)": st.column_config.Column(help="최근 3개월(63거래일) 수익률 순위(1~99)"),
            "RS(6M)": st.column_config.Column(help="최근 6개월(126거래일) 수익률 순위(1~99)"),
            "ATR%(20일)": st.column_config.Column(help="최근 20거래일 평균 진폭 ÷ 현재가. 손절폭 잡을 때 참고(8%보다 크면 ATR로 확대)"),
            "설명": st.column_config.TextColumn(width="large"),
            **{c: st.column_config.Column(help=FLOW_HELP) for c in flow_cols},
        },
    )


def _n(v) -> str:
    return "-" if pd.isna(v) else f"{v:.0f}"


def _pct(v) -> str:
    return "-" if pd.isna(v) else f"{v:.1f}%"


CARD_STEP = 60   # 휴대폰 카드는 한 번에 60장씩(수백 장을 30초마다 다시 그리면 휴대폰이 버벅여요)


def _more_cards(limit: int):
    st.session_state["card_limit"] = limit + CARD_STEP


M_SORTS = ["신고가 가까운 순", "첫 돌파 우선", "RS 높은 순", "등락률 순"]


def _m_sorted(f: pd.DataFrame, how: str) -> pd.DataFrame:
    if how == "첫 돌파 우선":
        k = f.assign(_a=(f["bo_status"] != "유지").astype(int),
                     _b=pd.to_numeric(f.get("bo_nth"), errors="coerce").fillna(99),
                     _c=pd.to_numeric(f["bo_days"], errors="coerce").fillna(999))
        return k.sort_values(["_a", "_b", "_c", "to_high"]).drop(columns=["_a", "_b", "_c"])
    if how == "RS 높은 순":
        return f.sort_values("rs", ascending=False, na_position="last")
    if how == "등락률 순":
        return f.sort_values("change", ascending=False, na_position="last")
    return f.sort_values("to_high", ascending=True, na_position="last")


def _kflow(v) -> str:
    if v is None or pd.isna(v):
        return "-"
    color = UP if v > 0 else (DOWN if v < 0 else "#51616C")
    return f'<b style="color:{color}">{_eok_num(v)}</b>'


def render_cards(f: pd.DataFrame, n_hot: int, n_near: int, n_aligned: int, fins=None):
    """휴대폰 화면용 체크 리스트. 한 장에 꼭 볼 것만: 신고가까지 · 돌파 상태 · RS를 같은 자리에 크게."""
    kpis = (
        f'<div class="m-kpis"><div><span>종목</span><b>{len(f)}</b></div>'
        f'<div><span>최근 {recent_days}일 신고가</span><b>{n_hot}</b></div>'
        f'<div><span>10% 이내</span><b>{n_near}</b></div>'
        f'<div><span>돌파 유지</span><b>{int((f["bo_status"] == "유지").sum())}</b></div></div>'
    )
    st.markdown(kpis, unsafe_allow_html=True)
    how = st.radio("정렬", M_SORTS, horizontal=True, key="m_sort", label_visibility="collapsed")
    shown = _m_sorted(f[f["price"].notna()], how)
    limit = st.session_state.get("card_limit", CARD_STEP)
    total = len(shown)
    yr = data.now_kst().year
    cards = []
    for r in shown.head(limit).itertuples():
        hot = pd.notna(r.days_since_high) and r.days_since_high <= recent_days
        if pd.isna(r.change) or r.change == 0:
            chg = f'<span class="k-chg">{"-" if pd.isna(r.change) else "0.00%"}</span>'
        else:
            chg = f'<span class="k-chg" style="color:{UP if r.change > 0 else DOWN}">{r.change:+.2f}%</span>'
        th = r.to_high
        th_cls = "" if pd.isna(th) else ("hot" if th <= 3 else ("near" if th <= 10 else ""))
        bo = _bo_full(r)
        bo_cls = "first" if bo.startswith("⭐") else ("brk" if "번째 돌파" in bo else "off")
        bo_show = bo.replace("미돌파 · ", "") if bo != "-" else "돌파 전"
        crown = ' <span class="k-crown">👑 대장</span>' if (r.lead_rank == 1 and r.lead_ok) else ""
        sub = [html.escape(r.group)]
        if pd.notna(r.cap_krw):
            sub.append(f"{data.format_krw(r.cap_krw)}원")
        if pd.notna(r.lead_rank):
            sub.append(f"섹터 {int(r.lead_rank)}/{int(r.lead_n)}")
        if fins is not None and data.is_kr(r.code):
            og = data.op_growth(fins.get(r.code), yr)
            color = UP if og["op_up"] else ("#6B7A84" if og["op_up"] is None else DOWN)
            sub.append(f'<b style="color:{color}">{og["op_txt"]}</b>')
        if r.aligned:
            sub.append("정배열")
        ath = _nh_text(r._asdict(), "ath")
        if ath:
            sub.append(f'<b style="color:{UP}">역대 신고가 {ath}</b>')
        flow = ""
        if show_flow and pd.notna(getattr(r, "flow_date", None)):
            flow = (f'<div class="k-flow"><em>외 {_kflow(r.flow_외국인)}</em><em>기 {_kflow(r.flow_기관)}</em>'
                    f'<em>5일 외 {_kflow(r.flow5_외국인)}</em><em>기 {_kflow(r.flow5_기관)}</em></div>')
        cards.append(
            f'<a class="kcard{" hot" if hot else ""}" target="_self" href="?chart={r.code}">'
            f'<div class="k-top"><span class="k-name">{html.escape(r.name)}{crown}</span>'
            f'<span class="k-px">{fmt_price(r.price, r.currency)}{"" if r.currency == "KRW" else " " + r.currency} {chg}</span></div>'
            f'<div class="k-keys">'
            f'<div><small>신고가까지</small><b class="{th_cls}">{"-" if pd.isna(th) else f"{th:+.1f}%"}</b></div>'
            f'<div><small>돌파</small><b class="{bo_cls}">{html.escape(bo_show)}</b></div>'
            f'<div><small>RS</small><b class="{"rs" if pd.notna(r.rs) and r.rs >= 80 else ""}">{_n(r.rs)}</b></div>'
            f'</div>'
            f'<div class="k-sub">{" · ".join(sub)}</div>{flow}</a>'
        )
    st.markdown('<div class="kcards">' + "".join(cards) + "</div>", unsafe_allow_html=True)
    if total > limit:
        st.button(f"카드 더 보기 ({limit}/{total})", key="card_more", on_click=_more_cards, args=(limit,))
    st.caption("노란 카드 = 최근 신고가. 신고가까지: 빨강 3% 이내 · 주황 10% 이내. "
               "⭐ 첫 돌파 = 52주 안 첫 돌파(며칠째인지 함께). 카드를 누르면 종목 화면이 열려요. 수급은 억원.")


def render_stock_flow(code: str, trends: dict):
    """종목 자세히 보기의 수급 탭: 최근 20거래일 개인·외국인·기관 순매수(억원 추정)와 외국인 보유율."""
    if not data.is_kr(code):
        st.caption("해외 종목은 투자자별 매매동향을 제공하지 않아요.")
        return
    tr = trends.get(code)
    if tr is None:
        tr = data.fetch_stock_trend(code)
    if tr is None or tr.empty:
        st.caption("이 종목의 투자자별 매매동향을 불러오지 못했어요. 잠시 뒤 다시 열어 보세요.")
        return
    sm = data.trend_summary(tr)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric(f"외국인 ({sm['flow_date']:%m/%d})", _eok(sm["flow_외국인"]), f"5일 {_eok(sm['flow5_외국인'])}", delta_color="off")
    c2.metric(f"기관 ({sm['flow_date']:%m/%d})", _eok(sm["flow_기관"]), f"5일 {_eok(sm['flow5_기관'])}", delta_color="off")
    c3.metric(f"개인 ({sm['flow_date']:%m/%d})", _eok(sm["flow_개인"]), f"5일 {_eok(sm['flow5_개인'])}", delta_color="off")
    streak = []
    for k in ("외국인", "기관"):
        n = sm.get(f"streak_{k}") or 0
        if n:
            streak.append(f"{k} {abs(n)}일 연속 순{'매수' if n > 0 else '매도'}")
    hold = tr["외국인보유율"].dropna()
    c4.metric("외국인 보유율", f"{hold.iloc[-1]:.2f}%" if not hold.empty else "-",
              " · ".join(streak) if streak else None, delta_color="off")

    long = tr.melt("date", value_vars=[f"{k}금액" for k in data.INVESTORS], var_name="투자자", value_name="순매수")
    long["투자자"] = long["투자자"].str.replace("금액", "", regex=False)
    chart = (
        alt.Chart(long.dropna()).mark_bar()
        .encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", labelAngle=0, grid=False)),
            xOffset=alt.XOffset("투자자:N", sort=data.INVESTORS),
            y=alt.Y("순매수:Q", title="억원(추정)"),
            color=alt.Color("투자자:N", sort=data.INVESTORS,
                            scale=alt.Scale(domain=data.INVESTORS, range=["#9AA9B3", "#5B47F5", "#F2B134"]),
                            legend=alt.Legend(orient="bottom", title=None)),
            tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), "투자자:N", alt.Tooltip("순매수:Q", format="+,.1f")],
        )
        .properties(height=240, width="container")
    )
    st.altair_chart(chart)
    table = tr.sort_values("date", ascending=False).head(10)
    view = pd.DataFrame({
        "날짜": table["date"].dt.strftime("%m/%d"),
        "종가": table["close"],
        "외국인(주)": table["외국인"], "기관(주)": table["기관"], "개인(주)": table["개인"],
        "외국인(억)": table["외국인금액"], "기관(억)": table["기관금액"], "개인(억)": table["개인금액"],
        "외국인 보유율": table["외국인보유율"],
    })
    num = [c for c in view.columns if c not in ("날짜",)]
    for c in num:
        view[c] = pd.to_numeric(view[c], errors="coerce")
    sign_cols = ["외국인(주)", "기관(주)", "개인(주)", "외국인(억)", "기관(억)", "개인(억)"]
    st.dataframe(
        view.style.format({"종가": "{:,.0f}", "외국인 보유율": "{:.2f}%", **{c: "{:+,.0f}" for c in sign_cols[:3]},
                           **{c: "{:+,.1f}" for c in sign_cols[3:]}}, na_rep="-")
        .map(lambda v: "" if pd.isna(v) or v == 0 else f"color: {UP if v > 0 else DOWN}", subset=sign_cols),
        hide_index=True,
    )
    st.caption("네이버 증권 종목별 투자자 매매동향 기준. 금액은 순매수 수량 × 그날 종가로 환산한 추정치예요. "
               "연기금·투신 같은 기관 세부는 종목별로는 네이버가 주지 않고(한국거래소는 로그인 필요), "
               "시장 전체 기준으로 위쪽 '투자자별 순매수 자세히'에 보여줘요.")


@st.cache_data(ttl=300, show_spinner=False, max_entries=40)
def load_chart_all(code: str) -> dict:
    """(속도) 일·주·월봉을 한 번에 동시에 받아 둬요. 봉 종류를 바꿔도 다시 기다리지 않아요."""
    from concurrent.futures import ThreadPoolExecutor
    tfs = list(data.CHART_TF)
    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(zip(tfs, pool.map(lambda tf: data.fetch_chart(code, tf), tfs)))


def load_chart(code: str, tf: str) -> pd.DataFrame:
    return load_chart_all(code).get(tf, data.empty_frame())


MA_SET = {"일봉": ((5, "5일"), (20, "20일"), (60, "60일"), (120, "120일"), (200, "200일")),
          "주봉": ((5, "5주"), (10, "10주"), (30, "30주"), (52, "52주")),
          "월봉": ((3, "3개월"), (6, "6개월"), (12, "12개월"), (24, "24개월"))}
MA_COLORS = ("#E0672B", "#2E9D5B", "#7A4FD1", "#8A96A0", "#D6336C")
PERIODS = {"일봉": {"1개월": 21, "3개월": 63, "6개월": 126, "1년": 250, "2년": 500, "전체": None},
           "주봉": {"1년": 52, "2년": 104, "5년": 260, "전체": None},
           "월봉": {"5년": 60, "10년": 120, "전체": None}}


def candle_fig(b: pd.DataFrame, tf: str, n: int | None, show_ma: bool, show_vol: bool, line: float | None = None,
               currency: str = "KRW", show_tv: bool = False):
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    b = b.copy().reset_index(drop=True)
    for k, _ in MA_SET[tf]:
        b[f"ma{k}"] = b["close"].rolling(k).mean()
    if n:
        b = b.tail(n)
    x = pd.to_datetime(b["date"]).dt.strftime("%Y-%m" if tf == "월봉" else "%Y-%m-%d")
    panels = ["price"] + (["vol"] if show_vol else []) + (["tv"] if show_tv else [])
    heights = {1: [1.0], 2: [0.78, 0.22], 3: [0.68, 0.16, 0.16]}[len(panels)]
    fig = make_subplots(rows=len(panels), cols=1, shared_xaxes=True, vertical_spacing=0.025, row_heights=heights)
    up_mask = [c >= o for o, c in zip(b["open"], b["close"])]
    fmt = ",.0f" if currency in ("KRW", "JPY") else ",.2f"
    fig.add_trace(go.Candlestick(
        x=x, open=b["open"], high=b["high"], low=b["low"], close=b["close"], name="봉", showlegend=False,
        increasing=dict(line=dict(color=UP, width=1), fillcolor=UP),
        decreasing=dict(line=dict(color=DOWN, width=1), fillcolor=DOWN),
        hoverlabel=dict(namelength=0)), row=1, col=1)
    if show_ma:
        for (k, lab), c in zip(MA_SET[tf], MA_COLORS):
            fig.add_trace(go.Scatter(x=x, y=b[f"ma{k}"], name=lab, mode="lines", line=dict(color=c, width=1.3),
                                     hovertemplate=f"{lab} %{{y:{fmt}}}<extra></extra>"), row=1, col=1)
    if line and tf != "월봉":
        fig.add_hline(y=line, line=dict(color="#F2B134", width=1.4, dash="dash"), row=1, col=1,
                      annotation_text=f"52주 최고 {line:{fmt}}", annotation_position="top left",
                      annotation_font=dict(size=11, color="#B7861D"))
    colors = [UP if u else DOWN for u in up_mask]
    fig.update_yaxes(side="right", gridcolor="#EEF1F3", zeroline=False, tickfont=dict(size=12))
    fig.update_yaxes(tickformat=fmt, row=1, col=1)
    if show_vol:
        r = panels.index("vol") + 1
        fig.add_trace(go.Bar(x=x, y=b["volume"], marker_color=colors, opacity=0.55, name="거래량", showlegend=False,
                             hovertemplate="거래량 %{y:,.0f}<extra></extra>"), row=r, col=1)
        fig.update_yaxes(title_text="거래량", title_font=dict(size=12, color="#7A8A94"), tickformat="~s", row=r, col=1)
    if show_tv:
        r = panels.index("tv") + 1
        # 거래대금 ≈ 평균가((고+저+종)/3) × 거래량. 국내는 억원, 해외는 백만(현지 통화)
        typ = (b["high"] + b["low"] + b["close"]) / 3
        krw = currency == "KRW"
        tv = typ * b["volume"] / (1e8 if krw else 1e6)
        unit = "억" if krw else f"M {UNIT.get(currency, currency)}"
        fig.add_trace(go.Bar(x=x, y=tv, marker_color=colors, opacity=0.75, name="거래대금", showlegend=False,
                             hovertemplate=f"거래대금 %{{y:,.0f}}{unit}<extra></extra>"), row=r, col=1)
        fig.update_yaxes(title_text=f"거래대금({unit})", title_font=dict(size=12, color="#7A8A94"), tickformat=",.0f",
                         row=r, col=1)
    fig.update_xaxes(type="category", nticks=8, showgrid=False, rangeslider_visible=False, tickangle=0,
                     tickfont=dict(size=12), showspikes=True, spikemode="across", spikethickness=1, spikecolor="#A59BFA")
    fig.update_layout(height={1: 640, 2: 780, 3: 900}[len(panels)], margin=dict(l=4, r=4, t=36, b=6),
                      hovermode="x unified", dragmode="pan", plot_bgcolor="#FFFFFF", paper_bgcolor="#FFFFFF",
                      hoverlabel=dict(font_size=13),
                      legend=dict(orientation="h", y=1.05, x=0, font=dict(size=13)),
                      font=dict(family="Pretendard, Malgun Gothic, sans-serif", size=13))
    return theme.style_fig(fig)


def _fig_phone(fig, height: int):
    """휴대폰용: 여백·글자를 줄이고 봉 그림을 칸 가득 채워요."""
    fig.layout.annotations = ()                             # 52주 최고 값은 위 숫자 칸에 있어요
    fig.update_yaxes(title_text="", tickfont=dict(size=10), nticks=6, ticklen=0)
    xs = list(fig.data[0].x)                                # 날짜는 'YY.MM' 네 곳만, 봉은 왼쪽 끝부터 오른쪽 끝까지
    at = sorted({int(len(xs) * f) for f in (0.12, 0.38, 0.64, 0.88)}) if len(xs) > 8 else list(range(len(xs)))
    fig.update_xaxes(tickfont=dict(size=10), tickangle=0, automargin=False, range=[-0.8, len(xs) - 0.2],
                     tickmode="array", tickvals=[xs[i] for i in at], ticktext=[(str(xs[i])[2:7] if len(xs) > 45 else str(xs[i])[5:10]).replace("-", ".") for i in at])
    top = max((float(v) for v in fig.data[0].high if v == v), default=0)
    fig.update_yaxes(automargin=False)
    fig.update_traces(line_width=1.1, selector=dict(type="scatter"))
    fig.update_traces(showlegend=False)
    return fig.update_layout(height=height, margin=dict(l=2, r=12 + 6 * len(f"{top:,.0f}"), t=8, b=28), hoverlabel=dict(font_size=11), bargap=0.15)


def _ma_legend(tf: str) -> str:
    """이동평균선 색 안내 한 줄(휴대폰은 그림 안 범례가 봉을 가려서 밖에 둬요)."""
    return '<div class="ma-l">' + "".join(f'<span><i style="background:{c}"></i>{lab}</span>' for (_, lab), c in zip(MA_SET[tf], MA_COLORS)) + "</div>"


def candle_chart(code: str, currency: str = "KRW", quote: dict | None = None, high52: float | None = None,
                 key: str = "cc", is_index: bool = False):
    """일봉·주봉·월봉 캔들 + 이동평균 + 거래량. 국내 종목은 실시간 시세로 마지막 봉을 갱신해요."""
    ph = _phone()
    show_opts = ["이동평균", "거래량"] if is_index else ["이동평균", "거래량", "거래대금"]
    if ph:                                                  # 휴대폰: 봉·기간 두 줄만 두고 바로 차트, 표시 고르기는 차트 아래
        with st.container(key=f"{key}_mbar"):
            tf = st.segmented_control("봉 종류", list(data.CHART_TF), default="일봉", required=True, key=f"{key}_tf", width="stretch", label_visibility="collapsed") or "일봉"
            periods = PERIODS[tf]
            default_p = {"일봉": "1년", "주봉": "2년", "월봉": "10년"}[tf]
            per = st.segmented_control("기간", list(periods), default=default_p, required=True, key=f"{key}_per_{tf}", width="stretch", label_visibility="collapsed") or default_p
        opts = st.session_state.get(f"{key}_opts2", show_opts[:2]) or []
        with st.spinner("차트를 불러오는 중이에요."):
            bars = load_chart(code, tf)
        if bars is None or bars.empty:
            st.info("이 종목의 봉 데이터를 받지 못했어요. 잠시 뒤 다시 시도해 보세요.")
            return
        fig = candle_fig(data.chart_with_live(bars, quote, tf), tf, periods[per], "이동평균" in opts, "거래량" in opts, high52, currency, "거래대금" in opts)
        _fig_phone(fig, 380 + 70 * (("거래량" in opts) + ("거래대금" in opts) - 1))
        if "이동평균" in opts:
            st.markdown(_ma_legend(tf), unsafe_allow_html=True)
        if not chart_draw.render(fig, code, tf, currency, key=key, phone=True):
            st.plotly_chart(fig, key=f"{key}_fig", config={"displayModeBar": False})
        with st.container(key=f"{key}_mopt"):
            st.segmented_control("표시", show_opts, selection_mode="multi", default=show_opts[:2], key=f"{key}_opts2", width="stretch", label_visibility="collapsed")
        st.caption("점선은 52주 최고예요. 차트를 누르면 그날 값이 나오고, ‘확대’를 고르면 두 손가락으로 키울 수 있어요.")
        return
    with st.container(key=f"{key}_bar"):
        c1, c2, c3 = st.columns([1.0, 2.0, 1.6], gap="medium")
        tf = c1.segmented_control("봉 종류", list(data.CHART_TF), default="일봉", required=True, key=f"{key}_tf",
                                  width="stretch") or "일봉"
        periods = PERIODS[tf]
        default_p = {"일봉": "1년", "주봉": "2년", "월봉": "10년"}[tf]
        per = c2.segmented_control("기간", list(periods), default=default_p, required=True, key=f"{key}_per_{tf}",
                                   width="stretch") or default_p
        opts = c3.segmented_control("표시", show_opts, selection_mode="multi",
                                    default=show_opts, key=f"{key}_opts2", width="stretch") or []
    with st.spinner("차트를 불러오는 중이에요."):
        bars = load_chart(code, tf)
    if bars is None or bars.empty:
        st.info("이 종목의 봉 데이터를 받지 못했어요. 잠시 뒤 다시 시도해 보세요.")
        return
    bars = data.chart_with_live(bars, quote, tf)
    fig = candle_fig(bars, tf, periods[per], "이동평균" in opts, "거래량" in opts, high52, currency, "거래대금" in opts)
    # 차트 위에 수평선·추세선·형광펜을 그리고 지울 수 있어요(그린 것은 이 브라우저에 종목별로 저장)
    drawn = chart_draw.render(fig, code, tf, currency, key=key)
    if not drawn:
        st.plotly_chart(fig, key=f"{key}_fig", config={"displaylogo": False, "scrollZoom": True,
                                                       "modeBarButtonsToRemove": ["select2d", "lasso2d", "autoScale2d"]})
    st.caption(("위 도구로 수평선·추세선·형광펜을 그리고 지우개로 지워요. 그린 것은 이 브라우저에 종목별로 저장돼요(PC·휴대폰 따로). "
                if drawn else "") + "더블클릭하면 원래대로. 거래대금은 평균가×거래량으로 계산한 추정치예요. "
               + ("마지막 봉은 실시간 시세로 갱신돼요." if quote else "해외 종목은 야후 일봉 기준이에요."))


@st.cache_data(ttl=3600, show_spinner=False, max_entries=200)
def naver_search(q: str) -> list[tuple[str, str]]:
    try:
        return data.search_stock(q)[:12]
    except Exception:
        return []


def _rep_status():
    key, token = _secret("ANTHROPIC_API_KEY"), _secret("GITHUB_TOKEN")
    repo = _secret("GITHUB_REPO", "kimgun124-boop/very")
    return {"ai": bool(key), "key": key, "model": _secret("ANTHROPIC_MODEL", reports.DEFAULT_MODEL),
            "gh": bool(token), "token": token, "repo": repo, "branch": _secret("GITHUB_BRANCH") or None,
            "pw": _secret("APP_PASSWORD")}


def _persist(store: dict, stt: dict) -> tuple[bool, str]:
    reports.save_local(store)
    if stt["gh"]:
        return reports.save_github(store, stt["token"], stt["repo"], stt["branch"])
    return True, "이 서버에만 임시로 저장했어요(앱을 다시 켜면 사라질 수 있어요)."


@st.fragment
def render_reports_tab():
    """📥 리포트: 앱에서 직접 리포트를 넣으면 종목을 뽑아 보드에 붙여요."""
    stt = _rep_status()
    board = {s["code"]: s for s in STOCKS}
    by_name = {s["name"]: s for s in STOCKS}

    st.markdown('<div class="sec-h"><b>📥 리포트 넣기</b><span>PDF·캡처 이미지·글을 넣으면 종목을 뽑아 보드에 붙여요</span></div>',
                unsafe_allow_html=True)
    badges = [("AI 분석", stt["ai"], "켜짐" if stt["ai"] else "꺼짐 · 이름 맞추기로 분석"),
              ("영구 저장", stt["gh"], "GitHub 저장소" if stt["gh"] else "꺼짐 · 앱 재시작 시 사라질 수 있음"),
              ("비밀번호", bool(stt["pw"]), "설정됨" if stt["pw"] else "없음 · 누구나 추가 가능")]
    st.markdown('<div class="rp-badges">' + "".join(
        f'<span class="rp-badge {"on" if ok else "off"}"><b>{lab}</b> {txt}</span>' for lab, ok, txt in badges) + "</div>",
        unsafe_allow_html=True)
    with st.expander("⚙️ 처음 한 번 설정하기 (AI 분석 · 영구 저장 · 비밀번호)", expanded=not (stt["ai"] and stt["gh"])):
        st.markdown(
            "Streamlit 앱 오른쪽 아래 **Manage app → ⋮ → Settings → Secrets** 칸에 아래처럼 넣고 저장하세요.\n\n"
            "```toml\nANTHROPIC_API_KEY = \"sk-ant-...\"   # AI 분석(이미지·스캔 PDF도 읽음)\n"
            "GITHUB_TOKEN = \"github_pat_...\"     # 넣은 리포트를 저장소에 영구 저장\n"
            "GITHUB_REPO = \"kimgun124-boop/very\"\n"
            "APP_PASSWORD = \"원하는 비밀번호\"      # 나만 리포트를 넣을 수 있게\n```\n"
            "- **ANTHROPIC_API_KEY**: [Claude Console](https://console.anthropic.com)에서 발급해요. "
            "Claude 구독과 별도로 쓴 만큼 요금이 나가요. 없으면 '이름 맞추기'로만 분석해요(글자로 된 PDF·글만).\n"
            "- **GITHUB_TOKEN**: GitHub → Settings → Developer settings → Fine-grained tokens → "
            "저장소 very만 고르고 **Contents: Read and write** 권한으로 만들어요. 없으면 앱을 다시 켤 때 넣은 리포트가 사라질 수 있어요.\n"
            "- **APP_PASSWORD**: 앱 주소를 아는 누구나 리포트를 넣거나 API 요금을 쓰지 못하게 막아요. 꼭 넣는 걸 권해요.")

    if stt["pw"] and not st.session_state.get("rep_ok"):
        pw = st.text_input("비밀번호", type="password", key="rep_pw")
        if pw and pw == stt["pw"]:
            st.session_state["rep_ok"] = True
            _rerun_frag()
        elif pw:
            st.error("비밀번호가 달라요.")
        _render_saved_reports(stt, editable=False)
        return

    # ① 넣기 → AI가 읽기 → 알아서 분류 → 바로 반영
    with st.container(border=True, key="rp_box_in"):
        st.markdown("**① 리포트 넣기** — PDF·캡처를 올리면 바로 읽고, 보드 분류에 맞춰 알아서 넣어요. 따로 고르거나 뺄 필요 없어요.")
        files = st.file_uploader("파일", type=["pdf", "png", "jpg", "jpeg", "webp", "txt", "md", "html"],
                                 accept_multiple_files=True, key="rep_files",
                                 help="PDF 여러 개, 캡처 이미지 여러 장을 한꺼번에 넣어도 돼요. 올리는 순간 분석이 시작돼요.")
        text = st.text_area("또는 글 붙여넣기", height=100, key="rep_text",
                            placeholder="리포트 본문, 텔레그램 요약, 기사 내용 등을 붙여넣고 '분석하기'를 누르세요.")
        methods = (["🤖 AI로 분석"] if stt["ai"] else []) + ["🔎 이름 맞추기"]
        c1, c2, c3 = st.columns([2, 1.3, 1])
        method = c1.segmented_control("분석 방법", methods, default=methods[0], required=True, key="rep_method")
        review = c2.toggle("반영 전에 확인", value=False, key="rep_review",
                           help="끄면(기본) 분석 즉시 반영돼요. 켜면 뽑은 종목을 표로 보고 고친 뒤 반영해요.")
        go = c3.button("🔍 분석하기", type="primary", width="stretch", disabled=not (files or text.strip()))
        if not stt["ai"]:
            st.caption("AI 키가 없어서 본문에 나온 상장사 이름을 찾아요. 이미지·스캔 PDF는 AI 분석에서만 읽을 수 있어요.")
    payload = [(f.name, f.getvalue()) for f in (files or [])]
    sig = hashlib.sha1(b"".join(n.encode() + raw for n, raw in payload)).hexdigest() if payload else ""
    done = st.session_state.setdefault("rep_done_sigs", set())
    if payload and sig not in done and not go:
        go = True                                       # 파일을 올리면 버튼 없이 바로 분석
    if go:
        done.add(sig)
        store = reports.load_local()
        if method.startswith("🤖"):
            with st.spinner("AI가 리포트를 읽고 종목을 뽑아 분류하는 중이에요. 분량에 따라 30초~2분 걸려요."):
                res, err = reports.ai_extract(stt["key"], payload, text, stt["model"], sectors=SECTOR_ORDER,
                                              groups=sorted({s["group"] for s in STOCKS if s.get("group")}),
                                              themes=reports.known_themes(store))
            if err:
                st.error(err)
                return
            meta = {k: res.get(k, "") for k in ("title", "broker", "date", "summary", "theme")}
            rows = res.get("stocks") or []
        else:
            with st.spinner("본문에서 상장사 이름을 찾는 중이에요."):
                body = "\n".join(reports.file_text(n, raw) for n, raw in payload) + "\n" + text
                if not body.strip():
                    st.error("글자를 읽지 못했어요. 이미지·스캔 PDF는 AI 분석이 필요해요.")
                    return
                # 한 번만 스친 이름(보령·하이브처럼 일반 낱말과 겹치는 이름)은 오인식이 많아서 두 번 이상 나온 종목만
                rows = [r for r in reports.match_stocks(body, STOCKS, reports.krx_listing()) if r.get("count", 0) >= 2]
                for r in rows:
                    r["importance"] = "상" if r.get("count", 0) >= 3 else ("중" if r.get("count", 0) >= 2 else "하")
                first = (payload[0][0].rsplit(".", 1)[0] if payload else body.strip().split("\n")[0])[:30]
                meta = {"title": first, "broker": "", "date": now_date(), "summary": "", "theme": ""}
        draft = _rep_classify(rows, meta, store, board, by_name)
        source = ", ".join(n for n, _ in payload) or "붙여넣은 글"
        if review:
            st.session_state["rep_draft"] = {"meta": meta, "rows": draft, "source": source}
        else:
            pick = [r for r in draft if r["넣기"] and r["코드"]]
            if not pick:
                st.warning("넣을 종목을 찾지 못했어요. '반영 전에 확인'을 켜고 다시 분석해 보세요.")
                return
            _rep_commit(meta, pick, source, stt)
            return

    # ② (확인 모드) 고치기 → 반영
    dr = st.session_state.get("rep_draft")
    if dr:
        with st.container(border=True, key="rp_box_edit"):
            st.markdown(f"**② 뽑은 종목 확인하기** — {len(dr['rows'])}개. 분류는 이미 맞춰 두었어요. 틀린 것만 고치세요.")
            c1, c2, c3, c4 = st.columns([2.2, 1, 1, 1])
            title = c1.text_input("리포트 제목", dr["meta"].get("title", ""), key="rep_title")
            broker = c2.text_input("증권사·출처", dr["meta"].get("broker", ""), key="rep_broker")
            rdate = c3.text_input("날짜", dr["meta"].get("date", ""), key="rep_date", placeholder="26.09.28")
            theme = c4.text_input("테마", dr["meta"].get("theme", ""), key="rep_theme")
            summary = st.text_area("핵심 요약", dr["meta"].get("summary", ""), height=80, key="rep_summary")
            edited = st.data_editor(
                pd.DataFrame(dr["rows"], columns=["넣기", "종목명", "코드", "산업", "세부 분류", "한 줄 설명", "리포트 포인트", "보드에 있음"]),
                key="rep_editor", hide_index=True, num_rows="dynamic", width="stretch",
                column_config={
                    "넣기": st.column_config.CheckboxColumn(width="small"),
                    "코드": st.column_config.TextColumn(help="국내 6자리 코드, 해외는 야후 티커(NVDA, 6857.T)", width="small"),
                    "산업": st.column_config.SelectboxColumn(options=SECTOR_ORDER, required=True),
                    "한 줄 설명": st.column_config.TextColumn(width="large"),
                    "리포트 포인트": st.column_config.TextColumn(width="large"),
                    "보드에 있음": st.column_config.CheckboxColumn(disabled=True, width="small"),
                })
            pick = edited[edited["넣기"] == True]  # noqa: E712
            no_code = pick[pick["코드"].fillna("").astype(str).str.strip() == ""]
            if len(no_code):
                st.warning("코드가 비어 있는 종목은 빠져요: " + ", ".join(no_code["종목명"].astype(str)))
            c1, c2 = st.columns([3, 1])
            c1.caption(f"넣을 종목 {len(pick) - len(no_code)}개 · 이미 있는 종목은 태그와 메모만 붙어요")
            if c2.button("✅ 앱에 반영", type="primary", width="stretch", disabled=not title.strip()):
                meta = {"title": title, "broker": broker, "date": rdate, "summary": summary, "theme": theme}
                rows = [r for r in pick.to_dict("records") if str(r.get("코드") or "").strip()]
                st.session_state.pop("rep_draft", None)
                _rep_commit(meta, rows, dr["source"], stt)
            if st.button("취소", key="rep_cancel"):
                st.session_state.pop("rep_draft", None)
                _rerun_frag()
    if st.session_state.get("rep_saved_msg"):
        st.success(st.session_state.pop("rep_saved_msg"))
    _render_saved_reports(stt, editable=True)


def _rep_classify(rows: list[dict], meta: dict, store: dict, board: dict, by_name: dict) -> list[dict]:
    """AI·이름 맞추기 결과에 코드를 붙이고, 보드 분류 → 전에 배운 분류 → AI 힌트 순서로 산업·세부 분류를 정해요."""
    learned = store.get("learned", {})
    learned_by_name = {v.get("name"): k for k, v in learned.items() if v.get("name")}
    need = [r.get("name") for r in rows if not r.get("code") and r.get("name") and r.get("name") not in by_name
            and r.get("name") not in learned_by_name and (r.get("market") in (None, "", "KR"))]
    found, _miss = data.resolve_codes(tuple(need)) if need else ({}, {})
    out, seen = [], set()
    for r in rows:
        name = str(r.get("name") or "").strip()
        code = (str(r.get("code") or "").strip().upper() or found.get(name, "") or (by_name.get(name) or {}).get("code", "")
                or learned_by_name.get(name, ""))
        if re.fullmatch(r"\d{1,6}", code):
            code = code.zfill(6)
        if code and code in seen:
            continue
        seen.add(code)
        on = board.get(code)
        sector, group, desc = reports.classify(r, code, board, learned, store.get("themes", {}), meta.get("theme", ""),
                                               STOCKS, SECTOR_ORDER, list(GROUP_ORDER))
        keep = r.get("importance", "상") != "하" or bool(on) or code in learned
        out.append({"넣기": keep, "종목명": on["name"] if on else name, "코드": code, "산업": sector, "세부 분류": group,
                    "한 줄 설명": desc, "리포트 포인트": r.get("point") or "", "보드에 있음": bool(on)})
    return out


def _rep_commit(meta: dict, rows: list[dict], source: str, stt: dict):
    """리포트를 저장(같은 리포트면 바꿔 끼움)하고, 분류를 배워 두고, 보드에 바로 반영해요."""
    stocks_out = [{"name": str(r["종목명"]).strip(), "code": str(r["코드"]).strip(), "sector": r["산업"],
                   "group": str(r["세부 분류"] or "리포트 추가").strip(), "desc": str(r["한 줄 설명"] or "").strip(),
                   "point": str(r["리포트 포인트"] or "").strip()} for r in rows]
    title = (meta.get("title") or source or "리포트").strip()
    store = reports.load_local()
    rep = reports.new_report(title, meta.get("broker", ""), meta.get("date", ""), meta.get("summary", ""), stocks_out,
                             source, meta.get("theme", ""))
    how = reports.upsert(store, rep)
    reports.learn(store, rep)
    ok, msg = _persist(store, stt)
    if not ok:
        st.error(msg)
        return
    n_new = sum(1 for x in stocks_out if x["code"] not in {s["code"] for s in STOCKS})
    th = f" · 테마 '{rep['theme']}'로 묶음" if rep.get("theme") else ""
    st.session_state["rep_saved_msg"] = (f"'{title}' {len(stocks_out)}종목을 {'다시 반영' if how == 'updated' else '보드에 반영'}했어요 "
                                         f"(새 종목 {n_new}개{th}). 왼쪽 '리포트 · 테마 태그'에서 볼 수 있어요.")
    st.success(st.session_state["rep_saved_msg"] + " 보드에 반영하는 중이에요…")
    time.sleep(0.6)
    st.rerun(scope="app")


# ─────────────────────────── 💼 내 보유 ───────────────────────────
@st.cache_data(ttl=600, show_spinner=False, max_entries=60)
def load_evidence(code: str, name: str) -> dict:
    if data.MOCK:
        return holdings.mock_gather(code, name)
    return holdings.gather(code, name, data.is_kr(code))


def _persist_holdings(store: dict, stt: dict) -> tuple[bool, str]:
    holdings.save_local(store)
    if stt["gh"]:
        return reports.save_github(store, stt["token"], stt["repo"], stt["branch"], path="user_holdings.json")
    return True, "이 서버에만 임시로 저장했어요(앱을 다시 켜면 사라질 수 있어요)."


def _hold_groups(df: pd.DataFrame, hs: list) -> dict:
    """보유 종목을 보드 세부분류로 묶기 — 깡토: 같은 섹터 정찰병 우르르 점검용."""
    gmap = dict(zip(df["code"], df["group"])) if "group" in df else {}
    out: dict = {}
    for h in hs or []:
        g = gmap.get(h.get("code"))
        if g:
            out.setdefault(g, []).append(h.get("name") or h.get("code"))
    return out


def _hold_context(df: pd.DataFrame) -> dict:
    hist = load_indexes()
    parts, oks = [], []
    for name, sym in data.MARKETS.items():
        sm = data.index_summary(hist.get(sym, (data.empty_frame(), None))[0])
        ok = None if not sm or sm.get("above60") is None else bool(sm["above60"])
        oks.append(ok)
        parts.append(f"{name} " + ("-" if ok is None else f"60일선 {'위' if ok else '아래'} {sm['dist60']:+.1f}%"))
    sm_money = data.sector_money(df, "group") if "tv_live" in df else pd.DataFrame()
    dist = {name: holdings.distribution_days(hist.get(sym, (None, None))[0]) for name, sym in data.MARKETS.items()}
    vol_days = 0
    for sym in data.MARKETS.values():
        ih = hist.get(sym, (None, None))[0]
        if ih is not None and len(ih) > 21:
            ch = pd.to_numeric(ih["close"], errors="coerce").pct_change().tail(20).abs() * 100
            vol_days = max(vol_days, int((ch >= 3).sum()))
    return {"vol_mode": vol_days >= 3, "vol_days": vol_days,
            "ladder": (holdings.load().get("settings") or {}).get("ladder", "원칙"),
            "dist_days": {k: v for k, v in dist.items() if v is not None},
            "n_above60": sum(1 for x in oks if x),
            "market_ok": None if None in oks else all(oks), "market_text": " · ".join(parts),
            "idx_rs": {n: data.index_rs(hist.get(sym, (data.empty_frame(), None))[0], df).get("rs")
                       for n, sym in data.MARKETS.items()},
            "leaders": {g for g, _ in lead_groups(df)},
            "peers": {p["group"]: p for p in load_peers(df)},
            "mkt_sig": {n: (m and {k: m[k] for k in ("state", "state_txt", "em", "day", "dd", "q50", "q80")}) for n, m in market_signals().items()},
            "sector_x": dict(zip(sm_money["sector"], sm_money["x"])) if len(sm_money) else {}}


def _hold_metrics(code: str, df: pd.DataFrame, quotes: dict, name: str = "") -> tuple[dict, pd.DataFrame, dict | None]:
    """보드에 있으면 보드 지표를, 없으면 일봉으로 바로 계산해요."""
    quote = quotes.get(code)
    if quote is None and data.is_kr(code):
        quote = load_quotes((code,))[0].get(code)
    bars = load_chart(code, "일봉")
    bars_live = data.chart_with_live(bars, quote if data.is_kr(code) else None, "일봉")
    hit = df[df["code"] == code]
    if len(hit):
        m = hit.iloc[0].to_dict()
    else:
        m = data.compute_metrics(bars, quote) if bars is not None and not bars.empty else {}
    if data.is_kr(code):                       # 펀더멘털(연간 영업이익·EPS·컨센서스)과 수급(외국인·기관)
        m["_fins"] = load_fin_one(code)
        m["_flow"] = load_trends((code,)).get(code)
    m["_news"] = load_evidence(code, name or m.get("name") or code)   # 최신 뉴스·증권사 리포트(10분마다)
    return m, bars_live, quote


@st.cache_data(ttl=43200, show_spinner=False, max_entries=300)
def load_fin_one(code: str):
    return data.fetch_financials(code)


LEVEL_COLOR = {"red": ("#FDECEC", UP), "orange": ("#FDF1E7", "#D2691E"), "yellow": ("#FFF8E1", "#B7861D"),
               "green": ("#EEF8F2", "#1E7A45"), "blue": ("#EEF4FC", DOWN), "gray": ("#F1F4F6", "#51616C"),
               "purple": ("#F4EEFC", "#6B3FC4")}


def _rerun_frag():
    """칸(fragment)만 다시 그리기. 전체 실행 중이라 칸만 못 그리면 전체를 다시 그려요."""
    try:
        st.rerun(scope="fragment")
    except st.errors.StreamlitAPIException:
        st.rerun()


def _holding_card(h: dict, m: dict, bars, j: dict, quotes: dict, stt: dict):
    """보유 종목 한 개의 판단 카드(종목 탭 안)."""
    bg, fg = LEVEL_COLOR.get(j["level"], LEVEL_COLOR["gray"])
    cur = m.get("currency") or ("KRW" if data.is_kr(h["code"]) else "USD")
    price = m.get("price")
    pnl_col = UP if (j["pnl"] or 0) > 0 else DOWN
    with st.container(border=True, key=f"hold_card_{h['id']}"):
        st.markdown(
            f'<div class="hd-top"><div><b class="hd-name">{html.escape(h["name"])}</b>'
            f'<span class="hd-code">{h["code"]}</span>'
            f'<span class="hd-px">{fmt_price(price, cur)}</span>'
            f'<span class="hd-pnl" style="color:{pnl_col}">{(j["pnl"] or 0):+.2f}% · {_rtxt(j)}</span></div>'
            f'<span class="hd-verdict" style="background:{bg};color:{fg};border-color:{fg}">{j["verdict"]}</span></div>'
            f'<div class="hd-sub">평단 {fmt_price(h["avg"], cur)}'
            + (f' · {h["qty"]:,.0f}주 · 평가손익 {(price - h["avg"]) * h["qty"]:+,.0f}' if h.get("qty") and price else "")
            + (' · 🌱 가치투자 계좌(손절선 대신 가치우파·가치훼손으로 판단)' if j.get("account") == "가치" else
               f' · 손절선 {fmt_price(j["stop_price"], cur)}(여유 {(j["stop_dist"] or 0):.1f}%)'
               f' · 3R 목표 {fmt_price(j["target3r"], cur)}')
            + f' · 매수일 {h.get("buy_date", "-")}'
            + (f' · {html.escape(h["memo"])}' if h.get("memo") else "") + "</div>",
            unsafe_allow_html=True)
        icon = {"good": "✅", "warn": "⚠️", "bad": "🛑", "info": "ℹ️"}
        st.markdown('<div class="hd-checks">' + "".join(
            f'<div class="hd-chk {st_}"><span>{icon[st_]} {html.escape(item)}</span><em>{html.escape(txt)}</em></div>'
            for st_, item, txt in j["checks"]) + "</div>", unsafe_allow_html=True)
        st.markdown('<div class="hd-act"><b>원칙대로라면</b><ul>' + "".join(
            f"<li>{html.escape(a)}</li>" for a in j["actions"]) + "</ul></div>", unsafe_allow_html=True)
        _deep_view(j)
        _quick_edit(h, stt)

        t_news, t_chart = st.tabs(["📰 뉴스·리포트 근거", "🕯️ 차트"])
        with t_news:
            ev = load_evidence(h["code"], h["name"])
            if stt["ai"]:
                k = f"hold_ai_{h['id']}"
                if st.button("🤖 뉴스를 원칙과 연결해 요약", key=f"{k}_btn"):
                    with st.spinner("뉴스·리포트를 읽는 중이에요."):
                        txt, err = holdings.ai_news_summary(stt["key"], stt["model"], h["name"], j,
                                                            ev["news"] + ev["research"])
                    st.session_state[k] = txt or err
                if st.session_state.get(k):
                    st.info(st.session_state[k])
            c1, c2 = st.columns([1.6, 1])
            with c1:
                st.markdown("**최근 뉴스** (네이버 증권 · 구글 뉴스 모음)")
                if ev["news"]:
                    st.markdown('<div class="hd-news">' + "".join(
                        f'<a href="{html.escape(x["url"])}" target="_blank"><span>{html.escape(x["title"])}</span>'
                        f'<em>{html.escape(x["source"])} · {html.escape(x["time"])} · {x["portal"]}</em></a>'
                        for x in ev["news"][:12]) + "</div>", unsafe_allow_html=True)
                else:
                    st.caption("뉴스를 받지 못했어요.")
            with c2:
                st.markdown("**증권사 리포트**")
                if ev["research"]:
                    st.markdown('<div class="hd-news">' + "".join(
                        f'<a href="{html.escape(x["url"])}" target="_blank"><span>{html.escape(x["title"])}</span>'
                        f'<em>{html.escape(x["source"])} · {html.escape(x["time"])}</em></a>'
                        for x in ev["research"]) + "</div>", unsafe_allow_html=True)
                else:
                    st.caption("최근 리포트가 없거나 받지 못했어요.")
            st.caption("뉴스는 10분마다 새로 모아요. 제목만으로는 판단이 틀릴 수 있으니 원문을 확인하세요.")
        with t_chart:
            candle_chart(h["code"], cur, quotes.get(h["code"]) if data.is_kr(h["code"]) else None,
                         m.get("high52"), key=f"hold_ch_{h['id']}")


SEC_ICON = {"good": ("🟢", "#1E7A45"), "info": ("⚪", "#51616C"), "warn": ("🟡", "#B7861D"), "bad": ("🔴", UP)}


def _deep_view(j: dict):
    """점수(펀더멘털 35·추세 25·수급 15·거래량 15·섹터·시장 10) + 분석 표 + 불타기 점검 + 상황별 대응."""
    if j.get("score") is None:
        return
    secs = j.get("sections") or {}
    chips = "".join(
        f'<span class="dp-chip" style="border-color:{SEC_ICON.get(v, SEC_ICON["info"])[1]}">{SEC_ICON.get(v, SEC_ICON["info"])[0]} {k}</span>'
        for k, v in secs.items())
    gcol = {"A": "#1E7A45", "B": "#2E6B6F", "C": "#B7861D", "D": UP}.get(j.get("grade"), "#51616C")
    st.markdown(f'<div class="dp-head"><span class="dp-score" style="background:{gcol}">{j["grade"]} · {j["score"]}점</span>'
                f'{chips}<em>가중치: 펀더멘털 35 · 추세 30 · 거래량 15 · 수급 10(보너스) · 섹터·시장 10</em></div>',
                unsafe_allow_html=True)
    icon = {"good": "✅", "warn": "⚠️", "bad": "🛑", "info": "ℹ️"}

    def block(title, items):
        if not items:
            return ""
        return (f'<div class="dp-block"><b>{title}</b>' + "".join(
            f'<div class="dp-row {st_}"><span>{icon[st_]} {html.escape(it)}</span><em>{html.escape(tx)}</em></div>'
            for st_, it, tx in items) + "</div>")
    st.markdown('<div class="dp-grid">' + block("📊 펀더멘털", j.get("fund")) + block("🧭 수급(외국인·기관)", j.get("flow"))
                + block("🔊 거래량", j.get("vol")) + block("🎓 거장 관점", j.get("masters")) + "</div>", unsafe_allow_html=True)
    pyr = j.get("pyramid")
    if pyr:
        rows = "".join(f'<span class="dp-cond {"ok" if ok else "no"}">{"✔" if ok else "✖"} {html.escape(n)}'
                       f'{(" · " + html.escape(v)) if v else ""}</span>' for n, ok, v in pyr["conds"])
        st.markdown(f'<div class="dp-pyr"><b>🔥 불타기(피라미딩) 점검 — {pyr["n_ok"]}/{pyr["n"]}'
                    f'{" · 오늘 충족" if pyr["ok"] else ""}</b><div>{rows}</div></div>', unsafe_allow_html=True)
    plan = j.get("plan") or []
    if plan:
        st.markdown('<div class="dp-plan"><b>🗺️ 앞으로 이렇게 대응</b>' + "".join(
            f'<div><span>{html.escape(k)}</span><em>{html.escape(v)}</em></div>' for k, v in plan) + "</div>",
            unsafe_allow_html=True)


def _rtxt(j: dict) -> str:
    return "🌱 가치 계좌" if j.get("account") == "가치" else f"{(j.get('r') or 0):+.2f}R"


def _merge_holdings(items: list) -> list:
    """같은 종목(코드)끼리 합치기: 수량 합산, 평단은 수량 가중 평균(수량이 없으면 단순 평균), 매수일은 가장 이른 날."""
    out, by = [], {}
    for h in items:
        c = h["code"]
        if c not in by:
            by[c] = dict(h)
            out.append(by[c])
            continue
        a = by[c]
        qa, qb = float(a.get("qty") or 0), float(h.get("qty") or 0)
        if qa + qb > 0:
            a["avg"] = (a["avg"] * qa + h["avg"] * qb) / (qa + qb)
        else:
            a["avg"] = (a["avg"] + h["avg"]) / 2
        a["qty"] = qa + qb
        dates = [d for d in (a.get("buy_date"), h.get("buy_date")) if d]
        a["buy_date"] = min(dates) if dates else ""
        memos = [m for m in (a.get("memo"), h.get("memo")) if m]
        a["memo"] = " / ".join(dict.fromkeys(memos))
    return out


def _holdings_manager(store: dict, stt: dict):
    """✏️ 보유 종목 관리: 표에서 바로 고치고, 🗑️ 체크해서 지우고, 같은 종목은 합치기."""
    hs = store["holdings"]
    codes = [h["code"] for h in hs]
    dups = sorted({h["name"] for h in hs if codes.count(h["code"]) > 1})
    with st.expander(f"✏️ 보유 종목 관리 — 고치기 · 지우기 · 합치기 ({len(hs)}종목)", expanded=bool(dups)):
        if dups:
            st.warning("같은 종목이 두 번 이상 들어 있어요: " + ", ".join(dups) + " → 아래 '🔗 같은 종목 합치기'를 누르면 수량을 합치고 평단을 다시 계산해요.")
        ed = st.data_editor(pd.DataFrame([{
            "🗑️": False, "종목명": h["name"], "코드": h["code"], "평단가": h["avg"], "수량": h.get("qty") or 0.0,
            "매수일": h.get("buy_date", ""), "손절%": h.get("stop_pct"), "절반 익절함": bool(h.get("half_taken")),
            "계좌": h.get("account", "추세"), "메모": h.get("memo", ""), "가치훼손": bool(h.get("impaired")),
            "순현금(억)": h.get("net_cash"), "영업이익(억)": h.get("op"), "영업이익률(%)": h.get("opm"),
            "_id": h["id"]} for h in hs]),
            key=f"hold_editor_{len(hs)}", hide_index=True, num_rows="fixed", width="stretch",
            column_config={"_id": None,
                           "🗑️": st.column_config.CheckboxColumn("🗑️ 삭제", help="지울 종목을 체크하고 아래 '체크한 종목 삭제'", width="small"),
                           "코드": st.column_config.TextColumn(disabled=True, width="small"),
                           "종목명": st.column_config.TextColumn(disabled=True),
                           "평단가": st.column_config.NumberColumn(format="%.0f"),
                           "수량": st.column_config.NumberColumn(format="%.0f"),
                           "손절%": st.column_config.NumberColumn(help="비우면 8% 또는 ATR (추세 계좌)"),
                           "계좌": st.column_config.SelectboxColumn(options=["추세", "가치"], required=True, width="small"),
                           "가치훼손": st.column_config.CheckboxColumn(help="가치 계좌: 가치훼손 이슈가 생기면 체크 → 매도 원칙"),
                           "순현금(억)": st.column_config.NumberColumn(help="가치 계좌 절대가치 계산용"),
                           "영업이익(억)": st.column_config.NumberColumn(help="연간(또는 올해 추정) 영업이익"),
                           "영업이익률(%)": st.column_config.NumberColumn(help="배수 = 영업이익률의 절반")})
        n_del = int(ed["🗑️"].sum()) if len(ed) else 0
        c1, c2, c3 = st.columns(3)
        do_save = c1.button("💾 변경 저장", key="hm_save", type="primary", width="stretch")
        do_del = c2.button(f"🗑️ 체크한 종목 삭제 ({n_del})", key="hm_del", width="stretch", disabled=n_del == 0)
        do_merge = c3.button("🔗 같은 종목 합치기", key="hm_merge", width="stretch", disabled=not dups)
        st.caption("칸을 눌러 바로 고친 뒤 '변경 저장' · 지울 종목은 🗑️ 체크 후 '삭제' · 새 종목은 위 '➕ 보유 종목 추가'(이미 있는 종목이면 추가 매수로 합쳐져요)")
        if do_save or do_del or do_merge:
            by_id = {h["id"]: h for h in hs}
            new = []
            for _, r in ed.iterrows():
                h = by_id.get(r.get("_id"))
                if not h or (do_del and bool(r["🗑️"])):
                    continue
                sp = r.get("손절%")
                h.update(avg=float(r["평단가"]), qty=float(r["수량"] or 0), buy_date=str(r["매수일"] or ""),
                         stop_pct=float(sp) if sp == sp and sp not in (None, "", 0) else None,
                         half_taken=bool(r["절반 익절함"]), memo=str(r["메모"] or ""),
                         account=r.get("계좌") if r.get("계좌") in ("추세", "가치") else "추세",
                         impaired=bool(r.get("가치훼손")),
                         net_cash=_numor(r.get("순현금(억)")), op=_numor(r.get("영업이익(억)")),
                         opm=_numor(r.get("영업이익률(%)")))
                new.append(h)
            if do_merge:
                new = _merge_holdings(new)
            store["holdings"] = new
            ok, msg = _persist_holdings(store, stt)
            (st.success if ok else st.error)(("삭제했어요. " if do_del else "합쳤어요. " if do_merge else "저장했어요. ") + msg)
            _rerun_frag()


def _quick_edit(h: dict, stt: dict):
    """종목 탭 안에서 바로 고치기·삭제."""
    with st.expander("✏️ 이 종목 수정 · 삭제"):
        c1, c2, c3, c4 = st.columns(4)
        avg = c1.number_input("평단가", value=float(h["avg"]), step=100.0, format="%.0f", key=f"qe_avg_{h['id']}")
        qty = c2.number_input("수량", value=float(h.get("qty") or 0), step=1.0, format="%.0f", key=f"qe_qty_{h['id']}")
        stop = c3.number_input("손절 %(0 = 8%/ATR)", value=float(h.get("stop_pct") or 0), step=0.5, key=f"qe_stop_{h['id']}")
        acct = c4.selectbox("계좌", ["추세", "가치"], index=0 if h.get("account", "추세") == "추세" else 1, key=f"qe_acct_{h['id']}")
        half = st.checkbox("절반 익절함", value=bool(h.get("half_taken")), key=f"qe_half_{h['id']}")
        c1, c2, c3 = st.columns([1, 1, 2])
        if c1.button("💾 저장", key=f"qe_save_{h['id']}", type="primary", width="stretch"):
            store = holdings.load()
            for x in store["holdings"]:
                if x["id"] == h["id"]:
                    x.update(avg=avg, qty=qty, stop_pct=stop or None, account=acct, half_taken=half)
            ok, msg = _persist_holdings(store, stt)
            (st.success if ok else st.error)(msg)
            _rerun_frag()
        sure = c3.checkbox("정말 지울게요", key=f"qe_sure_{h['id']}")
        if c2.button("🗑️ 삭제", key=f"qe_del_{h['id']}", width="stretch", disabled=not sure):
            store = holdings.load()
            store["holdings"] = [x for x in store["holdings"] if x["id"] != h["id"]]
            ok, msg = _persist_holdings(store, stt)
            (st.success if ok else st.error)(f"{h['name']} 삭제했어요. " + msg)
            _rerun_frag()


def _numor(v):
    try:
        v = float(v)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _render_mode(store: dict, stt: dict, ctx: dict):
    """변동성 장세 알림 + 손절 사다리(R 단위 트레일링 스톱) 선택."""
    if ctx.get("vol_mode"):
        st.warning(f"🌊 변동성 큰 횡보장 — 최근 20거래일 중 지수가 ±3% 넘게 움직인 날 {ctx.get('vol_days')}일. "
                   "깡토 원칙: 쿠션 있는 종목은 추세가 무너지기 전까지 홀딩, 늦게 산 종목은 손절 -5∼6%·목표 +15∼18%로 타이트하게"
                   "(손익비 1:3은 그대로, 기준 가격만 좁힘). 확신이 부족하면 비중을 줄이거나 쉬어도 돼요.")
    cur = (store.get("settings") or {}).get("ladder", "원칙")
    if cur not in ("원칙", "1R", "2R", "끄기"):
        cur = "원칙"
    c1, c2 = st.columns([2, 3])
    lad = c1.segmented_control("🪜 손절 사다리(수익이 날수록 손절선 올리기)", ["원칙", "1R", "2R", "끄기"], default=cur, required=True,
                               key="hold_ladder",
                               format_func=lambda x: {"원칙": "원칙(기본)", "1R": "1R 간격", "2R": "2R 간격", "끄기": "끄기"}[x],
                               help="원칙(기본): 2R에 본전, 4R에 +1R, 5R에 +2R … / 1R 간격: 1R 오르면 본전, 2R이면 +1R … (초보·변동성 장) / 2R 간격: 2R에 본전, 4R에 +2R … "
                                    "/ 끄기: 절반 익절 전까지 처음 손절선 유지. 익숙해지면 간격을 넓혀 가라는 게 깡토 권장")
    c2.caption("예) 손절 8%·1R 간격이면 +8%에 손절선 = 평단, +16%에 손절선 = 평단+8%. 노이즈에 털릴 수 있어 익숙해지면 2R·3R로 넓혀요.")
    if lad and lad != cur:
        store.setdefault("settings", {})["ladder"] = lad
        _persist_holdings(store, stt)
        _rerun_frag()


def _render_capital(store: dict, rows, stt: dict, ctx: dict | None = None):
    """🧮 자본관리: 계좌 원금·현금을 넣으면 지금 지켜야 할 BEP(멈춤선)를 보여줘요(스승님 원칙)."""
    acc = store.setdefault("account", {})
    stock_val = sum((m.get("price") or 0) * (h.get("qty") or 0) for h, m, *_ in rows)
    equity = stock_val + float(acc.get("cash") or 0)
    principal = float(acc.get("principal") or 0)
    peak0 = float(acc.get("peak") or 0)
    today = data.now_kst().strftime("%Y-%m-%d")
    # 최고 평가액은 오를 때만 기록 — 저장소에 너무 자주 쓰지 않게(저장할 때마다 앱이 새로 배포돼요) 하루 한 번, 1% 넘게 오를 때만
    if principal and equity > peak0 * 1.01 and acc.get("peak_day") != today:
        acc.update(peak=round(equity), peak_day=today)
        _persist_holdings(store, stt)
    b = holdings.account_bep(principal, float(acc.get("peak") or 0))
    with st.expander("🧮 자본관리 — 계좌 BEP(멈춤선)", expanded=bool(b) and equity <= b.get("bep", 0) * 1.03):
        c1, c2, c3 = st.columns([1, 1, 1])
        p_in = c1.number_input("계좌 원금(원)", min_value=0.0, step=1_000_000.0, value=principal, format="%.0f", key="cap_p")
        cash = c2.number_input("현금(원)", min_value=0.0, step=100_000.0, value=float(acc.get("cash") or 0), format="%.0f",
                               key="cap_c")
        if c3.button("저장", key="cap_save", width="stretch"):
            acc.update(principal=p_in, cash=cash)
            if not acc.get("peak") or p_in > acc["peak"]:
                acc["peak"] = p_in
            ok, msg = _persist_holdings(store, stt)
            (st.success if ok else st.error)(msg)
            _rerun_frag()
        if not b:
            st.caption("원금을 넣으면 '원금 5% 이상 잃지 않기(최대 10%)', '계좌가 커지면 BEP 올리기', "
                       "'BEP에 닿으면 전액 현금화' 원칙으로 멈춤선을 계산해요. 보유 종목 수량이 있어야 평가액이 맞아요.")
            return
        dist = (equity / b["bep"] - 1) * 100
        col = UP if dist <= 0 else ("#B7861D" if dist < 3 else "#1E7A45")
        st.markdown(
            f'<div class="cap-row"><div><em>지금 평가액</em><b>{equity:,.0f}원</b></div>'
            f'<div><em>최고 평가액</em><b>{b["peak"]:,.0f}원</b></div>'
            f'<div><em>지켜야 할 BEP</em><b style="color:{col}">{b["bep"]:,.0f}원</b>'
            f'<span style="color:{col}">여유 {dist:+.1f}%</span></div>'
            f'<div><em>절대 마지노선(원금 -10%)</em><b>{b["hard"]:,.0f}원</b></div></div>', unsafe_allow_html=True)
        # 깡토 책: 한 번에 잃어도 되는 금액(계좌의 1~2%, 내 원칙 1.5%) ÷ 손절 폭(8%) = 한 종목 최대 투자금,
        # 장세에 따라 유닛 수: 오르는 장 3 · 옆으로 2 · 내리는 장 1
        n_up = (ctx or {}).get("n_above60")
        units = {2: 3, 1: 2, 0: 1}.get(n_up, 2)
        max_pos = equity * 0.015 / 0.08
        st.markdown(
            f'<div class="cap-row"><div><em>한 종목 최대 투자금(위험 1.5% ÷ 손절 8%)</em><b>{max_pos:,.0f}원</b>'
            f'<span>평가액의 {max_pos / equity * 100:.1f}%</span></div>'
            f'<div><em>지금 장세 유닛</em><b>{units}유닛</b><span>지수 60일선 위 {n_up if n_up is not None else "-"}/2 → '
            f'한 유닛 {max_pos / 4:,.0f}원(최대 비중을 4유닛으로)</span></div></div>', unsafe_allow_html=True)
        st.caption("유닛은 이긴 뒤에만 한 칸 늘리고(목표 3R에 닿아야 이긴 것) 진 뒤에는 한 칸 줄여요. 최대 8종목.")
        if equity <= b["bep"]:
            st.error("🛑 계좌가 BEP에 닿았어요. 원칙: 욕심이 나도 전액 현금화하고 투자를 멈춘 뒤 시장을 다시 관찰하기.")
        else:
            st.caption(f"BEP 단계 {b['level']} — 최고 평가액이 원금보다 10% 오를 때마다 BEP를 한 칸씩 올려요"
                       "(+10% → 본전, +20% → 원금+10% …). 운전의 브레이크처럼, BEP에서 멈출 수 있느냐가 핵심.")


PRINCIPLES = [
    ("자본관리", ["원금의 5%가 훼손되지 않게(최대 10%) — 항상 계좌 전체 기준으로 비중·손절선을 정한다",
                "계좌가 커지면 BEP도 단계적으로 올린다 / BEP에 닿으면 전액 현금화하고 시장을 다시 본다"]),
    ("추세추종", ["그룹주(섹터)가 패턴과 거래대금을 만들 때 — 섹터가 안 움직이면 개별 종목 추세도 어렵다",
                "매수 4조건: 주도섹터 · 돌파(매물대·신고가) · 장대양봉 · 거래량. 하락 뒤 반등은 돌파가 아니다",
                "주봉으로 추세(60일선 우상향) 먼저, 일봉으로 타점. 상승 → 조정 → 재돌파가 기본 스테이지",
                "RS는 지수 RS(코스피·코스닥)보다 높아야 대상 — 91이냐 98이냐보다 커트라인 위인지가 중요",
                "지지 이평선 이탈 = 패턴 훼손 → 매도(너무 좋아 보이면 절반이라도)",
                "승률 30%면 2.33R가 손익분기, 3R가 최소 목표이자 출발선 — 하방은 닫고 상방은 연다, 물타기 대신 불타기",
                "트리거가 올 때까지 기다리는 것 = 개인이 기관을 이기는 방법. 변동성 장에선 쉬어도 된다"]),
    ("가치투자", ["절대가치 = 순현금 + 영업이익 × (영업이익률의 절반) 배",
                "가치우파(하락 멈춤·횡보·조금씩 우상향) 확인 후 천천히 분할매수 — 매수 기간과 총 비중을 먼저 정한다",
                "가치훼손 이슈가 생기면(우파 → 좌파) 매도. 가치투자라고 무조건 들고 가지 않는다"]),
    ("거장 관점(유명 트레이더 매매법)", [
        "오닐: 피벗(손잡이 고점) +5% 넘게 쫓아 사지 않기 · 매수가 기준 7~8% 손절 · 지수 물량일(거래량 늘며 -0.2%↓) 25일에 4~5일이면 상승장 끝",
        "미너비니: 추세 템플릿 8가지(150·200일선 위, 200일선 상승, 50일선 최상단, 52주 저점 +25%↑·고점 -25% 이내, RS 상위) · 돌파 직후 20일선 아래 마감이면 확률 절반",
        "와인스타인: 2단계(30주선 위·상승)에서만, 4단계는 사지 않음 · 손절은 %가 아니라 돌파 자리 아래, 15%보다 멀면 안 삼",
        "쟁거: 거래량 실린 하락일엔 절반 덜고, 되돌리는 거래량 실린 상승일에 다시 채움 · 돌파 지점 아래로 되돌아오면 전량",
        "깡토 책: 기관+외국인 순매수가 거래량의 10%↑ · 주봉·일봉 정배열 · 피라미드 1차 30%→2차 15%→3차 10% · 2~3주 횡보면 시간 손절"]),
    ("깡토 Q&A · 횡보장", [
        "변동성 큰 횡보장: 지켜보기보다 타이트하게 — 손절 -5~6%면 목표 +15~18%(손익비 1:3 유지, 기준 가격만 변경)",
        "수익 쿠션 있는 종목은 추세가 무너지기 전까지 홀딩, 늦게 산 후발 종목만 타이트하게",
        "변동성 장 종목: 시총 크고 RS 높고 섹터가 같이 움직이고 거래량 최대, 섹터에서 가장 먼저 신고가 쓴 종목",
        "R 사다리: 1R 오르면 손절 본전, 2R이면 +1R … 처음엔 1R 간격, 익숙해지면 2R·3R로 넓히기",
        "수급·매크로·시즈널리티는 보너스 알파 — 메인 팩터는 추세, 그 추세를 만드는 건 이익(하이브리드)",
        "숫자 없는 내러티브 종목은 해도 되지만 비중을 줄여서, 넘버스+내러티브가 같이 있는 종목이 우선",
        "IPO 셋업: 상장 첫날 시가를 넘을 때",
        "실적이 어긋나면 — 추세 계좌: 맞았냐보다 추세가 꺾였냐 / 가치 계좌: 단순히 다음 분기로 밀린 거면 홀딩",
        "고멀티플: 추세 계좌에선 시장이 높게 쳐준다는 뜻이라 오히려 괜찮음, 가치 계좌에선 후순위"]),
    ("선매입 · 매물대 돌파", [
        "52주 신고가 전이라도: 인더스트리 액션 섹터 + 거래량 1.5배↑ 양봉 + 1년 매물대의 큰 덩어리를 종가로 돌파 + RS 70↑",
        "손절은 뚫은 매물대 아래(최대 1R 8%) · 위에 남은 매물 비율이 낮을수록, 다음 매물대가 멀수록 가볍다",
        "비중은 판단 회로의 결론(매수 1유닛 / 정찰병 3%)을 따른다 — 막힌 단계가 있으면 '선매입 후보'로만 본다"]),
    ("스승님 10/28 · 반등장 정찰병", [
        "반등 3일차가 강세로 끝나면 다음 날 시초가부터 정찰병 — 정석 FTD를 기다리지 않아도 됨",
        "의심스러운 FTD가 정석보다 좋을 때가 있다 — 주가는 의심의 벽을 타고 오른다",
        "조정 중에 견조주(하락장에서 양호한 종목)를 미리 체크 → 그중 신고가 가는 종목부터 편입",
        "그날 인더스트리 액션 섹터의 선도주(먼저 신고가)가 1순위 · 정해진 규칙대로, 수익 쿠션이 넉넉할수록 여유"]),
    ("스승님 11/02 · FTD와 하락장 대응", [
        "바닥은 아무도 모른다 — 저점은 지나 봐야 안다. 추세추종은 바텀 피싱 대신 FTD를 '관찰'한다",
        "FTD는 필요조건이지 필요충분조건이 아님 — 당일엔 진짜·가짜를 구별할 수 없다(공식보다 2% 부족한 '의심의 벽'이 더 좋을 때도)",
        "확실한 명제: 정찰병을 넣은 뒤 FTD가 깨지면(종가가 FTD일을 이탈) 무조건 매도 — 높은 확률로 추가 하락 → FTD 초기화, 다시 저점부터 기다림",
        "3일차 강세 + 4일차 아침 강하면 FTD 가능성 — 관심종목을 미리 추려 두고 시초가에 정찰병",
        "정찰병 후보: 약세장에서 RS 높고 인더스트리 액션·신고가(신고가까지 몇 % 남았는지) 종목을 늘 모니터링",
        "정찰병의 목적은 수익이 아니라 시장 방향 추적 — -8% 예약 손절로 자동 대응(장중에 못 봐도 계획대로)",
        "정찰병이 3R에 닿고 연속으로 신고가를 내면 양호한 장 → 점진적으로 비중 확대 · 다시 약세면 점진 축소·정찰병 회수",
        "약세장에서 과대낙폭은 단기 반등만 빠르고 길게는 반납 — 약세장에 강했던 종목이 주도주가 된다. 시장이 옳다"]),
    ("깡토 Q&A · 급락장(2026.10)", [
        "추세추종은 늦은 매매 — 반등을 예상해 미리 사지 않고, 쉴 때는 쉰다. 재진입은 선 대신 FTD(바닥 반등 3~4일차 강한 상승) 뒤 점진적으로",
        "정찰병은 죽는 게 당연 — 그래도 쉬는 중에 조금씩 넣어 두고 달리기 시작하면 빠르게 비중 확대. 같은 섹터에 우르르 넣지 않기",
        "변동성이 커도 손절을 넓히지 않는다(넓히면 손실만 커짐). 존버는 추세추종 사전에 없다",
        "늦었다/빠르다의 기준은 섹터의 첫 신고가 — 먼저 달리고, 먼저 거래량 터지고, 먼저 신고가 가는 종목",
        "하락장에서 버틴 주도주를 길게, 과대낙폭은 반등만 빠르다. 계좌는 슈퍼루키 1~2종목이 끈다 — 늦게 사도 추세가 강하면 피라미딩"]),
    ("검증 메모", ["한국 논문(유명 트레이더 매매법 11장): 52주 최고가 하나만으로는 한국에서 예측력이 약하다는 결과도 있음 → 신고가는 주도섹터·실적·수급과 같이 볼 때 의미",
                "정리본의 [복원]·[2차] 숫자는 원전값이 아님 — 앱의 기준치는 참고용이고 바꿔 가며 확인할 자리"]),
    ("계좌 분리", ["추세 계좌와 가치 계좌는 물과 기름 — 섞지 않는다",
                 "추세 계좌에서 '많이 빠졌으니 싸다'며 사거나, 20일선 이탈 후 'AI가 좋으니까' 버티지 않는다 → 그건 가치 계좌의 일"]),
]


def _render_principles():
    with st.expander("📘 내 투자 원칙 (스승님·깡토 정리)"):
        st.markdown('<div class="pr-grid">' + "".join(
            f'<div class="pr-card"><b>{html.escape(t)}</b><ul>' + "".join(f"<li>{html.escape(x)}</li>" for x in items)
            + "</ul></div>" for t, items in PRINCIPLES) + "</div>", unsafe_allow_html=True)
        st.caption("보유 종목 판정은 이 원칙을 점검표로 옮긴 거예요. 매수·매도 추천이 아니라 원칙 확인용이에요.")


def _holdings_overview(rows, dot):
    """보유 종목 한눈에: 판정·수익률·손절선 여유를 표 하나로."""
    trs = []
    for h, m, bars, j in rows:
        cur = m.get("currency") or ("KRW" if data.is_kr(h["code"]) else "USD")
        bg, fg = LEVEL_COLOR.get(j["level"], LEVEL_COLOR["gray"])
        pnl = j["pnl"] or 0
        pc = UP if pnl > 0 else (DOWN if pnl < 0 else "#51616C")
        sd = j["stop_dist"]
        sd_col = UP if sd is not None and sd < 3 else "#16212B"
        bar_w = max(0, min(100, (sd or 0) / 15 * 100))
        trs.append(
            f'<tr><td class="l"><b>{html.escape(h["name"])}</b><span class="ho-code">{h["code"]}</span>'
            f'<span class="ho-acct">{"🌱가치" if h.get("account") == "가치" else "📈추세"}</span></td>'
            f'<td class="l"><span class="ho-badge" style="background:{bg};color:{fg};border-color:{fg}">{j["verdict"]}</span>'
            f'{(" <span class=\'ho-acct\'>" + str(j.get("grade")) + " · " + str(j.get("score")) + "점</span>") if j.get("score") is not None else ""}</td>'
            f'<td>{fmt_price(m.get("price"), cur)}</td><td>{fmt_price(h["avg"], cur)}</td>'
            f'<td style="color:{pc};font-weight:800">{pnl:+.2f}%</td><td style="color:{pc}">{_rtxt(j)}</td>'
            f'<td>{fmt_price(j["stop_price"], cur)}</td>'
            f'<td class="ho-sd"><div class="ho-bar"><i style="width:{bar_w:.0f}%"></i></div>'
            f'<span style="color:{sd_col}">{(sd or 0):.1f}%</span></td>'
            f'<td>{fmt_price(j["target3r"], cur)}</td>'
            f'<td class="l ho-memo">{html.escape(h.get("memo") or "")}</td></tr>')
    st.markdown(
        '<div class="ho-wrap"><table class="ho-tbl"><thead><tr><th class="l">종목</th><th class="l">원칙 판정</th>'
        '<th>현재가</th><th>평단</th><th>수익률</th><th>R</th><th>손절선</th><th>손절까지 여유</th><th>3R 목표</th>'
        '<th class="l">메모</th></tr></thead><tbody>' + "".join(trs) + '</tbody></table></div>',
        unsafe_allow_html=True)
    st.caption("🔴 손절·정리 조건 · 🟠 비중 축소 신호 · 🔵 3R 익절 구간 · 🟡 주의 · 🟢 원칙상 보유 — 위 탭에서 종목을 고르면 점검표·뉴스·차트가 나와요.")


LOCK_IDLE_MIN = 30        # 연 지 이만큼(분) 지나면 다시 잠가요
LOCK_MAX_FAIL = 5         # 연속으로 틀리면
LOCK_WAIT_SEC = 60        # 이만큼(초) 기다려야 해요


def _persist_settings(d: dict, stt: dict) -> tuple[bool, str]:
    holdings.save_settings_local(d)
    if stt["gh"]:
        return reports.save_github(d, stt["token"], stt["repo"], stt["branch"], path="user_settings.json")
    return True, "이 서버에만 임시로 저장했어요(GitHub 토큰이 없으면 앱을 다시 켤 때 사라질 수 있어요)."


PW_MIN_LEN = 10      # (보안 2026.11.29) 4자 → 10자. 숫자만 쓰지 말고 문장처럼 길게!


def _pw_ok(pw: str, pw2: str) -> str | None:
    if len(pw) < PW_MIN_LEN:
        return f"비밀번호는 {PW_MIN_LEN}자 이상으로 정해 주세요."
    if pw.isdigit():
        return "숫자로만 된 비밀번호는 금방 뚫려요. 글자를 섞어 주세요."
    if pw != pw2:
        return "두 번 넣은 비밀번호가 달라요."
    return None


def _question_inputs(prefix: str, cur: str | None = None) -> tuple[str, str]:
    qs = holdings.RECOVERY_QUESTIONS
    idx = qs.index(cur) if cur in qs else (len(qs) - 1 if cur else 0)
    q = st.selectbox("복구 질문", qs, index=idx, key=f"{prefix}_q")
    if q == "직접 질문 쓰기":
        q = st.text_input("질문", value=cur if cur and cur not in qs else "", key=f"{prefix}_qc")
    a = st.text_input("답(띄어쓰기·대소문자는 상관없어요)", key=f"{prefix}_a")
    return q, a


def _show_code_once():
    code = st.session_state.get("lock_new_code")
    if code:
        st.markdown(f'<div class="lk-code"><b>🔑 복구 코드</b><span>{code}</span>'
                    '<em>비밀번호를 잊었을 때 쓰는 코드예요. 지금 한 번만 보여 드려요 — 휴대폰 메모나 종이에 꼭 적어 두세요.</em></div>',
                    unsafe_allow_html=True)
        if st.button("적어 뒀어요", key="lock_code_ack"):
            st.session_state.pop("lock_new_code", None)
            _rerun_frag()


def _lock_gate(stt: dict) -> bool:
    """보유 종목 잠금. 열렸으면 True. 잠겨 있으면 화면(만들기·열기·찾기)을 그리고 False."""
    now = time.time()
    if st.session_state.get("hold_unlocked"):
        # 자동 새로고침이 계속 돌아서 '안 쓴 시간'을 잴 수 없어요 → 연 지 LOCK_IDLE_MIN분이 지나면 다시 잠가요
        if now - st.session_state.get("hold_seen", now) > LOCK_IDLE_MIN * 60:
            st.session_state["hold_unlocked"] = False
            st.info(f"연 지 {LOCK_IDLE_MIN}분이 지나서 다시 잠갔어요.")
        else:
            return True
    if _pin_open():                                     # 간편 비밀번호로 연 화면
        return True
    cfg = holdings.load_settings()
    has_hold = bool(holdings.load().get("holdings"))
    reset_key = _secret("RESET_KEY") or _secret("APP_PASSWORD")

    with st.container(border=True, key="lock_box"):
        # ① 처음: 비밀번호 만들기
        if not holdings.has_password(cfg):
            st.markdown('<div class="lk-title">🔐 보유 종목 비밀번호 만들기</div>'
                        '<div class="lk-sub">내 보유 종목은 비밀번호를 넣어야만 보여요. 처음 한 번 정해 주세요.</div>',
                        unsafe_allow_html=True)
            if has_hold and not reset_key:
                st.error("저장된 보유 종목은 있는데 비밀번호 설정이 없어졌어요. 다른 사람이 새 비밀번호를 만들지 못하게, "
                         "Streamlit Secrets에 RESET_KEY = \"아무 문구\"를 넣은 뒤 그 문구로 다시 만들어 주세요.")
                return False
            # (보안) Secrets에 열쇠가 있으면 처음 만들 때도 반드시 그 열쇠를 확인해요 — 남이 먼저 비밀번호를 만들지 못하게
            owner_key = _secret("OWNER_KEY")
            need_key = has_hold or bool(reset_key) or len(owner_key) >= security.OWNER_KEY_MIN
            pw = st.text_input(f"새 비밀번호({PW_MIN_LEN}자 이상 · 문장처럼 길게 추천)", type="password", key="lk_new1")
            pw2 = st.text_input("한 번 더", type="password", key="lk_new2")
            rk = st.text_input("RESET_KEY 또는 비상 열쇠(OWNER_KEY)", type="password", key="lk_rk") if need_key else ""
            if st.button("비밀번호 만들기", type="primary", key="lk_make"):
                key_ok = security.same_secret(rk, reset_key) or security.owner_key_ok(rk, owner_key)
                err = _pw_ok(pw, pw2) or ("열쇠가 달라요." if need_key and not key_ok else None)
                if err:
                    st.error(err)
                else:
                    # 힌트·복구 질문은 저장하지 않아요(짧은 답은 쉽게 짐작돼서 오히려 뚫리는 길이 돼요)
                    code = holdings.set_password(cfg, pw, "", None, None, new_code=True)
                    ok, msg = _persist_settings(cfg, stt)
                    if ok:
                        st.session_state.update(hold_unlocked=True, hold_seen=now, lock_new_code=code)
                        _rerun_frag()
                    st.error(msg)
            return False

        # ② 잠금 화면: 비밀번호 넣기
        lock = cfg.get("lock") or {}
        st.markdown('<div class="lk-title">🔒 내 보유 종목은 잠겨 있어요</div>'
                    '<div class="lk-sub">비밀번호를 넣으면 열려요. ' + f'열고 {LOCK_IDLE_MIN}분이 지나거나 창을 새로 열면 다시 잠겨요.</div>',
                    unsafe_allow_html=True)
        ip = _client_ip()
        _ok_h, _wait_h, _why_h = security.status("hold", ip)
        wait = _wait_h if not _ok_h else 0
        if wait > 0:
            st.error("보안 점검 중이라 잠시 비밀번호를 받지 않아요." if _why_h == "defense"
                     else f"너무 많이 틀려서 잠깐 멈췄어요. {wait // 60 + 1}분 뒤에 다시 넣어 주세요.")
        c1, c2 = st.columns([3, 1])
        pw = c1.text_input("비밀번호", type="password", key="lk_pw", label_visibility="collapsed",
                           placeholder="비밀번호", disabled=wait > 0)
        go = c2.button("열기", type="primary", width="stretch", key="lk_go", disabled=wait > 0)
        tried = go or (pw and pw != st.session_state.get("lk_last"))   # 자동 새로고침 때 같은 값으로 다시 세지 않게
        if tried and pw and wait <= 0:
            st.session_state["lk_last"] = pw
            if holdings.check_password(cfg, pw) or security.owner_key_ok(pw, _secret("OWNER_KEY")):
                security.success("hold", ip)
                _sec_log("내 보유 열기", ip, True)
                _rehash_if_old(cfg, pw)
                st.session_state.update(hold_unlocked=True, hold_seen=now, lk_fail=0)
                _rerun_frag()
            elif holdings._check(pw, _ports_pin()):       # 포트폴리오와 같이 쓰는 간편 비밀번호
                security.success("hold", ip)
                _sec_log("내 보유 열기(간편)", ip, True)
                st.session_state["port_open"] = now
                _rerun_frag()
            else:
                _sec_log("내 보유 비밀번호", ip, False)
                msg = security.fail("hold", ip, _alert_hook(), "내 보유 비밀번호")
                st.error(msg or f"비밀번호가 달라요. ({security.tries('hold', ip)}/{security.PER_KEY_MAX})")
        # (보안) 힌트는 화면에 띄우지 않아요 — 누구나 이 탭까지는 올 수 있어서요
        # 친구는 이 칸이 아니라 ⭐ 내 종목 탭에서 자기 비밀번호로 들어가요
        st.info("👥 **친구라면 여기가 아니에요.** 이 칸은 앱 주인 전용이에요. "
                "‘내 계좌 › 관심종목’ 탭에서 내 비밀번호를 치면 내 관심종목과 포트폴리오가 나와요.")
        st.button("‘내 계좌 › 관심종목’ 탭으로 가기", key="lk_to_watch",
                  on_click=lambda: st.session_state.update(main_tab_sel="⭐ 내 종목"))

        # ③ 비밀번호 찾기(다시 정하기)
        with st.expander("🔑 비밀번호를 잊으셨나요?"):
            st.caption("비밀번호는 암호화해서 저장해서 그대로 보여 드릴 수는 없어요. 아래 방법 중 하나로 확인하면 새 비밀번호로 바꿀 수 있어요.")
            # (보안) '복구 질문'은 답이 짧아 짐작으로 뚫릴 수 있어서 뺐어요 — 복구 코드·열쇠만 받아요
            ways = ["복구 코드"] + (["Secrets의 RESET_KEY"] if reset_key else [])
            way = st.segmented_control("확인 방법", ways, default="복구 코드", required=True, key="lk_way")
            _ok_r, _wait_r, _ = security.status("recover", ip)
            if not _ok_r:
                st.error(f"확인을 너무 많이 틀려서 잠시 막혔어요. {_wait_r // 60 + 1}분 뒤에 다시 해 주세요.")
                return False
            if way == "복구 질문":
                st.markdown(f"**{lock.get('question', '(질문 없음)')}**")
                proof = st.text_input("답", key="lk_ans")
                ok_proof = holdings.check_answer(cfg, proof) if proof else False
            elif way == "복구 코드":
                proof = st.text_input("복구 코드(예: ABCD-EFGH-JKLM)", key="lk_code")
                ok_proof = holdings.check_code(cfg, proof) if proof else False
            else:
                proof = st.text_input("RESET_KEY", type="password", key="lk_rk2")
                ok_proof = security.same_secret(proof, reset_key)
            if proof and not ok_proof:
                if proof != st.session_state.get("lk_proof_last"):           # 같은 값으로 다시 세지 않게
                    st.session_state["lk_proof_last"] = proof
                    _sec_log(f"비밀번호 찾기({way})", ip, False)
                    msg = security.fail("recover", ip, _alert_hook(), f"비밀번호 찾기({way})")
                    if msg:
                        st.error(msg)
                        return False
                st.error("확인이 안 됐어요. 다시 넣어 주세요.")
            if ok_proof:
                st.success("확인됐어요. 새 비밀번호를 정해 주세요.")
                n1 = st.text_input("새 비밀번호", type="password", key="lk_r1")
                n2 = st.text_input("한 번 더", type="password", key="lk_r2")
                if st.button("새 비밀번호로 바꾸기", type="primary", key="lk_reset"):
                    err = _pw_ok(n1, n2)
                    if err:
                        st.error(err)
                    else:
                        code = holdings.set_password(cfg, n1, new_code=(way == "복구 코드"))
                        ok, msg = _persist_settings(cfg, stt)
                        if ok:
                            st.session_state.update(hold_unlocked=True, hold_seen=now, lk_fail=0,
                                                    lock_new_code=code if code else None)
                            _rerun_frag()
                        st.error(msg)
    return False


def _security_panel(stt: dict):
    """🛡️ 보안: 앱 전체 잠금 · 접속 기록 · IP 차단/해제 · 점검표."""
    cfg = holdings.load_settings()
    with st.expander("🛡️ 보안 — 앱 전체 잠금 · 접속 기록 · 차단"):
        _snap = security.snapshot()
        _ok_key = len(_secret("OWNER_KEY")) >= security.OWNER_KEY_MIN
        st.markdown(
            f"**보안관 상태** — 방어 모드: {'🚨 켜짐(' + str(_snap['defense_left'] // 60 + 1) + '분 남음)' if _snap['defense_left'] else '🟢 꺼짐'}"
            f" · 최근 10분 실패 {_snap['recent_fails']}번 · 지금 막힌 주소 {len(_snap['locked'])}개"
            f" · 비상 열쇠 {'✅ 있음' if _ok_key else '⚠️ 없음(Secrets에 OWNER_KEY를 16자 이상으로 넣어 주세요)'}"
            f" · 경보 {'✅ 디스코드' if _alert_hook() else '⚠️ 없음'}")
        if _snap["locked"]:
            st.dataframe(pd.DataFrame(_snap["locked"]), hide_index=True, width="stretch")
        if _snap["defense_left"] and st.button("방어 모드 끄기", key="sec_end_def"):
            security.end_defense()
            st.rerun()
        _g = len(_secret("GUEST_PASSWORD")) >= GUEST_PW_MIN
        _lk = _secret("APP_LOCK").lower() in ("on", "true", "1", "yes")
        st.markdown(f"**앱 전체 잠금: {'🔒 켜짐' if _lk else '🔓 꺼짐(누구나 보드를 봐요)'}** — Streamlit Secrets에 APP_LOCK = \"on\"을 넣으면 첫 화면부터 비밀번호가 있어야 보여요."
                    + f" · 손님 비밀번호 {'✅ 있음' if _g else '⚠️ 없음(Secrets에 GUEST_PASSWORD를 ' + str(GUEST_PW_MIN) + '자 이상으로)'}")
        _gs = guard.snapshot()
        st.markdown(f"**문지기** — 막은 자동 수집 도구 {_gs['bots']}번 · 긁어가기 의심 차단 {_gs['blocks']}번 · 지금 막힌 주소 {len(_gs['now'])}개")
        for _gip in list(_gs["now"])[:10]:
            if st.button(f"{_gip} 풀기 ({_gs['now'][_gip] // 60 + 1}분 남음)", key=f"vg_free_{_gip}"):
                guard.free(_gip)
                st.rerun()
        if st.toggle("느린 곳 기록 보기", key="sec_perf"):
            st.code("\n".join([f"{a} {b}초\n" + "\n".join(f"   {v:>5.1f}  {k}" for k, v in c) for a, b, c in reversed(_SLOW)]
                              + [f"뉴스 {k}: {v}" for k, v in newsfeed.DIAG.items()] + _PERF_LOG[-60:][::-1]) or "느린 기록 없음")
        log = list(reversed(_sec_store()["log"]))
        st.markdown(f"**최근 접속 기록** ({len(log)}건 · 앱을 다시 켜면 비워져요)")
        if log:
            st.dataframe(pd.DataFrame(log[:200]), hide_index=True, height=240, width="stretch")
        cur = st.text_input("지금 비밀번호(차단·해제할 때)", type="password", key="sec_cur")
        c1, c2, c3 = st.columns([1.3, 1.6, 0.8])
        ip = c1.text_input("차단할 IP", key="sec_ip", placeholder="예: 203.0.113.7")
        memo = c2.text_input("메모", key="sec_memo", placeholder="예: 비밀번호 계속 틀림")
        if c3.button("차단", key="sec_ban", width="stretch", disabled=not ip.strip()):
            if not holdings.check_password(cfg, cur):
                st.error("위에 지금 비밀번호를 넣어야 차단할 수 있어요.")
            elif ip.strip() == _client_ip():
                st.error("지금 내가 쓰는 주소는 차단할 수 없어요.")
            else:
                cfg.setdefault("blocked_ips", []).append({"ip": ip.strip(), "at": data.now_kst().strftime("%Y-%m-%d %H:%M"),
                                                          "memo": memo.strip()})
                ok, msg = _persist_settings(cfg, stt)
                (st.success if ok else st.error)(f"{ip.strip()} 차단했어요. {msg}")
        bl = cfg.get("blocked_ips", [])
        if bl:
            st.markdown(f"**차단 목록** ({len(bl)}개)")
            for i, b in enumerate(bl):
                c1, c2 = st.columns([5, 1])
                c1.caption(f"🚫 {b.get('ip')} · {b.get('at', '')} · {b.get('memo', '')}")
                if c2.button("해제", key=f"sec_unban_{i}"):
                    if holdings.check_password(cfg, cur):
                        cfg["blocked_ips"] = [x for j, x in enumerate(bl) if j != i]
                        ok, msg = _persist_settings(cfg, stt)
                        (st.success if ok else st.error)(msg)
                        _rerun_frag()
                    else:
                        st.error("위에 지금 비밀번호를 넣어야 해제할 수 있어요.")
        st.caption(f"지금 내 주소: {_client_ip()} · 한 주소가 {SEC_MAX_FAIL}번 틀리면 1시간 막고, 하루 {SEC_AUTOBAN}번 넘게 틀리면 자동으로 차단 목록에 올려요.")
        st.markdown(
            "**꼭 같이 해 두세요(앱 밖 설정)**\n"
            "1. **GitHub 저장소 비공개(Private)** — 코드·보유 종목·리포트 파일을 아무도 못 봐요. 저장소 → Settings → Change visibility.\n"
            "2. **Streamlit 공유 설정 'Only specific people'** — 내가 허락한 이메일만 앱 주소에 들어올 수 있어요. "
            "앱 오른쪽 위 Share → Who can view this app. 가장 강력한 잠금이에요.\n"
            "3. **Secrets** — API 키·토큰은 Secrets에만 두고 코드·저장소에 절대 넣지 마세요.")


def _lock_settings(stt: dict):
    """열린 상태에서: 잠그기 · 비밀번호 바꾸기 · 힌트/복구 질문 바꾸기 · 복구 코드 새로 받기."""
    cfg = holdings.load_settings()
    lock = cfg.get("lock") or {}
    c1, c2 = st.columns([5, 1])
    c1.caption(f"🔓 열림 · 연 지 {LOCK_IDLE_MIN}분이 지나면 자동으로 잠겨요"
               + (f" · 비밀번호 바꾼 날 {lock['changed_at']}" if lock.get("changed_at") else ""))
    if c2.button("🔒 잠그기", width="stretch", key="lk_lock"):
        st.session_state["hold_unlocked"] = False
        _rerun_frag()
    _show_code_once()
    with st.expander("⚙️ 비밀번호 · 힌트 · 복구 설정"):
        what = st.segmented_control("바꿀 것", ["비밀번호", "힌트", "복구 질문", "복구 코드 새로 받기"], default="비밀번호",
                                    required=True, key="lk_what")
        cur = st.text_input("지금 비밀번호(확인용)", type="password", key="lk_cur")
        if what == "비밀번호":
            n1 = st.text_input("새 비밀번호", type="password", key="lk_c1")
            n2 = st.text_input("한 번 더", type="password", key="lk_c2")
        elif what == "힌트":
            new_hint = st.text_input("새 힌트(비우면 힌트 없음)", value=lock.get("hint", ""), key="lk_ch")
        elif what == "복구 질문":
            q, a = _question_inputs("lk_chq", lock.get("question"))
        else:
            st.caption("새 코드를 받으면 예전 복구 코드는 더 이상 안 돼요.")
        if st.button("저장", type="primary", key="lk_save"):
            if not holdings.check_password(cfg, cur):
                st.error("지금 비밀번호가 달라요.")
                return
            code = None
            if what == "비밀번호":
                err = _pw_ok(n1, n2)
                if err:
                    st.error(err)
                    return
                holdings.set_password(cfg, n1)
            elif what == "힌트":
                cfg["lock"]["hint"] = new_hint.strip()
            elif what == "복구 질문":
                if not a.strip():
                    st.error("답을 넣어 주세요.")
                    return
                cfg["lock"]["question"] = q.strip()
                cfg["lock"]["answer"] = holdings._hash(holdings._norm_answer(a))
            else:
                code = holdings.new_recovery_code()
                cfg["lock"]["code"] = holdings._hash(code.replace("-", ""))
            ok, msg = _persist_settings(cfg, stt)
            if ok:
                st.session_state["lock_new_code"] = code
                st.success(f"{what} 저장했어요.")
                _rerun_frag()
            else:
                st.error(msg)


@st.fragment
def render_holdings_tab(df: pd.DataFrame, quotes: dict):
    """💼 내 보유: 평단가를 넣으면 내 원칙으로 점검하고, 뉴스·리포트 근거를 모아 보여줘요."""
    stt = _rep_status()
    _sec_h("💼 내 보유 종목", "평단가를 넣으면 내 매매 원칙으로 점검해요 · 매수·매도 추천이 아니라 원칙 점검표예요")
    if not _lock_gate(stt):
        return
    if _is_owner():
        _lock_settings(stt)
        _security_panel(stt)
    store = holdings.load()
    board_labels = {s["code"]: s["name"] for s in STOCKS}

    with st.expander("➕ 보유 종목 추가", expanded=not store["holdings"]):
        c1, c2 = st.columns([1.4, 1])
        q = c1.text_input("종목 이름이나 코드", key="hold_q", placeholder="예: 인텍플러스, 064290")
        cands = []
        if q.strip():
            ql = q.strip().lower()
            cands = [(c, n) for c, n in board_labels.items() if ql in n.lower() or c.lower().startswith(ql)][:10]
            if data.is_kr(q.strip()) and len(q.strip()) == 6 and q.strip() not in board_labels:
                cands.insert(0, (q.strip(), q.strip()))
            if len(cands) < 5:
                cands += [x for x in naver_search(q.strip()) if x[0] not in {c for c, _ in cands}][:8]
        pick = c2.selectbox("찾은 종목", cands, format_func=lambda t: f"{t[1]} ({t[0]})", key="hold_pick",
                            placeholder="먼저 왼쪽에 검색", index=0 if cands else None)
        c1, c2, c3, c4 = st.columns(4)
        avg = c1.number_input("평단가", min_value=0.0, step=100.0, format="%.2f", key="hold_avg")
        qty = c2.number_input("수량(선택)", min_value=0.0, step=1.0, format="%.0f", key="hold_qty")
        bdate = c3.date_input("매수일", value=data.now_kst().date(), key="hold_date")
        stop = c4.number_input("손절 %(비우면 8% 또는 ATR)", min_value=0.0, max_value=50.0, step=0.5, value=0.0, key="hold_stop")
        c1, c2 = st.columns([3, 1])
        memo = c1.text_input("메모(선택)", key="hold_memo", placeholder="예: 후공정 섹터 2번째 돌파 진입")
        acct = c1.segmented_control("계좌", ["추세", "가치"], default="추세", required=True, key="hold_acct",
                                    format_func=lambda a: "📈 추세추종 계좌" if a == "추세" else "🌱 가치투자 계좌",
                                    help="추세·가치 계좌는 섞지 않는 게 원칙. 추세 = 돌파 매수·손절선 / 가치 = 가치우파에서 분할매수·가치훼손 시 매도")
        half = c1.checkbox("이미 절반 익절함(손절선을 본전으로)", key="hold_half")
        if c2.button("저장", type="primary", width="stretch", disabled=not (pick and avg > 0)):
            nh = holdings.new_holding(pick[0], pick[1], avg, qty, str(bdate), stop or None, half, memo, acct or "추세")
            if any(x["code"] == pick[0] for x in store["holdings"]):
                store["holdings"] = _merge_holdings(store["holdings"] + [nh])
                st.info(f"{pick[1]}은(는) 이미 있어서 추가 매수로 합쳤어요(수량 합산·평단 재계산).")
            else:
                store["holdings"].append(nh)
            ok, msg = _persist_holdings(store, stt)
            (st.success if ok else st.error)(msg)
            _rerun_frag()

    if not store["holdings"]:
        st.info("아직 넣은 보유 종목이 없어요. 위에서 종목과 평단가를 넣어 주세요.")
        return

    ctx = _hold_context(df)
    ctx["hold_groups"] = _hold_groups(df, store["holdings"])
    rows = []
    for h in store["holdings"]:
        m, bars, quote = _hold_metrics(h["code"], df, quotes, h["name"])
        rows.append((h, m, bars, holdings.judge(h, m, bars, ctx)))
    _render_mode(store, stt, ctx)
    _render_capital(store, rows, stt, ctx)
    _render_principles()

    # 요약
    tot_cost = sum(h["avg"] * h["qty"] for h, *_ in rows if h.get("qty"))
    tot_val = sum((_m.get("price") or 0) * h["qty"] for h, _m, *_ in rows if h.get("qty"))
    cnt = {}
    for *_, j in rows:
        cnt[j["verdict"]] = cnt.get(j["verdict"], 0) + 1
    c = st.columns(4)
    c[0].metric("보유 종목", f"{len(rows)}개")
    if tot_cost:
        c[1].metric("평가손익", f"{tot_val - tot_cost:+,.0f}원", f"{(tot_val / tot_cost - 1) * 100:+.2f}%")
    c[2].metric("손절·정리 신호", f"{sum(v for k, v in cnt.items() if k.startswith(('🛑', '📉', '⚠️')))}개")
    c[3].metric("시장", "60일선 위" if ctx["market_ok"] else ("60일선 아래" if ctx["market_ok"] is False else "-"),
                ctx["market_text"], delta_color="off")

    order = {"red": 0, "orange": 1, "purple": 2, "blue": 3, "yellow": 4, "green": 5, "gray": 6}
    dot = {"red": "🔴", "orange": "🟠", "purple": "🔥", "blue": "🔵", "yellow": "🟡", "green": "🟢", "gray": "⚪"}
    rows = sorted(rows, key=lambda x: order.get(x[3]["level"], 9))

    # 종목마다 탭: 맨 앞 '한눈에' + 종목 탭(판정 색 점 · 이름 · 수익률)
    labels = ["📊 한눈에"] + [f"{dot.get(j['level'], '⚪')} {h['name']} {(j['pnl'] or 0):+.1f}%" for h, m, b, j in rows]
    with st.container(key="hold_tabs"):
        try:
            tabs = st.tabs(labels, key="hold_tab_sel", on_change="rerun")
            lazy = True
        except TypeError:
            tabs = st.tabs(labels)
            lazy = False
    if (not lazy) or tabs[0].open:
        with tabs[0]:
            _holdings_overview(rows, dot)
    for tab, (h, m, bars, j) in zip(tabs[1:], rows):
        if (not lazy) or tab.open:       # (속도) 고른 종목 탭만 뉴스·차트를 불러와요
            with tab:
                _holding_card(h, m, bars, j, quotes, stt)

    _holdings_manager(store, stt)
    if stt["gh"]:
        st.caption("보유 종목은 GitHub 저장소의 user_holdings.json에 저장돼요. 저장소가 공개(Public)면 누구나 볼 수 있으니 "
                   "GitHub에서 저장소를 비공개(Private)로 바꿔 두세요.")


# ─────────────────────────── 👥 포트폴리오(카톡방 매매 기록) ───────────────────────────
@st.cache_data(ttl=20, show_spinner=False, max_entries=2)
def _ports_load(sig: str) -> dict:
    return _ports_remote().load()[0]


def _ports_remote():
    """카톡봇과 같이 쓰는 장부(GitHub ports 브랜치, 암호화)."""
    return ports.Remote(_secret("GITHUB_TOKEN"), _friends_keys(), _secret("GITHUB_REPO", ports.REPO))


@st.cache_resource(show_spinner=False)
def _ports_mock() -> dict:
    s = {"people": {"홍길동": {"aliases": []}, "성춘향": {"aliases": []}}, "trades": []}
    for i, (who, c, nm, side, px, q, d) in enumerate((
            ("홍길동", "005930", "삼성전자", "buy", 70000, 10, "2026-12-01"), ("홍길동", "005930", "삼성전자", "buy", 74000, 5, "2026-12-10"),
            ("홍길동", "000660", "SK하이닉스", "buy", 200000, 3, "2026-12-15"), ("성춘향", "000660", "SK하이닉스", "buy", 210000, 2, "2026-12-15"),
            ("성춘향", "000660", "SK하이닉스", "buy", 190000, 2, "2026-12-18"), ("성춘향", "005930", "삼성전자", "buy", 72000, 20, "2026-12-02"),
            ("성춘향", "005930", "삼성전자", "sell", 79000, 10, "2026-12-22"))):
        s["trades"].append({"id": str(i), "date": d, "time": "", "who": who, "side": side, "code": c, "name": nm,
                            "price": px, "qty": q, "atr": 5.0, "by": who, "src": "카톡"})
    return s


def _ports_update(fn):
    """장부 고치기 → (결과, 오류 글)."""
    try:
        out = fn(_ports_mock()) if data.MOCK else _ports_remote().update(fn)
        _ports_load.clear()
        swr_clear("wb_ports")                               # 관심종목 차트의 매수·매도 표시도 새 장부로
        return out, ""
    except ports.StoreError as e:
        return None, str(e)


def _ports_bars(code: str, quotes: dict) -> list[dict]:
    b = data.chart_with_live(load_chart(code, "일봉"), quotes.get(code), "일봉")
    if b is None or b.empty:
        return []
    b = b.dropna(subset=["high", "low", "close"])
    return [{"d": str(d)[:10], "h": float(h), "l": float(l), "c": float(c)}
            for d, h, l, c in zip(b["date"], b["high"], b["low"], b["close"])]


PT_CSS = """<style>
@import url('https://cdn.jsdelivr.net/npm/@sun-typeface/suit@2.0.5/fonts/variable/woff2/SUIT-Variable.css');
.st-key-ports_box,.st-key-ports_box :not([data-testid="stIconMaterial"]):not(.material-symbols-rounded){font-family:'SUIT Variable','Pretendard Variable',Pretendard,'Apple SD Gothic Neo','Malgun Gothic',sans-serif}
.st-key-ports_box .sec-h b{font-size:1.45rem!important}.st-key-ports_box .sec-h span{font-size:.95rem!important}
.st-key-ports_box button p{font-size:1.05rem!important}
.pt,.pt *{box-sizing:border-box;font-variant-numeric:tabular-nums;letter-spacing:-.015em}.pt{color:var(--ink);font-size:1.08rem;line-height:1.45}
.pt h4{font-size:1.32rem!important;font-weight:800!important;margin:1.6rem 0 .7rem!important;padding:0!important;color:var(--ink)}
.pt small,.pt .s{color:var(--sub);font-size:.92rem;font-weight:500}
.pt-2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem}
.pt-c{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:1.4rem 1.5rem;min-width:0}
.pt-c .n{display:flex;align-items:center;gap:.55rem;font-size:1.3rem;font-weight:800}.pt-c .n i{width:12px;height:12px;border-radius:50%}
.pt-c .n u{margin-left:auto;text-decoration:none;font-size:.92rem;font-weight:700;background:var(--pri-soft);color:var(--pri-ink);border-radius:999px;padding:.2rem .7rem}
.pt-c .r{font-size:2.9rem;font-weight:800;line-height:1.15;margin-top:.55rem;letter-spacing:-.035em}.pt-c .m{font-size:1.45rem;font-weight:700}
.pt-k{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.8rem 1rem;margin-top:1.1rem;padding-top:1.1rem;border-top:1px solid var(--line)}
.pt-k span{display:block;color:var(--sub);font-size:.95rem}.pt-k b{font-size:1.2rem;font-weight:700;white-space:nowrap}
.pt-h{margin-top:1.1rem;border-top:1px solid var(--line)}.pt-h div{display:flex;justify-content:space-between;gap:1rem;padding:.7rem 0;border-bottom:1px solid var(--line2)}.pt-h div:last-child{border:0;padding-bottom:0}
.pt-h b{font-weight:700;font-size:1.12rem}.pt-h em{font-style:normal;text-align:right;font-weight:700;white-space:nowrap}.pt-h small{display:block}
.stApp .pt table{width:100%;border-collapse:collapse;margin:0;font-size:1.08rem;white-space:nowrap}.stApp .pt th,.stApp .pt td{border:0;border-bottom:1px solid var(--line);padding:.8rem .7rem;text-align:right;color:inherit}
.stApp .pt th{color:var(--sub);font-weight:600;font-size:.95rem}.stApp .pt th:first-child,.stApp .pt td:first-child{text-align:left}.pt td small{display:block}
.pt .cmp td:first-child{color:var(--sub);font-weight:600}.pt .cmp td{font-weight:700}
.pt ul{margin:0;padding-left:1.2rem}.pt li{margin:.45rem 0;font-size:1.12rem;line-height:1.6}.pt.x{overflow-x:auto;padding-top:.9rem}.pt.s{color:var(--sub);font-size:.95rem;font-weight:500;padding:.75rem .1rem}
.pt .bs{display:inline-block;font-weight:800;border-radius:7px;padding:.05rem .5rem;font-size:.95rem;margin-right:.35rem}
.en-g{margin:1.3rem 0 .5rem;display:flex;align-items:baseline;gap:.5rem}.en-g b{font-size:1.12rem;font-weight:800}.en-g span{color:var(--sub);font-size:.95rem;font-weight:700}
.en-c{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:1rem 1.1rem;margin-bottom:.7rem}
.en-t{display:flex;align-items:baseline;gap:.6rem;flex-wrap:wrap}.en-t b{font-size:1.18rem;font-weight:800}.en-t em{font-style:normal;color:var(--sub);font-size:.95rem}
.en-t .now{margin-left:auto;font-weight:700}
.en-v{display:flex;flex-wrap:wrap;gap:.4rem;margin:.55rem 0 .2rem}.en-v span{font-size:.9rem;font-weight:700;border-radius:999px;padding:.2rem .7rem;background:var(--pri-soft);color:var(--pri-ink)}
.en-s{margin:.5rem 0 .3rem}.en-s svg{width:100%;height:auto;max-height:190px;display:block}
.en-p{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.7rem}
.en-p>div{border:1px solid var(--line2);border-radius:12px;padding:.7rem .8rem;min-width:0}
.en-p .w{display:flex;align-items:center;gap:.45rem;font-weight:800;font-size:1rem}.en-p .w i{width:10px;height:10px;border-radius:50%}
.en-p .w u{margin-left:auto;text-decoration:none;font-size:.82rem;font-weight:800;border-radius:6px;padding:.08rem .5rem}
.en-k{display:grid;grid-template-columns:auto 1fr;gap:.25rem .7rem;margin:.5rem 0 .35rem;font-size:.98rem}.en-k span{color:var(--sub)}.en-k b{text-align:right;font-weight:700}
.en-e{display:flex;flex-direction:column;gap:.2rem;border-top:1px dashed var(--line);padding-top:.4rem;font-size:.88rem}
.en-e div{display:flex;gap:.4rem;align-items:center}.en-e small{margin-left:auto;color:var(--sub)}
.en-tag{font-size:.78rem;font-weight:800;border-radius:5px;padding:.02rem .4rem;white-space:nowrap}
.en-none{color:var(--sub);font-size:.95rem;padding:.6rem 0}
.ph-t{font-weight:800;font-size:1.08rem;margin:.7rem 0 .1rem;color:var(--ink)}.ph-t small{color:var(--sub);font-weight:500;font-size:.86rem;margin-left:.45rem}
.ph-n{padding:.1rem 0}.ph-n b{font-size:1.08rem;font-weight:800;line-height:1.2;margin-right:.4rem}.ph-n small{color:var(--sub);font-size:.8rem}
.ph-s{color:var(--sub);font-size:.9rem;margin-top:.15rem;font-variant-numeric:tabular-nums}.ph-s em{font-style:normal;font-weight:800}.ph-s em.up{color:#D6333B}.ph-s em.dn{color:#1F66C9}
[class*="st-key-phr_"]{border:1px solid var(--line);border-radius:14px;padding:.8rem .95rem;background:var(--card)}
.phc{border-left:5px solid #D6333B;padding:.05rem 0 .05rem .8rem}.phc.dn{border-left-color:#1F66C9}
.phc-h{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap}.phc-h b{font-size:1.32rem;font-weight:800;color:var(--ink);line-height:1.2}.phc-h small{color:var(--sub);font-size:.85rem}
.phc-r{margin-left:auto;font-size:1.45rem;font-weight:900;padding:.08rem .7rem;border-radius:10px;font-variant-numeric:tabular-nums}.phc-r.up{background:#FDECEC;color:#D6333B}.phc-r.dn{background:#EAF1FB;color:#1F66C9}
.phc-g{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:.5rem;margin:.65rem 0 .6rem}
.phc-g>div{background:rgba(110,122,145,.08);border-radius:11px;padding:.5rem .75rem;min-width:0}
.phc-g span{display:block;color:var(--sub);font-size:.8rem;font-weight:700}
.phc-g b{display:block;font-size:1.32rem;font-weight:800;color:var(--ink);font-variant-numeric:tabular-nums;line-height:1.3;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.phc-g b.up{color:#D6333B}.phc-g b.dn{color:#1F66C9}.phc-g em{display:block;font-style:normal;font-size:.78rem;color:var(--sub);font-variant-numeric:tabular-nums}
.phc-t{display:flex;flex-wrap:wrap;gap:.35rem;align-items:center;margin-bottom:.35rem}.phc-t .lbl{font-size:.82rem;font-weight:800;color:var(--sub);margin-right:.1rem}
.phc-t .ev{font-size:.92rem;border-radius:8px;padding:.22rem .6rem;font-variant-numeric:tabular-nums;white-space:nowrap}.phc-t .ev.b{background:#FDECEC;color:#9F1D1D}.phc-t .ev.s{background:#EAF1FB;color:#1F4F99}
.phc-t .ev i{font-style:normal;font-weight:800;margin-right:.35rem}.phc-t .ev b{font-weight:800;margin-left:.15rem}
[class*="st-key-ph_add_"]{border:1px dashed var(--line);border-radius:14px;padding:.6rem .8rem}
[class*="st-key-phlog_"]{border-bottom:1px solid var(--line);padding:.25rem 0}
[class*="st-key-phr_"] [data-testid="stMarkdownContainer"],[class*="st-key-phlog_"] [data-testid="stMarkdownContainer"],[class*="st-key-ph_msg_"] [data-testid="stMarkdownContainer"]{margin-bottom:0!important}
.ph-l{display:flex;gap:.55rem;align-items:center;flex-wrap:wrap;padding:.15rem 0;font-size:1rem;font-variant-numeric:tabular-nums}.ph-l .d{color:var(--sub);font-size:.88rem}
.ph-l .sd{font-size:.8rem;font-weight:800;border-radius:5px;padding:.05rem .45rem}.ph-l .sd.b{background:#FDECEC;color:#D6333B}.ph-l .sd.s{background:#EEF4FC;color:#1F66C9}
.ph-l small{color:var(--sub);font-size:.78rem}
.ph-msg{border-radius:12px;padding:.6rem .85rem;font-weight:700;font-size:.98rem}.ph-msg.ok{background:#EEF8F2;color:#1E7A45}.ph-msg.bad{background:#FDECEC;color:#B42318}
@media(max-width:640px){
[class*="st-key-phr_"]{padding:.6rem .6rem}
[class*="st-key-phr_"] [data-testid="stHorizontalBlock"]{display:grid!important;grid-template-columns:1fr 1fr;gap:.4rem!important}
[class*="st-key-phr_"] [data-testid="stColumn"],[class*="st-key-phlog_"] [data-testid="stColumn"],[class*="st-key-ph_add_"] [data-testid="stColumn"],[class*="st-key-ph_msg_"] [data-testid="stColumn"]{width:100%!important;min-width:0!important}
.phc-g{grid-template-columns:repeat(2,minmax(0,1fr));gap:.4rem}.phc-g>div:last-child{grid-column:1/-1}.phc-g b{font-size:1.15rem}
.phc-h b{font-size:1.18rem}.phc-r{font-size:1.25rem}.phc{padding-left:.6rem}
[class*="st-key-phr_"] button p{font-size:.92rem!important;white-space:nowrap}
[class*="st-key-phlog_"] [data-testid="stHorizontalBlock"]{display:grid!important;grid-template-columns:1fr 2.6rem 2.6rem;gap:.3rem!important;align-items:center}
[class*="st-key-ph_add_"] [data-testid="stHorizontalBlock"]{display:grid!important;grid-template-columns:1fr 1fr;gap:.4rem!important;align-items:end}
[class*="st-key-ph_add_"] [data-testid="stColumn"]:first-child,[class*="st-key-ph_add_"] [data-testid="stColumn"]:last-child{grid-column:1/-1}
[class*="st-key-ph_msg_"] [data-testid="stHorizontalBlock"]{display:grid!important;grid-template-columns:1fr auto;gap:.4rem!important;align-items:center}
.ph-l{font-size:.94rem;gap:.4rem}}
@media(max-width:760px){.en-p{grid-template-columns:1fr}.en-c{padding:.85rem .8rem}}
@media(max-width:760px){.pt-2{gap:.6rem}.pt-c{padding:1rem .85rem;border-radius:14px}.pt-c .n{font-size:1.08rem}.pt-c .n u{display:none}.pt-c .r{font-size:1.75rem}.pt-c .m{font-size:1.02rem}
.pt-k{grid-template-columns:1fr;gap:.5rem}.pt-k span{font-size:.85rem}.pt-k b{font-size:1.05rem}.pt-h div{display:block}.pt-h em{text-align:left;white-space:normal}.pt h4{font-size:1.18rem!important}
.stApp .pt table{font-size:1rem}.stApp .pt th,.stApp .pt td{padding:.65rem .35rem;white-space:normal}
.pt .own thead{display:none}.pt .own,.pt .own tbody{display:block}.pt .own tr{display:grid;grid-template-columns:repeat(3,1fr);gap:.7rem .4rem;border:1px solid var(--line);border-radius:14px;padding:.95rem;margin-bottom:.6rem}
.stApp .pt .own td{border:0;padding:0;text-align:left}.pt .own td:before{content:attr(data-k);display:block;color:var(--sub);font-size:.84rem;font-weight:500}.pt .own td:first-child{grid-column:1/3;font-size:1.15rem}.pt .own td:first-child:before{display:none}}
</style>"""
PT_COLOR = ("#5B47F5", "#E0672B")


def _pt_tone(v) -> str:
    return "var(--ink)" if not v else UP if v > 0 else DOWN


def _pt_num(v, fmt: str, none: str = "-") -> str:
    return none if v is None else format(v, fmt)


def _ports_table(rows: list[dict]):
    tone = {"stop": UP, "target": "#1E7A45"}
    cols = ("종목", "수량", "평단", "현재가", "수익률", "손절가", "익절가", "평가손익")
    body = ""
    for r in rows:
        p = r["p"]
        col = _pt_tone(p["ret"])
        st_ = {"stop": "손절가 아래", "target": "익절가 도달"}.get(p["state"], "")
        chip = f'<small style="color:{tone[p["state"]]};font-weight:700">{st_}</small>' if st_ else ""
        lock = "" if p["lock"] is None else ("본전으로 올림" if p["lock"] == 0 else f"+{p['lock']}R로 올림")
        cells = [f'<b>{html.escape(r["name"])}</b>{chip}', f'{p["qty"]:,}주', f'{p["avg"]:,.0f}',
                 "-" if p["price"] is None else f'{p["price"]:,.0f}',
                 "-" if p["ret"] is None else f'<b style="color:{col}">{p["ret"]:+.1f}%</b>',
                 f'{p["stop"]:,.0f}<small>{lock or "%+.1f%%" % ((p["stop"] / p["avg"] - 1) * 100)}</small>',
                 f'{p["target"]:,.0f}<small>{(p["target"] / p["avg"] - 1) * 100:+.1f}%</small>',
                 "-" if p["price"] is None else f'<b style="color:{col}">{(p["price"] - p["avg"]) * p["qty"]:+,.0f}</b>']
        body += "<tr>" + "".join(f'<td data-k="{k}">{c}</td>' for k, c in zip(cols, cells)) + "</tr>"
    st.markdown(f'<div class="pt x"><table class="own"><thead><tr>{"".join(f"<th>{x}</th>" for x in cols)}</tr></thead><tbody>{body}</tbody></table></div>', unsafe_allow_html=True)


def _ports_card(s: dict, color: str, lead: bool, holds: bool) -> str:
    """한 사람 카드: 수익률(크게) · 수익금 · 네 숫자 · 보유 종목."""
    e = html.escape
    k = "".join(f'<div><span>{n}</span><b style="color:{c}">{v}</b></div>' for n, v, c in (
        ("평가손익", f'{s["open"]:+,.0f}원', _pt_tone(s["open"])), ("실현손익", f'{s["realized"]:+,.0f}원', _pt_tone(s["realized"])),
        ("지금까지 산 금액", f'{s["bought"]:,.0f}원', "inherit"), ("평가금액", f'{s["value"]:,.0f}원', "inherit")))
    h = ""
    if holds:
        h = '<div class="pt-h">' + ("".join(
            f'<div><span><b>{e(r["name"])}</b><small>{r["p"]["qty"]:,}주 · 평단 {r["p"]["avg"]:,.0f}</small></span>'
            f'<em style="color:{_pt_tone(r["p"]["ret"])}">{_pt_num(r["p"]["ret"], "+.1f")}%<small>손절 {r["p"]["stop"]:,.0f} · 익절 {r["p"]["target"]:,.0f}</small></em></div>'
            for r in s["rows"]) or '<div><small>보유 종목이 없어요</small></div>') + "</div>"
    return (f'<div class="pt-c"><div class="n"><i style="background:{color}"></i>{e(s["who"])}{"<u>수익률 앞섬</u>" if lead else ""}</div>'
            f'<div class="r" style="color:{_pt_tone(s["ret"])}">{_pt_num(s["ret"], "+.1f", "기록 없음")}{"%" if s["ret"] is not None else ""}</div>'
            f'<div class="m" style="color:{_pt_tone(s["pnl"])}">{s["pnl"]:+,.0f}원</div><div class="pt-k">{k}</div>{h}</div>')


def _ports_cards(S: list[dict], holds: bool) -> None:
    rets = [s["ret"] for s in S if s["ret"] is not None]
    best = max(rets) if len(rets) > 1 and max(rets) - min(rets) >= 0.05 else None
    st.markdown('<div class="pt"><div class="pt-2">' + "".join(
        _ports_card(s, PT_COLOR[i % 2], best is not None and s["ret"] == best, holds) for i, s in enumerate(S)) + "</div></div>", unsafe_allow_html=True)


EN_TAG = {"첫 진입": ("#5B47F5", "#EEEBFE"), "재진입": ("#5B47F5", "#EEEBFE"), "불타기": (UP, "#FDECEC"), "추가": ("#51616C", "#F0F2F5"),
          "물타기": ("#B26A00", "#FFF1DC"), "일부 매도": (DOWN, "#EEF4FC"), "정리": (DOWN, "#E3ECF9")}


def _en_tag(t: str) -> str:
    fg, bg = EN_TAG.get(t, ("#51616C", "#F0F2F5"))
    return f'<span class="en-tag" style="color:{fg};background:{bg}">{t}</span>'


def _en_svg(bars: list[dict], who_ev: list[tuple[str, dict]], avgs: list[tuple[str, float]]) -> str:
    """가격 선 + 두 사람 매수(●)·매도(○) 점 + 지금 평단(점선). 첫 매매 한 달 전부터 오늘까지."""
    if not bars or not who_ev:
        return ""
    first = min(e["date"] for _, ev in who_ev for e in ev)
    lo_d = (pd.Timestamp(first) - pd.Timedelta(days=30)).strftime("%Y-%m-%d")
    b = [x for x in bars if x["d"] >= lo_d] or bars[-60:]
    if len(b) < 2:
        return ""
    W, H, P = 1000, 150, 10
    ys = [x["c"] for x in b] + [e["price"] for _, ev in who_ev for e in ev] + [a for _, a in avgs]
    lo, hi = min(ys), max(ys)
    if hi <= lo:
        hi = lo + 1
    X = lambda i: P + (W - 2 * P) * i / (len(b) - 1)  # noqa: E731
    Y = lambda v: P + (H - 2 * P) * (1 - (v - lo) / (hi - lo))  # noqa: E731
    idx = {x["d"]: i for i, x in enumerate(b)}
    pos = lambda d: idx.get(d, next((i for i, x in enumerate(b) if x["d"] >= d), len(b) - 1))  # noqa: E731
    out = [f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg">',
           f'<polyline fill="none" stroke="#B4BBC4" stroke-width="1.6" points="{" ".join(f"{X(i):.1f},{Y(x["c"]):.1f}" for i, x in enumerate(b))}"/>']
    for col, a in avgs:
        out.append(f'<line x1="{P}" x2="{W - P}" y1="{Y(a):.1f}" y2="{Y(a):.1f}" stroke="{col}" stroke-width="1.2" stroke-dasharray="5 4" opacity=".8"/>')
    for col, ev in who_ev:
        for e in ev:
            x, y = X(pos(e["date"])), Y(e["price"])
            out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="7" fill="{col if e["side"] == "buy" else "#fff"}" stroke="{col if e["side"] == "sell" else "#fff"}" stroke-width="{2.4 if e["side"] == "sell" else 1.5}"/>')
    d0, d1 = b[0]["d"], b[-1]["d"]
    out.append(f'<text x="{P}" y="{H - 1}" font-size="13" fill="#8A93A0">{d0[2:].replace("-", ".")}</text>'
               f'<text x="{W - P}" y="{H - 1}" font-size="13" fill="#8A93A0" text-anchor="end">{d1[2:].replace("-", ".")}</text></svg>')
    return "".join(out)


def _ports_entries(store: dict, a: dict, b: dict, bars_of) -> None:
    """종목별 진입 비교 — 누가 어떤 종목에 언제·얼마에 들어갔나. 둘 다 산 / 한 사람만 산 종목으로 나눠요."""
    e = html.escape
    A, B = ports.entries(store, a["who"]), ports.entries(store, b["who"])
    if not A and not B:
        return
    col = {a["who"]: PT_COLOR[0], b["who"]: PT_COLOR[1]}
    md = lambda d: d[5:].replace("-", "/")  # noqa: E731
    won = lambda v: f"{v:,.0f}"  # noqa: E731

    def side(who: str, x: dict | None, now: float | None) -> str:
        c = col[who]
        if not x:
            return f'<div><div class="w"><i style="background:{c}"></i>{e(who)}</div><div class="en-none">안 샀어요</div></div>'
        hold = x["qty"] > 0
        chip = (f'<u style="background:{c}1A;color:{c}">보유 {x["qty"]:,}주</u>' if hold else '<u style="background:#F0F2F5;color:#51616C">정리</u>')
        rows = [("첫 진입", f'{md(x["first"])} · {won(x["first_price"])}')]
        if hold:
            rows.append(("평단", won(x["avg"]) + (f' <small style="color:{_pt_tone(now / x["avg"] - 1)}">{(now / x["avg"] - 1) * 100:+.1f}%</small>' if now else "")))
            if x["open_first"] and x["open_first"] != x["first"]:
                rows.append(("이번 진입", md(x["open_first"])))
        else:
            last = x["events"][-1]
            rows.append(("정리", f'{md(last["date"])} · {won(last["price"])}'))
        days = (data.now_kst().date() - pd.Timestamp(x["open_first"] or x["first"]).date()).days
        rows.append(("보유 기간" if hold else "매매 기간", f"{days}일째" if hold else f'{(pd.Timestamp(x["last"]) - pd.Timestamp(x["first"])).days}일'))
        ev = "".join(f'<div>{_en_tag(v["tag"])}<span>{md(v["date"])}</span><b>{won(v["price"])}</b><small>{v["qty"]:,}주</small></div>' for v in x["events"][-6:])
        more = f'<div><small>앞의 {len(x["events"]) - 6}건 생략</small></div>' if len(x["events"]) > 6 else ""
        return (f'<div><div class="w"><i style="background:{c}"></i>{e(who)}{chip}</div>'
                f'<div class="en-k">{"".join(f"<span>{k}</span><b>{v}</b>" for k, v in rows)}</div><div class="en-e">{more}{ev}</div></div>')

    def verdict(x: dict, y: dict) -> str:
        out = []
        dx, dy = x["open_first"] or x["first"], y["open_first"] or y["first"]
        if dx != dy:
            w, n = (a["who"], (pd.Timestamp(dy) - pd.Timestamp(dx)).days) if dx < dy else (b["who"], (pd.Timestamp(dx) - pd.Timestamp(dy)).days)
            out.append(f"{_josa_s(w, '이', '가')} {n}일 먼저 진입")
        else:
            out.append("같은 날 진입")
        px = x["avg"] if x["qty"] else x["first_price"]
        py = y["avg"] if y["qty"] else y["first_price"]
        if px and py and abs(px / py - 1) >= 0.0005:
            w = a["who"] if px < py else b["who"]
            out.append(f"{'평단' if x['qty'] and y['qty'] else '진입가'}은 {_josa_s(w, '이', '가')} {abs(1 - min(px, py) / max(px, py)) * 100:.1f}% 낮음")
        return '<div class="en-v">' + "".join(f"<span>{e(t)}</span>" for t in out) + "</div>"

    def card(code: str) -> str:
        x, y = A.get(code), B.get(code)
        nm = (x or y)["name"]
        bars = bars_of(code)
        now = bars[-1]["c"] if bars else None
        chg = (bars[-1]["c"] / bars[-2]["c"] - 1) * 100 if len(bars) > 1 else None
        svg = _en_svg(bars, [(col[w], v["events"]) for w, v in ((a["who"], x), (b["who"], y)) if v],
                      [(col[w], v["avg"]) for w, v in ((a["who"], x), (b["who"], y)) if v and v["qty"]])
        return (f'<div class="en-c"><div class="en-t"><b>{e(nm)}</b><em>{code}</em>'
                + (f'<span class="now">{won(now)} <small style="color:{_pt_tone(chg)}">{chg:+.2f}%</small></span>' if now else "") + "</div>"
                + (verdict(x, y) if x and y else "")
                + (f'<div class="en-s">{svg}</div>' if svg else "")
                + f'<div class="en-p">{side(a["who"], x, now)}{side(b["who"], y, now)}</div></div>')

    def order(codes):
        def k(c):
            xs = [v for v in (A.get(c), B.get(c)) if v]
            return (not any(v["qty"] > 0 for v in xs), -int(max(v["last"] for v in xs).replace("-", "")))
        return sorted(codes, key=k)
    both = order([c for c in A if c in B])
    only_a, only_b = order([c for c in A if c not in B]), order([c for c in B if c not in A])
    st.markdown(f'<div class="pt"><h4>종목별 진입 비교</h4><p class="s">누가 어떤 종목에 언제·얼마에 들어갔는지 — 보유 중인 종목이 위, 최근에 움직인 종목 순. '
                f'그림: <b style="color:{PT_COLOR[0]}">●</b><b style="color:{PT_COLOR[1]}">●</b> 매수 · ○ 매도 · 점선 = 지금 평단</p></div>', unsafe_allow_html=True)
    for title, codes in (("둘 다 산 종목", both), (f"{a['who']}만 산 종목", only_a), (f"{b['who']}만 산 종목", only_b)):
        if not codes:
            continue
        html_cards = "".join(card(c) for c in codes[:12])
        st.markdown(f'<div class="pt"><div class="en-g"><b>{e(title)}</b><span>{len(codes)}종목</span></div>{html_cards}</div>', unsafe_allow_html=True)
        if len(codes) > 12:
            with st.expander(f"{title} 나머지 {len(codes) - 12}종목"):
                st.markdown('<div class="pt">' + "".join(card(c) for c in codes[12:]) + "</div>", unsafe_allow_html=True)


def _josa_s(s: str, a: str, b: str) -> str:
    return ports._josa(s, a, b)


def _ports_compare(store: dict, S: list[dict], bars_of) -> None:
    """① 종목별 진입 비교(누가·언제·얼마에) → ② 날짜별 진입 기록 → ③ 수익·습관 비교(접어 둠)."""
    e = html.escape
    a, b = S[0], S[1]
    _ports_entries(store, a, b, bars_of)
    head = f'<tr><th></th><th>{e(a["who"])}</th><th>{e(b["who"])}</th></tr>'
    tags = {w: {v["id"]: v["tag"] for x in ports.entries(store, w).values() for v in x["events"]} for w in (a["who"], b["who"])}
    days: dict = {}
    for t in store["trades"]:
        if t["who"] in (a["who"], b["who"]):
            days.setdefault(t["date"], {}).setdefault(t["who"], []).append(t)
    if days:
        def acts(who, ts):
            return "".join(f'<div>{_en_tag(tags[who].get(t["id"], "매수" if t["side"] == "buy" else "매도"))} <b>{e(t["name"])}</b>'
                           f'<small>{t["price"]:,.0f}원 × {t["qty"]:,}주</small></div>' for t in ts) or '<span class="s">-</span>'
        st.markdown(f'<div class="pt"><h4>날짜별 진입 기록</h4><table class="cmp"><thead>{head}</thead><tbody>' + "".join(
            f'<tr><td>{d[5:].replace("-", "/")}</td><td>{acts(a["who"], x.get(a["who"], []))}</td><td>{acts(b["who"], x.get(b["who"], []))}</td></tr>'
            for d, x in sorted(days.items(), reverse=True)[:20]) + "</tbody></table></div>", unsafe_allow_html=True)
    with st.expander("수익 · 매매 습관 비교 (참고)"):
        _ports_habits(store, S, bars_of)


def _ports_habits(store: dict, S: list[dict], bars_of) -> None:
    e = html.escape
    a, b = S[0], S[1]
    rows = [{"날짜": pd.Timestamp(d), "이름": s["who"], "수익금": v} for s in (a, b) for d, v in ports.curve(store, s["who"], bars_of)]
    if len({r["날짜"] for r in rows}) >= 2:
        st.markdown('<div class="pt"><h4>누적 수익금 흐름</h4></div>', unsafe_allow_html=True)
        st.altair_chart(alt.Chart(pd.DataFrame(rows)).mark_line(strokeWidth=3, point=len(rows) < 40).encode(
            x=alt.X("날짜:T", title=None, axis=alt.Axis(format="%m.%d", grid=False, labelFontSize=13)),
            y=alt.Y("수익금:Q", title=None, axis=alt.Axis(labelExpr="format(datum.value / 10000, '+,.0f') + '만'", labelFontSize=13, tickCount=5)),
            color=alt.Color("이름:N", scale=alt.Scale(domain=[a["who"], b["who"]], range=list(PT_COLOR)), legend=alt.Legend(orient="top", title=None, labelFontSize=14)),
            tooltip=[alt.Tooltip("날짜:T", format="%Y-%m-%d"), "이름:N", alt.Tooltip("수익금:Q", format="+,.0f")]).properties(height=280, width="container"))

    def line(k, f):
        return f"<tr><td>{k}</td><td>{f(a)}</td><td>{f(b)}</td></tr>"
    pct = lambda v: "-" if v is None else f'<span style="color:{_pt_tone(v)}">{v:+.1f}%</span>'  # noqa: E731
    head = f'<tr><th></th><th>{e(a["who"])}</th><th>{e(b["who"])}</th></tr>'
    body = "".join((
        line("매수", lambda s: f'{s["buys"]}번<small>{s["bought"]:,.0f}원</small>'), line("매도", lambda s: f'{s["sells"]}번<small>{s["sold"]:,.0f}원</small>'),
        line("이익 보고 판 비율", lambda s: _pt_num(s["win_rate"], ".0f") + ("%" if s["win_rate"] is not None else "")),
        line("이익 난 매도 평균", lambda s: pct(s["avg_win"])), line("손실 난 매도 평균", lambda s: pct(s["avg_loss"])),
        line("팔기까지 평균", lambda s: "-" if s["avg_days"] is None else f'{s["avg_days"]:.0f}일'),
        line("오를 때 추가 매수", lambda s: f'{s["up_adds"]}번'), line("내릴 때 추가 매수", lambda s: f'{s["down_adds"]}번'),
        line("손절가보다 늦게 판 것", lambda s: f'{s["late_stops"]}번'),
        line("가장 큰 비중", lambda s: "-" if not s["top"] else f'{e(s["top"][0])}<small>{s["top"][1]:.0f}%</small>')))
    st.markdown(f'<div class="pt"><h4>매수 · 매도 비교</h4><table class="cmp"><thead>{head}</thead><tbody>{body}</tbody></table></div>', unsafe_allow_html=True)

    fs = ports.findings(a, b)
    few = min(a["sells"], b["sells"]) < 5
    st.markdown('<div class="pt"><h4>무엇이 달랐나</h4>' + ("<ul>" + "".join(f"<li>{e(x)}</li>" for x in fs) + "</ul>" if fs else '<p class="s">두 사람 모두 매매를 적으면 차이를 정리해 드려요.</p>')
                + (f'<p class="s">매도 기록이 {e(a["who"])} {a["sells"]}번, {e(b["who"])} {b["sells"]}번이라 승률과 평균은 아직 참고만 하세요.</p>' if few else "") + "</div>", unsafe_allow_html=True)



def _ports_pin() -> dict | None:
    """간편 비밀번호 해시(암호화된 장부 안). 없거나 장부를 못 열면 None."""
    try:
        if data.MOCK:
            return _ports_mock().get("pin")
        return _ports_load(hashlib.sha256(_secret("GITHUB_TOKEN").encode()).hexdigest()[:12]).get("pin") if _secret("GITHUB_TOKEN") else None
    except ports.StoreError:
        return None


def _port_gate(store: dict) -> bool:
    """포트폴리오 전용 비밀번호. 해시는 공개 저장소가 아니라 암호화된 장부 안에만 둬요(짧은 숫자라 공개되면 바로 풀려요).
    이 간편 비밀번호 하나로 💼 내 보유까지 열려요(보안 설정·친구 관리는 주인 비밀번호만)."""
    ss = st.session_state
    if _is_owner() or _pin_open():
        return True
    if not store.get("pin"):                            # 아직 안 정했으면 주인 비밀번호로만
        st.info("비밀번호를 아직 정하지 않았어요. PC의 카톡봇 폴더에서 **봇_업데이트.bat**을 실행하면 새 비밀번호를 물어봐요. "
                "거기서 정한 비밀번호로 여기와 내 보유가 모두 열려요.")
        with st.expander("내 보유 비밀번호를 알고 있어요"):
            return _lock_gate(_rep_status())
    ip = _client_ip()
    ok, wait, why = security.status("port", ip)
    if not ok:
        st.error("보안 점검 중이라 잠시 비밀번호를 받지 않아요." if why == "defense" else f"너무 많이 틀려서 잠깐 멈췄어요. {wait // 60 + 1}분 뒤에 다시 넣어 주세요.")
        return False
    with st.form("port_pin", border=False):
        c1, c2 = st.columns([3, 1])
        pw = c1.text_input("포트폴리오 비밀번호", type="password", label_visibility="collapsed", placeholder="포트폴리오 비밀번호")
        go = c2.form_submit_button("열기", type="primary", width="stretch")
    if go and pw:
        if holdings._check(pw, store["pin"]):
            security.success("port", ip)
            ss["port_open"] = time.time()
            _rerun_frag()
        msg = security.fail("port", ip, _alert_hook(), "포트폴리오 비밀번호")
        st.error(msg or f"비밀번호가 달라요. ({security.tries('port', ip)}/{security.PER_KEY_MAX})")
    return False


def _port_pin_form(store: dict):
    """주인 비밀번호로 연 화면에서만: 포트폴리오 비밀번호 정하기·바꾸기."""
    if not _is_owner():
        return
    has = bool(store.get("pin"))
    with st.expander("포트폴리오 비밀번호 바꾸기" if has else "포트폴리오 비밀번호 정하기 (한 번만)", expanded=not has):
        with st.form("port_pin_set", clear_on_submit=True, border=False):
            c1, c2 = st.columns([3, 1])
            pw = c1.text_input("새 비밀번호(4자 이상)", type="password", label_visibility="collapsed", placeholder="새 비밀번호(4자 이상)")
            go = c2.form_submit_button("저장", type="primary", width="stretch")
        if go:
            if len(pw) < 4:
                st.error("4자 이상으로 정해 주세요.")
            else:
                rec = holdings._hash(pw)
                _, err = _ports_update(lambda s: s.update(pin=rec))
                if err:
                    st.error(err)
                else:
                    st.success("저장했어요. 이제 이 비밀번호로 포트폴리오가 열려요.")


def _ports_px(code: str, quotes: dict) -> float | None:
    """지금 값(실시간 시세). 없으면 None."""
    p = (quotes.get(code) or {}).get("price")
    try:
        return float(p) if p and float(p) > 0 else None
    except (TypeError, ValueError):
        return None


def _ports_names(store: dict) -> dict[str, str]:
    """종목 추가 칸에서 고를 수 있는 이름: 장부에 있는 종목 → 코스피·코스닥 전 종목 → 국내 상장 ETF."""
    out = {t["code"]: t["name"] for t in reversed(store["trades"])}
    for u in load_universe():
        out.setdefault(str(u.get("code")), str(u.get("name")))
    try:
        for e in load_etf_items()[0]:
            out.setdefault(str(e.get("code")), str(e.get("name")))
    except Exception:  # noqa: BLE001 — ETF 목록이 없어도 주식은 고를 수 있게
        pass
    return {c: n for c, n in out.items() if c and n}


def _ports_card_html(code: str, x: dict, px: float | None, today) -> str:
    """보유 종목 한 장: 수익률을 크게, 수량·평단·지금 값·평가손익·첫 매수를 큰 숫자 칸으로, 아래에 이번 보유의 매매(언제·얼마에·몇 주)를 차례로."""
    kr = data.is_kr(code)
    w = (lambda v: f"{v:,.0f}원") if kr else (lambda v: f"{v:,.2f}")
    pnl = (px / x["avg"] - 1) * 100 if px and x["avg"] else None
    up = pnl is None or pnl >= 0
    gain = (px - x["avg"]) * x["qty"] if px else None
    d0 = pd.Timestamp(x["open_first"]).date()
    days = (today - d0).days
    md = lambda s: s[5:].replace("-", "/") if s[:4] == str(today.year) else s[2:].replace("-", "/")  # noqa: E731
    ev = x["events"]
    i0 = max((j for j, e in enumerate(ev) if e["tag"] in ("첫 진입", "재진입")), default=0)
    lot = ev[i0:]
    more = max(0, len(lot) - 10)
    chips = "".join(
        f'<span class="ev {"b" if e["side"] == "buy" else "s"}"><i>{md(e["date"])}</i>{e["tag"]} <b>{w(e["price"])} × {int(e["qty"]):,}주</b></span>'
        for e in lot[-10:])
    cost = x["avg"] * x["qty"]
    return (f'<div class="phc {"up" if up else "dn"}">'
            f'<div class="phc-h"><b>{html.escape(x["name"])}</b><small>{code}</small>'
            + (f'<span class="phc-r {"up" if up else "dn"}">{pnl:+.1f}%</span>' if pnl is not None else "") + '</div>'
            '<div class="phc-g">'
            f'<div><span>수량</span><b>{int(x["qty"]):,}주</b></div>'
            f'<div><span>평단가</span><b>{w(x["avg"])}</b><em>산 돈 {w(cost)}</em></div>'
            f'<div><span>지금 값</span><b>{w(px) if px else "-"}</b></div>'
            f'<div><span>평가손익</span><b class="{"up" if up else "dn"}">{(f"{gain:+,.0f}원" if kr else f"{gain:+,.2f}") if gain is not None else "-"}</b></div>'
            f'<div><span>첫 매수</span><b>{md(x["open_first"])}</b><em>{"오늘 샀어요" if days <= 0 else f"{days}일째 보유"}</em></div>'
            '</div>'
            f'<div class="phc-t"><span class="lbl">{"언제 얼마에 사고 팔았나" if any(e["side"] == "sell" for e in lot) else "언제 얼마에 샀나"}</span>{chips}'
            + (f'<span class="lbl">(앞의 {more}건은 아래 매매 기록에)</span>' if more else "") + '</div></div>')


def _ports_holds_edit(store: dict, who: str, quotes: dict) -> None:
    """보유 종목 고치기: 버튼 한 번이면 바로 저장돼요.
    종목마다 '더 샀어요'·'팔았어요'·'고치기'·🗑️, 아래에 종목 추가(이름 치면 바로 찾고 지금 값이 미리 들어가요),
    맨 아래 매매 기록 한 줄씩 ✏️·🗑️. 고칠 때마다 위에 알림과 '되돌리기'가 떠요."""
    ss = st.session_state
    n = ss.setdefault("ports_ed_n", 0)
    E = {c: x for c, x in ports.entries(store, who).items() if x["qty"] > 0}
    today = data.now_kst().date()
    can_undo = bool((store.get("undo_edit") or {}).get(who))

    def act(fn, ok_msg: str, undo: bool = False):
        """장부 고치기 → 알림(되돌리기 버튼) → 칸 다시 그리기. fn은 안 되면 이유 글, 되면 None."""
        out, err = _ports_update(fn)
        err = err or (out if isinstance(out, str) else "")
        ss["ports_ed_msg"] = {"ok": not err, "m": err or ok_msg, "who": who, "t": time.time(), "undo": undo}
        ss["ports_ed_toast"] = True
        ss["ports_ed_n"] = n + 1
        _rerun_frag()

    def save_rows(base: list[dict], pend: dict, ok_msg: str):
        err = _ports_edit_save(who, base, pend, quotes)
        ss["ports_ed_msg"] = {"ok": not err, "m": err or ok_msg, "who": who, "t": time.time(), "undo": False}
        ss["ports_ed_toast"] = True
        ss["ports_ed_n"] = n + 1
        _rerun_frag()

    def trade(code: str, name: str, side: str, px: float, qty: int, d: str) -> dict:
        return {"id": uuid.uuid4().hex[:16], "date": d, "time": f"{data.now_kst():%H:%M}", "who": who, "side": side, "code": code, "name": name,
                "price": float(px), "qty": int(qty), "atr": ports.atr20(_ports_bars(code, quotes), d) if side == "buy" else None, "by": "앱", "src": "앱"}

    def won(code: str, v: float) -> str:
        return f"{v:,.0f}원" if data.is_kr(code) else f"{v:,.2f}"

    fmt = lambda code: "%.0f" if data.is_kr(code) else "%.2f"  # noqa: E731
    stp = lambda code: 10.0 if data.is_kr(code) else 0.01      # noqa: E731

    # ── 알림 + 되돌리기 ──
    msg = ss.get("ports_ed_msg")
    if msg and (msg.get("who") != who or time.time() - msg.get("t", 0) > 180):
        msg = None
    if msg and ss.pop("ports_ed_toast", False):
        st.toast(msg["m"], icon="✅" if msg["ok"] else "⚠️")
    with st.container(key=f"ph_msg_{who}"):
        if msg:
            c = st.columns([5, 1.3], vertical_alignment="center")
            c[0].markdown(f'<div class="ph-msg {"ok" if msg["ok"] else "bad"}">{"✅" if msg["ok"] else "⚠️"} {html.escape(msg["m"])}</div>', unsafe_allow_html=True)
            if msg["ok"] and can_undo and c[1].button("되돌리기 취소" if msg.get("undo") else "되돌리기", key=f"ph_undo_{who}_{n}",
                                                      icon=":material/undo:", width="stretch"):
                act(lambda s_: (ports.undo_edit(s_, who), None)[1],
                    "다시 고친 상태로 돌렸어요." if msg.get("undo") else "되돌렸어요. 잘못 눌렀으면 '되돌리기 취소'를 누르세요.", undo=not msg.get("undo"))

    # ── 보유 종목: 버튼 하나로 ──
    st.markdown('<div class="ph-t">보유 종목 <small>버튼을 누르면 바로 저장돼요</small></div>', unsafe_allow_html=True)
    if not E:
        st.caption(f"{who} 보유 종목이 없어요. 아래 '종목 추가'에서 넣으세요.")
    for code, x in sorted(E.items(), key=lambda kv: kv[1]["open_first"] or ""):
        k = f"{who}_{code}_{n}"
        px = _ports_px(code, quotes)
        with st.container(key=f"phr_{k}"):
            st.markdown(_ports_card_html(code, x, px, today), unsafe_allow_html=True)
            c = st.columns([1.15, 1.15, 1.0, .5], vertical_alignment="center")
            with c[0].popover("더 샀어요", icon=":material/add:", width="stretch", key=f"php_b_{k}"):
                with st.form(f"phf_b_{k}", border=False):
                    st.markdown(f"**{html.escape(x['name'])} 더 산 것 적기**")
                    bp = st.number_input("산 가격", min_value=0.0, step=stp(code), value=float(px or x["avg"]), format=fmt(code), key=f"phb_p_{k}")
                    bq = st.number_input("산 수량", min_value=1, step=1, value=1, key=f"phb_q_{k}")
                    bd = st.date_input("산 날짜", value=today, max_value=today, key=f"phb_d_{k}", format="YYYY/MM/DD")
                    if st.form_submit_button("매수 적기", type="primary", width="stretch", icon=":material/check:"):
                        if bp <= 0:
                            st.error("가격을 넣어 주세요.")
                        else:
                            t = trade(code, x["name"], "buy", bp, bq, str(bd))
                            act(lambda s_, t=t: ports.apply_edits(s_, who, {}, [t], set()),
                                f"{x['name']} {int(bq):,}주 {won(code, bp)} 매수를 적었어요. 이제 {int(x['qty']) + int(bq):,}주예요.")
            with c[1].popover("팔았어요", icon=":material/remove:", width="stretch", key=f"php_s_{k}"):
                with st.form(f"phf_s_{k}", border=False):
                    st.markdown(f"**{html.escape(x['name'])} 판 것 적기**")
                    sp = st.number_input("판 가격", min_value=0.0, step=stp(code), value=float(px or x["avg"]), format=fmt(code), key=f"phs_p_{k}")
                    sq = st.number_input(f"판 수량 (갖고 있는 {int(x['qty']):,}주 · 전부 팔았으면 그대로)", min_value=1, max_value=int(x["qty"]), step=1,
                                         value=int(x["qty"]), key=f"phs_q_{k}")
                    sd = st.date_input("판 날짜", value=today, max_value=today, key=f"phs_d_{k}", format="YYYY/MM/DD")
                    if st.form_submit_button("매도 적기", type="primary", width="stretch", icon=":material/check:"):
                        if sp <= 0:
                            st.error("가격을 넣어 주세요.")
                        else:
                            t = trade(code, x["name"], "sell", sp, sq, str(sd))
                            left = int(x["qty"]) - int(sq)
                            gain = (sp / x["avg"] - 1) * 100 if x["avg"] else 0
                            act(lambda s_, t=t: ports.apply_edits(s_, who, {}, [t], set()),
                                f"{x['name']} {int(sq):,}주 {won(code, sp)} 매도를 적었어요({gain:+.1f}%). "
                                + (f"{left:,}주 남았어요." if left else "전부 정리했어요."))
            with c[2].popover("고치기", icon=":material/edit:", width="stretch", key=f"php_e_{k}"):
                with st.form(f"phf_e_{k}", border=False):
                    st.markdown(f"**{html.escape(x['name'])} 수량·평단 고치기**")
                    qv = st.number_input("수량", min_value=0, step=1, value=int(x["qty"]), key=f"phe_q_{k}")
                    av = st.number_input("평단가", min_value=0.0, step=stp(code), value=float(round(x["avg"], 2)), format=fmt(code), key=f"phe_a_{k}")
                    dv = st.date_input("첫 매수일", value=pd.Timestamp(x["open_first"]).date(), max_value=today, key=f"phe_d_{k}", format="YYYY/MM/DD")
                    st.caption("매수 기록을 평단 그대로 한 줄로 합쳐요. 판 기록은 그대로 남아요.")
                    if st.form_submit_button("저장", type="primary", width="stretch", icon=":material/check:"):
                        d = str(dv)
                        atr = ports.atr20(_ports_bars(code, quotes), d) if d != x["open_first"] else None
                        act(lambda s_, code=code, x=x, qv=qv, av=av, d=d, atr=atr: ports.set_holding(s_, who, code, x["name"], int(qv), float(av), d, atr),
                            f"{x['name']} {int(qv):,}주 · 평단 {won(code, av)}으로 고쳤어요." if qv else f"{ports._josa(x['name'], '을', '를')} 지웠어요.")
            if c[3].button("", key=f"ph_x_{k}", icon=":material/delete:", help=f"{x['name']} 지우기 (위 '되돌리기'로 살릴 수 있어요)", width="stretch"):
                act(lambda s_, code=code, x=x: ports.set_holding(s_, who, code, x["name"], 0, 0), f"{ports._josa(x['name'], '을', '를')} 지웠어요.")

    # ── 종목 추가: 이름을 치면 바로 찾고, 지금 값이 미리 들어가요 ──
    st.markdown('<div class="ph-t">종목 추가 <small>이미 있는 종목을 고르면 추가 매수로 적혀요</small></div>', unsafe_allow_html=True)
    names = _ports_names(store)
    with st.container(key=f"ph_add_{who}"):
        c = st.columns([2.8, 1.5, 1.1, 1.4, 1.2], vertical_alignment="bottom")
        pick = c[0].selectbox("종목", list(names), index=None, key=f"ph_an_{who}_{n}", accept_new_options=True,
                              placeholder="종목명이나 코드 (예: 삼성, 005930)", format_func=lambda v: f"{names[v]} · {v}" if v in names else str(v))
        code0, cands = (pick if pick in names else None), []
        if pick and not code0:                    # 직접 친 글(엔터): 이름·코드가 딱 맞으면 그 종목, 아니면 비슷한 종목을 골라 쓰게
            q = ports.norm(str(pick))
            code0 = next((c for c, nm in names.items() if q in (ports.norm(c), ports.norm(nm))), None)
            cands = [] if code0 else [c for c, nm in names.items() if q and q in ports.norm(nm)][:6]
        px0 = _ports_px(code0, quotes) if code0 else None
        if code0 and px0 is None:
            px0 = _ports_px(code0, load_quotes((code0,))[0])
        kk = f"{who}_{code0 or 'x'}_{n}"
        av = c[1].number_input("산 가격 (지금 값)" if px0 else "산 가격", min_value=0.0, step=stp(code0 or "000000"), value=float(px0 or 0),
                               format=fmt(code0 or "000000"), key=f"ph_aa_{kk}")
        qv = c[2].number_input("수량", min_value=0, step=1, value=0, key=f"ph_aq_{kk}")
        dv = c[3].date_input("산 날짜", value=today, max_value=today, key=f"ph_ad_{kk}", format="YYYY/MM/DD")
        if cands:
            st.caption("혹시 이 종목인가요? 누르면 바로 골라져요.")
            cc = st.columns(len(cands))
            for j, cd in enumerate(cands):
                cc[j].button(names[cd], key=f"ph_cand_{who}_{cd}_{n}", width="stretch",
                             on_click=lambda k_=f"ph_an_{who}_{n}", cd=cd: st.session_state.__setitem__(k_, cd))
        if c[4].button("＋ 추가", type="primary", width="stretch", key=f"ph_ago_{kk}", disabled=not pick):
            hit = (code0, names[code0]) if code0 else None
            if not hit:
                try:
                    hit, cand = ports.resolve(str(pick).strip(), naver_search)
                except ports.StoreError as e:
                    hit, cand = None, [str(e)]
                if not hit:
                    ss["ports_ed_msg"] = {"ok": False, "m": f"'{pick}' 종목을 못 찾았어요." + (f" 혹시 {' · '.join(cand)}?" if cand else ""),
                                          "who": who, "t": time.time(), "undo": False}
                    _rerun_frag()
            if qv <= 0 or av <= 0:
                ss["ports_ed_msg"] = {"ok": False, "m": "수량과 가격을 넣어 주세요.", "who": who, "t": time.time(), "undo": False}
                _rerun_frag()
            t = trade(hit[0], hit[1], "buy", av, qv, str(dv))
            act(lambda s_: ports.apply_edits(s_, who, {}, [t], set()),
                f"{hit[1]} {int(qv):,}주 {won(hit[0], av)} 매수를 적었어요." + (" (이미 있던 종목이라 추가 매수로 들어갔어요)" if hit[0] in E else ""))

    # ── 매매 기록: 한 줄씩 ✏️ 고치기 · 🗑️ 지우기 ──
    mine = [t for t in store["trades"] if t["who"] == who]
    base = [t for _, t in sorted(enumerate(mine), key=lambda it: (it[1]["date"], it[0]), reverse=True)]
    with st.expander(f"매매 기록 {len(base):,}건 — 한 줄씩 ✏️ 고치기 · 🗑️ 지우기"):
        if not base:
            st.caption("아직 기록이 없어요.")
        more = ss.get(f"ph_more_{who}", 20)
        for i, t in enumerate(base[:more]):
            k = f"{who}_{t['id']}_{n}"
            buy = t["side"] == "buy"
            with st.container(key=f"phlog_{k}"):
                c = st.columns([6, .6, .6], vertical_alignment="center")
                c[0].markdown(f'<div class="ph-l"><span class="d">{t["date"]}</span><span class="sd {"b" if buy else "s"}">{"매수" if buy else "매도"}</span>'
                              f'<b>{html.escape(t["name"])}</b><span class="v">{won(t["code"], float(t["price"]))} × {int(t["qty"]):,}주</span>'
                              + (f'<small>{html.escape(str(t.get("src") or ""))}</small>' if t.get("src") else "") + '</div>', unsafe_allow_html=True)
                with c[1].popover("", icon=":material/edit:", width="stretch", key=f"phl_e_{k}", help="이 기록 고치기"):
                    with st.form(f"phlf_{k}", border=False):
                        st.markdown("**이 기록 고치기**")
                        row = {"날짜": st.date_input("날짜", value=pd.Timestamp(t["date"]).date(), max_value=today, key=f"phl_d_{k}", format="YYYY/MM/DD"),
                               "구분": st.segmented_control("구분", ["매수", "매도"], default="매수" if buy else "매도", key=f"phl_s_{k}") or ("매수" if buy else "매도"),
                               "종목": st.text_input("종목명 또는 코드", t["name"], key=f"phl_n_{k}"),
                               "가격": st.number_input("가격", min_value=0.0, step=stp(t["code"]), value=float(t["price"]), format=fmt(t["code"]), key=f"phl_p_{k}"),
                               "수량": st.number_input("수량", min_value=1, step=1, value=int(t["qty"]), key=f"phl_q_{k}")}
                        if st.form_submit_button("저장", type="primary", width="stretch", icon=":material/check:"):
                            save_rows(base, {"edited_rows": {i: row}}, f"{row['날짜']} {row['종목']} 기록을 고쳤어요.")
                if c[2].button("", key=f"phl_x_{k}", icon=":material/delete:", help="이 기록 지우기 (위 '되돌리기'로 살릴 수 있어요)", width="stretch"):
                    save_rows(base, {"deleted_rows": [i]}, f"{t['date']} {t['name']} {'매수' if buy else '매도'} 기록을 지웠어요.")
        if len(base) > more and st.button(f"더 보기 ({len(base) - more:,}건 더)", key=f"ph_more_b_{who}_{n}", type="tertiary"):
            ss[f"ph_more_{who}"] = more + 40
            _rerun_frag()
    if can_undo and not msg and st.button("마지막으로 고친 것 되돌리기", key=f"ph_undo2_{who}_{n}", icon=":material/undo:", type="tertiary"):
        act(lambda s_: (ports.undo_edit(s_, who), None)[1], "되돌렸어요. 잘못 눌렀으면 '되돌리기 취소'를 누르세요.", undo=True)
    st.markdown('<div class="pt s">카톡에 “삼성전자 150000원 5주 매도”처럼 적어도 똑같이 들어가요.</div>', unsafe_allow_html=True)


def _ports_edit_save(who: str, base: list[dict], pend: dict, quotes: dict) -> str:
    """표에서 바뀐 줄만 검사해 저장. 문제가 있으면 그 글, 없으면 빈 글(하나라도 틀리면 아무것도 저장하지 않아요)."""
    known = {ports.norm(t["name"]): (t["code"], t["name"]) for t in base}

    def fix(row: dict, old: dict | None) -> dict | str:
        d = str(row.get("날짜") or (old or {}).get("date") or data.now_kst().date())[:10]
        nm = str(row["종목"] or "").strip() if "종목" in row else (old or {}).get("name", "")
        px, qt = row.get("가격", (old or {}).get("price")), row.get("수량", (old or {}).get("qty"))
        side = {"매수": "buy", "매도": "sell"}.get(row.get("구분"), (old or {}).get("side") or "buy")
        if not nm or not px or not qt or float(px) <= 0 or int(qt) <= 0:
            return f"{nm or '새 줄'}: 종목·가격·수량을 모두 채워 주세요."
        if d > str(data.now_kst().date()):
            return f"{nm}: 날짜가 오늘보다 뒤예요."
        if old and nm == old["name"]:
            hit = (old["code"], old["name"])
        else:
            hit = known.get(ports.norm(nm))
            if not hit:
                hit, cand = ports.resolve(nm, naver_search)
                if not hit:
                    return f"'{nm}' 종목을 못 찾았어요." + (f" 혹시 {' · '.join(cand)}?" if cand else "")
        out = {"date": d, "side": side, "code": hit[0], "name": hit[1], "price": float(px), "qty": int(qt)}
        if not old or d != old["date"] or hit[0] != old["code"]:          # 날짜나 종목이 바뀌면 손절폭(ATR)도 그날 것으로
            out["atr"] = ports.atr20(_ports_bars(hit[0], quotes), d)
        return out

    edits, adds = {}, []
    dels = {base[int(i)]["id"] for i in pend.get("deleted_rows") or [] if int(i) < len(base)}
    try:
        for i, row in (pend.get("edited_rows") or {}).items():
            t = base[int(i)]
            if t["id"] in dels:
                continue
            r = fix(row, t)
            if isinstance(r, str):
                return r
            edits[t["id"]] = r
        for row in pend.get("added_rows") or []:
            if not any(row.get(k) for k in ("종목", "가격", "수량")):
                continue                                                  # 아무것도 안 쓴 빈 줄
            r = fix(row, None)
            if isinstance(r, str):
                return r
            adds.append({"id": uuid.uuid4().hex[:16], "time": f"{data.now_kst():%H:%M}", "who": who, "by": "앱", "src": "앱", **r})
    except ports.StoreError as e:
        return str(e)
    out, err = _ports_update(lambda s: ports.apply_edits(s, who, edits, adds, dels))
    return err or out or ""


@st.fragment
def render_ports_tab(quotes: dict, home: bool = False):
    """👥 포트폴리오: 카톡방에 적은 매매 — 두 사람 비교 · 이름별 상세. home=True면 홈에 비교 카드만."""
    st.markdown(PT_CSS, unsafe_allow_html=True)
    with st.container(key="ports_box"):
        _ports_body(quotes, home)


def _ports_body(quotes: dict, home: bool):
    _sec_h("포트폴리오", "수익률과 수익금 비교")
    if not _secret("GITHUB_TOKEN") and not data.MOCK:
        st.info("Streamlit Secrets에 GITHUB_TOKEN이 있어야 카톡봇과 장부를 같이 쓸 수 있어요.")
        return
    try:
        store = _ports_mock() if data.MOCK else _ports_load(hashlib.sha256(_secret("GITHUB_TOKEN").encode()).hexdigest()[:12])
    except ports.StoreError as e:
        st.error(f"장부를 못 열었어요 — {e}")
        return
    if home and not store.get("pin") and not _is_owner():
        st.caption("PC의 카톡봇 폴더에서 봇_업데이트.bat을 실행해 비밀번호를 정하면 여기에 바로 보여요.")
        return
    if not _port_gate(store):
        return
    if not home:
        _port_pin_form(store)
    names = list(store["people"]) or sorted({t["who"] for t in store["trades"]})
    if not names:
        st.info("아직 등록된 이름이 없어요. PC에서 카톡봇 설치(봇_설치.bat)를 하면 거기서 넣은 이름이 여기에 나와요.")
        return
    codes = {t["code"] for t in store["trades"]}
    q = {**quotes, **(load_quotes(tuple(sorted(codes - set(quotes))))[0] if codes - set(quotes) else {})}
    memo: dict = {}

    def bars_of(c):
        if c not in memo:
            memo[c] = _ports_bars(c, q)
        return memo[c]
    if home:
        _ports_cards([ports.summary(store, n, bars_of) for n in names[:2]], holds=False)
        st.markdown(f'<div class="pt"><a href="{_tab_url("👥 포트폴리오")}" target="_self" style="color:var(--pri-ink);font-weight:700;text-decoration:none">보유 종목과 매매 비교 보기 →</a></div>', unsafe_allow_html=True)
        return
    BOTH = "둘 비교"
    c1, c2 = st.columns([4, 1])
    view = c1.segmented_control("보기", ([BOTH] if len(names) > 1 else []) + names, default=BOTH if len(names) > 1 else names[0], required=True,
                                key="ports_view", label_visibility="collapsed")
    if c2.button("새로 받기", key="ports_reload", width="stretch"):
        _ports_load.clear()
        _rerun_frag()
    if view == BOTH:
        pair = names[:2]
        if len(names) > 2:
            pair = st.multiselect("비교할 두 사람", names, default=names[:2], max_selections=2, key="ports_pair")
            if len(pair) < 2:
                st.caption("두 사람을 골라 주세요.")
                return
        S = [ports.summary(store, n, bars_of) for n in pair]
        _ports_cards(S, holds=True)
        st.markdown('<div class="pt s">큰 숫자는 (평가손익 + 실현손익) ÷ 지금까지 산 금액이에요. 수수료와 세금은 뺀 숫자예요.</div>', unsafe_allow_html=True)
        with st.expander("✏️ 보유 종목 고치기 — 더 샀어요 · 팔았어요 · 지우기 · 추가", expanded=True):
            _ports_holds_edit(store, st.segmented_control("누구", pair, default=pair[0], required=True, key="ports_edit_who", label_visibility="collapsed"), q)
        _ports_compare(store, S, bars_of)
        if any(s["unpriced"] for s in S):
            st.caption("현재가를 못 받은 종목은 평가금액과 수익에서 뺐어요.")
        return
    who = view
    s = ports.summary(store, who, bars_of)
    rows = s["rows"]
    st.markdown(f'<div class="pt">{_ports_card(s, PT_COLOR[names.index(who) % 2], False, False)}</div>', unsafe_allow_html=True)
    if s["unpriced"]:
        st.caption(f"현재가를 못 받은 {s['unpriced']}종목은 평가금액과 수익에서 뺐어요.")
    if rows:
        _ports_table(rows)
        st.markdown('<div class="pt s">손절가는 평단 -8%(첫 매수일 ATR이 더 크면 ATR)이고 +2R에 본전으로 올려요. 익절가는 첫 매수가 기준 3R이에요. 수수료와 세금은 뺀 숫자예요.</div>', unsafe_allow_html=True)
    else:
        st.info(f"{who} 보유 종목이 없어요. 카톡방에 '삼성전자 70000원 10주 매수'처럼 적거나 아래에서 추가하세요.")
    st.markdown('<div class="pt"><h4>보유 종목 고치기</h4></div>', unsafe_allow_html=True)
    _ports_holds_edit(store, who, q)


# ─────────────────────────── 👀 보유 살피기 ───────────────────────────
MAIN_TABS_LAZY = {"v": True}      # 메인 탭이 '보는 탭만 그리기'인지(아니면 잠금 화면을 두 탭에서 동시에 그리지 않게)
MON_AI_EVERY = 15                 # 자동 AI 판단 간격(분)


@st.cache_data(ttl=180, show_spinner=False, max_entries=80)
def load_news_live(code: str, name: str) -> dict:
    """살피기 탭 뉴스는 3분마다 새로 모아요(내 보유 탭은 10분)."""
    if data.MOCK:
        return holdings.mock_gather(code, name)
    return holdings.gather(code, name, data.is_kr(code))


@st.cache_resource(show_spinner=False)
def _mon_ai_store() -> dict:
    """AI 판단 결과를 서버에 잠깐 기억해요(휴대폰·PC에서 같이 보이게). {보유id: {res, err, ts, running}}"""
    return {"lock": threading.Lock(), "items": {}}


@st.cache_resource(show_spinner=False)
def _mon_pool():
    from concurrent.futures import ThreadPoolExecutor
    return ThreadPoolExecutor(max_workers=3)


def _mon_ai_run(hid: str, stt: dict, payload: str, j: dict):
    """AI 판단 한 번(뒤에서 돌 때도 씀). streamlit 함수는 부르지 않아요."""
    store = _mon_ai_store()
    if data.MOCK or not stt.get("key"):
        res, err = (holdings.mock_ai_judge(j), "") if data.MOCK else (None, "ANTHROPIC_API_KEY가 없어요.")
    else:
        res, err = holdings.ai_judge(stt["key"], stt["model"], payload)
    with store["lock"]:
        old = store["items"].get(hid) or {}
        store["items"][hid] = {"res": res or old.get("res"), "err": err, "ts": time.time(), "running": False,
                               "verdict_at_run": j.get("verdict")}


def _mon_ai_submit(hid: str, stt: dict, payload: str, j: dict):
    store = _mon_ai_store()
    with store["lock"]:
        it = store["items"].setdefault(hid, {})
        if it.get("running"):
            return
        it["running"] = True
    _mon_pool().submit(_mon_ai_run, hid, stt, payload, j)


def _vol50(bars) -> float | None:
    if bars is None or len(bars) < 21:
        return None
    v = pd.to_numeric(bars["volume"], errors="coerce").to_numpy(dtype=float)
    base = np.nanmean(v[-51:-1])
    return float(base) if base and not np.isnan(base) else None


def _eok(v) -> str:
    return "-" if v is None or pd.isna(v) else f"{v:+,.0f}억"


def _mon_alerts(h, m, j, quote, pace, ev) -> list[tuple[str, str]]:
    """눈에 띄게 보여줄 알림 (색, 문구)."""
    out = []
    price, stop, t3 = m.get("price"), j.get("stop_price"), j.get("target3r")
    if price and stop and h.get("account") != "가치":
        if price <= stop:
            out.append(("red", f"손절선 {stop:,.0f} 이탈"))
        elif (price / stop - 1) * 100 < 2:
            out.append(("orange", f"손절선까지 {(price / stop - 1) * 100:.1f}%"))
    if price and t3 and price >= t3 and not h.get("half_taken"):
        out.append(("blue", f"3R 목표 {t3:,.0f} 도달 — 절반 익절 구간"))
    chg = m.get("change")
    if chg is not None and not pd.isna(chg):
        if chg <= -5 and (pace or 0) >= 1.5:
            out.append(("red", f"오늘 {chg:+.1f}% · 거래량 페이스 {pace:.1f}배 — 물량 출회"))
        elif chg >= 5 and (pace or 0) >= 1.5:
            out.append(("purple", f"오늘 {chg:+.1f}% · 거래량 페이스 {pace:.1f}배 — 강한 수요"))
    n_today = sum(1 for x in (ev or {}).get("news", []) if holdings.news_is_today(x.get("time")))
    if n_today:
        out.append(("gray", f"오늘 뉴스 {n_today}건"))
    return out


MON_CSS = """<style>
.mn-strip{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0 10px}
.mn-al{font-size:.86rem;padding:5px 10px;border-radius:999px;border:1px solid;font-weight:600}
.mn-wrap{overflow-x:auto;border:1px solid #E6E9EE;border-radius:12px;background:#fff}
.mn-tbl{width:100%;border-collapse:collapse;font-size:.9rem;white-space:nowrap}
.mn-tbl th{background:#F7F8FA;color:#51616C;font-weight:600;padding:8px 10px;text-align:right;border-bottom:1px solid #E6E9EE}
.mn-tbl td{padding:9px 10px;text-align:right;border-bottom:1px solid #F0F2F5;vertical-align:middle}
.mn-tbl .l{text-align:left}
.mn-tbl tr:last-child td{border-bottom:none}
.mn-code{color:#8A96A0;font-size:.78rem;margin-left:6px}
.mn-badge{display:inline-block;padding:2px 8px;border-radius:999px;border:1px solid;font-size:.8rem;font-weight:700}
.mn-sub{color:#8A96A0;font-size:.76rem;display:block}
.mn-ai{border:1.5px solid;border-radius:14px;padding:14px 16px;margin:6px 0 4px;background:#fff}
.mn-ai-top{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:6px}
.mn-ai-state{font-size:1.15rem;font-weight:800;padding:4px 12px;border-radius:10px}
.mn-ai-head{font-weight:700;font-size:1rem}
.mn-ai-meta{color:#8A96A0;font-size:.78rem;margin-left:auto}
.mn-ai h6{margin:10px 0 4px;font-size:.84rem;color:#51616C}
.mn-ai ul{margin:0 0 0 18px;padding:0}
.mn-ai li{margin:2px 0;font-size:.92rem}
.mn-sc{display:grid;grid-template-columns:minmax(120px,40%) 1fr;gap:4px 12px;font-size:.9rem}
.mn-sc span{color:#16212B;font-weight:600}
.mn-sc em{font-style:normal;color:#33424D}
.mn-note{background:#F7F8FA;border-radius:8px;padding:6px 10px;font-size:.86rem;margin-top:8px}
.mn-news a{display:block;padding:7px 0;border-bottom:1px solid #F0F2F5;text-decoration:none;color:#16212B}
.mn-news a span{font-size:.92rem}
.mn-news a em{display:block;font-style:normal;color:#8A96A0;font-size:.76rem}
.mn-new{background:#D6333B;color:#fff;border-radius:4px;font-size:.68rem;padding:1px 5px;margin-right:6px;font-weight:700}
.mn-fl{width:100%;border-collapse:collapse;font-size:.88rem}
.mn-fl th,.mn-fl td{padding:5px 6px;text-align:right;border-bottom:1px solid #F0F2F5}
.mn-fl th:first-child,.mn-fl td:first-child{text-align:left}
@media (max-width:640px){.mn-sc{grid-template-columns:1fr}.mn-ai-meta{margin-left:0}}
</style>"""


def _mon_ai_card(h: dict, j: dict, item: dict | None, stt: dict, payload: str):
    """AI 판단 카드 + 버튼."""
    res = (item or {}).get("res")
    running = (item or {}).get("running")
    c1, c2 = st.columns([1, 3])
    if c1.button("🤖 AI 판단" if not res else "🔄 다시 판단", key=f"mn_ai_{h['id']}", disabled=not (stt["ai"] or data.MOCK) or running,
                 type="primary", width="stretch"):
        with st.spinner("주가·수급·뉴스를 원칙에 대 보는 중이에요(20~40초)."):
            _mon_ai_run(h["id"], stt, payload, j)
        item = _mon_ai_store()["items"].get(h["id"])
        res = (item or {}).get("res")
    if not (stt["ai"] or data.MOCK):
        c2.caption("AI 판단을 쓰려면 Streamlit Secrets에 ANTHROPIC_API_KEY를 넣어 주세요(‘리포트 넣기’ 탭 설정과 같아요).")
    elif running:
        c2.caption("⏳ 뒤에서 판단하는 중이에요. 다음 새로고침 때 나와요.")
    elif (item or {}).get("err"):
        c2.error(item["err"])
    if not res:
        if stt["ai"] or data.MOCK:
            c2.caption("버튼을 누르면 규칙 점검표 + 실시간 시세·수급·뉴스를 함께 넘겨 지금 상태와 대응을 판단해요.")
        return
    bg, fg = LEVEL_COLOR.get(res.get("level"), LEVEL_COLOR["yellow"])
    stale = item.get("verdict_at_run") and item["verdict_at_run"] != j.get("verdict")
    li = lambda xs: "<ul>" + "".join(f"<li>{html.escape(str(x))}</li>" for x in xs) + "</ul>" if xs else ""
    sc = "".join(f'<span>{html.escape(str(x.get("if")))}</span><em>→ {html.escape(str(x.get("then", "")))}</em>'
                 for x in res.get("scenarios") or [])
    st.markdown(
        f'<div class="mn-ai" style="border-color:{fg}"><div class="mn-ai-top">'
        f'<span class="mn-ai-state" style="background:{bg};color:{fg}">{html.escape(res.get("state", ""))}</span>'
        f'<span class="mn-ai-head">{html.escape(res.get("headline", ""))}</span>'
        f'<span class="mn-ai-meta">AI 판단 {html.escape(res.get("at", ""))} · 확신 {html.escape(str(res.get("confidence", "-")))}</span></div>'
        + (f'<div class="mn-note">⚠️ 판단 뒤에 규칙 판정이 바뀌었어요({html.escape(str(item["verdict_at_run"]))} → '
           f'{html.escape(str(j.get("verdict")))}). 다시 판단을 눌러 주세요.</div>' if stale else "")
        + (f"<h6>근거</h6>{li(res.get('reasons'))}" if res.get("reasons") else "")
        + (f"<h6>지금 원칙대로라면</h6>{li(res.get('now'))}" if res.get("now") else "")
        + (f'<h6>이렇게 되면</h6><div class="mn-sc">{sc}</div>' if sc else "")
        + (f'<div class="mn-note">📰 {html.escape(str(res.get("news")))}</div>' if res.get("news") else "")
        + (f'<div class="mn-note">⚖️ 규칙 판정과 비교: {html.escape(str(res.get("diff")))}</div>' if res.get("diff") else "")
        + "</div>", unsafe_allow_html=True)


def _mon_flow_view(m: dict):
    fl = holdings.flow_snapshot(m.get("_flow"))
    if not fl["rows"]:
        st.caption("수급 자료가 없어요(해외 종목이거나 아직 못 받음).")
        return
    trs = "".join(f'<tr><td>{k}</td><td style="color:{UP if (d or 0) > 0 else DOWN}">{_eok(d)}</td>'
                  f'<td style="color:{UP if d5 > 0 else DOWN}">{_eok(d5)}</td><td style="color:{UP if d20 > 0 else DOWN}">{_eok(d20)}</td></tr>'
                  for k, d, d5, d20 in fl["rows"])
    sk = fl["streak"]
    st.markdown(f'<table class="mn-fl"><tr><th>억원(추정)</th><th>{fl["date"]}</th><th>5일</th><th>20일</th></tr>{trs}</table>',
                unsafe_allow_html=True)
    st.caption(" · ".join(f"{k} {abs(v)}일 연속 {'순매수' if v > 0 else '순매도'}" for k, v in sk.items() if v)
               or "연속 순매수·순매도 없음")
    f = m["_flow"].tail(20)
    long = pd.DataFrame({"날짜": pd.to_datetime(f["date"]).tolist() * 2,
                         "구분": ["외국인"] * len(f) + ["기관"] * len(f),
                         "억원": f["외국인금액"].tolist() + f["기관금액"].tolist()})
    ch = (alt.Chart(long).mark_bar().encode(
        x=alt.X("날짜:T", title=None, axis=alt.Axis(format="%m/%d", labelAngle=0, grid=False)),
        xOffset="구분:N",
        y=alt.Y("억원:Q", title=None),
        color=alt.Color("구분:N", scale=alt.Scale(domain=["외국인", "기관"], range=["#6B3FC4", "#2E6B6F"]),
                        legend=alt.Legend(orient="bottom", title=None)),
        tooltip=[alt.Tooltip("날짜:T", format="%m/%d"), "구분:N", alt.Tooltip("억원:Q", format=",.0f")])
        .properties(height=190, width="container"))
    st.altair_chart(ch)
    st.caption(f"종목 수급은 네이버가 주는 일별 값이라 장중엔 최근 거래일({fl['date']})까지예요. 10분마다 새로 받아요.")


def _mon_news_view(ev: dict):
    news = ev.get("news") or []
    if news:
        st.markdown('<div class="mn-news">' + "".join(
            f'<a href="{html.escape(x["url"])}" target="_blank"><span>'
            + ('<b class="mn-new">오늘</b>' if holdings.news_is_today(x.get("time")) else "")
            + f'{html.escape(x["title"])}</span><em>{html.escape(x["source"])} · {html.escape(x["time"])} · {x["portal"]}</em></a>'
            for x in news[:12]) + "</div>", unsafe_allow_html=True)
    else:
        st.caption("뉴스를 받지 못했어요.")
    if ev.get("research"):
        st.markdown("**증권사 리포트**")
        st.markdown('<div class="mn-news">' + "".join(
            f'<a href="{html.escape(x["url"])}" target="_blank"><span>{html.escape(x["title"])}</span>'
            f'<em>{html.escape(x["source"])} · {html.escape(x["time"])}</em></a>' for x in ev["research"][:5]) + "</div>",
            unsafe_allow_html=True)
    st.caption("뉴스는 3분마다 새로 모아요(네이버 증권 · 구글 뉴스). 제목만으로 판단하지 말고 원문을 확인하세요.")


def _mon_table(rows, store_items):
    trs = []
    for h, m, bars, quote, j, pace, ev in rows:
        cur = m.get("currency") or ("KRW" if data.is_kr(h["code"]) else "USD")
        bg, fg = LEVEL_COLOR.get(j["level"], LEVEL_COLOR["gray"])
        chg = m.get("change")
        cc = UP if (chg or 0) > 0 else (DOWN if (chg or 0) < 0 else "#51616C")
        pnl = j["pnl"] or 0
        pc = UP if pnl > 0 else (DOWN if pnl < 0 else "#51616C")
        fl = holdings.flow_snapshot(m.get("_flow"))
        fr = {k: (d, d5) for k, d, d5, _ in fl["rows"]}
        smart5 = sum(fr[k][1] for k in ("외국인", "기관") if k in fr) if fr else None
        n_today = sum(1 for x in (ev or {}).get("news", []) if holdings.news_is_today(x.get("time")))
        ai = (store_items.get(h["id"]) or {}).get("res")
        if ai:
            abg, afg = LEVEL_COLOR.get(ai.get("level"), LEVEL_COLOR["yellow"])
            ai_td = (f'<span class="mn-badge" style="background:{abg};color:{afg};border-color:{afg}">{html.escape(ai["state"])}</span>'
                     f'<span class="mn-sub">{html.escape(ai.get("at", ""))}</span>')
        else:
            ai_td = '<span class="mn-sub">아직 없음</span>'
        sd = j.get("stop_dist")
        trs.append(
            f'<tr><td class="l"><b>{html.escape(h["name"])}</b><span class="mn-code">{h["code"]}</span></td>'
            f'<td>{fmt_price(m.get("price"), cur)}<span class="mn-sub" style="color:{cc}">'
            f'{"-" if chg is None or pd.isna(chg) else f"{chg:+.2f}%"}</span></td>'
            f'<td style="color:{pc};font-weight:800">{pnl:+.2f}%<span class="mn-sub">{_rtxt(j)}</span></td>'
            f'<td style="color:{UP if sd is not None and sd < 3 else "#16212B"}">{"-" if sd is None else f"{sd:.1f}%"}'
            f'<span class="mn-sub">{fmt_price(j.get("stop_price"), cur)}</span></td>'
            f'<td style="font-weight:{800 if (pace or 0) >= 1.5 else 400}">{"-" if pace is None else f"{pace:.1f}배"}</td>'
            f'<td>{_eok(fr.get("외국인", (None,))[0])} / {_eok(fr.get("기관", (None,))[0])}<span class="mn-sub">{fl["date"] or ""}</span></td>'
            f'<td style="color:{UP if (smart5 or 0) > 0 else DOWN}">{_eok(smart5)}</td>'
            f'<td>{n_today or "-"}</td>'
            f'<td class="l"><span class="mn-badge" style="background:{bg};color:{fg};border-color:{fg}">{html.escape(j["verdict"])}</span></td>'
            f'<td class="l">{ai_td}</td></tr>')
    st.markdown(
        '<div class="mn-wrap"><table class="mn-tbl"><thead><tr><th class="l">종목</th><th>현재가·오늘</th><th>수익률·R</th>'
        '<th>손절까지</th><th>거래량 페이스</th><th>외국인 / 기관</th><th>외+기 5일</th><th>오늘 뉴스</th>'
        '<th class="l">원칙 판정(규칙)</th><th class="l">AI 판단</th></tr></thead><tbody>' + "".join(trs) + "</tbody></table></div>",
        unsafe_allow_html=True)
    st.caption("거래량 페이스 = 오늘 누적 거래량 ÷ (50일 평균 × 지금까지 지난 장 시간 비율). 1.5배↑ 굵게 · 수급은 억원 추정.")


def render_monitor_tab(df: pd.DataFrame, quotes: dict):
    """👀 보유 살피기: 보유 종목만 실시간(주가·수급·뉴스)으로 보고, 원칙 점검 + AI 판단까지."""
    stt = _rep_status()
    _sec_h("👀 보유 살피기", "보유 종목의 주가·수급·뉴스를 실시간으로 모아 내 원칙으로 점검하고, AI가 지금 상태와 대응을 판단해요")
    if MAIN_TABS_LAZY["v"]:
        if not _lock_gate(stt):
            return
    elif not (_is_owner() or _pin_open()):
        st.info("🔐 ‘내 계좌 › 보유 점검’ 탭에서 비밀번호로 잠금을 먼저 풀어 주세요.")
        return
    st.markdown(MON_CSS, unsafe_allow_html=True)
    store = holdings.load()
    hs = store.get("holdings") or []
    if not hs:
        st.info("보유 종목이 없어요. ‘내 계좌 › 보유 점검’ 탭에서 종목과 평단가를 넣으면 여기서 실시간으로 살펴볼 수 있어요.")
        return

    c1, c2, c3 = st.columns([1.3, 1.3, 2])
    auto_ai = c1.toggle(f"장중 AI 자동 판단({MON_AI_EVERY}분마다)", key="mn_auto_ai", disabled=not (stt["ai"] or data.MOCK),
                        help="장중에 판단이 없거나 15분 지난 종목을 뒤에서 다시 판단해요. 화면은 기다리지 않아요. "
                             "API 요금이 종목 수 × 하루 약 25번 나가요.")
    run_all = c2.button("🤖 전체 AI 판단", key="mn_ai_all", disabled=not (stt["ai"] or data.MOCK), width="stretch")

    ctx = _hold_context(df)
    ctx["hold_groups"] = _hold_groups(df, hs)
    now = data.now_kst()
    rows = []
    for h in hs:
        m, bars, quote = _hold_metrics(h["code"], df, quotes, h["name"])
        j = holdings.judge(h, m, bars, ctx)
        pace = holdings.volume_pace((quote or {}).get("volume"), _vol50(bars), now, (quote or {}).get("status"))
        ev = load_news_live(h["code"], h["name"])
        rows.append((h, m, bars, quote, j, pace, ev))

    def payload_of(r):
        h, m, bars, quote, j, pace, ev = r
        return holdings.build_ai_payload(h, m, j, ctx, bars, quote, ev, pace)

    ai_store = _mon_ai_store()
    if run_all:
        from concurrent.futures import ThreadPoolExecutor
        with st.spinner(f"{len(rows)}종목을 AI가 원칙에 대 보는 중이에요(종목당 20~40초, 3개씩 동시에)."):
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(lambda r: _mon_ai_run(r[0]["id"], stt, payload_of(r), r[4]), rows))
    market_open = any((r[3] or {}).get("status") == "OPEN" for r in rows) or data.market_status(quotes).startswith("장중")
    if auto_ai and market_open:
        for r in rows:
            it = ai_store["items"].get(r[0]["id"]) or {}
            if not it.get("running") and time.time() - (it.get("ts") or 0) > MON_AI_EVERY * 60:
                _mon_ai_submit(r[0]["id"], stt, payload_of(r), r[4])
    items = ai_store["items"]

    # 판정이 바뀐 종목은 알림
    prev = st.session_state.setdefault("mn_prev_verdict", {})
    for h, m, bars, quote, j, pace, ev in rows:
        if prev.get(h["id"]) and prev[h["id"]] != j["verdict"]:
            st.toast(f"{h['name']}: {prev[h['id']]} → {j['verdict']}", icon="🔔")
        prev[h["id"]] = j["verdict"]

    c3.markdown(f'<div class="status">{now:%m/%d %H:%M:%S} · {data.market_status(quotes)} · {ctx["market_text"]}</div>',
                unsafe_allow_html=True)
    if ctx.get("market_ok") is False:
        st.warning("지수가 60일선 아래예요 — 원칙상 쉬는 장(신규·추가 매수 보류, 보유 종목은 손절선 엄수).")

    tot_cost = sum(h["avg"] * h["qty"] for h, *_ in rows if h.get("qty"))
    tot_val = sum((r[1].get("price") or 0) * r[0]["qty"] for r in rows if r[0].get("qty"))
    day_pl = sum(((r[1].get("price") or 0) - (r[1].get("prev") or r[1].get("price") or 0)) * r[0]["qty"]
                 for r in rows if r[0].get("qty"))
    k = st.columns(4)
    k[0].metric("보유", f"{len(rows)}종목")
    if tot_cost:
        k[1].metric("평가손익", f"{tot_val - tot_cost:+,.0f}원", f"{(tot_val / tot_cost - 1) * 100:+.2f}%")
        k[2].metric("오늘 손익", f"{day_pl:+,.0f}원", f"{day_pl / max(tot_val - day_pl, 1) * 100:+.2f}%")
    k[3].metric("손절·축소 신호", f"{sum(1 for r in rows if r[4]['level'] in ('red', 'orange'))}종목")

    alerts = [(lv, f"{r[0]['name']} · {txt}") for r in rows for lv, txt in _mon_alerts(r[0], r[1], r[4], r[3], r[5], r[6])
              if lv != "gray"]
    if alerts:
        st.markdown('<div class="mn-strip">' + "".join(
            f'<span class="mn-al" style="background:{LEVEL_COLOR[lv][0]};color:{LEVEL_COLOR[lv][1]};border-color:{LEVEL_COLOR[lv][1]}">'
            f'{html.escape(t)}</span>' for lv, t in alerts) + "</div>", unsafe_allow_html=True)

    order = {"red": 0, "orange": 1, "purple": 2, "blue": 3, "yellow": 4, "green": 5, "gray": 6}
    dot = {"red": "🔴", "orange": "🟠", "purple": "🔥", "blue": "🔵", "yellow": "🟡", "green": "🟢", "gray": "⚪"}
    rows.sort(key=lambda r: order.get(r[4]["level"], 9))
    labels = ["📊 한눈에"] + [f"{dot.get(r[4]['level'], '⚪')} {r[0]['name']} "
                             f"{'' if r[1].get('change') is None or pd.isna(r[1].get('change')) else format(r[1]['change'], '+.1f') + '%'}"
                             for r in rows]
    with st.container(key="mon_tabs"):
        try:
            tabs = st.tabs(labels, key="mon_tab_sel", on_change="rerun")
            lazy = True
        except TypeError:
            tabs = st.tabs(labels)
            lazy = False
    if (not lazy) or tabs[0].open:
        with tabs[0]:
            _mon_table(rows, items)
    for tab, r in zip(tabs[1:], rows):
        if lazy and not tab.open:
            continue
        h, m, bars, quote, j, pace, ev = r
        with tab:
            cur = m.get("currency") or ("KRW" if data.is_kr(h["code"]) else "USD")
            chg = m.get("change")
            q = st.columns(5)
            q[0].metric("현재가", fmt_price(m.get("price"), cur),
                        None if chg is None or pd.isna(chg) else f"{chg:+.2f}%")
            q[1].metric("수익률", f"{(j['pnl'] or 0):+.2f}%", _rtxt(j), delta_color="off")
            q[2].metric("손절선", fmt_price(j.get("stop_price"), cur),
                        None if j.get("stop_dist") is None else f"여유 {j['stop_dist']:.1f}%", delta_color="off")
            q[3].metric("3R 목표", fmt_price(j.get("target3r"), cur), delta_color="off")
            q[4].metric("거래량 페이스", "-" if pace is None else f"{pace:.1f}배",
                        None if not quote or not quote.get("volume") else f"{quote['volume']:,.0f}주", delta_color="off")
            al = _mon_alerts(h, m, j, quote, pace, ev)
            if al:
                st.markdown('<div class="mn-strip">' + "".join(
                    f'<span class="mn-al" style="background:{LEVEL_COLOR[lv][0]};color:{LEVEL_COLOR[lv][1]};border-color:{LEVEL_COLOR[lv][1]}">'
                    f'{html.escape(t)}</span>' for lv, t in al) + "</div>", unsafe_allow_html=True)

            a1, a2 = st.columns([1.35, 1])
            with a1:
                st.markdown("**🤖 AI 판단** (원칙 + 실시간 주가·수급·뉴스)")
                _mon_ai_card(h, j, items.get(h["id"]), stt, payload_of(r))
            with a2:
                bg, fg = LEVEL_COLOR.get(j["level"], LEVEL_COLOR["gray"])
                st.markdown("**📏 규칙 판정** (앱이 계산한 원칙 점검)")
                st.markdown(f'<div class="mn-ai" style="border-color:{fg}"><div class="mn-ai-top">'
                            f'<span class="mn-ai-state" style="background:{bg};color:{fg}">{html.escape(j["verdict"])}</span></div>'
                            '<ul>' + "".join(f"<li>{html.escape(a)}</li>" for a in j.get("actions") or []) + "</ul>"
                            + "".join(f'<div class="mn-sub">{"✅" if s == "good" else "⚠️" if s == "warn" else "🛑" if s == "bad" else "ℹ️"} '
                                      f'{html.escape(it)} — {html.escape(tx)}</div>' for s, it, tx in (j.get("checks") or [])[:8])
                            + "</div>", unsafe_allow_html=True)
            b1, b2 = st.columns([1, 1.2])
            with b1:
                st.markdown("**🧭 수급** (외국인·기관)")
                _mon_flow_view(m)
            with b2:
                st.markdown("**📰 뉴스**")
                _mon_news_view(ev)
            st.markdown("**🕯️ 차트**")
            candle_chart(h["code"], cur, quote if data.is_kr(h["code"]) else None, m.get("high52"), key=f"mon_ch_{h['id']}")
    st.caption("AI 판단은 원칙 점검을 돕는 참고 의견이에요. 손절선·익절가 같은 숫자는 규칙 판정이 기준이고, 매매 전에는 HTS 시세를 확인하세요.")


# ─────────────────────────── ⭐ 내 종목(친구 계정: 관심종목 + 포트폴리오) ───────────────────────────
MY_TAB = "⭐ 내 종목"
WATCH_CSS = """<style>
.wl-who { display:flex; align-items:center; gap:.6rem; flex-wrap:wrap; }
.wl-who b { font-size:1.05rem; } .wl-who span { color:#6B7280; font-size:.85rem; }
.wl-tbl { width:100%; border-collapse:collapse; font-size:.9rem; background:#FFFFFF; }
.wl-tbl th { background:#F6F5FD; color:#51616C; font-weight:700; padding:.5rem .6rem; text-align:right; white-space:nowrap; }
.wl-tbl td { padding:.5rem .6rem; border-top:1px solid #F0EFF7; text-align:right; white-space:nowrap; }
.wl-tbl th.l, .wl-tbl td.l { text-align:left; }
.wl-tbl td.l small { color:#8A979F; margin-left:.3rem; }
.wl-memo { color:#6B7280; max-width:14rem; overflow:hidden; text-overflow:ellipsis; }
.wl-wrap { overflow-x:auto; border:1px solid #ECEAF7; border-radius:12px; }
.pf-k { color:#51616C; font-size:.86rem; font-weight:700; margin-bottom:.15rem; }
.pf-v { font-size:1.7rem; font-weight:900; letter-spacing:-.03em; line-height:1.15; }
.pf-s { color:#6B7280; font-size:.8rem; margin-top:.35rem; line-height:1.4; }
.pf-s b { color:#26343E; font-weight:700; }
.pf-contrib { font-size:.88rem; color:#26343E; padding:.2rem 0; }
.pf-contrib span { margin-right:.9rem; white-space:nowrap; }
.wp-h { font-weight:900; font-size:1.05rem; margin:.1rem 0 .3rem; }
.wp-sel { background:#F6F5FD; border-radius:10px; padding:.45rem .7rem; font-size:.86rem; margin:.3rem 0; }
@media (max-width: 640px) { .wl-tbl { font-size:.8rem; } .wl-tbl th, .wl-tbl td { padding:.4rem .4rem; } .wl-hide-m { display:none; }
  .pf-v { font-size:1.35rem; } }
</style>"""
_FX_SUFFIX = {"L": "GBp", "HE": "EUR", "T": "JPY", "HK": "HKD", "TW": "TWD", "DE": "EUR", "PA": "EUR", "AS": "EUR",
              "AX": "AUD", "SW": "CHF", "SS": "CNY", "SZ": "CNY"}


def _cur_of(code: str, m: dict | None = None) -> str:
    c = (m or {}).get("currency")
    if isinstance(c, str) and c:
        return c
    if data.is_kr(code):
        return "KRW"
    return _FX_SUFFIX.get(code.rsplit(".", 1)[-1], "USD") if "." in code else "USD"


def _won(v, sign: bool = False) -> str:
    if v is None or pd.isna(v):
        return "-"
    return f"{v:+,.0f}원" if sign else f"{v:,.0f}원"


def _stock_picker(prefix: str) -> tuple[str, str] | None:
    """종목 검색 칸 → (코드, 이름). 보드 종목·네이버 검색·해외 티커(예: CVS, AAPL)."""
    board_labels = {s["code"]: s["name"] for s in STOCKS}
    q = st.text_input("종목 이름·코드·티커", key=f"{prefix}_q", placeholder="예: 삼성전자, 005930, CVS")
    qs = q.strip()
    cands = []
    if qs:
        ql = qs.lower()
        cands = [(c, n) for c, n in board_labels.items() if ql in n.lower() or c.lower().startswith(ql)][:10]
        if data.is_kr(qs) and len(qs) == 6 and qs not in board_labels:
            cands.insert(0, (qs, qs))
        if len(cands) < 5 and not re.fullmatch(r"[A-Za-z][A-Za-z0-9.\-]{0,11}", qs):
            cands += [x for x in naver_search(qs) if x[0] not in {c for c, _ in cands}][:8]
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9.\-]{0,11}", qs) and qs.upper() not in board_labels:
            cands.append((qs.upper(), qs.upper()))              # 해외 티커(야후 기준)
            cands += [x for x in naver_search(qs) if x[0] not in {c for c, _ in cands}][:5]
    return st.selectbox("찾은 종목", cands, format_func=lambda t: f"{t[1]} ({t[0]})", key=f"{prefix}_pick_{qs}",
                        placeholder="먼저 위에 검색", index=0 if cands else None)


def _watch_rows(items: list[dict], df: pd.DataFrame, quotes: dict, histories: dict | None = None) -> list[dict]:
    """관심종목·보유 종목 표에 쓸 값. 보드에 있는 종목은 보드 값을, 없으면 시세·일봉으로 바로 계산해요."""
    codes = tuple(dict.fromkeys(x["code"] for x in items))
    need_q = tuple(c for c in codes if data.is_kr(c) and c not in quotes)
    qs = dict(quotes)
    if need_q:
        try:
            qs.update(load_quotes(need_q)[0] or {})
        except Exception:
            pass
    kr = tuple(c for c in codes if data.is_kr(c))
    flows = {**(_TRENDS_BG.get("v") or {})}
    miss = tuple(c for c in kr if flows.get(c) is None or flows[c].empty)
    if miss:
        try:
            flows.update(load_trends(miss) or {})
        except Exception:
            pass
    now = data.now_kst()
    out = []
    for x in items:
        c = x["code"]
        q = qs.get(c)
        hit = df[df["code"] == c]
        bars = (histories or {}).get(c)
        if bars is None or getattr(bars, "empty", True):
            bars = load_chart(c, "일봉")                  # 보드에 없는 종목만 일봉을 따로 받아요
        if len(hit):
            m = hit.iloc[0].to_dict()
        else:
            m = data.compute_metrics(bars, q) if bars is not None and not bars.empty else {}
        pace = holdings.volume_pace((q or {}).get("volume"), _vol50(bars), now, (q or {}).get("status"))
        fl = holdings.flow_snapshot(flows.get(c)) if data.is_kr(c) else {"rows": []}
        fr = {k: d for k, d, *_ in fl["rows"]}
        out.append({**x, "m": m, "q": q, "pace": pace, "frg": fr.get("외국인"), "inst": fr.get("기관"),
                    "flow": flows.get(c), "cur": _cur_of(c, m)})
    return out


def _watch_table(rows: list[dict]):
    def col(v, fmt="{:+.2f}%"):
        if v is None or pd.isna(v):
            return '<td>-</td>'
        return f'<td style="color:{UP if v > 0 else DOWN if v < 0 else "inherit"}">{fmt.format(v)}</td>'

    trs = []
    for r in rows:
        m = r["m"]
        to_high = m.get("to_high")
        th = "-" if to_high is None or pd.isna(to_high) else ("🏔️ 신고가" if to_high <= 0.05 else f"{to_high:.1f}%")
        pace = r["pace"]
        trs.append(
            f'<tr><td class="l"><b>{html.escape(r["name"])}</b><small>{r["code"]}</small></td>'
            f'<td>{fmt_price(m.get("price"), r["cur"])}</td>' + col(m.get("change"))
            + f'<td>{th}</td>'
            + f'<td class="wl-hide-m">{"-" if pace is None else ("<b>" if pace >= 1.5 else "") + f"{pace:.1f}배" + ("</b>" if pace >= 1.5 else "")}</td>'
            + f'<td class="wl-hide-m" style="color:{UP if (r["frg"] or 0) > 0 else DOWN}">{_eok(r["frg"])}</td>'
            + f'<td class="wl-hide-m" style="color:{UP if (r["inst"] or 0) > 0 else DOWN}">{_eok(r["inst"])}</td>'
            + f'<td class="l wl-memo wl-hide-m">{html.escape(r.get("memo") or "")}</td></tr>')
    st.markdown('<div class="wl-wrap"><table class="wl-tbl"><thead><tr><th class="l">종목</th><th>현재가</th><th>등락</th>'
                '<th>52주 고점까지</th><th class="wl-hide-m">거래량 페이스</th><th class="wl-hide-m">외국인</th>'
                '<th class="wl-hide-m">기관</th><th class="l wl-hide-m">메모</th></tr></thead><tbody>'
                + "".join(trs) + "</tbody></table></div>", unsafe_allow_html=True)
    st.caption("외국인·기관 = 최근 거래일 순매수(억원, 추정) · 거래량 페이스 = 오늘 거래량 ÷ 50일 평균(지난 장 시간 비율로 맞춤), 1.5배↑ 굵게")


def _watch_detail(r: dict):
    m, q, cur = r["m"], r["q"], r["cur"]
    chg = m.get("change")
    if not _phone():
        st.markdown(f"#### {html.escape(r['name'])} <small style='color:#8A979F'>{r['code']}</small>", unsafe_allow_html=True)
    v = lambda x: None if x is None or pd.isna(x) else float(x)  # noqa: E731
    if _phone():                                            # 휴대폰: 차트가 맨 먼저
        candle_chart(r["code"], cur, q if data.is_kr(r["code"]) else None, m.get("high52"), key=f"my_ch_{r['code']}")
    st.markdown(_facts([
        ("현재가", fmt_price(m.get("price"), cur), None), ("등락률", _pctf(chg, 2), v(chg)), ("고점까지", _pctf(m.get("to_high")), None),
        ("52주 최고", fmt_price(m.get("high52"), cur), None), ("52주 최저", fmt_price(m.get("low52"), cur), None),
        ("RS", "-" if v(m.get("rs")) is None else f"{m['rs']:.0f}", None),
        ("거래량", "-" if r["pace"] is None else f"평소 {r['pace']:.1f}배", None), ("외국인", _eok(r["frg"]), v(r["frg"])), ("기관", _eok(r["inst"]), v(r["inst"]))]), unsafe_allow_html=True)
    if not _phone():
        candle_chart(r["code"], cur, q if data.is_kr(r["code"]) else None, m.get("high52"), key=f"my_ch_{r['code']}")
    b1, b2 = st.columns([1, 1.2])
    with b1:
        st.markdown("**🧭 수급** (외국인·기관)")
        if r["flow"] is not None and not r["flow"].empty:
            _mon_flow_view({"_flow": r["flow"]})
        else:
            st.caption("수급 자료가 없어요(해외 종목이거나 아직 못 받음).")
    with b2:
        st.markdown("**📰 뉴스**")
        _mon_news_view(load_news_live(r["code"], r["name"]))


# ── 오른쪽: 관심종목 패널 ──
def _my_rows_phone(rows: list[dict], gi: int, sort: str) -> None:
    """휴대폰 관심종목: 홈과 같은 모양의 줄(이름 · 현재가 · 등락 + 숫자 네 칸). 누르면 아래에 차트가 바뀌어요."""
    st.markdown(HB_CSS, unsafe_allow_html=True)
    g = lambda r, k: None if r["m"].get(k) is None or pd.isna(r["m"].get(k)) else float(r["m"][k])  # noqa: E731
    k, rev = {"등락률 높은 순": ("change", True), "등락률 낮은 순": ("change", False), "RS 높은 순": ("rs", True)}.get(sort, (None, False))
    if k:
        rows = sorted(rows, key=lambda r: (g(r, k) is None, -(g(r, k) or 0) if rev else (g(r, k) or 0)))
    elif sort == "이름순":
        rows = sorted(rows, key=lambda r: r["name"])
    cur = st.session_state.get("my_sel")
    on = cur[1] if cur and cur[0] == gi and any(r["code"] == cur[1] for r in rows) else rows[0]["code"]

    def pick(c):
        st.session_state["my_sel"] = (gi, c)
        st.session_state["_my_view_next"] = "관심종목"
    for r in rows:
        ex = (r["frg"] or 0) + (r["inst"] or 0) if r["frg"] is not None or r["inst"] is not None else None
        with st.container(key=f"wlr_my_{r['code']}"):
            st.markdown(f'<div class="wl-r{" on" if r["code"] == on else ""}"><div><b>{html.escape(r["name"])}</b></div><div></div>'
                        f'<div class="p"><b>{fmt_price(r["m"].get("price"), r["cur"])}</b><em>{_pv(g(r, "change"))}</em></div>'
                        + _wl_cells([("고점까지", _pctf(g(r, "to_high")), None), ("RS", "-" if g(r, "rs") is None else f'{g(r, "rs"):.0f}', None),
                                     ("거래량", "-" if r["pace"] is None else f'{r["pace"]:.1f}배', None), ("외인+기관", "-" if ex is None else _eok(ex), ex)])
                        + (f'<small style="grid-column:1/-1;margin-top:.3rem">{html.escape(r["memo"])}</small>' if r.get("memo") else "") + '</div>', unsafe_allow_html=True)
            st.button(f"{r['name']} 보기", key=f"myb_{gi}_{r['code']}", on_click=pick, args=(r["code"],))
        if r["code"] == on:                                 # 누른 종목 바로 아래에 차트·숫자·수급·뉴스
            with st.container(key="wl_my_open"):
                _watch_detail(r)


def _my_watch_panel(uid: str, df, quotes, histories):
    db = _friends_db()
    gs = friends.groups(db["data"], uid)
    st.markdown('<div class="wp-h">⭐ 관심종목</div>', unsafe_allow_html=True)
    if "_my_g_next" in st.session_state:
        st.session_state["my_g"] = st.session_state.pop("_my_g_next")
    gi = st.segmented_control("그룹", list(range(len(gs))), key="my_g", label_visibility="collapsed",
                              format_func=lambda i: f"{gs[i]['name']} {len(gs[i]['items'])}" if i < len(gs) else "")
    gi = gi if isinstance(gi, int) and gi < len(gs) else 0
    g = gs[gi]

    c1, c2, c3 = st.container(key="my_ctl").columns([1.6, 1, 1])
    sort = c1.selectbox("정렬", ["사용자 정렬", "등락률 높은 순", "등락률 낮은 순", "RS 높은 순", "이름순"], key="my_sort",
                        label_visibility="collapsed")
    with c2.popover("＋ 종목", width="stretch"):
        pick = _stock_picker("my_add")
        to = st.selectbox("담을 그룹", list(range(len(gs))), index=gi, format_func=lambda i: gs[i]["name"], key="my_add_g")
        memo = st.text_input("메모(선택)", key="my_add_memo", max_chars=60)
        if st.button("담기", type="primary", width="stretch", disabled=not pick, key="my_add_go"):
            err = friends.add_item(db["data"], uid, to, pick[0], pick[1], memo)
            if err:
                st.warning(err)
            else:
                ok, msg = _friends_save()
                st.session_state["my_sel"] = (to, pick[0])
                st.session_state["_my_view_next"] = "관심종목"
                if not ok:
                    st.error(msg)
                st.rerun()
    with c3.popover("그룹", width="stretch"):
        ng = st.text_input("새 그룹 이름", key="my_ng", max_chars=14, placeholder="예: 헬스케어")
        if st.button("＋ 그룹 만들기", key="my_ng_go", width="stretch"):
            err = friends.add_group(db["data"], uid, ng)
            if err:
                st.warning(err)
            else:
                _friends_save()
                st.session_state["_my_g_next"] = len(friends.groups(db["data"], uid)) - 1
                st.rerun()
        st.divider()
        rn = st.text_input(f"'{g['name']}' 이름 바꾸기", key=f"my_rn_{gi}", max_chars=14)
        if st.button("이름 바꾸기", key=f"my_rn_go_{gi}", width="stretch", disabled=not rn.strip()):
            err = friends.rename_group(db["data"], uid, gi, rn)
            (st.warning(err) if err else (_friends_save(), st.rerun()))
        if len(gs) > 1 and st.button(f"🗑️ '{g['name']}' 그룹 지우기(종목은 첫 그룹으로)", key=f"my_gdel_{gi}", width="stretch"):
            friends.delete_group(db["data"], uid, gi)
            _friends_save()
            st.session_state.pop("my_g", None)
            st.rerun()

    items = list(g["items"])
    if not items:
        st.caption("이 그룹은 비어 있어요. ＋ 종목으로 담아 보세요.")
        return gi, g, []
    rows = _watch_rows(items, df, quotes, histories)
    if _phone():
        _my_rows_phone(rows, gi, sort)
    else:
        tb = pd.DataFrame([{"종목명": f"{r['name']} · {r['code']}", "현재가": r["m"].get("price"),
                            "등락률": r["m"].get("change"), "RS": r["m"].get("rs"), "_c": r["code"]} for r in rows])
        for k in ("현재가", "등락률", "RS"):
            tb[k] = pd.to_numeric(tb[k], errors="coerce")
        if sort != "사용자 정렬":
            col, asc = {"등락률 높은 순": ("등락률", False), "등락률 낮은 순": ("등락률", True), "RS 높은 순": ("RS", False),
                        "이름순": ("종목명", True)}[sort]
            tb = tb.sort_values(col, ascending=asc, na_position="last")
        tb = tb.reset_index(drop=True)
        sty = tb.drop(columns="_c").style.format({"현재가": lambda v: "-" if pd.isna(v) else (f"{v:,.0f}" if v >= 1000 else f"{v:,.2f}"),
                                                   "등락률": lambda v: "-" if pd.isna(v) else f"{v:+.2f}%",
                                                   "RS": lambda v: "-" if pd.isna(v) else f"{v:.0f}"}) \
            .map(lambda v: "" if pd.isna(v) else f"color:{UP if v > 0 else DOWN if v < 0 else '#26343E'}", subset=["등락률"]) \
            .map(lambda v: "" if pd.isna(v) else ("color:#D6333B;font-weight:700" if v >= 80 else ""), subset=["RS"])
        ev = st.dataframe(sty, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row",
                          key=f"my_tbl_{gi}_{sort}", height=min(38 * (len(tb) + 1) + 4, 560),
                          column_config={"종목명": st.column_config.TextColumn(width="medium")})
        sel_rows = (getattr(ev, "selection", None) or {}).get("rows") if ev is not None else None
        if sel_rows:
            code = tb.iloc[sel_rows[0]]["_c"]
            if st.session_state.get("my_sel") != (gi, code):
                st.session_state["my_sel"] = (gi, code)
                st.session_state["_my_view_next"] = "관심종목"
                st.rerun()
        st.caption("종목을 누르면 왼쪽에 차트·수급·뉴스가 떠요 · RS 80↑ 빨강")

    sel = st.session_state.get("my_sel")
    if sel and sel[0] == gi and any(x["code"] == sel[1] for x in items):
        it = next(x for x in items if x["code"] == sel[1])
        st.markdown(f'<div class="wp-sel">선택: <b>{html.escape(it["name"])}</b></div>', unsafe_allow_html=True)
        with st.popover("··· 이 종목 편집", width="stretch"):
            memo = st.text_input("메모", value=it.get("memo") or "", key=f"my_memo_{gi}_{it['code']}", max_chars=60)
            if st.button("메모 저장", key=f"my_memo_go_{gi}_{it['code']}", width="stretch"):
                friends.set_memo(db["data"], uid, gi, it["code"], memo)
                _friends_save()
                st.rerun()
            if len(gs) > 1:
                to = st.selectbox("다른 그룹으로 옮기기", [i for i in range(len(gs)) if i != gi],
                                  format_func=lambda i: gs[i]["name"], key=f"my_mv_{gi}_{it['code']}")
                if st.button("옮기기", key=f"my_mv_go_{gi}_{it['code']}", width="stretch"):
                    friends.move_item(db["data"], uid, gi, it["code"], to)
                    _friends_save()
                    st.session_state["my_sel"] = (to, it["code"])
                    st.rerun()
            a, b = st.columns(2)
            if a.button("⬆️ 위로", key=f"my_up_{gi}_{it['code']}", width="stretch"):
                friends.reorder_item(db["data"], uid, gi, it["code"], -1)
                _friends_save()
                st.rerun()
            if b.button("⬇️ 아래로", key=f"my_dn_{gi}_{it['code']}", width="stretch"):
                friends.reorder_item(db["data"], uid, gi, it["code"], +1)
                _friends_save()
                st.rerun()
            if st.button("🗑️ 관심종목에서 빼기", key=f"my_rm_{gi}_{it['code']}", width="stretch"):
                friends.remove_item(db["data"], uid, gi, it["code"])
                _friends_save()
                st.session_state.pop("my_sel", None)
                st.rerun()
    return gi, g, rows


# ── 왼쪽: 포트폴리오 ──
def _pf_history(u: dict, fx: dict) -> pd.DataFrame:
    """매매·입출금 기록 → 날짜별 주식 평가액·예수금·투자원금. 예수금이 모자라면 그만큼 입금한 걸로 봐요."""
    trades, cash = u.get("trades") or [], u.get("cash") or []
    dates = [t["date"] for t in trades] + [c["date"] for c in cash]
    if not dates:
        return pd.DataFrame()
    end = pd.Timestamp(data.now_kst().date())
    ev: dict = {}
    for t in trades:
        ev.setdefault(pd.Timestamp(t["date"]), []).append(("t", t))
    for c in cash:
        ev.setdefault(pd.Timestamp(c["date"]), []).append(("c", c))
    idx = pd.bdate_range(min(ev), end).union(pd.DatetimeIndex(list(ev))).sort_values()
    idx = idx[idx <= end] if len(idx[idx <= end]) else idx
    codes = sorted({t["code"] for t in trades})
    closes = {}
    for c in codes:
        b = load_chart(c, "일봉")
        if b is not None and not b.empty:
            s = pd.Series(pd.to_numeric(b["close"], errors="coerce").to_numpy(),
                          index=pd.to_datetime(b["date"]).dt.normalize())
            s = s[~s.index.duplicated(keep="last")]
            closes[c] = s.reindex(s.index.union(idx)).ffill().reindex(idx)
        else:
            closes[c] = pd.Series(np.nan, index=idx)
    curs = {t["code"]: t.get("cur", "KRW") for t in trades}
    qty = {c: 0.0 for c in codes}
    last_px: dict = {}
    cashbal = principal = 0.0
    out = []
    for d in idx:
        for kind, x in ev.get(d, []):
            if kind == "c":
                cashbal += x["amount"]
                principal += x["amount"]
            else:
                rate = fx.get(x.get("cur", "KRW"), 1.0) or 1.0
                amt, fee = x["qty"] * x["price"] * rate, (x.get("fee") or 0) * rate
                if x["side"] == "buy":
                    cashbal -= amt + fee
                    qty[x["code"]] += x["qty"]
                else:
                    cashbal += amt - fee
                    qty[x["code"]] = max(0.0, qty[x["code"]] - x["qty"])
                last_px[x["code"]] = x["price"]
        if cashbal < 0:
            principal += -cashbal
            cashbal = 0.0
        stock = 0.0
        for c in codes:
            if qty[c]:
                px = closes[c].get(d)
                px = last_px.get(c) if px is None or pd.isna(px) else px
                stock += qty[c] * (px or 0) * (fx.get(curs[c], 1.0) or 1.0)
        out.append({"date": d, "stock": stock, "cash": cashbal, "principal": principal})
    h = pd.DataFrame(out)
    h["total"] = h["stock"] + h["cash"]
    h["pnl"] = h["total"] - h["principal"]
    h["ret"] = np.where(h["principal"] > 0, h["pnl"] / h["principal"].where(h["principal"] > 0, 1) * 100, 0.0)
    return h


def _pf_trade_form(uid: str, df, quotes, held: dict):
    db = _friends_db()
    side = st.segmented_control("구분", ["매수", "매도"], default="매수", required=True, key="pf_side")
    if side == "매도" and held:
        pick = st.selectbox("판 종목", list(held), format_func=lambda c: f"{held[c]['name']} ({c}) · {held[c]['qty']:,.0f}주",
                            key="pf_sell_pick")
        pick = (pick, held[pick]["name"]) if pick else None
    else:
        pick = _stock_picker("pf_buy")
    m = {}
    if pick:
        hit = df[df["code"] == pick[0]]
        m = hit.iloc[0].to_dict() if len(hit) else {}
        if not m.get("price"):
            q = quotes.get(pick[0])
            m = {"price": (q or {}).get("price")} if q else m
    c1, c2 = st.columns(2)
    d = c1.date_input("날짜", value=data.now_kst().date(), key="pf_date")
    qty = c2.number_input("수량", min_value=0.0, step=1.0, format="%.0f", key="pf_qty")
    c1, c2 = st.columns(2)
    px0 = float(m.get("price") or 0.0) if pick else 0.0
    px = c1.number_input("가격(1주)", min_value=0.0, value=px0, step=1.0 if (pick and data.is_kr(pick[0])) else 0.01,
                         format="%.0f" if (pick and data.is_kr(pick[0])) else "%.2f", key=f"pf_px_{pick[0] if pick else ''}")
    fee = c2.number_input("수수료·세금(선택)", min_value=0.0, step=1.0, key="pf_fee")
    memo = st.text_input("메모(선택)", key="pf_memo", max_chars=60)
    if pick:
        cur = _cur_of(pick[0], m)
        st.caption(f"{pick[1]} · 통화 {cur} · 금액 {fmt_price(qty * px, cur)} {UNIT.get(cur, cur)}")
    if st.button("기록하기", type="primary", width="stretch", disabled=not (pick and qty > 0 and px > 0), key="pf_go"):
        err = friends.add_trade(db["data"], uid, str(d), pick[0], pick[1], "buy" if side == "매수" else "sell",
                                qty, px, fee, _cur_of(pick[0], m), memo)
        if err:
            st.warning(err)
        else:
            ok, msg = _friends_save()
            if not ok:
                st.error(msg)
            for k in ("pf_qty", "pf_fee", "pf_memo"):
                st.session_state.pop(k, None)
            st.rerun()


def _pf_cash_form(uid: str):
    db = _friends_db()
    kind = st.segmented_control("구분", ["입금", "출금"], default="입금", required=True, key="pc_kind")
    c1, c2 = st.columns(2)
    d = c1.date_input("날짜", value=data.now_kst().date(), key="pc_date")
    amt = c2.number_input("금액(원)", min_value=0.0, step=10000.0, format="%.0f", key="pc_amt")
    memo = st.text_input("메모(선택)", key="pc_memo", max_chars=60)
    if st.button("기록하기", type="primary", width="stretch", disabled=not amt, key="pc_go"):
        err = friends.add_cash(db["data"], uid, str(d), amt if kind == "입금" else -amt, memo)
        if err:
            st.warning(err)
        else:
            ok, msg = _friends_save()
            if not ok:
                st.error(msg)
            for k in ("pc_amt", "pc_memo"):
                st.session_state.pop(k, None)
            st.rerun()


def _my_portfolio(uid: str, u: dict, df, quotes, histories):
    db = _friends_db()
    fx = load_fx() or {}
    pos = friends.positions(u.get("trades") or [])
    held = {c: p for c, p in pos.items() if p["qty"] > 0}
    rows = _watch_rows([{"code": c, "name": p["name"]} for c, p in held.items()], df, quotes, histories) if held else []
    hist = _pf_history(u, fx)
    cash_now = float(hist["cash"].iloc[-1]) if len(hist) else 0.0
    principal = float(hist["principal"].iloc[-1]) if len(hist) else 0.0

    lines = []
    for r in rows:
        p = held[r["code"]]
        cur = p.get("cur") or r["cur"]
        rate = fx.get(cur, 1.0) or 1.0
        price = r["m"].get("price")
        prev = r["m"].get("prev")
        price = p["avg"] if price is None or pd.isna(price) else float(price)
        prev = price if prev is None or pd.isna(prev) else float(prev)
        val = p["qty"] * price * rate
        cost = p["qty"] * p["avg"] * rate
        lines.append({"code": r["code"], "name": p["name"], "qty": p["qty"], "avg": p["avg"], "price": price, "cur": cur,
                      "val": val, "cost": cost, "pnl": val - cost, "ret": (val / cost - 1) * 100 if cost else 0.0,
                      "today": p["qty"] * (price - prev) * rate, "chg": r["m"].get("change")})
    stock_now = sum(x["val"] for x in lines)
    total = stock_now + cash_now
    today = sum(x["today"] for x in lines)
    pnl_all = total - principal

    top = st.columns([1.15, 1.1, 1.1, 0.9])
    unit = top[0].segmented_control("통화", ["원화", "달러"], default="원화", required=True, key="pf_unit",
                                    label_visibility="collapsed")
    usd = fx.get("USD") or 1380.0

    def money(v, sign=False):
        if unit == "달러":
            return "-" if v is None else (f"{v / usd:+,.2f}$" if sign else f"{v / usd:,.2f}$")
        return _won(v, sign)

    top[0].markdown(f'<div class="pf-k">총자산</div><div class="pf-v">{money(total)}</div>'
                    f'<div class="pf-s">주식 <b>{money(stock_now)}</b> · 예수금 <b>{money(cash_now)}</b></div>',
                    unsafe_allow_html=True)
    per = top[1].segmented_control("기간", ["오늘", "주", "월", "올해"], default="오늘", required=True, key="pf_per",
                                   label_visibility="collapsed")
    if per == "오늘" or hist.empty:
        chg_v = today
    else:
        start = {"주": pd.Timestamp(data.now_kst().date()) - pd.Timedelta(days=7),
                 "월": pd.Timestamp(data.now_kst().date()) - pd.Timedelta(days=30),
                 "올해": pd.Timestamp(data.now_kst().year, 1, 1)}[per]
        base = hist[hist["date"] <= start]
        base_pnl = float(base["pnl"].iloc[-1]) if len(base) else 0.0
        chg_v = pnl_all - base_pnl
    kospi = (load_indexes().get(data.MARKETS.get("코스피", ""), (None, None))[0]
             if hasattr(data, "MARKETS") else None)
    kchg = None
    if kospi is not None and len(kospi) > 1:
        cl = pd.to_numeric(kospi["close"], errors="coerce").dropna()
        kchg = (cl.iloc[-1] / cl.iloc[-2] - 1) * 100 if len(cl) > 1 else None
    col = UP if chg_v > 0 else DOWN if chg_v < 0 else "#26343E"
    top[1].markdown(f'<div class="pf-k">{per} 손익</div><div class="pf-v" style="color:{col}">{money(chg_v, True)}</div>'
                    f'<div class="pf-s">코스피 <b>{"-" if kchg is None else f"{kchg:+.2f}%"}</b></div>', unsafe_allow_html=True)
    col = UP if pnl_all > 0 else DOWN if pnl_all < 0 else "#26343E"
    top[2].markdown(f'<div class="pf-k">평가손익</div><div class="pf-v" style="color:{col}">{money(pnl_all, True)}</div>'
                    f'<div class="pf-s">투자원금 <b>{money(principal)}</b>'
                    + (f' · 수익률 <b style="color:{col}">{pnl_all / principal * 100:+.2f}%</b>' if principal else "")
                    + "</div>", unsafe_allow_html=True)
    with top[3]:
        with st.popover("＋ 매매 기록", width="stretch"):
            _pf_trade_form(uid, df, quotes, held)
        with st.popover("＋ 입출금 기록", width="stretch"):
            _pf_cash_form(uid)

    movers = sorted([x for x in lines if abs(x["today"]) >= 1], key=lambda x: -abs(x["today"]))[:6]
    st.markdown('<div class="pf-contrib"><b>오늘 기여</b>&nbsp;&nbsp;' + (
        "".join(f'<span>{html.escape(x["name"])} <b style="color:{UP if x["today"] > 0 else DOWN}">{money(x["today"], True)}</b></span>'
                for x in movers) if movers else "오늘 손익 변동이 있는 종목이 없어요.") + "</div>", unsafe_allow_html=True)

    if not (u.get("trades") or u.get("cash")):
        st.info("아직 기록이 없어요. 오른쪽 위 ＋ 매매 기록으로 산 종목(날짜·수량·가격)을 넣으면 총자산·손익·자산 추이가 계산돼요. "
                "예수금까지 보려면 ＋ 입출금 기록에 넣은 돈을 적어 주세요.")
        return

    a, b = st.columns([1.7, 1])
    with a:
        c1, c2, c3 = st.columns([1.2, 1, 1.2])
        c1.markdown("**자산 추이**")
        mode = c2.segmented_control("보기", ["금액", "수익률"], default="금액", required=True, key="pf_mode",
                                    label_visibility="collapsed")
        rng = c3.selectbox("기간", ["1개월", "3개월", "6개월", "1년", "전체"], index=4, key="pf_rng", label_visibility="collapsed")
        h = hist.copy()
        if rng != "전체":
            days = {"1개월": 31, "3개월": 92, "6개월": 183, "1년": 366}[rng]
            h = h[h["date"] >= pd.Timestamp(data.now_kst().date()) - pd.Timedelta(days=days)]
        if len(h):
            h = h.assign(**{"날짜": h["date"]})
            if mode == "금액":
                long = pd.concat([h.assign(구분="총자산", 값=h["total"]), h.assign(구분="투자원금", 값=h["principal"])])
                fmt, ttl = ",.0f", "원"
            else:
                long = h.assign(구분="수익률", 값=h["ret"])
                fmt, ttl = "+.2f", "%"
            ch = (alt.Chart(long).mark_line(interpolate="monotone").encode(
                x=alt.X("날짜:T", title=None, axis=alt.Axis(format="%m.%d", labelAngle=0, grid=False)),
                y=alt.Y("값:Q", title=ttl, scale=alt.Scale(zero=False), axis=alt.Axis(format="~s" if mode == "금액" else "+.1f")),
                color=alt.Color("구분:N", scale=alt.Scale(domain=["총자산", "투자원금", "수익률"],
                                                          range=["#5B47F5", "#B9B4D8", "#5B47F5"]),
                                legend=alt.Legend(orient="top", title=None)),
                strokeDash=alt.condition(alt.datum.구분 == "투자원금", alt.value([4, 3]), alt.value([1, 0])),
                tooltip=[alt.Tooltip("날짜:T", format="%Y-%m-%d"), "구분:N", alt.Tooltip("값:Q", format=fmt)])
                .properties(height=260, width="container"))
            st.altair_chart(ch)
            st.caption(f"평가 변동 {money(float(h['pnl'].iloc[-1] - h['pnl'].iloc[0]), True)} · 해외 종목은 지금 환율로 환산해요.")
    with b:
        st.markdown("**분산**")
        parts = [(x["name"], x["val"]) for x in lines if x["val"] > 0] + ([("예수금", cash_now)] if cash_now > 0 else [])
        tot = sum(v for _, v in parts)
        if tot > 0:
            pdf = pd.DataFrame(parts, columns=["종목", "금액"]).sort_values("금액", ascending=False)
            pdf["비중"] = pdf["금액"] / tot * 100
            st.caption(f"최대 비중 {pdf.iloc[0]['종목']} {pdf.iloc[0]['비중']:.1f}%")
            pie = (alt.Chart(pdf).mark_arc(innerRadius=55, outerRadius=100).encode(
                theta="금액:Q", color=alt.Color("종목:N", sort=list(pdf["종목"]), legend=alt.Legend(orient="bottom", title=None, columns=2)),
                tooltip=["종목:N", alt.Tooltip("금액:Q", format=",.0f"), alt.Tooltip("비중:Q", format=".1f")])
                .properties(height=300, width="container"))
            st.altair_chart(pie)
        else:
            st.caption("구성 데이터가 없어요.")

    t1, t2, t3 = st.tabs([f"보유종목 {len(lines)}", "성과", "거래내역"])
    with t1:
        if lines:
            tb = pd.DataFrame([{"종목": f"{x['name']} · {x['code']}", "수량": x["qty"], "평단": x["avg"], "현재가": x["price"],
                                "등락률": x["chg"], "평가금액(원)": x["val"], "평가손익(원)": x["pnl"], "수익률": x["ret"],
                                "비중": x["val"] / total * 100 if total else 0} for x in sorted(lines, key=lambda x: -x["val"])])
            sty = tb.style.format({"수량": "{:,.0f}", "평단": "{:,.2f}", "현재가": "{:,.2f}", "등락률": lambda v: "-" if pd.isna(v) else f"{v:+.2f}%",
                                   "평가금액(원)": "{:,.0f}", "평가손익(원)": "{:+,.0f}", "수익률": "{:+.2f}%", "비중": "{:.1f}%"}) \
                .map(lambda v: "" if pd.isna(v) else f"color:{UP if v > 0 else DOWN if v < 0 else '#26343E'}",
                     subset=["등락률", "평가손익(원)", "수익률"])
            st.dataframe(sty, hide_index=True, width="stretch")
        else:
            st.caption("지금 가진 종목이 없어요.")
    with t2:
        perf = [{"종목": f"{p['name']} · {c}", "실현손익": p["realized"] * (fx.get(p.get("cur", "KRW"), 1.0) or 1.0),
                 "평가손익": next((x["pnl"] for x in lines if x["code"] == c), 0.0)} for c, p in pos.items()]
        if perf:
            pf = pd.DataFrame(perf)
            pf["합계"] = pf["실현손익"] + pf["평가손익"]
            pf = pf.sort_values("합계", ascending=False)
            k = st.columns(3)
            k[0].metric("실현손익", _won(pf["실현손익"].sum(), True))
            k[1].metric("평가손익(보유 중)", _won(pf["평가손익"].sum(), True))
            k[2].metric("합계", _won(pf["합계"].sum(), True))
            st.dataframe(pf.style.format({"실현손익": "{:+,.0f}", "평가손익": "{:+,.0f}", "합계": "{:+,.0f}"})
                         .map(lambda v: f"color:{UP if v > 0 else DOWN if v < 0 else '#26343E'}", subset=["실현손익", "평가손익", "합계"]),
                         hide_index=True, width="stretch")
            st.caption("실현손익 = 판 가격 − 평단(이동평균) − 수수료 · 해외 종목은 지금 환율로 환산")
    with t3:
        recs = [{"id": t["id"], "종류": "trades", "날짜": t["date"], "구분": "매수" if t["side"] == "buy" else "매도",
                 "종목·메모": f"{t['name']} ({t['code']})" + (f" · {t['memo']}" if t.get("memo") else ""),
                 "수량": f"{t['qty']:,.0f}", "가격": fmt_price(t["price"], t.get("cur", "KRW")),
                 "금액": f"{fmt_price(t['qty'] * t['price'], t.get('cur', 'KRW'))} {UNIT.get(t.get('cur', 'KRW'), '')}"}
                for t in u.get("trades") or []]
        recs += [{"id": c["id"], "종류": "cash", "날짜": c["date"], "구분": "입금" if c["amount"] > 0 else "출금",
                  "종목·메모": c.get("memo") or "", "수량": "", "가격": "", "금액": _won(abs(c["amount"]))} for c in u.get("cash") or []]
        recs.sort(key=lambda r: r["날짜"], reverse=True)
        if recs:
            st.dataframe(pd.DataFrame(recs).drop(columns=["id", "종류"]), hide_index=True, width="stretch")
            c1, c2 = st.columns([3, 1])
            pickr = c1.selectbox("지울 기록", list(range(len(recs))), index=None, placeholder="잘못 넣은 기록을 고르세요",
                                 format_func=lambda i: f"{recs[i]['날짜']} {recs[i]['구분']} {recs[i]['종목·메모']} {recs[i]['금액']}",
                                 key="pf_del_pick", label_visibility="collapsed")
            if c2.button("🗑️ 지우기", key="pf_del_go", width="stretch", disabled=pickr is None):
                friends.delete_record(db["data"], uid, recs[pickr]["종류"], recs[pickr]["id"])
                ok, msg = _friends_save()
                if not ok:
                    st.error(msg)
                st.session_state.pop("pf_del_pick", None)
                st.rerun()
        else:
            st.caption("기록이 없어요.")


def _friends_admin():
    """앱 주인(💼 내 보유 잠금을 푼 사람)만: 친구 계정 만들기·임시 비밀번호·지우기."""
    db = _friends_db()
    if db["data"] is None:
        return
    users = db["data"].get("users") or {}
    with st.expander(f"🛠️ 친구 계정 관리 (앱 주인만 보여요 · {len(users)}명)"):
        st.caption("친구는 ‘내 계좌 › 관심종목’ 탭에서 비밀번호를 만들어 직접 들어와요. 여기서는 대신 만들어 주거나 비밀번호를 다시 정해 줄 수 있어요.")
        with st.form("wl_admin_new", clear_on_submit=True, border=False):
            c1, c2 = st.columns([2, 1])
            nick = c1.text_input("새 계정 이름")
            mk = c2.form_submit_button("계정 만들기", width="stretch")
        if mk:
            for _ in range(5):
                pw = friends.temp_password()
                uid, err = friends.sign_up(db["data"], pw, nick)
                if err != "taken":
                    break
            if err:
                st.error(err)
            else:
                ok, msg = _friends_save()
                st.success(f"만들었어요 → **{nick or '이름 없음'}** 임시 비밀번호 **{pw}** (지금만 보여요, 친구에게 전해 주고 "
                           "들어가서 바꾸라고 하세요)" + ("" if ok else f" · 주의: {msg}"))
        if users:
            for u in users.values():
                friends.migrate(u)
            keys = list(users)
            rows = [{"이름": users[k].get("name") or "(이름 없음)", "관심종목": friends.n_items(users[k]),
                     "매매 기록": len(users[k].get("trades") or []), "만든 날": users[k].get("created"),
                     "비밀번호로 들어가기": "가능" if users[k].get("pid") else "임시 비밀번호 필요"} for k in keys]
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            c1, c2, c3 = st.columns([1.4, 1, 1])
            who = c1.selectbox("계정 고르기", keys, key="wl_admin_who",
                               format_func=lambda k: f"{users[k].get('name') or '(이름 없음)'} · {users[k].get('created', '')}")
            if c2.button("🔁 임시 비밀번호", key="wl_admin_reset", width="stretch"):
                for _ in range(5):
                    pw = friends.temp_password()
                    if not friends.change_pw(db["data"], who, pw):
                        break
                ok, msg = _friends_save()
                st.success(f"{users[who].get('name') or '이 계정'}의 임시 비밀번호: **{pw}** (지금만 보여요)" + ("" if ok else f" · 주의: {msg}"))
            if c3.button("🗑️ 계정 지우기", key="wl_admin_del", width="stretch"):
                st.session_state["wl_admin_confirm"] = who
            if st.session_state.get("wl_admin_confirm") == who:
                st.warning(f"{users[who].get('name') or '이 계정'}의 관심종목·포트폴리오를 모두 지울까요? 되돌릴 수 없어요.")
                if st.button("네, 지울게요", key="wl_admin_del_ok", type="primary"):
                    friends.delete_user(db["data"], who)
                    if st.session_state.get("friend_id") == who:
                        st.session_state.pop("friend_id", None)
                    st.session_state.pop("wl_admin_confirm", None)
                    ok, msg = _friends_save()
                    (st.success if ok else st.error)("지웠어요." if ok else msg)
                    st.rerun()


def render_watch_tab(df: pd.DataFrame, quotes: dict, histories: dict | None = None):
    """⭐ 내 종목: 자기 비밀번호로 들어와서, 오른쪽엔 그룹별 관심종목, 왼쪽엔 포트폴리오(또는 고른 종목 자세히)."""
    st.markdown(MON_CSS + WATCH_CSS, unsafe_allow_html=True)
    db = _friends_db()
    owner = bool(st.session_state.get("hold_unlocked"))
    if db["data"] is None and db["err"] == "nokey":
        _sec_h("⭐ 내 종목", "")
        st.info("친구 계정 기능이 아직 꺼져 있어요. 앱 주인이 Streamlit Secrets에 GITHUB_TOKEN을 넣으면 열려요.")
        return
    if not _secret("GITHUB_TOKEN") and owner:
        st.warning("지금은 계정·관심종목이 이 서버에만 저장돼요. Streamlit이 앱을 다시 켜면(재부팅·잠들었다 깨기) 사라질 수 있어요. "
                   "Secrets에 GITHUB_TOKEN을 넣으면 그때부터 GitHub에 암호화해서 영구 저장하고, 지금 계정도 그대로 옮겨져요.")
    uid = st.session_state.get("friend_id")
    u = friends.user(db["data"], uid) if (uid and db["data"] is not None) else None
    if not u:
        st.session_state.pop("friend_id", None)
        _sec_h("⭐ 내 종목", "내 비밀번호를 치면 내 관심종목과 포트폴리오가 나와요")
        c = st.columns([1, 1.3, 1])[1]
        with c:
            _friend_login_form("wl")
        if owner:
            _friends_admin()
        return

    c1, c2, c3 = st.container(key="my_top").columns([3, 1, 0.8])
    if "_my_view_next" in st.session_state:
        st.session_state["my_view"] = st.session_state.pop("_my_view_next")
    if "my_view" not in st.session_state:
        st.session_state["my_view"] = "포트폴리오" if (u.get("trades") or u.get("cash")) else "관심종목"
    view = c1.segmented_control("화면", ["관심종목", "포트폴리오"], key="my_view", label_visibility="collapsed")
    view = view or "관심종목"
    with c2.popover(f"👋 {u.get('name') or '내 계정'}", width="stretch"):
        nm = st.text_input("이름", value=u.get("name") or "", key="my_name", max_chars=20)
        if st.button("이름 저장", key="my_name_go", width="stretch"):
            u["name"] = nm.strip()[:20]
            _friends_save()
            st.rerun()
        st.divider()
        with st.form("wl_pw", clear_on_submit=True, border=False):
            old = st.text_input("지금 비밀번호", type="password")
            new = st.text_input(f"새 비밀번호({friends.MIN_PW}자 이상)", type="password")
            new2 = st.text_input("새 비밀번호 한 번 더", type="password")
            go = st.form_submit_button("비밀번호 바꾸기", width="stretch")
        if go:
            if friends.login(db["data"], old) != uid:
                st.error("지금 비밀번호가 달라요.")
            elif new != new2:
                st.error("새 비밀번호 두 개가 달라요.")
            else:
                err = friends.change_pw(db["data"], uid, new)
                if err:
                    st.error(err)
                else:
                    ok, msg = _friends_save()
                    (st.success if ok else st.error)("바꿨어요. 다음부터 새 비밀번호로 들어와요." if ok else msg)
    if c3.button("나가기", key="wl_logout", width="stretch"):
        _sec_log("친구 나가기", _client_ip())
        for k in ("friend_id", "my_sel", "my_view", "my_g"):
            st.session_state.pop(k, None)
        st.rerun()
    if owner:
        _friends_admin()

    if _phone():                                            # 휴대폰: 목록이 먼저, 고른 종목은 그 아래
        side, main = (st.container(), st.container())
        if view == "포트폴리오":
            main, side = side, main
    else:
        main, side = st.columns([2.6, 1], gap="medium")
    with side:
        with st.container(border=True, key="my_side"):
            gi, g, rows = _my_watch_panel(uid, df, quotes, histories)
    with main:
        if view == "포트폴리오":
            _my_portfolio(uid, u, df, quotes, histories)
        else:
            if not rows:
                st.info("⭐ 관심종목의 ＋ 종목으로 종목을 담으면 여기서 주가·수급·차트·뉴스를 볼 수 있어요.")
            elif not _phone():                              # 휴대폰은 목록 안에서 바로 펼쳐요
                _watch_table(rows)
                sel = st.session_state.get("my_sel")
                r = next((r for r in rows if sel and sel[0] == gi and r["code"] == sel[1]), rows[0])
                _watch_detail(r)
    st.caption("시세는 실시간(해외는 15분 지연), 수급은 최근 거래일 기준 추정치예요. 매매 전에는 HTS 시세를 확인하세요.")


def now_date() -> str:
    return data.now_kst().strftime("%y.%m.%d")


def _render_saved_reports(stt: dict, editable: bool):
    store = reports.load_local()
    reps = list(reversed(store.get("reports", [])))
    n_learn, n_theme = len(store.get("learned", {})), len(store.get("themes", {}))
    st.markdown(f'<div class="sec-h"><b>📚 넣은 리포트</b><span>{len(reps)}개 · 배운 종목 분류 {n_learn}개 · 테마 {n_theme}개</span></div>',
                unsafe_allow_html=True)
    if not reps:
        st.caption("아직 앱에서 넣은 리포트가 없어요.")
        return
    st.caption(f"자동 정리: 같은 리포트를 또 넣으면 바꿔 끼우고, 최근 {reports.RECENT_DAYS}일 리포트는 리포트별 태그, "
               "지난 리포트는 '📥 테마 · …' 태그로 묶여요. 한 번 분류된 종목은 다음 리포트에서도 같은 자리에 들어가요.")
    groups: dict[str, list] = {}
    for rep in reps:
        groups.setdefault(rep.get("theme") or "테마 없음", []).append(rep)
    for th, items in groups.items():
        st.markdown(f"**🗂️ {html.escape(th)}** <small style='color:#8A979F'>{len(items)}개</small>", unsafe_allow_html=True)
        for rep in items:
            _saved_report_row(rep, store, stt, editable)


def _saved_report_row(rep: dict, store: dict, stt: dict, editable: bool):
    with st.expander(f"{reports.tag_name(rep)} · {len(rep.get('stocks', []))}종목 · {rep.get('added_at', '')}"):
        if rep.get("summary"):
            st.markdown(rep["summary"])
        st.dataframe(pd.DataFrame(rep.get("stocks", [])).rename(columns={
            "name": "종목명", "code": "코드", "sector": "산업", "group": "세부 분류", "desc": "한 줄 설명", "point": "리포트 포인트"}),
            hide_index=True, width="stretch")
        if editable and st.button("🗑️ 이 리포트 지우기", key=f"rep_del_{rep['id']}"):
            store["reports"] = [r for r in store["reports"] if r.get("id") != rep["id"]]
            ok, msg = _persist(store, stt)
            (st.success if ok else st.error)(msg)
            if ok:
                time.sleep(0.6)
                st.rerun(scope="app")


@st.fragment
def render_chart_tab(df: pd.DataFrame, quotes: dict):
    """(속도) 이 탭 안에서 검색·버튼을 눌러도 이 칸만 다시 그려요. 예전엔 보드 전체(600종목 계산·모든 탭)를 다시 돌려서 느렸어요."""
    _render_chart_tab(df, quotes)


CHART_INDEXES = {"코스피": ("KOSPI", "코스피"), "코스닥": ("KOSDAQ", "코스닥"), "나스닥": ("^IXIC", None),
                 "S&P 500": ("^GSPC", None), "다우": ("^DJI", None), "니케이225": ("^N225", None)}
INDEX_CODES = {v[0]: k for k, v in CHART_INDEXES.items()}


def _render_index_chart(code: str):
    """지수 차트(코스피·코스닥은 실시간으로 마지막 봉 갱신)."""
    label = INDEX_CODES[code]
    live = None
    ov_key = CHART_INDEXES[label][1]
    if ov_key:
        try:
            ov = (load_overview() or {}).get(ov_key) or {}
            if ov.get("last"):
                live = {"price": ov["last"], "status": ov.get("status") or "OPEN"}
        except Exception:
            live = None
    bars = load_chart(code, "일봉")
    if live and bars is not None and len(bars):
        ref = float(bars["close"].iloc[-1])
        if ref and abs(live["price"] / ref - 1) > 0.3:      # 실시간 값이 이상하면(단위·자료 오류) 쓰지 않아요
            live = None
    last = live["price"] if live else (float(bars["close"].iloc[-1]) if bars is not None and len(bars) else None)
    prev = None
    if bars is not None and len(bars) >= 2:
        same_day = pd.Timestamp(bars["date"].iloc[-1]).date() == data.now_kst().date()
        prev = float(bars["close"].iloc[-2] if (same_day or not live) else bars["close"].iloc[-1])
    chg = (last / prev - 1) * 100 if last and prev else None
    col = UP if (chg or 0) > 0 else (DOWN if (chg or 0) < 0 else "#51616C")
    st.markdown(
        f'<div class="ch-head"><b>{label}</b><span class="ch-code">{code}</span>'
        f'<span class="ch-px" style="color:{col}">{last:,.2f}' + (f" <small>{chg:+.2f}%</small>" if chg is not None else "")
        + '</span><span class="ch-sub">' + ("실시간 · 마지막 봉이 새로고침마다 바뀌어요" if live else "해외 지수 · 야후 기준(지연)")
        + "</span></div>" if last else f'<div class="ch-head"><b>{label}</b></div>', unsafe_allow_html=True)
    candle_chart(code, "IDX", live, None, key="idxchart", is_index=True)


def _render_chart_tab(df: pd.DataFrame, quotes: dict):
    """🕯️ 차트: 종목을 검색해서 일봉·주봉·월봉 캔들로 봐요."""
    board = df.drop_duplicates("code")
    labels = {r.code: f"{r.name} · {r.code} · {'한국' if data.is_kr(r.code) else r.market}" for r in board.itertuples()}
    codes = list(labels)
    mine = [c for c in codes if _mkt(c) == market]
    ordered = mine + [c for c in codes if c not in mine]
    names = st.session_state.setdefault("chart_names", {})
    want = st.session_state.get("chart_code")
    if want in ordered and st.session_state.get("chart_pick") != want:
        st.session_state["chart_pick"] = want          # 표·카드에서 고른 종목으로 맞춰요
    if st.session_state.get("chart_pick") not in ordered:
        st.session_state.pop("chart_pick", None)

    ph = _phone()
    top, mid, low = (st.container(), st.container(), st.container()) if ph else (None, None, None)     # 휴대폰: 검색 → 차트 → 지수·목록
    with (low if ph else st.container()), st.container(key="chart_idx_bar"):
        cur_idx = INDEX_CODES.get(st.session_state.get("chart_code"))
        if st.session_state.get("chart_idx") != cur_idx:
            st.session_state["chart_idx"] = cur_idx
        st.segmented_control("📈 지수 차트", list(CHART_INDEXES), key="chart_idx", width="stretch",
                             on_change=lambda: st.session_state.update(
                                 chart_code=CHART_INDEXES[st.session_state["chart_idx"]][0])
                             if st.session_state.get("chart_idx") else None)
    if st.session_state.get("chart_code") in INDEX_CODES:
        with (mid if ph else st.container()):
            _render_index_chart(st.session_state["chart_code"])
            st.caption(f"종목 차트로 돌아가려면 {'위' if ph else '아래'} 검색칸에서 종목을 고르세요.")
    with (top if ph else st.container()), st.container(key="chart_search"):
        c1, c2 = (st.container(), low.container(key="chart_pick_box")) if ph else st.columns([1.35, 1], gap="medium")
        q = c1.text_input("🔍 종목 검색", placeholder="종목 이름이나 코드" if ph else "종목 이름이나 코드를 치고 엔터 — 예: 삼성, 토마토, 035720",
                          key="chart_q", label_visibility="collapsed" if ph else "visible").strip()
        c2.selectbox("📋 보드 종목에서 고르기", ordered, format_func=labels.get, key="chart_pick",
                     on_change=lambda: st.session_state.update(chart_code=st.session_state["chart_pick"]))
        if q:
            ql = q.lower()
            res = [(r.code, r.name) for r in board.itertuples()
                   if ql in str(r.name).lower() or str(r.code).lower().startswith(ql)]
            on_board = {c for c, _ in res}
            if data.is_kr(q) and len(q) == 6 and q not in on_board:
                res.insert(0, (q, q))
            for c, nm in naver_search(q):
                if c not in on_board and c not in {x for x, _ in res}:
                    res.append((c, nm))
            res = res[:18]
            if res:
                names.update({c: nm for c, nm in res})
                opts = [c for c, _ in res]
                st.pills(f"관련 종목 {len(res)}개", opts, key=f"chart_res_{q}",
                         format_func=lambda c: f"{'★ ' if c in on_board else ''}{names.get(c, c)}",
                         on_change=lambda k=f"chart_res_{q}": st.session_state.update(
                             chart_code=st.session_state[k]) if st.session_state.get(k) else None,
                         help="★ = 보드에 넣어 둔 종목. 누르면 아래에 차트가 떠요.")
            else:
                st.caption("검색 결과가 없어요. 이름을 조금 짧게 쓰거나 6자리 코드를 넣어 보세요.")
    code = st.session_state.get("chart_code") or st.session_state.get("chart_pick") or (ordered[0] if ordered else None)
    if code is None or code in INDEX_CODES:
        return
    name, currency, row = (labels.get(code) or "").split(" · ")[0] or names.get(code, code), "KRW", None
    st.session_state["chart_code"] = code
    hit = board[board["code"] == code]
    if len(hit):
        row = hit.iloc[0]
        currency = row["currency"]
    quote = quotes.get(code)
    if quote is None and data.is_kr(code) and row is None:
        got, _ = load_quotes((code,))
        quote = got.get(code)
    unit = UNIT.get(currency, currency)
    price = (quote or {}).get("price") or (row["price"] if row is not None else None)
    prev = (quote or {}).get("prev")
    chg = (price / prev - 1) * 100 if price and prev else (row["change"] if row is not None else None)
    col = UP if (chg or 0) > 0 else (DOWN if (chg or 0) < 0 else "#51616C")
    sub = []
    if row is not None:
        if pd.notna(row.get("to_high")):
            sub.append(f"52주 최고까지 {row['to_high']:+.1f}%")
        if pd.notna(row.get("rs")):
            sub.append(f"RS {row['rs']:.0f}")
        sub.append(str(row["group"]))
    with (mid if ph else st.container()):
        st.markdown(
            f'<div class="ch-head"><b>{html.escape(str(name))}</b><span class="ch-code">{html.escape(code)}</span>'
            f'<span class="ch-px" style="color:{col}">{fmt_price(price, currency)}{unit}'
            f'{f" <small>{chg:+.2f}%</small>" if chg is not None and pd.notna(chg) else ""}</span>'
            f'<span class="ch-sub">{" · ".join(html.escape(x) for x in sub)}</span></div>', unsafe_allow_html=True)
        candle_chart(code, currency, quote if data.is_kr(code) else None,
                     row["high52"] if row is not None and pd.notna(row.get("high52")) else None, key="tabchart")


@st.fragment
def render_detail(f: pd.DataFrame, histories: dict, trends: dict):
    """(속도) 종목을 바꾸거나 차트 버튼을 눌러도 이 칸만 다시 그려요."""
    _render_detail(f, histories, trends)


def _render_detail(f: pd.DataFrame, histories: dict, trends: dict):
    options = f[f["price"].notna()]
    if options.empty:
        return
    st.subheader("종목 자세히 보기")
    labels = {r.code: f"{r.name} ({r.code})" for r in options.itertuples()}
    if st.session_state.get("detail_code") not in labels:
        st.session_state.pop("detail_code", None)
    code = st.selectbox("종목", list(labels), format_func=labels.get, label_visibility="collapsed",
                        key="detail_code")
    row = options[options["code"] == code].iloc[0]

    c1, c2, c3, c4 = st.columns(4)
    unit = UNIT.get(row.currency, row.currency)
    c1.metric("현재가", f"{fmt_price(row.price, row.currency)}{unit}",
              f"{row.change:+.2f}%" if pd.notna(row.change) else None, delta_color="off")
    c2.metric("52주 최고", f"{fmt_price(row.high52, row.currency)}{unit}", f"{row.gap:.1f}%", delta_color="off")
    c3.metric("신고가까지", f"{row.to_high:+.1f}%",
              "오늘 신고가" if row.days_since_high == 0 else
              (f"고점 후 {row.days_since_high:.0f}거래일" if pd.notna(row.days_since_high) else "고점 날짜 확인 필요"),
              delta_color="off")
    c4.metric("52주 최저", f"{fmt_price(row.low52, row.currency)}{unit}")
    if getattr(row, "h52_fixed", False) is True:
        st.caption(f"⚠️ 52주 최고·최저를 네이버 공식값으로 고쳤어요. 일봉 계산값은 최고 "
                   f"{fmt_price(row.high52_calc, row.currency)}{unit} · 최저 {fmt_price(row.low52_calc, row.currency)}{unit}였어요. "
                   "이 종목은 일봉 기준 돌파 판정(매수 후보)을 보류해요.")

    d1, d2, d3, d4 = st.columns(4)
    d1.metric("종합 RS", _n(row.rs), f"3M {_n(row.rs_3m)} · 6M {_n(row.rs_6m)}", delta_color="off", help=RS_HELP)
    d2.metric("단기 RS(1M)", _n(row.rs_1m),
              f"1개월 {row.ret_1m:+.1f}%" if pd.notna(row.ret_1m) else None, delta_color="off")
    d3.metric("ATR%(20일)", _pct(row.atr_pct), "손절폭은 8%와 ATR 중 큰 값", delta_color="off")
    if isinstance(row.bo_status, str):
        if row.bo_status == "유지":
            sub = (f"{row.bo_date:%m/%d} 돌파 · 직전 52주 최고 {fmt_price(row.bo_level, row.currency)} "
                   f"대비 {row.bo_vs:+.1f}%")
        else:
            sub = (f"52주 최고 {fmt_price(row.bo_level, row.currency)}({row.bo_date:%m/%d}) "
                   f"대비 {row.bo_vs:+.1f}%")
        d4.metric("52주 최고가 기준", f"{row.bo_status} {int(row.bo_days)}일", sub, delta_color="off")
    else:
        d4.metric("52주 최고가 기준", "-", "일봉이 부족해요", delta_color="off")
    nh52, ath = _nh_text(row, "nh52"), _nh_text(row, "ath")
    ath_note = (f"역대 최고가 {fmt_price(row.ath_price, row.currency)}{unit}" if pd.notna(row.ath_price) else "")
    st.markdown(f"**신고가 봉** — 52주: {nh52 or '없음'} · 역대: {ath or ('없음' if row.ath_ok else '월봉 못 받음')}"
                + (f"  ·  {ath_note}" if ath_note else ""))
    if pd.notna(row.cap_local):
        cap_text = f"시가총액 {data.format_local_cap(row.cap_local, row.currency)}"
        if row.currency != "KRW" and pd.notna(row.cap_krw):
            cap_text += f" (약 {data.format_krw(row.cap_krw)}원)"
        st.markdown(f"**{cap_text}**  \n상장주식수 {row.shares:,.0f}주")
    if st.button("‘종목 차트’ 탭에서 크게 보기", key=f"to_chart_{code}"):
        st.session_state["chart_code"] = code
        st.session_state["main_tab_sel"] = "🕯️ 차트"
        st.rerun()
    st.write(f"**{row['group']}**  \n{row.desc}")
    if isinstance(row.get("src"), str) and row.get("src"):
        st.caption(row["src"])
    if row.tags:
        st.caption("리포트 태그: " + ", ".join(row.tags))

    notes = row.get("notes") or []
    tab_chart, tab_earn, tab_flow, tab_notes = st.tabs(["차트", "실적(영업이익·EPS)", "수급(개인·외국인·기관)",
                                                        f"자료 메모 {len(notes)}"])
    with tab_chart:
        hist = histories.get(code, (None, data.empty_frame(), None))[1]
        candle_chart(code, row.currency, _QUOTES.get(code) if data.is_kr(code) else None,
                     row.high52 if pd.notna(row.high52) else None, key="detailchart")
        if not hist.empty:
            hist_rows = row.get("bo_history")
            hist_rows = hist_rows if isinstance(hist_rows, list) else []
            if hist_rows:
                st.caption("직전 52주 최고가 종가 돌파 기록 (그 아래에서 마감한 날이 이탈일)")
                st.dataframe(pd.DataFrame(hist_rows).astype({"이탈일": str})
                             .style.format({"돌파한 직전 52주 최고가": "{:,.0f}"}), hide_index=True)
    with tab_earn:
        render_earnings(code, row.currency)
    with tab_flow:
        render_stock_flow(code, trends)
    with tab_notes:
        if notes:
            st.markdown('<ol class="notes">' + "".join(f"<li>{html.escape(n)}</li>" for n in notes) + "</ol>",
                        unsafe_allow_html=True)
            st.caption("엣지방 대화 요약(9/22~24)과 캡처 자료에서 모은 포인트예요. 매수·매도 추천이 아니에요.")
        else:
            st.caption("이 종목은 따로 모아 둔 메모가 없어요. 위 설명이 요약이에요.")


# ─────────────────────────── 매수 후보 ───────────────────────────
BUY_TIER_STYLE = {"매수 가능": ("#1B8A4B", "✅"), "종가 확인": ("#A87400", "⏳"),
                  "시장 대기": ("#C0262E", "⛔"), "1개 미충족": ("#51616C", "⚠️")}


def _buy_params() -> dict:
    """원칙은 고정값, 숫자를 정해 주지 않은 기준만 바꿀 수 있게."""
    d = data.BUY_DEFAULTS
    with st.expander("⚙️ 기준 · 계좌 금액"):
        st.caption("고정 원칙: 지수 60일선 위 · 주도섹터의 대장주 · 52주 신고가 돌파(첫 돌파 우선) · RS 70↑ & 지수 RS보다 위 · "
                   "정배열(강한 종목 면제) · ADX 20↑ · 영업이익 정배열 · 손절 8%(또는 ATR) · 위험 1.5% · 최대 8종목 · 3R 절반 익절")
        st.caption("아래 숫자는 원칙에 없어 정해 둔 기본값이에요.")
        c1, c2, c3 = st.columns(3)
        fresh = c1.number_input("돌파 후 며칠 이내", 1, 20, d["fresh_days"], key="buy_fresh",
                                help="돌파 유지 1일째 = 돌파한 날. 너무 오래된 돌파는 타점이 지났다고 봐요.")
        ext = c2.number_input("20일선 이격 최대(%)", 5.0, 50.0, d["max_ext"], step=1.0, key="buy_ext",
                              help="원칙: 이평선에서 너무 뜬(단기 과열) 종목은 피하기")
        cap = c3.number_input("최소 시가총액(억원)", 0.0, 100000.0, d["min_cap"], step=500.0, key="buy_cap",
                              help="원칙: 너무 작은 종목·테마성 소형주 피하기")
        c4, c5, c6 = st.columns(3)
        vol = c4.number_input("돌파일 거래량(50일 평균의 몇 배)", 1.0, 5.0, d["vol_mult"], step=0.1, key="buy_vol",
                              help="원칙: 3stage 돌파는 큰 거래량")
        dcr = c5.number_input("돌파일 DCR 최소(%)", 0.0, 100.0, d["dcr_min"], step=5.0, key="buy_dcr",
                              help="원칙: 강한 종가(DCR 100%에 가까울수록 고가 근처 마감)")
        top_n = st.number_input("섹터 몇 위까지 주도주로 볼까요", 1, 3, d["top_n"], key="buy_topn",
                                help="원칙은 1위(대장주)만. 대장이 아직 안 움직일 때 2위까지 보고 싶으면 2")
        first_only = st.toggle("52주 안 첫 돌파만 보기", value=d["first_only"], key="buy_first",
                               help="끄면 첫 돌파를 맨 위에 두고 2번째 이상 돌파도 보여줘요. 켜면 첫 돌파만 통과.")
        equity = c6.number_input("계좌 평가금액(원, 수량 계산용)", 0, 10_000_000_000, 0, step=1_000_000,
                                 key="buy_equity", help="0이면 수량 계산을 안 해요. 이 값은 저장되지 않아요.")
    return {**d, "top_n": int(top_n), "first_only": bool(first_only), "fresh_days": int(fresh), "max_ext": float(ext), "min_cap": float(cap),
            "vol_mult": float(vol), "dcr_min": float(dcr), "earn_years": earn_years, "equity": float(equity or 0)}


# ─────────────────────────── 차기 주도섹터 · 섹터 안 급상승 엔진 ───────────────────────────
def _trends_fresh(codes) -> dict:
    """뒤에서 도는 수급 새로 받기: 10분 지난 종목은 옛 값을 돌려받지 않고 정말 새로 받아요.
    (12/24) 예전엔 fetch_stock_trends가 옛 값을 먼저 줘서, 그 옛 값이 여기서 30분 더 남았어요(12/23 10시 사진에 12/21 수급)."""
    def one(c):
        hit = data._trend_cache.get(c)
        if hit and time.time() - hit[0] < data.TREND_TTL:
            return hit[1]
        try:
            new = data._fetch_stock_trend_now(c)
        except Exception:  # noqa: BLE001
            new = None
        if (new is None or new.empty) and hit and hit[1] is not None and not hit[1].empty:   # 못 받으면 예전 값(날짜도 예전 그대로)
            data._trend_cache[c] = (time.time() - data.TREND_TTL + 60, hit[1])
            return hit[1]
        return new

    from concurrent.futures import ThreadPoolExecutor
    codes = [c for c in codes if data.is_kr(c)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(zip(codes, pool.map(one, codes)))


def load_trends_all():
    """화면에 보이는 국내 종목의 외국인·기관 수급(최근 20거래일). 처음엔 기다리지 않고 뒤에서 받아요."""
    codes = VIEW_CODES.get("heavy") or KR_CODES
    _swr_seed(("trends_all", codes), lambda box: {c: box["trends"][c] for c in codes if c in box["trends"]})
    return swr(("trends_all", codes), 1800, lambda: _trends_fresh(codes), first_wait=False)


def load_fins_all():
    """화면에 보이는 국내 종목의 연간 영업이익(실적+전망). 12시간 기억, 처음엔 뒤에서 받아요."""
    codes = VIEW_CODES.get("heavy") or KR_CODES
    _swr_seed(("fins_all", codes), lambda box: {c: box["fins"][c] for c in codes if c in box["fins"]})
    return swr(("fins_all", codes), 43200, lambda: data.fetch_financials_many(codes, workers=12), first_wait=False)


def load_official_52w_bg(codes: tuple[str, ...]) -> dict:
    """새로 들어온 전 종목의 네이버 공식 52주 최고·최저(1시간마다, 기다리지 않음)."""
    return swr(("h52_all", codes), 3600, lambda: data.fetch_official_52w(codes), first_wait=False, empty={}) or {}


def _ok_mark(v) -> str:
    return "✅" if v is True else ("❌" if v is False else "❔")


def _pct_txt(v) -> str:
    return "-" if v is None or pd.isna(v) else f"{v:+.1f}%"


TIER_STYLE = {"차기 주도 후보": ("🔭 후보", "#D6333B"), "주도 유지": ("👑 주도 유지", "#F2B134"),
              "관찰": ("👀 관찰", "#7FA7C9"), "해당 없음": ("· 미달", "#C9D2D8")}


def render_next(df: pd.DataFrame, fins, trends, leaders: set):
    _sec_h("🔭 차기 주도섹터", "이익증가율 가속 · 기관/외국인 수급 · 신고가 근처 종목 다수")
    d = data.NEXT_DEFAULTS
    with st.expander("⚙️ 기준"):
        c1, c2, c3 = st.columns(3)
        near_pct = c1.number_input("52주 고가 대비 % 이내", 3.0, 30.0, d["near_pct"], step=1.0, key="nx_near")
        near_rs = c2.number_input("그중 RS 최소", 0, 99, d["near_rs"], key="nx_rs")
        min_near = c3.number_input("몇 종목 이상", 1, 10, d["min_near"], key="nx_min")
        st.caption("① 분류 영업이익 합: 올해(E) 증가율 > 작년 증가율 & > 0 · ② 외국인+기관 20일·5일 모두 순매수 "
                   "(연기금·투신은 기관 합계에 포함) · ③ 위 조건의 종목 수. 3개 통과 = 후보, 2개 = 관찰. "
                   "가능성 = 이익 가속 40 · 시총 대비 수급 30 · 신고가 근처 비율 30 (섹터끼리 백분위, 비중은 제가 정한 값)")
    if fins is None or trends is None:
        st.info("업종 실적·수급을 받는 중이에요(처음 1~2분).")
    res = tab_memo("next_lead", (near_pct, near_rs, min_near, fins is None, trends is None, len(fins or {}), len(trends or {}), len(leaders)),
                   lambda: data.next_leader_sectors(df, fins, trends, leaders,
                                                    {"near_pct": near_pct, "near_rs": near_rs, "min_near": min_near}, include_all=True))
    if res.empty:
        st.info("섹터를 판정할 데이터가 아직 없어요.")
        return
    cnt = res["tier"].value_counts()
    c1, c2, c3 = st.columns(3)
    c1.metric("🔭 차기 주도 후보", f"{cnt.get('차기 주도 후보', 0)}")
    c2.metric("👑 주도 유지", f"{cnt.get('주도 유지', 0)}")
    c3.metric("👀 관찰", f"{cnt.get('관찰', 0)}")

    top = res.dropna(subset=["score"]).sort_values("score", ascending=False).head(15)
    if not top.empty:
        dom = list(TIER_STYLE)
        chart = alt.Chart(top.assign(tier_lab=top["tier"].map(lambda x: TIER_STYLE[x][0]))).mark_bar(cornerRadius=3).encode(
            y=alt.Y("group:N", sort="-x", title=None, axis=alt.Axis(labelLimit=180)),
            x=alt.X("score:Q", title="가능성", scale=alt.Scale(domain=[0, 100])),
            color=alt.Color("tier:N", scale=alt.Scale(domain=dom, range=[TIER_STYLE[k][1] for k in dom]),
                            legend=alt.Legend(orient="top", title=None, labelExpr=
                                              "datum.label == '차기 주도 후보' ? '🔭 후보' : datum.label == '주도 유지' ? "
                                              "'👑 주도 유지' : datum.label == '관찰' ? '👀 관찰' : '· 미달'")),
            tooltip=[alt.Tooltip("group:N", title="섹터"), alt.Tooltip("tier_lab:N", title="상태"),
                     alt.Tooltip("score:Q", title="가능성", format=".0f"), alt.Tooltip("n_near:Q", title="신고가 근처")],
        ).properties(height=max(180, 26 * len(top)), width="container")
        st.altair_chart(chart)

    show_all = st.toggle("미달 섹터도 표에 보기", value=False, key="nx_all")
    full = res
    if not show_all:
        res = res[res["tier"] != "해당 없음"]
    if not res.empty:
        y = res["years"].iloc[0]
        view = pd.DataFrame({
            "상태": res["tier"].map(lambda x: TIER_STYLE[x][0]), "섹터": res["group"], "가능성": res["score"],
            f"① 이익({y[2]}E)": res.apply(lambda r: f"{_ok_mark(r['earn_ok'])} {_pct_txt(r['g_prev'])} → {_pct_txt(r['g_now'])}", axis=1),
            "② 외+기 20일(억)": res.apply(lambda r: (r["f20"] or 0) + (r["i20"] or 0) if r["flow_ok"] is not None else None, axis=1),
            "②": res["flow_ok"].map(_ok_mark) + res["both20"].map(lambda b: " ⭐" if b else ""),
            "③ 신고가 근처": res.apply(lambda r: f"{_ok_mark(r['near_ok'])} {r['n_near']}개", axis=1),
        })
        st.dataframe(
            view.style.format({"② 외+기 20일(억)": _eok_num}, na_rep="-")
            .map(lambda v: "" if pd.isna(v) or v == 0 else f"color: {UP if v > 0 else DOWN}; font-weight: 700",
                 subset=["② 외+기 20일(억)"]),
            hide_index=True, height=min(520, 36 * (len(view) + 1) + 4),
            column_config={"섹터": st.column_config.Column(pinned=True),
                           "가능성": st.column_config.ProgressColumn("가능성", min_value=0, max_value=100, format="%d")},
        )
    render_next_drill(df, full, fins, trends)


def render_next_drill(df: pd.DataFrame, res: pd.DataFrame, fins, trends):
    """섹터 하나를 골라 종목별로 들여다보기."""
    _sec_h("🔍 섹터 들여다보기")
    opts = res["group"].tolist()
    if not opts:
        return
    g = st.selectbox("섹터", opts, key="nx_drill",
                     format_func=lambda x: f"{x} (가능성 {res.set_index('group').loc[x, 'score']:.0f})"
                     if pd.notna(res.set_index("group").loc[x, "score"]) else x)
    m = data.momentum_engine(df, trends, fresh_days=recent_days)
    sub = m[m["group"] == g].copy()
    if sub.empty:
        return
    y = data.now_kst().year
    def og(code):
        f = (fins or {}).get(code)
        yo = data._year_op(f) if f is not None else {}
        a, b = yo.get(y - 1), yo.get(y)
        return (b / a - 1) * 100 if a and a > 0 and b is not None else None
    sub["og"] = sub["code"].map(og)
    sub = sub.sort_values("mom", ascending=False)
    view = pd.DataFrame({
        "종목": sub["name"] + sub["lead_rank"].map(lambda x: " 👑" if x == 1 else "").where(sub["lead_ok"] == True, ""),  # noqa: E712
        "급상승 점수": sub["mom"], "현재가": sub["price"], "등락률": sub["change"],
        "52주 고가 대비": sub["gap"], "RS": sub["rs"], "1개월 RS": sub["rs_1m"],
        "외국인 20일(억)": sub["f20"], "기관 20일(억)": sub["i20"],
        f"영업이익 {y}E 증가율": sub["og"], "신고가까지": sub["to_high"], "돌파": sub.apply(_bo_full, axis=1),
    })
    st.dataframe(
        view.style.format({"급상승 점수": "{:.0f}", "현재가": "{:,.0f}", "등락률": "{:+.2f}%", "52주 고가 대비": "{:+.1f}%",
                           "RS": "{:.0f}", "1개월 RS": "{:.0f}", "외국인 20일(억)": _eok_num, "기관 20일(억)": _eok_num,
                           f"영업이익 {y}E 증가율": "{:+.1f}%", "신고가까지": "{:+.1f}%"}, na_rep="-")
        .map(_bo_color, subset=["돌파"]).map(_to_high_color, subset=["신고가까지"])
        .map(lambda v: "" if pd.isna(v) or v == 0 else f"color: {UP if v > 0 else DOWN}",
             subset=["등락률", "외국인 20일(억)", "기관 20일(억)", f"영업이익 {y}E 증가율"]),
        hide_index=True, height=min(520, 36 * (len(view) + 1) + 4),
    )


def _sec_h(title: str, note: str = ""):
    st.markdown(f'<div class="sec-h"><b>{title}</b><span>{html.escape(note)}</span></div>', unsafe_allow_html=True)


def _score_bars(v: pd.DataFrame):
    """급상승 점수를 구성(수급·RS·캔들·저항 돌파)별로 쌓은 막대."""
    w = data.MOM_WEIGHTS
    parts = {"수급": ("s_flow", w["flow"]), "RS": ("s_rs", w["rs"]), "캔들": ("s_candle", w["candle"]),
             "저항 돌파": ("s_break", w["break"])}
    rows = []
    for _, r in v.iterrows():
        label = r["name"] + (" 👑" if (r["lead_rank"] == 1 and r["lead_ok"]) else "")
        for k, (col, wt) in parts.items():
            val = r[col]
            rows.append({"종목": label, "구성": k, "점수": 0 if pd.isna(val) else val * wt, "order": -r["mom"]})
    d = pd.DataFrame(rows)
    order = list(dict.fromkeys(d.sort_values("order")["종목"]))
    c = alt.Chart(d).mark_bar(cornerRadius=2).encode(
        y=alt.Y("종목:N", sort=order, title=None, axis=alt.Axis(labelLimit=140)),
        x=alt.X("점수:Q", title=None, scale=alt.Scale(domain=[0, 100])),
        color=alt.Color("구성:N", sort=list(parts), scale=alt.Scale(domain=list(parts),
                        range=["#D6333B", "#F2B134", "#5B47F5", "#7FA7C9"]), legend=alt.Legend(orient="top", title=None)),
        order=alt.Order("구성:N"),
        tooltip=["종목:N", "구성:N", alt.Tooltip("점수:Q", format=".0f")],
    ).properties(height=max(160, 24 * len(order)), width="container")
    st.altair_chart(c)


def render_money(df: pd.DataFrame):
    """💰 거래대금: 지금 어느 섹터에 돈(거래대금)이 몰리는지 + 종목별 실시간 거래량."""
    d = df[df["code"].map(_mkt) == market].copy()
    if not {"tv_live", "tv_x", "vol_live", "vol_src"} <= set(d.columns):
        st.warning("거래량 자료를 아직 못 불러왔어요. 오른쪽 아래 'Manage app' → 'Reboot app'을 한 번 눌러 주세요.")
        return
    for c in ("tv_live", "tv_x", "vol_live", "change", "price"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d = d[d["tv_live"].notna()]
    if d.empty:
        st.info("거래량 자료가 아직 없어요. 잠시 뒤 새로고침해 보세요.")
        return
    live = (d["vol_src"] == "실시간").any()
    frac = data.session_frac()
    when = (f"실시간 · 장 진행 {frac * 100:.0f}%" if live and frac < 1 else "실시간(오늘 누적)") if live else "최근 거래일 기준"
    st.markdown(f'<div class="sec-h"><b>💰 지금 돈이 몰리는 섹터</b><span>{when} · 보드에 넣은 {market_label} 종목 기준</span></div>',
                unsafe_allow_html=True)

    by = st.segmented_control("묶는 기준", ["세부 분류", "산업"], default="세부 분류", required=True,
                              key="money_by", label_visibility="collapsed") or "세부 분류"
    sm = data.sector_money(d, "group" if by == "세부 분류" else "sector")
    total = d["tv_live"].sum()
    has = d["tv_x"].notna() & (d["tv_x"] > 0)
    base = (d.loc[has, "tv_live"] / d.loc[has, "tv_x"]).sum() if has.any() else None
    tv_b = d.loc[has, "tv_live"].sum()
    hot = sm[(sm["x"] >= 1.3) & (sm["n"] >= 2)].sort_values("x", ascending=False)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("보드 전체 거래대금", data.format_krw(total) + ("원" if market == "KR" else ""))
    c2.metric("평소 대비", f"{tv_b / base:.2f}배" if base else "-", help="직전 20거래일 평균 거래대금을 지금 시각까지로 환산해 비교")
    c3.metric("거래대금 1위 섹터", sm.iloc[0]["sector"] if len(sm) else "-",
              f"비중 {sm.iloc[0]['share']:.1f}%" if len(sm) else None, delta_color="off")
    c4.metric("평소보다 뜨거운 섹터", hot.iloc[0]["sector"] if len(hot) else "없음",
              f"{hot.iloc[0]['x']:.1f}배" if len(hot) else None, delta_color="off")

    top = sm.head(15).copy()
    top["label"] = top["sector"].astype(str).str.replace("(해외)", "", regex=False)
    top["tv_eok"] = top["tv"] / 1e8
    top["heat"] = top["x"].apply(lambda v: "평소의 2배 이상" if v == v and v >= 2 else
                                 ("1.3~2배" if v == v and v >= 1.3 else ("평소 수준" if v == v and v >= 0.7 else "평소보다 적음")))
    chart = (
        alt.Chart(top)
        .mark_bar(cornerRadiusEnd=4)
        .encode(
            y=alt.Y("label:N", sort="-x", title=None, axis=alt.Axis(labelLimit=200, labelOverlap=False)),
            x=alt.X("tv_eok:Q", title="거래대금(억)" if market == "KR" else "거래대금(현지 통화, 억)"),
            color=alt.Color("heat:N", title="평소 대비",
                            scale=alt.Scale(domain=["평소의 2배 이상", "1.3~2배", "평소 수준", "평소보다 적음"],
                                            range=[UP, "#F08A8F", "#9FB0BA", "#7FA7DE"]),
                            legend=alt.Legend(orient="top")),
            tooltip=[alt.Tooltip("label:N", title="섹터"), alt.Tooltip("tv_eok:Q", title="거래대금(억)", format=",.0f"),
                     alt.Tooltip("share:Q", title="비중(%)", format=".1f"), alt.Tooltip("x:Q", title="평소 대비(배)", format=".2f"),
                     alt.Tooltip("chg:Q", title="등락(거래대금 가중, %)", format="+.2f"), alt.Tooltip("top:N", title="상위 종목")],
        )
        .properties(height=max(220, 26 * len(top)), width="container")
    )
    st.altair_chart(chart)

    view = pd.DataFrame({
        "섹터": sm["sector"], "거래대금": sm["tv"], "비중": sm["share"], "평소 대비": sm["x"],
        "등락(가중)": sm["chg"], "상승/하락": sm.apply(lambda r: f"{r['up']} / {r['down']}", axis=1),
        "종목 수": sm["n"], "거래대금 상위 종목": sm["top"],
    })
    st.dataframe(
        view.style.format({"거래대금": data.format_krw, "비중": "{:.1f}%", "평소 대비": "{:.2f}배", "등락(가중)": "{:+.2f}%"},
                          na_rep="-")
        .map(_x_color, subset=["평소 대비"])
        .map(lambda v: "" if pd.isna(v) or v == 0 else f"color: {UP if v > 0 else DOWN}; font-weight: 600",
             subset=["등락(가중)"]),
        hide_index=True, height=min(420, 36 * (len(view) + 1) + 4),
        column_config={"섹터": st.column_config.Column(pinned=True)})
    st.caption("평소 대비 = 지금까지 거래대금 ÷ (직전 20거래일 평균 거래대금 × 장 진행 비율). 1.3배 이상이면 평소보다 돈이 더 도는 섹터예요. "
               "장 초반(9시~9시 30분)에는 거래가 몰려서 배수가 크게 나오기 쉬워요. 거래대금만으로는 사는 돈인지 파는 돈인지 모르니 등락과 같이 보세요.")

    st.markdown('<div class="sec-h"><b>📊 종목별 실시간 거래량</b><span>거래대금 많은 순</span></div>', unsafe_allow_html=True)
    c1, c2 = st.columns([2, 1])
    pick = c1.selectbox("섹터", ["전체", *sm["sector"].tolist()], key="money_pick", label_visibility="collapsed")
    n_show = c2.segmented_control("표시", [30, 100, "전체"], default=30, required=True, key="money_n",
                                  label_visibility="collapsed") or 30
    col = "group" if by == "세부 분류" else "sector"
    t = d if pick == "전체" else d[d[col] == pick]
    t = t.sort_values("tv_live", ascending=False)
    if n_show != "전체":
        t = t.head(int(n_show))
    tv_view = pd.DataFrame({
        "종목": t["name"], "분류": t["group"], "현재가": t["price"], "일간%": t["change"],
        "거래량": t["vol_live"], "거래대금": t["tv_live"], "평소 대비": t["tv_x"],
    })
    whole = tv_view.index[t["currency"].isin(["KRW", "JPY"]).values]
    st.dataframe(
        tv_view.style
        .format({"현재가": "{:,.2f}", "일간%": "{:+.2f}%", "거래량": fmt_vol, "거래대금": data.format_krw,
                 "평소 대비": "{:.1f}배"}, na_rep="-")
        .format("{:,.0f}", subset=pd.IndexSlice[whole, ["현재가"]], na_rep="-")
        .map(lambda v: "" if pd.isna(v) or v == 0 else f"color: {UP if v > 0 else DOWN}; font-weight: 600", subset=["일간%"])
        .map(_x_color, subset=["평소 대비"])
        .map(lambda _: "font-weight: 600", subset=["종목"]),
        hide_index=True, height=min(760, 36 * (len(tv_view) + 1) + 4),
        column_config={"종목": st.column_config.Column(pinned=True)})
    if market == "KR":
        st.caption("거래량은 네이버 실시간 누적(몇 초 지연)이에요. 자동 새로고침 주기마다 바뀌어요. 매매 전에는 HTS로 다시 확인하세요.")
    else:
        st.caption("해외 종목은 실시간 거래량을 받지 않아서 최근 거래일 일봉 기준이에요.")


def render_engine(df: pd.DataFrame, trends, leaders: set, fins=None):
    _sec_h("🚀 섹터 안에서 치고 올라오는 종목", "영업이익 증가 종목만")
    if fins is None:
        st.info("영업이익 확인 중이에요(처음 1~2분).")
        return
    m = data.momentum_engine(df, trends, fresh_days=recent_days, fins=fins, require_op=True)
    if m.empty:
        st.info("영업이익이 늘어나는 종목 중에 순위를 매길 종목이 없어요.")
        return
    groups = (m.groupby("group")["mom"].max().sort_values(ascending=False).index.tolist())
    lead_first = [g for g in groups if g in leaders] + [g for g in groups if g not in leaders]
    opts = ["섹터별 1위 모아보기"] + lead_first
    pick = st.selectbox("섹터", opts, key="eng_group", label_visibility="collapsed",
                        format_func=lambda g: g if g == opts[0] else (f"👑 {g}" if g in leaders else g))
    if pick == opts[0]:
        v = m[m["mom_rank"] == 1].sort_values("mom", ascending=False).head(15)
    else:
        v = m[m["group"] == pick].sort_values("mom", ascending=False).head(15)
    _score_bars(v)

    view = pd.DataFrame({
        "종목": v["name"] + v["lead_rank"].map(lambda x: " 👑" if x == 1 else "").where(v["lead_ok"] == True, ""),  # noqa: E712
        "점수": v["mom"], "등락률": v["change"], "신고가까지": v["to_high"], "돌파": v.apply(_bo_full, axis=1),
        "영업이익": v["op_txt"], "섹터": v["group"],
        "외+기 5일(억)": v["fi5"],
    })
    detail = st.toggle("세부 지표", key="eng_detail")
    if detail:
        view = view.assign(**{"수급": v["s_flow"].values, "RS점수": v["s_rs"].values, "캔들": v["s_candle"].values,
                              "저항": v["s_break"].values, "1개월 RS": v["rs_1m"].values, "종합 RS": v["rs"].values,
                              "오늘 거래량": v["vol_today"].values, "오늘 DCR": v["dcr_today"].values})
    fmt = {"점수": "{:.0f}", "등락률": "{:+.2f}%", "신고가까지": "{:+.1f}%", "외+기 5일(억)": _eok_num, "수급": "{:.0f}",
           "RS점수": "{:.0f}", "캔들": "{:.0f}", "저항": "{:.0f}", "1개월 RS": "{:.0f}", "종합 RS": "{:.0f}",
           "오늘 거래량": "{:.1f}배", "오늘 DCR": "{:.0f}%"}
    st.dataframe(
        view.style.format({k: f for k, f in fmt.items() if k in view.columns}, na_rep="-")
        .map(lambda x: "" if pd.isna(x) or x == 0 else f"color: {UP if x > 0 else DOWN}", subset=["등락률", "외+기 5일(억)"])
        .map(_bo_color, subset=["돌파"]).map(_to_high_color, subset=["신고가까지"]),
        hide_index=True, height=min(460, 36 * (len(view) + 1) + 4),
        column_config={"종목": st.column_config.Column(pinned=True),
                       "점수": st.column_config.ProgressColumn("점수", min_value=0, max_value=100, format="%.0f"),
                       "돌파": st.column_config.Column(help=BO_FULL_HELP)},
    )
    with st.expander("ℹ️ 점수 기준"):
        st.markdown("- 국내 보드 종목 전체 기준 백분위를 가중 평균: **수급 30% · RS 25% · 캔들 20% · 저항 돌파 25%** (비중은 제가 정한 값)\n"
                    "- 수급 = 외국인+기관 5일 순매수 ÷ 시총 · RS = 1개월 RS + RS 가속 · 캔들 = 오늘 거래량 배수 + 종가 위치(DCR) · "
                    f"저항 돌파 = 돌파 {recent_days}거래일 이내 만점, 아니면 52주 고가에 가까울수록\n"
                    "- 올해(E) 영업이익이 작년보다 늘지 않은 종목은 빼요. 매수 판단은 🎯 매수 후보 원칙으로.")


# ─────────────────────────── 🌱 회복 리더 ───────────────────────────
def _rmet(col, label, value, delta=None, help=None):
    """화살표 없는 작은 설명 줄이 달린 숫자 칸."""
    try:
        col.metric(label, value, delta, delta_color="off", delta_arrow="off", help=help)
    except TypeError:          # 예전 Streamlit
        col.metric(label, value, delta, delta_color="off", help=help)


def _rec_idx_chart(ph: dict):
    """지수 최근 흐름 + 고점·저점 표시."""
    c = ph["series"].tail(max(ph["since"] + 40, 90))
    d = pd.DataFrame({"date": c.index, "close": c.values})
    d["ma20"] = ph["series"].rolling(20).mean().reindex(c.index).values
    base = alt.Chart(d).encode(x=alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", labelAngle=0)))
    line = base.mark_line(color="#5B47F5", strokeWidth=2).encode(
        y=alt.Y("close:Q", title=None, scale=alt.Scale(zero=False)),
        tooltip=[alt.Tooltip("date:T", title="날짜", format="%Y-%m-%d"), alt.Tooltip("close:Q", title="지수", format=",.2f")])
    ma = base.mark_line(color="#2E9D5B", strokeDash=[4, 3], strokeWidth=1.3).encode(y="ma20:Q")
    pts = pd.DataFrame({"date": [ph["high_date"], ph["low_date"]], "close": [ph["high"], ph["low"]],
                        "lab": [f"고점 {ph['high']:,.0f}", f"저점 {ph['low']:,.0f}"]})
    pts = pts[pts["date"] >= c.index[0]]
    mk = alt.Chart(pts).mark_point(size=80, filled=True, color="#F2B134").encode(x="date:T", y="close:Q")
    tx = alt.Chart(pts).mark_text(dy=-12, fontSize=12, fontWeight=700, color="#8A5A00").encode(x="date:T", y="close:Q", text="lab:N")
    st.altair_chart((line + ma + mk + tx).properties(height=220, width="container"))


def _rec_flow_chart(daily: pd.DataFrame, low_date):
    d = daily.tail(20).melt(id_vars="date", value_vars=["외국인", "기관"], var_name="주체", value_name="억")
    d["억"] = pd.to_numeric(d["억"], errors="coerce")
    d["day"] = pd.to_datetime(d["date"]).dt.strftime("%m/%d")
    order = list(dict.fromkeys(d.sort_values("date")["day"]))
    bars = alt.Chart(d).mark_bar(cornerRadius=2).encode(
        x=alt.X("day:O", title=None, sort=order, axis=alt.Axis(labelAngle=0, labelOverlap=True)),
        xOffset="주체:N",
        y=alt.Y("억:Q", title="순매수(억)"),
        color=alt.Color("주체:N", scale=alt.Scale(domain=["외국인", "기관"], range=["#5B47F5", "#F2B134"]),
                        legend=alt.Legend(orient="top", title=None)),
        tooltip=[alt.Tooltip("date:T", title="날짜", format="%m/%d"), "주체:N", alt.Tooltip("억:Q", format=",.0f")])
    layers = [bars]
    if low_date is not None and low_date >= pd.to_datetime(d["date"]).min():
        after = [x for x, dt in zip(d["day"], pd.to_datetime(d["date"])) if dt >= low_date]
        if after:
            layers.append(alt.Chart(pd.DataFrame({"day": [after[0]]})).mark_rule(color="#C0262E", strokeDash=[4, 3], strokeWidth=2)
                          .encode(x=alt.X("day:O", sort=order)))
    st.altair_chart(alt.layer(*layers).properties(height=200, width="container"))


def _rec_scatter(sec: pd.DataFrame, idx_fall: float | None):
    d = sec.copy()
    d["lab"] = ""
    d.loc[d.index[:6], "lab"] = d["sector"].head(6)
    kinds = ["🌱 덜 빠지고 먼저 오름", "🚀 많이 빠졌지만 빨리 회복", "🛡️ 버텼지만 회복은 느림", "🥀 많이 빠지고 회복도 느림"]
    base = alt.Chart(d).encode(
        x=alt.X("fall:Q", title="하락 구간 등락(%) → 오른쪽일수록 덜 빠짐", scale=alt.Scale(zero=False)),
        y=alt.Y("excess:Q", title="저점 이후 지수 대비(%p) ↑ 빨리 회복", scale=alt.Scale(zero=False)))
    pts = base.mark_circle(opacity=0.8, stroke="#fff", strokeWidth=1).encode(
        size=alt.Size("n:Q", legend=None, scale=alt.Scale(range=[60, 600])),
        color=alt.Color("kind:N", scale=alt.Scale(domain=kinds, range=["#1B8A4B", "#D6333B", "#7FA7C9", "#B8C2C9"]),
                        legend=alt.Legend(orient="top", title=None, columns=2)),
        tooltip=[alt.Tooltip("sector:N", title="섹터"), alt.Tooltip("score:Q", title="새싹 점수", format=".0f"),
                 alt.Tooltip("fall:Q", title="하락 구간(%)", format="+.1f"), alt.Tooltip("reb:Q", title="저점 이후(%)", format="+.1f"),
                 alt.Tooltip("excess:Q", title="지수 대비(%p)", format="+.1f"), alt.Tooltip("n:Q", title="종목 수"),
                 alt.Tooltip("top:N", title="먼저 오른 종목")])
    txt = base.mark_text(dy=-11, fontSize=11, fontWeight=600, color="#374151").encode(text="lab:N")
    rules = [alt.Chart(pd.DataFrame({"y": [0]})).mark_rule(color="#9CA3AF", strokeDash=[3, 3]).encode(y="y:Q")]
    if idx_fall is not None:
        rules.append(alt.Chart(pd.DataFrame({"x": [idx_fall]})).mark_rule(color="#9CA3AF", strokeDash=[3, 3]).encode(x="x:Q"))
    st.altair_chart(alt.layer(*rules, pts, txt).properties(height=420, width="container"))


def render_recovery(df: pd.DataFrame, histories: dict, trends):
    _sec_h("🌱 회복 리더", "물살이 빠진 자리에서 가장 먼저 싹트는 섹터·종목")
    c1, c2, c3 = st.columns([1, 1.4, 1])
    idx_name = c1.segmented_control("기준 지수", list(data.MARKETS), default="코스피", required=True,
                                    key="rec_idx", width="stretch") or "코스피"
    lb_lab = c2.segmented_control("저점 찾는 기간", list(recovery.LOOKBACKS), default="60거래일", required=True,
                                  key="rec_lb", width="stretch") or "60거래일"
    by_lab = c3.segmented_control("묶는 기준", ["세부 분류", "산업"], default="세부 분류", required=True,
                                  key="rec_by", width="stretch") or "세부 분류"
    sym = data.MARKETS[idx_name]
    idx_df = load_indexes().get(sym, (data.empty_frame(), None))[0]
    ph = recovery.market_phase(idx_df, recovery.LOOKBACKS[lb_lab])
    if ph is None:
        st.info("지수 일봉을 아직 못 받았어요. 잠시 뒤 다시 열어 주세요.")
        return

    # ① 시장 국면
    st.markdown(f'<div style="border-left:5px solid {ph["color"]};background:#FAFAFD;border-radius:10px;padding:10px 14px;'
                f'margin:4px 0 10px"><b style="font-size:18px;color:{ph["color"]}">{ph["label"]}</b>'
                f'<span style="color:#6B7280;margin-left:10px">{idx_name} 기준</span>'
                f'<div style="margin-top:4px;color:#374151">{html.escape(ph["advice"])}</div></div>', unsafe_allow_html=True)
    m1, m2, m3, m4 = st.columns(4)
    _rmet(m1, "하락 구간 낙폭", f"{ph['dd']:+.1f}%", f"{ph['high_date']:%m/%d} → {ph['low_date']:%m/%d}")
    _rmet(m2, "저점 이후 반등", f"{ph['reb']:+.1f}%", f"저점 {ph['since']}거래일 전")
    _rmet(m3, "하락분 회복률", f"{ph['recov']:.0f}%" if ph["recov"] is not None else "-",
              f"고점까지 {-ph['now_vs_high']:.1f}% 남음" if ph["now_vs_high"] < 0 else "전고점 회복")
    _rmet(m4, "이동평균선", ("20일선 위" if ph["above20"] else "20일선 아래"),
              ("60일선 위" if ph["above60"] else "60일선 아래") if ph["above60"] is not None else None)
    _rec_idx_chart(ph)

    # ② 시장 수급: 외국인이 돌아오는가
    _sec_h("🧲 수급이 돌아오는가", f"{idx_name} 시장 전체 외국인·기관 순매수(억원) · 빨간 점선 = 지수 저점")
    fl = recovery.market_flow((load_flows() or {}).get(idx_name), ph["low_date"])
    if fl is None:
        st.info("시장 투자자별 순매수를 아직 못 받았어요.")
    else:
        f1, f2, f3, f4 = st.columns(4)
        _rmet(f1, "외국인 최근 5일", f"{fl['외국인5']:+,.0f}억",
                  f"그 전 5일 {fl['외국인5_prev']:+,.0f}억" if fl.get("외국인5_prev") is not None else None)
        _rmet(f2, "기관 최근 5일", f"{fl['기관5']:+,.0f}억",
                  f"그 전 5일 {fl['기관5_prev']:+,.0f}억" if fl.get("기관5_prev") is not None else None)
        sd = fl.get("외국인_since_days", 0)
        _rmet(f3, "저점 이후 외국인+기관", f"{fl.get('외국인_since', 0) + fl.get('기관_since', 0):+,.0f}억",
                  f"{sd}거래일" + (" (최근 30일분)" if fl.get("since_partial") else ""))
        fs, is_ = fl["외국인_streak"], fl["기관_streak"]
        _rmet(f4, "연속 순매수", f"외국인 {fs:+d}일", f"기관 {is_:+d}일",
                  help="+는 연속 순매수, −는 연속 순매도 일수")
        sig = []
        if fl["foreign_back"]:
            sig.append("🟢 외국인이 돌아오는 신호(3일 연속 순매수 또는 5일 합 순매도→순매수 전환)")
        if fl["inst_back"]:
            sig.append("🟢 기관 순매수 전환")
        if not sig:
            sig.append("⚪ 아직 외국인·기관이 뚜렷하게 돌아오지 않았어요")
        st.caption(" · ".join(sig))
        _rec_flow_chart(fl["daily"], ph["low_date"])

    # ③ 섹터: 누가 먼저 싹트나
    kr = df[df["code"].map(data.is_kr) & df["price"].notna()]
    idx_reb = recovery.index_ret(idx_df, ph["low_date"])
    idx_fall = ph["dd"]
    sdf = tab_memo("rec_stock", (str(ph["high_date"]), str(ph["low_date"]), idx_reb, len(kr), len(trends or {})),
                   lambda: recovery.stock_recovery(kr, data._closes_frame(kr, histories, kr["code"]), trends,
                                                   ph["high_date"], ph["low_date"], idx_reb))
    if sdf.empty:
        st.info("종목 일봉이 아직 부족해요. 잠시 뒤 다시 열어 주세요.")
        return
    by = "group" if by_lab == "세부 분류" else "sector"
    sec = tab_memo("rec_sec", (id(sdf), len(sdf), by, idx_fall), lambda: recovery.sector_recovery(sdf, by, min_n=2, idx_fall=idx_fall))
    _sec_h("🌿 먼저 싹트는 섹터",
           f"같은 날짜 기준 · 하락 구간 {ph['high_date']:%m/%d}→{ph['low_date']:%m/%d}, 회복 구간 {ph['low_date']:%m/%d}→오늘 · "
           f"{idx_name} 저점 이후 {idx_reb:+.1f}%" if idx_reb is not None else "")
    if trends is None:
        st.caption("⏳ 종목별 외국인·기관 수급을 받는 중이에요(처음 1~2분). 받기 전엔 수급 점수는 중간값으로 계산해요.")
    if sec.empty:
        st.info("섹터로 묶을 종목이 부족해요.")
    else:
        lead = sec.iloc[0]
        k1, k2, k3, k4 = st.columns(4)
        _rmet(k1, "새싹 점수 1위", lead["sector"], f"점수 {lead['score']:.0f}")
        n_g = int((sec["kind"] == "🌱 덜 빠지고 먼저 오름").sum())
        _rmet(k2, "덜 빠지고 먼저 오른 섹터", f"{n_g}개", f"전체 {len(sec)}개 중")
        _rmet(k3, "저점 이후 신고가 종목", f"{int(sdf['nh'].sum())}개", "직전 250일 최고 종가 돌파")
        _rmet(k4, "지수보다 빨리 오른 종목", f"{(sdf['excess'] > 0).mean() * 100:.0f}%", f"{len(sdf)}종목 중")
        _rec_scatter(sec, idx_fall)
        st.caption("오른쪽 위 칸 = 지수보다 덜 빠지고 저점 이후 지수보다 빨리 오른 섹터(가장 먼저 싹트는 곳). "
                   "세로 점선 = 지수 낙폭, 가로 점선 = 지수와 같은 반등. 원 크기 = 종목 수.")
        show_all = st.toggle("모든 섹터 보기", value=False, key="rec_all")
        v = sec if show_all else sec.head(20)
        view = pd.DataFrame({
            "섹터": v["sector"], "새싹 점수": v["score"], "유형": v["kind"],
            "하락 구간": v["fall"], "저점 이후": v["reb"], "지수 대비": v["excess"], "하락 전 대비": v["vs_hi"],
            "오른 종목": v["breadth"], "20일선 위": v["above20"], "저점 후 신고가": v["n_nh"],
            "외+기 저점 후(억)": v["fi"], "외+기 사는 종목": v.apply(lambda r: f"{r['n_buy']}/{r['fi_n']}", axis=1),
            "종목 수": v["n"], "먼저 오른 종목": v["top"],
        })
        sign = lambda x: "" if pd.isna(x) or x == 0 else f"color: {UP if x > 0 else DOWN}; font-weight: 600"  # noqa: E731
        st.dataframe(
            view.style.format({"하락 구간": "{:+.1f}%", "저점 이후": "{:+.1f}%", "지수 대비": "{:+.1f}%p", "하락 전 대비": "{:+.1f}%",
                               "오른 종목": "{:.0f}%", "20일선 위": "{:.0f}%", "외+기 저점 후(억)": _eok_num}, na_rep="-")
            .map(sign, subset=["하락 구간", "저점 이후", "지수 대비", "하락 전 대비", "외+기 저점 후(억)"]),
            hide_index=True, height=min(620, 36 * (len(view) + 1) + 4),
            column_config={"섹터": st.column_config.Column(pinned=True),
                           "새싹 점수": st.column_config.ProgressColumn("새싹 점수", min_value=0, max_value=100, format="%.0f"),
                           "하락 전 대비": st.column_config.Column(help="지수 고점 날의 가격 대비 지금. 0% 이상이면 하락분을 다 되찾은 것"),
                           "오른 종목": st.column_config.Column(help="저점 이후 오른 종목 비율(확산)")})

    # ④ 종목: 누가 먼저 일어서나
    _sec_h("🌱 먼저 일어서는 종목", "지수 대비 반등 · 저점 이후 외국인+기관 · 신고가 근접")
    c1, c2, c3 = st.columns([2, 1, 1])
    opts = ["전체"] + (sec["sector"].tolist() if not sec.empty else [])
    pick = c1.selectbox("섹터", opts, key="rec_pick", label_visibility="collapsed")
    min_cap = c2.number_input("시총 최소(억)", 0, 100000, 3000, step=500, key="rec_cap")
    only_buy = c3.toggle("외+기 순매수만", value=False, key="rec_buy")
    t = sdf if pick == "전체" else sdf[sdf[by] == pick]
    t = t[(t["cap"].isna()) | (t["cap"] >= min_cap * 1e8)]
    if only_buy:
        t = t[t["fi"] > 0]
    t = t.sort_values("score", ascending=False).head(40)
    if t.empty:
        st.info("조건에 맞는 종목이 없어요.")
    else:
        view = pd.DataFrame({
            "종목": t["name"] + t["nh"].map(lambda x: " 🌱" if x else ""), "점수": t["score"], "섹터": t[by],
            "현재가": t["price"], "오늘": t["change"], "하락 구간": t["fall"], "저점 이후": t["reb"], "지수 대비": t["excess"],
            "하락 전 대비": t["vs_hi"], "신고가까지": t["to_high"], "외+기 저점 후(억)": t["fi"],
            "외국인 연속": t["streak_f"], "기관 연속": t["streak_i"],
        })
        sign = lambda x: "" if pd.isna(x) or x == 0 else f"color: {UP if x > 0 else DOWN}; font-weight: 600"  # noqa: E731
        st.dataframe(
            view.style.format({"점수": "{:.0f}", "현재가": "{:,.0f}", "오늘": "{:+.2f}%", "하락 구간": "{:+.1f}%",
                               "저점 이후": "{:+.1f}%", "지수 대비": "{:+.1f}%p", "하락 전 대비": "{:+.1f}%", "신고가까지": "{:+.1f}%",
                               "외+기 저점 후(억)": _eok_num, "외국인 연속": "{:+d}일", "기관 연속": "{:+d}일"}, na_rep="-")
            .map(sign, subset=["오늘", "하락 구간", "저점 이후", "지수 대비", "하락 전 대비", "외+기 저점 후(억)", "외국인 연속", "기관 연속"])
            .map(_to_high_color, subset=["신고가까지"]),
            hide_index=True, height=min(760, 36 * (len(view) + 1) + 4),
            column_config={"종목": st.column_config.Column(pinned=True),
                           "점수": st.column_config.ProgressColumn("점수", min_value=0, max_value=100, format="%.0f")})
        st.caption("🌱 = 저점 이후 직전 250거래일 최고 종가를 넘은 종목(가장 먼저 고개 든 종목). "
                   "외+기 저점 후 = 지수 저점 다음 날부터 오늘까지 외국인+기관 순매수 합(종목 수급은 최근 20거래일까지만 받아요).")
    with st.expander("ℹ️ 계산 기준"):
        st.markdown(
            f"- **저점** = 최근 {lb_lab} 중 {idx_name} 최저 종가, **고점** = 그 저점 전 최고 종가. 모든 섹터·종목을 이 두 날짜로 똑같이 잘라 비교해요.\n"
            "- **국면**: 낙폭 5% 미만 = 큰 하락 없음 · 저점이 2거래일 이내이고 20일선 아래 = 물살 빠지는 중 · "
            "반등 3% 미만(또는 20일선 아래·회복률 30% 미만) = 바닥 다지기 · 회복하다 20일선 아래로 쉬면 = 숨 고르기 · "
            "회복률 50%↑ & 60일선 위 = 회복 진행 · 나머지 = 새싹 돋는 중\n"
            "- **섹터 새싹 점수** = 섹터끼리 백분위 가중 평균: 지수 대비 반등 40 · 저점 후 외+기 순매수(시총 대비) 25 · "
            "하락 전 고점 대비 지금 20 · 오른 종목 비율 15. 수익률은 시총가중. (비중은 제가 정한 값)\n"
            "- **종목 점수** = 지수 대비 반등 40 · 외+기 순매수(시총 대비) 30 · 저점 후 신고가(만점) 또는 신고가까지 가까운 정도 30\n"
            "- 회복 초기엔 낙폭이 컸던 종목이 기술적 반등으로 위에 올 수 있어요. **유형**과 **신고가까지**를 같이 보고, "
            "매수 판단은 🎯 매수 후보의 원칙으로 해요.")


# ─────────────────────────── 🧭 시나리오 ───────────────────────────
SCN_COLOR = {1: "#1B8A4B", 2: "#C27C0E", 2.5: "#A87400", 3: "#1B6FD6", 4: "#C0262E", 0: "#51616C", None: "#51616C"}


def _index_ret(hist: dict, window: str) -> dict:
    out = {}
    for name, sym in data.MARKETS.items():
        h = hist.get(sym, (data.empty_frame(), None))[0]
        if h is None or h.empty or len(h) < 3:
            out[name] = None
            continue
        c = pd.Series(h["close"].to_numpy(dtype=float), index=pd.to_datetime(h["date"]).dt.normalize())
        last = c.index[-1]
        if window == "오늘":
            base = c.iloc[-2]
        elif window == "이번 주":
            before = c[c.index < last - pd.Timedelta(days=last.weekday())]
            base = before.iloc[-1] if len(before) else c.iloc[0]
        else:
            base = c.iloc[max(0, len(c) - 1 - int(window.replace("거래일", "")))]
        out[name] = (c.iloc[-1] / base - 1) * 100
    return out


def _scn_action(sid, hold: str, a: str, b: str) -> str:
    """보유 상태에 맞춘 행동. 기본(A 보유)은 효석 메모 그대로."""
    base = data.SCN_INFO[sid][2].replace("{A}", a).replace("{B}", b)
    if hold == "A 보유":
        return base
    if hold == "없음":
        return {1: f"{a} 쪽에서 매수 후보 원칙 통과 종목만", 2: f"{b} 쪽 원칙 통과 종목부터", 2.5: f"{b} 쪽 원칙 통과 종목 일부, {a} 쪽은 관찰",
                3: f"{a}·{b} 모두 원칙 통과 종목", 4: "신규 매수 쉬기(현금)", 0: "다음 신호 대기"}[sid]
    if hold == "B 보유":
        return {1: f"{b} 보유분은 5일선·50일선 점검(시간이 필요한 구간), {a} 원칙 통과 종목 검토",
                2: f"{b} 보유 유지(유리)", 2.5: f"{b} 보유 유지, {a} 흐름 확인", 3: f"{b} 유지(유리) + {a} 원칙 통과 종목",
                4: "현금 확대", 0: "다음 신호 대기"}[sid]
    return {1: f"{a} 유지, {b} 비중 점검", 2: f"{a} 일부 줄이고 {b} 늘리기", 2.5: f"{a} 급하게 줄이지 말고 {b} 흐름 확인",
            3: "둘 다 유지(유리)", 4: "현금 확대", 0: "다음 신호 대기"}[sid]


VERDICT_COLOR = {"섹터 확장": "#1B6FD6", "로테이션 확인": "#D9822B", "기존 리더 유지": "#1B8A4B",
                 "돈이 빠지는 중": "#C0262E", "확인 불가": "#8A979F"}
ZONES = [   # (x1, x2, y1, y2 — 기준 t의 배수, 'L'=끝), 이름, 색
    ("t", "L", "t", "L", "3 둘 다 감", "#1B6FD6"),
    ("-t", "t", "t", "L", "3쪽", "#6FA3E8"),
    ("-ct", "-t", "t", "L", "2↔3", "#E3B341"),
    ("-L", "-ct", "t", "L", "2 로테이션", "#D9822B"),
    ("t", "L", "-L", "t", "1 A만 감", "#1B8A4B"),
    ("-t", "t", "-L", "t", "관망", "#B9C4CC"),
    ("-L", "-t", "-L", "t", "4 현금", "#C0262E"),
]


def _quadrant_chart(ra: float, rb: float, t: float, crash: float, a_name: str, b_name: str, trail: pd.DataFrame):
    """가로 = A 수익률, 세로 = B 수익률. 칸 색 = 시나리오, 큰 점 = 지금, 선 = 최근 5거래일 누적 궤적."""
    vals = [abs(ra), abs(rb), crash * t * 1.3]
    if not trail.empty:
        vals += [trail["a"].abs().max(), trail["b"].abs().max()]
    L = max(vals) * 1.15
    num = {"t": t, "-t": -t, "ct": crash * t, "-ct": -crash * t, "L": L, "-L": -L}
    z = pd.DataFrame([{"x1": num[a], "x2": num[b], "y1": num[c], "y2": num[d], "zone": nm.replace("A", a_name),
                       "color": col, "cx": (num[a] + num[b]) / 2, "cy": (num[c] + num[d]) / 2}
                      for a, b, c, d, nm, col in ZONES])
    sx = alt.Scale(domain=[-L, L], nice=False)
    sy = alt.Scale(domain=[-L, L], nice=False)
    rects = alt.Chart(z).mark_rect(opacity=0.16).encode(
        x=alt.X("x1:Q", scale=sx, title=f"{a_name} 수익률(%) →"), x2="x2:Q",
        y=alt.Y("y1:Q", scale=sy, title=f"{b_name} 수익률(%) →"), y2="y2:Q",
        color=alt.Color("color:N", scale=None), tooltip=[alt.Tooltip("zone:N", title="시나리오")])
    labels = alt.Chart(z).mark_text(fontSize=12, fontWeight="bold", opacity=0.7).encode(
        x="cx:Q", y="cy:Q", text="zone:N", color=alt.Color("color:N", scale=None))
    zero = alt.Chart(pd.DataFrame({"v": [0]}))
    axes = zero.mark_rule(color="#8A979F", strokeDash=[3, 3]).encode(x="v:Q") + \
        zero.mark_rule(color="#8A979F", strokeDash=[3, 3]).encode(y="v:Q")
    layers = [rects, labels, axes]
    if not trail.empty:
        tr = trail.reset_index(drop=True).assign(i=lambda d: range(len(d)))
        layers.append(alt.Chart(tr).mark_line(color="#51616C", strokeWidth=1.5, point=alt.OverlayMarkDef(size=35, color="#51616C"))
                      .encode(x="a:Q", y="b:Q", order="i:Q",
                              tooltip=[alt.Tooltip("day:N", title="날짜"), alt.Tooltip("a:Q", title=a_name, format="+.2f"),
                                       alt.Tooltip("b:Q", title=b_name, format="+.2f")]))
        layers.append(alt.Chart(tr).mark_text(dy=-9, fontSize=10, color="#51616C").encode(x="a:Q", y="b:Q", text="day:N"))
    now = pd.DataFrame({"a": [ra], "b": [rb], "t": ["지금"]})
    layers.append(alt.Chart(now).mark_point(size=420, filled=True, color="#16212B", stroke="#FFFFFF", strokeWidth=2)
                  .encode(x="a:Q", y="b:Q", tooltip=[alt.Tooltip("a:Q", title=a_name, format="+.2f"),
                                                    alt.Tooltip("b:Q", title=b_name, format="+.2f")]))
    layers.append(alt.Chart(now).mark_text(dy=-18, fontSize=13, fontWeight="bold", color="#16212B")
                  .encode(x="a:Q", y="b:Q", text="t:N"))
    st.altair_chart(alt.layer(*layers).properties(height=380, width="container"))


def _daily_bars(A: dict, B: dict, a_name: str, b_name: str):
    d = pd.DataFrame({a_name: A["daily"], b_name: B["daily"]}).dropna(how="all")
    if d.empty:
        return
    d.index = [x.strftime("%m/%d") for x in d.index]
    long = d.reset_index(names="날짜").melt("날짜", var_name="바스켓", value_name="수익률")
    c = alt.Chart(long).mark_bar(cornerRadius=2).encode(
        x=alt.X("날짜:N", title=None, axis=alt.Axis(labelAngle=0)),
        xOffset=alt.XOffset("바스켓:N", sort=[a_name, b_name]),
        y=alt.Y("수익률:Q", title="%"),
        color=alt.Color("바스켓:N", sort=[a_name, b_name], scale=alt.Scale(range=["#F2B134", "#5B47F5"]),
                        legend=alt.Legend(orient="top", title=None)),
        tooltip=["날짜:N", "바스켓:N", alt.Tooltip("수익률:Q", format="+.2f")],
    ).properties(height=200, width="container")
    st.altair_chart(c)


def _tile(ok, label: str, value: str) -> str:
    cls = "ok" if ok is True else ("no" if ok is False else "na")
    ic = "✓" if ok is True else ("✕" if ok is False else "?")
    return (f'<div class="tile {cls}"><span class="t-ic">{ic}</span><div class="t-lb">{html.escape(label)}</div>'
            f'<div class="t-v">{html.escape(value)}</div></div>')


def render_money_confirm(df: pd.DataFrame, a_groups, b_groups, a_name: str, b_name: str, price_sid):
    c = data.rotation_confirm(df, a_groups, b_groups)
    title, _mean, act = c["verdict"]
    col = VERDICT_COLOR.get(title, "#8A979F")
    price_name = data.SCN_INFO[price_sid][0].replace("{A}", a_name).replace("{B}", b_name) if price_sid is not None else "-"
    price_map = {1: "기존 리더 유지", 2: "로테이션 확인", 2.5: "로테이션 확인", 3: "섹터 확장", 4: "돈이 빠지는 중"}
    mismatch = price_sid in price_map and price_map[price_sid] != title and title != "확인 불가"
    st.markdown(
        f'<div class="verdict" style="--vc:{col}"><div class="v-top"><span class="v-lab">돈의 방향</span>'
        f'<span class="v-price">가격 기준 {html.escape(price_name)}{" · ⚠ 돈과 다름" if mismatch else ""}</span></div>'
        f'<div class="v-title">{html.escape(title)}</div><div class="v-act">{html.escape(act.split(" · ")[0])}</div></div>',
        unsafe_allow_html=True)
    B, A = c["B"], c["A"]
    bp, bn = c["b_share"]
    b_tiles = [
        _tile(c["b_checks"][0][1], "거래대금", "-" if B["tv_ratio"] is None else f"{B['tv_ratio']:.2f}배"),
        _tile(c["b_checks"][1][1], "거래대금 비중", "-" if bn is None else f"{bp * 100:.1f}→{bn * 100:.1f}%"),
        _tile(c["b_checks"][2][1], "신규 돌파", f"{B['n_break']}개"),
        _tile(c["b_checks"][3][1], "RS 동반 상승", "-" if B["rs_up"] is None else f"{B['rs_up'] * 100:.0f}%"),
    ]
    n_def = len(c["defense"])
    a_tiles = [
        _tile(c["a_checks"][1][1], "리더 방어", f"{sum(x['ok'] for x in c['defense'])}/{n_def}" if n_def else "-"),
        _tile(c["a_checks"][0][1], "RS(1M) 중앙값", "-" if A["rs1m_med"] is None else f"{A['rs1m_med']:.0f}"),
    ]
    chips = []
    for x in c["defense"]:
        v20 = "" if x["vs20"] is None else f" {x['vs20']:+.0f}%"
        chips.append(f'<span class="lc {"ok" if x["ok"] else "no"}">{html.escape(x["name"])}{v20}</span>')
    st.markdown(
        f'<div class="tiles-wrap"><div><div class="tiles-h">{html.escape(b_name)} · 돈을 받아가나 <b>{c["b_ok"]}/4</b></div>'
        f'<div class="tiles">{"".join(b_tiles)}</div></div>'
        f'<div><div class="tiles-h">{html.escape(a_name)} · 리더가 버티나 <small>(20일선 대비)</small></div>'
        f'<div class="tiles t2">{"".join(a_tiles)}</div>'
        f'<div class="lead-chips">{"".join(chips)}</div></div></div>', unsafe_allow_html=True)


def render_money_radar(df: pd.DataFrame, leaders: set):
    st.markdown("#### 📡 섹터 간 돈의 이동")
    r, sm = tab_memo("money_radar", (recent_days, len(leaders)), lambda: data.sector_money_radar(df, leaders, {"fresh_days": recent_days}))
    if r.empty:
        st.caption("거래대금 데이터가 아직 부족해요.")
        return
    allr = sm["all_tv_ratio"]
    flow_line = (f'<span class="mv out">{html.escape(", ".join(sm["losers"]) or "—")}</span>'
                 f'<span class="mv-arrow">→</span>'
                 f'<span class="mv in">{html.escape(", ".join(sm["gainers"]) or "받는 쪽 없음")}</span>')
    total = "" if allr is None else (f'<span class="mv-total">보드 전체 거래대금 {allr:.2f}배 '
                                     f'{"▲ 새 돈" if allr >= 1.1 else ("▼ 이탈" if allr <= 0.9 else "· 비슷")}</span>')
    st.markdown(f'<div class="mv-row">{flow_line}{total}</div>', unsafe_allow_html=True)
    kind = r["state"].map(lambda x: "돈 들어옴" if x in ("💰 돈 들어오는 중", "🔥 리더 강화") else
                          ("돈 빠짐" if x in ("🧊 돈 빠지는 중", "📉 리더 약화(돈 빠짐)") else
                           ("주도 유지" if x == "👑 리더 유지" else "변화 없음")))
    d = r.assign(kind=kind, rsu=r["rs_up"].fillna(0) * 100,
                 label=r.apply(lambda x: ("👑 " if x["leading"] else "") + x["group"], axis=1))
    dom = ["돈 들어옴", "돈 빠짐", "주도 유지", "변화 없음"]
    base = alt.Chart(d).encode(
        x=alt.X("share_chg:Q", title="거래대금 비중 변화(%p) →"),
        y=alt.Y("rsu:Q", title="RS 동반 상승(%) →", scale=alt.Scale(domain=[0, 100])))
    pts = base.mark_circle(opacity=0.8, stroke="#FFFFFF", strokeWidth=1).encode(
        size=alt.Size("share_now:Q", legend=None, scale=alt.Scale(range=[40, 900])),
        color=alt.Color("kind:N", scale=alt.Scale(domain=dom, range=["#D6333B", "#1F66C9", "#F2B134", "#C9D2D8"]),
                        legend=alt.Legend(orient="top", title=None)),
        tooltip=[alt.Tooltip("group:N", title="섹터"), alt.Tooltip("state:N", title="상태"),
                 alt.Tooltip("share_prev:Q", title="이전 비중%", format=".2f"),
                 alt.Tooltip("share_now:Q", title="최근 비중%", format=".2f"),
                 alt.Tooltip("n_break:Q", title="신규 돌파"), alt.Tooltip("rsu:Q", title="RS 동반%", format=".0f")])
    txt = base.transform_filter(alt.datum.kind != "변화 없음").mark_text(dy=-12, fontSize=11, fontWeight="bold") \
        .encode(text="label:N", color=alt.Color("kind:N", scale=alt.Scale(domain=dom, range=["#B0242B", "#1A56A8", "#A87400", "#8A979F"]),
                                               legend=None))
    rules = alt.Chart(pd.DataFrame({"x": [0]})).mark_rule(color="#8A979F", strokeDash=[3, 3]).encode(x="x:Q") + \
        alt.Chart(pd.DataFrame({"y": [50]})).mark_rule(color="#8A979F", strokeDash=[3, 3]).encode(y="y:Q")
    st.altair_chart((rules + pts + txt).properties(height=380, width="container"))
    with st.expander("섹터별 숫자 보기"):
        view = pd.DataFrame({"상태": r["state"], "섹터": r["group"],
                             "비중": r.apply(lambda x: f"{x['share_prev']:.1f}→{x['share_now']:.1f}%", axis=1),
                             "변화(%p)": r["share_chg"], "거래대금": r["tv_ratio"], "신규 돌파": r["n_break"],
                             "RS 동반": r["rs_up"]})
        st.dataframe(view.style.format({"변화(%p)": "{:+.2f}", "거래대금": "{:.2f}배", "RS 동반": "{:.0%}"}, na_rep="-")
                     .map(lambda x: "" if pd.isna(x) or x == 0 else f"color: {UP if x > 0 else DOWN}", subset=["변화(%p)"]),
                     hide_index=True, column_config={"섹터": st.column_config.Column(pinned=True)})


def _mini_list(rows: list[str]) -> None:
    st.markdown('<div class="mini">' + "".join(rows) + "</div>", unsafe_allow_html=True)


def _mini_row(name: str, right: str, sub: str) -> str:
    return (f'<div class="mini-row"><div><b>{html.escape(name)}</b><small>{sub}</small></div>'
            f'<span>{right}</span></div>')


def render_scenario(df: pd.DataFrame, histories: dict, trends, leaders: set, fins=None):
    groups_all = sorted(df["group"].dropna().unique().tolist())
    pr0 = data.SCENARIO_PRESETS["반도체 후공정 vs 전공정"]
    with st.expander("⚙️ 바스켓 · 기간 · 기준", expanded=False):
        preset = st.selectbox("프리셋", list(data.SCENARIO_PRESETS), key="scn_preset")
        pr = data.SCENARIO_PRESETS[preset]
        c1, c2 = st.columns(2)
        a_name = c1.text_input("A (지금 들고 있는/주도 쪽)", pr["a_name"], key="scn_an")
        b_name = c2.text_input("B (다음 후보 쪽)", pr["b_name"], key="scn_bn")
        a_groups = c1.multiselect("A 분류", groups_all, [g for g in pr["a_groups"] if g in groups_all], key="scn_ag")
        b_groups = c2.multiselect("B 분류", groups_all, [g for g in pr["b_groups"] if g in groups_all], key="scn_bg")
        c3, c4, c5, c6 = st.columns(4)
        window = c3.selectbox("기간", list(data.SCN_WINDOWS), index=1, key="scn_win")
        t = c4.number_input("간다/빠진다 기준(%)", 0.3, 15.0, data.SCN_WINDOWS[window], step=0.5, key=f"scn_t_{window}")
        crash = c5.number_input("과하게 빠짐(기준 ×)", 1.5, 5.0, 2.5, step=0.5, key="scn_crash")
        hold = c6.selectbox("지금 보유", ["A 보유", "B 보유", "둘 다", "없음"], key="scn_hold")
        st.caption(f"칸 = 시나리오 · 큰 점 = {window} 수익률(시총가중) · 선 = 최근 5거래일 누적 궤적. "
                   f"±{t:g}% 넘으면 간다/빠진다, A가 −{crash * t:g}% 아래면 과하게 빠짐. 행동은 돈의 방향 판정을 따라요.")
    if not a_groups or not b_groups:
        st.info("A·B 분류를 하나 이상씩 골라 주세요.")
        return
    A = data.basket_stats(df, histories, a_groups, window, trends)
    B = data.basket_stats(df, histories, b_groups, window, trends)
    cls = data.classify_scenario(A["ret_cap"], B["ret_cap"], t, crash)
    if cls["id"] is None:
        st.warning("바스켓 가격 데이터가 부족해요.")
        return

    render_money_confirm(df, a_groups, b_groups, a_name, b_name, cls["id"])

    idx = _index_ret(load_indexes(), window)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric(a_name, _pct_txt(A["ret_cap"]), f"상승 {A['breadth'] or 0:.0f}%", delta_color="off")
    m2.metric(b_name, _pct_txt(B["ret_cap"]), f"상승 {B['breadth'] or 0:.0f}%", delta_color="off")
    m3.metric("코스피", _pct_txt(idx.get("코스피")))
    m4.metric("코스닥", _pct_txt(idx.get("코스닥")))

    ca, cb = st.columns([1.35, 1])
    with ca:
        a_d, b_d = A["daily"], B["daily"]
        days = [d for d in a_d.index if d in b_d.index]
        trail = pd.DataFrame({"day": [d.strftime("%m/%d") for d in days],
                              "a": ((1 + a_d.loc[days] / 100).cumprod() - 1).values * 100,
                              "b": ((1 + b_d.loc[days] / 100).cumprod() - 1).values * 100}) if days else pd.DataFrame()
        _quadrant_chart(A["ret_cap"], B["ret_cap"], t, crash, a_name, b_name, trail)
    with cb:
        st.markdown("**하루씩**")
        _daily_bars(A, B, a_name, b_name)
        paths = [p_ for p_ in data.scenario_paths(A["ret_cap"], B["ret_cap"], t, crash) if p_["dist"] > 1e-6][:2]
        if paths:
            st.markdown("**다음으로 가까운 시나리오**")
            rows = []
            for p_ in paths:
                nm = data.SCN_INFO[p_["id"]][0].replace("{A}", a_name).replace("{B}", b_name)
                mv = " · ".join(f"{lab} {x:+.1f}%p" for lab, x in ((a_name, p_["move_a"]), (b_name, p_["move_b"])) if abs(x) > 1e-6)
                rows.append(_mini_row(nm, "", mv))
            _mini_list(rows)

    m = data.momentum_engine(df, trends, fresh_days=recent_days, fins=fins, require_op=fins is not None)
    cA, cB = st.columns(2)
    with cA:
        st.markdown(f"**{a_name} 대장 · 끌고 가기**")
        rows = []
        for r in data.sector_leaders(df, a_groups).itertuples():
            g = r.ma5_vs_50
            sig = "-" if pd.isna(g) else ("🔴 정리" if g <= 0 else ("🟡 근접" if g < 3 else "🟢 보유"))
            rows.append(_mini_row(r.name, sig, f"{html.escape(r.group)} · {_bo_full(r)}"))
        if rows:
            _mini_list(rows)
        else:
            st.caption("대장주 없음")
    with cB:
        st.markdown(f"**{b_name} 담을 후보**")
        if fins is None:
            st.caption("영업이익 확인 중…")
        else:
            rows = []
            for r in m[m["group"].isin(b_groups)].sort_values("mom", ascending=False).head(5).itertuples():
                th = "-" if pd.isna(r.to_high) else f"{r.to_high:+.1f}%"
                rows.append(_mini_row(r.name + (" 👑" if (r.lead_rank == 1 and r.lead_ok) else ""),
                                      f"신고가까지 {th}", f"{_bo_full(r)} · {r.op_txt}"))
            if rows:
                _mini_list(rows)
            else:
                st.caption("조건에 맞는 종목 없음")
    st.divider()
    render_money_radar(df, leaders)


def _hold_text(r) -> str:
    """원칙: 3R 절반 익절 뒤 나머지는 일봉 5일선이 50일선에 닿으면 정리. 그 전까지 끌고 간다."""
    g = r.get("ma5_vs_50")
    if g is None or pd.isna(g):
        return "-"
    if g <= 0:
        return f"🔴 5일선이 50일선 닿음({g:+.1f}%) — 나머지 정리 신호"
    if g < 3:
        return f"🟡 5일선이 50일선 +{g:.1f}% — 가까워짐"
    return f"🟢 끌고 가기(5일선 50일선 +{g:.1f}%)"


def _hold_short(r) -> str:
    g = r.get("ma5_vs_50")
    if g is None or pd.isna(g):
        return "-"
    return f"🔴 정리 신호 {g:+.1f}%" if g <= 0 else (f"🟡 근접 {g:+.1f}%" if g < 3 else f"🟢 보유 {g:+.1f}%")


def render_leaders(df: pd.DataFrame, leaders: set):
    """주도섹터마다 대장주 1위와 끌고 가기 점검(5일선 vs 50일선)."""
    if not leaders:
        return
    lead = data.sector_leaders(df, leaders)
    if lead.empty:
        return
    _sec_h("👑 주도섹터 대장주 · 끌고 가기", "5일선이 50일선에 닿으면 나머지 정리")
    view = pd.DataFrame({
        "대장주": lead["name"], "섹터": lead["group"], "현재가": lead["price"], "등락률": lead["change"],
        "신고가까지": lead["to_high"], "돌파": lead.apply(_bo_full, axis=1), "RS": lead["rs"],
        "끌고 가기": lead.apply(_hold_short, axis=1),
    })
    st.dataframe(
        view.style.format({"현재가": "{:,.0f}", "등락률": "{:+.2f}%", "신고가까지": "{:+.1f}%", "RS": "{:.0f}"}, na_rep="-")
        .map(lambda v: "" if pd.isna(v) or v == 0 else f"color: {UP if v > 0 else DOWN}", subset=["등락률"])
        .map(_bo_color, subset=["돌파"]).map(_to_high_color, subset=["신고가까지"]),
        hide_index=True, height=min(360, 36 * (len(view) + 1) + 4),
        column_config={"대장주": st.column_config.Column(pinned=True), "돌파": st.column_config.Column(help=BO_FULL_HELP)},
    )


PB_TIER = {"지금 타점": ("#1B8A4B", "✅"), "반등 대기": ("#A87400", "⏳"), "손익비 2~3": ("#51616C", "△"),
           "시장 대기": ("#C0262E", "⛔")}


def _pb_fig(code: str, quote: dict | None, r: dict):
    """눌림 후보 일봉 6개월 + 20·50일선 + 지지·손절·전고점·3R 선."""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    bars = load_chart(code, "일봉")
    if bars is None or bars.empty:
        return None
    b = data.chart_with_live(bars, quote, "일봉").copy().reset_index(drop=True)
    for k in (20, 50):
        b[f"ma{k}"] = b["close"].rolling(k).mean()
    b = b.tail(125)
    x = pd.to_datetime(b["date"]).dt.strftime("%Y-%m-%d")
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.03, row_heights=[0.78, 0.22])
    fig.add_trace(go.Candlestick(x=x, open=b["open"], high=b["high"], low=b["low"], close=b["close"], name="일봉",
                                 increasing=dict(line=dict(color=UP), fillcolor=UP),
                                 decreasing=dict(line=dict(color=DOWN), fillcolor=DOWN), showlegend=False), 1, 1)
    for k, col in ((20, "#F59E0B"), (50, "#16A34A")):
        fig.add_trace(go.Scatter(x=x, y=b[f"ma{k}"], mode="lines", line=dict(width=1.4, color=col), name=f"{k}일선"), 1, 1)
    vc = [UP if c_ >= o_ else DOWN for c_, o_ in zip(b["close"], b["open"])]
    fig.add_trace(go.Bar(x=x, y=b["volume"], marker_color=vc, opacity=.45, showlegend=False, name="거래량"), 2, 1)
    for y, lab, col, dash in ((r["pb_hi"], "전고점(1차 목표)", "#0F7B45", "dash"), (r["pb_t3"], "3R", "#7C3AED", "dot"),
                              (r["pb_sup"], f"지지 · {r['pb_support']}", "#64748B", "dot"),
                              (r["pb_stop"], "손절", "#DC2626", "dash")):
        fig.add_hline(y=y, line=dict(color=col, width=1.2, dash=dash), row=1, col=1,
                      annotation_text=f"{lab} {y:,.0f}", annotation_position="top right" if lab == "3R" else "top left",
                      annotation_font=dict(size=11, color=col))
    fig.update_layout(height=460, margin=dict(l=8, r=8, t=10, b=8), xaxis_rangeslider_visible=False,
                      legend=dict(orientation="h", y=1.02, x=1, xanchor="right"), dragmode="pan")
    fig.update_xaxes(type="category", nticks=8)
    try:
        fig = theme.style_fig(fig)
    except Exception:
        pass
    return fig


PB_SIM_STARTS = {"하반기 첫날(7/1)": (7, 1), "올해 첫 거래일(1/2)": (1, 2), "4월 1일": (4, 1), "직접 고르기": None}
_PB_SIM_MEMO: dict = _memo_store().setdefault("pb_sim", {})      # (속도) 새로고침해도 남는 기억


def _pb_sim_opts() -> dict:
    ss, y = st.session_state, data.now_kst().year
    pick = ss.get("pbs_start", "하반기 첫날(7/1)")
    md = PB_SIM_STARTS.get(pick)
    start = date(y, *md) if md else ss.get("pbs_date", date(y, 7, 1))
    if start > data.now_kst().date():          # 1~6월엔 '올해 7/1'이 미래라 모의 매매가 멈췄어요 → 작년 같은 날
        start = date(start.year - 1, start.month, start.day)
    return {"start": start, "seed": int(ss.get("pbs_seed", 10_000_000)), "risk": float(ss.get("pbs_risk", 1.5)),
            "max_pos": int(ss.get("pbs_max", 8)), "rr": float(ss.get("pbs_rr", 3.0)),
            "narr_only": bool(ss.get("pbs_narr", True)), "mkt": bool(ss.get("pbs_mkt", True))}


def _pb_sim_run(df, histories, quotes, p, fins_all):
    """눌림 타점 원칙대로 시작일부터 하루씩 사고판 1천만 원 모의 계좌."""
    if not fins_all:
        return None, "실적(영업이익) 자료를 받는 중이에요. 영업이익이 늘어난 종목만 사기 때문에 잠시 뒤 계좌가 계산돼요."
    o = _pb_sim_opts()
    story = {x["code"]: x for x in STOCKS}
    meta = {}
    for code in df.loc[df["code"].map(data.is_kr), "code"].unique():
        if o["narr_only"] and code not in story:
            continue
        g = data.op_growth(fins_all.get(code))
        if g.get("op_up") is not True:
            continue
        x = story.get(code) or {}
        meta[code] = {"op_txt": g["op_txt"], "op_g": g.get("op_g"),
                      "narr": " · ".join(t for t in [x.get("group"), x.get("desc")] if t) or "공부 자료 밖 종목"}
    if not meta:
        return None, "조건(영업이익 증가 + 공부 자료 종목)을 통과한 종목이 아직 없어요."
    now = data.now_kst()
    pk = tuple(sorted((k, v) for k, v in p.items() if isinstance(v, (int, float))))
    key = (now.date(), now.hour * 12 + now.minute // 5, len(histories), len(meta), tuple(sorted(o.items())), pk)
    ih = load_indexes()
    idx = {sym: (ih.get(sym) or (None,))[0] for sym in data.MARKETS.values()}
    res, _old = bg_sim(_PB_SIM_MEMO, key, (tuple(sorted(o.items())), pk),
                       lambda: data.pb_sim(df, histories, quotes, o["start"], meta, idx, p,
                                           {"seed": o["seed"], "risk_pct": o["risk"], "max_pos": o["max_pos"],
                                            "rr_min": o["rr"], "market_filter": o["mkt"]}),
                       "1천만 원 모의 계좌로 시작일부터 하루씩 눌림 타점을 매매해 보는 중…")
    return (res, None) if res.get("ok") else (None, "시작일 이후 일봉이 부족해요.")


def _won_c(v):
    return "" if v is None or pd.isna(v) else f"color:{UP if v > 0 else DOWN if v < 0 else '#26343E'}"


def _pb_sim_view(sim: dict | None, msg: str | None):
    o = _pb_sim_opts()
    with st.expander("⚙️ 모의 계좌 설정", expanded=False):
        c1, c2, c3, c4, c5 = st.columns(5)
        pick = c1.selectbox("시작일", list(PB_SIM_STARTS), key="pbs_start")
        if PB_SIM_STARTS[pick] is None:
            c1.date_input("직접 고른 시작일", value=o["start"], min_value=date(data.now_kst().year - 1, 1, 2),
                          max_value=data.now_kst().date(), key="pbs_date")
        c2.number_input("시드(원)", 1_000_000, 1_000_000_000, 10_000_000, 1_000_000, key="pbs_seed")
        c3.number_input("1회 위험(계좌 %)", 0.5, 3.0, 1.5, 0.5, key="pbs_risk", help="내 원칙 1.5%")
        c4.number_input("동시 보유 최대", 3, 15, 8, 1, key="pbs_max", help="내 원칙 최대 8종목")
        c5.number_input("진입 손익비 최소", 2.0, 6.0, 3.0, 0.5, key="pbs_rr", help="전고점까지 손익비. 3 = 3R 원칙")
        c6, c7 = st.columns(2)
        c6.toggle("공부 자료·리포트 종목만", value=True, key="pbs_narr",
                  help="끄면 영업이익이 늘어난 보드 전 종목에서 골라요.")
        c7.toggle("시장 60일선 아래면 신규 매수 쉬기", value=True, key="pbs_mkt", help="원칙: 코스피·코스닥 60일선 이하면 쉼")
        st.caption("눌림 판정 기준(RS·눌림 폭·지지선 거리·거래대금·시총)은 위 ⚙️ 기준 칸 값을 그대로 써요.")
    if not sim:
        st.info(msg or "계산할 수 있는 종목이 없어요.")
        return
    if sim.get("_calc_at"):
        st.caption(f"🕒 {sim['_calc_at']} 기준 실제 일봉·시세로 계산 · 새 계산은 뒤에서 해서 다음에 열 때 바뀌어요(5분마다)")
    col = UP if sim["pnl"] > 0 else DOWN if sim["pnl"] < 0 else "#26343E"
    kr = sim.get("kospi_ret")
    k = st.columns(4)
    k[0].markdown(f'<div class="pf-k">평가금액</div><div class="pf-v">{sim["equity"]:,.0f}원</div>'
                  f'<div class="pf-s">시드 <b>{sim["seed"]:,.0f}원</b> · {sim["start"]:%Y.%m.%d}~{sim["end"]:%m.%d}</div>',
                  unsafe_allow_html=True)
    k[1].markdown(f'<div class="pf-k">수익금 · 수익률</div><div class="pf-v" style="color:{col}">{sim["pnl"]:+,.0f}원</div>'
                  f'<div class="pf-s">수익률 <b style="color:{col}">{sim["ret"]:+.2f}%</b>'
                  + (f' · 같은 기간 코스피 <b>{kr:+.2f}%</b>' if kr is not None else "") + "</div>", unsafe_allow_html=True)
    wr = f'{sim["wins"] / sim["closed"] * 100:.0f}%' if sim["closed"] else "-"
    ar = f'{sim["avg_r"]:+.2f}R' if sim.get("avg_r") is not None else "-"
    k[2].markdown(f'<div class="pf-k">승률 · 평균 R</div><div class="pf-v">{wr}</div>'
                  f'<div class="pf-s">끝난 매매 <b>{sim["closed"]}건</b> · 평균 <b>{ar}</b> · '
                  f'손익비(PF) <b>{sim["pf"]:.2f}</b></div>' if sim.get("pf") else
                  f'<div class="pf-k">승률 · 평균 R</div><div class="pf-v">{wr}</div>'
                  f'<div class="pf-s">끝난 매매 <b>{sim["closed"]}건</b> · 평균 <b>{ar}</b></div>', unsafe_allow_html=True)
    stock_v = sim["equity"] - sim["cash"]
    k[3].markdown(f'<div class="pf-k">실현손익 · 최대 낙폭</div><div class="pf-v">{sim["realized"]:+,.0f}원</div>'
                  f'<div class="pf-s">MDD <b>{sim["mdd"]:.1f}%</b> · 주식 {stock_v / sim["equity"] * 100:.0f}% · '
                  f'현금 {sim["cash"]:,.0f}원</div>', unsafe_allow_html=True)
    if sim.get("market_known") and sim.get("market_off_days"):
        st.caption(f"⛔ 기간 중 {sim['market_off_days']}거래일은 코스피·코스닥 중 60일선 아래가 있어 신규 매수를 쉬었어요(보유 종목 관리는 계속).")

    cv = sim["curve"]
    long = [cv.assign(구분="눌림 모의 계좌", 값=cv["equity"])]
    if "kospi" in cv:
        long.append(cv.assign(구분="코스피(같은 돈)", 값=cv["kospi"]))
    long = pd.concat(long).rename(columns={"date": "날짜"})
    ch = (alt.Chart(long).mark_line(interpolate="monotone").encode(
        x=alt.X("날짜:T", title=None, axis=alt.Axis(format="%m.%d", labelAngle=0, grid=False)),
        y=alt.Y("값:Q", title="원", scale=alt.Scale(zero=False), axis=alt.Axis(format="~s")),
        color=alt.Color("구분:N", scale=alt.Scale(domain=["눌림 모의 계좌", "코스피(같은 돈)"], range=["#5B47F5", "#B9B4D8"]),
                        legend=alt.Legend(orient="top", title=None)),
        tooltip=[alt.Tooltip("날짜:T", format="%Y-%m-%d"), "구분:N", alt.Tooltip("값:Q", format=",.0f")])
        .properties(height=260, width="container"))
    st.altair_chart(ch)

    t1, t2, t3 = st.tabs([f"📒 매매 일지 {len(sim['journal'])}", f"🧾 매매 내역 {len(sim['trades'])}",
                          f"보유 종목 {len(sim['hold'])}"])
    with t1:
        if sim["journal"]:
            jt = pd.DataFrame([{
                "상태": "🟢 보유" if j["status"] == "보유" else ("✅ 수익" if j["pnl"] > 0 else "❌ 손실"),
                "종목": f"{j['name']} · {j['code']}", "진입일": f"{j['entry_date']:%m/%d}", "매수가": j["entry_px"],
                "수량": j["qty"], "비중": j["weight"], "손절가": j["stop0"], "손절폭": j["stop_pct"], "3R": j["t3"],
                "진입 근거": f"{j['support']} 지지 · -{j['depth']:.1f}% {j['pb_days']}일 · 손익비 {j['rr']:.1f} · RS {j['rs']:.0f}"
                             + (f" · 눌림 거래량 {j['dry']:.2f}배" if j.get("dry") == j.get("dry") and j.get("dry") is not None else ""),
                "청산일": f"{j['exit_date']:%m/%d}" if j.get("exit_date") is not None else "-",
                "청산가": j.get("exit_px") if j["status"] == "청산" else j.get("cur_px"),
                "청산 이유": j.get("exit_why") or ("보유 중 · 손절가 " + f"{j.get('cur_stop', 0):,.0f}"
                                                   + (" · 절반 익절 완료" if j.get("half") else "")),
                "보유일": j.get("days"), "수익률": j.get("ret"), "R": j.get("r"), "손익": j.get("pnl"),
                "펀더멘털": j.get("op_txt", ""), "내러티브": j.get("narr", "")} for j in sim["journal"]])
            sty = jt.style.format({"매수가": "{:,.0f}", "수량": "{:,.0f}", "비중": "{:.1f}%", "손절가": "{:,.0f}",
                                   "손절폭": "-{:.1f}%", "3R": "{:,.0f}", "청산가": "{:,.0f}", "보유일": "{:.0f}일",
                                   "수익률": "{:+.2f}%", "R": "{:+.2f}R", "손익": "{:+,.0f}"}, na_rep="-") \
                .map(_won_c, subset=["수익률", "R", "손익"])
            st.dataframe(sty, hide_index=True, width="stretch", height=420,
                         column_config={"종목": st.column_config.Column(pinned=True)})
            st.download_button("📥 매매 일지 CSV", jt.to_csv(index=False).encode("utf-8-sig"),
                               f"눌림_모의_매매일지_{sim['start']:%Y%m%d}.csv", "text/csv", key="pbs_dl_j")
        else:
            st.caption("아직 매매가 없어요 — 시작일 이후 조건을 모두 통과한 눌림 자리가 없었어요.")
    with t2:
        if sim["trades"]:
            tr = pd.DataFrame([{"날짜": f"{x['date']:%Y-%m-%d}", "종목": x["name"], "구분": x["side"], "이유": x["why"],
                                "가격": x["price"], "수량": x["qty"], "금액": x["amount"], "실현손익": x["pnl"], "R": x["r"]}
                               for x in sim["trades"]])
            sty = tr.style.format({"가격": "{:,.0f}", "수량": "{:,.0f}", "금액": "{:,.0f}", "실현손익": "{:+,.0f}",
                                   "R": "{:+.2f}R"}, na_rep="") \
                .map(_won_c, subset=["실현손익", "R"]).map(lambda v: f"color:{UP if v == '매수' else DOWN}", subset=["구분"])
            st.dataframe(sty, hide_index=True, width="stretch", height=420)
            st.download_button("📥 매매 내역 CSV", tr.to_csv(index=False).encode("utf-8-sig"),
                               f"눌림_모의_매매내역_{sim['start']:%Y%m%d}.csv", "text/csv", key="pbs_dl_t")
        else:
            st.caption("아직 매매가 없어요.")
    with t3:
        if sim["hold"]:
            tb = pd.DataFrame([{"종목": f"{x['name']} · {x['code']}", "편입": f"{x['opened']:%m/%d}", "수량": x["qty"],
                                "매수가": x["avg"], "현재가": x["price"], "수익률": x["ret"], "평가손익": x["pnl"],
                                "지금 손절가": x["stop"], "3R": x["t3"], "3R 절반 익절": "완료" if x["half"] else "-",
                                "평가금액": x["value"], "비중": x["value"] / sim["equity"] * 100} for x in sim["hold"]])
            st.dataframe(tb.style.format({"수량": "{:,.0f}", "매수가": "{:,.0f}", "현재가": "{:,.0f}", "수익률": "{:+.2f}%",
                                          "평가손익": "{:+,.0f}", "지금 손절가": "{:,.0f}", "3R": "{:,.0f}",
                                          "평가금액": "{:,.0f}", "비중": "{:.1f}%"}).map(_won_c, subset=["수익률", "평가손익"]),
                         hide_index=True, width="stretch")
        else:
            st.caption("지금은 전부 현금이에요 — 조건이 모두 맞는 눌림 자리를 기다리는 중.")
    st.caption(
        f"🤖 규칙 — **진입**: 그날까지의 일봉만 보고 눌림 자리(추세·눌림 폭·지지선) + 그날 기준 RS ≥ 기준 + 손익비 ≥ {o['rr']:.1f} "
        "+ 반등 캔들(양봉·고가권 마감 또는 전일 고가 돌파)이면 **그날 종가 매수**, 같은 날 여럿이면 손익비·눌림 거래량·RS·영업이익 순. "
        f"**금액**: 계좌 × {o['risk']:.1f}% ÷ (매수가 − 손절가), 한 종목 최대 19% · 최대 {o['max_pos']}종목. "
        "**청산**: 손절가(지지선·눌림 저점 − 0.5 ATR) 터치면 전부(갭 하락은 시가) · 3R 도달 절반 익절 후 손절 본절 · "
        "+2R 본절, +4R → +1R, +5R → +2R … 손절가 끌어올림 · 나머지는 5일선이 50일선에 닿으면 종가 정리. "
        f"수수료 0.015%·거래세 0.20% 반영 · 시총 3,000억↑ · 조건 통과 {sim['universe']}종목.\n\n"
        "⚠️ 영업이익·공부 자료는 '지금' 기준이라 과거엔 몰랐던 정보가 섞여요(실제보다 좋게 나올 수 있음). 같은 날 손절·3R이 "
        "둘 다 닿으면 손절로 봐요(보수적). 오늘 칸은 장중이면 종가에 바뀔 수 있어요. 모의 결과이고 매수 권유가 아니에요.")


def render_pullback(df: pd.DataFrame, histories: dict, quotes: dict, fins_all=None):
    """신고가 돌파가 아니라, 모멘텀·실적 좋은 종목이 지지선까지 쉬어 갈 때의 손익비 좋은 자리."""
    _sec_h("🪃 눌림 타점", "모멘텀(RS)·실적(올해 영업이익↑) 종목이 지지선까지 쉬어 갈 때 — 거래량·수급·차트로 손익비 좋은 자리")
    d = data.PB_DEFAULTS
    with st.expander("⚙️ 기준 · 계좌 금액"):
        st.caption("추세: 60일선 > 120일선 · 60일선 상승 · 20일선 > 60일선  |  눌림: 최근 20일 고점에서 2일 이상, 직전 상승의 절반 이내로 되돌림  |  "
                   "지지: 10·20·50일선·돌파 자리 중 지금가 바로 아래  |  손절: 지지선·눌림 저점 아래 0.5 ATR  |  1차 목표: 전고점")
        c1, c2, c3, c4 = st.columns(4)
        rs_min = c1.number_input("RS 최소", 50, 99, d["rs_min"], key="pb_rs", help="원칙: RS 70 이상")
        rr_min = c2.number_input("손익비 최소", 1.0, 6.0, d["rr_min"], step=0.5, key="pb_rr",
                                 help="(전고점 − 지금가) ÷ (지금가 − 손절가). 3 이상이면 3R 원칙과 맞아요")
        dmin, dmax = c3.slider("고점 대비 눌림(%)", 1.0, 40.0, (d["depth_min"], d["depth_max"]), step=1.0, key="pb_depth")
        near = c4.number_input("지지선과 거리(ATR 배)", 0.3, 3.0, d["near_atr"], step=0.1, key="pb_near",
                               help="지금가가 지지선 위 이 거리 안에 있어야 '지지 근처'")
        c5, c6, c7 = st.columns(3)
        min_tv = c5.number_input("20일 평균 거래대금 최소(억)", 0.0, 2000.0, d["min_tv"] / 1e8, step=10.0, key="pb_tv")
        min_cap = c6.number_input("최소 시가총액(억)", 0.0, 100000.0, d["min_cap"], step=500.0, key="pb_cap")
        equity = c7.number_input("계좌 평가금액(원, 수량 계산용)", 0, 10_000_000_000,
                                 int(st.session_state.get("buy_equity") or 0), step=1_000_000, key="pb_equity")
        need_op = st.toggle("올해(E) 영업이익이 늘어난 종목만", value=True, key="pb_op",
                            help="원칙: 강해도 영업이익이 늘지 않으면 배제")
    p = {**d, "rs_min": int(rs_min), "rr_min": float(rr_min), "depth_min": float(dmin), "depth_max": float(dmax),
         "near_atr": float(near), "min_tv": float(min_tv) * 1e8, "min_cap": float(min_cap)}
    pb_view = st.segmented_control("보기", ["🔎 오늘 타점", "🤖 1천만원 모의 매매"], default="🔎 오늘 타점",
                                   key="pb_view", label_visibility="collapsed") or "🔎 오늘 타점"
    if pb_view == "🤖 1천만원 모의 매매":
        sim, msg = _pb_sim_run(df, histories, quotes, p, fins_all)
        _pb_sim_view(sim, msg)
        return

    hist = load_indexes()
    sigs, oks = [], []
    for name, sym in data.MARKETS.items():
        idf = hist.get(sym, (data.empty_frame(), None))[0]
        s20, s60 = data.ma_signal(idf, 20), data.ma_signal(idf, 60)
        a60 = None if not s60 else s60.get("above")
        oks.append(a60)
        sigs.append((name, s20, s60))
    market_ok = None if None in oks else all(oks)
    idx_rs = {name: data.index_rs(hist.get(sym, (data.empty_frame(), None))[0], df).get("rs")
              for name, sym in data.MARKETS.items()}

    with st.spinner("눌림 자리 찾는 중…"):
        pre = tab_memo("pb_screen", (tuple(sorted((k, v) for k, v in p.items() if isinstance(v, (int, float, str, bool)))), len(histories)), lambda: data.pullback_screen(df, histories, quotes, p))
    fins, trends = {}, {}
    if not pre.empty and "pb_rr" in pre:
        codes = tuple(pre["code"])
        with st.spinner(f"후보 {len(codes)}종목 실적·수급 확인 중…"):
            fins = data.fetch_financials_many(codes)
            trends = data.fetch_stock_trends(codes)
    rows = []
    ft = data._flow_table(trends) if trends else pd.DataFrame(columns=["code"])
    ft = ft.set_index("code") if not ft.empty else ft
    for r in (pre.to_dict("records") if "pb_rr" in pre else []):
        og = data.op_growth(fins.get(r["code"]))
        if need_op and og.get("op_up") is not True:
            continue
        f5 = ft["f5"].get(r["code"]) if "f5" in ft else np.nan
        i5 = ft["i5"].get(r["code"]) if "i5" in ft else np.nan
        f20 = ft["f20"].get(r["code"]) if "f20" in ft else np.nan
        i20 = ft["i20"].get(r["code"]) if "i20" in ft else np.nan
        fi5 = np.nansum([f5, i5]) if not (pd.isna(f5) and pd.isna(i5)) else np.nan
        fi20 = np.nansum([f20, i20]) if not (pd.isna(f20) and pd.isna(i20)) else np.nan
        flow_ok = None if pd.isna(fi20) else bool(fi20 >= 0 or (not pd.isna(fi5) and fi5 > 0))
        dry_ok = bool(r["pb_dry"] == r["pb_dry"] and r["pb_dry"] <= 0.9)
        rs_ok = all(v is None or (r.get("rs") or 0) > v for v in idx_rs.values())
        if market_ok is False:
            tier = "시장 대기"
        elif r["pb_rr"] >= 3 and r["pb_bounce"] and flow_ok is not False:
            tier = "지금 타점"
        elif r["pb_rr"] >= 3:
            tier = "반등 대기"
        else:
            tier = "손익비 2~3"
        score = (min(r["pb_rr"], 6) / 6 * 40 + (15 if dry_ok else 0) + (15 if flow_ok else 0)
                 + (10 if r["pb_bounce"] else 0) + (r.get("rs") or 0) / 99 * 10
                 + (10 if (r.get("pb_ud") or 0) >= 1.2 else 0))
        stop_pct = r["pb_stop_pct"]
        shares = amount = None
        if equity:
            risk_won = equity * 1.5 / 100
            shares = int(min(risk_won // (r["price"] * stop_pct / 100), equity * 0.19 // r["price"]))
            amount = shares * r["price"]
        rows.append({**r, "tier": tier, "score": score, "og": og, "fi5": fi5, "fi20": fi20, "f5": f5, "i5": i5,
                     "flow_ok": flow_ok, "dry_ok": dry_ok, "rs_ok": rs_ok, "shares": shares, "amount": amount})
    res = pd.DataFrame(rows)
    order = {k: i for i, k in enumerate(PB_TIER)}
    if not res.empty:
        res = res.assign(_o=res["tier"].map(order)).sort_values(["_o", "score"], ascending=[True, False]).drop(columns="_o")
    cnt = res["tier"].value_counts() if not res.empty else pd.Series(dtype=int)

    def _sg(s):
        return "?" if not s else {"G": "🟢", "Y": "🟡", "R": "🔴"}.get(s.get("code"), "?")
    mk_txt = " · ".join(f"{n} 20{_sg(s20)} 60{_sg(s60)}" for n, s20, s60 in sigs)
    tiles = [_tile(market_ok, "시장 20·60일선", mk_txt),
             _tile(True if cnt.get("지금 타점", 0) else None, "✅ 지금 타점", f"{cnt.get('지금 타점', 0)}"),
             _tile(None, "⏳ 반등 대기", f"{cnt.get('반등 대기', 0)}"),
             _tile(None, "△ 손익비 2~3", f"{cnt.get('손익비 2~3', 0)}")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    if market_ok is False:
        st.error(f"⛔ 코스피·코스닥 중 60일선 아래가 있어요. 원칙상 본매매(유닛)는 쉬는 구간 — "
                 f"아래 자리에 들어가더라도 정찰병 크기(계좌 약 {scout.SCOUT_WEIGHT:.0f}%)만이에요.")
    if res.empty:
        st.caption("지금은 조건에 맞는 눌림 자리가 없어요. ⚙️ 기준에서 손익비·눌림 폭을 조금 풀어 볼 수 있어요.")
        return

    view = pd.DataFrame([{
        "상태": f"{PB_TIER[x['tier']][1]} {x['tier']}", "종목": x["name"], "분류": x.get("group"),
        "현재가": x["price"], "손익비": x["pb_rr"], "지지": f"{x['pb_support']} {x['pb_sup']:,.0f}",
        "손절가": x["pb_stop"], "손절폭": x["pb_stop_pct"], "1차 목표(전고점)": x["pb_hi"],
        "목표까지": (x["pb_hi"] / x["price"] - 1) * 100, "3R": x["pb_t3"],
        "눌림": f"-{x['pb_depth']:.1f}% · {x['pb_days']}일", "거래량(눌림/평균)": x["pb_dry"],
        "외+기 5일(억)": x["fi5"], "외+기 20일(억)": x["fi20"], "RS": x.get("rs"),
        "영업이익": x["og"].get("op_txt") or "-", "반등": "✓ 반등" if x["pb_bounce"] else f"대기 · {x['pb_trigger']:,.0f} 넘으면",
        **({"수량": x["shares"], "매수금액": x["amount"]} if equity else {}),
    } for x in res.to_dict("records")])
    fmt = {"현재가": "{:,.0f}", "손익비": "{:.1f} : 1", "손절가": "{:,.0f}", "손절폭": "-{:.1f}%",
           "1차 목표(전고점)": "{:,.0f}", "목표까지": "{:+.1f}%", "3R": "{:,.0f}", "거래량(눌림/평균)": "{:.2f}배",
           "외+기 5일(억)": _eok_num, "외+기 20일(억)": _eok_num, "RS": "{:.0f}", "수량": "{:,.0f}주", "매수금액": "{:,.0f}"}

    def _c_rr(v):
        return f"color:{'#1B8A4B' if v >= 3 else '#A87400'};font-weight:700" if v == v else ""

    def _c_dry(v):
        return "color:#1B8A4B" if v == v and v <= 0.9 else ("color:#C0262E" if v == v and v >= 1.3 else "")

    def _c_flow(v):
        return "" if v is None or v != v else f"color:{UP if v > 0 else DOWN}"
    sty = (view.style.format({k: v for k, v in fmt.items() if k in view.columns}, na_rep="-")
           .map(_c_rr, subset=["손익비"]).map(_c_dry, subset=["거래량(눌림/평균)"])
           .map(_c_flow, subset=["외+기 5일(억)", "외+기 20일(억)"]))
    st.dataframe(sty, hide_index=True, width="stretch", column_config={"종목": st.column_config.Column(pinned=True)})
    st.caption("✅ 지금 타점 = 손익비 3 이상 + 오늘 반등 캔들(양봉·고가권 마감 또는 전일 고가 돌파) + 수급 이탈 아님 · "
               "⏳ 반등 대기 = 손익비 3 이상, 아직 반등 전(표의 가격을 넘으면 진입 검토) · "
               "거래량(눌림/평균) 0.9배 이하 = 쉬는 동안 매물이 적음(좋음), 1.3배 이상 = 파는 힘 큼(주의). "
               "손절은 지지선 아래라 신고가 매매(8%)보다 좁아요 — 같은 1.5% 위험이면 수량이 커지니 비중 상한(19%)도 같이 봐요.")

    st.markdown("<div style='height:.4rem'></div>", unsafe_allow_html=True)
    names = [f"{PB_TIER[x['tier']][1]} {x['name']} · 손익비 {x['pb_rr']:.1f}" for x in res.to_dict("records")]
    pick = st.selectbox("차트로 확인", range(len(names)), format_func=lambda i: names[i], key="pb_pick")
    x = res.iloc[int(pick)].to_dict()
    checks = [
        _tile(market_ok, "시장 60일선", "위" if market_ok else ("아래" if market_ok is False else "?")),
        _tile(x["pb_rr"] >= 3, "손익비", f"{x['pb_rr']:.1f} : 1"),
        _tile(x["dry_ok"], "눌림 거래량", f"평균의 {x['pb_dry']:.2f}배"),
        _tile(x["flow_ok"], "외+기 수급", f"5일 {_eok_num(x['fi5'])} · 20일 {_eok_num(x['fi20'])}억"),
        _tile(x["pb_bounce"], "반등 캔들", f"DCR {x['pb_dcr']:.0f}%"),
        _tile(x["og"].get("op_up"), "올해 영업이익", x["og"].get("op_txt") or "-"),
        _tile(x["rs_ok"] and (x.get("rs") or 0) >= 70, "RS", f"{x.get('rs') or 0:.0f} (지수보다 {'위' if x['rs_ok'] else '아래'})"),
        _tile((x.get("pb_ud") or 0) >= 1.0, "오른 날/내린 날 거래량", f"{x.get('pb_ud') or 0:.2f}배 (20일)"),
    ]
    st.markdown(f'<div class="tiles">{"".join(checks)}</div>', unsafe_allow_html=True)
    st.markdown(
        f"<div class='verdict'><b>{html.escape(str(x['name']))}</b> — 20일 고점 {x['pb_hi']:,.0f}에서 {x['pb_days']}일째 "
        f"-{x['pb_depth']:.1f}% 쉬는 중(직전 상승 +{x['pb_run']:.0f}%의 {x['pb_retr']:.0f}% 되돌림). "
        f"지금가 {x['price']:,.0f}는 <b>{x['pb_support']} {x['pb_sup']:,.0f}</b> 바로 위. "
        f"손절 {x['pb_stop']:,.0f}(-{x['pb_stop_pct']:.1f}%) → 전고점 {x['pb_hi']:,.0f}까지 손익비 <b>{x['pb_rr']:.1f} : 1</b>, "
        f"3R {x['pb_t3']:,.0f}." + ("" if x["pb_bounce"] else f" 아직 반등 전 — {x['pb_trigger']:,.0f} 위로 올라서면 진입 검토.")
        + "</div>", unsafe_allow_html=True)
    fig = _pb_fig(x["code"], quotes.get(x["code"]), x)
    if fig is not None:
        st.plotly_chart(fig, key="pb_fig", config={"displaylogo": False, "scrollZoom": True})
    else:
        st.info("차트를 받지 못했어요.")



# ─────────────────────────── 📣 실적·지분 추적 ───────────────────────────
TRACK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_tracker.json")


def _track_load() -> dict:
    try:
        import json as _json
        with open(TRACK_FILE, encoding="utf-8") as f:
            d = _json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _track_save(store: dict) -> str:
    """새로 찾은 서프라이즈·지분 공시를 쌓아 둬요(채널 글이 밀려 사라져도 추적이 이어지게). GitHub 토큰이 있으면 거기도."""
    import json as _json
    try:
        with open(TRACK_FILE, "w", encoding="utf-8") as f:
            _json.dump(store, f, ensure_ascii=False, indent=1)
    except OSError:
        pass
    tok = _secret("GITHUB_TOKEN")
    if tok:
        ok, msg = reports.save_github(store, tok, _secret("GITHUB_REPO", "kimgun124-boop/very"),
                                      _secret("GITHUB_BRANCH") or None, path="user_tracker.json")
        return msg
    return "이 서버에만 저장(GITHUB_TOKEN 없음)"


class _SurpriseLoader:
    """어닝 서프라이즈 모음(30분마다 새로). ⚡ 지난 모음을 바로 보여주고 새 모음은 뒤에서 받아요(처음 한 번만 기다림)."""
    def __call__(self, since_iso: str):
        return swr(("surprises", since_iso), 1800, lambda: tracker.collect_surprises(date.fromisoformat(since_iso)),
                   "어닝 서프라이즈를 모으는 중이에요.") or ([], [])

    def clear(self):
        st_ = _bg_store()
        with st_["lock"]:
            for k in [k for k in st_["items"] if isinstance(k, tuple) and k and k[0] == "surprises"]:
                st_["items"].pop(k, None)


load_surprises = _SurpriseLoader()


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def load_stakes(key: str, days: int, only_vc: bool):
    return tracker.stake_increases(key, days, only_vc)


@st.cache_data(ttl=3600, show_spinner=False, max_entries=60)
def load_hist_one(code: str) -> pd.DataFrame:
    """보드 밖 종목(서프라이즈·지분 공시) 일봉 — 추적에 필요한 날짜·고가·종가만, 최대 60종목."""
    h = data.fetch_history(code, count=300)[1]
    keep = [c for c in ("date", "high", "close") if c in h]
    return h[keep].astype({c: "float32" for c in keep if c != "date"}) if len(h) else h


def _track_rows(items: list[dict], df: pd.DataFrame, histories: dict, quotes: dict, date_key: str = "date") -> pd.DataFrame:
    """종목별: 발표(공시)일 종가 → 지금까지 수익률, 그 뒤 최고가, 52주 신고가 상태, RS, 오늘 등락."""
    info = df.drop_duplicates("code").set_index("code")
    need = tuple(sorted({x["code"] for x in items if x["code"] not in quotes}))
    extra_q = load_quotes(need)[0] if need else {}
    out = []
    for x in items:
        c = x["code"]
        h = (histories.get(c) or (None, None, None))[1]
        if h is None or h.empty:
            h = load_hist_one(c)
        q = quotes.get(c) or extra_q.get(c) or {}
        price = q.get("price") or (float(h["close"].iloc[-1]) if h is not None and len(h) else None)
        base = hi_after = None
        h52 = None
        if h is not None and len(h) and x.get(date_key):
            dd = pd.to_datetime(h["date"]).dt.normalize()
            d0 = pd.Timestamp(x[date_key])
            on = h[dd <= d0]
            base = float(on["close"].iloc[-1]) if len(on) else None
            after = h[dd >= d0]
            hi_after = float(pd.to_numeric(after["high"], errors="coerce").max()) if len(after) else None
            hh = pd.to_numeric(h["high"], errors="coerce")
            h52 = float(hh[dd >= dd.iloc[-1] - pd.Timedelta(days=364)].max())   # 달력 52주(다른 탭과 같은 기준)
        if price and hi_after:
            hi_after = max(hi_after, float(q.get("high") or 0), price)
        if price and h52:
            h52 = max(h52, float(q.get("high") or 0), price)
        r = info.loc[c] if c in info.index else None
        out.append({**x, "price": price, "chg": q.get("change") if q.get("change") is not None else (r["change"] if r is not None else None),
                    "base": base, "since": (price / base - 1) * 100 if price and base else None,
                    "max_since": (hi_after / base - 1) * 100 if hi_after and base else None,
                    "to_high": (h52 / price - 1) * 100 if price and h52 else None,
                    "new_high": bool(price and h52 and float(q.get("high") or price) >= h52 * 0.999),
                    "rs": r["rs"] if r is not None and "rs" in r else None,
                    "group": r["group"] if r is not None and "group" in r else None,
                    "on_board": c in info.index})
    return pd.DataFrame(out)


def _earn_season(today: date | None = None) -> tuple[int, str, date]:
    """지금 가장 최근 실적 시즌: (분기 번호, 'NQyy' 표기, 발표 시작일).
    1~3월 = 작년 4분기, 4~6월 = 1분기, 7~9월 = 2분기, 10~12월 = 3분기. ('3분기'를 고정해 두면 내년엔 빈 화면이 됐어요)"""
    t = today or data.now_kst().date()
    q, yr, start = {1: (4, t.year - 1, 1), 2: (1, t.year, 4), 3: (2, t.year, 7), 4: (3, t.year, 10)}[(t.month - 1) // 3 + 1]
    return q, f"{q}Q{yr % 100:02d}", date(t.year, start, 1)


def render_tracker(df: pd.DataFrame, histories: dict, quotes: dict):
    q_n, q_key, q_start = _earn_season()
    q_lab = f"{q_n}분기"
    _sec_h("📣 실적·지분 추적", f"텔레그램(스탁이지·AWAKE) {q_lab} 어닝 서프라이즈 + DART 대량보유 보고(VC·펀드 지분 확대)를 모아 주가를 따라가요")
    v_earn = f"🚀 {q_lab} 어닝 서프라이즈"
    view = st.segmented_control("보기", [v_earn, "🏦 VC·펀드 지분 확대"], default=v_earn,
                                key="trk_view", label_visibility="collapsed") or v_earn
    store = _track_load()
    if view == v_earn:
        c1, c2, c3, c4 = st.columns([1.2, 1, 1, 1])
        since = c1.date_input("이날부터 발표", q_start, key="trk_since")
        beat_min = c2.number_input("컨센 대비 최소(%)", -50.0, 200.0, 10.0, 5.0, key="trk_beat",
                                   help="예상(컨센서스)보다 영업이익이 이만큼 이상 높으면 서프라이즈")
        only_q3 = c3.toggle(f"{q_lab} 실적만", value=True, key="trk_q3")
        if c4.button("🔄 채널 새로 읽기", key="trk_reload"):
            load_surprises.clear()
        with st.spinner("텔레그램 채널(스탁이지·AWAKE)에서 어닝 서프라이즈 글을 모으는 중…"):
            rows, errs = load_surprises(since.isoformat())
        old = {f"{r['code']}|{r['quarter']}": r for r in store.get("surprises", [])}
        new_keys = [k for k in (f"{r['code']}|{r['quarter']}" for r in rows) if k not in old]
        for r in rows:
            old[f"{r['code']}|{r['quarter']}"] = {**old.get(f"{r['code']}|{r['quarter']}", {}), **r}
        if new_keys:
            store["surprises"] = list(old.values())
            store["updated"] = data.now_kst().isoformat(timespec="minutes")
            _track_save(store)
        for e in errs:
            st.caption(f"⚠️ {e}")
        items = [r for r in old.values() if r.get("beat") is not None and r["beat"] >= beat_min
                 and (r.get("date") or "") >= since.isoformat()
                 and (not only_q3 or str(r.get("quarter") or "") == q_key)]
        if not items:
            st.info("조건에 맞는 어닝 서프라이즈가 아직 없어요. 채널 글을 못 읽었으면 위 경고를 확인하고 '채널 새로 읽기'를 눌러 보세요.")
            return
        t = _track_rows(items, df, histories, quotes)
        t = t.sort_values(["new_high", "since"], ascending=[False, False])
        n_new = int(t["new_high"].sum())
        n_up = int((t["since"] > 0).sum())
        tiles = [_tile(None, "서프라이즈 종목", f"{len(t)}"), _tile(True if n_new else None, "🏔️ 지금 52주 신고가", f"{n_new}"),
                 _tile(n_up >= len(t) / 2, "발표 후 오른 종목", f"{n_up}/{len(t)}"),
                 _tile(None, "발표 후 평균", f"{t['since'].mean():+.1f}%" if t["since"].notna().any() else "-")]
        st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
        view_t = pd.DataFrame([{
            "상태": "🏔️ 신고가" if x["new_high"] else ("🔥 5% 이내" if (x["to_high"] or 99) <= 5 else ""),
            "종목": f"{x['name']} · {x['code']}", "발표일": x["date"], "분기": x.get("quarter"),
            "영업이익(억)": x.get("op"), "컨센 대비": x.get("beat"), "매출(억)": x.get("sales"),
            "발표일 종가": x["base"], "현재가": x["price"], "오늘": x["chg"], "발표 후": x["since"], "발표 후 최고": x["max_since"],
            "신고가까지": x["to_high"], "RS": x["rs"], "분류": x.get("group") or ("보드 밖" if not x["on_board"] else ""),
            "출처": x["src"], "원문": (x.get("urls") or [x.get("url")])[0]} for x in t.to_dict("records")])
        sty = view_t.style.format({"영업이익(억)": "{:,.0f}", "컨센 대비": "{:+.1f}%", "매출(억)": "{:,.0f}",
                                   "발표일 종가": "{:,.0f}", "현재가": "{:,.0f}", "오늘": "{:+.2f}%", "발표 후": "{:+.1f}%",
                                   "발표 후 최고": "{:+.1f}%", "신고가까지": "{:.1f}%", "RS": "{:.0f}"}, na_rep="-") \
            .map(_won_c, subset=["오늘", "발표 후", "발표 후 최고"])
        st.dataframe(sty, hide_index=True, width="stretch", height=480,
                     column_config={"종목": st.column_config.Column(pinned=True),
                                    "원문": st.column_config.LinkColumn("원문", display_text="열기")})
        st.download_button("📥 CSV", view_t.to_csv(index=False).encode("utf-8-sig"), f"{q_key}_어닝서프라이즈_{data.now_kst():%Y%m%d}.csv",
                           "text/csv", key="trk_dl_s")
        st.caption("서프라이즈 = 채널 글의 '예상비/컨센 대비' 숫자(없으면 영업이익 ÷ 컨센 금액으로 계산). 분기 표기가 없으면 발표 시기로 정해요(10~11월 = 3분기). "
                   "발표일 종가 = 그날(장 마감 뒤 발표면 반응은 다음 날부터) · 발표 후 최고 = 그 뒤 최고가 기준. 한 번 찾은 종목은 쌓아 둬서 채널 글이 밀려도 계속 따라가요. "
                   "채널 자료는 자동 생성이라 틀릴 수 있어요 — 원문·DART로 확인하세요. 매수 권유가 아니에요.")
        return

    # ── VC·펀드 지분 확대 (DART)
    key = _secret("DART_KEY") or st.session_state.get("dart_key_in", "")
    if not key:
        st.info("DART 대량보유 공시를 읽으려면 무료 OpenDART 인증키가 필요해요. opendart.fss.or.kr → 인증키 신청(바로 발급) 후 "
                "Streamlit 앱 Settings → Secrets에 `DART_KEY = \"발급받은키\"` 한 줄을 넣으면 계속 써요. 지금 한 번만 쓰려면 아래에 넣어도 돼요.")
        st.text_input("OpenDART 인증키", type="password", key="dart_key_in")
        return
    c1, c2, c3 = st.columns([1, 1, 1])
    days = c1.selectbox("기간", [7, 14, 30, 60, 90], index=2, format_func=lambda d: f"최근 {d}일", key="trk_days")
    only_vc = c2.toggle("VC·펀드·운용사만", value=True, key="trk_vc", help="끄면 보고자 상관없이 지분율이 늘어난 대량보유 보고 전부")
    if c3.button("🔄 DART 새로 읽기", key="trk_dreload"):
        load_stakes.clear()
    with st.spinner("DART 대량보유 보고서에서 지분이 늘어난 종목을 찾는 중…"):
        rows, err = load_stakes(key, int(days), bool(only_vc))
    if err:
        st.caption(f"⚠️ {err}")
    old = {f"{r['code']}|{r['reporter']}|{r['date']}": r for r in store.get("stakes", [])}
    fresh = [r for r in rows if f"{r['code']}|{r['reporter']}|{r['date']}" not in old]
    if fresh:
        for r in rows:
            old[f"{r['code']}|{r['reporter']}|{r['date']}"] = r
        store["stakes"] = sorted(old.values(), key=lambda x: x["date"], reverse=True)[:500]
        _track_save(store)
    cut = (data.now_kst().date() - pd.Timedelta(days=int(days))).isoformat()
    items = [r for r in old.values() if r["date"] >= cut and (r.get("vc") or not only_vc)]
    if not items:
        st.info("기간 안에 VC·펀드가 지분을 늘린 대량보유 보고가 없어요.")
        return
    t = _track_rows(items, df, histories, quotes)
    n_codes = t["code"].nunique()
    multi = t.groupby("code")["reporter"].nunique()
    tiles = [_tile(None, "공시", f"{len(t)}건 · {n_codes}종목"),
             _tile(True if (multi >= 2).any() else None, "여러 곳이 같이 늘림", f"{int((multi >= 2).sum())}종목"),
             _tile(True if t["new_high"].any() else None, "🏔️ 지금 52주 신고가", f"{int(t['new_high'].sum())}")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    vt = pd.DataFrame([{
        "상태": "🏔️ 신고가" if x["new_high"] else ("🔥 5% 이내" if (x["to_high"] or 99) <= 5 else ""),
        "종목": f"{x['name']} · {x['code']}", "공시일": x["date"], "보고자": x["reporter"],
        "보유비율": x.get("ratio"), "증감(%p)": x.get("ratio_chg"), "증감 주식수": x.get("shares_chg"), "사유": x.get("reason"),
        "공시일 종가": x["base"], "현재가": x["price"], "공시 후": x["since"], "신고가까지": x["to_high"], "RS": x["rs"],
        "원문": x["url"]} for x in t.sort_values(["date", "ratio_chg"], ascending=False).to_dict("records")])
    sty = vt.style.format({"보유비율": "{:.2f}%", "증감(%p)": "{:+.2f}", "증감 주식수": "{:+,.0f}", "공시일 종가": "{:,.0f}",
                           "현재가": "{:,.0f}", "공시 후": "{:+.1f}%", "신고가까지": "{:.1f}%", "RS": "{:.0f}"}, na_rep="-") \
        .map(_won_c, subset=["공시 후"])
    st.dataframe(sty, hide_index=True, width="stretch", height=480,
                 column_config={"종목": st.column_config.Column(pinned=True),
                                "원문": st.column_config.LinkColumn("원문", display_text="DART")})
    st.download_button("📥 CSV", vt.to_csv(index=False).encode("utf-8-sig"), f"VC펀드_지분확대_{data.now_kst():%Y%m%d}.csv",
                       "text/csv", key="trk_dl_v")
    st.caption("DART 지분공시 중 '주식등의대량보유상황보고서'(5% 이상 보유자, 1%p 이상 변동 시 보고)에서 보유비율이 늘어난 것만. "
               "VC·펀드 = 보고자 이름에 인베스트먼트·벤처·파트너스·캐피탈·자산운용·투자조합·펀드·사모·PE 등이 들어간 곳(증권·은행·보험·연기금 제외). "
               "단순투자·경영참가 같은 보유 목적과 자금 출처는 원문에서 확인하세요. 매수 권유가 아니에요.")


# ─────────────────────────── 📚 관점(깡토 × 너쟁이) · 🌏 글로벌 피어 · 🪜 증거 쌓기 ───────────────────────────
_PEER_MEMO: dict = _memo_store().setdefault("peer", {})      # (속도) 새로고침해도 남는 기억


def load_peers(df: pd.DataFrame, histories: dict | None = None) -> list[dict]:
    """분류별 국내 vs 해외 피어 vs 수요처(5분 기억). 일봉은 이미 받아 둔 보드 일봉을 그대로 써요(새로 받지 않음)."""
    now = data.now_kst()
    key = (now.date(), now.hour * 12 + now.minute // 5, len(df))
    h = histories if histories is not None else _hist_store()["data"]

    def calc():
        try:
            return views.peer_table(df, h)
        except Exception:  # noqa: BLE001
            return []
    res, _old = bg_sim(_PEER_MEMO, key, ("peers", len(df) // 50), calc, "국내·해외 피어를 맞춰 보는 중…")
    return res


def _views_box(keys: tuple[str, ...] | None = None, title: str = "📚 관점 노트 — 깡토 × 너쟁이(추노)"):
    with st.expander(title):
        for k, t, x in views.NJ_VIEWS:
            if keys is None or k in keys:
                st.markdown(f"- **{t}** — {x}")
        st.caption(f"출처: {views.NJ_SRC} · 효석 원칙(리스크관리 > 멘탈 > 종목 > 타점)이 항상 우선이고, 이 관점은 재량 참고예요.")


def _pct(v, d=1):
    return "-" if v is None or v != v else f"{v:+.{d}f}%"


def _render_peer_leaders(df: pd.DataFrame):
    """글로벌 피어 대비 강한 한국 종목: 국내 RS 70↑ + 글로벌 RS(국내+해외 피어 무리 안 백분위) 70↑ + 3개월 피어 초과."""
    c1, c2, c3 = st.columns([1, 1, 1.2])
    rs_min = c1.number_input("국내 RS ≥", 1, 99, 70, 5, key="pl_rs", help="원칙: RS 70 이상")
    grs_min = c2.number_input("글로벌 RS ≥", 1, 99, 70, 5, key="pl_grs",
                              help="같은 분류의 한국 종목 + 해외 피어를 한 무리로 놓고 매긴 RS 백분위")
    only_ok = c3.toggle("조건 통과만", value=True, key="pl_ok")
    t = views.kr_peer_leaders(df, rs_min, grs_min)
    if t.empty:
        st.info("해외 피어 일봉이 아직 없어서 비교할 수 없어요. 잠시 뒤 다시 열어 보세요.")
        return
    hist = load_indexes()
    idx_rs = {n: data.index_rs(hist.get(sym, (data.empty_frame(), None))[0], df).get("rs") for n, sym in data.MARKETS.items()}
    known = [v for v in idx_rs.values() if v is not None]
    t["beat_idx"] = [None if not known or r != r or r is None else all(r > v for v in known) for r in t["rs"]]
    ok_n = int(t["ok"].sum())
    n_grp = t.loc[t["ok"], "group"].nunique()
    best = t[t["ok"]].head(1)
    tiles = [_tile(True if ok_n else None, "피어보다 강한 한국 종목", f"{ok_n}"),
             _tile(None, "해당 분류", f"{n_grp}/{t['group'].nunique()}"),
             _tile(None, "지수 RS", " · ".join(f"{k} {v:.0f}" for k, v in idx_rs.items() if v is not None) or "-"),
             _tile(None, "글로벌 RS 1위", f"{best['name'].iloc[0]} {best['grs'].iloc[0]:.0f}" if len(best) else "-")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    v = t[t["ok"]] if only_ok else t
    if v.empty:
        st.info("조건을 모두 통과한 한국 종목이 없어요. '조건 통과만'을 끄거나 기준을 낮춰 보세요.")
        return
    vt = pd.DataFrame({
        "종목": v["name"] + " · " + v["code"], "차트": "?chart=" + v["code"], "분류": v["group"],
        "글로벌 RS": v["grs"], "무리 안 순위": v["g_rank"].astype(int).astype(str) + "/" + v["g_n"].astype(int).astype(str),
        "국내 RS": v["rs"], "지수보다 강함": v["beat_idx"].map({True: "✓", False: "✕", None: "-"}),
        "3개월": v["ret_3m"], "피어 3개월": v["peer_3m"], "피어 초과(3개월)": v["ex3m"],
        "1개월": v["ret_1m"], "피어 초과(1개월)": v["ex1m"],
        "섹터 순위": [("👑 1위" if (lr == 1 and lo) else (f"{int(lr)}위" if lr == lr and lr is not None else "-"))
                  for lr, lo in zip(v["lead_rank"], v["lead_ok"])],
        "현재가": v["price"], "신고가까지": v["to_high"], "피어 1위": v["peer_top"] + " " +
        pd.to_numeric(v["peer_top_ret3m"], errors="coerce").map(lambda x: "" if x != x else f"({x:+.0f}%)"),
        "해외 피어 분류": v["peer_groups"]})
    pc = ["3개월", "피어 3개월", "피어 초과(3개월)", "1개월", "피어 초과(1개월)"]
    sty = vt.style.format({**{k: "{:+.1f}%" for k in pc}, "글로벌 RS": "{:.0f}", "국내 RS": "{:.0f}",
                           "현재가": "{:,.0f}", "신고가까지": "{:.1f}%"}, na_rep="-").map(_won_c, subset=pc)
    st.dataframe(sty, hide_index=True, width="stretch", height=min(560, 40 + 35 * len(vt)),
                 column_config={"종목": st.column_config.Column(pinned=True),
                                "차트": st.column_config.LinkColumn("차트", display_text="열기")})
    st.download_button("📥 CSV", vt.drop(columns=["차트"]).to_csv(index=False).encode("utf-8-sig"),
                       f"피어대비_강한_한국종목_{data.now_kst():%Y%m%d}.csv", "text/csv", key="pl_dl")
    st.caption("글로벌 RS = 같은 분류의 한국 종목과 해외 피어(보드의 해외 분류)를 한 무리로 놓고, 보드 RS와 같은 오닐식 점수"
               "(3개월 0.4 + 6·9·12개월 각 0.2, 각 나라 통화 기준 수익률)의 백분위. 통과 = 국내 RS·글로벌 RS 기준 이상 + 3개월 수익률이 피어 중앙값보다 높음. "
               "해외는 마지막 거래일 종가(미국은 우리 시간 새벽 마감). 매수 판단은 ‘내 원칙 통과 종목’ 탭의 원칙 점검을 같이 보세요.")


def render_peers(df: pd.DataFrame, histories: dict):
    _sec_h("🌏 글로벌 피어", "한국 밸류체인 분류 ↔ 해외 같은 업종(피어)·수요처 — 우리만 빠지는지, 글로벌로 같이 움직이는지")
    pv = st.segmented_control("보기", ["🇰🇷 피어보다 강한 한국 종목", "🌏 분류별 비교"], default="🇰🇷 피어보다 강한 한국 종목",
                              key="peer_view", label_visibility="collapsed") or "🇰🇷 피어보다 강한 한국 종목"
    if pv == "🇰🇷 피어보다 강한 한국 종목":
        _render_peer_leaders(df)
        return
    rows = load_peers(df, histories)
    if not rows:
        st.info("해외 피어 일봉을 아직 못 받았어요. 잠시 뒤 다시 열어 보세요.")
        return
    cnt = pd.Series([r["verdict"][:1] for r in rows]).value_counts()
    tiles = [_tile(True if cnt.get("🟢", 0) else None, "🟢 글로벌 섹터 액션", f"{cnt.get('🟢', 0)}"),
             _tile(None, "🟡 한국만 약함", f"{cnt.get('🟡', 0)}"),
             _tile(False if cnt.get("🔴", 0) else None, "🔴 글로벌 동반 약세", f"{cnt.get('🔴', 0)}"),
             _tile(None, "🟠 국내만 강함", f"{cnt.get('🟠', 0)}")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    order = {"🔴": 0, "🟡": 1, "🟢": 2, "🟠": 3, "⚪": 4, "자": 5}
    rows = sorted(rows, key=lambda r: (order.get(r["verdict"][:1], 9), -(r["kr"] or {}).get("r5", 0)))
    t = pd.DataFrame([{
        "판정": r["verdict"], "분류": r["group"], "산업": r["sector"],
        "🇰🇷 5일": (r["kr"] or {}).get("r5"), "🇰🇷 20일": (r["kr"] or {}).get("r20"), "🇰🇷 20일선 위": (r["kr"] or {}).get("a20"),
        "🌏 피어 5일": (r["peer"] or {}).get("r5"), "🌏 피어 20일": (r["peer"] or {}).get("r20"),
        "🌏 20일선 위": (r["peer"] or {}).get("a20"), "🌏 신고가 5% 안": (r["peer"] or {}).get("near"),
        "🛒 수요처 20일": (r["demand"] or {}).get("r20"), "해외 피어": r["peer_names"], "수요처": r["demand_groups"],
        "해석": r["why"]} for r in rows])
    pc = ["🇰🇷 5일", "🇰🇷 20일", "🌏 피어 5일", "🌏 피어 20일", "🛒 수요처 20일"]
    sty = t.style.format({**{k: "{:+.1f}%" for k in pc}, "🇰🇷 20일선 위": "{:.0f}%", "🌏 20일선 위": "{:.0f}%",
                          "🌏 신고가 5% 안": "{:.0f}%"}, na_rep="-").map(_won_c, subset=pc)
    st.dataframe(sty, hide_index=True, width="stretch", height=520, column_config={"판정": st.column_config.Column(pinned=True)})
    st.caption("수익률 = 바구니 종목들의 중앙값 · 해외는 각 시장의 마지막 거래일 종가 기준(미국은 우리 시간 새벽 마감). "
               "🟡 한국만 약함 = 국내 바구니 5일 -2% 이하·20일선 아래가 많은데 해외 피어는 20일선 위 60%↑·20일 상승. "
               "피어 = 같은 일을 하는 해외 기업(보드의 해외 분류), 수요처 = 그 분류가 파는 곳(예: 후공정 → 엔비디아·TSMC·하이퍼스케일러). "
               "해외 피어가 없는 분류(조선·화장품·건설 등)는 빠져요.")
    _views_box(("시장", "쿠션"), "📚 너쟁이 관점 — 왜 해외 피어를 보나")


def render_ladder(df: pd.DataFrame, histories: dict, fins_all=None):
    _sec_h("🪜 증거 쌓기", "실적 서프라이즈 → 국내 섹터 액션 → 글로벌 피어 → 리포트·뉴스 — 증거가 쌓일수록 비중을 늘리는 자리(피라미딩)")
    peers = load_peers(df, histories)
    store = _track_load()
    sur = store.get("surprises", [])
    leaders = {g for g, _ in lead_groups(df)}
    lad = views.evidence_ladder(df, peers, sur, USER_STORE.get("reports", []), fins_all or {}, leaders)
    if lad.empty:
        st.info("계산할 분류가 없어요.")
        return
    c1, c2 = st.columns([1, 3])
    min_stage = c1.selectbox("보기", [2, 1, 3, 4, 0], format_func=lambda n: f"증거 {n}개 이상" if n else "전체", key="lad_min")
    show = lad[lad["stage"] >= min_stage]
    cnt = lad["stage"].value_counts()
    tiles = [_tile(True if cnt.get(4, 0) else None, "증거 4/4", f"{cnt.get(4, 0)}"), _tile(None, "증거 3", f"{cnt.get(3, 0)}"),
             _tile(None, "증거 2", f"{cnt.get(2, 0)}"),
             _tile(None, "실적 서프라이즈 기록", f"{len(sur)}종목" if sur else "📣 탭에서 모으기")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    if show.empty:
        st.caption("이 기준에 맞는 분류가 없어요.")
        return
    mk = lambda b: "✅" if b else "·"
    t = pd.DataFrame([{
        "단계": f"{x['stage']}/4 · {x['stage_txt']}", "분류": x["group"], "산업": x["sector"],
        "① 실적": f"{mk(x['실적'])} {x['sur_txt']}".strip(), "② 섹터": f"{mk(x['섹터'])} {x['sect_txt']}",
        "③ 글로벌": f"{mk(x['글로벌'])} {x['glob_txt']}", "④ 근거": f"{mk(x['근거'])} {x['rep_txt']}".strip(),
        "대장주": x["leader"], "RS": x["lead_rs"], "신고가까지": x["lead_to_high"], "예상 PER": x["per"], "PEG": x["peg"],
        "밸류": views.value_cushion(x["per"], x["peg"])[1].split(" — ")[-1] if x["per"] else "-"} for x in show.to_dict("records")])
    sty = t.style.format({"RS": "{:.0f}", "신고가까지": "{:.1f}%", "예상 PER": "{:.1f}", "PEG": "{:.2f}"}, na_rep="-")
    st.dataframe(sty, hide_index=True, width="stretch", height=520, column_config={"분류": st.column_config.Column(pinned=True)})
    st.caption("증거 4가지 — ① 실적: 📣 탭에 쌓인 어닝 서프라이즈(컨센 상회)가 이 분류에 있음 · ② 섹터: 최근 5일 신고가 2종목↑ 또는 "
               "평소 대비 거래대금 1.5배↑ 양봉 2종목↑ 또는 주도섹터 · ③ 글로벌: 해외 피어 20일선 위 60%↑·20일 상승 · "
               "④ 근거: 최근 30일 📥 리포트에 이 분류 종목이 있음. 단계 = 증거 개수 → 원칙의 3유닛(6% → 12% → 18%, 종목당 위험 1.5%) "
               "안에서 증거가 하나 늘 때마다 한 유닛씩(너쟁이: 정보가 구체화될수록 피라미딩). 대장주 = 분류 안 RS·시총·거래대금 1위. "
               "PEG = 예상 PER ÷ 올해 EPS 증가율(1 이하면 성장 대비 싼 편). 손절·시장 60일선 원칙은 그대로예요. 매수 권유가 아니에요.")
    _views_box(("발굴", "비중", "선별", "트리거"), "📚 너쟁이 관점 — 증거가 쌓일 때마다 비중을")
    _views_box(None)


# ─────────────────────────── 🚦 시장 신호(FTD·분산일) · 🎯 초기 매수(리 태너) ───────────────────────────
_MKT_MEMO: dict = _memo_store().setdefault("mkt", {})      # (속도) 새로고침해도 남는 기억


def load_index_long(sym: str) -> pd.DataFrame:
    """지수 일봉 약 6년(1,500거래일, 1시간 기억) + 오늘 실시간 일봉(2분 기억)을 합쳐요. 지수 2개라 메모리는 1MB도 안 돼요."""
    long_ = swr(("idx_long", sym), 3600, lambda: data.fetch_history(sym, count=1500)[1], "지수 6년 일봉을 받는 중이에요.")
    short = (load_indexes().get(sym) or (None,))[0]
    parts = [x for x in (long_, short) if x is not None and len(x)]
    if not parts:
        return data.empty_frame()
    out = pd.concat(parts, ignore_index=True)
    out["date"] = pd.to_datetime(out["date"]).dt.normalize()
    return out.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)


def market_signals(p: dict | None = None) -> dict:
    """{코스피/코스닥: msig.analyze 결과} — 2분마다 다시 계산."""
    p = p or {}
    now = data.now_kst()
    key = (now.date(), now.hour * 30 + now.minute // 2, tuple(sorted(p.items())))
    if key not in _MKT_MEMO:
        res = {}
        for name, sym in data.MARKETS.items():
            try:
                res[name] = msig.analyze(load_index_long(sym), p)
            except Exception:  # noqa: BLE001
                res[name] = None
        _MKT_MEMO.clear()
        _MKT_MEMO[key] = res
    return _MKT_MEMO[key]


def _mkt_card(name: str, m: dict | None) -> str:
    if not m:
        return f'<div class="pf-k">{name}</div><div class="pf-v">-</div><div class="pf-s">지수 일봉을 받는 중</div>'
    sub = []
    if m["state"] == "rally":
        sub.append(f"반등 시도 <b>Day {m['day']}</b>" + (f" · 바닥 {m['low']:,.2f}" if m.get("low") else ""))
    lf = m.get("last_ftd")
    if lf:
        sub.append(f"최근 FTD <b>{pd.Timestamp(lf['date']):%y.%m.%d}</b> {lf['result']}")
    sub.append(f"분산일 <b>{m['dd']}개</b>(25일) · 평소 {m['q50']:.0f}개 · 상위 {100 - (m['dd_pct_rank'] or 0):.0f}%"
               + (" · 책 기준 경고(5개↑)" if m["book_warn"] else ""))
    sub.append(f"52주 고점 대비 <b>{m['draw']:+.1f}%</b>")
    return (f'<div class="pf-k">{name}</div><div class="pf-v">{m["em"]} {m["state_txt"]}</div>'
            f'<div class="pf-s">{"<br>".join(sub)}</div>')


FTD_RULES = pd.DataFrame([
    {"출처": "IBD(Investor's Business Daily) 현재 규칙", "랠리 1일차": "지수가 오른 날(또는 내렸어도 고가 근처 마감)",
     "리셋": "1일차 저점을 깨면 처음부터", "FTD 가장 빠른 날": "보통 4일차(4~7일차가 전형)", "상승폭": "1% 이상(때로 그 이상)",
     "거래량": "전날보다 많음"},
    {"출처": "William O'Neil + Co 연구(2025, S&P500 1970~)", "랠리 1일차": "새 저점 뒤 3일 동안 새 저점 없음",
     "리셋": "직전 저점 이탈", "FTD 가장 빠른 날": "4일차(4~7일차가 가장 강함)", "상승폭": "1.7% 이상", "거래량": "전날보다 많음"},
    {"출처": "이 보드(🚦 시장 신호 기본값)", "랠리 1일차": "바닥 뒤 처음 오른 날 또는 범위 위쪽 절반 마감",
     "리셋": "바닥(장중 저가) 이탈", "FTD 가장 빠른 날": "4일차(⚙️ 기준에서 3일차로 바꿀 수 있음)", "상승폭": "1.25% 이상(IBD)",
     "거래량": "전날보다 많음"},
    {"출처": "스승님(깡토) 11/02 — FTD 깨짐", "랠리 1일차": "저점은 지나 봐야 앎(당일엔 모름)",
     "리셋": "종가가 FTD일을 이탈하면 FTD 깨짐 → 초기화(이 보드: FTD일 저가 아래 종가 또는 랠리 저점 이탈)",
     "FTD 가장 빠른 날": "4~7일차 거래량 실은 상승 · 3일차 강세면 4일차 시초가 정찰병", "상승폭": "공식에 얽매이지 않음(의심의 벽)",
     "거래량": "터지면서 상승"},
    {"출처": "스탁이지 '지금 여긴'", "랠리 1일차": "공개 안 됨", "리셋": "공개 안 됨",
     "FTD 가장 빠른 날": "공개 안 됨 — 10/28 코스피 FTD로 표시(이 보드 기준 반등 2일차)", "상승폭": "공개 안 됨", "거래량": "공개 안 됨"},
])
FTD_STATS = pd.DataFrame([
    {"연구": "William O'Neil + Co (Forbes, 2025.3)", "표본": "S&P500 9%↑ 조정 35번(1970~)",
     "결과": "첫 FTD 성공 19/35(54%) · 첫 FTD 실패 후 두 번째 성공 8/35(23%) · 약세장 8/35(23%) — 약세장은 대부분 FTD 실패 4번↑"},
    {"연구": "Quantifiable Edges (2010)", "표본": "S&P500 FTD(1970~)",
     "결과": "4일차 FTD 38승 35패(52%) vs 2일차까지 허용 39승 43패(48%) — 일찍 잡으면 실패만 늘어남"},
    {"연구": "깡토 백테스트(코스피·코스닥 1990~2026)", "표본": "하락장(-20%) 바닥 25번 · 하락장 FTD 52번",
     "결과": "바닥 뒤엔 항상 FTD(25/25) · 하락장 FTD 52번 중 25번은 진짜 바닥 전에 나와 실패 → FTD는 '허락'이지 '공격'이 아님"},
])
EXPO = pd.DataFrame([
    {"단계": "조정 · 반등 시도(FTD 전)", "IBD": "0-20%", "스승님": "쉬기 → 3일차 강세면 정찰병", "내 원칙": "60일선 아래면 0-20%"},
    {"단계": "FTD 당일·직후", "IBD": "20-40% (셋업이 적으면 0-20% 유지, 아주 강하면 처음 40%)", "스승님": "정찰병 → 살아남으면 키우기",
     "내 원칙": "60일선 아래면 0-20%"},
    {"단계": "FTD 뒤 상승 지속", "IBD": "40-60%", "스승님": "성공한 종목에 피라미딩", "내 원칙": "60일선 위면 유닛 매매"},
    {"단계": "상승 추세가 자리 잡음", "IBD": "60-80% → 80-100%", "스승님": "주도주 끌고 가기", "내 원칙": "유닛 6→12→18%, 최대 8종목"},
    {"단계": "상승 둔화(분산일 증가)", "IBD": "노출 줄이기(40-60%)", "스승님": "약한 종목부터 정리", "내 원칙": "신규는 정찰병 크기"},
])


def _render_ftd_research(mn: dict):
    """FTD 기준 · 권장 노출 근거 비교(스탁이지와 숫자가 다른 이유)."""
    with st.expander("📚 FTD 기준 · 권장 노출 — 근거 비교 (스탁이지와 숫자가 다른 이유)", expanded=True):
        rows = []
        for n, x in mn["idx"].items():
            rows.append(f"**{n}** — 이 보드: {x['state']} · IBD 기준 {x['exp_ibd']}"
                        + (f" · 내 원칙 적용 {x['exp_mine']}" if x["exp_mine"] else "") + f" → **{x['exp']}**")
        st.markdown("\n".join(f"- {r}" for r in rows))
        st.markdown("**1. FTD를 언제로 보느냐가 다름**")
        st.dataframe(FTD_RULES, hide_index=True, width="stretch")
        st.markdown("**2. FTD가 나와도 바로 80-100%가 아님** — IBD는 FTD 직후 20-40%에서 시작해 상승이 이어질 때 올려요. "
                    "스탁이지는 FTD 당일 80-100%로 표시해서 IBD보다 훨씬 공격적이에요(기준 비공개).")
        st.dataframe(EXPO, hide_index=True, width="stretch")
        st.markdown("**3. FTD 성공률 — 통계로 본 근거**")
        st.dataframe(FTD_STATS, hide_index=True, width="stretch")
        st.caption("결론: FTD는 절반 가까이 실패해요(54%·52%·25/52). 그래서 IBD도 FTD 직후 20-40%로 시작하고, 실패하면 바로 줄여요. "
                   "이 보드의 권장 노출 = IBD 5단계 → 지수가 60일선 아래면 내 원칙대로 0-20%(정찰병)로 낮춰서 보여줘요. "
                   "출처: Investor's Business Daily 'How To Invest After A Follow-Through Day', 'Risk Management In The Stock Market', "
                   "'How To Spot A Stock Market Bottom' · Forbes 'Follow-Through Day Study Update'(2025.3.7) · Quantifiable Edges "
                   "'Follow Through Days Before The 4th Day'(2010.7) · 깡토 블로그 백테스트.")


def _render_health_charts(df: pd.DataFrame):
    """🚦 시장 신호 탭: 시장 체력·증시 자금 차트(코스피 겹쳐 보기)."""
    mn = market_now(df)
    h, dp = mn["health"], mn["dep"]
    st.markdown(DB_CSS + f'<div class="db">{_now_card(mn)}</div>', unsafe_allow_html=True)
    _render_ftd_research(mn)
    if h is None or h.empty:
        st.info("시장 체력을 계산할 일봉이 아직 없어요.")
        return
    k = load_index_long(data.MARKETS["코스피"])
    kp = pd.DataFrame({"date": pd.to_datetime(k["date"]), "KOSPI": pd.to_numeric(k["close"], errors="coerce")}) if len(k) else pd.DataFrame()
    h = h.copy()
    h["date"] = pd.to_datetime(h["date"])
    base = alt.Chart(kp[kp["date"] >= h["date"].min()]) if len(kp) else None

    def dual(series: pd.DataFrame, cols: dict, title: str, y_title: str, rules: list | None = None, shade=None):
        long = series.melt("date", value_vars=list(cols), var_name="k", value_name="v").dropna()
        long["구분"] = long["k"].map(cols)
        right = alt.Chart(long).mark_line(strokeWidth=1.8, interpolate="monotone").encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", labelAngle=0, grid=False)),
            y=alt.Y("v:Q", title=y_title, axis=alt.Axis(orient="right")),
            color=alt.Color("구분:N", scale=alt.Scale(domain=list(cols.values()), range=["#F59E0B", "#0F9D8A", "#E5484D", "#8B5CF6"][:len(cols)]),
                            legend=alt.Legend(orient="top", title=None)),
            tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), "구분:N", alt.Tooltip("v:Q", format=",.1f")])
        layers = []
        if shade is not None and len(shade):
            layers.append(alt.Chart(shade).mark_rect(color="#F8B4B8", opacity=.35).encode(x="s:T", x2="e:T"))
        if base is not None:
            layers.append(base.mark_line(color="#3B6FD8", strokeWidth=1.6, interpolate="monotone").encode(
                x="date:T", y=alt.Y("KOSPI:Q", title="KOSPI", scale=alt.Scale(zero=False), axis=alt.Axis(orient="left")),
                tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), alt.Tooltip("KOSPI:Q", format=",.2f")]))
        rlay = [right] + [alt.Chart(pd.DataFrame({"y": [y]})).mark_rule(color=c, strokeDash=[4, 4]).encode(y="y:Q") for y, c in (rules or [])]
        ch = alt.layer(*layers, alt.layer(*rlay)).resolve_scale(y="independent").properties(height=280, title=title)
        st.altair_chart(ch, width="stretch")

    # 20/200일선 하락비율 — 20일선 하락비율 80%↑ 구간 음영(과매도 접근)
    hot = h["down20"] >= 80
    grp = (hot != hot.shift()).cumsum()
    shade = pd.DataFrame([{"s": g["date"].iloc[0], "e": g["date"].iloc[-1] + pd.Timedelta(days=1)} for _, g in h[hot].groupby(grp[hot])])
    dual(h[["date", "down20", "down200"]], {"down200": "200일선 하락비율", "down20": "20일선 하락비율"},
         "20일선 / 200일선 하락비율 (음영 = 20일선 하락비율 80%↑)", "%", shade=shade)
    st.caption("이평선 아래 종목 비율 — 높을수록 약세장. 20일선 90%↑는 통상 과매도권(분할 저가매수는 가치 계좌), 20%↓는 과열권.")
    if h["nh_pct"].notna().any():
        dual(h[["date", "nh_pct", "nl_pct"]], {"nh_pct": "52주 신고가 비율", "nl_pct": "52주 신저가 비율"},
             "52주 신고가 / 신저가 비율", "%")
        last = h.dropna(subset=["net"]).iloc[-1]
        st.caption(f"오늘 신고가 {last['nh']:.0f} · 신저가 {last['nl']:.0f} · 순증 {last['net']:+.0f} — 순증이 양이면 신고가 우세(돌파매매 환경), 음이면 신저가 우세.")
    if h["adr"].notna().any():
        dual(h[["date", "adr"]], {"adr": "ADR(20일)"}, "ADR — 20일 상승 종목 합 ÷ 하락 종목 합 × 100", "ADR",
             rules=[(120, "#E5484D"), (100, "#9CA3AF"), (75, "#1F66C9")])
        st.caption("100 기준선 위면 매수 우위, 120 이상 과열, 75 이하 침체.")
    if dp is not None and len(dp) >= 2:
        d2 = dp.copy()
        d2["date"] = pd.to_datetime(d2["date"])
        d2["예탁금(조)"], d2["신용잔고(조)"] = d2["deposit"] / 10000, d2["credit"] / 10000
        long = d2.melt("date", value_vars=["예탁금(조)", "신용잔고(조)"], var_name="구분", value_name="조")
        st.altair_chart(alt.Chart(long).mark_line(strokeWidth=1.8, point=True).encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", labelAngle=0)),
            y=alt.Y("조:Q", title="조원"), color=alt.Color("구분:N", scale=alt.Scale(range=["#2B7FF0", "#E5484D"]),
                                                       legend=alt.Legend(orient="top", title=None)),
            tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), "구분:N", alt.Tooltip("조:Q", format=".2f")],
        ).properties(height=240, title="증시 자금 — 투자자예탁금 · 신용잔고"), width="stretch")
        st.caption("예탁금 = 주식 사려고 대기 중인 돈 · 신용잔고 = 빚내서 산 돈. 신용잔고/예탁금이 높을수록 반대매매 위험이 커요. 출처: 네이버 금융 증시자금동향.")
    st.caption(f"시장 체력은 전체 상장사가 아니라 보드에 올라온 국내 {int(h['n'].iloc[-1])}종목의 일봉으로 계산한 근사치예요 "
               "(사이드바 종목 범위를 '전체 종목'으로 두면 시장 전체예요 — 기본값).")


def render_market_signal(df: pd.DataFrame):
    _sec_h("🚦 시장 신호", "오닐의 분산일·FTD로 지금 시장이 어디쯤인지 — 상승 추세 · 상승 둔화 · 조정 국면 · 반등 시도")
    d = msig.MKT_DEFAULTS
    with st.expander("⚙️ 기준"):
        c1, c2, c3, c4 = st.columns(4)
        ftd = c1.selectbox("FTD 상승 폭", [1.25, 1.5, 2.0, 1.0], format_func=lambda x: f"+{x}%" + {1.25: " (IBD)", 2.0: " (책 개정판)",
                                                                                              1.0: " (책 초판)"}.get(x, ""), key="ms_ftd")
        day = c2.selectbox("FTD 가장 빠른 날", [4, 3], format_func=lambda x: f"Day {x}" + (" (강한 장)" if x == 3 else ""), key="ms_day")
        corr = c3.selectbox("조정 국면 기준(고점 대비)", [10.0, 8.0, 15.0, 20.0], format_func=lambda x: f"-{x:.0f}%"
                            + (" (하락장)" if x == 20 else ""), key="ms_corr")
        ddp = c4.selectbox("분산일 하락 폭", [0.2, 0.5, 1.0], format_func=lambda x: f"-{x}%" + (" (책)" if x == 0.2 else ""), key="ms_dd")
        brk = st.radio("FTD 깨짐 기준", ["ftd_day", "rally_low"], horizontal=True, key="ms_brk",
                       format_func=lambda x: {"ftd_day": "스승님: 종가가 FTD일 저가 아래 마감(또는 랠리 저점 이탈)",
                                              "rally_low": "IBD: 랠리 저점 이탈만"}[x])
    p = {"ftd_pct": float(ftd), "ftd_day": int(day), "corr_pct": float(corr), "dd_pct": float(ddp)}
    if brk != "ftd_day":
        p["ftd_break"] = brk
    sig = market_signals(p)
    k = st.columns(2)
    for col, (name, m) in zip(k, sig.items()):
        col.markdown(_mkt_card(name, m), unsafe_allow_html=True)
    ms = [m for m in sig.values() if m]
    if not ms:
        st.info("지수 일봉을 받는 중이에요.")
        return
    worst = max(ms, key=lambda m: {"corr": 3, "rally": 2, "press": 1, "up": 0}[m["state"]])
    head, body = msig.action_text(worst)
    st.markdown(f"<div class='verdict'><b>{head}</b><br>{body}</div>", unsafe_allow_html=True)
    try:
        _render_health_charts(df)
    except Exception as _e:  # noqa: BLE001
        st.caption(f"시장 체력 차트를 그리지 못했어요({type(_e).__name__}).")
    if not all(m["has_vol"] for m in ms):
        st.caption("⚠️ 지수 거래량을 못 받은 날이 있어 분산일·FTD 거래량 조건을 일부 건너뛰었어요.")

    pick = st.segmented_control("지수", list(sig), default=list(sig)[0], key="ms_pick", label_visibility="collapsed") or list(sig)[0]
    m = sig.get(pick)
    if m:
        sr = m["series"].tail(250).copy()
        sr["국면"] = sr["state"].map(msig.STATE_TXT)
        base = alt.Chart(sr).encode(x=alt.X("date:T", title=None, axis=alt.Axis(format="%y.%m", labelAngle=0, grid=False)))
        line = base.mark_line(color="#26343E", strokeWidth=1.6).encode(
            y=alt.Y("close:Q", title=None, scale=alt.Scale(zero=False)),
            tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), alt.Tooltip("close:Q", format=",.2f"), "국면:N",
                     alt.Tooltip("dd:Q", title="분산일")])
        band = base.mark_rect(opacity=.13).encode(
            x2="date:T", color=alt.Color("국면:N", scale=alt.Scale(domain=list(msig.STATE_TXT.values()),
                                                                  range=["#1B8A4B", "#E0A100", "#C0262E", "#E8730C"]),
                                         legend=alt.Legend(orient="top", title=None)))
        fd = pd.DataFrame([{"date": pd.Timestamp(f["date"]), "close": float(sr.set_index("date")["close"].get(pd.Timestamp(f["date"]), np.nan)),
                            "결과": f["result"]} for f in m["ftds"] if pd.Timestamp(f["date"]) >= sr["date"].iloc[0]])
        layers = [line]
        if len(fd):
            layers.append(alt.Chart(fd).mark_point(shape="triangle-up", size=140, filled=True, color="#5B47F5").encode(
                x="date:T", y="close:Q", tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d", title="FTD"), "결과:N"]))
        dl = pd.DataFrame([{"date": pd.Timestamp(x["date"]), "close": float(sr.set_index("date")["close"].get(pd.Timestamp(x["date"]), np.nan)),
                            "종류": x["kind"]} for x in m["dd_list"]])
        if len(dl):
            layers.append(alt.Chart(dl).mark_point(shape="triangle-down", size=90, filled=True, color="#C0262E").encode(
                x="date:T", y="close:Q", tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), "종류:N"]))
        st.altair_chart(alt.layer(*layers).properties(height=300, width="container"))
        st.caption("▲ 보라 = FTD · ▼ 빨강 = 지금 살아 있는 분산일 · 배경색 = 그날의 국면")
        t1, t2 = st.tabs([f"📉 분산일 {m['dd']}개", f"🚀 FTD 기록 {len(m['ftds'])}"])
        with t1:
            if m["dd_list"]:
                st.dataframe(pd.DataFrame([{"날짜": f"{pd.Timestamp(x['date']):%Y-%m-%d}", "종류": x["kind"], "등락": x["chg"],
                                            "거래량(전날 대비)": x["vol_x"], "남은 날": f"{x['left']}일"} for x in m["dd_list"]])
                             .style.format({"등락": "{:+.2f}%", "거래량(전날 대비)": "{:.2f}배"}, na_rep="-"),
                             hide_index=True, width="stretch")
            else:
                st.caption("지금 살아 있는 분산일이 없어요(또는 조정·반등 시도 국면이라 세지 않아요).")
            st.caption(f"분산일 = 전날보다 거래량이 늘며 {p['dd_pct']}% 넘게 내린 날 + 정체일(거래량은 늘었는데 0.3% 못 오르고 아래쪽 마감). "
                       "25거래일 지나거나 그 뒤 지수가 그날 종가보다 5% 넘게 오르면 지우고, FTD가 나오면 0으로. "
                       f"한국 보정: 같은 지수의 지난 상승 국면에서 25일 분산일 개수는 보통 {m['q50']:.0f}개, 상위 20%가 {m['q80']:.0f}개 — "
                       "이보다 많으면 '상승 둔화'로 봐요(깡토 백테스트: 책 기준 4~5개는 코스피에서 상승장 아무 날의 87%가 해당해 의미가 약함).")
        with t2:
            fs = msig.ftd_stats(m["ftds"])
            if fs.get("n"):
                st.markdown(f"지난 약 6년 {pick} FTD **{fs['n']}번** 중 60일 안에 안 깨진 것 **{fs['ok']}번({fs['rate']:.0f}%)** · "
                            f"60일 뒤 수익률 중앙값 **{fs['r60']:+.1f}%**" if fs.get("r60") is not None else "")
            if m["ftds"]:
                st.dataframe(pd.DataFrame([{"FTD": f"{pd.Timestamp(f['date']):%Y-%m-%d}", "바닥": f"{pd.Timestamp(f['low_date']):%m/%d}",
                                            "Day": f["day"], "당일": f["chg"], "거래량": f["vol_x"], "바닥까지 하락": f["draw"],
                                            "결과": f["result"] + (f" ({pd.Timestamp(f['fail_date']):%m/%d} {f.get('fail_why') or ''})" if f["fail_date"] is not None else ""),
                                            "5일 뒤": f["r5"], "20일 뒤": f["r20"], "60일 뒤": f["r60"]} for f in m["ftds"]])
                             .style.format({"당일": "{:+.2f}%", "거래량": "{:.2f}배", "바닥까지 하락": "{:.1f}%", "5일 뒤": "{:+.1f}%",
                                            "20일 뒤": "{:+.1f}%", "60일 뒤": "{:+.1f}%"}, na_rep="-")
                             .map(_won_c, subset=["5일 뒤", "20일 뒤", "60일 뒤"]), hide_index=True, width="stretch", height=320)
            st.caption(f"FTD = 조정(고점 -{p['corr_pct']:.0f}%↑) 뒤 가장 낮은 저가 다음 처음 오른 날(랠리 데이) = Day 1, Day {p['ftd_day']} 이후 "
                       f"+{p['ftd_pct']}%↑ 상승 + 거래량 전날보다 증가. 깨짐(실패) = "
                       + ("종가가 FTD일 저가 아래 마감 또는 랠리 저점 이탈(스승님 11/02: 깨지면 정찰병 무조건 매도·초기화). "
                          if p.get("ftd_break", "ftd_day") == "ftd_day" else "그 뒤 랠리 저점 이탈(IBD). ")
                       + 
                       "깡토 백테스트(1990~2026): 하락장 바닥 뒤엔 항상 FTD(코스피 25/25)였지만 하락장 FTD의 절반 가까이는 실패 — FTD는 '허락'이지 '공격'이 아님.")

    # 하락장에서 볼 종목: 견조주 vs 과대낙폭
    st.markdown("#### 🛡️ 버티는 종목 vs 무너진 종목")
    kr = df[df["code"].map(data.is_kr)].copy()
    kr["gap"] = pd.to_numeric(kr["gap"], errors="coerce")
    tv = pd.to_numeric(kr.get("tv20"), errors="coerce") if "tv20" in kr else pd.Series(np.nan, index=kr.index)
    kr = kr[(tv >= 10e8) & (pd.to_numeric(kr["price"], errors="coerce") >= 1000) & kr["gap"].notna()]
    if len(kr) >= 20:
        q90 = kr["gap"].quantile(0.9)
        strong = kr[kr["gap"] >= q90].sort_values(["gap", "rs"], ascending=[False, False]).head(30)
        crash = kr[kr["gap"] <= -60].sort_values("gap").head(30)
        a, b = st.columns(2)
        with a:
            st.markdown(f"**🛡️ 견조주 — 52주 고점에 가장 가까운 상위 10%** ({len(kr[kr['gap'] >= q90])}종목)")
            st.dataframe(strong[["name", "group", "gap", "rs", "change"]].rename(columns={"name": "종목", "group": "분류", "gap": "고점 대비",
                                                                                        "rs": "RS", "change": "오늘"})
                         .style.format({"고점 대비": "{:+.1f}%", "RS": "{:.0f}", "오늘": "{:+.2f}%"}, na_rep="-").map(_won_c, subset=["오늘"]),
                         hide_index=True, width="stretch", height=320)
        with b:
            st.markdown(f"**⚠️ 과대낙폭 — 고점 대비 -60% 넘게** ({int((kr['gap'] <= -60).sum())}종목)")
            if len(crash):
                st.dataframe(crash[["name", "group", "gap", "rs", "change"]].rename(columns={"name": "종목", "group": "분류", "gap": "고점 대비",
                                                                                           "rs": "RS", "change": "오늘"})
                             .style.format({"고점 대비": "{:+.1f}%", "RS": "{:.0f}", "오늘": "{:+.2f}%"}, na_rep="-").map(_won_c, subset=["오늘"]),
                             hide_index=True, width="stretch", height=320)
            else:
                st.caption("고점 대비 -60% 넘게 빠진 종목이 없어요.")
        st.caption("깡토 백테스트(2018.10~2026.10, 하락장 날 56번): 과대낙폭(하위 10%, 평균 -67%)은 1개월 반등이 컸지만 1년 뒤 중앙값 -19.9%·오른 비율 29%. "
                   "견조주(상위 10%, 평균 -8%)는 1년 +16.7%, FTD 뒤 반년은 17번 중 15번 과대낙폭을 앞섬. 과대낙폭을 산다면 짧게·나올 자리 먼저·물타기 금지. "
                   "거래대금 20일 평균 10억↑·주가 1,000원↑ 종목만.")
    _views_box_kt()
    _views_box_kq(("시장", "재진입", "정찰병", "핵심"))


def _views_box_kq(keys: tuple[str, ...] | None = None, title: str = "📚 관점 노트 — 깡토 급락장 Q&A(2026.10)"):
    with st.expander(title):
        for k, t, x in views.KQ_VIEWS:
            if keys is None or k in keys:
                st.markdown(f"- **{t}** — {x}")
        st.caption(f"출처: {views.KQ_SRC} · 효석 원칙(리스크관리 > 멘탈 > 종목 > 타점)이 항상 우선이고, 이 관점은 재량 참고예요.")


def _views_box_kt():
    with st.expander("📚 관점 노트 — 깡토(분산일·FTD·하락장) × 리 태너"):
        for k, t, x in views.KT_VIEWS:
            st.markdown(f"- **{t}** — {x}")
        for k, t, x in views.LT_VIEWS:
            if k in ("시장",):
                st.markdown(f"- **[리 태너] {t}** — {x}")
        st.caption(f"출처: {views.KT_SRC} · {views.LT_SRC}")


# ─────────────────────────── 🗺️ 큰 그림: AI · 비AI · 그외 → 테마 ───────────────────────────
BP_CSS = """
<style>
.bp-row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.8rem;margin:.2rem 0 1rem}
.bp-card{background:#fff;border:1px solid #ECEEF5;border-radius:16px;padding:.9rem 1rem;box-shadow:0 1px 2px rgba(16,24,40,.04),0 4px 18px rgba(91,71,245,.05);min-width:0}
.bp-h{display:flex;justify-content:space-between;align-items:baseline;gap:.4rem;margin-bottom:.15rem}
.bp-h b{font-size:1.12rem;font-weight:850;color:#111827}
.bp-h span{font-size:1.02rem;font-weight:850}
.bp-s{font-size:.76rem;color:#6B7280;margin-bottom:.55rem}
.bp-t{display:grid;grid-template-columns:minmax(0,1.3fr) 64px minmax(0,1fr);gap:.5rem;align-items:center;padding:.45rem 0;border-top:1px solid #F1F3F8}
.bp-t:first-of-type{border-top:none}
.bp-t .n{font-weight:800;font-size:.9rem;color:#111827}
.bp-t .n small{display:block;font-weight:600;font-size:.7rem;color:#9CA3AF;margin-top:.05rem}
.bp-t .c{font-weight:850;font-size:.9rem;text-align:right;white-space:nowrap}
.bp-t .m{font-size:.72rem;color:#4B5563;line-height:1.35;min-width:0}
.bp-t .m i{font-style:normal;color:#9CA3AF}
.bp-bar{height:5px;border-radius:5px;background:#EEF1F6;margin-top:.25rem;overflow:hidden}
.bp-bar div{height:100%;border-radius:5px}
.bp-hot{display:inline-block;font-size:.66rem;font-weight:800;color:#C0262E;background:#FDECEC;border-radius:6px;padding:.03rem .35rem;margin-left:.25rem}
@media (max-width:900px){.bp-row{grid-template-columns:minmax(0,1fr)}}
</style>
"""


def _bp_cards(s: pd.DataFrame, top_n: int | None = None) -> str:
    """영역 3칸 카드(테마 줄마다 등락 중앙값 · 오른 비율 막대 · 신고가 · 대장)."""
    bs = bigpicture.bucket_summary(s)
    cards = []
    for b, em, themes in bigpicture.BIG:
        g = s[s["bucket"] == b].set_index("theme")
        info = bs.get(b)
        if not info:
            continue
        col = UP if (info["chg"] or 0) > 0 else (DOWN if (info["chg"] or 0) < 0 else "#6B7280")
        rows = []
        order = [t for t in themes if t in g.index]
        if top_n:
            order = list(g.loc[order].sort_values("score", ascending=False).index[:top_n])
        for t in order:
            r = g.loc[t]
            ch = r["chg"]
            chs = "-" if ch is None or ch != ch else f"{ch:+.1f}%"
            ccol = UP if (ch or 0) > 0 else (DOWN if (ch or 0) < 0 else "#6B7280")
            up = r["up"] or 0
            hot = '<span class="bp-hot">신고가 확산</span>' if r["nh5"] >= 2 else ""
            lead = f"대장 {r['leader']}" if r["leader"] else ""
            best = f"오늘 최강 {r['best']} {r['best_chg']:+.1f}%" if r["best"] and r["best_chg"] is not None else ""
            rows.append(f'<div class="bp-t"><div class="n">{html.escape(t)}{hot}<small>{int(r["n"])}종목 · 신고가 오늘 {int(r["nh0"])} · 5일 {int(r["nh5"])}'
                        + (f' · 20일선 위 {r["a20"]:.0f}%' if r["a20"] is not None else "") + '</small>'
                        f'<div class="bp-bar"><div style="width:{up:.0f}%;background:{ccol}"></div></div></div>'
                        f'<div class="c" style="color:{ccol}">{chs}</div>'
                        f'<div class="m">{html.escape(lead)}<br><i>{html.escape(best)}</i></div></div>')
        bchg = "-" if info["chg"] is None else f"{info['chg']:+.1f}%"
        cards.append(f'<div class="bp-card"><div class="bp-h"><b>{em} {b}</b><span style="color:{col}">'
                     f'{bchg}</span></div>'
                     f'<div class="bp-s">오른 테마 {info["n_up"]}/{info["n"]} · 최근 5일 신고가 {info["nh5"]} · 막대 = 테마 안 오른 종목 비율</div>'
                     + "".join(rows) + '</div>')
    return BP_CSS + f'<div class="bp-row">{"".join(cards)}</div>'


def render_bigpicture(df: pd.DataFrame):
    _sec_h("🗺️ 큰 그림", "시장을 AI · 비AI · 그외 영역으로 먼저 나누고, 그 안에서 어떤 테마에 돈이 도는지 봐요")
    c1, c2 = st.columns([1, 1])
    scope = c1.segmented_control("범위", ["국내", "국내+해외"], default="국내", key="bp_scope", label_visibility="collapsed") or "국내"
    sort = c2.segmented_control("정렬", ["분류 순서", "강한 순"], default="분류 순서", key="bp_sort", label_visibility="collapsed") or "분류 순서"
    d = df if scope == "국내+해외" else df[df["code"].map(data.is_kr)]
    s = tab_memo("bigpicture", (scope, len(d)), lambda: bigpicture.summary(d, recent_days))
    if s.empty:
        st.info("표를 계산하는 중이에요.")
        return
    st.markdown(_bp_cards(s if sort == "분류 순서" else s.sort_values("score", ascending=False)), unsafe_allow_html=True)
    top = s.sort_values("score", ascending=False).head(5)
    st.caption("강한 테마 TOP 5 (오늘 등락 + 최근 신고가 확산 + 20일선 위 비율): "
               + " · ".join(f"{r.theme}({r.bucket}) {r.chg:+.1f}%" for r in top.itertuples() if r.chg is not None)
               + " — 등락은 테마 안 종목 등락률의 중앙값, 여러 테마에 걸친 종목은 각 테마에 모두 들어가요.")

    st.markdown("##### 테마 안 종목 보기")
    th = st.selectbox("테마", bigpicture.THEME_ORDER, key="bp_theme",
                      format_func=lambda t: f"{bigpicture.BUCKET_OF[t]} · {t}")
    t = bigpicture.tag(d)
    v = t[t["themes"].map(lambda xs: th in xs)].copy()
    if v.empty:
        st.info("이 테마에 해당하는 종목이 지금 범위에 없어요.")
        return
    v = v.sort_values(["days_since_high", "rs"], ascending=[True, False], na_position="last")
    tb = pd.DataFrame({"종목": v["name"] + " · " + v["code"], "차트": "?chart=" + v["code"], "세부 분류": v["group"],
                       "현재가": pd.to_numeric(v["price"], errors="coerce"), "등락률": pd.to_numeric(v["change"], errors="coerce"),
                       "신고가까지": pd.to_numeric(v["to_high"], errors="coerce"),
                       "신고가 뒤(일)": pd.to_numeric(v["days_since_high"], errors="coerce"),
                       "RS": pd.to_numeric(v["rs"], errors="coerce"),
                       "다른 테마": v["themes"].map(lambda xs: " · ".join(x for x in xs if x != th))})
    st.dataframe(tb.style.format({"현재가": "{:,.0f}", "등락률": "{:+.2f}%", "신고가까지": "{:.1f}%", "신고가 뒤(일)": "{:.0f}", "RS": "{:.0f}"},
                                 na_rep="-").map(_won_c, subset=["등락률"]),
                 hide_index=True, width="stretch", height=min(560, 36 * (len(tb) + 1) + 4),
                 column_config={"차트": st.column_config.LinkColumn("차트", display_text="🕯️")})
    with st.expander("ℹ️ 분류 기준"):
        for b, em, themes in bigpicture.BIG:
            st.markdown(f"**{em} {b}** — " + " · ".join(themes))
        st.caption("세부 분류 → 테마 지도는 bigpicture.py. 한 종목이 여러 테마에 걸치면(예: 삼성전기 = 반도체소부장·MLCC·유리기판) 모두 셉니다.")


# ─────────────────────────── 🌙 종가배팅: 4인 관점(M · K · C · D) ───────────────────────────
ZB_CSS = """
<style>
.zb-top{display:grid;grid-template-columns:1.1fr 1fr;gap:.8rem;margin:.2rem 0 .8rem}
.zb-box{background:#fff;border:1px solid #ECEEF5;border-radius:14px;padding:.75rem .9rem}
.zb-box b{font-size:.98rem;color:#111827}.zb-box p{margin:.25rem 0 0;font-size:.86rem;color:#374151;line-height:1.55}
.zb-box.sum{border-color:#F3C77A;background:#FFFBF2}
.zb-hl{color:#B45309;font-weight:800}
.zb-g{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:.6rem;margin:.2rem 0 .4rem}
.zb-c{background:#fff;border:1px solid #ECEEF5;border-radius:14px;padding:.65rem .75rem;min-width:0}
.zb-c .h{display:flex;justify-content:space-between;align-items:center;margin-bottom:.35rem}
.zb-c .h b{font-size:.95rem;color:#111827;display:flex;align-items:center;gap:.35rem}
.zb-c .h b i{font-style:normal;width:22px;height:22px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;
             color:#fff;font-size:.72rem;font-weight:900}
.zb-c .h span{font-size:.72rem;font-weight:800;border-radius:6px;padding:.1rem .45rem;background:#F3F4F6}
.zb-c div.l{font-size:.82rem;line-height:1.55;color:#374151}
.zb-c div.l.ok{color:#15803D}.zb-c div.l.no{color:#C0262E}.zb-c div.l.q{color:#6B7280}
.zb-t{width:100%;border-collapse:collapse;font-size:.84rem}
.zb-t th,.zb-t td{border-bottom:1px solid #F1F3F8;padding:.5rem .55rem;text-align:left;vertical-align:top;line-height:1.5}
.zb-t th{background:#F7F7FB;color:#6B7280;font-weight:700}
.zb-t td.sec{color:#B45309;font-weight:850;background:#FFFBF2}
.zb-t td.k{color:#6B7280;font-weight:700;white-space:nowrap}
.zb-dot{display:inline-flex;width:18px;height:18px;border-radius:50%;color:#fff;font-size:.66rem;font-weight:900;align-items:center;justify-content:center;margin-right:.25rem}
@media (max-width:900px){.zb-top{grid-template-columns:1fr}.zb-g{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:520px){.zb-g{grid-template-columns:1fr}}
</style>
"""


def _zb_cards(ck: dict) -> str:
    out = []
    for k, items in ck.items():
        v = zongbae.VIEWS[k]
        lab, col = zongbae.verdict(items)
        rows = "".join(f'<div class="l {"ok" if s == "✓" else ("no" if s == "✕" else "q")}">{"✓" if s == "✓" else ("×" if s == "✕" else "?")} '
                       f'{html.escape(t)}</div>' for s, t in items)
        out.append(f'<div class="zb-c"><div class="h"><b><i style="background:{v["color"]}">{k}</i>'
                   f'{"마스터" if k == "M" else k + " 관점"}</b><span style="color:{col}">{lab}</span></div>{rows}</div>')
    return f'<div class="zb-g">{"".join(out)}</div>'


def _zb_table() -> str:
    head = "".join(f'<th><span class="zb-dot" style="background:{v["color"]}">{k}</span>{"마스터(M)" if k == "M" else k}</th>'
                   for k, v in zongbae.VIEWS.items())
    body = []
    for lab, key in zongbae.ROWS:
        if key is None:
            body.append(f'<tr><td class="sec" colspan="5">{lab}</td></tr>')
        else:
            body.append(f'<tr><td class="k">{lab}</td>' + "".join(f"<td>{html.escape(v[key])}</td>" for v in zongbae.VIEWS.values()) + "</tr>")
    return (f'<div style="overflow-x:auto"><table class="zb-t"><thead><tr><th>항목</th>{head}</tr></thead><tbody>{"".join(body)}</tbody></table></div>')


def render_zongbae(df: pd.DataFrame):
    _sec_h("🌙 종가배팅", "4인 관점(M 마스터 · K · C · D)으로 오늘 종목을 자동 점검 — 큰 거래대금 · 신고가 자리 · 장 막판 진입 · 다음날 짧게")
    st.markdown(ZB_CSS, unsafe_allow_html=True)
    now = data.now_kst()
    hm = now.hour * 60 + now.minute
    before_cut = now.weekday() < 5 and hm < 14 * 60 + 40
    kind, why, fit = zongbae.market_type(load_overview(), df)
    if hm < 14 * 60 + 30 and now.weekday() < 5:
        clock = f"지금 {now:%H:%M} — 아직 진입 시각 전(C 14:30 · M·K 14:40 · D 15:00). 지금은 후보를 고르는 시간"
    elif hm < 15 * 60 + 30 and now.weekday() < 5:
        clock = f"지금 {now:%H:%M} — 진입 시간대(C 14:30↑ · M·K 14:40↑ · D 15:00↑). 고가 근처에서 버티는지 확인"
    else:
        clock = f"지금 {now:%H:%M} — 장 마감 뒤. D는 애프터장 19:00~19:30, 나머지는 내일 아침 정리 계획 점검"
    st.markdown(f'<div class="zb-top"><div class="zb-box"><b>📊 오늘 장세: {html.escape(kind)}</b><p>{html.escape(why)}</p>'
                f'<p>잘 맞는 장세 — 재료·차트형(M·K) = 테마주 장세 · 수급형(C·D) = 지수 상승장</p></div>'
                f'<div class="zb-box"><b>⏰ 시간</b><p>{html.escape(clock)}</p>'
                '<p>종배는 <span class="zb-hl">종배 전용 계좌</span> — 추세 계좌와 섞지 않아요. 다음날 짧게 · 빠른 손절이 공통 원칙.</p></div></div>',
                unsafe_allow_html=True)

    c1, c2 = st.columns([1, 1])
    min_chg = c1.slider("후보: 오늘 등락 %↑", 3.0, 15.0, 5.0, 0.5, key="zb_chg")
    min_tv = c2.slider("후보: 거래대금 억↑", 100, 1500, 300, 50, key="zb_tv")
    cand = zongbae.candidates(df, min_chg, min_tv)
    t1, t2 = st.tabs(["🔎 오늘 후보 자동 점검", "📋 4인 비교표 · 두 갈래 · 공통"])
    with t1:
        if cand.empty:
            st.info("조건에 맞는 오늘 후보가 없어요. 등락·거래대금 기준을 낮춰 보세요.")
        else:
            codes = tuple(cand["code"].head(40))
            try:
                bgt = _TRENDS_BG.get("v") or {}
                # ⚡ 보드 수급(뒤에서 받아 둔 것) + 후보만 종목별로 기억해 둔 수급. 처음 보는 후보는 뒤에서 받고 잠깐 '확인 중'
                trends = {**bgt, **per_code_swr("trend", [c for c in codes if bgt.get(c) is None], 600,
                                                lambda cs: data.fetch_stock_trends(cs), cold_frac=0.8)}
            except Exception:  # noqa: BLE001
                trends = _TRENDS_BG.get("v") or {}
            grp_hot = cand.groupby("group").size()
            rows, cks = [], {}
            for r in cand.head(40).to_dict("records"):
                fl = data.trend_summary(trends.get(r["code"])) if trends.get(r["code"]) is not None else None
                ck = zongbae.checks(r, fl, bool(grp_hot.get(r["group"], 0) >= 2), before_cut)
                cks[r["code"]] = (r, ck)
                v = {k: zongbae.verdict(x)[0] for k, x in ck.items()}
                gp = zongbae.gap_pct(r)
                rows.append({"종목": f"{r['name']} · {r['code']}", "차트": f"?chart={r['code']}", "분류": r["group"],
                             "등락률": r["change"], "거래대금(억)": (r.get("tv_live") or 0) / 1e8, "시가갭": gp,
                             "시총(억)": (r.get("cap_krw") or 0) / 1e8, "종가 위치": r.get("dcr_today"),
                             "M": v["M"], "K": v["K"], "C": v["C"], "D": v["D"],
                             "_n": sum(1 for x in v.values() if x == "가까움")})
            tb = pd.DataFrame(rows).sort_values(["_n", "거래대금(억)"], ascending=False).drop(columns="_n")
            colmap = {"가까움": "background-color:#E9F7EE;color:#15803D;font-weight:700",
                      "수급 보면 됨": "background-color:#FFF7E8;color:#B45309;font-weight:700",
                      "하나 부족": "color:#B45309", "멀어요": "color:#9CA3AF"}
            st.dataframe(tb.style.format({"등락률": "{:+.2f}%", "거래대금(억)": "{:,.0f}", "시가갭": "{:+.1f}%", "시총(억)": "{:,.0f}",
                                          "종가 위치": "{:.0f}%"}, na_rep="-")
                         .map(lambda x: colmap.get(x, ""), subset=["M", "K", "C", "D"]).map(_won_c, subset=["등락률"]),
                         hide_index=True, width="stretch", height=min(520, 36 * (len(tb) + 1) + 4),
                         column_config={"차트": st.column_config.LinkColumn("차트", display_text="🕯️")})
            st.caption("가까움 = 안 맞는 조건(×) 없음 · 수급 보면 됨 = 수급(?)만 남음 · 하나 부족 = × 1개 · "
                       "종가 위치 = 오늘 고가~저가 중 현재가 위치(100%면 고가 마감). 프로그램 매매·분봉 조건은 보드에 없어 HTS로 확인.")
            pick = st.selectbox("종목 자세히", list(tb["종목"]), key="zb_pick")
            code = pick.split(" · ")[-1]
            r, ck = cks[code]
            st.markdown(f'<div class="zb-box sum"><b>🕒 한 줄 정리 (자동)</b><p>{html.escape(zongbae.summary_line(r, ck))}</p></div>',
                        unsafe_allow_html=True)
            st.markdown(_zb_cards(ck), unsafe_allow_html=True)
            st.caption("✓ 맞음 · × 안 맞음 · ? 자료 연결 뒤 자동(수급) 또는 HTS 확인 · 공부용 비교이며 매매 판단이 아니에요.")
    with t2:
        st.markdown(_zb_table(), unsafe_allow_html=True)
        st.markdown("".join(f'<div class="zb-box" style="margin-top:.6rem"><b>{html.escape(a)} — {html.escape(b)}</b><p>{html.escape(c)}</p></div>'
                            for a, b, c in zongbae.TWO_WAYS), unsafe_allow_html=True)
        st.markdown(f'<div class="zb-box" style="margin-top:.6rem"><b>4인 공통</b><p>{" · ".join(zongbae.COMMON)}</p></div>',
                    unsafe_allow_html=True)
        st.caption("2026-10-17 강의 정리 · 숫자는 강의 기준 '대략'이며 절대 조건이 아니에요.")


def render_early(df: pd.DataFrame, histories: dict, quotes: dict, fins_all=None):
    _sec_h("🎯 초기 매수", "리 태너 — 표준 피벗보다 싸게 사는 자리: 하락 추세선 돌파 · 손잡이 저점(조용한 거래량) · Shakeout +3")
    d = msig.EE_DEFAULTS
    with st.expander("⚙️ 기준"):
        c1, c2, c3, c4 = st.columns(4)
        rs_min = c1.number_input("RS 최소", 50, 99, 70, key="ee_rs")
        shake = c2.selectbox("Shakeout 회복 폭(첫 저점 +)", [5.0, 3.0, 10.0], format_func=lambda x: f"+{x:.0f}%", key="ee_shake",
                             help="태너: 30달러 미만 +10%, 30~60달러 +3달러(약 5~10%), 60달러 초과 +5%")
        near = c3.number_input("피벗까지 최대 거리(%)", 3.0, 30.0, d["near_pivot"], 1.0, key="ee_near")
        need_op = c4.toggle("올해 영업이익 증가만", value=True, key="ee_op")
    p = {"shake_pct": float(shake), "near_pivot": float(near)}
    sig = market_signals()
    mk = [m for m in sig.values() if m]
    states = " · ".join(f"{n} {m['em']} {m['state_txt']}" for n, m in sig.items() if m)
    bad_mkt = any(m["state"] in ("corr", "rally") for m in mk)
    today = data.now_kst().date()
    rows = []
    with st.spinner("베이스 안 초기 매수 자리 찾는 중…"):
        for r in df[df["code"].map(data.is_kr)].to_dict("records"):
            if (r.get("rs") or 0) < rs_min:
                continue
            hist = (histories.get(r["code"]) or (None, None, None))[1]
            if hist is None or len(hist) < 120:
                continue
            try:
                dd_, o_, h_, l_, c_, v_ = data._session_bars(hist, quotes.get(r["code"]), today)
                res = msig.early_entry(dd_, o_, h_, l_, c_, v_, p)
            except Exception:  # noqa: BLE001
                res = None
            if res:
                og = data.op_growth((fins_all or {}).get(r["code"]))
                if need_op and og.get("op_up") is not True:
                    continue
                rows.append({**r, **res, "op_txt": og.get("op_txt")})
    tiles = [_tile(not bad_mkt if mk else None, "시장 국면", states or "-"), _tile(True if rows else None, "초기 매수 신호", f"{len(rows)}")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    if bad_mkt:
        st.warning("조정·반등 시도 국면이 있어요 — 태너도 FTD 전엔 새 매수를 아주 작게(또는 쉬고), 원칙상 60일선 아래면 쉬는 장이에요. 아래는 공부·대기용.")
    if not rows:
        st.caption("지금은 조건에 맞는 초기 매수 자리가 없어요.")
    else:
        t = pd.DataFrame([{"종목": f"{x['name']} · {x['code']}", "신호": x["ee_kind"], "현재가": x["price"], "표준 피벗": x["ee_pivot"],
                           "피벗보다 싸게": x["ee_below"], "손절(-7%)": x["ee_stop"], "베이스 깊이": x["ee_depth"], "베이스 길이": x["ee_len"],
                           "거래량(3일/50일)": x["ee_dry"], "RS": x.get("rs"), "영업이익": x.get("op_txt"), "분류": x.get("group"),
                           "근거": x["ee_why"]} for x in sorted(rows, key=lambda x: -(x.get("rs") or 0))])
        st.dataframe(t.style.format({"현재가": "{:,.0f}", "표준 피벗": "{:,.0f}", "피벗보다 싸게": "{:.1f}%", "손절(-7%)": "{:,.0f}",
                                     "베이스 깊이": "-{:.0f}%", "베이스 길이": "{:.0f}일", "거래량(3일/50일)": "{:.2f}배", "RS": "{:.0f}"}, na_rep="-"),
                     hide_index=True, width="stretch", height=420, column_config={"종목": st.column_config.Column(pinned=True)})
    st.caption("표준 피벗 = 베이스 왼쪽 고점(최근 15~65거래일). 초기 매수 = 그보다 낮은 가격에서 먼저 사는 자리 — 같은 7% 손절이어도 손절가가 낮아져 "
               "정상 흔들림에 덜 털려요. 태너는 돌파 거래량(+50%)을 확인하기 전에, 미리 정한 가격에 스톱 주문으로 사요. "
               "실패하면 7%까지 기다리지 않고 2~3%에서도 정리. 효석 원칙(주도섹터·RS·영업이익·시장 60일선)과 같이 보세요. 매수 권유가 아니에요.")
    with st.expander("📚 관점 노트 — 리 태너(오닐 CAN SLIM)"):
        for k, tt, x in views.LT_VIEWS:
            st.markdown(f"- **{tt}** — {x}")
        st.caption(f"출처: {views.LT_SRC}")


def render_buy(df: pd.DataFrame, quotes: dict):
    """내 매매 원칙을 모두 통과한 국내 종목. 산업·태그 필터와 관계없이 보드 전체에서 찾아요."""
    _sec_h("🎯 매수 후보", "내 원칙을 모두 통과한 국내 종목만")
    p = _buy_params()
    hist = load_indexes()
    parts, oks, up20 = [], [], {}
    for name, sym in data.MARKETS.items():
        sm = data.index_summary(hist.get(sym, (data.empty_frame(), None))[0])
        ok = None if not sm or sm.get("above60") is None else bool(sm["above60"])
        oks.append(ok)
        up20[name] = None if not sm else sm.get("above20")
        parts.append(f"{name} " + ("-" if ok is None else f"60일선 {'위' if ok else '아래'} {sm['dist60']:+.1f}%"))
    market_ok = None if None in oks else all(oks)
    idx_rs = {name: data.index_rs(hist.get(sym, (data.empty_frame(), None))[0], df).get("rs")
              for name, sym in data.MARKETS.items()}
    market_text = " · ".join(parts)
    leaders = {g for g, _ in lead_groups(df)}
    intraday = data.market_status(quotes).startswith("장중")

    pre = data.buy_screen(df, market_ok, market_text, leaders, p, fins=None, intraday=intraday, idx_rs=idx_rs)
    res = pd.DataFrame()
    if not pre.empty:
        codes = tuple(pre["code"])
        with st.spinner("후보 실적 확인 중…"):
            fins = data.fetch_financials_many(codes)
        res = data.buy_screen(df[df["code"].isin(codes)], market_ok, market_text, leaders, p, fins=fins,
                              intraday=intraday, idx_rs=idx_rs)
    counts = res["tier"].value_counts() if not res.empty else pd.Series(dtype=int)
    idx_txt = " · ".join(f"{n} {'✓' if o else ('✕' if o is False else '?')}" for n, o in zip(data.MARKETS, oks))
    tiles = [
        _tile(market_ok, "시장 60일선", idx_txt),
        _tile(bool(leaders), "주도섹터", f"{len(leaders)}개"),
        _tile(True if counts.get("매수 가능", 0) else None, "✅ 매수 가능", f"{counts.get('매수 가능', 0)}"),
        _tile(None, "⏳ 종가 확인 · ⚠️ 1개 미충족", f"{counts.get('종가 확인', 0)} · {counts.get('1개 미충족', 0)}"),
    ]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    if market_ok is False:
        st.error(f"⛔ 본매매 쉬는 구간 — 코스피·코스닥 둘 다 60일선 위일 때만 유닛으로 사요. "
                 f"원칙을 모두 통과한 종목(⛔ 시장 대기)은 정찰병 크기(계좌 약 {scout.SCOUT_WEIGHT:.0f}%)만 — 수량도 그 크기로 보여줘요.")

    render_leaders(df, leaders)
    if res.empty:
        st.caption("원칙에 맞는 종목도, 하나만 빠지는 종목도 지금은 없어요.")
        return
    trends = data.fetch_stock_trends(tuple(res["code"]))
    labels = dict(data.BUY_RULES)
    rows = []
    for x in res.itertuples():
        r, c = x.row, x.checks
        mk_up = True if up20 and all(v is True for v in up20.values()) else None     # 코스피·코스닥 둘 다 20일선 위
        plan = data.position_plan(float(r["price"]), r.get("atr_pct"), p["equity"],
                                  {**p, "mkt_up20": mk_up, "scout_pct": scout.SCOUT_WEIGHT if x.tier == "시장 대기" else None})
        sm = data.trend_summary(trends.get(x.code))
        rows.append({
            "상태": f"{BUY_TIER_STYLE[x.tier][1]} {x.tier}", "종목": x.name,
            "섹터 순위": c["top"][1].split(" (")[0].split("/")[0],
            "현재가": r["price"], "신고가까지": r.get("to_high"), "돌파": _bo_full(r.to_dict()),
            "손절가": plan["stop_price"], "3R 목표가": plan["target_price"],
            "수량": plan["shares"], "매수금액": plan["amount"],
            "유닛": "정찰병" if plan.get("scout") else
            ((f"{plan.get('unit_level')}/{plan.get('units')}" + (" (시장 +1)" if plan.get("mkt_unit") else ""))
             if plan.get("unit_level") else ("시장 +1" if plan.get("mkt_unit") else "-")),
            "미충족": ", ".join(labels[k].split("(")[0] for k in x.fails) or "-",
            "등락률": r["change"], "RS": r.get("rs"), "ADX": r.get("adx"), "20일선 이격": r.get("dist_ma20"),
            "돌파일 거래량": r.get("bo_vol_ratio"), "DCR": r.get("bo_dcr"), "손절폭": plan["stop_pct"],
            "외국인 5일(억)": sm["flow5_외국인"], "기관 5일(억)": sm["flow5_기관"], "끌고 가기": _hold_short(r),
            "분류": x.group, "메모": "HTF — 리스크 타이트" if r.get("htf") else "",
        })
    view = pd.DataFrame(rows)
    base_cols = ["상태", "종목", "섹터 순위", "현재가", "신고가까지", "돌파", "손절가", "3R 목표가"] + \
        (["수량", "매수금액", "유닛"] if p["equity"] else []) + ["미충족"]
    if not st.toggle("지표 자세히", key="buy_detail"):
        view = view[base_cols]
    elif not p["equity"]:
        view = view.drop(columns=["수량", "매수금액", "유닛"])
    fmt = {"현재가": "{:,.0f}", "등락률": "{:+.2f}%", "신고가까지": "{:+.1f}%", "RS": "{:.0f}", "ADX": "{:.0f}",
           "20일선 이격": "{:+.1f}%", "돌파일 거래량": "{:.1f}배", "DCR": "{:.0f}%", "손절가": "{:,.0f}",
           "손절폭": "{:.1f}%", "3R 목표가": "{:,.0f}", "수량": "{:,.0f}주", "매수금액": "{:,.0f}",
           "외국인 5일(억)": _eok_num, "기관 5일(억)": _eok_num}
    sty = view.style.format({k: v for k, v in fmt.items() if k in view.columns}, na_rep="-") \
        .map(lambda v: f"color: {BUY_TIER_STYLE[v.split(' ', 1)[1]][0]}; font-weight: 700", subset=["상태"]) \
        .map(_bo_color, subset=["돌파"]).map(_to_high_color, subset=["신고가까지"])
    for col in ("등락률", "외국인 5일(억)", "기관 5일(억)"):
        if col in view.columns:
            sty = sty.map(lambda v: "" if pd.isna(v) or v == 0 else f"color: {UP if v > 0 else DOWN}", subset=[col])
    st.dataframe(sty, hide_index=True, height=min(520, 36 * (len(view) + 1) + 4),
                 column_config={"종목": st.column_config.Column(pinned=True),
                                "돌파": st.column_config.Column(help=BO_FULL_HELP)})

    good = res[res["tier"].isin(["매수 가능", "종가 확인", "시장 대기"])]
    for x in good.itertuples():
        with st.expander(f"{BUY_TIER_STYLE[x.tier][1]} {x.name} · 조건 체크"):
            st.markdown('<div class="tiles">' + "".join(
                _tile(x.checks[k][0], lab.split("(")[0], x.checks[k][1][:22]) for k, lab in data.BUY_RULES) + "</div>",
                unsafe_allow_html=True)
            if x.tier == "종가 확인":
                st.caption("오늘 장중 돌파 — 종가가 직전 52주 최고가 위에서 마감하는지 확인.")
    with st.expander("ℹ️ 표 읽는 법"):
        st.markdown(f"- ⏳ 종가 확인 = 오늘 장중 돌파 · ⛔ 시장 대기 = 종목은 통과, 지수가 60일선 아래 → 정찰병 크기(계좌 약 {scout.SCOUT_WEIGHT:.0f}%)만 · ⚠️ 1개 미충족 = 관심 종목(매수 대상 아님)\n"
                    "- 손절가 = 현재가 기준 1R(8%, ATR이 8% 이상이면 ATR) · 수량 = 계좌 1.5% 위험 안에서 3유닛 중 지금 단계(코스피·코스닥이 모두 20일선 위면 시장 유닛 +1) · 3R 목표가에서 절반 익절\n"
                    "- 해외 종목은 제외 · 종목별 수급의 연기금·투신은 기관 합계에 포함 · 마지막 확인은 HTS 차트로")


def _mem_census():
    """살아 있는 파이썬 객체를 종류별로 세고, 큰 표(DataFrame)를 찾아요."""
    import collections
    import sys as _sys
    gc.collect()
    objs = gc.get_objects()
    cnt, shallow = collections.Counter(), collections.Counter()
    frames = []
    for o in objs:
        tn = type(o).__name__
        cnt[tn] += 1
        try:
            shallow[tn] += _sys.getsizeof(o)
        except TypeError:
            pass
        if tn == "DataFrame":
            try:
                frames.append((int(o.memory_usage(deep=True).sum()), o.shape, list(o.columns[:4])))
            except Exception:
                pass
    frames.sort(key=lambda x: -x[0])
    st.caption(f"객체 {len(objs):,}개 · 파이썬 작은 블록 {_sys.getallocatedblocks():,}개 · 표 {len(frames):,}개 합계 "
               f"{sum(f[0] for f in frames) / 1e6:,.0f}MB")
    st.caption("많은 종류: " + " · ".join(f"{k} {v:,}개({shallow[k] / 1e6:,.0f}MB)" for k, v in cnt.most_common(10)))
    st.caption("큰 표: " + " · ".join(f"{b / 1e6:,.1f}MB {sh} {cols}" for b, sh, cols in frames[:8]))
    wref = collections.Counter()
    fn_names = collections.Counter()
    for o in objs:
        tn = type(o).__name__
        if tn == "ReferenceType":
            try:
                r = o()
                wref["(사라짐)" if r is None else type(r).__name__] += 1
            except Exception:
                pass
        elif tn == "function":
            fn_names[getattr(o, "__qualname__", "?")] += 1
    ths = threading.enumerate()
    tn = collections.Counter(re.sub(r"[-_ ]?\d+.*$", "", t.name) or t.name for t in ths)
    th_objs = sum(1 for o in objs if isinstance(o, threading.Thread))
    st.caption(f"살아 있는 스레드 {len(ths):,}개 · 스레드 객체 {th_objs:,}개 · " + " · ".join(f"{k} {v:,}" for k, v in tn.most_common(6)))
    dead_th = [o for o in objs if isinstance(o, threading.Thread) and not o.is_alive()]
    holders = collections.Counter()
    for t in dead_th[:20]:
        for r in gc.get_referrers(t):
            if r is objs or r is dead_th:
                continue
            if isinstance(r, dict):
                holders["dict" + str(sorted(map(str, r.keys()))[:3])] += 1
            elif isinstance(r, (list, set, tuple)):
                owners = [type(x).__name__ + (str(sorted(map(str, x.keys()))[:2]) if isinstance(x, dict) else "")
                          for x in gc.get_referrers(r) if x is not objs and x is not dead_th][:2]
                holders[f"{type(r).__name__}(len {len(r)})<-{owners}"] += 1
            else:
                holders[type(r).__name__] += 1
    if dead_th:
        st.caption(f"끝난 스레드 {len(dead_th):,}개, 이름 예: {', '.join(t.name for t in dead_th[:4])} · 붙잡는 쪽: "
                   + " · ".join(f"{k} {v}" for k, v in holders.most_common(5)))
    st.caption("약한 참조가 가리키는 것: " + " · ".join(f"{k} {v:,}" for k, v in wref.most_common(6)))
    st.caption("같은 이름 함수가 여러 벌: " + " · ".join(f"{k} ×{v:,}" for k, v in fn_names.most_common(6)))
    by_shape = collections.Counter((f[1][1], tuple(f[2])) for f in frames)
    st.caption("같은 모양 표가 많은 것: " + " · ".join(f"{n:,}개 × {c[0]}열 {list(c[1])}" for c, n in by_shape.most_common(5)))
    del objs


def render_checks(df: pd.DataFrame, quote_error: str | None, shares_store: dict | None = None):
    mb = _GC.get("mb") or rss_mb()
    if mb:
        st.caption(f"🖥️ 서버 메모리 {mb:,.0f}MB / 한도 {MEM_LIMIT:,.0f}MB"
                   + (f" · 빠듯해서(기준 {MEM_STOP:,}MB) 뒤쪽 새로 받기를 잠시 멈췄어요" if mb > MEM_STOP else ""))
        with st.expander("🖥️ 메모리 쓰임새(창고별)"):
            if st.toggle("창고별 크기 계산하기(몇 초 걸려요)", key="mem_rep_on"):
                st.caption(" · ".join(f"{n} {v:,.1f}MB" for n, v in mem_report() if v >= 0.3)
                           + f" · 새로 받기 멈춤 {MEM_STOP:,}MB · 기억 비우기 {MEM_HARD:,}MB")
            ph = [(k, v) for k, v in _PHASE.items() if not k.startswith("_")]
            if ph:
                st.caption("지난 새로고침 단계별: " + " → ".join(f"{k} {b - a:+.0f}MB" for k, (a, b) in ph)
                           + f" · 정리 뒤 가장 낮았던 값 {_PHASE.get('_low', 0):,.0f}MB · 코드 {MEM_CODE_TAG}")
            if st.button("🔬 파이썬 객체 세기(2~5초, 원인 찾기용)", key="mem_census"):
                _mem_census()
            pm, mi = proc_mem(), malloc_info()
            tst = _TRIM_T[1] if isinstance(_TRIM_T[1], dict) else {}
            st.caption(f"정리 {tst.get('runs', 0):,}번 · pandas 쌓인 기록 {tst.get('pruned', 0):,}개 지움")
            st.caption(f"켜진 직후(라이브러리만) {getattr(data, '_BOOT_RSS', 0):,.0f}MB · 지금까지 최고점 {pm.get('VmHWM', 0):,.0f}MB"
                       + (f" · 할당기: 쓰는 중 {mi['used']:,.0f}MB, 비었는데 쥐고 있음 {mi['free_held']:,.0f}MB" if mi else ""))
    failed = df[df["price"].isna()]
    mismatch = df[df["name_ok"] == False]  # noqa: E712
    cap_missing = int(df["cap_krw"].isna().sum())
    fixed = df[df["h52_fixed"] == True] if "h52_fixed" in df else df.iloc[0:0]  # noqa: E712
    if not fixed.empty:
        with st.expander(f"🔧 52주 최고·최저 교정 {len(fixed)}종목 — 네이버 공식값으로 고쳐서 보여주고 있어요"):
            view = pd.DataFrame({
                "종목": fixed["name"], "코드": fixed["code"],
                "앱 계산 최고": fixed["high52_calc"], "네이버 최고": fixed["high52"],
                "차이(%)": pd.to_numeric(fixed["h52_diff"], errors="coerce").round(1),
                "앱 계산 최저": fixed["low52_calc"], "네이버 최저": fixed["low52"],
            })
            st.dataframe(view, hide_index=True)
            st.caption("일봉 데이터로 계산한 값이 네이버 공식 52주 최고·최저와 0.3% 넘게 다른 종목이에요. "
                       "주로 유·무상증자·액면분할로 과거 주가가 수정된 종목이에요. 표·괴리율·신고가까지는 공식값으로 보여주고, "
                       "일봉 기준 돌파 판정이 틀릴 수 있어서 ‘내 원칙 통과 종목’에서는 '판정 보류'로 빼요. 매매 전에는 HTS 차트로 확인하세요.")
    if failed.empty and mismatch.empty and not quote_error and cap_missing == 0 and not PENDING_MISS:
        return
    n_items = len(failed) + len(mismatch) + (1 if cap_missing else 0) + len(PENDING_MISS)
    with st.expander(f"데이터 점검 필요 {n_items}건"):
        for name, cands in PENDING_MISS.items():
            hint = ", ".join(f"{nm} {c}" for c, nm in cands) if cands else "후보 없음"
            st.write(f"코드 못 찾음: {name} — 네이버 검색 후보: {hint}")
        if cap_missing and shares_store:
            miss = df[df["cap_krw"].isna()]
            kr, os_ = shares_store.get("kr", {}), shares_store.get("os", {})
            by_market = miss.groupby("market")["name"].apply(list)
            parts = [f"{m} {len(v)}개: {', '.join(v[:15])}{' 외' if len(v) > 15 else ''}" for m, v in by_market.items()]
            st.write(f"시가총액 없는 종목 {cap_missing}개 — " + " / ".join(parts))
            st.caption(
                f"최근 조회 결과: 국내 {sum(v for k, v in kr.items() if k != 'total')}/{kr.get('total', 0)} "
                f"(상세API {kr.get('상세API', 0)}, 순위표 {kr.get('순위표', 0)}, 종목페이지 {kr.get('종목페이지', 0)}, 모바일 {kr.get('모바일', 0)}), "
                f"해외 {os_.get('SEC', 0) + os_.get('네이버', 0) + os_.get('야후', 0)}/{os_.get('total', 0)} "
                f"(SEC {os_.get('SEC', 0)}, 네이버 {os_.get('네이버', 0)}, 야후 {os_.get('야후', 0)}). "
                "빠진 종목은 10분마다 다시 시도해요(종목당 3번까지, 12시간마다 전체 새로 받기). "
                "대만·유럽·호주 종목은 네이버가 다루지 않고 야후가 막히면 '-'로 남을 수 있어요."
            )
        if quote_error:
            st.write(f"실시간 시세: {quote_error}. 일봉 마지막 값으로 대신 보여주고 있어요.")
        for r in failed.itertuples():
            st.write(f"조회 실패: {r.name} ({r.code}) — {r.error}")
        for r in mismatch.itertuples():
            st.write(f"이름 불일치: 목록에는 {r.name}, 네이버에는 {r.naver_name} ({r.code})")
        st.caption("코드가 틀렸거나 사명이 바뀐 경우예요. verify.bat을 실행하면 올바른 코드를 찾아줘요.")


def load_financials(codes: tuple[str, ...]) -> dict:
    """종목별 연간 영업이익·EPS. data 쪽에서 종목마다 12시간 기억해요."""
    with st.spinner(f"영업이익·EPS 실적과 전망을 불러오는 중이에요({len(codes)}종목, 처음 한 번만 오래 걸려요)."):
        return data.fetch_financials_many(codes)


def add_earnings(f: pd.DataFrame, fins: dict) -> pd.DataFrame:
    res = [data.earnings_trend(fins.get(c), earn_years) for c in f["code"]]
    keys = list(data.earnings_trend(None))
    return f.assign(**{k: [r[k] for r in res] for k in keys}) if len(f) else f.assign(**{k: [] for k in keys})


def render_earnings(code: str, currency: str):
    """종목 자세히 보기: 연간 매출·영업이익·EPS와 정배열 판정."""
    if not data.is_kr(code):
        st.caption("해외 종목은 실적 정배열 판정을 하지 않아요.")
        return
    fin = data.fetch_financials(code)
    if fin is None or fin.empty:
        st.caption("실적 자료를 불러오지 못했어요. 잠시 뒤 다시 열어 보세요.")
        return
    tr = data.earnings_trend(fin, earn_years)
    mark = {True: "✅ 정배열", False: "❌ 아님", None: "판정 불가(전망 없음/자료 부족)"}
    c1, c2, c3 = st.columns(3)
    c1.metric("영업이익 정배열(판정)", mark[tr["earn_ok"]], tr["earn_span"], delta_color="off")
    c2.metric("영업이익", mark[tr["op_ok"]])
    c3.metric("EPS(참고)", mark[tr["eps_ok"]])
    view = fin.set_index("period")[[c for c in ("sales", "op", "eps") if c in fin]].T
    view.index = [{"sales": "매출액(억원)", "op": "영업이익(억원)", "eps": "EPS(원)"}[i] for i in view.index]
    st.dataframe(view.style.format("{:,.0f}", na_rep="-"))
    st.caption("네이버 증권 기업실적분석(연결 우선) 기준, (E)는 컨센서스 전망치예요. "
               "네이버는 보통 전망을 1~2년만 줘서 3년 치 전망을 보여주는 사이트와 판정이 다를 수 있어요.")


# ─────────────────────────── 🏁 신고가 후보 ───────────────────────────
NHC_CSS = """
<style>
.nh-head { display: flex; align-items: baseline; justify-content: space-between; gap: 0.6rem; flex-wrap: wrap; margin: 0.2rem 0 0.7rem; }
.nh-head b { font-size: 1.35rem; font-weight: 800; color: #16212B; letter-spacing: -0.02em; }
.nh-head span { font-size: 0.8rem; color: #7A8A94; }
.nh-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.9rem; margin-bottom: 1.3rem; }
.nh-box { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; overflow: hidden; }
.nh-box-h { background: #F7F9FA; border-bottom: 1px solid #EEF1F3; padding: 0.75rem 1rem 0.65rem; }
.nh-box-t { display: flex; justify-content: space-between; align-items: center; font-size: 1.05rem; font-weight: 800; color: #16212B; }
.nh-box-t .cnt { font-size: 1.2rem; font-weight: 800; font-variant-numeric: tabular-nums; }
.nh-box-d { font-size: 0.78rem; color: #6B7A84; margin-top: 0.15rem; }
.nh-box-b { padding: 0.6rem 0.7rem 0.7rem; display: flex; flex-direction: column; gap: 0.5rem; max-height: 470px; overflow-y: auto; }
.nh-empty { text-align: center; color: #6B7A84; font-size: 0.85rem; padding: 1.6rem 0; }
.stApp a.nh-card { display: block; border: 1px solid #E3E8EB; border-radius: 10px; padding: 0.6rem 0.7rem 0.55rem;
  text-decoration: none; color: #16212B; background: #FFFFFF; }
.stApp a.nh-card:hover { border-color: #B9C7CF; }
.nh-c-top { display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; }
.nh-c-name { font-weight: 800; font-size: 1rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.nh-c-chg { font-weight: 800; font-variant-numeric: tabular-nums; white-space: nowrap; }
.nh-c-sub { font-size: 0.75rem; color: #6B7A84; margin: 0.1rem 0 0.45rem; }
.nh-c-keys { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.35rem; }
.nh-c-keys div { background: #F2F5F7; border-radius: 7px; padding: 0.3rem 0.5rem; font-size: 0.68rem; color: #6B7A84; min-width: 0;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.nh-c-keys b { display: block; font-size: 0.95rem; font-weight: 800; color: #16212B; white-space: nowrap; font-variant-numeric: tabular-nums; }
.nh-c-keys b small { font-size: 0.7rem; font-weight: 600; color: #6B7A84; margin-left: 0.1rem; }
.nh-pill { display: inline-flex; align-items: center; gap: 0.3rem; font-size: 0.72rem; font-weight: 700; padding: 0.15rem 0.5rem;
  border-radius: 6px; white-space: nowrap; }
.nh-pill::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.nh-pill.s-돌파 { background: #FCE4E5; color: #C0262E; }
.nh-pill.s-터치 { background: #FFF1C9; color: #9A6A00; }
.nh-pill.s-임박 { background: #FFE8D6; color: #C2570E; }
.nh-pill.s-근접 { background: #E3F4EA; color: #1B6B3E; }
.nh-pill.s-밀림 { background: #E4EDFA; color: #1F66C9; }
.nh-kind { display: inline-block; font-size: 0.66rem; font-weight: 700; padding: 0.05rem 0.4rem; border-radius: 5px; margin-left: 0.25rem; vertical-align: 1px; }
.nh-kind.ath { background: #FBE3E4; color: #C0313A; } .nh-kind.w52 { background: #FFF1D6; color: #A86A00; }
.nh-kind.unk { background: #EEF1F3; color: #6B7A84; } .nh-kind.lag { background: #FFF4E5; color: #B45309; }
.nh-c-why { font-size: 0.74rem; color: #3E4C55; margin: -0.25rem 0 0.45rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.nh-pill.s-관찰 { background: #EEF1F3; color: #51616C; }
.nh-tbl-wrap { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; overflow-x: auto; }
table.nh-tbl { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
.nh-tbl th { background: #F7F9FA; font-size: 0.78rem; font-weight: 700; color: #51616C; padding: 0.6rem 0.6rem; text-align: right;
  white-space: nowrap; border-bottom: 1px solid #E3E8EB; }
.nh-tbl td { padding: 0.55rem 0.6rem; border-top: 1px solid #F0F3F5; text-align: right; white-space: nowrap; font-size: 0.86rem; vertical-align: middle; }
.nh-tbl tr:first-child td { border-top: none; }
.nh-tbl th.l, .nh-tbl td.l { text-align: left; } .nh-tbl th.c, .nh-tbl td.c { text-align: center; }
.nh-tbl td.rk { color: #6B7A84; }
.nh-tbl td.nm a { color: #16212B; font-weight: 800; text-decoration: none; font-size: 0.93rem; }
.nh-tbl td small { display: block; font-size: 0.72rem; color: #7A8A94; font-weight: 500; margin-top: 0.05rem; }
.nh-tbl td.sp { min-width: 170px; }
.nh-tbl .sp-lab { font-size: 0.8rem; margin-bottom: 0.1rem; }
.nh-tbl .sp-lab b { font-weight: 800; } .nh-tbl .sp-lab span { color: #7A8A94; font-size: 0.74rem; margin-left: 0.15rem; }
.nh-tbl td b.px { font-weight: 800; color: #16212B; }
.nh-tbl td b.rs { font-weight: 800; font-size: 0.95rem; color: #16212B; }
.vs-tag { display: inline-block; font-size: 0.68rem; font-weight: 700; padding: 0.05rem 0.4rem; border-radius: 6px; margin-left: 0.3rem; }
.vs-tag.first { background: #FCE4E5; color: #C0262E; } .vs-tag.multi { background: #FFE8D6; color: #C2570E; }
.vs-tag.dn { background: #E4EDFA; color: #1F66C9; }
@media (max-width: 640px) {
  .nh-grid { grid-template-columns: 1fr; gap: 0.6rem; }
  .nh-box-b { max-height: 430px; }
  .nh-tbl .hide-m { display: none; }
  .nh-tbl td, .nh-tbl th { padding: 0.45rem 0.4rem; font-size: 0.8rem; }
  .nh-tbl td.sp { min-width: 130px; }
}
</style>
"""

NHC_SECTIONS = [
    ("신선 후보", "✳️", "#1B8A4B", "최근 60거래일 신고가 이력이 없고, 기준가 근처에서 거래대금·RS가 살아난 후보예요."),
    ("돌파권", "🎯", "#C27C0E", "기준가(직전 52주 고가)까지 가깝고 거래대금·RS가 받쳐 주는 종목이에요(신선 후보 제외)."),
    ("돌파 중", "📈", "#D6333B", "52주 고가를 새로 쓰고, 지금 가격(넥장 포함)도 기준가 위에 있어요(거래대금·RS 동반)."),
    ("찍고 밀림", "〰️", "#1F66C9", "최근 10거래일 안에 52주 고점을 찍고 조금(7% 안쪽) 밀린 재관찰 후보예요(거래대금·RS 동반)."),
]
NHC_LABEL = {"돌파": "돌파 유지", "터치": "오늘 찍고 밀림", "밀림": "고점 후 밀림", "임박": "임박", "근접": "근접",
             "관찰": "관찰"}
NHC_KIND_CLS = {"역사적": "ath", "52주": "w52"}


def _kind_badge(r) -> str:
    k = r.get("nh_kind") or ""
    cls = NHC_KIND_CLS.get(k, "unk")
    txt = {"역사적": "역사적 신고가", "52주": "52주 신고가"}.get(k, "52주 · 역사 확인 중")
    return f'<span class="nh-kind {cls}">{txt}</span>'


def _md(v) -> str:
    return "" if v is None or (isinstance(v, float) and v != v) or v is pd.NaT else f"{v:%m/%d}"


def _s(v) -> str:
    """None·NaN이면 빈 글자."""
    return "" if v is None or (isinstance(v, float) and v != v) else str(v)


def _spark_svg(vals, ref: float | None, up: bool, w: int = 160, hgt: int = 34) -> str:
    """종가 스파크라인 + 신고가 기준선(점선). 끝점: 돌파 초록, 아니면 빨강."""
    vals = [v for v in (vals or []) if v == v]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals + ([ref] if ref else [])), max(vals + ([ref] if ref else []))
    rng = (hi - lo) or 1.0
    pad = 3
    def y(v):
        return pad + (hgt - 2 * pad) * (1 - (v - lo) / rng)
    step = (w - 2 * pad) / (len(vals) - 1)
    pts = " ".join(f"{pad + i * step:.1f},{y(v):.1f}" for i, v in enumerate(vals))
    end_x, end_y = pad + (len(vals) - 1) * step, y(vals[-1])
    parts = [f'<svg width="{w}" height="{hgt}" viewBox="0 0 {w} {hgt}" style="display:block">']
    if ref:
        ry = y(ref)
        fill = "#E3F4EA" if up else "#FCE9EA"
        parts.append(f'<rect x="0" y="0" width="{w}" height="{max(ry, 0):.1f}" fill="{fill}" opacity="0.55"/>')
        parts.append(f'<line x1="0" x2="{w}" y1="{ry:.1f}" y2="{ry:.1f}" stroke="#E08A8F" stroke-width="1" stroke-dasharray="3 3"/>')
    parts.append(f'<polyline points="{pts}" fill="none" stroke="#5B6770" stroke-width="1.3" stroke-linejoin="round"/>')
    parts.append(f'<circle cx="{end_x:.1f}" cy="{end_y:.1f}" r="2.8" fill="{"#1FA75A" if up else "#D6333B"}"/>')
    parts.append("</svg>")
    return "".join(parts)


def _chg_html(v) -> str:
    if v is None or pd.isna(v):
        return "-"
    color = UP if v > 0 else DOWN if v < 0 else "#51616C"
    return f'<span style="color:{color}">{v:+.2f}%</span>'


def _tv_eok(v) -> str:
    if v is None or pd.isna(v):
        return "-"
    e = v / 1e8
    return f"{e / 1e4:,.2f}조" if e >= 1e4 else f"{e:,.0f}억"


def _dist_html(r, big: bool = False) -> tuple[str, str]:
    """상태별 핵심 숫자: 돌파 = 기준가 위 몇 % · 찍고 밀림 = 고점 대비 몇 % · 나머지 = 기준가까지 남은 %."""
    s = r["nh_state"]
    if s == "돌파":
        return f'<b style="color:{UP}">+{r["nh_brk"]:.2f}%</b>', "기준 위"
    if s == "터치":     # 스탁이지처럼 '기준가까지 남은 %'(오늘 고가에서 몇 % 밀렸는지는 카드 설명에)
        return f'<b style="color:{DOWN}">{max(r["nh_dist"], 0):.2f}%</b>', "기준까지 남음"
    if s == "밀림":
        return f'<b style="color:{DOWN}">{r["peak_gap"]:.2f}%</b>', "고점 대비"
    return f'<b>{max(r["nh_dist"], 0):.2f}%</b>', "남음"


_NH_FADE = [3.0]     # 돌파 중 경고 기준(설정값을 render에서 넣어요)


def _nh_why(r) -> str:
    """카드 한 줄 근거: 기준가(날짜·출처) · 지금 가격(출처) · 확정 여부 (+ 깨진 봉을 고쳤으면 그 내용)."""
    base = _nh_why_base(r)
    fx = r.get("bar_fix")
    return f"{base} · {fx}" if isinstance(fx, str) and fx else base


def _nh_why_base(r) -> str:
    s = r["nh_state"]
    ref = f'기준 {r["ref_high"]:,.0f}' + (f'({_md(r["ref_date"])})' if _md(r.get("ref_date")) else
                                         ("(네이버 공식)" if r.get("ref_src") == "네이버 공식" else ""))
    now = f'지금 {r["nh_price"]:,.0f}' + ("" if r.get("price_src") == "KRX" else f'·{r["price_src"]}')
    if s == "돌파":
        tail = _s(r.get("confirm"))
        if r.get("fade") is not None and r["fade"] >= _NH_FADE[0]:
            tail += f' · 고가 {r["day_high"]:,.0f}서 -{r["fade"]:.1f}%'
        return f"{ref} · {now} · {tail}".strip(" ·")
    if s == "터치":
        day = "오늘" if r.get("peak_date") == data.now_kst().date() else _md(r.get("peak_date")) or "당일"
        return f'기준 {r["ref_high"]:,.0f} · {day} 고가 {r["day_high"]:,.0f} 찍고 -{r["fade"]:.1f}% · {now}' + (f' · {_s(r["confirm"])}' if _s(r.get("confirm")) else "")
    if s == "밀림":
        ago = f'{int(r["peak_ago"])}거래일 전' if r.get("peak_ago") == r.get("peak_ago") and r.get("peak_ago") else ""
        return f'{_md(r["peak_date"])} 고점 {r["peak"]:,.0f}({ago}) · {now}'
    return f"{ref} · {now}"


def _nh_card(r) -> str:
    val, lab = _dist_html(r)
    tvr = "-" if pd.isna(r["tv_ratio"]) else f"{r['tv_ratio']:.1f}배"
    rs = "-" if pd.isna(r["rs"]) else f"{r['rs']:.0f}"
    rs1 = "-" if pd.isna(r["rs_1m"]) else f"{r['rs_1m']:.0f}"
    head = {"돌파": "기준가 대비", "터치": "기준가까지", "밀림": "고점 대비"}.get(r["nh_state"], "기준가까지")
    ath = ""
    if r.get("nh_kind") == "52주" and r.get("ath_gap") == r.get("ath_gap") and r.get("ath_gap") is not None:
        ath = f' · 역사 고점까지 {r["ath_gap"]:.1f}%'
    lag = '<span class="nh-kind lag">⚠️ 일봉 지연</span>' if _is_true(r.get("data_lag")) else ""
    if _is_true(r.get("fresh")) and r["nh_state"] in ("돌파", "터치"):
        lag += '<span class="nh-kind ath">⭐ 60일 만의 첫 신고가</span>'
    return (
        f'<a class="nh-card" href="?chart={html.escape(str(r["code"]))}" target="_self">'
        f'<div class="nh-c-top"><span class="nh-c-name">{html.escape(str(r["name"]))} '
        f'<span class="nh-pill s-{r["nh_state"]}">{NHC_LABEL[r["nh_state"]]}</span></span>'
        f'<span class="nh-c-chg">{_chg_html(r["change"])}</span></div>'
        f'<div class="nh-c-sub">{r["code"]} · {html.escape(str(r["group"]))} {_kind_badge(r)}{lag}</div>'
        f'<div class="nh-c-why">{html.escape(_nh_why(r))}{html.escape(ath)}</div>'
        f'<div class="nh-c-keys"><div>{head}{val[:-4]}<small>{lab}</small></b></div>'
        f'<div>거래대금 20일 평균대비<b>{tvr}</b></div><div>RS / RS1M<b>{rs} / {rs1}</b></div></div></a>'
    )


def _nh_params() -> dict:
    d = data.NHC_DEFAULTS
    with st.expander("⚙️ 후보 기준 바꾸기"):
        c1, c2, c3 = st.columns(3)
        p = {
            "imminent": c1.slider("임박: 기준가까지 %", 0.5, 5.0, float(d["imminent"]), 0.5, key="nhc_imm"),
            "near": c2.slider("근접: 기준가까지 %", 3.0, 15.0, float(d["near"]), 0.5, key="nhc_near"),
            "watch": c3.slider("관찰: 기준가까지 %", 8.0, 30.0, float(d["watch"]), 1.0, key="nhc_watch"),
        }
        c4, c5, c6 = st.columns(3)
        p["tv_min"] = c4.slider("네 칸 공통: 거래대금 20일 평균대비(배)", 1.0, 5.0, float(d["tv_min"]), 0.1, key="nhc_tv2")
        p["rs_min"] = c5.slider("네 칸 공통: 종합 RS 이상(전 종목 기준)", 50, 99, int(d["rs_min"]), 1, key="nhc_rs2")
        p["fresh_days"] = c6.slider("신선: 최근 며칠간 신고가 없음(거래일)", 20, 120, int(d["fresh_days"]), 5, key="nhc_fresh")
        c7, c8, _ = st.columns(3)
        p["recent_peak"] = c7.slider("찍고 밀림: 고점이 최근 며칠 안(거래일)", 3, 30, int(d["recent_peak"]), 1, key="nhc_peak")
        p["fade_warn"] = c8.slider("돌파 중 경고: 오늘 고가에서 몇 % 밀리면", 1.0, 10.0, float(d["fade_warn"]), 0.5,
                                   key="nhc_fade")
        c9, c10, _ = st.columns(3)
        p["pull_max"] = c9.slider("찍고 밀림 칸: 고점에서 몇 % 안쪽까지", 2.0, 15.0, float(d["pull_max"]), 0.5, key="nhc_pull")
        p["tv20_min"] = c10.slider("네 칸 공통: 20일 평균 거래대금 최소(억, 0=끄기)", 0, 100, int(d["tv20_min"] / 1e8), 5,
                                   key="nhc_tv20") * 1e8
    return p


# ─────────────────────────── 🏔️ 신고가 (역사적 신고가 · 계속 갱신) ───────────────────────────
ATH_CSS = """<style>
.ath-head { display:flex; align-items:baseline; gap:0.6rem; margin:0.2rem 0 0.6rem; }
.ath-head b { font-size:1.25rem; color:#16212B; } .ath-head span { color:#8A979F; font-size:0.85rem; }
.ath-tbl { border:1px solid #E2E8EB; border-radius:12px; overflow:hidden; background:#fff; margin-bottom:0.9rem; }
.ath-th, .ath-row { display:grid; grid-template-columns: minmax(0,1fr) 72px 92px 46px; align-items:center; gap:0.4rem;
  padding:0.55rem 0.9rem; }
.ath-th { background:#F3F6F7; color:#51616C; font-size:0.8rem; font-weight:600; }
.ath-th span:nth-child(n+2), .ath-row > span:nth-child(n+2) { text-align:right; }
.ath-sec { display:flex; justify-content:space-between; align-items:center; padding:0.5rem 0.9rem; background:#F7F9FA;
  border-top:1px solid #E2E8EB; border-bottom:1px solid #EEF2F3; }
.ath-sec b { font-size:0.95rem; color:#16212B; } .ath-sec small { color:#8A979F; margin-left:0.35rem; }
.ath-avg { font-size:0.8rem; font-weight:700; padding:0.15rem 0.5rem; border-radius:6px; }
.ath-row { border-top:1px solid #F0F3F4; text-decoration:none !important; color:#16212B !important; }
.ath-row:hover { background:#FAFBFC; }
.ath-nm { display:flex; align-items:center; gap:0.35rem; min-width:0; }
.ath-nm b { font-weight:700; font-size:0.95rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ath-nm small { color:#8A979F; font-size:0.72rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ath-badge { flex:none; font-size:0.7rem; font-weight:700; padding:0.1rem 0.4rem; border-radius:5px; }
.ath-badge.ath { background:#FBE3E4; color:#C0313A; } .ath-badge.wk { background:#FFF1D6; color:#A86A00; }
.ath-badge.st { background:#E3EEF9; color:#2D5FA0; }
.ath-chg { font-weight:700; font-size:0.92rem; } .ath-rs { color:#16212B; font-size:0.9rem; }
.ath-sub { display:block; color:#8A979F; font-size:0.7rem; font-weight:500; }
.ath-kpi { display:flex; gap:0.5rem; flex-wrap:wrap; margin:0 0 0.7rem; }
.ath-kpi div { flex:1; min-width:100px; background:#F3F6F7; border-radius:10px; padding:0.45rem 0.7rem; }
.ath-kpi em { display:block; font-style:normal; color:#51616C; font-size:0.75rem; } .ath-kpi b { font-size:1.15rem; }
@media (max-width: 640px) { .ath-th, .ath-row { grid-template-columns: minmax(0,1fr) 62px 70px 34px; padding:0.5rem 0.6rem; }
  .ath-nm small { display:none; } }
</style>"""


def _ath_candle(r) -> str:
    """오늘 일봉 미니 캔들(저가~고가 꼬리, 시가~현재가 몸통). 빨강 양봉 · 파랑 음봉."""
    lo, hi, op, px = (pd.to_numeric(r.get(k), errors="coerce") for k in ("day_low", "day_high", "day_open", "price"))
    if not (pd.notna(lo) and pd.notna(hi) and pd.notna(px)) or hi <= lo:
        return ""
    op = op if pd.notna(op) else (pd.to_numeric(r.get("prev"), errors="coerce") if pd.notna(r.get("prev")) else px)
    x = lambda v: 4 + (float(v) - lo) / (hi - lo) * 80  # noqa: E731
    col = "#D9444C" if px >= op else "#3B6FD8"
    a, b = sorted((x(op), x(px)))
    return (f'<svg width="88" height="14" viewBox="0 0 88 14"><line x1="4" y1="7" x2="84" y2="7" stroke="{col}" stroke-width="1.2"/>'
            f'<rect x="{a:.1f}" y="2" width="{max(b - a, 2.5):.1f}" height="10" rx="1.5" fill="{col}"/></svg>')


def _is_true(v) -> bool:
    """True / numpy True만 참(None·NaN·False는 거짓). 표의 dtype이 바뀌어도 같은 결과가 나오게."""
    return v is True or (isinstance(v, np.bool_) and bool(v))


def _ath_row(r, sub: str = "") -> str:
    badges = ""
    if _is_true(r.get("ath_d")):
        badges += '<span class="ath-badge ath">역사</span>'
    elif _is_true(r.get("ath_w")) or _is_true(r.get("ath_m")):
        badges += '<span class="ath-badge wk">역사(' + ("주" if _is_true(r.get("ath_w")) else "월") + ')</span>'
    stk = pd.to_numeric(r.get("nh_streak"), errors="coerce")
    if pd.notna(stk) and stk >= 2:
        badges += f'<span class="ath-badge st">{int(stk)}연속</span>'
    chg = pd.to_numeric(r.get("change"), errors="coerce")
    rs = pd.to_numeric(r.get("rs"), errors="coerce")
    chg_txt = f"{chg:+.1f}%" if pd.notna(chg) else "-"
    sub_html = f'<small>{html.escape(sub)}</small>' if sub else ""
    return (f'<a class="ath-row" target="_self" href="?chart={html.escape(str(r["code"]))}">'
            f'<span class="ath-nm"><b>{html.escape(str(r["name"]))}</b>{badges}{sub_html}</span>'
            f'<span class="ath-chg" style="color:{_sign_color(chg)}">{chg_txt}</span>'
            f'<span>{_ath_candle(r)}</span><span class="ath-rs">{"" if pd.isna(rs) else int(rs)}</span></a>')


def _ath_table(f: pd.DataFrame, sub_fn=None, by_sector: bool = True, sort_col: str = "change") -> str:
    head = '<div class="ath-th"><span>종목/섹터</span><span>등락률</span><span>오늘 봉</span><span>RS</span></div>'
    if f.empty:
        return f'<div class="ath-tbl">{head}<div class="ath-row" style="color:#8A979F !important">해당 종목이 없어요.</div></div>'
    f = f.assign(_k=pd.to_numeric(f[sort_col], errors="coerce")).sort_values("_k", ascending=False, na_position="last")
    body = ""
    if by_sector:
        f = f.assign(_sec=f["sector"].map(lambda x: SECTOR_SHORT.get(x, x)))
        order = (f.groupby("_sec")["change"].agg(lambda v: pd.to_numeric(v, errors="coerce").mean())
                 .sort_values(ascending=False))
        cnt = f.groupby("_sec").size()
        for sec in sorted(order.index, key=lambda s_: (-cnt[s_], -(order[s_] if pd.notna(order[s_]) else -99))):
            g = f[f["_sec"] == sec]
            avg = order[sec]
            col = _sign_color(avg)
            bg = "#FBE3E4" if (avg or 0) > 0 else ("#E3EEF9" if (avg or 0) < 0 else "#EEF2F3")
            body += (f'<div class="ath-sec"><span><b>{html.escape(str(sec))}</b><small>{len(g)}종목</small></span>'
                     f'<span class="ath-avg" style="color:{col};background:{bg}">평균 {avg:+.1f}%</span></div>'
                     if pd.notna(avg) else f'<div class="ath-sec"><span><b>{html.escape(str(sec))}</b><small>{len(g)}종목</small></span></div>')
            body += "".join(_ath_row(r, sub_fn(r) if sub_fn else r.get("group", "")) for _, r in g.iterrows())
    else:
        body = "".join(_ath_row(r, sub_fn(r) if sub_fn else r.get("group", "")) for _, r in f.iterrows())
    return f'<div class="ath-tbl">{head}{body}</div>'


@st.fragment
def render_ath(df: pd.DataFrame, quotes: dict):
    """🏔️ 신고가: 오늘 52주 신고가 · 역사적(상장 이후) 신고가 · 신고가를 계속 갱신 중인 종목."""
    st.markdown(ATH_CSS, unsafe_allow_html=True)
    st.markdown(f'<div class="ath-head"><b>🏔️ 신고가 주요종목</b><span>{data.now_kst():%m/%d %H:%M} · '
                f'{data.market_status(quotes)} · 보드 종목 기준(누르면 차트)</span></div>', unsafe_allow_html=True)
    c1, c2 = st.columns([3, 1.2])
    view = c1.segmented_control("보기", ["오늘 52주 신고가", "역사적 신고가", "계속 갱신 중"], default="오늘 52주 신고가",
                                required=True, key="ath_view")
    kr_only = c2.toggle("국내만", value=True, key="ath_kr")
    f = df[df["price"].notna()].copy()
    if kr_only:
        f = f[f["code"].map(data.is_kr)]
    for k in ("nh52_d", "ath_d", "ath_w", "ath_m"):
        f[k] = f[k].map(_is_true)
    for k in ("nh_cnt20", "nh_cnt60", "nh_streak"):
        f[k] = pd.to_numeric(f.get(k), errors="coerce")
    today_nh = f[f["nh52_d"]]
    ath_today = f[f["ath_d"]]
    ath_period = f[(f["ath_w"] | f["ath_m"]) & ~f["ath_d"]]
    renew = f[f["nh_cnt20"] >= 3]
    st.markdown(
        '<div class="ath-kpi">'
        f'<div><em>오늘 52주 신고가</em><b>{len(today_nh)}</b></div>'
        f'<div><em>오늘 역사적 신고가</em><b style="color:#C0313A">{len(ath_today)}</b></div>'
        f'<div><em>이번 주·달 역사 신고가</em><b>{len(ath_period)}</b></div>'
        f'<div><em>20일 중 3회↑ 갱신</em><b style="color:#2D5FA0">{len(renew)}</b></div></div>', unsafe_allow_html=True)

    if view == "오늘 52주 신고가":
        st.caption("오늘 장중 고가가 직전 52주 최고가를 넘은 종목을 섹터별로 묶었어요. '역사' = 상장 이후 최고가, 'N연속' = N거래일 연속 신고가.")
        st.markdown(_ath_table(today_nh), unsafe_allow_html=True)
    elif view == "역사적 신고가":
        st.caption("상장 이후 전체(월봉) 최고가를 넘은 종목이에요. 위에 저항이 없는 자리라 추세가 가장 강한 구간이에요.")
        st.markdown("**오늘 역사적 신고가**")
        st.markdown(_ath_table(ath_today), unsafe_allow_html=True)
        st.markdown("**이번 주·이번 달 역사적 신고가** (오늘은 아님)")
        st.markdown(_ath_table(ath_period), unsafe_allow_html=True)
        ap = pd.to_numeric(f["ath_price"], errors="coerce")
        near = f[(~f["ath_d"]) & (~f["ath_w"]) & (~f["ath_m"]) & f["ath_ok"].map(_is_true) & ap.notna()
                 & (f["price"] / ap >= 0.95)].copy()
        near["_gap"] = (near["price"] / pd.to_numeric(near["ath_price"], errors="coerce") - 1) * 100
        st.markdown("**역사적 신고가까지 5% 이내**")
        st.markdown(_ath_table(near, sub_fn=lambda r: f"역사 고점까지 {-r['_gap']:.1f}%", by_sector=False, sort_col="_gap"),
                    unsafe_allow_html=True)
        st.caption("역사적 신고가는 월봉을 받아 둔 종목(공부 자료 종목 + 작은 신고가 종목)만 계산해요.")
    else:
        st.caption("최근 20거래일 중 52주 신고가를 3번 이상 쓴 종목 — 신고가를 '계속 갱신하는' 주도주 후보예요. 갱신 횟수 많은 순.")
        sub = lambda r: (f"20일 중 {int(r['nh_cnt20'])}회 · 60일 {int(r['nh_cnt60']) if pd.notna(r['nh_cnt60']) else '-'}회"  # noqa: E731
                         + (f" · {int(r['nh_streak'])}일 연속" if pd.notna(r['nh_streak']) and r['nh_streak'] >= 1 else ""))
        renew = renew.assign(_k=renew["nh_cnt20"] * 1000 + renew["nh_streak"].fillna(0) * 10
                             + pd.to_numeric(renew["rs"], errors="coerce").fillna(0) / 10)
        st.markdown(_ath_table(renew, sub_fn=sub, by_sector=False, sort_col="_k"), unsafe_allow_html=True)


def load_nxt_quotes(codes: tuple[str, ...]):
    """넥스트레이드 시세(15초마다 새로). ⚡ 종목별로 기억해서 후보가 조금 바뀌어도 바로 보여주고, 새 값은 뒤에서 받아요."""
    err = []

    def fetch(cs):
        q, e = data.fetch_nxt_quotes(cs)
        if e:
            err.append(e)
        return q
    return per_code_swr("nxt", codes, 15, fetch), (err[0] if err else None)


# ── 🏁 신고가 후보 전용: 코스피·코스닥 전 종목 일봉(가벼운 배열)을 뒤에서 받아 두는 곳 ──
SCAN_CHUNK = 60
# 전 종목 배열은 종목당 약 10KB(전체 25MB 안쪽)라 기억 비우기 기준(MEM_HARD)까지는 받아요.
SCAN_MEM_MAX = int(os.environ.get("SCAN_MEM_MB") or MEM_HARD)


@st.cache_resource
def _scan_store() -> dict:
    """{arr: {코드: 배열}, thru: {코드: 이 날짜까지는 장 마감 뒤 받은 완성 봉}, running, done, total}"""
    return {"arr": {}, "thru": {}, "lock": threading.Lock(), "running": False, "done": 0, "total": 0, "err": 0}


def _scan_seed(S: dict) -> None:
    """⚡ 전 종목 묶음(아침 7:2x, 어제까지 완성 봉)으로 창고를 한 번 채워요. 이미 받은 종목은 건드리지 않아요.
    묶음의 마지막 완성 봉 날짜(thru)까지만 믿고, 그 뒤 봉은 _scan_bg가 예전처럼 새로 받아 붙여요."""
    sp = _scan_pack()
    if sp.get("used"):
        return
    if not sp["ready"].is_set() and not S["arr"]:
        sp["ready"].wait(15.0)          # 창고가 비었으면 묶음을 잠깐 기다려요(종목마다 2,500번 받는 것보다 훨씬 빨라요)
    if not sp["ready"].is_set():
        return
    sp["used"] = True
    if not sp.get("arr") or sp.get("thru") is None:
        return
    with S["lock"]:
        for c, a in sp["arr"].items():
            if c not in S["arr"]:
                S["arr"][c] = a
                S["thru"][c] = sp["thru"]
    sp["arr"] = {}                    # (메모리) 창고로 옮겼으니 묶음 쪽은 비워요


def _scan_recheck(S: dict, quotes: dict) -> int:
    """🔍 정확도 지킴이: 창고 일봉의 마지막 종가가 실시간 시세의 '전일 종가'와 안 맞는 종목(액면분할·무상증자 같은
    수정주가가 생겼거나 일봉이 늦은 종목)은 창고에서 빼서 _scan_bg가 300일을 처음부터 다시 받게 해요. 지어낸 값 없이 다시 받기만."""
    today = np.datetime64(data.now_kst().date(), "D")
    drop = []
    with S["lock"]:
        for c, a in S["arr"].items():
            q = quotes.get(c) or {}
            prev = q.get("prev")
            if not prev or a is None or len(a[0]) < 2:
                continue
            d, cl = a[0], a[4]
            last = float(cl[-1]) if d[-1] < today else float(cl[-2])   # 오늘 봉이 이미 붙어 있으면 그 전 봉과 비교
            if last > 0 and abs(float(prev) / last - 1) > 0.003 and not (len(cl) >= 2 and d[-1] < today and abs(float(prev) / float(cl[-2]) - 1) <= 0.003):
                drop.append(c)
        for c in drop[:200]:
            S["arr"].pop(c, None)
            S["thru"].pop(c, None)
    return len(drop)


def _scan_bg(codes: tuple[str, ...]):
    """없는 종목은 300일, 지난 세션 완성 봉이 없는 종목은 최근 10일만 받아 붙여요. 한 번에 하나의 작업만, 화면은 안 기다려요.
    (메모리 여유 기준이 보드보다 느슨해요: 이 배열은 종목당 약 10KB라 전 종목이어도 30MB 안쪽이에요.)"""
    S = _scan_store()
    _scan_seed(S)
    exp = data.last_session_day()
    now = data.now_kst()
    done_today = now.weekday() >= 5 or now.time() >= dtime(15, 40) or now.time() < dtime(9, 0)
    complete = exp if done_today else np.busday_offset(exp, -1, roll="forward")
    with S["lock"]:
        if S["running"]:
            return
        full = [c for c in codes if c not in S["arr"]]
        tail = [c for c in codes if c in S["arr"] and S["thru"].get(c, np.datetime64("1970-01-01")) < complete]
        if not (full or tail) or rss_mb() > SCAN_MEM_MAX:
            return
        S.update(running=True, done=0, total=len(full) + len(tail))

    def work():
        try:
            for kind, todo in (("full", full), ("tail", tail)):
                cnt = data.SCAN_BARS if kind == "full" else 10
                for i in range(0, len(todo), SCAN_CHUNK):
                    part = todo[i:i + SCAN_CHUNK]
                    ui_yield()                                   # ⚡ 화면을 그리는 중이면 잠깐 비켜요
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=6) as pool:
                        got = list(pool.map(lambda c: (c, data.fetch_history(c, cnt)[1]), part))
                    miss = [c for c, h in got if h is None or h.empty]
                    if miss and len(miss) < len(part):          # 네이버가 잠깐 막으면 천천히 한 번 더
                        time.sleep(2)
                        got += [(c, data.fetch_history(c, cnt)[1]) for c in miss]
                    ui_yield()
                    with S["lock"]:
                        for c, h in got:
                            a = data.bars_to_arr(h)
                            if a is None:
                                S["err"] += 1
                                continue
                            S["arr"][c] = data.merge_arr(S["arr"].get(c), a) if kind == "tail" else a
                            S["thru"][c] = complete
                        S["done"] += len(part)
                    del got
                    trim_maybe(20)
                    if rss_mb() > SCAN_MEM_MAX:              # 받는 중에 메모리가 넘치면 멈추고 다음 새로고침에 이어서
                        break
                    time.sleep(0.3)
        finally:
            S["running"] = False

    threading.Thread(target=work, daemon=True).start()


@st.cache_resource
def _scan_df_store() -> dict:
    return {"lock": threading.Lock(), "df": {}}


def _scan_hists(codes: tuple[str, ...]) -> dict:
    """⚡ 보드 밖 전 종목 일봉: 🏁 전 종목 창고(아침 묶음 300일 + 장 마감 뒤 붙인 봉) 배열을 표로만 바꿔 써요 — 네이버에 따로 안 받아요.
    같은 배열이면 같은 표(객체)를 돌려줘서 지표 계산 기억(_metrics_cached)이 그대로 맞아요. 오늘 봉은 실시간 시세로 붙어요."""
    S = _scan_store()
    _scan_seed(S)
    _scan_bg(tuple(sorted(codes)))                 # 창고에 없거나(신규상장 등) 지난 봉이 빠진 종목만 뒤에서
    with S["lock"]:
        arr = {c: S["arr"][c] for c in codes if c in S["arr"]}
    D = _scan_df_store()
    out = {}
    with D["lock"]:
        for c, a in arr.items():
            hit = D["df"].get(c)
            if hit is None or hit[0] is not a:
                hit = (a, data.arr_df(a))
                D["df"][c] = hit
            out[c] = (None, hit[1], None)
        if len(D["df"]) > len(arr) + 300:          # (메모리) 창고에서 빠진 종목 표는 버려요
            for c in [c for c in D["df"] if c not in arr]:
                D["df"].pop(c, None)
    return out


def _scan_h52(codes) -> dict:
    """아침 전 종목 묶음의 네이버 공식 52주 최고·최저(보드 밖 종목 52주 고가 교정용, 따로 안 받아요)."""
    h52 = _scan_pack().get("h52") or {}
    return {c: h52[c] for c in codes if c in h52}


def _scan_recent_highs(codes, quotes: dict) -> set:
    """보드 밖 종목 중 최근 며칠 안에 52주 신고가를 쓴 종목(오늘 실시간 고가 포함) — 역대 신고가 구분용 월봉만 이 종목들 것을 받아요."""
    S = _scan_store()
    with S["lock"]:
        arr = {c: S["arr"][c] for c in codes if c in S["arr"]}
    days = max(5, recent_days)
    return {c for c, a in arr.items() if _recent_high(a[2][-260:], quotes.get(c), days)}


def load_scan_quotes(codes: tuple[str, ...]) -> dict:
    """전 종목 실시간 시세(40종목씩 묶어 요청, 30초마다 새로).
    ⚡ 예전엔 30초가 지난 뒤 탭을 누르면 전 종목 시세를 다 받을 때까지(몇 초) 화면이 멈췄어요
    → 이제 지난 시세로 바로 그리고 새 시세는 뒤에서 받아요(처음 한 번만 기다려요). 보드 종목은 늘 실시간 시세로 덮어써요."""
    return swr(("scan_quotes", codes), 30, lambda: data.fetch_quotes(codes)[0], "전 종목 시세를 불러오는 중이에요.") or {}


def load_cand_monthlies(codes: tuple[str, ...]) -> dict:
    """후보 종목만 월봉을 바로 받아요(역사적/52주 신고가 구분용, 종목별로 6시간 기억 — 보드 월봉과 같은 창고).
    (메모리) 예전엔 후보 목록(튜플)마다 따로 40개까지 기억해서, 후보가 조금씩 바뀔 때마다 같은 월봉이 겹겹이 쌓였어요."""
    ms = _monthly_store()
    now = time.time()
    with ms["lock"]:
        need = [c for c in codes if c not in ms["items"] or now - ms["items"][c][0] > 21600]
        miss = [c for c in need if c not in ms["items"]]

    def run(need):
        got = data.fetch_monthlies(tuple(need), workers=8)
        t = time.time()
        with ms["lock"]:
            for c in need:
                df_ = _slim_monthly(got.get(c))
                if df_ is not None:
                    ms["items"][c] = (t, df_)
                elif c not in ms["items"]:
                    ms["items"][c] = (t - 21600 + 1800, None)
    if need:
        # ⚡ 대부분 있으면(새 후보 몇 개만 없음) 뒤에서 받아요 — 그 종목은 잠깐 '역사적 신고가 확인 중'으로 보여요
        if len(miss) > max(3, len(codes) * 0.3):
            run(need)
        elif not ms.get("cand_busy"):
            ms["cand_busy"] = True

            def work(need=need):
                try:
                    run(need)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    ms["cand_busy"] = False
            threading.Thread(target=work, daemon=True).start()
    with ms["lock"]:
        return {c: ms["items"][c][1] for c in codes if c in ms["items"] and ms["items"][c][1] is not None}


_SCAN_CHK = {"t": 0.0}


def _nh_universe(df: pd.DataFrame, histories: dict, quotes: dict):
    """전 종목 표(약 2,500종목)는 여러 화면이 같이 쓰니 데이터 버전마다 한 번만 만들어요."""
    return tab_memo("nh_universe", (len(df), len(_scan_store()["arr"]) // 300), lambda: _nh_universe_build(df, histories, quotes))


def _nh_universe_build(df: pd.DataFrame, histories: dict, quotes: dict):
    """신고가 후보를 고를 표·일봉·시세. 사이드바 범위(내 보드 등)와 상관없이 코스피·코스닥 전 종목이에요.
    전 종목 일봉을 아직 다 못 받았으면 받은 만큼 + 보드 종목으로 먼저 보여줘요."""
    uni = {u["code"]: u for u in (load_universe() or [])}
    if not uni:
        return df, histories, quotes, None
    codes = tuple(sorted(uni))
    try:                                        # (12/11 점검) 목록에 업종이 비었으면 공식 업종 지도로 채워요(아침 묶음 목록은 업종이 비어 있어요)
        ind = (load_industry_map(codes) or ({},))[0] or {}
    except Exception:  # noqa: BLE001
        ind = {}
    if ind:
        uni = {c: (u if u.get("industry") or not ind.get(c) else {**u, "industry": ind[c]}) for c, u in uni.items()}
    _scan_bg(codes)
    S = _scan_store()
    with S["lock"]:
        arrs = dict(S["arr"])
        prog = {"have": len(arrs), "total": len(codes), "running": S["running"], "done": S["done"], "todo": S["total"]}
    q_all = {**load_scan_quotes(codes), **{k: v for k, v in quotes.items() if v}}
    if time.time() - _SCAN_CHK["t"] > 600 and data.market_status(q_all).startswith(("장중", "장 마감")):
        _SCAN_CHK["t"] = time.time()
        if _scan_recheck(S, q_all):          # 다시 받을 종목이 생겼으면 곧바로 뒤에서 받아요
            _scan_bg(codes)
        with S["lock"]:
            arrs = dict(S["arr"])
    sf = data.scan_frame({c: a for c, a in arrs.items() if c in uni}, q_all, uni, df)
    missing_board = [c for c in df["code"] if data.is_kr(c) and c not in arrs] if len(df) else []
    if missing_board:                           # 아직 전 종목을 못 받았을 때: 보드 종목은 보드 값으로
        extra = df[df["code"].isin(missing_board)].copy()
        extra["in_board"] = True
        sf = pd.concat([sf, extra[[c for c in sf.columns if c in extra.columns]]], ignore_index=True) if len(sf) else extra
    return sf, (arrs, histories), q_all, prog


def _nh_hist_for(codes, src) -> dict:
    """후보 계산할 종목만 일봉 표로 만들어요(전 종목 배열 → 표, 없으면 보드 일봉)."""
    if not isinstance(src, tuple):
        return src
    arrs, board_hist = src
    out = {}
    for c in codes:
        if c in arrs:
            out[c] = (None, data.arr_df(arrs[c]), None)
        elif c in board_hist:
            out[c] = board_hist[c]
    return out


def load_official_52w_cand(codes: tuple[str, ...]) -> dict:
    """네이버 공식 52주 최고·최저(10분 기억, 종목별). 처음 보는 종목만 기다려서 받고, 나머지는 바로(오래되면 뒤에서 새로)."""
    _off52_seed()
    return per_code_swr("off52", codes, 600, data.fetch_official_52w, wait_miss=True,
                        spinner="후보 {n}종목의 네이버 공식 52주 값과 대조하는 중이에요.")


def _ago_txt(r) -> str:
    a = r.get("peak_ago")
    if a is None or a != a:
        return ""
    if int(a) == 0:
        pd_ = r.get("peak_date")
        return " 오늘" if pd_ is not None and pd_ == data.now_kst().date() else " · 최근 거래일"
    return f" · {int(a)}일 전"


def _nxt_status(nxt: dict) -> str:
    """넥장 상태 한 줄: 받은 시세 중 가장 최근 체결 시각과 세션."""
    ts = [(v.get("nxt_time"), v.get("nxt_session"), v.get("nxt_status")) for v in nxt.values() if v.get("nxt_time")]
    if not ts:
        return "넥장 시세 없음(KRX 기준)"
    t, sess, stt = max(ts, key=lambda x: x[0])
    name = {"PRE_MARKET": "프리마켓", "AFTER_MARKET": "애프터마켓"}.get(str(sess).upper(), "넥장")
    return f"넥장 {name} {'진행 중' if str(stt).upper() == 'OPEN' else '마감'} · 최근 체결 {t:%m/%d %H:%M}"


def _nh_spike_dates(hist: pd.DataFrame | None, dates) -> list[str]:
    """기준가·고점이 된 날 중, 그날 고가가 앞뒤 사흘 종가보다 5% 넘게 튀어나온 날(깨진 봉일 수 있는 날)."""
    if hist is None or hist.empty:
        return []
    ds = pd.to_datetime(hist["date"]).dt.strftime("%Y-%m-%d").to_numpy()
    hi = pd.to_numeric(hist["high"], errors="coerce").to_numpy(dtype=float)
    cl = pd.to_numeric(hist["close"], errors="coerce").to_numpy(dtype=float)
    out = []
    for d in {str(x)[:10] for x in dates if x is not None and str(x) not in ("NaT", "nan", "None")}:
        idx = np.flatnonzero(ds == d)
        if not len(idx):
            continue
        i = int(idx[-1])
        near = cl[max(0, i - 1):i + 2]
        near = near[np.isfinite(near)]
        if len(near) and hi[i] > near.max() * 1.05:
            out.append(d)
    return out


def _nh_fix_bars(cand: pd.DataFrame, histories: dict) -> dict:
    """후보의 기준가·고점 봉이 네이버 데이터 오류(깨진 봉)인지 확인하고, 맞으면 고쳐서 다시 계산하게 해요.
    {코드: {날짜: 고친 값}}. 고친 봉은 전 종목 창고·보드 일봉에도 반영돼요."""
    jobs = []
    for _, r in cand.head(250).iterrows():
        hist = (histories.get(r["code"]) or (None, None, None))[1]
        dd = _nh_spike_dates(hist, [r.get("ref_date"), r.get("peak_date")])
        if dd:
            jobs.append((r["code"], dd, hist))
    if not jobs:
        return {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as pool:
        found = list(pool.map(lambda j: (j[0], data.check_bars(j[0], j[1]), j[2]), jobs))
    fixed = {}
    for code, fx, hist in found:
        ok = data.confirm_bar_fix(code, hist, fx) if fx else {}
        if ok:
            fixed[code] = ok
    if not fixed:
        return {}
    S, SS = _hist_store(), _scan_store()
    for code in fixed:
        h = histories.get(code)
        if h and h[1] is not None:
            histories[code] = (h[0], data.apply_bar_fix(code, h[1]), h[2])
        with S["lock"]:
            b = S["data"].get(code)
            if b and b[1] is not None:
                S["data"][code] = (b[0], data.apply_bar_fix(code, b[1]), b[2])
        with SS["lock"]:
            a = SS["arr"].get(code)
            if a is not None:
                SS["arr"][code] = data.bars_to_arr(data.apply_bar_fix(code, data.arr_df(a)))
    return fixed


def _fix_txt(fx: dict | None) -> str:
    if not fx:
        return ""
    d, f = sorted(fx.items())[-1]
    return (f"⚠️ 네이버 {d[5:].replace('-', '/')} 일봉 오류(고가 {f['was_high']:,.0f}·종가 {f['was_close']:,.0f}, "
            f"다음 날 기준 종가는 {f['close']:,.0f}) — 고쳐서 계산")


def _nh_cand(df: pd.DataFrame, histories: dict, quotes: dict, p: dict) -> tuple[pd.DataFrame, dict]:
    """전 종목 신고가 후보 표. 🏠 홈과 🏁 신고가 후보가 같이 써서 숫자가 늘 같아요."""
    df, hsrc, quotes, prog = _nh_universe(df, histories, quotes)
    codes = data.nh_prefilter(df, p)
    ctup = tuple(sorted(codes))
    histories = _nh_hist_for(ctup, hsrc)
    nxt, nxt_err = load_nxt_quotes(ctup) if ctup else ({}, None)
    official = load_official_52w_cand(ctup) if ctup else {}

    def _nh_calc():
        cand = data.nh_candidates(df, histories, quotes, p, nxt=nxt, official=official, codes=codes)
        bar_fixed = _nh_fix_bars(cand, histories) if not cand.empty else {}
        if bar_fixed:                          # 깨진 봉을 고쳤으면 후보만 다시 계산(속도: 전 종목 재계산 X)
            cand = data.nh_candidates(df, histories, quotes, p, nxt=nxt, official=official, codes=list(cand["code"]))
        if not cand.empty:                     # 후보만 월봉을 받아 역사적/52주 신고가를 가려요
            mcodes = tuple(sorted(cand["code"].head(250)))
            with st.spinner("후보 종목의 상장 이후 월봉을 확인하는 중이에요(역사적 신고가 구분)."):
                monthlies = load_cand_monthlies(mcodes)
            if monthlies:
                cand = data.nh_candidates(df, histories, quotes, p, nxt=nxt, official=official, monthlies=monthlies,
                                          codes=list(cand["code"]))
        return cand
    _pk = tuple(sorted((k, v) for k, v in p.items() if isinstance(v, (int, float, str, bool))))
    cand = tab_memo("nh_cand", (_pk, len(codes) if codes is not None else -1, len(histories), quotes_sig(nxt), quotes_sig(quotes)),
                    _nh_calc).copy()
    return cand, {"quotes": quotes, "prog": prog, "nxt": nxt, "nxt_err": nxt_err}


def render_nh_candidates(df: pd.DataFrame, histories: dict, quotes: dict):
    st.markdown(NHC_CSS, unsafe_allow_html=True)
    p = _nh_params()
    _NH_FADE[0] = p["fade_warn"]
    cand, _x = _nh_cand(df, histories, quotes, p)
    quotes, prog, nxt, nxt_err = _x["quotes"], _x["prog"], _x["nxt"], _x["nxt_err"]
    if prog is None:
        scope_txt = f"보드 {len(df):,}종목(전 종목 목록을 못 받아 보드로만)"
    elif prog["have"] >= prog["total"] * 0.97:
        scope_txt = f"코스피·코스닥 전 종목 {prog['have']:,}개"
    else:
        scope_txt = (f"전 종목 일봉 받는 중 {prog['have']:,}/{prog['total']:,} — 받은 종목 + 보드 종목으로 먼저 보여줘요"
                     + (" (1분마다 늘어나요)" if prog["running"] else
                        f" (서버 메모리 {rss_mb():.0f}MB라 잠시 멈춤)" if rss_mb() > SCAN_MEM_MAX else ""))
    st.markdown(f'<div class="nh-head"><b>🏁 신고가 후보</b><span>기준: {data.now_kst():%y.%m.%d %H:%M} · '
                f'KRX {data.market_status(quotes)} · {_nxt_status(nxt)} · {scope_txt}</span></div>',
                unsafe_allow_html=True)
    with st.expander("읽는 법 · 판정 기준"):
        st.markdown(
            "- **기준가** = 오늘을 뺀 직전 52주(달력 1년 = 오늘−364일) 장중 최고가. 네이버 공식 52주 최고가가 더 높으면(오늘 쓴 값 제외) 공식값을 써요.\n"
            "- **지금 가격** = KRX 실시간. 장 마감 뒤 넥스트레이드 애프터마켓(15:40~20:00)·개장 전 프리마켓(08:00~08:50) 체결이 "
            "더 최근이면 **넥장 가격**으로 판정해요. 오늘 고가에도 넥장 고가를 넣어요.\n"
            "- **돌파 유지** = 오늘 고가가 기준가를 넘었고 지금 가격도 위. 장 마감 뒤 KRX 종가도 위면 **종가 확정**, 장중이면 **미확정**. "
            "오늘 고가에서 많이 밀리면 카드에 '고가서 -x%'가 붙어요.\n"
            "- **오늘 찍고 밀림** = 오늘 고가는 넘었지만 지금은 기준가 아래(종가는 돌파했는데 넥장에서 밀린 경우 포함).\n"
            "- **고점 후 밀림** = 최근 10거래일 안에 52주 고점을 찍었고 지금은 그 고점 아래. 다시 넘어야 진짜 돌파예요.\n"
            "- **임박/근접/관찰** = 기준가까지 남은 % (기본 2% / 7% / 15%).\n"
            "- **역사적 신고가** = 기준가가 상장 이후 최고가(월봉+일봉)와 같음 → 위에 매물대가 없는 자리. "
            "**52주 신고가** = 1년 고점이지만 더 위에 예전 고점이 있음(카드에 '역사 고점까지 %'). "
            "월봉을 아직 못 받은 종목은 '역사 확인 중'.\n"
            "- **⚠️ 일봉 지연** = 시세의 전일 종가가 일봉과 안 맞아 하루 넘게 늦은 일봉 → 판정을 믿을 수 없어 위 네 칸에서 뺐어요.\n"
            "- **네 칸 공통 조건** = 거래대금이 20일 평균의 1.5배↑ + 종합 RS 70↑(코스피·코스닥 전 종목 안 백분위) + 20일 평균 거래대금 10억↑. "
            "조건이 안 되는 종목은 아래 상세 리스트에만 나와요.\n"
            "- **신선 후보** = 임박·근접 + 최근 60거래일 신고가 없음 · **돌파권** = 임박·근접 중 신선 후보가 아닌 것 · "
            "**찍고 밀림** = 오늘 찍고 밀렸거나 최근 10거래일 고점에서 7% 안쪽 · 한 종목은 한 칸에만(돌파 중 > 찍고 밀림 > 신선 > 돌파권).\n"
            "- **🩹 깨진 봉 고치기** = 기준가·고점이 된 봉이 앞뒤보다 유난히 튀면, 다음 날 '전일 대비'로 거꾸로 계산한 진짜 종가와 맞춰 봐요. "
            "2% 넘게 다르면 네이버 데이터 오류로 보고 그 봉의 고가·종가를 고쳐서 계산해요(카드에 ⚠️로 표시). 예: 에스원 10/14 고가 106,500 → 86,300.\n"
            "- **대상** = 사이드바 범위와 상관없이 코스피·코스닥 전 종목(스팩·ETF·우선주 제외). 전 종목 일봉은 뒤에서 받아 두고 매일 새 봉만 붙여요.\n"
            "- 카드를 누르면 앱 안 차트가 열려요. 매수 판단은 ‘내 원칙 통과 종목’ 탭의 원칙으로 한 번 더 걸러요.")
    if nxt_err:
        st.caption(f"⚠️ {nxt_err} — 이번엔 KRX 시세로만 판정했어요.")
    if cand.empty:
        st.info("지금 조건에 맞는 신고가 후보가 없어요.")
        return
    all_fix = {c: data.BAR_FIX.get(c) for c in cand["code"] if data.BAR_FIX.get(c)}
    cand["bar_fix"] = cand["code"].map(lambda c: _fix_txt(all_fix.get(c)))

    masks = {sec: cand["section"] == sec for sec in ("신선 후보", "돌파권", "돌파 중", "찍고 밀림")}
    boxes = []
    for sec, icon, color, desc in NHC_SECTIONS:
        sub = cand[masks[sec]]
        body = "".join(_nh_card(r) for _, r in sub.head(12).iterrows()) or '<div class="nh-empty">해당 종목이 없습니다.</div>'
        more = f'<div class="nh-empty" style="padding:0.3rem 0">외 {len(sub) - 12}개는 아래 리스트에서</div>' if len(sub) > 12 else ""
        boxes.append(
            f'<div class="nh-box"><div class="nh-box-h"><div class="nh-box-t"><span>{icon} {sec}</span>'
            f'<span class="cnt" style="color:{color}">{len(sub)}</span></div><div class="nh-box-d">{desc}</div></div>'
            f'<div class="nh-box-b">{body}{more}</div></div>')
    st.markdown(f'<div class="nh-grid">{"".join(boxes)}</div>', unsafe_allow_html=True)
    fixed_rows = cand[cand["bar_fix"].astype(bool)]
    if len(fixed_rows):
        st.caption("🩹 네이버 일봉이 앞뒤와 안 맞는 깨진 봉을 고쳐서 계산한 종목: "
                   + " · ".join(f"{n}({t.split('(')[0].replace('⚠️ 네이버 ', '').replace(' 일봉 오류', '')})"
                                for n, t in zip(fixed_rows["name"], fixed_rows["bar_fix"]))
                   + " — 다음 날 '전일 대비'로 거꾸로 계산한 진짜 종가와 2% 넘게 다르고, 앞뒤보다 고가만 튀어나온 봉이에요.")
    lag = cand[cand["data_lag"].map(_is_true)]
    if len(lag):
        st.caption(f"⚠️ 일봉이 늦게 들어온 {len(lag)}종목은 판정에서 뺐어요: "
                   + ", ".join(lag["name"].astype(str).head(15)) + (" …" if len(lag) > 15 else "")
                   + " (다음 새로고침에 일봉을 다시 받아요)")

    # ── 상세 후보 리스트 ──
    st.markdown('<div class="nh-head"><b style="font-size:1.15rem">상세 후보 리스트</b></div>', unsafe_allow_html=True)
    counts = cand["nh_state"].value_counts()
    opts = ["전체"] + list(data.NHC_STATES)
    c1, c2, c3, c4 = st.columns([4.2, 1.3, 1.2, 1.4])
    pick = c1.segmented_control("상태", opts, default="전체", key="nhc_pick2", label_visibility="collapsed",
                                format_func=lambda s: f"{NHC_LABEL.get(s, s)} {len(cand) if s == '전체' else int(counts.get(s, 0))}")
    kind = c2.selectbox("구분", ["전체", "역사적", "52주"], key="nhc_kind", label_visibility="collapsed",
                        format_func=lambda s: {"전체": "신고가 구분 전체", "역사적": "역사적 신고가만", "52주": "52주 신고가만"}[s])
    sort_by = c3.selectbox("정렬", ["상태순", "등락률", "거래대금 배수", "RS", "ATR%"], key="nhc_sort2",
                           label_visibility="collapsed")
    q = c4.text_input("종목·코드 검색", key="nhc_q", placeholder="🔍 종목·코드 검색", label_visibility="collapsed")
    v = cand if pick in (None, "전체") else cand[cand["nh_state"] == pick]
    if kind == "역사적":
        v = v[v["nh_kind"] == "역사적"]
    elif kind == "52주":
        v = v[v["nh_kind"] != "역사적"]
    if q:
        v = v[v["name"].str.contains(q, case=False, na=False, regex=False) | v["code"].str.contains(q, na=False, regex=False)]
    key = {"등락률": "change", "거래대금 배수": "tv_ratio", "RS": "rs", "ATR%": "atr_pct"}.get(sort_by)
    if key:
        v = v.sort_values(key, ascending=False, na_position="last")
    if v.empty:
        st.info("해당 종목이 없어요.")
        return
    rows = []
    for i, (_, r) in enumerate(v.head(150).iterrows(), 1):
        val, lab = _dist_html(r)
        brk = r["nh_state"] == "돌파"
        lag_b = '<span class="nh-kind lag">⚠️ 지연</span>' if _is_true(r.get("data_lag")) else ""
        src = "" if r.get("price_src") == "KRX" else f'<small>{html.escape(str(r["price_src"]))}</small>'
        ref_d = _md(r.get("ref_date")) if _md(r.get("ref_date")) else ("공식" if r.get("ref_src") == "네이버 공식" else "")
        rows.append(
            f'<tr><td class="c rk hide-m">{i}</td>'
            f'<td class="l nm"><a href="?chart={html.escape(str(r["code"]))}" target="_self">{html.escape(str(r["name"]))}</a>'
            f'<small>{r["code"]} · {html.escape(str(r["group"]))}</small></td>'
            f'<td class="c"><span class="nh-pill s-{r["nh_state"]}">{NHC_LABEL[r["nh_state"]]}</span>'
            f'<small>{html.escape(_s(r.get("confirm")))}</small></td>'
            f'<td class="c">{_kind_badge(r)}{lag_b}</td>'
            f'<td class="sp"><div class="sp-lab">{val}<span>{lab}</span></div>'
            f'{_spark_svg(r["spark"], r["ref_high"], brk)}</td>'
            f'<td><b class="px">{r["nh_price"]:,.0f}원</b>{src}</td>'
            f'<td><b class="px">{r["ref_high"]:,.0f}원</b><small>{ref_d}</small></td>'
            f'<td class="hide-m"><b class="px">{r["peak"]:,.0f}원</b><small>{_md(r["peak_date"])}'
            f'{_ago_txt(r)}</small></td>'
            f'<td><b>{_chg_html(r["change"])}</b></td>'
            f'<td class="hide-m"><b class="px">{_tv_eok(r["tv_today"])}</b><small>20평균 '
            f'{"-" if pd.isna(r["tv_ratio"]) else format(r["tv_ratio"], ".1f") + "배"}</small></td>'
            f'<td><b class="rs">{_n(r["rs"])}</b><small>1M {_n(r["rs_1m"])}</small></td></tr>')
    head = ('<tr><th class="c hide-m">순위</th><th class="l">종목</th><th class="c">상태</th><th class="c">신고가 구분</th>'
            '<th>기준·고점 대비</th><th>지금 가격</th><th>기준가(직전 52주)</th><th class="hide-m">52주 고점</th>'
            '<th>등락률</th><th class="hide-m">거래대금</th><th>RS</th></tr>')
    st.markdown(f'<div class="nh-tbl-wrap"><table class="nh-tbl">{head}{"".join(rows)}</table></div>',
                unsafe_allow_html=True)
    if len(v) > 150:
        st.caption(f"앞 150개만 보여줘요(전체 {len(v)}개). 상태 필터나 검색으로 좁혀 보세요.")
    st.caption("기준가 = 오늘을 뺀 직전 52주(달력 1년) 장중 최고가(돌파 판정선) · 52주 고점 = 오늘 포함 · "
               "스파크라인은 최근 120거래일 종가, 점선이 기준가 · 등락률은 지금 가격(넥장 포함) 기준")


# ─────────────────────────── 💥 거래량 폭발 ───────────────────────────
def _vol_svg(vol, close, split: int | None, recent: int, mult_line: float | None = None, w: int = 220, hgt: int = 44) -> str:
    """거래량 막대(최근 구간 빨강, 조용한 구간 회색 배경) + 종가 선."""
    vol = [x or 0 for x in (vol or [])]
    close = [x for x in (close or [])]
    n = len(vol)
    if n < 10:
        return ""
    vmax = max(vol) or 1
    bw = w / n
    parts = [f'<svg width="{w}" height="{hgt}" viewBox="0 0 {w} {hgt}" style="display:block">']
    if split is not None:
        s = max(0, split)
        parts.append(f'<rect x="{s * bw:.1f}" y="0" width="{(n - recent - s) * bw:.1f}" height="{hgt}" fill="#EEF1F3"/>')
    for i, x in enumerate(vol):
        bh = (hgt - 2) * x / vmax
        col = "#D6333B" if i >= n - recent else "#9AA9B3"
        parts.append(f'<rect x="{i * bw:.2f}" y="{hgt - bh:.1f}" width="{max(bw - 0.4, 0.6):.2f}" height="{bh:.1f}" fill="{col}"/>')
    cl = [c for c in close if c == c]
    if len(cl) >= 2:
        lo, hi = min(cl), max(cl)
        rng = (hi - lo) or 1
        pts = " ".join(f"{(i + 0.5) * bw:.1f},{2 + (hgt * 0.55) * (1 - (c - lo) / rng):.1f}"
                       for i, c in enumerate(close) if c == c)
        parts.append(f'<polyline points="{pts}" fill="none" stroke="#16212B" stroke-width="1.1" opacity="0.8"/>')
    parts.append("</svg>")
    return "".join(parts)


_VS_SPEC: dict = {}


def _vs_chart(hist: pd.DataFrame, name: str, recent: int, quiet: int):
    """일진전기 화면처럼: 위 캔들 + 이동평균, 아래 거래량(상승 빨강·하락 파랑).
    ⚡ 같은 일봉이면 그림 설계도(vega-lite)를 기억해 두고 바로 그려요(그림 만들기·변환이 탭마다 0.1~0.3초 걸렸어요)."""
    try:
        key = (id(hist), len(hist), float(hist["close"].iat[-1]), float(hist["volume"].iat[-1]), str(hist["date"].iat[-1]),
               name, recent, quiet)
    except Exception:  # noqa: BLE001
        key = None
    hit = _VS_SPEC.get(key) if key else None
    if hit is not None and hit[0] is hist:
        st.vega_lite_chart(hit[1], use_container_width=True)
        st.vega_lite_chart(hit[2], use_container_width=True)
        return
    top, bottom = _vs_chart_build(hist, name, recent, quiet)
    if key:
        if len(_VS_SPEC) > 300:
            _VS_SPEC.clear()
        _VS_SPEC[key] = (hist, top.to_dict(), bottom.to_dict())
    st.altair_chart(top)
    st.altair_chart(bottom)


def _vs_chart_build(hist: pd.DataFrame, name: str, recent: int, quiet: int):
    h = hist.tail(250).copy()
    h["date"] = pd.to_datetime(h["date"])
    for n_ in (5, 20, 60, 120):
        h[f"MA{n_}"] = hist["close"].rolling(n_).mean().tail(250).values
    h["up"] = h["close"] >= h["open"]
    base = alt.Chart(h).encode(x=alt.X("date:T", title=None, axis=alt.Axis(format="%y.%m", labelAngle=0, grid=False)))
    color = alt.condition("datum.up", alt.value(UP), alt.value(DOWN))
    wick = base.mark_rule().encode(y=alt.Y("low:Q", title=None, scale=alt.Scale(zero=False)), y2="high:Q", color=color)
    body = base.mark_bar(width=2.4).encode(y="open:Q", y2="close:Q", color=color,
                                           tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), alt.Tooltip("close:Q", format=",.0f"),
                                                    alt.Tooltip("volume:Q", format=",.0f")])
    ma = alt.Chart(h.melt("date", value_vars=["MA5", "MA20", "MA60", "MA120"], var_name="선", value_name="값").dropna()) \
        .mark_line(strokeWidth=1.2).encode(
            x="date:T", y="값:Q",
            color=alt.Color("선:N", scale=alt.Scale(domain=["MA5", "MA20", "MA60", "MA120"],
                                                    range=["#1FA75A", "#D6333B", "#F29A18", "#8E5CC4"]),
                            legend=alt.Legend(orient="top", title=None)))
    top = (wick + body + ma).properties(height=240, width="container", title=name)
    qstart = h["date"].iloc[max(0, len(h) - recent - quiet)]
    rstart = h["date"].iloc[max(0, len(h) - recent)]
    band = alt.Chart(pd.DataFrame({"s": [qstart], "e": [rstart]})).mark_rect(color="#EEF1F3", opacity=0.9) \
        .encode(x="s:T", x2="e:T")
    vol = base.mark_bar(width=2.4).encode(y=alt.Y("volume:Q", title=None, axis=alt.Axis(format="~s")), color=color)
    bottom = (band + vol).properties(height=110, width="container")
    return top, bottom


def render_volume_surge(df: pd.DataFrame, histories: dict, quotes: dict):
    st.markdown(NHC_CSS, unsafe_allow_html=True)
    st.markdown('<div class="nh-head"><b>💥 거래량 폭발</b><span>몇 달 조용하던 거래량이 갑자기 터진 국내 종목</span></div>',
                unsafe_allow_html=True)
    d = data.VS_DEFAULTS
    c1, c2, c3, c4 = st.columns(4)
    quiet = c1.segmented_control("조용했던 기간", [60, 90, 120], default=int(d["quiet"]), key="vs_quiet",
                                 format_func=lambda x: f"{x}일")
    recent = c2.segmented_control("최근 며칠 안에 터졌나", [1, 3, 5, 10], default=int(d["recent"]), key="vs_recent",
                                  format_func=lambda x: "오늘" if x == 1 else f"{x}일")
    mult = c3.slider("폭발 배수(평소 거래량의 몇 배)", 2.0, 10.0, float(d["mult"]), 0.5, key="vs_mult")
    min_tv = c4.number_input("폭발일 거래대금 최소(억)", 0, 5000, int(d["min_tv"] / 1e8), 5, key="vs_mintv")
    with st.expander("⚙️ 조용함 기준 · 추가 필터"):
        e1, e2, e3 = st.columns(3)
        quiet_cap = e1.slider("조용함: 5일 평균 거래량이 평소의 몇 배를 안 넘었나", 1.3, 4.0, float(d["quiet_cap"]), 0.1,
                              key="vs_qcap", help="낮출수록 더 '말라 있던' 종목만 남아요. 하루 이틀 튄 날은 5일 평균이라 괜찮아요.")
        only_quiet = e1.toggle("조용함 조건 적용", value=True, key="vs_onlyq")
        only_up = e2.toggle("폭발일이 양봉인 종목만", value=True, key="vs_up",
                            help="거래량이 터진 날 종가가 시가 위(빨간 봉)인 경우만. 대량 음봉(투매)은 빼요.")
        only_above = e2.toggle("최근 수익률 플러스만", value=False, key="vs_pos")
        max_to_high = e3.slider("신고가까지 % 이내만 (100=전체)", 5, 100, 100, 5, key="vs_toh")
    quiet, recent = quiet or int(d["quiet"]), recent or int(d["recent"])
    p = {"quiet": quiet, "recent": recent, "mult": mult, "quiet_cap": quiet_cap, "min_tv": min_tv * 1e8}
    res = tab_memo("vs", (tuple(sorted((k, v) for k, v in p.items() if isinstance(v, (int, float, str, bool)))), only_quiet, len(histories)), lambda: data.volume_surges(df, histories, quotes, p, only_quiet=only_quiet))
    if not res.empty:
        if only_up:
            res = res[res["vs_peak_up"] == True]  # noqa: E712
        if only_above:
            res = res[pd.to_numeric(res["vs_ret"], errors="coerce") > 0]
        if max_to_high < 100:
            res = res[pd.to_numeric(res["to_high"], errors="coerce") <= max_to_high]
    if res.empty:
        st.info("지금 조건에 맞는 종목이 없어요. 폭발 배수를 낮추거나 기간을 늘려 보세요.")
        return
    today = data.now_kst().date()
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("찾은 종목", f"{len(res)}")
    k2.metric("오늘 터짐", f"{int((res['vs_since'] == 0).sum())}")
    k3.metric("2일 이상 연속·반복", f"{int((res['vs_days'] >= 2).sum())}")
    k4.metric("신고가 10% 이내", f"{int((pd.to_numeric(res['to_high'], errors='coerce') <= 10).sum())}")

    sort_by = st.segmented_control("정렬", ["폭발 배수", "최근 수익률", "말라 있던 정도", "RS", "신고가까지"],
                                   default="폭발 배수", key="vs_sort", label_visibility="collapsed")
    key, asc = {"최근 수익률": ("vs_ret", False), "말라 있던 정도": ("vs_dry", True), "RS": ("rs", False),
                "신고가까지": ("to_high", True)}.get(sort_by or "", ("vs_mult", False))
    res = res.sort_values(key, ascending=asc, na_position="last").reset_index(drop=True)

    rows = []
    for i, r in res.head(120).iterrows():
        tag = ""
        if r["vs_days"] >= 2:
            tag = f'<span class="vs-tag multi">{int(r["vs_days"])}일 폭발</span>'
        elif r["vs_days"] == 1:
            tag = '<span class="vs-tag first">1회 폭발</span>'
        if r["vs_peak_up"] is False:
            tag += '<span class="vs-tag dn">음봉</span>'
        pk = r["vs_peak_date"]
        pk_txt = "오늘" if pk == today else f"{pk:%m/%d}"
        dry = "-" if pd.isna(r["vs_dry"]) else f"{r['vs_dry']:.2f}"
        rows.append(
            f'<tr><td class="c rk hide-m">{i + 1}</td>'
            f'<td class="l nm"><a href="?chart={html.escape(str(r["code"]))}" target="_self">{html.escape(str(r["name"]))}</a>{tag}'
            f'<small>{r["code"]} · {html.escape(str(r["group"]))}</small></td>'
            f'<td class="sp">{_vol_svg(r["vs_vol"], r["vs_close"], r["vs_split"], recent)}</td>'
            f'<td><b class="rs" style="color:{UP}">{r["vs_mult"]:.1f}배</b><small>{pk_txt} · 평균 {r["vs_avg_mult"]:.1f}배</small></td>'
            f'<td><b class="px">{_tv_eok(r["vs_peak_tv"])}</b><small>폭발일 거래대금</small></td>'
            f'<td>{_chg_html(r["vs_ret"])}<small>오늘 {_chg_html(r["change"])}</small></td>'
            f'<td class="hide-m"><b>{dry}</b><small>횡보폭 {_pct(r["vs_range"])}</small></td>'
            f'<td><b>{"-" if pd.isna(r["to_high"]) else format(r["to_high"], ".1f") + "%"}</b>'
            f'<small>{"정배열" if r.get("aligned") == True else ""}</small></td>'  # noqa: E712
            f'<td><b class="rs">{_n(r["rs"])}</b><small>1M {_n(r["rs_1m"])}</small></td></tr>')
    head = ('<tr><th class="c hide-m">순위</th><th class="l">종목</th>'
            f'<th class="l">거래량 {len(res.iloc[0]["vs_vol"] or [])}일 (회색=조용한 {quiet}일)</th>'
            f'<th>폭발 배수</th><th>거래대금</th><th>최근 {recent}일</th><th class="hide-m">거래 수준</th>'
            '<th>신고가까지</th><th>RS</th></tr>')
    st.markdown(f'<div class="nh-tbl-wrap"><table class="nh-tbl">{head}{"".join(rows)}</table></div>',
                unsafe_allow_html=True)
    st.caption(f"폭발 배수 = 최근 {recent}거래일 중 가장 큰 거래량 ÷ 그 앞 {quiet}거래일 거래량 중앙값 · "
               "평균 = 최근 구간 평균 배수 · 거래 수준 = 조용한 기간 중앙값 ÷ 그 앞 1년 중앙값(1보다 작을수록 평소보다 말라 있었음) · "
               "횡보폭 = 조용한 기간 종가 최고/최저 차이")

    labels = {r.code: f"{r.name} ({r.code}) · {r.vs_mult:.1f}배" for r in res.head(120).itertuples()}
    code = st.selectbox("차트로 보기", list(labels), format_func=labels.get, key="vs_chart_code")
    hist = (histories.get(code) or (None, data.empty_frame(), None))[1]
    if hist is not None and not hist.empty:
        _vs_chart(hist, labels[code], recent, quiet)
    with st.expander("ℹ️ 이 탭을 쓰는 법"):
        st.markdown(
            "- 일진전기처럼 **몇 달 동안 거래량이 말라 있다가** 최근 며칠 사이 평소의 몇 배가 터진 종목을 찾아요.\n"
            "- 조용함 조건: 조용한 기간 동안 **5일 평균 거래량**이 평소(중앙값)의 N배를 넘은 적이 없어야 해요. "
            "하루 튄 날은 괜찮지만, 며칠씩 거래가 붙었던 종목은 빠져요.\n"
            "- 거래량 폭발 자체는 매수 신호가 아니에요. 폭발 뒤 **고가 근처에서 버티는지(눌림 거래량 감소)**, "
            "신고가 돌파로 이어지는지를 🏁 신고가 후보 · ‘내 원칙 통과 종목’ 탭과 같이 보세요.\n"
            "- 보드에 넣은 종목(stocks.py) 안에서만 찾아요. 오늘 봉은 실시간 누적 거래량이라 장중엔 계속 커져요.")


V52_CSS = """
<style>
.v52-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: .6rem; margin: .2rem 0 .8rem; }
.v52-kpis div { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; padding: .65rem .8rem; }
.v52-kpis span { display: block; font-size: .74rem; color: #6B7A84; }
.v52-kpis b { font-size: 1.45rem; font-weight: 800; color: #16212B; font-variant-numeric: tabular-nums; }
.v52-kpis b small { font-size: .78rem; font-weight: 600; color: #7A8A94; margin-left: .2rem; }
.v52-secs { display: flex; flex-wrap: wrap; gap: .4rem; margin: 0 0 .9rem; align-items: center; }
.v52-secs .t { font-size: .78rem; font-weight: 700; color: #51616C; margin-right: .2rem; }
.v52-sec { font-size: .78rem; font-weight: 700; padding: .25rem .6rem; border-radius: 999px; background: #F2EEFE; color: #5B3FD0; }
.v52-sec b { margin-left: .25rem; font-weight: 800; }
.v52-sec.hot { background: #5B3FD0; color: #FFFFFF; }
.v52-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: .8rem; }
.v52-card { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 14px; padding: .8rem .9rem .75rem; display: flex;
  flex-direction: column; gap: .5rem; box-shadow: 0 1px 2px rgba(22,33,43,.04); min-width: 0; }
.v52-card.k-brk { border-top: 3px solid #D6333B; } .v52-card.k-climax { border-top: 3px solid #F29A18; }
.v52-card.k-dump { border-top: 3px solid #1F66C9; } .v52-card.k-wake { border-top: 3px solid #7C5CFA; }
.v52-card.k-watch { border-top: 3px solid #B0BCC4; }
.v52-top { display: flex; justify-content: space-between; align-items: flex-start; gap: .5rem; }
.v52-nm { min-width: 0; }
.v52-nm .rk { display: inline-flex; align-items: center; justify-content: center; width: 1.35rem; height: 1.35rem; border-radius: 6px;
  background: #16212B; color: #FFFFFF; font-size: .72rem; font-weight: 800; margin-right: .35rem; vertical-align: 2px; }
.stApp .v52-nm a { color: #16212B; font-weight: 800; font-size: 1.05rem; text-decoration: none; }
.v52-nm small { display: block; font-size: .72rem; color: #7A8A94; margin-top: .1rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.v52-kind { font-size: .72rem; font-weight: 800; padding: .18rem .55rem; border-radius: 7px; white-space: nowrap; }
.v52-kind.brk { background: #FCE4E5; color: #C0262E; } .v52-kind.climax { background: #FFF1D6; color: #A65A00; }
.v52-kind.dump { background: #E4EDFA; color: #1F66C9; } .v52-kind.wake { background: #EFEAFE; color: #5B3FD0; }
.v52-kind.watch { background: #EEF1F3; color: #51616C; }
.v52-big { display: flex; align-items: baseline; gap: .5rem; flex-wrap: wrap; }
.v52-big b { font-size: 1.7rem; font-weight: 900; color: #D6333B; letter-spacing: -.02em; font-variant-numeric: tabular-nums; }
.v52-big span { font-size: .76rem; color: #51616C; }
.v52-keys { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: .3rem; }
.v52-keys div { background: #F5F7F9; border-radius: 8px; padding: .3rem .45rem; font-size: .64rem; color: #6B7A84; min-width: 0;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.v52-keys b { display: block; font-size: .88rem; font-weight: 800; color: #16212B; font-variant-numeric: tabular-nums; }
.v52-spark svg { width: 100%; height: 46px; display: block; }
.v52-spark .lg { display: flex; justify-content: space-between; font-size: .64rem; color: #8A98A1; margin-top: .1rem; }
.v52-why { background: #FAF9FF; border: 1px solid #ECE7FD; border-radius: 10px; padding: .5rem .6rem; }
.v52-why .h { font-size: .72rem; font-weight: 800; color: #5B3FD0; margin-bottom: .25rem; }
.v52-why .chips { display: flex; flex-wrap: wrap; gap: .25rem; margin-bottom: .3rem; }
.v52-chip { font-size: .68rem; font-weight: 700; padding: .1rem .45rem; border-radius: 6px; background: #EEF1F3; color: #3E4C55; }
.v52-chip.earn { background: #FCE4E5; color: #C0262E; } .v52-chip.deal { background: #FFE8D6; color: #C2570E; }
.v52-chip.mna { background: #E3F4EA; color: #1B6B3E; } .v52-chip.tech { background: #E0F2FE; color: #0369A1; }
.v52-chip.policy { background: #FFF1C9; color: #8A5E00; } .v52-chip.report { background: #EFEAFE; color: #5B3FD0; }
.v52-chip.share { background: #E7F7F3; color: #0F766E; } .v52-chip.bad { background: #1F66C9; color: #FFFFFF; }
.v52-chip.fact { background: #FFFFFF; border: 1px solid #DDE3E7; color: #3E4C55; }
.v52-why p { font-size: .76rem; color: #26343E; margin: 0 0 .3rem; line-height: 1.45; }
.v52-news { display: flex; gap: .35rem; font-size: .74rem; line-height: 1.35; margin-top: .15rem; min-width: 0; }
.v52-news .t { color: #8A98A1; white-space: nowrap; font-variant-numeric: tabular-nums; }
.stApp .v52-news a { color: #26343E; text-decoration: none; overflow: hidden; text-overflow: ellipsis; display: -webkit-box;
  -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.stApp .v52-news a:hover { text-decoration: underline; }
.v52-news.old .t::after { content: " (이전)"; }
.v52-foot { display: flex; justify-content: space-between; gap: .4rem; font-size: .7rem; color: #6B7A84; flex-wrap: wrap; }
.v52-foot b { color: #16212B; }
@media (max-width: 1100px) { .v52-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 700px) { .v52-grid { grid-template-columns: 1fr; } .v52-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .v52-big b { font-size: 1.45rem; } }
</style>
"""


@st.cache_data(ttl=300, show_spinner=False, max_entries=6)
def _v52_news(codes: tuple[str, ...]) -> dict:
    """종목별 네이버 뉴스(최근 15개, 5분 기억)."""
    from concurrent.futures import ThreadPoolExecutor as _TPE

    def one(c):
        try:
            return c, holdings.naver_news(c, 15) or []
        except Exception:  # noqa: BLE001
            return c, []
    with _TPE(max_workers=8) as ex:
        return dict(ex.map(one, codes))


def _v52_pick_news(items: list[dict], peak) -> tuple[list[dict], bool]:
    """거래량이 터진 날(전날 오후 ~ 다음날) 뉴스만. 없으면 가장 최근 뉴스(이전 것 표시)."""
    from datetime import timedelta as _td
    ok_days = {(peak + _td(days=k)).strftime("%m/%d") for k in (-2, -1, 0, 1)}
    hit = [x for x in items if str(x.get("time") or "")[:5] in ok_days]
    return (hit, True) if hit else (items[:2], False)


def _v52_svg(vol: list, up: list, pk: int | None, prev: int | None, w: int = 300, hgt: int = 46) -> str:
    """최근 120거래일 거래량 막대: 터진 날 = 진한 빨강 · 직전 52주 최대 = 점선 · 양봉 연빨강/음봉 연파랑."""
    vol = [x or 0 for x in (vol or [])]
    n = len(vol)
    if n < 10:
        return ""
    pk = int(pk) if pk is not None and pk == pk else None          # 표를 거치면 None이 NaN(float)이 돼요
    prev = int(prev) if prev is not None and prev == prev else None
    vmax = max(vol) or 1
    bw = w / n
    parts = [f'<svg viewBox="0 0 {w} {hgt}" preserveAspectRatio="none">']
    for i, x in enumerate(vol):
        bh = max(0.6, (hgt - 2) * x / vmax)
        if i == pk:
            col = "#D6333B"
        else:
            col = "#F3B9BC" if (up[i] if i < len(up) else True) else "#BCD0EE"
        parts.append(f'<rect x="{i * bw:.2f}" y="{hgt - bh:.1f}" width="{max(bw - 0.5, 0.6):.2f}" height="{bh:.1f}" fill="{col}" rx="0.6"/>')
    if prev is not None and 0 <= prev < n:
        y = hgt - (hgt - 2) * vol[prev] / vmax
        parts.append(f'<line x1="0" x2="{w}" y1="{y:.1f}" y2="{y:.1f}" stroke="#16212B" stroke-width="0.8" stroke-dasharray="3 2" opacity=".55"/>')
    parts.append("</svg>")
    return "".join(parts)


def _v52_x(x) -> str:
    """직전 최대 대비 배수 — 2배 미만은 소수 둘째 자리까지(1.03배처럼 '살짝 넘음'도 보이게)."""
    if x is None or x != x:
        return "-"
    return f"{x:.2f}배" if x < 2 else f"{x:.1f}배"


def _v52_vol(v) -> str:
    if v is None or v != v:
        return "-"
    return f"{v / 1e8:,.2f}억주" if v >= 1e8 else (f"{v / 1e4:,.0f}만주" if v >= 1e4 else f"{v:,.0f}주")


IPO_CSS = """
<style>
.ipo-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 0.6rem; margin: 0.2rem 0 0.8rem; }
.ipo-kpis div { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; padding: 0.6rem 0.8rem; }
.ipo-kpis span { display: block; font-size: 0.76rem; color: #6B7A84; }
.ipo-kpis b { font-size: 1.35rem; font-weight: 800; color: #16212B; font-variant-numeric: tabular-nums; }
.ipo-kpis small { font-size: 0.75rem; color: #7A8A94; margin-left: 0.15rem; font-weight: 600; }
.ipo-src { font-size: 0.76rem; color: #7A8A94; margin: -0.3rem 0 0.6rem; }
@media (max-width: 640px) { .ipo-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
</style>
"""
IPO_STATE_ICON = {"brk": "🚀", "near": "📦", "early": "🌱", "pull": "↘️", "below": "📉", "none": "·"}


def render_ipo(df: pd.DataFrame, histories: dict, quotes: dict):
    """🆕 신규상장 — 최근 1년 코스피·코스닥 신규상장(스팩·코넥스 제외). 공모가·시초가는 KIND, 시세는 네이버 실시간."""
    st.markdown(NHC_CSS + IPO_CSS, unsafe_allow_html=True)
    st.markdown('<div class="nh-head"><b>🆕 신규상장</b><span>최근 1년 상장 종목 — 공모가 대비 · 상장 후 고점 돌파(IPO 베이스)</span></div>',
                unsafe_allow_html=True)
    info = ipo_mod.load()
    items = info.get("items") or []
    if not items:
        st.info("신규상장 목록(ipo_list.json)이 아직 없어요. GitHub Actions '🆕 신규상장 갱신'이 평일 저녁에 만들어요.")
        return
    codes = tuple(x["code"] for x in items)
    hist = {c: histories[c] for c in codes if c in histories}
    need = [c for c in codes if c not in hist]
    if need:
        hist.update(get_histories(need, label=f"신규상장 {len(need)}종목 일봉을 불러오는 중이에요."))
    qs = {c: quotes[c] for c in codes if c in quotes}
    if len(qs) < len(codes):
        got, _err = load_quotes(tuple(c for c in codes if c not in qs))
        qs.update(got or {})
    t = tab_memo("ipo", (info.get("updated"), len(hist), sum(int((q or {}).get("price") or 0) for q in qs.values())),
                 lambda: data.ipo_scan(items, hist, qs))
    if t.empty:
        st.info("신규상장 종목 시세를 아직 못 받았어요.")
        return
    c1, c2, c3 = st.columns([1.4, 1.4, 1])
    period = c1.segmented_control("상장 시기", [30, 90, 180, 365], default=365, key="ipo_period",
                                  format_func=lambda x: f"최근 {x}일" if x < 365 else "1년 전체") or 365
    mk = c2.segmented_control("시장", ["전체", "코스피", "코스닥"], default="전체", key="ipo_mk") or "전체"
    sort_by = c3.selectbox("정렬", ["상장일(최신)", "공모가 대비", "상장 후 고점 대비", "오늘 등락", "20일 거래대금"], key="ipo_sort")
    today = data.now_kst().date()
    v = t[pd.to_datetime(t["list_date"]).dt.date >= today - timedelta(days=int(period))]
    if mk != "전체":
        v = v[v["market"] == mk]
    key = {"공모가 대비": "vs_offer", "상장 후 고점 대비": "from_high", "오늘 등락": "change", "20일 거래대금": "tv20"}.get(sort_by)
    v = v.sort_values(key, ascending=False, na_position="last") if key else v.sort_values("list_date", ascending=False)
    up = v["vs_offer"].dropna()
    st.markdown(
        '<div class="ipo-kpis">'
        f'<div><span>신규상장(조건 안)</span><b>{len(v)}<small>종목</small></b></div>'
        f'<div><span>공모가 위</span><b>{int((up > 0).sum())}<small>/ {len(up)}</small></b></div>'
        f'<div><span>공모가 대비 중앙값</span><b>{(f"{up.median():+.1f}%" if len(up) else "-")}</b></div>'
        f'<div><span>🚀 상장 후 고점 돌파</span><b>{int((v["state_key"] == "brk").sum())}<small>종목</small></b></div></div>'
        f'<div class="ipo-src">출처: 한국거래소 KIND(상장일·공모가·상장일 시가·업종·주요제품, {html.escape(str(info.get("updated") or ""))} 갱신) · '
        '현재가·고가·거래량은 네이버 실시간. 스팩·코넥스는 뺐어요.</div>', unsafe_allow_html=True)
    show = v.assign(
        상태=[f"{IPO_STATE_ICON.get(k, '·')} {s_}" for k, s_ in zip(v["state_key"], v["state"])],
        상장후고점일=[f"{x:%m/%d}" if x is not None and x == x else "-" for x in v["ipo_high_date"]],
        거래대금20=v["tv20"] / 1e8,
        차트=["?chart=" + c for c in v["code"]],
    )
    st.dataframe(
        show[["name", "차트", "market", "list_date", "days", "offer", "open1_vs_offer", "price", "change", "vs_offer",
              "ipo_high", "상장후고점일", "from_high", "거래대금20", "상태", "product"]],
        hide_index=True, width="stretch", height=min(38 * (len(show) + 1) + 3, 640),
        column_config={
            "name": st.column_config.TextColumn("종목", pinned=True),
            "차트": st.column_config.LinkColumn("차트", display_text="🕯️", width="small"),
            "market": st.column_config.TextColumn("시장", width="small"),
            "list_date": st.column_config.TextColumn("상장일"),
            "days": st.column_config.NumberColumn("거래일", format="%d일", help="상장일부터 오늘까지 거래일 수"),
            "offer": st.column_config.NumberColumn("공모가", format="localized", help="KIND (수정)공모가"),
            "open1_vs_offer": st.column_config.NumberColumn("시초가 vs 공모가", format="%+.1f%%",
                                                            help="상장일 시가가 공모가보다 몇 % 높았는지(KIND)"),
            "price": st.column_config.NumberColumn("현재가", format="localized"),
            "change": st.column_config.NumberColumn("오늘", format="%+.2f%%"),
            "vs_offer": st.column_config.NumberColumn("공모가 대비", format="%+.1f%%"),
            "ipo_high": st.column_config.NumberColumn("상장 후 최고가", format="localized", help="상장일부터 일봉 고가 최고값(오늘 장중 포함)"),
            "상장후고점일": st.column_config.TextColumn("고점일", width="small"),
            "from_high": st.column_config.NumberColumn("고점 대비", format="%+.1f%%"),
            "거래대금20": st.column_config.NumberColumn("20일 평균 거래대금(억)", format="%.0f"),
            "상태": st.column_config.TextColumn("상태", width="medium"),
            "product": st.column_config.TextColumn("주요제품(KIND)", width="large"),
        })
    up_list = info.get("upcoming") or []
    if up_list:
        with st.expander(f"📅 상장 예정 {len(up_list)}종목 (KIND 공모기업 현황)", expanded=False):
            st.dataframe(pd.DataFrame([{
                "종목": u["name"], "상장 예정일": u.get("list_date"), "청약": u.get("sub"),
                "공모가(확정)": f"{u['offer']:,.0f}원" if u.get("offer") else "미정",
                "공모금액(억)": round(u["amount_mil"] / 100) if u.get("amount_mil") else None, "주관사": u.get("broker")}
                for u in up_list]), hide_index=True, width="stretch")
    labels = {r.code: f"{r.name} ({r.code}) · {r.list_date} 상장" for r in v.itertuples()}
    if labels:
        code = st.selectbox("차트로 크게 보기", list(labels), format_func=labels.get, key="ipo_chart_code")
        h = (hist.get(code) or (None, data.empty_frame(), None))[1]
        if h is not None and len(h) >= 2:
            _vs_chart(h, labels[code], min(20, len(h)), 0)
        else:
            st.caption("상장 첫날이라 차트로 볼 봉이 아직 부족해요.")
    with st.expander("ℹ️ 이 탭을 읽는 법"):
        st.markdown(
            "- **목록**: 한국거래소 KIND '신규상장 기업'(상장유형 = 신규상장)에서 최근 1년 코스피·코스닥 종목. "
            "스팩·리츠·코넥스는 뺐어요. 평일 저녁 GitHub Actions가 새로 받아 커밋해요.\n"
            "- **공모가**는 KIND (수정)공모가(무상증자 등 반영), **시초가 vs 공모가**는 상장일 시가 기준이에요.\n"
            "- **상장 후 최고가**: 일봉이 상장일부터라 52주 최고가 = 상장 후 최고가예요(상장 첫날 장중 고가 포함).\n"
            f"- **상태**(사실 조건만): 🌱 상장 {data.IPO_BASE_MIN_DAYS}거래일 전 = 베이스 전 · "
            "🚀 현재가가 어제까지의 상장 후 최고가 위(종가로 확인 필요) · "
            f"📦 고점 {data.IPO_NEAR_PCT}% 안 = 베이스 관찰 · ↘️ 고점 대비 조정 · 📉 공모가 아래.\n"
            "- 오닐의 IPO 베이스: 상장 후 몇 주~몇 달 다지며 만든 고점을 거래량 실어 뚫을 때가 첫 타점이에요. "
            "매수 판단은 늘 내 원칙(지수 60일선 → 주도섹터 → 종목 조건 → 손절)이 먼저예요. "
            "이 칸은 업종이 아니라 '상장 시기' 묶음이라 주도섹터 판정에는 들어가지 않아요.")


def render_vol52(df: pd.DataFrame, histories: dict, quotes: dict):
    """🔊 52주 최대 거래량 — 얼마나 터졌나(직전 52주 최대·20일 평균 대비) + 왜 터졌나(뉴스 키워드 · 캔들 · 섹터 동반)."""
    st.markdown(NHC_CSS + V52_CSS, unsafe_allow_html=True)
    st.markdown('<div class="nh-head"><b>🔊 52주 최대 거래량</b><span>1년 중 가장 많은 거래량이 터진 종목 — 얼마나, 왜</span></div>',
                unsafe_allow_html=True)
    d = data.V52_DEFAULTS
    c1, c2, c3, c4 = st.columns([1.5, 1, 1.1, 0.8])
    recent = c1.segmented_control("언제 터졌나", [1, 3, 5, 10], default=int(d["recent"]), key="v52_recent",
                                  format_func=lambda x: "오늘" if x == 1 else f"최근 {x}일") or int(d["recent"])
    min_tv = c2.number_input("그날 거래대금 최소(억)", 0, 5000, int(d["min_tv"] / 1e8), 10, key="v52_mintv")
    sort_by = c3.selectbox("정렬", ["직전 최대 대비", "평소(20일) 대비", "거래대금", "등락률", "섹터 동반"], key="v52_sort")
    n_show = c4.selectbox("보여줄 종목", [12, 24, 36, 60], index=1, key="v52_n")
    kinds = ["돌파형", "바닥 깨움", "클라이맥스 주의", "투매·물량", "관찰"]
    kico = {"돌파형": "🔥 돌파형", "바닥 깨움": "🌱 바닥 깨움", "클라이맥스 주의": "⚠️ 클라이맥스 주의",
            "투매·물량": "🔻 투매·물량", "관찰": "👀 관찰"}
    pick = st.pills("성격", kinds, default=kinds, selection_mode="multi", key="v52_kinds", format_func=kico.get,
                    label_visibility="collapsed")
    p = {"recent": int(recent), "min_tv": float(min_tv) * 1e8}
    res = tab_memo("v52", (p["recent"], p["min_tv"], len(histories)), lambda: data.vol52_scan(df, histories, quotes, p))
    if res.empty:
        st.info("지금 조건에 맞는 종목이 없어요. 기간을 늘리거나 거래대금 최소를 낮춰 보세요.")
        return
    res = res.copy()
    kk = [data.v52_kind(r) for r in res.to_dict("records")]
    res["k_lab"], res["k_key"], res["k_desc"] = [x[0] for x in kk], [x[1] for x in kk], [x[2] for x in kk]
    allres = res
    res = res[res["k_lab"].isin(pick or kinds)]
    key = {"평소(20일) 대비": "v52_x20", "거래대금": "v52_tv", "등락률": "v52_chg", "섹터 동반": "v52_peers"}.get(sort_by, "v52_x_prev")
    res = res.sort_values([key, "v52_x_prev"], ascending=False, na_position="last").reset_index(drop=True)

    secs = (allres[~allres["group"].isin(list(data.NON_SECTOR_GROUPS))].groupby("group")["code"].count()
            .sort_values(ascending=False))
    secs = secs[secs >= 2]
    st.markdown(
        '<div class="v52-kpis">'
        f'<div><span>52주 최대 거래량</span><b>{len(allres)}<small>종목</small></b></div>'
        f'<div><span>오늘 터짐</span><b>{int((allres["v52_since"] == 0).sum())}<small>종목</small></b></div>'
        f'<div><span>🔥 돌파형</span><b>{int((allres["k_key"] == "brk").sum())}<small>종목</small></b></div>'
        f'<div><span>섹터 동반(2종목↑)</span><b>{len(secs)}<small>섹터</small></b></div></div>', unsafe_allow_html=True)
    if len(secs):
        chips = "".join(f'<span class="v52-sec{" hot" if n >= 3 else ""}">{html.escape(str(g))}<b>{n}</b></span>'
                        for g, n in secs.head(14).items())
        st.markdown(f'<div class="v52-secs"><span class="t">🏭 같이 터진 섹터</span>{chips}</div>', unsafe_allow_html=True)
    if res.empty:
        st.info("고른 성격에 맞는 종목이 없어요.")
        return

    show = res.head(int(n_show))
    show = _attach_flows(show)
    news = _v52_news(tuple(show["code"]))
    today = data.now_kst().date()
    cards = []
    for i, r in enumerate(show.to_dict("records"), 1):
        items, fresh = _v52_pick_news(news.get(r["code"]) or [], r["v52_date"])
        reasons, bad = data.v52_reasons([x["title"] for x in items] if fresh else [])
        chips = [f'<span class="v52-chip {k}">{html.escape(lab)}</span>' for lab, k in reasons]
        if bad:
            chips.append('<span class="v52-chip bad">악재성 뉴스</span>')
        facts = []
        if r.get("v52_upper"):
            facts.append("상한가")
        if r.get("v52_brk"):
            facts.append("52주 신고가 돌파")
        if (r.get("v52_peers") or 1) >= 2:
            facts.append(f"섹터 동반 {int(r['v52_peers'])}종목")
        fa, fi = r.get("flow_외국인"), r.get("flow_기관")
        if fa is not None and fa == fa and fi is not None and fi == fi:
            if fa > 0 and fi > 0:
                facts.append("외국인·기관 동반 매수")
            elif fa < 0 and fi < 0:
                facts.append("외국인·기관 동반 매도")
        chips += [f'<span class="v52-chip fact">{html.escape(x)}</span>' for x in facts]
        main = reasons[0][0] if reasons else None
        why = (f"<b>{html.escape(main)}</b> 뉴스" if main else ("뉴스 근거는 뚜렷하지 않음" if fresh else "그날 뉴스 없음"))
        if (r.get("v52_peers") or 1) >= 2:
            why += f" + <b>{html.escape(str(r['group']))}</b> 섹터가 같이 움직임(인더스트리 액션 가능성)"
        elif not main:
            why += " — 수급·테마 순환 가능성, 다음 봉으로 확인"
        why += f". {html.escape(r['k_desc'])}."
        nhtml = "".join(
            f'<div class="v52-news{"" if fresh else " old"}"><span class="t">{html.escape(str(x.get("time") or "")[:11])}</span>'
            f'<a href="{html.escape(x["url"])}" target="_blank" title="{html.escape(x["title"])}">{html.escape(x["title"])}</a></div>'
            for x in items[:2])
        pk = r["v52_date"]
        when = "오늘" if pk == today else f"{pk:%m/%d}" + (f" ({int(r['v52_since'])}일 전)" if r["v52_since"] else "")
        prev_txt = f"{r['v52_prev_date']:%y.%m.%d}" if r.get("v52_prev_date") else "-"
        x20 = "-" if r.get("v52_x20") is None or r["v52_x20"] != r["v52_x20"] else f"{r['v52_x20']:.1f}배"
        toh = r.get("to_high")
        toh_txt = "-" if toh is None or toh != toh else (f"{toh:.1f}%" if toh > 0.05 else "신고가")
        rs = r.get("rs")
        flow_txt = ""
        if fa is not None and fa == fa:
            flow_txt = (f'외 <b style="color:{_sign_color(fa)}">{fa:+,.0f}</b> · '
                        f'기 <b style="color:{_sign_color(fi)}">{(fi or 0):+,.0f}</b>억')
        cards.append(
            f'<div class="v52-card k-{r["k_key"]}"><div class="v52-top"><div class="v52-nm"><span class="rk">{i}</span>'
            f'<a href="?chart={html.escape(str(r["code"]))}" target="_self">{html.escape(str(r["name"]))}</a>'
            f'<small>{r["code"]} · {html.escape(str(r["group"]))}</small></div>'
            f'<span class="v52-kind {r["k_key"]}">{html.escape(r["k_lab"])}</span></div>'
            f'<div class="v52-big"><b>{_v52_x(r["v52_x_prev"])}</b><span>직전 52주 최대({prev_txt}) 대비 · {when}</span></div>'
            f'<div class="v52-keys"><div>평소 대비<b>{x20}</b></div><div>거래량<b>{_v52_vol(r["v52_vol"])}</b></div>'
            f'<div>거래대금<b>{_tv_eok(r["v52_tv"])}</b></div><div>그날 등락<b>{_chg_html(r["v52_chg"])}</b></div></div>'
            f'<div class="v52-spark">{_v52_svg(r["v52_spark"], r["v52_spark_up"], r["v52_spark_pk"], r["v52_spark_prev"])}'
            f'<div class="lg"><span>최근 120일 거래량</span><span>점선 = 직전 52주 최대</span></div></div>'
            f'<div class="v52-why"><div class="h">💡 왜 터졌나</div>'
            + (f'<div class="chips">{"".join(chips)}</div>' if chips else "")
            + f'<p>{why}</p>{nhtml}</div>'
            f'<div class="v52-foot"><span>지금 {_chg_html(r.get("change"))} · 신고가까지 <b>{toh_txt}</b> · RS <b>{_n(rs)}</b></span>'
            f'<span>{flow_txt}</span></div></div>')
    st.markdown(f'<div class="v52-grid">{"".join(cards)}</div>', unsafe_allow_html=True)

    labels = {r.code: f"{r.name} ({r.code}) · {_v52_x(r.v52_x_prev)}" for r in show.itertuples()}
    code = st.selectbox("차트로 크게 보기", list(labels), format_func=labels.get, key="v52_chart_code")
    hist = (histories.get(code) or (None, data.empty_frame(), None))[1]
    if hist is not None and not hist.empty:
        _vs_chart(hist, labels[code], int(recent), 60)
    with st.expander("ℹ️ 이 탭을 읽는 법"):
        st.markdown(
            "- **52주 최대 거래량** = 그날 거래량이 직전 52주(달력 1년) 중 가장 많던 날보다 많음. 오늘 봉은 장중 누적이라 계속 커져요.\n"
            "- **배수**: 큰 숫자 = 직전 52주 최대 대비 · 20일 평균 대비 = 평소보다 몇 배가 붙었는지.\n"
            "- **왜 터졌나**: 그날 전후 네이버 뉴스 제목에서 실적·수주·M&A·승인·정책·리포트·주주환원·악재 키워드를 찾고, "
            "상한가·52주 신고가 돌파·섹터 동반·외국인/기관 동반 매수 같은 **사실**을 함께 붙여요. 키워드 분류라 기사 본문은 직접 확인하세요.\n"
            "- **성격**(효석 원칙 기준): 🔥 돌파형 = 52주 고가 부근 대량 양봉(종가 상단) · 바닥 깨움 = 고가와 멀지만 대량 양봉 · "
            "클라이맥스 주의 = 고점 근처 기록 거래량 + 윗꼬리 또는 20일선 +30%↑ 과열(비중 축소 신호) · 투매·물량 = 대량 음봉.\n"
            "- 거래량 자체는 매수 신호가 아니에요. **주도섹터 안(섹터 동반)** · RS 70↑ · 영업이익 증가 종목이 다음 날 고가 근처에서 "
            "버티는지(거래량 줄며 눌림)를 🏁 신고가 후보 · ‘섹터 동반’ 탭과 같이 확인하세요.")


IA_CSS = """
<style>
.ia-zone { border-radius: 12px; padding: 0.8rem 1rem; margin: 0.3rem 0 0.8rem; border: 1px solid #E3E8EB; background: #FFFFFF; }
.ia-zone b.z { font-size: 1.15rem; font-weight: 800; }
.ia-zone .d { font-size: 0.82rem; color: #3E4C55; margin-top: 0.2rem; }
.ia-zone.z-과매도권 { background: #FDECEC; border-color: #F3B9BC; } .ia-zone.z-과매도권 b.z { color: #C0262E; }
.ia-zone.z-과매도 { background: #FFF4E5; border-color: #F6D4A8; } .ia-zone.z-과매도 b.z { color: #B45309; }
.ia-zone.z-약세 { background: #EEF4FC; border-color: #C9DAF2; } .ia-zone.z-약세 b.z { color: #1F66C9; }
.ia-zone.z-과열권 { background: #E9F6EE; border-color: #BFE3CC; } .ia-zone.z-과열권 b.z { color: #1B6B3E; }
.ia-units { display: flex; gap: 0.4rem; flex-wrap: wrap; margin: 0.3rem 0 0.2rem; }
.ia-unit { flex: 1 1 70px; text-align: center; border-radius: 9px; padding: 0.45rem 0.3rem; font-size: 0.75rem; color: #6B7A84;
  background: #F2F5F7; border: 1px dashed #D3DCE1; }
.ia-unit b { display: block; font-size: 0.95rem; color: #16212B; font-weight: 800; }
.ia-unit.on { background: #FCE4E5; border: 1px solid #F3B9BC; color: #C0262E; }
.ia-sec { display: inline-block; font-size: 0.68rem; font-weight: 700; padding: 0.05rem 0.4rem; border-radius: 6px; margin-left: 0.3rem;
  background: #EEF1F3; color: #51616C; }
.ia-sec.lead { background: #FCE4E5; color: #C0262E; }
.ia-tier { display: inline-block; font-size: 0.72rem; font-weight: 800; padding: 0.12rem 0.5rem; border-radius: 6px; white-space: nowrap; }
.ia-tier.t0 { background: #FCE4E5; color: #C0262E; } .ia-tier.t1 { background: #FFF1C9; color: #9A6A00; }
.ia-tier.t2 { background: #EEF1F3; color: #51616C; }
.ia-chk { font-size: 0.7rem; color: #6B7A84; white-space: normal; line-height: 1.35; max-width: 260px; }
.ia-chk .x { color: #1F66C9; font-weight: 700; }
</style>
"""


def _ia_breadth_chart(bs: pd.DataFrame, idx: pd.DataFrame | None):
    """코스피(왼쪽 축)와 20일선·200일선 아래 종목 비율(오른쪽 축, %). 20 DOWN 80%↑ 구간은 빨간 띠."""
    b = bs.copy()
    b["date"] = pd.to_datetime(b["date"])
    long = b.melt("date", value_vars=["down20", "down200"], var_name="k", value_name="v")
    long["k"] = long["k"].map({"down20": "20일선 아래 비율", "down200": "200일선 아래 비율"})
    x = alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", labelAngle=0, grid=False))
    hot = b[b["down20"] >= 80].assign(e=lambda t: t["date"] + pd.Timedelta(days=1))
    band = alt.Chart(hot).mark_rect(color="#F3B9BC", opacity=0.45).encode(x=x, x2="e:T")
    rules = alt.Chart(pd.DataFrame({"y": [90, 80, 20]})).mark_rule(strokeDash=[4, 3], color="#B0BCC4").encode(
        y=alt.Y("y:Q", scale=alt.Scale(domain=[0, 100]), axis=None))
    lines = alt.Chart(long).mark_line(strokeWidth=1.8).encode(
        x=x, y=alt.Y("v:Q", title="%", scale=alt.Scale(domain=[0, 100]), axis=alt.Axis(orient="right")),
        color=alt.Color("k:N", scale=alt.Scale(domain=["20일선 아래 비율", "200일선 아래 비율", "코스피"],
                                               range=["#1FA37A", "#F29A18", "#3B5BDB"]),
                        legend=alt.Legend(orient="top", title=None)),
        tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), "k:N", alt.Tooltip("v:Q", format=".1f")])
    right = band + rules + lines
    if idx is not None and not idx.empty:
        k = idx[["date", "close"]].copy()
        k["date"] = pd.to_datetime(k["date"])
        k = k[k["date"] >= b["date"].min()].assign(k="코스피")
        left = alt.Chart(k).mark_line(strokeWidth=1.6).encode(
            x=x, y=alt.Y("close:Q", title=None, scale=alt.Scale(zero=False), axis=alt.Axis(orient="left", format=",.0f")),
            color=alt.Color("k:N", scale=alt.Scale(domain=["20일선 아래 비율", "200일선 아래 비율", "코스피"],
                                                   range=["#1FA37A", "#F29A18", "#3B5BDB"]), legend=None),
            tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), alt.Tooltip("close:Q", format=",.2f", title="코스피")])
        chart = alt.layer(left, right).resolve_scale(y="independent")
    else:
        chart = right
    st.altair_chart(chart.properties(height=260, width="container"))


def _ia_breadth(histories: dict, quotes: dict):
    """시장 과매도 체크(20 DOWN) + 저가 매수 유닛 분할."""
    _sec_h("📉 시장 과매도 체크 (20 DOWN)", "보드 종목 중 20일선 아래 비율 — 90%↑ 통상 과매도권")
    bs = data.breadth_series(histories, quotes)
    if bs.empty or len(bs) < 5:
        st.caption("일봉이 아직 다 안 들어와서 비율을 계산하지 못했어요. 잠시 뒤 다시 볼게요.")
        return None
    last = bs.iloc[-1]
    d20, d200 = float(last["down20"]), (None if pd.isna(last["down200"]) else float(last["down200"]))
    d20_5 = float(bs["down20"].iloc[-6]) if len(bs) >= 6 else None
    zone, desc = data.breadth_zone(d20)
    zcls = "과매도" if zone == "과매도 접근" else zone
    # 과매도권(80%↑) 연속 일수
    streak = 0
    for v in bs["down20"].iloc[::-1]:
        if v >= 80:
            streak += 1
        else:
            break
    peak = float(bs["down20"].tail(20).max())
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("20 DOWN (20일선 아래)", f"{d20:.1f}%", None if d20_5 is None else f"{d20 - d20_5:+.1f}%p (5일 전 대비)",
              delta_color="inverse")
    k2.metric("200일선 아래", "-" if d200 is None else f"{d200:.1f}%")
    k3.metric("80%↑ 연속", f"{streak}일")
    k4.metric("최근 20일 최고", f"{peak:.1f}%")
    st.markdown(f'<div class="ia-zone z-{zcls}"><b class="z">{zone}</b> <span style="color:#7A8A94;font-size:.8rem">'
                f'{pd.Timestamp(last["date"]):%m/%d} 기준 · {int(last["n20"])}종목</span><div class="d">{html.escape(desc)}</div></div>',
                unsafe_allow_html=True)
    _ia_breadth_chart(bs, (load_indexes().get("KOSPI") or (None,))[0])

    with st.expander("🧺 저가 매수 유닛 나누기 (과매도 구간용)", expanded=d20 >= 80):
        c1, c2, c3 = st.columns(3)
        units = c1.segmented_control("유닛 수", [3, 4, 5], default=5, key="ia_units", format_func=lambda x: f"{x}유닛") or 5
        start = c2.number_input("1차 투입 기준(20 DOWN %)", 60, 95, 85, 1, key="ia_start",
                                help="이 비율 이상이면 1차. 이후 과매도가 이어지는 동안 지표 보며 하루 1유닛씩 더 넣는 흐름이에요.")
        money = c3.number_input("저가 매수에 쓸 금액(원)", 0, 10_000_000_000, 0, step=1_000_000, key="ia_money",
                                help="저장되지 않아요. 0이면 금액은 빼고 보여줘요.")
        st.caption("원칙: 시장이 어떻게 될지 모르니 한 번에 다 사지 않고 3~5유닛으로 나눠 분할 투입 · "
                   "반등이 나오면 바로 비중을 다시 줄이기 · 단기 반등 수익은 펀더멘털(투자포인트)이 그대로인 가치투자 보유 종목의 수량 늘리기에만.")
        # 투입 가능 차수: 기준 이상인 날이 연속된 일수(오늘 포함) — 하루 1유닛
        on_days = 0
        for v in bs["down20"].iloc[::-1]:
            if v >= start:
                on_days += 1
            else:
                break
        n_on = min(on_days, units)
        per = money / units if money else None
        cells = "".join(
            f'<div class="ia-unit{" on" if i < n_on else ""}"><b>{i + 1}차</b>'
            f'{"투입 구간" if i < n_on else "대기"}{f"<br>{per / 1e4:,.0f}만원" if per else ""}</div>' for i in range(units))
        st.markdown(f'<div class="ia-units">{cells}</div>', unsafe_allow_html=True)
        if n_on:
            st.markdown(f"**지금 {n_on}차까지 투입 구간** — 20 DOWN {start}%↑가 {on_days}일째예요. "
                        "지표가 더 나빠지거나 버티면 다음 차수, 반등(20 DOWN이 빠르게 내려옴)하면 추가 매수를 멈추고 비중 축소.")
        elif streak == 0 and peak >= start and d20 < peak - 15:
            st.markdown(f"**반등 구간** — 최근 20일 최고 {peak:.0f}%에서 {d20:.0f}%로 내려왔어요. "
                        "과매도 때 산 물량은 반등에서 비중을 줄이는 원칙이에요.")
        else:
            st.caption(f"지금은 1차 기준({start}%) 아래라 저가 매수 대기예요.")
    if d20 >= 60:
        st.warning("⚠️ 절반 넘는 종목이 20일선 아래예요. 이런 장에선 신고가 돌파·인더스트리 액션도 실패가 잦아요 — 정찰병 비중으로만.")
    return d20


def _ia_params() -> dict:
    d = data.IA_DEFAULTS
    with st.expander("⚙️ 인더스트리 액션 기준"):
        c1, c2, c3, c4 = st.columns(4)
        vol = c1.number_input("거래량(평소 20일 평균의 몇 배)", 1.0, 5.0, d["vol_mult"], 0.1, key="ia_vol")
        chg = c2.number_input("장대양봉 최소 등락률(%)", 0.0, 15.0, d["min_chg"], 0.5, key="ia_chg")
        mn = c3.number_input("섹터 안 같은 날 몇 종목↑", 1, 10, int(d["min_n"]), 1, key="ia_minn")
        near = c4.number_input("저항(직전 52주 고가)까지 % 이내", 1.0, 20.0, d["near_pct"], 0.5, key="ia_near")
        c5, c6, c7, c8 = st.columns(4)
        dcr = c5.number_input("종가 강도 최소(%)", 0.0, 100.0, d["dcr_min"], 5.0, key="ia_dcr",
                              help="그날 고가~저가 사이에서 종가 위치. 100%면 고가 마감(꼬리 없음)")
        cap = c6.number_input("최소 시가총액(억원)", 0.0, 100000.0, d["min_cap"], 500.0, key="ia_cap")
        ext = c7.number_input("20일선 이격 최대(%)", 5.0, 60.0, d["max_ext"], 1.0, key="ia_ext")
        equity = c8.number_input("계좌 평가금액(원, 수량 계산)", 0, 10_000_000_000, 0, step=1_000_000, key="ia_equity")
        st.caption("RS 70↑ & 코스피·코스닥 RS보다 위는 원칙이라 고정 · 장중 거래량 배수는 지금 시각까지로 환산(아침엔 크게 나올 수 있어요)")
    return {**d, "vol_mult": float(vol), "min_chg": float(chg), "min_n": int(mn), "near_pct": float(near),
            "dcr_min": float(dcr), "min_cap": float(cap), "max_ext": float(ext), "equity": float(equity or 0)}


def render_industry_action(df: pd.DataFrame, histories: dict, quotes: dict):
    st.markdown(NHC_CSS + IA_CSS, unsafe_allow_html=True)
    st.markdown('<div class="nh-head"><b>🏭 인더스트리 액션</b><span>주도섹터 후보에서 여러 종목이 같은 날 거래량 1.5배↑ + 장대양봉</span></div>',
                unsafe_allow_html=True)
    d20 = _ia_breadth(histories, quotes)

    _sec_h("🏭 섹터 인더스트리 액션", "섹터 안 거래량이 같이 붙는 날 → 그중 저항·신고가를 넘는 종목")
    p = _ia_params()
    leaders = {g for g, _ in lead_groups(df)}
    pot = data.potential_groups(df, leaders)
    scan = tab_memo("ia_scan", (tuple(sorted((k, v) for k, v in p.items() if isinstance(v, (int, float, str, bool)))), len(histories)), lambda: data.industry_action_scan(df, histories, quotes, p))
    if scan.empty:
        st.info("일봉이 아직 부족해요. 잠시 뒤 다시 볼게요.")
        return
    dates = sorted(scan["date"].unique(), reverse=True)
    c1, c2 = st.columns([1.4, 1])
    scope = c1.segmented_control("섹터 범위", ["주도섹터 가능성", "모든 섹터"], default="주도섹터 가능성", key="ia_scope")
    today = data.now_kst().date()
    day = c2.selectbox("날짜", dates, key="ia_day",
                       format_func=lambda x: ("오늘 " if x == today else "") + f"{x:%m/%d} ({'월화수목금토일'[x.weekday()]})")
    secs = data.industry_action_sectors(scan, day, p)
    if scope != "모든 섹터":
        secs = secs[secs["group"].isin(list(pot))]
    ia = secs[secs["ia"]]
    intraday = data.market_status(quotes).startswith("장중") and day == today

    hist_idx = load_indexes()
    idx_rs = {name: data.index_rs(hist_idx.get(sym, (data.empty_frame(), None))[0], df).get("rs")
              for name, sym in data.MARKETS.items()}
    oks = []
    for name, sym in data.MARKETS.items():
        sm = data.index_summary(hist_idx.get(sym, (data.empty_frame(), None))[0])
        oks.append(None if not sm or sm.get("above60") is None else bool(sm["above60"]))
    market_ok = None if None in oks else all(oks)
    cand = data.ia_candidates(df, scan, day, set(ia["group"]), p, idx_rs) if not ia.empty else pd.DataFrame()
    if not cand.empty:            # 원칙: 영업이익이 안 느는 종목은 배제 → 후보만 실적을 받아 다시 판정
        with st.spinner("후보 실적 확인 중…"):
            _ia_fins = load_financials(tuple(cand["code"]))
        cand = data.ia_candidates(df, scan, day, set(ia["group"]), {**p, "earn_years": earn_years}, idx_rs, _ia_fins)
    n_buy = int((cand["tier"] == "매수 가능").sum()) if not cand.empty else 0
    tiles = [
        _tile(market_ok, "시장 60일선", " · ".join(f"{n} {'✓' if o else ('✕' if o is False else '?')}" for n, o in zip(data.MARKETS, oks))),
        _tile(None if d20 is None else d20 < 60, "20 DOWN", "-" if d20 is None else f"{d20:.0f}%"),
        _tile(True if len(ia) else None, "액션 섹터", f"{len(ia)} / {len(secs)}"),
        _tile(True if n_buy else None, "✅ 매수 가능", f"{n_buy}"),
    ]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    if market_ok is False:
        st.error(f"⛔ 코스피·코스닥이 60일선 아래 — 원칙상 본매매(유닛)는 쉬는 구간이에요. "
                 f"'매수 가능' 종목도 정찰병 크기(계좌 약 {scout.SCOUT_WEIGHT:.0f}%)만 — 수량도 그 크기로 보여줘요.")

    # 섹터 표
    if secs.empty:
        st.caption("이 범위에 섹터가 없어요. '모든 섹터'로 넓혀 보세요.")
    else:
        names = scan[(scan["date"] == day) & scan["act"]].merge(df[["code", "name"]], on="code", how="left")
        acts = {g: " · ".join(f"{r.name}({r.chg:+.1f}%, {r.vx:.1f}배)" for r in sub.sort_values("vx", ascending=False).head(5).itertuples())
                for g, sub in names.groupby("group")}
        rows = []
        rep = lead_report(df)
        for r in secs.head(40).itertuples():
            lab = pot.get(r.group, "")
            tag = (f'<span class="ia-sec{" lead" if lab == "주도섹터" else ""}" title="{html.escape(lead_tip(rep, r.group))}">'
                   f'{html.escape(lab)}</span>') if lab else ""
            mark = '<b style="color:#C0262E">🏭 액션</b>' if r.ia else '<span style="color:#9AA9B3">-</span>'
            rows.append(
                f'<tr><td class="c">{mark}</td><td class="l nm"><b>{html.escape(str(r.group))}</b>{tag}'
                f'<small>{html.escape(acts.get(r.group, "액션 종목 없음"))}</small></td>'
                f'<td><b class="rs" style="color:{UP if r.n_act else "#16212B"}">{r.n_act}</b><small>/ {r.n}종목</small></td>'
                f'<td><b>{r.n_vol}</b><small>거래량 {p["vol_mult"]:.1f}배↑</small></td>'
                f'<td><b>{"-" if r.sec_vx is None else f"{r.sec_vx:.1f}배"}</b><small>섹터 거래대금</small></td>'
                f'<td>{_chg_html(r.chg)}<small>평균 등락</small></td></tr>')
        head = ('<tr><th class="c">판정</th><th class="l">섹터 · 액션 종목</th><th>장대양봉+거래량</th>'
                '<th>거래량 증가</th><th>섹터 배수</th><th>등락</th></tr>')
        st.markdown(f'<div class="nh-tbl-wrap"><table class="nh-tbl">{head}{"".join(rows)}</table></div>', unsafe_allow_html=True)
        st.caption(f"🏭 액션 = 같은 날 '거래량 평소 {p['vol_mult']:.1f}배↑ + 양봉 {p['min_chg']:.0f}%↑' 종목이 {p['min_n']}개↑ · "
                   "섹터 배수 = 섹터 거래대금 합 ÷ 평소(20일 평균) 합 · 주도섹터 가능성 = 주도섹터(깐깐한 기준 — 위 레이더 참고, 배지에 손가락/마우스를 올리면 근거) + 시총 3,000억↑ 종목 중 52주 고가 10% 이내 2개↑")

    # 매수 후보
    _sec_h("🎯 액션 섹터 안 매수 후보", "거래량이 평소보다 높게 터진 종목 → 돌파·저항 근처·종가 강도·RS·시총·이격")
    if cand.empty:
        st.caption("이날은 인더스트리 액션 섹터가 없어요. 다른 날짜를 골라 보거나 기준을 넓혀 보세요.")
    else:
        bp = {**data.BUY_DEFAULTS}
        rows = []
        for r in cand.head(60).itertuples():
            tcls = {"매수 가능": "t0", "1개 미충족": "t1"}.get(r.tier, "t2")
            tier = "종가 확인" if (r.tier == "매수 가능" and intraday) else r.tier
            plan = data.position_plan(float(r.close), r.atr_pct, p["equity"] or None,
                                      {**bp, "scout_pct": scout.SCOUT_WEIGHT if market_ok is False else None})
            chk = " · ".join((f'<span class="x">✕ {html.escape(t)}</span>' if ok is False else
                              (f'<span class="x">? {html.escape(t)}</span>' if ok is None else html.escape(t)))
                             for ok, t in r.checks.values())
            lead = ""
            if r.lead_ok is True and r.lead_rank == r.lead_rank and r.lead_rank is not None:
                lead = '<span class="vs-tag first">👑 대장주</span>' if int(r.lead_rank) == 1 else f'<span class="ia-sec">섹터 {int(r.lead_rank)}위</span>'
            first = '<span class="vs-tag multi">⭐ 첫 돌파</span>' if (r.brk_close and r.bo_nth == 1) else ""
            qty = (f'<small>{plan["shares"]:,}주 · {plan["weight"]:.0f}%</small>' if plan.get("shares") else "")
            rows.append(
                f'<tr><td class="c"><span class="ia-tier {tcls}">{tier}</span></td>'
                f'<td class="l nm"><a href="?chart={html.escape(str(r.code))}" target="_self">{html.escape(str(r.name))}</a>{lead}{first}'
                f'<small>{r.code} · {html.escape(str(r.group))}</small></td>'
                f'<td><b class="rs" style="color:{UP}">{r.vx:.1f}배</b><small>거래대금 {_tv_eok(r.tv)}</small></td>'
                f'<td>{_chg_html(r.chg)}<small>종가 강도 {r.dcr:.0f}%</small></td>'
                f'<td><b>{"돌파" if r.brk_close else ("-" if r.to_res is None else f"{r.to_res:.1f}%")}</b><small>저항(52주 고가)</small></td>'
                f'<td><b class="px">{plan["stop_price"]:,.0f}</b><small>손절 -{plan["stop_pct"]:.1f}%</small></td>'
                f'<td><b class="px">{plan["target_price"]:,.0f}</b><small>3R +{3 * plan["stop_pct"]:.0f}%</small>{qty}</td>'
                f'<td class="l hide-m"><div class="ia-chk">{chk}</div></td></tr>')
        head = ('<tr><th class="c">판정</th><th class="l">종목</th><th>거래량</th><th>등락</th><th>저항</th>'
                '<th>손절가</th><th>3R 목표</th><th class="l hide-m">조건</th></tr>')
        st.markdown(f'<div class="nh-tbl-wrap"><table class="nh-tbl">{head}{"".join(rows)}</table></div>', unsafe_allow_html=True)
        st.caption("손절·3R은 그날 종가 기준(1R = 8%, ATR이 8%↑면 ATR) · 수량은 계좌 1.5% 위험 ÷ 3유닛 중 1유닛(지수가 60일선 아래면 정찰병 크기) · "
                   "'종가 확인' = 장중이라 종가까지 액션(양봉·거래량)이 유지되는지 봐야 해요")
        with st.expander("📌 매수 · 관리 순서 (매매 복기에서 정리)"):
            st.markdown(
                "1. **섹터 확인** — 주도섹터 가능성 있는 섹터에서 여러 종목이 같은 날 거래량 1.5배↑ 장대양봉(인더스트리 액션)\n"
                "2. **종목 고르기** — 그중 직전 고점(52주 고가) 근처·돌파, 종가 강하게(꼬리 짧게), 대장주·첫 돌파 우선\n"
                "3. **진입** — 아침 1차 + 종가 2차로 나눠 사기(양념반·후라이드반). 고가 돌파가 애매하면 관종(포켓피봇)만\n"
                "4. **손절** — -8%(1R), ATR이 더 크면 ATR\n"
                "5. **3R(+24%) 도달** — 1/3 익절해서 수익 쿠션 → 손절을 본절(+1%)로\n"
                "6. **나머지** — 본절 또는 20일선 종가 이탈 시 정리. 매도 후 다시 신고가 근처에서 트리거가 나오면 재진입")

    # ── 백테스트 결과 요약 ──────────────────────────────────────────────────────
    with st.expander("📊 백테스트 근거 — 4대 트리거 비교 (2021~2026, 밸류체인 종목)", icon="📊"):
        st.markdown("""
**-8% 손절 / +24% 익절 / 최대 60거래일 / KOSPI 60MA 필터** 조건으로 2021~2026년 백테스트 비교 결과입니다.

| 트리거 | 조건 | 거래수 | 익절% | 손절% | 평균수익 | EV |
|--------|------|:------:|:-----:|:-----:|:-------:|:---:|
| **T2 ★** | **신고가 돌파 + 거래량 1.5배↑ + 양봉** | ~850 | **39.8%** | **26.9%** | **+5.7%** | **+7.4%** |
| T1 | 52주 신고가 돌파 (거래량 무관) | ~2,000 | 29.8% | 33.9% | +2.3% | +4.4% |
| T3 | 신고가 후 20MA 눌림 재진입 | ~570 | 34.8% | 28.9% | +4.3% | +6.0% |
| T4 | 과매도 반등 (60MA -15%) | ~1,300 | 19.8% | 46.9% | -1.6% | +1.0% |

> **EV** = 익절률 × 24% − 손절률 × 8% (기대 수익률 / 거래)
> **슬리피지·수수료 감안 현실 EV**: T2 약 **+5~5.5%** / 거래

**연도별 패턴 (T2 기준)**

| 연도 | 시장 | 익절% | 손절% | EV |
|------|------|:-----:|:-----:|:---:|
| 2021 | 강세 (KOSPI 3,300) | 41.3% | 26.0% | +7.8% |
| 2022 | 약세 (-25%) | 36.5% | 28.9% | +6.4% |
| 2023 | 혼조 (2차전지↓AI↑) | 38.9% | 27.5% | +7.1% |
| 2024 | AI·반도체 테마 | 40.0% | 26.8% | +7.5% |
| 2025 | 반도체 사이클 | 39.7% | 27.0% | +7.4% |

**핵심 결론**
1. **T2 (인더스트리 액션 = 거래량 1.5배↑ + 양봉)** 가 단순 신고가 돌파보다 익절 도달률 10%p 높음
2. **KOSPI 60MA 필터** 필수 — 2022년 같은 하락장에서 손실 대폭 방어
3. **T4 과매도 반등은 비추천** — 추세추종 원칙과 역행, EV 가장 낮음
4. **주도섹터 필터 추가** 시 EV 추가 +3~5%p 개선 가능 (비계량 판단)
        """)

    # 최근 N일 히트맵
    _sec_h(f"🗓️ 최근 {len(dates)}거래일 인더스트리 액션 기록", "칸 숫자 = 그날 장대양봉+거래량 종목 수 · 빨간 칸 = 액션")
    hm = scan[scan["act"]].groupby(["group", "date"]).size().reset_index(name="n")
    if scope != "모든 섹터":
        hm = hm[hm["group"].isin(list(pot))]
    hot_groups = hm[hm["n"] >= p["min_n"]]["group"].unique()
    hm = hm[hm["group"].isin(hot_groups)]
    if hm.empty:
        st.caption("최근에 인더스트리 액션이 나온 섹터가 없어요.")
    else:
        order = hm.groupby("group")["n"].sum().sort_values(ascending=False).index.tolist()[:25]
        hm = hm[hm["group"].isin(order)].copy()
        hm["d"] = pd.to_datetime(hm["date"]).dt.strftime("%m/%d")
        hm["ia"] = hm["n"] >= p["min_n"]
        dom = [pd.Timestamp(x).strftime("%m/%d") for x in sorted(dates)]
        base = alt.Chart(hm).encode(x=alt.X("d:O", title=None, sort=dom, scale=alt.Scale(domain=dom), axis=alt.Axis(labelAngle=0)),
                                    y=alt.Y("group:N", title=None, sort=order))
        rect = base.mark_rect(cornerRadius=3).encode(
            color=alt.condition("datum.ia", alt.Color("n:Q", scale=alt.Scale(scheme="reds", domain=[1, 6]), legend=None),
                                alt.value("#F6E3E4")),
            tooltip=["group:N", "d:O", alt.Tooltip("n:Q", title="액션 종목")])
        txt = base.mark_text(fontSize=11, fontWeight="bold").encode(
            text="n:Q", color=alt.condition("datum.n >= 3", alt.value("white"), alt.value("#16212B")))
        st.altair_chart((rect + txt).properties(height=max(120, 26 * len(order)), width="container"))

    # 차트
    if not cand.empty:
        labels = {r.code: f"{r.name} ({r.code}) · {r.group} · {r.vx:.1f}배" for r in cand.head(60).itertuples()}
        code = st.selectbox("차트로 보기", list(labels), format_func=labels.get, key="ia_chart_code")
        h = (histories.get(code) or (None, data.empty_frame(), None))[1]
        if h is not None and not h.empty:
            _vs_chart(h, labels[code], 1, 20)
    with st.expander("ℹ️ 이 탭을 쓰는 법"):
        st.markdown(
            "- **위(20 DOWN)**: 시장 전체가 얼마나 무너졌는지. 90%↑는 통상 과매도권 → 저가 매수는 3~5유닛 분할, 반등 시 비중 축소. "
            "보드에 올라온 종목 기준이라 전체 상장사 수치와 조금 다를 수 있어요.\n"
            "- **가운데(인더스트리 액션)**: 한 종목만 튀는 게 아니라 **섹터가 같이 거래량을 동반해 오르는 날**을 찾아요. "
            "그 섹터 안에서 거래량이 평소보다 높고, 저항(직전 52주 고가)을 넘거나 바로 아래인 종목이 매수 후보예요.\n"
            "- 날짜를 바꾸면 9/10·9/22처럼 지난 액션 날에 어떤 종목이 후보였는지 복기할 수 있어요.\n"
            "- 거래량 배수는 직전 20거래일 평균 대비, 장중엔 지금 시각까지로 환산해요. 장 초반은 과대평가될 수 있어요.")



# ─────────────────────────── 🎯 대시보드(10/28 시안): 지금 살 종목 · 왜 · 보유 대응 ───────────────────────────
NOW_CSS = """
.db-now{margin-bottom:1rem}
.db-nwg{display:grid;grid-template-columns:1fr 1fr;gap:.8rem}
.db-nw{border:1px solid var(--ln);border-radius:14px;padding:.75rem .85rem}
.db-nw .h{display:flex;justify-content:space-between;align-items:baseline}
.db-nw .h b{font-size:1.05rem;font-weight:850;color:#111827}.db-nw .h span{font-size:.86rem;font-weight:800}
.db-nw .ex{border-radius:12px;text-align:center;padding:.6rem .4rem;margin:.5rem 0 .25rem}
.db-nw .ex b{display:block;font-size:1.7rem;font-weight:900;line-height:1.15}
.db-nw .ex small{font-size:.78rem;font-weight:700;color:#4B5563}
.db-nw .ex-w{font-size:.78rem;color:#6B7280;text-align:center;margin-bottom:.35rem;line-height:1.5}
.db-nw .ex-w b{color:#111827}
.db-nw .kv{display:flex;justify-content:space-between;border-top:1px solid #F1F3F8;padding:.45rem .1rem;font-size:.88rem}
.db-nw .kv span{color:#4B5563;font-weight:600}.db-nw .kv b{color:#111827;font-weight:850}
.db-mtg{display:grid;grid-template-columns:1fr 1fr;gap:1.2rem;margin-top:.9rem}
.db-mth{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:.35rem}
.db-mth b{font-size:.98rem;font-weight:850;color:#111827}.db-mth small{font-size:.74rem;color:#9CA3AF}
.db-mts{display:grid;grid-template-columns:1fr 1fr;gap:.5rem}
.db-mts .mt{background:#F7F9FC;border-radius:12px;padding:.55rem .7rem}
.db-mts .mt small{display:block;font-size:.76rem;color:#6B7280}
.db-mts .mt b{display:block;font-size:1.25rem;font-weight:900;color:#111827;margin:.1rem 0}
.db-mts .mt i{font-style:normal;font-size:.74rem;font-weight:800}
.db-mts .mt em{display:block;font-style:normal;font-size:.7rem;color:#9CA3AF;margin-top:.05rem}
@media (max-width:900px){.db-nwg,.db-mtg{grid-template-columns:1fr}}
"""
DB_CSS = """
<style>
@import url('https://cdn.jsdelivr.net/npm/@sun-typeface/suit@2.0.5/fonts/variable/woff2/SUIT-Variable.css');
.db{--b:#2B7FF0;--bs:#EAF2FE;--ink:#111827;--sub:#6B7280;--mut:#9CA3AF;--ln:#ECEEF5;--card:#fff;--up:#E5484D;
    --amb:#F59E0B;--ambs:#FFF7E8;--grn:#16A34A;--grns:#E9F7EE}
.db,.db *{box-sizing:border-box;font-family:'SUIT Variable','Pretendard Variable',Pretendard,'Malgun Gothic',sans-serif!important;letter-spacing:-.01em}
.db-card{background:var(--card);border:1px solid var(--ln);border-radius:18px;box-shadow:0 1px 2px rgba(16,24,40,.04),0 6px 22px rgba(43,127,240,.05);
         padding:1.05rem 1.15rem}
.db-hero{display:flex;gap:1rem;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-bottom:1rem}
.db-buy{display:flex;flex-direction:column;gap:.2rem;border-radius:16px;padding:.85rem 1.15rem;margin:0 0 .8rem;border:2px solid}
.db-buy b{font-size:1.45rem;font-weight:900;letter-spacing:-.01em;line-height:1.25}
.db-buy span{font-size:.9rem;font-weight:600;opacity:.92}
.db-buy.go{background:#E9F7EE;border-color:#15803D;color:#14532D}
.db-buy.scout{background:#EAF2FE;border-color:#1A62CC;color:#123E7C}
.db-buy.stop{background:#F6F7F9;border-color:#CBD2DA;color:#374151}
@media (max-width:640px){.db-buy b{font-size:1.2rem}}
.db-hl{display:flex;gap:.9rem;align-items:flex-start;min-width:280px;flex:1 1 420px}
.db-ic{flex:0 0 auto;width:48px;height:48px;border-radius:14px;background:var(--bs);display:flex;align-items:center;justify-content:center}
.db-k{font-size:0.93rem;font-weight:700;color:#374151}
.db-hl h2{margin:.1rem 0 .25rem!important;padding:0!important;font-size:1.81rem!important;font-weight:850!important;color:var(--ink)!important;
          letter-spacing:-.035em;line-height:1.25!important}
.db-hl p{margin:0;font-size:1.02rem;color:var(--sub);line-height:1.5}
.db-mode{display:inline-block;margin-top:.45rem;font-size:0.86rem;font-weight:800;border-radius:999px;padding:.18rem .65rem}
.db-stats{display:grid;grid-template-columns:repeat(3,minmax(150px,190px));gap:.6rem;flex:0 1 auto}
.db-st{border:1px solid var(--ln);border-radius:14px;padding:.7rem .8rem;background:#fff;min-width:0}
.db-st .t{display:flex;align-items:center;gap:.45rem;font-size:0.84rem;font-weight:800;color:#374151;letter-spacing:.02em}
.db-st .t span{width:26px;height:26px;border-radius:8px;display:inline-flex;align-items:center;justify-content:center;font-size:0.99rem;font-weight:900}
.db-st b{display:block;font-size:1.26rem;font-weight:850;color:var(--ink);margin:.35rem 0 .1rem;white-space:nowrap}
.db-st small{font-size:0.81rem;color:var(--mut)}
.db-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:1rem;margin-bottom:1rem}
.db-hd{display:flex;justify-content:space-between;align-items:flex-start;gap:.5rem;margin-bottom:.7rem}
.db-hd h3{margin:0!important;padding:0!important;font-size:1.34rem!important;font-weight:850!important;color:var(--ink)!important;letter-spacing:-.03em}
.db-hd p{margin:.15rem 0 0;font-size:0.90rem;color:var(--sub)}
.db-pill{font-size:0.84rem;font-weight:800;border-radius:999px;padding:.25rem .65rem;white-space:nowrap;text-decoration:none!important}
.db-pill.b{background:var(--bs);color:#1A62CC}.db-pill.r{background:#FDECEC;color:#C0262E}.db-pill.g{background:#F3F4F6;color:#4B5563}
.db-tbl{width:100%;border-collapse:separate;border-spacing:0}
.db-tbl th{background:#F5F8FD;font-size:0.84rem;font-weight:700;color:var(--mut);text-align:left;padding:.5rem .55rem}
.db-tbl th:first-child{border-radius:10px 0 0 10px}.db-tbl th:last-child{border-radius:0 10px 10px 0}
.db-tbl td{padding:.62rem .55rem;border-bottom:1px solid #F1F3F8;vertical-align:middle}
.db-tbl tr:last-child td{border-bottom:none}
.db-rk{width:30px;height:30px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center;font-weight:850;font-size:0.99rem;
       background:#F1F5F9;color:#64748B}
.db-rk.on{background:var(--b);color:#fff}
.db-ar{width:30px;height:30px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center;background:var(--bs);color:var(--b);
       font-weight:900;font-size:0.99rem}
.db-ar.off{background:#F8FAFC;color:#CBD5E1}
.db-nm a{font-weight:850;font-size:1.08rem;color:var(--ink)!important;text-decoration:none!important}
.db-nm small{display:block;font-size:0.84rem;color:var(--sub);margin-top:.1rem;line-height:1.35}
.db-nm em{display:block;font-style:normal;font-size:0.84rem;color:#1A62CC;font-weight:700;margin-top:.1rem}
.db-px{font-weight:800;font-size:0.99rem;color:var(--ink);white-space:nowrap}
.db-ch b{font-size:1.01rem;font-weight:850;white-space:nowrap}
.db-ch small{display:block;font-size:0.81rem;font-weight:700;margin-top:.1rem}
.db-empty{font-size:0.99rem;color:#4B5563;background:#F9FAFB;border:1px dashed #E5E7EB;border-radius:12px;padding:.8rem .9rem}
.db-modebox{display:flex;gap:.8rem;align-items:flex-start;border-radius:14px;padding:.85rem .95rem;margin-bottom:.75rem;border:1px solid}
.db-modebox .i{flex:0 0 auto;width:38px;height:38px;border-radius:11px;background:#fff;display:flex;align-items:center;justify-content:center;
               font-weight:900;font-size:1.16rem}
.db-modebox small{font-size:0.84rem;font-weight:800}
.db-modebox b{display:block;font-size:1.26rem;font-weight:850;color:var(--ink);margin:.1rem 0}
.db-modebox p{margin:0;font-size:0.93rem;color:#4B5563;line-height:1.45}
.db-flt{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap;background:#F5F8FD;border-radius:12px;padding:.6rem .75rem;margin-bottom:.85rem}
.db-flt small{font-size:0.84rem;color:var(--mut);font-weight:700;margin-right:.2rem}
.db-chip{font-size:0.84rem;font-weight:800;border-radius:999px;padding:.22rem .6rem;background:#fff;border:1px solid var(--ln);color:#374151}
.db-chip.a{background:var(--ambs);border-color:#FBE3B8;color:#B45309}.db-chip.b{background:var(--bs);border-color:#CFE2FC;color:#1A62CC}
.db-chip.g{background:var(--grns);border-color:#C9EBD5;color:#15803D}
.db-ckh{display:flex;align-items:baseline;gap:.7rem;margin:.1rem 0 .45rem}
.db-ckh b{font-size:1.04rem;font-weight:850;color:var(--ink)}.db-ckh small{font-size:0.84rem;color:var(--sub)}
.db-ck{display:grid;grid-template-columns:auto 110px 1fr auto;align-items:center;gap:.7rem;border:1px solid var(--ln);border-radius:12px;
       padding:.55rem .75rem;margin-bottom:.45rem}
.db-ck .n{width:28px;height:28px;border-radius:8px;background:var(--bs);color:#1A62CC;font-weight:850;font-size:0.86rem;display:flex;align-items:center;justify-content:center}
.db-ck b{font-size:0.99rem;font-weight:850;color:var(--ink)}
.db-ck .d{font-size:0.88rem;color:var(--sub)}
.db-ck .d em{font-style:normal;color:#111827;font-weight:700}
.db-ck i{width:20px;height:20px;border-radius:50%;border:2px solid #CBD5E1;display:inline-flex;align-items:center;justify-content:center;
         font-style:normal;font-size:0.81rem;font-weight:900;color:#fff}
.db-ck i.on{background:var(--b);border-color:var(--b)}
.db-bar{height:9px;border-radius:9px;background:#EEF2F8;margin-top:.55rem;overflow:hidden}
.db-bar div{height:100%;border-radius:9px;background:var(--b)}
.db-barl{font-size:0.81rem;color:var(--mut);margin-top:.25rem}
.db-sig{display:grid;grid-template-columns:auto 64px 1fr;gap:.7rem;align-items:center;background:#F7F9FC;border-radius:12px;padding:.6rem .75rem;margin-bottom:.45rem}
.db-sig .n{width:26px;height:26px;border-radius:8px;color:#fff;font-weight:850;font-size:0.81rem;display:flex;align-items:center;justify-content:center}
.db-sig b{font-size:1.00rem;font-weight:850;color:var(--ink)}
.db-sig .d{font-size:0.90rem;color:#4B5563;line-height:1.45}
.db-two{display:grid;grid-template-columns:1fr 1fr;gap:.7rem}
.db-box{background:#F7F9FC;border-radius:14px;padding:.85rem .9rem;min-width:0}
.db-box h4{margin:0 0 .5rem!important;padding:0!important;font-size:1.04rem!important;font-weight:850!important;color:var(--ink)!important;display:flex;align-items:center;gap:.45rem}
.db-box h4 span{width:30px;height:30px;border-radius:9px;background:#E7F6EC;color:#16A34A;display:inline-flex;align-items:center;justify-content:center;font-weight:900}
.db-hold{font-size:0.93rem;padding:.4rem 0;border-top:1px solid #E9EDF4;line-height:1.4}
.db-hold:first-of-type{border-top:none}
.db-hold b{font-size:1.00rem}.db-hold small{display:block;color:var(--sub);font-size:0.84rem}
.db-box p{margin:.2rem 0;font-size:0.93rem;color:#4B5563;line-height:1.5}
.db-box ul{margin:0;padding-left:0;list-style:none}
.db-box li{font-size:0.93rem;color:#374151;margin:.35rem 0;padding-left:1.1rem;position:relative;line-height:1.45}
.db-box li::before{content:"";position:absolute;left:0;top:.42rem;width:8px;height:8px;border-radius:50%;background:var(--b)}
.db-foot{display:flex;justify-content:space-between;gap:.5rem;font-size:0.81rem;color:var(--mut);border-top:1px solid var(--ln);padding:.6rem .1rem 0;margin-top:.2rem}
.db-foot b{letter-spacing:.08em;font-weight:800}
.db-bds{display:flex;flex-wrap:wrap;gap:.25rem;margin-top:.25rem}
.db-bd{font-size:0.79rem;font-weight:700;color:#1A62CC;background:#EAF2FE;border-radius:6px;padding:.08rem .4rem;white-space:nowrap}
.db-step{display:grid;grid-template-columns:auto 1fr auto;gap:.7rem;align-items:center;border:1px solid var(--ln);border-radius:12px;
         padding:.55rem .75rem;margin-bottom:.4rem;position:relative}
.db-step .n{width:28px;height:28px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:850;font-size:0.93rem;
            background:#F1F5F9;color:#64748B}
.db-step b{display:block;font-size:1.02rem;font-weight:850;color:var(--ink)}
.db-step .d{font-size:0.88rem;color:var(--sub)}
.db-step .r{font-size:0.86rem;font-weight:800;border-radius:999px;padding:.2rem .6rem;white-space:nowrap;background:#F3F4F6;color:#6B7280}
.db-step.ok .n{background:var(--b);color:#fff}.db-step.ok .r{background:var(--grns);color:#15803D}
.db-step.no .n{background:#FDECEC;color:#C0262E}.db-step.no .r{background:#FDECEC;color:#C0262E}
.db-concl{border:1.5px solid;border-radius:14px;padding:.7rem .9rem;margin-top:.7rem}
.db-concl small{font-size:0.84rem;font-weight:800}
.db-concl b{display:block;font-size:1.43rem;font-weight:900;margin:.05rem 0}
.db-concl p{margin:0;font-size:0.97rem;color:#374151;font-weight:600}
.db-rule{display:flex;align-items:center;gap:.6rem;font-size:1.00rem;color:#1F2937;font-weight:600;background:#F7F9FC;border-radius:12px;
         padding:.6rem .75rem;margin-bottom:.45rem}
.db-rule > span{flex:0 0 auto;width:26px;height:26px;border-radius:8px;display:inline-flex;align-items:center;justify-content:center;font-weight:900}
.db-quote{font-size:0.97rem;color:#374151;border-left:3px solid var(--b);padding:.35rem .75rem;margin-top:.6rem;line-height:1.5}
.db-quote small{display:block;font-size:0.84rem;color:var(--mut);margin-top:.15rem}
.db-hl p b{color:#111827}
@media (max-width:520px){.db-step{grid-template-columns:auto 1fr}.db-step .r{grid-column:2;justify-self:start;margin-top:.1rem}}
.db .ln{display:block;margin:.14rem 0;line-height:1.55}
.db .ln.lead{font-weight:800;color:#111827}
.db-nt{font-size:0.88rem;font-weight:850;color:#111827;margin-bottom:.3rem}
.db-dl{display:grid;grid-template-columns:78px 1fr;gap:.7rem;padding:.45rem 0;border-top:1px solid #E6EAF2}
.db-dl:first-of-type{border-top:none}.db-dl b{font-size:0.86rem;font-weight:850}
.db-cmr{display:grid;grid-template-columns:118px 1fr;gap:.8rem;padding:.6rem 0;border-top:1px solid #F1F3F8;font-size:0.92rem;color:#374151}
.db-cmr:first-of-type{border-top:none}
.db-cmr b{align-self:start;font-size:0.82rem;font-weight:850;color:#1A62CC;background:#EAF2FE;border-radius:8px;padding:.2rem .5rem;text-align:center}
.db-sig{align-items:start}.db-sig .n{margin-top:.1rem}.db-sig b{margin-top:.15rem}
.db-step .x .ln{margin:.1rem 0}
@media (max-width:520px){.db-dl{grid-template-columns:1fr;gap:.15rem}.db-cmr{grid-template-columns:1fr;gap:.3rem}.db-cmr b{justify-self:start}}
.db-bp{margin-bottom:1rem}
.db-bpg{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.7rem}
.db-bpi{background:#F7F9FC;border-radius:14px;padding:.7rem .85rem;min-width:0}
.db-bpi .h{display:flex;justify-content:space-between;align-items:baseline}
.db-bpi .h b{font-size:1.05rem;font-weight:850;color:#111827}.db-bpi .h span{font-size:1.05rem;font-weight:850}
.db-bpi small{display:block;font-size:.78rem;color:#6B7280;margin:.15rem 0 .4rem}
.db-bpc{display:inline-block;font-size:.82rem;font-weight:800;background:#fff;border:1px solid #ECEEF5;border-radius:999px;padding:.15rem .55rem;margin:0 .3rem .3rem 0}
@media (max-width:900px){.db-bpg{grid-template-columns:minmax(0,1fr)}}
.db-fx{display:grid;grid-template-columns:38px 1fr;gap:.45rem;margin-top:.3rem;font-size:0.86rem;color:#374151}
.db-fx em{font-style:normal;font-size:0.72rem;font-weight:800;color:#64748B;background:#F1F5F9;border-radius:6px;text-align:center;
          padding:.1rem 0;align-self:start;margin-top:.15rem}
.db-fx.rl em{color:#7C5CF0;background:#F1EEFE}.db-fx.gd em{color:#15803D;background:#E9F7EE}
.db-concl .db-fx em{background:#fff}
.db-rule b{font-weight:850;color:#111827}
""" + NOW_CSS + """
.db .db-a{font-family:'Pretendard Variable',Pretendard,'Malgun Gothic','Apple SD Gothic Neo',sans-serif!important}
.db-step .x{margin:.25rem 0 0;font-size:0.88rem;color:#4B5563;line-height:1.5}
.db-step{align-items:start}.db-step .r{margin-top:.15rem}
.db-concl .x{margin-top:.3rem!important;font-size:0.93rem!important;color:#4B5563!important;font-weight:500!important;line-height:1.5}
.db-note{font-size:0.89rem;color:#4B5563;line-height:1.6;background:#F7F9FC;border-radius:12px;padding:.6rem .75rem;margin-top:.7rem}
.db-note b{color:#111827}
.db-rule{align-items:flex-start}.db-rule small{display:block;margin-top:.2rem!important;font-size:0.88rem;font-weight:500;color:#6B7280;margin-top:.15rem;line-height:1.5}
.db-cm{margin:0;padding-left:1.1rem;font-size:0.95rem;color:#374151;line-height:1.65}
.db-cm li{margin:.2rem 0}.db-cm b{color:#111827}
@media (max-width:1100px){.db-stats{grid-template-columns:repeat(3,minmax(0,1fr));flex:1 1 100%}}
@media (max-width:900px){.db-grid,.db-two{grid-template-columns:minmax(0,1fr)}.db-hl h2{font-size:1.43rem!important}
  .db-ck{grid-template-columns:auto 1fr auto;row-gap:.15rem}.db-ck .n{grid-row:1/3;grid-column:1}.db-ck b{grid-column:2;grid-row:1}.db-ck .d{grid-column:2;grid-row:2}.db-ck i{grid-row:1/3;grid-column:3}}
@media (max-width:520px){.db-card{padding:.85rem .8rem}.db-stats{grid-template-columns:repeat(3,minmax(0,1fr));gap:.4rem}
  .db-st{padding:.5rem .55rem}.db-st b{font-size:1.01rem;white-space:normal}.db-st small{display:none}
  .db-tbl th:nth-child(2),.db-tbl td:nth-child(2){display:none}.db-tbl td{padding:.5rem .35rem}.db-sig{grid-template-columns:auto 1fr;row-gap:.3rem}
  .db-sig .d{grid-column:1/3}}
</style>
"""
_DB_SHORT = {
    "ftd_fail": "FTD가 깨졌어요 — 정찰병은 무조건 정리하고, 다시 저점·3일차 강세·FTD가 나올 때까지 기다립니다.",
    "corr": "반등을 예상해 미리 사지 않고, 하락장에서 버티는 견조주 목록만 준비합니다.",
    "rally12": "정방향 신호(3일차 강세·FTD) 전까지 기다리고, 신고가·거래량·주도 섹터를 함께 확인합니다.",
    "day3": "3일차 강세 확인 — 견조주 중 오늘 신고가 가는 선도주에 정찰병을 작게 넣습니다.",
    "susp_ftd": "의심스러운 FTD — 의심의 벽을 타는 자리. 인더스트리 액션 섹터 선도주에 정찰병을 넣습니다.",
    "ftd": "FTD 확인 — 정찰병 중 살아서 오르는 종목에 점진적으로 비중을 늘립니다.",
    "press": "분산일이 평소보다 많아요. 신규는 정찰병 크기로, 약한 종목부터 정리합니다.",
    "up": "상승 추세 — 주도섹터 대장주의 신고가 돌파를 원칙대로 삽니다.",
}
_IDX_EN = {"코스피": "KOSPI", "코스닥": "KOSDAQ"}
_CLOCK = ('<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#2B7FF0" stroke-width="2.2" stroke-linecap="round">'
          '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>')


def load_health(df: pd.DataFrame) -> pd.DataFrame:
    """시장 체력(20/200일선 하락비율 · 52주 신고가/신저가 · ADR) — 보드 국내 일봉으로 계산, 5분 기억."""
    return data.market_health(_hist_store()["data"], _QUOTES)


def load_deposits() -> pd.DataFrame:
    _swr_seed(("deposits", DATA_VERSION), lambda box: (box.get("misc") or {}).get("deposits"))
    # (속도 2026.11.13) 네이버 증시자금 페이지가 느리거나 막히면 첫 화면이 7~10초 멈췄어요 → 기다리지 않고 뒤에서 받아요(그동안 '-')
    t = swr(("deposits", DATA_VERSION), 3600, lambda: data.fetch_deposits(), first_wait=False)
    if t is None or len(t) == 0:            # 실패는 오래 기억하지 않고 10분 뒤 다시 시도
        t = swr(("deposits_retry", DATA_VERSION, data.now_kst().strftime("%H%M")[:3]), 600, lambda: data.fetch_deposits(),
                first_wait=False)
    if t is None or len(t) == 0:            # 네이버가 안 되면 공개 계기판 표(기준일·출처 표시)
        t = _gauge_deposits()
    return t if t is not None and len(t) else pd.DataFrame(columns=["date", "deposit", "credit", "credit_ratio", "credit_osc"])


def _hl_tone(kind: str, v) -> tuple[str, str]:
    """지표 값 → (색, 한 줄 해석). 기준은 스탁이지 읽는 법 · 내 원칙과 같은 숫자."""
    if v is None or v != v:
        return "#9CA3AF", "-"
    if kind == "down20":
        return ("#1F66C9", "과매도권(90%↑)") if v >= 90 else (("#1F66C9", "과매도 접근(80%↑)") if v >= 80 else
                (("#B45309", "약세(60%↑)") if v >= 60 else (("#E5484D", "과열권(20%↓)") if v <= 20 else ("#6B7280", "중립"))))
    if kind == "down200":
        return ("#1F66C9", "장기 약세(70%↑)") if v >= 70 else (("#15803D", "장기 강세(30%↓)") if v <= 30 else ("#6B7280", "중립"))
    if kind == "net":
        return ("#15803D", "신고가 우세") if v > 0 else (("#B45309", "신저가 우세") if v < 0 else ("#6B7280", "균형"))
    if kind == "adr":
        return ("#E5484D", "과열(120↑)") if v >= 120 else (("#15803D", "매수 우위(100↑)") if v >= 100 else
                (("#1F66C9", "침체(75↓)") if v <= 75 else ("#6B7280", "매도 우위(100↓)")))
    if kind == "credit_osc":
        return ("#E5484D", "빚투 증가") if v > 1 else (("#1F66C9", "빚투 감소") if v < -1 else ("#6B7280", "보합"))
    if kind == "credit_ratio":
        return ("#E5484D", "레버리지 높음(35%↑)") if v >= 35 else ("#6B7280", "보통")
    return "#6B7280", ""


def market_now(df: pd.DataFrame) -> dict:
    """'지금 여긴' 숫자 모음 — 판단 보드 · 시장 신호 탭이 같이 써요."""
    msigs = market_signals()
    hist_idx = load_indexes()
    idx = {}
    for name, sym in data.MARKETS.items():
        m = msigs.get(name)
        sm = data.index_summary(hist_idx.get(sym, (data.empty_frame(), None))[0]) or {}
        ph = scout.index_phase(m)
        ex = data.exposure_for(ph["phase"] if ph else None, sm.get("above60"), (ph or {}).get("n_after"),
                               (m or {}).get("dd"), (m or {}).get("q50"))
        lf = (m or {}).get("last_ftd")
        idx[name] = {"state": (m or {}).get("state_txt", "-"), "em": (m or {}).get("em", "⚪"), "phase": ph,
                     "exp": ex["final"], "exp_ibd": ex["ibd"], "exp_why": ex["ibd_why"], "exp_mine": ex["mine"],
                     "dd": (m or {}).get("dd"), "q50": (m or {}).get("q50"),
                     "ftd": pd.Timestamp(lf["date"]) if lf else None, "ftd_res": lf["result"] if lf else None,
                     "above60": sm.get("above60"), "dist60": sm.get("dist60"), "last": sm.get("last"), "chg": sm.get("change")}
    try:
        h = load_health(df)
    except Exception:  # noqa: BLE001
        h = pd.DataFrame()
    hl = h.dropna(subset=["down20"]).iloc[-1] if len(h) else None
    hn = h.dropna(subset=["net"]).iloc[-1] if len(h) and h["net"].notna().any() else None
    try:
        dp = load_deposits()
    except Exception:  # noqa: BLE001
        dp = pd.DataFrame()
    dl = dp.iloc[-1] if len(dp) else None
    return {"idx": idx, "health": h, "h_last": hl, "h_net": hn, "dep": dp, "d_last": dl}


def _now_card(mn: dict) -> str:
    """판단 보드 '지금 여긴' — 지수별 국면·권장 노출·분산일·마지막 FTD + 시장 체력 + 증시 자금(모두 숫자)."""
    esc = html.escape
    cols = []
    for name, x in mn["idx"].items():
        ok = x["state"] in ("상승 추세",)
        col, bg = ("#15803D", "#E9F7EE") if ok else (("#B45309", "#FFF7E8") if x["state"] in ("상승 둔화", "반등 시도") else ("#C0262E", "#FDECEC"))
        res_ = x["ftd_res"]
        if res_ == "⏳ 진행 중" and x["state"] in ("조정 국면", "반등 시도"):
            res_ = "이후 조정"
        ftd = (f"{x['ftd']:%y.%m.%d}" + (f" · {res_}" if res_ else "")) if x["ftd"] is not None else "-"
        dd = "-" if x["dd"] is None else f"{x['dd']}개" + (f" (평소 {x['q50']:.0f})" if x["q50"] is not None else "")
        cols.append(f'<div class="db-nw"><div class="h"><b>{esc(name)}</b><span style="color:{col}">● {esc(x["state"])}</span></div>'
                    f'<div class="ex" style="background:{bg};color:{col}"><b>{esc(x["exp"])}</b><small>권장 노출</small></div>'
                    f'<div class="ex-w">IBD 기준 <b>{esc(x["exp_ibd"])}</b> — {esc(x["exp_why"])}'
                    + (f'<br>내 원칙: 60일선 아래 → <b>{esc(x["exp_mine"])}</b>(정찰병만)' if x["exp_mine"] else "") + '</div>'
                    f'<div class="kv"><span>60일선 대비</span><b>{"-" if x["dist60"] is None else format(x["dist60"], "+.1f") + "%"}</b></div>'
                    f'<div class="kv"><span>Distribution Day (25일)</span><b>{esc(dd)}</b></div>'
                    f'<div class="kv"><span>Last Follow-Through Day</span><b>{esc(ftd)}</b></div></div>')
    hl, hn, dl = mn["h_last"], mn["h_net"], mn["d_last"]

    def met(label, v, fmt, kind, sub=""):
        c, t = _hl_tone(kind, v)
        vs = "-" if v is None or v != v else fmt.format(v)
        return (f'<div class="mt"><small>{esc(label)}</small><b>{vs}</b><i style="color:{c}">{esc(t)}</i>'
                + (f'<em>{esc(sub)}</em>' if sub else "") + '</div>')
    n_used = int(hl["n"]) if hl is not None else 0
    health = "".join([
        met("20일선 하락비율", None if hl is None else hl["down20"], "{:.1f}%", "down20"),
        met("200일선 하락비율", None if hl is None else hl["down200"], "{:.1f}%", "down200"),
        met("신고가-신저가 순증", None if hn is None else hn["net"], "{:+.0f}", "net",
            "" if hn is None else f"신고가 {hn['nh']:.0f} · 신저가 {hn['nl']:.0f}"),
        met("ADR (20일)", None if hl is None else hl["adr"], "{:.1f}", "adr")])
    money = "".join([
        met("투자자예탁금", None if dl is None else dl["deposit"] / 10000, "{:.1f}조", ""),
        met("신용잔고", None if dl is None else dl["credit"] / 10000, "{:.1f}조", ""),
        met("신용잔고/예탁금", None if dl is None else dl["credit_ratio"], "{:.1f}%", "credit_ratio"),
        met("신용잔고 오실레이터", None if dl is None else dl["credit_osc"], "{:+.1f}%", "credit_osc", "5일÷20일 평균 −1")])
    hdate = f"{pd.Timestamp(hl['date']):%y.%m.%d}" if hl is not None else "-"
    _dg = getattr(data, "DEPOSIT_DIAG", {}) or {}
    ddate = f"{pd.Timestamp(dl['date']):%y.%m.%d}" if dl is not None else "아직 못 받음"
    link = "?tab=" + quote_plus("🚦 시장 신호")
    return ('<div class="db-card db-now"><div class="db-hd"><div><h3>📍 지금 여긴</h3>'
            '<p>지수 국면 · 권장 노출(IBD 5단계 + 내 60일선 원칙) · 분산일 · FTD(IBD: Day 4 이후 +1.25%↑ · 거래량 증가)</p></div>'
            f'<a class="db-pill b" href="{link}" target="_self">차트로 보기 →</a></div>'
            f'<div class="db-nwg">{"".join(cols)}</div>'
            f'<div class="db-mtg"><div><div class="db-mth"><b>시장 체력</b><small>기준 {hdate} · 보드 국내 {n_used}종목</small></div>'
            f'<div class="db-mts">{health}</div></div>'
            f'<div><div class="db-mth"><b>증시 자금</b><small>기준 {ddate} · {html.escape(mn["dep"].attrs.get("src") or "네이버 증시자금동향")}</small></div>'
            f'<div class="db-mts">{money}</div></div></div></div>')





def _db_lines(text, by_mid: bool = False, lead: bool = False) -> str:
    """긴 설명을 한 줄에 한 가지씩: 문장 끝(. )마다, by_mid면 ' · '마다 줄을 나눠요."""
    parts = [str(text or "").strip()]
    parts = [q for x in parts for q in re.split(r"(?<=[.])\s+(?=[^\d\s])", x)]
    if by_mid:
        parts = [q for x in parts for q in x.split(" · ")]
    parts = [q.strip() for q in parts if q and q.strip()]
    return "".join(f'<span class="ln{" lead" if lead and i == 0 else ""}">{html.escape(q)}</span>' for i, q in enumerate(parts))


def _db_note_row(x: str) -> str:
    """해설 한 항목('<b>제목</b>: 내용') → 제목 칸 + 줄 나눈 내용."""
    m = re.match(r"<b>(.*?)</b>\s*:?\s*(.*)", x, flags=re.S)
    label, body = (m.group(1), m.group(2)) if m else ("", x)
    body = re.sub(r"</?b>", "", body)
    return f'<div class="db-cmr"><b>{html.escape(label)}</b><div>{_db_lines(body, by_mid=True)}</div></div>'


def _db_bigpicture(df: pd.DataFrame) -> str:
    """판단 보드 띠: 큰 그림(AI · 비AI · 그외) — 영역 등락과 강한 테마 3개."""
    try:
        kr = df[df["code"].map(data.is_kr)]
        s_ = tab_memo("bigpicture", ("국내", len(kr)), lambda: bigpicture.summary(kr, recent_days))
        bs = bigpicture.bucket_summary(s_)
    except Exception:  # noqa: BLE001
        return ""
    cells = []
    for b, em, _ in bigpicture.BIG:
        x = bs.get(b)
        if not x:
            continue
        col = "#E5484D" if (x["chg"] or 0) > 0 else ("#1F66C9" if (x["chg"] or 0) < 0 else "#6B7280")
        chips = "".join(f'<span class="db-bpc" style="color:{"#E5484D" if (c or 0) > 0 else ("#1F66C9" if (c or 0) < 0 else "#6B7280")}">'
                        f'{html.escape(t)} {"-" if c is None or c != c else format(c, "+.1f") + "%"}</span>' for t, c in x["top"])
        bchg = "-" if x["chg"] is None else format(x["chg"], "+.1f") + "%"
        cells.append(f'<div class="db-bpi"><div class="h"><b>{em} {b}</b><span style="color:{col}">{bchg}</span></div>'
                     f'<small>오른 테마 {x["n_up"]}/{x["n"]} · 5일 신고가 {x["nh5"]} · 강한 테마</small><div>{chips}</div></div>')
    link = "?tab=" + quote_plus("🗺️ 큰 그림")
    return ('<div class="db-card db-bp"><div class="db-hd"><div><h3>🗺️ 큰 그림</h3>'
            '<p>AI · 비AI · 그외 영역으로 먼저 나눠 보기 — 숫자는 테마 등락 중앙값</p></div>'
            f'<a class="db-pill b" href="{link}" target="_self">테마 전체 →</a></div><div class="db-bpg">{"".join(cells)}</div></div>')


def _tb_holdings(df: pd.DataFrame, phase: str | None, histories: dict | None = None) -> tuple[list, str | None, int]:
    """보유 종목 매도·대응 요약(잠금이 풀렸을 때만). (행 [(이모지, 이름, 손익, 할 일)], 안내문, 급한 수)"""
    ss = st.session_state
    try:
        locked = holdings.has_password(holdings.load_settings()) and not (ss.get("hold_unlocked") or _pin_open())
    except Exception:  # noqa: BLE001
        locked = True
    if locked:
        return [], "🔒 잠겨 있어요 — ‘내 계좌 › 보유 점검’에서 비밀번호로 열면 여기에 손절·익절·본절 신호가 떠요.", 0
    _store = holdings.load()
    hs = [h for h in (_store.get("holdings") or []) if h.get("account", "추세") == "추세"]
    ladder = (_store.get("settings") or {}).get("ladder", "원칙")
    if not hs:
        return [], "표시할 보유 종목이 없습니다. 💼 내 보유에 넣으면 여기서 매도 신호를 봐요.", 0
    px = dict(zip(df["code"], pd.to_numeric(df["price"], errors="coerce")))
    atr = dict(zip(df["code"], pd.to_numeric(df["atr_pct"], errors="coerce"))) if "atr_pct" in df else {}
    rows, urgent = [], 0
    order = {"🔴": 0, "🔵": 1, "🟠": 2, "🟣": 3, "🟢": 4, "⚪": 5}
    for h in hs:
        p, avg = px.get(h["code"]), holdings._f(h.get("avg"))
        if not p or p != p or not avg:
            rows.append(("⚪", h["name"], "시세 없음", "보드에 없는 종목 — ‘내 계좌 › 보유 점검’에서 점검"))
            continue
        a = atr.get(h["code"])
        bars = ((histories or {}).get(h["code"]) or (None, None, None))[1]
        # 💼 내 보유와 같은 판정(holdings.judge): 산 날 ATR로 고정한 손절 % + R 사다리(+2R 본전, +4R → +1R …)
        try:
            jd = holdings.judge(h, {"price": p, "atr_pct": a if a == a else None}, bars, {"ladder": ladder})
        except Exception:  # noqa: BLE001
            jd = {}
        sp = jd.get("stop_pct") or holdings._f(h.get("stop_pct")) or max(8.0, a if a == a and a else 0.0)
        pnl = (p / avg - 1) * 100
        r = pnl / sp if sp else 0
        stop = jd.get("stop_price") or avg * (1 - sp / 100)
        t3 = avg * (1 + 3 * sp / 100)
        if p <= stop:
            em, act = "🔴", (f"사다리 손절선 {stop:,.0f} 이탈 — 원칙대로 정리" if stop >= avg
                             else f"손절선 {stop:,.0f} 이탈 — 원칙대로 정리")
        elif r >= 3 and not h.get("half_taken"):
            em, act = "🔵", f"3R {t3:,.0f} 도달 — 절반 익절, 나머지는 5일선이 50일선에 닿을 때까지"
        elif r >= 2 and stop < avg:
            em, act = "🟣", f"+{r:.1f}R — 손절선을 본전({avg:,.0f}) 이상으로 올리기"
        elif phase == "ftd_fail" and r < 1:
            em, act = "🔴", "FTD 깨짐 — 쿠션 없는 정찰병은 무조건 매도(스승님: 깨지면 높은 확률로 추가 하락)"
        elif phase == "ftd_fail":
            em, act = "🟠", f"FTD 깨짐 · 쿠션 있음 — 비중 줄이고 손절을 본전({avg:,.0f}) 위로"
        elif phase in ("corr", "rally12") and r < 1:
            em, act = "🟠", f"쉬는 장 · 쿠션 없음 — 정찰병 크기인지 확인, 손절 {stop:,.0f} 넓히지 않기"
        else:
            em, act = "🟢", f"보유 유지 — 손절 {stop:,.0f} · 3R {t3:,.0f}"
        urgent += em in ("🔴", "🔵")
        rows.append((em, h["name"], f"{pnl:+.1f}% ({r:+.1f}R)", act))
    rows.sort(key=lambda x: order.get(x[0], 9))
    return rows, None, urgent


GQ_CSS = """
<style>
.gq-card{background:#fff;border:1px solid #ECEEF5;border-radius:16px;padding:.95rem 1.3rem .85rem 1.5rem;margin:0 0 .9rem;
         box-shadow:0 1px 2px rgba(16,24,40,.04),0 6px 22px rgba(43,127,240,.06);position:relative;overflow:hidden}
.gq-card:before{content:"";position:absolute;left:0;top:0;bottom:0;width:5px;background:#2B7FF0}
.gq-top{display:flex;align-items:center;gap:.6rem;flex-wrap:wrap;margin-bottom:.4rem}
.gq-k{font-size:1rem!important;font-weight:850;color:#2B7FF0;letter-spacing:-.01em}
.gq-chip{font-size:.82rem!important;font-weight:800;border-radius:999px;padding:.15rem .7rem}
.gq-no{margin-left:auto;font-size:.88rem;color:#9CA3AF;font-weight:700}
.gq-q{font-size:1.5rem!important;font-weight:850!important;color:#111827;line-height:1.5;letter-spacing:-.025em;margin:0 0 .35rem;
      word-break:keep-all;overflow-wrap:break-word}
.gq-q .l{display:block}
.gq-q .l + .l{margin-top:.25rem}
.gq-mark{color:#2B7FF0;font-weight:900;font-size:1.15em;line-height:0;margin:0 .12rem;vertical-align:-.08em}
.gq-by{font-size:1rem!important;color:#6B7280;margin:0;line-height:1.6;padding-right:7rem}
.gq-by b{color:#374151;font-weight:850}
.gq-card details{margin-top:-1.85rem;text-align:right}.gq-card details summary{cursor:pointer;font-size:.92rem!important;font-weight:800;color:#2B7FF0;list-style:none;
     display:inline-flex;align-items:center;gap:.35rem;padding:.25rem .75rem;border-radius:999px;background:#EAF2FE}
.gq-card details summary::-webkit-details-marker{display:none}
.gq-ar{display:inline-block;width:14px;height:14px;transition:transform .15s}
.gq-card details[open] summary .gq-ar{transform:rotate(180deg)}
.gq-m{text-align:left;margin-top:.7rem;background:#F5F8FF;border:1px solid #E1EBFD;border-radius:14px;padding:.9rem 1.05rem;
      font-size:1.08rem!important;color:#1F2937;line-height:1.75!important;word-break:keep-all}
.gq-m .l{display:block}
@media (max-width:520px){.gq-card{padding:1.05rem 1rem .95rem 1.25rem}.gq-q{font-size:1.2rem!important}.gq-by{font-size:.92rem!important}.gq-m{font-size:1rem!important}}
</style>
"""


def _gq_lines(t: str, pre: str = "", post: str = "") -> str:
    """문장 끝(. ! ? —)마다 줄을 나눠 읽기 좋게, 첫 줄만 남는 짧은 문장은 그대로."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\s+(?=— )", (t or "").strip()) if p.strip()]
    if len(parts) <= 1:
        return pre + html.escape(t or "") + post
    n = len(parts)
    return "".join(f'<span class="l">{pre if i == 0 else ""}{html.escape(p)}{post if i == n - 1 else ""}</span>'
                   for i, p in enumerate(parts))


def _gq_meaning(r: dict) -> str:
    """해석(x) + 내 매매 적용(m)을 한 문단으로 이어 붙여요."""
    x, m = (r.get("x") or "").strip(), (r.get("m") or "").strip()
    if x and m:
        return f"{x} 내 매매에선 — {m}"
    return x or m


def render_guru_quote():
    """🕯 오늘의 투자 명언 — 검증된 대가의 말 하루 하나 + 내 원칙으로 본 의미(접어 두기)."""
    try:
        today = data.now_kst().date()
    except Exception:  # noqa: BLE001
        today = date.today()
    r = gq.today_quote(today)
    if not r:
        return
    e = html.escape
    col = gq.CAT_COLOR.get(r.get("c", ""), "#6B7280")
    st.markdown(
        GQ_CSS + '<div class="db"><div class="gq-card">'
        f'<div class="gq-top"><span class="gq-k">오늘의 투자 명언</span>'
        f'<span class="gq-chip" style="color:{col};background:{col}1A">{e(r.get("c", ""))}</span>'
        f'<span class="gq-no">{today:%m/%d} · {r["no"]}/{r["total"]}</span></div>'
        f'<p class="gq-q"><span class="gq-mark">“</span>{e(r["q"])}<span class="gq-mark">”</span></p>'
        f'<div class="gq-by">— <b>{e(r["a"])}</b> · {e(r.get("s", ""))}</div>'
        f'<details><summary>의미 보기 <svg class="gq-ar" viewBox="0 0 16 16" fill="none" stroke="#2B7FF0" stroke-width="2.4" '
        'stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 6l4.5 4.5L12.5 6"/></svg></summary>'
        f'<div class="gq-m">{e(_gq_meaning(r))}</div></details>'
        '</div></div>', unsafe_allow_html=True)


def _principle_gate(rows: pd.DataFrame, df: pd.DataFrame, idx_rs: dict) -> pd.DataFrame:
    """판단 보드의 선매입·정찰병 후보를 내 원칙으로 한 번 더 걸러요.
    ① 영업이익 정배열(EPS는 참고, 실적 판정 불가면 제외) ② RS 70↑ ③ 코스피·코스닥 RS보다 위(지수 RS를 모르면 제외)."""
    if rows is None or len(rows) == 0:
        return rows
    known = [v for v in (idx_rs or {}).values() if v is not None]
    if not idx_rs or len(known) < len(idx_rs):
        return rows.iloc[0:0]
    try:
        fins = load_financials(tuple(rows["code"])) or {}
    except Exception:  # noqa: BLE001 — 실적을 못 받으면 통과시키지 않아요
        fins = {}
    rs_map = dict(zip(df["code"], pd.to_numeric(df["rs"], errors="coerce"))) if "rs" in df else {}

    def ok(code) -> bool:
        rs = rs_map.get(code)
        if rs is None or rs != rs or rs < 70 or not all(rs > v for v in known):
            return False
        return data.earnings_trend(fins.get(code), 3).get("earn_ok") is True

    return rows[rows["code"].map(ok)].reset_index(drop=True)


def render_trade_board(df: pd.DataFrame, histories: dict, quotes: dict):
    """🎯 대시보드: 오늘 판정 + 지수·진입 신호 → 준비/살 종목 TOP 6 · 오늘의 매매 판단 → 시장 흐름 · 보유·리스크."""
    try:
        sig = _ia_sig(df, histories, quotes)
    except Exception:  # noqa: BLE001
        sig = {"signals": [], "watch": [], "scan": None, "ia_all": [], "market_ok": None, "d20": None, "market_text": ""}
    msigs = market_signals()
    phases = {n: scout.index_phase(m) for n, m in msigs.items()}
    phase, ph_txt = scout.combine(phases)
    best = max(((n, v) for n, v in phases.items() if v), key=lambda kv: kv[1]["rank"], default=(None, None))[0]
    m_best = msigs.get(best) if best else None
    low, peak = (m_best or {}).get("low_date"), (m_best or {}).get("peak_date")
    res = tab_memo("scout_res", (str(low), str(peak), len(df)), lambda: scout.resilient(df, histories, low, peak))
    n_res = int(res["resilient"].sum()) if res is not None else None
    # 원칙: 주도섹터 가능성으로 거른 액션 섹터만(거르기 전 전체 목록을 쓰면 아무 섹터나 통과했어요)
    ia_secs = list(sig.get("ia_pot") if sig.get("ia_pot") is not None else [])
    cands = tab_memo("scout_cands", (str(low), tuple(ia_secs), len(df)),
                     lambda: scout.candidates(df, sig.get("scan"), res, set(ia_secs)))
    allowed = scout.scout_allowed(phase)
    market_ok = sig.get("market_ok")
    pb = scout.PLAYBOOK.get(phase or "corr")
    ph_key = phase or "corr"
    esc = html.escape

    # ── 사실(숫자) 모으기
    hist_idx = load_indexes()
    idx_sm = {n: (data.index_summary(hist_idx.get(sym, (data.empty_frame(), None))[0]) or {}) for n, sym in data.MARKETS.items()}
    kr = df[df["code"].map(data.is_kr)]
    n_nh = int((pd.to_numeric(kr["days_since_high"], errors="coerce") == 0).sum()) if "days_since_high" in kr else 0
    leaders = lead_groups(df)
    n_lead, lead_names = len(leaders), [g for g, _ in leaders][:3]
    n_main = len(sig.get("signals") or [])
    eb = tab_memo("early_buys", (tuple(ia_secs), len(df)),
                  lambda: scout.early_buys(df, sig.get("scan"), histories, quotes, set(ia_secs)))
    # 원칙 관문: 선매입·정찰병도 영업이익 증가 + RS 70↑ + 코스피·코스닥 RS보다 위(모르면 통과 아님)
    _idx_rs = {n: data.index_rs(hist_idx.get(sym, (data.empty_frame(), None))[0], df).get("rs")
               for n, sym in data.MARKETS.items()}
    eb = _principle_gate(eb, df, _idx_rs)
    cands = _principle_gate(cands, df, _idx_rs)
    n_eb = len(eb)
    n_go = int((cands["tier"] == "투입").sum()) if len(cands) else 0
    hrows, hmsg, urgent = _tb_holdings(df, phase, histories)
    d20 = sig.get("d20")
    W = scout.SCOUT_WEIGHT

    # ── 판단 회로: 단계마다 사실 → 원칙 → 판정
    mn = market_now(df)
    _hl, _hn, _dl = mn["h_last"], mn["h_net"], mn["d_last"]
    hfacts = []
    if _hl is not None:
        hfacts.append(f"20일선 하락비율 {_hl['down20']:.1f}% ({_hl_tone('down20', _hl['down20'])[1]}) · "
                      f"200일선 {_hl['down200']:.1f}%" + (f" · ADR {_hl['adr']:.1f} ({_hl_tone('adr', _hl['adr'])[1]})" if _hl['adr'] == _hl['adr'] else ""))
    if _hn is not None:
        hfacts.append(f"52주 신고가 {_hn['nh']:.0f} · 신저가 {_hn['nl']:.0f} → 순증 {_hn['net']:+.0f} ({_hl_tone('net', _hn['net'])[1]})")
    hfacts.append("권장 노출 " + " · ".join(f"{n} {x['exp']}" for n, x in mn["idx"].items()))
    s1 = {"t": "시장 국면", "ok": allowed,
          "facts": [f"{n}: {scout.PLAYBOOK[v['phase']]['title'].split(' — ')[0]} — {v['why']}" for n, v in phases.items() if v] + hfacts,
          "rule": "스승님: 바닥은 아무도 모른다 — 조정 중엔 사지 않고, 반등 3일차 강세 · FTD가 나와야 정찰병부터 "
                  "(FTD는 필요조건이지 충분조건이 아님). FTD가 깨지면 정찰병은 무조건 매도하고 초기화",
          "v": "정찰병 허락" if allowed else ("매수 보류 — FTD 깨짐, 정찰병 회수" if phase == "ftd_fail" else "매수 보류 — 반등 확인 전")}
    s2 = {"t": "지수 60일선", "ok": market_ok,
          "facts": [f"{n} 60일선 대비 {sm['dist60']:+.1f}% ({'위' if sm.get('above60') else '아래'})" for n, sm in idx_sm.items() if sm.get("dist60") is not None],
          "rule": "내 원칙: 코스피·코스닥 둘 다 60일선 위여야 본매매(유닛). 하나라도 아래면 정찰병 크기만",
          "v": "본매매 가능" if market_ok else ("정찰병 크기만" if market_ok is False else "확인 중")}
    s3 = {"t": "주도 · 액션 섹터", "ok": bool(n_lead),          # 원칙: 주도섹터(52주 신고가 2종목↑)가 없으면 돌파 매매 안 함
          "facts": [f"주도섹터(5일 안 신고가 2종목↑) {n_lead}개" + (f": {', '.join(lead_names)}" if lead_names else ""),
                    f"오늘 인더스트리 액션 {len(ia_secs)}개" + (f": {', '.join(ia_secs[:3])}" if ia_secs else "")],
          "rule": "내 원칙: 주도섹터가 없으면 돌파매매 안 함 · 스승님: 그날 액션 섹터의 선도주가 1순위",
          "v": "주도섹터 있음" if n_lead else ("주도섹터 없음 — 돌파매매 쉼 (액션 섹터는 지켜보기만)" if ia_secs
                                               else "섹터 없음 — 돌파매매 쉼")}
    s4 = {"t": "종목 조건", "ok": bool(n_main or n_eb or n_go),
          "facts": [f"원칙 전부 통과(52주 신고가 돌파) {n_main}개",
                    f"선매입(매물대 돌파 + 거래량 1.5배↑ + 액션 섹터) {n_eb}개",
                    f"견조주 중 거래량 실은 신고가 {n_go}개" + (f" (견조주 {n_res}개 중)" if n_res is not None else "")],
          "rule": "RS 70↑·지수보다 강함 · 거래량 실은 장대양봉 · 52주 신고가 또는 큰 매물대 돌파 · 영업이익 증가",
          "v": "살 종목 있음" if (n_main or n_eb or n_go) else "조건 맞는 종목 없음"}
    s5 = {"t": "리스크", "ok": urgent == 0,
          "facts": [f"정찰병 {W:.0f}% × 손절 8% = 종목당 계좌 위험 약 {W * 0.08:.2f}%",
                    "1유닛 6% × 8% ≈ 0.48% · 한도 종목당 1.5%, 최대 8종목"]
          + ([f"보유 중 손절·익절 처리할 종목 {urgent}개"] if urgent else []),
          "rule": "리스크관리 > 멘탈 > 종목 > 타점 — 보유 종목의 손절·익절이 새 매수보다 먼저",
          "v": "새 매수 여유 있음" if urgent == 0 else "보유 정리 먼저"}
    steps = [s1, s2, s3, s4, s5]

    # ── 결론: 위에서부터 막힌 단계가 있으면 거기서 멈춤
    if not s1["ok"]:
        decision = "쉬기"
    elif not s3["ok"]:
        decision = "쉬기"
    elif urgent:
        decision = "보유 정리 먼저"
    elif not s4["ok"]:
        decision = "대기"
    elif market_ok is not True:
        decision = "정찰병만"
    else:
        decision = "매수"
    can_buy = decision in ("매수", "정찰병만")
    size = "1유닛(계좌 약 6%)" if decision == "매수" else f"계좌 약 {W:.0f}%"
    stop_reasons = [f"{s_['t']} — {s_['v']}" for s_ in steps if s_["ok"] is False]
    go_reasons = [f"{s_['t']} — {s_['v']}" for s_ in steps if s_["ok"]]
    ok_n = sum(1 for s_ in steps if s_["ok"])

    # ── TOP 6: 원칙 매수 → 선매입 → 정찰병 → (남는 칸) 준비 종목
    rows, seen = [], set()
    # 깡토 5강: 원칙 매수·선매입 후보의 오늘 봉을 진짜/가짜 돌파로 한 번 더 걸러요(가짜 의심이면 '매수'에서 내려 대기)
    try:
        _c5 = [x["code"] for x in (sig.get("signals") or [])] + (list(eb["code"].head(6)) if len(eb) else [])
        bo5 = bo_check_codes(_c5, histories, quotes, df, {g for g, _ in leaders}) if _c5 else {}
    except Exception:  # noqa: BLE001
        bo5 = {}
    fake5 = {c for c, q in bo5.items() if q.get("verdict") in ("가짜 돌파 의심", "주봉 추세 없음")}
    _fk_tag = lambda c: "주봉 추세 없음(12/9·대기)" if (bo5.get(c) or {}).get("verdict") == "주봉 추세 없음" else "가짜 돌파 의심(5강·대기)"  # noqa: E731
    for x in sig.get("signals") or []:
        seen.add(x["code"])
        q5, fk = bo5.get(x["code"]), x["code"] in fake5
        why = " · ".join(t for t in (f"거래량 {x['vx']:.1f}배", x["lead"], "⭐ 첫 돌파" if x["first"] else None,
                                     "52주 신고가 돌파" if x["brk"] else f"저항까지 {x['to_res']:.1f}%", "원칙 전부 통과",
                                     kangto.bo_reason(q5) if q5 else None) if t)
        rows.append({"kind": "main" if can_buy and not fk else "watch",
                     "tag": (_fk_tag(x["code"]) if fk else "원칙 매수") if can_buy else "원칙 통과(대기)", "code": x["code"],
                     "name": x["name"], "group": x["group"], "price": x["price"], "chg": x["chg"], "why": why,
                     "plan": (f"손절 {x['stop']:,.0f} · 3R {x['target']:,.0f} · {size} · 5강: 돌파 때 절반, 종가 유지되면 나머지" if can_buy and not fk
                              else (("주봉 추세 없이 찍은 신고가 — 추세추종 아님(깡토 12/9)" if _fk_tag(x["code"]).startswith("주봉")
                                     else "윗꼬리·바닥권·돌파 실패 등 가짜 돌파 신호 — 종가로 다시 확인") if fk else None))})
    for r in eb.head(6).itertuples():
        if r.code in seen:
            continue
        seen.add(r.code)
        q5, fk = bo5.get(r.code), r.code in fake5
        rows.append({"kind": "early" if can_buy and not fk else "watch",
                     "tag": (_fk_tag(r.code) if fk else "선매입") if can_buy else "선매입 후보(대기)", "code": r.code,
                     "name": r.name, "group": r.group, "price": r.price, "chg": r.chg,
                     "why": r.why + (" · " + kangto.bo_reason(q5) if q5 else ""),
                     "plan": (f"손절 {r.stop:,.0f}(-{r.stop_pct:.1f}%, 매물대 아래) · 3R {r.target:,.0f} · {size}" if can_buy and not fk
                              else f"매물대 {r.node_lo:,.0f}~{r.node_hi:,.0f} 위 유지 확인")})
    if can_buy and phase != "up":
        for r in scout.pick(cands, n=6, per_group=2).itertuples() if len(cands) else []:
            if r.code in seen:
                continue
            seen.add(r.code)
            rows.append({"kind": "scout", "tag": "정찰병", "code": r.code, "name": r.name, "group": r.group, "price": r.price,
                         "chg": r.chg, "why": r.why, "plan": f"손절 {r.stop:,.0f} · 3R {r.target:,.0f} · 계좌 {W:.0f}%"})
    n_buy = sum(1 for r in rows if r["kind"] in ("main", "early", "scout"))
    if len(rows) < 6 and len(cands):
        pool = pd.concat([scout.pick(cands, 12, 2, "투입"), scout.pick(cands, 12, 2, "대기")])
        for r in pool.itertuples():
            if len(rows) >= 6:
                break
            if r.code in seen:
                continue
            seen.add(r.code)
            rows.append({"kind": "watch", "tag": "우선 검토" if r.tier == "투입" else "관찰 후보", "code": r.code, "name": r.name,
                         "group": r.group, "price": r.price, "chg": r.chg, "why": r.why, "plan": None})
    for x in (sig.get("signals") or []):
        if x["code"] in fake5:
            continue
        if x["code"] not in st.session_state.setdefault("ia_toasted", set()):
            st.session_state["ia_toasted"].add(x["code"])
            st.toast(f"🔔 매수하세요: {x['name']} {x['chg']:+.1f}% · 거래량 {x['vx']:.1f}배", icon="🏭")

    # ── 모드 · 한 줄 판정 (결론을 그대로 따름)
    n_e = sum(1 for r in rows if r["kind"] == "early")
    n_s = sum(1 for r in rows if r["kind"] == "scout")
    n_m = sum(1 for r in rows if r["kind"] == "main")
    if decision == "매수":
        mode, mcol, mbg, micon, mtitle = "매수 모드", "#15803D", "#E9F7EE", "✓", "매수 · 원칙 진입"
        action = f"매수 {n_buy}종목"
    elif decision == "정찰병만":
        mode, mcol, mbg, micon, mtitle = "정찰병 모드", "#1A62CC", "#EAF2FE", "↗", "소량 진입 · 정찰병 크기"
        action = f"소량 진입 {n_buy}종목"
    elif decision == "대기":
        mode, mcol, mbg, micon, mtitle = "대기 모드", "#1A62CC", "#EAF2FE", "…", "대기 · 종목 조건 미충족"
        action = "조건 맞는 종목 대기"
    elif decision == "보유 정리 먼저":
        mode, mcol, mbg, micon, mtitle = "정리 모드", "#C0262E", "#FDECEC", "!", "보유 정리 먼저"
        action = "보유 정리 먼저"
    else:
        mode, mcol, mbg, micon, mtitle = "관찰 모드", "#B45309", "#FFF7E8", "!", "관찰 · 신규 매수 멈춤"
        action = "신규 매수 멈춤"
    headline = f"{pb['title'].split(' — ')[0]} · {action}"
    # ✅ 한 줄 결론: 원칙을 모두 통과한 종목이 있으면 '매수'라고 분명히, 없으면 '매수 없음'과 막힌 이유를 분명히
    buy_names = [str(r["name"]) for r in rows if r["kind"] in ("main", "early", "scout")]
    if buy_names and decision == "매수":
        buy_line, buy_cls = f"✅ 매수 — {' · '.join(buy_names[:4])}{f' 외 {len(buy_names) - 4}' if len(buy_names) > 4 else ''}", "go"
        buy_sub = f"내 원칙 전부 통과 · 종목당 {size} · 손절선을 먼저 걸고 아침·종가로 나눠 사기"
    elif buy_names and decision == "정찰병만":
        buy_line, buy_cls = f"✅ 매수(정찰병 크기) — {' · '.join(buy_names[:4])}{f' 외 {len(buy_names) - 4}' if len(buy_names) > 4 else ''}", "scout"
        buy_sub = f"지수 60일선 아래라 종목당 계좌 약 {W:.0f}%만 · 손절 1R 그대로 · 지수가 회복하면 살아남은 종목부터 1유닛"
    else:
        why0 = (stop_reasons[0].split(" — ")[0] + " — " + stop_reasons[0].split(" — ")[1]) if stop_reasons else "조건을 모두 채운 종목이 없어요"
        buy_line, buy_cls = "⛔ 오늘은 매수 없음", "stop"
        buy_sub = f"막힌 곳: {why0} · 억지로 사지 않는 것도 원칙"
    mdesc = {"매수": f"원칙 매수 {n_m} · 선매입 {n_e} · 정찰병 {n_s} — 아침·종가로 나눠 사고, 손절선을 먼저 정해 둡니다.",
             "정찰병만": f"선매입 {n_e} · 정찰병 {n_s} · 원칙 매수 {n_m} — 종목당 계좌 약 {W:.0f}%, 손절 1R 그대로. 지수가 60일선을 회복하면 살아남은 종목부터 1유닛.",
             "대기": "국면과 섹터는 허락했지만 거래량·신고가·매물대 조건을 채운 종목이 없어요. 억지로 사지 않습니다.",
             "보유 정리 먼저": "보유 종목 중 손절선 이탈·3R 도달이 있어요. 새 매수보다 그 처리가 먼저입니다.",
             "쉬기": "막힌 단계가 풀릴 때까지 사지 않습니다. 대신 버티는 견조주·매물대 근처 종목을 목록으로 준비합니다."}[decision]
    concl_act = {"매수": f"종목당 {size} · 손절 -8%(선매입은 매물대 아래) · 3R에서 절반",
                 "정찰병만": f"종목당 계좌 약 {W:.0f}% · 손절 -8%(선매입은 매물대 아래) · 같은 섹터 2개까지",
                 "대기": "사지 않기 — 준비 목록에서 매물대 돌파·신고가가 나오는지 지켜보기",
                 "보유 정리 먼저": "‘내 계좌 › 보유 점검’에서 손절·익절부터 처리",
                 "쉬기": "사지 않는 게 매매 — 견조주·매물대 근처 종목 목록만 준비"}[decision]
    why_bits = (["멈추는 이유: " + " · ".join(r.split(" — ")[0] + "(" + r.split(" — ")[1] + ")" for r in stop_reasons[:2])] if stop_reasons
                else []) + (["허락 근거: " + " · ".join(r.split(" — ")[0] for r in go_reasons[:4])] if go_reasons and can_buy else [])

    # ── 지수 · 진입 신호 카드
    stats = []
    for name, sym in data.MARKETS.items():
        sm = idx_sm.get(name) or {}
        ab = sm.get("above60")
        ic, icol, ibg = ("↑", "#16A34A", "#E7F6EC") if ab else (("↓", "#D97706", "#FEF3E2") if ab is False else ("·", "#94A3B8", "#F1F5F9"))
        ph = phases.get(name)
        note = (scout.PLAYBOOK[ph["phase"]]["title"].split(" — ")[0] if ph else "-") + \
            (f" · {sm['dist60']:+.1f}%" if sm.get("dist60") is not None else "")
        stats.append(f'<div class="db-st"><div class="t"><span style="background:{ibg};color:{icol}">{ic}</span>{esc(_IDX_EN.get(name, name))}</div>'
                     f'<b>60일선 {"위" if ab else ("아래" if ab is False else "-")}</b><small>{esc(note)}</small></div>')
    sv = action if len(action) <= 9 else decision
    sic, scol, sbg = (("✓", "#16A34A", "#E7F6EC") if decision == "매수" else (("↗", "#1A62CC", "#EAF2FE") if can_buy else ("—", "#B45309", "#FFF7E8")))
    stats.append(f'<div class="db-st"><div class="t"><span style="background:{sbg};color:{scol}">{sic}</span>진입 신호</div>'
                 f'<b>{esc(sv)}</b><small>{esc(("막힘: " + stop_reasons[0].split(" — ")[0]) if stop_reasons else "막힌 단계 없음")}</small></div>')

    # 🧺 바닥 줍기(깡토 하락장 백테스트) — 추세 원칙과 별개 매매라 판정에 섞지 않고 한 줄로만 알려요
    bf_line = ""
    try:
        _bf = bf_status(df, histories, quotes)
        if _bf.get("armed"):
            _h = _bf["hits"]
            _nm = " · ".join(_h["name"].astype(str).head(2)) if len(_h) else ""
            bf_line = (f'<a href="?tab={quote_plus("🧺 바닥 줍기")}" target="_self" style="display:block;text-decoration:none;'
                       f'background:#FFF7E8;border:1px solid #F5D9A8;color:#7A4A06;border-radius:12px;padding:.5rem .9rem;margin:-.4rem 0 .8rem;'
                       f'font-size:.88rem;font-weight:700">🧺 바닥 줍기 출동 중 — 코스피 1년 고점 {_bf["dd"]:+.1f}% · '
                       + (f'규칙상 내일 시가 매수: {esc(_nm)}' if _nm else "오늘 규칙 해당 종목 없음")
                       + ' · 추세 원칙과 별개(손절 없음·짧게) →</a>')
    except Exception:  # noqa: BLE001
        bf_line = ""
    # ── HTML
    o = [
         f'<div class="db-buy {buy_cls}"><b>{esc(buy_line)}</b><span>{esc(buy_sub)}</span></div>' + bf_line +
         f'<div class="db-card db-hero"><div class="db-hl"><div class="db-ic">{_CLOCK}</div><div>'
         f'<div class="db-k">오늘의 매매 보드</div><h2>{esc(headline)}</h2><p><b>왜?</b> {esc(" / ".join(why_bits) or "막힌 단계 없음")}</p><p><b>할 일</b> {esc(concl_act)}</p>'
         f'<span class="db-mode" style="background:{mbg};color:{mcol}">{mode}</span></div></div>'
         f'<div class="db-stats">{"".join(stats)}</div></div>',
         "§now§", _now_card(mn),
         "§big§", _db_bigpicture(df),
         "§main§", '<div class="db-grid">']
    # 왼쪽: TOP 6 — 종목마다 '왜'는 배지 3개, '어떻게'는 손절·3R 한 줄
    if n_buy:
        t_title, t_sub = "지금 살 종목 TOP 6", "원칙 매수 → 선매입(매물대 돌파) → 정찰병 순 · 이름을 누르면 차트"
    else:
        t_title, t_sub = "준비 종목 TOP 6", f"지금은 '{decision}' — 막힌 단계가 풀리면 먼저 볼 종목"
    link = "?tab=" + quote_plus("🏁 신고가 후보")
    _i0 = len(o)
    o.append(f'<div class="db-card"><div class="db-hd"><div><h3>{t_title}</h3><p>{t_sub}</p></div>'
             f'<a class="db-pill b" href="{link}" target="_self">전체 보기 →</a></div>')
    _short = (("52주 신고가 종가 돌파", "신고가 돌파"), ("신고가 돌파", "신고가 돌파"), ("오늘 인더스트리 액션 섹터", "액션 섹터"),
              ("섹터에서 먼저 신고가", "섹터 첫 신고가"), ("⭐ 첫 돌파", "첫 돌파"), ("👑 대장주", "대장주"))

    def badges(why: str) -> str:
        out = []
        for w in (why or "").split(" · "):
            if w.startswith("매물대 "):
                w = "매물대 돌파"
            if w.startswith("조정 바닥"):
                m_ = re.search(r"상위 (\d+)%", w)
                w = f"견조 상위 {m_.group(1)}%" if m_ else "견조주"
            for a, b in _short:
                if w == a:
                    w = b
            if w and w not in out:
                out.append(w)
        return "".join(f'<span class="db-bd">{esc(x)}</span>' for x in out[:4])

    if rows:
        trs = []
        for i, r in enumerate(rows[:6], 1):
            chg = r["chg"]
            if chg is None or chg != chg:
                continue
            on = r["kind"] in ("main", "early", "scout") or r["tag"] in ("우선 검토", "선매입 후보(대기)")
            ccol = "#E5484D" if chg > 0 else ("#1F66C9" if chg < 0 else "#6B7280")
            tcol = {"main": "#15803D", "early": "#C2410C", "scout": "#1A62CC"}.get(r["kind"], "#1A62CC" if r["tag"] in ("우선 검토", "선매입 후보(대기)") else "#9CA3AF")
            trs.append(f'<tr><td><span class="db-rk{" on" if on else ""}">{i}</span></td>'
                       f'<td><span class="db-ar{"" if on else " off"}">{"↗" if on else "·"}</span></td>'
                       f'<td class="db-nm"><a href="?chart={esc(r["code"])}" target="_self">{esc(str(r["name"]))}</a>'
                       f'<small>{esc(str(r["group"]))}</small><div class="db-bds">{badges(r["why"])}</div>'
                       + (f'<em>{esc(r["plan"])}</em>' if r["plan"] else "") + '</td>'
                       f'<td class="db-px">{r["price"]:,.0f}원</td>'
                       f'<td class="db-ch"><b style="color:{ccol}">{chg:+.1f}%</b><small style="color:{tcol}">{esc(r["tag"])}</small></td></tr>')
        o.append('<table class="db-tbl"><thead><tr><th>순위</th><th></th><th>종목 / 왜</th><th>현재가</th><th>등락률</th></tr></thead>'
                 f'<tbody>{"".join(trs)}</tbody></table>')
        legend = [("#15803D", "원칙 매수", ["오늘 인더스트리 액션 섹터 + 내 원칙 전부 통과",
                                           "지수 60일선 위 · RS 70↑ · 거래량 · 장대양봉 · 저항 돌파 · 실적",
                                           "→ 1유닛, 아침·종가 나눠 사기"]),
                  ("#C2410C", "선매입", ["52주 신고가 전이라도: 오늘 인더스트리 액션 섹터 + 거래량 1.5배↑ 양봉",
                                       "+ 1년 매물대(가격대별 거래량) 중 큰 덩어리를 종가로 돌파 + RS 70↑",
                                       "→ 손절은 뚫은 매물대 아래(최대 -8%), 비중은 결론(매수/정찰병)에 따라"]),
                  ("#1A62CC", "정찰병", ["조정 때 버틴 견조주 중 오늘 거래량 실어 52주 신고가",
                                       f"→ 계좌 약 {scout.SCOUT_WEIGHT:.0f}% · 손절 -8% · 같은 섹터 2개까지",
                                       "살아서 3R 쪽으로 가면 그때 키우기"]),
                  ("#111827", "우선 검토", ["신고가는 갔지만 국면이 아직 허락 전"]),
                  ("#6B7280", "관찰 후보", ["신고가까지 3% 안 — 지켜보기"])]
        top_html = "".join(o[_i0:]) + "</div>"          # 홈에서는 설명(읽는 법)을 빼고 짧게
        o.append('<div class="db-note"><div class="db-nt">읽는 법</div>' + "".join(
            f'<div class="db-dl"><b style="color:{c}">{t}</b><div>' + "".join(f'<span class="ln">{esc(x)}</span>' for x in ls) + '</div></div>'
            for c, t, ls in legend) + '</div>')
    else:
        o.append('<div class="db-empty">조건에 맞는 견조주 후보가 아직 없어요 — ‘버티는 종목 vs 급락 종목’에서 버티는 종목부터 확인.</div>')
    o.append('</div>')
    top_html = top_html if rows else "".join(o[_i0:])
    # 오른쪽: 판단 회로 — 단계마다 사실 → 원칙 → 판정, 맨 아래 결론
    live = data.market_status(quotes).startswith("장중")
    o.append(f'<div class="db-card"><div class="db-hd"><div><h3>판단 회로</h3><p>사실(숫자) → 원칙 → 판정 · 위에서부터 막히면 그 단계에서 멈춤</p></div>'
             f'<span class="db-pill {"r" if live else "g"}">{"LIVE" if live else "장 마감"}</span></div>')
    for i, s_ in enumerate(steps, 1):
        ok = s_["ok"]
        cls = "ok" if ok else ("no" if ok is False else "na")
        facts = "".join(f'<span class="ln">{esc(x)}</span>' for x in s_["facts"])
        o.append(f'<div class="db-step {cls}"><span class="n">{i}</span><div><b>{s_["t"]}</b>'
                 f'<div class="db-fx"><em>사실</em><div>{facts}</div></div>'
                 f'<div class="db-fx rl"><em>원칙</em><div><span class="ln">{esc(s_["rule"])}</span></div></div></div>'
                 f'<span class="r">{"✓" if ok else ("✕" if ok is False else "?")} {esc(s_["v"])}</span></div>')
    o.append(f'<div class="db-bar"><div style="width:{ok_n / len(steps) * 100:.0f}%"></div></div>'
             f'<div class="db-barl">통과 {ok_n}/{len(steps)}</div>'
             f'<div class="db-concl" style="background:{mbg};border-color:{mcol}55"><small style="color:{mcol}">결론</small>'
             f'<b style="color:{mcol}">{micon} {esc(decision)}</b><p>{esc(concl_act)}</p>'
             + (f'<div class="db-fx"><em>멈춤</em><div>' + "".join(f'<span class="ln">{esc(x)}</span>' for x in stop_reasons) + '</div></div>'
                if stop_reasons else "")
             + (f'<div class="db-fx gd"><em>근거</em><div>' + "".join(f'<span class="ln">{esc(x)}</span>' for x in go_reasons) + '</div></div>'
                if go_reasons else "")
             + f'<div class="x">{_db_lines(mdesc)}</div></div></div></div>')

    # 아래 1줄: 근거 데이터 | 보유 → 매도 판단
    idx_lines = []
    for n, m in msigs.items():
        sm = idx_sm.get(n) or {}
        if m:
            idx_lines.append(f"{n}: {m['state_txt']}" + (f" Day {m['day']}" if m.get("state") == "rally" else "")
                             + f" · 고점 대비 {m['draw']:+.1f}%"
                             + (f" · 60일선 {sm['dist60']:+.1f}%" if sm.get("dist60") is not None else "")
                             + f" · 분산일 {m['dd']}개(평소 {m['q50']:.0f})")
    breadth = hfacts[:2] + [f"오늘 52주 신고가 {n_nh}개 (국내 보드 종목)"]
    if d20 is not None:
        breadth.append(f"20 DOWN {d20:.0f}% — 20일선 아래 종목 비율" + (" · 90%↑ 과매도권" if d20 >= 90 else (" · 80%↑ 과매도 접근" if d20 >= 80 else "")))
    eb_lines = [f"{r.name} — 매물대 {r.node_lo:,.0f}~{r.node_hi:,.0f} 돌파 · 거래량 {r.vx:.1f}배 · 위 매물 {r.above:.0f}%"
                for r in eb.head(3).itertuples()]
    sigs = [("01", "#2B7FF0", "지수", "".join(f'<span class="ln">{esc(x)}</span>' for x in idx_lines)),
            ("02", "#7C5CF0", "시장 폭", "".join(f'<span class="ln">{esc(x)}</span>' for x in breadth)),
            ("03", "#16A34A", "섹터", "".join(f'<span class="ln">{esc(x)}</span>' for x in s3["facts"])),
            ("04", "#F59E0B", "선매입", "".join(f'<span class="ln">{esc(x)}</span>' for x in eb_lines)
             or '<span class="ln">오늘 매물대를 거래량 실어 뚫은 액션 섹터 종목 없음</span>')]
    hold_html = ("".join(f'<div class="db-hold">{em} <b>{esc(n)}</b> {esc(v)}<small>{esc(a)}</small></div>' for em, n, v, a in hrows[:6])
                 if hrows else f'<div class="db-empty">{esc(hmsg or "")}</div>')
    o.append("§data§")
    o.append('<div class="db-grid"><div class="db-card"><div class="db-hd"><div><h3>근거 데이터</h3>'
             '<p>판단에 쓴 숫자를 그대로 — 지수 · 시장 폭 · 섹터 · 선매입</p></div><span class="db-pill g">오늘 기준</span></div>'
             + "".join(f'<div class="db-sig"><span class="n" style="background:{c}">{n}</span><b>{t}</b><span class="d">{x}</span></div>'
                       for n, c, t, x in sigs) + '</div>')
    o.append('<div class="db-card"><div class="db-hd"><div><h3>보유 → 매도 판단</h3>'
             f'<p>{"⚠️ 지금 처리할 종목 " + str(urgent) + "개" if urgent else "🔴 손절 · 🔵 3R 절반 · 🟣 본절 올리기 · 🟢 유지"}</p></div>'
             f'<a class="db-pill b" href="?tab={quote_plus("💼 내 보유")}" target="_self">내 보유 →</a></div>{hold_html}'
             '<div class="db-note"><div class="db-nt">매도 기준</div>'
             '<span class="ln">🔴 손절선 이탈 → 예외 없이 정리 (평단 -8%, ATR이 8%보다 크면 ATR · 선매입은 뚫은 매물대 아래)</span>'
             '<span class="ln">🔵 3R(+24%) → 절반 익절, 나머지는 일봉 5일선이 50일선에 닿을 때</span>'
             '<span class="ln">🟣 +2R → 손절선을 본전으로, +4R → +1R로 올리기</span>'
             '<span class="ln">➕ 불타기 때 3R 익절가는 처음 가격 그대로</span>'
             f'<div class="db-nt" style="margin-top:.55rem">지금 장</div>{_db_lines(pb["hold"], by_mid=True)}</div></div></div>')

    # 아래 2줄: 사는 방법 | 원칙 출처
    how = [("1", "#16A34A", "원칙 매수", "52주 신고가 돌파 + 인더스트리 액션 + 원칙 전부 통과",
            "지수 60일선 위일 때만 · 1유닛 · 아침 1차 · 종가 2차"),
           ("2", "#C2410C", "선매입", "신고가 전이라도 큰 매물대를 거래량 1.5배↑로 뚫고, 그 섹터에 인더스트리 액션",
            "손절 = 뚫은 매물대 아래(최대 -8%) · 위 매물 비율이 낮을수록 가벼움 · 다음 매물대까지 여유 확인"),
           ("3", "#1A62CC", "정찰병", "조정 때 버틴 견조주가 거래량 실어 52주 신고가",
            f"계좌 약 {W:.0f}% · 손절 -8% · 같은 섹터 2개까지 · 살아서 3R 쪽이면 키우기"),
           ("✕", "#E5484D", "사지 않기", "물타기 · 손절 넓히기 · 같은 섹터 우르르 · 막힌 단계가 있는데 사기",
            "변동성이 커도 손절을 넓히면 손실만 커져요")]
    srcs = [("FTD", "깡토 백테스트(코스피 1990~2026): 하락장 바닥 뒤엔 항상 FTD가 나왔지만 하락장 FTD 52번 중 25번은 실패 → FTD는 허락이지 공격이 아님, 점진적으로"),
            ("견조주", "깡토 백테스트(2018.10~2026.10 하락장 56일): 견조주(고점 -8%)는 1년 +16.7%, 과대낙폭(-67%)은 1년 중앙값 -19.9% → 버틴 종목을 산다"),
            ("신고가", "한국 연구: 52주 신고가 하나만으로는 예측력이 약하다는 결과도 있음 → 섹터 액션 · 거래량 · 매물대 · 실적과 함께 볼 때 의미"),
            ("매물대", "위에 쌓인 거래량 = 본전 오면 팔려는 물량. 큰 매물대를 거래량 실어 뚫었다 = 그 물량을 소화 → 위 매물이 적을수록 오를 길이 가벼움"),
            ("손익비", "승률 30%면 2.33R가 손익분기 → 3R가 최소 목표, 그래서 손절선(1R)을 먼저 정하고 들어감"),
            ("60일선", "내 원칙: 지수가 60일선 아래면 돌파매매는 쉬는 장 — 스승님 방식의 정찰병만 허용")]
    o.append("§how§")
    o.append('<div class="db-grid"><div class="db-card"><div class="db-hd"><div><h3>사는 방법</h3><p>신고가만 기다리지 않고 매물대 돌파로 먼저 사는 길까지</p></div>'
             '<span class="db-pill g">원칙</span></div>'
             + "".join(f'<div class="db-rule"><span style="color:{c};background:{c}14">{m}</span><div><b>{esc(t)}</b> — {esc(x)}<small>{_db_lines(y)}</small></div></div>'
                       for m, c, t, x, y in how)
             + f'<div class="db-quote">“{esc(pb["mentor"])}”<small>— 스승님 · {esc(pb["title"])}</small></div></div>')
    o.append('<div class="db-card"><div class="db-hd"><div><h3>원칙 출처 — 왜 이 규칙인가</h3><p>판단에 쓰는 규칙의 근거(백테스트 · 연구 · 논리)</p></div></div>'
             + "".join(f'<div class="db-cmr"><b>{esc(k)}</b><div>{_db_lines(v)}</div></div>' for k, v in srcs) + '</div></div>')
    o.append("§foot§")
    o.append('<div class="db-foot"><span>밸류체인 보드 · 확인 후 진입, 위험 관리를 최우선으로 · 매매 추천이 아니라 원칙 확인용</span><b>TREND BOARD</b></div>')
    out = "".join(o)
    for ch in "→↑↓←↗":
        top_html = top_html.replace(ch, f'<span class="db-a">{ch}</span>')
    for ch in "→↑↓←↗":            # SUIT는 화살표를 꺾쇠(> ^)처럼 그려서, 화살표만 원래 글꼴로
        out = out.replace(ch, f'<span class="db-a">{ch}</span>')
    parts = re.split(r"§(\w+)§", out)          # [판정, 이름, 내용, 이름, 내용, ...]
    st.markdown(DB_CSS + f'<div class="db">{parts[0]}</div>', unsafe_allow_html=True)

    # 접고 여는 칸 — key를 고정해서 1분마다 새로 그려도 열어 둔 칸은 그대로 열려 있어요
    try:
        _bs = bigpicture.bucket_summary(tab_memo("bigpicture", ("국내", int(df["code"].map(data.is_kr).sum())),
                                                 lambda: bigpicture.summary(df[df["code"].map(data.is_kr)], recent_days)))
        big_lab = " · ".join(f"{b} {x['chg']:+.1f}%" for b, x in _bs.items() if x and x.get("chg") is not None)
    except Exception:  # noqa: BLE001
        big_lab = ""
    now_lab = " · ".join(f"{n} {x['state']} {x['exp']}" for n, x in mn["idx"].items())
    if _hl is not None and _hl["adr"] == _hl["adr"]:
        now_lab += f" · ADR {_hl['adr']:.0f}"
    labels = {
        "now": (f"📍 지금 여긴 — {now_lab}", False),
        "big": ("🗺️ 큰 그림 — " + (big_lab or "AI · 비AI · 그외"), False),
        "main": (f"🛒 살 종목 · 판단 회로 — 결론: {decision}" + (f" · {action}" if action != decision else ""), True),
        "data": ("📊 근거 데이터 · 보유 → 매도 판단" + (f" — ⚠️ 처리할 보유 {urgent}개" if urgent else ""), bool(urgent)),
        "how": ("📘 사는 방법 · 원칙 출처", False),
    }
    for name, body in zip(parts[1::2], parts[2::2]):
        html_ = f'<div class="db">{body}</div>'
        if name == "foot":
            st.markdown(html_, unsafe_allow_html=True)
            continue
        lab, opened = labels.get(name, (name, False))
        with st.expander(lab, expanded=opened, key=f"db_sec_{name}"):
            st.markdown(html_, unsafe_allow_html=True)

    with st.expander("📖 스승님 국면별 플레이북 — 이런 장에선 이렇게"):
        tb = [{"단계": f"{v['em']} {v['title']}", "비중": v["size"], "매수": v["buy"], "보유·매도": v["hold"], "스승님": v["mentor"],
               "지금": "👉" if k == phase else ""} for k, v in ((k, scout.PLAYBOOK[k]) for k in scout.PHASE_ORDER)]
        st.dataframe(pd.DataFrame(tb), hide_index=True, width="stretch",
                     column_config={"매수": st.column_config.TextColumn(width="large"),
                                    "보유·매도": st.column_config.TextColumn(width="large"),
                                    "스승님": st.column_config.TextColumn(width="medium")})
        for n, v in phases.items():
            if v:
                st.caption(f"{n}: {v['em']} {v['title']} — {v['why']}")
        notes = scout.commentary(phase, ph_txt, market_ok, sig.get("d20"), cands, ia_secs, n_res, n_lead)
        st.markdown("**🧭 해설**\n" + "\n".join("- " + re.sub(r"</?b>", "**", x) for x in notes))
        st.caption(f"출처: {scout.MENTOR_SRC} · 정찰병 = 1유닛(계좌 6% 안팎)보다 작게, 약 {scout.SCOUT_WEIGHT:.0f}%. "
                   "견조주 = 지수 조정 바닥날 52주 고점에 가장 가까웠던 상위 20%. 효석 원칙(리스크관리 우선, 60일선 아래 본매매 휴식)이 항상 먼저예요.")


def _ia_sig(df: pd.DataFrame, histories: dict, quotes: dict) -> dict:
    """🔔 매수하세요 판정(인더스트리 액션 + 원칙 전부 통과) — 메인 매매 보드·알림이 같이 써요."""
    d = data.IA_DEFAULTS
    ss = st.session_state
    p = {"vol_mult": ss.get("ia_vol", d["vol_mult"]), "min_chg": ss.get("ia_chg", d["min_chg"]),
         "min_n": ss.get("ia_minn", d["min_n"]), "near_pct": ss.get("ia_near", d["near_pct"]),
         "dcr_min": ss.get("ia_dcr", d["dcr_min"]), "min_cap": ss.get("ia_cap", d["min_cap"]),
         "max_ext": ss.get("ia_ext", d["max_ext"])}
    return tab_memo("ia_buy", (tuple(sorted(p.items())), recent_days, min_count),
                    lambda: data.ia_buy_signals(df, histories, quotes, load_indexes(), p, recent_days, min_count))


def render_buy_alert(df: pd.DataFrame, histories: dict, quotes: dict):
    """🔔 매수하세요: 오늘 인더스트리 액션 섹터에서 매수 조건을 모두 통과 + 시장 60일선 위인 종목. 어느 탭에서든 보여요."""
    try:
        sig = _ia_sig(df, histories, quotes)
    except Exception as exc:  # noqa: BLE001 — 알림 계산이 실패해도 보드는 떠야 해요
        st.caption(f"매수 알림 계산 실패: {exc.__class__.__name__}")
        return
    if not sig["signals"]:
        return
    now = data.now_kst()
    close = now.weekday() < 5 and (now.hour, now.minute) >= (15, 0)
    title = "종가 매수하세요 — 2차" if close else "매수하세요 — 1차(장중)"
    items = []
    for x in sig["signals"][:8]:
        tag = " · ".join(t for t in (x["lead"], "⭐ 첫 돌파" if x["first"] else None,
                                     "돌파" if x["brk"] else f"저항 {x['to_res']:.1f}%") if t)
        items.append(f'<div class="ia-al-i"><a href="?chart={html.escape(x["code"])}" target="_self"><b>{html.escape(x["name"])}</b></a> '
                     f'{x["price"]:,.0f}원 <span style="color:{UP}">{x["chg"]:+.1f}%</span> · 거래량 {x["vx"]:.1f}배 · {html.escape(tag)}'
                     f'<small>{html.escape(x["group"])} · 손절 {x["stop"]:,.0f} · 3R {x["target"]:,.0f}</small></div>')
    more = len(sig["signals"]) - 8
    warn = ('<div class="ia-al-w">⚠️ 20일선 아래 종목이 절반 넘어요 — 정찰병 비중으로만</div>'
            if (sig["d20"] or 0) >= 60 else "")
    st.markdown(
        '<style>.ia-al{background:#FDECEC;border:1.5px solid #E8858B;border-radius:12px;padding:.75rem 1rem;margin:.2rem 0 .8rem}'
        '.ia-al h4{margin:0 0 .35rem;color:#C0262E;font-size:1.1rem;font-weight:800}'
        '.ia-al-i{font-size:.9rem;padding:.25rem 0;border-top:1px solid #F6CACD}.ia-al-i:first-of-type{border-top:none}'
        '.ia-al-i a{color:#16212B;text-decoration:none}.ia-al-i small{display:block;color:#7A5A5C;font-size:.74rem}'
        '.ia-al-w{font-size:.8rem;color:#B45309;margin-top:.3rem}.ia-al-f{font-size:.74rem;color:#7A5A5C;margin-top:.35rem}</style>'
        f'<div class="ia-al"><h4>🔔 {title} · {len(sig["signals"])}종목</h4>{"".join(items)}'
        + (f'<div class="ia-al-f">…외 {more}종목은 ‘섹터 동반’ 탭에서</div>' if more > 0 else "")
        + warn + '<div class="ia-al-f">인더스트리 액션 섹터 · 거래량 평소 1.5배↑ 장대양봉 · 저항 근처/돌파 · RS 70↑ · '
        '시장 60일선 위 모두 통과 · 아침·종가 나눠 사기 · 3R에서 1/3 익절 → 본절</div></div>', unsafe_allow_html=True)
    seen = st.session_state.setdefault("ia_toasted", set())
    for x in sig["signals"]:
        if x["code"] not in seen:
            seen.add(x["code"])
            st.toast(f"🔔 매수하세요: {x['name']} {x['chg']:+.1f}% · 거래량 {x['vx']:.1f}배", icon="🏭")


T126_CSS = """
<style>
.t126-rule { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.6rem; margin: 0.2rem 0 0.6rem; }
.t126-step { background: #FFFFFF; border: 1px solid #E3E8EB; border-radius: 12px; padding: 0.7rem 0.85rem; }
.t126-step .w { font-size: 1.6rem; font-weight: 900; color: #C0262E; line-height: 1; }
.t126-step .w small { font-size: 0.8rem; color: #7A8A94; font-weight: 700; margin-left: 0.3rem; }
.t126-step .t { font-weight: 800; font-size: 0.92rem; margin: 0.3rem 0 0.15rem; color: #16212B; }
.t126-step .d { font-size: 0.76rem; color: #51616C; line-height: 1.4; }
.t126-step .x { font-size: 0.72rem; color: #1F66C9; margin-top: 0.35rem; }
.t126-note { background: #FFF8E6; border: 1px solid #F3DFA8; border-radius: 10px; padding: 0.55rem 0.8rem; font-size: 0.82rem; color: #5C4A12; margin-bottom: 0.8rem; }
.t126-dots { display: inline-flex; gap: 3px; vertical-align: middle; }
.t126-dots i { display: inline-block; height: 9px; border-radius: 3px; background: #E3E8EB; }
.t126-dots i.on { background: #D6333B; } .t126-dots i.half { background: #F3B9BC; }
.t126-ev { display: inline-block; font-size: 0.72rem; font-weight: 800; padding: 0.12rem 0.5rem; border-radius: 6px; white-space: nowrap; }
.t126-ev.buy { background: #FCE4E5; color: #C0262E; } .t126-ev.sell { background: #E4EDFA; color: #1F66C9; }
.t126-ev.warn { background: #FFF1C9; color: #9A6A00; } .t126-ev.wait { background: #EEF1F3; color: #51616C; }
.t126-next { font-size: 0.74rem; color: #3E4C55; white-space: normal; max-width: 280px; line-height: 1.35; }
@media (max-width: 640px) { .t126-rule { grid-template-columns: 1fr; } }
</style>
"""

_T126_MEMO: dict = _memo_store().setdefault("t126", {})      # (속도) 새로고침해도 남는 기억


def _t126_dots(stage: int, exits) -> str:
    """1·2·6 진행 막대(폭도 1:2:6). 정리한 칸은 연하게."""
    on = {0: 0, 1: 1, 2: 2, 3: 2, 4: 3}.get(int(stage), 0)
    sold = len(exits or [])
    parts = []
    for k, w in enumerate((1, 2, 6)):
        cls = "on" if k < on else ""
        if stage == 4 and k < sold:
            cls = "half"
        parts.append(f'<i class="{cls}" style="width:{w * 7}px"></i>')
    return f'<span class="t126-dots">{"".join(parts)}</span>'


def _t126_next(r, p: dict) -> str:
    st_ = int(r["stage"])
    if st_ == 0:
        if r["os_now"]:
            return f"RSI {r['rsi']:.0f} — 과매도 중. <b>30 위로 다시 올라오는 날 1 매수</b> (30 아래에서 미리 사지 않기)"
        return "증거 없음 — 지켜보기"
    if st_ == 1:
        t = "MACD가 시그널 위로 올라오면(골든크로스) <b>+2</b>"
        return t + (" · <b>임박</b>(히스토그램 3일 연속 개선)" if r["near_gc"] else "")
    if st_ == 2:
        nc = r["near_cloud"]
        return ("구름대(천장) 돌파 기다리기" + ("" if nc is None else f" · 윗선까지 {nc:+.1f}%")
                + " — 돌파해도 바로 6 넣지 않기")
    if st_ == 3:
        return "구름대까지 다시 내려와도 무너지지 않고 <b>버티다 위로 돌면 +6</b> (구름 아래로 마감하면 가짜 돌파)"
    done = set(r["exits"] or [])
    todo = [t for k, t in (("s1", "MACD 데드크로스 → 1 정리"), ("s2", f"RSI {p['rsi_weak']:.0f} 아래 → 2 정리")) if k not in done]
    return "보유 9 — " + " · ".join(todo + ["구름대 아래 마감 → 남은 6 정리"])


def _t126_ev_html(r) -> str:
    k = r["ev_kind"]
    if not isinstance(k, str) or pd.isna(r["ev_ago"]):
        return '<span class="t126-ev wait">-</span>'
    cls = {"buy1": "buy", "buy2": "buy", "buy6": "buy", "sell1": "sell", "sell2": "sell", "sell6": "sell",
           "fail": "sell", "fake": "warn", "break": "warn"}.get(k, "wait")
    short = {"buy1": "1 매수", "buy2": "+2 추가", "buy6": "+6 추가", "sell1": "1 정리", "sell2": "2 정리",
             "sell6": "6 정리", "fail": "손절", "fake": "가짜 돌파", "break": "구름 돌파"}.get(k, k)
    ago = r["ev_ago"]
    when = "오늘" if ago == 0 else f"{int(ago)}일 전"
    return f'<span class="t126-ev {cls}">{short}</span><small>{when} · {r["ev_date"]:%m/%d}</small>'


def _t126_table(res: pd.DataFrame, p: dict, equity: float):
    w_of = {"buy1": 1, "buy2": 2, "buy6": 6}
    rows = []
    for _, r in res.iterrows():
        stg = int(r["stage"])
        # 이번에 넣을 비중: 오늘 매수 신호면 그 비중, 아니면 다음 단계 비중
        w = w_of.get(r["ev_kind"]) if r["ev_ago"] == 0 and isinstance(r["ev_kind"], str) and r["ev_kind"] in w_of else {0: 1, 1: 2, 2: 6, 3: 6}.get(stg)
        stop = r["stop"] if r["stop"] == r["stop"] else None
        if stg == 0 and r["os_now"]:
            stop = None
        sz = t126_size_safe(equity, r["price"], stop, p["risk_pct"], w or 0)
        amt = (f'<b class="px">{sz["amount"] / 1e4:,.0f}만</b><small>{sz["shares"]:,}주 · {w}/9</small>'
               if sz.get("amount") and w else (f'<b>{w}/9</b><small>계좌 금액 넣으면 계산</small>' if w else "-"))
        rsi_t = "-" if r["rsi"] is None or r["rsi"] != r["rsi"] else format(r["rsi"], ".0f")
        nc = r["near_cloud"]
        nc_t = "-" if nc is None or nc != nc else (format(nc, "+.1f") + "%" if nc > 0 else "위")
        stop_t = "-" if stop is None else format(stop, ",.0f")
        sp_t = "" if not sz.get("stop_pct") else "-" + format(sz["stop_pct"], ".1f") + "%"
        code_e, name_e, grp_e = html.escape(str(r["code"])), html.escape(str(r["name"])), html.escape(str(r["group"]))
        rows.append(
            f'<tr><td class="l nm"><a href="?chart={code_e}" target="_self">{name_e}</a>'
            f'<small>{code_e} · {grp_e}</small></td>'
            f'<td class="c">{_t126_dots(stg, r["exits"])}<small>{T126_STAGE_TXT.get(stg, "")}</small></td>'
            f'<td>{_t126_ev_html(r)}</td>'
            f'<td><b class="px">{r["price"]:,.0f}</b><small>{_chg_html(r["change"])}</small></td>'
            f'<td><b>{rsi_t}</b><small>RSI</small></td>'
            f'<td class="hide-m"><b>{nc_t}</b><small>구름 윗선</small></td>'
            f'<td><b class="px">{stop_t}</b><small>{sp_t}</small></td>'
            f'<td>{amt}</td>'
            f'<td class="l hide-m"><div class="t126-next">{_t126_next(r, p)}</div></td></tr>')
    head = ('<tr><th class="l">종목</th><th class="c">1·2·6</th><th>최근 신호</th><th>현재가</th><th>RSI</th>'
            '<th class="hide-m">구름까지</th><th>손절 기준</th><th>이번 금액</th><th class="l hide-m">다음 할 일</th></tr>')
    st.markdown(f'<div class="nh-tbl-wrap"><table class="nh-tbl">{head}{"".join(rows)}</table></div>', unsafe_allow_html=True)


T126_STAGE_TXT = {0: "과매도 대기", 1: "1 보유", 2: "3 보유", 3: "3 보유 · 눌림 대기", 4: "9 보유"}


def t126_size_safe(equity, price, stop, risk_pct, weight) -> dict:
    try:
        return data.t126_size(equity or None, float(price) if price == price else None, stop, risk_pct, weight)
    except (TypeError, ValueError):
        return {}


def _t126_chart(ind: pd.DataFrame, events: list, name: str):
    """위: 캔들 + 일목 구름대 + 1·2·6 표시 / 가운데: RSI(30) / 아래: MACD·시그널."""
    h = ind.tail(160).copy()
    x = alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", labelAngle=0, grid=False))
    base = alt.Chart(h).encode(x=x)
    color = alt.condition("datum.close >= datum.open", alt.value(UP), alt.value(DOWN))
    cloud = base.mark_area(opacity=0.22, color="#8E9AA6").encode(y=alt.Y("cloud_bot:Q", title=None, scale=alt.Scale(zero=False)),
                                                                  y2="cloud_top:Q")
    wick = base.mark_rule().encode(y="low:Q", y2="high:Q", color=color)
    body = base.mark_bar(width=2.6).encode(y="open:Q", y2="close:Q", color=color,
                                           tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), alt.Tooltip("close:Q", format=",.0f"),
                                                    alt.Tooltip("rsi:Q", format=".0f")])
    lines = alt.Chart(h.melt("date", value_vars=["tenkan", "kijun"], var_name="선", value_name="v").dropna()).mark_line(
        strokeWidth=1).encode(x="date:T", y="v:Q", color=alt.Color("선:N", scale=alt.Scale(domain=["tenkan", "kijun"],
                              range=["#F29A18", "#8E5CC4"]), legend=alt.Legend(orient="top", title=None,
                              labelExpr="datum.label == 'tenkan' ? '전환선' : '기준선'")))
    ev = pd.DataFrame([{"date": pd.Timestamp(e["date"]), "price": e["price"], "lab": {"buy1": "1", "buy2": "+2", "buy6": "+6",
                        "sell1": "-1", "sell2": "-2", "sell6": "-6", "fail": "손절", "fake": "가짜", "break": "돌파"}.get(e["kind"], ""),
                        "buy": e["kind"].startswith("buy"), "label": e["label"]}
                       for e in events if pd.Timestamp(e["date"]) >= h["date"].iloc[0]])
    layers = [cloud, wick, body, lines]
    if not ev.empty:
        pts = alt.Chart(ev).mark_text(fontSize=12, fontWeight="bold", dy=-14).encode(
            x="date:T", y="price:Q", text="lab:N",
            color=alt.condition("datum.buy", alt.value("#C0262E"), alt.value("#1F66C9")), tooltip=["label:N"])
        tri = alt.Chart(ev).mark_point(shape="triangle-up", filled=True, size=60).encode(
            x="date:T", y="price:Q", color=alt.condition("datum.buy", alt.value("#C0262E"), alt.value("#1F66C9")))
        layers += [tri, pts]
    top = alt.layer(*layers).properties(height=280, width="container", title=name)
    rsi = alt.layer(
        base.mark_line(color="#3B5BDB", strokeWidth=1.4).encode(y=alt.Y("rsi:Q", title="RSI", scale=alt.Scale(domain=[0, 100]))),
        alt.Chart(pd.DataFrame({"y": [30, 50, 70]})).mark_rule(strokeDash=[4, 3], color="#B0BCC4").encode(y="y:Q"),
    ).properties(height=90, width="container")
    h["hist"] = h["macd"] - h["signal"]
    macd = alt.layer(
        base.mark_bar(width=2.4).encode(y=alt.Y("hist:Q", title="MACD"),
                                        color=alt.condition("datum.hist >= 0", alt.value("#F3B9BC"), alt.value("#C9DAF2"))),
        base.mark_line(color="#16212B", strokeWidth=1.2).encode(y="macd:Q"),
        base.mark_line(color="#F29A18", strokeWidth=1.2).encode(y="signal:Q"),
    ).properties(height=100, width="container")
    st.altair_chart(top)
    st.altair_chart(rsi)
    st.altair_chart(macd)


T126_SIM_STARTS = {"올해 첫 거래일(1/2)": (1, 2), "4월 1일": (4, 1), "7월 1일": (7, 1), "직접 고르기": None}
_T126_SIM_MEMO: dict = _memo_store().setdefault("t126_sim", {})      # (속도) 새로고침해도 남는 기억


def _t126_sim_opts() -> dict:
    """모의 계좌 설정(화면 아래 설정 칸과 같은 값). 타일도 같은 값으로 계산해요."""
    ss, y = st.session_state, data.now_kst().year
    pick = ss.get("t126s_start", "올해 첫 거래일(1/2)")
    md = T126_SIM_STARTS.get(pick)
    start = date(y, *md) if md else ss.get("t126s_date", date(y, 1, 2))
    return {"start": start, "seed": int(ss.get("t126s_seed", 10_000_000)), "risk": float(ss.get("t126s_risk", 1.5)),
            "max_pos": int(ss.get("t126s_max", 8)), "narr_only": bool(ss.get("t126s_narr", True))}


def _t126_sim_run(df, histories, quotes, p, fins_all):
    """원칙(1:2:6 순서·위험 한도) + 펀더멘털(영업이익 증가) + 내러티브(공부 자료·리포트 종목)로 스스로 매매한 결과."""
    if not fins_all:
        return None, "실적(영업이익) 자료를 받는 중이에요. 펀더멘털을 확인한 종목만 사기 때문에 잠시 뒤 계좌가 계산돼요."
    o = _t126_sim_opts()
    story = {x["code"]: x for x in STOCKS}
    meta = {}
    for code in df.loc[df["code"].map(data.is_kr), "code"].unique():
        if o["narr_only"] and code not in story:
            continue
        g = data.op_growth(fins_all.get(code))
        if g.get("op_up") is not True:
            continue
        x = story.get(code) or {}
        narr = " · ".join(t for t in [x.get("group"), x.get("desc")] if t) or "공부 자료 밖 종목"
        meta[code] = {"op_txt": g["op_txt"], "op_g": g.get("op_g"), "narr": narr}
    if not meta:
        return None, "조건(영업이익 증가 + 공부 자료 종목)을 통과한 종목이 아직 없어요."
    now = data.now_kst()
    key = (now.date(), now.hour * 12 + now.minute // 5, len(histories), len(meta), tuple(sorted(o.items())),
           p["retest_tol"], p["rsi_weak"])
    kospi = (load_indexes().get("KOSPI") or (None,))[0]
    stable = (tuple(sorted(o.items())), p["retest_tol"], p["rsi_weak"])
    res, _old = bg_sim(_T126_SIM_MEMO, key, stable,
                       lambda: data.t126_sim(df, histories, quotes, o["start"], meta, kospi, p,
                                             {"seed": o["seed"], "risk_pct": o["risk"], "max_pos": o["max_pos"]}),
                       "1천만 원 모의 계좌를 시작일부터 하루씩 매매해 보는 중…")
    return (res, None) if res.get("ok") else (None, "시작일 이후 일봉이 부족해요.")


def _t126_sim_view(sim: dict | None, msg: str | None):
    o = _t126_sim_opts()
    with st.expander("⚙️ 모의 계좌 설정", expanded=False):
        c1, c2, c3, c4, c5 = st.columns(5)
        pick = c1.selectbox("시작일", list(T126_SIM_STARTS), key="t126s_start")
        if T126_SIM_STARTS[pick] is None:
            c1.date_input("직접 고른 시작일", value=o["start"], min_value=date(data.now_kst().year - 1, 1, 2),
                          max_value=data.now_kst().date(), key="t126s_date")
        c2.number_input("시드(원)", 1_000_000, 1_000_000_000, 10_000_000, 1_000_000, key="t126s_seed")
        c3.number_input("1회 위험(계좌 %)", 0.5, 3.0, 1.5, 0.5, key="t126s_risk", help="내 원칙 1.5% (영상 예시는 2%)")
        c4.number_input("동시 보유 최대", 3, 15, 8, 1, key="t126s_max", help="내 원칙 최대 8종목")
        c5.toggle("공부 자료·리포트 종목만", value=True, key="t126s_narr",
                  help="끄면 영업이익이 늘어난 종목이면 시장 전체에서 골라요(내러티브 조건 해제).")
    if not sim:
        st.info(msg or "계산할 수 있는 종목이 없어요.")
        return
    if sim.get("_calc_at"):
        st.caption(f"🕒 {sim['_calc_at']} 기준 실제 일봉·시세로 계산 · 새 계산은 뒤에서 해서 다음에 열 때 바뀌어요(5분마다)")
    seed = sim["seed"]
    col = UP if sim["pnl"] > 0 else DOWN if sim["pnl"] < 0 else "#26343E"
    kr = sim.get("kospi_ret")
    k = st.columns(4)
    k[0].markdown(f'<div class="pf-k">평가금액</div><div class="pf-v">{sim["equity"]:,.0f}원</div>'
                  f'<div class="pf-s">시드 <b>{seed:,.0f}원</b> · {sim["start"]:%Y.%m.%d}부터</div>', unsafe_allow_html=True)
    k[1].markdown(f'<div class="pf-k">수익금 · 수익률</div><div class="pf-v" style="color:{col}">{sim["pnl"]:+,.0f}원</div>'
                  f'<div class="pf-s">수익률 <b style="color:{col}">{sim["ret"]:+.2f}%</b>'
                  + (f' · 같은 기간 코스피 <b>{kr:+.2f}%</b>' if kr is not None else "") + "</div>", unsafe_allow_html=True)
    stock_v = sim["equity"] - sim["cash"]
    k[2].markdown(f'<div class="pf-k">계좌 구성</div><div class="pf-v">{stock_v / sim["equity"] * 100:.0f}% 주식</div>'
                  f'<div class="pf-s">주식 <b>{stock_v:,.0f}원</b> · 현금 <b>{sim["cash"]:,.0f}원</b></div>', unsafe_allow_html=True)
    wr = f'{sim["wins"] / sim["closed"] * 100:.0f}%' if sim["closed"] else "-"
    k[3].markdown(f'<div class="pf-k">실현손익 · 승률</div><div class="pf-v">{sim["realized"]:+,.0f}원</div>'
                  f'<div class="pf-s">끝난 매매 <b>{sim["closed"]}건</b> · 승률 <b>{wr}</b> · 최대 낙폭 <b>{sim["mdd"]:.1f}%</b></div>',
                  unsafe_allow_html=True)

    a, b = st.columns([3, 2])
    with a:
        st.markdown("**계좌 흐름**")
        cv = sim["curve"]
        long = [cv.assign(구분="모의 계좌", 값=cv["equity"])]
        if "kospi" in cv:
            long.append(cv.assign(구분="코스피(같은 돈)", 값=cv["kospi"]))
        long = pd.concat(long).rename(columns={"date": "날짜"})
        ch = (alt.Chart(long).mark_line(interpolate="monotone").encode(
            x=alt.X("날짜:T", title=None, axis=alt.Axis(format="%m.%d", labelAngle=0, grid=False)),
            y=alt.Y("값:Q", title="원", scale=alt.Scale(zero=False), axis=alt.Axis(format="~s")),
            color=alt.Color("구분:N", scale=alt.Scale(domain=["모의 계좌", "코스피(같은 돈)"], range=["#5B47F5", "#B9B4D8"]),
                            legend=alt.Legend(orient="top", title=None)),
            tooltip=[alt.Tooltip("날짜:T", format="%Y-%m-%d"), "구분:N", alt.Tooltip("값:Q", format=",.0f")])
            .properties(height=280, width="container"))
        st.altair_chart(ch)
    with b:
        st.markdown("**지금 계좌 구성**")
        parts = [(x["name"], x["value"]) for x in sim["hold"]] + ([("현금", sim["cash"])] if sim["cash"] > 0 else [])
        pdf = pd.DataFrame(parts, columns=["종목", "금액"])
        pdf["비중"] = pdf["금액"] / pdf["금액"].sum() * 100
        pie = (alt.Chart(pdf).mark_arc(innerRadius=55, outerRadius=100).encode(
            theta="금액:Q", color=alt.Color("종목:N", sort=list(pdf["종목"]), legend=alt.Legend(orient="bottom", title=None, columns=2)),
            tooltip=["종목:N", alt.Tooltip("금액:Q", format=",.0f"), alt.Tooltip("비중:Q", format=".1f")])
            .properties(height=300, width="container"))
        st.altair_chart(pie)

    t1, t2 = st.tabs([f"보유 종목 {len(sim['hold'])}", f"매매 일지 {len(sim['trades'])}"])
    with t1:
        if sim["hold"]:
            stage = {1: "1 (탐색)", 3: "3 (MACD 확인)", 9: "9 (구름대 확인)"}
            tb = pd.DataFrame([{
                "종목": f"{x['name']} · {x['code']}", "단계": stage.get(x["units"], str(x["units"])), "수량": x["qty"],
                "평단": x["avg"], "현재가": x["price"], "평가금액": x["value"], "비중": x["value"] / sim["equity"] * 100,
                "수익률": x["ret"], "평가손익": x["pnl"], "편입": f"{x['opened']:%m/%d}",
                "펀더멘털": x.get("op_txt", ""), "내러티브": x.get("narr", "")} for x in sim["hold"]])
            sty = tb.style.format({"수량": "{:,.0f}", "평단": "{:,.0f}", "현재가": "{:,.0f}", "평가금액": "{:,.0f}",
                                   "비중": "{:.1f}%", "수익률": "{:+.2f}%", "평가손익": "{:+,.0f}"}) \
                .map(lambda v: f"color:{UP if v > 0 else DOWN if v < 0 else '#26343E'}", subset=["수익률", "평가손익"])
            st.dataframe(sty, hide_index=True, width="stretch")
        else:
            st.caption("지금은 들고 있는 종목 없이 전부 현금이에요 — 1:2:6 신호와 조건이 같이 맞는 종목을 기다리는 중.")
    with t2:
        if sim["trades"]:
            tr = pd.DataFrame([{"날짜": f"{x['date']:%Y-%m-%d}", "종목": x["name"], "구분": x["side"], "이유": x["why"],
                                "가격": x["price"], "수량": x["qty"], "금액": x["amount"], "실현손익": x["pnl"]}
                               for x in sim["trades"]])
            sty = tr.style.format({"가격": "{:,.0f}", "수량": "{:,.0f}", "금액": "{:,.0f}",
                                   "실현손익": lambda v: "" if v is None or pd.isna(v) else f"{v:+,.0f}"}) \
                .map(lambda v: "" if v is None or pd.isna(v) else f"color:{UP if v > 0 else DOWN if v < 0 else '#26343E'}",
                     subset=["실현손익"]) \
                .map(lambda v: f"color:{UP if v == '매수' else DOWN}", subset=["구분"])
            st.dataframe(sty, hide_index=True, width="stretch", height=380)
        else:
            st.caption("아직 매매가 없어요.")
    st.caption(
        f"🤖 스스로 매매하는 규칙 — **원칙**: 1 → +2 → +6 순서로만 늘리고 가격이 내렸다고 더 사지 않음 · 1회 위험 계좌의 {o['risk']:.1f}% "
        f"(손절 = 과매도 저점) · 한 종목 최대 19% · 동시 보유 최대 {o['max_pos']}종목 · 정리도 1:2:6, 과매도 저점 깨지면 전부 손절. "
        "**펀더멘털**: 올해 영업이익이 작년보다 늘어난 종목만. **내러티브**: 공부 자료·리포트에 투자 이야기가 있는 종목만, 같은 날 신호가 겹치면 "
        f"영업이익 증가율·시총 큰 순. 시총 3,000억 이상 · 신호 날 종가 체결 · 수수료 0.015%·거래세 0.20% 반영 · 조건 통과 {sim['universe']}종목에서 골라요.\n\n"
        "⚠️ 영업이익·공부 자료는 '지금' 기준이라 과거 그날엔 몰랐던 정보가 섞여 있어요(실제보다 좋게 나올 수 있음). 오늘 신호는 장중이면 종가에 바뀔 수 있어요. "
        "모의 결과이고 매수 권유가 아니에요.")


def render_126(df: pd.DataFrame, histories: dict, quotes: dict, fins_all=None):
    st.markdown(NHC_CSS + T126_CSS, unsafe_allow_html=True)
    st.markdown('<div class="nh-head"><b>⚖️ 1:2:6 매매</b><span>후지모토 시게루 방식 — 가격이 아니라 증거가 쌓일 때 비중을 늘린다</span></div>',
                unsafe_allow_html=True)
    st.markdown(
        '<div class="t126-rule">'
        '<div class="t126-step"><div class="w">1<small>탐색전</small></div><div class="t">RSI 30 아래 → 다시 30 위</div>'
        '<div class="d">30 아래로 내려간 순간이 아니라, 내려갔다가 <b>다시 올라오는 순간</b>. 매도세가 처음 약해진 자리.</div>'
        '<div class="x">정리 1 · MACD 데드크로스(경고등 하나)</div></div>'
        '<div class="t126-step"><div class="w">+2<small>누적 3</small></div><div class="t">MACD 골든크로스</div>'
        '<div class="d">MACD선이 시그널선을 아래→위로. 처음보다 가격이 올라 있어도 <b>맞을 확률이 높아졌으니</b> 더 산다.</div>'
        '<div class="x">정리 2 · RSI까지 약해짐</div></div>'
        '<div class="t126-step"><div class="w">+6<small>누적 9</small></div><div class="t">구름대 돌파 → 눌림에서 버팀</div>'
        '<div class="d">돌파만으로는 안 넣음(가짜 돌파 많음). 다시 구름대까지 와도 <b>천장이 바닥이 되어 받치고</b> 위로 돌 때.</div>'
        '<div class="x">정리 6 · 구름대 아래로 무너짐(구조 깨짐)</div></div></div>'
        '<div class="t126-note">⚠️ 가격이 떨어져서 더 사면 1:2:6이 아니라 <b>물타기</b>예요. 새 증거가 생겼을 때만 더 넣기 · '
        '"얼마 벌까"보다 <b>"틀리면 얼마 잃나"</b>를 먼저 — 손실 한도 안에서 금액을 정해요.</div>', unsafe_allow_html=True)

    d = data.T126_DEFAULTS
    with st.expander("⚙️ 계좌 · 기준"):
        c1, c2, c3, c4 = st.columns(4)
        equity = c1.number_input("계좌 평가금액(원)", 0, 10_000_000_000, 0, step=1_000_000, key="t126_eq",
                                 help="저장되지 않아요. 넣으면 단계별 금액·수량을 계산해요.")
        risk = c2.number_input("한 번 거래 최대 손실(계좌 %)", 0.5, 5.0, float(d["risk_pct"]), 0.5, key="t126_risk",
                               help="영상 예시는 2% (1천만 원이면 20만 원). 내 원칙은 1.5%.")
        mincap = c3.number_input("최소 시가총액(억원)", 0, 100000, 3000, 500, key="t126_cap")
        tol = c4.number_input("구름대 눌림 인정(윗선 + %)", 0.0, 10.0, float(d["retest_tol"]), 0.5, key="t126_tol")
        c5, c6, c7 = st.columns(3)
        weak = c5.number_input("RSI '약해짐' 기준(정리 2)", 30.0, 70.0, float(d["rsi_weak"]), 5.0, key="t126_weak",
                               help="영상은 'RSI까지 약해지면'이라고만 해서 50 아래로 내려오는 것을 기본으로 잡았어요.")
        only_op = c6.toggle("올해 영업이익 늘어난 종목만", value=False, key="t126_op",
                            help="바닥에서 잡는 매매라 펀더멘털 확인용. 실적 자료를 다 받은 뒤부터 걸러져요.")
        st.caption("RSI 14일 · MACD 12/26/9 · 일목 9/26/52(구름대 26일 앞으로) — 영상과 같은 기본값. 손절 기준: 1·2단계는 과매도 구간 최저가, "
                   "6 이후는 구름대 아랫선. 금액 = 계좌 × 손실% ÷ 손절까지 거리 → 그 금액을 1:2:6으로 나눠요.")
    p = {**d, "risk_pct": float(risk), "retest_tol": float(tol), "rsi_weak": float(weak)}

    now = data.now_kst()
    key = (now.date(), now.hour * 12 + now.minute // 5, len(histories), p["retest_tol"], p["rsi_weak"])
    # ⚡ 5분마다 새로 계산하되, 새 계산은 뒤에서 하고 그동안은 바로 전(5분 안쪽) 실제 계산을 보여줘요
    res, _old = bg_sim(_T126_MEMO, key, (p["retest_tol"], p["rsi_weak"]),
                       lambda: data.t126_screen(df, histories, quotes, p), "RSI · MACD · 일목 계산 중…")
    if res.empty:
        st.info("일봉이 아직 부족해요. 잠시 뒤 다시 볼게요.")
        return
    res = res[pd.to_numeric(res["cap_krw"], errors="coerce").fillna(0) >= mincap * 1e8]
    if only_op and fins_all:
        ok = {c for c in res["code"] if data.op_growth(fins_all.get(c)).get("op_up") is True}
        res = res[res["code"].isin(ok)]

    today_ev = res[(res["ev_ago"] == 0) & res["ev_kind"].notna() & (res["ev_kind"] != "break")]
    prog = res[res["stage"].between(1, 4)]
    cand = res[((res["stage"] == 0) & res["os_now"]) | ((res["stage"] == 1) & res["near_gc"])
               | ((res["stage"] == 3))]
    tiles = [
        _tile(True if len(today_ev) else None, "🔔 오늘 신호", f"{len(today_ev)}"),
        _tile(None, "진행 중 1 · 3 · 눌림 · 9",
              " · ".join(str(int((res["stage"] == s).sum())) for s in (1, 2, 3, 4))),
        _tile(None, "과매도 대기(RSI<30)", f"{int(((res['stage'] == 0) & res['os_now']).sum())}"),
        _tile(None, "+2 임박 · +6 대기", f"{int(((res['stage'] == 1) & res['near_gc']).sum())} · {int((res['stage'] == 3).sum())}"),
    ]
    sim, sim_msg = _t126_sim_run(df, histories, quotes, p, fins_all)
    if sim and sim.get("ok"):
        tiles.insert(0, _tile(sim["pnl"] > 0 if sim["pnl"] else None, "🤖 1천만원 모의 계좌",
                              f"{sim['equity']:,.0f}원 · {sim['ret']:+.2f}%"))
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)

    view = st.segmented_control("보기", ["🤖 모의 계좌", "🔔 오늘 신호", "📈 진행 중", "👀 후보"], default="🔔 오늘 신호",
                                key="t126_view", label_visibility="collapsed") or "🔔 오늘 신호"
    if view == "🤖 모의 계좌":
        _t126_sim_view(sim, sim_msg)
        show, empty, cap = pd.DataFrame(), None, ""
    elif view == "🔔 오늘 신호":
        show = today_ev.copy()
        order = {"buy6": 0, "buy2": 1, "buy1": 2, "sell6": 3, "sell2": 4, "sell1": 5, "fail": 6, "fake": 7}
        show = show.assign(_o=show["ev_kind"].map(order)).sort_values(["_o", "cap_krw"], ascending=[True, False])
        empty = "오늘 새로 나온 1·2·6 매수/정리 신호가 없어요. '진행 중'·'후보'를 보세요."
        cap = "오늘 봉 기준(장중이면 지금 값이라 종가에 바뀔 수 있어요) · 매수 신호는 그 단계 비중만큼만 · 정리 신호는 그 비중만큼만 팔기"
    elif view == "📈 진행 중":
        show = prog.sort_values(["stage", "ev_ago"], ascending=[False, True])
        empty = "지금 1:2:6을 진행 중인 종목이 없어요."
        cap = "단계는 반드시 1 → 2 → 6 순서. 1·2단계 중 과매도 저점 아래로 마감하면 손절(판단이 틀림)로 처음부터 다시."
    else:
        show = cand.assign(_o=cand["stage"].map({3: 0, 1: 1, 0: 2})).sort_values(["_o", "cap_krw"], ascending=[True, False])
        empty = "후보가 없어요. 시가총액 기준을 낮춰 보세요."
        cap = ("후보 = ① RSI 30 아래(다시 올라오면 1) ② 1 보유 중 MACD 골든크로스 임박(+2) ③ 구름대 돌파 뒤 눌림 확인 대기(+6). "
               "30 아래에서 미리 사거나, 내렸다고 더 사지 않기")
    if show.empty:
        if empty:
            st.caption(empty)
    else:
        _t126_table(show.head(80), p, float(equity or 0))
        st.caption(cap)
        labels = {r.code: f"{r.name} ({r.code}) · {T126_STAGE_TXT.get(int(r.stage), '')}" for r in show.head(80).itertuples()}
        code = st.selectbox("차트로 보기 (구름대 · RSI · MACD와 1·2·6 표시)", list(labels), format_func=labels.get, key="t126_chart")
        hist = (histories.get(code) or (None, data.empty_frame(), None))[1]
        if hist is not None and not hist.empty:
            ind = data.t126_indicators(hist, quotes.get(code), data.now_kst().date(), p)
            ev = show.loc[show["code"] == code, "events"].iloc[0]
            _t126_chart(ind, ev, labels[code])
            with st.expander("이 종목 신호 기록"):
                st.markdown("\n".join(f"- {e['date']:%m/%d} · {e['label']} · {e['price']:,.0f}원" for e in ev) or "기록 없음")
    with st.expander("ℹ️ 1:2:6 매매란 (영상 요약)"):
        st.markdown(
            "- 후지모토 시게루는 버블 때 100억까지 불렸다가 20억으로 줄었고, 그 뒤 **돈을 넣는 순서**만 바꿔 220억 이상으로 다시 키웠어요. "
            "시장이 벌어 준 돈을 실력으로 착각한 게 실패 원인이었고, 그래서 '처음부터 크게'가 아니라 **시장이 확인해 줄 때마다** 늘리는 방식으로 바꿨어요.\n"
            "- **1 → +2 → +6**: RSI 30 재돌파(탐색) → MACD 골든크로스 → 구름대 돌파 후 눌림에서 버티고 다시 상승. 증거가 하나씩 늘 때마다 비중도 늘려요.\n"
            "- **정리도 1:2:6**: MACD 데드크로스에 1 → RSI까지 약해지면 2 → 구름대 아래로 무너지면 남은 6. 한 번에 다 사고 다 팔지 않아요.\n"
            "- **흔한 실수**: 1만 샀는데 바로 크게 오르면 '처음부터 크게 살걸' → 다음엔 RSI 하나만 보고 크게 들어갔다가 틀려서 큰 손실. "
            "1을 샀는데 내리면 '더 사면 평단 낮아지는데' → MACD·일목 확인 전에 넣으면 그냥 물타기.\n"
            "- **금액**: 먼저 '틀리면 얼마 잃나'를 정해요. 1천만 원 · 손실 2%(20만 원) · 손절까지 4%면 이번 거래는 최대 500만 원 → 1:2:6으로 나눠 넣기.\n"
            "- 지표(RSI·MACD·일목)는 바꿀 수 있어도 **순서**(작게 → 확인되면 늘리기 → 이유가 사라지면 줄이기)가 핵심이에요.")


_QUOTES: dict = {}
VIEW_CODES: dict = {"kr": (), "all": (), "heavy": ()}
_GC = _memo_store().setdefault("gc", {"n": 0, "mb": 0.0})   # 새로고침해도 세는 수가 이어지게


MEM_CODE_TAG = "10/23-a"
_STORE_ROOTS[:] = [lambda: _hist_store()["data"], lambda: _monthly_store()["items"], lambda: _bg_store()["items"],
                   lambda: getattr(data, "_trend_cache", {}), lambda: getattr(data, "_fin_cache", {}),
                   lambda: getattr(data, "_metrics_memo", {}), lambda: _memo_store()]
_PHASE: dict = data.__dict__.setdefault("_PHASE_MEM", {})   # (원인 찾기) 마지막 새로고침의 단계별 메모리 {단계: (전, 후)}


def _ph(name: str, t0: float):
    _PHASE[name] = (t0, rss_mb())
    return rss_mb()


def _nxt_hours(now=None) -> bool:
    """넥스트레이드 프리(08:00~08:50)·애프터(15:30~20:00) 시간 — KRX 시세가 멈춰 있는 동안."""
    now = now or data.now_kst()
    t = now.time()
    return now.weekday() < 5 and (dtime(8, 0) <= t < dtime(8, 50) or dtime(15, 30) < t <= dtime(20, 0))


def _nxt_live_highs(df: pd.DataFrame, quotes: dict) -> pd.DataFrame:
    """(실시간 신고가) 넥장 시간엔 KRX 시세가 멈춰서 애프터·프리에서 52주 고가를 넘어도 보드에 안 떴어요(🏁 탭만 넥장 반영).
    52주 고가 5% 안 국내 종목만 넥장 시세를 받아, 넥장이 더 최근이면 현재가·52주 고가·신고가 경과일을 고쳐요."""
    if df.empty or not _nxt_hours() or "to_high" not in df:
        return df
    near = df[df["code"].map(data.is_kr) & (pd.to_numeric(df["to_high"], errors="coerce") <= 5)]
    codes = tuple(sorted(near["code"].unique()))[:400]
    if not codes:
        return df
    try:
        nxt, _ = load_nxt_quotes(codes)
    except Exception:  # noqa: BLE001
        return df
    today = data.now_kst().date()
    df = df.copy()
    hit = 0
    for i in near.index:
        c = df.at[i, "code"]
        live, src, nhi = data._live_price(quotes.get(c), nxt.get(c), today)
        if not live or src == "KRX":
            continue
        hi52 = float(df.at[i, "high52"] or 0)
        top = max(float(nhi or 0), float(live))
        df.at[i, "price"] = float(live)
        prev = df.at[i, "prev"] if "prev" in df else None
        if prev:
            df.at[i, "change"] = (float(live) / float(prev) - 1) * 100
        if top > hi52:
            df.at[i, "high52"] = top
            df.at[i, "days_since_high"] = 0
            hi52 = top
            hit += 1
        df.at[i, "gap"] = (float(live) / hi52 - 1) * 100
        df.at[i, "to_high"] = (hi52 / float(live) - 1) * 100
        if "source" in df:
            df.at[i, "source"] = src
    NXT_LIVE["hits"], NXT_LIVE["checked"], NXT_LIVE["t"] = hit, len(codes), data.now_kst()
    return df


NXT_LIVE: dict = {}


def _mkt_status_txt() -> str:
    """상태 줄에 붙이는 시장 국면(🚦 탭과 같은 계산)."""
    try:
        sig = market_signals()
        return " · 🚦 " + " · ".join(f"{n} {m['em']} {m['state_txt']}" + (f" D{m['day']}" if m["state"] == "rally" else "")
                                    for n, m in sig.items() if m)
    except Exception:  # noqa: BLE001
        return ""


# ─────────────────────────── 💵 현금창출 기업 ───────────────────────────
@st.cache_data(show_spinner=False, max_entries=2)
def _cf_metrics(mtime: float) -> tuple[list[dict], str | None, str]:
    """cashflow_screen.json(분기마다 GitHub Actions가 갱신) → 종목별 지표. 파일이 바뀔 때만 다시 계산."""
    raw = cashflow.load()
    out = []
    for code, rec in (raw.get("items") or {}).items():
        try:
            m = cashflow.metrics(code, rec)
        except Exception:  # noqa: BLE001
            m = None
        if m:
            out.append(m)
    return out, raw.get("updated"), raw.get("source") or cashflow.SRC


def _cf_eok(v):
    return "-" if v is None or v != v else f"{v:,.0f}"


def render_cashflow(df: pd.DataFrame):
    _sec_h("💵 현금창출 기업", "적게 투자하면서도 성장하고, 번 이익이 꾸준히 현금(FCF)으로 쌓이는 기업 — 고유가·고금리 장기화 대비")
    try:
        mtime = os.path.getmtime(cashflow.OUT_FILE)
    except OSError:
        mtime = 0.0
    mets, updated, src = _cf_metrics(mtime)
    if not mets:
        st.info("아직 재무 자료 파일(cashflow_screen.json)이 없어요. GitHub → Actions → '💵 현금창출 기업 재무 갱신' → Run workflow 를 "
                "한 번 누르면 10분쯤 뒤에 채워져요(그 뒤로는 매달 6·21일 자동).")
        return

    with st.expander("⚙️ 기준 바꾸기", expanded=False):
        c1, c2, c3, c4, c5 = st.columns(5)
        th = {
            "cagr": c1.number_input("매출 연평균 성장 ≥ (%)", 0.0, 50.0, cashflow.DEFAULTS["cagr"], 1.0, key="cf_cagr"),
            "capex_s": c2.number_input("CAPEX/매출 ≤ (%)", 1.0, 30.0, cashflow.DEFAULTS["capex_s"], 1.0, key="cf_cs",
                                       help="4년 합산 CAPEX(유형+무형자산 취득) ÷ 4년 합산 매출"),
            "capex_ocf": c3.number_input("CAPEX/영업현금 ≤ (%)", 10.0, 100.0, cashflow.DEFAULTS["capex_ocf"], 5.0, key="cf_co",
                                         help="번 현금 중 설비에 다시 들어간 비율(4년 합산)"),
            "de": c4.number_input("차입금/자본 ≤ (%)", 0.0, 200.0, cashflow.DEFAULTS["de"], 5.0, key="cf_de",
                                  help="순현금(현금 > 차입금)이면 이 기준과 상관없이 통과"),
            "icr": c5.number_input("이자보상배율 ≥ (배)", 0.0, 100.0, cashflow.DEFAULTS["icr"], 1.0, key="cf_icr",
                                   help="최근 연도 영업이익 ÷ 이자비용"),
        }
        inc_fin = st.toggle("금융·지주도 포함", value=False, key="cf_fin",
                            help="은행·증권·보험·지주는 영업현금흐름과 차입금의 의미가 달라서 기본은 빼요")

    board = df.drop_duplicates("code").set_index("code") if len(df) else pd.DataFrame()
    rows = []
    for m in mets:
        if m["fin"] and not inc_fin:
            continue
        g, n_ok, chk = cashflow.grade(m, th)
        b = board.loc[m["code"]] if m["code"] in board.index else None
        rows.append({**m, "grade": g, "n_ok": n_ok, "chk": chk,
                     "price": None if b is None else b.get("price"), "to_high": None if b is None else b.get("to_high"),
                     "chg": None if b is None else b.get("change")})
    if not rows:
        st.info("조건에 맞는 종목이 없어요.")
        return
    cnt = {k: sum(1 for r in rows if r["grade"] == k) for k in ("1군", "2군", "함정")}
    tiles = [_tile(True if cnt["1군"] else None, "🥇 1군 — 5개 기준 모두 통과", f"{cnt['1군']}"),
             _tile(None, "🥈 2군 — 하나만 아쉬움", f"{cnt['2군']}"),
             _tile(False if cnt["함정"] else None, "⚠️ 성장은 좋은데 현금이 안 남음", f"{cnt['함정']}"),
             _tile(None, "분석 종목", f"{len(rows)}")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)

    views_ = {"🥇 1군": ["1군"], "🥈 2군": ["2군"], "⚠️ 함정": ["함정"], "전체": ["1군", "2군", "함정", "-"]}
    c1, c2 = st.columns([2.2, 1])
    pick = c1.segmented_control("보기", list(views_), default="🥇 1군", key="cf_view", label_visibility="collapsed") or "🥇 1군"
    sort_by = c2.selectbox("정렬", ["FCF 증가폭", "매출 성장률", "FCF 마진", "순현금", "CAPEX 적은 순"], key="cf_sort",
                           label_visibility="collapsed")
    sel = [r for r in rows if r["grade"] in views_[pick]]
    keyf = {"FCF 증가폭": lambda r: -(r["fcf_trend"] or -1e9), "매출 성장률": lambda r: -(r["cagr"] or -1e9),
            "FCF 마진": lambda r: -(r["fcf_margin"] or -1e9), "순현금": lambda r: -(r["net_cash"] or -1e12),
            "CAPEX 적은 순": lambda r: (r["capex_s"] if r["capex_s"] is not None else 1e9)}[sort_by]
    sel.sort(key=lambda r: (-r["n_ok"], keyf(r)) if pick == "전체" else keyf(r))
    if not sel:
        st.info("이 묶음에 해당하는 종목이 없어요. 위 '기준 바꾸기'에서 기준을 조정해 보세요.")
        return

    mark = lambda v: "✅" if v is True else ("❌" if v is False else "·")  # noqa: E731
    yrs = sel[0]["years"]
    tbl = pd.DataFrame([{
        "종목": f"{r['name']} · {r['code']}", "분류": r["group"], "등급": r["grade"],
        "성장": mark(r["chk"]["성장"]), "저CAPEX": mark(r["chk"]["저CAPEX"]), "FCF+": mark(r["chk"]["FCF 연속+"]),
        "FCF↑": mark(r["chk"]["FCF 증가"]), "재무": mark(r["chk"]["재무"]),
        "매출 성장(연)": r["cagr"], f"{r['years'][-1]} 매출(억)": r["sales"][-1],
        "FCF 추이(억)": [v if v is not None else 0 for v in r["fcf"]],
        f"{r['years'][-1]} FCF(억)": r["fcf"][-1], "FCF 마진": r["fcf_margin"], "CAPEX/매출": r["capex_s"],
        "순현금(억)": r["net_cash"], "이자보상(배)": None if r["icr"] is None else min(r["icr"], 999),
        "올해 성장(연환산)": r["p_growth"], "올해 FCF(억)": r["p_fcf"],
        "현재가": r["price"], "신고가까지": r["to_high"],
    } for r in sel])
    pct = lambda lab: st.column_config.NumberColumn(lab, format="%.1f%%")  # noqa: E731
    eok = lambda lab: st.column_config.NumberColumn(lab, format="%,.0f")  # noqa: E731
    st.dataframe(tbl, hide_index=True, width="stretch", height=min(560, 40 + 35 * len(tbl)),
                 column_config={
                     "종목": st.column_config.Column(pinned=True),
                     "FCF 추이(억)": st.column_config.BarChartColumn(f"FCF 추이 {yrs[0]}→{yrs[-1]}", y_min=None),
                     "매출 성장(연)": pct("매출 성장(연)"), "FCF 마진": pct("FCF 마진"), "CAPEX/매출": pct("CAPEX/매출"),
                     "올해 성장(연환산)": pct("올해 성장(연환산)"), "신고가까지": pct("신고가까지"),
                     f"{yrs[-1]} 매출(억)": eok(f"{yrs[-1]} 매출(억)"), f"{yrs[-1]} FCF(억)": eok(f"{yrs[-1]} FCF(억)"),
                     "순현금(억)": eok("순현금(억)"), "올해 FCF(억)": eok("올해 FCF(억)"), "현재가": eok("현재가"),
                     "이자보상(배)": st.column_config.NumberColumn("이자보상(배)", format="%.0f"),
                 })
    st.download_button("📥 CSV", tbl.drop(columns=["FCF 추이(억)"]).to_csv(index=False).encode("utf-8-sig"),
                       f"현금창출기업_{pick[2:]}_{data.now_kst():%Y%m%d}.csv", "text/csv", key="cf_dl")

    # ── 종목 자세히
    names = {f"{r['name']} · {r['code']}": r for r in sel}
    choice = st.selectbox("🔎 종목 자세히", list(names), key="cf_pick")
    r = names[choice]
    long = []
    for i, y in enumerate(r["years"]):
        for lab, arr in (("영업현금흐름", r["ocf"]), ("CAPEX", r["capex"]), ("FCF", r["fcf"])):
            if arr[i] is not None:
                long.append({"연도": y, "항목": lab, "억원": arr[i]})
    cl, cr = st.columns([1.5, 1])
    with cl:
        if long:
            ch = alt.Chart(pd.DataFrame(long)).mark_bar().encode(
                x=alt.X("연도:N", title=None), xOffset=alt.XOffset("항목:N", sort=["영업현금흐름", "CAPEX", "FCF"]),
                y=alt.Y("억원:Q", title="억원"),
                color=alt.Color("항목:N", sort=["영업현금흐름", "CAPEX", "FCF"],
                                scale=alt.Scale(range=["#8A979F", "#E8A33D", "#6C5CE7"]), legend=alt.Legend(orient="top", title=None)),
                tooltip=["연도", "항목", alt.Tooltip("억원:Q", format=",.0f")]).properties(height=260)
            st.altair_chart(ch, width="stretch")
    with cr:
        c = r["chk"]
        lines = [
            f"{mark(c['성장'])} **성장** 매출 {_cf_eok(r['sales'][0])} → {_cf_eok(r['sales'][-1])}억 "
            f"(연 {r['cagr']:+.1f}%)" if r["cagr"] is not None else f"{mark(c['성장'])} **성장** 자료 부족",
            f"{mark(c['저CAPEX'])} **저CAPEX** 매출의 {r['capex_s']:.1f}% · 영업현금의 "
            f"{(r['capex_ocf'] or 0):.0f}%" if r["capex_s"] is not None else f"{mark(c['저CAPEX'])} **저CAPEX** 자료 부족",
            f"{mark(c['FCF 연속+'])} **FCF 연속 플러스** {r['fcf_pos']}/{r['fcf_n']}년",
            f"{mark(c['FCF 증가'])} **FCF 증가** " + " → ".join(_cf_eok(v) for v in r["fcf"]) + "억",
            f"{mark(c['재무'])} **재무** 현금 {_cf_eok(r['cash'])} · 차입금 {_cf_eok(r['debt'])}억"
            + (f" · 이자보상 {min(r['icr'], 999):.0f}배" if r["icr"] is not None else ""),
        ]
        if r["part"]:
            lines.append(f"📅 **{r['part']} 누적** 매출 {_cf_eok(r['p_sales'])} · 영업이익 {_cf_eok(r['p_op'])} · "
                         f"FCF {_cf_eok(r['p_fcf'])}억" + (f" (매출 연환산 {r['p_growth']:+.0f}%)" if r["p_growth"] is not None else ""))
        st.markdown("\n\n".join(lines))
        st.caption(f"{'연결' if r['mc'] == 'C' else '개별'} 기준 · 재무상태 {r['bs_at']}")
    st.caption(f"자료: {src}" + (f" · 갱신 {updated[:16].replace('T', ' ')}" if updated else "")
               + " · FCF = 영업활동현금흐름 − 유형·무형자산 취득 · 성장/CAPEX/FCF는 최근 4개 연도 기준, '올해'는 반기·분기 누적. "
               "1군 = 5개 기준 모두 통과 · 2군 = 4개 통과 + 최근 FCF 플러스 · 함정 = 매출은 크는데 FCF가 마이너스거나 투자 부담이 큼. "
               "조선처럼 선수금으로 현금이 들어오는 업종은 숫자가 좋게 나올 수 있으니 사업 구조를 같이 보세요. 매수 권유가 아니에요.")


# ─────────────────────────── 📉 하락장 점검(제주바람 섹터 점검 자료) ───────────────────────────
def _bc_pick() -> dict | None:
    """저장된 점검 + 이번 접속에 올린 점검 중 고른 날짜의 자료."""
    extra = st.session_state.setdefault("bc_extra", {})
    dates = sorted(set(bear_check.list_dates()) | set(extra), reverse=True)
    if not dates:
        return None
    pick = dates[0]
    if len(dates) > 1:
        pick = st.selectbox("점검 날짜", dates, key="bc_date",
                            format_func=lambda x: f"{x} (최신)" if x == dates[0] else x)
    return extra.get(pick) or bear_check.load(pick)


def _bc_upload():
    with st.expander("📤 새 점검 자료 넣기(HTML)"):
        up = st.file_uploader("'하락장 섹터 점검' HTML 파일", type=["html", "htm"], key="bc_up")
        if not up:
            st.caption("새 날짜의 점검 HTML을 넣으면 그 날짜가 위 '점검 날짜'에 추가돼요. GITHUB_TOKEN이 있으면 저장소에도 저장돼요.")
            return
        d = bear_check.parse_html(up.getvalue())
        if not d:
            st.error("이 파일에서 점검 데이터를 찾지 못했어요. 같은 형식(하락장 섹터 점검)의 HTML인지 확인해 주세요.")
            return
        st.session_state.setdefault("bc_extra", {})[d["base"]] = d
        try:
            bear_check.save_local(d)
        except OSError:
            pass
        token = _secret("GITHUB_TOKEN")
        if token and st.session_state.get("bc_saved") != d["base"]:
            ok, msg = reports.save_github(d, token, _secret("GITHUB_REPO", "kimgun124-boop/very"),
                                          path=bear_check.repo_path(d))
            if ok:
                st.session_state["bc_saved"] = d["base"]
            st.success(f"{d['base']} 점검을 넣었어요. {msg}") if ok else st.warning(msg)
        else:
            st.success(f"{d['base']} 점검을 넣었어요" + ("" if token else " (GITHUB_TOKEN이 없어 이번 접속에서만 보여요)") + ".")


def _bc_idx_card(name: str, m: dict) -> None:
    c = lambda v: UP if v > 0 else DOWN if v < 0 else "#26343E"
    d = lambda s: (s or "-")[2:].replace("-", ".")
    ftd = (m.get("ftds") or [None])[-1]
    cells = [
        ("종가", f"{m['close']:,.2f}", f"<span style='color:{c(m['chg_1d'])}'>{m['chg_1d']:+.2f}%</span>"),
        ("52주 고점 대비", f"<span style='color:{c(m['dd'])}'>{m['dd']:+.1f}%</span>", f"고점 {d(m['high_date'])}"),
        ("고점 후", f"{m['days_since_high']}거래일", f"{m.get('calendar_days_since_high', '-')}일"),
    ]
    top = "".join(f"<div style='flex:1;min-width:0'><div style='font-size:.78rem;color:#51616C;font-weight:700'>{k}</div>"
                  f"<div style='font-size:1.25rem;font-weight:900;letter-spacing:-.02em;white-space:nowrap'>{v}</div>"
                  f"<div style='font-size:.78rem;color:#7A8A94'>{s}</div></div>" for k, v, s in cells)
    ma = " · ".join(f"{n} <b style='color:{c(m[k])}'>{m[k]:+.1f}%</b>" for n, k in
                    (("20일선", "ma20_gap"), ("50일선", "ma50_gap"), ("200일선", "ma200_gap")))
    lines = [
        ma,
        f"분산일 <b>{m['dist_days']}개</b> <span style='color:#7A8A94'>({', '.join(m.get('dist_dates') or [])})</span>",
        (f"최근 FTD <b>{d(ftd['date'])}</b> (Day {ftd['day']}, +{ftd['gain']:.1f}%)" if ftd else "FTD 없음")
        + (f" · 반등 시도 <b>Day {m['rally_day']}</b>" if m.get("rally_day") else " · 반등 시도 없음"),
        f"저점 {m['low_close']:,.2f} ({d(m['low_date'])}, {m['low_dd']:+.1f}%) · 첫 하락장 진입 {d(m.get('first_bear_date'))}",
    ]
    st.markdown(
        f"<div style='background:#FFFFFF;border:1px solid #E5E7EB;border-radius:12px;padding:.8rem 1rem;margin-bottom:.6rem'>"
        f"<div style='font-weight:800;margin-bottom:.4rem'>{html.escape(name)} {'🐻 하락장' if m.get('bear') else ''}</div>"
        f"<div style='display:flex;gap:.6rem;margin-bottom:.5rem'>{top}</div>"
        f"<div style='font-size:.84rem;line-height:1.6;color:#26343E'>{'<br>'.join(lines)}</div></div>",
        unsafe_allow_html=True)


def render_bear_check(df: pd.DataFrame):
    _sec_h("📉 하락장 점검", "하락장 과대낙폭 vs 버티는 종목 — 섹터별로 어디가 무너지고 어디가 버티는지")
    D = _bc_pick()
    _bc_upload()
    if not D:
        st.info("저장된 점검 자료가 없어요. 위 '새 점검 자료 넣기'로 HTML을 넣어 주세요.")
        return
    st.caption(f"기준일 **{D['base']}** · 대상 {D.get('N', '-')}종목 · 출처: {bear_check.SRC} (copyright by 제주바람)")
    try:                                    # 자료가 오래되면 지금 시장처럼 보이지 않게 알려요
        _age = (data.now_kst().date() - pd.Timestamp(str(D["base"])).date()).days
        if _age > 30:
            st.warning(f"⏳ 이 점검 자료는 {_age}일 전 것이에요. '지금 고점 대비'만 오늘 시세이고, 나머지 판정은 그날 기준이에요. "
                       "새 자료를 올리면 바뀌어요.")
    except Exception:  # noqa: BLE001
        pass

    # 01 시장 위치
    st.markdown("##### 01 시장 위치")
    st.caption("종목보다 시장이 먼저. 분산일·FTD는 자료 작성자의 자체 계산이에요.")
    mk = D.get("market") or {}
    cols = st.columns(max(1, len(mk)))
    for col, (name, m) in zip(cols, mk.items()):
        with col:
            _bc_idx_card(name, m)
    br = D.get("breadth") or {}
    if br:
        a, b, c = st.columns(3)
        a.metric("20일선 위 종목", f"{br.get('above_ma20', 0):.1f}%")
        b.metric("50일선 위 종목", f"{br.get('above_ma50', 0):.1f}%")
        c.metric("200일선 위 종목", f"{br.get('above_ma200', 0):.1f}%")
    l, r = st.columns(2)
    with l:
        mon = [{"지수": n, "월": x[0], "수익률": x[1]} for n, m in mk.items() for x in (m.get("monthly") or [])]
        if mon:
            md = pd.DataFrame(mon)
            st.altair_chart(alt.Chart(md).mark_bar(cornerRadius=2).encode(
                x=alt.X("월:N", title=None, axis=alt.Axis(labelAngle=0)), xOffset="지수:N",
                y=alt.Y("수익률:Q", title="월간 %"),
                color=alt.condition("datum.수익률 > 0", alt.value(UP), alt.value(DOWN)),
                opacity=alt.Opacity("지수:N", scale=alt.Scale(range=[1.0, 0.55]), legend=alt.Legend(orient="top", title=None)),
                tooltip=["지수", "월", alt.Tooltip("수익률:Q", format="+.1f")],
            ).properties(height=220, title="월간 등락"), width="stretch")
    with r:
        hl = D.get("hl") or {}
        if hl.get("dates"):
            hd = pd.DataFrame({"날짜": hl["dates"], "신고가": hl["hi"], "신저가": [-x for x in hl["lo"]]}) \
                .melt("날짜", var_name="구분", value_name="종목 수")
            st.altair_chart(alt.Chart(hd).mark_bar(cornerRadius=2).encode(
                x=alt.X("날짜:N", title=None, sort=None, axis=alt.Axis(labelAngle=-45)),
                y=alt.Y("종목 수:Q", title="신고가(+) / 신저가(−)"),
                color=alt.Color("구분:N", scale=alt.Scale(domain=["신고가", "신저가"], range=[UP, DOWN]),
                                legend=alt.Legend(orient="top", title=None)),
                tooltip=["날짜", "구분", alt.Tooltip("종목 수:Q", format="d")],
            ).properties(height=220, title="52주 신고가·신저가 종목 수"), width="stretch")

    # 02 그룹 경계값
    st.markdown("##### 02 그룹 경계값")
    bd = D.get("bounds") or {}
    if bd:
        a, b, c, e = st.columns(4)
        a.metric(f"과대낙폭 경계 (하위 {bd.get('n_crash', '-')}종목)", f"{bd['crash_cut']:+.1f}%", f"평균 {bd['crash_avg']:+.1f}%", delta_color="off")
        b.metric(f"견조 경계 (상위 {bd.get('n_strong', '-')}종목)", f"{bd['strong_cut']:+.1f}%", f"평균 {bd['strong_avg']:+.1f}%", delta_color="off")
        c.metric("전체 낙폭 중앙값", f"{bd['all_med']:+.1f}%")
        bt = D.get("backtest") or {}
        e.metric("깡토 백테스트 평균", f"{bt.get('crash_avg_dd', -67):+.0f}% / {bt.get('strong_avg_dd', -8):+.0f}%", "과대낙폭 / 견조", delta_color="off")
    if D.get("boundsText"):
        st.caption(D["boundsText"])

    sec = pd.DataFrame(D.get("sectors") or [])
    if len(sec):
        sec = sec.sort_values("버팀지수", ascending=False)
        # 03 섹터 지도
        st.markdown("##### 03 섹터 지도")
        st.caption("가로 = 버팀지수(섹터 안 견조 비율 − 과대낙폭 비율, %p) · 세로 = 섹터 낙폭 중앙값 · 크기 = 섹터 시가총액 합. 오른쪽 위일수록 버티는 섹터.")
        base = alt.Chart(sec).encode(
            x=alt.X("버팀지수:Q", title="버팀지수(%p)"), y=alt.Y("낙폭중앙값:Q", title="낙폭 중앙값(%)", scale=alt.Scale(zero=False)))
        pts = base.mark_circle(opacity=0.65, stroke="#FFFFFF", strokeWidth=1).encode(
            size=alt.Size("시총합:Q", legend=None, scale=alt.Scale(range=[60, 2200])),
            color=alt.Color("버팀지수:Q", scale=alt.Scale(scheme="redblue", domainMid=0, reverse=True), legend=None),
            tooltip=["대분류", "종목수", alt.Tooltip("버팀지수:Q", format="+.1f"), alt.Tooltip("낙폭중앙값:Q", format="+.1f"),
                     "과대낙폭수", "견조수", alt.Tooltip("시총합:Q", format=",.0f", title="시총합(억)")])
        txt = base.mark_text(dy=-11, fontSize=11, fontWeight=600, color="#26343E").encode(text="대분류:N")
        zero = alt.Chart(pd.DataFrame({"x": [0]})).mark_rule(color="#9CA3AF", strokeDash=[3, 3]).encode(x="x:Q")
        st.altair_chart((zero + pts + txt).properties(height=420), width="stretch")

        # 04 점유율
        st.markdown("##### 04 과대낙폭 점유율 vs 견조 점유율")
        st.caption("과대낙폭(또는 견조) 그룹 전체에서 그 섹터가 차지하는 비중. 버팀지수 순.")
        sh = sec[["대분류", "과대낙폭점유율", "견조점유율"]].rename(columns={"과대낙폭점유율": "과대낙폭", "견조점유율": "견조"}) \
            .melt("대분류", var_name="그룹", value_name="점유율")
        st.altair_chart(alt.Chart(sh).mark_bar(cornerRadius=2).encode(
            y=alt.Y("대분류:N", sort=list(sec["대분류"]), title=None), yOffset="그룹:N",
            x=alt.X("점유율:Q", title="그룹 안 비중(%)"),
            color=alt.Color("그룹:N", scale=alt.Scale(domain=["과대낙폭", "견조"], range=[DOWN, UP]),
                            legend=alt.Legend(orient="top", title=None)),
            tooltip=["대분류", "그룹", alt.Tooltip("점유율:Q", format=".1f")],
        ).properties(height=max(300, 26 * len(sec))), width="stretch")

        # 05 섹터 집계표
        st.markdown("##### 05 섹터 집계표")
        cols5 = ["대분류", "종목수", "버팀지수", "과대낙폭수", "과대낙폭비율", "견조수", "견조비율", "낙폭중앙값", "낙폭평균",
                 "시총가중낙폭", "꼬리비율", "인기주붕괴수", "신고가후보수", "RS중앙값", "200일선위비율", "거래대금변화", "고점일중앙값", "시총합"]
        t5 = sec[[c for c in cols5 if c in sec.columns]].rename(columns={"시총합": "시총합(억)"})
        pc = ["과대낙폭비율", "견조비율", "낙폭중앙값", "낙폭평균", "시총가중낙폭", "꼬리비율", "200일선위비율"]
        st.dataframe(t5.style.format({**{c: "{:.1f}%" for c in pc}, "버팀지수": "{:+.1f}", "RS중앙값": "{:.0f}",
                                      "거래대금변화": "{:.2f}", "시총합(억)": "{:,.0f}"}, na_rep="-")
                     .map(_won_c, subset=["버팀지수"]), hide_index=True, width="stretch",
                     height=min(760, 36 * (len(t5) + 1) + 4))
        st.caption("머리글을 누르면 정렬돼요. 거래대금변화 = 최근 거래대금 ÷ 평소(1보다 작으면 거래가 말라감).")

    board = df.drop_duplicates("code").set_index("code") if len(df) and "code" in df.columns else pd.DataFrame()

    # 06 섹터별 대표 종목
    reps_ = pd.DataFrame(D.get("reps") or [])
    if len(reps_):
        st.markdown("##### 06 섹터별 대표 종목")
        st.caption("각 섹터의 과대낙폭·견조 그룹에서 20일 평균 거래대금 상위 3종목씩 기계적으로 뽑음(결과를 보고 고르지 않음).")
        order = list(sec["대분류"]) if len(sec) else sorted(reps_["대분류"].unique())
        rows = []
        for s_ in order:
            sub = reps_[reps_["대분류"] == s_]
            if not len(sub):
                continue
            fmt_ = lambda g: " · ".join(f"{r['종목명']}({r['dd_52w']:+.0f}%)"
                                        for _, r in sub[sub["그룹"] == g].sort_values("순위").iterrows()) or "-"
            rows.append({"섹터": s_, "🛡️ 견조": fmt_("견조"), "⚠️ 과대낙폭": fmt_("과대낙폭")})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", height=min(760, 36 * (len(rows) + 1) + 4),
                     column_config={"🛡️ 견조": st.column_config.TextColumn(width="large"),
                                    "⚠️ 과대낙폭": st.column_config.TextColumn(width="large")})

    # 07 전 종목
    stx = pd.DataFrame(D.get("stocks") or [])
    if len(stx):
        st.markdown("##### 07 과대낙폭 · 견조 전 종목")
        c1, c2 = st.columns([1, 2])
        g = c1.segmented_control("그룹", ["과대낙폭", "견조"], default="과대낙폭", key="bc_g", label_visibility="collapsed") or "과대낙폭"
        secs = sorted(stx["sec"].dropna().unique(), key=str)
        sf = c2.selectbox("섹터", ["전체 섹터"] + secs, key="bc_sec", label_visibility="collapsed")
        v = stx[stx["g"] == g]
        if sf != "전체 섹터":
            v = v[v["sec"] == sf]
        v = v.sort_values("dd", ascending=(g == "과대낙폭"))
        has_gap = len(board) and "gap" in board.columns
        now_gap = [float(pd.to_numeric(board.at[c, "gap"], errors="coerce")) if has_gap and c in board.index else float("nan")
                   for c in v["code"]]
        t7 = pd.DataFrame({
            "종목": v["name"], "차트": [f"?chart={c}" for c in v["code"]], "코드": v["code"],
            "시장": v["mkt"].map({"KOSPI": "코스피", "KOSDAQ": "코스닥"}).fillna(v["mkt"]),
            "대분류": v["sec"], "소분류": v["sub"], "뱃지": v["tags"].map(bear_check.tag_label),
            "고점 대비": v["dd"], "지금 고점 대비": pd.Series(now_gap, index=v.index, dtype="float64"),
            "고점일": v["hd"], "고점후 거래일": v["dsh"], "코스피 고점후": v["ddk"], "20일": v["r20"], "50일": v["r50"],
            "RS": v["rs"], "200일선 위": v["ma200"].map(lambda x: "●" if x else "·"),
            "거래대금(억)": v["to"], "거래대금 변화": v["tor"], "시총(억)": v["cap"],
        })
        pcs = ["고점 대비", "지금 고점 대비", "코스피 고점후", "20일", "50일"]
        st.dataframe(t7.style.format({**{c: "{:+.1f}%" for c in pcs}, "RS": "{:.0f}", "거래대금(억)": "{:,.0f}",
                                      "거래대금 변화": "{:.2f}", "시총(억)": "{:,.0f}"}, na_rep="-")
                     .map(_won_c, subset=["코스피 고점후", "20일", "50일"]),
                     hide_index=True, width="stretch", height=min(640, 36 * (len(t7) + 1) + 4),
                     column_config={"차트": st.column_config.LinkColumn("차트", display_text="🕯️")})
        n_in = int(t7["지금 고점 대비"].notna().sum())
        st.caption(f"{len(t7)}종목 · 보드에 있는 종목 {n_in}개는 '지금 고점 대비'에 보드 실시간 값을 같이 보여줘요(점검일 이후 변화 확인용). "
                   "뱃지: " + " · ".join(f"**{a}** {b}" for a, b in bear_check.TAG_TXT.values()))

    st.caption(bear_check.NOTE + " 효석 원칙(시장 → 주도섹터 → 종목, 리스크관리 우선)이 항상 먼저예요.")
    _views_box_kq(("하락장", "재진입", "손절", "타점"), "📚 깡토 급락장 Q&A — 버틴 종목 · 다시 들어갈 자리")


# ─────────────────────────── 👑 주도주 찾기 — 깡토 4강 RS ───────────────────────────
RSL_STYLE = {"주도주 후보": ("✅ 주도주 후보", "#2f9e44"), "지켜보기": ("👀 지켜보기", "#7048e8"),
             "보류(테마 의심)": ("🎈 보류(테마 의심)", "#e8590c"), "관심 제외": ("✖ 관심 제외(지수보다 약함)", "#868e96")}


def _views_box_rs(expanded: bool = False):
    with st.expander("📚 깡토 4강 — 주도주를 찾는 법: RS (수업 정리)", expanded=expanded):
        st.markdown("> **주도주는 반에서 제일 잘한 우등생. 다만 기준은 등수가 아니라 '반 평균(시장)보다 잘했나'.**")
        for k, t, x in views.RS_VIEWS:
            st.markdown(f"- **{t}** — {x}")
        st.markdown("**4강에서 꼭 기억할 네 가지** — ① 덜 오른 종목이 아니라 시장보다 강한 종목에서 찾는다 · ② RS는 시장과 비교, RSI는 자기 자신과 비교 · "
                    "③ 기준은 등수가 아니라 '반 평균(시장 RS)'보다 높은가 · ④ 지표 하나가 아니라 트리거가 한 방향으로 모일 때")
        st.caption(f"출처: {views.RS_SRC} · 효석 원칙(리스크관리 > 멘탈 > 종목 > 타점)이 항상 우선이고, 매수는 🎯 매수 후보·판단 보드의 원칙 조건을 그대로 따라요.")


def render_rs_leaders(df: pd.DataFrame, histories: dict, trends, leaders: set):
    _sec_h("👑 주도주 찾기 (RS)", "깡토 4강 — 덜 오른 종목이 아니라 시장보다 강한 종목 · 트리거가 한 방향으로 모일 때")
    _views_box_rs()
    hist = load_indexes()
    idx = {name: data.index_rs(hist.get(sym, (data.empty_frame(), None))[0], df) for name, sym in data.MARKETS.items()}
    with st.expander("⚙️ 기준"):
        d0 = data.RSL_DEFAULTS
        c1, c2, c3 = st.columns(3)
        min_trig = c1.number_input("후보 = 트리거 몇 개 이상", 2, 4, d0["min_trig"], key="rsl_trig")
        hot = c2.number_input("단기 고점 주의 RS", 90, 99, d0["hot"], key="rsl_hot")
        theme_cap = c3.number_input("테마 의심 시총(억) 미만", 1000, 30000, int(d0["theme_cap"] / 1e8), step=500, key="rsl_cap")
        st.caption("① RS line: 종목 RS > 그 시장(코스피·코스닥) 지수 RS — 아니면 관심 제외 · ② 스마트머니: 외국인+기관 20일·5일 순매수 "
                   "(투신·연기금은 기관 합계 안에 있어요 — 따로 나눠 주는 공식 자료를 아직 못 받아요) · ③ 섹터 동반: 주도섹터이거나 섹터 종목 절반 이상이 지수보다 강하고 "
                   "1개월 수익률 중앙값 플러스 · ④ 주간 차트: 주봉 종가 > 10주선, 10주선 상승(4주 전보다 높음), 10주선 ≥ 30주선. "
                   f"🎈 테마 의심 = RS 70↑인데 개인 20일 순매수 · 외국인+기관 20일 순매도 · 시총 {theme_cap:,}억 미만.")
    if trends is None:
        st.info("수급(외국인·기관·개인)을 받는 중이에요(처음 1~2분). 그동안 ② 수급은 '?'로 보여요.")
    p = {"min_trig": int(min_trig), "hot": int(hot), "theme_cap": float(theme_cap) * 1e8}
    res, sec = tab_memo("rs_leaders", (tuple(sorted(p.items())), len(histories or {}), trends is None, len(trends or {}), len(leaders),
                                       tuple((k, v.get("rs")) for k, v in idx.items())),
                        lambda: data.rs_leader_scan(df, histories, trends, idx, leaders, p))
    if res.empty:
        st.info("판정할 국내 종목 데이터가 아직 없어요.")
        return
    # 지수 RS(반 평균)
    def _ix(n):
        v = idx.get(n) or {}
        kt = data.kt_rs(v.get("rs_12m"), v.get("rs_6m"), v.get("rs_3m"))
        return f"RS {v['rs']:.0f}" + (f" · 가중 {kt:.0f}" if kt is not None else "") if v.get("rs") is not None else "-"
    cnt = res["rsl_tier"].value_counts()
    tiles = [_tile(None, "📏 반 평균 = 코스피 RS", _ix("코스피")), _tile(None, "📏 반 평균 = 코스닥 RS", _ix("코스닥")),
             _tile(True if cnt.get("주도주 후보", 0) else None, "✅ 주도주 후보", f"{cnt.get('주도주 후보', 0)}"),
             _tile(None, "👀 지켜보기", f"{cnt.get('지켜보기', 0)}"),
             _tile(False if cnt.get("보류(테마 의심)", 0) else None, "🎈 보류(테마 의심)", f"{cnt.get('보류(테마 의심)', 0)}"),
             _tile(None, "✖ 지수보다 약함", f"{cnt.get('관심 제외', 0)}")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    st.caption("기준은 등수가 아니라 반 평균(시장 RS) — 지수 RS만 넘으면 RS 95도 80도 같은 후보예요. 순서는 트리거 수 → 깡토 가중 RS(12M×0.2 + 6M×0.3 + 3M×0.5).")

    def mark(v):
        return "?" if v is None or (isinstance(v, float) and v != v) else ("✓" if (v is True or v == 1) else "✕")
    tiers = st.multiselect("보기", RSL_TIERS_SHOW, default=["주도주 후보", "지켜보기", "보류(테마 의심)"], key="rsl_show",
                           format_func=lambda t: RSL_STYLE[t][0])
    only_flow = st.toggle("🔁 가장 좋은 흐름(12M 강함 → 6M 쉼 → 3M 다시 강함)만", value=False, key="rsl_flow")
    v = res[res["rsl_tier"].isin(tiers)]
    if only_flow:
        v = v[v["flow_tag"] == "🔁 쉬었다 다시 강세"]
    if v.empty:
        st.info("조건에 맞는 종목이 없어요.")
    else:
        v = v.head(300)
        view = pd.DataFrame({
            "상태": v["rsl_tier"].map(lambda t: RSL_STYLE[t][0]), "종목": v["name"], "섹터": v["group"],
            "트리거": v["n_trig"].map(lambda n: f"{'●' * int(n)}{'○' * (4 - int(n))} {int(n)}/4"),
            "① 지수보다 강함": v.apply(lambda r: f"{mark(r['beat'])} {r['rs']:.0f} vs {r['idx_rs']:.0f}" if pd.notna(r["rs"]) and pd.notna(r["idx_rs"]) else "?", axis=1),
            "② 외+기 수급": v["t_flow"].map(mark), "③ 섹터 동반": v["t_sector"].map(mark), "④ 주간 우상향": v["t_week"].map(mark),
            "가중 RS": v["kt_rs"], "RS 12·6·3M": v.apply(lambda r: " · ".join("-" if pd.isna(r.get(c)) else f"{r[c]:.0f}" for c in ("rs_12m", "rs_6m", "rs_3m")), axis=1),
            "흐름": v["flow_tag"] + v["hot"].map(lambda h: " 🌡️단기 고점 주의" if h else ""),
            "외+기 20일(억)": v["fi20"], "개인 20일(억)": v["p20"],
            "현재가": v["price"], "등락률": v["change"], "52주 고가 대비": v["gap"],
        })
        st.dataframe(
            view.style.format({"가중 RS": "{:.0f}", "외+기 20일(억)": _eok_num, "개인 20일(억)": _eok_num, "현재가": "{:,.0f}",
                               "등락률": "{:+.2f}%", "52주 고가 대비": "{:+.1f}%"}, na_rep="-")
            .map(lambda x: "" if pd.isna(x) or x == 0 else f"color: {UP if x > 0 else DOWN}; font-weight: 700",
                 subset=["외+기 20일(억)", "개인 20일(억)", "등락률"]),
            hide_index=True, height=min(620, 36 * (len(view) + 1) + 4),
            column_config={"종목": st.column_config.Column(pinned=True)},
        )
    # 섹터 1등 vs 시장
    _sec_h("🏫 섹터 1등보다 시장 대비가 먼저", "섹터 1등이라도 지수보다 약하면 탈락 · 섹터 3등이어도 지수보다 강하면 후보")
    if sec.empty:
        return
    weak_top = sec[~sec["top_beat"]]
    if not weak_top.empty:
        st.markdown("**⚠️ 섹터 1등인데 시장보다 약한 섹터** — " + " · ".join(
            f"{r.group}({r.top} RS {r.top_rs:.0f} < 지수 {r.idx_rs:.0f})" for r in weak_top.head(8).itertuples()
            if pd.notna(r.top_rs) and pd.notna(r.idx_rs)))
    sv = pd.DataFrame({
        "섹터": sec["group"] + sec["leading"].map(lambda b: " 👑" if b else ""),
        "③ 섹터 동반": sec["sector_ok"].map(lambda b: "✓" if b else "✕"),
        "지수보다 강한 종목": sec.apply(lambda r: f"{r['n_beat']}/{r['n']}", axis=1), "비율": sec["beat_ratio"] * 100,
        "섹터 1등": sec.apply(lambda r: f"{'✓' if r['top_beat'] else '✕'} {r['top']} (RS {r['top_rs']:.0f})" if pd.notna(r["top_rs"]) else r["top"], axis=1),
        "지수보다 강한 종목들": sec["beat_names"],
    })
    st.dataframe(sv, hide_index=True, height=min(520, 36 * (len(sv) + 1) + 4),
                 column_config={"섹터": st.column_config.Column(pinned=True),
                                "비율": st.column_config.ProgressColumn("비율", min_value=0, max_value=100, format="%d%%")})


RSL_TIERS_SHOW = ["주도주 후보", "지켜보기", "보류(테마 의심)", "관심 제외"]


# ─────────────────────────── 🧺 바닥 줍기 · 🚪 돌파 확인 — 깡토 학습(2026.11.27) ───────────────────────────
KT_CSS = """<style>
.db-buy{display:flex;flex-direction:column;gap:.2rem;border-radius:16px;padding:.85rem 1.15rem;margin:0 0 .8rem;border:2px solid}
.db-buy b{font-size:1.3rem;font-weight:900;line-height:1.25}.db-buy span{font-size:.88rem;font-weight:600;opacity:.92}
.db-buy.go{background:#E9F7EE;border-color:#15803D;color:#14532D}.db-buy.stop{background:#F6F7F9;border-color:#CBD2DA;color:#374151}
.kt-note{background:#FFF7E8;border:1px solid #F5D9A8;color:#7A4A06;border-radius:12px;padding:.65rem .9rem;margin:.2rem 0 .7rem;font-size:.9rem;line-height:1.5}
@media (max-width:640px){.db-buy b{font-size:1.1rem}}
</style>"""


def _kospi_df() -> pd.DataFrame:
    hist = load_indexes()
    return hist.get("KOSPI", (data.empty_frame(), None))[0]


def _views_box_src(title: str, rows, src: str, expanded: bool = False, head: str | None = None, tail: str | None = None):
    with st.expander(title, expanded=expanded):
        if head:
            st.markdown(head)
        for k, t, x in rows:
            st.markdown(f"- **[{k}] {t}** — {x}")
        if tail:
            st.markdown(tail)
        st.caption(f"출처: {src} · 효석 원칙(리스크관리 > 멘탈 > 종목 > 타점)이 항상 우선이에요.")


def bf_status(df: pd.DataFrame, histories: dict, quotes: dict) -> dict:
    """첫 화면·탭 공용: 출동 여부 + 오늘 규칙 해당 종목(10분 기억)."""
    m = kangto.bf_market(_kospi_df())
    now = data.now_kst()
    scan = tab_memo("bf_scan", (now.date(), len(df), len(histories)),
                    lambda: kangto.bf_scan(df, histories, quotes))
    hits = scan[scan["ok"]] if len(scan) else scan
    return {**m, "scan": scan, "hits": hits}


def render_bottom_fish(df: pd.DataFrame, histories: dict, quotes: dict):
    _sec_h("🧺 하락장 바닥 줍기", "깡토 백테스트 최종 규칙 — 코스피가 같이 무너졌을 때만, 큰 종목만, 짧게(5일선) · 손절·물타기·신용 없음")
    st.markdown(KT_CSS + '<div class="kt-note">⚠️ <b>추세추종(내 원칙)과 다른 별도 매매예요.</b> 내 원칙은 지수 60일선 아래면 쉬고, 바닥 줍기는 그 구간에만 출동해요. '
                '손절이 없는 매매라 추세 계좌와 섞지 말고, 한다면 따로 떼어 둔 돈으로. 깡토 결론: 확실한 건 <b>하락장에서 덜 아프게 버티기</b>이고 '
                '지수를 이긴다는 근거는 약해요(과최적화 · 하루 늦으면 연 +6.5%).</div>', unsafe_allow_html=True)
    _views_box_src("📚 깡토 「하락장에서 할 수 있는 매매」 — 10년 백테스트 정리", views.BF_VIEWS, views.BF_SRC,
               head="> **남들 하는 대로(물타기·손절 없음) 주웠더니 1,000만 원 → 286만 원. 고친 건 세 가지: 큰 종목만 · 하락장에만 · 짧게.**")
    p = kangto.BF_DEFAULTS
    s = bf_status(df, histories, quotes)
    dd, armed = s["dd"], s["armed"]
    hits, scan = s["hits"], s["scan"]
    tiles = [_tile(armed, "출동 조건 (코스피 1년 고점 -12%↓)",
                   f"{dd:+.1f}%" + (f" · 고점 {s['peak']:,.0f}({s['peak_date']:%y.%m.%d})" if s.get("peak_date") else "") if dd is not None else "-"),
             _tile(True if len(hits) and armed else None, "오늘 규칙 해당", f"{len(hits)}종목"),
             _tile(None, "동시 보유", f"최대 {p['slots']}종목 · 계좌 절반씩"),
             _tile(None, "팔기", f"종가 > {p['exit_ma']}일선 → 다음 날 시가 · {p['time_stop']}거래일 정리")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    if armed is None:
        st.info("코스피 일봉을 받는 중이에요.")
    elif not armed:
        st.success(f"⛔ 출동 꺼짐 — 코스피가 1년 고점에서 {dd:+.1f}%라 새로 줍지 않아요(규칙: -12%보다 더 빠졌을 때만). 이미 산 종목만 파는 규칙대로 정리.")
    elif len(hits):
        top = hits.head(p["slots"])
        st.markdown(f'<div class="db-buy go"><b>🧺 규칙상 내일 아침 시가 매수 — {" · ".join(top["name"].astype(str))}</b>'
                    f'<span>바닥 줍기 규칙(출동 중 · 시총 1조↑ · 20일선 -22%↓) 통과 · 거래대금 큰 순 {p["slots"]}종목 · 한 종목에 계좌 절반 · '
                    f'판단은 종가 기준이라 장중이면 바뀔 수 있어요 · 내 추세 원칙 계좌와는 별개</span></div>', unsafe_allow_html=True)
    else:
        st.info(f"🧺 출동 중(코스피 {dd:+.1f}%)이지만 오늘 규칙을 모두 통과한 종목은 없어요 — 20일선보다 22% 넘게 빠진 1조↑ 종목을 기다려요.")
    if len(scan):
        mk = lambda b: "✓" if b else "✕"  # noqa: E731
        v = scan.head(60)
        view = pd.DataFrame({
            "판정": v["ok"].map(lambda b: "🧺 규칙 해당" if b else "· 일부 미달"), "종목": v["name"], "섹터": v["group"],
            "현재가": v["price"], "등락률": v["change"], "20일선 대비": v["gap20"],
            "시총(억)": v["cap_krw"] / 1e8, "20일 거래대금(억)": v["tv20"] / 1e8,
            "조건": v.apply(lambda r: f"20일선 -22%↓ {mk(r['c_gap'])} · 1조↑ {mk(r['c_cap'])} · 10억↑ {mk(r['c_tv'])} · "
                                      f"1,000원↑ {mk(r['c_px'])} · 상장 1년↑ {mk(r['c_age'])}", axis=1),
            "팔 자리(5일선)": v["ma5"]})
        st.markdown("**20일선에서 크게 빠진 종목 (-13%↓, 거래대금 큰 순)**")
        st.dataframe(view.style.format({"현재가": "{:,.0f}", "등락률": "{:+.2f}%", "20일선 대비": "{:+.1f}%", "시총(억)": "{:,.0f}",
                                        "20일 거래대금(억)": "{:,.0f}", "팔 자리(5일선)": "{:,.0f}"}, na_rep="-")
                     .map(_won_c, subset=["등락률", "20일선 대비"]), hide_index=True, width="stretch", height=360)
        st.caption("대상: 보드의 국내 보통주(시총 3,000억↑ 주요 종목 — 1조↑는 모두 들어 있어요). 상장 1년 = 일봉 250거래일 이상.")

    st.markdown("#### 🧾 1,000만 원 모의 계좌 — 깡토 최종 규칙 vs 남들 하는 엔벨로프 하단")
    kdf = _kospi_df()
    first = pd.to_datetime(kdf["date"]).min().date() if len(kdf) else date(2026, 7, 1)
    c1, c2 = st.columns(2)
    start = c1.date_input("시작일", value=max(date(2026, 7, 1), first), min_value=first, max_value=data.now_kst().date(), key="bf_start",
                          help="깡토 글의 '지금 하락장'은 2026년 7월부터예요. 일봉을 1년 남짓 받아 그보다 이전은 짧게만 돼요.")
    seed = c2.number_input("시드(원)", 1_000_000, 1_000_000_000, 10_000_000, step=1_000_000, key="bf_seed")
    now = data.now_kst()
    sim = tab_memo("bf_sim", (now.date(), str(start), int(seed), len(histories)),
                   lambda: kangto.bf_sim(df, histories, kdf, start, float(seed)), stale=1200)
    if not sim:
        st.info("모의 계좌를 돌릴 일봉이 아직 부족해요.")
        return
    col = UP if sim["pnl"] > 0 else DOWN if sim["pnl"] < 0 else "#26343E"
    k = st.columns(4)
    k[0].markdown(f'<div class="pf-k">평가금액</div><div class="pf-v">{sim["equity"]:,.0f}원</div>'
                  f'<div class="pf-s">시드 <b>{sim["seed"]:,.0f}원</b> · {sim["start"]:%Y.%m.%d}~{sim["end"]:%m.%d}</div>', unsafe_allow_html=True)
    k[1].markdown(f'<div class="pf-k">수익금 · 수익률</div><div class="pf-v" style="color:{col}">{sim["pnl"]:+,.0f}원</div>'
                  f'<div class="pf-s">수익률 <b style="color:{col}">{sim["ret"]:+.2f}%</b> · 같은 기간 코스피 <b>{sim["kospi_ret"]:+.2f}%</b></div>',
                  unsafe_allow_html=True)
    wr = f'{sim["wins"] / sim["closed"] * 100:.0f}%' if sim["closed"] else "-"
    k[2].markdown(f'<div class="pf-k">승률</div><div class="pf-v">{wr}</div><div class="pf-s">끝난 매매 <b>{sim["closed"]}건</b> · '
                  f'출동한 날 <b>{sim["armed_days"]}/{sim["days"]}</b></div>', unsafe_allow_html=True)
    k[3].markdown(f'<div class="pf-k">최대 낙폭</div><div class="pf-v">{sim["mdd"]:.1f}%</div>'
                  f'<div class="pf-s">현금 {sim["cash"]:,.0f}원 · 대상 {sim["universe"]}종목</div>', unsafe_allow_html=True)
    env = tab_memo("env_sim", (now.date(), str(start), int(seed), len(histories)),
                   lambda: kangto.env_sim(df, histories, kdf, start, float(seed)), stale=1200)
    cv = sim["curve"]
    parts = [cv.assign(구분="바닥 줍기 최종 규칙", 값=cv["equity"]), cv.assign(구분="코스피(같은 돈)", 값=cv["kospi"])]
    if env:
        parts.append(env["curve"].assign(구분="엔벨로프 하단(물타기)", 값=env["curve"]["equity"]))
    long = pd.concat(parts).rename(columns={"date": "날짜"})
    dom = ["바닥 줍기 최종 규칙", "엔벨로프 하단(물타기)", "코스피(같은 돈)"]
    if env:
        st.markdown("**⚖️ 같은 기간·같은 시드 비교 — 남들 하는 엔벨로프 하단 매매 vs 깡토 최종 규칙**")
        def _fmt(x):
            return f"{x:+.2f}%" if x is not None else "-"
        wr_e = f'{env["wins"] / env["closed"] * 100:.0f}%' if env["closed"] else "-"
        cmp_ = pd.DataFrame({
            "": ["평가금액", "수익률", "최대 낙폭", "끝난 매매", "승률", "규칙"],
            "🧺 바닥 줍기 최종 규칙": [f"{sim['equity']:,.0f}원", _fmt(sim["ret"]), f"{sim['mdd']:.1f}%", f"{sim['closed']}건", wr,
                                  "코스피 -12%↓만 · 1조↑ · 20일선 -22% · 한 번에 · 5일선 매도 · 2종목"],
            "📉 엔벨로프 하단(물타기)": [f"{env['equity']:,.0f}원", _fmt(env["ret"]), f"{env['mdd']:.1f}%", f"{env['closed']}건", wr_e,
                                    "언제나 · 20일선 -20% 1/3 · -10%·-20% 물타기 · 20일선 매도 · 5종목"],
            "코스피": ["-", _fmt(sim["kospi_ret"]), "-", "-", "-", "그냥 들고 있기"]})
        st.dataframe(cmp_, hide_index=True, width="stretch")
        bn = env.get("by_buys") or {}
        if bn:
            st.caption("엔벨로프 물타기 횟수별 승률 — " + " · ".join(
                f"{n}번 매수 {v[0]}건 중 {v[1] / v[0] * 100:.0f}% 이김" for n, v in sorted(bn.items()) if v[0])
                + " (깡토 10년: 한 번만 산 거래 90% · 세 번 끝까지 26%)")
    ch = (alt.Chart(long).mark_line(interpolate="monotone").encode(
        x=alt.X("날짜:T", title=None, axis=alt.Axis(format="%m.%d", labelAngle=0, grid=False)),
        y=alt.Y("값:Q", title="원", scale=alt.Scale(zero=False), axis=alt.Axis(format="~s")),
        color=alt.Color("구분:N", scale=alt.Scale(domain=dom, range=["#5B47F5", "#E8590C", "#B9B4D8"]),
                        legend=alt.Legend(orient="top", title=None)),
        tooltip=[alt.Tooltip("날짜:T", format="%Y-%m-%d"), "구분:N", alt.Tooltip("값:Q", format=",.0f")]).properties(height=240, width="container"))
    st.altair_chart(ch)
    t1, t2, t3, t4 = st.tabs([f"📒 최종 규칙 일지 {len(sim['journal'])}", f"🧾 최종 규칙 내역 {len(sim['trades'])}",
                              f"📉 엔벨로프 일지 {len(env['journal']) if env else 0}", f"🧾 엔벨로프 내역 {len(env['trades']) if env else 0}"])
    with t3:
        if env and env["journal"]:
            et = pd.DataFrame([{
                "상태": "🟢 보유" if j["status"] == "보유" else ("✅ 수익" if j["pnl"] > 0 else "❌ 손실"), "종목": f"{j['name']} · {j['code']}",
                "첫 매수일": f"{j['entry_date']:%m/%d}", "첫 매수가": j["entry_px"], "매수 횟수": j.get("buys"), "평단": j.get("avg"),
                "수량": j.get("qty"), "매도일": f"{j['exit_date']:%m/%d}" if j.get("exit_date") is not None else "-",
                "매도가": j.get("exit_px") if j["status"] == "청산" else j.get("cur_px"), "이유": j.get("exit_why"),
                "보유일": j.get("days"), "수익률": j.get("ret"), "손익": j.get("pnl")} for j in env["journal"]])
            st.dataframe(et.style.format({"첫 매수가": "{:,.0f}", "매수 횟수": "{:.0f}번", "평단": "{:,.0f}", "수량": "{:,.0f}", "매도가": "{:,.0f}",
                                          "보유일": "{:.0f}일", "수익률": "{:+.2f}%", "손익": "{:+,.0f}"}, na_rep="-")
                         .map(_won_c, subset=["수익률", "손익"]), hide_index=True, width="stretch", height=380)
        else:
            st.caption("엔벨로프 규칙에 걸린 매매가 없었어요.")
    with t4:
        if env and env["trades"]:
            tr = pd.DataFrame([{"날짜": f"{x['date']:%Y-%m-%d}", "종목": x["name"], "구분": x["side"], "이유": x["why"], "가격": x["price"],
                                "수량": x["qty"], "금액": x["amount"], "실현손익": x["pnl"]} for x in env["trades"]])
            st.dataframe(tr.style.format({"가격": "{:,.0f}", "수량": "{:,.0f}", "금액": "{:,.0f}", "실현손익": "{:+,.0f}"}, na_rep="")
                         .map(_won_c, subset=["실현손익"]).map(lambda v: f"color:{UP if v == '매수' else DOWN}", subset=["구분"]),
                         hide_index=True, width="stretch", height=380)
    with t1:
        if sim["journal"]:
            jt = pd.DataFrame([{
                "상태": "🟢 보유" if j["status"] == "보유" else ("✅ 수익" if j["pnl"] > 0 else "❌ 손실"), "종목": f"{j['name']} · {j['code']}",
                "매수일": f"{j['entry_date']:%m/%d}", "매수가": j["entry_px"], "수량": j["qty"], "비중": j["weight"], "근거": j["why"],
                "매도일": f"{j['exit_date']:%m/%d}" if j.get("exit_date") is not None else "-",
                "매도가": j.get("exit_px") if j["status"] == "청산" else j.get("cur_px"), "이유": j.get("exit_why"),
                "보유일": j.get("days"), "수익률": j.get("ret"), "손익": j.get("pnl")} for j in sim["journal"]])
            st.dataframe(jt.style.format({"매수가": "{:,.0f}", "수량": "{:,.0f}", "비중": "{:.0f}%", "매도가": "{:,.0f}", "보유일": "{:.0f}일",
                                          "수익률": "{:+.2f}%", "손익": "{:+,.0f}"}, na_rep="-").map(_won_c, subset=["수익률", "손익"]),
                         hide_index=True, width="stretch", height=380)
        else:
            st.caption("시작일 이후 규칙에 걸린 종목이 없었어요.")
    with t2:
        if sim["trades"]:
            tr = pd.DataFrame([{"날짜": f"{x['date']:%Y-%m-%d}", "종목": x["name"], "구분": x["side"], "이유": x["why"], "가격": x["price"],
                                "수량": x["qty"], "금액": x["amount"], "실현손익": x["pnl"]} for x in sim["trades"]])
            st.dataframe(tr.style.format({"가격": "{:,.0f}", "수량": "{:,.0f}", "금액": "{:,.0f}", "실현손익": "{:+,.0f}"}, na_rep="")
                         .map(_won_c, subset=["실현손익"]).map(lambda v: f"color:{UP if v == '매수' else DOWN}", subset=["구분"]),
                         hide_index=True, width="stretch", height=380)
    if sim.get("pending_buy") or sim.get("pending_sell"):
        nm = {j["code"]: j["name"] for j in sim["journal"]}
        bits = []
        if sim["pending_sell"]:
            bits.append("내일 시가 매도: " + ", ".join(nm.get(c_, c_) for c_ in sim["pending_sell"]))
        if sim["pending_buy"]:
            nb = df.set_index("code")["name"].to_dict() if len(df) else {}
            bits.append("내일 시가 매수: " + ", ".join(nb.get(c_, c_) for c_ in sim["pending_buy"]))
        st.markdown("**📌 모의 계좌 다음 행동** — " + " · ".join(bits))
    st.caption("🤖 규칙 그대로: 장 끝 종가로 판단 → 다음 날 아침 시가 체결 · 수수료 0.015%·거래세 0.20%·체결 밀림 0.1% 반영 · 손절·물타기·신용 없음. "
               "📉 엔벨로프 비교는 깡토 글 0단계 그대로(시장 상관없이 20일선 -20% → 1/3, 첫 매수가 -10%·-20%에 1/3씩, 20일선 회복 매도, 손절 없음, 5종목 · 같은 비용) — "
               "단 보드 종목(시총 3,000억↑)만이라 작은 종목·거래정지·상장폐지가 빠져 깡토 결과(-71%)보다 덜 나쁘게 나와요. "
               "⚠️ 시가총액은 '지금 주식 수 × 그날 종가' 근사이고, 지금 상장된 종목만 들어가 상장폐지 종목이 빠져요(실제보다 좋게 나올 수 있음). "
               "오늘 칸은 장중이면 종가에 바뀌어요. 모의 결과이고 매수 권유가 아니에요.")


BO_STYLE = {"진짜 돌파": ("✅ 진짜 돌파", "#2f9e44"), "애매 — 종가 확인": ("🤔 애매 — 종가 확인", "#7048e8"),
            "가짜 돌파 의심": ("🚫 가짜 돌파 의심", "#e8590c"), "주봉 추세 없음": ("🧭 주봉 추세 없음", "#c2255c"),
            "돌파 전": ("⏳ 돌파 전", "#868e96")}


def _bo_market() -> tuple[bool | None, dict]:
    """지수 20일선 위(5강 트리거 '시장 분위기') + 내 원칙(지수 둘 다 60일선 위)."""
    hist = load_indexes()
    sm = {n: (data.index_summary(hist.get(sym, (data.empty_frame(), None))[0]) or {}) for n, sym in data.MARKETS.items()}
    k = hist.get("KOSPI", (data.empty_frame(), None))[0]
    m20 = None
    if len(k) >= 20:
        c = pd.to_numeric(k["close"], errors="coerce")
        m20 = bool(c.iloc[-1] > c.tail(20).mean())
    return m20, sm


def bo_check_codes(codes, histories: dict, quotes: dict, df: pd.DataFrame, leaders: set) -> dict:
    """첫 화면 매수 후보용: 종목 몇 개만 5강 점검(보드 일봉)."""
    m20, _ = _bo_market()
    mv = kangto.sector_moves(df)
    info = df.drop_duplicates("code").set_index("code") if len(df) else pd.DataFrame()
    out = {}
    for c in codes:
        hist = (histories.get(c) or (None, None, None))[1]
        if hist is None or len(hist) < 80 or c not in info.index:
            continue
        d, o, h, l, cl, v = data._session_bars(hist, quotes.get(c))
        grp = info.loc[c].get("group") or ""
        _pv = data._krx_prev_close(quotes.get(c), d, len(d) - 1) or cl[-2]     # 오늘 등락률은 KRX 전일 종가 기준
        chg = (cl[-1] / _pv - 1) * 100 if _pv > 0 else 0
        sec = bool(grp in leaders or mv.get(grp, 0) - (1 if chg >= 3 else 0) >= 2) if grp else None
        q = kangto.bo_quality(d, o, h, l, cl, v, sec, m20)
        if q:
            out[c] = q
    return out


def render_breakout5(df: pd.DataFrame, histories: dict, quotes: dict, leaders: set):
    _sec_h("🚪 돌파 확인 (5강 + 12/9)", "진짜 돌파는 거래량이 말해준다 · 주봉 추세 있는 신고가만 · 돌파 못 하면 −8% 기다리지 않고 줄인다 · 트리거가 모일 때 비중")
    _views_box_src("📚 깡토 5강 — 진입 타점: 돌파매매 (수업 정리)", views.BO_VIEWS, views.BO_SRC,
               head="> **정답 패턴은 없다. 상승 → 조정 → 돌파라는 원리 위에서, 여러 트리거가 같은 방향을 가리킬 때 확률이 높아진다.**",
               tail="**5강에서 꼭 기억할 네 가지** — ① 타점보다 리스크 관리가 먼저 · ② 건전한 조정 = 1차 상승분의 절반 이상을 반납하지 않는 조정 · "
                    "③ 진짜 돌파는 거래량·장대양봉·섹터 동반으로 확인 · ④ 패턴 이름이 아니라 트리거가 한 방향으로 모일 때(베이지안)")
    _views_box_src("📚 깡토 12/9 — 건전한 신고가 · 돌파 전 매수(포켓피봇·VCP) (수업 정리)", views.BO2_VIEWS, views.BO2_SRC,
               head="> **신고가 찍은 종목이 다 열 배 가진 않지만, 열 배 간 종목은 반드시 신고가를 거친다. 단, 주봉 추세가 있는 건전한 신고가여야 한다.**",
               tail="**보드에 반영한 것** — ① 주봉 추세 없는 신고가는 '🧭 주봉 추세 없음'으로 빼고 매수에서 내림 · "
                    "② 장 마감 뒤 찍고 밀림, 며칠 전 돌파했는데 종가가 다시 그 아래면 '돌파 실패' 가짜 신호(−8% 기다리지 않고 비중 조절) · "
                    "③ 돌파 전 선진입(VCP·포켓피봇)은 작은 비중 후보로 따로 · ④ 같은 섹터에선 🥇 선도주, 거래대금 작은 종목은 💧 표시")
    st.markdown(KT_CSS, unsafe_allow_html=True)
    m20, sm = _bo_market()
    above60 = [x.get("above60") for x in sm.values()]
    mkt60 = all(a is True for a in above60) if above60 and None not in above60 else (False if False in above60 else None)
    sf, hsrc, q_all, prog = _nh_universe(df, histories, quotes)
    p = kangto.BO_DEFAULTS
    pre = data.nh_prefilter(sf, {"watch": p["pre_near"]})
    hmap = _nh_hist_for(tuple(sorted(pre)), hsrc)
    now = data.now_kst()
    res = tab_memo("bo5", (now.date(), len(leaders), m20),
                   lambda: kangto.bo_scan(sf, lambda c: (hmap.get(c) or (None, None, None))[1], q_all, leaders, m20, codes=pre))
    n_lead = len(leaders)
    gate_ok = bool(mkt60) and n_lead > 0
    gate_txt = ("본매매 가능 — 코스피·코스닥 60일선 위 · 주도섹터 있음" if gate_ok else
                "⛔ 내 원칙상 돌파매매 쉼 — " + " · ".join(t for t in (
                    "지수 60일선 아래(정찰병 크기만)" if mkt60 is False else None,
                    "주도섹터 없음" if n_lead == 0 else None) if t))
    cnt = res["verdict"].value_counts() if len(res) else pd.Series(dtype=int)
    tiles = [_tile(m20, "시장 분위기 (코스피 20일선)", "위" if m20 else ("아래" if m20 is False else "-")),
             _tile(gate_ok, "내 원칙 관문", "통과" if gate_ok else "막힘"),
             _tile(True if cnt.get("진짜 돌파", 0) else None, "✅ 진짜 돌파", f"{cnt.get('진짜 돌파', 0)}"),
             _tile(None, "🤔 애매", f"{cnt.get('애매 — 종가 확인', 0)}"),
             _tile(False if cnt.get("가짜 돌파 의심", 0) else None, "🚫 가짜 의심", f"{cnt.get('가짜 돌파 의심', 0)}"),
             _tile(False if cnt.get("주봉 추세 없음", 0) else None, "🧭 주봉 추세 없음", f"{cnt.get('주봉 추세 없음', 0)}"),
             _tile(True if len(res) and res["pre"].notna().any() else None, "🌱 돌파 전 선진입",
                   f"{int(res['pre'].notna().sum()) if len(res) else 0}")]
    st.markdown(f'<div class="tiles" style="margin-bottom:.6rem">{"".join(tiles)}</div>', unsafe_allow_html=True)
    real = res[(res["verdict"] == "진짜 돌파") & (pd.to_numeric(res["rs"], errors="coerce").fillna(0) >= 70)] if len(res) else res
    if len(real):
        # (12/11 점검) 원칙: 종목 RS가 코스피·코스닥 RS보다 위 + 영업이익 정배열이어야 '매수' — 예전엔 RS 70만 봤어요.
        # 지수 RS는 이 탭 RS와 같은 집단(코스피·코스닥 전 종목)에서 재요. 모르면 통과 아님.
        try:
            _hi = load_indexes()
            _irs = {n_: data.index_rs(_hi.get(sym, (data.empty_frame(), None))[0], sf).get("rs") for n_, sym in data.MARKETS.items()}
        except Exception:  # noqa: BLE001
            _irs = {}
        real = _principle_gate(real, real, _irs)
    pre_df = res[res["pre"].notna()] if len(res) else res
    if len(real) and gate_ok:
        top = real.head(4)
        st.markdown(f'<div class="db-buy go"><b>✅ 매수 — {" · ".join(top["name"].astype(str))}</b>'
                    f'<span>5강 진짜 돌파 + RS 70↑·지수 RS 위 + 영업이익 정배열 + 원칙 관문 통과 · 장중 돌파 때 절반, 종가 유지되면 나머지 절반 · 밀리면 -1R 손절 · '
                    f'‘내 원칙 통과 종목’ 탭의 영업이익·주도섹터 조건까지 확인</span></div>', unsafe_allow_html=True)
    elif len(real):
        st.markdown(f'<div class="db-buy stop"><b>⛔ 매수 쉼 — 진짜 돌파 모양 {len(real)}개({", ".join(real["name"].astype(str).head(4))})</b>'
                    f'<span>{html.escape(gate_txt)} · 목록에 넣고 관문이 풀리면 다시</span></div>', unsafe_allow_html=True)
    else:
        st.caption(gate_txt)
    if len(pre_df):
        with st.expander(f"🌱 돌파 전 선진입 후보 {len(pre_df)}개 — VCP·포켓피봇 (깡토 12/9 · 작은 비중)", expanded=False):
            st.caption("돌파가 아직 안 나온 자리라 확률은 정직한 돌파보다 낮아요 — 정찰병 크기로 미리 조금, 돌파 때·종가에 나눠 더. "
                       "투자 포인트(VCP: 고점 근처 유지 / 포켓피봇: 장대양봉 저점)가 깨지면 −8%를 기다리지 않고 정리.")
            pv = pre_df.head(40)
            st.dataframe(pd.DataFrame({
                "자리": pv["pre"].map(kangto.BO_PRE), "종목": pv["name"],
                "섹터": pv["group"] + pv["leading"].map(lambda b: " 👑" if b else ""),
                "52주 고가까지": pv["dist"], "거래량(50일 대비)": pv["vol_x"], "등락률": pv["chg"], "주봉": pv["wk_txt"],
                "조정 깊이": pv["retr"].map(lambda x: "-" if x is None or x != x else f"{x * 100:.0f}%"), "RS": pv["rs"], "현재가": pv["price"]})
                .style.format({"52주 고가까지": "+{:.1f}%", "거래량(50일 대비)": "{:.1f}배", "등락률": "{:+.2f}%", "RS": "{:.0f}", "현재가": "{:,.0f}"},
                              na_rep="-").map(_won_c, subset=["등락률"]),
                hide_index=True, width="stretch", column_config={"종목": st.column_config.Column(pinned=True)})
    if res.empty:
        st.info("52주 고가 3% 안이거나 최근 5거래일 안에 돌파한 종목이 아직 없어요."
                + (f" (전 종목 일봉 받는 중 {prog['have']:,}/{prog['total']:,})" if prog and prog["have"] < prog["total"] * 0.97 else ""))
        return
    shows = st.multiselect("보기", kangto.BO_VERDICTS, default=["진짜 돌파", "애매 — 종가 확인", "가짜 돌파 의심", "주봉 추세 없음"], key="bo5_show",
                           format_func=lambda t: BO_STYLE[t][0])
    min_t = st.slider("트리거 최소", 0, 8, 0, key="bo5_min")
    v = res[res["verdict"].isin(shows) & (res["n_trig"] >= min_t)].head(300)
    if v.empty:
        st.info("조건에 맞는 종목이 없어요.")
        return
    mk = lambda x: "?" if x is None or (isinstance(x, float) and x != x) else ("✓" if x is True else "✕")  # noqa: E731
    view = pd.DataFrame({
        "판정": v["verdict"].map(lambda t: BO_STYLE[t][0]),
        "종목": v["name"] + v["sec_lead"].map(lambda b: " 🥇" if b else "") + v["liq_low"].map(lambda b: " 💧" if b else ""),
        "섹터": v["group"] + v["leading"].map(lambda b: " 👑" if b else ""),
        "주봉 추세": v["wk_txt"],
        "트리거": v["n_trig"].map(lambda n: f"{'●' * int(n)}{'○' * (8 - int(n))} {int(n)}/8"),
        "거래량(50일 대비)": v["vol_x"], "DCR": v["dcr"], "등락률": v["chg"], "ATR%": v["atr"],
        "신고가": v.apply(lambda r: "종가 돌파" + (f"({int(r['brk_ago'])}일 전)" if pd.notna(r["brk_ago"]) and r["brk_ago"] > 0 else "") if pd.notna(r["brk_ago"]) or r["nh"]
                          else ("찍고 밀림" if r["nh_touch"] else f"{r['dist']:.1f}% 남음"), axis=1),
        "섹터 동반": v.apply(lambda r: f"{mk(r['sector'])} (+3%↑ {int(r['mates'])}개)", axis=1),
        "조정 깊이": v.apply(lambda r: "-" if r["retr"] is None or r["retr"] != r["retr"] else f"{mk(r['base'])} {r['retr'] * 100:.0f}% · {int(r['base_len'])}일", axis=1),
        "VCP": v["vcp"].map(mk), "ATR↑": v["atr"].combine(v["chg"], lambda a, c: "✓" if a and c >= a else "✕"),
        "가짜 신호": v.apply(lambda r: " · ".join(lbl for k_, lbl in kangto.BO_FAKES if r[k_]) or "-", axis=1),
        "거래대금(20일 평균)": pd.to_numeric(v["tv20"], errors="coerce") / 1e8, "RS": v["rs"], "현재가": v["price"]})
    st.dataframe(view.style.format({"거래량(50일 대비)": "{:.1f}배", "거래대금(20일 평균)": "{:,.0f}억", "DCR": "{:.0f}%", "등락률": "{:+.2f}%", "ATR%": "{:.1f}%", "RS": "{:.0f}",
                                    "현재가": "{:,.0f}"}, na_rep="-").map(_won_c, subset=["등락률"]),
                 hide_index=True, width="stretch", height=460, column_config={"종목": st.column_config.Column(pinned=True)})
    with st.expander("읽는 법 · 판정 기준"):
        st.markdown(
            "- **대상** = 코스피·코스닥 전 종목 중 52주 고가 3% 안이거나 최근 5거래일 안에 종가로 52주 고가를 처음 넘은 종목(오늘 못 샀으면 내일 OK, 일주일 뒤는 X).\n"
            "- **✅ 진짜 돌파** = 거래량 1.5배↑(50일 평균, 장중이면 지금까지 시간 비율로 환산) + 장대양봉(몸통 ≥ 하루 폭 55%, DCR 70%↑) + 52주 신고가 종가 돌파 + 가짜 신호 0개.\n"
            "- **🚫 가짜 돌파 의심** = 긴 윗꼬리(DCR 50% 미만이거나 윗꼬리 > 몸통) 또는 바닥권 장대양봉(52주 고가보다 25% 넘게 아래) 또는 가짜 신호 2개↑.\n"
            "- **가짜 신호** = 거래량 없이 슬쩍(1.2배 미만) · 긴 윗꼬리 · 혼자만 상승(주도섹터가 아니고 같은 섹터에 +3%↑ 종목이 2개 미만) · 바닥권 장대양봉 · "
            "돌파 실패(장 마감 뒤 고가만 찍고 종가는 52주 고가 아래, 또는 며칠 전 종가 돌파했는데 오늘 종가가 그 고가 아래 — 깡토 12/9: −8% 기다리지 말고 비중 조절).\n"
            "- **🧭 주봉 추세 없음**(깡토 12/9) = 신고가는 찍었지만 주봉 추세가 없음 — 추세 있음 = 주봉 종가 > 30주선 · 10주선 > 30주선 · 30주선이 8주 전보다 1%↑. "
            "추세추종이 아니라 그냥 52주 신고가 매매라 첫 화면 매수에서도 내려 대기해요. 일봉이 38주보다 짧으면 '판단 못 함'(막지 않음).\n"
            "- **🌱 돌파 전 선진입**(깡토 12/9, 52주 고가 8% 안 · 주봉 추세 있거나 건전한 조정 안) = 포켓피봇: 장대양봉·DCR 70%↑ + 거래량 1.5배↑ + 섹터 동반 · "
            "VCP 선진입: 흔들림이 차례로 줄고 최근 10일 거래량이 말랐으며 오늘 거래량도 50일 평균 0.9배 미만. 둘 다 작은 비중.\n"
            "- **🥇 섹터 선도** = 이 목록 안 같은 섹터에서 가장 먼저 신고가(돌파한 지 가장 오래) → 거래량 배수 큰 순 1등 · **💧** = 20일 평균 거래대금 50억 미만(유동성 작음, 차트 매매엔 불리).\n"
            "- **트리거 8개(베이지안)** = 거래량 폭발 · 장대양봉·DCR · 신고가 종가 돌파 · 섹터 동반 · 건전한 조정(직전 60일 고점 뒤 저점이 1차 상승분(고점 전 120일 저점→고점)의 50% 이내) · "
            "VCP(고점 뒤 베이스를 셋으로 나눠 흔들림이 차례로 줄고, 최근 10일 거래량 < 50일 평균 85%) · 평균 ATR 이상 움직임(등락률 ≥ 20일 ATR%) · 시장 분위기(코스피 20일선 위).\n"
            "- **매수**는 진짜 돌파 + RS 70↑ + 내 원칙 관문(코스피·코스닥 60일선 위 · 주도섹터 있음)일 때만 '매수'라고 말해요. 진입은 5강대로 장중 돌파 때 절반 · 종가 유지되면 나머지.\n"
            "- 판정은 지금 가격 기준이라 장중엔 바뀔 수 있어요(종가가 확정 기준).")


# ─────────────────────────── 🏠 홈 · 🎛️ 계기판 · 🗺️ 테마 지도 (2026.12.23 개편) ───────────────────────────
HM_CSS = """<style>
.hm-card{background:var(--card);border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow);padding:1rem 1.15rem 1.05rem;margin:0}
.hm-card,.hm-2{margin-bottom:1rem}.hm-2>.hm-card{margin-bottom:0}.hm-card:has(+.db){margin-bottom:1rem}.hm-2>.db,.hm-2>.db>.db-card{height:100%;margin:0!important}
.hm-hd{display:flex;align-items:baseline;justify-content:space-between;gap:.6rem;flex-wrap:wrap;margin:0 0 .55rem}
.hm-hd h3{font-size:1.12rem!important;font-weight:800!important;margin:0!important;padding:0!important;color:var(--ink)}
.hm-hd h3 small{font-size:.78rem;font-weight:600;color:var(--sub);margin-left:.45rem;letter-spacing:0}
.stApp a.hm-more{font-size:.84rem;font-weight:700;color:var(--pri-ink);text-decoration:none;white-space:nowrap}
.hm-foot{display:flex;justify-content:space-between;gap:.3rem 1rem;flex-wrap:wrap;font-size:.78rem;color:var(--sub);margin-top:.5rem}
.hm-foot b{color:var(--ink)}
.tm{position:relative;width:100%;border-radius:12px;overflow:hidden;background:var(--card)}
.tm.pc{aspect-ratio:100/38}.tm.mo{aspect-ratio:100/128;display:none}
.stApp a.tm-c{position:absolute;box-sizing:border-box;border:1px solid #fff;display:flex;flex-direction:column;align-items:center;justify-content:center;
 text-align:center;text-decoration:none!important;line-height:1.18;padding:2px 3px;overflow:hidden;font-variant-numeric:tabular-nums}
a.tm-c b{font-weight:800;word-break:keep-all;overflow-wrap:anywhere}a.tm-c span{font-weight:600;font-size:.9em}
a.tm-c:hover{filter:brightness(.95);outline:2px solid var(--ink);outline-offset:-2px;z-index:2}
a.tm-c.on{outline:3px solid var(--ink);outline-offset:-3px;z-index:3}a.tm-c.dim{opacity:.35}
.mv2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.5rem 1rem;margin-top:.8rem;border-top:1px solid var(--line);padding-top:.7rem}
.mv2 .t{font-size:.82rem;font-weight:800;margin-bottom:.3rem}
.stApp a.ln-r{display:flex;justify-content:space-between;align-items:center;gap:.6rem;padding:.42rem .1rem;border-bottom:1px solid var(--line2);text-decoration:none!important;color:var(--ink)}
a.ln-r:last-child{border-bottom:none}a.ln-r:hover{background:#FAFAFE}
.ln-r div{min-width:0}.ln-r b{font-size:.92rem;font-weight:700;display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ln-r small{display:block;font-size:.76rem;color:var(--sub);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ln-r .v{text-align:right;flex:none;font-weight:800;font-size:.95rem;font-variant-numeric:tabular-nums}.ln-r .v small{font-weight:600}
.hm-3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.3rem 1.6rem}
.hm-3 .t{font-size:.84rem;font-weight:800;color:var(--sub);padding-bottom:.25rem;border-bottom:2px solid var(--line)}
.hm-2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.9rem}
.gg-t{font-size:.84rem;font-weight:800;color:var(--ink);margin:.1rem 0 .4rem}.gg-t small{font-weight:600;color:var(--sub);margin-left:.4rem;font-size:.78rem}
.gg{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));gap:.5rem;margin-bottom:.8rem}
.gg:last-child{margin-bottom:0}
.gg div.c{background:#F8F9FC;border-radius:12px;padding:.6rem .75rem}
.gg .n{font-size:.78rem;color:var(--sub);font-weight:700;display:flex;justify-content:space-between;gap:.3rem}.gg .n i{font-style:normal;font-weight:500;color:#6B7280}
.gg .x{font-size:1.22rem;font-weight:800;color:var(--ink);font-variant-numeric:tabular-nums;line-height:1.35}
.gg .s{font-size:.76rem;color:var(--sub);line-height:1.4}.gg .s b{font-weight:700}
.nw{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.6rem}
.stApp a.nw-c{display:flex;flex-direction:column;justify-content:space-between;gap:.5rem;background:#F8F9FC;border-radius:12px;padding:.75rem .85rem;text-decoration:none!important;color:var(--ink)}
a.nw-c:hover{background:#F1F2FA}a.nw-c b{font-size:.93rem;font-weight:700;line-height:1.42;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
a.nw-c span{font-size:.76rem;color:var(--sub)}a.nw-c em{font-style:normal;font-weight:700;color:var(--pri-ink)}
.tag{display:inline-block;font-size:.76rem;font-weight:800;border-radius:6px;padding:.1rem .42rem;white-space:nowrap}
.pstrip{display:flex;align-items:center;flex-wrap:wrap;gap:.35rem .9rem;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:.5rem .9rem;margin:0 0 .3rem;font-size:.84rem;color:var(--sub)}
.pstrip b{color:var(--ink)}.pstrip .r{margin-left:auto;font-weight:800}
.th-tb{width:100%;border-collapse:collapse;font-size:.88rem;font-variant-numeric:tabular-nums}
.th-tb th{font-size:.78rem;color:var(--sub);text-align:right;padding:.45rem .5rem;border-bottom:1px solid var(--line);white-space:nowrap;font-weight:700}
.th-tb td{text-align:right;padding:.48rem .5rem;border-bottom:1px solid var(--line2);white-space:nowrap}
.th-tb .l{text-align:left}.th-tb a{color:var(--ink);font-weight:700;text-decoration:none}.th-w{overflow-x:auto}
@media(max-width:900px){.hm-3,.nw{grid-template-columns:1fr}.hm-2{grid-template-columns:1fr}.hm-3 .t{margin-top:.6rem}}
@media(max-width:700px){.tm.pc{display:none}.tm.mo{display:block}.hm-card{padding:.85rem .8rem}.gg{grid-template-columns:1fr 1fr}
 .mv2{grid-template-columns:minmax(0,1fr)}.pstrip .r{margin-left:0}}
</style>"""
STATE_C = {"주도": ("#15803D", "#E9F7EE"), "후보": ("#1A62CC", "#EAF2FE"), "관심": ("#4532D9", "#EFEDFF"),
           "과열": ("#B45309", "#FFF7E8"), "제외": ("#5B6472", "#F1F3F6")}


def _tab_url(tab: str, **kw) -> str:
    return "?tab=" + quote_plus(tab) + "".join(f"&{k}={quote_plus(str(v))}" for k, v in kw.items())


def _theme_url(name: str) -> str:
    return html.escape(_tab_url("🗺️ 테마 지도", theme=name))


def _pv(v, dec: int = 2) -> str:
    """등락률 글자(색 포함). 값이 없으면 '-'."""
    if v is None or v != v:
        return '<span style="color:#6B7280">-</span>'
    return f'<span style="color:{_sign_color(v)}">{v:+.{dec}f}%</span>'


def _hm_head(title: str, sub: str = "", tab: str | None = None, more: str = "전체 보기 →") -> str:
    return (f'<div class="hm-hd"><h3>{title}{f"<small>{sub}</small>" if sub else ""}</h3>'
            + (f'<a class="hm-more" href="{_tab_url(tab)}" target="_self">{more}</a>' if tab else "") + '</div>')


def _ln(name: str, sub: str, v, href: str, dec: int = 2, extra: str = "") -> str:
    return (f'<a class="ln-r" href="{href}" target="_self"><div><b>{html.escape(str(name))}</b><small>{html.escape(sub)}</small></div>'
            f'<div class="v">{_pv(v, dec)}{f"<small>{extra}</small>" if extra else ""}</div></a>')


def load_gauge() -> dict | None:
    """공개 계기판 표(10분 기억, 안 기다려요). 네이버 코스피와 대조해서 다르면 쓰지 않아요."""
    g = swr(("gauge", gauge.GAUGE_VERSION), 600, gauge.fetch, first_wait=False)
    if not g:
        return None
    ok, why = gauge.check(g["hist"], load_indexes().get("KOSPI", (None, None))[0]) if not data.MOCK else (True, "가짜 데이터")
    return {**g, "ok": ok, "why": why}


def _gauge_deposits() -> pd.DataFrame:
    """네이버 증시자금 페이지를 못 받을 때: 계기판 표의 예탁금·신용잔고(조 → 억원)."""
    g = load_gauge()
    if not g or g["ok"] is False:
        return pd.DataFrame()
    h = g["hist"].dropna(subset=["deposit", "credit"])
    t = pd.DataFrame({"date": h["date"], "deposit": h["deposit"] * 1e4, "credit": h["credit"] * 1e4}).reset_index(drop=True)
    t["credit_ratio"] = t["credit"] / t["deposit"] * 100
    t["credit_osc"] = (t["credit"].rolling(5).mean() / t["credit"].rolling(20).mean() - 1) * 100
    t.attrs["src"] = gauge.SRC
    return t


def theme_data(df: pd.DataFrame, histories: dict, quotes: dict) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """(테마 표, 종목 표, 정보). 전 종목 실시간 시세로 시세가 바뀔 때마다 계산해서 모든 화면이 같은 숫자를 써요."""
    themes = load_themes()
    src = "네이버 테마"
    if not themes:                                   # 테마 구성을 아직 못 받았으면 보드 세부 분류로 먼저
        src = "보드 세부 분류(네이버 테마 받는 중)"
        kr = df[df["code"].map(data.is_kr) & ~df["group"].isin(list(data.NON_SECTOR_GROUPS))]
        themes = {str(g): list(x) for g, x in kr.groupby("group")["code"]}
    have = len(_scan_store()["arr"])
    return tab_memo("theme_map", (src, len(themes), have // 300, recent_days, min_count),
                    lambda: _theme_build(df, histories, quotes, themes, src))


def _theme_build(df, histories, quotes, themes, src):
    sf, hsrc, q_all, prog = _nh_universe(df, histories, quotes)
    arrs = hsrc[0] if isinstance(hsrc, tuple) else {c: data.bars_to_arr(h[1]) for c, h in histories.items()
                                                    if data.is_kr(c) and h and h[1] is not None}
    k20 = (data.index_summary(load_indexes().get("KOSPI", (data.empty_frame(), None))[0]) or {}).get("chg20")
    caps = {c: v for c, v in zip(df["code"], pd.to_numeric(df["cap_krw"], errors="coerce")) if v == v}
    T, S = thememap.build(themes, sf, arrs, q_all, caps, k20, recent_days, min_count, 3 if data.MOCK else 5)
    n_live = sum(1 for c in S["code"] if (q_all.get(c) or {}).get("price")) if len(S) else 0
    meta = {"src": src, "at": data.now_kst(), "n": len(S), "live": n_live, "k20": k20, "prog": prog, "themes": themes,
            "status": data.market_status(q_all)}
    return T, S, meta


def _theme_asof(m: dict) -> str:
    st_ = "장중" if str(m["status"]).startswith("장중") else "장 마감"
    miss = m["n"] - m["live"]
    return (f'{m["at"]:%m/%d %H:%M} {st_} · 실시간 시세 {m["live"]:,}/{m["n"]:,}종목'
            + (f' · {miss:,}종목은 마지막 종가' if miss else ""))


def _theme_find(T, S, m, q: str) -> set:
    ql = q.strip().lower()
    if not ql:
        return set()
    codes = set(S.loc[S["name"].astype(str).str.lower().str.contains(ql, regex=False) | S["code"].str.startswith(ql), "code"])
    return {t for t in T["theme"] if ql in t.lower() or codes & set(m["themes"].get(t, []))}


def _theme_map_card(T, S, m, n: int, key: str, more: bool):
    per = st.session_state.get(f"tm_per_{key}") or "오늘"
    with st.container(key=f"tm_box_{key}"):
        st.markdown(_hm_head("테마 지도", _theme_asof(m), "🗺️ 테마 지도" if more else None, "테마 전체 보기 →"), unsafe_allow_html=True)
        c1, c2 = st.columns([1.5, 1], vertical_alignment="center")
        per = c1.segmented_control("기간", [p for p, _ in thememap.PERIODS], default="오늘", key=f"tm_per_{key}",
                                   label_visibility="collapsed") or "오늘"
        q = c2.text_input("테마 찾기", placeholder="테마나 종목 이름 → 지도에서 강조", key=f"tm_q_{key}", label_visibility="collapsed")
        col = dict(thememap.PERIODS)[per]
        hits = _theme_find(T, S, m, q)
        if q.strip() and not hits:
            st.caption(f"'{q.strip()}'이(가) 들어간 테마가 없어요.")
        up, dn = int((T[col] > 0).sum()), int((T[col] < 0).sum())
        D = T[T["theme"].isin(hits)] if hits else T
        a, b = D.sort_values(col, ascending=False).head(3), D.sort_values(col).head(3)
        row = lambda r: _ln(r["theme"], f'오른 종목 {r["up"]}/{r["n"]} · RS {(r["rs"] or 0):.0f} · {r["state"]}', r[col], _theme_url(r["theme"]))  # noqa: E731
        st.markdown(
            thememap.map_html(T, col, _theme_url, n, q.strip() if hits else "", hits)
            + f'<div class="hm-foot"><span>오른 테마 <b style="color:{UP}">{up}</b> · 내린 테마 <b style="color:{DOWN}">{dn}</b></span>'
              f'<span>크기 = 5일 평균 거래대금(삼성전자·하이닉스 제외) · 색 = {per} 등락 · 👑 = 주도섹터 규칙 통과 · 구성 {html.escape(m["src"])}</span></div>'
            + f'<div class="mv2"><div><div class="t" style="color:{UP}">많이 오른 테마 · {per}</div>{"".join(row(r) for r in a.to_dict("records"))}</div>'
              f'<div><div class="t" style="color:{DOWN}">많이 내린 테마 · {per}</div>{"".join(row(r) for r in b.to_dict("records"))}</div></div>',
            unsafe_allow_html=True)


def _gc(name: str, val: str, sub: str = "", when: str = "", tone: str | None = None) -> str:
    return (f'<div class="c"><div class="n"><span>{html.escape(name)}</span><i>{html.escape(when)}</i></div>'
            f'<div class="x"{f""" style="color:{tone}" """ if tone else ""}>{val}</div><div class="s">{sub or "&nbsp;"}</div></div>')


def _gauge_cards(mn: dict) -> str:
    """계기판 숫자 카드 두 줄: 내 원칙이 보는 숫자 → 시장 온도(참고)."""
    a = []
    for name, x in mn["idx"].items():
        d = x["dist60"]
        ok = x["above60"]
        a.append(_gc(f"{name} 60일선", "-" if d is None else f"{d:+.1f}%",
                     ("위 — 본매매 가능" if ok else "아래 — 정찰병만") if ok is not None else "", "", "#15803D" if ok else ("#B45309" if ok is False else None)))
    ex = " / ".join(x["exp"] for x in mn["idx"].values())
    a.append(_gc("권장 노출", ex, "코스피 / 코스닥"))
    a.append(_gc("분산일(25일)", " / ".join("-" if x["dd"] is None else f'{x["dd"]}개' for x in mn["idx"].values()), "코스피 / 코스닥"))
    hl, hn = mn["h_last"], mn["h_net"]
    if hn is not None:
        c, t = _hl_tone("net", hn["net"])
        a.append(_gc("신고가 − 신저가", f'{hn["net"]:+.0f}', f'신고가 {hn["nh"]:.0f} · 신저가 {hn["nl"]:.0f} · <b style="color:{c}">{t}</b>', f'{pd.Timestamp(hn["date"]):%m-%d}'))
    if hl is not None:
        for lab, k, f in (("20일선 아래 비율", "down20", "{:.0f}%"), ("ADR(20일)", "adr", "{:.0f}")):
            if hl[k] == hl[k]:
                c, t = _hl_tone(k, hl[k])
                a.append(_gc(lab, f.format(hl[k]), f'<b style="color:{c}">{t}</b>', f'{pd.Timestamp(hl["date"]):%m-%d}'))
    b, g = [], load_gauge()
    dp = mn["dep"]
    if len(dp) >= 2:
        x, y = dp.iloc[-1], dp.iloc[-2]
        w = f'{pd.Timestamp(x["date"]):%m-%d}'
        for lab, k in (("예탁금", "deposit"), ("신용잔고", "credit")):
            b.append(_gc(lab, f'{x[k] / 1e4:.1f}조', f'전일 {(x[k] - y[k]) / 1e4:+.2f}조' + (f' · 예탁금의 {x["credit_ratio"]:.0f}%' if k == "credit" else ""), w))
    if g and g["ok"] is not False:
        h = g["hist"]
        for lab, k, u, dec, note in (("VKOSPI", "vkospi", "", 2, "평상시 13~20 · 30↑ 공포"), ("2종목 집중도", "top2", "%", 1, "삼성전자+하이닉스÷전체 시총")):
            s_ = h.dropna(subset=[k])
            if len(s_) >= 2:
                v, p = s_[k].iloc[-1], s_[k].iloc[-2]
                b.append(_gc(lab, f"{v:.{dec}f}{u}", f"전일 {v - p:+.{dec}f}{'%p' if u else ''} · {note}", f'{s_["date"].iloc[-1]:%m-%d}'))
        if g["turnover"]:
            t = g["turnover"]
            b.append(_gc("회전율", f'{t["v"]:.2f}%', f'전일 {t["d"]:+.2f}%p · 거래대금÷시총', t["date"]))
    fx = load_indexes().get("USDKRW=X", (data.empty_frame(), None))[0]
    s_ = data.index_summary(fx)
    if s_:
        b.append(_gc("원/달러", f'{s_["last"]:,.1f}원', f'전일 {_pv(s_["change"])}', f'{s_["date"]:%m-%d}'))
    kt = (load_ktb10() or (None, None))[0]
    if kt is not None and len(kt) >= 2:
        v, p = float(kt["close"].iloc[-1]), float(kt["close"].iloc[-2])
        b.append(_gc("국고채 10년", f"{v:.3f}%", f"전일 {v - p:+.3f}%p", f'{pd.Timestamp(kt["date"].iloc[-1]):%m-%d}'))
    if g is None:
        note = "VKOSPI·집중도 자료를 받는 중이에요"
    elif g["ok"] is False:
        note = f'계기판 자료를 쓰지 않았어요 — {g["why"]}'
    else:
        note = "판정에는 쓰지 않는 참고 숫자"
    return (f'<div class="gg-t">내 원칙이 보는 숫자<small>매수·매도 판정에 쓰는 값</small></div><div class="gg">{"".join(a)}</div>'
            f'<div class="gg-t">시장 온도<small>{html.escape(note)}</small></div><div class="gg">{"".join(b)}</div>')


def _gauge_src() -> str:
    g = load_gauge()
    return (f'<div class="hm-foot"><span>지수·종목: 네이버 · 환율: 야후 · VKOSPI·집중도·회전율'
            f'{"·예탁금·신용잔고" if load_deposits().attrs.get("src") else ""}: '
            f'<a href="{gauge.URL}" target="_blank" style="color:var(--pri-ink)">{gauge.SRC}</a>'
            + (f' ({html.escape(g["why"])})' if g else "") + '</span><span>카드 오른쪽 위 = 그 값의 기준일</span></div>')


def load_macro() -> dict:
    return swr(("macro", gauge.GAUGE_VERSION), 900, gauge.fetch_macro, first_wait=False, empty={}) or {}


def load_newsfeed():
    """국내·해외 뉴스(5분마다 뒤에서 새로 받아요). 아직 없으면 None."""
    return swr(("newsfeed", newsfeed.NEWS_VERSION), 300, newsfeed.fetch, first_wait=False)


@st.fragment(run_every=2)
def _newsfeed_wait() -> None:
    """처음 켰을 때만: 뉴스를 받는 동안 빈 칸을 보여주다가 도착하면 바로 채워요."""
    d = load_newsfeed()
    st.markdown(newsfeed.html_view(d) if d else '<div class="skel"><i></i><i></i></div>', unsafe_allow_html=True)


def _home_newsfeed() -> None:
    d = load_newsfeed()
    if d:
        st.markdown(newsfeed.html_view(d), unsafe_allow_html=True)
    else:
        _newsfeed_wait()


# ─────────────────────────── 🏠 첫 화면: 지수 위치 · 관심종목 · 텔레그램 내러티브 · 52주 신고가(계산은 homeboard.py) ───────────────────────────
HB_CSS = """<style>
@import url('https://cdn.jsdelivr.net/npm/@sun-typeface/suit@2.0.5/fonts/variable/woff2/SUIT-Variable.css');
[class*="st-key-hb_box_"],[class*="st-key-hb_box_"] :not([data-testid="stIconMaterial"]):not(.material-symbols-rounded){font-family:'SUIT Variable','Pretendard Variable',Pretendard,'Apple SD Gothic Neo','Malgun Gothic',sans-serif}
[class*="st-key-hb_box_"] [data-testid="stButton"] button p{font-size:1.02rem}
[class*="st-key-hb_box_"]{background:var(--card);border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow);padding:1.35rem 1.5rem 1.45rem;gap:1rem}
[class*="st-key-hb_box_"] [data-testid="stMarkdownContainer"]{margin-bottom:0!important}
.hb-h{display:flex;align-items:baseline;flex-wrap:wrap;gap:.15rem .6rem}.hb-h b{font-size:1.37rem;font-weight:800;color:var(--ink);letter-spacing:-.02em}
.hb-h span{font-size:0.93rem;color:var(--sub)}.stApp .hb-h a{margin-left:auto;font-size:0.97rem;font-weight:700;color:var(--pri-ink);text-decoration:none;white-space:nowrap}
.hb-2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.4rem 2.2rem}
.hb-ix{min-width:0}.hb-ix+.hb-ix{border-left:1px solid var(--line);padding-left:2.2rem}
.hb-ix .t{display:flex;align-items:baseline;gap:.55rem;font-variant-numeric:tabular-nums;flex-wrap:wrap}.hb-ix .t i{font-style:normal;font-weight:800;font-size:1.14rem;color:var(--ink)}
.hb-ix .t b{font-size:1.8rem;font-weight:800;color:var(--ink);letter-spacing:-.02em}.hb-ix .t em{font-style:normal;font-weight:800;font-size:1.16rem}
.hb-ix svg{display:block;width:100%;height:64px;margin:.5rem 0 .55rem}
.hb-say{font-size:1.1rem;font-weight:700;color:var(--ink);margin:.15rem 0 .1rem;line-height:1.45}
.hb-bar{position:relative;height:8px;border-radius:8px;background:linear-gradient(90deg,#DCE7F8,#EEF0F6 50%,#FBDFE1);margin:.35rem 0 .4rem}
.hb-bar u{position:absolute;top:-4px;width:16px;height:16px;margin-left:-8px;border-radius:50%;background:var(--ink);border:3px solid #fff;box-shadow:0 1px 4px rgba(16,24,40,.35)}
.hb-bl{display:flex;justify-content:space-between;gap:.6rem;font-size:0.9rem;color:var(--sub);font-variant-numeric:tabular-nums}
.hb-ma{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:.4rem;margin-top:.65rem}
.hb-ma div{background:#F8F9FC;border-radius:10px;padding:.4rem .55rem;font-size:0.88rem;color:var(--sub);min-width:0}.hb-ma b{display:block;font-size:1.1rem;font-variant-numeric:tabular-nums}
.hb-sec{display:flex;justify-content:space-between;align-items:baseline;font-size:1.1rem;font-weight:800;color:var(--ink);padding:0 .1rem .45rem;border-bottom:2px solid var(--line)}
.hb-sec small{font-weight:700;font-size:0.95rem}
[class*="st-key-wl_sec_"]{border:1px solid var(--line);border-radius:14px;padding:.8rem .9rem .45rem;gap:0!important}
[class*="st-key-wlr_"]{position:relative;gap:0!important}
[class*="st-key-wlr_"] [data-testid="stElementContainer"]:has([data-testid="stButton"]){position:absolute!important;inset:0;width:100%!important;height:100%!important;z-index:2}
[class*="st-key-wlr_"] [data-testid="stButton"],[class*="st-key-wlr_"] [data-testid="stButton"] button{width:100%!important;height:100%!important;min-height:0}
.stApp [class*="st-key-wlr_"] [data-testid="stButton"] button{opacity:0;cursor:pointer}
[class*="st-key-wlr_"]:has(button:focus-visible) .wl-r{outline:2px solid var(--pri);outline-offset:-2px}
[class*="st-key-wlr_"]:hover .wl-r{background:#FAFAFE}
.wl-r{display:grid;grid-template-columns:minmax(0,1fr) 84px 112px;gap:.6rem;align-items:center;padding:.6rem .5rem;border-radius:10px;border-bottom:1px solid var(--line2)}
.wl-r.on{background:var(--pri-soft)}
.wl-r b{font-size:1.14rem;font-weight:800;color:var(--ink);white-space:nowrap}.wl-r small{display:block;font-size:0.89rem;color:var(--sub);line-height:1.45}
.wl-r svg{width:84px;height:30px}.wl-r .p{text-align:right;font-variant-numeric:tabular-nums}.wl-r .p em{display:block;font-style:normal;font-weight:800;font-size:1.07rem}
.hb-new{display:inline-block;font-size:0.81rem;font-weight:800;color:#C0262E;background:#FCE4E5;border-radius:6px;padding:.05rem .4rem;margin-left:.35rem;vertical-align:1px}
.wl-d{display:flex;align-items:baseline;gap:.6rem;flex-wrap:wrap;margin-top:.3rem;font-variant-numeric:tabular-nums}.wl-d b{font-size:1.33rem;font-weight:800;color:var(--ink)}.wl-d span{font-size:0.97rem;color:var(--sub)}
.s3{background:#F8F9FC;border-radius:12px;padding:.8rem .95rem;min-width:0}.s3 h5{font-size:1.02rem!important;font-weight:800!important;margin:0 0 .4rem!important;padding:0!important;color:var(--ink)}
.s3 h5 small{font-weight:600;color:var(--sub);font-size:0.88rem;margin-left:.4rem}
.s3 ol{margin:0;padding-left:1.15rem}.s3 li{font-size:1.04rem;line-height:1.5;color:var(--ink);margin:0 0 .28rem;overflow-wrap:anywhere}.s3 li::marker{color:var(--pri);font-weight:800}
.stApp .s3 a{color:var(--ink);text-decoration:none}.stApp .s3 a:hover{color:var(--pri-ink);text-decoration:underline}.s3 li small,.s3 p{font-size:0.88rem;color:var(--sub)}.s3 p{margin:.35rem 0 0}.stApp .s3 p a{color:var(--sub);text-decoration:underline}
.tg-s{font-size:1.16rem;font-weight:700;color:var(--ink);line-height:1.5}
.tg{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 2.2rem}
.tg div.i{padding:.7rem 0;border-bottom:1px solid var(--line2);min-width:0}.tg .i b{font-size:1.13rem;font-weight:800;color:var(--ink)}.tg .i b small{font-size:0.88rem;font-weight:600;color:var(--sub);margin-left:.4rem}
.tg .i p{font-size:1.04rem;line-height:1.5;color:#374151;margin:.15rem 0 .25rem;overflow-wrap:anywhere}.tg .i span{font-size:0.89rem;color:var(--sub)}.stApp .tg .i a{color:var(--sub);text-decoration:underline}
.tg .i span em{font-style:normal;font-weight:700;color:var(--pri-ink)}
.stApp .nhl,.stApp .nhl tr,.stApp .nhl th,.stApp .nhl td{border-left:none;border-right:none;border-top:none}
.nhl{width:100%;margin:0!important;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:1.04rem}
.nhl th{font-size:0.88rem;font-weight:700;color:var(--sub);text-align:right;padding:.4rem .5rem;border-bottom:1px solid var(--line);white-space:nowrap}
.nhl td{text-align:right;padding:.5rem;border-bottom:1px solid var(--line2);white-space:nowrap;color:var(--ink)}.nhl .l{text-align:left;white-space:normal}
.stApp .nhl a{font-weight:800;color:var(--ink);text-decoration:none}.stApp .nhl a:hover{color:var(--pri-ink)}.nhl small{display:block;font-size:0.87rem;color:var(--sub)}
.hb-ch{display:flex;flex-wrap:wrap;gap:.35rem}.hb-ch span{font-size:0.93rem;font-weight:700;color:var(--ink);background:#F3F4F8;border-radius:999px;padding:.2rem .65rem}.hb-ch b{color:#C0262E}
@media(max-width:900px){.hb-2,.tg{grid-template-columns:minmax(0,1fr)}.hb-ix+.hb-ix{border-left:none;padding-left:0;border-top:1px solid var(--line);padding-top:.9rem;margin-top:.6rem}}
.wl-m,.mo{display:none!important}.hb-h.one a{margin:0}
.wl-r>div:first-child b,.nhl .l a{overflow:hidden;text-overflow:ellipsis}
@media(max-width:700px){
[class*="st-key-hb_box_"]{padding:1rem .9rem 1.05rem;gap:.75rem;border-radius:14px}
.hb-h{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:.1rem .5rem;align-items:baseline}.hb-h b{font-size:1.22rem}.hb-h span{grid-column:1/-1;grid-row:2;font-size:.82rem;line-height:1.4}.stApp .hb-h a{grid-column:2;grid-row:1;font-size:.88rem}
.hb-h.one{display:block}
.hb-ix .t{gap:.45rem}.hb-ix .t b{font-size:1.5rem}.hb-ix .t i{font-size:1.02rem}.hb-ix .t em{font-size:1.05rem;margin-left:auto}
.hb-ix svg{height:54px;margin:.35rem 0 .45rem}.hb-say{font-size:.92rem;font-weight:600;color:var(--sub)}.hb-bl{font-size:.8rem;line-height:1.4}.hb-bl span{max-width:50%}.hb-bl span:only-child{max-width:none}
.hb-ma{gap:.3rem;margin-top:.55rem}.hb-ma div{padding:.35rem .3rem;text-align:center;font-size:.76rem}.hb-ma b{font-size:.98rem}
[class*="st-key-wl_sec_"]{border:0;padding:.2rem 0 0;border-radius:0}.hb-sec{font-size:1rem;background:#F3F4F8;border:0;border-radius:8px;padding:.4rem .6rem}.hb-sec small{font-size:.84rem}
.wl-r{grid-template-columns:minmax(0,1fr) 58px 92px;gap:.1rem .5rem;padding:.7rem .3rem;border-radius:8px}.wl-r svg{width:58px;height:26px}
.wl-r b{font-size:1.05rem}.wl-r>div:first-child b{display:block}.wl-r>div:first-child>small{display:none}.wl-r>div:first-child .hb-new{margin:.1rem 0 0}.wl-r .p b{font-size:1.05rem}.wl-r .p em{font-size:.95rem}
.wl-r .wl-m{display:grid!important;grid-column:1/-1;grid-template-columns:repeat(4,minmax(0,1fr));margin-top:.45rem;background:#F8F9FC;border-radius:8px;padding:.4rem 0}.wl-r.on .wl-m{background:#fff}
.wl-m div{text-align:center;min-width:0}.wl-m div+div{border-left:1px solid var(--line)}.wl-m span{display:block;font-size:.72rem;color:var(--sub)}.wl-r .wl-m b{font-size:.88rem;font-weight:700;display:block;letter-spacing:-.03em}
.st-key-wl_open{padding:.5rem 0 .9rem;gap:.6rem!important;border-bottom:2px solid var(--line)}.st-key-wl_open .wl-d{display:none}
.s3{padding:.75rem .8rem}.s3 h5{font-size:.95rem!important}.s3 h5 small{display:block;margin:.1rem 0 0;font-size:.76rem}.s3 li{font-size:.93rem}
.hb-ch{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;margin:0 -.9rem;padding:0 .9rem}.hb-ch span{flex:0 0 auto;font-size:.84rem}
.stApp .nhl{table-layout:fixed;font-size:.98rem}.nhl .m{display:none}.nhl .mo{display:block!important}.nhl td,.nhl th{padding:.6rem .15rem;vertical-align:top}.nhl th:first-child{width:46%}.nhl th{white-space:normal;vertical-align:bottom}
.nhl .l a{display:block;white-space:nowrap;font-size:1rem}.nhl .l small{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:.8rem}.nhl .l .hb-new{float:right;margin:.1rem 0 0 .3rem;font-size:.7rem}.nhl td small.mo{font-size:.86rem;font-weight:700}
.tg-s{font-size:1.02rem}.tg .i b{font-size:1.02rem}.tg .i p{font-size:.93rem}
}
</style>"""


def _hb_head(title: str, sub: str = "", tab: str | None = None, more: str = "전체 보기 →") -> None:
    st.markdown(f'<div class="hb-h"><b>{html.escape(title)}</b><span>{html.escape(sub)}</span>'
                + (f'<a href="{_tab_url(tab)}" target="_self">{more}</a>' if tab else "") + '</div>', unsafe_allow_html=True)


def _hb_line(vals: list, ma: list, col: str, w: int = 600, hgt: int = 64) -> str:
    """지수 최근 120거래일 종가(색 선) + 60일선(회색 점선)."""
    ok = [v for v in [*vals, *ma] if v == v]
    if len(vals) < 2 or not ok:
        return ""
    lo, hi = min(ok), max(ok)
    x = lambda i: i / (len(vals) - 1) * w  # noqa: E731
    y = lambda v: 3 + (hgt - 6) * (1 - (v - lo) / ((hi - lo) or 1))  # noqa: E731
    p = lambda a: " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(a) if v == v)  # noqa: E731
    return (f'<svg viewBox="0 0 {w} {hgt}" preserveAspectRatio="none" role="img" aria-label="최근 120거래일 흐름">'
            f'<polyline points="{p(ma)}" fill="none" stroke="#9CA3AF" stroke-width="1.5" stroke-dasharray="5 4" vector-effect="non-scaling-stroke"/>'
            f'<polyline points="{p(vals)}" fill="none" stroke="{col}" stroke-width="2" stroke-linejoin="round" vector-effect="non-scaling-stroke"/></svg>')


def _hb_index() -> None:
    """① 코스피·코스닥이 52주 범위와 이동평균선에서 어디쯤인지."""
    hist, ov = load_indexes(), load_overview() or {}
    cards, day = "", None
    for nm, sym in data.MARKETS.items():
        d = hist.get(sym, (data.empty_frame(), None))[0]
        p, o = homeboard.index_pos(d), ov.get(nm) or {}
        sm = data.index_summary(d) or {}
        if not p:
            cards += f'<div class="hb-ix"><div class="t"><i>{nm}</i></div><div class="hb-say">지수 일봉을 받지 못했어요.</div></div>'
            continue
        day = p["date"]
        last = o.get("last") or p["last"]
        chg = o.get("rate") if o.get("rate") is not None else sm.get("change")
        a60 = p["ma"].get(60)
        where = "고점 가까이" if p["pos"] >= 80 else ("위쪽" if p["pos"] >= 60 else ("가운데" if p["pos"] >= 40 else ("아래쪽" if p["pos"] >= 20 else "저점 가까이")))
        say = (f'52주 범위의 {p["pos"]:.0f}% 자리({where})' + ("" if a60 is None else f' · 60일선 {"위" if a60 > 0 else "아래"}')
               + (f' · 이평선 {p["order"]}' if p["order"] else ""))
        ma = "".join(f'<div>{n}일선<b style="color:{"#6B7280" if v is None else ("#15803D" if v > 0 else "#C0262E")}">'
                     f'{"-" if v is None else f"{v:+.1f}%"}</b></div>' for n, v in p["ma"].items())
        d_ = (o.get("deal") or {})
        fl = " · ".join(f"{k} {_eok(d_[k])}" for k in ("외국인", "기관", "개인") if d_.get(k) is not None)
        cards += (f'<div class="hb-ix"><div class="t"><i>{nm}</i><b>{last:,.2f}</b><em>{_pv(chg)}</em></div>'
                  f'<div class="hb-say">{say}</div>{_hb_line(p["spark"], p["ma60"], _sign_color(p["spark"][-1] - p["spark"][0]))}'
                  f'<div class="hb-bar"><u style="left:{p["pos"]:.1f}%"></u></div>'
                  f'<div class="hb-bl"><span>저점 {p["lo"]:,.0f} ({p["lo_date"]:%y.%m.%d}) {p["from_lo"]:+.1f}%</span>'
                  f'<span style="text-align:right">고점 {p["hi"]:,.0f} ({p["hi_date"]:%y.%m.%d}) {p["from_hi"]:+.1f}%</span></div>'
                  f'<div class="hb-ma">{ma}</div>' + (f'<div class="hb-bl" style="margin-top:.55rem"><span>{fl}</span></div>' if fl else "") + '</div>')
    _hb_head("지수 위치", f"{day:%m/%d} 기준 · 선은 최근 120거래일, 점선은 60일선" if day is not None else "", "🏛️ 지수·수급")
    st.markdown(f'<div class="hb-2">{cards}</div>', unsafe_allow_html=True)


# ── ② 관심종목 ──
@st.cache_resource(show_spinner=False)
def _watch_db() -> dict:
    """모든 접속이 같이 쓰는 관심종목 한 벌. 켜질 때 GitHub의 최신 파일을 먼저 봐요.
    user_watch.json을 저장소에서 직접 고쳤으면 아래 날짜도 바꿔요: 함수 글이 바뀌어야 켜져 있던 서버가 옛 목록을 버리고 다시 읽어요.
    (목록 고친 날: 2026-12-31 텔레그램 채널 9개 추가)"""
    tok, d = _secret("GITHUB_TOKEN"), None
    if tok and not data.MOCK:
        d = reports.fetch_github_json(homeboard.WATCH_NAME, tok, _secret("GITHUB_REPO", "kimgun124-boop/very"), _secret("GITHUB_BRANCH") or None)
    return {"d": homeboard.normalize(d) if isinstance(d, dict) else homeboard.load_local()}


def _watch_save() -> tuple[bool, str]:
    d = _watch_db()["d"]
    homeboard.save_local(d)
    tok = _secret("GITHUB_TOKEN")
    if not tok:
        return True, "이 서버에만 저장했어요(GITHUB_TOKEN이 없어서 앱을 다시 켜면 사라질 수 있어요)."
    return reports.save_github(d, tok, _secret("GITHUB_REPO", "kimgun124-boop/very"), _secret("GITHUB_BRANCH") or None, path=homeboard.WATCH_NAME)


def _wl_done(msg: str) -> None:
    ok, why = _watch_save()
    st.session_state["wl_msg"] = (ok, msg if ok and "GitHub" in why and "저장했어요" in why and "이 서버" not in why else f"{msg} {why}")
    _rerun_frag()


def _wl_unlock() -> bool:
    """첫 화면은 링크를 아는 누구나 보니까, 넣고 빼기는 앱 주인만(내 보유와 같은 비밀번호)."""
    if _is_owner() or _pin_open():
        return True
    cfg, ip = holdings.load_settings(), _client_ip()
    if not holdings.has_password(cfg):
        st.info("먼저 ‘내 계좌 › 보유 점검’에서 비밀번호를 만들어 주세요. 그 비밀번호로 여기도 열려요.")
        return False
    st.caption("첫 화면은 링크를 아는 사람 모두 봐서, 고치기는 앱 주인만 할 수 있어요. ‘내 보유’와 같은 비밀번호예요.")
    ok_try, wait, _ = security.status("hold", ip)
    if not ok_try:
        st.error(f"지금은 비밀번호를 받지 않아요. {wait // 60 + 1}분 뒤에 다시 해 주세요.")
        return False
    with st.form("wl_unlock", clear_on_submit=True, border=False):
        a, b = st.columns([3, 1])
        pw = a.text_input("비밀번호", type="password", label_visibility="collapsed", placeholder="비밀번호")
        go = b.form_submit_button("열기", type="primary", width="stretch")
    if go and pw:
        if holdings.check_password(cfg, pw) or security.owner_key_ok(pw, _secret("OWNER_KEY")):
            security.success("hold", ip)
            _sec_log("관심종목 고치기 열기", ip, True)
            _rehash_if_old(cfg, pw)
            st.session_state.update(hold_unlocked=True, hold_seen=time.time())
            _rerun_frag()
        if holdings._check(pw, _ports_pin()):
            security.success("hold", ip)
            _sec_log("관심종목 고치기 열기(간편)", ip, True)
            st.session_state["port_open"] = time.time()
            _rerun_frag()
        _sec_log("관심종목 비밀번호", ip, False)
        st.error(security.fail("hold", ip, _alert_hook(), "관심종목 비밀번호") or "비밀번호가 달라요.")
    return False


_ETF_NAMES_FAIL = {"t": 0.0}                 # ETF 목록을 못 받았을 때 매 키 입력마다 다시 두드리지 않게
ETF_BRAND = {"코덱스": "kodex", "타이거": "tiger", "라이즈": "rise", "에이스": "ace", "키움": "kiwoom",
             "플러스": "plus", "하나로": "hanaro", "히어로즈": "heroes"}      # 운용사 브랜드를 한글로 쳐도 찾게


def load_etf_names(block: bool = True) -> dict[str, str]:
    """관심종목 검색용 ETF {코드: 이름}: 국내 상장 ETF 전부(6시간 기억). 못 받으면 📦 ETF 탭의 목록으로, 그것도 없으면 빈 칸이에요(주식 검색은 그대로 돼요)."""
    def load():
        got = data.fetch_etf_names()
        if not got:
            raise RuntimeError("ETF 목록을 받지 못했어요")      # 빈 목록을 6시간 기억하지 않게 → swr가 1분 뒤 다시
        return {x["code"]: x["name"] for x in got}
    got = None
    if time.time() - _ETF_NAMES_FAIL["t"] > 60:
        try:
            got = swr(("etf_names", "v1"), 21600, load, "ETF 목록을 불러오는 중이에요.", first_wait=block, empty={})
        except Exception:  # noqa: BLE001
            _ETF_NAMES_FAIL["t"] = time.time()
    if got:
        return got
    if not block:                    # 홈 화면은 ETF 목록을 기다리지 않아요(받으면 다시 그려요)
        return {}
    try:
        return {x["code"]: x["name"] for x in load_etf_items()[0]}
    except Exception:  # noqa: BLE001
        return {}


def _wl_editor(df: pd.DataFrame) -> None:
    if not _wl_unlock():
        return
    D = _watch_db()["d"]
    info = {r["code"]: r for r in df.drop_duplicates("code")[["code", "name", "sector", "group"]].to_dict("records") if data.is_kr(r["code"])}
    names = {**{u["code"]: u["name"] for u in (load_universe() or [])}, **{c: r["name"] for c, r in info.items()}}
    what = st.segmented_control("고칠 것", ["종목 넣기", "빼기 · 분야 바꾸기", "텔레그램 채널"], default="종목 넣기", key="wl_what", label_visibility="collapsed") or "종목 넣기"
    secs = homeboard.sectors(D)
    if what == "종목 넣기":
        q = st.text_input("종목 검색", placeholder="종목 이름이나 코드 — 예: 삼현, 468530, KODEX 200", key="wl_q").strip().lower()
        if not q:
            return
        etf = {c: n for c, n in load_etf_names().items() if c not in names}      # 주식과 코드가 겹치는 건 없지만 혹시 겹치면 주식 이름을 써요
        qs = {q, *(q.replace(k, v) for k, v in ETF_BRAND.items() if k in q)}
        rank = lambda pool: sorted((c for c, n in pool.items() if any(x in str(n).lower() or c.lower().startswith(x) for x in qs)),     # noqa: E731
                                   key=lambda c: (str(pool[c]).lower() not in qs, len(str(pool[c])), pool[c]))
        hit = [*rank(names)[:25], *rank(etf)[:25]]                  # 주식 25 + ETF 25 — 한쪽이 많아도 다른 쪽이 밀려나지 않게
        names = {**etf, **names}
        hit.sort(key=lambda c: str(names[c]).lower() not in qs)      # 이름이 똑같은 것은 맨 앞(나머지 순서는 그대로)
        if not hit:
            st.caption("찾는 종목이 없어요. 코스피·코스닥 종목과 국내 상장 ETF를 넣을 수 있어요." + ("" if etf else " (ETF 목록은 지금 받지 못했어요. 잠시 뒤 다시 해 보세요.)"))
            return
        a, b, c = st.columns([1.4, 1.2, .7], vertical_alignment="bottom")
        code = a.selectbox("종목", hit, format_func=lambda x: f"{names[x]} · {x}" + (" · ETF" if x in etf else ""), key=f"wl_pick_{q}")
        r = info.get(code) or {}
        g_, s_ = (re.sub(r"\([^)]*\)", "", str(r.get(k) or "")).strip() for k in ("group", "sector"))
        bad = ("", "기타", "기타 업종", "신규상장", "nan", "None")
        want = (["ETF"] if code in etf                                    # ETF는 'ETF' 칸으로(분야는 아래에서 바꿀 수 있어요)
                else [x for x in (g_, s_) if x in secs]                  # 이미 쓰는 분야가 있으면 그 칸으로
                or ([g_] if code in set(ALL_CODES) and g_ not in bad else []) or [x for x in (s_, g_) if x not in bad] or ["기타"])
        auto = want[0]
        opts = list(dict.fromkeys([auto, *secs, *(x for x in SECTOR_ORDER if "해외" not in x)]))
        sec_ = b.selectbox("분야", opts, key=f"wl_secpick_{code}", accept_new_options=True, help="보드 분류로 자동으로 골라 둬요. 새 이름을 직접 써도 돼요.")
        if c.button("넣기", type="primary", key="wl_add", width="stretch"):
            err = homeboard.add_stock(D, code, names[code], sec_ or auto)
            if err:
                st.warning(err)
            else:
                st.session_state["wl_sel"] = code
                _wl_done(f"{names[code]}을(를) 넣었어요.")
    elif what == "텔레그램 채널":
        st.caption("공개 채널만 읽을 수 있어요(t.me/s/채널이름이 열리는 곳). 지금: " + (" · ".join(f"{x['name']}(@{x['id']})" for x in D["channels"]) or "없음"))
        a, b, c = st.columns([1.5, 1, .7], vertical_alignment="bottom")
        raw = a.text_input("채널 주소", placeholder="예: https://t.me/awake_schedule", key="wl_ch")
        nm = b.text_input("보일 이름", placeholder="비우면 채널 이름", key="wl_chn").strip()
        if c.button("넣기", type="primary", key="wl_chadd", width="stretch"):
            cid = homeboard.channel_id(raw)
            if not cid:
                st.warning("채널 주소를 확인해 주세요. 초대 링크(t.me/+…)로 들어가는 비공개 채널은 읽을 수 없어요.")
            elif any(x["id"].lower() == cid.lower() for x in D["channels"]):
                st.warning("이미 있는 채널이에요.")
            elif len(D["channels"]) >= homeboard.MAX_CHANNELS:
                st.warning(f"채널은 {homeboard.MAX_CHANNELS}개까지예요.")
            else:
                try:
                    ok = data.MOCK or bool(tracker.fetch_tg(cid))
                except Exception:  # noqa: BLE001
                    ok = False
                if not ok:
                    st.warning("이 채널의 글을 읽지 못했어요. 미리보기를 꺼 둔 채널이거나 비공개 채널일 수 있어요.")
                else:
                    D["channels"].append({"id": cid, "name": nm[:30] or cid})
                    _wl_done(f"{nm or cid} 채널을 넣었어요.")
        if D["channels"]:
            out = st.pills("뺄 채널", [x["id"] for x in D["channels"]], selection_mode="multi", key="wl_chrm",
                           format_func=lambda i: next((x["name"] for x in D["channels"] if x["id"] == i), i))
            if out and st.button(f"채널 {len(out)}개 빼기", key="wl_chrm_go"):
                D["channels"] = [x for x in D["channels"] if x["id"] not in out]
                _wl_done("채널을 뺐어요.")
    elif D["stocks"]:
        nm_of = {x["code"]: x["name"] for x in D["stocks"]}
        out = st.pills("종목을 누르세요(여러 개 가능)", list(nm_of), selection_mode="multi", key="wl_rm", format_func=lambda c_: nm_of.get(c_, c_))
        if out:
            a, b, c = st.columns([1.4, .8, .8], vertical_alignment="bottom")
            sec_ = a.selectbox("옮길 분야", list(dict.fromkeys([*secs, *(x for x in SECTOR_ORDER if "해외" not in x)])), key="wl_mv", accept_new_options=True)
            if b.button("분야 옮기기", key="wl_mv_go", width="stretch") and sec_:
                for x in D["stocks"]:
                    if x["code"] in out:
                        x["sector"] = sec_.strip()[:20]
                _wl_done(f"{len(out)}종목을 ‘{sec_}’(으)로 옮겼어요.")
            if c.button(f"{len(out)}종목 빼기", key="wl_rm_go", width="stretch"):
                D["stocks"] = [x for x in D["stocks"] if x["code"] not in out]
                _wl_done(f"{len(out)}종목을 뺐어요.")
    else:
        st.caption("뺄 종목이 없어요.")


def _wl_rows(df: pd.DataFrame, histories: dict, quotes: dict) -> list[dict]:
    """관심종목의 시세·52주 고점까지·수급. 보드 표에 있는 종목은 그 숫자를 그대로 써서 다른 화면과 값이 같아요."""
    S = _watch_db()["d"]["stocks"]
    codes = tuple(x["code"] for x in S)
    if not codes:
        return []
    q = {c: quotes.get(c) for c in codes}
    miss = tuple(c for c in codes if not q[c])
    if miss:
        q.update({c: v for c, v in (load_quotes(miss)[0] or {}).items() if v})
    arr = _scan_store()["arr"]
    hs = {c: histories[c][1] if histories.get(c) and histories[c][1] is not None and len(histories[c][1]) else (data.arr_df(arr[c]) if arr.get(c) is not None else None) for c in codes}
    miss = tuple(c for c in codes if hs[c] is None)
    if miss:
        got = swr(("wl_hist", miss), 1800, lambda: data.fetch_histories(miss), first_wait=False, empty={}) or {}
        hs.update({c: v[1] for c, v in got.items() if v and v[1] is not None and len(v[1])})
    fl = swr(("wl_flow", codes), 600, lambda: data.fetch_stock_trends(codes), first_wait=False, empty={}) or {}
    b = df[df["code"].isin(codes)].drop_duplicates("code").set_index("code")
    out = []
    for x in S:
        c, qq, h = x["code"], q.get(x["code"]) or {}, hs.get(x["code"])
        num = lambda k, c=c: float(b.at[c, k]) if c in b.index and k in b.columns and pd.notna(b.at[c, k]) else None  # noqa: E731
        price, chg, hi = num("price") or qq.get("price"), num("change"), num("high52")
        if chg is None and price and qq.get("prev"):
            chg = (price / qq["prev"] - 1) * 100
        cl, dsh = [], num("days_since_high")
        if h is not None and len(h):
            t = pd.to_datetime(h["date"])
            y = h[t >= t.iloc[-1] - pd.Timedelta(days=364)]
            if hi is None:
                hi = max(float(y["high"].max()), float(qq.get("high") or 0))
            cl = [float(v) for v in h["close"].tail(60)]
            if price and cl:
                cl = [*cl[:-1], price] if t.iloc[-1].date() == data.now_kst().date() else [*cl, price]
        s = data.trend_summary(fl.get(c))
        ex = {"rs": num("rs"), "lo": None, "m1": None, "m3": None, "ma60": None, "pace": None, "frg5": s.get("flow5_외국인"), "inst5": s.get("flow5_기관")}
        if h is not None and len(h) and price:
            c_ = h["close"].astype(float)
            ex.update(lo=float(y["low"].min()), m1=(price / float(c_.iloc[-22]) - 1) * 100 if len(c_) > 22 else None, m3=(price / float(c_.iloc[-64]) - 1) * 100 if len(c_) > 64 else None,
                      ma60=(price / float(c_.tail(60).mean()) - 1) * 100 if len(c_) >= 60 else None,
                      pace=holdings.volume_pace(qq.get("volume"), _vol50(h), data.now_kst(), qq.get("status")))
        out.append({**x, **ex, "price": price, "chg": chg, "hi": hi, "to_hi": (price / hi - 1) * 100 if price and hi else None, "new": bool(hi and (qq.get("high") or 0) >= hi * 0.9995 and dsh in (0, None)),
                    "spark": cl, "flow": fl.get(c), "fs": s, "q": q.get(c), "hs": h,
                    "f5": (s["flow5_외국인"] or 0) + (s["flow5_기관"] or 0) if s.get("flow5_외국인") is not None and s.get("flow5_기관") is not None else None})
    return out


def _wl_ai(code: str, name: str, items: list[dict]) -> list[str]:
    """AI 3줄(열쇠가 있을 때만). 기사가 바뀌었을 때 종목마다 1시간에 한 번까지만 뒤에서 새로 써요."""
    key = _secret("ANTHROPIC_API_KEY")
    if not key or data.MOCK or not items:
        return []
    M = _memo_store().setdefault("wl_ai", {})
    it = M.setdefault(code, {"sig": "", "t": 0.0, "lines": [], "busy": False})
    sig = "|".join(x["url"] for x in items[:12])
    if sig != it["sig"] and time.time() - it["t"] > 3600 and not it["busy"]:
        it.update(busy=True, t=time.time())

        def work():
            try:
                got = homeboard.ai_news(key, name, items)
                if got:
                    it.update(lines=got, sig=sig)
            finally:
                it["busy"] = False
        threading.Thread(target=work, daemon=True).start()
    return it["lines"]


def _wl_news(rows: list[dict]) -> dict:
    codes = tuple((r["code"], r["name"]) for r in rows)

    def load():
        from concurrent.futures import ThreadPoolExecutor as _TPE
        if data.MOCK:
            return {c: holdings.mock_gather(c, n).get("news") or [] for c, n in codes}
        with _TPE(6) as ex:
            got = dict(zip([c for c, _ in codes], ex.map(lambda t: holdings.naver_news(t[0], 12), codes)))
        if not any(got.values()):
            raise RuntimeError("뉴스를 받지 못했어요")          # 지난 뉴스를 그대로 두고 1분 뒤 다시
        return got
    return swr(("wl_news", codes), 600, load, first_wait=False, empty={}) or {}


def _wl_detail(r: dict, news: dict):
    """고른 종목: 숫자 칸 → 1년 차트(자리만 돌려줘요) → 뉴스 3줄 · 수급 3줄."""
    e = html.escape
    st.markdown(f'<div class="wl-d"><b>{e(r["name"])}</b><span>{r["code"]} · {e(r["sector"])}</span>'
                + (f'<b>{r["price"]:,.0f}원</b>{_pv(r["chg"])}' if r["price"] else "")
                + '</div>', unsafe_allow_html=True)
    slot = st.container() if _phone() else None              # 휴대폰: 차트가 맨 먼저
    won = lambda v: "-" if v is None else f"{v:,.0f}"  # noqa: E731
    st.markdown(_facts([
        ("52주 고점", won(r["hi"]), None), ("고점 대비", _pctf(r["to_hi"]), r["to_hi"]), ("52주 저점", won(r["lo"]), None),
        ("1개월", _pctf(r["m1"]), r["m1"]), ("3개월", _pctf(r["m3"]), r["m3"]), ("60일선 대비", _pctf(r["ma60"]), r["ma60"]),
        ("RS", "-" if r["rs"] is None else f"{r['rs']:.0f}", None), ("거래량", "-" if r["pace"] is None else f"평소 {r['pace']:.1f}배", None),
        ("외인+기관 5일", "-" if r["f5"] is None else homeboard._won(r["f5"]), r["f5"])]), unsafe_allow_html=True)
    slot = slot or st.container()
    items, got = news.get(r["code"]) or [], r["code"] in news
    pick = homeboard.pick_news(items, r["name"])
    ai = _wl_ai(r["code"], r["name"], items)
    link = lambda x, t: f'<a href="{e(x["url"])}" target="_blank" rel="noopener">{e(t)}</a>'  # noqa: E731
    if ai:
        n = ("<ol>" + "".join(f"<li>{e(x)}</li>" for x in ai) + "</ol><p>원문: " + " · ".join(link(x, f'{x["source"]} {x["time"]}') for x in pick) + "</p>")
    elif pick:
        n = "<ol>" + "".join(f'<li>{link(x, x["title"])}<br><small>{e(x["source"])} · {e(x["time"])}</small></li>' for x in pick) + "</ol>"
    else:
        n = f'<p>{"받은 기사가 없어요." if got else "뉴스를 받는 중이에요."}</p>'
    fl = homeboard.flow_lines(r["flow"], r["fs"])
    f = "<ol>" + "".join(f"<li>{e(x)}</li>" for x in fl) + "</ol>" if fl else "<p>수급을 받는 중이거나 아직 없는 종목이에요.</p>"
    st.markdown(f'<div class="hb-2" style="gap:.7rem"><div class="s3"><h5>뉴스 3줄<small>{"AI 요약 · 기사 제목과 앞부분 기준" if ai else "네이버 증권 최신 기사"}</small></h5>{n}</div>'
                f'<div class="s3"><h5>수급 3줄<small>순매수 수량×종가로 계산한 추정 금액</small></h5>{f}</div></div>', unsafe_allow_html=True)
    return slot


def _wl_cells(r: dict) -> str:
    """휴대폰 목록의 둘째 줄: 모든 종목이 같은 자리에 같은 숫자."""
    return ('<div class="wl-m">' + "".join(f'<div><span>{k}</span><b{"" if not s or pd.isna(s) else f" style=color:{UP if s > 0 else DOWN}"}>{v}</b></div>' for k, v, s in r) + "</div>")


# ── ② 관심종목 보드(브라우저 안에서 도는 화면: watchboard.py) ──
WB_KEY = "wl_board"
WB_TAIL = 3                                  # 최근 봉 3개는 1분마다 새로, 그 앞(지난 봉)은 한 번만 보내요
_WL_FULL: dict = {}                          # 코드 → (받은 시각, 일봉 표)
_WL_SAVE = {"lock": threading.Lock(), "dirty": False, "run": False, "res": None}


def _wb_sector_hint(g, s) -> str:
    bad = ("", "기타", "기타 업종", "신규상장", "nan", "None")
    g_, s_ = (re.sub(r"\([^)]*\)", "", str(x or "")).strip() for x in (g, s))
    return g_ if g_ not in bad else (s_ if s_ not in bad else "")


def _wb_index(df: pd.DataFrame) -> dict:
    """검색용 전체 목록(코스피·코스닥 전 종목 + 국내 상장 ETF). 목록이 바뀔 때만 다시 만들어요."""
    memo = _memo_store()
    uni, etf = load_universe() or [], load_etf_names(block=False)
    sig = (len(uni), len(etf), len(df))
    got = memo.get("wb_index")
    if got and got["sig"] == sig:
        return got
    info = {r["code"]: r for r in df.drop_duplicates("code")[["code", "name", "sector", "group"]].to_dict("records") if data.is_kr(r["code"])}
    names = {**{u["code"]: u["name"] for u in uni}, **{c: r["name"] for c, r in info.items()}}
    etf = {c: n for c, n in etf.items() if c not in names}
    codes = [*names, *etf]
    ver = hashlib.md5(("|".join(codes) + f"#{len(codes)}").encode()).hexdigest()[:10]
    out = {"sig": sig, "ver": ver, "c": codes, "n": [*names.values(), *etf.values()], "k": "S" * len(names) + "E" * len(etf),
           "h": [_wb_sector_hint(info[c]["group"], info[c]["sector"]) if c in info else "" for c in names] + [""] * len(etf),
           "names": {**names, **etf}}
    memo["wb_index"] = out
    memo["wb_names"] = out["names"]
    return out


def _wb_full(codes: tuple) -> dict:
    """관심종목 5년 안팎 일봉(뒤에서 받아 둬요). 아직 못 받은 종목은 빠져요 → 그동안은 보드의 1년치 일봉을 써요."""
    def load():
        need = [c for c in codes if c not in _WL_FULL or time.time() - _WL_FULL[c][0] > 3000]

        def one(c):
            b = data.fetch_chart_full(c)
            if b is not None and len(b) > 30:
                _WL_FULL[c] = (time.time(), b.tail(1300).reset_index(drop=True))
        if need:
            from concurrent.futures import ThreadPoolExecutor as _TPE
            with _TPE(4) as ex:
                list(ex.map(one, need))
            if not any(c in _WL_FULL for c in need):
                raise RuntimeError("긴 일봉을 받지 못했어요")          # 1분 뒤 다시
        return True
    swr(("wl_full", codes), 3600, load, first_wait=False, empty=None)
    return {c: _WL_FULL[c][1] for c in codes if c in _WL_FULL}


def _wb_pack(bars: pd.DataFrame | None) -> dict | None:
    import lwchart
    if bars is None or bars.empty:
        return None
    p = lwchart.pack(bars.dropna(subset=["open", "high", "low", "close"]))
    return {"t": p["t"], **{k: [int(round(x)) for x in p[k]] for k in ("o", "h", "l", "c", "v")}} if p["t"] else None


def _wb_f(v, d: int = 2):
    try:
        return None if v is None or v != v or abs(v) == float("inf") else round(float(v), d)
    except (TypeError, ValueError):
        return None


def _wb_trades() -> tuple[dict, bool]:
    """👥 포트폴리오 매매를 관심종목 차트에 찍을 모양으로(잠금을 푼 화면에만 보내요).
    → ({코드: {"tr": [[yyyymmdd, 'b'|'s', 가격, 수량, 사람]], "avg": [[사람, 평단, 수량]]}}, 두 사람 이상인지)"""
    try:
        if data.MOCK:
            store = _ports_mock()
        elif _secret("GITHUB_TOKEN"):
            store = swr(("wb_ports",), 20, lambda: _ports_remote().load()[0], empty=None)
        else:
            store = None
    except Exception as e:  # noqa: BLE001 — 장부를 못 열어도 차트는 그대로
        _log_tab_err("관심종목 차트 매매 표시", e)
        store = None
    if not store or not store.get("trades"):
        return {}, False
    out: dict = {}
    for tr in store["trades"]:
        try:
            d = int(str(tr["date"])[:10].replace("-", ""))
            out.setdefault(str(tr["code"]), {"tr": [], "avg": []})["tr"].append(
                [d, "b" if tr["side"] == "buy" else "s", round(float(tr["price"]), 2), int(tr["qty"]), str(tr["who"])])
        except (KeyError, TypeError, ValueError):
            continue
    people = sorted({str(tr.get("who")) for tr in store["trades"]})
    for who in people:
        for code, x in ports.entries(store, who).items():
            if x["qty"] > 0 and code in out:
                out[code]["avg"].append([who, round(float(x["avg"]), 2), int(x["qty"])])
    for v in out.values():
        v["tr"].sort(key=lambda r: r[0])
    return out, len(people) > 1


def _wb_payload(df: pd.DataFrame, rows: list[dict], news: dict, locked: bool) -> dict:
    ss = st.session_state
    trd, trw = _wb_trades() if not locked else ({}, False)
    try:
        cache = st.session_state[WB_KEY].cache
    except Exception:  # noqa: BLE001
        cache = None
    cache = cache if isinstance(cache, dict) else {}
    have = cache.get("have") if isinstance(cache.get("have"), dict) else {}
    full = _wb_full(tuple(r["code"] for r in rows))
    stocks, hist = [], {}
    for r in rows:
        code, e = r["code"], news.get(r["code"])
        items = e or []
        pick = homeboard.pick_news(items, r["name"])
        ai = _wl_ai(code, r["name"], items)
        bars = full.get(code)
        if bars is None:
            bars = r.get("hs")
        try:
            pk = _wb_pack(data.chart_with_live(bars, r["q"], "일봉")) if bars is not None and len(bars) else None
        except Exception as e:  # noqa: BLE001
            pk = None                                          # 이 종목 차트만 비워요(나머지는 그대로)
            _log_tab_err("홈·관심종목 봉", e)
        tail = None
        if pk:
            n = max(0, len(pk["t"]) - WB_TAIL)
            h = {k: v[:n] for k, v in pk.items()}
            tail = {k: v[n:] for k, v in pk.items()}
            key = f"{n}|{h['t'][0] if n else 0}|{h['t'][-1] if n else 0}|{h['c'][-1] if n else 0}"
            if have.get(code) != key:
                hist[code] = {"key": key, "d": h}
        stocks.append({
            "code": code, "name": r["name"], "sector": r["sector"], "price": _wb_f(r["price"], 2), "chg": _wb_f(r["chg"]), "hi": _wb_f(r["hi"], 0), "lo": _wb_f(r["lo"], 0),
            "to_hi": _wb_f(r["to_hi"]), "m1": _wb_f(r["m1"]), "m3": _wb_f(r["m3"]), "ma60": _wb_f(r["ma60"]), "rs": _wb_f(r["rs"], 0), "pace": _wb_f(r["pace"]),
            "f5": _wb_f(r["f5"], 1), "new": bool(r["new"]), "spark": [v for v in (_wb_f(v, 1) for v in r["spark"]) if v is not None], "tail": tail,
            "news": [{"t": x["title"], "u": x["url"], "s": x["source"], "tm": x["time"]} for x in pick], "ai": ai or [],
            "newsState": "ok" if items else ("none" if code in news else "wait"), "flow": homeboard.flow_lines(r["flow"], r["fs"]),
            **({"tr": trd[code]["tr"], "avg": trd[code]["avg"], "trw": trw} if code in trd else {})})
    idx = _wb_index(df)
    msg = ss.pop("wl_wb_msg", None)
    res = _WL_SAVE.get("res")
    if res:
        _WL_SAVE["res"] = None
        if not res[0]:                                         # 뒤에서 저장하다 실패했으면 알려 줘요
            msg = (False, f"저장에 실패했어요. {res[1]}")
    return {"v": 1, "ack": ss.get("wl_ack", 0), "locked": locked, "phone": _phone(), "sel": ss.get("wl_sel"), "stocks": stocks, "hist": hist,
            "index": None if cache.get("idx") == idx["ver"] else {k: idx[k] for k in ("ver", "c", "n", "k", "h")},
            "msg": {"id": time.time_ns(), "ok": msg[0], "text": msg[1]} if msg else None}


def _wb_save_async() -> None:
    """고친 관심종목을 뒤에서 저장해요(GitHub 저장이 1~2초 걸려도 화면은 기다리지 않아요)."""
    D = _watch_db()["d"]
    homeboard.save_local(D)
    snap, tok = json.loads(json.dumps(D)), _secret("GITHUB_TOKEN")
    repo, br = _secret("GITHUB_REPO", "kimgun124-boop/very"), _secret("GITHUB_BRANCH") or None
    S = _WL_SAVE
    with S["lock"]:
        S["dirty"], S["snap"] = True, (snap, tok, repo, br)
        if S["run"]:
            return
        S["run"] = True

    def work():
        while True:
            with S["lock"]:
                if not S["dirty"]:
                    S["run"] = False
                    return
                S["dirty"] = False
                d, tok_, repo_, br_ = S["snap"]
            try:
                S["res"] = reports.save_github(d, tok_, repo_, br_, path=homeboard.WATCH_NAME) if tok_ else (True, "")
            except Exception as ex:  # noqa: BLE001
                S["res"] = (False, f"({type(ex).__name__})")
    threading.Thread(target=work, daemon=True).start()


def _wb_apply(v: dict) -> tuple[bool, str]:
    """브라우저가 보낸 새 모양(분야별 종목 순서)을 확인하고 저장. 서버가 다시 한 번 검사해요."""
    D = _watch_db()["d"]
    old = {x["code"]: x for x in D["stocks"]}
    memo = _memo_store()
    seen = memo.setdefault("wb_seen", {})                  # 관심종목이었던 적 있는 코드(뺐다가 되돌리기 위해)
    seen.update({c: x["name"] for c, x in old.items()})
    known = {**(memo.get("wb_names") or {}), **seen}
    sent = v.get("names") if isinstance(v.get("names"), dict) else {}
    out, seen = [], set()
    for g in v.get("layout") or []:
        if not isinstance(g, dict):
            continue
        sec = re.sub(r"\s+", " ", str(g.get("s") or "")).strip()[:20] or "기타"
        for code in g.get("c") or []:
            code = str(code)
            if code in seen or not re.fullmatch(r"[0-9][0-9A-Z]{5}", code):
                continue
            if code not in old and known and code not in known:
                continue                                   # 목록에 없는 코드는 넣지 않아요
            seen.add(code)
            out.append({"code": code, "name": old[code]["name"] if code in old else str(known.get(code) or sent.get(code) or code)[:30], "sector": sec})
    if len(out) > homeboard.MAX_STOCKS:
        return False, f"관심종목은 {homeboard.MAX_STOCKS}개까지예요."
    D["stocks"] = out
    _wb_save_async()
    return True, ""


def _wb_on_act() -> None:
    """컴포넌트가 보낸 일(고치기 · 잠금 풀기). 화면은 이미 바뀌어 있고, 여기서는 확인하고 저장만 해요."""
    ss = st.session_state
    try:
        v = ss[WB_KEY].act
    except Exception:  # noqa: BLE001
        return
    if not isinstance(v, dict):
        return
    try:
        ss["wl_ack"] = int(v.get("seq") or 0)
    except (TypeError, ValueError):
        return
    if v.get("op") == "unlock":
        ss["wl_unlock_open"] = True
    elif v.get("op") == "layout":
        if not (_is_owner() or _pin_open()):                # 브라우저 말만 믿지 않아요: 잠금이 풀려 있어야 저장해요
            ss["wl_wb_msg"] = (False, "잠금이 풀려 있지 않아서 저장하지 않았어요. 비밀번호를 넣고 다시 해 주세요.")
            ss["wl_unlock_open"] = True
            return
        ok, why = _wb_apply(v)
        if not ok:
            ss["wl_wb_msg"] = (False, why)


def _hb_watch_board(df: pd.DataFrame, histories: dict, quotes: dict):
    """② 관심종목: 누르면 바로(0.1초 안) 차트·뉴스·수급, 끌어서 옮기기, 검색해서 한 번에 넣기."""
    import watchboard
    ss = st.session_state
    a, b = st.columns([4, 1], vertical_alignment="center")
    with a:
        _hb_head("관심종목", "누르면 바로 차트·뉴스·수급 · 끌어서 옮기고, 검색해서 한 번에 넣어요")
    if b.button("닫기" if ss.get("wl_edit") else "채널 편집", key="wl_edit_go", icon=":material/close:" if ss.get("wl_edit") else ":material/edit:", width="stretch"):
        ss["wl_edit"] = not ss.get("wl_edit")
        _rerun_frag()
    if ss.get("wl_msg"):
        ok, m = ss.pop("wl_msg")
        (st.success if ok else st.error)(m)
    if ss.get("wl_edit"):
        with st.container(border=True, key="wl_editor"):
            _wl_editor(df)
    unlocked = _is_owner() or _pin_open()
    if ss.get("wl_unlock_open"):
        if unlocked:
            ss.pop("wl_unlock_open", None)
        else:
            with st.container(border=True, key="wl_unlock_box"):
                if _wl_unlock():
                    ss.pop("wl_unlock_open", None)
                elif st.button("닫기", key="wl_unlock_x"):
                    ss.pop("wl_unlock_open", None)
                    _rerun_frag()
    rows = _wl_rows(df, histories, quotes)
    news = _wl_news(rows) if rows else {}
    payload = _wb_payload(df, rows, news, locked=not (_is_owner() or _pin_open()))
    watchboard.component()(key=WB_KEY, data=payload, on_act_change=_wb_on_act)
    return None, None


def _hb_watch(df: pd.DataFrame, histories: dict, quotes: dict):
    """② 관심종목. 새 보드(브라우저에서 도는 화면)가 안 되는 서버면 예전 화면으로."""
    try:
        import watchboard
        ok = watchboard.available()
    except Exception as e:  # noqa: BLE001
        _log_tab_err("홈·관심종목 보드 불러오기", e)
        ok = False
    if ok:
        try:
            return _hb_watch_board(df, histories, quotes)
        except Exception as e:  # noqa: BLE001
            _log_tab_err("홈·관심종목 보드", e)
            st.caption(f"새 관심종목 화면을 그리지 못해 예전 화면으로 보여줘요({type(e).__name__}).")
    return _hb_watch_classic(df, histories, quotes)


def _hb_watch_classic(df: pd.DataFrame, histories: dict, quotes: dict):
    """(예전 화면, 컴포넌트가 안 될 때만) ② 관심종목: 분야별 카드 → 고른 종목 3줄 요약. (차트를 그릴 자리, 고른 종목)을 돌려줘요."""
    ss = st.session_state
    a, b = st.columns([4, 1], vertical_alignment="center")
    with a:
        _hb_head("관심종목", "종목을 누르면 1년 차트와 뉴스·수급이 나와요")
    if b.button("닫기" if ss.get("wl_edit") else "종목 편집", key="wl_edit_go", icon=":material/close:" if ss.get("wl_edit") else ":material/edit:", width="stretch"):
        ss["wl_edit"] = not ss.get("wl_edit")
        _rerun_frag()
    if ss.get("wl_msg"):
        ok, m = ss.pop("wl_msg")
        (st.success if ok else st.error)(m)
    if ss.get("wl_edit"):
        with st.container(border=True, key="wl_editor"):
            _wl_editor(df)
    rows = _wl_rows(df, histories, quotes)
    if not rows:
        st.info("아직 관심종목이 없어요. ‘종목 편집’에서 넣어 주세요.")
        return None, None
    if ss.get("wl_sel") not in {r["code"] for r in rows}:
        ss["wl_sel"] = rows[0]["code"]
    secs: dict = {}
    for r in rows:
        secs.setdefault(r["sector"], []).append(r)
    ph, slot, news = _phone(), None, _wl_news(rows)
    cols = [st.container()] if ph else st.columns(min(3, max(2, len(secs))), gap="small")
    hgt = [0] * len(cols)
    for i, (sec_, rs) in enumerate(secs.items()):
        k = hgt.index(min(hgt))                         # 가장 짧은 줄에 넣어 높이를 맞춰요
        hgt[k] += len(rs) + 1
        ch = [r["chg"] for r in rs if r["chg"] is not None]
        with cols[k].container(key=f"wl_sec_{i}"):
            st.markdown(f'<div class="hb-sec"><span>{html.escape(sec_)}</span><small>{len(rs)}종목 · 평균 {_pv(sum(ch) / len(ch) if ch else None)}</small></div>', unsafe_allow_html=True)
            for r in rs:
                with st.container(key=f"wlr_{r['code']}"):
                    sub = [f"고점 {r['to_hi']:+.1f}%" if r["to_hi"] is not None else "", f"외인+기관 5일 {homeboard._won(r['f5'])}" if r["f5"] is not None else ""]
                    st.markdown(
                        f'<div class="wl-r{" on" if r["code"] == ss["wl_sel"] else ""}"><div><b>{html.escape(r["name"])}</b>{"<span class=hb-new>오늘 신고가</span>" if r["new"] else ""}'
                        f'<small>{" · ".join(x for x in sub if x) or "자료를 받는 중"}</small></div>'
                        f'<div>{_hb_line(r["spark"], [], _sign_color(r["spark"][-1] - r["spark"][0]), 84, 30) if len(r["spark"]) > 1 else ""}</div>'
                        f'<div class="p"><b>{fmt_price(r["price"], "KRW")}</b><em>{_pv(r["chg"])}</em></div>'
                        + _wl_cells([("고점 대비", _pctf(r["to_hi"]), r["to_hi"]), ("1개월", _pctf(r["m1"]), r["m1"]), ("RS", "-" if r["rs"] is None else f"{r['rs']:.0f}", None),
                                     ("외인+기관", "-" if r["f5"] is None else homeboard._won(r["f5"]), r["f5"])]) + '</div>', unsafe_allow_html=True)
                    st.button(f"{r['name']} 자세히 보기", key=f"wlb_{r['code']}", on_click=lambda c=r["code"]: ss.update(wl_sel=c))
                if ph and r["code"] == ss["wl_sel"]:            # 휴대폰: 누른 종목 바로 아래에 펼쳐요
                    with st.container(key="wl_open"):
                        slot = _wl_detail(r, news)
    sel = next(r for r in rows if r["code"] == ss["wl_sel"])
    return slot if ph else _wl_detail(sel, news), sel


# ── ③ 텔레그램 ──
TG_TTL, TG_AI_EVERY = 600, 3600            # 글은 10분마다, AI 정리는 새 글이 있을 때 1시간에 한 번까지


def load_tg_day() -> dict | None:
    ch = [dict(x) for x in _watch_db()["d"]["channels"]]
    names = tuple(sorted({u["name"] for u in (load_universe() or [])} | {x["name"] for x in _watch_db()["d"]["stocks"]}))
    key, sig = "" if data.MOCK else _secret("ANTHROPIC_API_KEY"), tuple(x["id"] for x in ch)
    M = _memo_store().setdefault("tg_ai", {})

    def load():
        posts, day, errs = homeboard.mock_posts() if data.MOCK else homeboard.day_posts(ch, tracker.fetch_tg)
        old = M.get("out")
        if not posts and errs and old and old["sig"] == sig and old["day"] == data.now_kst().date():
            return {**old, "errs": errs}               # 잠깐 막힌 거면 방금 전 글을 그대로
        st_, hot = homeboard.count_stories(posts, list(names)) if posts else ([], [])
        ids = (sig, day, len(posts), posts[0]["url"] if posts else "")
        if (M.get("day"), M.get("sig")) != (day, sig):
            M.update(day=day, sig=sig, ai=None, ids=None, t=0.0)
        if key and posts and ids != M["ids"] and time.time() - M["t"] > TG_AI_EVERY:
            M["t"] = time.time()
            got = homeboard.ai_stories(key, posts, list(names))
            if got:
                M.update(ai={**got, "at": data.now_kst(), "n": len(posts)}, ids=ids)
        M["out"] = {"sig": sig, "day": day, "n": len(posts), "stories": st_, "hot": hot, "ai": M.get("ai"), "errs": errs, "at": data.now_kst(),
                    "by": {x["name"]: sum(p["src"] == x["name"] for p in posts) for x in ch}}
        return M["out"]
    return swr(("tg_day", sig), TG_TTL, load, first_wait=False)


def _hb_telegram() -> None:
    d, e = load_tg_day(), html.escape
    if not _watch_db()["d"]["channels"]:
        _hb_head("텔레그램 내러티브")
        st.caption("읽을 채널이 없어요. 관심종목의 ‘종목 편집 › 텔레그램 채널’에서 넣어 주세요.")
        return
    if d is None:
        _hb_head("텔레그램 내러티브", "오늘 글을 모으는 중이에요")
        st.markdown('<div class="skel"><i></i></div>', unsafe_allow_html=True)
        return
    if not d["n"]:
        _hb_head("텔레그램 내러티브")
        st.caption("채널 글을 받지 못했어요. 10분 뒤 다시 받아요." + (f" ({', '.join(d['errs'])})" if d["errs"] else ""))
        return
    today = d["day"] == data.now_kst().date()
    _hb_head("텔레그램 내러티브", f'{d["day"]:%m/%d}{"" if today else " (오늘 글이 아직 없어 가장 최근 날)"} · '
             + f'채널 {len(d["by"])}곳 · 글 {d["n"]}건 · {d["at"]:%H:%M} 확인')
    ai = d.get("ai")
    rows = ai["stories"] if ai else d["stories"]
    if ai and ai["summary"]:
        st.markdown(f'<div class="tg-s">{e(ai["summary"])}</div>', unsafe_allow_html=True)
    if rows:
        st.markdown('<div class="tg">' + "".join(
            f'<div class="i"><b>{e(r["title"])}<small>{"근거 글" if ai else "언급"} {r["n"]}건</small></b><p>{e(r["line"])}</p><span>'
            + (f'<em>{e(" · ".join(r["stocks"]))}</em> · ' if r["stocks"] else "")
            + " · ".join(f'<a href="{e(u)}" target="_blank" rel="noopener">{e(s)} {t:%H:%M}</a>' for s, t, u in r["links"]) + '</span></div>' for r in rows) + '</div>', unsafe_allow_html=True)
    if d["hot"]:
        st.markdown('<div class="hb-ch">' + "".join(f'<span>{e(n)} <b>{k}</b></span>' for n, k in d["hot"]) + '</div>', unsafe_allow_html=True)
    st.caption((f'AI가 {ai["at"]:%H:%M}까지 올라온 글로 정리했어요. ' if ai else "글에 자주 나온 이야기를 세어 보여줘요. ")
               + ("종목 옆 숫자는 그 종목이 나온 글 수예요. " if d["hot"] else "") + "채널에서 도는 이야기일 뿐 확인된 사실이 아니에요."
               + (f" 못 받은 채널: {', '.join(d['errs'])}" if d["errs"] else ""))
    st.caption("채널별 글: " + " · ".join(f"{k} {v}" for k, v in sorted(d["by"].items(), key=lambda t: -t[1])))


def _hb_pending() -> str:
    """처음 받는 자료(텔레그램 · 관심종목 뉴스·수급)의 상태: "받는 중" · "시작 전"(서버가 막 켜짐) · ""(다 됨)."""
    D = _watch_db()["d"]
    items, cs = _bg_store()["items"], D["stocks"]
    keys = ([("tg_day", tuple(x["id"] for x in D["channels"]))] if D["channels"] else []) + (
        [("wl_news", tuple((x["code"], x["name"]) for x in cs)), ("wl_flow", tuple(x["code"] for x in cs)), ("wl_full", tuple(x["code"] for x in cs))] if cs else []) + [("etf_names", "v1")]
    left = [items[k] for k in keys if items.get(k) is not None and items[k]["value"] is None]
    return "받는 중" if any(x["busy"] for x in left) else ("시작 전" if any(not x["t"] for x in left) else "")


@st.fragment(run_every=2)
def _hb_wait() -> None:
    """처음 켰을 때만: 뒤에서 받던 자료가 다 오면 화면을 새로 그려요(1분 자동 새로고침을 기다리지 않게)."""
    if booting() or _hb_pending() == "받는 중":
        return
    st.session_state["hb_wait_n"] = st.session_state.get("hb_wait_n", 0) + 1
    st.rerun()


@st.cache_data(ttl=300, show_spinner=False, max_entries=30)
def load_chart_full(code: str) -> pd.DataFrame:
    """상장 이후 전체 일봉(홈 관심종목 차트용). 5분 동안 다시 받지 않아요."""
    return data.fetch_chart_full(code)


def _hb_chart(r: dict) -> None:
    """홈 관심종목 차트 — 브라우저 안에서 도는 캔들 차트(lwchart).
    상장 이후 전체 일봉을 한 번 넘겨 두면 일봉·주봉·월봉 / 6개월·1년·2년·3년·전체 바꾸기는 서버를 다시 돌리지 않아
    누르는 즉시(0.1초 안) 바뀌어요. 그리기 도구가 있는 큰 차트는 '크게 보기'(종목 차트 화면)."""
    import streamlit.components.v1 as components

    import lwchart
    ph = _phone()
    st.markdown(f'<div class="hb-h one" style="display:flex;justify-content:flex-end"><a href="?chart={html.escape(r["code"])}" target="_self">크게 보기 →</a></div>',
                unsafe_allow_html=True)
    bars = load_chart_full(r["code"])
    if bars is None or bars.empty:
        st.caption("봉 데이터를 받지 못했어요. 잠시 뒤 다시 받아요.")
        return
    bars = data.chart_with_live(bars, r["q"], "일봉")          # 오늘 봉은 실시간 시세로(주봉·월봉도 이 일봉으로 묶어요)
    h = 400 if ph else 540
    components.html(lwchart.html(bars, key="hb", height=h, line=r["hi"], krw=data.is_kr(r["code"]), phone=ph, up=UP, down=DOWN),
                    height=h)


# ── ④ 52주 신고가 ──
def _hb_newhigh(df: pd.DataFrame, histories: dict, quotes: dict) -> None:
    head, body = st.container(), st.container()
    cand, x = _nh_cand(df, histories, quotes, dict(data.NHC_DEFAULTS))
    prog = x["prog"]
    part = prog is not None and prog["have"] < prog["total"] * 0.97
    with head:
        _hb_head("52주 신고가", f"{data.market_status(x['quotes'])} · " + (f"전 종목 일봉 받는 중 {prog['have']:,}/{prog['total']:,}" if part else "코스피·코스닥 전 종목"),
                 "🏁 신고가 후보")
    with body:
        if cand.empty:
            st.caption("지금은 해당하는 종목이 없어요.")
            return
        cand = cand[~cand["data_lag"].map(_is_true)]            # 일봉이 늦은 종목은 판정을 믿을 수 없어 빼요
        v = {"신고가 유지": cand[cand["nh_state"] == "돌파"], "찍고 밀림": cand[cand["nh_state"] == "터치"], "2% 앞": cand[cand["nh_state"] == "임박"]}
        c1, c2 = st.columns([1.6, 1], vertical_alignment="center")
        k = c1.segmented_control("상태", list(v), default="신고가 유지", key="hb_nh", format_func=lambda s: f"{s} {len(v[s])}", label_visibility="collapsed") or "신고가 유지"
        by = c2.segmented_control("정렬", ["거래대금", "등락률", "RS"], default="거래대금", key="hb_nh_by", label_visibility="collapsed") or "거래대금"
        t = v[k].copy()
        if t.empty:
            st.caption("지금은 해당하는 종목이 없어요.")
            return
        key = {"거래대금": "tv_today", "등락률": "change", "RS": "rs"}[by]
        t[key] = pd.to_numeric(t[key], errors="coerce")
        t = t.sort_values(key, ascending=False, na_position="last")
        g = t["group"].astype(str).str.strip()
        top = g[g != ""].value_counts()
        if len(top):
            st.markdown('<div class="hb-ch">' + "".join(f"<span>{html.escape(n)} <b>{c}</b></span>" for n, c in top.head(8).items()) + '</div>', unsafe_allow_html=True)
        f1 = lambda a, s="": "-" if a is None or pd.isna(a) else f"{a:.1f}{s}"  # noqa: E731
        N = 20
        st.markdown('<table class="nhl"><tr><th class="l">종목</th><th>현재가</th><th class="m">등락률</th><th class="m">직전 52주 고점</th><th>고점 대비<small class="mo">거래대금</small></th><th class="m">거래대금</th><th class="m">RS</th></tr>' + "".join(
            f'<tr><td class="l"><a href="?chart={html.escape(str(r["code"]))}" target="_self">{html.escape(str(r["name"]))}</a>'
            f'{"<span class=hb-new>역사적</span>" if r.get("nh_kind") == "역사적" else ""}<small>{html.escape(str(r["group"] or ""))}</small></td>'
            f'<td>{r["nh_price"]:,.0f}<small class="mo">{_pv(r["change"])}</small></td><td class="m"><b>{_pv(r["change"])}</b></td><td class="m">{r["ref_high"]:,.0f}</td>'
            f'<td>{_pv((r["nh_price"] / r["ref_high"] - 1) * 100 if r["ref_high"] else None)}<small class="mo">{_tv_eok(r["tv_today"])}</small></td>'
            f'<td class="m">{_tv_eok(r["tv_today"])}<small>평소의 {f1(r["tv_ratio"], "배")}</small></td><td class="m">{_n(r["rs"])}</td></tr>'
            for r in t.head(N).to_dict("records")) + '</table>', unsafe_allow_html=True)
        if len(t) > N:
            st.caption(f"{by} 순으로 {N}종목까지 보여줘요(전체 {len(t)}종목). 나머지는 ‘전체 보기’에 있어요.")


def render_home(df: pd.DataFrame, histories: dict, quotes: dict):
    """🏠 홈(2026.12.30 새로): 지수 위치 → 관심종목 → 텔레그램 내러티브 → 52주 신고가. 한 칸이 실패해도 나머지는 계속."""
    st.markdown(HB_CSS, unsafe_allow_html=True)
    _stale_warn()
    slot, sel = None, None
    for name, key in (("지수 위치", "idx"), ("관심종목", "watch"), ("텔레그램 내러티브", "tg"), ("52주 신고가", "nh")):
        with st.container(key=f"hb_box_{key}"):
            try:
                if key == "idx":
                    _hb_index()
                elif key == "watch":
                    slot, sel = _hb_watch(df, histories, quotes)
                elif key == "tg":
                    _hb_telegram()
                else:
                    _hb_newhigh(df, histories, quotes)
            except Exception as e:  # noqa: BLE001
                st.caption(f"{name} 칸을 그리지 못했어요({type(e).__name__}). 잠시 뒤 다시 그려요.")
                _log_tab_err("홈·" + name, e)
    if not getattr(_TL, "warm", False):              # 👥 홈 내용 다음: 이름별 수익 비교(비밀번호를 넣어야 보여요)
        with st.container(key="hb_box_port"):
            try:
                render_ports_tab(quotes, home=True)
            except Exception as e:  # noqa: BLE001
                st.caption(f"포트폴리오 칸을 그리지 못했어요({type(e).__name__}).")
                _log_tab_err("홈·포트폴리오", e)
    if slot is not None and not getattr(_TL, "warm", False):        # 차트는 받는 데 시간이 걸릴 수 있어 맨 나중에 제자리에 그려요
        with slot:
            try:
                _hb_chart(sel)
            except Exception as e:  # noqa: BLE001
                st.caption(f"차트를 그리지 못했어요({type(e).__name__}).")
                _log_tab_err("홈·차트", e)
    if not getattr(_TL, "warm", False) and _hb_pending() and st.session_state.get("hb_wait_n", 0) < 6:
        _hb_wait()


def render_judge_page(df: pd.DataFrame, histories: dict, quotes: dict):
    """🧭 매매 판단: 오늘의 명언(📸 스냅샷이 찍어요) → 5단계 결론."""
    try:
        render_guru_quote()
    except Exception as e:  # noqa: BLE001
        _log_tab_err("명언", e)
    _stale_warn()
    _lab_warn()
    render_trade_board(df, histories, quotes)


def render_gauge(df: pd.DataFrame):
    """🎛️ 계기판: 원칙 숫자 → 국면 카드 → 60거래일 흐름 → 금리·원자재."""
    mn = market_now(df)
    st.markdown(HM_CSS + DB_CSS + f'<div class="hm-card">{_hm_head("시장 계기판")}{_gauge_cards(mn)}{_gauge_src()}</div>'
                f'<div class="db">{_now_card(mn)}</div>', unsafe_allow_html=True)
    g = load_gauge()
    if g and g["ok"] is not False and len(g["hist"]) > 5:
        h = g["hist"]
        with st.container(key="tm_box_gauge"):
            st.markdown(_hm_head("최근 60거래일 흐름", "각 지표를 이 기간 최저 0 ~ 최고 100으로 맞춘 그림"), unsafe_allow_html=True)
            nm = {"kospi": "코스피", "deposit": "예탁금", "credit": "신용잔고", "vkospi": "VKOSPI", "usdkrw": "원/달러", "top2": "집중도"}
            pick = st.segmented_control("지표", list(nm.values()), selection_mode="multi", default=["코스피", "예탁금", "신용잔고", "VKOSPI"],
                                        key="gg_pick", label_visibility="collapsed") or ["코스피"]
            L = []
            for k, lab in nm.items():
                s_ = h[["date", k]].dropna()
                if lab in pick and len(s_) > 2 and s_[k].max() > s_[k].min():
                    L.append(pd.DataFrame({"date": s_["date"], "지표": lab, "값": s_[k], "위치": (s_[k] - s_[k].min()) / (s_[k].max() - s_[k].min()) * 100}))
            if L:
                dom = ["코스피", "예탁금", "신용잔고", "VKOSPI", "원/달러", "집중도"]
                st.altair_chart(alt.Chart(pd.concat(L)).mark_line(strokeWidth=2).encode(
                    x=alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", grid=False)), y=alt.Y("위치:Q", title=None),
                    color=alt.Color("지표:N", scale=alt.Scale(domain=dom, range=["#111827", "#0E8F7E", "#D97706", "#7C3AED", "#1F66C9", "#C2185B"]),
                                    legend=alt.Legend(orient="top", title=None)),
                    tooltip=[alt.Tooltip("date:T", format="%Y.%m.%d", title="날짜"), "지표:N", alt.Tooltip("값:Q", format=",.2f")]).properties(height=280, background="transparent",
                        padding={"left": 4, "right": 24, "top": 4, "bottom": 4}), width="stretch")
            with st.expander("날짜별 숫자"):
                t = h.sort_values("date", ascending=False).rename(columns={**{v: k for k, v in gauge.COLS.items()}, "date": "날짜"})
                t["날짜"] = t["날짜"].dt.strftime("%Y-%m-%d")
                st.dataframe(t.style.format({"코스피": "{:,.2f}", "신용잔고(조)": "{:.2f}", "신용/시총": "{:.2f}%", "예탁금(조)": "{:.1f}",
                                             "원/달러": "{:,.0f}", "VKOSPI": "{:.2f}", "집중도": "{:.2f}%"}, na_rep="발표 전"), hide_index=True, width="stretch")
        if g["pension"]:
            cs = "".join(_gc(f'국민연금 {p["name"]}', f'{p["est"]:.1f}%', f'추정 · 목표 {p["target"]:.1f}% · 공식 {p["off"]:.1f}%({p["off_date"]})', p["est_date"][3:]) for p in g["pension"])
            st.markdown(f'<div class="hm-card">{_hm_head("국민연금 비중", "그 사이트가 계산한 추정치 — 공식 발표가 아니에요")}<div class="gg">{cs}</div></div>', unsafe_allow_html=True)
    rows = gauge.macro_rows(load_macro())
    if not rows:
        st.caption("금리·원자재 자료를 받는 중이에요.")
        return
    o = ""
    for kind in dict.fromkeys(r["kind"] for r in rows):
        o += f'<div class="gg-t">{kind}</div><div class="gg">'
        for r in [x for x in rows if x["kind"] == kind]:
            u = "%p" if r["rate"] else "%"
            f = lambda v: "-" if v is None else f'<span style="color:{_sign_color(v)}">{v:+.2f}{u}</span>'  # noqa: E731,B023
            val = f'{"$" if r["unit"] == "$" else ""}{r["last"]:,.{r["dec"]}f}{"%" if r["rate"] else ""}'
            o += _gc(r["name"], val, f'전일 {f(r["chg"])} · 한 달 {f(r["m1"])}<br>1년 범위의 {r["pos"]:.0f}% 위치', f'{r["date"]:%m-%d}')
        o += '</div>'
    st.markdown(f'<div class="hm-card">{_hm_head("금리 · 달러 · 원자재", "야후 · 15분 안팎 지연")}{o}</div>', unsafe_allow_html=True)


def render_index_flow(df: pd.DataFrame):
    with st.container(key="snap_market"):              # 📸 스냅샷이 이 칸을 찍어요(snapshot.py)
        render_market(df)
    render_econ()


def render_sector_page(df: pd.DataFrame, quotes: dict, histories: dict | None = None):
    with st.container(key="snap_radar"):
        render_radar(df[df["code"].map(_mkt) == market])
    with st.container(key="snap_sector"):
        render_sector_movers(df, quotes)
    if histories is not None:
        with st.container(key="snap_janfx"):
            render_jan_effect(df, histories, quotes)


def _janfx_index(year: int, today: date) -> dict:
    """코스피 지수 일봉으로 비교 기준(1월·2~6월) 수익률. 오늘 봉은 실시간 지수와 맞춰져 있어요."""
    k = (load_indexes().get("KOSPI") or (None,))[0]
    if k is None or k.empty:
        return {"jan": np.nan, "post": np.nan}
    arr = data.bars_to_arr(k, keep=400)
    R = janfx.stock_returns({"KOSPI": arr}, {}, year, today)
    return R.iloc[0].to_dict() if len(R) else {"jan": np.nan, "post": np.nan}


def _janfx_build(df, histories, quotes, mode: str, today: date):
    ph = janfx.phase(today)
    sf, hsrc, q_all, prog = _nh_universe(df, histories, quotes)
    arrs = dict(hsrc[0]) if isinstance(hsrc, tuple) else {}
    for c, h in histories.items():                 # 전 종목 일봉을 아직 다 못 받았으면 보드 종목 일봉으로 채워요
        if c not in arrs and data.is_kr(c) and h and h[1] is not None:
            arrs[c] = data.bars_to_arr(h[1], keep=data.SCAN_BARS)
    uni = {u["code"]: u for u in (load_universe() or [])}
    names = {**{c: u.get("name") for c, u in uni.items()}, **dict(zip(df["code"], df["name"]))}
    if mode == "업종":
        codes = tuple(sorted(uni))
        ind = (load_industry_map(codes) or ({},))[0] or {}
        kospi = {c for c, u in uni.items() if u.get("market") == "코스피"}
        groups: dict = {}
        for c in kospi:
            g = ind.get(c) or uni[c].get("industry")
            if g:
                groups.setdefault(g, []).append(c)
    else:
        groups = {t: list(cs) for t, cs in (theme_data(df, histories, quotes)[2].get("themes") or {}).items()}
    want = {c for cs in groups.values() for c in cs}
    R = janfx.stock_returns({c: a for c, a in arrs.items() if c in want}, q_all, ph["year"], today)
    sh = load_shares().get("data") or {}
    caps = {c: (sh.get(c) or 0) * r for c, r in zip(R["code"], R["now"])} if len(R) else {}
    caps = {c: v for c, v in caps.items() if v}
    T = janfx.group_table(R, groups, caps)
    mkt = _janfx_index(ph["year"], today)
    return {"T": T, "mkt": mkt, "ph": ph, "names": names, "n": len(R), "prog": prog, "at": data.now_kst()}


def render_jan_effect(df: pd.DataFrame, histories: dict, quotes: dict):
    """📅 1월 효과: 1월 최상위 2개 업종은 2~6월에도 강하고, 최하위 2개는 약했다(하나증권 2007~2026 통계)."""
    _hp_title("📅 1월 효과 — 1월에 강한 업종이 상반기 주도섹터가 될까")
    st.markdown(HM_CSS, unsafe_allow_html=True)
    mode = st.segmented_control("묶기", ["업종", "테마"], default="업종", key="jfx_mode", label_visibility="collapsed",
                                help="업종 = 코스피 종목의 네이버 업종(하나증권 통계와 같은 업종 기준) · 테마 = 보드 테마(코스피·코스닥)") or "업종"
    today = data.now_kst().date()
    ph = janfx.phase(today)
    bucket = int(time.time() // 60) if ph["key"] in ("jan", "rest", "run") else 0      # 1~6월엔 1분마다 새 시세로
    res = tab_memo("janfx", (mode, today.isoformat(), bucket, len(_scan_store()["arr"]) // 300), lambda: _janfx_build(df, histories, quotes, mode, today), stale=60)
    T, mkt, names = res["T"], res["mkt"], res["names"]
    if T is None or T.empty:
        st.info("전 종목 일봉을 받는 중이에요. 잠시 뒤 다시 열어 주세요.")
        return
    y = ph["year"]
    nm = lambda cs: ", ".join(html.escape(str(names.get(c) or c)) for c in cs)  # noqa: E731
    mj, mp = mkt.get("jan"), mkt.get("post")
    show_post = ph["key"] not in ("jan",)

    def box(side, rows):
        color = UP if side == "상위" else "#1A62CC"
        body = ""
        for r in rows:
            post = ""
            if show_post:
                rel = r["post"] - mp if r["post"] == r["post"] and mp == mp else np.nan
                post = (f'<small>2~6월 {_pv(r["post"], 1)}'
                        + (f' · 코스피 대비 {_pv(rel, 1).replace("%", "%p")}' if rel == rel else "") + '</small>')
            body += (f'<div class="ln-r"><div><b>{int(r["rank"])}위 {html.escape(str(r["group"]))}</b>'
                     f'<small>{r["n"]}종목 · 1월 상승 비율 {r["jan_up"]:.0f}% · 대표 {nm(r["leaders"])}</small></div>'
                     f'<div class="v">1월 {_pv(r["jan"], 1)}{post}</div></div>')
        title = f'1월 수익률 {side} {janfx.TOP}개' + (" — 상반기 주도 후보" if side == "상위" else " — 상반기 피하기")
        return f'<div class="hm-card" style="border-top:3px solid {color}">{_hm_head(title)}{body}</div>'
    head = (f'{y}년 1월' + (" (진행 중)" if ph["key"] == "jan" else "") + f' · 코스피 1월 {_pv(mj, 1)}'
            + (f' · 2~6월 {_pv(mp, 1)}' if show_post and mp == mp else ""))
    st.markdown(
        f'<div class="hm-card"><div style="font-weight:800;margin-bottom:.35rem">{html.escape(ph["label"])}</div>'
        f'<div style="font-size:.9rem">{head}</div>'
        f'<div style="font-size:.82rem;color:var(--sub);margin-top:.45rem;line-height:1.55">'
        f'통계({html.escape(janfx.SRC)}): 2007~2026년 매년 1월 코스피 수익률 최상위 2개 업종은 2~6월에도 높은 수익률을 유지했고, '
        f'2~3월엔 쉬더라도 4~6월에 다시 좋은 흐름을 보였어요. 최하위 2개 업종은 2~6월에도 절대·상대 모두 약했어요.<br>'
        f'계산: 기준가 {y - 1}년 마지막 거래일 종가 → 1월 마지막 거래일 종가' + (" (지금은 실시간 현재가)" if ph["key"] == "jan" else "")
        + ' · 2~6월은 1월 말 종가 → 6월 말 종가(그 전이면 현재가) · 업종 수익률은 기준일 시가총액 가중 · '
        f'종목 {janfx.MIN_N}개 미만 업종과 기준일 종가가 없는 종목(신규상장·거래정지)은 빼요. '
        f'이 순위는 참고용이고, 매수는 늘 내 원칙(주도섹터 = 52주 신고가 2종목↑, RS, 영업이익 정배열)을 통과해야 해요.</div></div>',
        unsafe_allow_html=True)
    st.markdown('<div class="hm-2">' + box("상위", T.head(janfx.TOP).to_dict("records"))
                + box("하위", T.tail(janfx.TOP).iloc[::-1].to_dict("records")) + '</div>', unsafe_allow_html=True)
    with st.expander(f"전체 {len(T)}개 {mode} 1월 순위", expanded=False):
        view = pd.DataFrame({"순위": T["rank"], mode: T["group"], "종목": T["n"], "1월": T["jan"],
                             "1월 코스피 대비": T["jan"] - mj if mj == mj else np.nan,
                             **({"2~6월": T["post"], "2~6월 코스피 대비": T["post"] - mp if mp == mp else np.nan} if show_post else {}),
                             "1월 상승 비율": T["jan_up"], "대표 종목": T["leaders"].map(lambda cs: ", ".join(str(names.get(c) or c) for c in cs))})
        pc = [c for c in ("1월", "1월 코스피 대비", "2~6월", "2~6월 코스피 대비") if c in view]
        st.dataframe(view.style.format({**{c: "{:+.1f}%" for c in pc}, "1월 상승 비율": "{:.0f}%"}, na_rep="-").map(_won_c, subset=pc),
                     hide_index=True, width="stretch", height=420)
    st.caption(f'{res["at"]:%m/%d %H:%M} 계산 · 비교 종목 {res["n"]:,}개 · 코스피 비교값은 코스피 지수 일봉'
               + (" · 하나증권은 코스피 업종지수 기준이라 업종 이름·순위가 조금 다를 수 있어요" if mode == "업종" else ""))


def _tag(state: str) -> str:
    c, b = STATE_C.get(state, STATE_C["제외"])
    return f'<span class="tag" style="color:{c};background:{b}">{state}</span>'


def _theme_detail(t: dict, S: pd.DataFrame, m: dict):
    x = S[S["code"].isin(m["themes"].get(t["theme"], []))].sort_values("chg", ascending=False)
    nh = lambda r: (f'<b style="color:{UP}">오늘 신고가</b>' if r["days_since_high"] == 0 and r["to_high"] < 3 else f'{r["to_high"]:.1f}% 남음')  # noqa: E731
    rows = "".join(
        f'<tr><td class="l"><a href="?chart={html.escape(r["code"])}" target="_self">{html.escape(str(r["name"]))}</a></td><td>{r["price"]:,.0f}</td>'
        f'<td><b>{_pv(r["chg"])}</b></td><td>{_pv(r["r5"], 1)}</td><td>{_pv(r["r20"], 1)}</td><td>{_pv(r["r60"], 1)}</td>'
        f'<td>{"-" if r["rs"] != r["rs"] else format(r["rs"], ".0f")}</td><td>{nh(r)}</td><td>{_sm_eok(r["tv5"])}</td></tr>' for r in x.to_dict("records"))
    per = "".join(_gc(p, _pv(t[k], 2 if k == "chg" else 1), "") for p, k in thememap.PERIODS)
    st.markdown(
        f'<div class="hm-card">{_hm_head(html.escape(t["theme"]), _theme_asof(m))}'
        f'<div style="margin:0 0 .7rem;font-size:.92rem">{_tag(t["state"])} {html.escape(t["why"])}</div><div class="gg">{per}</div>'
        f'<div class="th-w"><table class="th-tb"><thead><tr><th class="l">종목 {len(x)}</th><th>현재가</th><th>오늘</th><th>5일</th><th>20일</th><th>60일</th>'
        f'<th>RS</th><th>52주 신고가까지</th><th>5일 평균 대금</th></tr></thead><tbody>{rows}</tbody></table></div></div>', unsafe_allow_html=True)


def render_theme_map(df: pd.DataFrame, histories: dict, quotes: dict):
    """🗺️ 테마 지도: 지도 → 고른 테마 종목 → 신호 4칸 → 전체 순위."""
    st.markdown(HM_CSS, unsafe_allow_html=True)
    T, S, m = theme_data(df, histories, quotes)
    if T.empty:
        st.info("전 종목 일봉을 받는 중이에요. 1분 안에 나타나요.")
        return
    names = T["theme"].tolist()
    if st.session_state.get("theme_pick") not in names:
        st.session_state["theme_pick"] = None
    pick = st.selectbox("테마 고르기", names, index=None, key="theme_pick", placeholder="테마를 고르면 종목이 바로 나와요(지도 칸을 눌러도 돼요)",
                        label_visibility="collapsed")
    if pick:
        _theme_detail(T[T["theme"] == pick].iloc[0].to_dict(), S, m)
    _theme_map_card(T, S, m, 60, "page", False)
    R = T.to_dict("records")
    f = lambda v: 0 if v is None or v != v else v  # noqa: E731
    lead = [r for r in R if r["lead"]]
    cand = sorted((r for r in R if r["state"] == "후보"), key=lambda r: (-r["nh"], -f(r["rs"])))
    hot = sorted((r for r in R if r["hot"]), key=lambda r: -f(r["d20"]))[:6]
    ds = sorted((r for r in R if r["dshare"] == r["dshare"]), key=lambda r: -r["dshare"])

    def box(title, sub, rows, sf_, vf):
        body = "".join(f'<a class="ln-r" href="{_theme_url(r["theme"])}" target="_self"><div><b>{html.escape(r["theme"])}</b><small>{html.escape(sf_(r))}</small></div>'
                       f'<div class="v">{vf(r)}</div></a>' for r in rows)
        return f'<div class="hm-card">{_hm_head(title, sub)}{body or "<small>지금은 해당하는 테마가 없어요.</small>"}</div>'
    money = lambda r: f'비중 {r["share"]:.2f}% · 거래대금 {f(r["tvx"]):.2f}배'  # noqa: E731
    pp = lambda r: f'{r["dshare"]:+.2f}%p<small>5일 {_pv(r["r5"], 1)}</small>'  # noqa: E731
    st.markdown(
        '<div class="hm-2">'
        + box("주도 · 후보", "내 원칙으로 볼 테마", (lead + cand)[:6], lambda r: r["why"], lambda r: _tag(r["state"]) + f'<small>오늘 {_pv(r["chg"])}</small>')
        + box("과열", f"20일선에서 +{thememap.HOT_DIST:.0f}%↑ — 추격 금지", hot, lambda r: f'RS {f(r["rs"]):.0f} · 20일 {f(r["r20"]):+.0f}%', lambda r: f'+{r["d20"]:.0f}%<small>20일선 거리</small>')
        + box("돈이 몰리는 테마", "거래대금 비중이 직전 5일보다 커진 순", ds[:6], money, pp)
        + box("돈이 빠지는 테마", "비중이 줄어든 순", ds[::-1][:6], money, pp) + '</div>', unsafe_allow_html=True)
    with st.container(key="tm_box_rank"):
        st.markdown(_hm_head("전체 테마 순위", f'{len(T)}개 · 종목 5개 이상 · 열 이름을 누르면 정렬'), unsafe_allow_html=True)
        only = st.toggle("주도 · 후보만", key="th_only")
        k20 = m["k20"]
        V = T[T["state"].isin(["주도", "후보"])] if only else T
        V = V.sort_values("chg", ascending=False)
        view = pd.DataFrame({"테마": V["theme"], "판정": V["state"], "오늘": V["chg"], "5일": V["r5"], "20일": V["r20"], "60일": V["r60"], "1년": V["r250"],
                             "코스피 대비(20일)": V["r20"] - k20 if k20 is not None else np.nan, "RS 중앙값": V["rs"], "신고가(5일)": V["nh"],
                             "상승": V["up"], "종목": V["n"], "5일 평균 대금(억)": V["tv5"] / 1e8, "이유": V["why"]})
        pc = ["오늘", "5일", "20일", "60일", "1년", "코스피 대비(20일)"]
        st.dataframe(view.style.format({**{c: "{:+.1f}%" for c in pc}, "오늘": "{:+.2f}%", "RS 중앙값": "{:.0f}", "5일 평균 대금(억)": "{:,.0f}"}, na_rep="-")
                     .map(_won_c, subset=pc), hide_index=True, width="stretch", height=520, column_config={"테마": st.column_config.Column(pinned=True)})
        st.caption(f"👑·주도 = 5일 안 52주 신고가 뒤 지금도 고가 {data.LEAD_RULES['hold_pct']:.0f}% 안인 종목 {min_count}개↑ + RS 중앙값 {data.LEAD_RULES['min_med_rs']}↑ + 대장주 · "
                   "후보 = RS 60↑·코스피보다 강함·신고가 1개↑ · 관심 = 강하지만 신고가 없음. 시가총액을 확인한 종목만 신고가 종목으로 세요.")


# ─────────────────────────── 🧪 원칙 검증 · AI 분업 ───────────────────────────
LAB_CSS = """<style>
.lb-r{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:.1rem .8rem;align-items:center;padding:.62rem .1rem;border-bottom:1px solid var(--line2)}
.lb-r:last-child{border-bottom:none}.lb-r b{font-size:.95rem;color:var(--ink)}.lb-r small{display:block;font-size:.82rem;color:var(--sub);line-height:1.5}
.lb-r .v{text-align:right;font-weight:800;font-size:.95rem;font-variant-numeric:tabular-nums;white-space:nowrap}
.stApp .lb-r a,.stApp .lb-a{color:var(--pri-ink);font-weight:700;text-decoration:none}
.lb-say{font-size:1.02rem;line-height:1.65;color:var(--ink);margin:.1rem 0 .7rem}.lb-say b{font-weight:800}
.lb-n{font-size:.82rem;color:var(--sub);line-height:1.6;margin:.6rem 0 0}
.lb-p{display:grid;grid-template-columns:11.5rem 5rem minmax(0,1fr) 9.5rem;gap:.2rem .9rem;align-items:center;padding:.42rem 0;border-bottom:1px solid var(--line2);font-size:.9rem;font-variant-numeric:tabular-nums}
.lb-p:last-of-type{border-bottom:none}.lb-p .x{font-weight:800;text-align:right}.lb-p .t{font-size:.8rem;color:var(--sub);text-align:right}
.lb-p .bar{position:relative;height:8px;border-radius:6px;background:linear-gradient(90deg,#F3C9CC 0 1%,#E9EBF2 1% 99%,#F3C9CC 99%)}
.lb-p .bar i{position:absolute;top:-4px;width:4px;height:16px;border-radius:3px;background:var(--ink);transform:translateX(-2px)}.lb-p .bar i.o{background:#C0262E}
.lb-w{overflow-x:auto}.lb-t{width:100%;border-collapse:collapse;font-size:.88rem;font-variant-numeric:tabular-nums;min-width:640px}
.lb-t th{font-size:.78rem;color:var(--sub);font-weight:700;text-align:right;padding:.4rem .5rem;border-bottom:2px solid var(--line);white-space:nowrap}
.lb-t td{text-align:right;padding:.48rem .5rem;border-bottom:1px solid var(--line2);white-space:nowrap}
.stApp .lb-t th,.stApp .lb-t td{border-left:none!important;border-right:none!important;border-top:none!important;background:none!important}
.stApp .lb-t th:first-child,.stApp .lb-t td:first-child{text-align:left!important}.stApp .lb-t tr.me td{background:var(--pri-soft)!important;font-weight:800}.lb-t tr.base td{color:var(--sub)}
.st-key-lab_human,.st-key-lab_eq,.st-key-lab_yr,.st-key-lab_live{background:var(--card)!important;border:1px solid var(--line)!important;border-radius:16px!important;box-shadow:var(--shadow);padding:1rem 1.15rem 1.1rem!important}
.st-key-lab_eq [data-testid="stVegaLiteChart"]{box-shadow:none!important;border:none!important;padding:0!important}
.st-key-lab_when{background:var(--card)!important;border:1px solid var(--line)!important;border-radius:16px!important;box-shadow:var(--shadow);padding:1rem 1.15rem 1.1rem!important}
.lw-sum{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.7rem;margin:.2rem 0 .9rem}
.lw-sum>div{background:#FAFAFD;border:1px solid var(--line);border-radius:14px;padding:.75rem .9rem}.lw-sum .t{font-size:.8rem;color:var(--sub);font-weight:700;margin-bottom:.25rem}
.lw-sum .x{font-size:.98rem;font-weight:800;color:var(--ink);line-height:1.45}.lw-sum small{display:block;font-size:.8rem;color:var(--sub);line-height:1.5;margin-top:.2rem}
.lw-g{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:.7rem;margin-top:.5rem}
.lw-c{border:1px solid var(--line);border-radius:14px;padding:.65rem .8rem .5rem;background:#FCFCFE}.lw-h{font-size:.88rem;font-weight:800;color:var(--ink);margin-bottom:.35rem}
.lw-r{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,1fr) minmax(0,1fr);gap:.5rem;align-items:center;padding:.32rem 0;border-top:1px solid var(--line2);font-size:.84rem}
.lw-r.hd{border-top:none;padding:0 0 .15rem;font-size:.74rem;color:var(--muted);font-weight:700}.lw-r .b{color:var(--ink);line-height:1.3}
.lw-v b{font-variant-numeric:tabular-nums;font-weight:800}.lw-v small{display:block;font-size:.72rem;color:var(--sub);font-variant-numeric:tabular-nums}
.lw-v em{font-style:normal;font-size:.68rem;font-weight:800;border-radius:999px;padding:.05rem .4rem;margin-left:.25rem;white-space:nowrap}
.lw-v em.g{color:#15803D;background:#E8F7EE}.lw-v em.b{color:#C0262E;background:#FDECEC}
.lw-bar{position:relative;height:5px;border-radius:4px;background:#EEF0F5;margin:.18rem 0 .1rem}.lw-bar i{position:absolute;top:0;height:5px;border-radius:4px}
.lw-bar::after{content:"";position:absolute;left:50%;top:-2px;width:1px;height:9px;background:#C7CBD6}
.lb-t tr.best td{background:#EAF7EF!important;font-weight:800}.lb-t td small{color:var(--sub);font-weight:600;margin-left:.3rem}
.lw-hist{display:grid;grid-template-columns:5.5rem minmax(0,1fr) 3.2rem;gap:.15rem .6rem;align-items:center;font-size:.84rem;font-variant-numeric:tabular-nums}
.lw-hist .bar{height:10px;border-radius:5px;background:#E9EBF2;position:relative}.lw-hist .bar i{position:absolute;left:0;top:0;height:10px;border-radius:5px;background:#8B7CFF}
.lw-2{display:grid;grid-template-columns:1fr 1fr;gap:1.2rem;margin:.4rem 0 .6rem}
@media(max-width:760px){.lb-p{grid-template-columns:minmax(0,1fr) auto}.lb-p .bar{grid-column:1/-1}.lb-p .t{grid-column:1/-1;text-align:left}
  .lw-sum,.lw-2{grid-template-columns:1fr}.lw-g{grid-template-columns:1fr}}
</style>"""


def load_lab(wait: bool = False) -> dict | None:
    """원칙 검증 결과(매주 토요일 새로 계산). 아직 못 받았으면 None, 실패면 {'error': …}."""
    def get():
        d = bt.load()
        if d.get("error"):
            raise RuntimeError(d["error"])
        return d
    key, ttl = ("lab", bt.FORMAT), 6 * 3600
    try:
        d = swr(key, ttl, get, "원칙 검증 결과를 받는 중이에요.", first_wait=wait)
    except Exception as e:  # noqa: BLE001 — 못 받아도 나머지 화면은 보이게
        _log_tab_err("원칙 검증 받기", e)
        d = None
    if isinstance(d, dict) and d.get("steps") and "timing" not in d and "timing_err" not in d:
        store = _bg_store()          # 새 통계(언제 사고 언제 꺾였나)가 아직 없는 옛 결과면 15분마다 다시 받아 봐요
        with store["lock"]:
            it = store["items"].get(key)
            if it and not it["busy"]:
                it["t"] = min(it["t"], time.time() - ttl + 900)
    return d if isinstance(d, dict) and d.get("steps") else None


def lab_situation(d: dict | None = None) -> dict | None:
    """오늘 코스피가 과거 분포의 어디쯤인지(2분마다). 자료가 없으면 None."""
    d = d or load_lab()
    if not d or data.MOCK:
        return None
    now = data.now_kst()
    key = ("lab_sit", d.get("built"), now.date(), now.hour * 30 + now.minute // 2)
    memo = _memo_store().setdefault("lab", {})
    if key not in memo:
        h = load_index_long("KOSPI")
        c = pd.to_numeric(h["close"], errors="coerce").dropna().to_numpy() if len(h) else np.zeros(0)
        v, day = (bt.sit_feats(c[-600:])[-1], pd.Timestamp(h["date"].iloc[-1])) if len(c) > 330 else (d["sit"]["x"][-1], pd.Timestamp(d["sit"]["d"][-1]))
        r = bt.situation(v, d["sit"])
        if r:
            r["now"], r["day"] = [float(x) for x in v], day
        memo.clear()
        memo[key] = r
    return memo[key]


def _sit_word(s: dict) -> tuple[str, str]:
    if len(s["odd"]) >= 2 or s["far"]:
        return "과거에 거의 없던 상황", "#C0262E"
    if s["odd"]:
        return "드문 상황", "#B45309"
    if any(p < 5 or p > 95 for p in s["pct"]):
        return "과거에 있긴 했지만 흔하지 않은 상황", "#B45309"
    return "과거에 자주 있던 상황", "#15803D"


def _lab_warn() -> None:
    """매매 판단 위: 과거에 거의 없던 상황일 때만 한 줄(평소엔 아무것도 안 보여요)."""
    try:
        s = lab_situation()
        if s and _sit_word(s)[1] == "#C0262E":
            what = " · ".join(f"{bt.SIT[i][1]} {s['now'][i]:+.1f}%" for i in s["odd"]) or "여러 숫자의 조합"
            st.markdown(HM_CSS + f'<div class="pstrip"><b style="color:#C0262E">지금은 과거에 거의 없던 상황</b><span>{what}</span>'
                        f'<span>과거 통계가 잘 안 맞는 구간이라 숫자보다 직접 판단이 먼저예요</span>'
                        f'<a class="r" href="{_tab_url("🧪 원칙 검증")}" target="_self" style="color:var(--pri-ink);text-decoration:none">자세히 →</a></div>', unsafe_allow_html=True)
    except Exception as e:  # noqa: BLE001 — 참고 한 줄이라 실패해도 화면은 계속
        _log_tab_err("과거에 없던 상황", e)


LAB_HUMAN = [
    ("future", "미래 예측", "오를지 내릴지는 아무도 몰라요. 틀렸을 때 팔 가격을 먼저 정했나요?"),
    ("field", "현장 정보", "제품·매장·업계 사람 이야기처럼 숫자로 안 나오는 것을 확인했나요?"),
    ("insight", "통찰", "이 종목이 오를 이유를 내 말로 한 문장으로 말할 수 있나요?"),
    ("new", "과거에 없던 상황", "아래 '지금은 과거에 있던 상황인가'를 봤나요?"),
    ("shock", "돌발 변수", "밤사이 악재로 손절가보다 훨씬 아래에서 시작해도 괜찮은 금액인가요?"),
    ("crowd", "비합리적 수급", "남들이 몰려서 사는 자리를 뒤늦게 따라가는 건 아닌가요?"),
]


def _lab_split(df: pd.DataFrame, histories: dict, quotes: dict, d: dict | None) -> None:
    """왼쪽: 대시보드가 지금 끝낸 일(실제 숫자) · 오른쪽: 내가 직접 확인할 6가지."""
    kr = df[df["code"].map(data.is_kr)].drop_duplicates("code")
    near = int((pd.to_numeric(kr["to_high"], errors="coerce") <= 5).sum()) if "to_high" in kr else 0
    nq = int(kr["price"].notna().sum())
    nh = sum(1 for v in histories.values() if v and v[1] is not None and len(v[1]))
    nf = load_newsfeed() or {}
    nn = sum(len(v) for v in nf.values() if isinstance(v, (list, tuple)))
    oks = [(data.index_summary(load_indexes().get(sym, (data.empty_frame(), None))[0]) or {}).get("above60") for sym in data.MARKETS.values()]
    nl, sg = len(lead_groups(df)), len(_ia_sig(df, histories, quotes).get("signals") or [])
    if False in oks or not nl:
        verdict = "본매매 쉼"
    elif None in oks:
        verdict = "지수 확인 중"
    else:
        verdict = "본매매 가능"
    me = d["steps"][-1] if d else None
    rows = [
        ("데이터 정리", f"시세와 일봉{f" {nh:,}종목" if nh else ""}을 모아 한 표로", f"{nq:,}종목" if nq else "받는 중", "📋 리스트"),
        ("시각화", "테마 지도 · 차트 · 수급 그림", "보기", "🗺️ 테마 지도"),
        ("뉴스 정리", "국내·해외 뉴스를 5분마다 새로", f"{nn}건" if nn else "받는 중", "📰 뉴스"),
        ("과거 패턴 · 백테스트", "내 원칙을 과거에 그대로 돌려 성적을 냄", f"매매 {me['n']:,}번" if me else "준비 중", None),
        ("여러 종목 동시 감시", "52주 고가 5% 안에 들어온 종목", f"{near}종목" if nq else "받는 중", "🏁 신고가 후보"),
        ("감정 없는 원칙 판정", f"지수 60일선 → 주도섹터 {nl}개 → 매수 신호 {sg}종목", verdict, "🧭 매매 판단"),
    ]
    L, R = st.columns(2, gap="medium")
    with L:
        st.markdown('<div class="hm-card">' + _hm_head("대시보드가 대신하는 일", "지금 끝낸 것")
                    + "".join(f'<div class="lb-r"><div><b>{a}</b><small>{b}</small></div><div class="v">'
                              + (f'<a href="{_tab_url(t)}" target="_self">{v} →</a>' if t else v) + '</div></div>' for a, b, v, t in rows) + '</div>', unsafe_allow_html=True)
    with R, st.container(key="lab_human", border=True):
        st.markdown(_hm_head("내가 직접 판단할 일", "사기 전에 하나씩 확인"), unsafe_allow_html=True)
        n = sum(st.checkbox(f"**{t}** — {q}", key=f"lab_ck_{k}") for k, t, q in LAB_HUMAN)
        left = len(LAB_HUMAN) - n
        st.caption(("여섯 가지를 모두 확인했어요. " if not left else f"아직 확인 안 한 것 {left}가지. ")
                   + "이 여섯 가지는 AI도 대신 못 해요. 체크는 이 화면에만 남고 저장되지 않아요.")


def _lab_sit(d: dict) -> None:
    s = lab_situation(d)
    head = _hm_head("지금은 과거에 있던 상황인가", f'코스피 {d["sit"]["d"][0][:4]}년부터 {len(d["sit"]["d"]):,}일과 비교')
    if not s:
        st.markdown(f'<div class="hm-card">{head}<div class="lb-say">코스피 자료를 확인하는 중이에요.</div></div>', unsafe_allow_html=True)
        return
    w, c = _sit_word(s)
    o = f'<div class="lb-say"><b style="color:{c}">{w}</b>'
    if s["odd"]:
        o += "이에요. " + ", ".join(f"{bt.SIT[i][1]} {s['now'][i]:+.1f}%" for i in s["odd"]) + "는 과거 날의 1%도 안 되던 숫자예요."
    elif s["far"]:
        o += "이에요. 숫자 하나하나는 있던 값이지만, 이 조합과 닮은 날이 드물어요."
    elif c != "#15803D":
        o += "이에요. " + ", ".join(f"{bt.SIT[i][1]} {s['now'][i]:+.1f}%" for i, p in enumerate(s["pct"]) if p < 5 or p > 95) + "는 과거 날의 5%도 안 되던 숫자예요."
    else:
        o += "이에요."
    o += '</div>'
    for i, (_, nm, u) in enumerate(bt.SIT):
        p, x = s["pct"][i], s["now"][i]
        t = f"낮은 쪽 {max(p, .1):.0f}%" if p < 50 else f"높은 쪽 {max(100 - p, .1):.0f}%"
        if p < 1 or p > 99:
            t = "과거에 1% 미만"
        o += (f'<div class="lb-p"><span>{nm}</span><span class="x">{x:.1f}{u}</span>' if i == 5 else f'<div class="lb-p"><span>{nm}</span><span class="x">{x:+.1f}{u}</span>')
        o += f'<span class="bar"><i class="{"o" if i in s["odd"] else ""}" style="left:{min(max(p, .5), 99.5):.1f}%"></i></span><span class="t">{t}</span></div>'
    o += (f'<div class="lb-n"><b>지금과 가장 닮은 과거 {s["n"]}번</b>의 그 뒤 20거래일: 오른 때 {s["up"]}번, 내린 때 {s["n"] - s["up"]}번. '
          f'가운데 값 {s["mid"]:+.1f}%, 열에 여덟은 {s["lo"]:+.1f}% ~ {s["hi"]:+.1f}% 사이. 아무 날이나 골라도 오른 때가 {s["all_up"]:.0f}%였어요. '
          f'범위가 이렇게 넓어서 방향 예측에는 못 써요. {s["day"]:%m/%d} 기준.</div>')
    st.markdown(f'<div class="hm-card">{head}{o}</div>', unsafe_allow_html=True)


def _lab_bt(d: dict) -> None:
    S = {x["k"]: x for x in d["steps"]}
    e, r, pf = S["e"], S["rand"], d.get("pf") or {}
    f = lambda v, k=2: "-" if v is None else f"{v:+.{k}f}"  # noqa: E731
    y0, y1 = d["from"][:7].replace("-", "."), d["to"].replace("-", ".")
    beat = "" if not pf else (f' 같은 기간 계좌로 굴리면 {pf["total"]:+,.0f}%로 코스피({pf["k_total"]:+,.0f}%)보다 ' + ("나았어요." if pf["total"] > pf["k_total"] else "<b>못했어요</b>."))
    head = _hm_head("내 원칙을 과거에 그대로 돌려 보면", f'{y0} ~ {y1} · 국내 {d["n_codes"]:,}종목')
    if not e.get("n"):
        st.markdown(f'<div class="hm-card">{head}<div class="lb-say">조건을 모두 통과한 매매가 없었어요.</div></div>', unsafe_allow_html=True)
        return
    if e["lo"] > max(r["R"], 0):
        v = ("#15803D", "아무 날 산 것보다 나았고, 우연으로 보기 어려워요")
    elif e["R"] > r["R"]:
        v = ("#B45309", "아무 날 산 것보다 평균은 나았지만, 우연일 가능성을 지우지 못했어요")
    else:
        v = ("#C0262E", "아무 날 산 것보다 낫지 않았어요")
    say = (f'<div class="lb-say"><b style="color:{v[0]}">{v[1]}.</b> {e["n"]:,}번 사서 이익 <b>{e["win"]:.0f}%</b>, 본전 {e.get("even") or 0:.0f}%, 나머지는 손절. 한 번에 평균 <b>{f(e["R"])}R</b>'
           f'(손절 폭의 {abs(e["R"]):.2f}배 {"이익" if e["R"] >= 0 else "손실"})이에요. 이긴 매매는 평균 {f(e["aw"], 1)}R, 진 매매는 {f(e["al"], 1)}R. '
           f'연속으로 진 최대 횟수는 <b>{e["streak"]}번</b>이에요.{beat}</div>')
    tb = '<div class="lb-w"><table class="lb-t"><tr><th>조건을 하나씩 더하면</th><th>매매</th><th>이긴 비율</th><th>평균 수익률</th><th>평균 R</th><th>95% 범위</th><th>번 돈÷잃은 돈</th><th>보유(거래일)</th></tr>'
    for x in d["steps"]:
        if not x.get("n"):
            continue
        cl = "me" if x["k"] == "e" else "base" if x["k"] == "rand" else ""
        tb += (f'<tr class="{cl}"><td>{x["name"]}</td><td>{x["n"]:,}</td><td>{x["win"]:.0f}%</td><td>{f(x["ret"])}%</td><td>{f(x["R"])}</td>'
               f'<td>{f(x["lo"])} ~ {f(x["hi"])}</td><td>{"-" if x["pf"] is None else format(x["pf"], ".2f")}</td><td>{x["hold"]}</td></tr>')
    tb += '</table></div>'
    st.markdown(f'<div class="hm-card">{head}{say}{tb}<div class="lb-n">신호가 뜬 <b>다음 날 시가</b>에 사고, 손절 8%(또는 ATR), 3R에서 절반, 나머지는 5일선이 50일선 아래로 가면 정리. '
                f'매매마다 비용 {d["cost"]}%를 뺐어요. 1R = 손절 폭만큼의 돈.</div></div>', unsafe_allow_html=True)
    L, R = st.columns([1.35, 1], gap="medium")
    with L, st.container(key="lab_eq", border=True):
        if pf:
            st.markdown(_hm_head("자금 규칙까지 넣은 계좌", "종목당 위험 1.5% · 최대 8종목"), unsafe_allow_html=True)
            w = pd.DataFrame({"날짜": pd.to_datetime(pf["d"]), "내 원칙": pf["eq"], "코스피": pf["ks"]}).melt("날짜", var_name="구분", value_name="배")
            st.altair_chart(alt.Chart(w).mark_line(strokeWidth=2).encode(
                x=alt.X("날짜:T", title=None, axis=alt.Axis(format="%Y", grid=False, tickCount="year", labelOverlap=True)),
                y=alt.Y("배:Q", title="처음 돈의 몇 배", scale=alt.Scale(type="log", nice=False), axis=alt.Axis(format=".1f", tickCount=5)),
                color=alt.Color("구분:N", scale=alt.Scale(domain=["내 원칙", "코스피"], range=["#5B47F5", "#9AA3B2"]), legend=alt.Legend(orient="top", title=None)),
                tooltip=[alt.Tooltip("날짜:T", format="%Y-%m-%d"), "구분:N", alt.Tooltip("배:Q", format=".2f")]).properties(height=270, width="container"))
            st.markdown(f'<div class="lb-n">내 원칙 {pf["total"]:+,.0f}% (연 {f(pf["cagr"], 1)}%), 가장 깊이 빠졌을 때 {pf["mdd"]:.0f}% · '
                        f'코스피 {pf["k_total"]:+,.0f}%, 가장 깊이 {pf["k_mdd"]:.0f}%</div>', unsafe_allow_html=True)
    with R, st.container(key="lab_yr", border=True):
        st.markdown(_hm_head("해마다 달라요", "평균 R"), unsafe_allow_html=True)
        tb = '<div class="lb-w"><table class="lb-t" style="min-width:0"><tr><th>산 해</th><th>매매</th><th>이긴 비율</th><th>내 원칙</th><th>아무 날</th></tr>'
        for y in d["years"]:
            a, b = y["e"], y["r"]
            col = "" if not a.get("n") else f' style="color:{"#C0262E" if a["R"] > 0 else "#1D4ED8"};font-weight:800"'
            tb += (f'<tr><td>{y["y"]}</td><td>{a.get("n", 0):,}</td><td>{format(a["win"], ".0f") + "%" if a.get("n") else "-"}</td><td{col}>{f(a["R"]) if a.get("n") else "-"}</td>'
                   f'<td>{f(b["R"]) if b.get("n") else "-"}</td></tr>')
        st.markdown(tb + '</table></div>', unsafe_allow_html=True)
    g = d.get("gap") or {}
    st.markdown(f'<div class="hm-card">{_hm_head("이 숫자를 믿으면 안 되는 만큼")}<div class="lb-n" style="margin:0">'
                f'· 지금 상장된 종목으로만 재서 사라진 회사가 빠졌어요. <b>실제보다 좋게 나온 숫자</b>예요.<br>'
                f'· 영업이익 정배열과 섹터 대장주 조건은 그때 자료가 없어 뺐고, 업종은 지금 분류예요.<br>'
                f'· 손절가를 정해도 {g.get("n", 0):,}번 중 {g.get("over", 0):,}번은 갭하락으로 더 잃었어요. 가장 나빴던 매매는 {f(g.get("worst"), 1)}%.<br>'
                f'· 과거 성적은 앞날을 약속하지 않아요. 그래서 아래에 오늘 이후 성적을 따로 쌓아요.</div></div>', unsafe_allow_html=True)


# ── 언제 사면 좋았나 · 추세는 언제 꺾였나 ──
def _lw_mark(x: dict | None, base: float | None) -> str:
    """칸의 95% 범위가 전체 평균(base)보다 통째로 위/아래면 '확실히' 표시(30번 미만은 표시 안 함)."""
    if not x or (x.get("n") or 0) < 30 or base is None or x.get("lo") is None:
        return ""
    if x["lo"] > base:
        return "g"
    if x["hi"] < base:
        return "b"
    return ""


def _lw_cell(x: dict | None, base: float | None, mx: float) -> str:
    if not x or not x.get("n"):
        return '<div class="lw-v"><small>없음</small></div>'
    R = x["R"]
    w = min(abs(R) / mx, 1) * 50
    bar = (f'<i style="left:50%;width:{w:.1f}%;background:{UP}"></i>' if R >= 0 else f'<i style="right:50%;width:{w:.1f}%;background:{DOWN}"></i>')
    m = _lw_mark(x, base)
    tag = {"g": '<em class="g">확실히 좋음</em>', "b": '<em class="b">확실히 나쁨</em>'}.get(m, "")
    few = " · 적어서 참고만" if x["n"] < 30 else ""
    return (f'<div class="lw-v"><b style="color:{_sign_color(R)}">{R:+.2f}R</b>{tag}<div class="lw-bar">{bar}</div>'
            f'<small>{x["n"]:,}번 · 이김 {x["win"]:.0f}%{few}</small></div>')


def _lw_cond(cond: list, ba: float | None, be: float | None, la: str, le: str) -> str:
    cards = []
    for c in cond:
        vals = [abs(v["R"]) for r in c["rows"] for v in (r["a"], r.get("e") or {}) if v and v.get("n")]
        mx = max(vals + [0.25])
        body = "".join(f'<div class="lw-r"><span class="b">{html.escape(r["b"])}</span>{_lw_cell(r["a"], ba, mx)}{_lw_cell(r.get("e"), be, mx)}</div>'
                       for r in c["rows"] if (r["a"] or {}).get("n") or (r.get("e") or {}).get("n"))
        cards.append(f'<div class="lw-c"><div class="lw-h">{html.escape(c["name"])}</div>'
                     f'<div class="lw-r hd"><span></span><span>{la}</span><span>{le}</span></div>{body}</div>')
    return '<div class="lw-g">' + "".join(cards) + '</div>'


def _lw_picks(cond: list, base: float | None, side: str, kind: str, k: int = 3) -> list[tuple]:
    """'확실히 좋음/나쁨' 칸 → [(조건, 칸, 칸 성적)] 평균 R 순."""
    got = [(c["name"], r["b"], r[side]) for c in cond for r in c["rows"] if _lw_mark(r.get(side), base) == kind]
    return sorted(got, key=lambda g: -g[2]["R"] if kind == "g" else g[2]["R"])[:k]


def _lw_entry_best(rows: list) -> tuple[dict | None, dict | None]:
    ok = [r for r in rows if (r.get("n") or 0) >= 30 and r.get("ev") is not None]
    best = max(ok, key=lambda r: r["ev"], default=None)
    cur = next((r for r in rows if r["k"] == "o1"), None)
    return best, cur


def _lw_entry(rows: list, note: str) -> str:
    f = lambda v, k=2: "-" if v is None else f"{v:+.{k}f}"  # noqa: E731
    best, cur = _lw_entry_best(rows)
    tb = ('<div class="lb-w"><table class="lb-t"><tr><th>사는 방법</th><th>산 비율</th><th>매매</th><th>이긴 비율</th><th>평균 R</th><th>95% 범위</th>'
          '<th>신호 하나당 기대</th><th>보유(거래일)</th></tr>')
    for r in rows:
        if not r.get("n"):
            tb += f'<tr><td>{html.escape(r["name"])}</td><td>{r["fill"]:.0f}%</td><td colspan="6">산 적 없음</td></tr>'
            continue
        cl = "best" if best and r["k"] == best["k"] else ""
        mark = "<small>가장 좋음</small>" if cl else ("<small>지금 방식</small>" if r["k"] == "o1" else "")
        tb += (f'<tr class="{cl}"><td>{html.escape(r["name"])}{mark}</td><td>{r["fill"]:.0f}%</td><td>{r["n"]:,}</td><td>{r["win"]:.0f}%</td>'
               f'<td style="color:{_sign_color(r["R"])}">{f(r["R"])}</td><td>{f(r["lo"])} ~ {f(r["hi"])}</td>'
               f'<td style="color:{_sign_color(r["ev"])};font-weight:800">{f(r["ev"])}R</td><td>{r["hold"]}</td></tr>')
    return tb + f'</table></div><div class="lb-n">{note}</div>'


def _lw_entry_say(rows: list, what: str) -> str:
    best, cur = _lw_entry_best(rows)
    if not best:
        return f'<div class="lb-say">{what} 신호가 적어서 사는 방법을 비교할 수 없었어요.</div>'
    f2 = lambda v: f"{v:+.2f}"  # noqa: E731
    s = f'<div class="lb-say">{what} {best["sig"]:,}번을 여러 방식으로 사 봤어요. 신호 하나당 기대가 가장 높았던 방법: <b>{html.escape(best["name"])}</b>({f2(best["ev"])}R).'
    if cur and cur.get("n") and best["k"] != "o1":
        same = cur["R"] >= best["lo"]
        s += (f' 지금 방식(다음 날 시가)은 {f2(cur["ev"])}R. ' + ("다만 차이가 95% 범위 안이라 <b>우연일 수 있어요</b>." if same else "차이가 95% 범위를 벗어나 <b>의미 있는 차이</b>로 보여요."))
    elif cur and best["k"] == "o1":
        s += " 지금 방식(다음 날 시가)이 가장 나았어요."
    return s + "</div>"


def _lw_cond_say(cond: list, ba: float | None, be: float | None, la: str, le: str) -> str:
    out = []
    for side, base, lab in (("a", ba, la), ("e", be, le)):
        g, b = _lw_picks(cond, base, side, "g"), _lw_picks(cond, base, side, "b")
        if not g and not b:
            out.append(f'<b>{lab}</b>: 전체 평균과 확실히 다른 조건이 없었어요.')
            continue
        bits = []
        if g:
            bits.append("좋았던 때 — " + " · ".join(f'{html.escape(n)} <b>{html.escape(x)}</b>({v["R"]:+.2f}R)' for n, x, v in g))
        if b:
            bits.append("나빴던 때 — " + " · ".join(f'{html.escape(n)} <b>{html.escape(x)}</b>({v["R"]:+.2f}R)' for n, x, v in b))
        out.append(f'<b>{lab}</b>: ' + " / ".join(bits))
    return ('<div class="lb-n" style="font-size:.88rem;color:var(--ink)">' + "<br>".join(out)
            + f'<br><span style="color:var(--sub)">평균: {la} {"-" if ba is None else format(ba, "+.2f")}R · {le} {"-" if be is None else format(be, "+.2f")}R. '
              '‘확실히’ = 그 칸의 95% 범위가 전체 평균보다 통째로 위(또는 아래). 칸을 많이 나눌수록 우연히 좋아 보이는 칸도 생겨요.</span></div>')


def _lw_brk(tm: dict) -> None:
    B = tm["brk"]
    ba, be = (B["base"]["a"] or {}).get("R"), (B["base"]["e"] or {}).get("R")
    which = st.segmented_control("기준 신호", ["내 원칙 신호", "거래량·장대양봉 돌파 신호"], default="내 원칙 신호", key="lw_brk_set",
                                 label_visibility="collapsed") or "내 원칙 신호"
    rows = B["entry"] if which == "내 원칙 신호" else B.get("entry_b") or B["entry"]
    st.markdown(_hm_head("언제 사면 좋았나", f"{which} · 청산은 같은 규칙") + _lw_entry_say(rows, which)
                + _lw_entry(rows, "‘신호 하나당 기대’ = 평균 R × 산 비율. 눌림을 기다리다 못 산 신호는 0R로 쳐서, 못 산 기회까지 공정하게 비교해요. "
                                  "‘당일 종가’는 장 마감 직전에 신호를 확인하고 사는 경우예요. 상한가로 잠긴 날은 못 산 것으로 쳐요."), unsafe_allow_html=True)
    st.markdown(_hm_head("어떤 상황의 돌파가 좋았나", "신호가 뜬 날의 상황별 평균 R")
                + _lw_cond_say(B["cond"], ba, be, "모든 돌파", "내 원칙")
                + _lw_cond(B["cond"], ba, be, f'모든 돌파 {B["base"]["a"].get("n", 0):,}번', f'내 원칙 {B["base"]["e"].get("n", 0):,}번'), unsafe_allow_html=True)


def _lw_ia(tm: dict) -> None:
    A = tm["ia"]
    ba, be = (A["base"]["a"] or {}).get("R"), (A["base"]["e"] or {}).get("R")
    a, e = A["base"]["a"], A["base"]["e"]
    r = tm.get("rule_ia") or {}
    st.markdown(f'<div class="lb-say">과거에 업종 안 {r.get("min_n", 2)}종목↑가 같은 날 거래량 {r.get("vol", 1.5)}배↑ · {r.get("chg", 3):.0f}%↑ 양봉을 낸 날(인더스트리 액션)이 '
                f'<b>{A["days"]:,}번</b>(업종×날) 있었어요. 그날 액션 종목을 다음 날 시가에 다 샀다면 {a.get("n", 0):,}번 · 평균 <b>{(a.get("R") or 0):+.2f}R</b>, '
                f'내 원칙(주도섹터 가능성·저항 5% 안·종가 강도·RS·20일선)을 통과한 것만 샀다면 {e.get("n", 0):,}번 · 평균 <b>{(e.get("R") or 0):+.2f}R</b>이에요.</div>',
                unsafe_allow_html=True)
    st.markdown(_hm_head("액션이 뜬 뒤 언제 사면 좋았나", "내 원칙을 통과한 액션 종목 · 청산은 같은 규칙") + _lw_entry_say(A["entry"], "인더스트리 액션 신호")
                + _lw_entry(A["entry"], "일봉 자료라 ‘아침 1차 매수’는 따로 못 재요. ‘당일 종가’가 종가 2차 매수에 해당해요. "
                                        "‘신호 하나당 기대’ = 평균 R × 산 비율(못 산 신호는 0R)."), unsafe_allow_html=True)
    st.markdown(_hm_head("어떤 액션이 좋았나", "액션이 뜬 날의 상황별 평균 R")
                + _lw_cond_say(A["cond"], ba, be, "액션 종목 전부", "내 원칙")
                + _lw_cond(A["cond"], ba, be, f'액션 종목 전부 {a.get("n", 0):,}번', f'내 원칙 {e.get("n", 0):,}번'), unsafe_allow_html=True)


def _lw_trend_rank(T: dict) -> list:
    """믿을 만한 순: 고점 근처에서 떴을 때 진짜 꺾인 비율이 '같은 자리(고점에서 비슷하게 빠진 아무 날)' 평소의 몇 배인지(100번 이상 먼저)."""
    b = (T.get("base") or {}).get("down") or 0
    rows = []
    for s in T["sig"]:
        if s.get("n"):
            ex = s.get("exp") or b
            rows.append({**s, "ex": ex, "lift": s["down"] / ex if ex else None})
    return sorted(rows, key=lambda s: (s["n"] >= 100, s["lift"] or 0), reverse=True)


def _lw_trend(tm: dict) -> None:
    T = tm["trend"]
    b = T.get("base") or {}
    pct = lambda a, c: f"{a / c * 100:.0f}%" if c else "-"  # noqa: E731
    st.markdown(f'<div class="lb-say">52주 신고가 돌파를 다음 날 시가에 산 {T["n"]:,}번을 1년(250거래일) 따라가 봤어요. '
                f'<b>{T["trend"]:,}번({pct(T["trend"], T["n"])})</b>이 손절가를 깨기 전에 손절 폭의 {T["up_r"]:.0f}배(+{T["up_r"]:.0f}R) 넘게 오르는 추세가 됐고, '
                f'그중 <b>{T["broke"]:,}번</b>이 고점(종가) 대비 -{T["drop"]:.0f}%로 꺾였어요({T["alive"]:,}번은 1년 안에 안 꺾임). '
                f'꺾인 추세의 고점은 돌파 뒤 보통 <b>{T.get("days_med") or "-"}거래일째</b>, 그때 수익은 보통 <b>{T.get("R_med") or "-"}R</b>이었어요.</div>', unsafe_allow_html=True)

    def hist(rows, title):
        mx = max([r["n"] for r in rows] + [1])
        tot = sum(r["n"] for r in rows) or 1
        return (f'<div><div class="lw-h">{title}</div><div class="lw-hist">'
                + "".join(f'<span>{r["b"]}</span><span class="bar"><i style="width:{r["n"] / mx * 100:.0f}%"></i></span><span>{r["n"] / tot * 100:.0f}%</span>' for r in rows)
                + '</div></div>')
    if T.get("days"):
        st.markdown('<div class="lw-2">' + hist(T["days"], "언제 꺾였나: 돌파 뒤 고점까지 걸린 거래일") + hist(T["peakR"], "얼마나 오르고 꺾였나: 고점 수익(R)") + '</div>',
                    unsafe_allow_html=True)
    lad = T.get("ladder") or []
    if lad:
        mx = max([x["down"] for x in lad] + [1])
        st.markdown('<div class="lw-h" style="margin-top:.4rem">고점에서 얼마나 빠졌을 때 진짜 꺾였나</div><div class="lw-hist" style="grid-template-columns:7.5rem minmax(0,1fr) 9.5rem">'
                    + "".join(f'<span>{x["b"]}</span><span class="bar"><i style="width:{x["down"] / mx * 100:.0f}%;background:{DOWN}"></i></span>'
                              f'<span>-{T["drop"]:.0f}%까지 {x["down"]:.0f}%</span>' for x in lad)
                    + f'</div><div class="lb-n">추세가 생긴 뒤 꺾이기 전 날들 중, 그날 고점(종가)에서 이만큼 빠져 있을 때 다시 신고가를 가기 전에 -{T["drop"]:.0f}%까지 먼저 빠진 비율이에요.</div>',
                    unsafe_allow_html=True)
    rows = _lw_trend_rank(T)
    good = [s for s in rows if s["n"] >= 100 and (s["lift"] or 0) >= 1.5]
    noise = [s for s in rows if s["n"] >= 100 and (s["lift"] or 0) < 1.15]
    say = f'<div class="lb-say">추세가 살아 있을 때(고점 10% 안) 아무 날이나 보면, 그 뒤 신고가를 다시 가기 전에 -{T["drop"]:.0f}%까지 먼저 빠진 때가 <b>{b.get("down", 0):.0f}%</b>였어요(평소). '
    if good:
        g = good[0]
        say += (f'가장 믿을 만한 경고는 <b>{html.escape(g["name"])}</b> — 떴을 때 {g["down"]:.0f}%가 진짜 꺾였어요(고점에서 비슷하게 빠진 평소 날 {g["ex"]:.0f}%의 {g["lift"]:.1f}배). '
                + ('그다음은 ' + ", ".join(f'{html.escape(s["name"])}({s["down"]:.0f}%, {s["lift"]:.1f}배)' for s in good[1:3]) + '. ' if len(good) > 1 else ""))
    else:
        lifts = [s["lift"] for s in rows if s["n"] >= 100 and s["lift"]]
        say += (f'그런데 고점에서 <b>이미 빠진 폭</b>이 같은 평소 날과 견주면, 어떤 신호도 꺾임을 1.5배 넘게 더 잘 맞히지 못했어요'
                + (f'(모두 {min(lifts):.1f}~{max(lifts):.1f}배)' if lifts else "") + '. 꺾일지는 신호 종류보다 <b>고점에서 얼마나 빠졌나</b>가 거의 다 말해 줬어요. ')
    use = [s for s in rows if s["n"] >= 100 and (s.get("recall") or 0) >= 40 and s.get("lead") is not None and s.get("dd") is not None]
    if len(use) >= 2:
        e1, e2 = min(use, key=lambda s: s["lead"]), max(use, key=lambda s: s["lead"])
        if e1["k"] != e2["k"]:
            say += (f'빨리 뜨는 신호일수록 헛신호가 많고, 늦게 뜰수록 잘 맞지만 이미 많이 빠진 뒤예요 — <b>{html.escape(e1["name"])}</b> 신호는 꺾인 추세에서 고점 뒤 보통 {e1["lead"]:.0f}일째(고점 대비 {e1["dd"]:+.0f}%) 떴고 '
                    f'고점 근처에서 떴을 때 {e1["down"]:.0f}%만 진짜 꺾였어요. <b>{html.escape(e2["name"])}</b> 신호는 {e2["lead"]:.0f}일째({e2["dd"]:+.0f}%) 떴고 {e2["down"]:.0f}%가 꺾였어요.')
    st.markdown(say + '</div>', unsafe_allow_html=True)
    f = lambda v, k=1, u="%": "-" if v is None else f"{v:+.{k}f}{u}"  # noqa: E731
    tb = ('<div class="lb-w"><table class="lb-t" style="min-width:1060px"><tr><th>신호(고점 10% 안에서 처음 뜬 날)</th><th>뜬 횟수</th><th>그날 고점 대비</th><th>그 뒤 진짜 꺾임</th>'
          '<th>같은 자리 평소</th><th>몇 배</th><th>다시 신고가</th><th>20일 뒤 수익 평균(가운데)</th><th>꺾인 추세에서 먼저 뜬 비율</th><th>고점 뒤 며칠째</th><th>그 뒤 더 빠진 폭</th></tr>')
    tb += (f'<tr class="base"><td>평소(아무 날)</td><td>{b.get("n", 0):,}</td><td>{f(b.get("ddf"))}</td><td>{b.get("down", 0):.0f}%</td><td>-</td><td>1.0배</td><td>{b.get("up", 0):.0f}%</td>'
           f'<td>{f(b.get("r20m"))} ({f(b.get("r20"))})</td><td>-</td><td>-</td><td>-</td></tr>')
    for s in rows:
        hot = s["n"] >= 100 and (s["lift"] or 0) >= 1.5
        lift = "-" if s["lift"] is None else f'{s["lift"]:.1f}배'
        few = "<small>적어서 참고만</small>" if s["n"] < 100 else ""
        tb += (f'<tr class="{"best" if hot else ""}"><td>{html.escape(s["name"])}{few}</td><td>{s["n"]:,}</td><td>{f(s.get("ddf"))}</td><td>{s["down"]:.0f}%</td>'
               f'<td>{s["ex"]:.0f}%</td><td>{lift}</td><td>{s["up"]:.0f}%</td>'
               f'<td><span style="color:{_sign_color(s.get("r20m") or 0)}">{f(s.get("r20m"))}</span> ({f(s.get("r20"))})</td><td>{"-" if s.get("recall") is None else format(s["recall"], ".0f") + "%"}</td>'
               f'<td>{"-" if s.get("lead") is None else format(s["lead"], ".0f") + "일"}</td><td>{f(s.get("more"))}</td></tr>')
    st.markdown(tb + '</table></div>'
                f'<div class="lb-n">‘진짜 꺾임’ = 신호가 뜬 뒤 {T["look"]}거래일 안에, 다시 신고가(종가)를 가기 전에 고점 대비 -{T["drop"]:.0f}%까지 먼저 빠진 비율. '
                '‘같은 자리 평소’ = 고점에서 비슷하게 빠져 있던 아무 날의 꺾임 비율(이미 많이 빠진 뒤 뜨는 신호는 -20%까지 남은 거리가 짧아 저절로 잘 맞아 보여서, 이것과 견줘 ‘몇 배’를 내요). '
                '‘꺾인 추세에서 먼저 뜬 비율’ = 실제로 꺾인 추세 중 고점 뒤 · -20% 전에 그 신호가 뜬 비율(5일선 이탈처럼 흔한 신호는 거의 늘 떠요). '
                '‘그 뒤 더 빠진 폭’ = 신호 날 종가에서 꺾인 뒤 60거래일 안 바닥까지(그날 팔았으면 피한 폭). '
                '상태 신호(이평선 아래·RS·지수)는 처음 바뀐 날만, 한 번 뜬 뒤에는 새 고점이 나와야 다시 세요.</div>', unsafe_allow_html=True)


def _lab_when(d: dict) -> None:
    """🎯 인더스트리 액션·52주 신고가 돌파: 언제 사면 좋았나 + 추세가 어떤 신호 뒤에 꺾였나."""
    tm = d.get("timing")
    head = _hm_head("언제 사고, 언제 꺾였나", "같은 11년 자료 · 같은 청산 규칙")
    if not tm:
        why = "계산 중 오류가 나서 다음 계산 때 다시 해요." if d.get("timing_err") else "다음 검증 계산(매주 토요일, 또는 지금 새로 돌리는 중)에 나와요."
        st.markdown(f'{head}<div class="lb-say">이 통계는 아직 없어요. {why}</div>', unsafe_allow_html=True)
        return
    B, A, T = tm["brk"], tm["ia"], tm["trend"]
    bb, _ = _lw_entry_best(B["entry"])
    ib, _ = _lw_entry_best(A["entry"])
    tr = [s for s in _lw_trend_rank(T) if s["n"] >= 100 and (s["lift"] or 0) >= 1.5]
    gpick = _lw_picks(B["cond"], (B["base"]["a"] or {}).get("R"), "a", "g", 1)
    ipick = _lw_picks(A["cond"], (A["base"]["a"] or {}).get("R"), "a", "g", 1)
    box = lambda t, x, s: f'<div><div class="t">{t}</div><div class="x">{x}</div><small>{s}</small></div>'  # noqa: E731
    st.markdown(head + '<div class="lw-sum">'
                + box("52주 신고가 돌파", f'{html.escape(bb["name"])} 매수가 가장 나았어요' if bb else "비교할 신호가 적어요",
                      (f'신호 하나당 {bb["ev"]:+.2f}R' + (f' · 좋았던 때: {html.escape(gpick[0][0])} {html.escape(gpick[0][1])}' if gpick else "")) if bb else "")
                + box("인더스트리 액션", f'{html.escape(ib["name"])} 매수가 가장 나았어요' if ib else "비교할 신호가 적어요",
                      (f'신호 하나당 {ib["ev"]:+.2f}R' + (f' · 좋았던 때: {html.escape(ipick[0][0])} {html.escape(ipick[0][1])}' if ipick else "")) if ib else "")
                + box("추세가 꺾일 때", f'{html.escape(tr[0]["name"])}' if tr else "신호보다 ‘고점에서 빠진 폭’이 중요했어요",
                      (f'뜨면 {tr[0]["down"]:.0f}%가 -{T["drop"]:.0f}%까지 꺾임(같은 자리 평소 {tr[0]["ex"]:.0f}%) · 고점은 보통 돌파 뒤 {T.get("days_med")}거래일째')
                      if tr else (" · ".join(f'{x["b"]} → {x["down"]:.0f}%' for x in (T.get("ladder") or [])[1::2][:3])
                                  + f' 꺾임 · 고점은 보통 돌파 뒤 {T.get("days_med")}거래일째'))
                + '</div>', unsafe_allow_html=True)
    view = st.segmented_control("보기", ["52주 신고가 돌파", "인더스트리 액션", "추세 꺾임 신호"], default="52주 신고가 돌파", key="lw_view",
                                label_visibility="collapsed") or "52주 신고가 돌파"
    if view == "52주 신고가 돌파":
        _lw_brk(tm)
    elif view == "인더스트리 액션":
        _lw_ia(tm)
    else:
        _lw_trend(tm)
    st.markdown('<div class="lb-n">과거 통계는 앞날을 약속하지 않아요. 지금 상장된 종목만으로 쟀고(사라진 회사 빠짐), 영업이익·섹터 대장주 조건은 그때 자료가 없어 뺐어요. '
                '여러 칸으로 나눠 보면 우연히 좋아 보이는 칸이 생기니 ‘확실히’ 표시와 매매 횟수를 같이 보세요.</div>', unsafe_allow_html=True)


def _lab_live(d: dict) -> None:
    fz, L = d["freeze"].replace("-", "."), d["live"]
    st.markdown(_hm_head("진짜 실전 성적", f"{fz} 이후 새로 나온 신호만"), unsafe_allow_html=True)
    x = L["stat"]
    if x.get("n"):
        st.markdown(f'<div class="lb-say">{x["n"]}번 사서 {x["win"]:.0f}%가 이익, 평균 <b>{x["R"]:+.2f}R</b> (아직 들고 있는 것 {x["open"]}개 포함).'
                    + (" 30번이 안 돼서 아직 실력인지 운인지 말할 수 없어요." if x["n"] < 30 else "") + '</div>', unsafe_allow_html=True)
    else:
        st.markdown('<div class="lb-say">규칙을 굳힌 뒤 아직 새 신호가 없어요. 새로 나오는 신호가 매주 토요일 여기에 쌓여요. 지난 결과를 끼워 넣지 않아요.</div>', unsafe_allow_html=True)
    rows = L["rows"] or d["recent"]
    if not rows:
        return
    if not L["rows"]:
        st.caption("참고로 규칙을 굳히기 전, 과거 검증에서 가장 최근에 나온 매매예요(실전 성적 아님).")
    V = pd.DataFrame(rows)
    V = pd.DataFrame({"종목": V["name"], "업종": V["group"], "산 날": V["d0"], "산 값": V["e"], "판 날": V["d1"].fillna("보유 중"), "손절 폭": V["s"], "수익률": V["ret"], "R": V["R"], "끝난 이유": V["why"]})
    st.dataframe(V.style.format({"산 값": "{:,.0f}", "손절 폭": "{:.1f}%", "수익률": "{:+.1f}%", "R": "{:+.2f}"}).map(_won_c, subset=["수익률", "R"]), hide_index=True, width="stretch",
                 height=min(38 * (len(V) + 1), 420), column_config={"종목": st.column_config.Column(pinned=True)})


def render_lab(df: pd.DataFrame, histories: dict, quotes: dict):
    """🧪 원칙 검증: 대시보드가 하는 일과 내가 할 일 → 지금은 과거에 있던 상황인가 → 과거 성적 → 실전 성적."""
    st.markdown(HM_CSS + LAB_CSS, unsafe_allow_html=True)
    d = load_lab(wait=True)
    _lab_split(df, histories, quotes, d)
    if not d:
        st.info("검증 결과를 아직 못 받았어요. 1분쯤 뒤 화면을 다시 열어 주세요.")
        return
    _lab_sit(d)
    _lab_bt(d)
    with st.container(key="lab_when", border=True):
        try:
            _lab_when(d)
        except Exception as e:  # noqa: BLE001 — 새 통계가 깨져도 나머지 검증 화면은 보이게
            _log_tab_err("언제 사고 언제 꺾였나", e)
            st.caption("이 통계를 그리다 문제가 생겼어요. 나머지 검증 결과는 그대로예요.")
    with st.container(key="lab_live", border=True):
        _lab_live(d)
    st.caption(f'검증 계산 {d["built_kst"]} · 매주 토요일 새로 계산 · 공부용 통계이며 종목 추천이 아니에요.')


def _stale_warn() -> None:
    """지수 일봉이 묵었으면 숨기지 않고 크게 알려요(그 값으로 60일선을 판정하면 안 되니까)."""
    d = "" if data.MOCK else index_stale(load_indexes())
    if d:
        st.error(f"지수 일봉이 {d} 기준에 멈춰 있어요 — 60일선·국면 판정을 믿지 말고, 사이드바 '일봉 다시 받기'를 누르거나 잠시 뒤 다시 확인하세요.")


def render_principle_strip(df: pd.DataFrame, histories: dict, quotes: dict):
    """홈·매매 판단이 아닌 화면 위 한 줄: 어디서 보든 내 원칙의 지금 답이 먼저 보이게."""
    _stale_warn()
    hist = load_indexes()
    bits, oks = [], []
    for n, sym in data.MARKETS.items():
        sm = data.index_summary(hist.get(sym, (data.empty_frame(), None))[0]) or {}
        a = sm.get("above60")
        oks.append(a)
        c = "#15803D" if a else ("#C0262E" if a is False else "#6B7280")
        bits.append(f'<span>{n} 60일선 <b style="color:{c}">{"-" if a is None else ("위" if a else "아래")} {sm.get("dist60") or 0:+.1f}%</b></span>')
    nl = len(lead_groups(df))
    bits.append(f'<span>주도섹터 <b style="color:{"#15803D" if nl else "#C0262E"}">{nl}개</b></span>')
    sg = _ia_sig(df, histories, quotes).get("signals") or []
    bits.append(f'<span>원칙 매수 신호 <b style="color:{"#15803D" if sg else "#6B7280"}">{len(sg)}종목</b></span>')
    if False in oks or not nl:
        r = ("#B45309", "돌파 본매매 쉼" + (" — 정찰병 크기만" if nl else " — 주도섹터 없음"))
    elif None in oks:
        r = ("#6B7280", "지수 확인 중")
    else:
        r = ("#15803D", "본매매 가능 구간")
    st.markdown(HM_CSS + f'<div class="pstrip"><b>내 원칙</b>{"".join(bits)}<a class="r" href="{_tab_url("🧭 매매 판단")}" target="_self" '
                f'style="color:{r[0]};text-decoration:none">{r[1]} →</a></div>', unsafe_allow_html=True)


# ─────────────────────────── 메인 메뉴: 메뉴 6개 → 칸 → 보기(nav.py) ───────────────────────────
NAV_DESC = {
    "📰 뉴스": "국내·해외 증시 기사 — 5분마다 새로",
    "🎛️ 계기판": "내 원칙이 보는 숫자와 시장 온도(예탁금·신용·변동성·금리·원자재)", "🏛️ 지수·수급": "코스피·코스닥 · 투자자별 수급 · 환율·금리 차트",
    "🧪 원칙 검증": "대시보드가 대신하는 일과 내가 판단할 일 · 내 원칙의 과거 성적과 실전 성적",
    "🗺️ 테마 지도": "네이버 테마 전체의 등락·돈·신고가를 내 원칙으로 판정", "🧩 테마 쏠림": "상승 종목 · 거래대금 · 수급이 어느 테마에 몰렸나",
    "🔥 섹터 강세": "규칙을 통과한 주도섹터와 오늘 돈이 몰린 섹터 + 📅 1월 효과(1월 강세 업종 → 상반기)", "🧭 매매 판단": "국면 → 60일선 → 주도섹터 → 종목 → 리스크 순서로 지금 살지 말지",
    "📋 리스트": "코스피·코스닥 전 종목(사이드바에서 내 보드만도 가능) — 현재가·신고가 거리·수급", "📦 ETF": "국내 상장 ETF 전부(한국·미국) — 오늘 흐름·52주 신고가·기간 수익률·추세", "⭐ 내 종목": "내(친구) 관심종목과 포트폴리오",
    "🕯️ 차트": "종목 검색 → 일·주·월봉 차트", "📥 리포트": "리포트를 넣으면 종목이 보드에 반영",
    "👥 포트폴리오": "두 사람 수익 비교 · 매매 분석 · 기록 고치기",
    "💼 내 보유": "보유 종목을 내 원칙으로 점검", "👀 보유 살피기": "보유 종목 실시간 수급·뉴스 + AI 판단",
    "🏁 신고가 후보": "넥장까지 반영한 진짜 돌파·찍고 밀림", "🏔️ 신고가": "역사적·52주 신고가를 섹터별로",
    "🆕 신규상장": "최근 1년 신규상장(KIND 공식) — 공모가·상장 후 고점 돌파",
    "🔊 52주 최대 거래량": "1년 중 최대 거래량이 터진 종목 — 얼마나·왜(뉴스·섹터 동반)", "💥 거래량 폭발": "조용하다가 거래량이 터진 종목", "🏭 인더스트리 액션": "섹터 동반 거래량 1.5배↑ 매수 후보",
    "🎯 매수 후보": "내 원칙을 모두 통과한 종목", "🎯 초기 매수": "리 태너 — 표준 피벗보다 싸게 사는 자리",
    "🪃 눌림 타점": "지지선까지 쉬어 갈 때 + 1천만원 모의 매매", "🌙 종가배팅": "4인 관점(M·K·C·D) 오늘 후보 자동 점검 + 비교표", "⚖️ 1:2:6 매매": "후지모토 1:2:6 + 모의 계좌",
    "🚪 돌파 확인": "깡토 5강·12/9 — 진짜 돌파 vs 가짜 · 주봉 추세 있는 신고가만 · 돌파 전 선진입(VCP·포켓피봇)",
    "🧺 바닥 줍기": "깡토 하락장 백테스트 — 코스피 -12%↓일 때만 출동, 시총 1조↑ 20일선 -22%↓ 줍기 + 모의 계좌",
    "👑 주도주 찾기": "깡토 4강 RS — 시장(반 평균)보다 강한 종목 · RS·수급·섹터·주간 트리거가 모일 때",
    "🗺️ 큰 그림": "AI · 비AI · 그외 → 테마별 등락·신고가 확산·대장주", "💰 거래대금": "섹터별 거래대금 쏠림", "🚀 급상승": "섹터 안에서 가장 빠르게 치고 오르는 종목",
    "🔭 차기 주도": "이익·수급·신고가로 본 다음 주도섹터 후보", "🌱 회복 리더": "조정 뒤 먼저 회복하는 종목",
    "🪜 증거 쌓기": "실적 → 섹터 → 글로벌 → 근거, 증거만큼 비중", "🌏 글로벌 피어": "한국 분류 vs 해외 피어·수요처",
    "🚦 시장 신호": "FTD·분산일로 본 시장 국면 + 견조주", "📉 하락장 점검": "과대낙폭 vs 버티는 종목 — 섹터 점검(제주바람)", "🧭 시나리오": "시장 시나리오별 대응", "📣 실적·지분": "최근 분기 어닝 서프라이즈 · VC·펀드 지분 확대",
    "💵 현금창출": "저CAPEX·매출 성장·FCF 증가·낮은 부채 — 스스로 번 현금으로 크는 기업",
}
_TAB_IDX = nav.INDEX


def main_nav() -> str:
    """1줄: 메뉴 6개 · 2줄: 메뉴 안의 칸 · 3줄: 칸 안의 보기(2개 이상일 때만). 보고 있는 화면만 계산해요.
    ⚡ 콜백 없이 '화면의 막대 값'만 믿어요(가장 마지막에 누른 값이 이겨요). 서버가 막대 값을 써 넣는 건 처음 켤 때와
      다른 곳(카드 링크·검색 등)에서 화면을 옮길 때뿐이에요 — 전 화면으로 되돌아가던 문제를 막아요."""
    ss = st.session_state
    try:                          # 앱 안 링크(?tab=탭 이름&theme=테마)로 이동
        qt, qh = st.query_params.get("tab"), st.query_params.get("theme")
        if qt:
            if qt in nav.WHERE:
                ss["main_tab_sel"] = qt
            del st.query_params["tab"]
        if qh:
            ss["theme_pick"] = qh
            del st.query_params["theme"]
    except Exception:  # noqa: BLE001
        pass
    want = ss.get("main_tab_sel")
    if want not in nav.WHERE:
        # 서버가 다시 켜지거나 연결이 끊겼다 이어져도 보던 화면으로 돌아오게(주소 끝 ?t= 에 기억)
        try:
            qt = st.query_params.get("t")
        except Exception:  # noqa: BLE001
            qt = None
        want = qt if qt in nav.WHERE and qt != "👥 포트폴리오" else nav.HOME      # 앱을 새로 켜면 포트폴리오를 보던 중이었어도 홈부터
    last = ss.setdefault("nav_last6", {})           # {메뉴 번호: 마지막 칸, (메뉴, 칸): 마지막 보기}

    def remember(tab):
        p, q = nav.WHERE[tab]
        last[p], last[(p, q)] = q, tab
        return p, q
    if want != ss.get("_nav_seen"):                 # 처음이거나, 다른 곳에서 화면을 옮겼을 때만 막대 값을 맞춰요
        p, q = remember(want)
        ss["nav_group"], ss[f"nav_tab_{p}"], ss[f"nav_leaf_{p}_{q}"] = nav.PAGES[p], nav.NAV[p][1][q][0], want

    def bar(lab, opts, key, **kw):
        try:
            return st.segmented_control(lab, opts, key=key, label_visibility="collapsed", required=True, **kw)
        except TypeError:          # 예전 Streamlit(required 없음)
            return st.segmented_control(lab, opts, key=key, label_visibility="collapsed", **kw)
    with st.container(key="main_nav"):
        g = bar("메뉴", nav.PAGES, "nav_group", format_func=nav.page_label)
        p = nav.PAGES.index(g) if g in nav.PAGES else nav.WHERE[want][0]
        secs = [n for n, _ in nav.NAV[p][1]]
        q = 0
        if len(secs) > 1:
            if ss.get(f"nav_tab_{p}") not in secs:
                ss[f"nav_tab_{p}"] = secs[last.get(p, 0)]
            x = bar("칸", secs, f"nav_tab_{p}", format_func=nav.sec_label)
            q = secs.index(x) if x in secs else last.get(p, 0)
        tabs = nav.NAV[p][1][q][1]
        cur = tabs[0]
        if len(tabs) > 1:
            k = f"nav_leaf_{p}_{q}"
            if ss.get(k) not in tabs:
                ss[k] = last.get((p, q), tabs[0])
            x = bar("보기", tabs, k, format_func=nav.label)
            cur = x if x in tabs else last.get((p, q), tabs[0])
    remember(cur)
    if _from_outside():                             # (보안) 기계처럼 메뉴를 훑어 긁어가는지
        ip = _guard_ip()
        if cur != ss.get("_nav_seen") and not _is_owner() and guard.hit("move", ip):
            _guard_alert(ip, "메뉴를 너무 빠르게 훑음")
        _guard_stop(ip)
    ss["main_tab_sel"] = ss["_nav_seen"] = cur
    try:
        if st.query_params.get("t") != cur:
            st.query_params["t"] = cur
    except Exception:  # noqa: BLE001
        pass
    return cur


def _board_build() -> dict:
    """📦 화면 전체가 쓰는 자료 한 벌: 시세 · 일봉 · 표(df) · 데이터 버전. 화면을 그리지 않아서 뒤 일꾼도 부를 수 있어요."""
    _m0 = rss_mb()
    _tb = time.time()
    _lt = [time.time()]

    def lap(name):                                  # 어느 단계가 느린지 서버 기록에(1초 넘을 때만)
        _perf("보드 › " + name, _lt[0])
        _lt[0] = time.time()
    quotes, quote_error = load_quotes(KR_CODES + EXTRA_CODES)
    lap("시세")
    if scope_all and quotes:
        _share_scan_quotes(quotes)
    _m0 = _ph("시세", _m0)
    _QUOTES.clear()
    _QUOTES.update(quotes)
    shares_store = load_shares()
    lap("상장주식수")
    core_info = None
    small_hi_set = set()
    if scope_core:
        core, small_hi, core_info = core_view(quotes, shares_store["data"])
        small_hi_set = set(small_hi)
        keep = core | small_hi | set(OS_CODES)
        stocks_use = []
        for x in STOCKS_VIEW:
            if x["code"] in keep:
                if x["code"] in small_hi and x["code"] not in core:
                    x = dict(x, tags=list(x.get("tags") or []) + ["🆕 소형 신고가"])
                stocks_use.append(x)
        core_info.update(core=len(core), small_hi=len(small_hi))
    else:
        stocks_use = STOCKS_VIEW
    view_kr = tuple(sorted({x["code"] for x in stocks_use if data.is_kr(x["code"])}))
    view_os = tuple(sorted({x["code"] for x in stocks_use if not data.is_kr(x["code"])}))
    _bset = set(ALL_CODES)
    x_kr = tuple(c for c in view_kr if c not in _bset) if scope_all else ()      # 보드 밖 전 종목
    histories = get_histories(tuple(c for c in view_kr if c in _bset or not scope_all) + view_os, wait=True,
                              label="일봉을 불러오는 중이에요. 처음 켤 때 한 번만 조금 걸리고, 이후엔 바뀐 종목만 받아요.")
    lap("보드 일봉")
    if x_kr:
        histories = {**histories, **_scan_hists(x_kr)}
        lap("전 종목 일봉(창고)")
    if scope_core:
        _hist_drop(set(view_kr + view_os) | set(KR_CODES))
    VIEW_CODES["kr"], VIEW_CODES["all"] = view_kr, view_kr + view_os
    kr_board = tuple(c for c in view_kr if c in set(KR_CODES))
    # (메모리) 역대 신고가용 월봉·수급·실적은 공부 자료 종목 + 최근 52주 신고가를 쓴 보드 밖 종목만(전 종목이면 서버 메모리 초과)
    x_hi = _scan_recent_highs(x_kr, quotes) if x_kr else set()
    heavy = tuple(sorted(set(kr_board) | x_hi | (small_hi_set if scope_core else set()))) + view_os
    VIEW_CODES["heavy"] = tuple(c for c in heavy if data.is_kr(c))
    _m0 = _ph("일봉", _m0)
    official52 = {**_scan_h52(x_kr), **load_official_52w(kr_board)}    # 보드 밖은 아침 묶음의 네이버 공식 52주(장중 신고가는 실시간 시세가 우선)
    lap("공식 52주")
    fx, mon = load_fx(), load_monthlies(heavy)
    lap("환율·월봉")
    df = data.build_table(stocks_use, histories, quotes, shares_store["data"], fx, bo_mode=bo_mode,
                          monthlies=mon, official52=official52)
    lap(f"표 계산 {len(df):,}종목")
    df = mark_sector_first(df, histories)
    lap("섹터 첫 신고가")
    df = _nxt_live_highs(df, quotes)
    lap("넥장 반영")
    set_data_ver(df, REFRESH.get(refresh_label))
    _GC["n"] += 1
    if _GC["n"] % 3 == 0:          # (메모리) 세 번에 한 번 쓰지 않는 메모리 정리
        gc.collect()
    _GC["mb"] = mem_guard(set(view_kr + view_os) | set(KR_CODES))
    _m0 = _ph("표 계산", _m0)
    _PHASE["_tab0"] = _m0
    _mem_log(len(df))
    if os.environ.get("MEM_REPORT_FILE"):          # (테스트용) 창고별 크기를 파일로
        try:
            import json as _json
            with open(os.environ["MEM_REPORT_FILE"], "w", encoding="utf-8") as _f:
                _json.dump({"rss": rss_mb(), "items": mem_report()}, _f, ensure_ascii=False)
        except Exception:
            pass
    df["cap_krw"] = pd.to_numeric(df["cap_krw"], errors="coerce")
    df["cap_local"] = pd.to_numeric(df["cap_local"], errors="coerce")
    _perf("보드 데이터", _tb)
    return {"df": df, "quotes": quotes, "quote_error": quote_error, "histories": histories, "shares": shares_store,
            "core_info": core_info, "ver": _TL.ver, "t": time.time(), "at": data.now_kst()}


# ─────────────── ⚡ 계산 전담 일꾼: 새 시세 → 표 → 매수 판정 → 무거운 탭 순서로 미리 계산해 두고, 화면은 다 된 것만 꺼내 써요 ───────────────
@st.cache_resource(show_spinner=False)
def _prod_store() -> dict:
    return {"lock": threading.Lock(), "build": threading.RLock(), "items": {}, "run": {}, "seen": {}, "gen": None, "ring": 0, "views": {}}


APP_GEN = os.path.getmtime(__file__) if os.path.exists(__file__) else 0.0
PROD_EVERY = 25.0            # 한 바퀴 끝나고 쉬는 최소 시간(초)
PROD_MAX_AGE = float(os.environ.get("PROD_MAX_AGE") or 150.0)   # 이보다 묵으면 뒤에서 새로 만들어요(그동안은 지난 자료로 바로 그려요)
HEAVY_TABS = ("🏁 신고가 후보", "🏭 인더스트리 액션", "🧺 바닥 줍기", "⚖️ 1:2:6 매매", "🚪 돌파 확인", "💥 거래량 폭발", "👑 주도주 찾기",
              "🔥 섹터 강세", "🌱 회복 리더", "🔊 52주 최대 거래량", "🔭 차기 주도", "🪃 눌림 타점", "🪜 증거 쌓기", "🧭 시나리오")


# 종목·분류를 고치면 값이 달라져서 새 자료를 만들어요(옛 분류로 계속 보이지 않게)
_VIEW_SIG = hashlib.md5(repr(STOCKS_VIEW).encode()).hexdigest()[:12]


def _prod_key() -> tuple:
    return (APP_GEN, bool(scope_all), bool(scope_core), bo_mode, _VIEW_SIG, recent_days, min_count)


def _prewarm(p: dict, tabs) -> None:
    """화면 없이 탭 계산만 미리(그리기 명령은 접속자가 없어서 그냥 버려져요). 누가 화면을 쓰는 중이면 비켜 줘요."""
    _TL.ver, _TL.warm = p["ver"], True
    jobs = _make_jobs(p)
    for t in tabs:
        ui_yield(15)
        t0 = time.time()
        try:
            (jobs["_strip"] if t == "_strip" else jobs[t])()
        except Exception as e:  # noqa: BLE001 — 미리 계산은 실패해도 화면이 직접 계산해요
            _log_tab_err("미리 계산 " + t, e)
        _perf("미리 " + t, t0)


def _prod_loop(key: tuple) -> None:
    P, first = _prod_store(), False
    try:
        logging.getLogger("streamlit.runtime.scriptrunner_utils.script_run_context").setLevel(logging.ERROR)
        be_nice()
        time.sleep(1.5)
        ui_yield(45)                          # 처음 연 사람의 화면이 다 그려진 다음에 시작해요
        # 보는 사람이 없으면 쉬어요 — 단, 장중(넥장 포함)에는 20분까지 계속 새로 계산해 둬서 다음에 열 때도 바로 최신 시세예요
        while P["gen"] == key[0] and time.time() - P["seen"].get(key, 0) < (1200 if _live_hours() else 200):
            t0 = time.time()
            try:
                if rss_mb() < MEM_STOP:
                    ui_yield()
                    prev = P["items"].get(key)
                    if prev is not None and not first and time.time() - prev["t"] < 15:
                        p, prev = prev, None                          # 화면이 방금 만든 자료면 그걸로 미리 계산부터
                    else:
                        with P["build"]:
                            p = _board_build()
                    first = True
                    if prev is None or prev["ver"] != p["ver"]:
                        now_v = [t for t, tt in list(P["views"].items()) if time.time() - tt < 120]      # 지금 누가 보고 있는 화면 먼저
                        _prewarm(p, ["_strip"])                      # 매수 판정까지 끝나면 바로 화면에 내줘요(시세가 늦지 않게)
                        P["items"][key] = p
                        _prewarm(p, [*[t for t in now_v if t != nav.HOME], nav.HOME, *(["🧭 매매 판단"] if "🧭 매매 판단" not in now_v else [])])
                        n, r = 2, P["ring"]
                        ring = [HEAVY_TABS[(r + i) % len(HEAVY_TABS)] for i in range(n)]
                        P["ring"] = (r + n) % len(HEAVY_TABS)
                        _prewarm(p, [t for t in ring if t not in now_v])
                    else:
                        prev.update(t=time.time(), at=data.now_kst())    # 값이 그대로면(장 마감 뒤) 확인 시각만
            except Exception as e:  # noqa: BLE001
                _log_tab_err("계산 일꾼", e)
            d = time.time() - t0
            _perf("일꾼 한 바퀴", t0)
            time.sleep(min(max(PROD_EVERY, d), 45.0))          # 서버가 느리면 더 쉬어서 화면에 힘을 남겨요
    finally:
        P["run"].pop(key, None)
        for k_ in [k_ for k_ in P["items"] if k_[0] != P["gen"]]:
            P["items"].pop(k_, None)


def board_product() -> dict:
    """다 된 자료를 바로 돌려줘요. 없거나 묵었으면 여기서 한 번 만들고, 일꾼을 깨워 둬요."""
    P, key = _prod_store(), _prod_key()
    P["gen"], P["seen"][key] = key[0], time.time()
    p = P["items"].get(key)
    if p is None:                     # 코드만 새로 올라온 직후: 방금 전 코드가 만든 자료로 먼저 그려요(묵었으면 아래에서 뒤에서 새로)
        p = max((v for k_, v in list(P["items"].items()) if k_[1:] == key[1:]), key=lambda v: v["t"], default=None)
        if p is not None:
            P["items"][key] = p
    _TL.stale = None
    if p is None or st.session_state.pop("_prod_force", False):
        t_ask = time.time()
        with P["build"]:                      # 여럿이 동시에 열어도 자료는 한 번만 만들어요
            p = P["items"].get(key)
            if p is None or p["t"] < t_ask:
                p = _board_build()
                P["items"][key] = p
    elif time.time() - p["t"] > (PROD_MAX_AGE * 1.6 if key in P["run"] else PROD_MAX_AGE):
        # ⚡ (2026.12.30) 묵은 자료가 있으면 기다리지 않고 바로 그려요 → 새 시세 계산은 뒤에서, 끝나면 화면이 저절로 바뀌어요
        _prod_kick(key)
        _TL.stale = (key, p["t"])
    if len(P["items"]) > 3:
        for k_ in sorted((k_ for k_ in P["items"] if k_ != key), key=lambda k_: P["seen"].get(k_, 0))[:-1]:
            P["items"].pop(k_, None)
    with P["lock"]:
        if key not in P["run"] and not data.MOCK:
            P["run"][key] = True
            threading.Thread(target=_prod_loop, args=(key,), daemon=True, name="board-producer").start()
    _TL.ver = p["ver"]
    _QUOTES.update(p["quotes"])
    return p


def _live_hours() -> bool:
    """평일 08:00~20:00(넥장 프리·정규장·애프터) — 시세가 움직이는 시간."""
    now = data.now_kst()
    return now.weekday() < 5 and dtime(8, 0) <= now.time() <= dtime(20, 0)


def _prod_kick(key: tuple) -> None:
    """새 자료를 뒤에서 한 번 만들어요(이미 만드는 중이면 그냥 둬요). 화면은 그동안 지난 자료로 바로 그려요."""
    P = _prod_store()
    with P["lock"]:
        if P.get("kick"):
            return
        P["kick"] = True

    def work():
        try:
            logging.getLogger("streamlit.runtime.scriptrunner_utils.script_run_context").setLevel(logging.ERROR)
            be_nice()                                 # 누가 화면을 그리는 중이면 비켜 줘요
            with P["build"]:
                cur = P["items"].get(key)
                if cur is None or time.time() - cur["t"] > 20:      # 그 사이 일꾼이 이미 새로 만들었으면 건너뛰어요
                    P["items"][key] = _board_build()
        except Exception as e:  # noqa: BLE001
            _log_tab_err("새 시세 계산(뒤)", e)
        finally:
            P["kick"] = False
    threading.Thread(target=work, daemon=True, name="board-kick").start()


@st.fragment(run_every=1.5)
def _prod_wait(key: tuple, t0: float) -> None:
    """지난 자료로 먼저 그렸을 때: 새 자료가 다 되면 화면 전체를 한 번 새로 그려요."""
    p = _prod_store()["items"].get(key)
    if p is not None and p["t"] > t0 + 1:
        st.rerun()


def render_board():
    with click_first(soft=True):          # 누른 표시만 기억해 둬요(보드는 끝까지 그려요)
        _render_board()


def _render_board():
    st.markdown('<div id="home-top" style="scroll-margin-top:70px"></div>', unsafe_allow_html=True)
    p = board_product()
    df, quotes, core_info = p["df"], p["quotes"], p["core_info"]
    if getattr(_TL, "stale", None):
        k_, t_ = _TL.stale
        age = int(time.time() - t_)
        ago = f"{age}초" if age < 120 else (f"{age // 60}분" if age < 7200 else f"{age // 3600}시간")
        st.caption(f"⏳ {ago} 전에 계산한 시세로 먼저 보여드려요 — 새 시세를 뒤에서 계산 중이고, 몇 초 뒤 저절로 바뀌어요.")
        _prod_wait(k_, t_)
    if core_info:
        bg = core_info["bg"]
        st.caption(f"⚡ 빠른 화면: 시가총액 3,000억↑ 주요 {core_info['core']}종목 + 시총이 작아도 최근 신고가 "
                   f"{core_info['small_hi']}종목"
                   + (f" · 작은 종목 일봉 뒤에서 받는 중 {bg['done']:,}/{bg['total']:,}" if bg.get("running") else
                      f" · 작은 종목 {core_info['loaded']:,}/{core_info['rest']:,} 확인 완료")
                   + ("" if IS_STREAMLIT_CLOUD else " · 모두 보려면 사이드바 '전체'"))
    interval = REFRESH[refresh_label]
    refresh_text = f"{refresh_label}마다 새로 불러와요." if interval else "자동 새로고침은 꺼져 있어요."
    st.markdown(
        f'<div class="status">{p["at"]:%m/%d %H:%M:%S} 시세 · {data.market_status(quotes)} · {refresh_text}'
        + (f' · 넥장 반영(52주 고가 5% 안 {NXT_LIVE.get("checked", 0)}종목, 넥장 신고가 {NXT_LIVE.get("hits", 0)})'
           if _nxt_hours() and NXT_LIVE.get("t") else "") + _mkt_status_txt() + '</div>',
        unsafe_allow_html=True,
    )
    if data.MOCK:
        st.info("가짜 데이터로 보여주는 테스트 모드예요. 실제 시세를 보려면 STOCK_MOCK 설정 없이 실행하세요.")

    MAIN_TABS_LAZY["v"] = True
    st.session_state["_tab_ver"] = p["ver"]
    st.session_state["_tab_jobs"] = _make_jobs(p)          # ⚡ 탭 칸(따로 도는 조각)이 이 표(df)를 그대로 써요
    _prefetch_scan_quotes()


def _make_jobs(p: dict) -> dict:
    """자료 한 벌(p) → 탭마다 그리는 일. 화면과 계산 일꾼이 똑같은 것을 써요."""
    df, quotes, histories, quote_error, shares_store = p["df"], p["quotes"], p["histories"], p["quote_error"], p["shares"]
    leaders_now = {g for g, _ in lead_groups(df)}
    trends_all, fins_all = load_trends_all(), load_fins_all()
    _TRENDS_BG["v"] = trends_all
    jobs = {
        "🏠 홈": lambda: render_home(df, histories, quotes),
        "🧭 매매 판단": lambda: render_judge_page(df, histories, quotes),
        "📰 뉴스": lambda: _home_newsfeed(),
        "🧪 원칙 검증": lambda: render_lab(df, histories, quotes),
        "🎛️ 계기판": lambda: render_gauge(df),
        "🏛️ 지수·수급": lambda: render_index_flow(df),
        "🗺️ 테마 지도": lambda: render_theme_map(df, histories, quotes),
        "🧩 테마 쏠림": lambda: _snap_flow3(df, trends_all),
        "🔥 섹터 강세": lambda: render_sector_page(df, quotes, histories),
        "📋 리스트": lambda: render_list(df, histories, quote_error, shares_store, fins_all),
        "⭐ 내 종목": lambda: render_watch_tab(df, quotes, histories),
        "👥 포트폴리오": lambda: render_ports_tab(quotes),
        "💼 내 보유": lambda: render_holdings_tab(df, quotes),
        "👀 보유 살피기": lambda: render_monitor_tab(df, quotes),
        "🕯️ 차트": lambda: render_chart_tab(df, quotes),
        "📥 리포트": lambda: render_reports_tab(),
        "🏔️ 신고가": lambda: render_ath(df, quotes),
        "🏁 신고가 후보": lambda: render_nh_candidates(df, histories, quotes),
        "🆕 신규상장": lambda: render_ipo(df, histories, quotes),
        "🔊 52주 최대 거래량": lambda: render_vol52(df, histories, quotes),
        "💥 거래량 폭발": lambda: render_volume_surge(df, histories, quotes),
        "🏭 인더스트리 액션": lambda: render_industry_action(df, histories, quotes),
        "⚖️ 1:2:6 매매": lambda: render_126(df, histories, quotes, fins_all),
        "🎯 매수 후보": lambda: render_buy(df, quotes),
        "👑 주도주 찾기": lambda: render_rs_leaders(df, histories, trends_all, leaders_now),
        "🚪 돌파 확인": lambda: render_breakout5(df, histories, quotes, leaders_now),
        "🧺 바닥 줍기": lambda: render_bottom_fish(df, histories, quotes),
        "🗺️ 큰 그림": lambda: render_bigpicture(df),
        "💰 거래대금": lambda: render_money(df),
        "🚀 급상승": lambda: render_engine(df, trends_all, leaders_now, fins_all),
        "🔭 차기 주도": lambda: render_next(df, fins_all, trends_all, leaders_now),
        "🌱 회복 리더": lambda: render_recovery(df, histories, trends_all),
        "🧭 시나리오": lambda: render_scenario(df, histories, trends_all, leaders_now, fins_all),
        "🪃 눌림 타점": lambda: render_pullback(df, histories, quotes, fins_all),
        "📣 실적·지분": lambda: render_tracker(df, histories, quotes),
        "💵 현금창출": lambda: render_cashflow(df),
        "🪜 증거 쌓기": lambda: render_ladder(df, histories, fins_all),
        "🌏 글로벌 피어": lambda: render_peers(df, histories),
        "🚦 시장 신호": lambda: render_market_signal(df),
        "📉 하락장 점검": lambda: render_bear_check(df),
        "🎯 초기 매수": lambda: render_early(df, histories, quotes, fins_all),
        "🌙 종가배팅": lambda: render_zongbae(df),
        "📦 ETF": lambda: render_etf(),
    }
    jobs["_strip"] = lambda: render_principle_strip(df, histories, quotes)
    return jobs


def _snap_flow3(df, trends_all):
    with st.container(key="snap_flow3"):
        render_flow3(df, trends_all)                # 🧩 상승 확산 · 거래대금 · 수급이 어느 테마에 몰렸나(3열)


def _share_scan_quotes(quotes: dict) -> None:
    """⚡ 전체 종목 보드가 방금 받은 전 종목 시세를 🏁 신고가 후보 등 전 종목 화면도 같이 써요(네이버에 같은 시세를 두 번 묻지 않게).
    전 종목 목록의 95% 넘게 들어 있을 때만 넣고, 그 화면이 지금 받는 중이면 건드리지 않아요."""
    try:
        uni = swr(("krx_universe", "v2"), 86400, data.fetch_krx_universe, first_wait=False, empty=[]) or []
        codes = tuple(sorted({u["code"] for u in uni}))
        if not codes:
            return
        got = {c: quotes[c] for c in codes if quotes.get(c)}
        if len(got) < 0.95 * len(codes):
            return
        store = _bg_store()
        with store["lock"]:
            it = store["items"].get(("scan_quotes", codes))
            if it is None or not it["busy"]:
                store["items"][("scan_quotes", codes)] = {"value": got, "t": time.time(), "busy": False}
    except Exception:  # noqa: BLE001
        pass


def _prefetch_scan_quotes() -> None:
    """⚡ 🏁 신고가 후보 등이 쓰는 전 종목 시세를 아직 한 번도 안 받았으면 뒤에서 미리 받아 둬요
    (처음 그 탭을 누를 때 몇 초 기다리지 않게). 이미 있으면 아무것도 안 해요(새로 받기는 그 탭이 30초마다)."""
    try:
        uni = swr(("krx_universe", "v2"), 86400, data.fetch_krx_universe, first_wait=False, empty=[]) or []
        if uni:
            codes = tuple(sorted({u["code"] for u in uni}))
            swr(("scan_quotes", codes), 10 ** 9, lambda: data.fetch_quotes(codes)[0], first_wait=False, empty={})
        # 📣 실적·지분 탭 기본값(10월 1일부터)도 미리 모아 둬요(처음 열 때 10초 넘게 걸렸어요)
        since = _earn_season()[2].isoformat()
        swr(("surprises", since), 10 ** 9, lambda: tracker.collect_surprises(date.fromisoformat(since)),
            first_wait=False, empty=([], []))
    except Exception:  # noqa: BLE001
        pass


def render_tab_area():
    """⚡ 메뉴(묶음·탭)와 탭 내용만 따로 다시 그려요(보드와 따로 도는 조각).
    예전엔 탭을 누를 때마다 시세·표 계산·첫 화면 보드(매매 보드·경제지표·섹터 카드)까지 모두 다시 해서 2~3초 걸렸고,
    자동 새로고침이 메뉴까지 다시 그리는 순간에 탭을 누르면 전 탭으로 되돌아가기도 했어요
    → 이제 탭을 누르면 이 칸만 다시 그려요. 보드의 자동 새로고침은 메뉴를 건드리지 않고,
      이 칸은 같은 간격으로 따로 새 표를 받아 그려요."""
    if not _is_owner():
        st.markdown(guard.CSS_ON, unsafe_allow_html=True)        # 앱 주인이 잠금을 풀면 복사·저장이 다시 돼요
    with ui_busy(), click_first():
        _render_tab_area()


class click_first:
    """⚡ 탭을 그리는 도중에 다른 탭을 누르면, 다 그릴 때까지 기다리지 않고 바로 누른 탭으로 넘어가요.
    (스트림릿은 원래 조각이 끝난 다음에야 다음 클릭을 처리해서, 느린 탭에서 다른 탭을 누르면 한참 멈춰 보였어요.)
    자동 새로고침 요청은 끼어들지 않아요. 스트림릿 속 구조가 바뀌면 조용히 원래 방식으로 돌아가요."""
    def __init__(self, soft: bool = False):
        self.soft = soft

    def __enter__(self):
        self.rq = None
        try:
            from dataclasses import replace
            from streamlit.runtime.scriptrunner import get_script_run_ctx
            from streamlit.runtime.scriptrunner_utils.script_requests import ScriptRequestType
            rq = get_script_run_ctx().script_requests
            orig = type(rq).on_scriptrunner_yield
            cf = rq.__dict__.get("_cf")
            if cf is None:                    # 사람이 누른 요청인지 표시(자동 새로고침과 합쳐져도 잊지 않게)
                cf = rq.__dict__["_cf"] = {"user": False}

                def rr(nd, _o=rq.request_rerun):
                    if not nd.is_auto_rerun:
                        cf["user"] = True
                    return _o(nd)

                def rb(batch, _o=rq.request_rerun_batch):
                    if any(not nd.is_auto_rerun for nd in batch):
                        cf["user"] = True
                    return _o(batch)
                rq.request_rerun, rq.request_rerun_batch = rr, rb
            if rq._state != ScriptRequestType.RERUN:
                cf["user"] = False

            if self.soft:
                return

            def y():
                try:
                    d = rq._rerun_data
                    if rq._state == ScriptRequestType.RERUN and d.fragment_id_queue and (cf["user"] or not d.is_auto_rerun) and not d.is_fragment_scoped_rerun:
                        with rq._lock:
                            if rq._state == ScriptRequestType.RERUN:
                                rq._rerun_data = replace(rq._rerun_data, is_fragment_scoped_rerun=True)
                                cf["user"] = False
                except Exception:  # noqa: BLE001
                    pass
                return orig(rq)
            rq.on_scriptrunner_yield = y
            self.rq = rq
        except Exception:  # noqa: BLE001
            pass

    def __exit__(self, *a):
        if self.rq is not None:
            self.rq.__dict__.pop("on_scriptrunner_yield", None)


def _render_tab_area():
    jobs = st.session_state.get("_tab_jobs") or {}
    _TL.ver, _TL.warm, _TL.old, _TL.late = st.session_state.get("_tab_ver"), False, 0.0, []
    _TL.front = True
    st.markdown('<div id="tabs-top" style="scroll-margin-top:70px"></div>', unsafe_allow_html=True)
    cur = main_nav()
    _prod_store()["views"][cur] = time.time()
    if not jobs:
        st.info("보드를 준비하는 중이에요. 잠시만요…")
        return
    _strip = st.container(key="strip_slot")

    def _draw_strip():                    # 어느 화면이든 원칙의 답을 위에(계산은 화면을 먼저 그린 다음에)
        if cur in (nav.HOME, "🧭 매매 판단"):
            return
        try:
            _t1 = time.time()
            with _strip:
                jobs["_strip"]()
            _perf("원칙 한 줄", _t1)
        except Exception as _e:  # noqa: BLE001
            _log_tab_err("원칙 한 줄", _e)
    if NAV_DESC.get(cur):
        st.markdown(f'<div class="nav-desc"><b>{html.escape(nav.label(cur))}</b> — {html.escape(NAV_DESC[cur])}</div>', unsafe_allow_html=True)
    with st.container(key="main_body"):
        _t0 = rss_mb()
        try:
            # 탭이 바뀌었을 때만 자리를 비우고(지난 탭 내용이 남아 '안 눌린 것처럼' 보이지 않게) 뼈대를 먼저 보여줘요
            _new = st.session_state.get("_tab_shown") != cur
            st.session_state["_tab_shown"] = cur
            _slot = st.empty().container(key=f"tabin_{_TAB_IDX.get(cur, 0)}") if _new else st.container(key=f"tabin_{_TAB_IDX.get(cur, 0)}")
            with _slot:
                _note = st.empty()
                _body = st.container(key=f"tabbody_{_TAB_IDX.get(cur, 0)}")
                _sk = st.empty()
                if _new:
                    _sk.markdown('<div class="skel"><i></i><i></i><i></i></div>', unsafe_allow_html=True)      # 다 그릴 때까지 아래에 남아 있어요
            with _body:
                _t1 = time.time()
                jobs.get(cur, jobs[nav.HOME])()
                _perf("화면 " + cur, _t1)
            if _TL.old >= 45:
                with _note.container():
                    _late_note(_TL.old, list(_TL.late))
            _sk.empty()
        except Exception as _e:  # noqa: BLE001 — 한 탭이 실패해도 앱이 처음 화면으로 튕기지 않게
            st.warning(f"'{cur}' 탭을 그리는 중 문제가 생겼어요({type(_e).__name__}). 잠시 뒤 다시 눌러 주세요. "
                       "다른 탭은 그대로 쓸 수 있어요.")
            _log_tab_err(cur, _e)
        _draw_strip()
        _PHASE["탭"] = (_t0, rss_mb())
    _t0 = rss_mb()
    _TRIM_T[0] = 0.0 if rss_mb() - (_PHASE.get("_low") or 1e9) > 150 else _TRIM_T[0]   # 많이 늘었으면 바로 정리
    _trim_bg()                       # ⚡ 메모리 정리는 뒤에서(탭을 누른 사람이 정리 시간을 기다리지 않게)
    _PHASE["정리(gc·trim)"] = (_t0, rss_mb())
    _PHASE["_low"] = min(_PHASE.get("_low") or 1e9, rss_mb())


@st.fragment(run_every=2)
def _late_note(old: float, names: list) -> None:
    """지난 계산을 먼저 보여준 화면: 몇 분 전 값인지 알리고, 새 계산이 끝나면 바로 새 값으로 바꿔요."""
    ss = st.session_state
    st.caption(f"⏳ {old / 60:.0f}분 전 시세로 계산한 결과를 먼저 보여드려요. 새 계산이 끝나면 바로 바뀌어요." if old >= 90 else
               f"⏳ {old:.0f}초 전 시세로 계산한 결과를 먼저 보여드려요. 새 계산이 끝나면 바로 바뀌어요.")
    k = "_late_at_" + "_".join(sorted(set(names)))
    if not any(n in _MEMO_BUSY for n in names) and time.time() - ss.get(k, 0) > 40:
        ss[k] = time.time()
        st.rerun()


_TRIM_BUSY = data.__dict__.setdefault("_TRIM_BUSY", [False])


def _trim_bg() -> None:
    """정리할 때가 됐으면(1분에 한 번) 뒤 스레드에서 해요. 이미 정리 중이면 건너뛰어요."""
    if _TRIM_BUSY[0] or time.time() - _TRIM_T[0] < float(os.environ.get("TRIM_EVERY") or 60.0):
        return
    _TRIM_BUSY[0] = True

    def work():
        try:
            trim_maybe()
        except Exception:  # noqa: BLE001
            pass
        finally:
            _TRIM_BUSY[0] = False
    threading.Thread(target=work, daemon=True).start()


_PERF_LOG = data.__dict__.setdefault("_PERF_LOG", [])


def _perf(name: str, t0: float) -> None:
    """느린 곳을 서버 기록에 남겨요(1초 넘거나 PERF=1일 때만)."""
    d = time.time() - t0
    if d > 0.7:
        _PERF_LOG.append(f"{data.now_kst():%H:%M:%S} {'뒤' if getattr(_TL, 'warm', False) else '앞'} {name} {d:.1f}초")
        del _PERF_LOG[:-200]
    if d > 1.0 or os.environ.get("PERF"):
        try:
            os.write(1, f"[PERF] {name} {d:.2f}s\n".encode())
        except OSError:
            pass


def _log_tab_err(tab: str, e: Exception) -> None:
    """탭 오류를 서버 기록에 남겨요(화면에는 짧은 안내만)."""
    try:
        import traceback
        print(f"[탭 오류] {tab}: {type(e).__name__}: {e}\n" + "".join(traceback.format_exc()[-2000:]), flush=True)
    except Exception:  # noqa: BLE001
        pass


def _attach_flows(f: pd.DataFrame) -> pd.DataFrame:
    """지금 화면에 보이는 종목(쪽)의 수급 열을 채워요. 뒤에서 받아 둔 전 종목 수급이 있으면 그걸 먼저 써요."""
    flow_keys = list(data.trend_summary(None))
    if not len(f):
        return f.assign(**{k: [] for k in flow_keys})
    trends = {}
    if show_flow:
        bg = _TRENDS_BG.get("v") or {}
        need = tuple(c for c in f["code"] if data.is_kr(c) and (bg.get(c) is None or bg[c].empty))
        trends = {**bg, **(load_trends(need) if need else {})}
    _TRENDS_BG["page"] = trends
    summ = [data.trend_summary(trends.get(c)) for c in f["code"]]
    return f.assign(**{k: [x[k] for x in summ] for k in flow_keys})


_TRENDS_BG: dict = {}


# ─────────────────────────── 📦 국내 상장 ETF(한국·미국) ───────────────────────────
@st.cache_resource(show_spinner=False)
def _etf_pack() -> dict:
    """📦 ETF 일봉 묶음(warm.py etf.npz, 아침마다 GitHub Actions가 만들어요). 하루 넘게 지나면 뒤에서 새로 받아요."""
    box = {"ready": threading.Event(), "arr": {}, "uni": [], "meta": {}, "t": 0.0, "loaded": 0.0, "error": None, "busy": False}
    _etf_pack_load(box)
    return box


def _etf_pack_load(box: dict) -> None:
    if box["busy"]:
        return
    box["busy"] = True

    def run():
        try:
            if data.MOCK and not os.environ.get("WARM_FORCE"):
                got = {"error": "꺼짐"}
            else:
                got = warm_mod.load_etf() if hasattr(warm_mod, "load_etf") else {"error": "옛 warm.py"}
            if got.get("arr"):
                meta = got.get("meta") or {}
                box.update(arr=got["arr"], uni=got.get("uni") or [], meta=meta, t=float(meta.get("built") or 0), error=None)
            else:
                box["error"] = got.get("error") or "비어 있음"
        except Exception as exc:  # noqa: BLE001
            box["error"] = repr(exc)[:200]
        finally:
            box["loaded"] = time.time()
            box["busy"] = False
            box["ready"].set()
    threading.Thread(target=run, daemon=True, name="etf-pack").start()


def _etf_arrays() -> dict:
    """ETF 일봉 + 오늘 아침 뒤로 붙은 봉 없이 그대로(오늘 값은 실시간 시세로 붙여요)."""
    box = _etf_pack()
    box["ready"].wait(0 if box["arr"] else 12)
    if time.time() - box["loaded"] > 6 * 3600 and time.time() - box["t"] > 20 * 3600:
        _etf_pack_load(box)                  # 새 아침 묶음이 나왔을 시간이면 뒤에서 다시
    return box


def load_etf_items() -> tuple[list[dict], str]:
    """ETF 목록(실시간 네이버 ETF 목록 · 1분마다) → 못 받으면 아침 묶음의 목록."""
    live = swr(("etf_list", "v1"), 60, lambda: data.fetch_etf_list()[0], first_wait=False, empty=None)
    if live:
        return live, "live"
    box = _etf_arrays()
    return [dict(x) for x in box["uni"]], "pack"


def load_etf_quotes(codes: tuple[str, ...]) -> dict:
    return swr(("etf_quotes", codes), 30, lambda: data.fetch_quotes(codes)[0], "ETF 시세를 받는 중이에요.", empty={}) or {}


ETF_CALM = {"채권·금리", "통화"}
ETF_SORTS = {"거래대금 많은 순": ("value", False), "오늘 많이 오른 순": ("chg", False), "오늘 많이 내린 순": ("chg", True),
             "신고가 가까운 순": ("to_high", True), "1개월 수익률": ("r1m", False), "3개월 수익률": ("r3m", False),
             "6개월 수익률": ("r6m", False), "1년 수익률": ("r1y", False), "순자산 큰 순": ("aum", False), "거래량 평소 대비": ("vol_x", False)}


def _etf_frame() -> tuple[pd.DataFrame, dict]:
    items, src = load_etf_items()
    box = _etf_arrays()
    if not items:
        return pd.DataFrame(), {"src": src, "box": box}
    codes = tuple(sorted({x["code"] for x in items}))
    quotes = load_etf_quotes(codes)
    f = data.etf_frame(items, box["arr"], quotes)
    return f, {"src": src, "box": box, "quotes": quotes}


def _etf_groups_html(f: pd.DataFrame) -> str:
    rows = []
    for (reg, kind), g in f.groupby(["region", "kind"], sort=False):
        chg = pd.to_numeric(g["chg"], errors="coerce")
        up, dn = int((chg > 0).sum()), int((chg < 0).sum())
        a20 = g["above20"].dropna()
        nh = int((g["new_high"] == True).sum())  # noqa: E712
        val = pd.to_numeric(g["value"], errors="coerce").sum()
        m = chg.mean()
        rows.append((reg, kind, len(g), m, up, dn, (a20.mean() * 100) if len(a20) else None, nh, val))
    order = {k: i for i, k in enumerate(data.ETF_KINDS)}
    rows.sort(key=lambda r: (0 if r[0] == "국내" else 1, order.get(r[1], 99)))
    col = lambda v: UP if (v or 0) > 0 else (DOWN if (v or 0) < 0 else "#51616C")  # noqa: E731
    body = "".join(
        f'<tr><td><b>{reg}</b> · {kind}</td><td>{n:,}</td>'
        f'<td style="color:{col(m)};font-weight:700">{"-" if m != m else f"{m:+.2f}%"}</td>'
        f'<td><span style="color:{UP}">{up}</span> / <span style="color:{DOWN}">{dn}</span></td>'
        f'<td>{"-" if a is None else f"{a:.0f}%"}</td><td style="color:{UP if nh else "#51616C"};font-weight:{700 if nh else 400}">{nh}</td>'
        f'<td>{val:,.0f}</td></tr>'
        for reg, kind, n, m, up, dn, a, nh, val in rows)
    return ('<div class="lb-w"><table class="lb-t etf-g"><tr><th>구분</th><th>개수</th><th>오늘 평균</th><th>오른 / 내린</th>'
            '<th>20일선 위</th><th>오늘 52주 신고가</th><th>거래대금(억)</th></tr>' + body + '</table></div>')


def _pct_style(v):
    if v is None or pd.isna(v):
        return ""
    return f"color: {UP if v > 0 else (DOWN if v < 0 else '#51616C')}"


def render_etf():
    """📦 국내 상장 ETF 전부(한국·미국): 오늘 흐름 · 52주 신고가 · 기간 수익률 · 추세. 줄을 누르면 아래에 차트."""
    _render_etf()


@st.fragment
def _render_etf():
    f, info = _etf_frame()
    box = info.get("box") or {}
    if f.empty:
        st.info("ETF 목록을 받는 중이에요. 잠시 뒤 다시 열어 주세요." + (f" ({box.get('error')})" if box.get("error") else ""))
        return
    kr, us = f[f["region"] == "국내"], f[f["region"] == "미국"]
    eq = f[~f["kind"].isin(ETF_CALM)]        # 주식형만(채권·금리·통화는 매일 조금씩 올라 신고가가 흔해요)
    ekr, eus = eq[eq["region"] == "국내"], eq[eq["region"] == "미국"]
    nh_today = int((eq["new_high"] == True).sum())  # noqa: E712
    near = int((pd.to_numeric(eq["to_high"], errors="coerce") <= 5).sum())
    a20 = eq["above20"].dropna()
    al = eq["aligned"].dropna()
    st.markdown("<style>@media (max-width: 640px){"
                ".stApp .st-key-etf_kpis [data-testid='stHorizontalBlock']{display:grid!important;grid-template-columns:1fr 1fr;gap:.45rem!important}"
                ".stApp .st-key-etf_kpis [data-testid='stColumn']{width:100%!important;min-width:0!important}"
                ".stApp .st-key-etf_kpis [data-testid='stColumn']:first-child{grid-column:1/-1}"
                ".stApp .st-key-etf_kpis [data-testid='stMetric']{padding:.55rem .7rem!important}"
                ".stApp .st-key-etf_kpis [data-testid='stMetricValue']{font-size:1.25rem!important}"
                ".stApp .st-key-etf_kpis [data-testid='stMetricLabel'] p{font-size:.74rem!important}"
                ".stApp .st-key-etf_kpis [data-testid='stMetricDelta']{font-size:.72rem!important}}</style>", unsafe_allow_html=True)
    with st.container(key="etf_kpis"):
        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("국내 상장 ETF", f"{len(f):,}", f"한국 {len(kr):,} · 미국 {len(us):,}", delta_color="off")
        c2.metric("오늘 52주 신고가(주식형)", f"{nh_today:,}",
                  " · ".join(f"{r} {int((g['new_high'] == True).sum())}" for r, g in (("한국", ekr), ("미국", eus))), delta_color="off")  # noqa: E712
        c3.metric("신고가 5% 안(주식형)", f"{near:,}")
        c4.metric("20일선 위(주식형)", f"{a20.mean() * 100:.0f}%" if len(a20) else "-",
                  " · ".join(f"{r} {g['above20'].dropna().mean() * 100:.0f}%" for r, g in (("한국", ekr), ("미국", eus)) if g["above20"].notna().any()),
                  delta_color="off")
        c5.metric("정배열(주식형)", f"{int(al.sum()):,}" if len(al) else "-", "20>60>120일선", delta_color="off")
    with st.expander("구분별 오늘 흐름", expanded=not _phone()):
        st.markdown("<style>.etf-g{width:100%;border-collapse:collapse;font-size:.88rem;font-variant-numeric:tabular-nums}"
                    ".etf-g th{color:var(--sub,#6B7280);font-weight:700;text-align:right;padding:.4rem .6rem;border-bottom:1px solid #E5E7EB;white-space:nowrap}"
                    ".etf-g td{text-align:right;padding:.38rem .6rem;border-bottom:1px solid #F1F2F6;white-space:nowrap}"
                    ".etf-g th:first-child,.etf-g td:first-child{text-align:left}.lb-w{overflow-x:auto}</style>"
                    + _etf_groups_html(f), unsafe_allow_html=True)

    with st.container(key="etf_ctl"):
        c1, c2, c3 = st.columns([1.1, 1.3, 1.2])
        reg = c1.segmented_control("지역", ["전체", "국내", "미국"], default="전체", key="etf_reg", width="stretch") or "전체"
        quick = c2.segmented_control("빠른 보기", ["전체", "오늘 신고가", "신고가 5% 안", "정배열", "20일선 아래"], default="전체",
                                     key="etf_quick", width="stretch") or "전체"
        sort_by = c3.selectbox("정렬", list(ETF_SORTS), key="etf_sort")
        c4, c5, c6 = st.columns([2.4, 1.2, 1.1])
        kinds = c4.pills("종류(여러 개 고를 수 있어요 · 안 고르면 전부)", data.ETF_KINDS, selection_mode="multi", key="etf_kinds")
        aum = c5.selectbox("순자산", ["전체", "100억↑", "500억↑", "1,000억↑", "1조↑"], key="etf_aum")
        qtext = c6.text_input("검색", placeholder="반도체, 나스닥, 069500", key="etf_q")
    g = f
    if reg != "전체":
        g = g[g["region"] == reg]
    if kinds:
        g = g[g["kind"].isin(kinds)]
    lim = {"100억↑": 100, "500억↑": 500, "1,000억↑": 1000, "1조↑": 10000}.get(aum)
    if lim:
        g = g[pd.to_numeric(g["aum"], errors="coerce") >= lim]
    if quick != "전체" and not (set(kinds or []) & ETF_CALM):
        g = g[~g["kind"].isin(ETF_CALM)]        # 신고가·추세로 거를 때는 주식형만(채권·금리·통화는 종류에서 직접 고르면 나와요)
    if quick == "오늘 신고가":
        g = g[g["new_high"] == True]  # noqa: E712
    elif quick == "신고가 5% 안":
        g = g[pd.to_numeric(g["to_high"], errors="coerce") <= 5]
    elif quick == "정배열":
        g = g[g["aligned"] == True]  # noqa: E712
    elif quick == "20일선 아래":
        g = g[g["above20"] == False]  # noqa: E712
    if qtext:
        ql = qtext.strip().lower()
        g = g[g["name"].str.lower().str.contains(re.escape(ql), na=False) | g["code"].str.lower().str.startswith(ql)]
    col, asc = ETF_SORTS[sort_by]
    g = g.assign(_k=pd.to_numeric(g[col], errors="coerce")).sort_values("_k", ascending=asc, na_position="last").drop(columns="_k")
    if g.empty:
        st.info("조건에 맞는 ETF가 없어요. 조건을 넓혀 보세요.")
        return
    size = 100
    pages = max(1, -(-len(g) // size))
    if pages > 1:
        page = st.number_input(f"쪽 (조건에 맞는 {len(g):,}개 · {pages}쪽)", 1, pages, 1, key="etf_page")
        g = g.iloc[(page - 1) * size: page * size]

    def hi_text(r):
        if r["new_high"] == True:  # noqa: E712
            return "🔥 오늘"
        d = r["days_since_high"]
        return None if d is None or pd.isna(d) else (f"{int(d)}일 전" if d <= 20 else None)
    view = pd.DataFrame({
        "이름": g["name"], "코드": g["code"], "구분": g["region"] + " · " + g["kind"], "현재가": g["price"], "등락률": g["chg"],
        "거래대금(억)": g["value"], "순자산(억)": g["aum"], "신고가까지": g["to_high"], "52주 신고가": g.apply(hi_text, axis=1),
        "1주": g["r1w"], "1개월": g["r1m"], "3개월": g["r3m"], "6개월": g["r6m"], "1년": g["r1y"],
        "20일선": g["above20"].map({True: "위", False: "아래"}), "정배열": g["aligned"].map({True: "✓", False: ""}),
        "거래량 배수": g["vol_x"], "괴리율": g["gap"],
    })
    pct = ["등락률", "1주", "1개월", "3개월", "6개월", "1년"]
    styled = (view.style
              .format({"현재가": "{:,.0f}", "등락률": "{:+.2f}%", "거래대금(억)": "{:,.0f}", "순자산(억)": "{:,.0f}", "신고가까지": "{:.1f}%",
                       **{k: "{:+.1f}%" for k in pct[1:]}, "거래량 배수": "{:.1f}배", "괴리율": "{:+.2f}%"}, na_rep="-")
              .format(na_rep="", subset=["52주 신고가", "20일선", "정배열"])
              .map(_pct_style, subset=pct)
              .map(_to_high_color, subset=["신고가까지"])
              .map(lambda v: f"color: {UP}; font-weight: 800" if isinstance(v, str) and v.startswith("🔥") else "", subset=["52주 신고가"])
              .map(lambda v: f"color: {DOWN}" if v == "아래" else "", subset=["20일선"]))
    codes_in_view = list(g["code"])

    def _pick():
        sel = st.session_state.get("etf_table")
        rows = getattr(getattr(sel, "selection", None), "rows", None) or (sel or {}).get("selection", {}).get("rows", [])
        if rows and rows[0] < len(codes_in_view):
            st.session_state["etf_pick"] = codes_in_view[rows[0]]
    st.caption("👆 줄을 누르면 아래에 그 ETF 차트가 떠요. 신고가까지 = 52주 최고가까지 남은 % (빨강 3% 안 · 주황 10% 안) · 수익률은 오늘 값 기준."
               + (" 신고가·추세로 거를 때는 주식형만 보여요(채권·금리·통화는 종류에서 고르면 나와요)." if quick != "전체" else ""))
    st.dataframe(styled, hide_index=True, key="etf_table", on_select=_pick, selection_mode="single-row",
                 height=min(720, 36 * (len(view) + 1) + 4))

    pick = st.session_state.get("etf_pick")
    row = f[f["code"] == pick]
    if pick and len(row):
        r = row.iloc[0]
        bits = [f"{r['region']} · {r['kind']}"]
        if pd.notna(r["to_high"]):
            bits.append("🔥 오늘 52주 신고가" if r["new_high"] == True else f"52주 최고까지 {r['to_high']:.1f}%")  # noqa: E712
        for k, lab in (("r1m", "1개월"), ("r3m", "3개월"), ("r1y", "1년")):
            if pd.notna(r[k]):
                bits.append(f"{lab} {r[k]:+.1f}%")
        if pd.notna(r["aum"]):
            bits.append(f"순자산 {r['aum']:,.0f}억")
        chg = r["chg"]
        colr = UP if (chg or 0) > 0 else (DOWN if (chg or 0) < 0 else "#51616C")
        st.markdown(f'<div class="ch-head"><b>{html.escape(str(r["name"]))}</b><span class="ch-code">{html.escape(pick)}</span>'
                    f'<span class="ch-px" style="color:{colr}">{r["price"]:,.0f}원' + (f" <small>{chg:+.2f}%</small>" if pd.notna(chg) else "")
                    + f'</span><span class="ch-sub">{html.escape(" · ".join(bits))}</span></div>', unsafe_allow_html=True)
        candle_chart(pick, "KRW", (info.get("quotes") or {}).get(pick), r["high52"] if pd.notna(r["high52"]) else None, key="etfchart")
        if st.button("🕯️ 종목 차트 탭에서 크게 보기", key="etf_to_chart"):
            st.session_state["chart_code"] = pick
            st.session_state["main_tab_sel"] = "🕯️ 차트"
            st.rerun()
    meta = box.get("meta") or {}
    drop = (meta.get("diag") or {}).get("dropped") or {}
    st.caption(f"자료: 목록·분류 {'네이버 금융 ETF 목록(실시간)' if info.get('src') == 'live' else '아침 ETF 묶음'} · 시세 네이버 실시간 · 일봉 아침 묶음"
               f"{' ' + meta.get('built_kst', '') if meta.get('built_kst') else ''}. "
               "한국·미국 구분과 종류는 ETF 이름과 네이버 분류로 앱이 나눈 거예요(중국·일본·인도·유럽·글로벌·원자재 ETF는 뺐어요"
               + (f": {sum(drop.values()):,}개" if drop else "") + "). 상장 1년이 안 된 ETF는 상장 뒤 최고가가 52주 고가예요.")


def render_list(df, histories, quote_error, shares_store, fins_all=None):
    f = apply_filters(df)
    if only_earn:
        fins = load_financials(tuple(c for c in f["code"] if data.is_kr(c)))
        f = add_earnings(f, fins)
        f = f[f["earn_ok"] == True]  # noqa: E712
    n_hot = int((f["days_since_high"] <= recent_days).sum())
    n_near = int((f["to_high"] <= 10).sum())
    n_aligned = int((f["aligned"] == True).sum())  # noqa: E712
    n_holding = int((f["bo_status"] == "유지").sum())
    n_first = int(((f["bo_status"] == "유지") & (pd.to_numeric(f["bo_nth"], errors="coerce") == 1)).sum())

    with st.container(key="desk_kpis"):
        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("종목", f"{len(f)}")
        c2.metric(f"최근 {recent_days}일 신고가", f"{n_hot}")
        c3.metric("돌파 유지", f"{n_holding}", f"⭐ 첫 돌파 {n_first}", delta_color="off")
        c4.metric("신고가까지 10% 이내", f"{n_near}")
        c5.metric("정배열", f"{n_aligned}")

    if f.empty:
        st.info("조건에 맞는 종목이 없어요. 왼쪽 필터를 넓혀 보세요.")
    else:
        if len(f) > 300:        # (속도) 전체 종목이면 표를 나눠서 그려요
            c1, c2, c3 = st.container(key="list_ctl").columns([1.3, 1, 2])
            sort_by = c1.selectbox("정렬", ["신고가 가까운 순", "등락률 높은 순", "거래대금 많은 순", "평소 대비 거래 많은 순",
                                          "RS 높은 순", "시가총액 큰 순"], key="list_sort")
            size = c2.selectbox("한 번에", [100, 200, 300], index=0, key="list_size")
            col, asc = {"신고가 가까운 순": ("to_high", True), "등락률 높은 순": ("change", False),
                        "거래대금 많은 순": ("tv_live", False), "평소 대비 거래 많은 순": ("tv_x", False),
                        "RS 높은 순": ("rs", False), "시가총액 큰 순": ("cap_krw", False)}[sort_by]
            f = f.assign(_k=pd.to_numeric(f[col], errors="coerce")).sort_values("_k", ascending=asc,
                                                                                 na_position="last").drop(columns="_k")
            pages = max(1, -(-len(f) // size))
            page = c3.number_input(f"쪽 (전체 {pages}쪽)" if _phone() else f"쪽 (전체 {len(f):,}종목 · {pages}쪽)", 1, pages, 1, key="list_page")
            f = f.iloc[(page - 1) * size: page * size]
        f = _attach_flows(f)
        with st.container(key="desk_table"):
            render_table(f)
            st.caption("노란 줄 = 최근 신고가 · 신고가까지 빨강 3% 이내, 주황 10% 이내 · 수급은 억원(추정) · 해외는 현지 통화, 15분 지연")
        with st.container(key="mobile_view"):
            render_cards(f, n_hot, n_near, n_aligned, fins_all)
        render_detail(f, histories, _TRENDS_BG.get("page") or _TRENDS_BG.get("v") or {})
    render_checks(df, quote_error, shares_store)


theme.header("밸류체인 신고가 보드", "추세추종 원칙으로 보는 오늘의 시장")
if st.session_state.get("_keep_only"):
    board_product()                        # 앱 깨워 두기 접속: 자료만 미리 받아 두고 끝
    st.stop()
with st.container(key="vg_slot"):
    try:
        st.html(guard.JS, unsafe_allow_javascript=True)
    except TypeError:
        pass
_page = st.container(key="page_slot")      # 메뉴·화면은 위, 데이터 상태 줄은 아래에 보여요(계산은 데이터가 먼저)
_state = st.container(key="state_slot")
with _page:
    _wait = st.empty()
    _wait.info("시세와 일봉을 불러오는 중이에요. 서버가 막 켜졌으면 30초쯤 걸려요.")
with _state:
    st.fragment(render_board, run_every=REFRESH[refresh_label])()
_wait.empty()
with _page:
    st.fragment(render_tab_area, run_every=REFRESH[refresh_label])()   # ⚡ 메뉴·화면은 따로(누르면 이 칸만)
