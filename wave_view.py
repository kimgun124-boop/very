"""🌊 SECTOR WAVE 화면 그림(HTML·SVG). 홈 관심종목 보드와 '섹터 파도' 탭이 같은 그림을 써요. 계산은 sectorwave.py가 해요."""
from __future__ import annotations

import hashlib
import html

import sectorwave as sw

VIEW_VERSION = "2027-01-02-wv3"
esc = lambda s: html.escape(str(s if s is not None else ""))  # noqa: E731
WD = "월화수목금토일"


def _sg(v):
    return "fl" if v is None or v == 0 else "up" if v > 0 else "dn"


def _p(v, u="%", d=1):
    return "-" if v is None else f"{round(v, d) + 0.0:+.{d}f}{u}" if round(v, d) else f"{0:.{d}f}{u}"


def _n(v, u="", d=0):
    return "-" if v is None else f"{v:,.{d}f}{u}"


def _day(d, y=False):
    if not d:
        return "-"
    import datetime as dt
    x = dt.date.fromisoformat(str(d)[:10])
    return f"{x.year}.{x.month}.{x.day}({WD[x.weekday()]})" if y else f"{x.month}/{x.day}({WD[x.weekday()]})"


def badge(stage, small=False, pre="") -> str:
    a, b = sw.STAGES[stage]
    bg, bd, fg = sw.COLORS[stage]
    return f'<span class="wv-b{" s" if small else ""}" style="background:{bg};border-color:{bd};color:{fg}">{pre}{a + " " if a else ""}{b}</span>'


KEEP_TX = {4: "두 길이 3일 연속 꺼지고 조정이 오기 전까지는 ④에 머물러요.", 5: "약화가 확정되기 전까지는 오늘 조건이 모자라도 ⑤에 머물러요.", 6: "다시 퍼지거나 소멸이 확정되기 전까지는 ⑥에 머물러요."}
FLAGS = {"blow": ("시세 분출", "상승 속도가 평소보다 크게 빨라졌어요. 고점·매도 신호가 아니라 위험 표시예요."), "warn": ("단기 약화 경고", "약화 조건이 2개 이상이에요. 단계는 아직 그대로예요."),
         "conc": ("일부 주도주 집중", "평균은 높은데 오른 종목은 절반이 안 돼요. 몇 종목이 산업 평균을 끌어올렸어요."), "fade": ("소멸 후보", "소멸 조건이 쌓였어요. 아직 확정은 아니에요.")}


def flag_html(fl: dict) -> str:
    return "".join(f'<span class="wv-f {k}" title="{esc(FLAGS[k][1])}">{FLAGS[k][0]}</span>' for k in ("blow", "warn", "conc", "fade") if fl.get(k))


# ─────────────────────────── 숫자 묶음 → 화면 ───────────────────────────
def head(d: dict) -> dict:
    """관심종목 칸 머리에 붙일 것: g = 단계 배지(+시세 분출 등 표시, 누르면 섹터 파도로) · x, l = 산업 지표 한 줄."""
    m, pv = d["m"], d.get("pv")
    line = []
    if m:
        line = [f"산업 {m['n']}종목", f"20일 참여율 {_n(m['B20'], '%')}", "10일 신고가 " + ("판정 불가" if m["H10"] is None else f"{m['H10']}개")]
    x = f'<span class="wv-v">{esc(d["via"])}</span>' if d["via"] else ""
    if pv is not None and pv != d["stage"]:
        x += f'<span class="wv-pv">장중 예비 → {esc(sw.label(pv))}</span>'
    return {"g": badge(d["stage"]) + flag_html(d["fl"]), "x": x, "l": " · ".join(line), "t": d["trust"][1], "s": d["stage"]}


def life(d: dict) -> str:
    """①→⑥ 한 줄. 지금 단계는 진하게, 이번 주기에 지나온 단계는 점으로."""
    out = []
    for k in range(1, 7):
        bg, bd, fg = sw.COLORS[k]
        on = d["stage"] == k
        cls = "on" if on else "seen" if k in d["seen"] else ""
        st = f"background:{bg};border-color:{bd};color:{fg}" if on else ""
        out.append(f'<li class="{cls}" style="{st}"><b>{sw.STAGES[k][0]}</b><span>{["선행<i> 강세</i>", "집단<i> 강세</i>", "조정<i>·검증</i>", "확산", "정착", "약화"][k - 1]}</span></li>')
    return f'<ol class="wv-life">{"".join(out)}</ol>'


def _facts(d: dict) -> str:
    m, nm = d["m"] or {}, d["nm"]
    names = lambda cs, k=4: ", ".join(esc(nm.get(c, c)) for c in cs[:k]) + (f" 외 {len(cs) - k}개" if len(cs) > k else "") if cs else "없음"  # noqa: E731
    c = [("직전 단계", sw.label(d["prev"]) if d["prev"] is not None else "-"), ("이 단계 시작", _day(d["since"], True)), ("유지 기간", f"{d['days']}거래일" if d["since"] else "-"),
         ("이번 주기 발견" if d["on"] else "끝난 주기의 시작", _day(d["start"], True)), ("집단 강세", f"{d['n_ev']}회" + (f" · 최근 {_day(d['last_ev'])}" if d["last_ev"] else "")),
         ("최초 선행주", f"{esc(nm.get(d['lead'][0], d['lead'][0]))} · {_day(d['lead'][1])}" if d["lead"] else "기록 없음(집단 강세가 먼저)" if d["start"] else "-")]
    if d["stage"] in ("S", 6) and m.get("solo"):
        c.append(("아직 강한 종목", names(m["solo"])))
    elif d["stage"] in (0, 1):
        c.append(("지금 앞선 기업", names([x[0] for x in m.get("lead") or []])))
    c.append(("새로 신고가에 든 기업", "판정 불가" if m.get("NEW5") is None else names(m.get("new5") or [])))
    return '<dl class="wv-fx">' + "".join(f"<div><dt>{a}</dt><dd>{b}</dd></div>" for a, b in c) + "</dl>"


