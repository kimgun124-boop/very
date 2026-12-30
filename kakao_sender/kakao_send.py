"""📸 → 💬 평일 10시 · 3시 스냅샷을 카톡방에 자동으로 보내요 (윈도우 PC 전용).

카카오톡은 단톡방에 글·사진을 올리는 공식 API가 없어서, 이 PC의 카카오톡 앱을 직접 조작해요:
  1. GitHub snapshots 브랜치에서 오늘 날짜 폴더(3시는 날짜-1500, files.txt 순서)의 사진을 받아요(아직 없으면 20초마다, 최대 40분 기다림).
  2. 카톡방 창을 찾거나(없으면 카카오톡 채팅 목록에서 방 이름으로 검색해 열고)
  3. 제목 한 줄 → 사진 전부를 파일로 한꺼번에 붙여넣어 카톡 '묶음 사진' 한 번으로 보내요(안 되면 한 장씩 Ctrl+V → Enter).
같은 날 두 번 보내지 않게 sent_YYYY-MM-DD.txt를 남겨요. 기록은 kakao_send.log.

조건: 이 PC가 켜져 있고, 윈도우에 로그인돼 있고(화면 잠금 X), 카카오톡 PC가 로그인돼 있어야 해요.
쓰는 법: python kakao_send.py            → 오늘 사진 보내기(이미 보냈으면 건너뜀)
         python kakao_send.py --test     → 사진 없이 '연결 시험' 글 한 줄만
         python kakao_send.py --force    → 오늘 이미 보냈어도 다시
         python kakao_send.py --each     → 묶지 않고 한 장씩
         python kakao_send.py --install  → 윈도우 작업 스케줄러에 평일 10:02 · 15:02 자동 실행 등록
14:50 뒤에 돌면 3시 사진(snapshots의 날짜-1500 폴더), 그 전이면 10시 사진을 보내요.
         python kakao_send.py --force --day 2026-12-22-test → 그 폴더(시험으로 찍은 것) 사진으로 보내기
"""
from __future__ import annotations

import ctypes
import datetime as dt
import io
import re
import struct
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

try:
    ctypes.windll.user32.SetProcessDPIAware()                       # 화면 배율(125%·150%)이어도 클릭 좌표가 맞게
except Exception:  # noqa: BLE001
    pass

VERSION = "2026-12-30c"                                             # 기록에 남는 판 번호(어느 판이 돌았는지 확인용)
ROOM = os.environ.get("KAKAO_ROOM", "시황 및 정보 전달 카톡방")      # 카톡방 이름(창 제목과 똑같이)
BASE = "https://raw.githubusercontent.com/kimgun124-boop/very/snapshots"
APP = "https://hyoseok.streamlit.app"
BUNDLE = os.environ.get("KAKAO_BUNDLE", "1") != "0"                # 1 = 사진을 한 번에 묶어 보내기(안 되면 한 장씩)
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


def _token() -> str:
    """저장소가 비공개일 때 쓰는 읽기 전용 열쇠: 이 폴더의 token.txt 또는 환경변수 KAKAO_GH_TOKEN."""
    try:
        with open(os.path.join(HERE, "token.txt"), encoding="utf-8-sig") as f:
            return f.read().strip()
    except OSError:
        return os.environ.get("KAKAO_GH_TOKEN", "").strip()


def get(url: str) -> bytes | None:
    tok = _token()
    head = {"User-Agent": "kakao-sender", "Cache-Control": "no-cache"}
    if tok:                                  # 비공개 저장소: GitHub API로 같은 파일을 받아요
        path = url[len(BASE):].lstrip("/")
        url = f"https://api.github.com/repos/kimgun124-boop/very/contents/{path}?ref=snapshots&t={int(time.time())}"
        head.update({"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github.raw+json"})
    else:
        url = f"{url}?t={int(time.time())}"
    req = urllib.request.Request(url, headers=head)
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
            raise RuntimeError(f"{WAIT_MIN}분 기다려도 {day} 사진이 안 올라왔어요(GitHub Actions '📸 10시 · 3시 스냅샷' 확인)")
        if time.time() - t0 < 25:
            log("아직 사진이 안 올라왔어요 — 20초마다 다시 볼게요")
        time.sleep(20)


