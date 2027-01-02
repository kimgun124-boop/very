"""⚡ 홈 관심종목 보드 — 브라우저 안에서 도는 화면(Streamlit 컴포넌트 v2).

왜 따로 만들었나: 종목을 누를 때마다 Streamlit이 파이썬을 다시 돌리면 0.1초 안에 바뀔 수가 없어요.
그래서 숫자·차트·뉴스·수급을 한 묶음으로 브라우저에 넘겨 두고, 아래는 모두 브라우저가 혼자 해요(서버를 기다리지 않아요).
  · 종목 누르기 → 숫자·차트·뉴스·수급이 바로 바뀜
  · 끌어서 분야 옮기기·순서 바꾸기 · ✕ 한 번에 빼기(되돌리기 있음) · 검색해서 한 번에 넣기
고친 내용은 먼저 화면에 반영하고, 저장은 파이썬이 뒤에서 해요(`on_act_change`). 비밀번호 확인은 서버가 해요(브라우저 말은 믿지 않아요).
"""
from __future__ import annotations

import hashlib

import streamlit as st

import lwchart

NAME = "wl_board"
WB_VERSION = "2027-01-02-wb2"


def available() -> bool:
    """이 서버의 Streamlit이 컴포넌트 v2를 지원하는지(없으면 예전 화면을 그대로 써요)."""
    try:
        return hasattr(st.components, "v2") and hasattr(st.components.v2, "component")
    except Exception:  # noqa: BLE001
        return False