def _nums(d: dict) -> str:
    m = d["m"]
    if not m:
        return ""
    row = lambda t, k: (f"<tr><th>{t}</th><td class='{_sg(m['R' + k])}'>{_p(m['R' + k])}</td><td class='{_sg(m['MED' + k])}'>{_p(m['MED' + k])}</td>"  # noqa: E731
                        f"<td>{_n(m['B' + k], '%')}<small>{m['U' + k][0]}/{m['U' + k][1]}</small></td><td class='{_sg(m['RS' + k])}'>{_p(m['RS' + k], '%p')}</td></tr>")
    nh = "판정 불가(250일 이력 부족)" if m["H1"] is None else f"오늘 <b>{m['H1']}</b> · 5일 <b>{m['H5']}</b> · 10일 <b>{m['H10']}</b> · 20일 <b>{_n(m['H20'])}</b>개 <small>중복 없이, 판정 가능 {m['nh']}종목</small>"
    vr = "" if m["VR20"] is None else (f" · 지금까지 누적(평소 하루의 {m['VR20'] * 100:.0f}%)" if d["live"] else f" · 직전 20일 평균의 <b>{m['VR20']:.1f}배</b>")
    ev = d["ev1"]
    kv = f" · 첫 집단 강세일의 <b>{m['V1'] / ev['tv'] * 100:.0f}%</b>" if ev and ev.get("tv") and not d["live"] else ""
    sh = f" · 시장의 {m['VS']:.1f}%" if m.get("VS") is not None else ""
    tr = f"20일선 위 <b>{_n(m['A20'], '%')}</b> · 60일선 위 <b>{_n(m['A60'], '%')}</b> · 정배열 <b>{_n(m['AL'], '%')}</b> · 120일 돌파 <b>{_n(m['N120'])}</b>개"
    return (f'<table class="wv-t"><thead><tr><th></th><th>산업 평균</th><th>중앙값</th><th>상승 참여율</th><th>시장 대비</th></tr></thead><tbody>{row("당일", "1")}{row("5일", "5")}{row("20일", "20")}</tbody></table>'
            f'<dl class="wv-l"><div><dt>250일 신고가</dt><dd>{nh}</dd></div><div><dt>추세</dt><dd>{tr}</dd></div>'
            f'<div><dt>추정 거래대금</dt><dd><b>{_won(m["V1"])}</b>{vr}{kv}{sh}</dd></div></dl>')


def _won(v):
    return "-" if v is None else f"{v / 1e4:,.2f}조" if v >= 1e4 else f"{v:,.0f}억"


def _group(g: dict) -> str:
    rows = "".join(f'<li class="{"y" if r[2] else "n" if r[2] is False else "q"}"><i></i><span>{esc(r[0])}</span><b>{esc(r[1])}</b></li>' for r in g["rows"])
    return f'<div class="wv-g"><h6>{esc(g["t"])}<small>{esc(g["note"])}</small></h6><ul>{rows}</ul></div>' if rows else ""


def _evid(d: dict) -> str:
    e, nm, m = d["ex"], d["nm"], d["m"]
    if not e or not m:
        return ""
    now = "".join(_group(g) for g in e["now"])
    if d["stage"] in (0, 1):
        ls = m.get("lead") or []
        now = '<div class="wv-g"><h6>먼저 오른 기업<small>신고가로 먼저 · 가격으로 먼저</small></h6>' + ("<ul>" + "".join(f'<li class="y"><i></i><span>{esc(nm.get(x[0], x[0]))}</span><b>{esc(x[2])}</b></li>' for x in ls[:5]) + "</ul>"
               if ls else '<p class="wv-no">오늘은 조건에 맞는 기업이 없어요.</p>') + "</div>"
    if e.get("watch"):
        now += '<div class="wv-g"><h6>지켜볼 값</h6><ul>' + "".join(f'<li class="w{"양주위".index(x[2][0]) if x[2] else 3}"><i></i><span>{esc(x[0])}</span><b>{esc(x[1])}{" · " + x[2] if x[2] else ""}</b></li>' for x in e["watch"]) + "</ul></div>"
    to, gs = e["next"]
    nxt = ""
    if to is not None:
        left = [sum(1 for r in g["rows"] if r[2] is not True) for g in gs]
        if to == 4:                                          # 두 길 중 하나만 되면 돼요 → 더 가까운 길 기준
            miss, mt = min(left), "가까운 길에서 "
        elif to == 5:                                        # 추가 조건은 하나만 되면 돼요
            miss, mt = left[0] + (0 if any(r[2] is True for r in gs[1]["rows"]) else 1), ""
        else:
            miss, mt = sum(left), ""
        sp = f'<p class="wv-sp">{esc(e["sp"])}</p>' if e.get("sp") and to == 4 else ""
        nxt = f'<section><h5>다음 단계 {badge(to, True)}<small>{"오늘 숫자는 다 채웠어요" if not miss else f"{mt}{miss}개 남았어요"}</small></h5>{sp}{"".join(_group(g) for g in gs)}</section>'
    rk, rg = e["risk"]
    hit = sum(1 for g in rg for r in g["rows"] if r[2] is True)
    if rk and not nxt:                                        # 다음 단계가 없는 ⑤: 내려가는 조건을 바로 보여 줘요
        nxt = f'<section><h5>이러면 {badge(6, True)}<small>지금 걸린 조건 {hit}개</small></h5>{"".join(_group(g) for g in rg)}</section>'
        rk = None
    risk = f'<details class="wv-more"><summary>이러면 내려가요: {esc(rk)}<small>지금 걸린 조건 {hit}개</small></summary><div class="wv-two">{"".join(_group(g) for g in rg)}</div></details>' if rk else ""
    return f'<div class="wv-two"><section><h5>지금 단계 {badge(d["stage"], True)}<small>오늘 숫자로 본 조건</small></h5>{f'<p class="wv-sp">{KEEP_TX[d["stage"]]}</p>' if d["stage"] in KEEP_TX else ""}{now}</section>{nxt}</div>{risk}'


def top_html(d: dict) -> str:
    """상세 윗부분(1분마다 바뀌는 숫자)."""
    m = d["m"]
    tr = d["trust"][1]
    src = "확인된 분류" if d["ok"] else "잠정 분류"
    asof = f'{_day(d["asof"], True)} {d["status"]}'
    why = f'<p class="wv-why"><b>{_day(d["why"]["d"])}</b> {esc(sw.label(d["why"]["a"]))} → {esc(sw.label(d["why"]["b"]))}<span>{esc(d["why"]["why"])}</span></p>' if d["why"] else ""
    pv = f'<p class="wv-pvl">장중 시세로 지금 마감하면 <b>{esc(sw.label(d["pv"]))}</b> — 종가로 확정되기 전의 예비 판정이에요.</p>' if d.get("pv") is not None and d["pv"] != d["stage"] else ""
    n = f'{m["n"]}종목' if m else f'{d["n_all"]}종목'
    return (f'<div class="wv-hd"><span class="n">{esc(d["name"])}</span>{badge(d["stage"])}{f"""<span class="wv-v">{esc(d["via"])}</span>""" if d["via"] else ""}{flag_html(d["fl"])}'
            f'<span class="as">{esc(asof)}</span></div><p class="wv-ask">{esc(sw.ASK[d["stage"]])} <small>산업 {n} 기준 · {src}{" · " + tr if tr else ""}{" · " + esc(d["note"]) if d["note"] else ""}</small></p>'
            f'{life(d)}{why}{pv}{_facts(d)}{_nums(d)}{_evid(d)}')


