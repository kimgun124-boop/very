"""🧱 문지기 — 비밀번호 이전 단계에서 자동 수집(봇·AI 학습 크롤러·긁어가기)을 막는 규칙.

security.py가 '비밀번호 공격'을 막는다면, 여기는 '보기만 하는 척하면서 통째로 긁어가는 것'을 막아요.
1. 스스로를 AI 학습·수집 봇이나 자동 도구라고 밝히는 접속은 아무것도 안 보여줘요.
2. 한 주소가 짧은 시간에 화면을 너무 많이 새로 열거나, 메뉴를 기계처럼 빠르게 훑으면 30분 막아요(하루 3번 걸리면 24시간).
3. 앱 주인(비밀번호로 연 화면)은 세지 않아요.
한계: 사람이 눈으로 보고 받아 적거나 화면을 찍는 것은 어떤 방법으로도 막을 수 없어요. 완전히 막으려면 앱 잠금(APP_LOCK)이 필요해요.
"""
from __future__ import annotations

import collections
import ipaddress
import re
import threading
import time

GUARD_VERSION = "2026-12-23-g1"
BOT = re.compile(
    r"gptbot|chatgpt|oai-searchbot|openai|claude|anthropic|ccbot|google-extended|googleother|gemini|perplexity|bytespider|bytedance|amazonbot|applebot|"
    r"meta-external|facebookbot|facebookexternalhit|cohere|diffbot|omgili|imagesift|youbot|petalbot|timpi|mistral|deepseek|"
    r"semrush|ahrefs|mj12|dotbot|dataforseo|bingbot|googlebot|yeti|daumoa|baiduspider|yandex|"
    r"headless|phantomjs|selenium|puppeteer|playwright|scrapy|python|requests|aiohttp|httpx|urllib|curl|wget|libwww|java/|go-http|okhttp|axios|node-fetch|"
    r"crawl|spider|scrap|\bbot\b|bot/", re.I)
KEEPALIVE = "keepalive; valuechain-board"      # 앱 깨워 두기(GitHub 예약) — 화면은 안 보여주고 자료만 데워요
OPEN_WINDOW, OPEN_MAX = 600, 60                # 10분에 새 화면 60번
MOVE_WINDOW, MOVE_MAX = 180, 50                # 3분에 메뉴 이동 50번
WAIT, WAIT_DAY = 1800, 86400

_S = {"open": {}, "move": {}, "until": {}, "strikes": {}, "lock": threading.Lock(), "bots": 0, "blocks": 0}


def kind(ua: str) -> str:
    """'keep' | 'bot' | ''. 브라우저 이름이 아예 없으면 자동 도구로 봐요."""
    if KEEPALIVE in (ua or ""):
        return "keep"
    if not ua or len(ua) < 20 or BOT.search(ua):
        with _S["lock"]:
            _S["bots"] += 1
        return "bot"
    return ""


def key(ip: str, claimed: str) -> str:
    """세는 기준 주소. 서버 앞 프록시의 안쪽 주소(10.x 등)만 보이면 모두가 한 사람으로 세어지므로, 그때는 접속자가 밝힌 주소로 나눠 세요."""
    try:
        if ipaddress.ip_address(ip).is_global:
            return ip
    except ValueError:
        pass
    return f"{ip}|{claimed}"[:120]


def left(ip: str) -> int:
    """막힌 주소면 남은 초, 아니면 0."""
    return max(0, int(_S["until"].get(ip, 0) - time.time()))


def hit(what: str, ip: str) -> bool:
    """새 화면(open)·메뉴 이동(move)을 세요. 이번에 한도를 넘었으면 True(그때부터 막혀요)."""
    win, cap = (OPEN_WINDOW, OPEN_MAX) if what == "open" else (MOVE_WINDOW, MOVE_MAX)
    now = time.time()
    with _S["lock"]:
        box = _S[what]
        if len(box) > 3000:                       # (메모리) 오래된 주소 정리
            for k in [k for k, v in box.items() if not v or now - v[-1] > win]:
                box.pop(k, None)
        q = box.setdefault(ip, collections.deque())
        q.append(now)
        while q and now - q[0] > win:
            q.popleft()
        if len(q) <= cap:
            return False
        q.clear()
        st_ = [t for t in _S["strikes"].get(ip, []) if now - t < 86400] + [now]
        _S["strikes"][ip] = st_
        _S["until"][ip] = now + (WAIT_DAY if len(st_) >= 3 else WAIT)
        _S["blocks"] += 1
        return True


def free(ip: str) -> None:
    with _S["lock"]:
        _S["until"].pop(ip, None)


def snapshot() -> dict:
    now = time.time()
    return {"bots": _S["bots"], "blocks": _S["blocks"], "now": {k: int(v - now) for k, v in _S["until"].items() if v > now}}


# 검색·AI 수집 거부 표시 + 복사·저장·인쇄 막기. 앱 주인이 잠금을 풀면(.vg-on 표시가 없으면) 전부 풀려요.
JS = """<script>
try {
  const w = window.parent || window, d = w.document;
  [['robots','noindex,nofollow,noarchive,nosnippet,noimageindex,noai,noimageai'],['googlebot','noindex,noarchive'],['tdm-reservation','1'],['referrer','same-origin']]
    .forEach(([n, c]) => { let m = d.querySelector('meta[name="' + n + '"]'); if (!m) { m = d.createElement('meta'); m.name = n; d.head.appendChild(m); } m.content = c; });
  if (!w.__vg) {
    w.__vg = 1;
    const on = () => !!d.querySelector('.vg-on');
    const typing = e => e.target && e.target.closest && e.target.closest('input,textarea,[contenteditable="true"]');
    ['copy','cut','contextmenu','dragstart'].forEach(t => d.addEventListener(t, e => { if (on() && !typing(e)) e.preventDefault(); }, true));
    d.addEventListener('keydown', e => {
      if (!on()) return;
      const k = (e.key || '').toLowerCase(), c = e.ctrlKey || e.metaKey;
      if (k === 'f12' || (c && ['s','p','u'].includes(k)) || (c && k === 'a' && !typing(e)) || (c && e.shiftKey && ['i','j','c'].includes(k))) { e.preventDefault(); e.stopPropagation(); }
    }, true);
  }
  const local = /^(localhost|127\\.)/.test(w.location.hostname);
  if (w.navigator.webdriver && !local) d.documentElement.innerHTML = '';
} catch (e) {}
</script>"""
CSS = """<style>
[data-testid="stToolbarActions"],[data-testid="stAppDeployButton"],[data-testid="stMainMenu"]{display:none!important}
[data-testid="stLayoutWrapper"]:has(> .st-key-vg_slot),.st-key-vg_slot,[data-testid="stElementContainer"]:has(.vg-on){position:absolute!important;height:0!important;overflow:hidden}
.st-key-page_slot{margin-top:.3rem}
</style>"""
CSS_ON = """<span class="vg-on" style="display:none"></span><style>
[data-testid="stMain"],[data-testid="stSidebar"]{-webkit-user-select:none!important;user-select:none!important;-webkit-touch-callout:none}
[data-testid="stMain"] input,[data-testid="stMain"] textarea,[data-testid="stSidebar"] input{-webkit-user-select:text!important;user-select:text!important}
[data-testid="stElementToolbar"],[data-testid="stDownloadButton"],.modebar{display:none!important}
@media print{body{display:none!important}}
</style>"""
