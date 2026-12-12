import { $, api, esc, state, toast } from "./state.js";

export function stopBiliQrPoll() {
  state.qrSessionId += 1;
  if (state.qrPollTimer) {
    clearTimeout(state.qrPollTimer);
    state.qrPollTimer = null;
  }
}

export async function refreshBiliAuthStatus() {
  try {
    const st = await api("/api/auth/bilibili/status");
    state.biliAuth = st;
    const dot = $("biliAuthDot");
    const lbl = $("biliAuthLabel");
    if (dot) dot.classList.toggle("ok", Boolean(st.logged_in));
    if (lbl) lbl.textContent = st.logged_in ? st.uname || "已登录" : "未登录";
    const txt = $("biliAuthStatusText");
    if (txt) {
      if (st.logged_in) {
        const vip = st.vip_label ? ` · ${st.vip_label}` : "";
        const src = st.source === "qr_login" ? "远程扫码凭证（使用时按需自动续期）" : "环境变量 Cookie";
        const checked = st.last_checked_at ? ` · 上次巡检 ${st.last_checked_at.replace("T", " ")}` : "";
        txt.innerHTML =
          `<span class="badge st-ok">已登录</span> <b style="color:#f8fafc;">${esc(st.uname || st.mid)}</b>${esc(vip)}` +
          `<div style="margin-top:6px;font-size:12px;">来源：${esc(src)}` +
          `${st.updated_at ? `<br/>凭证更新：${esc(st.updated_at.replace("T", " "))}` : ""}${esc(checked)}</div>`;
      } else {
        txt.innerHTML =
          `<span class="badge st-warn">未配置远程凭证</span>` +
          `<div style="margin-top:6px;font-size:12px;">点击下方按钮扫码登录 B 站，服务端将保存独立 Cookie，远程抓取字幕与热评不再依赖桌面钥匙串。</div>`;
      }
    }
    const logoutBtn = $("btnBiliLogout");
    if (logoutBtn) logoutBtn.style.display = st.source === "qr_login" ? "inline-flex" : "none";
  } catch (e) {
    if (e.isAbort) return;
    const txt = $("biliAuthStatusText");
    if (txt) txt.textContent = `状态查询失败：${e.message}`;
  }
}

export function closeBiliAuthModal() {
  stopBiliQrPoll();
  $("biliAuthModal")?.classList.remove("open");
}

export async function startBiliQrLogin() {
  stopBiliQrPoll();
  const sessionId = ++state.qrSessionId;
  const box = $("biliQrBox");
  const img = $("biliQrImg");
  const hint = $("biliQrHint");
  const btn = $("btnBiliGenQr");
  btn.disabled = true;
  try {
    const data = await api("/api/auth/bilibili/qr", { method: "POST" });
    if (sessionId !== state.qrSessionId || !$("biliAuthModal").classList.contains("open")) return;
    img.src = data.qr_svg;
    hint.textContent = "请使用手机 B 站 App 扫描二维码";
    box.style.display = "flex";
    const key = data.qrcode_key;
    const startedAt = Date.now();
    let consecutiveErrors = 0;

    const pollOnce = async () => {
      if (sessionId !== state.qrSessionId || !$("biliAuthModal").classList.contains("open")) return;
      if (Date.now() - startedAt > 180000) {
        stopBiliQrPoll();
        hint.textContent = "二维码已过期，请点击上方按钮重新生成";
        return;
      }
      if (document.hidden) {
        state.qrPollTimer = setTimeout(pollOnce, 2500);
        return;
      }
      try {
        const p = await api(`/api/auth/bilibili/qr/poll?qrcode_key=${encodeURIComponent(key)}`);
        if (sessionId !== state.qrSessionId) return;
        consecutiveErrors = 0;
        hint.textContent = p.message || "";
        if (p.state === "confirmed") {
          stopBiliQrPoll();
          toast(p.message || "B 站扫码登录成功");
          box.style.display = "none";
          await refreshBiliAuthStatus();
          window.dispatchEvent(new CustomEvent("bili-auth-changed", { detail: { logged_in: true } }));
          return;
        }
        if (p.state === "expired" || p.state === "error") {
          stopBiliQrPoll();
          return;
        }
      } catch (err) {
        if (sessionId !== state.qrSessionId) return;
        consecutiveErrors += 1;
        hint.textContent = `轮询异常：${err.message}`;
        if (err.isAuth || consecutiveErrors >= 5) {
          stopBiliQrPoll();
          return;
        }
      }
      if (sessionId === state.qrSessionId) {
        state.qrPollTimer = setTimeout(pollOnce, 2000);
      }
    };
    state.qrPollTimer = setTimeout(pollOnce, 2000);
  } catch (e) {
    toast(e.message);
  } finally {
    btn.disabled = false;
  }
}

export function initBiliAuth() {
  $("btnBiliAuth").onclick = async () => {
    $("biliQrBox").style.display = "none";
    $("biliAuthModal").classList.add("open");
    await refreshBiliAuthStatus();
  };
  $("btnBiliAuthClose").onclick = closeBiliAuthModal;
  $("biliAuthModal").onclick = (ev) => {
    if (ev.target === $("biliAuthModal")) closeBiliAuthModal();
  };
  $("btnBiliGenQr").onclick = startBiliQrLogin;
  $("btnBiliLogout").onclick = async () => {
    const btn = $("btnBiliLogout");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      await api("/api/auth/bilibili", { method: "DELETE" });
      toast("已清除远程 B 站凭证");
      $("biliQrBox").style.display = "none";
      await refreshBiliAuthStatus();
      window.dispatchEvent(new CustomEvent("bili-auth-changed", { detail: { logged_in: false } }));
    } catch (e) {
      toast(e.message);
    } finally {
      btn.disabled = false;
    }
  };
}