_CSS = r"""
:host{display:block}
*{box-sizing:border-box}
.wb{--p:var(--pri,#5B47F5);--pi:var(--pri-ink,#4634D8);--soft:var(--pri-soft,#EFEDFF);--k:var(--ink,#1C2430);--sb:var(--sub,#6B7280);--ln:var(--line,#E6E9EE);--ln2:var(--line2,#F0F2F6);
  --up:#D6333B;--dn:#1F66C9;position:relative;color:var(--k);font-family:'SUIT Variable','Pretendard Variable',Pretendard,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;
  font-size:15px;line-height:1.45;-webkit-font-smoothing:antialiased}
.wb button{font:inherit;color:inherit;cursor:pointer;border:0;background:none;padding:0}
.wb .num{font-variant-numeric:tabular-nums}
.up{color:var(--up)}.dn{color:var(--dn)}.flat{color:var(--sb)}
/* 위쪽 줄: 검색 · 상태 */
.top{display:flex;gap:.6rem;align-items:center;margin:0 0 .85rem;position:relative}
.sbox{flex:1;position:relative;min-width:0}
.sbox input{width:100%;height:46px;border:1.5px solid var(--ln);border-radius:12px;padding:0 3rem 0 2.7rem;font:inherit;font-size:1rem;background:#fff;color:var(--k);outline:none;transition:border-color .12s,box-shadow .12s}
.sbox input:focus{border-color:var(--p);box-shadow:0 0 0 4px rgba(91,71,245,.12)}
.sbox input::placeholder{color:#9AA3AF}
.sbox .ic{position:absolute;left:.95rem;top:50%;transform:translateY(-50%);width:20px;height:20px;color:#8A93A1;pointer-events:none}
.sbox .kbd{position:absolute;right:.8rem;top:50%;transform:translateY(-50%);font-size:.74rem;color:#8A93A1;border:1px solid var(--ln);border-radius:6px;padding:.05rem .4rem;background:#F8F9FC;pointer-events:none}
.sbox .kbd:empty{display:none}
.sbox.dis input{background:#F6F7FA;cursor:pointer}
.chip{display:inline-flex;align-items:center;gap:.4rem;height:46px;padding:0 .95rem;border-radius:12px;font-weight:700;font-size:.93rem;white-space:nowrap;border:1.5px solid var(--ln);background:#fff;color:var(--sb)}
.chip.lock:hover{border-color:var(--p);color:var(--pi);background:var(--soft)}
.chip.ok{color:#17824A;background:#EAF7F0;border-color:#CDEBDB;cursor:default}
button.chip.ok{cursor:pointer}button.chip.ok:hover{border-color:#9ED9BB}
.chip svg{width:17px;height:17px}
/* 검색 결과 */
.res{position:absolute;left:0;right:0;top:calc(100% + 6px);z-index:30;background:#fff;border:1px solid var(--ln);border-radius:14px;box-shadow:0 12px 36px rgba(16,24,40,.16);max-height:min(430px,62vh);overflow:auto;padding:.35rem}
.res[hidden]{display:none}
.rr{display:flex;align-items:center;gap:.6rem;padding:.55rem .65rem;border-radius:10px;cursor:pointer;min-width:0}
.rr.on,.rr:hover{background:var(--soft)}
.rr .nm{font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.rr .cd{font-size:.82rem;color:var(--sb);flex:none}
.rr .tag{font-size:.72rem;font-weight:800;color:var(--pi);background:var(--soft);border-radius:6px;padding:.05rem .4rem;flex:none}
.rr .sp{flex:1}
.rr .to{display:flex;gap:.3rem;flex-wrap:wrap;justify-content:flex-end}
.rr .to button{font-size:.8rem;font-weight:700;color:var(--pi);background:#fff;border:1px solid #D9D4FF;border-radius:999px;padding:.12rem .6rem;white-space:nowrap}
.rr .to button:hover,.rr .to button.best{background:var(--p);color:#fff;border-color:var(--p)}
.rr.have{opacity:.55;cursor:default}.rr .done{font-size:.8rem;font-weight:700;color:#17824A;flex:none}
.res .emp{padding:1rem;color:var(--sb);text-align:center;font-size:.93rem}
.res .hd{padding:.3rem .65rem .15rem;font-size:.78rem;font-weight:700;color:var(--sb)}
/* 본문: 왼쪽 목록 · 오른쪽 자세히 */
.main{display:grid;grid-template-columns:minmax(400px,42%) minmax(0,1fr);gap:1.1rem;align-items:start}
.list{display:flex;flex-direction:column;gap:.75rem;min-width:0}
.sec{background:#fff;border:1.5px solid var(--c1,var(--ln));border-radius:14px;padding:.2rem .45rem .35rem;transition:border-color .12s,background .12s,box-shadow .12s}
.sec.over{border-color:var(--p);background:#FBFAFF;box-shadow:0 0 0 4px rgba(91,71,245,.10)}
.sh{position:relative;display:flex;flex-wrap:wrap;align-items:center;gap:.3rem .45rem;padding:.6rem 2.4rem .4rem .35rem;border-bottom:1px solid var(--c5,var(--ln2));min-height:2.6rem}
.sh .hd{width:9px;height:9px;border-radius:50%;background:var(--c2,#C5CBD6);flex:none}
.sh .t{font-weight:800;font-size:1.04rem;letter-spacing:-.02em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.sh .m{font-size:.84rem;color:var(--sb);white-space:nowrap}
.sh .ib.ad{position:absolute;right:.35rem;top:.5rem}
.sh input{font:inherit;font-weight:800;font-size:1.04rem;border:1.5px solid var(--p);border-radius:8px;padding:.1rem .45rem;width:9em;outline:none}
/* 🌊 산업 단계(wave_view.py): 평균 옆 단계 배지(누르면 테마 › 섹터 파도) + 산업 지표 한 줄(누르면 여기서 바로 근거). 자리가 모자라면 배지만 다음 줄로 */
.sh .wvb{display:inline-flex;align-items:center;gap:.25rem;cursor:pointer;flex:none;border-radius:8px;padding:.1rem 0}
.sh .wvb>i{font-style:normal;font-weight:800;color:#6B7280;transition:transform .12s}.sh .wvb:hover .wv-b{filter:brightness(.96)}.sh .wvb:hover>i{transform:translateX(2px);color:var(--k)}.sh .wvb.ing{opacity:.5}
.wb button.sw{display:flex;align-items:center;gap:.25rem .5rem;flex-wrap:wrap;width:100%;text-align:left;padding:.4rem .35rem;border-bottom:1px solid var(--c5,var(--ln2));font-size:.84rem;color:var(--sb);line-height:1.45;border-radius:0}
.wb button.sw:hover{background:#F8F9FC}.wb button.sw.on{background:var(--c3,var(--soft))}
.sw .go{margin-left:auto;color:#6B7280;font-weight:700}.sw .go i{font-style:normal}
.wb .sw:focus-visible,.wb .wvb:focus-visible{outline:2px solid #5389CB;outline-offset:-2px}
.wdet{background:#fff;border:1.5px solid var(--c1,var(--ln));border-radius:14px;padding:1rem 1.1rem;min-width:0;position:sticky;top:.6rem;max-height:calc(100vh - 1.2rem);overflow:auto;container-type:inline-size}
.ph1 .wdet{position:static;max-height:none;margin:.3rem 0 .5rem;padding:.8rem .75rem}
.ib{width:30px;height:30px;border-radius:8px;display:inline-flex;align-items:center;justify-content:center;color:#8A93A1;flex:none}
.ib:hover{background:var(--soft);color:var(--pi)}
.ib svg{width:18px;height:18px}
.ro{display:none}.ed .ro{display:inline-flex}
.r{position:relative;display:grid;grid-template-columns:minmax(0,1fr) 92px 104px;gap:.6rem;align-items:center;padding:.55rem .5rem;border-radius:10px;cursor:pointer;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none;border-bottom:1px solid var(--c5,var(--ln2));transition:background .08s}
.r:last-child{border-bottom:0}
.r:hover{background:rgba(255,255,255,.78)}
.r.on{background:var(--c3,var(--soft));box-shadow:inset 3px 0 0 var(--c2,var(--p))}
.r:active{background:var(--c3,var(--soft))}
.byal.ed .r{cursor:pointer}
.ed .r{cursor:grab}
.r .nm{font-weight:800;font-size:1.04rem;display:flex;flex-wrap:wrap;align-items:center;gap:.2rem .35rem;min-width:0}
.r .nm .nt{min-width:0;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.r .sub{font-size:.82rem;color:var(--sb);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.r .p{text-align:right;font-variant-numeric:tabular-nums;line-height:1.3}
.r .p b{display:block;font-size:1.03rem;font-weight:800}
.r .p em{display:block;font-style:normal;font-weight:800;font-size:.93rem}
.r svg.sp{width:92px;height:30px;display:block}
.r .x{position:absolute;right:-7px;top:-7px;width:24px;height:24px;border-radius:50%;background:#fff;border:1px solid var(--ln);box-shadow:0 2px 6px rgba(16,24,40,.14);color:#6B7280;display:none;align-items:center;justify-content:center;z-index:3}
.r .x:hover{background:#FDECEC;color:var(--up);border-color:#F6C5C8}
.r .x svg{width:13px;height:13px}
.ed .r:hover .x{display:flex}
.r.skel .p b,.r.skel .p em{color:#B4BBC6;font-weight:600}
.badge{font-size:.7rem;font-weight:800;color:#C0262E;background:#FCE4E5;border-radius:6px;padding:.03rem .35rem;flex:none;white-space:nowrap}
.b120{font-size:.7rem;font-weight:800;color:#8A5200;background:#FFEBC2;border-radius:6px;padding:.03rem .38rem;flex:none;white-space:nowrap}
.al{font-size:.7rem;font-weight:800;border-radius:6px;padding:.03rem .38rem;flex:none;color:#0B7D56;background:#D9F6E8;white-space:nowrap}
.al.n{color:#5B6573;background:#EAEDF2}.al.r{color:#2358B8;background:#E1ECFB}
.r .dt,.dh .dt{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--c2,#C5CBD6);margin-right:.35rem;flex:none;vertical-align:baseline}
/* 보기 바: 분야별·배열별 + 정배열 거르기 */
.fbar{display:flex;align-items:center;gap:.45rem .7rem;flex-wrap:wrap;padding:0 .1rem .05rem}
.fcs{display:flex;gap:.35rem;flex-wrap:wrap}
.wb .ordb{display:inline-flex;align-items:center;gap:.3rem;height:32px;padding:0 .8rem;border-radius:999px;border:1.5px solid var(--ln);background:#fff;font-size:.86rem;font-weight:800;color:var(--k);margin-left:auto}
.wb .ordb:hover{background:#F5F6F9}.wb .ordb.on{background:var(--soft);border-color:var(--p);color:var(--pi)}
.ordbox{display:flex;flex-direction:column;gap:.45rem;margin-top:.55rem}
.ordh{display:flex;align-items:center;gap:.7rem;justify-content:space-between;padding:.15rem .15rem .2rem}
.ordh b{display:block;font-size:1.02rem;font-weight:800;color:var(--k)}.ordh span{font-size:.82rem;color:var(--sb)}
.wb .ordh .done{flex:none;background:var(--p);color:#fff;border-radius:10px;padding:.5rem 1.05rem;font-weight:800;font-size:.9rem}
.ord{display:flex;align-items:center;gap:.5rem;background:#fff;border:1.5px solid var(--c1,var(--ln));border-radius:12px;padding:.5rem .55rem .5rem .7rem;transition:box-shadow .25s}
.ord.just{box-shadow:0 0 0 3px var(--c3,#EEF0F4)}
.ord .no{flex:none;width:1.3rem;text-align:center;font-size:.8rem;font-weight:800;color:var(--sb)}
.ord .hd{flex:none;width:9px;height:9px;border-radius:50%;background:var(--c2,#C5CBD6)}
.ord .t{font-weight:800;font-size:1rem;color:var(--k);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ord .m{font-size:.82rem;color:var(--sb);white-space:nowrap}
.ord .ob{margin-left:auto;display:flex;gap:.3rem;flex:none}
.wb .ord .ob button{min-width:38px;height:36px;padding:0 .55rem;border-radius:9px;border:1px solid var(--ln);background:#fff;font-size:.92rem;font-weight:800;color:var(--k);display:inline-flex;align-items:center;justify-content:center;gap:.25rem}
.wb .ord .ob button:hover:not(:disabled){background:#F3F5F9;border-color:#D5DAE3}
.wb .ord .ob button:disabled{opacity:.28;cursor:default}
.ord .ob button i{font-style:normal;font-size:.78rem;font-weight:700}
@media(max-width:640px){.ord .m{display:none}.ord .ob button i{display:none}.wb .ordb{margin-left:0}}
.wb .fc{display:inline-flex;align-items:center;gap:.35rem;height:32px;padding:0 .75rem;border-radius:999px;border:1.5px solid #DDE2EA;background:#F6F7FA;font-size:.86rem;font-weight:700;color:var(--sb);transition:background .08s,border-color .08s}
.wb .fc b{font-weight:800;font-variant-numeric:tabular-nums}
.wb .fc:hover{border-color:#CBD2DC;color:var(--k)}
.wb .fc.on{background:var(--soft);color:var(--pi);border-color:var(--p)}
.wb .fc[data-f=A].on{background:#D9F6E8;color:#0B7D56;border-color:#6FD3A8}
.wb .fc[data-f=N].on,.wb .fc[data-f=U].on{background:#EAEDF2;color:#3B4452;border-color:#B8C0CC}
.r.drag{opacity:.35}
.ghost{position:fixed;left:0;top:0;z-index:9999;pointer-events:none;background:#fff;border:1.5px solid var(--p);border-radius:12px;box-shadow:0 14px 36px rgba(91,71,245,.28);opacity:.97;transform:rotate(-1.2deg)}
.r.ib4{box-shadow:0 -2px 0 0 var(--p)}.r.ia4{box-shadow:0 2px 0 0 var(--p)}
.newsec{border:2px dashed #CFC9FF;border-radius:14px;color:var(--pi);text-align:center;font-weight:700;padding:.85rem;background:#FCFBFF;display:none}
.ed .newsec{display:block}
.newsec.over{background:var(--soft);border-color:var(--p)}
.addrow{display:none;width:100%;margin:.2rem 0 .1rem;padding:.5rem;border-radius:10px;color:var(--pi);font-weight:700;font-size:.9rem;border:1.5px dashed #D9D4FF}
.ed .addrow{display:block}
.addrow:hover{background:var(--soft)}
.empty{padding:2rem 1rem;text-align:center;color:var(--sb);border:1.5px dashed var(--ln);border-radius:14px;background:#fff}
/* 자세히 */
.det{background:#fff;border:1.5px solid var(--c1,var(--ln));border-radius:14px;padding:1rem 1.1rem 1.1rem;min-width:0;position:sticky;top:.6rem}
.dh{display:flex;align-items:baseline;gap:.7rem;flex-wrap:wrap}
.dh .n{font-size:1.45rem;font-weight:800;letter-spacing:-.025em}
.dh .c{font-size:.9rem;color:var(--sb)}
.dh .pr{font-size:1.45rem;font-weight:800;margin-left:auto;font-variant-numeric:tabular-nums}
.dh .ch{font-size:1.1rem;font-weight:800}
.dh a{font-size:.9rem;font-weight:700;color:var(--pi);text-decoration:none;white-space:nowrap}
.dh a:hover{text-decoration:underline}
.dh .al,.dh .b120{font-size:.8rem;padding:.1rem .5rem;align-self:center}
.alm{margin:.35rem 0 0;font-size:.82rem;color:var(--sb);line-height:1.6}.alm b{color:var(--k);font-weight:700;font-variant-numeric:tabular-nums}.alm em{font-style:normal;font-weight:800;color:var(--k);margin-right:.4rem}
.fx{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.4rem;margin:.8rem 0 .7rem}
.fx div{background:#F7F8FA;border-radius:10px;padding:.45rem .65rem;min-width:0}
.fx span{display:block;font-size:.76rem;color:var(--sb)}
.fx b{display:block;font-size:1.02rem;font-weight:800;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tb{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap;margin-bottom:.4rem}
.seg{display:inline-flex;background:#F1F3F7;border-radius:9px;padding:2px}
.seg button{padding:.22rem .65rem;border-radius:7px;font-size:.84rem;font-weight:700;color:var(--sb)}
.seg button.on{background:#fff;color:var(--k);box-shadow:0 1px 3px rgba(16,24,40,.14)}
.ma{display:flex;gap:.7rem;flex-wrap:wrap;font-size:.76rem;color:var(--sb);margin-left:auto}
.ma span{display:inline-flex;align-items:center;gap:.25rem}.ma i{display:inline-block;width:12px;height:3px;border-radius:2px}
.cwrap{position:relative;height:360px}
.cwrap .cv{position:absolute;inset:0}
.lg{position:absolute;left:8px;top:4px;z-index:2;font-size:.75rem;color:#5B6573;display:flex;gap:.55rem;flex-wrap:wrap;pointer-events:none;background:rgba(255,255,255,.82);border-radius:6px;padding:0 .2rem}
.lg b{font-weight:700;color:var(--k)}
.cmsg{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:var(--sb);font-size:.92rem;z-index:1;background:#fff}
.two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.7rem;margin-top:.8rem}
.trl{margin-top:.75rem}.trl:empty{display:none}
.trl h5{margin:0 0 .4rem;font-size:.98rem;font-weight:800}.trl h5 small{font-weight:600;color:var(--sb);font-size:.78rem;margin-left:.35rem}
.trl .lk{font-size:.85rem;color:var(--sb);background:#F8F9FC;border-radius:10px;padding:.5rem .75rem}
.trr{display:flex;flex-direction:column;gap:.3rem;max-height:236px;overflow:auto}
.wb .tri{display:flex;align-items:center;gap:.55rem;padding:.45rem .7rem;border-radius:10px;background:#F8F9FC;text-align:left;font-size:.93rem;font-variant-numeric:tabular-nums;width:100%;border-left:4px solid transparent}
.wb .tri:hover,.wb .tri.on{background:#EEF0F6}.wb .tri.b{border-left-color:var(--up)}.wb .tri.s{border-left-color:var(--dn)}
.tri .dt{font-weight:800;white-space:nowrap}.tri .dt small{font-weight:600;color:var(--sb);margin-left:.15rem}
.tri .sd{font-size:.78rem;font-weight:800;border-radius:5px;padding:.05rem .45rem;white-space:nowrap}.tri.b .sd{background:#FDECEC;color:var(--up)}.tri.s .sd{background:#EAF1FB;color:var(--dn)}
.tri .w{color:var(--sb);font-weight:700;white-space:nowrap}.tri b{font-weight:800;white-space:nowrap}.tri .am{margin-left:auto;color:var(--sb);font-size:.84rem;white-space:nowrap}
.lg .lt{font-weight:800}.lg .lt.b{color:var(--up)}.lg .lt.s{color:var(--dn)}
.ma .mk{width:auto!important;height:auto!important;background:none!important;font-style:normal;font-size:.78rem;line-height:1}.ma .mk.b{color:var(--up)}.ma .mk.s{color:var(--dn)}
.s3{background:#F8F9FC;border-radius:12px;padding:.75rem .9rem;min-width:0}
.s3 h5{margin:0 0 .35rem;font-size:.98rem;font-weight:800}
.s3 h5 small{font-weight:600;color:var(--sb);font-size:.78rem;margin-left:.35rem}
.s3 ol{margin:0;padding-left:1.1rem}
.s3 li{font-size:.95rem;line-height:1.5;margin:0 0 .25rem;overflow-wrap:anywhere}
@media(max-width:640px){.wb .tri{flex-wrap:wrap;gap:.2rem .45rem;font-size:.9rem}.tri .am{margin-left:0}.trr{max-height:320px}}
.s3 li::marker{color:var(--p);font-weight:800}
.s3 a{color:var(--k);text-decoration:none}.s3 a:hover{color:var(--pi);text-decoration:underline}
.s3 li small{display:block;color:var(--sb);font-size:.8rem}
.s3 p{margin:.2rem 0 0;font-size:.85rem;color:var(--sb)}
.s3 p a{color:var(--sb);text-decoration:underline}
/* 알림 */
.toast{font-family:'SUIT Variable','Pretendard Variable',Pretendard,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;position:fixed;left:0;top:0;z-index:60;width:max-content;background:#1C2430;color:#fff;border-radius:12px;padding:.65rem .6rem .65rem 1rem;display:flex;align-items:center;gap:.8rem;box-shadow:0 10px 30px rgba(16,24,40,.3);font-size:.93rem;max-width:calc(100% - 20px)}
.toast[hidden]{display:none}
.toast button{color:#C9C2FF;font-weight:800;padding:.2rem .6rem;border-radius:8px;white-space:nowrap}
.toast button:hover{background:rgba(255,255,255,.12)}
.toast.err{background:#9B1C24}
/* 휴대폰 */
.ph1 .main{grid-template-columns:minmax(0,1fr)}
.ph1 .det{position:static;margin:.3rem 0 .5rem;padding:.8rem .75rem .9rem;border-color:var(--c1,var(--ln))}
.ph1 .cwrap{height:300px}
.ph1 .two{grid-template-columns:minmax(0,1fr)}
.ph1 .fx{grid-template-columns:repeat(3,minmax(0,1fr));gap:.3rem}
.ph1 .fx div{padding:.35rem .45rem}.ph1 .fx b{font-size:.9rem}
.ph1 .dh .n{font-size:1.2rem}.ph1 .dh .pr{font-size:1.2rem}
.ph1 .r{grid-template-columns:minmax(0,1fr) 56px 84px;padding:.65rem .3rem}
.ph1 .r svg.sp{width:56px;height:28px}
.ph1.ed .r .x{display:flex;right:-3px;top:-6px;width:22px;height:22px}
.ph1.ed .r{padding-top:1rem}
.sec{container-type:inline-size}
.badge .td{font-style:normal}
/* 목록 칸이 좁을 때(PC 왼쪽 목록·휴대폰): 작은 차트·가격 칸을 줄여 이름 옆 꼬리표(신고가·120 돌파·정배열)가 한 줄에 들어가게 */
@container (max-width: 600px){
  .wb .r{grid-template-columns:minmax(0,1fr) 60px 80px;gap:.45rem}
  .wb .r svg.sp{width:60px}
  .wb .r .nm{gap:.15rem .22rem}
  .wb .r .badge,.wb .r .b120,.wb .r .al{font-size:.68rem;padding:.02rem .3rem;letter-spacing:-.01em}
  .wb .r .badge .td{display:none}
}
@container (max-width: 440px){
  .wb .sh .t{flex:0 0 auto;max-width:calc(100% - 1.4rem)}
  .wb .sw .go i{display:none}
  .wb .r{grid-template-columns:minmax(0,1fr) 46px 76px;gap:.4rem}
  .wb .r svg.sp{width:46px}
  .wb .r .nm .nt{font-size:.98rem}
}
.ph1 .chip span{display:none}.ph1 .chip{padding:0 .75rem}
.ph1 .rr{flex-wrap:wrap}.ph1 .rr .to{flex-basis:100%;justify-content:flex-start}
@media(max-width:860px){.main{grid-template-columns:minmax(0,1fr)}.det{position:static}}
"""

