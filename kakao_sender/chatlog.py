"""카톡방 대화 목록을 Ctrl+A → Ctrl+C 했을 때의 글을 한 개씩 나누고, 새로 올라온 글만 골라요(윈도우 없이도 시험할 수 있게 따로 둠)."""
from __future__ import annotations

import re
from datetime import datetime

_HEAD = re.compile(r"^\[(?P<who>.+?)\] \[(?P<clock>(?:오전|오후|AM|PM)?\s*\d{1,2}:\d{2}(?:\s*(?:AM|PM))?)\] ?(?P<text>.*)$")
_DATE = re.compile(r"^-*\s*(\d{4})년 (\d{1,2})월 (\d{1,2})일(?: [월화수목금토일]요일)?\s*-*$")

# "○○님이 들어왔습니다." 같은 안내 줄: 앞 글에 붙이면 매매 글을 놓쳐서 버려요
_NOTICE = re.compile(r"^.{1,60}님(?:이|을|를|에게|의).{0,60}(?:들어왔습니다|나갔습니다|초대했습니다|내보냈습니다|되었습니다|했습니다)\.?$"
                     r"|^(?:채팅방 관리자가 )?메시지(?:를|가) (?:가렸|삭제).*$|^삭제된 메시지입니다\.?$|^운영정책.*$")


def parse_chat(raw: str, today: str) -> list[dict]:
    """[{who, clock, text, date}] 오래된 것부터. 날짜 줄이 하나도 안 보이면 오늘로 봐요."""
    out: list[dict] = []
    date, first_date, cur = None, None, None
    for line in raw.replace("\r\n", "\n").split("\n"):
        d = _DATE.match(line.strip())
        if d:
            date = f"{int(d[1]):04d}-{int(d[2]):02d}-{int(d[3]):02d}"
            first_date = first_date or (date, len(out))
            cur = None
            continue
        h = _HEAD.match(line)
        if h:
            cur = {"who": h["who"].strip(), "clock": h["clock"].strip(), "text": h["text"], "date": date}
            out.append(cur)
        elif cur is not None and line.strip() and not _NOTICE.match(line.strip()):
            cur["text"] += "\n" + line            # 여러 줄 글의 다음 줄
    for m in out:
        m["date"] = m["date"] or (None if first_date else today)      # 첫 날짜 줄보다 위 = 날짜를 모르는 옛 글
        m["text"] = m["text"].strip()
    return out


def _key(m: dict) -> tuple:
    return m["who"], m["clock"], m["text"]


def new_messages(prev: list, cur: list[dict]) -> list[dict] | None:
    """prev = 지난번에 본 마지막 글들의 열쇠(_key 목록). 그 뒤에 올라온 글만 돌려줘요.
    이어지는 자리를 못 찾으면 None(옛 글을 새 글로 착각해 기록하지 않게)."""
    if not prev:
        return None
    ks, prev = [_key(m) for m in cur], [tuple(p) for p in prev]
    for drop in range(0, min(4, len(prev))):      # 마지막 글이 삭제돼 사라졌으면 그 앞 글로 찾아요
        tail = prev[:len(prev) - drop]
        for n in (6, 4, 3, 2):
            t = tail[-n:]
            if len(t) < n:
                continue
            for i in range(len(ks) - n, -1, -1):
                if ks[i:i + n] == t:
                    return cur[i + n:]
    if len(prev) == 1 and prev[0] in ks:
        return cur[len(ks) - ks[::-1].index(prev[0]):]
    return None


def age_min(m: dict, now: datetime) -> float | None:
    """글이 올라온 지 몇 분 됐는지. 시각을 못 읽으면 None."""
    t = re.search(r"(\d{1,2}):(\d{2})", m["clock"])
    if not t or not m["date"]:
        return None
    h, ap = int(t[1]), m["clock"].upper()
    if "오후" in ap or "PM" in ap:
        h = h % 12 + 12
    elif "오전" in ap or "AM" in ap:
        h %= 12
    at = datetime.strptime(m["date"], "%Y-%m-%d").replace(hour=h, minute=int(t[2]))
    return (now.replace(tzinfo=None) - at).total_seconds() / 60


def tail(cur: list[dict], n: int = 12) -> list:
    return [list(_key(m)) for m in cur[-n:]]
