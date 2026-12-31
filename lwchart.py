"""⚡ 브라우저 안에서 도는 캔들 차트(TradingView lightweight-charts, 오픈소스) — 홈 관심종목 차트.

상장 이후 전체 일봉을 한 번 받아 브라우저에 넘기면, 일봉·주봉·월봉과 6개월·1년·2년·3년·전체 기간 바꾸기는
서버(Streamlit)를 다시 돌리지 않고 브라우저에서 바로(수 ms) 끝나요. 주봉·월봉은 브라우저가 일봉으로 묶어 만들어요
(네이버 주봉·월봉과 같은 방식: 시가=첫날 시가, 고가=최고, 저가=최저, 종가=마지막 날, 거래량=합).
고른 봉·기간은 브라우저에 기억돼서 1분마다 시세가 바뀌어 다시 그려져도 그대로예요.
"""
from __future__ import annotations

import json

import pandas as pd

LW_VER = "4.2.3"
MA = {"일봉": [[5, "5일"], [20, "20일"], [60, "60일"], [120, "120일"], [200, "200일"]],
      "주봉": [[5, "5주"], [10, "10주"], [30, "30주"], [52, "52주"]],
      "월봉": [[3, "3개월"], [6, "6개월"], [12, "12개월"], [24, "24개월"]]}
MA_COLORS = ["#E0672B", "#2E9D5B", "#7A4FD1", "#8A96A0", "#D6336C"]
PERIODS = [["6개월", 6], ["1년", 12], ["2년", 24], ["3년", 36], ["전체", 0]]


def pack(bars: pd.DataFrame) -> dict:
    """일봉 표 → 브라우저로 보낼 짧은 열 배열(날짜는 YYYYMMDD 정수)."""
    b = bars.dropna(subset=["open", "high", "low", "close"])
    d = pd.to_datetime(b["date"])
    return {"t": (d.dt.year * 10000 + d.dt.month * 100 + d.dt.day).astype(int).tolist(),
            "o": b["open"].astype(float).round(4).tolist(), "h": b["high"].astype(float).round(4).tolist(),
            "l": b["low"].astype(float).round(4).tolist(), "c": b["close"].astype(float).round(4).tolist(),
            "v": pd.to_numeric(b["volume"], errors="coerce").fillna(0).astype(float).round(0).tolist()}


def html(bars: pd.DataFrame, *, key: str, height: int, line: float | None = None, line_label: str = "52주 고점",
         krw: bool = True, phone: bool = False, up: str = "#D6333B", down: str = "#1F66C9",
         default_tf: str = "일봉", default_period: str = "1년") -> str:
    cfg = {"key": key, "line": line, "lineLabel": line_label, "krw": krw, "phone": phone, "up": up, "down": down,
           "ma": MA, "maColors": MA_COLORS, "periods": PERIODS, "tf0": default_tf, "p0": default_period, "h": height}
    return (_TPL.replace("__VER__", LW_VER).replace("__CFG__", json.dumps(cfg, ensure_ascii=False))
            .replace("__DATA__", json.dumps(pack(bars), separators=(",", ":"))).replace("__H__", str(height)))