# ───────────── 카카오톡 창 다루기 ─────────────
def _front(hwnd: int) -> None:
    """카톡방 창을 맨 앞으로. 윈도우가 거절하면(오류 183 등) 다른 방법으로 다시, 실제로 앞에 왔는지 확인해요."""
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    for _ in range(3):
        _key(win32con.VK_SHIFT)                             # 키를 하나 눌러 둬야 앞으로 가져오기가 허용돼요(Alt는 메뉴 모드가 돼서 X)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:  # noqa: BLE001 — 거절돼도 아래 방법으로 한 번 더
            pass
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
    win32api.PostMessage(hwnd, win32con.WM_KEYDOWN, win32con.VK_RETURN, 0x001C0001)   # 0x1C = Enter 키 스캔 코드
    time.sleep(0.05)
    win32api.PostMessage(hwnd, win32con.WM_KEYUP, win32con.VK_RETURN, 0xC01C0001)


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


def _classes(h: int) -> list[str]:
    out = []
    for c in _children(h):
        try:
            out.append(win32gui.GetClassName(c))
        except Exception:  # noqa: BLE001
            pass
    return out


def find_room(name: str) -> int:
    """제목이 방 이름과 같은 창이 여러 개면(공지·서랍·숨은 창 등) 진짜 대화창을 골라요. 없으면 0."""
    best, score = 0, -1
    wins: list[int] = []
    win32gui.EnumWindows(lambda h, _: wins.append(h) or True, None)
    for h in wins:
        try:
            if win32gui.GetWindowText(h) != name:
                continue
            cs = _classes(h)
            s = (8 * any("ListControl" in c for c in cs) + 4 * any(c.upper() == "RICHEDIT50W" for c in cs)
                 + 2 * any("RICHEDIT" in c.upper() for c in cs) + bool(win32gui.IsWindowVisible(h)))
        except Exception:  # noqa: BLE001 — 그사이 닫힌 창
            continue
        if s > score:
            best, score = h, s
    return best


def open_room(name: str) -> int:
    h = find_room(name)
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
            h = find_room(name)
            if h:
                win32api.SendMessage(edit, win32con.WM_SETTEXT, 0, "")
                return h
    raise RuntimeError(f"'{name}' 카톡방을 못 열었어요 — 방 이름이 정확한지, 카카오톡 채팅 목록에 있는지 확인")


def chat_input(room: int) -> int:
    e = win32gui.FindWindowEx(room, None, "RICHEDIT50W", None)
    if not e:                                           # 카톡 판에 따라 이름(RichEdit20W)이나 깊이가 달라요 → 보이는 것 중 가장 아래 칸
        rs = [c for c in _children(room) if "RICHEDIT" in win32gui.GetClassName(c).upper() and win32gui.IsWindowVisible(c)]
        e = max(rs, key=lambda c: win32gui.GetWindowRect(c)[3], default=0)
    if not e:
        raise RuntimeError("카톡방 입력칸을 못 찾았어요")
    return e


def _key(vk: int) -> None:
    win32api.keybd_event(vk, 0, 0, 0)
    time.sleep(0.05)
    win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)


def _key_scan(vk: int, scan: int) -> None:
    win32api.keybd_event(vk, scan, 0, 0)
    time.sleep(0.05)
    win32api.keybd_event(vk, scan, win32con.KEYEVENTF_KEYUP, 0)


def _combo(mod: int, vk: int) -> None:
    win32api.keybd_event(mod, 0, 0, 0)
    _key(vk)
    win32api.keybd_event(mod, 0, win32con.KEYEVENTF_KEYUP, 0)


def _text_len(e: int) -> int:
    return win32api.SendMessage(e, win32con.WM_GETTEXTLENGTH, 0, 0)


def _pid(h: int) -> int:
    return win32process.GetWindowThreadProcessId(h)[1]


