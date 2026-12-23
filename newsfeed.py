"""📰 첫 화면 뉴스: 국내 증시 · 해외 증시 기사(제목·언론사·시각·사진)를 모아요.

- 언론사가 공개하는 RSS(연합뉴스 · 매일경제 · 연합인포맥스 등)를 모아 최신순으로 보여줘요. 증시·경제·기업 기사만 골라요.
- 사진 = 기사가 스스로 내놓은 대표 사진(og:image)만 써요. 사진이 없는 기사는 제목 목록으로 보내고, 엉뚱한 사진을 붙이지 않아요.
"""
from __future__ import annotations

import concurrent.futures as cf
import html
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

import requests

NEWS_VERSION = "2026-12-23-n3"
KST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
      "Accept-Language": "ko-KR,ko;q=0.9"}
RSS = {"kr": [("연합뉴스", "https://www.yna.co.kr/rss/market.xml"), ("매일경제", "https://www.mk.co.kr/rss/50200011/"),
              ("연합인포맥스", "https://news.einfomax.co.kr/rss/S1N2.xml")],
       "os": [("연합뉴스", "https://www.yna.co.kr/rss/international.xml"), ("매일경제", "https://www.mk.co.kr/rss/30300018/"),
              ("연합인포맥스", "https://news.einfomax.co.kr/rss/S1N21.xml")]}
SPARE = {"kr": [], "os": [("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html")]}      # 한국어 기사가 모자랄 때만
# 광고성·시세표·생활 기사는 빼요
SKIP = re.compile(r"MK시그널|매도신호|매수신호|골든크로스|데드크로스|\[(?:영상|표|포토|부고|인사|게시판|그래픽|광고|운세|카드뉴스|사진|코스피|코스닥|유가증권)\]|^\[?(?:영상|부고|인사|표)\b|세계의 날씨|오늘의 운세|무료 ?체험|이벤트 진행")
# 해외: 증시·경제·기업 이야기만
MARKET = re.compile(r"증시|주가|주식|나스닥|다우|S&P|월가|뉴욕|연준|Fed|FOMC|금리|국채|달러|환율|위안|엔화|엔저|유가|원유|OPEC|금값|은값|구리|희토류|관세|무역|수출|수입|통상|"
                    r"반도체|칩|HBM|AI|인공지능|데이터센터|엔비디아|테슬라|애플|마이크로소프트|MS|구글|알파벳|아마존|메타|오픈AI|앤트로픽|TSMC|인텔|AMD|마이크론|브로드컴|화웨이|"
                    r"전기차|배터리|자동차|도요타|로봇|투자|실적|매출|상장|IPO|경제|물가|인플레|GDP|성장률|골드만|JP모건|모건스탠리|버핏|비트코인|가상화폐|스테이블코인|원전|에너지|LNG|"
                    r"인수|합병|매각|공장|생산|공급망|제재|파산|감원|중앙은행|일본은행|인민은행|ECB|stock|market|Fed|rate|Nvidia|AI|earning", re.I)
MARKET_KR = re.compile(MARKET.pattern + r"|코스피|코스닥|종목|특징주|증권|펀드|ETF|배당|공시|자사주|수주|계약|신약|임상|삼성|하이닉스|SK|LG|현대차|기아|한화|두산|포스코|네이버|카카오|셀트리온|조선|방산|바이오|외국인|기관|개미|연기금|한은|시총|밸류업|PBR|영업이익", re.I)
# 지역 행사·행정 소식은 빼요
LOCAL = re.compile(r"공공기관|[가-힣]소식\]|[가-힣]{2,3}(?:군|시|구|도),|시의회|도의회|군수|도지사|시장 \"|울산시장|서울시장|부산시장|축제|쌀|농가|농협|귀농|어촌|선거|국회의원")
HOT = re.compile(r"코스피|코스닥|증시|나스닥|S&P|외국인|반도체|삼성전자|하이닉스|금리|연준|환율|엔비디아|월가|국채|유가|관세|실적|HBM")
DIAG: dict = {}           # 어디서 몇 건 받았는지(?perf=1에 보여요)
_IMG: dict = {}           # 기사 주소 → 사진 주소("" = 사진 없음)


