"""📊 → 💬 오전장(12시) · 당일장(정규장 마감 뒤) 요약 이미지 한 장: 강세 vs 약세 테마 TOP10 + 지수 · 수급 · 인더스트리 액션.

GitHub Actions(.github/workflows/wave_card.yml)가 거래일 12:00 · 15:32에 돌리고, PC 카톡봇이 '일당백very' 방에 보내요.
- 테마 = 보드 섹터 파도의 산업 분류(wave_map.json + 앱에서 고친 것) · 순서 = 산업 안 종목들의 평균 등락률
- 대장 = 거래대금이 충분한 종목 중 등락률 1위(약세는 꼴찌) · 등락률은 거래소 기준가로 계산
오늘 시세가 아니거나 종목이 모자라면 만들지 않아요.

쓰는 법: python market_card.py am|day 나올폴더 [--wait] [--last]     --last = 마지막 거래일 시세로 시험(test-로 저장, 카톡으로는 안 가요)
"""
from __future__ import annotations

import html
import json
import os
import sys
import time
from datetime import date

import numpy as np

import sectorwave as sw
import wave_live

CARD_VERSION = "2027-01-02-mc1"
AT = {"am": (12, 0), "day": (15, 32)}
TAG = {"am": "오전장 요약", "day": "당일장 요약"}
WD = "월화수목금토일"
LEAD_TV = {"am": 20e8, "day": 30e8}                # 대장으로 뽑을 최소 거래대금
NEW_DAYS = 60                                      # 새내기주 = 상장한 지 60거래일이 안 된 종목
IA_VOL, IA_CHG, IA_N, IA_SHARE = 1.5, 3.0, 3, 0.15 # 카톡봇(ask.py)의 인더스트리 액션 기준과 같아요
esc = lambda s: html.escape(str(s))  # noqa: E731


def themes(mp: dict, q: dict, arrs: dict, today: str, frac: float, lead_tv: float, nm: dict | None = None) -> list[dict]:
    """[{name, chg, n, up, act, tv, top:(이름, 등락률), low:(이름, 등락률)}] 등락률 높은 순."""
    td, main, out = np.datetime64(today, "D"), mp.get("main") or {}, []
    new = [[c, nm.get(c, c), "", ""] for c, a in arrs.items() if c in q and len(a[0]) < NEW_DAYS and a[0][0] > td - np.timedelta64(150, "D")] if nm else []
    extra = [{"name": "반도체 대표주", "stocks": [["005930", "삼성전자", "", ""], ["000660", "SK하이닉스", "", ""]], "min": 2}, {"name": "새내기주", "stocks": new, "min": 5}]
    for ind in [*mp["industries"], *extra]:
        rows = []
        for c, name, _a, off in ind["stocks"]:
            x = q.get(c) or {}
            p, b, v = x.get("price"), x.get("base") or x.get("prev"), x.get("volume") or 0
            if off or x.get("suspect") or not p or not b or not v:
                continue
            a = arrs.get(c)
            vols = a[5][a[0] < td][-20:] if a is not None else []
            avg = float(np.mean(vols)) if len(vols) == 20 else 0
            chg = (p / b - 1) * 100
            rows.append({"name": name, "chg": chg, "tv": p * v, "main": "min" in ind or main.get(c, ind["name"]) == ind["name"],
                         "act": bool(avg and v / (avg * frac) >= IA_VOL and chg >= IA_CHG and x.get("open") and p > x["open"])})
        if len(rows) < ind.get("min", 5):
            continue
        big = [r for r in rows if r["tv"] >= lead_tv] or rows
        own = [r for r in big if r["main"]] or big
        hi, lo = max(own, key=lambda r: r["chg"]), min(own, key=lambda r: r["chg"])
        out.append({"name": ind["name"], "chg": sum(r["chg"] for r in rows) / len(rows), "n": len(rows), "up": sum(r["chg"] > 0 for r in rows),
                    "act": sum(r["act"] for r in rows), "tv": sum(r["tv"] for r in rows), "top": (hi["name"], hi["chg"]), "low": (lo["name"], lo["chg"])})
    return sorted(out, key=lambda t: -t["chg"])


def split(ts: list[dict], n: int = 10) -> tuple[list[dict], list[dict]]:
    """강세·약세 합쳐 10개. 오른 산업이 더 많은 날은 강세 6 · 약세 4, 반대면 강세 4 · 약세 6(모자라면 있는 만큼)."""
    up, dn = [t for t in ts if t["chg"] > 0], [t for t in ts if t["chg"] < 0][::-1]
    a = 6 if len(up) >= len(dn) else 4
    a = max(min(a, len(up)), n - len(dn)) if len(up) + len(dn) >= n else len(up)
    return up[:a], dn[:n - a]