def _wininfo(h: int) -> str:
    if not h:
        return "없음"
    try:
        return f"{win32gui.GetClassName(h)} '{win32gui.GetWindowText(h)[:30]}'"
    except Exception:  # noqa: BLE001
        return str(h)


def _focus_input(room: int, e: int) -> None:
    """카톡방을 맨 앞으로 + 입력칸을 직접 클릭해서 키보드가 입력칸에 가게 해요."""
    _front(room)
    l, t, r, b = win32gui.GetWindowRect(e)
    x, y = (l + r) // 2, (t + b) // 2
    hit = win32gui.WindowFromPoint((x, y))
    if hit == e or hit == room or win32gui.IsChild(room, hit):
        old = win32api.GetCursorPos()
        win32api.SetCursorPos((x, y))
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        time.sleep(0.3)
        win32api.SetCursorPos(old)
    else:                                               # 입력칸이 다른 창에 가려져 있으면 클릭 대신 포커스만
        log(f"입력칸 위에 다른 창이 있어요({_wininfo(hit)}) — 클릭 대신 포커스로")
        me = win32api.GetCurrentThreadId()
        other = win32process.GetWindowThreadProcessId(room)[0]
        try:
            win32process.AttachThreadInput(me, other, True)
            win32gui.SetFocus(e)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                win32process.AttachThreadInput(me, other, False)
            except Exception:  # noqa: BLE001
                pass
    time.sleep(0.3)


def _paste() -> None:
    win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)            # Ctrl+V
    win32api.keybd_event(ord("V"), 0, 0, 0)
    win32api.keybd_event(ord("V"), 0, win32con.KEYEVENTF_KEYUP, 0)
    win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)


def _clip_set(fmt: int, data: object, extra: dict | None = None) -> None:
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:  # noqa: BLE001 — 다른 프로그램이 클립보드를 잡고 있으면 잠깐 기다려요
            time.sleep(0.5)
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(fmt, data)
        for f2, d2 in (extra or {}).items():
            win32clipboard.SetClipboardData(f2, d2)
    finally:
        win32clipboard.CloseClipboard()


def send_text(room: int, text: str) -> None:
    """글은 사진처럼 클립보드에 담아 입력칸에 Ctrl+V로 붙이고 Enter.
    (입력칸에 글자를 직접 꽂으면 화면엔 보여도 카톡이 '빈 칸'으로 여겨 Enter가 안 먹었어요)"""
    e = chat_input(room)
    if _text_len(e):
        win32api.SendMessage(e, win32con.WM_SETTEXT, 0, "")
    _clip_set(win32con.CF_UNICODETEXT, text)
    _focus_input(room, e)
    _paste()
    time.sleep(0.8)                                     # 링크 미리보기가 붙을 시간
    log(f"제목 붙여넣음: 입력칸 {_text_len(e)}자 (보낼 글 {len(text)}자)")
    if _text_len(e) == 0:
        log(f"붙여넣기 뒤에도 입력칸이 비어 있어요(맨 앞 창: {_wininfo(win32gui.GetForegroundWindow())})")
    tries = [
        ("Enter(스캔코드)", lambda: _key_scan(win32con.VK_RETURN, 0x1C)),
        ("Enter(창에 직접)", lambda: _enter(e)),
        ("Enter(글자)", lambda: win32api.PostMessage(e, win32con.WM_CHAR, 0x0D, 0x001C0001)),
        ("Ctrl+Enter", lambda: _combo(win32con.VK_CONTROL, win32con.VK_RETURN)),
    ]
    trail = []
    for label, fire in tries:
        before = _text_len(e)
        if label != "Enter(스캔코드)":
            _focus_input(room, e)
        fire()
        for _ in range(6):
            time.sleep(0.5)
            left = _text_len(e)
            if left == 0 or (before >= 20 and left <= before * 0.2):   # 거의 다 사라졌으면 보내진 것(남은 몇 글자는 지워요)
                if left:
                    _focus_input(room, e)
                    _combo(win32con.VK_CONTROL, ord("A"))
                    _key(win32con.VK_DELETE)
                    time.sleep(0.5)
                    log(f"제목: {label}(으)로 보내짐 — 입력칸에 남은 {left}자는 지웠어요")
                elif trail:
                    log(f"제목: {label}(으)로 보내짐 (앞의 시도: {', '.join(trail)})")
                time.sleep(1.0)
                return
        trail.append(f"{label} {before}→{_text_len(e)}자")
    win32api.SendMessage(e, win32con.WM_SETTEXT, 0, "")
    raise RuntimeError(f"글이 입력칸에 남고 안 보내졌어요 — 시도: {', '.join(trail)} / 맨 앞 창: {_wininfo(win32gui.GetForegroundWindow())}")


