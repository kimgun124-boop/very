"""🛡️ 보안관 — 앱 전체(모든 접속자)가 같이 쓰는 방어 규칙.

암호화·비밀번호 저장은 검증된 표준(PBKDF2-SHA256 · HMAC · Fernet)만 써요.
직접 만든 암호는 오히려 뚫리기 쉬워서, '언제 막고 언제 경보를 울릴지'만 이 앱에 맞게 따로 짰어요.

규칙
1. 위조할 수 없는 IP만 믿어요: X-Forwarded-For의 맨 오른쪽(서버 앞 프록시가 직접 붙인 값).
   맨 왼쪽은 접속자가 마음대로 적어 보낼 수 있어서, 예전처럼 쓰면 차단을 피하거나 남을 차단시킬 수 있었어요.
2. 실패 기록은 브라우저가 아니라 서버에 남겨요 → 새로고침·새 창으로 횟수를 초기화할 수 없어요.
3. 틀릴수록 응답이 느려져요(0.5초 → 1 → 2 → 4 → 최대 6초) → 기계로 빠르게 대입하기 어려워요.
4. 한 주소가 5번 틀리면 1시간, 하루 15번 넘게 틀리면 24시간 막아요.
5. 모든 주소를 합쳐 10분 안에 20번 넘게 틀리면 '방어 모드'(30분): 비밀번호 입력 자체를 받지 않아요.
   (주소를 바꿔 가며 공격하는 경우 대비) — 앱 주인은 비상 열쇠(OWNER_KEY)로 언제든 들어올 수 있어요.
6. 방어 모드·장기 차단이 걸리면 디스코드로 알려요(Secrets의 SECURITY_WEBHOOK_URL 또는 DISCORD_WEBHOOK_URL).
"""
from __future__ import annotations

import collections
import hmac
import ipaddress
import threading
import time

import requests

PER_KEY_MAX = 5            # 한 주소가 연속 이만큼 틀리면
PER_KEY_WAIT = 3600        # 이만큼(초) 막아요
DAY_MAX = 15               # 하루에 이만큼 넘게 틀리면
DAY_WAIT = 86400           # 24시간 막아요
GLOBAL_WINDOW = 600        # 모든 주소를 합쳐 10분 동안
GLOBAL_MAX = 20            # 이만큼 넘게 틀리면
DEFENSE_SEC = 1800         # 30분 방어 모드
OWNER_KEY_MIN = 16         # 비상 열쇠는 16자 이상일 때만 써요(짧으면 무시)

_S = {
    "keys": {},                         # (scope, ip) → 기록
    "global": collections.deque(),      # 최근 실패 시각들
    "defense_until": 0.0,
    "last_alert": 0.0,
    "lock": threading.Lock(),
}


def client_ip(headers, fallback: str | None = None) -> str:
    """위조할 수 없는 쪽 IP. 헤더가 없으면 서버가 본 주소."""
    try:
        xff = headers.get("X-Forwarded-For") or headers.get("x-forwarded-for") or ""
    except Exception:
        xff = ""
    parts = [p.strip() for p in str(xff).split(",") if p.strip()]
    for cand in reversed(parts):                 # 오른쪽부터: 프록시가 붙인 값
        try:
            ipaddress.ip_address(cand)
            return cand
        except ValueError:
            continue
    return fallback if isinstance(fallback, str) and fallback else "알 수 없음"


def claimed_ip(headers) -> str:
    """접속자가 '자기 주소'라고 적어 보낸 값(기록 참고용, 믿지 않음)."""
    try:
        xff = headers.get("X-Forwarded-For") or headers.get("x-forwarded-for") or ""
        return str(xff).split(",")[0].strip()
    except Exception:
        return ""


def _rec(scope: str, ip: str, now: float) -> dict:
    r = _S["keys"].setdefault((scope, ip), {"n": 0, "day": 0, "t0": now, "until": 0.0})
    if now - r["t0"] > 86400:
        r.update(day=0, t0=now)
    return r


def defense_left() -> int:
    return max(0, int(_S["defense_until"] - time.time()))


