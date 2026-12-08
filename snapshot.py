"""📸 아침 10시 스냅샷 — 첫 화면의 주요 칸을 진짜 브라우저(크롬, 화면 없이)로 찍어 PNG로 남겨요.

찍는 칸(app.py에서 st.container(key="snap_…")로 감싼 곳):
  1_지수   = 🏛️ 시장(코스피·코스닥 카드 · 오늘의 시장)
  2_테마쏠림 = 🧩 상승 확산 · 거래대금 · 외국인+기관 수급 3열(현재가 · 신고가 돌파 포함)
  3_주도테마 = 🔥 오늘 돈이 몰린 섹터 카드
  4_주도섹터 = 🧭 주도섹터 레이더

쓰는 법: python snapshot.py <저장 폴더>   (GitHub Actions .github/workflows/snapshot.yml이 평일 10시에 돌려요)
환경변수 SNAP_AT=10:00 → 그 시각(한국 시간) 전이면 기다렸다가 새로 불러온 화면을 찍어요(빈 값·now면 바로).
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time

from playwright.sync_api import sync_playwright

APP = os.environ.get("APP_URL", "https://hyoseok.streamlit.app").rstrip("/")
APP_PATH = os.environ.get("APP_PATH", "/~/+/")   # Streamlit Cloud: 바깥 틀 없이 앱만
PANELS = [("market", "1_지수"), ("flow3", "2_테마쏠림"), ("sector", "3_주도테마"), ("radar", "4_주도섹터")]
KST = dt.timezone(dt.timedelta(hours=9))
LOADING = ("받는 중", "불러오는 중", "못 받았어요")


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


def wait_idle(pg, quiet: float = 6, limit: float = 420) -> bool:
    """스크립트가 다 돌고(오른쪽 위 '실행 중' 표시가 사라지고) quiet초 조용하면 True."""
    t0, calm = time.time(), None
    while time.time() - t0 < limit:
        running = pg.locator('[data-testid="stStatusWidget"]').count() > 0
        if running:
            calm = None
        elif calm is None:
            calm = time.time()
        elif time.time() - calm >= quiet:
            return True
        time.sleep(1)
    return False


def open_board(pg) -> None:
    hp = ",".join(k for k, _ in PANELS)
    pg.goto(f"{APP}{APP_PATH}?hp={hp}", timeout=180_000, wait_until="domcontentloaded")
    pg.wait_for_selector(".st-key-snap_market", timeout=360_000)
    wait_idle(pg)


def still_loading(pg) -> list[str]:
    bad = []
    for key, lab in PANELS:
        el = pg.locator(f".st-key-snap_{key}")
        if not el.count():
            bad.append(f"{lab}(칸 없음)")
            continue
        txt = el.first.inner_text()
        if any(w in txt for w in LOADING):
            bad.append(lab)
    return bad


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
        open_board(pg)                       # 미리 한 번 불러 서버 캐시를 데워 둬요
        if at:
            hh, mm = (int(x) for x in at.split(":"))
            target = now().replace(hour=hh, minute=mm, second=0, microsecond=0)
            wait = (target - now()).total_seconds()
            if wait > 0:
                print(f"{at}까지 {wait / 60:.1f}분 기다려요")
                time.sleep(wait)
            open_board(pg)                   # 정각 시세로 다시 불러오기
        for i in range(6):                   # 수급·일봉을 뒤에서 받는 중이면 30초씩 기다렸다 다시 그려요
            bad = still_loading(pg)
            if not bad:
                break
            print("아직 받는 중:", ", ".join(bad))
            time.sleep(30)
            pg.keyboard.press("r")           # Streamlit 다시 실행
            time.sleep(3)
            wait_idle(pg)
        pg.add_style_tag(content='[data-testid="stStatusWidget"],[data-testid="stToolbar"],header,.hp-jump{display:none!important}[class*="st-key-snap_"]{padding-bottom:28px;overflow:visible!important}')
        stamp = now().strftime("%Y-%m-%d %H:%M")
        shot = 0
        for key, lab in PANELS:
            el = pg.locator(f".st-key-snap_{key}")
            if not el.count():
                print(f"⚠ {lab}: 칸을 못 찾았어요")
                continue
            for _ in range(2):               # 칸 전체가 한 화면에 들어오게(바꾼 뒤 다시 재서 한 번 더)
                box = el.first.bounding_box() or {"height": 900}
                pg.set_viewport_size({"width": 1600, "height": int(min(box["height"] + 300, 9000))})
                time.sleep(1.5)
            el.first.scroll_into_view_if_needed()
            time.sleep(1.5)
            el.first.screenshot(path=os.path.join(out, f"{lab}.png"))
            shot += 1
            print(f"📸 {lab}")
        with open(os.path.join(out, "README.md"), "w", encoding="utf-8") as f:
            f.write(f"# 📸 {stamp} (한국 시간) 밸류체인 신고가 보드 스냅샷\n\n")
            for _, lab in PANELS:
                if os.path.exists(os.path.join(out, f"{lab}.png")):
                    f.write(f"## {lab}\n\n![{lab}]({lab}.png)\n\n")
        b.close()
    print(f"{shot}/{len(PANELS)}칸 찍음 · {stamp}")
    return 0 if shot else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "snap"))