def _clip_image(png: bytes) -> None:
    im = Image.open(io.BytesIO(png)).convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "BMP")
    _clip_set(win32clipboard.CF_DIB, buf.getvalue()[14:])   # BMP 파일 머리(14바이트)를 뺀 것 = DIB


def _kakao_windows(pid: int) -> set[int]:
    found: set[int] = set()

    def cb(h: int, _: object) -> bool:
        if win32gui.IsWindowVisible(h) and _pid(h) == pid:
            found.add(h)
        return True

    win32gui.EnumWindows(cb, None)
    return found


def _wait_popup(room: int, before: set[int], timeout: float) -> int | None:
    """붙여넣기 뒤 새로 뜬 카톡 창(사진 보내기 확인 창)을 기다려요. 맨 앞이 아니어도 찾아요."""
    pid, t0 = _pid(room), time.time()
    while time.time() - t0 < timeout:
        fg = win32gui.GetForegroundWindow()
        if fg and fg != room and fg not in before and win32gui.IsWindowVisible(fg) and _pid(fg) == pid:
            return fg
        new = [h for h in _kakao_windows(pid) - before if h != room]
        if new:
            return new[0]
        time.sleep(0.3)
    return None


def send_image(room: int, png: bytes, name: str) -> bool:
    """사진 한 장. 확인 창을 찾으면 거기서 Enter, 못 찾으면 입력칸에서 Enter. 확인 창을 봤으면 True."""
    _clip_image(png)
    e = chat_input(room)
    if _text_len(e):
        win32api.SendMessage(e, win32con.WM_SETTEXT, 0, "")     # 입력칸에 남은 글이 섞이지 않게
    before = _kakao_windows(_pid(room))
    _focus_input(room, e)
    _paste()
    pop = _wait_popup(room, before, 15)                 # 큰 사진은 확인 창이 늦게 떠요
    if pop:
        log(f"{name}: 확인 창 {_wininfo(pop)}")
        time.sleep(0.8)
        if win32gui.GetForegroundWindow() != pop:
            try:
                _front(pop)
            except RuntimeError:
                pass
        _key(win32con.VK_RETURN)                        # 확인 창에서 Enter = 전송
        t0 = time.time()
        while time.time() - t0 < 30 and win32gui.IsWindow(pop) and win32gui.IsWindowVisible(pop):
            time.sleep(0.3)
        if win32gui.IsWindow(pop) and win32gui.IsWindowVisible(pop):
            log(f"{name}: Enter를 눌러도 확인 창이 안 닫혔어요")
    else:                                               # 확인 창 없이 입력칸에 붙는 판일 수도 있어요
        log(f"{name}: 확인 창을 못 찾음(맨 앞 창: {_wininfo(win32gui.GetForegroundWindow())}, 입력칸 글자 {_text_len(e)}) — 입력칸에서 Enter")
        _focus_input(room, e)
        _key(win32con.VK_RETURN)
    time.sleep(4.0 + len(png) / 400_000)                # 올라가는 시간(큰 사진일수록 길게)
    return bool(pop)