def _txt(s: str) -> str:
    s = re.sub(r"<!\[CDATA\[|\]\]>", "", s or "")
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def _get(url: str, timeout: float = 6) -> requests.Response:
    r = requests.get(url, headers=UA, timeout=timeout)
    r.raise_for_status()
    return r


def parse_rss(xml: str, press: str) -> list[dict]:
    out = []
    for it in re.findall(r"<item\b[^>]*>([\s\S]*?)</item>", xml):
        def tag(t):
            m = re.search(rf"<{t}[^>]*>([\s\S]*?)</{t}>", it)
            return _txt(m.group(1)) if m else ""
        im = re.search(r'<(?:media:content|media:thumbnail|enclosure)[^>]+url="([^"]+)"', it)
        try:
            dt = parsedate_to_datetime(tag("pubDate")).astimezone(KST)
        except (TypeError, ValueError):
            dt = None
        if tag("title") and tag("link").startswith("http"):
            out.append({"title": tag("title"), "url": tag("link").replace("http://", "https://", 1), "press": press, "dt": dt,
                        "img": html.unescape(im.group(1)) if im else ""})
    return out


def _https_img(u: str) -> str:
    u = html.unescape(u or "").strip()
    u = "https:" + u if u.startswith("//") else u.replace("http://", "https://", 1)
    bad = re.search(r"static\.naver|static\.news|/logo|_logo|noimage|no_image|default|og_image\.|\.svg", u, re.I)
    return u if re.match(r"https://[^\s\"'<>]+$", u) and not bad else ""


