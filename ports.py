"""👥 이름별 포트폴리오: 카톡 매매 글 해석 · 평단/손절/익절 계산 · 암호화 저장.

보드 앱(app.py)과 PC 카톡봇(kakao_sender/kakao_bot.py)이 이 파일 하나를 같이 써서, 두 곳의 숫자가 늘 같아요.

계산 원칙(계좌 관리 앱 core.py · holdings.judge와 같은 식)
- 손절률 = MAX(8%, 첫 매수일 ATR20%) · 손절가 = 평단 × (1 − 손절률), 한 번 올라간 손절가는 내려가지 않아요
- 익절가 = 첫 매수가 × (1 + 3 × 손절률) → 추가 매수해도 바뀌지 않아요
- 마지막 매수 뒤 최고가가 +2R이면 손절가를 본전, +4R이면 +1R, +5R이면 +2R …

저장: GitHub 저장소의 ports 브랜치 user_ports.json(암호화). main이 아니라서 매매를 적어도 앱이 다시 켜지지 않아요.
저장소가 공개라서 사람 이름은 코드에 적지 않아요 — 암호화된 파일 안에만 있어요.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests
from cryptography.fernet import Fernet, InvalidToken

PORTS_VERSION = "2026-12-31-p9"
KST = timezone(timedelta(hours=9))
REPO, BRANCH, PATH = "kimgun124-boop/very", "ports", "user_ports.json"
BASE_STOP, TARGET_R, BE_R = 8.0, 3.0, 2.0
PRICE_GAP = 0.31                    # 지금 가격과 이만큼 넘게 다르면 오타로 보고 되물어요(하루 가격제한폭 30%)
MAX_TRADES = 5000
MAX_AUTO = 10                       # 처음 보는 프로필 이름으로 저절로 만드는 장부 수(오픈채팅에 모르는 사람이 들어와도 끝없이 늘지 않게)
BOT = "🤖"                          # 봇이 쓴 글의 첫 글자 — 봇은 이 글자로 시작하는 글을 다시 읽지 않아요
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0",
      "Referer": "https://m.stock.naver.com/"}


def now_kst() -> datetime:
    return datetime.now(KST)


# ─────────────────────────── 저장(암호화 + GitHub ports 브랜치) ───────────────────────────
class StoreError(RuntimeError):
    pass


def empty() -> dict:
    return {"people": {}, "trades": []}


def pin_hash(text: str) -> dict:
    """보드 앱 holdings._check와 같은 모양의 해시."""
    salt = os.urandom(16).hex()
    return {"salt": salt, "iter": 600_000, "hash": hashlib.pbkdf2_hmac("sha256", text.encode("utf-8"), bytes.fromhex(salt), 600_000).hex()}


def key_from_token(token: str) -> str:
    return "gh:" + token


def _fernet(key: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("very-ports:" + key).encode("utf-8")).digest()))


def encrypt(store: dict, key: str) -> dict:
    return {"v": 1, "enc": _fernet(key).encrypt(json.dumps(store, ensure_ascii=False).encode("utf-8")).decode()}


def decrypt(blob: dict, keys: list[str]) -> dict | None:
    for k in keys:
        try:
            d = json.loads(_fernet(k).decrypt(blob["enc"].encode()).decode("utf-8"))
            if isinstance(d, dict) and isinstance(d.get("trades"), list):
                d.setdefault("people", {})
                return d
        except (InvalidToken, ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


class Remote:
    """GitHub에 있는 장부. 앱과 봇이 동시에 고쳐도 서로 덮어쓰지 않게, 받은 판(sha)이 그대로일 때만 저장해요."""

    def __init__(self, token: str, keys: list[str] | None = None, repo: str = REPO):
        self.token = token
        self.key = key_from_token(token)
        self.keys = [self.key] + [k for k in (keys or []) if k and k != self.key]
        self.url = f"https://api.github.com/repos/{repo}/contents/{PATH}"
        self.head = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "Cache-Control": "no-cache"}

    def load(self) -> tuple[dict, str | None]:
        try:
            r = requests.get(self.url, headers=self.head, params={"ref": BRANCH}, timeout=15)
        except requests.RequestException as e:
            raise StoreError(f"GitHub 연결 실패({e.__class__.__name__})") from e
        if r.status_code == 404:
            return empty(), None
        if r.status_code in (401, 403):
            raise StoreError("GitHub 토큰이 맞지 않거나 권한이 없어요")
        if r.status_code != 200:
            raise StoreError(f"GitHub 응답 {r.status_code}")
        j = r.json()
        d = decrypt(json.loads(base64.b64decode(j["content"])), self.keys)
        if d is None:                       # 열쇠가 다르면 절대 덮어쓰지 않아요
            raise StoreError("장부를 열 열쇠가 달라요(GITHUB_TOKEN이 바뀌었는지 확인)")
        return d, j["sha"]

    def update(self, fn):
        """받기 → fn(store) → 저장. fn의 결과를 돌려줘요. fn이 store를 안 바꾸면 저장하지 않아요."""
        for i in range(5):
            store, sha = self.load()
            before = json.dumps(store, sort_keys=True)
            out = fn(store)
            if json.dumps(store, sort_keys=True) == before:
                return out
            body = {"message": f"포트폴리오 기록 ({now_kst():%m/%d %H:%M})", "branch": BRANCH,
                    "content": base64.b64encode(json.dumps(encrypt(store, self.key)).encode()).decode()}
            if sha:
                body["sha"] = sha
            try:
                r = requests.put(self.url, headers=self.head, json=body, timeout=20)
            except requests.RequestException as e:
                raise StoreError(f"GitHub 연결 실패({e.__class__.__name__})") from e
            if r.status_code in (200, 201):
                return out
            if r.status_code not in (409, 422):
                raise StoreError(f"GitHub 저장 실패({r.status_code}) — 토큰에 Contents 쓰기 권한이 있는지 확인")
            time.sleep(0.6 * (i + 1))           # 그사이 다른 쪽이 먼저 저장함 → 새로 받아 다시
        raise StoreError("동시에 저장이 겹쳐서 실패했어요. 다시 해 주세요")


# ─────────────────────────── 시세(네이버) ───────────────────────────
def norm(s: str) -> str:
    return re.sub(r"[\s()·.&-]", "", s or "").upper()


# 네이버가 막힌 곳(학교·회사 인터넷)의 카톡봇용: 아침마다 GitHub에 올라가는 전 종목 묶음으로 대신해요.
# 보드 앱은 메모리를 아끼려고 쓰지 않아요(USE_PACK = False 그대로).
USE_PACK = False
PACK_URL = f"https://raw.githubusercontent.com/{REPO}/warm/scan.npz"
_PACK: dict = {}
pack_thru = ""                      # 방금 답장이 묶음 값을 썼으면 그 묶음의 마지막 날짜(답장에 밝히려고)


def _pack() -> dict:
    """{names: [(코드, 이름)], at: {코드: 순서}, thru, 배열들}. 6시간마다 새로 받고, 못 받으면 {}."""
    if _PACK and time.time() - _PACK["got"] < 6 * 3600:
        return _PACK
    try:
        import io

        import numpy as np
        r = requests.get(PACK_URL, headers={"Cache-Control": "no-cache"}, timeout=60)
        r.raise_for_status()
        z = np.load(io.BytesIO(r.content), allow_pickle=False)
        new = {"names": [(u["code"], u["name"]) for u in json.loads(str(z["uni"]))],
               "at": {c: i for i, c in enumerate(z["codes"].tolist())}, "thru": json.loads(str(z["meta"]))["thru"],
               "market": {u["code"]: u.get("market") or "" for u in json.loads(str(z["uni"]))},
               **{k: z[k] for k in ("offs", "dates", "open", "high", "low", "close", "volume")}, "got": time.time()}
        _PACK.clear()
        _PACK.update(new)
    except Exception:  # noqa: BLE001 — 못 받으면 받아 둔 것이라도(없으면 빈 것)
        pass
    return _PACK


def _pack_search(name: str) -> list[tuple[str, str]]:
    global pack_thru
    p, q = _pack() if USE_PACK else {}, norm(name)
    if not p or not q:
        return []
    pack_thru = p["thru"]
    same = [x for x in p["names"] if q in (x[0], norm(x[1]))]
    return same or [x for x in p["names"] if q in norm(x[1])][:10]


def _pack_bars(code: str, count: int) -> list[dict]:
    global pack_thru
    p = _pack() if USE_PACK else {}
    i = p["at"].get(code) if p else None
    if i is None:
        return []
    pack_thru = p["thru"]
    a, b = int(p["offs"][i]), int(p["offs"][i + 1])
    day0 = datetime(1970, 1, 1)
    out = []
    for d, h, l, c in zip(*(p[k][max(a, b - count):b].tolist() for k in ("dates", "high", "low", "close"))):
        if c > 0:
            out.append({"d": (day0 + timedelta(days=d)).strftime("%Y-%m-%d"), "h": h or c, "l": l or c, "c": c})
    return out


def search(name: str) -> list[tuple[str, str]]:
    """네이버 자동완성 → [(코드, 이름)] 국내 종목만."""
    out: list[tuple[str, str]] = []

    def walk(n):
        if isinstance(n, dict):
            c, nm = n.get("code"), n.get("name")
            if isinstance(c, str) and isinstance(nm, str) and re.fullmatch(r"\d[0-9A-Z]{5}", c) and (c, nm) not in out:
                out.append((c, nm))
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)

    err = None
    for url, p in (("https://m.stock.naver.com/front-api/search/autoComplete", {"query": name, "target": "stock"}),
                   ("https://ac.stock.naver.com/ac", {"q": name, "target": "stock"})):
        try:
            walk(requests.get(url, params=p, headers=UA, timeout=8).json())
            err = None
        except (requests.RequestException, ValueError) as e:
            err = e
        if out:
            return out
    if err:
        out = _pack_search(name)
        if out or (USE_PACK and _PACK):
            return out
        raise StoreError("네이버 종목 검색이 안 돼요. 잠시 뒤 다시 적어 주세요")
    return out


def fetch_bars(code: str, count: int = 400) -> list[dict]:
    """일봉 [{d, h, l, c}] 오래된 것부터(장중이면 오늘 봉 포함). 실패하면 []."""
    try:
        r = requests.get("https://fchart.stock.naver.com/sise.nhn", headers=UA, timeout=10,
                         params={"symbol": code, "timeframe": "day", "count": count, "requestType": 0})
        out = []
        for row in re.findall(r'data="([^"]+)"', r.text):
            d, _o, h, l, c, _v = row.split("|")
            h, l, c = float(h or 0), float(l or 0), float(c or 0)
            if c > 0:
                out.append({"d": f"{d[:4]}-{d[4:6]}-{d[6:8]}", "h": h or c, "l": l or c, "c": c})
        return out or _pack_bars(code, count)
    except (requests.RequestException, ValueError):
        return _pack_bars(code, count)


def atr20(bars: list[dict], upto: str) -> float | None:
    """그날까지의 ATR20%(보드·계좌 관리 앱과 같은 식)."""
    b = [x for x in bars if x["d"] <= upto][-21:]
    if len(b) < 21:
        return None
    tr = [max(x["h"], p["c"]) - min(x["l"], p["c"]) for p, x in zip(b, b[1:])]
    return round(sum(tr) / 20 / b[-1]["c"] * 100, 1)


def tick(p: float) -> int:
    for lim, t in ((2000, 1), (5000, 5), (20000, 10), (50000, 50), (200000, 100), (500000, 500)):
        if p < lim:
            return t
    return 1000


def _up(p: float) -> float:
    return math.ceil(p / tick(p) - 1e-9) * tick(p)


def _down(p: float) -> float:
    return math.floor(p / tick(p) + 1e-9) * tick(p)


# ─────────────────────────── 평단 · 손절 · 익절 ───────────────────────────
def lock_r(peak: float) -> int | None:
    lv = math.floor(peak + 1e-9)
    return lv - 3 if lv >= 4 else (0 if lv >= BE_R else None)


def position(trades: list[dict], bars: list[dict] | None = None) -> dict:
    """한 사람·한 종목의 매매 기록(적은 순서) → 지금 상태. 다 팔고 다시 사면 새 포지션이에요."""
    p = {"qty": 0, "avg": 0.0, "realized": 0.0, "stop": None, "target": None, "stop_pct": None, "first": None,
         "lock": None, "price": None, "ret": None, "r": None, "state": "", "last_buy": None}
    bars = bars or []

    def trail(a: str, b: str | None) -> None:
        """마지막 매수일 다음 날(a 뒤)부터 b까지의 최고가로 손절가를 올려요. 산 날의 고가는 사기 전 값일 수 있어 빼요."""
        hs = [x["h"] for x in bars if x["d"] > a and (b is None or x["d"] < b)]
        if b is None and bars and bars[-1]["d"] == a:
            hs.append(bars[-1]["c"])
        unit = p["avg"] * p["stop_pct"] / 100
        k = lock_r((max(hs) - p["avg"]) / unit) if hs and unit > 0 else None
        if k is not None and _up(p["avg"] + k * unit) > p["stop"]:
            p["stop"], p["lock"] = _up(p["avg"] + k * unit), k

    for t in sorted(trades, key=lambda t: t["date"]):          # 같은 날은 적은 순서 그대로(안정 정렬)
        price, qty = float(t["price"]), int(t["qty"])
        if t["side"] == "buy":
            if p["qty"] <= 0:
                sp = max(BASE_STOP, float(t.get("atr") or 0))
                p.update(qty=0, avg=0.0, stop=0.0, lock=None, first=price, stop_pct=sp,
                         target=_down(price * (1 + TARGET_R * sp / 100)))
            else:
                trail(p["last_buy"], t["date"])
            p["avg"] = (p["avg"] * p["qty"] + price * qty) / (p["qty"] + qty)
            p["qty"] += qty
            s = _up(p["avg"] * (1 - p["stop_pct"] / 100))
            if s > p["stop"]:
                p["stop"], p["lock"] = s, None
            p["last_buy"] = t["date"]
        else:
            qty = min(qty, p["qty"])
            p["realized"] += (price - p["avg"]) * qty
            p["qty"] -= qty
            if p["qty"] <= 0:
                p.update(avg=0.0, stop=None, target=None, stop_pct=None, first=None, lock=None)
    if p["qty"] > 0:
        trail(p["last_buy"], None)
        if bars:
            c = bars[-1]["c"]
            p["price"], p["ret"] = c, (c / p["avg"] - 1) * 100
            p["r"] = p["ret"] / p["stop_pct"]
            p["state"] = "stop" if c <= p["stop"] else "target" if c >= p["target"] else ""
    return p


def by_person(store: dict, who: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for t in store["trades"]:
        if t["who"] == who:
            out.setdefault(t["code"], []).append(t)
    return out


# ─────────────────────────── 두 사람 비교 ───────────────────────────
def summary(store: dict, who: str, bars_of) -> dict:
    """한 사람의 성적과 매매 습관. 수익률 = (평가손익 + 실현손익) ÷ 지금까지 산 금액."""
    out = {"who": who, "rows": [], "bought": 0.0, "sold": 0.0, "buys": 0, "sells": 0, "realized": 0.0, "cost": 0.0, "value": 0.0,
           "unpriced": 0, "wins": [], "losses": [], "days": [], "up_adds": 0, "down_adds": 0, "late_stops": 0, "stocks": {}}
    for code, raw in by_person(store, who).items():
        ts, bars, start = sorted(raw, key=lambda t: t["date"]), bars_of(code), None
        s = {"name": ts[-1]["name"], "buy_amt": 0.0, "buy_qty": 0, "sell_amt": 0.0, "sell_qty": 0, "first": ts[0]["date"]}
        for i, t in enumerate(ts):
            price, qty = float(t["price"]), int(t["qty"])
            b = position(ts[:i])
            if t["side"] == "buy":
                if b["qty"] <= 0:
                    start = t["date"]
                elif price > b["avg"]:
                    out["up_adds"] += 1
                elif price < b["avg"]:
                    out["down_adds"] += 1
                out["buys"] += 1
                s["buy_amt"], s["buy_qty"] = s["buy_amt"] + price * qty, s["buy_qty"] + qty
                continue
            qty = min(qty, b["qty"])
            if qty <= 0:
                continue
            ret = (price / b["avg"] - 1) * 100
            out["sells"] += 1
            (out["wins"] if ret > 0 else out["losses"]).append(ret)
            out["days"].append((datetime.fromisoformat(t["date"]) - datetime.fromisoformat(start)).days)
            stop = position(ts[:i], [x for x in bars if x["d"] < t["date"]])["stop"]
            if stop and price < stop * 0.985:                 # 손절가보다 1.5% 넘게 아래에서 팔았으면 늦은 손절
                out["late_stops"] += 1
            s["sell_amt"], s["sell_qty"] = s["sell_amt"] + price * qty, s["sell_qty"] + qty
        now = position(ts, bars)
        s.update(p=now, pnl=now["realized"] + ((now["price"] - now["avg"]) * now["qty"] if now["qty"] and now["price"] else 0.0))
        s["ret"] = s["pnl"] / s["buy_amt"] * 100 if s["buy_amt"] else None
        out["stocks"][code] = s
        out["bought"] += s["buy_amt"]
        out["sold"] += s["sell_amt"]
        out["realized"] += now["realized"]
        if now["qty"] > 0:
            out["rows"].append({"code": code, "name": s["name"], "p": now})
            if now["price"] is None:
                out["unpriced"] += 1
            else:
                out["cost"] += now["avg"] * now["qty"]
                out["value"] += now["price"] * now["qty"]
    out["rows"].sort(key=lambda r: -(r["p"]["price"] or r["p"]["avg"]) * r["p"]["qty"])
    out["open"] = out["value"] - out["cost"]
    out["pnl"] = out["open"] + out["realized"]
    out["ret"] = out["pnl"] / out["bought"] * 100 if out["bought"] else None
    avg = lambda v: sum(v) / len(v) if v else None  # noqa: E731
    out.update(win_rate=len(out["wins"]) / out["sells"] * 100 if out["sells"] else None, avg_win=avg(out["wins"]), avg_loss=avg(out["losses"]),
               avg_days=avg(out["days"]), below_stop=sum(r["p"]["state"] == "stop" for r in out["rows"]))
    top = max(out["rows"], key=lambda r: (r["p"]["price"] or 0) * r["p"]["qty"], default=None)
    out["top"] = (top["name"], (top["p"]["price"] or 0) * top["p"]["qty"] / out["value"] * 100) if top and out["value"] else None
    return out


def curve(store: dict, who: str, bars_of) -> list[tuple[str, float]]:
    """날마다의 누적 수익금(평가손익 + 실현손익). 첫 매매일부터."""
    book = {c: (sorted(ts, key=lambda t: t["date"]), bars_of(c)) for c, ts in by_person(store, who).items()}
    if not book:
        return []
    first = min(ts[0]["date"] for ts, _ in book.values())
    days = sorted({b["d"] for _, bs in book.values() for b in bs if b["d"] >= first})
    tot = dict.fromkeys(days, 0.0)
    for ts, bs in book.values():
        close, k, p = {b["d"]: b["c"] for b in bs}, -1, None
        last = None
        for d in days:
            last = close.get(d, last)
            n = sum(t["date"] <= d for t in ts)
            if n != k:
                k, p = n, position(ts[:n])
            tot[d] += p["realized"] + ((last - p["avg"]) * p["qty"] if p["qty"] and last else 0.0)
    return list(tot.items())


def _josa(s: str, a: str, b: str) -> str:
    """받침이 있으면 a, 없으면 b를 붙여요(은/는 · 이/가)."""
    c = ord(s[-1]) if s else 0
    return s + (a if 0xAC00 <= c <= 0xD7A3 and (c - 0xAC00) % 28 else b)


def findings(a: dict, b: dict) -> list[str]:
    """두 사람 매매 기록에서 숫자로 확인되는 차이만 문장으로."""
    out = []
    if a["ret"] is not None and b["ret"] is not None:
        x, y = (a, b) if a["ret"] >= b["ret"] else (b, a)
        m = x if x["pnl"] >= y["pnl"] else y
        out.append(f"수익률은 {_josa(x['who'], '이', '가')} {x['ret'] - y['ret']:.1f}%p 앞서고({x['ret']:+.1f}% · {y['ret']:+.1f}%), "
                   f"수익금은 {_josa(m['who'], '이', '가')} {abs(a['pnl'] - b['pnl']):,.0f}원 더 많아요."
                   if abs(x["ret"] - y["ret"]) >= 0.05 else f"두 사람 수익률이 {x['ret']:+.1f}%로 같아요.")
    for c in a["stocks"].keys() & b["stocks"].keys():
        s, t = a["stocks"][c], b["stocks"][c]
        if not s["buy_qty"] or not t["buy_qty"]:
            continue
        u, v = s["buy_amt"] / s["buy_qty"], t["buy_amt"] / t["buy_qty"]
        lo, hi, n = (u, v, a["who"]) if u <= v else (v, u, b["who"])
        out.append(f"{_josa(s['name'], '은', '는')} 둘 다 샀고, 평균 매수가는 {_josa(n, '이', '가')} {(1 - lo / hi) * 100:.1f}% 더 싸요({a['who']} {u:,.0f}원 · {b['who']} {v:,.0f}원)."
                   if hi / lo > 1.0005 else f"{_josa(s['name'], '은', '는')} 둘 다 {u:,.0f}원에 샀어요.")
    for x in (a, b):
        n = _josa(x["who"], "은", "는")
        if x["down_adds"]:
            out.append(f"{n} 평단보다 싸게 추가 매수(물타기)를 {x['down_adds']}번 했어요. 원칙은 오를 때만 추가하는 거예요.")
        if x["late_stops"]:
            out.append(f"{n} 손절가보다 1.5% 넘게 아래에서 판 적이 {x['late_stops']}번 있어요.")
        if x["below_stop"]:
            out.append(f"{n} 지금 손절가 아래인 종목을 {x['below_stop']}개 들고 있어요.")
        if x["avg_win"] is not None and x["avg_loss"]:
            out.append(f"{n} 이익 난 매도가 평균 {x['avg_win']:+.1f}%, 손실 난 매도가 평균 {x['avg_loss']:+.1f}%라 손익비가 {x['avg_win'] / -x['avg_loss']:.1f}배예요.")
        if x["top"] and x["top"][1] >= 50 and len(x["rows"]) > 1:
            out.append(f"{n} {x['top'][0]} 한 종목에 {x['top'][1]:.0f}%가 몰려 있어요.")
    return out


# ─────────────────────────── 카톡 글 해석 ───────────────────────────
BUY = {"매수", "매수함", "매수했어", "매수했음", "매수했다", "매수완료", "추매", "추가매수", "샀어", "샀음", "샀다", "샀습니다", "매수했습니다", "매수했어요", "샀어요"}
SELL = {"매도", "매도함", "매도했어", "매도했음", "매도했다", "매도완료", "팔았어", "팔았음", "팔았다", "익절", "손절", "익절함", "손절함", "팔았습니다", "매도했습니다", "매도했어요", "팔았어요"}
REG = {"등록"}
SKIP = {"에", "평단", "평단가", "단가", "가격", "원에", "만"}
_NUM = r"\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?"
_PRICE = re.compile(rf"(?:평단가?)?(?:(?P<man>{_NUM})만(?:(?P<chun>\d)천)?|(?P<n>{_NUM}))(?P<won>원)?(?:에)?")
_QTY = re.compile(rf"(?P<q>\d{{1,3}}(?:,\d{{3}})+|\d+)주(?:를|씩)?")


def _f(s: str) -> float:
    return float(s.replace(",", ""))


def _price(tok: str) -> tuple[float, bool] | None:
    """(가격, 원·만이 붙어 확실한지)"""
    m = _PRICE.fullmatch(tok)
    if not m:
        return None
    if m["man"]:
        return _f(m["man"]) * 10000 + int(m["chun"] or 0) * 1000, True
    return _f(m["n"]), bool(m["won"])


def whose(sender: str, people: dict) -> str | None:
    """카톡 프로필 이름 → 장부 이름. 똑같은 이름·연결한 이름이 먼저, 아니면 이름이 통째로 들어 있을 때(예: '김효석(순천)')만."""
    s = norm(sender)
    lookup = {norm(a): n for n, v in people.items() for a in [n, *(v.get("aliases") or [])]}
    if s in lookup:
        return lookup[s]
    hit = {n for n in people if re.fullmatch(r"[가-힣]{3,4}", n) and n in s}
    short = re.sub(r"(님|쌤|샘|선생님)$", "", s)
    hit |= {n for n in people if re.fullmatch(r"[가-힣]{3}", n) and short in (n[1:], n[1:] + "이")}
    return hit.pop() if len(hit) == 1 else None


def new_name(sender: str, people: dict) -> str:
    """처음 보는 프로필 이름으로 만들 장부 이름(띄어쓰기·그림 글자 빼고 12자까지)."""
    n = re.sub(r"[^0-9A-Za-z가-힣ㄱ-ㅎ_]", "", sender or "")[:12] or "이름없음"
    base, i = n, 2
    while n in people:
        n, i = f"{base}{i}", i + 1
    return n


def link(store: dict, sender: str, to: str) -> str:
    """'나는 김효석' → 이 프로필 이름을 그 장부에 연결하고, 자동으로 만든 장부가 있으면 기록까지 옮겨요."""
    cur = whose(sender, store["people"])
    if cur == to:
        if norm(sender) not in map(norm, [to, *(store["people"][to].get("aliases") or [])]):
            store["people"][to].setdefault("aliases", []).append(sender)
        return f"{BOT} '{sender}' 님은 {to} 장부로 연결돼 있어요"
    if cur and not store["people"][cur].get("auto"):
        return f"{BOT} '{sender}' 님은 이미 {cur} 장부로 연결돼 있어요"
    store["people"][to].setdefault("aliases", []).append(sender)
    moved = 0
    if cur:
        for t in store["trades"]:
            if t["who"] == cur:
                t["who"], moved = to, moved + 1
        store["people"].pop(cur)
        (store.get("undo_edit") or {}).pop(cur, None)
    return f"{BOT} 이제 '{sender}' 님이 적는 글은 {to} 장부로 들어가요" + (f" (기록 {moved}건도 옮겼어요)" if moved else "")


def parse(text: str, people: dict) -> dict | None:
    """카톡 글 한 개 → 명령. 매매 글·명령이 아니면 None(그냥 대화라서 대답하지 않아요).
    {'cmd': 'trade', who, side, stock, price, qty, reg, sure} / {'cmd': 'port'|'all'|'undo'|'help', who}"""
    text = (text or "").strip()
    if not text or text.startswith((BOT, "📸")) or "\n" in text or len(text) > 60 or "?" in text:
        return None
    lookup = {norm(a): n for n, v in people.items() for a in [n, *(v.get("aliases") or [])]}
    toks = text.replace("!", " ").split()
    who = None
    if toks and norm(re.sub(r"[:：]$", "", toks[0])) in lookup:
        who = lookup[norm(re.sub(r"[:：]$", "", toks.pop(0)))]
    rest = "".join(toks)
    if rest in ("포트", "포트폴리오", "내포트", "보유종목"):
        return {"cmd": "port", "who": who}
    if rest in ("전체포트", "모두포트", "전체포트폴리오") and not who:
        return {"cmd": "all", "who": None}
    if rest in ("기록취소", "매매취소", "방금기록취소"):
        return {"cmd": "undo", "who": who}
    if rest in ("봇도움말", "포트도움말") and not who:
        return {"cmd": "help", "who": None}
    me = re.fullmatch(r"(?:나는|저는|난|전)(.+?)(?:이야|야|입니다|이에요|예요)?", rest)
    if me and not who and me[1] in people:
        return {"cmd": "link", "who": me[1]}

    side, reg, sure, qty, prices, stock = None, False, False, None, [], []
    for tk in toks:
        w = tk.rstrip(".~ㅋㅎ")
        q = _QTY.fullmatch(w)
        p = _price(w)
        if w in BUY or w in SELL or w in REG:
            if side:
                return None
            side, reg = ("sell" if w in SELL else "buy"), w in REG
        elif w == "확인":
            sure = True
        elif q:
            if qty is not None:
                return None
            qty = int(_f(q["q"]))
        elif p and (p[1] or p[0] >= 100):
            # 6자리 숫자가 종목 코드일 수도 있어요: 아직 종목이 없고 뒤에 다른 가격이 나오면 코드로 봐요(아래에서 정리)
            prices.append((w, *p))
        elif w in SKIP:
            continue
        else:
            stock.append(w)
    if not side:
        return None
    if not stock and len(prices) == 2 and re.fullmatch(r"\d{6}", prices[0][0]):
        stock = [prices.pop(0)[0]]
    if not stock or len(stock) > 4 or len(prices) != 1:
        return None                                   # "하이닉스 매수 가자" 같은 대화
    if qty is None and not prices[0][2] and not reg:
        return None
    return {"cmd": "trade", "who": who, "side": side, "stock": " ".join(stock), "price": prices[0][1],
            "qty": qty, "reg": reg, "sure": sure}


HELP = (f"{BOT} 이렇게 적으면 장부에 기록해요\n"
        "· 삼성전자 70000원 10주 매수\n"
        "· 삼성전자 7만5천원 5주 매도\n"
        "· 삼성전자 평단 65000원 30주 등록 (이미 갖고 있던 종목)\n"
        "· 카톡 프로필 이름으로 장부를 나눠요. 이름은 안 적어도 돼요\n"
        "· 프로필 이름이 다르면 한 번만: 나는 (장부 이름)\n"
        "· 포트 / 전체 포트 / 기록 취소\n\n"
        "📊 종목 물어보기\n"
        "· 지씨지놈 (시세·추세·수급·판단)\n"
        "· 지씨지놈 프로티나 안랩 (5종목까지 한 번에)\n"
        "· 지씨지놈 분석 / 지씨지놈 매수 가능? / 지씨지놈 차트")


# ─────────────────────────── 답장 문구 ───────────────────────────
def won(v: float) -> str:
    return f"{v:,.0f}원"


def stop_text(p: dict) -> str:
    if p["lock"] is None:
        d = (p["stop"] / p["avg"] - 1) * 100
        return f"{won(p['stop'])} ({d:+.1f}%)"
    return f"{won(p['stop'])} ({'본전' if p['lock'] == 0 else '+%dR' % p['lock']}으로 올림)"


def state_text(p: dict) -> str:
    return {"stop": "🛑 손절가 아래예요", "target": "🎯 익절가에 닿았어요 — 원칙은 절반 익절"}.get(p["state"], "")


def port_text(store: dict, who: str, bars_of) -> str:
    rows, cost, val, known = [], 0.0, 0.0, True
    for ts in by_person(store, who).values():
        p = position(ts, bars_of(ts[-1]["code"]))
        if p["qty"] <= 0:
            continue
        cost += p["avg"] * p["qty"]
        val += (p["price"] or 0) * p["qty"]
        known &= p["price"] is not None
        now = f" · 현재 {won(p['price'])} ({p['ret']:+.1f}%)" if p["price"] else ""
        rows.append(f"\n▪ {ts[-1]['name']} {p['qty']:,}주{now}\n  평단 {won(p['avg'])}\n  손절 {stop_text(p)}\n  익절 {won(p['target'])}"
                    + (f"\n  {state_text(p)}" if p["state"] else ""))
    if not rows:
        return f"{BOT} {who} 포트: 보유 종목이 없어요"
    tail = f"\n\n평가 {won(val)} · 손익 {val - cost:+,.0f}원 ({(val / cost - 1) * 100:+.1f}%)" if known and cost else ""
    return f"{BOT} {who} 포트 {len(rows)}종목" + "".join(rows) + tail


def trade_text(t: dict, p: dict, before: dict) -> str:
    side = "매수" if t["side"] == "buy" else "매도"
    out = [f"{BOT} {t['who']} · {t['name']} {t['qty']:,}주 {side} 기록",
           f"{side}가 {won(t['price'])} × {t['qty']:,}주 = {won(t['price'] * t['qty'])}"]
    if t["side"] == "sell":
        out.append(f"이번 손익 {(t['price'] - before['avg']) * t['qty']:+,.0f}원 ({(t['price'] / before['avg'] - 1) * 100:+.1f}%)")
        if p["qty"] <= 0:
            return "\n".join(out + ["전량 매도 — 포트에서 뺐어요"])
    out += [f"평단 {won(p['avg'])} · 보유 {p['qty']:,}주", f"손절가 {stop_text(p)}",
            f"익절가 {won(p['target'])} (3R{', 첫 매수가 기준' if p['avg'] != p['first'] else ''})"]
    if t["side"] == "buy" and not t.get("atr"):
        out.append("※ 일봉을 못 받아 손절폭은 기본 8%로 계산했어요")
    if t["side"] == "buy" and before["qty"] > 0 and t["price"] < before["avg"]:
        out.append("⚠️ 평단보다 낮은 추가 매수(물타기)예요. 손절가는 내리지 않았어요")
    if p["state"]:
        out.append(state_text(p))
    return "\n".join(out)


# ─────────────────────────── 글 한 개 처리 ───────────────────────────
def msg_id(date: str, sender: str, clock: str, text: str) -> str:
    return hashlib.sha256("|".join((date, sender, clock, text)).encode("utf-8")).hexdigest()[:16]


def resolve(stock: str, finder=search) -> tuple[tuple[str, str] | None, list[str]]:
    """이름(띄어쓰기 무시)이나 코드가 똑같은 종목만 인정. 아니면 후보 이름들."""
    found = finder(stock)
    for c, n in found:
        if c == stock.upper() or norm(n) == norm(stock):
            return (c, n), []
    return None, [n for _, n in found[:3]]


def msg_ids(date: str, sender: str, clock: str, text: str, guess: bool = False) -> list[str]:
    """이 글의 번호들. 카톡에서 날짜 줄이 안 보여 날짜를 어림한 글(guess)은 지난 열흘 날짜의 번호까지(같은 글을 다음 날 또 적지 않게)."""
    d0 = datetime.strptime(date, "%Y-%m-%d")
    return [msg_id((d0 - timedelta(days=i)).strftime("%Y-%m-%d"), sender, clock, text) for i in range(11 if guess else 1)]


def _when(date: str, clock: str) -> tuple[str, int]:
    """(날짜, 그날 몇 분) — 시각이 없으면(앱에서 넣은 것) -1."""
    t = re.search(r"(\d{1,2}):(\d{2})", clock or "")
    if not t:
        return date, -1
    h, ap = int(t[1]), clock.upper()
    h = h % 12 + 12 if "오후" in ap or "PM" in ap else h % 12 if "오전" in ap or "AM" in ap else h
    return date, h * 60 + int(t[2])


def handle(remote, people: dict, sender: str, text: str, date: str, clock: str,
           finder=search, bars_of=fetch_bars, late: bool = False, guess: bool = False) -> str | None:
    """카톡 글 한 개 → 장부에 반영하고 답장 글(대답할 필요 없으면 None).
    late = 봇이 꺼져 있던 동안 올라온 글(앱에 이미 손으로 넣은 매매면 또 적지 않아요), guess = 날짜를 어림한 글."""
    cmd = parse(text, people)
    if not cmd:
        return None
    who = cmd["who"] or whose(sender, people)
    if not who and cmd["cmd"] in ("port", "undo", "trade"):       # 다른 PC나 방금 다른 글에서 연결됐을 수 있어요
        people.update(remote.load()[0]["people"])
        who = whose(sender, people)
    if cmd["cmd"] == "link":
        def relink(store):
            for n, v in people.items():
                store["people"].setdefault(n, v)
            out = link(store, sender, cmd["who"]) if cmd["who"] in store["people"] else None
            return out, store["people"]
        ans, now_people = remote.update(relink)
        people.clear()
        people.update(now_people)
        return ans
    if cmd["cmd"] == "help":
        return HELP
    if cmd["cmd"] == "all":
        store, _ = remote.load()
        return "\n\n".join(port_text(store, n, bars_of) for n in (store["people"] or people)) or f"{BOT} 아직 장부가 없어요"
    fresh = not who
    if fresh:
        who = new_name(sender, people)
        if cmd["cmd"] != "trade":
            return f"{BOT} '{sender}' 님 장부는 아직 없어요. 매매를 적으면 만들어져요"
        if sum(bool(v.get("auto")) for v in people.values()) >= MAX_AUTO:
            return f"{BOT} 자동으로 만들 수 있는 장부가 가득 찼어요({MAX_AUTO}개)"
    if cmd["cmd"] == "port":
        return port_text(remote.load()[0], who, bars_of)
    ids = msg_ids(date, sender, clock, text, guess)
    mid = ids[0]
    if cmd["cmd"] == "undo":
        def undo(store):
            if set(ids) & set(store.setdefault("undone", [])):  # 같은 취소 글을 두 번 읽어도 한 번만
                return None
            store["undone"] = (store["undone"] + [mid])[-200:]  # 취소할 게 없었어도 적어 둬요(나중에 다시 읽고 뒤의 매매를 지우지 않게)
            for i in range(len(store["trades"]) - 1, -1, -1):
                t = store["trades"][i]
                at = _when(t["date"], t.get("time") or "")
                if at > _when(date, clock) or (late and at[1] < 0):      # 취소 글보다 뒤에 적은 매매는 건드리지 않아요
                    continue
                if t["who"] == who:
                    _done(store, [store["trades"][i]["id"]])
                    return store["trades"].pop(i)
            return False
        t = remote.update(undo)
        if t is None:
            return None
        return (f"{BOT} 취소했어요: {t['who']} · {t['name']} {won(t['price'])} {t['qty']:,}주 {'매수' if t['side'] == 'buy' else '매도'}"
                if t else f"{BOT} {who} 장부에 취소할 기록이 없어요")

    hit, cands = resolve(cmd["stock"], finder)
    if not hit:
        if not cmd["qty"]:
            return None                               # 몇 주인지도 없고 종목도 아니면 그냥 대화
        return f"{BOT} '{cmd['stock']}' 종목을 못 찾았어요." + (f" 혹시 {' · '.join(cands)}?" if cands else " 정식 종목명으로 적어 주세요")
    code, name = hit
    if not cmd["qty"]:
        return f"{BOT} {name} 몇 주인지 같이 적어 주세요 (예: {name} {cmd['price']:,.0f}원 10주 {'매수' if cmd['side'] == 'buy' else '매도'})"
    if cmd["price"] <= 0:
        return None
    bars = bars_of(code)
    last = next((b["c"] for b in reversed(bars) if b["d"] <= date), None)
    if last and not cmd["reg"] and not cmd["sure"] and abs(cmd["price"] / last - 1) > PRICE_GAP:
        return f"{BOT} {name} 현재가 {won(last)}와 차이가 커요. 맞으면 끝에 '확인'을 붙여 다시 적어 주세요"
    trade = {"id": mid, "date": date, "time": clock, "who": who, "side": cmd["side"], "code": code, "name": name,
             "price": cmd["price"], "qty": cmd["qty"], "atr": atr20(bars, date), "by": sender, "src": "카톡"}

    def put(store):
        if set(ids) & ({*store.get("done", [])} | {t["id"] for t in store["trades"]}):      # 다른 PC의 봇이 이미 처리한 글(그 뒤 취소·삭제했어도 다시 적지 않아요)
            return None
        if late and any(t.get("src") != "카톡" and all(t[k] == trade[k] for k in ("who", "side", "code", "date", "qty", "price")) for t in store["trades"]):
            _done(store, [mid])                       # 봇이 꺼진 동안 앱에서 손으로 넣은 같은 매매
            return None
        got = add_trade(store, trade)
        if isinstance(got, tuple):
            _done(store, [mid])
            if fresh:
                store["people"].setdefault(who, {"aliases": [sender], "auto": True})
        return got
    r = remote.update(put)
    if r is None:
        return None                                   # 이미 적은 글
    if isinstance(r, str):
        return f"{BOT} {r}"
    before, after = r
    ans = trade_text(trade, position(after, bars), position(before, bars))
    if fresh:
        others = [n for n, v in people.items() if not v.get("auto")]
        people[who] = {"aliases": [sender], "auto": True}
        ans += f"\n📒 '{who}' 장부를 새로 만들었어요" + (f". 원래 장부({' · '.join(others)})가 있으면 '나는 {others[0]}'처럼 적어 주세요" if others else "")
    return ans


def _done(store: dict, ids) -> None:
    old = store.get("done", [])
    store["done"] = (old + [i for i in ids if i not in old])[-1000:]


def add_trade(store: dict, t: dict) -> tuple[list, list] | str | None:
    """장부에 한 줄 더하기 → (그 종목의 이전 기록, 이후 기록) / 이미 있으면 None / 안 되면 이유 글."""
    if any(x["id"] == t["id"] for x in store["trades"]):
        return None
    if len(store["trades"]) >= MAX_TRADES:
        return "장부가 가득 찼어요"
    before = [x for x in store["trades"] if x["who"] == t["who"] and x["code"] == t["code"]]
    have = position(before)["qty"]
    if t["side"] == "sell" and t["qty"] > have:
        return f"{t['who']} 장부에 {t['name']}은(는) {have:,}주뿐이라 {t['qty']:,}주 매도를 적지 않았어요"
    store["trades"].append(t)
    return before, before + [t]


# ─────────────────────────── 앱에서 표로 고치기 ───────────────────────────
def oversold(trades: list[dict]) -> str | None:
    """갖고 있던 것보다 많이 판 줄이 있으면 이유 글."""
    have: dict[str, int] = {}
    for t in sorted(trades, key=lambda t: t["date"]):
        q = int(t["qty"])
        if t["side"] == "sell" and q > have.get(t["code"], 0):
            return f"{t['date']} {t['name']} {q:,}주 매도: 그때 갖고 있던 건 {have.get(t['code'], 0):,}주예요"
        have[t["code"]] = have.get(t["code"], 0) + (q if t["side"] == "buy" else -q)
    return None


def apply_edits(store: dict, who: str, edits: dict[str, dict], adds: list[dict], dels: set[str]) -> str | None:
    """고친 줄·더한 줄·지운 줄만 장부에 반영해요(그사이 카톡으로 들어온 기록은 그대로). 안 되면 이유 글, 되면 None."""
    old = [t for t in store["trades"] if t["who"] == who]
    new = [{**t, **edits.get(t["id"], {})} for t in old if t["id"] not in dels] + adds
    bad = oversold(new)
    if bad:
        return bad
    if len(store["trades"]) - len(old) + len(new) > MAX_TRADES:
        return "장부가 가득 찼어요"
    if new != old:
        _done(store, sorted(dels))
        store.setdefault("undo_edit", {})[who] = {"old": old, "after": [t["id"] for t in new]}
        store["trades"] = [t for t in store["trades"] if t["who"] != who] + new
    return None


def undo_edit(store: dict, who: str) -> bool:
    """앱에서 마지막으로 고친 것을 되돌려요. 그 뒤에 새로 들어온 기록은 남겨요. 한 번 더 누르면 다시 고친 상태로 돌아가요."""
    u = (store.get("undo_edit") or {}).get(who)
    if not u:
        return False
    cur = [t for t in store["trades"] if t["who"] == who]
    known = set(u["after"]) | {t["id"] for t in u["old"]}
    new = u["old"] + [t for t in cur if t["id"] not in known]
    store["undo_edit"][who] = {"old": cur, "after": [t["id"] for t in new]}
    store["trades"] = [t for t in store["trades"] if t["who"] != who] + new
    return True


# ─────────────────────────── 진입 비교 · 보유 바로 고치기 ───────────────────────────
def entries(store: dict, who: str) -> dict[str, dict]:
    """한 사람의 종목별 진입 기록: 매매마다 꼬리표(첫 진입·재진입·불타기·물타기·일부 매도·정리)와 그 뒤 평단·수량.
    → {코드: {name, events, first, first_price, last, qty, avg, open_first}}"""
    out = {}
    for code, raw in by_person(store, who).items():
        ts = sorted(raw, key=lambda t: t["date"])
        q, avg, ev, open_first, entered = 0, 0.0, [], None, False
        for t in ts:
            px, n = float(t["price"]), int(t["qty"])
            if t["side"] == "buy":
                if q <= 0:
                    tag = "재진입" if entered else "첫 진입"
                    entered, open_first = True, t["date"]
                else:
                    tag = "불타기" if px > avg else "물타기" if px < avg else "추가"
                avg, q = (avg * q + px * n) / (q + n), q + n
            else:
                n = min(n, q)
                q -= n
                tag = "정리" if q <= 0 else "일부 매도"
                if q <= 0:
                    avg = 0.0
            ev.append({"id": t["id"], "date": t["date"], "side": t["side"], "price": px, "qty": n, "tag": tag, "avg": avg, "hold": q})
        if not ev:
            continue
        out[code] = {"name": ts[-1]["name"], "events": ev, "first": ev[0]["date"], "first_price": ev[0]["price"], "last": ev[-1]["date"],
                     "qty": q, "avg": avg, "open_first": open_first if q > 0 else None}
    return out


def open_lot(store: dict, who: str, code: str) -> list[dict]:
    """지금 들고 있는 포지션의 매매(마지막으로 0주가 된 뒤부터). 안 들고 있으면 빈 목록."""
    ts = sorted([t for t in store["trades"] if t["who"] == who and t["code"] == code], key=lambda t: t["date"])
    q, start = 0, 0
    for i, t in enumerate(ts):
        if t["side"] == "buy" and q <= 0:
            start = i
        q += int(t["qty"]) if t["side"] == "buy" else -int(t["qty"])
        q = max(q, 0)
    return ts[start:] if q > 0 else []


def set_holding(store: dict, who: str, code: str, name: str, qty: int, avg: float, date: str | None = None,
                atr: float | None = None, new_id: str | None = None) -> str | None:
    """보유 종목을 '수량·평단'으로 바로 고치기(앱 카드). 지금 포지션의 매수 기록을 평단 그대로인 매수 한 줄로 합치고,
    그 포지션 안에서 판 기록(일부 매도)은 날짜·가격 그대로 남겨요. qty=0이면 지금 포지션을 지워요(✕).
    예전에 다 팔고 끝난 매매는 건드리지 않아요. 되돌리기는 apply_edits의 '방금 고친 것 되돌리기'로."""
    lot = open_lot(store, who, code)
    dels = {t["id"] for t in lot}
    adds = []
    if qty > 0:
        if avg <= 0:
            return "평단가를 넣어 주세요"
        sells = [t for t in lot if t["side"] == "sell"]
        sold = sum(int(t["qty"]) for t in sells)
        buy0 = next((t for t in lot if t["side"] == "buy"), None)
        d = date or (buy0["date"] if buy0 else None)
        if not d:
            return "날짜가 필요해요"
        adds.append({"id": new_id or uuid.uuid4().hex[:16], "date": d, "time": "", "who": who, "side": "buy",
                     "code": code, "name": name, "price": float(avg), "qty": int(qty) + sold,
                     "atr": atr if atr is not None else (buy0 or {}).get("atr"), "by": "앱", "src": "보유 수정"})
        adds += [dict(t) for t in sells]          # 판 기록은 날짜·가격 그대로 다시 넣어요(합친 매수 뒤)
    elif not lot:
        return None
    return apply_edits(store, who, {}, adds, dels)
