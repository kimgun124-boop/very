"""📸 → 💬 아침 10시 스냅샷을 카톡방에 자동으로 보내요 (윈도우 PC 전용).

카카오톡은 단톡방에 글·사진을 올리는 공식 API가 없어서, 이 PC의 카카오톡 앱을 직접 조작해요:
  1. GitHub snapshots 브랜치에서 오늘 날짜 폴더(files.txt 순서)의 사진을 받아요(아직 없으면 1분마다, 최대 40분 기다림).
  2. 카톡방 창을 찾거나(없으면 카카오톡 채팅 목록에서 방 이름으로 검색해 열고)
  3. 제목 한 줄 → 사진을 한 장씩 붙여넣기(Ctrl+V) → Enter 로 보내요.
같은 날 두 번 보내지 않게 sent_YYYY-MM-DD.txt를 남겨요. 기록은 kakao_send.log.

조건: 이 PC가 켜져 있고, 윈도우에 로그인돼 있고(화면 잠금 X), 카카오톡 PC가 로그인돼 있어야 해요.
쓰는 법: python kakao_send.py            → 오늘 사진 보내기(이미 보냈으면 건너뜀)
         python kakao_send.py --test     → 사진 없이 '연결 시험' 글 한 줄만
         python kakao_send.py --force    → 오늘 이미 보냈어도 다시
"""
from __future__ import annotations

import datetime as dt
import io
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

import win32api
import win32clipboard
import win32con
import win32gui
import win32process
from PIL import Image

VERSION = "2026-12-22c"                                             # 기록에 남는 판 번호(어느 판이 돌았는지 확인용)
ROOM = os.environ.get("KAKAO_ROOM", "시황 및 정보 전달 카톡방")      # 카톡방 이름(창 제목과 똑같이)
BASE = "https://raw.githubusercontent.com/kimgun124-boop/very/snapshots"
APP = "https://hyoseok.streamlit.app"
WAIT_MIN = 40                                                       # 사진이 올라올 때까지 최대 몇 분 기다릴지
HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "kakao_send.log")
KST = dt.timezone(dt.timedelta(hours=9))
KAKAO_EXE = [r"C:\Program Files (x86)\Kakao\KakaoTalk\KakaoTalk.exe", r"C:\Program Files\Kakao\KakaoTalk\KakaoTalk.exe"]


