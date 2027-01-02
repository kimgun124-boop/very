"""🌊 → 💬 관심종목 섹터가 섹터 파도의 어느 단계인지 표 이미지 한 장으로(거래일 장 마감 직후, '일당백very' 카톡방용).

GitHub Actions(.github/workflows/wave_card.yml)가 거래일 15:41에 돌려요:
  1. 아침 전 종목 일봉 묶음(warm 브랜치) + 지금 마감 시세로 그날 단계를 확정(보드 '섹터 파도' 탭과 같은 wave_live 계산)
  2. 관심종목(user_watch.json)의 섹터마다 단계를 표로 그려 wavecard 브랜치에 날짜.png · 날짜.json으로 올려요
  3. PC의 카톡봇(kakao_sender/kakao_bot.py)이 그걸 받아 방에 사진 한 장을 올려요
오늘 종가로 확정되지 않았으면 이미지를 만들지 않아요(지난 날짜 표가 오늘 것처럼 나가지 않게).

쓰는 법: python wave_card.py 나올폴더 [--wait] [--last]     --wait = 확정될 때까지 기다리기 · --last = 마지막 확정일로 그리기(시험용)
"""
from __future__ import annotations

import html
import json
import os
import sys
import time
from datetime import date

import homeboard
import sectorwave as sw
import wave_live

CARD_VERSION = "2027-01-02-wc1"
PER_ROW = 5                                     # 한 줄에 섹터 몇 개까지(넘으면 같은 이미지 안에서 아래 표로)
WD = "월화수목금토일"
NOW = {1: "go", 2: "go", 3: "go", 4: "go", 5: "set", 6: "weak"}
ROWS = [1, 2, 3, 4, 5, "B", 6]
NAME = {1: "선행 강세", 2: "집단 강세 출현", 3: "조정 및 검증", 4: "주도력 확산", 5: "주도 섹터 정착", 6: "주도력 약화"}
esc = lambda s: html.escape(str(s))  # noqa: E731


