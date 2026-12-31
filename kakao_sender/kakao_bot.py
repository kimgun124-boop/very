"""🤖 카톡방 포트폴리오 봇 (윈도우 PC 전용).

'시황 및 정보 전달 카톡방'에 "삼성전자 70000원 10주 매수"처럼 적으면 이름별 장부에 기록하고 평단·손절가·익절가를 답장해요.
  1. 카톡방 화면이 바뀌었을 때만 대화 글을 복사해 읽어요(복사하기 전 클립보드 글은 되돌려 놓아요).
  2. 새로 올라온 글 중 매매 글·명령만 골라 ports.py로 기록(GitHub ports 브랜치, 암호화) → 보드 앱 '포트폴리오' 탭에 같이 보여요.
  3. 답장은 이 PC에 로그인된 카카오톡 계정 이름으로 올라가요.

쓰는 법: python kakao_bot.py --setup   → 이름·GitHub 토큰 넣기(처음 한 번)
         python kakao_bot.py --check   → 방 읽기·장부 열기가 되는지 점검(방에 글을 올리지 않아요)
         python kakao_bot.py --pin     → 앱 비밀번호 바꾸기
         python kakao_bot.py --install → 윈도우에 로그인하면 저절로 켜지게 등록 + 지금 켜기
         python kakao_bot.py           → 봇 돌리기
기록: kakao_bot.log
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]           # zip이면 같은 폴더, 저장소면 바로 위 폴더의 ports.py

import win32api
import win32clipboard
import win32con
import win32crypt
import win32gui
import win32process
import win32ui

try:                                                   # 학교·회사 보안 프로그램의 인증서도 윈도우가 믿으면 같이 믿어요
    import truststore
    truststore.inject_into_ssl()
except Exception:  # noqa: BLE001
    pass

import chatlog
import kakao_send as ks
import ports

ports.USE_PACK = True                                  # 네이버가 막힌 PC에서는 아침 묶음으로 종목·일봉을 찾아요

VERSION = "2026-12-31a"
CONF, STATE = os.path.join(HERE, "bot_config.json"), os.path.join(HERE, "bot_state.json")
ks.LOG = os.path.join(HERE, "kakao_bot.log")
log = ks.log
TASK = "ValueChainBoard_KakaoBot"
POLL = 3                                               # 몇 초마다 방 화면이 바뀌었는지 볼지
FORCE = 60                                             # 화면을 못 찍을 때는 이 간격으로만 읽어요
RECHECK = 600                                          # 화면이 그대로여도 10분에 한 번은 읽어요(놓친 글 확인)
ASK_OLD = 10                                           # 이보다 오래된(분) "포트"·"도움말"에는 뒤늦게 답하지 않아요(다른 PC가 이미 답했을 수 있음)
MAX_BATCH = 20                                         # 한 번에 처리할 새 글 수(꺼져 있던 사이 쌓인 글 포함)


def _json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(path: str, d: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# 토큰은 이 윈도우 계정으로만 풀 수 있게 잠가서 저장해요(DPAPI)
def _lock(s: str) -> str:
    return win32crypt.CryptProtectData(s.encode(), "very-kakao-bot", None, None, None, 0).hex()


def _unlock(h: str) -> str:
    return win32crypt.CryptUnprotectData(bytes.fromhex(h), None, None, None, 0)[1].decode()


def find_token(text: str) -> str:
    """복사한 글에서 GitHub 토큰만 골라요. GITHUB_TOKEN 줄이 있으면 그 값을, 없으면 하나뿐인 토큰을 써요."""
    t = r"(github_pat_\w{20,}|gh[pousr]_\w{20,})"
    m = re.search(r"^\s*GITHUB_TOKEN\s*=\s*[\"']?" + t, text or "", re.M)
    if m:
        return m[1]
    found = set(re.findall(t, text or ""))
    return found.pop() if len(found) == 1 else ""


def wait_token(limit: int = 600) -> str:
    """사용자가 토큰을 복사할 때까지 기다렸다 읽고, 클립보드에서 지워요. 화면·기록에는 남기지 않아요."""
    t0 = time.time()
    while time.time() - t0 < limit:
        try:
            tok = find_token(_clip_read().get(win32con.CF_UNICODETEXT) or "")
        except Exception:  # noqa: BLE001 — 클립보드가 바쁘면 다시
            tok = ""
        if tok:
            ks._clip_set(win32con.CF_UNICODETEXT, "")
            return tok
        time.sleep(1)
    return ""


def setup() -> int:
    c = _json(CONF)
    names = ", ".join(c.get("people") or {})
    print("\n[1/2] 장부를 나눌 이름 (쉼표로 구분)")
    got = input(f"  이름{f' [그대로 두려면 Enter: {names}]' if names else ''}: ").strip()
    if got:
        old = c.get("people") or {}
        c["people"] = {n: old.get(n, {"aliases": []}) for n in (x.strip().replace(" ", "") for x in got.split(",")) if n}
    if not c.get("people"):
        print("이름이 필요해요.")
        return 1
    print("  카톡 프로필 이름이 위 이름과 다르면 적어 주세요. 같으면 그냥 Enter")
    for n, v in c["people"].items():
        a = input(f"  {n}의 카톡 이름 [{', '.join(v.get('aliases') or []) or '같음'}]: ").strip()
        if a:
            v["aliases"] = [x.strip() for x in a.split(",") if x.strip()]
    tok = ""
    if not c.get("token") or input("\n[2/2] 저장된 토큰을 그대로 쓰려면 Enter, 바꾸려면 1: ").strip() == "1":
        print("\n[2/2] GitHub 토큰 — 복사만 하면 여기서 저절로 읽어요")
        print("  1. 지금 열리는 페이지에서 hyoseok 앱 오른쪽 점 세 개(⋮) → Settings → Secrets")
        print("  2. GITHUB_TOKEN 이 있는 줄을 마우스로 긁어 Ctrl+C (줄 전체를 복사해도 돼요)")
        print("  복사를 기다리는 중이에요... (최대 10분, 그만두려면 이 창을 닫으세요)")
        webbrowser.open("https://share.streamlit.io/")
        tok = wait_token()
        if not tok:
            print("  복사된 토큰을 못 찾았어요. 봇_설치.bat을 다시 실행해 주세요.")
            return 1
        print("  토큰을 받았어요. 확인하는 중...")
    if tok:
        olds = [ports.key_from_token(_unlock(c["token"]))] if c.get("token") else []
        try:
            r = ports.Remote(tok, olds)

            def put(store):
                for n, v in c["people"].items():            # 다른 PC에서 정한 카톡 이름은 그대로 물려받아요
                    if not v.get("aliases"):
                        v["aliases"] = (store["people"].get(n) or {}).get("aliases") or []
                store["people"] = {**store["people"], **c["people"]}
                store["saved"] = ports.now_kst().isoformat()       # 쓰기 권한까지 확인
            r.update(put)
        except ports.StoreError as e:
            print(f"  안 됐어요: {e}")
            return 1
        c["token"] = _lock(tok)
    if not c.get("token"):
        print("토큰이 필요해요.")
        return 1
    _save(CONF, c)
    print("\n설정을 저장했어요.")
    return 0


# ───────────── 카톡방 읽기 ─────────────
_WAY: dict = {}                                        # 이 방에서 실제로 글이 복사된 칸과 방법 {room, h, front}


def tree(room: int) -> str:
    """방 창의 칸 구조(글 내용은 넣지 않아요) — 카톡 판이 달라 안 될 때 고치는 데 써요."""
    out = []
    for c in [room, *ks._children(room)]:
        try:
            l, t, r, b = win32gui.GetWindowRect(c)
            out.append(f"{win32gui.GetClassName(c)}[{r - l}x{b - t}@{l},{t}{'' if win32gui.IsWindowVisible(c) else ' 숨음'}]"
                       f"<{win32gui.GetClassName(win32gui.GetParent(c)) if c != room and win32gui.GetParent(c) else '-'}")
        except Exception:  # noqa: BLE001
            pass
    return " | ".join(out)


def list_candidates(room: int) -> list[int]:
    """대화 목록일 만한 칸을 그럴듯한 순서로: 이름에 ListControl → 스크롤 막대가 붙은 칸 → 큰 칸 → 창 자체."""
    def size(h: int) -> int:
        l, t, r, b = win32gui.GetWindowRect(h)
        return (r - l) * (b - t)
    rows = []
    for c in ks._children(room):
        try:
            n = win32gui.GetClassName(c)
            if not win32gui.IsWindowVisible(c) or "EDIT" in n.upper():
                continue
            if "Scroll" in n:
                par = win32gui.GetParent(c)
                if par and par != room:
                    rows.append((1, -size(par), par))
                rows.append((3, -size(c), c))
            else:
                rows.append((0 if "ListControl" in n else 2, -size(c), c))
        except Exception:  # noqa: BLE001
            continue
    return list(dict.fromkeys([h for *_, h in sorted(rows)] + [room]))


def chat_list(room: int) -> int:
    if _WAY.get("room") == room and win32gui.IsWindow(_WAY["h"]):
        return _WAY["h"]
    return list_candidates(room)[0]


def picture_hash(h: int) -> str | None:
    """대화 목록 화면의 지문. 화면이 그대로면 복사하지 않으려고 써요. 못 찍으면 None."""
    l, t, r, b = win32gui.GetClientRect(h)
    w, hh = r - l, b - t
    if w <= 0 or hh <= 0:
        return None
    dc0 = win32gui.GetWindowDC(h)
    src = mem = bmp = None
    try:
        src = win32ui.CreateDCFromHandle(dc0)
        mem = src.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(src, w, hh)
        mem.SelectObject(bmp)
        if not ctypes.windll.user32.PrintWindow(h, mem.GetSafeHdc(), 2):
            return None
        bits = bmp.GetBitmapBits(True)
        return None if len(set(bits[::997])) <= 1 else hashlib.md5(bits).hexdigest()
    except Exception:  # noqa: BLE001 — 못 찍으면 FORCE 간격으로 읽어요
        return None
    finally:
        if bmp:
            win32gui.DeleteObject(bmp.GetHandle())
        if mem:
            mem.DeleteDC()
        if src:
            src.DeleteDC()
        win32gui.ReleaseDC(h, dc0)


def _ctrl_key(h: int, vk: int) -> None:
    """창을 앞으로 가져오지 않고 그 칸에만 Ctrl+키를 보내요."""
    u = ctypes.windll.user32
    me, other = win32api.GetCurrentThreadId(), win32process.GetWindowThreadProcessId(h)[0]
    scan = win32api.MapVirtualKey(vk, 0)
    old, new = (ctypes.c_ubyte * 256)(), (ctypes.c_ubyte * 256)()
    win32process.AttachThreadInput(me, other, True)
    try:
        u.GetKeyboardState(old)
        ctypes.memmove(new, old, 256)
        new[win32con.VK_CONTROL] |= 0x80
        u.SetKeyboardState(new)
        time.sleep(0.02)
        win32api.PostMessage(h, win32con.WM_KEYDOWN, vk, 1 | scan << 16)
        time.sleep(0.05)
        win32api.PostMessage(h, win32con.WM_KEYUP, vk, 0xC0000001 | scan << 16)
        time.sleep(0.1)
    finally:
        u.SetKeyboardState(old)
        win32process.AttachThreadInput(me, other, False)


KEEP = (win32con.CF_UNICODETEXT, win32con.CF_HDROP, win32con.CF_DIB)


def _clip_read() -> dict:
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    else:
        raise RuntimeError("클립보드를 다른 프로그램이 쓰는 중이에요")
    out = {}
    try:
        for f in KEEP:
            if win32clipboard.IsClipboardFormatAvailable(f):
                try:
                    d = win32clipboard.GetClipboardData(f)
                    if f == win32con.CF_HDROP:
                        d = None if not d else ("files", list(d))
                    out[f] = d
                except Exception:  # noqa: BLE001
                    pass
    finally:
        win32clipboard.CloseClipboard()
    return out


def _clip_restore(old: dict) -> None:
    try:
        h = old.get(win32con.CF_HDROP)
        if h:
            ks._clip_files(h[1])
        elif old.get(win32con.CF_UNICODETEXT) is not None:
            ks._clip_set(win32con.CF_UNICODETEXT, old[win32con.CF_UNICODETEXT])
        elif old.get(win32con.CF_DIB) is not None:
            ks._clip_set(win32con.CF_DIB, old[win32con.CF_DIB])
    except Exception as e:  # noqa: BLE001
        log(f"클립보드 되돌리기 실패: {e}")


def _front_copy(room: int, h: int) -> None:
    """뒤에서 복사가 안 되는 판: 방을 잠깐 앞으로 가져와 대화 칸 왼쪽 가장자리를 누르고 진짜 키로 복사해요."""
    ks._front(room)
    l, t, r, b = win32gui.GetWindowRect(h)
    e = ks.chat_input(room)
    b = min(b, win32gui.GetWindowRect(e)[1] - 10)       # 입력칸보다 위쪽만
    x, y = l + 6, t + (b - t) * 2 // 3
    hit = win32gui.WindowFromPoint((x, y))
    if hit != room and not win32gui.IsChild(room, hit):
        raise RuntimeError("대화창이 다른 창에 가려져 있어요")
    old = win32api.GetCursorPos()
    win32api.SetCursorPos((x, y))
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    time.sleep(0.2)
    win32api.SetCursorPos(old)
    if win32gui.GetForegroundWindow() != room:          # 다른 창에 Ctrl+A가 들어가지 않게
        raise RuntimeError("카톡방이 앞으로 오지 않았어요")
    ks._combo(win32con.VK_CONTROL, ord("A"))
    time.sleep(0.2)
    ks._combo(win32con.VK_CONTROL, ord("C"))


def _copy(room: int, h: int, front: bool) -> str:
    """한 칸에서 한 가지 방법으로 복사해 본 글(안 되면 빈 글). 클립보드는 되돌려 놓아요."""
    old = _clip_read()
    seq = ctypes.windll.user32.GetClipboardSequenceNumber
    s0 = seq()
    try:
        if front:
            _front_copy(room, h)
        else:
            _ctrl_key(h, ord("A"))
            _ctrl_key(h, ord("C"))
        for _ in range(15):
            if seq() != s0:
                time.sleep(0.15)
                return _clip_read().get(win32con.CF_UNICODETEXT) or ""
            time.sleep(0.1)
        return ""
    finally:
        if seq() != s0:
            _clip_restore(old)


def read_room(room: int) -> str:
    day = ports.now_kst().strftime("%Y-%m-%d")
    if _WAY.get("room") == room and win32gui.IsWindow(_WAY["h"]):
        raw = _copy(room, _WAY["h"], _WAY["front"])
        if chatlog.parse_chat(raw, day):
            return raw
        _WAY.clear()                                    # 되던 방법이 안 되면 처음부터 다시 찾아요
    cands = list_candidates(room)
    got = []
    for front in (False, True):
        for h in cands[:2] if front else cands[:6]:
            try:
                raw = _copy(room, h, front)
            except Exception as e:  # noqa: BLE001
                got.append(f"{win32gui.GetClassName(h)}: {e}")
                continue
            if chatlog.parse_chat(raw, day):
                _WAY.update(room=room, h=h, front=front)
                log(f"대화 읽는 방법: {win32gui.GetClassName(h)} · {'방을 잠깐 앞으로 가져와서' if front else '뒤에서 조용히'}")
                return raw
            got.append(f"{win32gui.GetClassName(h)}{'(앞)' if front else ''}: {len(raw)}자"
                       + (f" 모양 {_shape(raw)}" if raw else ""))
    raise RuntimeError(f"대화 글이 복사되지 않았어요 — 해 본 것: {' / '.join(got)} — 창 구조: {tree(room)}")


def _shape(raw: str) -> str:
    """복사된 글의 모양만(글자는 가려서) 기록해요: 한글 → 가, 영문 → a, 숫자 → 0."""
    s = re.sub(r"[가-힣]+", "가", " ⏎ ".join(raw.splitlines()[:4]))
    return re.sub(r"\d+", "0", re.sub(r"[A-Za-z]+", "a", s))[:120]


def get_room() -> int:
    """방 창 찾기(없으면 열기). 작게 내려 두었으면 앞으로 가져오지 않고 펴기만 해요."""
    room = ks.open_room(ks.ROOM)
    if win32gui.IsIconic(room):
        win32gui.ShowWindow(room, win32con.SW_SHOWNOACTIVATE)
        time.sleep(0.5)
    return room


# ───────────── 돌리기 ─────────────
def load_conf() -> tuple[dict, ports.Remote]:
    c = _json(CONF)
    if not c.get("token") or not c.get("people"):
        raise SystemExit("설정이 아직 없어요. 봇_설치.bat을 먼저 실행하세요.")
    return c, ports.Remote(_unlock(c["token"]))


def set_pin(remote) -> None:
    """앱에서 포트폴리오·내 보유를 여는 간편 비밀번호. 해시만 암호화된 장부에 저장해요."""
    print("\n앱에서 포트폴리오와 내 보유를 여는 비밀번호를 정해 주세요 (4자 이상, 나중에 하려면 그냥 Enter)")
    while True:
        pw = input("  새 비밀번호: ").strip()
        if not pw:
            return
        if len(pw) >= 4:
            break
        print("  4자 이상으로 넣어 주세요.")
    rec = ports.pin_hash(pw)
    remote.update(lambda s: s.update(pin=rec))
    log("앱 비밀번호를 저장했어요")


def check() -> int:
    ok = True
    try:
        c, remote = load_conf()
        store, _ = remote.load()
        log(f"장부 열기 OK: 이름 {', '.join(c['people'])} · 기록 {len(store['trades'])}건")
        if not store.get("pin") and sys.stdin and sys.stdin.isatty():
            set_pin(remote)
    except (Exception, SystemExit) as e:  # noqa: BLE001
        log(f"장부 열기 실패: {e}")
        ok = False
    try:
        with ks.ui_lock(30):
            room = get_room()
            msgs = chatlog.parse_chat(read_room(room), ports.now_kst().strftime("%Y-%m-%d"))
            shot = picture_hash(chat_list(room))
        if not msgs:
            raise RuntimeError("글을 한 개도 못 나눴어요(복사된 모양이 달라요)")
        log(f"방 읽기 OK: 글 {len(msgs)}개 · 화면 바뀜 감지 {'OK' if shot else '안 됨(1분마다 읽어요)'}")
        log(f"방에서 보이는 이름: {', '.join(sorted({m['who'] for m in msgs}))}")
    except Exception as e:  # noqa: BLE001
        log(f"방 읽기 실패: {type(e).__name__}: {e}")
        ok = False
    try:
        ports.pack_thru = ""
        hit, bars = ports.search("삼성전자")[0], ports.fetch_bars("005930")
        log(f"종목 검색 OK: {hit} · 일봉 {len(bars)}개" + (f" · 네이버가 막혀 있어 {ports.pack_thru} 종가 묶음을 써요" if ports.pack_thru else ""))
    except Exception as e:  # noqa: BLE001
        log(f"종목 검색 실패: {e}")
        ok = False
    print("\n전부 통과했어요." if ok else "\n안 된 항목이 있어요. kakao_bot.log 내용을 Claude에게 보여 주세요.")
    return 0 if ok else 1


def run() -> int:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW(None, False, "ValueChainBoard_KakaoBot_One")
    if ctypes.get_last_error() == 183:                 # 이미 켜져 있음
        return 0
    c, remote = load_conf()
    log(f"봇 시작 (판 {VERSION} · 계산 {ports.PORTS_VERSION})")
    st = _json(STATE)
    todo, out = st.get("todo") or [], st.get("out") or []      # 아직 처리 못 한 글 / 아직 못 보낸 답장
    seen, last_err, err_at = None, "", 0.0
    read_at = 0.0

    def keep():
        _save(STATE, {"tail": st.get("tail") or [], "todo": todo, "out": out})

    while True:
        try:
            if not todo and not out:
                room = get_room()
                pic = picture_hash(chat_list(room))
                gap = FORCE if pic is None else RECHECK if pic == seen else 0
                if time.time() - read_at < gap:
                    time.sleep(POLL)
                    continue
                with ks.ui_lock(60):
                    raw = read_room(room)
                    time.sleep(0.3)
                    seen = picture_hash(chat_list(room))       # 전체 선택된 모습을 기준으로 삼아요
                read_at = time.time()
                msgs = chatlog.parse_chat(raw, ports.now_kst().strftime("%Y-%m-%d"))
                if msgs:
                    new = chatlog.new_messages(st.get("tail"), msgs)
                    if new is None:
                        log(f"기준을 새로 잡았어요(글 {len(msgs)}개) — 지금부터 올라오는 글만 봐요")
                        new = []
                    st["tail"] = chatlog.tail(msgs)
                    fresh = []
                    for m in new:
                        cmd = ports.parse(m["text"], c["people"]) if m["date"] else None
                        if cmd and not (cmd["cmd"] in ("port", "all", "help") and (chatlog.age_min(m, ports.now_kst()) or 0) > ASK_OLD):
                            fresh.append(m)
                    if len(fresh) > MAX_BATCH:
                        log(f"새 매매 글이 {len(fresh)}개라 최근 {MAX_BATCH}개만 처리해요")
                    todo.extend(fresh[-MAX_BATCH:])
                    keep()
            while todo:
                m = todo[0]
                try:
                    ports.pack_thru = ""
                    ans = ports.handle(remote, c["people"], m["who"], m["text"], m["date"], m["clock"])
                except ports.StoreError:               # 인터넷·GitHub 문제: 글을 남겨 두고 잠시 뒤 다시
                    raise
                except Exception as e:  # noqa: BLE001 — 글 하나 때문에 봇 전체가 막히지 않게
                    log(f"처리 오류({type(e).__name__}: {e}) — {m['text']}")
                    ans = f"{ports.BOT} 이 글을 처리하다 오류가 났어요. 기록되지 않았을 수 있으니 '포트'로 확인해 주세요"
                if ans and ports.pack_thru:
                    ans += f"\n※ 이 PC는 네이버가 막혀 {ports.pack_thru[5:].replace('-', '/')} 종가로 계산했어요"
                log(f"처리: {m['who']} — {m['text']} → {(ans or '대답 없음').splitlines()[0]}")
                todo.pop(0)
                if ans:
                    out.append(ans)
                keep()
            while out:
                with ks.ui_lock(60):
                    ks.send_text(get_room(), out[0])
                out.pop(0)
                keep()
            last_err = ""
            time.sleep(POLL)
        except Exception as e:  # noqa: BLE001 — 인터넷·화면 잠금·카톡 꺼짐: 기록만 남기고 다시 해요
            msg = f"{type(e).__name__}: {e}"
            if msg != last_err or time.time() - err_at > 1800:
                log(f"잠시 멈춤, 다시 해 볼게요 — {msg}")
                last_err, err_at = msg, time.time()
            time.sleep(20)


def install() -> int:
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = exe if os.path.exists(exe) else sys.executable
    q = lambda s: s.replace("'", "''")  # noqa: E731
    ps = (f"$a = New-ScheduledTaskAction -Execute '{q(exe)}' -Argument '\"{q(os.path.abspath(__file__))}\"' -WorkingDirectory '{q(HERE)}'; "
          "$t = @((New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME), "           # 로그인하면 켜고, 10분마다 꺼졌으면 다시 켜요
          "(New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 10))); "
          "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries "
          "-DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1); "
          f"Stop-ScheduledTask -TaskName '{TASK}' -ErrorAction SilentlyContinue; "
          f"Register-ScheduledTask -TaskName '{TASK}' -Action $a -Trigger $t -Settings $s -Force -ErrorAction Stop | Out-Null; "
          f"Start-ScheduledTask -TaskName '{TASK}' -ErrorAction Stop")
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps], capture_output=True, text=True)
    if r.returncode:
        log(f"봇 자동 실행 등록 실패: {(r.stderr or r.stdout).strip()[-300:]}")
        return 1
    log("봇을 켰어요. 앞으로 PC를 켜고 윈도우에 로그인하면 저절로 켜지고, 꺼지면 10분 안에 다시 켜져요")
    return 0


if __name__ == "__main__":
    a = set(sys.argv[1:])
    if "--pin" in a:
        set_pin(load_conf()[1])
        sys.exit(0)
    sys.exit(setup() if "--setup" in a else check() if "--check" in a else install() if "--install" in a else run())
