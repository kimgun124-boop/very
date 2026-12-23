"""📰 첫 화면 뉴스: 국내 증시 · 해외 증시 기사(제목·언론사·시각·사진)를 모아요.

- 국내 = 네이버 증권 '주요뉴스' · 해외 = 네이버 증권 '해외증시' 목록. 못 받으면 언론사 공개 RSS로 대신해요.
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

NEWS_VERSION = "2026-12-23-n1"
KST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
      "Accept-Language": "ko-KR,ko;q=0.9"}
NAVER = "https://finance.naver.com"
MAIN = NAVER + "/news/mainnews.naver?page={p}"
WORLD = NAVER + "/news/news_list.naver?mode=LSS3D&section_id=101&section_id2=258&section_id3=403&page={p}"
RSS = {"kr": [("연합뉴스", "https://www.yna.co.kr/rss/market.xml"), ("매일경제", "https://www.mk.co.kr/rss/50200011/"),
              ("한국경제", "https://www.hankyung.com/feed/finance")],
       "os": [("연합뉴스", "https://www.yna.co.kr/rss/international.xml"), ("Yahoo Finance", "https://finance.yahoo.com/news/rssindex"),
              ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html")]}
DIAG: dict = {}           # 어디서 몇 건 받았는지(?perf=1에 보여요)
_IMG: dict = {}           # 기사 주소 → 사진 주소("" = 사진 없음)


def _txt(s: str) -> str:
    s = re.sub(r"<!\[CDATA\[|\]\]>", "", s or "")
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def _get(url: str, timeout: float = 6) -> requests.Response:
    r = requests.get(url, headers=UA, timeout=timeout)
    r.raise_for_status()
    return r


def parse_naver(page: str) -> list[dict]:
    """네이버 증권 뉴스 목록(주요뉴스·해외증시) HTML → 기사들. 목록 순서 그대로."""
    out = []
    marks = [m.start() for m in re.finditer(r'class="articleSubject"', page)]
    for i, a in enumerate(marks):
        seg = page[a: marks[i + 1] if i + 1 < len(marks) else a + 4000]
        m = re.search(r'<a[^>]+href="([^"]+)"([^>]*)>(.*?)</a>', seg, re.S)
        if not m:
            continue
        href, t = html.unescape(m.group(1)), re.search(r'title="([^"]*)"', m.group(2))
        title = _txt(m.group(3)) or _txt(t.group(1) if t else "")
        aid, oid = re.search(r"article_id=(\d+)", href), re.search(r"office_id=(\d+)", href)
        if aid and oid:
            url = f"https://n.news.naver.com/mnews/article/{oid.group(1)}/{aid.group(1)}"
        elif re.search(r"/article/(\d+)/(\d+)", href):
            url = "https://n.news.naver.com/mnews/article/%s/%s" % re.search(r"/article/(\d+)/(\d+)", href).groups()
        else:
            continue
        press = re.search(r'class="press"[^>]*>(.*?)</span>', seg, re.S)
        dt = re.search(r'class="wdate"[^>]*>\s*(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})', seg)
        if title:
            out.append({"title": title, "url": url, "press": _txt(press.group(1)) if press else "네이버 뉴스",
                        "dt": datetime(*map(int, dt.groups()), tzinfo=KST) if dt else None, "img": ""})
    return out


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


def _side(side: str, want: int) -> list[dict]:
    rows, why = [], []
    for p in (1, 2):
        try:
            r = _get((MAIN if side == "kr" else WORLD).format(p=p))
            rows += parse_naver(r.content.decode("euc-kr", "replace"))
        except Exception as e:  # noqa: BLE001
            why.append(type(e).__name__)
    why.append(f"네이버 {len(rows)}")
    if len(rows) < 8:
        for press, u in RSS[side]:
            try:
                got = parse_rss(_get(u).content.decode("utf-8", "replace"), press)
                rows += got[:20]
                why.append(f"{press} {len(got)}")
            except Exception as e:  # noqa: BLE001
                why.append(f"{press} {type(e).__name__}")
        rows.sort(key=lambda x: x["dt"] or datetime(2000, 1, 1, tzinfo=KST), reverse=True)
    old = datetime.now(KST) - timedelta(days=4)            # 연휴를 넘긴 옛 기사는 빼요
    rows = [r for r in _dedup(rows) if r["dt"] is None or r["dt"] >= old][:want]
    with cf.ThreadPoolExecutor(6) as ex:
        for r, im in zip(rows, ex.map(lambda x: _https_img(x["img"]) or og_image(x["url"]), rows)):
            r["img"] = im
    cnt: dict = {}                      # 여러 기사에 똑같이 붙은 그림은 언론사 기본 그림이라 사진으로 치지 않아요
    for r in rows:
        cnt[r["img"]] = cnt.get(r["img"], 0) + 1
    for r in rows:
        if cnt[r["img"]] > 2:
            r["img"] = ""
    DIAG[side] = " · ".join(why) + f" · 사진 {sum(bool(r['img']) for r in rows)}/{len(rows)}"
    return rows


def fetch(want: int = 28) -> dict:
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