def money(v: float) -> str:
    return f"{v / 1e12:.1f}조" if v >= 1e12 else f"{v / 1e8:,.0f}억"


def page(kind: str, day: str, clock: str, ov: dict, ts: list[dict], count: tuple[int, int]) -> str:
    d = date.fromisoformat(day)
    hi, lo = split(ts)

    def col(rows, cls, head, key):
        li = "".join(f'<li><div><b>{esc(t["name"])}</b><span>{esc(t[key][0])} {t[key][1]:+.1f}%</span></div><div class="r"><b>{t["chg"]:+.2f}%</b><span>{money(t["tv"])}</span></div></li>' for t in rows)
        return f'<section class="{cls}"><h2>{head} {len(rows)}</h2><ul>{li or "<li><div><span>해당 테마 없음</span></div></li>"}</ul></section>'

    def sign(v):
        return "up" if v > 0 else "dn" if v < 0 else ""
    ix = "".join(f'<div class="ix"><span>{n}</span><b>{o["last"]:,.2f}</b><b class="{sign(o["rate"])}">{o["rate"]:+.2f}%</b></div>' for n, o in ov.items())
    fl = ""
    for n, o in ov.items():
        x = o.get("deal")
        if x and x.get("외국인") is not None and x.get("기관") is not None and str(x.get("bizdate") or "").replace("-", "")[:8] in ("", day.replace("-", "")):
            fl += f'<p><b>{n} 수급</b>' + " · ".join(f'{k} <em class="{sign(x[k])}">{x[k]:+,.0f}억</em>' for k in ("외국인", "기관", "개인") if x.get(k) is not None) + "</p>"
    act = sorted((t for t in ts if t["act"] >= max(IA_N, t["n"] * IA_SHARE)), key=lambda t: -t["act"] / t["n"])[:3]
    ia = " · ".join(f"{esc(t['name'])} {t['n']}종목 중 {t['act']}" for t in act) or "함께 터진 산업 없음"
    both = f"{count[0]:,}종목 상승 · {count[1]:,}종목 하락"
    return f"""<!doctype html><html lang="ko"><meta charset="utf-8"><style>{CSS}</style><body><main>
<header><span class="tag">{TAG[kind]}</span><span class="tm">{d.month}/{d.day}({WD[d.weekday()]}) {esc(clock)}</span></header>
<h1><i class="up">강세</i> vs <i class="dn">약세</i><br>{"오전장" if kind == "am" else "당일장"} 테마 TOP10</h1>
<div class="ixs">{ix}</div>
<div class="cols">{col(hi, "s", "▲ 강세", "top")}{col(lo, "w", "▼ 약세", "low")}</div>
<div class="ft"><p><b>전체 종목</b>{both}</p>{fl}<p><b>인더스트리 액션</b>{ia}</p></div>
<small>등락률은 테마 종목 평균, 금액은 거래대금 합계{", 수급은 잠정치" if fl else ""}.<br>인더스트리 액션은 거래량이 평소의 1.5배 이상이고 3% 넘게 오른 양봉 종목 수.<br>밸류체인 신고가 보드</small>
</main></body></html>"""


CSS = """
*{box-sizing:border-box;margin:0;padding:0}body{background:#171A21;color:#F4F5F7;width:1080px;font-family:'Pretendard','Noto Sans CJK KR','Noto Sans KR','Malgun Gothic',sans-serif;word-break:keep-all;letter-spacing:-.02em}
main{background:#171A21;padding:44px 40px 40px}i,em{font-style:normal}.up{color:#F2777A}.dn{color:#7AA5F8}
header{display:flex;justify-content:space-between;align-items:center}.tag{background:#F4F5F7;color:#171A21;font-weight:700;font-size:28px;border-radius:10px;padding:8px 20px}.tm{font-size:28px;color:#C3C8D1}
h1{font-size:82px;line-height:1.16;font-weight:800;letter-spacing:-.045em;margin:26px 0 24px}
.ixs{display:flex;gap:48px;margin-bottom:30px}.ix{display:flex;align-items:baseline;gap:14px;font-size:32px}.ix span{color:#C3C8D1;font-size:28px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:20px;align-items:start}section{border-radius:16px;padding:24px 24px 10px}.s{background:#2B1F23}.w{background:#1D2638}
h2{font-size:32px;font-weight:700;margin-bottom:8px}.s h2,.s .r b{color:#F2777A}.w h2,.w .r b{color:#7AA5F8}ul{list-style:none}
li{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:17px 0;border-top:1.5px solid rgba(255,255,255,.1)}li b{display:block;font-size:34px;font-weight:700;line-height:1.25;letter-spacing:-.045em}li span{display:block;font-size:24px;color:#C3C8D1;margin-top:3px}
.r{text-align:right;flex:none}.r b{font-size:32px;letter-spacing:-.02em}
.ft{margin-top:26px;font-size:27px;line-height:1.62}.ft p{display:flex;gap:8px 18px}.ft p>b{flex:0 0 200px;font-weight:700}.ft p{flex-wrap:nowrap}
small{display:block;font-size:21px;line-height:1.5;color:#A6ADB9;margin-top:20px}
"""
CSS = CSS.replace(".ft p{flex-wrap:nowrap}", ".ft p{display:block}.ft p>b{display:inline-block;width:218px}")