def _clip_files(paths: list[str]) -> None:
    """탐색기에서 파일 여러 개를 '복사'한 것과 같은 상태(CF_HDROP + 복사 표시)로 클립보드에 담아요."""
    head = struct.pack("<IiiII", 20, 0, 0, 0, 1)        # DROPFILES: 이름 시작 위치 20, 좌표 0,0, 유니코드
    body = ("\0".join(paths) + "\0\0").encode("utf-16-le")
    effect = win32clipboard.RegisterClipboardFormat("Preferred DropEffect")
    _clip_set(win32con.CF_HDROP, head + body, {effect: struct.pack("<I", 1)})   # 1 = 복사


def _children(h: int) -> list[int]:
    out: list[int] = []
    try:
        win32gui.EnumChildWindows(h, lambda c, _: out.append(c) or True, None)
    except Exception:  # noqa: BLE001
        pass
    return out


def _new_window(pid: int, before: set[int], timeout: float, cls: str | None = None) -> int | None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        for h in _kakao_windows(pid) - before:
            if cls is None or win32gui.GetClassName(h) == cls:
                return h
        time.sleep(0.3)
    return None


def _confirm(pop: int, label: str, total: int) -> bool:
    """카톡 확인 창에서 Enter → 닫히면 True."""
    log(f"묶음({label}): 확인 창 {_wininfo(pop)}")
    time.sleep(1.0)                                     # 미리보기가 다 그려질 때까지
    if win32gui.GetForegroundWindow() != pop:
        try:
            _front(pop)
        except RuntimeError:
            pass
    _key(win32con.VK_RETURN)
    t0 = time.time()
    while time.time() - t0 < 60 and win32gui.IsWindow(pop) and win32gui.IsWindowVisible(pop):
        time.sleep(0.5)
    if win32gui.IsWindow(pop) and win32gui.IsWindowVisible(pop):
        log(f"묶음({label}): Enter를 눌러도 확인 창이 안 닫혀서 닫아요")
        _key(win32con.VK_ESCAPE)
        time.sleep(1.5)
        return False
    time.sleep(2.0)                                     # 묶음 뒤엔 보낼 게 없어서 조금만(올리기는 카톡이 이어서 해요)
    return True


def _bundle_by_paste(room: int, paths: list[str], total: int) -> bool:
    """① 파일 여러 개를 복사한 상태로 카톡방에 Ctrl+V."""
    _clip_files(paths)
    e = chat_input(room)
    before = _kakao_windows(_pid(room))
    _focus_input(room, e)
    _paste()
    pop = _wait_popup(room, before, 12)
    if not pop:
        log(f"묶음(붙여넣기): 반응 없음(맨 앞 창: {_wininfo(win32gui.GetForegroundWindow())}, 입력칸 {_text_len(e)}자)")
        if _text_len(e):
            win32api.SendMessage(e, win32con.WM_SETTEXT, 0, "")
        return False
    return _confirm(pop, "붙여넣기", total)


