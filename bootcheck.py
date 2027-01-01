"""🧭 시작 화면 점검 — Streamlit 화면이 아예 안 뜨는 브라우저(주로 옛 Mac Safari)에 이유와 해결법을 보여줘요.

Streamlit 화면 코드는 Safari 16.4보다 낮은 버전에서 읽히지 않아서(정규식 뒤보기·클래스 static 블록 문법),
그런 Safari로 열면 아무 안내 없이 '로딩만' 계속돼요. 앱 코드(app.py)는 화면이 떠야 돌기 때문에 거기서는 알려줄 수 없어요.
그래서 Streamlit이 보내는 시작 HTML(index.html)에 아주 옛 문법(ES5)으로 된 작은 점검 글을 한 번 끼워 넣어요.
- 문법을 못 읽는 브라우저: 바로 '버전이 낮아요 + 업데이트/크롬' 안내
- 25초가 지나도 화면이 안 뜨면: 새로고침·추적 방지·확장 프로그램·크롬 안내(나중에 화면이 뜨면 안내는 저절로 사라져요)
- 주소 끝에 ?bootcheck=old 또는 ?bootcheck=slow를 붙이면 안내를 미리 볼 수 있어요(점검용).
서버(컨테이너)를 새로 켤 때마다 Streamlit이 새로 깔리므로, 앱이 처음 돌 때 한 번 다시 끼워요. 실패해도 앱은 그대로예요.
"""
from __future__ import annotations

import os

BOOT_VERSION = "2027-01-01-b1"
MARK = 'id="vb-boot-check"'

JS = """<script id="vb-boot-check" data-v="__V__">
(function () {
  var q = String(location.search || ""), old = /bootcheck=old/.test(q), slowNow = /bootcheck=slow/.test(q);
  if (!old) { try { new Function("class A{static{}}"); new RegExp("(?<=a)b"); } catch (e) { old = true; } }
  function who() {
    var u = navigator.userAgent || "", m;
    if (/Edg\\//.test(u)) { m = u.match(/Edg\\/(\\d+)/); return "Edge " + (m ? m[1] : ""); }
    if (/Chrome\\/|CriOS\\//.test(u)) { m = u.match(/(?:Chrome|CriOS)\\/(\\d+)/); return "Chrome " + (m ? m[1] : ""); }
    if (/Firefox\\//.test(u)) { m = u.match(/Firefox\\/(\\d+)/); return "Firefox " + (m ? m[1] : ""); }
    m = u.match(/Version\\/([\\d.]+).*Safari/); if (m) return "Safari " + m[1];
    return "";
  }
  function box(title, items) {
    if (document.getElementById("vb-boot-box")) return;
    var d = document.createElement("div"); d.id = "vb-boot-box";
    d.setAttribute("style", "position:fixed;left:50%;top:14%;-webkit-transform:translateX(-50%);transform:translateX(-50%);z-index:2147483647;" +
      "width:92%;max-width:540px;box-sizing:border-box;background:#fff;border:1px solid #E4E7EC;border-radius:16px;box-shadow:0 12px 32px rgba(16,24,40,.16);" +
      "padding:20px 22px;font:15px/1.65 -apple-system,BlinkMacSystemFont,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;color:#1D2939;text-align:left");
    var li = ""; for (var i = 0; i < items.length; i++) li += "<li style='margin:0 0 4px'>" + items[i] + "</li>";
    var w = who();
    d.innerHTML = "<div style='font-size:18px;font-weight:800;margin:0 0 8px'>" + title + "</div><ol style='margin:0;padding-left:20px'>" + li + "</ol>" +
      "<div style='margin-top:12px;color:#667085;font-size:13px'>지금 브라우저: <b>" + (w || "알 수 없음") + "</b> · 밸류체인 신고가 보드</div>";
    (document.body || document.documentElement).appendChild(d);
  }
  function up() { return !!document.querySelector('[data-testid="stApp"]'); }
  function go() {
    if (old) {
      box("이 브라우저는 버전이 낮아서 앱을 열 수 없어요", [
        "Mac이면 <b>시스템 설정(시스템 환경설정) &gt; 일반 &gt; 소프트웨어 업데이트</b>에서 macOS·Safari를 업데이트하세요. <b>Safari 16.4 이상</b>이 필요해요.",
        "이 Mac이 더 이상 업데이트되지 않으면 <b>Chrome</b>으로 여세요(옛 Mac에서도 최신 Chrome은 돼요).",
        "아이폰·아이패드는 <b>설정 &gt; 일반 &gt; 소프트웨어 업데이트</b>에서 iOS 16.4 이상으로 올리세요."]);
      return;
    }
    var t0 = Date.now(), shown = false;
    var timer = setInterval(function () {
      if (up() && !slowNow) { var b = document.getElementById("vb-boot-box"); if (b) b.parentNode.removeChild(b); if (Date.now() - t0 > 25000 || !shown) { clearInterval(timer); } return; }
      if (!shown && (slowNow || Date.now() - t0 > 25000)) {
        shown = true;
        box("화면이 안 뜨고 있어요", [
          "<b>Cmd+Option+R</b>(윈도우는 Ctrl+F5)로 새로고침해 보세요.",
          "Safari면 <b>설정 &gt; 개인정보 보호</b>에서 '사이트 간 추적 방지'를 잠시 끄고 다시 열어 보세요.",
          "광고 차단 같은 <b>확장 프로그램</b>을 잠시 끄고 열어 보세요.",
          "그래도 안 되면 <b>Chrome</b>으로 여세요. 아래 브라우저 이름을 알려 주시면 원인을 찾기 쉬워요."]);
      }
      if (Date.now() - t0 > 180000) clearInterval(timer);
    }, 1500);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", go); else go();
})();
</script>""".replace("__V__", BOOT_VERSION)


def install() -> str:
    """Streamlit 시작 HTML에 점검 글을 끼워요. → 'ok' | 'same' | 이유 글(실패해도 앱은 그대로)."""
    try:
        import streamlit as _st
        p = os.path.join(os.path.dirname(_st.__file__), "static", "index.html")
        with open(p, encoding="utf-8") as f:
            t = f.read()
        if MARK in t:
            if f'data-v="{BOOT_VERSION}"' in t:
                return "same"
            a = t.index("<script " + MARK)
            b = t.index("</script>", a) + len("</script>")
            t = t[:a] + t[b:]
        if "<head>" not in t:
            return "no-head"
        t = t.replace("<head>", "<head>\n" + JS, 1)
        tmp = p + ".vb.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(t)
        os.replace(tmp, p)
        return "ok"
    except Exception as e:  # noqa: BLE001 — 읽기 전용 설치 등: 점검 글만 못 넣고 앱은 그대로
        return f"{type(e).__name__}: {e}"[:160]