def log(msg: str) -> None:
    line = f"{dt.datetime.now(KST):%Y-%m-%d %H:%M:%S} {msg}"
    print(line)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def get(url: str) -> bytes | None:
    req = urllib.request.Request(f"{url}?t={int(time.time())}", headers={"User-Agent": "kakao-sender", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def fetch_today(day: str) -> tuple[str, list[tuple[str, bytes]]]:
    """(찍은 시각 줄, [(이름, png)])"""
    t0 = time.time()
    while True:
        lst = get(f"{BASE}/{day}/files.txt")
        if lst:
            names = [x.strip() for x in lst.decode("utf-8").splitlines() if x.strip()]
            pics = [(n, get(f"{BASE}/{day}/{urllib.request.quote(n)}")) for n in names]
            pics = [(n, b) for n, b in pics if b]
            head = (get(f"{BASE}/{day}/README.md") or b"").decode("utf-8").splitlines()
            stamp = head[0].lstrip("# ").split("(")[0].replace("📸", "").strip() if head else day
            return stamp, pics
        if time.time() - t0 > WAIT_MIN * 60:
            raise RuntimeError(f"{WAIT_MIN}분 기다려도 오늘({day}) 사진이 안 올라왔어요(GitHub Actions '📸 아침 10시 스냅샷' 확인)")
        log("아직 오늘 사진이 없어요 — 1분 뒤 다시")
        time.sleep(60)


# ───────────── 카카오톡 창 다루기 ─────────────
def _front(hwnd: int) -> None:
    """카톡방 창을 맨 앞으로. 윈도우가 거절하면(오류 183 등) 다른 방법으로 다시, 실제로 앞에 왔는지 확인해요."""
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    for _ in range(3):
        try:
            win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)        # Alt를 살짝 눌러야 앞으로 가져오기가 허용돼요
            win32gui.SetForegroundWindow(hwnd)
        except Exception:  # noqa: BLE001 — 거절돼도 아래 방법으로 한 번 더
            pass
        finally:
            win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(0.5)
        if win32gui.GetForegroundWindow() == hwnd:
            time.sleep(0.3)
            return
        fg = win32gui.GetForegroundWindow()                 # 지금 맨 앞 창의 입력에 잠깐 붙어서 넘겨받기
        me = win32api.GetCurrentThreadId()
        other = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
        attached = False
        try:
            if other and other != me:
                win32process.AttachThreadInput(me, other, True)
                attached = True
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if attached:
                win32process.AttachThreadInput(me, other, False)
        time.sleep(0.5)
        if win32gui.GetForegroundWindow() == hwnd:
            time.sleep(0.3)
            return
    raise RuntimeError("카톡방 창을 맨 앞으로 못 가져왔어요 — 보내는 동안 마우스·키보드를 건드리지 말아 주세요")


def _enter(hwnd: int) -> None:
    win32api.PostMessage(hwnd, win32con.WM_KEYDOWN, win32con.VK_RETURN, 0)
    time.sleep(0.05)
    win32api.PostMessage(hwnd, win32con.WM_KEYUP, win32con.VK_RETURN, 0)


def kakao_main() -> int:
    h = win32gui.FindWindow(None, "카카오톡")
    if h:
        return h
    for exe in KAKAO_EXE:
        if os.path.exists(exe):
            log("카카오톡이 꺼져 있어서 켜요(자동 로그인 필요)")
            subprocess.Popen([exe])
            for _ in range(60):
                time.sleep(2)
                h = win32gui.FindWindow(None, "카카오톡")
                if h:
                    time.sleep(8)
                    return h
    raise RuntimeError("카카오톡 PC 창을 못 찾았어요 — 카카오톡이 켜져 있고 로그인돼 있는지 확인")


def open_room(name: str) -> int:
    h = win32gui.FindWindow(None, name)
    if h:
        return h
    main = kakao_main()
    child = win32gui.FindWindowEx(main, None, "EVA_ChildWindow", None)
    lists, w = [], None
    while True:                                         # 친구 목록 · 채팅 목록 칸
        w = win32gui.FindWindowEx(child, w, "EVA_Window", None)
        if not w:
            break
        lists.append(w)
    for lst in reversed(lists):                         # 채팅 목록(두 번째 칸)부터 검색해 봐요
        edit = win32gui.FindWindowEx(lst, None, "Edit", None)
        if not edit:
            continue
        win32api.SendMessage(edit, win32con.WM_SETTEXT, 0, name)
        time.sleep(1.2)
        _enter(edit)
        for _ in range(10):
            time.sleep(0.7)
            h = win32gui.FindWindow(None, name)
            if h:
                win32api.SendMessage(edit, win32con.WM_SETTEXT, 0, "")
                return h
    raise RuntimeError(f"'{name}' 카톡방을 못 열었어요 — 방 이름이 정확한지, 카카오톡 채팅 목록에 있는지 확인")


def chat_input(room: int) -> int:
    e = win32gui.FindWindowEx(room, None, "RICHEDIT50W", None)
    if not e:
        raise RuntimeError("카톡방 입력칸을 못 찾았어요")
    return e


def _key(vk: int) -> None:
    win32api.keybd_event(vk, 0, 0, 0)
    time.sleep(0.05)
    win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)


def _text_len(e: int) -> int:
    return win32api.SendMessage(e, win32con.WM_GETTEXTLENGTH, 0, 0)


def _pid(h: int) -> int:
    return win32process.GetWindowThreadProcessId(h)[1]


def send_text(room: int, text: str) -> None:
    """입력칸에 글을 넣고 '진짜' Enter 키로 보내요(창에 Enter 신호만 던지면 새 카톡은 무시해요)."""
    e = chat_input(room)
    win32api.SendMessage(e, win32con.WM_SETTEXT, 0, text)
    time.sleep(1.5)                                     # 링크 미리보기가 붙을 시간
    _front(room)
    _key(win32con.VK_RETURN)
    for _ in range(10):
        time.sleep(0.5)
        if _text_len(e) == 0:
            time.sleep(1.0)
            return
    _enter(e)                                           # 예전 방식으로 한 번 더
    time.sleep(1.5)
    if _text_len(e):
        win32api.SendMessage(e, win32con.WM_SETTEXT, 0, "")
        raise RuntimeError("글이 입력칸에 남고 안 보내졌어요")