# ─────────────────────────── 차트 ───────────────────────────
CH = [("지수", 1, "산업 지수(같은 비중)", "{:,.0f}"), ("참여율", 4, "20일 상승 참여율", "{:.0f}%"), ("신고가", 5, "10일 신고가 기업 수", "{:.0f}개"), ("거래대금", 6, "추정 거래대금", "won"), ("상대강도", 7, "시장 대비 20일", "{:+.1f}%p")]


def _chart(ix: list, col: int, title: str, fmt: str) -> str:
    W, H = 600, 150
    xs = [(i, r[col]) for i, r in enumerate(ix) if r[col] is not None]
    if len(xs) < 2:
        return f'<div class="wv-c"><p class="wv-no">{title}: 아직 그릴 만큼 쌓이지 않았어요.</p></div>'
    f = (lambda v: _won(v)) if fmt == "won" else fmt.format
    if col == 1:                                             # 지수는 보이는 첫날을 100으로
        k = 100 / xs[0][1]
        xs = [(i, v * k) for i, v in xs]
    vs = [v for _, v in xs]
    lo, hi = min(vs), max(vs)
    if col in (4, 5, 6):
        lo = 0
    if col == 7:
        lo, hi = min(lo, 0), max(hi, 0)
    rg, n = (hi - lo) or 1, max(1, len(ix) - 1)
    X, Y = (lambda i: i / n * W), (lambda v: 8 + (H - 16) * (1 - (v - lo) / rg))
    if col in (5, 6):
        w = max(1.0, W / (n + 1) * .7)
        body = "".join(f'<rect x="{max(0, X(i) - w / 2):.1f}" y="{Y(v):.1f}" width="{w:.1f}" height="{max(0, H - 8 - Y(v)):.1f}" fill="#3F4B5A" opacity=".62"/>' for i, v in xs if v)
    else:
        z = f'<line x1="0" x2="{W}" y1="{Y(0):.1f}" y2="{Y(0):.1f}" stroke="#8A93A1" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>' if col == 7 else ""
        body = z + f'<polyline points="{" ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in xs)}" fill="none" stroke="#1C2430" stroke-width="2" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>'
    mid = ix[len(ix) // 2][0]
    return (f'<div class="wv-c"><div class="wv-ct"><span>{title}</span><b>{f(vs[-1])}</b><small>{_day(ix[-1][0])} · 이 기간 {f(min(vs))} ~ {f(max(vs))}</small></div>'
            f'<svg viewBox="0 0 {W} {H}" preserveAspectRatio="none" role="img" aria-label="{title}">{body}</svg>'
            f'<div class="wv-cx"><span>{_day(ix[0][0])}</span><span>{_day(mid)}</span><span>{_day(ix[-1][0])}</span></div></div>')


def _bands(ix: list) -> str:
    """날짜별 단계를 차트 바탕색으로(다섯 차트가 같이 써요)."""
    n, a, b, i = max(1, len(ix) - 1), [], [], 0
    while i < len(ix):
        j = i
        while j + 1 < len(ix) and ix[j + 1][8] == ix[i][8]:
            j += 1
        s = ix[i][8]
        x0, x1 = max(0, i - .5) / n * 100, min(n, j + .5) / n * 100
        c = ("#FAFBFC", "transparent") if s in (None, 0) else sw.COLORS[s][:2]
        a.append(f"{c[0]} {x0:.1f}% {x1:.1f}%")
        b.append(f"{c[1]} {x0:.1f}% {x1:.1f}%")
        i = j + 1
    return f"linear-gradient(90deg,{','.join(b)}) bottom/100% 4px no-repeat,linear-gradient(90deg,{','.join(a)})"


def chart_html(d: dict) -> str:
    """상세 아랫부분(하루에 한 번 바뀌는 것): 변화 차트 · 지난 기록 · 분석 종목."""
    uid, ix, nm = d["uid"], d["ix"], d["nm"]
    tabs = "".join(f'<input type="radio" name="wvr{uid}" id="wvr{uid}{i}"{" checked" if i == 0 else ""}><label for="wvr{uid}{i}">{t[0]}</label>' for i, t in enumerate(CH))
    used = [s for s in (1, 2, 3, 4, 5, 6, "S", "X") if any(r[8] == s for r in ix)]
    leg = "".join(f'<span><i style="background:{sw.COLORS[s][0]};border-color:{sw.COLORS[s][1]}"></i>{sw.label(s)}</span>' for s in used)
    out = f'<div class="wv-ch"><h5>산업 변화<small>바탕색은 그날의 단계 · 최근 {len(ix)}거래일</small></h5>{tabs}<div class="wv-cs" style="--bands:{_bands(ix)}">{"".join(_chart(ix, *t[1:]) for t in CH)}</div><div class="wv-lg">{leg}</div></div>' if len(ix) > 1 else ""
    hs = d["hist"][::-1][:12]
    if hs:
        out += ('<details class="wv-more"><summary>단계가 바뀐 날<small>최근 ' + f'{len(hs)}번</small></summary><ul class="wv-h">' + "".join(
            f'<li><b>{_day(h["d"], True)}</b>{badge(h["a"], True)}<em>→</em>{badge(h["b"], True)}<span>{esc(h["why"])}</span></li>' for h in hs) + "</ul></details>")
    cy = d["cycles"][::-1]
    if cy:
        out += ('<details class="wv-more"><summary>지난 주기<small>' + f'{len(cy)}개</small></summary><ul class="wv-h">' + "".join(
            f'<li><b>{_day(c["start"], True)} ~ {_day(c["end"])}</b>{badge(c["max"], True, "최고 ")}<span>최고 수익률 {c["top"]:+.1f}% · 집단 강세 {c["n_ev"]}회{" · 재확산 " + str(c["re"]) + "회" if c["re"] else ""} · {esc(c["how"])}로 끝남'
            f'{" · 첫 선행주 " + esc(nm.get(c["lead"], c["lead"])) if c["lead"] else ""}</span></li>' for c in cy) + "</ul></details>")
    out += f'<details class="wv-more"><summary>분석에 쓰는 종목<small>{len(d["codes"])}개 · {esc(d["src"])}</small></summary><p class="wv-nm">{", ".join(esc(nm.get(c, c)) for c in d["codes"])}</p></details>'
    return out


# ─────────────────────────── 탭: 생애주기 지도 · 산업 목록 ───────────────────────────
def map_svg(cnt: dict) -> str:
    """주도 섹터 생애주기 도식(가이드 그림 그대로의 흐름). 상자 안 숫자 = 지금 그 단계에 있는 산업 수."""
    box = lambda k, x, y, w, t, sub, bw=1.6, key=None: (  # noqa: E731
        f'<a href="#wvs-{key or k}" data-go="{key or k}"><rect x="{x}" y="{y}" width="{w}" height="62" rx="14" fill="{sw.COLORS[k][0]}" stroke="{sw.COLORS[k][1]}" stroke-width="{bw}"/>'
        f'<text x="{x + 16}" y="{y + 27}" class="t">{t}</text><text x="{x + 16}" y="{y + 47}" class="u">{sub}</text>'
        f'<text x="{x + w - 16}" y="{y + 39}" text-anchor="end" class="c" fill="{sw.COLORS[k][2]}">{cnt.get(key or k, 0)}</text></a>')
    L = lambda p, dash=False: f'<path d="{p}" fill="none" stroke="#7B8794" stroke-width="1.5"{" stroke-dasharray=" + chr(34) + "5 4" + chr(34) if dash else ""} marker-end="url(#wvar)"/>'  # noqa: E731
    return ('<svg class="wv-map" viewBox="0 0 640 590" role="img" aria-label="주도 섹터 생애주기"><defs><marker id="wvar" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
            '<path d="M1 1 L9 5 L1 9" fill="none" stroke="#7B8794" stroke-width="1.6"/></marker></defs>'
            + L("M220 72 V98") + L("M220 162 V188") + L("M220 252 V286") + L("M220 350 V394") + L("M220 458 V502")
            + L("M84 131 H46 V310 H82") + L("M300 288 V254", True) + L("M84 540 H22 V330 H82", True)
            + L("M358 426 H420") + L("M520 458 V534 H360") + '<path d="M356 220 H388 M356 318 H388 M388 131 V520 M356 520 H388" fill="none" stroke="#7B8794" stroke-width="1.5"/>'
            + L("M388 131 H420") + L("M388 235 H420")
            + '<text x="40" y="220" class="k" text-anchor="middle" transform="rotate(-90 40 220)">직행</text><text x="16" y="436" class="k" text-anchor="middle" transform="rotate(-90 16 436)">재확산</text><text x="308" y="275" class="k">재조정</text>'
            + box(1, 84, 10, 272, "① 선행 강세", "일부 종목의 강세 · 초기 신고가") + box(2, 84, 100, 272, "② 집단 강세 출현", "선행주 밖에서 동반 상승") + box(3, 84, 190, 272, "③ 조정 및 검증", "가격 방어 · 종목 차별화")
            + box(4, 84, 288, 272, "④ 주도력 확산", "가격 강세 · 후속 신고가 증가", 2.4) + box(5, 84, 396, 272, "⑤ 주도 섹터 정착", "산업 전반의 상대강도 지속", 3) + box(6, 84, 504, 272, "⑥ 주도력 약화", "상승 참여 · 신규 돌파 감소")
            + box("S", 422, 100, 206, "개별 강세 지속", "소수 기업만 유지") + box("X", 422, 204, 206, "산업 강세 소멸", "집단 동력 상실") + box("B", 422, 396, 206, "시세 분출", "상승 가속(선택)", 1.6, "B")
            + "</svg>")


def board_html(items: list[dict]) -> str:
    """단계별 산업 목록. 누르면 상세."""
    cnt: dict = {}
    for d in items:
        cnt[d["stage"]] = cnt.get(d["stage"], 0) + 1
        cnt["B"] = cnt.get("B", 0) + bool(d["fl"].get("blow"))
    out = []
    for s in (1, 2, 3, 4, 5, 6, "S", "X", 0):
        xs = sorted((d for d in items if d["stage"] == s), key=lambda d: (-(d["m"] or {}).get("RS20", 0) if (d["m"] or {}).get("RS20") is not None else 1e9))
        if not xs:
            continue
        rows = "".join(
            f'<button class="wv-i" data-wv="{esc(d["name"])}"><span class="n">{esc(d["name"])}{flag_html(d["fl"])}</span><span class="{_sg((d["m"] or {}).get("R1"))}">{_p((d["m"] or {}).get("R1"))}</span>'
            f'<span class="{_sg((d["m"] or {}).get("R20"))}">{_p((d["m"] or {}).get("R20"))}</span><span class="{_sg((d["m"] or {}).get("RS20"))}">{_p((d["m"] or {}).get("RS20"), "%p")}</span>'
            f'<span>{_n((d["m"] or {}).get("B20"), "%")}</span><span>{"-" if (d["m"] or {}).get("H10") is None else d["m"]["H10"]}</span><span>{d["days"] if d["since"] else "-"}일</span></button>' for d in xs)
        bg, bd, _fg = sw.COLORS[s]
        out.append(f'<div class="wv-s" id="wvs-{s}" style="--bg:{bg};--bd:{bd}"><div class="h">{badge(s)}<span>{len(xs)}개 산업</span><small>{esc(sw.ASK[s])}</small></div>'
                   f'<div class="wv-i hd"><span class="n">산업</span><span>당일</span><span>20일</span><span>시장 대비</span><span>참여율</span><span>신고가</span><span>유지</span></div>{rows}</div>')
    return f'<div class="wv-top"><div class="wv-mp">{map_svg(cnt)}</div><div class="wv-ls">{"".join(out)}</div></div>'


CSS = r"""
.wv,.wv *{box-sizing:border-box}
.wv{--k:var(--ink,#1C2430);--sb:var(--sub,#5F6876);--ln:var(--line,#E6E9EE);--up:#D6333B;--dn:#1F66C9;color:var(--k);font-size:15px;line-height:1.5;font-variant-numeric:tabular-nums;letter-spacing:-.01em;word-break:keep-all;overflow-wrap:anywhere;
  font-family:'SUIT Variable','Pretendard Variable',Pretendard,'Apple SD Gothic Neo','Malgun Gothic',sans-serif}
.wv .up{color:var(--up)}.wv .dn{color:var(--dn)}.wv .fl{color:var(--sb)}
.wv-b{display:inline-flex;align-items:center;gap:.2rem;border:1.5px solid;border-radius:8px;padding:.08rem .5rem;font-size:.84rem;font-weight:800;white-space:nowrap;line-height:1.45}
.wv-b.s{font-size:.78rem;padding:0 .4rem;border-width:1px;border-radius:6px}
.wv-v{font-size:.78rem;font-weight:700;color:#1F4F8F;white-space:nowrap}
.wv-f{font-size:.74rem;font-weight:800;border-radius:6px;padding:.05rem .4rem;white-space:nowrap;background:#FFE1DC;color:#A33A28}
.wv-f.warn{background:#EEE6F7;color:#5E3F8C}.wv-f.conc{background:#FFEBC2;color:#7A5200}.wv-f.fade{background:#ECEEF2;color:#4B5563}
.wv-pv{font-size:.76rem;font-weight:700;color:var(--sb,#5F6876);border:1px dashed #AAB4C0;border-radius:6px;padding:.02rem .4rem;white-space:nowrap}
.wv-hd{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap}
.wv-hd .n{font-size:1.45rem;font-weight:800;letter-spacing:-.025em}
.wv-hd .as{margin-left:auto;font-size:.84rem;color:var(--sb)}
.wv-ask{margin:.3rem 0 .7rem;font-size:.95rem}.wv-ask small{color:var(--sb);font-size:.84rem;margin-left:.3rem}
.wv-life{list-style:none;display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:.3rem;margin:0 0 .6rem;padding:0}
.wv-life li{border:1.5px solid var(--ln);border-radius:10px;padding:.35rem .2rem;text-align:center;color:#98A1AF;background:#fff;min-width:0;margin:0}
.wv-life li b{display:block;font-size:1rem;line-height:1.2}.wv-life li span{display:block;font-size:.76rem;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wv-life i{font-style:normal}.wv-life li.seen{color:#3F4B5A;background:#F3F5F8}.wv-life li.on{border-width:2px}
.wv-why{margin:0 0 .7rem;padding:.55rem .75rem;border-radius:10px;background:#F5F7FA;font-size:.9rem}.wv-why b{font-weight:800}.wv-why span{display:block;color:var(--sb);font-size:.86rem}
.wv-pvl{margin:-.3rem 0 .7rem;font-size:.86rem;color:var(--sb)}.wv-pvl b{color:var(--k)}
.wv-fx{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 1.1rem;margin:0 0 .8rem}
.wv-fx div{display:flex;justify-content:space-between;gap:.7rem;padding:.32rem 0;border-bottom:1px solid var(--ln);min-width:0}
.wv-fx dt{color:var(--sb);font-size:.86rem;white-space:nowrap}.wv-fx dd{margin:0;font-weight:700;font-size:.9rem;text-align:right;overflow-wrap:anywhere}
.wv-t{width:100%;border-collapse:collapse;margin:0 0 .5rem;font-size:.92rem}
.wv-t th,.wv-t td{padding:.34rem .3rem;text-align:right;border:0;border-bottom:1px solid var(--ln)}.wv-t thead th{font-size:.8rem;color:var(--sb);font-weight:600}
.wv-t tbody th{text-align:left;font-weight:700;color:var(--k)}.wv-t td{font-weight:800}.wv-t td small{font-weight:600;color:var(--sb);margin-left:.25rem;font-size:.78rem}
.wv-l{margin:0 0 .9rem;font-size:.88rem}.wv-l div{display:flex;gap:.7rem;padding:.16rem 0}.wv-l dt{color:var(--sb);flex:0 0 6.2rem}.wv-l dd{margin:0;min-width:0}.wv-l small{color:var(--sb)}
.wv h5{margin:0 0 .45rem;font-size:1rem;font-weight:800;display:flex;align-items:center;gap:.4rem;flex-wrap:wrap;padding:0;color:var(--k)}.wv h5 small{margin-left:.3rem;font-weight:600;color:var(--sb);font-size:.8rem}
.wv-two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.4rem 1.4rem}
.wv-g{margin:0 0 .6rem;min-width:0}.wv h6{margin:0 0 .15rem;padding:0;font-size:.88rem;font-weight:800;color:var(--k)}.wv h6 small{font-weight:600;color:var(--sb);margin-left:.35rem;font-size:.78rem}
.wv-g ul,.wv-h{list-style:none;margin:0;padding:0}
.wv-g li{display:flex;align-items:baseline;gap:.45rem;padding:.24rem 0;border-bottom:1px solid var(--ln);font-size:.88rem;margin:0}.wv-g li span{flex:1;min-width:0}.wv-g li b{font-weight:800;text-align:right}
.wv-g li i{flex:none;width:1.05rem;font-style:normal;font-weight:800;text-align:center}
.wv-g li.y i::before{content:"✓";color:#1E8A4C}.wv-g li.n i::before{content:"–";color:#A0A8B4}.wv-g li.q i::before{content:"?";color:#A0A8B4}
.wv-g li.n b,.wv-g li.q b{color:var(--sb)}
.wv-g li.w0 i::before{content:"●";color:#1E8A4C}.wv-g li.w1 i::before{content:"●";color:#D49A18}.wv-g li.w2 i::before{content:"●";color:#D36653}.wv-g li.w3 i::before{content:"?";color:#A0A8B4}
.wv-sp,.wv-no{margin:0 0 .35rem;font-size:.84rem;color:var(--sb)}
.wv-more{border:0;border-top:1px solid var(--ln);margin:0;padding:0}.wv-more summary{cursor:pointer;padding:.6rem 0;font-weight:700;font-size:.92rem;list-style-position:inside}.wv-more summary small{color:var(--sb);font-weight:600;margin-left:.4rem;font-size:.82rem}
.wv-h li{display:flex;align-items:center;gap:.4rem;flex-wrap:wrap;padding:.38rem 0;border-bottom:1px solid var(--ln);font-size:.86rem;margin:0}.wv-h b{font-weight:800}.wv-h em{font-style:normal;color:var(--sb)}.wv-h span:last-child{flex-basis:100%;color:var(--sb)}.wv-h .wv-b{flex-basis:auto}
.wv-nm{margin:0 0 .6rem;font-size:.88rem;color:var(--sb);line-height:1.7}
.wv-ch{margin:.5rem 0 .6rem}.wv-ch input{position:absolute;opacity:0;pointer-events:none}
.wv-ch label{display:inline-block;padding:.2rem .65rem;margin:0 .25rem .5rem 0;border-radius:8px;background:#F1F3F7;color:var(--sb);font-size:.84rem;font-weight:700;cursor:pointer}
.wv-ch input:checked+label{background:var(--k);color:#fff}.wv-ch input:focus-visible+label{outline:2px solid #5389CB;outline-offset:2px}
.wv-c{display:none}.wv-ch input:nth-of-type(1):checked~.wv-cs .wv-c:nth-child(1),.wv-ch input:nth-of-type(2):checked~.wv-cs .wv-c:nth-child(2),.wv-ch input:nth-of-type(3):checked~.wv-cs .wv-c:nth-child(3),
.wv-ch input:nth-of-type(4):checked~.wv-cs .wv-c:nth-child(4),.wv-ch input:nth-of-type(5):checked~.wv-cs .wv-c:nth-child(5){display:block}
.wv-c svg{display:block;width:100%;height:150px;border-radius:8px;background:var(--bands,#FAFBFC)}
.wv-ct{display:flex;align-items:baseline;gap:.5rem;font-size:.86rem;color:var(--sb);margin-bottom:.25rem;flex-wrap:wrap}.wv-ct b{color:var(--k);font-size:1.05rem}
.wv-cx{display:flex;justify-content:space-between;font-size:.76rem;color:var(--sb);margin-top:.2rem}
.wv-lg{display:flex;flex-wrap:wrap;gap:.2rem .8rem;font-size:.78rem;color:var(--sb);margin-top:.35rem}.wv-lg i{display:inline-block;width:12px;height:12px;border:1px solid;border-radius:3px;margin-right:.3rem;vertical-align:-1px}
/* 탭 */
.wv-top{display:grid;grid-template-columns:minmax(300px,38%) minmax(0,1fr);gap:1.4rem;align-items:start}
.wv-mp{position:sticky;top:.5rem}.wv-map{display:block;width:100%;height:auto}.wv-map a{cursor:pointer}.wv-map .t{font-size:19px;font-weight:800;fill:#1C2430}.wv-map .u{font-size:13.5px;fill:#4B5563}.wv-map .c{font-size:28px;font-weight:800}.wv-map .k{font-size:13px;fill:#4B5563}
.wv-map a:hover rect{filter:brightness(.97)}
.wv-s{border:1.5px solid var(--bd);border-radius:14px;padding:.15rem .6rem .4rem;margin:0 0 .8rem;background:#fff;scroll-margin-top:.6rem}
.wv-s .h{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap;padding:.5rem .1rem .3rem}.wv-s .h>span:nth-child(2){font-weight:800;font-size:.9rem}.wv-s .h small{color:var(--sb);font-size:.84rem}
.wv button.wv-i{scroll-margin-top:.8rem;font:inherit;color:inherit;background:none;border:0;cursor:pointer;width:100%}
.wv-i{display:grid;grid-template-columns:minmax(0,1fr) 4.1rem 4.3rem 4.9rem 3.6rem 3rem 3rem;gap:.3rem;align-items:center;padding:.42rem .35rem;text-align:right;border-radius:8px;font-size:.92rem;font-weight:700}
.wv-i .n{text-align:left;font-weight:800;display:flex;align-items:center;gap:.3rem;flex-wrap:wrap;min-width:0}
.wv-i.hd{font-size:.78rem;color:var(--sb);font-weight:600;padding:.1rem .35rem}.wv-i.hd .n{font-weight:600}
.wv button.wv-i:hover{background:var(--bg)}.wv button.wv-i.on{background:var(--bg);box-shadow:inset 3px 0 0 var(--bd)}.wv button.wv-i:focus-visible{outline:2px solid #5389CB}
.wv-slot{border:1.5px solid var(--ln);border-radius:14px;padding:1rem 1.1rem;background:#fff;margin:.2rem 0 .8rem}
.wv .wv-x{float:right;border:0;background:#F1F3F7;border-radius:8px;padding:.25rem .7rem;font:inherit;font-size:.86rem;font-weight:700;color:var(--sb);cursor:pointer;margin-left:.6rem}
.wv-q{font-size:.9rem;width:100%;border-collapse:collapse;margin:.2rem 0 .9rem}.wv-q th,.wv-q td{padding:.36rem .4rem;border:0;border-bottom:1px solid var(--ln);text-align:right}.wv-q th:first-child,.wv-q td:first-child{text-align:left;white-space:nowrap}.wv-q thead th{color:var(--sb);font-size:.8rem;font-weight:600}
.wv-q .y{color:#1E8A4C;font-weight:800}.wv-q .n{color:var(--sb)}.wv-sc{overflow-x:auto;-webkit-overflow-scrolling:touch}.wv-sc th,.wv-sc td{white-space:nowrap}
.wv-asof{font-size:.92rem;color:var(--sb);margin:0 0 .9rem}
.wv-tx{font-size:.92rem;line-height:1.65;margin:0 0 .8rem;max-width:72ch}
@media(max-width:860px){.wv-top{grid-template-columns:minmax(0,1fr)}.wv-mp{position:static;max-width:430px;margin:0 auto}}
@container (max-width:620px){.wv-two,.wv-fx{grid-template-columns:minmax(0,1fr)}.wv-life i{display:none}.wv-life li span{font-size:.8rem}.wv-l dt{flex-basis:5.4rem}.wv-hd .as{margin-left:0;flex-basis:100%}}
@media(max-width:560px){.wv-map .u{display:none}.wv-map .t{font-size:23px;transform:translateY(11px)}.wv-map .c{font-size:31px}.wv-map .k{font-size:20px}
 .wv-two,.wv-fx{grid-template-columns:minmax(0,1fr)}.wv-life{gap:.2rem}.wv-life i{display:none}.wv-life li span{font-size:.8rem}.wv-t{font-size:.86rem}.wv-t td small{display:block;margin:0}
 .wv-i{grid-template-columns:minmax(0,1fr) 3.7rem 3.9rem 4.5rem;font-size:.9rem}.wv-i>span:nth-child(5),.wv-i>span:nth-child(6),.wv-i>span:nth-child(7){display:none}.wv-l dt{flex-basis:5.4rem}.wv-slot{padding:.8rem .75rem}.wv-hd .as{margin-left:0;flex-basis:100%}}
"""


# ─────────────────────────── 검증 표 ───────────────────────────
def check_html(c: dict) -> str:
    """가이드 수치 대조 · 과거 사례 · 전환 비율 · 단계에 처음 들어간 뒤 성과(사실 그대로)."""
    def cell(g, v, tol=None):
        if g is None:
            return f'<td>{"-" if v is None else f"{v:g}"}</td>'
        if v is None:
            return f'<td class="n">가이드 {g:g} · 판정 불가</td>'
        return f'<td class="{"y" if abs(g - v) <= (tol or 0) else ""}">{v:g}<small class="n"> / {g:g}</small></td>'

    def tbl(title, sub, heads, body):
        return f'<h5>{title}<small>{sub}</small></h5><div class="wv-sc"><table class="wv-q"><thead><tr>{"".join(f"<th>{h}</th>" for h in heads)}</tr></thead><tbody>{body}</tbody></table></div>'
    gd = "".join(f'<tr><td>{esc(g["ind"])} {_day(g["d"], True)}</td>{cell(g["g"][0], g["v"][0], .06)}<td class="{"y" if (g["g"][1], g["g"][2]) == (g["v"][1], g["v"][2]) else ""}">{g["v"][1]}/{g["v"][2]}<small class="n"> / {g["g"][1] if g["g"][1] is not None else "-"}/{g["g"][2]}</small></td>'
                 f'{cell(g["g"][3], g["v"][3])}{cell(g["g"][4], g["v"][4])}<td>{sw.label(g["stage"])}{" · 시세 분출" if g["blow"] else ""}</td></tr>' for g in c["guide"])
    mark = lambda s: {"S": "개별 강세", "X": "소멸", 0: "⓪"}.get(s) or sw.label(s).split()[0]  # noqa: E731
    cs = "".join(f'<tr><td>{esc(x["g"])}<br><small class="n">{_day(x["d"], True)} ~ {_day(x["to"], True)}</small></td>{cell(x["gv"], x["v"], .06)}<td>{_p(x["med"])}</td><td>{x["up"][0]}/{x["up"][1]}</td><td>{esc(x["mine"] or "-")}<small class="n"> / {esc(x["txt"])}</small></td><td>{" → ".join(mark(s) for s in x["path"])}</td></tr>' for x in c["cases"])
    r = c["rate"]
    names = [("1→2", "① → ② 집단 강세까지"), ("2→3(바로)", "② 다음이 ③ 조정"), ("2→4(바로)", "② 다음이 바로 ④ 확산"), ("3→4", "③ → ④ 확산까지"), ("4→5", "④ → ⑤ 정착까지"), ("4 실패", "④ 뒤 ⑤에 못 가고 끝남"), ("5→6", "⑤ → ⑥ 약화까지"), ("6→4(재확산)", "⑥ 뒤 재확산")]
    rt = "".join(f"<tr><td>{t}</td><td>{r[k][0]:,} / {r[k][1]:,}</td><td>{r[k][0] / r[k][1] * 100:.0f}%</td></tr>" for k, t in names if r.get(k) and r[k][1])
    a = c["any"]
    st = f'<tr><td>아무 날이나 샀을 때</td><td>-</td><td>기준</td><td>-</td><td>{_p(a["20"]["avg"])}</td><td>{_p(a["20"]["ex"], "%p")}</td><td>{_n(a["20"]["win"], "%")}</td><td>기준</td><td>기준</td><td>-</td><td>-</td></tr>'
    for k, t in (("1", "① 선행 강세"), ("2", "② 집단 강세 출현"), ("3", "③ 조정 및 검증"), ("4", "④ 주도력 확산"), ("5", "⑤ 주도 섹터 정착"), ("6", "⑥ 주도력 약화"), ("S", "개별 강세 지속")):
        x = c["stage"][k]
        v = x["20"]
        st += (f'<tr><td>{t}</td><td>{x["n"]:,}</td><td class="{_sg(round(v["z"], 1))}">{_p(v["z"], "%p")}</td><td>{v["t"]:+.1f}</td><td>{_p(v["avg"])}</td><td>{_p(v["ex"], "%p")}</td><td>{_n(v["win"], "%")}</td>'
               f'<td class="{_sg(round(x["20o"]["z"], 1))}">{_p(x["20o"]["z"], "%p")}</td><td class="{_sg(round(x["60"]["z"], 1))}">{_p(x["60"]["z"], "%p")}</td><td>{_p(x.get("mae"))}</td><td>{_p(x.get("mfe"))}</td></tr>')
    ys = [y for y in c["year"] if len(c["year"][y]) and y > c["from"][:4]]
    yr = "".join(f'<tr><td>{sw.label(int(s))}</td>' + "".join((lambda v: f'<td class="{_sg(v[0])}">{_p(v[0])}<small class="n"> {v[1]}번</small></td>' if v else "<td>-</td>")(c["year"][y].get(s)) for y in ys) + "</tr>" for s in "23456")
    five, b = c["stage"]["5"]["20"], c["blow"]
    ups = sum(c["year"][y].get("5", [0])[0] > 0 for y in ys)
    big = [t for k, t in (("1", "①"), ("2", "②"), ("3", "③"), ("4", "④"), ("5", "⑤"), ("6", "⑥")) if c["stage"][k]["20"]["z"] > 0 and (c["stage"][k]["20"]["t"] or 0) >= 2]
    return (tbl("가이드 수치와 대조", "계산값 / 가이드 값 · 초록은 일치", ("산업 · 날짜", "산업 평균(%)", "상승 종목", "당일 신고가", "10일 신고가", "그날의 단계"), gd)
            + '<p class="wv-tx">증권 21종목은 평균, 상승 종목 수, 신고가 수가 모두 같아요. 보안은 신고가 수가 모두 같고, 평균과 상승 종목 수는 조금 달라요. 가이드의 28개 명단을 아직 못 받아서 29개 명단으로 계산했기 때문으로 보여요.</p>'
            + tbl("가이드에 나온 과거 사례", "계산값 / 가이드 값 · 시작일 종가에 같은 비중으로 산 셈", ("사례 · 기간", "산업 평균(%)", "가운데 값", "오른 종목", "가이드가 적은 일", "그동안 지나간 단계"), cs)
            + '<p class="wv-tx">명단이 확인된 증권은 똑같이 나와요. 나머지는 이 앱의 잠정 명단으로 계산해서 숫자가 달라요. 오르고 내린 방향, 전력기기와 로봇이 다시 급등한 날은 가이드와 같아요. 다만 <b>의료기기는 재현되지 않았어요</b>(이 앱 명단 24종목의 평균이 훨씬 작고, 가운데 값은 마이너스예요). 가이드 명단을 받아야 까닭을 확인할 수 있어요. 가이드가 기간을 적지 않은 사례는 20거래일이나 10거래일로 맞춰 봤어요.</p>'
            + tbl("단계가 이어진 비율", f'{c["from"]} ~ {c["to"]} · {c["n_ind"]}개 산업 · 결과가 나온 것만', ("흐름", "횟수", "비율"), rt)
            + tbl("단계에 처음 들어간 날 샀다면, 20거래일 뒤", "같은 비중으로 산 셈 · 시장 = 코스피·코스닥 전 종목 평균 · 평소 대비 = 같은 산업을 아무 날 산 경우보다 더 오른 만큼",
                  ("단계", "횟수", "평소 대비", "t값", "수익률", "시장 대비", "시장을 이긴 비율", "평소 대비(다음 날 시가)", "평소 대비(60일)", "20일 중 최저", "20일 중 최고"), st)
            + f'<p class="wv-tx"><b>읽는 법.</b> 지금 살아남은 종목과 지금 분류를 과거에 쓴 탓에, 아무 날 사도 시장을 {a["20"]["ex"]:.1f}%p 이긴 것으로 나와요. 그래서 <b>평소 대비</b>를 봐야 단계가 정말 보탠 만큼이 보여요. t값은 같은 달 신호를 하나로 묶어 잰 값으로, 2보다 커야 우연이 아니라고 볼 만해요. '
            + (f'2를 넘으며 평소보다 나은 단계는 {", ".join(big)}이에요.' if big else f'<b>그 기준을 넘으며 평소보다 나은 단계는 하나도 없어요.</b> ⑤ 정착이 평소보다 {five["z"]:+.1f}%p로 가장 낫고 {len(ys)}년 가운데 {ups}년이 플러스였지만, t값이 {five["t"]:.1f}이라 우연일 가능성이 남아요.')
            + ' 단계는 산업이 <b>지금 어디에 있는지</b> 알려 주는 표시이고, 매수 신호가 아니에요.'
            + (f' 시세 분출 배지가 켜진 {b["n"]}번은 20일 뒤 오른 경우가 {b["up"]:.0f}%였어요.' if b.get("n") else "") + '</p>'
            + tbl("해마다 달랐나", "20거래일 뒤 평소 대비(%p)와 횟수", ("단계", *(f"{y}년" for y in ys)), yr)
            + f'<p class="wv-tx"><b>한계.</b> 상장폐지된 종목이 빠져 있고, 산업끼리 함께 움직여 실제 표본은 횟수보다 적어요. 판정 기준은 이 기간의 사례를 보고 정해진 것이라 실제보다 좋게 나올 수 있어요. 세금과 수수료는 빼지 않았어요. 42개 산업 가운데 명단이 확인된 건 증권뿐이에요. '
            f'2026년 9월 14일부터 네이버 일봉 종가에 시간외 마감가가 섞여 있어, 그 뒤는 정규장 종가를 따로 찾아 계산했어요({c["n_stock"]:,}종목 중 {c["krx"].get("못 씀", 0)}종목은 못 찾아 일봉 그대로 썼어요).</p>')


def render(out: dict) -> dict:
    """계산 결과 → 화면 조각. 차트 조각(ch)은 하루에 한 번만 바뀌어서 열쇠(ck)가 같으면 브라우저에 다시 안 보내요."""
    if out.get("off"):
        return {"off": True}
    it = out["items"]
    ch = {k: chart_html(d) for k, d in it.items()}
    return {"off": False, "head": {k: head(d) for k, d in it.items()}, "top": {k: top_html(d) for k, d in it.items()}, "ch": ch,
            "ck": {k: hashlib.md5(v.encode()).hexdigest()[:10] for k, v in ch.items()}, "key": hashlib.md5("".join(ch.values()).encode()).hexdigest()[:10], "board": board_html(list(it.values()))}


_TAB_JS = r"""
const INST = new WeakMap();
export default function (c) {
  const { data, parentElement } = c; const root = parentElement.querySelector('#wvt'); if (!root) return;
  let B = INST.get(root);
  if (!B) { B = {sel: null, board: null, slot: null, D: null}; INST.set(root, B); bind(root, B); }
  B.ch = B.ch || {}; for (const k in data.ch) B.ch[k] = data.ch[k];
  B.D = data;
  const rep = Object.keys(B.ch).length + '|' + data.key; if (B.rep !== rep) { B.rep = rep; c.setStateValue('have', data.key); }
  if (B.board !== data.board) { B.board = data.board; if (B.slot) B.slot.remove(); root.innerHTML = data.board; if (B.sel) open(root, B, B.sel, true); }
  // 홈 관심종목 칸의 단계 배지를 눌러서 왔으면 그 산업을 펼치고 거기로 내려가요(같은 누름은 한 번만)
  const go = data.go;
  if (go && window.__wvgo !== go.id) {
    window.__wvgo = go.id; open(root, B, go.ind, true);
    const sc = () => { const x = root.querySelector('button.wv-i.on'); if (x && B.sel === go.ind) x.scrollIntoView({block: 'start'}); };
    requestAnimationFrame(sc); const t = [250, 800].map(ms => setTimeout(sc, ms)), stop = () => t.forEach(clearTimeout);
    ['wheel', 'touchstart', 'pointerdown', 'keydown'].forEach(k => window.addEventListener(k, stop, {once: true, passive: true}));
  }
}
function open(root, B, name, keep) {
  const btn = [...root.querySelectorAll('button[data-wv]')].find(x => x.dataset.wv === name); if (!btn) return;
  root.querySelectorAll('button.on').forEach(x => x.classList.remove('on')); btn.classList.add('on');
  if (!B.slot) { B.slot = document.createElement('div'); B.slot.className = 'wv-slot'; }
  if (B.sel !== name || !B.slot.firstChild) { B.slot.innerHTML = '<button class="wv-x" data-x="1">닫기</button><div class="a"></div><div class="c"></div>'; B.ck = null; }
  B.sel = name; put(B, name); btn.insertAdjacentElement('afterend', B.slot);
  if (!keep) { const r = btn.getBoundingClientRect(); if (r.top < 0) btn.scrollIntoView({block: 'start'}); }
}
function put(B, name) {
  const a = B.slot.querySelector('.a'), c = B.slot.querySelector('.c'), D = B.D;
  const op = [...a.querySelectorAll('details')].map(x => x.open); a.innerHTML = D.top[name] || ''; a.querySelectorAll('details').forEach((x, i) => { if (op[i]) x.open = true; });
  if (B.ck !== D.ck[name]) { B.ck = D.ck[name]; c.innerHTML = B.ch[name] || ''; }
}
function bind(root, B) {
  root.addEventListener('click', e => {
    const g = e.target.closest('[data-go]'); if (g) { e.preventDefault(); const k = g.dataset.go === 'B' ? null : root.querySelector('#wvs-' + g.dataset.go); if (k) k.scrollIntoView({block: 'start', behavior: 'smooth'}); return; }
    if (e.target.closest('[data-x]')) { B.sel = null; B.slot.remove(); root.querySelectorAll('button.on').forEach(x => x.classList.remove('on')); return; }
    const b = e.target.closest('button[data-wv]'); if (!b) return;
    if (B.sel === b.dataset.wv) { B.sel = null; B.slot.remove(); b.classList.remove('on'); return; }
    open(root, B, b.dataset.wv, false);
  });
}
"""


def component():
    """탭 화면(누르면 서버를 기다리지 않고 바로 열려요). 이 서버가 지원하지 않으면 None."""
    import streamlit as st
    if not (hasattr(st.components, "v2") and hasattr(st.components.v2, "component")):
        return None
    css = ":host{display:block}" + CSS + ".wv-ls,.wv-slot{container-type:inline-size}"
    name = "wave_tab_" + hashlib.md5((css + _TAB_JS).encode()).hexdigest()[:8]     # 내용이 바뀌면 이름도 바뀌어서 옛 화면이 남지 않아요
    if globals().get("_comp_name") != name:
        globals()["_comp"] = st.components.v2.component(name, html='<div class="wv" id="wvt"></div>', css=css, js=_TAB_JS, isolate_styles=True)
        globals()["_comp_name"] = name
    return globals()["_comp"]