_TPL = r"""<!doctype html><html><head><meta charset="utf-8">
<style>
*{box-sizing:border-box}html,body{margin:0;padding:0;background:#fff;font-family:Pretendard,"Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;color:#1C2430;overflow:hidden}
.bar{display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;margin:0 0 6px}
.seg{display:inline-flex;border:1px solid #D9DEE5;border-radius:8px;overflow:hidden;background:#fff}
.seg button{border:0;background:transparent;padding:5px 11px;font:600 12.5px inherit;font-family:inherit;color:#4A5563;cursor:pointer;line-height:1.2}
.seg button+button{border-left:1px solid #E6E9EE}
.seg button.on{background:#5B4FE9;color:#fff}
.seg button:hover:not(.on){background:#F3F2FE}
.ma{display:flex;gap:10px;flex-wrap:wrap;font-size:11.5px;color:#5B6573;margin:0 2px 4px}
.ma i{display:inline-block;width:12px;height:2px;vertical-align:middle;margin-right:4px;border-radius:1px}
#wrap{position:relative;border:1px solid #E6E9EE;border-radius:10px;overflow:hidden}
#c{width:100%}
#lg{position:absolute;left:8px;top:6px;z-index:3;font-size:11.5px;line-height:1.5;pointer-events:none;background:rgba(255,255,255,.82);padding:1px 4px;border-radius:4px}
#lg b{font-weight:700}#lg span{margin-right:7px}
#msg{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#8A93A0;font-size:13px}
@media (max-width:520px){.seg button{padding:5px 8px;font-size:12px}#lg{font-size:10.5px}}
</style></head><body>
<div class="bar"><div class="seg" id="tfs"></div><div class="seg" id="ps"></div></div>
<div class="ma" id="mal"></div>
<div id="wrap"><div id="c"></div><div id="lg"></div><div id="msg">차트를 불러오는 중…</div></div>
<script>
const CFG = __CFG__;
const RAW = __DATA__;
function boot(){
  const LW = window.LightweightCharts; if(!LW){document.getElementById('msg').textContent='차트 부품을 받지 못했어요(인터넷 확인)';return;}
  document.getElementById('msg').remove();
  const H = CFG.h - 72, UP = CFG.up, DN = CFG.down;
  const store = (k,v)=>{try{ if(v===undefined) return localStorage.getItem('lwc_'+CFG.key+'_'+k); localStorage.setItem('lwc_'+CFG.key+'_'+k,v);}catch(e){return null}};
  // 일봉 → 봉(일·주·월)
  const N = RAW.t.length, ymd = n => ({year: Math.floor(n/10000), month: Math.floor(n/100)%100, day: n%100});
  function group(kf){
    const out=[]; let cur=null, ck=null;
    for(let i=0;i<N;i++){
      const k = kf(RAW.t[i]);
      if(k!==ck){ if(cur) out.push(cur); ck=k; cur={t:RAW.t[i],o:RAW.o[i],h:RAW.h[i],l:RAW.l[i],c:RAW.c[i],v:RAW.v[i]}; }
      else { cur.h=Math.max(cur.h,RAW.h[i]); cur.l=Math.min(cur.l,RAW.l[i]); cur.c=RAW.c[i]; cur.v+=RAW.v[i]; }
    }
    if(cur) out.push(cur); return out;
  }
  const wk = n => { const d=new Date(Date.UTC(Math.floor(n/10000), Math.floor(n/100)%100-1, n%100)); const day=(d.getUTCDay()+6)%7; d.setUTCDate(d.getUTCDate()-day); return d.getTime(); };
  const SETS = {}; const sets = tf => SETS[tf] || (SETS[tf] = (()=>{
    const b = tf==='일봉' ? group(n=>n) : tf==='주봉' ? group(wk) : group(n=>Math.floor(n/100));
    const cand = b.map(x=>({time: ymd(x.t), open:x.o, high:x.h, low:x.l, close:x.c}));
    const vol = b.map(x=>({time: ymd(x.t), value:x.v, color: x.c>=x.o ? 'rgba(214,51,59,.45)' : 'rgba(31,102,201,.45)'}));
    const mas = CFG.ma[tf].map(([n])=>{ const r=[]; let s=0; for(let i=0;i<b.length;i++){ s+=b[i].c; if(i>=n) s-=b[i-n].c; if(i>=n-1) r.push({time: ymd(b[i].t), value: s/n}); } return r; });
    return {b, cand, vol, mas};
  })());
  const fmt = v => v==null||isNaN(v) ? '-' : (CFG.krw ? Math.round(v).toLocaleString('ko-KR') : v.toLocaleString('en-US',{maximumFractionDigits:2}));
  const fmtV = v => v>=1e8 ? (v/1e8).toFixed(1)+'억' : v>=1e4 ? Math.round(v/1e4).toLocaleString('ko-KR')+'만' : Math.round(v).toLocaleString('ko-KR');
  const el = document.getElementById('c'); el.style.height = H+'px';
  const ph = CFG.phone;
  const chart = LW.createChart(el, {
    autoSize: true, height: H,
    layout: {background:{color:'#fff'}, textColor:'#5B6573', fontSize: ph?10:12, fontFamily:'Pretendard,"Malgun Gothic",sans-serif'},
    grid: {vertLines:{color:'#F1F3F6'}, horzLines:{color:'#F1F3F6'}},
    rightPriceScale: {borderColor:'#E6E9EE', scaleMargins:{top:0.06, bottom:0.24}},
    timeScale: {borderColor:'#E6E9EE', rightOffset: 3, barSpacing: 6, minBarSpacing: 0.05, fixLeftEdge: true,
                tickMarkFormatter: (t, type) => { const y=t.year%100, m=String(t.month).padStart(2,'0'), d=String(t.day).padStart(2,'0');
                  return type===0 ? String(t.year) : type===1 ? `${String(y).padStart(2,'0')}.${m}` : `${m}.${d}`; }},
    localization: {locale:'ko-KR', priceFormatter: fmt, dateFormat: 'yyyy.MM.dd'},
    crosshair: {mode: 0},
    handleScroll: {mouseWheel:false, pressedMouseMove: !ph, horzTouchDrag:false, vertTouchDrag:false},
    handleScale: {mouseWheel:false, pinch:false, axisPressedMouseMove: !ph, axisDoubleClickReset: true},
  });
  const cs = chart.addCandlestickSeries({upColor:UP, downColor:DN, borderUpColor:UP, borderDownColor:DN, wickUpColor:UP, wickDownColor:DN,
                                         priceFormat:{type:'custom', formatter: fmt, minMove: CFG.krw?1:0.01}, priceLineVisible:true, priceLineWidth:1});
  const vs = chart.addHistogramSeries({priceScaleId:'vol', priceFormat:{type:'volume'}, lastValueVisible:false, priceLineVisible:false});
  chart.priceScale('vol').applyOptions({scaleMargins:{top:0.8, bottom:0}, visible:false});
  const ms = CFG.maColors.map(c => chart.addLineSeries({color:c, lineWidth:1.3, lastValueVisible:false, priceLineVisible:false, crosshairMarkerVisible:false}));
  if(CFG.line) cs.createPriceLine({price: CFG.line, color:'#F5A623', lineWidth:1, lineStyle:2, axisLabelVisible:true, title: CFG.lineLabel});
  let TF = CFG.ma[store('tf')] ? store('tf') : CFG.tf0, P = CFG.periods.some(p=>p[0]===store('p')) ? store('p') : CFG.p0;
  const lg = document.getElementById('lg');
  function legend(i){
    const S = sets(TF), b = S.b; if(!b.length) return; if(i==null||i<0||i>=b.length) i=b.length-1;
    const x=b[i], pv=i>0?b[i-1].c:x.o, ch=(x.c/pv-1)*100, col = ch>0?UP:ch<0?DN:'#1C2430';
    const t=String(x.t), ds=`${t.slice(0,4)}.${t.slice(4,6)}.${t.slice(6)}`;
    lg.innerHTML = `<span>${ds}</span><span>시 <b>${fmt(x.o)}</b></span><span>고 <b style="color:${UP}">${fmt(x.h)}</b></span><span>저 <b style="color:${DN}">${fmt(x.l)}</b></span>`+
      `<span>종 <b style="color:${col}">${fmt(x.c)}</b> <b style="color:${col}">${ch>=0?'+':''}${ch.toFixed(2)}%</b></span><span>거래량 <b>${fmtV(x.v)}</b></span>`;
  }
  const idxOf = new Map();
  chart.subscribeCrosshairMove(p => { if(!p || !p.time){ legend(); return; } const k=p.time.year*10000+p.time.month*100+p.time.day; legend(idxOf.get(k)); });
  function view(){
    const b = sets(TF).b; if(!b.length) return;
    const m = CFG.periods.find(p=>p[0]===P)[1]; let from = 0;
    if(m){ const L=b[b.length-1].t, ly=Math.floor(L/10000), lm=Math.floor(L/100)%100, ld=L%100;
      let y=ly, mo=lm-m; while(mo<=0){mo+=12;y--;} const cut=y*10000+mo*100+ld;
      let lo=0, hi=b.length-1; while(lo<hi){ const mid=(lo+hi)>>1; if(b[mid].t>=cut) hi=mid; else lo=mid+1; } from=lo; }
    chart.timeScale().setVisibleLogicalRange({from: from-0.5, to: b.length-1+3});
  }
  function draw(){
    const S = sets(TF);
    cs.setData(S.cand); vs.setData(S.vol);
    ms.forEach((s,i)=> s.setData(S.mas[i] || []));
    idxOf.clear(); S.b.forEach((x,i)=>idxOf.set(x.t,i));
    document.getElementById('mal').innerHTML = CFG.ma[TF].map(([n,lab],i)=>`<span><i style="background:${CFG.maColors[i]}"></i>${lab}</span>`).join('')
      + (CFG.line?`<span><i style="background:none;height:0;border-top:2px dashed #F5A623"></i>${CFG.lineLabel}</span>`:'');
    view(); legend();
  }
  function buttons(id, items, cur, on){
    const box=document.getElementById(id); box.innerHTML='';
    items.forEach(lab=>{ const b=document.createElement('button'); b.textContent=lab; if(lab===cur) b.className='on';
      b.onclick=()=>{ box.querySelectorAll('button').forEach(x=>x.classList.toggle('on', x===b)); on(lab); }; box.appendChild(b); });
  }
  buttons('tfs', Object.keys(CFG.ma), TF, lab=>{ TF=lab; store('tf',lab); draw(); });
  buttons('ps', CFG.periods.map(p=>p[0]), P, lab=>{ P=lab; store('p',lab); view(); });
  draw();
  setTimeout(()=>Object.keys(CFG.ma).forEach(sets), 30);          // 다른 봉도 미리 만들어 둬요(누르는 순간 바로)
}
(function load(){
  const src=['https://cdn.jsdelivr.net/npm/lightweight-charts@__VER__/dist/lightweight-charts.standalone.production.js',
             'https://unpkg.com/lightweight-charts@__VER__/dist/lightweight-charts.standalone.production.js'];
  let i=0; (function next(){ if(window.LightweightCharts) return boot(); if(i>=src.length) return boot();
    const s=document.createElement('script'); s.src=src[i++]; s.onload=boot; s.onerror=next; document.head.appendChild(s); })();
})();
</script></body></html>"""