def _bundle_by_dialog(room: int, folder: str, names: list[str], total: int) -> bool:
    """② 카톡방에서 Ctrl+T(파일 보내기) → 열기 창에 폴더 → 파일 이름들("a.png" "b.png" …)을 넣고 열기."""
    pid = _pid(room)
    e = chat_input(room)
    before = _kakao_windows(pid)
    _focus_input(room, e)
    _combo(win32con.VK_CONTROL, ord("T"))
    dlg = _new_window(pid, before, 8, "#32770")
    if not dlg:
        other = [h for h in _kakao_windows(pid) - before]
        log(f"묶음(파일 보내기): Ctrl+T 뒤 열기 창이 안 떴어요(새 창: {', '.join(_wininfo(h) for h in other) or '없음'})")
        for _ in other:
            _key(win32con.VK_ESCAPE)
        return False
    log(f"묶음(파일 보내기): 열기 창 {_wininfo(dlg)}")
    time.sleep(1.0)
    edit = None
    for c in _children(dlg):                            # 파일 이름 칸 = ComboBoxEx32 > ComboBox > Edit
        try:
            if win32gui.GetClassName(c) == "Edit":
                par = win32gui.GetParent(c)
                if win32gui.GetClassName(par) == "ComboBox" and win32gui.GetClassName(win32gui.GetParent(par)) == "ComboBoxEx32":
                    edit = c
                    break
        except Exception:  # noqa: BLE001
            continue
    ok_btn = win32gui.GetDlgItem(dlg, 1)                # '열기' 버튼(IDOK)
    if not edit or not ok_btn:
        log("묶음(파일 보내기): 열기 창에서 파일 이름 칸·열기 버튼을 못 찾아 닫아요")
        win32api.PostMessage(dlg, win32con.WM_CLOSE, 0, 0)
        return False
    win32api.SendMessage(edit, win32con.WM_SETTEXT, 0, folder)          # 먼저 폴더로 이동
    time.sleep(0.3)
    win32api.PostMessage(ok_btn, win32con.BM_CLICK, 0, 0)
    time.sleep(1.5)
    if not win32gui.IsWindow(dlg):
        log("묶음(파일 보내기): 폴더를 넣자 열기 창이 닫혔어요")
        return False
    win32api.SendMessage(edit, win32con.WM_SETTEXT, 0, " ".join(f'"{n}"' for n in names))
    time.sleep(0.3)
    before2 = _kakao_windows(pid)
    win32api.PostMessage(ok_btn, win32con.BM_CLICK, 0, 0)
    t0 = time.time()
    while time.time() - t0 < 10 and win32gui.IsWindow(dlg) and win32gui.IsWindowVisible(dlg):
        time.sleep(0.3)
    if win32gui.IsWindow(dlg) and win32gui.IsWindowVisible(dlg):
        log("묶음(파일 보내기): 열기를 눌러도 창이 안 닫혀서 닫아요")
        win32api.PostMessage(dlg, win32con.WM_CLOSE, 0, 0)
        return False
    pop = _new_window(pid, before2 - {dlg}, 10)
    if pop and pop != dlg:
        return _confirm(pop, "파일 보내기", total)
    log("묶음(파일 보내기): 확인 창 없이 바로 보낸 것 같아요")
    time.sleep(2.0)
    return True


def send_bundle(room: int, pics: list[tuple[str, bytes]]) -> bool:
    """사진 전부를 카톡 '묶음 사진' 한 번으로. ① Ctrl+T 파일 보내기 → ② 파일 붙여넣기. 둘 다 안 되면 False(한 장씩)."""
    folder = os.path.join(HERE, "pics")
    os.makedirs(folder, exist_ok=True)
    for old in os.listdir(folder):
        try:
            os.remove(os.path.join(folder, old))
        except OSError:
            pass
    paths = []
    for n, b in pics:
        path = os.path.join(folder, n)
        with open(path, "wb") as f:
            f.write(b)
        paths.append(path)
    total = sum(len(b) for _, b in pics)
    e = chat_input(room)
    if _text_len(e):
        win32api.SendMessage(e, win32con.WM_SETTEXT, 0, "")
    if _bundle_by_dialog(room, folder, [n for n, _ in pics], total):   # 12/22 시험에서 된 길을 먼저(붙여넣기는 반응 없었어요)
        return True
    if _bundle_by_paste(room, paths, total):
        return True
    log("묶음이 안 돼서 한 장씩 보낼게요")
    return False


TASK = "ValueChainBoard_KakaoSend"
TIMES = ("10:02", "15:02")                                          # 사진은 10:00·15:00에 찍어 3~6분 뒤 올라와요 → 일찍 켜서 20초마다 봐요


def install() -> int:
    """윈도우 작업 스케줄러에 평일 10:02 · 15:02 두 번 등록(이미 있으면 바꿔요). PC가 늦게 켜지면 켜지는 대로 한 번."""
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(exe):
        exe = sys.executable
    me = os.path.abspath(__file__)
    trig = ", ".join(f"(New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At {t})" for t in TIMES)
    ps = (f"$a = New-ScheduledTaskAction -Execute '{exe}' -Argument '\"{me}\"' -WorkingDirectory '{HERE}'; "
          f"$t = @({trig}); "
          "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1) "
          "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; "
          f"Register-ScheduledTask -TaskName '{TASK}' -Action $a -Trigger $t -Settings $s -Force | Out-Null")
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                       capture_output=True, text=True)
    if r.returncode:
        log(f"자동 실행 등록 실패: {(r.stderr or r.stdout).strip()[-300:]}")
        return 1
    log(f"자동 실행 등록: 평일 {' · '.join(TIMES)} (작업 이름 {TASK})")
    return 0


