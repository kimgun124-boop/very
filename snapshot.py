"""📸 아침 10시 · 오후 3시 스냅샷 — 첫 화면의 주요 칸을 진짜 브라우저(크롬, 화면 없이)로 찍어 PNG로 남겨요.

찍는 장면(효석이 고른 4장 12/8 + 4장 12/22):
  0_투자명언   = 🕯 오늘의 투자 명언 카드('의미 보기'를 펼쳐서)                              [종목발굴 → 매수 판단 .gq-card]
  1_테마쏠림   = 🧩 상승 확산 · 거래대금 · 외국인+기관 수급 3열(현재가 · 신고가 돌파 포함)  [테마 → 돈의 흐름 .st-key-snap_flow3]
  2_지수       = 🏛️ 시장(코스피·코스닥 카드 · 오늘의 시장)                               [시장 → 지수·수급 .st-key-snap_market]
  3_인더스트리액션 = 🏭 인더스트리 액션 탭                                                  [?t=탭 → .st-key-main_body]
  4_52주최대거래량 = 🔊 52주 최대 거래량 탭(위쪽 카드)                                       [?t=탭 → .st-key-main_body]
  5_신고가후보 = 🏁 신고가 후보 탭(후보 카드 4칸 + 상세 리스트 위쪽)                         [?t=탭 → .st-key-main_body]
  6_거래량폭발 = 💥 거래량 폭발 탭                                                          [?t=탭 → .st-key-main_body]
  7_주도주RS   = 👑 주도주 찾기(RS) 탭(위쪽 표)                                              [?t=탭 → .st-key-main_body]

쓰는 법: python snapshot.py <저장 폴더>   (GitHub Actions .github/workflows/snapshot.yml이 평일 10시·3시에 돌려요)
환경변수 SNAP_SCOPE=전체 → 열 때마다 사이드바 '종목 범위'를 그 값으로 눌러요(GitHub에서 앱을 직접 띄워 코스피·코스닥 전 종목으로 찍을 때).
환경변수 SNAP_AT=10:00 / 15:00 → 그 시각(한국 시간) 전이면 기다렸다가 새로 불러온 화면을 찍어요(빈 값·now면 바로).
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time

from playwright.sync_api import sync_playwright

import nav

APP = os.environ.get("APP_URL", "https://hyoseok.streamlit.app").rstrip("/")
APP_PATH = os.environ.get("APP_PATH", "/~/+/")   # Streamlit Cloud: 바깥 틀 없이 앱만
# (파일 이름, 주소 뒤 ?…, 찍을 칸, 최대 높이 px) — 순서 = 보내는 순서
SHOTS = [
    # ⚡ 처음 한 번만 새로 열고, 나머지는 같은 화면에서 메뉴 버튼만 눌러 옮겨 찍어요(메뉴 구조 = nav.py)
    ("0_투자명언", "t=🧭 매매 판단", ".gq-card", 900),
    ("1_테마쏠림", "t=🧩 테마 쏠림", ".st-key-snap_flow3", 4000),
    ("2_지수", "t=🏛️ 지수·수급", ".st-key-snap_market", 2000),
    ("3_인더스트리액션", "t=🏭 인더스트리 액션", ".st-key-main_body", 2600),
    ("4_52주최대거래량", "t=🔊 52주 최대 거래량", ".st-key-main_body", 2000),
    ("5_신고가후보", "t=🏁 신고가 후보", ".st-key-main_body", 1500),
    ("6_거래량폭발", "t=💥 거래량 폭발", ".st-key-main_body", 1300),
    ("7_주도주RS", "t=👑 주도주 찾기", ".st-key-main_body", 1500),
]
SCOPE = os.environ.get("SNAP_SCOPE", "").strip()
KST = dt.timezone(dt.timedelta(hours=9))
LOADING = ("받는 중이에요", "일봉 받는 중", "불러오는 중", "못 받았어요",   # '개인이 받는 중'(수급 설명)은 빼려고 '받는 중'만으론 안 봐요
           "조건에 맞는 종목이 없어요", "아직 없어요")   # 뒤에서 일봉을 다 받기 전엔 '없어요'로 나올 때가 많아서 몇 번 더 기다려 봐요


def now() -> dt.datetime:
    return dt.datetime.now(KST)


def wake(pg) -> None:
    """Streamlit Cloud가 재워 둔 앱이면 '깨우기' 버튼을 눌러요."""
    pg.goto(APP + "/", timeout=120_000, wait_until="domcontentloaded")
    time.sleep(8)
    for fr in [pg.main_frame, *pg.frames]:
        try:
            btn = fr.get_by_role("button", name="Yes, get this app back up!")
            if btn.count():
                btn.first.click()
                print("잠들어 있어서 깨웠어요 — 2분 기다려요")
                time.sleep(120)
                return
        except Exception as e:  # noqa: BLE001
            print("깨우기 버튼 확인 실패:", e)


def wait_idle(pg, quiet: float = 4, limit: float = 420) -> bool:
    """스크립트가 다 돌고(오른쪽 위 '실행 중' 표시가 사라지고) quiet초 조용하면 True."""
    t0, calm = time.time(), None
    while time.time() - t0 < limit:
        running = (pg.locator('[data-testid="stStatusWidget"]').count() > 0          # 오른쪽 위 '실행 중'
                   or pg.locator('[data-test-script-state="running"]').count() > 0  # 앱이 아직 계산 중
                   or pg.locator('[data-stale="true"]').count() > 0)                # 흐리게 남은 예전 화면
        if running:
            calm = None
        elif calm is None:
            calm = time.time()
        elif time.time() - calm >= quiet:
            return True
        time.sleep(1)
    return False


def set_scope(pg, label: str) -> None:
    """사이드바 '종목 범위'(내 보드 / 주요500+신고가 / 전체)를 label로 눌러요. 새로 열 때마다 기본값으로 돌아가서 매번 눌러요."""
    btns = pg.locator(".st-key-sb_scope3 button")
    for i in range(btns.count()):
        b = btns.nth(i)
        if _norm(b.inner_text()) != _norm(label):
            continue
        if _on(b):
            return
        try:
            b.click(timeout=5_000)
        except Exception:  # noqa: BLE001 — 사이드바가 접혀 있으면 클릭 신호만 보내요
            b.dispatch_event("click")
        time.sleep(2)
        wait_idle(pg, limit=900)
        print(f"종목 범위 → {label}")
        return
    print(f"⚠ 종목 범위 '{label}' 버튼을 못 찾았어요(기본 범위로 찍어요)")


def _norm(t: str) -> str:
    return "".join((t or "").split())                     # 버튼 글자는 '🏭\n\n인더스트리 액션'처럼 줄바꿈이 섞여 있어서 빈칸을 다 빼고 비교


def _on(b) -> bool:
    return b.get_attribute("aria-checked") == "true" or "Active" in (b.get_attribute("data-testid") or "")


def _click_exact(pg, scope_sel: str, text: str) -> bool:
    """scope_sel 안에서 글자가 정확히 text인 버튼을 눌러요(이미 눌려 있으면 그대로). 찾으면 True."""
    btns = pg.locator(f"{scope_sel} button")
    for i in range(btns.count()):
        b = btns.nth(i)
        if _norm(b.inner_text()) != _norm(text):
            continue
        if not _on(b):
            try:
                b.click(timeout=10_000)
            except Exception:  # noqa: BLE001
                b.dispatch_event("click")
            time.sleep(1)
            wait_idle(pg, limit=600)
        return True
    return False


def goto_tab(pg, tab: str, sel: str) -> bool:
    """⚡ 새로 열지 않고 같은 화면에서 탭 버튼만 눌러 옮겨요(새로 열면 범위가 기본으로 돌아가 '전체'를 다시 계산해서 느려요)."""
    where = nav.path(tab)
    if not where or not pg.locator(".st-key-main_nav").count():
        return False
    for scope, i in zip((".st-key-nav_group", '[class*="st-key-nav_tab_"]', '[class*="st-key-nav_leaf_"]'), where):
        if i is None:
            continue
        b = pg.locator(f"{scope} button").nth(i)              # 이름이 바뀌어도 되게 순번으로 눌러요
        try:
            b.wait_for(timeout=20_000)
        except Exception:  # noqa: BLE001
            return False
        if not _on(b):
            b.click(timeout=10_000)
            time.sleep(1)
            wait_idle(pg, limit=600)
    pg.wait_for_selector(sel, timeout=600_000)
    wait_idle(pg)
    return True


def visit(pg, query: str, sel: str, last_q: str | None) -> None:
    """탭끼리는 버튼으로 옮기고, 아니면 새로 열어요."""
    if last_q and "t=" in last_q and "t=" in query:
        if goto_tab(pg, query.split("t=", 1)[1], sel):
            return
        print("탭 버튼으로 못 옮겨서 새로 열어요")
    open_page(pg, query, sel)


def open_page(pg, query: str, sel: str) -> None:
    pg.set_viewport_size({"width": 1600, "height": 1000})
    pg.goto(f"{APP}{APP_PATH}?{query}", timeout=180_000, wait_until="domcontentloaded")
    pg.wait_for_selector(sel, timeout=360_000)
    wait_idle(pg)
    if SCOPE:
        set_scope(pg, SCOPE)
        pg.wait_for_selector(sel, timeout=600_000)


def settle(pg, sel: str, lab: str) -> None:
    """뒤에서 자료를 받는 중이면 15초씩 기다렸다 다시 그려요(최대 6번 — 빨리 끝나면 빨리 찍게 잘게 나눴어요)."""
    for _ in range(6):
        el = pg.locator(sel)
        txt = el.first.inner_text() if el.count() else ""
        hit = next((w for w in LOADING if w in txt), None)
        if el.count() and not hit:
            return
        line = next((ln for ln in txt.splitlines() if hit and hit in ln), "")[:80]
        print(f"아직 받는 중: {lab} — {line}")
        time.sleep(15)
        pg.keyboard.press("r")           # Streamlit 다시 실행
        time.sleep(3)
        wait_idle(pg)


def shoot(pg, sel: str, path: str, max_h: int) -> bool:
    el = pg.locator(sel)
    if not el.count():
        return False
    pg.add_style_tag(content='[data-testid="stStatusWidget"],[data-testid="stToolbar"],header{display:none!important}.st-key-main_nav{position:static!important}'
                             '[class*="st-key-snap_"],.st-key-main_body{padding-bottom:28px;overflow:visible!important}')
    for _ in range(2):                   # 칸 전체가 한 화면에 들어오게(바꾼 뒤 다시 재서 한 번 더)
        box = el.first.bounding_box() or {"height": 900}
        pg.set_viewport_size({"width": 1600, "height": int(min(box["height"], max_h) + 300)})
        time.sleep(1.5)
    if ".gq-card" in sel:
        el.first.evaluate("e => e.querySelectorAll('details').forEach(d => d.open = true)")
        time.sleep(0.5)
        box = el.first.bounding_box() or {"height": 600}
        pg.set_viewport_size({"width": 1600, "height": int(min(box["height"], max_h) + 300)})
        time.sleep(1)
    el.first.evaluate("e => e.scrollIntoView({block: 'start'})")   # 칸 맨 위를 화면 맨 위로
    time.sleep(1.5)
    box = el.first.bounding_box()
    if box and box["height"] > max_h:    # 너무 긴 탭은 위쪽만
        # 화면이 다 안 내려가서 칸 위쪽이 화면 중간에 걸리면(12/22 신고가 후보가 절반만 찍힘) 화면을 그만큼 늘려 다시 재요
        for _ in range(3):
            vh = pg.viewport_size["height"]
            y = max(0.0, box["y"])
            if y + max_h <= vh:
                break
            pg.set_viewport_size({"width": 1600, "height": int(y + max_h + 60)})
            time.sleep(1.5)
            box = el.first.bounding_box() or box
        vh = pg.viewport_size["height"]
        y = max(0.0, box["y"])
        pg.screenshot(path=path, clip={"x": box["x"], "y": y, "width": box["width"], "height": min(max_h, vh - y)})
    else:
        el.first.screenshot(path=path)
    return True


def main(out: str) -> int:
    os.makedirs(out, exist_ok=True)
    at = os.environ.get("SNAP_AT", "").strip()
    at = "" if at.lower() == "now" else at
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(viewport={"width": 1600, "height": 1000}, device_scale_factor=1.5, locale="ko-KR",
                            timezone_id="Asia/Seoul", user_agent="Mozilla/5.0 (snapshot; valuechain-board)")
        pg = ctx.new_page()
        wake(pg)
        open_page(pg, SHOTS[0][1], SHOTS[0][2])          # 미리 한 번 불러 서버 캐시를 데워 둬요
        if at:
            hh, mm = (int(x) for x in at.split(":"))
            target = now().replace(hour=hh, minute=mm, second=0, microsecond=0)
            wait = (target - now()).total_seconds()
            if wait > 0:                                 # 기다리는 동안 탭을 한 바퀴 돌며 서버가 전 종목 자료를 미리 받아 두게 해요
                last = SHOTS[0][1]
                for lab, query, sel, _ in SHOTS:
                    if query == last or (target - now()).total_seconds() < 90:
                        continue
                    try:
                        t1 = time.time()
                        visit(pg, query, sel, last)
                        last = query
                        print(f"미리 열어 둠: {lab} ({time.time() - t1:.0f}초)")
                    except Exception as e:  # noqa: BLE001
                        print(f"미리 열기 실패: {lab}: {e}")
                        last = None
                open_page(pg, SHOTS[0][1], SHOTS[0][2])
                wait = (target - now()).total_seconds()
                if wait > 0:
                    print(f"{at}까지 {wait / 60:.1f}분 기다려요")
                    time.sleep(wait)
        stamp = now().strftime("%Y-%m-%d %H:%M")
        shot, last_q = 0, None
        for lab, query, sel, max_h in SHOTS:
            try:
                if query != last_q:                     # 같은 주소면 다시 안 불러요(첫 화면 세 칸)
                    t1 = time.time()
                    visit(pg, query, sel, last_q)
                    last_q = query
                    print(f"열기 {time.time() - t1:.0f}초: {lab}")
                settle(pg, sel, lab)
                if shoot(pg, sel, os.path.join(out, f"{lab}.png"), max_h):
                    shot += 1
                    print(f"📸 {lab}")
                else:
                    print(f"⚠ {lab}: 칸을 못 찾았어요")
            except Exception as e:  # noqa: BLE001 — 한 장이 실패해도 나머지는 찍어요
                print(f"⚠ {lab}: {type(e).__name__}: {e}")
                last_q = None
        with open(os.path.join(out, "README.md"), "w", encoding="utf-8") as f:
            f.write(f"# 📸 {stamp} (한국 시간) 밸류체인 신고가 보드 스냅샷\n\n")
            for lab, *_ in SHOTS:
                if os.path.exists(os.path.join(out, f"{lab}.png")):
                    f.write(f"## {lab}\n\n![{lab}]({lab}.png)\n\n")
        with open(os.path.join(out, "files.txt"), "w", encoding="utf-8") as f:   # 카톡 전송기가 이 순서대로 보내요
            f.write("\n".join(lab + ".png" for lab, *_ in SHOTS if os.path.exists(os.path.join(out, f"{lab}.png"))))
        b.close()
    print(f"{shot}/{len(SHOTS)}장 찍음 · {stamp}")
    return 0 if shot else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "snap"))