def og_image(url: str) -> str:
    """기사 페이지의 대표 사진 주소. 언론사 로고·기본 그림은 사진으로 치지 않아요."""
    if url in _IMG:
        return _IMG[url]
    try:
        page = _get(url, 5).text[:200_000]
    except requests.RequestException:
        return ""                      # 못 받은 건 기억하지 않아요(다음에 다시)
    m = (re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', page)
         or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', page))
    if len(_IMG) > 600:
        for k in list(_IMG)[:300]:
            _IMG.pop(k, None)
    _IMG[url] = _https_img(urljoin(url, m.group(1))) if m else ""
    return _IMG[url]


def _dedup(rows: list[dict]) -> list[dict]:
    out, seen = [], set()
    for r in rows:
        k = re.sub(r"\[[^\]]*\]|[^0-9A-Za-z가-힣]", "", r["title"])[:16]
        if r["url"] in seen or k in seen:
            continue
        seen |= {r["url"], k}
        out.append(r)
    return out


def _live_img(u: str) -> str:
    """사진이 실제로 열리는지 한 번 확인(깨진 그림이 보이지 않게). 확인한 주소는 기억해요."""
    if not u:
        return ""
    k = "ok:" + u
    if k not in _IMG:
        try:
            with requests.get(u, headers=UA, timeout=5, stream=True) as r:
                _IMG[k] = u if r.ok and r.headers.get("content-type", "").startswith("image/") else ""
        except requests.RequestException:
            return ""
    return _IMG[k]


def _feed(press: str, url: str) -> tuple[list[dict], str]:
    now = datetime.now(KST)
    try:
        got = parse_rss(_get(url).content.decode("utf-8", "replace"), press)
    except Exception as e:  # noqa: BLE001
        return [], f"{press} {type(e).__name__}"
    ts = [r["dt"] for r in got if r["dt"]]
    if ts and max(ts) > now + timedelta(minutes=10):       # 한국 시각을 세계 표준시로 잘못 적는 언론사가 있어요(9시간 앞서 보임)
        for r in got:
            r["dt"] = r["dt"] and r["dt"] - timedelta(hours=9)
    return got, f"{press} {len(got)}"


def _side(side: str, want: int) -> list[dict]:
    now = datetime.now(KST)

    def good(r):
        return (not SKIP.search(r["title"]) and (MARKET_KR.search(r["title"]) and not LOCAL.search(r["title"]) if side == "kr" else MARKET.search(r["title"]))
                and r["dt"] is not None and now - timedelta(days=4) <= r["dt"] <= now + timedelta(minutes=10))
    with cf.ThreadPoolExecutor(4) as ex:
        res = list(ex.map(lambda x: _feed(*x), RSS[side]))
    why = [w for _, w in res]
    rows = [r for g, _ in res for r in g if good(r)]
    if len(rows) < 12:
        for x in SPARE[side]:
            g, w = _feed(*x)
            rows += [r for r in g if good(r)]
            why.append(w)
    rows.sort(key=lambda x: x["dt"], reverse=True)
    rows = _dedup(rows)[:want]
    with cf.ThreadPoolExecutor(6) as ex:
        for r, im in zip(rows, ex.map(lambda x: _live_img(_https_img(x["img"]) or og_image(x["url"])), rows)):
            r["img"] = im
    cnt: dict = {}                      # 여러 기사에 똑같이 붙은 그림은 언론사 기본 그림이라 사진으로 치지 않아요
    for r in rows:
        cnt[r["img"]] = cnt.get(r["img"], 0) + 1
    for r in rows:
        if cnt[r["img"]] > 2:
            r["img"] = ""
    # 큰 자리에는 최신 사진 기사 10개 가운데 시장 이야기가 가장 뚜렷한 것
    top = max([r for r in rows if r["img"]][:10], key=lambda r: len(set(HOT.findall(r["title"]))), default=None)
    if top is not None:
        rows.remove(top)
        rows.insert(0, top)
    DIAG[side] = " · ".join(why) + f" · 고른 {len(rows)} · 사진 {sum(bool(r['img']) for r in rows)}"
    return rows


def fetch(want: int = 30) -> dict:
    """{"kr": [...], "os": [...], "at": 받은 시각}. 둘 다 비면 예외(지난 값을 계속 보여주게)."""
    out = {"kr": _side("kr", want), "os": _side("os", want), "at": datetime.now(KST)}
    if not out["kr"] and not out["os"]:
        raise RuntimeError("뉴스를 받지 못했어요 " + str(DIAG))
    return out


# ─────────────── 그림(HTML) ───────────────
CSS = """<style>
.nf{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem;margin-bottom:1rem}
.nf-b{background:var(--card);border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow);padding:1rem 1.1rem 1.05rem;min-width:0}
.nf-h{display:flex;align-items:center;gap:.5rem;margin:0 0 .75rem}
.nf-h b{font-size:1.2rem;font-weight:800;color:var(--ink);letter-spacing:-.02em}
.nf-h i{width:5px;height:1.15rem;border-radius:3px;background:#E5484D}.nf-b.os .nf-h i{background:#2B6FD6}
.nf-h span{margin-left:auto;font-size:.78rem;color:var(--sub)}
.nf-g{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.95rem .8rem}
.stApp a.nf-c{display:block;min-width:0;text-decoration:none!important;color:var(--ink)}
.nf-p{display:block;position:relative;aspect-ratio:16/9;border-radius:11px;overflow:hidden;background:linear-gradient(135deg,#E9ECF6,#DDE3F2)}
.stApp .nf-p img{position:absolute;inset:0;width:100%!important;height:100%!important;max-width:none;object-fit:cover;object-position:center 25%;border-radius:0;transition:transform .25s}
a.nf-c:hover .nf-p img{transform:scale(1.04)}
.nf-t{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;font-size:.95rem;font-weight:700;line-height:1.42;margin:.5rem 0 .2rem;word-break:keep-all;overflow-wrap:anywhere;min-height:2.84em}
a.nf-c:hover .nf-t,a.nf-l:hover b{color:var(--pri-ink)}
.nf-m{display:block;font-size:.76rem;color:var(--sub);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.nf-c.lead{grid-column:span 2;grid-row:span 2}
.nf-c.lead .nf-p{aspect-ratio:16/10.4}.nf-c.lead .nf-t{font-size:1.28rem;line-height:1.4;margin-top:.7rem;min-height:0}
.nf-x{margin-top:.95rem;border-top:1px solid var(--line);padding-top:.35rem}
.stApp a.nf-l{display:flex;align-items:baseline;gap:.7rem;padding:.42rem 0;text-decoration:none!important;color:var(--ink)}
.nf-l b{flex:1;min-width:0;font-size:.93rem;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.nf-l span{font-size:.76rem;color:var(--sub);white-space:nowrap}
.nf-e{color:var(--sub);font-size:.9rem;padding:1.2rem 0}
@media(max-width:1000px){.nf{grid-template-columns:1fr}}
@media(max-width:700px){.nf-b{padding:.85rem .8rem}.nf-g{grid-template-columns:repeat(2,minmax(0,1fr));gap:.85rem .65rem}.nf-t{font-size:.9rem}.nf-c.lead{grid-row:auto}.nf-c:nth-child(12){display:none!important}.nf-c.lead .nf-t{font-size:1.1rem}.nf-l b{white-space:normal;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}}
</style>"""


def _when(dt: datetime | None, now: datetime) -> str:
    if dt is None:
        return ""
    m = int((now - dt).total_seconds() // 60)
    if 0 <= m < 60:
        return f"{max(m, 1)}분 전"
    return f"{dt:%H:%M}" if dt.date() == now.date() else f"{dt.month}/{dt.day} {dt:%H:%M}"


def _panel(cls: str, title: str, rows: list[dict], at: datetime, cards: int = 12, lines: int = 8) -> str:
    e, now = html.escape, datetime.now(KST)
    meta = lambda r: " · ".join(x for x in (e(r["press"]), _when(r["dt"], now)) if x)  # noqa: E731
    pic = [r for r in rows if r["img"]][:cards]
    n = len(pic)                       # 큰 사진 1장이 네 칸이라 (1+2)+3씩 맞아떨어질 때만 보여줘 끝줄이 비지 않게
    pic = pic[:n - n % 3] if n >= 3 else pic
    used = {r["url"] for r in pic}
    rest = [r for r in rows if r["url"] not in used][:lines]
    c = "".join(
        f'<a class="nf-c{" lead" if i == 0 else ""}" href="{e(r["url"])}" target="_blank" rel="noopener">'
        f'<span class="nf-p"><img src="{e(r["img"])}" alt="" loading="lazy" referrerpolicy="no-referrer"></span>'
        f'<span class="nf-t">{e(r["title"])}</span><span class="nf-m">{meta(r)}</span></a>' for i, r in enumerate(pic))
    x = "".join(f'<a class="nf-l" href="{e(r["url"])}" target="_blank" rel="noopener"><b>{e(r["title"])}</b><span>{meta(r)}</span></a>' for r in rest)
    body = (f'<div class="nf-g">{c}</div>' if c else "") + (f'<div class="nf-x">{x}</div>' if x else "")
    return (f'<div class="nf-b {cls}"><div class="nf-h"><i></i><b>{title}</b><span>{at:%H:%M} 기준</span></div>'
            + (body or '<div class="nf-e">지금은 뉴스를 받지 못했어요. 몇 분 뒤 다시 받아요.</div>') + '</div>')


def html_view(d: dict) -> str:
    return (CSS + '<div class="nf">' + _panel("kr", "국내 뉴스", d.get("kr") or [], d["at"])
            + _panel("os", "해외 뉴스", d.get("os") or [], d["at"]) + '</div>')