class ui_lock:
    """카톡 창은 한 번에 한 프로그램만 만져요(사진 전송기 ↔ 카톡봇). 윈도우 뮤텍스라 프로그램이 죽으면 저절로 풀려요."""

    def __init__(self, wait_s: float = 300):
        self.wait = int(wait_s * 1000)
        self.h = None

    def __enter__(self):
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        self.k32, self.h = k32, ctypes.c_void_p(k32.CreateMutexW(None, False, "ValueChainBoard_KakaoUI"))
        if k32.WaitForSingleObject(self.h, self.wait) not in (0, 0x80):      # 0x80 = 앞 프로그램이 풀지 않고 꺼짐
            k32.CloseHandle(self.h)
            raise RuntimeError("다른 프로그램이 카톡 창을 쓰는 중이에요")
        return self

    def __exit__(self, *_):
        self.k32.ReleaseMutex(self.h)
        self.k32.CloseHandle(self.h)


def main() -> int:
    args = set(sys.argv[1:])
    log(f"시작 (판 {VERSION})")
    if "--install" in args:
        return install()
    now_ = dt.datetime.now(KST)
    # 14:50 뒤에 돌면 3시 사진(날짜-1500 폴더), 그 전이면 10시 사진(PC가 늦게 켜져 10시 몫이 늦게 돌아도 10시 사진)
    day = now_.strftime("%Y-%m-%d") + ("-1500" if (now_.hour, now_.minute) >= (14, 50) else "")
    for i, a in enumerate(sys.argv[1:], 1):              # --day 2026-12-22-test → 그 폴더 사진으로 시험
        if a == "--day" and i + 1 < len(sys.argv) and re.fullmatch(r"[0-9A-Za-z_-]+", sys.argv[i + 1]):
            day = sys.argv[i + 1]
            log(f"시험: {day} 폴더 사진으로 보내요")
    mark = os.path.join(HERE, f"sent_{day}.txt")
    try:
        if "--test" in args:
            with ui_lock():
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
        with ui_lock():
            room = open_room(ROOM)
            names = " · ".join(n.rsplit(".", 1)[0].split("_", 1)[-1] for n, _ in pics)
            try:
                send_text(room, f"📸 {stamp} 신고가 보드 {len(pics)}장 — {names} · {APP}")
                log("제목 보냄")
            except RuntimeError as e:                       # 제목이 안 가도 사진은 보내요
                log(f"제목 실패(사진은 계속): {e}")
            bundled = False
            if BUNDLE and "--each" not in args and len(pics) > 1:
                try:
                    bundled = send_bundle(room, pics)
                except Exception as e:  # noqa: BLE001
                    log(f"묶음 실패(한 장씩 보낼게요): {type(e).__name__}: {e}")
            unsure = 0
            if bundled:
                log(f"묶음으로 보냄: {', '.join(n for n, _ in pics)}")
            else:
                for n, b in pics:
                    ok = send_image(room, b, n)
                    unsure += not ok
                    log(f"보냄: {n}" + ("" if ok else " (확인 창은 못 봄 — 방에 올라갔는지 봐 주세요)"))
        with open(mark, "w", encoding="utf-8") as f:
            f.write(stamp)
        for old in os.listdir(HERE):                    # 오래된 표시 파일 정리
            if old.startswith("sent_") and old < f"sent_{day}" and old.endswith(".txt"):
                try:
                    os.remove(os.path.join(HERE, old))
                except OSError:
                    pass
        log(f"완료 {len(pics)}장" + (f" (그중 {unsure}장은 확인 창을 못 봤어요)" if unsure else ""))
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"실패: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