def main(argv: list[str]) -> int:
    import data
    import wave_card
    kind, out = argv[0], argv[1]
    now, last = data.now_kst(), "--last" in argv
    if not last and not data.is_trading_day(now.date()):
        print("오늘은 휴장일이라 만들지 않아요")
        return 0
    L = wave_card.make_live()                              # 네이버 묶음·산업 분류는 시작할 때 미리 받아 둬요
    mp = wave_live.apply_edit(sw.load_map(), L.load().get("edit"))
    arrs, uni = L.f_arrs(), L.f_names()
    h, m = AT[kind]
    if "--wait" in argv:
        sec = (now.replace(hour=h, minute=m, second=0, microsecond=0) - data.now_kst()).total_seconds()
        if sec > 0:
            print(f"{h}:{m:02d}까지 {sec:.0f}초 기다려요", flush=True)
            time.sleep(sec)
    now = data.now_kst()
    hm = (now.hour, now.minute)
    if not last and (hm < AT[kind] or (kind == "am" and hm >= (14, 0))):
        raise SystemExit(f"{TAG[kind]}을 만들 시간이 아니에요({now:%H:%M})")
    day = str(data.last_session_day()) if last else str(now.date())
    why = ""
    for k in range(5):
        ov = {n: o for n, o in data.fetch_market_overview().items() if o.get("last") and o.get("rate") is not None}
        q, _err = data.fetch_quotes(tuple(sorted(uni)))
        now = data.now_kst()
        fresh = len(ov) == 2 and all(str(o.get("time") or "")[:10] == day for o in ov.values())
        if fresh and len(q) >= 0.9 * len(uni):
            break
        why = f"지수 날짜 {[str(o.get('time'))[:16] for o in ov.values()]} · 시세 {len(q)}/{len(uni)}종목"
        print("다시 해 볼게요:", why, flush=True)
        time.sleep(40)
    else:
        raise SystemExit(f"오늘 시세가 모자라 만들지 않았어요 — {why}")
    frac = data.session_frac(now)
    ts = themes(mp, q, arrs, day, frac, LEAD_TV[kind], uni)
    if len(ts) < 20:
        raise SystemExit(f"테마가 {len(ts)}개뿐이라 만들지 않았어요")
    chg = [(x["price"] / (x.get("base") or x["prev"]) - 1) for x in q.values() if x.get("volume") and not x.get("suspect") and (x.get("base") or x.get("prev"))]
    os.makedirs(out, exist_ok=True)
    key = f"test-{kind}" if last else f"{day}-{kind}"
    clock = f"{now:%H:%M} 기준" if kind == "am" else "정규장 마감"
    wave_card.shoot(page(kind, day, clock, ov, ts, (sum(c > 0 for c in chg), sum(c < 0 for c in chg))), os.path.join(out, key + ".png"))
    hi, lo = split(ts)
    with open(os.path.join(out, key + ".json"), "w", encoding="utf-8") as f:
        json.dump({"day": day, "kind": kind, "made": f"{now:%Y-%m-%d %H:%M}", "v": CARD_VERSION, "index": {n: [o["last"], o["rate"]] for n, o in ov.items()},
                   "up": [[t["name"], round(t["chg"], 2), *t["top"]] for t in hi], "down": [[t["name"], round(t["chg"], 2), *t["low"]] for t in lo]}, f, ensure_ascii=False)
    print("만들었어요:", key, [t["name"] for t in hi], [t["name"] for t in lo])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