def status(scope: str, ip: str) -> tuple[bool, int, str]:
    """(지금 시도해도 되는지, 남은 초, 이유) — 이유: 'defense' | 'locked' | ''."""
    now = time.time()
    with _S["lock"]:
        if _S["defense_until"] > now:
            return False, int(_S["defense_until"] - now), "defense"
        r = _rec(scope, ip, now)
        if r["until"] > now:
            return False, int(r["until"] - now), "locked"
    return True, 0, ""


def fail(scope: str, ip: str, webhook: str = "", what: str = "") -> str | None:
    """틀렸을 때. 막혔으면 안내 문구를, 아니면 None. 틀릴수록 응답을 늦춰요."""
    now = time.time()
    alert = ""
    with _S["lock"]:
        r = _rec(scope, ip, now)
        r["n"] += 1
        r["day"] += 1
        g = _S["global"]
        g.append(now)
        while g and now - g[0] > GLOBAL_WINDOW:
            g.popleft()
        delay = min(0.5 * (2 ** (r["n"] - 1)), 6.0)
        msg = None
        if len(g) > GLOBAL_MAX and _S["defense_until"] <= now:
            _S["defense_until"] = now + DEFENSE_SEC
            alert = (f"🚨 [신고가 보드] 방어 모드 켜짐 — 10분 동안 비밀번호 실패 {len(g)}번(여러 주소). "
                     f"30분 동안 로그인을 받지 않아요. 마지막 시도: {ip} · {what or scope}")
            msg = "보안 점검 중이라 잠시 로그인을 받지 않아요. 30분 뒤에 다시 시도해 주세요."
        if r["day"] > DAY_MAX:
            r.update(n=0, until=now + DAY_WAIT)
            alert = alert or f"⛔ [신고가 보드] {ip} 주소를 24시간 막았어요 — 하루 {r['day']}번 틀림 ({what or scope})"
            msg = msg or "너무 많이 틀려서 오늘은 더 시도할 수 없어요."
        elif r["n"] >= PER_KEY_MAX:
            r.update(n=0, until=now + PER_KEY_WAIT)
            msg = msg or f"{PER_KEY_MAX}번 틀려서 {PER_KEY_WAIT // 60}분 동안 막았어요."
    time.sleep(delay)
    if alert:
        send_alert(alert, webhook)
    return msg


def tries(scope: str, ip: str) -> int:
    with _S["lock"]:
        return _rec(scope, ip, time.time())["n"]


def success(scope: str, ip: str) -> None:
    with _S["lock"]:
        _rec(scope, ip, time.time()).update(n=0)


def owner_key_ok(text: str, owner_key: str) -> bool:
    """비상 열쇠(Secrets의 OWNER_KEY)와 같은지. 16자보다 짧은 열쇠는 쓰지 않아요."""
    if not text or not owner_key or len(owner_key) < OWNER_KEY_MIN:
        return False
    return hmac.compare_digest(text.encode("utf-8"), owner_key.encode("utf-8"))


def same_secret(a: str, b: str) -> bool:
    """비밀 문구 비교(걸리는 시간으로 내용을 짐작할 수 없게)."""
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def send_alert(text: str, webhook: str) -> None:
    """디스코드 경보(5분에 한 번까지)."""
    if not webhook:
        return
    now = time.time()
    with _S["lock"]:
        if now - _S["last_alert"] < 300:
            return
        _S["last_alert"] = now
    try:
        requests.post(webhook, json={"content": text[:1900]}, timeout=5)
    except Exception:
        pass


def snapshot() -> dict:
    """보안 패널용: 방어 모드 남은 시간 · 지금 막힌 주소들."""
    now = time.time()
    with _S["lock"]:
        locked = [{"구분": k[0], "IP": k[1], "남은 분": int((v["until"] - now) // 60) + 1, "오늘 실패": v["day"]}
                  for k, v in _S["keys"].items() if v["until"] > now]
        recent = sum(1 for t in _S["global"] if now - t <= GLOBAL_WINDOW)
    return {"defense_left": max(0, int(_S["defense_until"] - now)), "locked": locked, "recent_fails": recent}


def end_defense() -> None:
    with _S["lock"]:
        _S["defense_until"] = 0.0