def _clip_image(png: bytes) -> None:
    im = Image.open(io.BytesIO(png)).convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "BMP")
    dib = buf.getvalue()[14:]                           # BMP 파일 머리(14바이트)를 뺀 것 = DIB
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:  # noqa: BLE001 — 다른 프로그램이 클립보드를 잡고 있으면 잠깐 기다려요
            time.sleep(0.5)
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib)
    finally:
        win32clipboard.CloseClipboard()


def _wait_popup(room: int, timeout: float) -> int | None:
    """붙여넣기 뒤 뜨는 카톡 '사진 보내기' 확인 창(카톡 프로그램의 다른 앞쪽 창)을 기다려요."""
    pid, t0 = _pid(room), time.time()
    while time.time() - t0 < timeout:
        fg = win32gui.GetForegroundWindow()
        if fg and fg != room and win32gui.IsWindowVisible(fg) and _pid(fg) == pid:
            return fg
        time.sleep(0.3)
    return None


def send_image(room: int, png: bytes, name: str) -> None:
    """사진 한 장: 확인 창이 실제로 뜬 걸 보고 Enter, 창이 닫히고 올라갈 때까지 기다린 뒤 다음 장으로."""
    _clip_image(png)
    e = chat_input(room)
    if _text_len(e):
        win32api.SendMessage(e, win32con.WM_SETTEXT, 0, "")     # 입력칸에 남은 글이 섞이지 않게
    _front(room)
    win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)            # Ctrl+V
    win32api.keybd_event(ord("V"), 0, 0, 0)
    win32api.keybd_event(ord("V"), 0, win32con.KEYEVENTF_KEYUP, 0)
    win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
    pop = _wait_popup(room, 20)                         # 큰 사진은 확인 창이 늦게 떠요
    if not pop:
        raise RuntimeError(f"{name}: 붙여넣기 뒤 확인 창이 20초 안에 안 떴어요")
    time.sleep(0.8)
    _key(win32con.VK_RETURN)                            # 확인 창에서 Enter = 전송
    t0 = time.time()
    while time.time() - t0 < 30 and win32gui.IsWindow(pop) and win32gui.IsWindowVisible(pop):
        time.sleep(0.3)
    if win32gui.IsWindow(pop) and win32gui.IsWindowVisible(pop):
        raise RuntimeError(f"{name}: Enter를 눌러도 확인 창이 안 닫혔어요")
    time.sleep(4.0 + len(png) / 400_000)                # 올라가는 시간(큰 사진일수록 길게)


def main() -> int:
    args = set(sys.argv[1:])
    log(f"시작 (판 {VERSION})")
    day = dt.datetime.now(KST).strftime("%Y-%m-%d")
    mark = os.path.join(HERE, f"sent_{day}.txt")
    try:
        if "--test" in args:
            room = open_room(ROOM)
            send_text(room, "🤖 신고가 보드 자동 전송 연결 시험이에요")
            log("시험 글 보냄")
            return 0
        if os.path.exists(mark) and "--force" not in args:
            log("오늘은 이미 보냈어요")
            return 0
        if dt.datetime.now(KST).weekday() >= 5 and "--force" not in args:
            log("주말이라 쉬어요")
            return 0
        stamp, pics = fetch_today(day)
        if not pics:
            raise RuntimeError("사진 목록은 있는데 받은 사진이 0장이에요")
        room = open_room(ROOM)
        try:
            send_text(room, f"📸 {stamp} 신고가 보드 {len(pics)}장 — 테마 쏠림 · 지수 · 인더스트리 액션 · 52주 최대 거래량 · {APP}")
            log("제목 보냄")
        except RuntimeError as e:                       # 제목이 안 가도 사진은 보내요
            log(f"제목 실패(사진은 계속): {e}")
        for n, b in pics:
            send_image(room, b, n)
            log(f"보냄: {n}")
        with open(mark, "w", encoding="utf-8") as f:
            f.write(stamp)
        for old in os.listdir(HERE):                    # 오래된 표시 파일 정리
            if old.startswith("sent_") and old < f"sent_{day}" and old.endswith(".txt"):
                try:
                    os.remove(os.path.join(HERE, old))
                except OSError:
                    pass
        log(f"완료 {len(pics)}장")
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"실패: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
