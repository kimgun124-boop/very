"""카톡방 대화 목록을 Ctrl+A → Ctrl+C 했을 때의 글을 한 개씩 나눠요(윈도우 없이도 시험할 수 있게 따로 둠)."""
from __future__ import annotations

import re
from datetime import datetime

_HEAD = re.compile(r"^\[(?P<who>.+?)\] \[(?P<clock>(?:오전|오후|AM|PM)?\s*\d{1,2}:\d{2}(?:\s*(?:AM|PM))?)\] ?(?P<text>.*)$")
_DATE = re.compile(r"^-*\s*(\d{4})년 (\d{1,2})월 (\d{1,2})일(?: [월화수목금토일]요일)?\s*-*$")

# "○○님이 들어왔습니다." 같은 안내 줄: 앞 글에 붙이면 매매 글을 놓쳐서 버려요
_NOTICE = re.compile(r"^.{1,60}님(?:이|을|를|에게|의).{0,60}(?:들어왔습니다|나갔습니다|초대했습니다|내보냈습니다|되었습니다|했습니다)\.?$"
                     r"|^(?:채팅방 관리자가 )?메시지(?:를|가) (?:가렸|삭제).*$|^삭제된 메시지입니다\.?$|^운영정책.*$")


def parse_chat(raw: str, today: str) -> list[dict]:
    """[{who, clock, text, date, guess}] 오래된 것부터. 날짜 줄이 하나도 안 보이면 오늘로 어림해요(guess=True)."""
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
        m["guess"] = not first_date
        m["text"] = m["text"].strip()
    return out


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
