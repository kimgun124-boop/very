"""🌊 SECTOR WAVE 매일 이어 가기: 앱이 이미 받아 둔 일봉·시세로 오늘 단계를 계산하고, 확정된 이력을 GitHub wave 브랜치에 남겨요.

- 새로 받는 자료가 없어요(전 종목 일봉 창고와 실시간 시세를 읽기만 해요). 원본 자료는 고치지 않아요.
- 장중(9:00~15:40)에는 '예비'만 계산하고 저장하지 않아요. 15:40 뒤에 그날 종가로 한 번 확정해 저장해요.
- 며칠 안 켜졌어도 다음에 켜질 때 빠진 날부터 차례로 이어서 계산해요. 같은 날을 두 번 넣어도 기록이 늘지 않아요.
- 시세가 모자라면 단계를 움직이지 않고 마지막 정상 판정을 보여 줘요. 여기서 오류가 나도 다른 화면에는 영향이 없어요.
"""
from __future__ import annotations

import base64
import copy
import gzip
import json
import os
import threading
import time
from datetime import time as dtime

import numpy as np
import requests

import data
import sectorwave as sw

LIVE_VERSION = "2027-01-01-wl2"
BRANCH, FILE = "wave", "wave_state.json.gz"
KRX_DAYS = 25                                   # 정규장 종가를 남겨 두는 날 수(20일 수익률까지 필요)
CLOSE_AT = dtime(15, 40)                        # 이 시각 뒤에 종가를 확정해요(정규장 마감 15:30)


class Busy(Exception):
    """그사이 다른 쪽이 먼저 저장함."""


class Remote:
    def __init__(self, token: str, repo: str):
        self.url = f"https://api.github.com/repos/{repo}/contents/{FILE}"
        self.head = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Cache-Control": "no-cache"}

    def load(self) -> tuple[dict | None, str | None]:
        r = requests.get(self.url, headers=self.head, params={"ref": BRANCH}, timeout=15)
        if r.status_code == 404:
            return None, None
        r.raise_for_status()
        j = r.json()
        S = json.loads(gzip.decompress(base64.b64decode(j["content"])))
        return {**S, "krx": sw.unpack_krx(S.get("krx"))}, j["sha"]

    def save(self, S: dict, sha: str | None, msg: str) -> None:
        raw = gzip.compress(json.dumps({**S, "krx": sw.pack_krx(S.get("krx"))}, ensure_ascii=False, separators=(",", ":")).encode(), 9, mtime=0)
        body = {"message": msg, "branch": BRANCH, "content": base64.b64encode(raw).decode()}
        if sha:
            body["sha"] = sha
        r = requests.put(self.url, headers=self.head, json=body, timeout=25)
        if r.status_code in (409, 422):
            raise Busy(f"저장 겹침({r.status_code})")
        r.raise_for_status()


def load_seed() -> dict:
    with open(os.path.join(sw.DIR, "wave_seed.json"), encoding="utf-8") as f:
        S = json.load(f)
    return {**S, "krx": sw.unpack_krx(S.get("krx"))}


def apply_edit(mp: dict, ed: dict | None) -> dict:
    """저장소의 기본 분류 + 앱에서 고친 것(넣은 종목·뺀 종목). 뺀 종목도 제외일 전 기록에는 그대로 남아요."""
    mp = copy.deepcopy(mp)
    by = {i["name"]: i for i in mp["industries"]}
    for op, ind, code, name, d in (ed or {}).get("chg") or []:            # 적은 순서대로(뺐다가 다시 넣어도 맞게)
        if ind not in by:
            continue
        ls = by[ind]["stocks"]
        cur = next((x for x in ls if x[0] == code and not x[3]), None)
        if op == "add" and cur is None:
            ls.append([code, name, d, ""])
        elif op == "drop" and cur is not None:
            if (cur[2] or "") >= d and cur[2]:
                ls.remove(cur)                               # 아직 시작도 안 한 편입을 취소한 셈
            else:
                cur[3] = d
    return mp