_HTML = r"""<div class="wb" id="wb"></div><div class="toast" id="toast" hidden></div>"""

_JS = r"""
const LWV = '__LWV__';
const UPC = '#D6333B', DNC = '#1F66C9';
const MAS = __MAS__, MACOL = __MACOL__;
const PERIODS = [['6개월',6],['1년',12],['2년',24],['3년',36],['5년',60]];
// 분야 색: 비슷한 분야는 같은 계열(연한 형광), 분야마다 ±12°만 달라요. 위에서부터 먼저 맞는 규칙을 써요.
const FAM = [
  [/기타|스팩|신규상장|ETF|지수|레버리지|인버스/, -1],
  [/^AI 인프라|설계|팹리스/, 220],
  [/우주|위성|발사체|드론|항공|방산|국방|로봇|휴머노이드|자율주행/, 185],
  [/바이오|제약|헬스|의료|병원|신약|백신|진단/, 150],
  [/은행|증권|금융|보험|카드|크립토|코인|디지털자산|지주|종합상사/, 100],
  [/전력|전선|원전|SMR|원자력|2차전지|배터리|리튬|희토류|전략광물|ESS|연료전지|태양광|풍력|수소|에너지|정유|가스|석유|발전|충전/, 52],
  [/반도체|메모리|파운드리|패키징|OSAT|HBM|기판|MLCC|수동부품|전자부품|디스플레이|OLED|칩|EDA|HDD|하드웨어|통신장비|소부장|유리기판|장비|전공정|후공정|인프라 장비/, 220],
  [/조선|해운|자동차|철강|화학|소재|건설|건자재|인프라|기계|운송|산업재|물류/, 28],
  [/AI|소프트웨어|SW|보안|양자|핀테크|결제|플랫폼|클라우드|네트워크|통신|인터넷|하이퍼스케일러|네오클라우드|데이터센터|IT|빅테크/, 270],
  [/미디어|엔터|게임|화장품|뷰티|소비|유통|인바운드|카지노|면세|여행|백화점|식품|음식|콘텐츠|더마/, 335],
];
// 분야 칸: 목록 순서대로 서로 잘 갈리는 차분한 색 7가지를 돌려 써요(이웃한 칸끼리 색이 확실히 다르게). [테두리, 점·선택 막대, 선택 줄 바탕]
const PAL = [['#9DB2D6', '#4F6FA8', '#F4F7FC'], ['#A8C8B3', '#4C8864', '#F3F8F5'], ['#DDB0BE', '#AE5679', '#FCF4F7'], ['#D9C595', '#A1802C', '#FBF8EF'],
             ['#BCB1DB', '#6C59AD', '#F6F4FB'], ['#9CCACA', '#3C8A8C', '#F1F8F8'], ['#DFB29F', '#B26449', '#FCF5F2']];
const GRAY = ['#C3C8D1', '#7A8394', '#F5F6F8'];
const palTone = c => ({v: `--c0:#FFFFFF;--c1:${c[0]};--c2:${c[1]};--c3:${c[2]};--c5:#EEF0F3`});
const TONES = new Map();
let SEC_ORDER = new Map();
const isGray = sec => { for (const [re, h] of FAM) if (re.test(sec)) return h === -1; return false; };
function setOrder(secs) {                                    // 그릴 때마다 목록 순서로 색을 다시 나눠요
  SEC_ORDER = new Map(); TONES.clear(); let k = 0;
  for (const s of secs) if (!isGray(s) && !SEC_ORDER.has(s)) SEC_ORDER.set(s, k++);
}
function tone(sec) {
  let t = TONES.get(sec); if (t) return t;
  if (isGray(sec)) t = palTone(GRAY);
  else {
    let i = SEC_ORDER.get(sec);
    if (i == null) { let hs = 0; for (const ch of String(sec)) hs = (hs * 31 + ch.charCodeAt(0)) >>> 0; i = hs; }
    t = palTone(PAL[i % PAL.length]);
  }
  TONES.set(sec, t); return t;
}
const AL_TONE = {A: palTone(PAL[1]), N: palTone(GRAY), U: palTone(GRAY)};
const AL_NAME = {A: '정배열', N: '정배열 아님', U: '판정 불가'};
const alignKey = s => s.align === '정배열' ? 'A' : s.align ? 'N' : 'U';
const lsGet = k => { try { return localStorage.getItem(k) || ''; } catch (e) { return ''; } };
const lsSet = (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} };
const lsDel = k => { try { localStorage.removeItem(k); } catch (e) {} };
const INST = new WeakMap();
const G = (window.__wb = window.__wb || {idx:null, hist:{}, lw:null});
const ICON = {
  search:'<svg class="ic" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="9" cy="9" r="5.8"/><path d="m13.5 13.5 3.7 3.7"/></svg>',
  lock:'<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4.2" y="9" width="11.6" height="8" rx="2"/><path d="M7 9V6.6a3 3 0 0 1 6 0V9"/></svg>',
  unlock:'<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4.2" y="9" width="11.6" height="8" rx="2"/><path d="M7 9V6.6a3 3 0 0 1 5.8-1"/></svg>',
  x:'<svg viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="m3 3 8 8M11 3l-8 8"/></svg>',
  plus:'<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M10 4v12M4 10h12"/></svg>',
  pen:'<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="m12.8 4.2 3 3L7 16H4v-3z"/></svg>',
};
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const num = v => v != null && isFinite(v);
const sgn = v => !num(v) ? 'flat' : v > 0 ? 'up' : v < 0 ? 'dn' : 'flat';
const pct = (v, d=1) => num(v) ? (v >= 0 ? '+' : '') + v.toFixed(d) + '%' : '-';
const won = v => !num(v) ? '-' : Math.abs(v) >= 1e4 ? (v/1e4 >= 0 ? '+' : '') + (v/1e4).toLocaleString('ko-KR',{minimumFractionDigits:2,maximumFractionDigits:2}) + '조'
  : Math.abs(v) < 10 ? (v >= 0 ? '+' : '') + v.toFixed(1) + '억' : (v >= 0 ? '+' : '') + Math.round(v).toLocaleString('ko-KR') + '억';
const josa = (w, a, b) => { const c = String(w).trim().slice(-1).charCodeAt(0); return (c >= 0xAC00 && c <= 0xD7A3 ? (c - 0xAC00) % 28 !== 0 : /[0136-8]/.test(String(w).trim().slice(-1))) ? a : b; };
const px = v => num(v) ? Math.round(v).toLocaleString('ko-KR') : '-';
// 한글 초성(ㅅㅅㅈㅈ → 삼성전자)
const CHO = 'ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ';
const cho = s => { let o = ''; for (const ch of s) { const c = ch.charCodeAt(0); o += (c >= 0xAC00 && c <= 0xD7A3) ? CHO[Math.floor((c - 0xAC00) / 588)] : ch; } return o; };
const BRAND = {'코덱스':'kodex','타이거':'tiger','라이즈':'rise','에이스':'ace','키움':'kiwoom','플러스':'plus','하나로':'hanaro','히어로즈':'heroes'};

function spark(v, w, h) {
  if (!v || v.length < 2) return '';
  let lo = Math.min(...v), hi = Math.max(...v); const rg = (hi - lo) || 1;
  const pts = v.map((y, i) => (i / (v.length - 1) * w).toFixed(1) + ',' + (2 + (h - 4) * (1 - (y - lo) / rg)).toFixed(1)).join(' ');
  const col = v[v.length-1] - v[0] > 0 ? UPC : v[v.length-1] - v[0] < 0 ? DNC : '#9CA3AF';
  return `<svg class="sp" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none"><polyline points="${pts}" fill="none" stroke="${col}" stroke-width="1.8" stroke-linejoin="round" vector-effect="non-scaling-stroke"/></svg>`;
}

function loadLW() {
  if (window.LightweightCharts) return Promise.resolve(window.LightweightCharts);
  if (G.lw) return G.lw;
  const src = [`https://cdn.jsdelivr.net/npm/lightweight-charts@${LWV}/dist/lightweight-charts.standalone.production.js`,
               `https://unpkg.com/lightweight-charts@${LWV}/dist/lightweight-charts.standalone.production.js`];
  G.lw = new Promise(res => {
    let i = 0;
    (function next() {
      if (window.LightweightCharts) return res(window.LightweightCharts);
      if (i >= src.length) { G.lw = null; return res(null); }
      const s = document.createElement('script'); s.src = src[i++]; s.onload = next; s.onerror = next; document.head.appendChild(s);
    })();
  });
  return G.lw;
}

export default function (c) {
  const { data, parentElement, setTriggerValue, setStateValue } = c;
  let B = INST.get(parentElement);
  if (!B) { B = make(parentElement, c); INST.set(parentElement, B); }
  B.c = c;
  B.update(data);
}

// Streamlit 안쪽의 어떤 칸이 변형(transform)을 갖고 있으면 position:fixed가 화면이 아니라 그 칸 기준이 돼요 → 실제 위치를 재서 맞춰요
function putFixed(el, left, top) {
  el.style.left = left + 'px'; el.style.top = top + 'px'; el.style.right = 'auto'; el.style.bottom = 'auto'; el.style.transform = el.dataset.rot || 'none';
  const b = el.getBoundingClientRect(); const dx = b.left - left, dy = b.top - top;
  if (Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5) { el.style.left = (left - dx) + 'px'; el.style.top = (top - dy) + 'px'; }
}

function make(root, c0) {
  const wb = root.querySelector('#wb');
  const A = { c: c0 };
  // ───────── 상태 ─────────
  let D = null;                      // 마지막으로 받은 묶음
  let stocks = [];                   // [{code,name,sector,...}] 화면 순서 = 저장 순서
  let sel = null, tf = '일봉', per = '1년', showDet = true, first = true;
  let editable = false, phone = false;
  let sent = 0;                      // 보낸 마지막 번호
  let undo = null, toastT = null, lastMsgId = null, reported = '';
  let res = { open: false, q: '', sector: null, items: [], i: 0 };
  let renaming = null;               // 이름 바꾸는 분야
  let ordering = !!G.ord, ordJust = G.ordJust || null;   // 분야 순서 바꾸기 화면 · 방금 옮긴 분야(저장 뒤 다시 그려져도 이어지게 G에)
  let view = lsGet('wb_view') === 'al' ? 'al' : 'sec';              // 분야별 · 배열별
  let filt = ['A', 'N', 'U'].includes(lsGet('wb_filter')) ? lsGet('wb_filter') : 'all';   // 전체 · 정배열 · 정배열 아님 · 판정 불가
  let W = null, wsel = null, wsec = null, wdet = null, wkey = null;       // 🌊 산업 단계 묶음 · 지금 펼친 산업(과 그 칸)
  let trust = false, trustTry = false, trySeq = 0;              // 이 기기 기억(비밀번호 한 번만)
  const visible = s => filt === 'all' || alignKey(s) === filt;
  const byCode = () => new Map(stocks.map(s => [s.code, s]));
  const layoutOf = () => { const m = new Map(); for (const s of stocks) { if (!m.has(s.sector)) m.set(s.sector, []); m.get(s.sector).push(s.code); } return [...m].map(([s, cs]) => ({s, c: cs})); };

  // ───────── 서버에 보내기 ─────────
  function send(op, extra) {
    sent = Math.round(performance.timeOrigin + performance.now());
    A.c.setTriggerValue('act', Object.assign({seq: sent, op}, extra || {}));
  }
  function commit(next, why) {                      // next = [{s, c:[codes]}] 전체 모양
    const bc = byCode(); const out = [];
    for (const g of next) for (const code of g.c) { const o = bc.get(code) || g.add && g.add[code]; if (o) out.push(Object.assign({}, o, {sector: g.s})); }
    const prev = layoutOf();
    stocks = out;
    const names = {}; stocks.forEach(s => names[s.code] = s.name);
    send('layout', {layout: layoutOf(), names});
    return prev;
  }
  function toast(text, actLabel, act, err, ms) {
    const t = root.querySelector('#toast'); if (!t) return;
    t.className = 'toast' + (err ? ' err' : ''); t.hidden = false;
    t.innerHTML = `<span>${esc(text)}</span>` + (actLabel ? `<button>${esc(actLabel)}</button>` : '');
    t.style.maxWidth = Math.min(560, innerWidth - 24) + 'px';
    { const w = t.getBoundingClientRect().width; putFixed(t, Math.max(8, (innerWidth - w) / 2), innerHeight - t.getBoundingClientRect().height - 18); }
    const b = t.querySelector('button'); if (b) b.onclick = () => { t.hidden = true; act && act(); };
    clearTimeout(toastT); toastT = setTimeout(() => { t.hidden = true; }, ms || 6500);
  }
  function restore(prevLayout, text) {
    const bc = new Map(G.known); const cur = byCode();
    const out = [];
    for (const g of prevLayout) for (const code of g.c) { const o = cur.get(code) || bc.get(code); if (o) out.push(Object.assign({}, o, {sector: g.s})); }
    stocks = out; const names = {}; stocks.forEach(s => names[s.code] = s.name);
    send('layout', {layout: layoutOf(), names}); render(); if (text) toast(text);
  }
  G.known = G.known || new Map();

  // ───────── 분야 순서 바꾸기: 맨 위로 · 한 칸 위 · 한 칸 아래(누르면 바로 저장, 되돌리기 있음) ─────────
  function ordHtml() {
    const L = layoutOf(), bc = byCode(), n = L.length;
    return `<div class="ordbox"><div class="ordh"><div><b>분야 순서 바꾸기</b><span>위에 있는 분야가 관심종목 맨 위에 나와요 · 누르면 바로 저장돼요</span></div><button class="done" id="orddone">완료</button></div>`
      + L.map((g, i) => {
        const rs = g.c.map(c => bc.get(c)).filter(Boolean), avg = avgOf(rs);
        return `<div class="ord${g.s === ordJust ? ' just' : ''}" data-os="${esc(g.s)}" style="${tone(g.s).v}"><span class="no">${i + 1}</span><span class="hd"></span><span class="t">${esc(g.s)}</span>`
          + `<span class="m">${rs.length}종목 · <b class="${sgn(avg)}">${pct(avg, 2)}</b></span><span class="ob">`
          + `<button data-om="top"${i === 0 ? ' disabled' : ''} title="맨 위로">⤒<i>맨 위</i></button>`
          + `<button data-om="up"${i === 0 ? ' disabled' : ''} title="한 칸 위로">▲</button>`
          + `<button data-om="down"${i === n - 1 ? ' disabled' : ''} title="한 칸 아래로">▼</button></span></div>`;
      }).join('') + '</div>';
  }
  function moveSec(s, how) {
    const L = layoutOf(), i = L.findIndex(g => g.s === s); if (i < 0) return;
    const j = how === 'top' ? 0 : how === 'up' ? i - 1 : i + 1;
    if (j < 0 || j >= L.length || j === i) return;
    const prev = layoutOf(); const [g] = L.splice(i, 1); L.splice(j, 0, g);
    commit(L); ordJust = G.ordJust = s; render();
    const el = [...wb.querySelectorAll('.ord')].find(x => x.dataset.os === s); if (el) el.scrollIntoView({block: 'nearest', behavior: 'smooth'});
    toast(`‘${s}’${josa(s, '을', '를')} ${j === 0 ? '맨 위로' : (j + 1) + '번째로'} 옮겼어요.`, '되돌리기', () => restore(prev, '분야 순서를 되돌렸어요.'));
  }

  // ───────── 목록 만들기 ─────────
  function rowHtml(s, own) {
    const has = num(s.price);
    const parts = [num(s.to_hi) ? '고점 ' + pct(s.to_hi) : '', num(s.f5) ? '외인+기관 5일 ' + won(s.f5) : ''].filter(Boolean);
    if (own) parts.unshift(s.sector);
    const sub = parts.length ? (own ? '<i class="dt"></i>' : '') + esc(parts.join(' · ')) : (has ? esc(s.code) : '자료를 받는 중…');
    const al = s.align === '정배열' ? '<span class="al">정배열</span>' : '';
    const b120 = s.b120 ? '<span class="b120" title="지금 값이 직전 120거래일 최고 종가를 넘었어요">120 돌파</span>' : '';
    return `<div class="r${s.code === sel && showDet ? ' on' : ''}${has ? '' : ' skel'}" data-code="${s.code}"${own ? ` style="${tone(s.sector).v}"` : ''}>
      <div style="min-width:0"><div class="nm"><span class="nt">${esc(s.name)}</span>${s.new ? '<span class="badge" title="오늘 52주 신고가"><i class="td">오늘 </i>신고가</span>' : ''}${b120}${al}</div><div class="sub">${sub}</div></div>
      <div>${spark(s.spark, 92, 30)}</div>
      <div class="p"><b>${has ? px(s.price) : '-'}</b><em class="${sgn(s.chg)}">${pct(s.chg, 2)}</em></div>
      <button class="x ro" data-x="${s.code}" aria-label="${esc(s.name)} 빼기">${ICON.x}</button></div>`;
  }
  const avgOf = rs => { const ch = rs.map(r => r.chg).filter(num); return ch.length ? ch.reduce((a, b) => a + b, 0) / ch.length : null; };
  function render() {
    wb.className = 'wb' + (phone ? ' ph1' : '') + (editable ? ' ed' : '') + (view === 'al' ? ' byal' : '');
    const bc = byCode();
    const cn = {A: 0, N: 0, U: 0}; for (const s of stocks) cn[alignKey(s)]++;
    if (filt !== 'all' && filt === 'U' && !cn.U) filt = 'all';
    const top = `<div class="top"><div class="sbox${editable ? '' : ' dis'}">${ICON.search}<input id="q" type="text" autocomplete="off" spellcheck="false" placeholder="${editable ? '종목·ETF 이름이나 코드를 치면 바로 넣어요 (예: 삼성, ㅅㅅ, 코덱스, 069500)' : '종목 이름이나 코드 — 넣으려면 잠금을 풀어 주세요'}" value="${esc(res.q)}"${editable ? '' : ' readonly'}><span class="kbd">${editable ? '/' : ''}</span><div class="res" id="res" hidden></div></div>`
      + (editable ? (trust ? `<button class="chip ok" id="forgetb" title="이 기기에서는 비밀번호를 다시 묻지 않아요. 누르면 기억을 꺼요">${ICON.unlock}<span>편집 중 · 기억됨</span></button>` : `<span class="chip ok">${ICON.unlock}<span>편집 중</span></span>`)
                  : `<button class="chip lock" id="lockb">${ICON.lock}<span>잠금 풀고 편집</span></button>`) + '</div>';
    const chip = (k, lab, n) => `<button class="fc${filt === k ? ' on' : ''}" data-f="${k}">${lab}<b>${n}</b></button>`;
    const fbar = `<div class="fbar"><div class="seg" id="vws"><button data-v="sec" class="${view === 'sec' ? 'on' : ''}">분야별</button><button data-v="al" class="${view === 'al' ? 'on' : ''}">배열별</button></div>`
      + `<div class="fcs">${chip('all', '전체', stocks.length)}${chip('A', '정배열', cn.A)}${chip('N', '정배열 아님', cn.N)}${cn.U ? chip('U', '판정 불가', cn.U) : ''}</div>`
      + (view === 'sec' && stocks.length ? `<button class="ordb${ordering ? ' on' : ''}" id="ordb" title="분야 칸의 위아래 순서를 바꿔요">↕ 분야 순서</button>` : '') + '</div>';
    let list = '';
    setOrder(layoutOf().map(g => g.s));
    if (view === 'sec' && ordering && editable) {
      list = ordHtml();
    } else if (view === 'sec') {
      for (const g of layoutOf()) {
        const all = g.c.map(code => bc.get(code)), rs = all.filter(visible); if (!rs.length) continue;
        const avg = avgOf(rs);
        const wi = W && renaming !== g.s ? W.secs[g.s] : null, wh = wi ? W.head[wi] : null;
        const head = renaming === g.s
          ? `<span class="hd"></span><input id="rn" value="${esc(g.s)}" maxlength="20">`
          : `<span class="hd"></span><span class="t">${esc(g.s)}</span><button class="ib ro" data-ren="${esc(g.s)}" title="분야 이름 바꾸기">${ICON.pen}</button>`;
        const cnt = `${rs.length === all.length ? rs.length : rs.length + '/' + all.length}종목`;
        const avgH = `<b class="${sgn(avg)}">${pct(avg, 2)}</b>`;
        list += `<div class="sec" data-sec="${esc(g.s)}" style="${tone(g.s).v}"><div class="sh">${head}<span class="m">${cnt} · 평균 ${avgH}</span>${wh ? `<button class="wvb wv" data-wgo="${esc(wi)}" title="테마 › 섹터 파도에서 ${esc(wi)} 산업 보기">${wh.g}<i>›</i></button>` : ''}<button class="ib ro ad" data-add="${esc(g.s)}" title="이 분야에 종목 넣기">${ICON.plus}</button></div>`
          + (wh ? `<button class="sw wv${wsel === wi && wsec === g.s ? ' on' : ''}" data-wv="${esc(wi)}">${wh.x}<span>${esc(wh.l)}${wh.t ? ' · ' + esc(wh.t) : ''}</span><span class="go"><i>단계 근거 </i>›</span></button>` : '')
          + `<div class="rows">${rs.map(r => rowHtml(r, false)).join('')}</div></div>`;
      }
    } else {
      for (const k of ['A', 'N', 'U']) {
        const rs = stocks.filter(s => alignKey(s) === k && visible(s)); if (!rs.length) continue;
        const avg = avgOf(rs);
        list += `<div class="sec" data-al="${k}" style="${AL_TONE[k].v}"><div class="sh"><span class="hd"></span><span class="t">${AL_NAME[k]}</span><span class="m">${rs.length}종목 · 평균 <b class="${sgn(avg)}">${pct(avg, 2)}</b></span></div>`
          + `<div class="rows">${rs.map(r => rowHtml(r, true)).join('')}</div></div>`;
      }
    }
    if (!list) list = `<div class="empty">${stocks.length ? '이 조건에 맞는 종목이 없어요.' : '아직 관심종목이 없어요.' + (editable ? ' 위 검색창에서 종목을 넣어 보세요.' : '')}</div>`;
    if (view === 'sec' && !(ordering && editable)) list += `<div class="newsec" id="newsec">여기로 끌어 오면 새 분야가 돼요</div>`;
    wb.innerHTML = top + `<div class="main"><div class="list" id="list">${fbar}${list}</div><div id="detslot"></div></div>`;
    mountDetail(); bindTop(); if (renaming) { const i = wb.querySelector('#rn'); if (i) { i.focus(); i.select(); } }
    if (res.open) renderRes();
  }
  function fixSel() {                                        // 보기·거르기를 바꿨을 때 눌러 둔 종목이 안 보이면 보이는 첫 종목으로
    const vis = stocks.filter(visible); if (!vis.length || vis.some(s => s.code === sel)) return;
    if (phone) showDet = false; else sel = vis[0].code;
  }

  // ───────── 자세히(차트·숫자·뉴스·수급) ─────────
  let det = null, chart = null, cs = null, vs = null, ms = [], idxOf = new Map(), cdata = null, curCode = null;
  function ensureDet() {
    if (det) return;
    det = document.createElement('div'); det.className = 'det';
    det.innerHTML = `<div class="dh" id="dh"></div><div class="alm" id="alm"></div><div class="fx" id="fx"></div>
      <div class="tb"><div class="seg" id="tfs"></div><div class="seg" id="ps"></div><div class="ma" id="mal"></div></div>
      <div class="cwrap"><div class="lg" id="lg"></div><div class="cv" id="cv"></div><div class="cmsg" id="cmsg">차트를 불러오는 중…</div></div>
      <div class="trl" id="trl"></div>
      <div class="two" id="two"></div>`;
    det.querySelector('#trl').onclick = e => { const b = e.target.closest('[data-d]'); if (b) goTrade(+b.dataset.d, b); };
    det.querySelector('#tfs').innerHTML = Object.keys(MAS).map(k => `<button data-tf="${k}">${k}</button>`).join('');
    det.querySelector('#ps').innerHTML = PERIODS.map(p => `<button data-p="${p[0]}">${p[0]}</button>`).join('');
    det.querySelector('#tfs').onclick = e => { const b = e.target.closest('[data-tf]'); if (!b) return; tf = b.dataset.tf; save('tf', tf); paintChart(false); markSeg(); };
    det.querySelector('#ps').onclick = e => { const b = e.target.closest('[data-p]'); if (!b) return; per = b.dataset.p; save('p', per); setView(); markSeg(); };
    try { const t = localStorage.getItem('wb_tf'), p = localStorage.getItem('wb_p'); if (t && MAS[t]) tf = t; if (p && PERIODS.some(x => x[0] === p)) per = p; } catch (e) {}
  }
  const save = (k, v) => { try { localStorage.setItem('wb_' + k, v); } catch (e) {} };
  function markSeg() {
    det.querySelectorAll('[data-tf]').forEach(b => b.classList.toggle('on', b.dataset.tf === tf));
    det.querySelectorAll('[data-p]').forEach(b => b.classList.toggle('on', b.dataset.p === per));
  }
  // ───────── 🌊 산업 단계 자세히(서버 없이 바로) ─────────
  G.wch = G.wch || {};
  function paintWave() {
    if (!wdet) { wdet = document.createElement('div'); wdet.className = 'wdet wv'; }
    if (wkey !== wsel || !wdet.firstChild) { wdet.innerHTML = '<button class="wv-x" data-wx="1">닫기</button><div class="a"></div><div class="c"></div>'; wkey = wsel; wdet._h = null; wdet.dataset.ck = ''; wdet.scrollTop = 0; }
    const a = wdet.querySelector('.a'), c = wdet.querySelector('.c'), h = W.top[wsel] || '';
    if (wdet._h !== h) { const op = [...a.querySelectorAll('details')].map(x => x.open); a.innerHTML = h; wdet._h = h; a.querySelectorAll('details').forEach((x, i) => { if (op[i]) x.open = true; }); }
    const ck = W.ck[wsel]; if (wdet.dataset.ck !== ck) { const x = G.wch[wsel]; c.innerHTML = x ? x.h : ''; wdet.dataset.ck = ck; }
  }
  function mountWave() {                                     // 산업을 펼쳐 둔 상태면 종목 자세히 대신 산업 자세히를 보여 줘요
    if (!wsel) return false;
    if (!W || !W.top[wsel] || view !== 'sec') { wsel = null; if (wdet) wdet.remove(); return false; }
    const sec = [...wb.querySelectorAll('.sec[data-sec]')].find(x => x.dataset.sec === wsec); if (!sec) { wsel = null; return false; }
    if (det && det.parentNode) det.remove();
    wb.querySelectorAll('.r.on').forEach(e => e.classList.remove('on'));
    paintWave(); wdet.style.cssText = tone(wsec).v;
    const slot = wb.querySelector('#detslot');
    if (phone) { const h = sec.querySelector('.sw'); if (h) h.insertAdjacentElement('afterend', wdet); } else if (wdet.parentNode !== slot) { slot.innerHTML = ''; slot.appendChild(wdet); }
    return true;
  }
  function closeWave() { wsel = wsec = null; if (wdet) wdet.remove(); wb.querySelectorAll('.sw.on').forEach(e => e.classList.remove('on')); }
  function openWave(ind, sec) {
    if (wsel === ind && wsec === sec) { closeWave(); if (!phone) { showDet = true; const r = wb.querySelector(`.r[data-code="${sel}"]`); if (r) r.classList.add('on'); mountDetail(); } return; }
    wsel = ind; wsec = sec; if (phone) showDet = false;
    wb.querySelectorAll('.sw.on').forEach(e => e.classList.remove('on'));
    const box = [...wb.querySelectorAll('.sec[data-sec]')].find(x => x.dataset.sec === sec), h = box && box.querySelector('.sw'); if (h) h.classList.add('on');
    mountWave();
  }
  function mountDetail() {
    ensureDet();
    if (mountWave()) return;
    const s = byCode().get(sel);
    const slot = wb.querySelector('#detslot');
    if (!s || !showDet) { slot.innerHTML = ''; if (det.parentNode) det.remove(); return; }
    if (phone) { const row = wb.querySelector(`.r[data-code="${s.code}"]`); if (row) row.insertAdjacentElement('afterend', det); }
    else slot.appendChild(det);
    paintText(s); markSeg();
    paintChart(curCode !== sel);
  }
  function paintText(s) {
    det.style.cssText = tone(s.sector).v;
    const alc = s.align === '정배열' ? '' : s.align === '역배열' ? ' r' : ' n', alt = s.align === '정배열' ? '정배열' : s.align === '역배열' ? '역배열' : '정배열 아님';
    det.querySelector('#dh').innerHTML = `<span class="n">${esc(s.name)}</span><span class="c"><i class="dt"></i>${esc(s.code)} · ${esc(s.sector)}</span>` + (s.align ? `<span class="al${alc}">${alt}</span>` : '') + (s.b120 ? '<span class="b120">120 돌파</span>' : '')
      + (num(s.price) ? `<span class="pr">${px(s.price)}원</span><span class="ch ${sgn(s.chg)}">${pct(s.chg, 2)}</span>` : '')
      + `<a href="?chart=${encodeURIComponent(s.code)}" target="_self">크게 보기 →</a>`;
    const cmp = (x, y) => x > y ? '&gt;' : x < y ? '&lt;' : '=';
    const l1 = s.mas && num(s.price)
      ? `<em>정배열 판정</em>현재가 <b>${px(s.price)}</b> ${cmp(s.price, s.mas[0])} 20일선 <b>${px(s.mas[0])}</b> ${cmp(s.mas[0], s.mas[1])} 60일선 <b>${px(s.mas[1])}</b> ${cmp(s.mas[1], s.mas[2])} 120일선 <b>${px(s.mas[2])}</b>`
      : (num(s.price) ? '<em>정배열 판정</em>일봉이 120일치 이상 있어야 판정해요.' : '');
    const l2 = num(s.h120) && num(s.price)
      ? `<em>120 돌파 판정</em>현재가 <b>${px(s.price)}</b> ${s.b120 ? '&gt;' : '&le;'} 직전 120거래일 최고 종가 <b>${px(s.h120)}</b> <span class="${sgn(s.price - s.h120)}">(${pct((s.price / s.h120 - 1) * 100, 1)})</span>`
      : (num(s.price) ? '<em>120 돌파 판정</em>일봉이 120일치 이상 있어야 판정해요.' : '');
    det.querySelector('#alm').innerHTML = [l1, l2].filter(Boolean).join('<br>');
    const cell = (k, v, sg) => `<div><span>${k}</span><b class="${sg == null ? '' : sgn(sg)}">${v}</b></div>`;
    det.querySelector('#fx').innerHTML = cell('52주 고점', px(s.hi)) + cell('고점 대비', pct(s.to_hi), s.to_hi) + cell('52주 저점', px(s.lo))
      + cell('1개월', pct(s.m1), s.m1) + cell('3개월', pct(s.m3), s.m3) + cell('60일선 대비', pct(s.ma60), s.ma60)
      + cell('RS', num(s.rs) ? Math.round(s.rs) : '-') + cell('거래량', num(s.pace) ? '평소 ' + s.pace.toFixed(1) + '배' : '-') + cell('외인+기관 5일', won(s.f5), s.f5);
    const link = (x, t) => `<a href="${esc(x.u)}" target="_blank" rel="noopener">${esc(t)}</a>`;
    let n;
    if (s.ai && s.ai.length) n = '<ol>' + s.ai.map(x => `<li>${esc(x)}</li>`).join('') + '</ol><p>원문: ' + (s.news || []).map(x => link(x, x.s + ' ' + x.tm)).join(' · ') + '</p>';
    else if (s.news && s.news.length) n = '<ol>' + s.news.map(x => `<li>${link(x, x.t)}<small>${esc(x.s)} · ${esc(x.tm)}</small></li>`).join('') + '</ol>';
    else n = `<p>${s.newsState === 'none' ? '받은 기사가 없어요.' : '뉴스를 받는 중이에요.'}</p>`;
    const f = s.flow && s.flow.length ? '<ol>' + s.flow.map(x => `<li>${esc(x)}</li>`).join('') + '</ol>' : '<p>수급을 받는 중이거나 아직 없는 종목이에요.</p>';
    det.querySelector('#two').innerHTML = `<div class="s3"><h5>뉴스 3줄<small>${s.ai && s.ai.length ? 'AI 요약 · 기사 제목과 앞부분 기준' : '네이버 증권 최신 기사'}</small></h5>${n}</div>`
      + `<div class="s3"><h5>수급 3줄<small>순매수 수량×종가로 계산한 추정 금액</small></h5>${f}</div>`;
  }

  // 일봉 → 일·주·월봉
  const ymd = n => ({year: Math.floor(n/10000), month: Math.floor(n/100)%100, day: n%100});
  const wk = n => { const d = new Date(Date.UTC(Math.floor(n/10000), Math.floor(n/100)%100-1, n%100)); const day = (d.getUTCDay()+6)%7; d.setUTCDate(d.getUTCDate()-day); return d.getTime(); };
  function barsOf(code) {                              // 지난 봉(한 번 받아 둔 것) + 최근 봉(1분마다 새로)
    const h = G.hist[code], s = byCode().get(code);
    if (!h) return null;
    const t = s && s.tail;
    if (!t || !t.t.length) return h;
    const o = {t: h.t.concat(t.t), o: h.o.concat(t.o), h: h.h.concat(t.h), l: h.l.concat(t.l), c: h.c.concat(t.c), v: h.v.concat(t.v)};
    return o;
  }
  const SETS = new Map();
  function setsOf(code, kind) {
    const R = barsOf(code); if (!R) return null;
    const key = code + '|' + kind + '|' + R.t.length + '|' + R.c[R.c.length-1] + '|' + R.t[R.t.length-1];
    if (SETS.has(key)) return SETS.get(key);
    const N = R.t.length, out = []; let cur = null, ck = null;
    const kf = kind === '일봉' ? (n => n) : kind === '주봉' ? wk : (n => Math.floor(n/100));
    for (let i = 0; i < N; i++) {
      const k = kf(R.t[i]);
      if (k !== ck) { if (cur) out.push(cur); ck = k; cur = {t:R.t[i], o:R.o[i], h:R.h[i], l:R.l[i], c:R.c[i], v:R.v[i]}; }
      else { cur.h = Math.max(cur.h, R.h[i]); cur.l = Math.min(cur.l, R.l[i]); cur.c = R.c[i]; cur.v += R.v[i]; }
    }
    if (cur) out.push(cur);
    const cand = out.map(x => ({time: ymd(x.t), open:x.o, high:x.h, low:x.l, close:x.c}));
    const vol = out.map(x => ({time: ymd(x.t), value:x.v, color: x.c >= x.o ? 'rgba(214,51,59,.45)' : 'rgba(31,102,201,.45)'}));
    const mas = MAS[kind].map(([n]) => { const r = []; let s = 0; for (let i = 0; i < out.length; i++) { s += out[i].c; if (i >= n) s -= out[i-n].c; if (i >= n-1) r.push({time: ymd(out[i].t), value: s/n}); } return r; });
    const v = {b: out, cand, vol, mas};
    if (SETS.size > 60) SETS.delete(SETS.keys().next().value);
    SETS.set(key, v); return v;
  }
  async function ensureChart() {
    if (chart) return true;
    const LW = await loadLW();
    const cv = det.querySelector('#cv');
    if (!LW) { det.querySelector('#cmsg').textContent = '차트 부품을 받지 못했어요(인터넷 확인)'; return false; }
    if (chart) return true;
    const fmt = v => num(v) ? Math.round(v).toLocaleString('ko-KR') : '-';
    chart = LW.createChart(cv, {
      autoSize: true,
      layout: {background: {color: '#fff'}, textColor: '#5B6573', fontSize: phone ? 10 : 12, fontFamily: 'Pretendard,"Malgun Gothic",sans-serif'},
      grid: {vertLines: {color: '#F1F3F6'}, horzLines: {color: '#F1F3F6'}},
      rightPriceScale: {borderColor: '#E6E9EE', scaleMargins: {top: 0.1, bottom: 0.24}},
      timeScale: {borderColor: '#E6E9EE', rightOffset: 3, barSpacing: 6, minBarSpacing: 0.05, fixLeftEdge: true,
        tickMarkFormatter: (t, type) => { const y = t.year % 100, m = String(t.month).padStart(2,'0'), d = String(t.day).padStart(2,'0'); return type === 0 ? String(t.year) : type === 1 ? `${String(y).padStart(2,'0')}.${m}` : `${m}.${d}`; }},
      localization: {locale: 'ko-KR', priceFormatter: fmt, dateFormat: 'yyyy.MM.dd'},
      crosshair: {mode: 0},
      handleScroll: {mouseWheel: false, pressedMouseMove: !phone, horzTouchDrag: false, vertTouchDrag: false},
      handleScale: {mouseWheel: false, pinch: false, axisPressedMouseMove: !phone, axisDoubleClickReset: true},
    });
    cs = chart.addCandlestickSeries({upColor: UPC, downColor: DNC, borderUpColor: UPC, borderDownColor: DNC, wickUpColor: UPC, wickDownColor: DNC,
      priceFormat: {type: 'custom', formatter: fmt, minMove: 1}, priceLineVisible: true, priceLineWidth: 1});
    vs = chart.addHistogramSeries({priceScaleId: 'vol', priceFormat: {type: 'volume'}, lastValueVisible: false, priceLineVisible: false});
    chart.priceScale('vol').applyOptions({scaleMargins: {top: 0.8, bottom: 0}, visible: false});
    ms = MACOL.map(col => chart.addLineSeries({color: col, lineWidth: 1.3, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false}));
    chart.subscribeCrosshairMove(p => { if (!p || !p.time) { legend(); return; } legend(idxOf.get(p.time.year * 10000 + p.time.month * 100 + p.time.day)); });
    return true;
  }
  let hiLine = null, avgLines = [], trWho = false;
  const trAt = new Map();                                    // 봉 번호 → 그 봉에 든 우리 매매
  const fd = d => { const x = String(d); return `${x.slice(0,4)}.${x.slice(4,6)}.${x.slice(6)}`; };
  const dow = d => '일월화수목금토'[new Date(Date.UTC(Math.floor(d/10000), Math.floor(d/100)%100-1, d%100)).getUTCDay()];
  const amt = v => v >= 1e8 ? (v/1e8).toFixed(v >= 1e10 ? 0 : 1) + '억' : v >= 1e4 ? Math.round(v/1e4).toLocaleString('ko-KR') + '만원' : Math.round(v).toLocaleString('ko-KR') + '원';
  function barAt(b, d) { let lo = 0, hi = b.length - 1, r = -1; while (lo <= hi) { const m = (lo + hi) >> 1; if (b[m].t <= d) { r = m; lo = m + 1; } else hi = m - 1; } return r; }
  // 👥 포트폴리오 매수·매도를 차트에(▲ 매수 · ▼ 매도, 글에 날짜) + 평단선 + 아래 목록(누르면 그날로)
  function paintTrades(s, S) {
    const T = (s.tr || []).slice().sort((a, b) => a[0] - b[0]);
    trWho = !!s.trw; trAt.clear();
    const mk = [], narrow = phone || (det.querySelector('#cv').clientWidth || 999) < 560;
    for (const r of T) {
      const i = barAt(S.b, r[0]); if (i < 0) continue;
      if (!trAt.has(i)) trAt.set(i, []); trAt.get(i).push(r);
      mk.push({time: ymd(S.b[i].t), position: r[1] === 'b' ? 'belowBar' : 'aboveBar', color: r[1] === 'b' ? UPC : DNC, shape: r[1] === 'b' ? 'arrowUp' : 'arrowDown',
               text: narrow ? fd(r[0]).slice(5).replace('.', '/')                 // 휴대폰은 좁아서 날짜만(누가·몇 주는 아래 목록과 위 글자에)
                 : (trWho ? r[4] + ' ' : '') + fd(r[0]).slice(5).replace('.', '/') + ' ' + (r[1] === 'b' ? '매수' : '매도') + ' ' + r[3].toLocaleString('ko-KR') + '주'});
    }
    try { cs.setMarkers(mk); } catch (e) {}
    avgLines.forEach(l => { try { cs.removePriceLine(l); } catch (e) {} }); avgLines = [];
    for (const [w, a, q] of (s.avg || [])) if (num(a)) avgLines.push(cs.createPriceLine({price: a, color: '#7C3AED', lineWidth: 1, lineStyle: 1, axisLabelVisible: true,
      title: (trWho ? w + ' ' : '') + '평단 ' + q.toLocaleString('ko-KR') + '주'}));
    const box = det.querySelector('#trl');
    if (!T.length) { box.innerHTML = !editable ? '<div class="lk">🔒 잠금을 풀면 👥 포트폴리오에 적은 매수·매도가 이 차트에 날짜와 함께 표시돼요.</div>' : ''; return; }
    const far = T.filter(r => barAt(S.b, r[0]) < 0).length;
    box.innerHTML = `<h5>우리 매매 기록 ${T.length}건<small>👥 포트폴리오에 적은 매수·매도 · 누르면 차트가 그날로 가요${far ? ` · ${far}건은 차트보다 오래전` : ''}</small></h5><div class="trr">`
      + T.slice().reverse().map(r => `<button class="tri ${r[1]}" data-d="${r[0]}"><span class="dt">${fd(r[0])}<small>(${dow(r[0])})</small></span>`
        + `<span class="sd">${r[1] === 'b' ? '매수' : '매도'}</span>${trWho ? `<span class="w">${esc(r[4])}</span>` : ''}`
        + `<b>${px(r[2])}원 × ${r[3].toLocaleString('ko-KR')}주</b><span class="am">${amt(r[2] * r[3])}</span></button>`).join('') + '</div>';
  }
  function goTrade(d, btn) {                                 // 목록에서 누른 날을 차트 가운데로
    if (!chart || !cdata) return;
    const i = barAt(cdata.b, d); if (i < 0) return;
    const r = chart.timeScale().getVisibleLogicalRange(); const span = r ? Math.max(30, r.to - r.from) : 120;
    chart.timeScale().setVisibleLogicalRange({from: i - span * 0.6, to: i + span * 0.4});
    legend(i);
    det.querySelectorAll('.tri.on').forEach(e => e.classList.remove('on')); if (btn) btn.classList.add('on');
  }
  function legend(i) {
    const lg = det.querySelector('#lg'); const S = cdata; if (!S || !S.b.length) { lg.innerHTML = ''; return; }
    const b = S.b; if (i == null || i < 0 || i >= b.length) i = b.length - 1;
    const x = b[i], pv = i > 0 ? b[i-1].c : x.o, ch = (x.c / pv - 1) * 100, k = ch > 0 ? 'up' : ch < 0 ? 'dn' : 'flat';
    const t = String(x.t), v = x.v >= 1e8 ? (x.v/1e8).toFixed(1) + '억' : x.v >= 1e4 ? Math.round(x.v/1e4).toLocaleString('ko-KR') + '만' : Math.round(x.v).toLocaleString('ko-KR');
    lg.innerHTML = `<span>${t.slice(0,4)}.${t.slice(4,6)}.${t.slice(6)}</span><span>시 <b>${px(x.o)}</b></span><span>고 <b class="up">${px(x.h)}</b></span><span>저 <b class="dn">${px(x.l)}</b></span><span>종 <b class="${k}">${px(x.c)} ${pct(ch, 2)}</b></span><span>거래량 <b>${v}</b></span>`
      + (trAt.get(i) || []).map(r => `<span class="lt ${r[1]}">${trWho ? esc(r[4]) + ' ' : ''}${fd(r[0]).slice(5)} ${r[1] === 'b' ? '매수' : '매도'} ${px(r[2])}원×${r[3].toLocaleString('ko-KR')}주</span>`).join('');
  }
  function setView() {
    if (!chart || !cdata || !cdata.b.length) return;
    const b = cdata.b, m = PERIODS.find(p => p[0] === per)[1]; let from = 0;
    if (m) { const L = b[b.length-1].t, ly = Math.floor(L/10000), lm = Math.floor(L/100)%100, ld = L%100;
      let y = ly, mo = lm - m; while (mo <= 0) { mo += 12; y--; } const cut = y*10000 + mo*100 + ld;
      let lo = 0, hi = b.length - 1; while (lo < hi) { const mid = (lo+hi) >> 1; if (b[mid].t >= cut) hi = mid; else lo = mid + 1; } from = lo; }
    chart.timeScale().setVisibleLogicalRange({from: from - 0.5, to: b.length - 1 + 3});
  }
  async function paintChart(newStock) {
    const s = byCode().get(sel); if (!s) return;
    const msg = det.querySelector('#cmsg');
    const S = setsOf(s.code, tf);
    if (!S || !S.b.length) { msg.style.display = 'flex'; msg.textContent = '차트 자료를 받는 중이에요…'; if (cs) { cs.setData([]); vs.setData([]); } cdata = null; legend(); return; }
    if (!(await ensureChart())) return;
    if (sel !== s.code) return;                              // 기다리는 사이 다른 종목을 눌렀으면 그쪽이 그려요
    msg.style.display = 'none';
    const keep = (!newStock && curCode === s.code) ? chart.timeScale().getVisibleLogicalRange() : null;
    cdata = S; curCode = s.code;
    cs.setData(S.cand); vs.setData(S.vol); ms.forEach((m, i) => m.setData(S.mas[i] || []));
    if (hiLine) { cs.removePriceLine(hiLine); hiLine = null; }
    if (num(s.hi)) hiLine = cs.createPriceLine({price: s.hi, color: '#F5A623', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: '52주 고점'});
    idxOf.clear(); S.b.forEach((x, i) => idxOf.set(x.t, i));
    paintTrades(s, S);
    det.querySelector('#mal').innerHTML = MAS[tf].map(([n, lab], i) => `<span><i style="background:${MACOL[i]}"></i>${lab}</span>`).join('') + (num(s.hi) ? '<span><i style="background:none;height:0;border-top:2px dashed #F5A623"></i>52주 고점</span>' : '')
      + (trAt.size ? '<span><i class="mk b">▲</i>우리 매수</span><span><i class="mk s">▼</i>우리 매도</span>' : '') + ((s.avg || []).length ? '<span><i style="background:none;height:0;border-top:2px dotted #7C3AED"></i>우리 평단</span>' : '');
    if (keep) chart.timeScale().setVisibleLogicalRange(keep); else setView();
    legend();
  }

  // ───────── 고르기(서버 없이 바로) ─────────
  function select(code) {
    if (wsel) { closeWave(); showDet = false; }
    if (phone && code === sel && showDet) { showDet = false; det.remove(); const r0 = wb.querySelector('.r.on'); if (r0) r0.classList.remove('on'); return; }
    if (code === sel && showDet && det.isConnected) return;
    sel = code; showDet = true;
    wb.querySelectorAll('.r.on').forEach(e => e.classList.remove('on'));
    const row = wb.querySelector(`.r[data-code="${code}"]`); if (row) row.classList.add('on');
    const s = byCode().get(code); if (!s) return;
    if (phone && row) row.insertAdjacentElement('afterend', det);
    else if (!phone && !det.isConnected) wb.querySelector('#detslot').appendChild(det);
    paintText(s); paintChart(true);
    try { sessionStorage.setItem('wb_sel', code); } catch (e) {}
  }

  // ───────── 검색해서 넣기 ─────────
  function searchItems(q) {
    const I = G.idx; if (!I) return [];
    q = q.trim().toLowerCase(); if (!q) return [];
    const qs = new Set([q]); for (const k in BRAND) if (q.includes(k)) qs.add(q.split(k).join(BRAND[k]));
    const jamo = /^[ㄱ-ㅎ]+$/.test(q);
    const have = new Set(stocks.map(s => s.code)); const out = [];
    for (let i = 0; i < I.c.length; i++) {
      const code = I.c[i], nm = I.nl[i]; let sc = -1;
      for (const x of qs) {
        if (nm === x) sc = 0; else if (code.toLowerCase() === x) sc = 0;
        else if (nm.startsWith(x) || code.toLowerCase().startsWith(x)) sc = sc < 0 || sc > 1 ? 1 : sc;
        else if (nm.includes(x)) sc = sc < 0 || sc > 2 ? 2 : sc;
        if (sc === 0) break;
      }
      if (sc < 0 && jamo && I.ch[i].startsWith(q)) sc = 3;
      if (sc >= 0) out.push([sc, nm.length, i]);
    }
    out.sort((a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]);
    const items = [], cnt = {S: 0, E: 0};
    for (const o of out) {
      const i = o[2], kind = I.k[i] === 'E' ? 'E' : 'S';
      if (cnt[kind] >= (kind === 'E' ? 12 : 16)) continue;
      cnt[kind]++; items.push({code: I.c[i], name: I.n[i], etf: kind === 'E', hint: I.h[i] || '', have: have.has(I.c[i])});
      if (items.length >= 28) break;
    }
    return items;
  }
  function bestSector(it) {
    const secs = layoutOf().map(g => g.s);
    if (it.etf) return 'ETF';
    if (it.hint) return it.hint;
    const sc = byCode().get(sel); return sc ? sc.sector : (secs[0] || '기타');
  }
  function renderRes() {
    const box = wb.querySelector('#res'); if (!box) return;
    if (!res.open) { box.hidden = true; return; }
    box.hidden = false;
    if (!G.idx) { box.innerHTML = '<div class="emp">종목 목록을 받는 중이에요…</div>'; return; }
    if (!res.q.trim()) { box.innerHTML = '<div class="emp">이름·코드·초성(ㅅㅅㅈㅈ)으로 찾아요. ETF도 돼요.</div>'; return; }
    res.items = searchItems(res.q); if (res.i >= res.items.length) res.i = 0;
    if (!res.items.length) { box.innerHTML = '<div class="emp">찾는 종목이 없어요. 코스피·코스닥 종목과 국내 상장 ETF를 넣을 수 있어요.</div>'; return; }
    const secs = layoutOf().map(g => g.s);
    box.innerHTML = res.items.map((it, i) => {
      if (it.have) return `<div class="rr have" data-i="${i}"><span class="nm">${esc(it.name)}</span><span class="cd">${it.code}</span>${it.etf ? '<span class="tag">ETF</span>' : ''}<span class="sp"></span><span class="done">✓ 이미 있어요</span></div>`;
      const best = res.sector || bestSector(it);
      const chips = res.sector ? '' : [best, ...secs.filter(x => x !== best)].slice(0, 5).map((x, k) => `<button data-to="${esc(x)}" class="${k === 0 ? 'best' : ''}">${esc(x)}</button>`).join('');
      return `<div class="rr${i === res.i ? ' on' : ''}" data-i="${i}"><span class="nm">${esc(it.name)}</span><span class="cd">${it.code}</span>${it.etf ? '<span class="tag">ETF</span>' : ''}<span class="sp"></span>`
        + (res.sector ? `<span class="done" style="color:var(--pri-ink)">‘${esc(res.sector)}’에 넣기 ↵</span>` : `<span class="to">${chips}</span>`) + '</div>';
    }).join('');
    const on = box.querySelector('.rr.on'); if (on) on.scrollIntoView({block: 'nearest'});
  }
  function addStock(it, sector) {
    if (!it || it.have) return;
    if (stocks.length >= 60) { toast('관심종목은 60개까지예요.', null, null, true); return; }
    const prev = layoutOf();
    const ns = {code: it.code, name: it.name, sector, price: null, spark: [], skel: true};
    const L = layoutOf(); let g = L.find(x => x.s === sector);
    if (!g) { g = {s: sector, c: []}; L.push(g); }
    g.c.push(it.code);
    const bc = byCode(); bc.set(it.code, ns); G.known.set(it.code, ns);
    stocks = L.flatMap(x => x.c.map(c => Object.assign({}, bc.get(c), {sector: x.s})));
    const names = {}; stocks.forEach(s => names[s.code] = s.name);
    send('layout', {layout: layoutOf(), names});
    sel = it.code; res.q = ''; res.open = false; res.sector = null;
    if (filt !== 'all') { filt = 'all'; lsSet('wb_filter', 'all'); }
    render();
    const r = wb.querySelector(`.r[data-code="${it.code}"]`); if (r) r.scrollIntoView({block: 'nearest', behavior: 'smooth'});
    toast(`${it.name}${josa(it.name, '을', '를')} ‘${sector}’에 넣었어요.`, '되돌리기', () => restore(prev, `${it.name}${josa(it.name, '을', '를')} 뺐어요.`));
  }
  function openSearch(sector) {
    if (!editable) { askUnlock(); return; }
    res.sector = sector || null; res.open = true; res.q = ''; res.i = 0; render();
    const i = wb.querySelector('#q'); if (i) { i.focus(); }
  }
  function askUnlock() { send('unlock'); toast('잠금을 풀어 주세요. 아래 비밀번호 칸에 입력하면 바로 편집돼요.'); }

  function bindTop() {
    const q = wb.querySelector('#q'), box = wb.querySelector('#res');
    const lb = wb.querySelector('#lockb'); if (lb) lb.onclick = askUnlock;
    if (!q) return;
    q.onfocus = () => { if (!editable) { q.blur(); askUnlock(); return; } res.open = true; renderRes(); };
    q.oninput = () => { res.q = q.value; res.open = true; res.i = 0; renderRes(); };
    q.onkeydown = e => {
      if (e.key === 'ArrowDown') { res.i = Math.min(res.i + 1, res.items.length - 1); renderRes(); e.preventDefault(); }
      else if (e.key === 'ArrowUp') { res.i = Math.max(res.i - 1, 0); renderRes(); e.preventDefault(); }
      else if (e.key === 'Enter') { const it = res.items[res.i]; if (it && !it.have) addStock(it, res.sector || bestSector(it)); }
      else if (e.key === 'Escape') { res.open = false; res.sector = null; renderRes(); q.blur(); }
    };
    box.onmousedown = e => e.preventDefault();               // 입력칸이 포커스를 잃지 않게
    box.onclick = e => {
      const row = e.target.closest('.rr'); if (!row) return; const it = res.items[+row.dataset.i]; if (!it || it.have) return;
      const to = e.target.closest('[data-to]'); addStock(it, to ? to.dataset.to : (res.sector || bestSector(it)));
    };
    q.onblur = () => setTimeout(() => { if (res.open && root.activeElement !== q) { res.open = false; res.sector = null; renderRes(); } }, 120);
  }

  // ───────── 목록 누르기·빼기·이름 바꾸기 ─────────
  wb.addEventListener('click', e => {
    if (drag.moved) { drag.moved = false; return; }
    const vb = e.target.closest('[data-v]');
    if (vb) { view = vb.dataset.v === 'al' ? 'al' : 'sec'; lsSet('wb_view', view); fixSel(); render(); return; }
    const fb = e.target.closest('[data-f]');
    if (fb) { filt = fb.dataset.f; lsSet('wb_filter', filt); fixSel(); render(); return; }
    if (e.target.closest('#ordb')) { if (!editable) { askUnlock(); return; } ordering = G.ord = !ordering; ordJust = G.ordJust = null; renaming = null; render(); return; }
    if (e.target.closest('#orddone')) { ordering = G.ord = false; ordJust = G.ordJust = null; render(); return; }
    const om = e.target.closest('[data-om]');
    if (om) { if (editable && !om.disabled) moveSec(om.closest('[data-os]').dataset.os, om.dataset.om); return; }
    if (e.target.closest('#forgetb')) {
      toast('이 기기 기억을 끌까요? 다음부터 비밀번호를 물어봐요.', '끄기', () => { lsDel('wb_trust'); trust = false; send('forget'); render(); toast('이 기기 기억을 껐어요.'); });
      return;
    }
    if (e.target.closest('[data-wx]')) { openWave(wsel, wsec); return; }
    const wgo = e.target.closest('[data-wgo]');                // 단계 배지 → 테마 › 섹터 파도(그 산업이 펼쳐진 채로)
    if (wgo) { if (!wgo.classList.contains('ing')) { wgo.classList.add('ing'); setTimeout(() => wgo.classList.remove('ing'), 6000); send('wave', {ind: wgo.dataset.wgo}); } return; }
    const wvb = e.target.closest('[data-wv]');
    if (wvb) { openWave(wvb.dataset.wv, wvb.closest('.sec').dataset.sec); return; }
    if (e.target.closest('.wdet')) return;
    const x = e.target.closest('[data-x]');
    if (x) {
      e.stopPropagation(); if (!editable) return;
      const code = x.dataset.x, s = byCode().get(code); const prev = layoutOf();
      const next = layoutOf().map(g => ({s: g.s, c: g.c.filter(c => c !== code)})).filter(g => g.c.length);
      G.known.set(code, s);
      if (sel === code) { const rest = next.flatMap(g => g.c); sel = rest[0] || null; }
      commit(next); render();
      toast(`${s.name}${josa(s.name, '을', '를')} 뺐어요.`, '되돌리기', () => restore(prev, `${s.name}${josa(s.name, '을', '를')} 다시 넣었어요.`));
      return;
    }
    const ad = e.target.closest('[data-add]'); if (ad) { openSearch(ad.dataset.add); return; }
    const rn = e.target.closest('[data-ren]'); if (rn) { renaming = rn.dataset.ren; render(); return; }
    const row = e.target.closest('.r'); if (row) { select(row.dataset.code); }
  });
  wb.addEventListener('keydown', e => {
    if (e.target.id === 'rn') {
      if (e.key === 'Enter') e.target.blur();
      if (e.key === 'Escape') { renaming = null; render(); }
    }
  });
  wb.addEventListener('focusout', e => {
    if (e.target.id !== 'rn' || renaming == null) return;
    const old = renaming, nv = e.target.value.trim().slice(0, 20); renaming = null;
    if (!nv || nv === old) { render(); return; }
    const prev = layoutOf(); const L = layoutOf(); const tgt = L.find(g => g.s === old);
    const same = L.find(g => g.s === nv && g !== tgt);
    if (same) { same.c.push(...tgt.c); L.splice(L.indexOf(tgt), 1); } else tgt.s = nv;
    commit(L); render(); toast(`분야 이름을 ‘${nv}’${josa(nv, '으', '')}로 바꿨어요.`, '되돌리기', () => restore(prev));
  });
  // 어디서든 '/' 를 누르면 검색
  document.addEventListener('keydown', A.k = e => {
    if (e.key !== '/' || !wb.isConnected) return; const t = e.target;
    if (t && (/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName) || t.isContentEditable)) return;
    if (wb.getBoundingClientRect().height === 0) return;
    e.preventDefault(); openSearch(null);
  });

  // ───────── 끌어서 옮기기(마우스·터치 모두) ─────────
  const drag = {on: false, moved: false, st: null, ghost: null, ph: null, from: null, code: null, raf: 0, sp: null};
  const elAt = (x, y) => (root.elementFromPoint ? root.elementFromPoint(x, y) : document.elementFromPoint(x, y));
  function scrollParent() {
    let n = wb.getRootNode().host || wb;
    while (n && n !== document.body) { const o = getComputedStyle(n).overflowY; if ((o === 'auto' || o === 'scroll') && n.scrollHeight > n.clientHeight) return n; n = n.parentElement || (n.getRootNode && n.getRootNode().host); }
    return document.scrollingElement;
  }
  wb.addEventListener('pointerdown', e => {
    if (!editable || view === 'al' || e.button > 0) return;
    if (e.target.closest('[data-x],[data-add],[data-ren],input,button')) return;
    const row = e.target.closest('.r'); if (!row) return;
    drag.st = {x: e.clientX, y: e.clientY, row, id: e.pointerId, touch: e.pointerType !== 'mouse', t: 0};
    if (drag.st.touch) drag.st.t = setTimeout(() => begin(e.clientX, e.clientY), 300);
  });
  window.addEventListener('pointermove', A.pm = e => {
    const s = drag.st; if (!s) return;
    if (!drag.on) {
      const d = Math.hypot(e.clientX - s.x, e.clientY - s.y);
      if (s.touch) { if (d > 9) { clearTimeout(s.t); drag.st = null; } return; }
      if (d > 5) begin(e.clientX, e.clientY); else return;
    }
    s.cx = e.clientX; s.cy = e.clientY; moveGhost(e.clientX, e.clientY);
  });
  const stop = () => { const s = drag.st; if (!s) return; clearTimeout(s.t); if (drag.on) finish(); drag.st = null; };
  window.addEventListener('pointerup', A.pu = stop);
  window.addEventListener('pointercancel', A.pc = () => { const s = drag.st; if (!s) return; clearTimeout(s.t); if (drag.on) cancelDrag(); drag.st = null; });
  wb.addEventListener('touchmove', e => { if (drag.on && e.cancelable) e.preventDefault(); }, {passive: false});
  wb.addEventListener('contextmenu', e => { if (drag.st && drag.st.touch) e.preventDefault(); });
  function begin(x, y) {
    const s = drag.st; if (!s || drag.on) return;
    drag.on = true; drag.moved = true; drag.code = s.row.dataset.code; drag.from = s.row.closest('.sec').dataset.sec;
    s.row.classList.add('drag');
    const r = s.row.getBoundingClientRect();
    const g = s.row.cloneNode(true); g.classList.remove('drag', 'on'); g.classList.add('ghost'); g.style.width = r.width + 'px'; g.dataset.rot = 'rotate(-1.2deg)';
    s.dx = x - r.left; s.dy = y - r.top; s.cx = x; s.cy = y;
    wb.appendChild(g); drag.ghost = g; putFixed(g, r.left, r.top); s.fx = parseFloat(g.style.left) - r.left; s.fy = parseFloat(g.style.top) - r.top;
    wb.classList.add('dragging'); if (navigator.vibrate) { try { navigator.vibrate(12); } catch (e) {} }
    drag.sp = scrollParent(); loop();
  }
  function moveGhost(x, y) {
    const s = drag.st; drag.ghost.style.left = (x - s.dx + s.fx) + 'px'; drag.ghost.style.top = (y - s.dy + s.fy) + 'px';
    place(x, y);
  }
  function clearIns() { wb.querySelectorAll('.over,.ib4,.ia4').forEach(e => e.classList.remove('over', 'ib4', 'ia4')); }
  function place(x, y) {                                      // 놓을 자리에 줄만 그려요(칸이 밀리지 않게)
    clearIns();
    drag.ghost.style.display = 'none'; const el = elAt(x, y); drag.ghost.style.display = '';
    const sec = el && el.closest ? el.closest('.sec') : null, ns = el && el.closest ? el.closest('.newsec') : null;
    drag.target = null;
    if (ns) { ns.classList.add('over'); drag.target = {neu: true}; return; }
    if (!sec) return;
    sec.classList.add('over');
    const rows = [...sec.querySelectorAll('.r:not(.drag)')]; let before = null;
    for (const r of rows) { const b = r.getBoundingClientRect(); if (y < b.top + b.height / 2) { before = r; break; } }
    if (before) before.classList.add('ib4'); else if (rows.length) rows[rows.length - 1].classList.add('ia4');
    drag.target = {sec: sec.dataset.sec, before: before ? before.dataset.code : null};
  }
  function loop() {
    if (!drag.on) return;
    const s = drag.st, sp = drag.sp;
    if (s && s.cy != null && sp) {
      const top = sp === document.scrollingElement ? 0 : sp.getBoundingClientRect().top, bot = sp === document.scrollingElement ? innerHeight : sp.getBoundingClientRect().bottom;
      const v = s.cy < top + 70 ? -14 : s.cy > bot - 70 ? 14 : 0;
      if (v) { sp.scrollTop += v; place(s.cx, s.cy); }
    }
    drag.raf = requestAnimationFrame(loop);
  }
  function cleanup() {
    cancelAnimationFrame(drag.raf); drag.on = false;
    if (drag.ghost) drag.ghost.remove(); drag.ghost = null;
    wb.classList.remove('dragging'); clearIns(); wb.querySelectorAll('.drag').forEach(e => e.classList.remove('drag'));
    setTimeout(() => { drag.moved = false; }, 0);
    if (A.pendingData) { const d = A.pendingData; A.pendingData = null; setTimeout(() => A.update(d), 0); }
  }
  function cancelDrag() { cleanup(); }
  function finish() {
    const t = drag.target, code = drag.code; cleanup();
    if (!t) return;
    const L = layoutOf().map(g => ({s: g.s, c: g.c.filter(c => c !== code)}));
    let tg;
    if (t.neu) { let n = '새 분야', k = 2; while (L.some(g => g.s === n)) n = '새 분야 ' + k++; tg = {s: n, c: [code]}; L.push(tg); renaming = n; }
    else { tg = L.find(g => g.s === t.sec); if (!tg) return; const i = t.before ? tg.c.indexOf(t.before) : -1; if (i >= 0) tg.c.splice(i, 0, code); else tg.c.push(code); }
    const next = L.filter(g => g.c.length);
    if (JSON.stringify(next) === JSON.stringify(layoutOf())) { render(); return; }
    commit(next); render();
  }

  // ───────── 서버 묶음 받기 ─────────
  A.update = function (d) {
    if (drag.on) { A.pendingData = d; return; }                  // 끄는 중에는 화면을 다시 만들지 않고, 놓은 뒤에 반영해요
    if (window.__wbdbg) window.__wbdbg.push({bytes: JSON.stringify(d).length, index: !!d.index, hist: Object.keys(d.hist || {}).length, ack: d.ack});   // 시험용 기록(평소엔 꺼져 있어요)
    D = d; phone = !!d.phone; editable = !d.locked; trust = !!d.trust;
    if (d.trust && lsGet('wb_trust') !== d.trust) lsSet('wb_trust', d.trust);        // 서버가 준 '이 기기 기억' 도장은 이 브라우저에 보관
    if (d.trustRes && trySeq && d.trustRes.seq === trySeq && !d.trustRes.ok) lsDel('wb_trust');   // 거절된 도장은 버려요
    if (d.index) {                                           // 종목 목록(처음 한 번만 와요)
      const n = d.index.n, c = d.index.c;
      G.idx = {ver: d.index.ver, c, n, k: d.index.k, h: d.index.h, nl: n.map(x => x.toLowerCase()), ch: n.map(cho)};
    }
    for (const code in (d.hist || {})) G.hist[code] = Object.assign({key: d.hist[code].key}, d.hist[code].d);       // 지난 봉
    W = d.wave || null;                                      // 🌊 산업 단계(없으면 예전 화면 그대로)
    if (W) for (const k in W.ch) G.wch[k] = {ck: W.ck[k], h: W.ch[k]};
    const pend = sent && (d.ack || 0) < sent && Date.now() - sent < 20000;                 // 내가 방금 고친 게 아직 서버에 안 닿았으면 내 모양을 우선
    const fresh = d.stocks;
    for (const s of fresh) { G.known.set(s.code, s); }
    if (pend) {
      const m = new Map(fresh.map(s => [s.code, s]));
      stocks = stocks.map(s => m.has(s.code) ? Object.assign({}, m.get(s.code), {sector: s.sector}) : s);
    } else {
      stocks = fresh.map(s => Object.assign({}, s));
      if (d.ack && d.ack >= sent) sent = 0;
    }
    if (d.msg && d.msg.id !== lastMsgId) { lastMsgId = d.msg.id; toast(d.msg.text, null, null, !d.msg.ok, d.msg.ok ? 4500 : 9000); }
    if (first) { first = false; if (phone) showDet = false; }
    if (!sel || !stocks.some(s => s.code === sel)) {
      let want = null; try { want = sessionStorage.getItem('wb_sel'); } catch (e) {}
      sel = stocks.some(s => s.code === want) ? want : (stocks.some(s => s.code === d.sel) ? d.sel : (stocks[0] && stocks[0].code));
    }
    const active = root.activeElement;                       // 검색·이름 입력 중이면 그 칸을 다시 만들지 않고 값만
    const typing = active && (active.id === 'q' || active.id === 'rn');
    if (typing && wb.contains(active)) { patchRows(); } else render();
    // 브라우저가 갖고 있는 것을 알려서 다음부터는 안 받게
    const have = {}; for (const code in G.hist) have[code] = G.hist[code].key;
    const wv = {}; for (const k in G.wch) wv[k] = G.wch[k].ck;
    const rep = JSON.stringify({idx: G.idx ? G.idx.ver : '', have, wave: wv});
    if (rep !== reported) { reported = rep; A.c.setStateValue('cache', {idx: G.idx ? G.idx.ver : '', have, wave: wv}); }
    if (!d.locked) trustTry = false;                          // 잠겨 있으면 기억해 둔 도장으로 한 번만 열어 봐요
    else if (!trustTry && lsGet('wb_trust')) { trustTry = true; setTimeout(() => { send('trust', {token: lsGet('wb_trust')}); trySeq = sent; }, 0); }
  };
  function patchRows() {                                      // 입력 중에는 목록 숫자만 갱신
    const bc = byCode();
    wb.querySelectorAll('.r').forEach(el => { const s = bc.get(el.dataset.code); if (s) { const t = document.createElement('div'); t.innerHTML = rowHtml(s, view === 'al'); const n = t.firstElementChild; el.replaceWith(n); } });
    const s = bc.get(sel); if (s && !wsel) { paintText(s); paintChart(false); }
  }
  A.dispose = () => { document.removeEventListener('keydown', A.k); window.removeEventListener('pointermove', A.pm); window.removeEventListener('pointerup', A.pu); window.removeEventListener('pointercancel', A.pc); };
  return A;
}
"""


def component():
    """같은 내용이면 한 번만 등록해요. 보드나 단계 그림의 내용이 바뀌면 새 이름으로 다시 등록해서 옛 화면이 남지 않아요."""
    try:                                       # 🌊 산업 단계 그림의 모양(없어도 보드는 그대로)
        import wave_view
        wcss = wave_view.CSS
    except Exception:  # noqa: BLE001
        wcss = ""
    key = (_JS, _CSS, wcss)
    if globals().get("_comp_key") != key:
        js = (_JS.replace("__LWV__", lwchart.LW_VER).replace("__MAS__", __import__("json").dumps(lwchart.MA, ensure_ascii=False))
              .replace("__MACOL__", __import__("json").dumps(lwchart.MA_COLORS)))
        name = f"{NAME}_{hashlib.md5((_HTML + _CSS + wcss + js).encode()).hexdigest()[:8]}"
        globals()["_comp"] = st.components.v2.component(name, html=_HTML, css=_CSS + wcss, js=js, isolate_styles=True)
        globals()["_comp_key"] = key
    return globals()["_comp"]