def _plain(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


def link(section: str, codes, o: dict) -> str | None:
    """관심종목 칸 → 산업(보드 홈의 배지와 같은 규칙: 직접 고른 연결이 먼저)."""
    ln = (o.get("edit") or {}).get("link") or {}
    if section in ln:
        return ln[section] if ln[section] in o["items"] else None
    return sw.match(section, codes, o["map"])


def rows(stocks: list[dict], o: dict) -> tuple[list[dict], list[str]]:
    """([{섹터, 산업, 칸별 표시, 지금, ...}] 관심종목 순서대로, [산업을 못 찾은 칸]). ETF 칸은 빼요."""
    by: dict = {}
    for x in stocks:
        by.setdefault(x["sector"], []).append(x["code"])
    out, miss = [], []
    for sec, codes in by.items():
        if "ETF" in sec.upper():
            continue
        k = link(sec, codes, o)
        if not k:
            miss.append(sec)
            continue
        d = o["items"][k]
        s, seen = d["stage"], set(d["seen"])
        top = max([x for x in [s, *seen] if isinstance(x, int)], default=0)
        cell = {}
        for r in (1, 2, 3, 4, 5, 6):
            cell[r] = NOW[r] if s == r else "on" if r in seen else "skip" if r < top else "off"
        cell["B"] = "blow" if d["fl"].get("blow") else "off"
        why = d["why"]
        out.append({"sec": sec, "ind": k if _plain(k) != _plain(sec) else "", "cell": cell, "stage": s, "days": d["days"] if d["since"] else None,
                    "warn": bool(d["fl"].get("warn")), "day": d["asof"], "new": (why["a"], why["b"]) if why and why["d"] == o["asof"] else None})
    return out, miss


MARK = {"on": '<i class="c on"></i>', "off": '<i class="c off"></i>', "skip": '<span class="sk">건너뜀</span>', "go": '<i class="c go"></i>', "set": '<i class="c set"></i>',
        "weak": '<i class="c weak"></i>', "blow": '<i class="c blow"></i>'}


def page(rs: list[dict], miss: list[str], day: str, sample: str = "") -> str:
    d = date.fromisoformat(day)
    n = max(1, -(-len(rs) // PER_ROW))
    size = -(-len(rs) // n)
    tabs = []
    for i in range(0, len(rs), size):
        part = rs[i:i + size]
        pad = size - len(part)
        head = "".join(f"<th>{esc(r['sec']).replace('·', '&#8288;·<wbr>')}{f'<small>{esc(r['ind'])} 산업</small>' if r['ind'] else ''}</th>" for r in part) + "<th></th>" * pad
        body = "".join(f'<tr><td class="l">{f"<b>{sw.STAGES[k][0]}</b> {NAME[k]}" if k != "B" else "시세 분출"}</td>' + "".join(f"<td>{MARK[r['cell'][k]]}</td>" for r in part) + "<td></td>" * pad + "</tr>" for k in ROWS)
        def now(r):
            a, b = sw.STAGES[r["stage"]]
            bg, bd, fg = sw.COLORS[r["stage"]]
            sub = (f"{r['days']}거래일째" if r["days"] else "") + (" · 약화 경고" if r["warn"] else "")
            return f'<td><span class="b" style="background:{bg};border-color:{bd};color:{fg}">{a} {SHORT.get(r["stage"], b)}</span><small>{sub}</small></td>'
        tabs.append(f'<table><thead><tr><th class="l">단계</th>{head}</tr></thead><tbody>{body}<tr class="now"><td class="l">지금 위치</td>{"".join(now(r) for r in part)}{"<td></td>" * pad}</tr></tbody></table>')
    ch = [f"{r['sec']} {sw.label(r['new'][0])} → {sw.label(r['new'][1])}" for r in rs if r["new"]]
    foot = f'<p><b>오늘 단계가 바뀐 섹터</b> {esc(" / ".join(ch)) if ch else "없음"}</p>'
    if miss:
        foot += f'<p><b>연결된 산업이 없는 섹터</b> {esc(", ".join(miss))}</p>'
    return f"""<!doctype html><html lang="ko"><meta charset="utf-8"><style>{CSS}</style><body><main>
<h1>관심종목 섹터별 단계 위치</h1><p class="as">{d.year}년 {d.month}월 {d.day}일({WD[d.weekday()]}) 종가 확정{esc(sample)}</p>
{"".join(tabs)}
<div class="lg"><span><i class="c on"></i>도달</span><span><i class="c off"></i>미확인</span><span><i class="c go"></i>진행 중</span><span><i class="c set"></i>정착</span><span><i class="c blow"></i>분출</span><span><i class="c weak"></i>약화</span></div>
<div class="ft">{foot}<p class="n">관심종목만이 아니라 그 산업 전체 종목으로 판정해요. 밸류체인 신고가 보드 · 섹터 파도</p></div></main></body></html>"""


SHORT = {1: "선행", 2: "집단 강세", 3: "조정", 4: "확산", 5: "정착", 6: "약화", "S": "개별 강세", "X": "소멸"}
CSS = """
*{box-sizing:border-box;margin:0}body{background:#fff;color:#14181F;width:1080px;font-family:'Pretendard','Noto Sans CJK KR','Noto Sans KR','Malgun Gothic',sans-serif;word-break:keep-all;-webkit-font-smoothing:antialiased}
main{padding:52px 44px 44px}h1{font-size:46px;font-weight:700;letter-spacing:-.03em;line-height:1.25}.as{font-size:27px;color:#4B5563;margin:8px 0 30px}
table{width:100%;border-collapse:collapse;table-layout:fixed;margin-bottom:40px}th,td{text-align:center;vertical-align:middle;padding:0 6px;height:70px;border-bottom:1.5px solid #E8EAEE}
thead th{height:104px;padding-bottom:14px;vertical-align:bottom;font-size:27px;font-weight:700;line-height:1.25;border-bottom:3px solid #CDD2DA;letter-spacing:-.03em}th small{display:block;font-size:20px;font-weight:400;color:#5F6876;margin-top:3px}
.l{text-align:left;width:236px;padding-left:2px;font-size:27px;letter-spacing:-.03em;white-space:nowrap}td.l b{font-weight:500;margin-right:3px}
.c{display:inline-block;width:25px;height:25px;border-radius:50%;vertical-align:middle}.on{background:#14181F}.off{border:3px solid #14181F;background:#fff}
.go,.set,.weak,.blow{width:39px;height:39px}.go{background:#E58A1F}.set{background:#3FA535}.weak{background:#8559BE}.blow{background:#D2342B}
.sk{font-size:21px;color:#6B7280}.now td{height:104px;border-bottom:0}.now td.l{font-weight:700}.now small{display:block;font-size:20px;color:#4B5563;margin-top:6px}
.b{display:inline-block;border:2px solid;border-radius:10px;font-size:25px;font-weight:700;padding:2px 10px;white-space:nowrap;letter-spacing:-.03em}
.lg{display:flex;flex-wrap:wrap;gap:12px 32px;font-size:26px;padding:4px 0 24px}.lg span{display:inline-flex;align-items:center;gap:10px}.lg .c{width:25px;height:25px}
.ft{border-top:1.5px solid #E8EAEE;padding-top:22px;font-size:26px;line-height:1.55}.ft p{margin-bottom:6px}.ft b{margin-right:8px}.ft .n{font-size:22px;color:#5F6876}
"""


def shoot(doc: str, path: str) -> None:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        g = b.new_page(viewport={"width": 1080, "height": 800}, device_scale_factor=2)
        g.set_content(doc)
        g.locator("main").screenshot(path=path)
        b.close()


def _remote():
    tok = os.environ.get("GITHUB_TOKEN", "")
    return wave_live.Remote(tok, os.environ.get("GITHUB_REPOSITORY", "kimgun124-boop/very")) if tok else None


def make_live():
    """보드와 같은 재료: 아침 전 종목 일봉 묶음 + 지금 시세."""
    import data
    import warm
    pack = warm.load_scan()
    if pack.get("error"):
        raise SystemExit(f"전 종목 일봉 묶음을 못 받았어요: {pack['error']}")
    uni = {u["code"]: u["name"] for u in pack["uni"]}
    return wave_live.Live(lambda: pack["arr"], lambda cs: data.fetch_quotes(tuple(sorted(set(uni) | set(cs))))[0], lambda: uni, _remote())


def main(argv: list[str]) -> int:
    import data
    out, wait, last = argv[0], "--wait" in argv, "--last" in argv
    today = data.now_kst().date()
    if not last and not data.is_trading_day(today):
        print("오늘은 휴장일이라 만들지 않아요")
        return 0
    if wait:
        sec = (data.now_kst().replace(hour=15, minute=40, second=20, microsecond=0) - data.now_kst()).total_seconds()
        if sec > 0:
            print(f"장 마감 확정까지 {sec:.0f}초 기다려요", flush=True)
            time.sleep(sec)
    L, o = make_live(), None
    for k in range(20 if wait else 1):
        o = L.refresh()
        print(f"{data.now_kst():%H:%M:%S} 확정일 {o['asof']} · {o.get('status')} {o.get('note') or ''} {o.get('err') or ''}", flush=True)
        if o.get("off"):
            print("섹터 파도를 꺼 두어서 만들지 않아요")
            return 0
        if last or (not o.get("live") and o["thru"] == str(today)):
            break
        if wait and k < 19:
            time.sleep(60)
    else:
        raise SystemExit("오늘 종가로 단계가 확정되지 않아서 만들지 않았어요")
    with open(homeboard.WATCH_FILE, encoding="utf-8") as f:
        rs, miss = rows(json.load(f)["stocks"], o)
    if not rs:
        raise SystemExit("관심종목에 그릴 섹터가 없어요")
    day = o["thru"]
    old = [r["sec"] for r in rs if r["day"] != day]
    if old:
        raise SystemExit(f"시세가 모자라 오늘 판정이 안 된 섹터가 있어요: {', '.join(old)}")
    os.makedirs(out, exist_ok=True)
    shoot(page(rs, miss, day), os.path.join(out, f"{day}.png"))
    if L.remote is not None:
        L.save_days()                                          # 그날 단계를 보드와 같은 기록(wave 브랜치)에 남겨요
    with open(os.path.join(out, "stage.json"), "w", encoding="utf-8") as f:      # 카톡봇이 종목 답장에 쓸 산업별 단계
        json.dump({"asof": day, "items": {k: {"stage": d["stage"], "label": sw.label(d["stage"]), "blow": bool(d["fl"].get("blow")), "warn": bool(d["fl"].get("warn"))}
                                          for k, d in o["items"].items()}}, f, ensure_ascii=False)
    with open(os.path.join(out, f"{day}.json"), "w", encoding="utf-8") as f:
        json.dump({"day": day, "made": data.now_kst().strftime("%Y-%m-%d %H:%M"), "v": CARD_VERSION, "sectors": [[r["sec"], sw.label(r["stage"]), r["cell"]["B"] == "blow"] for r in rs], "miss": miss}, f, ensure_ascii=False)
    print("만들었어요:", day, [(r["sec"], sw.label(r["stage"])) for r in rs], "연결 없음:", miss)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