class Live:
    """arrs() → 전 종목 일봉 배열 · quotes(codes) → 실시간 시세 · names() → {코드: 이름}"""

    def __init__(self, arrs, quotes, names, remote: Remote | None = None, now=data.now_kst):
        self.f_arrs, self.f_quotes, self.f_names, self.remote, self.now = arrs, quotes, names, remote, now
        self.S: dict | None = None
        self.synced = remote is None                         # 저장소 기록을 한 번이라도 확인했는지(못 했으면 저장하지 않아요)
        self.lock = threading.RLock()
        self.arr: dict = {}
        self.M, self.key, self.out = None, None, None
        self.err = ""
        self.t_try = 0.0

    # ───────── 기록 불러오기 · 저장 ─────────
    def load(self) -> dict:
        if self.S is None:
            self.S = load_seed()
        if not self.synced and time.time() - self.t_try > 60:
            self.t_try = time.time()
            try:
                got, _ = self.remote.load()
                self.synced, self.err = True, ""
                if got and got.get("format") == sw.FORMAT:
                    if got.get("seed") == self.S.get("seed") and str(got["thru"]) >= str(self.S["thru"]):
                        self.S = got
                    else:                                    # 처음 이력을 새로 만들었으면 그걸 쓰고, 고친 분류·종가 장부만 이어받아요
                        self.S = {**self.S, "edit": got.get("edit") or {}, "krx": {**got.get("krx", {}), **self.S.get("krx", {})}}
            except (requests.RequestException, ValueError, KeyError, OSError) as e:
                self.err = f"지난 기록을 못 불러왔어요({type(e).__name__}). 1분 뒤 다시 해요."
        return self.S

    def _push(self, fn, msg: str) -> str:
        """받기 → fn(기록) → 저장. 오류 글(없으면 빈 글)."""
        if self.remote is None:
            return ""
        for k in range(4):
            try:
                got, sha = self.remote.load()
                new = fn(got)
                if new is None:
                    return ""
                self.remote.save(new, sha, msg)
                return ""
            except Busy:
                time.sleep(0.6 * (k + 1))
            except (requests.RequestException, ValueError, KeyError, OSError) as e:
                return f"저장하지 못했어요({type(e).__name__})."
        return "동시에 저장이 겹쳤어요. 다음에 다시 저장해요."

    def save_days(self) -> None:
        """확정된 날까지의 기록 저장. 저장소 쪽이 더 앞서 있으면 덮어쓰지 않아요."""
        if not self.synced:
            return
        S = copy.deepcopy(self.S)

        def fn(got):
            if got and got.get("seed") == S.get("seed") and str(got.get("thru")) >= str(S["thru"]):
                return None
            return {**S, "edit": (got or {}).get("edit") or S.get("edit") or {}}
        e = self._push(fn, f"🌊 섹터 파도 {S['thru']}")
        if e:
            self.err = e

    def edit(self, fn) -> str:
        """분류·연결 고치기: fn(edit)이 고친 dict. 바로 반영하고 저장해요."""
        with self.lock:
            ed = copy.deepcopy(self.load().get("edit") or {})
            fn(ed)
            if self.remote is not None and not self.synced:
                return "지난 기록을 아직 못 불러와서 고치지 않았어요. 잠시 뒤 다시 해 주세요."
            self.S = {**self.S, "edit": ed}
            self.out = None
        return self._push(lambda got: {**(got or self.S), "edit": ed}, "🌊 섹터 파도 분류 고침")

    # ───────── 계산 ─────────
    def refresh(self) -> dict:
        with self.lock:
            return self._refresh()

    def _refresh(self) -> dict:
        S, R = self.load(), sw.load_rules()
        ed = S.get("edit") or {}
        mp = apply_edit(sw.load_map(), ed)
        if ed.get("off"):
            self.out = {"off": True, "items": {}, "map": mp, "rules": R, "asof": S["thru"], "err": self.err}
            return self.out
        now = self.now()
        today = now.date()
        td = data.is_trading_day(today)
        opened = td and dtime(9, 0) <= now.time() < CLOSE_AT
        pre = td and dtime(7, 50) <= now.time() < dtime(9, 0)            # 장 전에는 시세 창구가 오늘 것으로 바뀌는 중이라 안 써요
        sd = (np.datetime64(today, "D") if td and now.time() >= dtime(9, 0) else
              np.busday_offset(np.datetime64(today, "D"), -1, roll="forward", holidays=data.KRX_HOL) if td else
              np.busday_offset(np.datetime64(today, "D"), 0, roll="backward", holidays=data.KRX_HOL))
        self.arr.update({c: a for c, a in (self.f_arrs() or {}).items() if a is not None and len(a[0])})
        status, live, L, note = "종가 확정", False, None, ""
        pre_st: dict = {}
        if len(self.arr) >= 300:
            key = (str(sd), len(self.arr), sum(int(a[0][-1].astype("int64")) for a in self.arr.values()), len(S.get("krx") or {}))
            if self.key != key:
                self.M, self.key = sw.matrix(self.arr, S.get("krx"), last=sd), key
            M = self.M
            q = {} if pre else {c: v for c, v in (self.f_quotes(tuple(M["codes"])) or {}).items() if v}
            L = sw.with_quotes(M, sd, q) if self._same_session(M, sd, q) else M
            used = L is not M
            if used or (len(M["d"]) and M["d"][-1] >= sd):
                self._confirm(S, L, mp, R, sd if opened else sd + np.timedelta64(1, "D"), used, opened)
                S = self.S
                if str(sd) > S["thru"]:
                    status = "장중 잠정" if opened else "갱신 대기"
                    live = opened
                if not opened and S["thru"] < str(sd):
                    note = f"{str(sd)[5:].replace('-', '/')} 시세가 모자라 마지막 정상 판정을 보여 줘요"
            else:
                status = "갱신 대기"
                note = "최근 거래일 일봉을 기다리는 중이라 마지막 정상 판정을 보여 줘요" if S["thru"] < str(sd) else ""
                status = "종가 확정" if S["thru"] >= str(sd) else status
        else:
            note = "전 종목 일봉을 받는 중이라 마지막 기록을 보여 줘요"
        names = {**{s[0]: s[1] for i in mp["industries"] for s in i["stocks"]}, **(self.f_names() or {})}
        items = {}
        for n, ind in enumerate(mp["industries"]):
            k = ind["name"]
            st = S["states"].get(k) or sw.new_state(k)
            m, pv, st2 = (S.get("m") or {}).get(k), None, st
            if live and L is not None:
                x = sw.metrics(L, len(L["d"]) - 1, sw.members(ind, str(sd)), R)
                if x.get("ok"):
                    st2 = sw.step(st, x, R)
                    m, pv = x, st2["stage"]
            items[k] = self._item(n, ind, st, st2, m, pv, R, names, live and pv is not None, status if pv is not None or not live else "종가 확정", note)
        self.out = {"off": False, "items": items, "map": mp, "rules": R, "asof": str(sd) if live else S["thru"], "live": live, "status": status, "note": note, "err": self.err, "edit": ed,
                    "thru": S["thru"], "at": now.strftime("%H:%M")}
        return self.out

    @staticmethod
    def _same_session(M, sd, q) -> bool:
        """받은 시세가 정말 그 세션 것인지: 종목이 충분하고, 그날 일봉이 이미 있으면 가격이 서로 맞아야 해요."""
        ok = {c: v for c, v in q.items() if c in M["pos"] and v.get("price")}
        if len(ok) < 0.6 * len(M["codes"]):
            return False
        flat = [v["price"] == (v.get("base") or v.get("prev")) for v in ok.values()]
        if sum(flat) > 0.4 * len(flat):                      # 거의 다 '전일과 같음' = 장이 안 열렸거나 시세가 다음 날로 넘어간 상태
            return False
        t = int(np.searchsorted(M["d"], sd))
        if t < len(M["d"]) and M["d"][t] == sd:
            r = [abs(v["price"] / M["F"][t, M["pos"][c]] - 1) for c, v in ok.items() if M["traded"][t, M["pos"][c]]]
            return bool(r) and float(np.median(r)) < 0.02
        return True

    def _confirm(self, S, L, mp, R, upto, used, opened):
        """S['thru'] 다음 날부터 upto 전날까지 확정. 산업 대부분의 시세가 있을 때만 앞으로 나가요."""
        end = int(np.searchsorted(L["d"], upto))
        start = int(np.searchsorted(L["d"], np.datetime64(S["thru"]), side="right"))
        krx = dict(S.get("krx") or {})
        if used:                                             # 정규장 종가 장부: 앞날(시세의 기준가) + 확정된 오늘
            codes = L["codes"]                               # 전 종목: 비교 기준인 시장 평균도 정규장 종가로 재야 단계가 맞아요
            for t in (len(L["d"]) - 2, len(L["d"]) - 1):
                if t >= 0 and L["fixed"][t] and t < end:
                    krx[str(L["d"][t])] = {c: round(float(L["F"][t, L["pos"][c]]), 2) for c in codes if L["traded"][t, L["pos"][c]]}
            krx = dict(sorted(krx.items())[-KRX_DAYS:])
        if end <= start:
            if krx != S.get("krx"):
                self.S = {**S, "krx": krx}
            return
        st, ms = {}, {}
        for ind in mp["industries"]:
            s = S["states"].get(ind["name"]) or sw.new_state(ind["name"])
            for t in range(start, end):
                m = sw.metrics(L, t, sw.members(ind, str(L["d"][t])), R)
                s = sw.step(s, m, R)
                if m.get("ok"):
                    ms[ind["name"]] = m
            st[ind["name"]] = s
        last = str(L["d"][end - 1])
        if sum(s["last"] == last for s in st.values()) < 0.8 * len(st):
            return
        self.S = {**S, "states": st, "thru": last, "krx": krx, "m": {**(S.get("m") or {}), **ms}, "rules": R["v"], "at": self.now().strftime("%Y-%m-%d %H:%M")}
        if self.remote is not None:
            threading.Thread(target=self.save_days, daemon=True).start()

    @staticmethod
    def _item(n, ind, st, st2, m, pv, R, names, live, status, note) -> dict:
        v = {**st2, "stage": st["stage"], "ev1": st["ev1"] or st2["ev1"], "leads": st["leads"] or st2["leads"]}
        ok = bool(m and m.get("ok"))
        seen = [s for s in st["seen"] if isinstance(s, int)]
        why = st["hist"][-1] if st["hist"] else None
        ix = st["ix"]                                        # 차트는 확정된 날까지만(장중에 매분 다시 보내지 않게)
        cs = sw.members(ind, m["d"] if m else (st["last"] or "9999"))
        return {"name": ind["name"], "uid": f"{n}", "stage": st["stage"], "via": st["via"] if st["stage"] == 4 else "", "prev": st["prev"], "since": st["since"], "days": st["days"], "seen": seen,
                "on": bool(st["cyc"]), "start": (st["cyc"] or (st["cycles"][-1] if st["cycles"] and st["stage"] in ("S", "X") else {})).get("start"), "n_ev": len(st["evs"]), "last_ev": st["evs"][-1][0] if st["evs"] else None, "lead": st["leads"][0] if st["leads"] else None, "ev1": st["ev1"],
                "m": m if ok else None, "pv": pv, "fl": sw.flags(v, m, R) if ok else {}, "ex": sw.explain(v, m, R) if ok else None, "ix": ix, "hist": st["hist"], "cycles": st["cycles"],
                "codes": cs, "n_all": len(cs), "src": ind["src"] or "앱에서 만든 분류", "ok": bool(ind.get("ok")), "trust": sw.trust(m or {"n": len(cs)}, R), "why": why, "nm": names,
                "asof": (m or {}).get("d") or st["last"], "status": status, "live": live, "note": note}
