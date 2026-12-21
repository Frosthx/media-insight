import { renderMarkdown } from "./markdown.js";
import { $, api, esc, state, toast } from "./state.js";

const chatState = {
  open: false,
  taskId: null,
  taskTitle: "",
  agentId: null,
  status: "none", // none | idle | running | archived | unavailable
  messages: [],
  pendingUserMsg: null,
  baselineAssistantCount: 0,
  quote: "",
  pollTimer: null,
  reqSeq: 0,
  sending: false,
  lastSig: "",
  selectionQuote: "",
  getCurrentTask: null,
  onJumpToTaskChat: null,
};

const bgWatches = new Map(); // taskId -> { taskId, title, baselineAssistantCount, timer, inFlight }
const unreadChatReplies = new Set();

function countAssistantMessages(msgs) {
  if (!Array.isArray(msgs)) return 0;
  return msgs.filter((m) => m && m.role === "assistant" && String(m.text || "").trim()).length;
}

function summarizeReplyPreview(raw) {
  const cleaned = String(raw || "")
    .replace(/```[\s\S]*?```/g, " [代码] ")
    .replace(/[#>*_`~\[\]()]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleaned) return "已生成新的追问回复，点击查看详情";
  return cleaned.length > 48 ? `${cleaned.slice(0, 48)}…` : cleaned;
}

export function syncChatButtonBadge(taskIdOverride = null) {
  const btn = $("btnOpenChat");
  if (!btn) return;
  const curId = taskIdOverride || chatState.getCurrentTask?.()?.task_id || null;
  const isThinking = Boolean(curId && bgWatches.has(curId));
  const hasUnread = Boolean(curId && !isThinking && unreadChatReplies.has(curId));

  btn.classList.toggle("is-thinking", isThinking);
  btn.classList.toggle("has-unread", hasUnread);
  if (isThinking) {
    btn.innerHTML = '<span class="chat-btn-pulse" aria-hidden="true"></span><span>思考中…</span>';
    btn.title = "Paseo 正在后台生成追问回复，点击可随时打开查看";
  } else if (hasUnread) {
    btn.innerHTML = '✦ 追问<span class="chat-btn-dot" aria-hidden="true"></span>';
    btn.title = "有新的 AI 追问回复，点击查看";
  } else {
    btn.textContent = "✦ 追问";
    btn.title = "基于 Paseo 持久化会话继续追问这篇研报";
  }
}

function dismissChatNotify(taskId) {
  const stack = $("chatNotifyStack");
  if (!stack || !taskId) return;
  stack.querySelectorAll(`[data-notify-task="${CSS.escape(taskId)}"]`).forEach((el) => {
    if (el._dismissTimer) clearTimeout(el._dismissTimer);
    el.remove();
  });
}

function showChatReplyNotification(taskId, title, previewText) {
  const stack = $("chatNotifyStack");
  if (!stack) return;
  dismissChatNotify(taskId);

  const card = document.createElement("div");
  card.className = "chat-notify-card";
  card.dataset.notifyTask = taskId;
  card.innerHTML = `
    <div class="chat-notify-body">
      <div class="chat-notify-head">
        <span class="chat-notify-badge">✦ 追问已回复</span>
        <span class="chat-notify-title" title="${esc(title)}">${esc(title || "研报追问")}</span>
      </div>
      <div class="chat-notify-preview">${esc(previewText)}</div>
    </div>
    <div class="chat-notify-actions">
      <button type="button" class="sm primary-outline chat-notify-open">查看</button>
      <button type="button" class="chat-notify-close" aria-label="关闭提醒">✕</button>
    </div>`;

  const removeCard = () => {
    if (card._dismissTimer) clearTimeout(card._dismissTimer);
    card.classList.remove("show");
    setTimeout(() => card.remove(), 220);
  };

  const armTimer = () => {
    if (card._dismissTimer) clearTimeout(card._dismissTimer);
    card._dismissTimer = setTimeout(removeCard, 7200);
  };

  card.addEventListener("mouseenter", () => {
    if (card._dismissTimer) clearTimeout(card._dismissTimer);
  });
  card.addEventListener("mouseleave", armTimer);

  card.querySelector(".chat-notify-close")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    removeCard();
  });

  const openTarget = () => {
    removeCard();
    unreadChatReplies.delete(taskId);
    syncChatButtonBadge();
    if (chatState.onJumpToTaskChat) chatState.onJumpToTaskChat(taskId);
  };
  card.querySelector(".chat-notify-open")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    openTarget();
  });
  card.addEventListener("click", openTarget);

  stack.appendChild(card);
  requestAnimationFrame(() => card.classList.add("show"));
  armTimer();
}

function stopBackgroundWatch(taskId) {
  const entry = bgWatches.get(taskId);
  if (!entry) return;
  if (entry.timer) clearTimeout(entry.timer);
  bgWatches.delete(taskId);
  syncChatButtonBadge();
}

async function pollBackgroundWatch(taskId) {
  const entry = bgWatches.get(taskId);
  if (!entry || entry.inFlight || document.hidden) return;
  if (chatState.open && chatState.taskId === taskId) {
    stopBackgroundWatch(taskId);
    return;
  }
  entry.inFlight = true;
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(taskId)}/chat`);
    if (!bgWatches.has(taskId)) return;
    const status = data?.status || "none";
    const msgs = Array.isArray(data?.messages) ? data.messages : [];
    const assistantCnt = countAssistantMessages(msgs);

    if (status === "running") {
      entry.timer = setTimeout(() => pollBackgroundWatch(taskId), 2000);
      return;
    }

    stopBackgroundWatch(taskId);
    if (chatState.open && chatState.taskId === taskId) {
      fetchTaskChat(taskId, true);
      return;
    }
    if (assistantCnt > entry.baselineAssistantCount) {
      const latestAssistant = [...msgs].reverse().find((m) => m.role === "assistant" && String(m.text || "").trim());
      unreadChatReplies.add(taskId);
      syncChatButtonBadge();
      showChatReplyNotification(
        taskId,
        entry.title,
        summarizeReplyPreview(latestAssistant?.text || "")
      );
    }
  } catch (e) {
    if (!e.isAbort && bgWatches.has(taskId)) {
      entry.timer = setTimeout(() => pollBackgroundWatch(taskId), 3500);
    }
  } finally {
    entry.inFlight = false;
  }
}

function startBackgroundWatch(taskId, title, baselineAssistantCount) {
  if (!taskId) return;
  const existing = bgWatches.get(taskId);
  if (existing) {
    existing.title = title || existing.title;
    existing.baselineAssistantCount = Math.min(existing.baselineAssistantCount, baselineAssistantCount);
    syncChatButtonBadge();
    return;
  }
  const entry = {
    taskId,
    title: title || "研报追问",
    baselineAssistantCount: Number(baselineAssistantCount || 0),
    timer: null,
    inFlight: false,
  };
  bgWatches.set(taskId, entry);
  syncChatButtonBadge();
  if (!document.hidden) {
    entry.timer = setTimeout(() => pollBackgroundWatch(taskId), 1800);
  }
}

function handoffCurrentToBackgroundIfRunning() {
  if (
    chatState.taskId &&
    (chatState.status === "running" || chatState.sending || chatState.pendingUserMsg)
  ) {
    const task =
      state.tasks.find((t) => t.task_id === chatState.taskId) ||
      (state.selectedTaskObj?.task_id === chatState.taskId ? state.selectedTaskObj : null);
    const title = task?.title || chatState.taskTitle || "研报追问";
    const baseline =
      chatState.baselineAssistantCount || countAssistantMessages(chatState.messages);
    startBackgroundWatch(chatState.taskId, title, baseline);
  }
}

function isMobileSelectionUi() {
  return window.innerWidth <= 860 || Boolean(window.matchMedia?.("(pointer: coarse)")?.matches);
}

function stopChatPoll() {
  if (chatState.pollTimer) {
    clearTimeout(chatState.pollTimer);
    chatState.pollTimer = null;
  }
}

function scheduleChatPoll() {
  stopChatPoll();
  if (!chatState.open || !chatState.taskId || document.hidden) return;
  if (chatState.status === "running" || chatState.pendingUserMsg) {
    chatState.pollTimer = setTimeout(() => fetchTaskChat(chatState.taskId, true), 1200);
  }
}

function renderQuoteBar() {
  const bar = $("chatQuoteBar");
  const txt = $("chatQuoteText");
  if (!bar || !txt) return;
  if (chatState.quote) {
    txt.textContent = `“${chatState.quote}”`;
    txt.title = chatState.quote;
    bar.style.display = "flex";
  } else {
    bar.style.display = "none";
  }
}

function renderStatusUi() {
  const pill = $("chatStatusPill");
  const stopBtn = $("btnChatStop");
  const sendBtn = $("btnChatSend");
  const isRunning = chatState.status === "running" || chatState.sending;

  if (pill) {
    if (isRunning) {
      pill.textContent = "思考中…";
      pill.className = "chat-status-pill running";
    } else if (chatState.agentId && chatState.status === "idle") {
      pill.textContent = "Paseo 会话已连接";
      pill.className = "chat-status-pill ok";
    } else if (chatState.status === "archived") {
      pill.textContent = "原会话已归档（追问将续建）";
      pill.className = "chat-status-pill";
    } else if (chatState.status === "unavailable") {
      pill.textContent = "Paseo 未连接";
      pill.className = "chat-status-pill warn";
    } else {
      const prof = state.config?.paseo_profile?.name || "Media Insight";
      pill.textContent = `Paseo · ${prof}`;
      pill.className = "chat-status-pill";
    }
  }
  if (stopBtn) stopBtn.style.display = isRunning && chatState.agentId ? "inline-flex" : "none";
  if (sendBtn) sendBtn.disabled = chatState.sending;
}

function formatUserBubbleHtml(text) {
  const lines = String(text || "").split("\n");
  if (lines[0]?.trim() === "> 引用研报片段：") {
    const quoteLines = [];
    let i = 1;
    while (i < lines.length && lines[i].startsWith(">")) {
      quoteLines.push(lines[i].replace(/^>\s?/, ""));
      i += 1;
    }
    const rest = lines.slice(i).join("\n").trim();
    return (
      `<div class="chat-bubble-quote">${esc(quoteLines.join("\n"))}</div>` +
      `<div class="chat-bubble-text">${esc(rest)}</div>`
    );
  }
  return `<div class="chat-bubble-text">${esc(text)}</div>`;
}

function renderMessages(forceScroll = false) {
  const box = $("chatMessages");
  if (!box) return;

  const list = [...chatState.messages];
  if (chatState.pendingUserMsg) {
    const last = list[list.length - 1];
    const alreadySynced =
      last && last.role === "user" && last.text.trim() === chatState.pendingUserMsg.trim();
    if (!alreadySynced) {
      list.push({ id: "pending_user", role: "user", text: chatState.pendingUserMsg });
    }
  }

  const isRunning = chatState.status === "running" || chatState.sending;
  const sig = `${chatState.taskId}|${isRunning ? 1 : 0}|${list.length}|${list[list.length - 1]?.text?.length || 0}`;
  if (!forceScroll && sig === chatState.lastSig) {
    renderStatusUi();
    return;
  }
  const nearBottom = forceScroll || box.scrollHeight - box.scrollTop - box.clientHeight < 64;
  chatState.lastSig = sig;

  if (!list.length && !isRunning) {
    box.innerHTML = `
      <div class="chat-empty">
        <div class="chat-empty-title">✦ 针对本篇研报继续追问</div>
        <p>直接续接 Paseo 会话，自动携带研报、完整逐字稿与评论区原声。也可以在正文中<strong>划选任意段落</strong>后点击「追问 AI」。</p>
        <div class="chat-starters">
          <button type="button" class="chat-starter" data-prompt="这篇研报里哪些结论有逐字稿原话支撑，哪些属于过度推断？">核对结论与原话</button>
          <button type="button" class="chat-starter" data-prompt="把核心方法论拆成我明天就能试的 3 个具体动作。">拆成可执行动作</button>
          <button type="button" class="chat-starter" data-prompt="评论区最值得注意的反对意见或补充视角是什么？">提炼评论区反方视角</button>
        </div>
      </div>`;
    box.querySelectorAll(".chat-starter").forEach((btn) => {
      btn.onclick = () => {
        const inp = $("chatInput");
        if (inp) {
          inp.value = btn.dataset.prompt || "";
          autoSizeChatInput();
          inp.focus();
        }
      };
    });
    renderStatusUi();
    return;
  }

  const rowsHtml = list
    .map((m) => {
      if (m.role === "user") {
        return `<div class="chat-row user"><div class="chat-bubble user">${formatUserBubbleHtml(m.text)}</div></div>`;
      }
      const rendered = renderMarkdown(m.text || "");
      return `<div class="chat-row assistant"><div class="chat-bubble assistant md">${rendered.html}</div></div>`;
    })
    .join("");

  const typingHtml = isRunning
    ? `<div class="chat-row assistant"><div class="chat-bubble assistant chat-typing"><span class="typing-dot"></span><span class="typing-dot"></span><span class="typing-dot"></span><span>Paseo 正在思考并核对原文…</span></div></div>`
    : "";

  box.innerHTML = rowsHtml + typingHtml;
  if (nearBottom) {
    requestAnimationFrame(() => {
      box.scrollTop = box.scrollHeight;
    });
  }
  renderStatusUi();
}

async function fetchTaskChat(taskId, silent = false) {
  if (!taskId) return;
  const seq = ++chatState.reqSeq;
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(taskId)}/chat`);
    if (seq !== chatState.reqSeq || chatState.taskId !== taskId) return;

    chatState.agentId = data.agent_id || null;
    chatState.status = data.status || "none";
    const incoming = Array.isArray(data.messages) ? data.messages : [];
    chatState.messages = incoming;

    // Clear optimistic placeholder once server returns the synced turn or finishes
    if (chatState.pendingUserMsg) {
      const hasMatch = incoming.some(
        (m) => m.role === "user" && m.text.trim() === chatState.pendingUserMsg.trim()
      );
      if (hasMatch || chatState.status !== "running") {
        chatState.pendingUserMsg = null;
      }
    }
    renderMessages(!silent);
    scheduleChatPoll();
  } catch (e) {
    if (e.isAbort) return;
    if (!silent) toast(e.message || "加载会话失败");
  }
}

function autoSizeChatInput() {
  const inp = $("chatInput");
  if (!inp) return;
  inp.style.height = "auto";
  inp.style.height = `${Math.min(130, Math.max(36, inp.scrollHeight))}px`;
}

export function isChatOpen() {
  return chatState.open;
}

export function closeTaskChat() {
  handoffCurrentToBackgroundIfRunning();
  chatState.open = false;
  stopChatPoll();
  $("chatDrawer")?.classList.remove("open");
  $("chatBackdrop")?.classList.remove("open");
  document.body.classList.remove("chat-drawer-open");
  syncChatButtonBadge();
}

export async function openTaskChat(task, { quote = "" } = {}) {
  if (!task || !task.task_id) return;
  hideSelectionAskBtn();

  const switched = chatState.taskId !== task.task_id;
  if (switched) {
    handoffCurrentToBackgroundIfRunning();
  }
  stopBackgroundWatch(task.task_id);
  unreadChatReplies.delete(task.task_id);
  dismissChatNotify(task.task_id);

  chatState.taskId = task.task_id;
  chatState.taskTitle = task.title || task.bvid || "研报追问";
  chatState.open = true;
  if (switched) {
    chatState.agentId = task.paseo_agent_id || null;
    chatState.status = task.paseo_agent_id ? "idle" : "none";
    chatState.messages = [];
    chatState.pendingUserMsg = null;
    chatState.baselineAssistantCount = 0;
    chatState.lastSig = "";
  }
  if (quote) {
    chatState.quote = quote.trim().slice(0, 1800);
  }

  renderQuoteBar();
  renderStatusUi();
  syncChatButtonBadge(task.task_id);
  $("chatBackdrop")?.classList.add("open");
  $("chatDrawer")?.classList.add("open");
  document.body.classList.add("chat-drawer-open");

  if (switched) {
    const box = $("chatMessages");
    if (box) box.innerHTML = '<div class="empty" style="padding:36px 0;">正在同步 Paseo 会话…</div>';
  }
  await fetchTaskChat(task.task_id, false);
  const inp = $("chatInput");
  if (inp) setTimeout(() => inp.focus(), 120);
}

export function syncChatWithTask(task) {
  syncChatButtonBadge(task?.task_id || null);
  if (!chatState.open) return;
  if (!task || !task.task_id) {
    closeTaskChat();
    return;
  }
  if (task.task_id !== chatState.taskId) {
    chatState.quote = "";
    openTaskChat(task);
  }
}

function hideSelectionAskBtn() {
  $("selAskBtn")?.classList.remove("show");
  $("selAskDock")?.classList.remove("show");
  document.body.classList.remove("sel-dock-open");
}

function updateSelectionAskBtn() {
  const btn = $("selAskBtn");
  const dock = $("selAskDock");
  const preview = $("selAskPreview");
  const pane = $("readerPane");
  if ((!btn && !dock) || !pane || chatState.open) {
    hideSelectionAskBtn();
    return;
  }
  const task = chatState.getCurrentTask ? chatState.getCurrentTask() : null;
  if (!task || !task.summary_path) {
    hideSelectionAskBtn();
    return;
  }
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
    hideSelectionAskBtn();
    return;
  }
  const text = sel.toString().trim();
  if (text.length < 4 || text.length > 1800) {
    hideSelectionAskBtn();
    return;
  }
  const range = sel.getRangeAt(0);
  const anchorEl =
    range.commonAncestorContainer.nodeType === 1
      ? range.commonAncestorContainer
      : range.commonAncestorContainer.parentElement;
  if (!anchorEl || !anchorEl.closest(".md, .intel-card, .ctx-section")) {
    hideSelectionAskBtn();
    return;
  }

  chatState.selectionQuote = text;

  if (isMobileSelectionUi() && dock) {
    btn?.classList.remove("show");
    if (preview) {
      const compact = text.replace(/\s+/g, " ");
      preview.textContent = `“${compact}”`;
    }
    dock.classList.add("show");
    document.body.classList.add("sel-dock-open");
    return;
  }

  dock?.classList.remove("show");
  document.body.classList.remove("sel-dock-open");
  if (!btn) return;
  const rects = Array.from(range.getClientRects()).filter((r) => r.width > 1 && r.height > 1);
  const fallbackRect = range.getBoundingClientRect();
  const firstRect = rects[0] || fallbackRect;
  const lastRect = rects[rects.length - 1] || fallbackRect;
  if (!firstRect || (firstRect.width === 0 && firstRect.height === 0)) {
    hideSelectionAskBtn();
    return;
  }

  const btnW = btn.offsetWidth || 92;
  const btnH = btn.offsetHeight || 30;
  const preferTop = firstRect.top > 104;
  const anchorRect = preferTop ? firstRect : lastRect;
  const anchorCenterX = anchorRect.left + anchorRect.width / 2;
  const left = Math.max(12, Math.min(window.innerWidth - btnW - 12, anchorCenterX - btnW / 2));
  const top = preferTop
    ? Math.max(58, anchorRect.top - btnH - 10)
    : Math.min(window.innerHeight - btnH - 12, anchorRect.bottom + 10);
  const arrowLeft = Math.max(14, Math.min(btnW - 14, anchorCenterX - left));

  btn.classList.toggle("below", !preferTop);
  btn.style.left = `${Math.round(left)}px`;
  btn.style.top = `${Math.round(top)}px`;
  btn.style.setProperty("--arrow-left", `${Math.round(arrowLeft)}px`);
  btn.classList.add("show");
}

const CHAT_WIDTH_KEY = "mi_chat_drawer_width";
const CHAT_MIN_WIDTH = 380;
const CHAT_DEFAULT_WIDTH = 520;
const CHAT_MAX_CAP = 960;

function clampChatDrawerWidth(raw) {
  const maxW = Math.max(CHAT_MIN_WIDTH, Math.min(CHAT_MAX_CAP, Math.floor(window.innerWidth * 0.85)));
  const num = Number(raw);
  if (!Number.isFinite(num) || num <= 0) return Math.min(CHAT_DEFAULT_WIDTH, maxW);
  return Math.max(CHAT_MIN_WIDTH, Math.min(maxW, Math.round(num)));
}

function applyChatDrawerWidth(widthPx, persist = false) {
  const drawer = $("chatDrawer");
  if (!drawer) return;
  const w = clampChatDrawerWidth(widthPx);
  drawer.style.setProperty("--chat-drawer-w", `${w}px`);
  if (persist) {
    try {
      localStorage.setItem(CHAT_WIDTH_KEY, String(w));
    } catch {}
  }
}

function initChatDrawerResize() {
  const drawer = $("chatDrawer");
  const handle = $("chatResizeHandle");
  if (!drawer || !handle) return;

  let saved = CHAT_DEFAULT_WIDTH;
  try {
    const raw = localStorage.getItem(CHAT_WIDTH_KEY);
    if (raw) saved = Number(raw) || CHAT_DEFAULT_WIDTH;
  } catch {}
  applyChatDrawerWidth(saved, false);

  let dragging = false;
  let startX = 0;
  let startWidth = saved;

  handle.addEventListener("pointerdown", (ev) => {
    if (window.innerWidth <= 860 || ev.button !== 0) return;
    ev.preventDefault();
    dragging = true;
    startX = ev.clientX;
    startWidth = drawer.getBoundingClientRect().width;
    drawer.classList.add("resizing");
    document.body.style.cursor = "ew-resize";
    handle.setPointerCapture(ev.pointerId);
  });

  handle.addEventListener("pointermove", (ev) => {
    if (!dragging) return;
    const delta = startX - ev.clientX;
    applyChatDrawerWidth(startWidth + delta, false);
  });

  const endResize = () => {
    if (!dragging) return;
    dragging = false;
    drawer.classList.remove("resizing");
    document.body.style.cursor = "";
    applyChatDrawerWidth(drawer.getBoundingClientRect().width, true);
  };
  handle.addEventListener("pointerup", endResize);
  handle.addEventListener("pointercancel", endResize);
  handle.addEventListener("dblclick", () => {
    if (window.innerWidth <= 860) return;
    applyChatDrawerWidth(CHAT_DEFAULT_WIDTH, true);
  });

  window.addEventListener("resize", () => {
    if (window.innerWidth > 860) {
      let cur = CHAT_DEFAULT_WIDTH;
      try {
        cur = Number(localStorage.getItem(CHAT_WIDTH_KEY)) || CHAT_DEFAULT_WIDTH;
      } catch {}
      applyChatDrawerWidth(cur, false);
    }
  });
}

export function initTaskChat({ getCurrentTask, onJumpToTaskChat } = {}) {
  chatState.getCurrentTask = getCurrentTask || null;
  chatState.onJumpToTaskChat = onJumpToTaskChat || null;
  initChatDrawerResize();

  $("btnChatClose")?.addEventListener("click", closeTaskChat);
  $("chatBackdrop")?.addEventListener("click", closeTaskChat);
  $("btnChatRefresh")?.addEventListener("click", () => {
    if (chatState.taskId) fetchTaskChat(chatState.taskId, false);
  });
  $("btnChatQuoteClear")?.addEventListener("click", () => {
    chatState.quote = "";
    renderQuoteBar();
  });

  $("btnChatStop")?.addEventListener("click", async () => {
    if (!chatState.taskId) return;
    stopBackgroundWatch(chatState.taskId);
    try {
      await api(`/api/tasks/${encodeURIComponent(chatState.taskId)}/chat/stop`, { method: "POST" });
      toast("已发送停止指令");
      setTimeout(() => {
        if (chatState.taskId) fetchTaskChat(chatState.taskId, true);
      }, 600);
    } catch (e) {
      toast(e.message || "停止失败");
    }
  });

  const inp = $("chatInput");
  if (inp) {
    inp.addEventListener("input", autoSizeChatInput);
    inp.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing && window.innerWidth > 860) {
        ev.preventDefault();
        $("chatForm")?.requestSubmit();
      }
    });
  }

  $("chatForm")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (!chatState.taskId || chatState.sending) return;
    const msg = ($("chatInput")?.value || "").trim();
    if (!msg) return;

    const quote = chatState.quote;
    const displayMsg = quote
      ? `> 引用研报片段：\n${quote.split("\n").map((l) => `> ${l}`).join("\n")}\n\n${msg}`
      : msg;

    chatState.sending = true;
    chatState.baselineAssistantCount = countAssistantMessages(chatState.messages);
    chatState.pendingUserMsg = displayMsg;
    chatState.status = "running";
    const sentTaskId = chatState.taskId;
    const sentTitle = chatState.taskTitle;
    if ($("chatInput")) {
      $("chatInput").value = "";
      autoSizeChatInput();
    }
    chatState.quote = "";
    renderQuoteBar();
    renderMessages(true);

    try {
      const res = await api(`/api/tasks/${encodeURIComponent(sentTaskId)}/chat`, {
        method: "POST",
        body: JSON.stringify({ message: msg, quote: quote || null }),
      });
      if (chatState.taskId === sentTaskId) {
        chatState.agentId = res.agent_id || chatState.agentId;
        chatState.status = "running";
      }
      if (chatState.open && chatState.taskId === sentTaskId) {
        scheduleChatPoll();
      } else {
        startBackgroundWatch(sentTaskId, sentTitle, chatState.baselineAssistantCount);
      }
    } catch (e) {
      stopBackgroundWatch(sentTaskId);
      if (chatState.taskId === sentTaskId) {
        chatState.pendingUserMsg = null;
        chatState.status = chatState.agentId ? "idle" : "none";
        if ($("chatInput")) {
          $("chatInput").value = msg;
          autoSizeChatInput();
        }
        if (quote) {
          chatState.quote = quote;
          renderQuoteBar();
        }
        renderMessages(false);
      }
      toast(e.message || "发送追问失败");
    } finally {
      chatState.sending = false;
      renderStatusUi();
    }
  });

  // Highlight-to-ask triggers (desktop floating pill + mobile bottom dock)
  const triggerSelectionAsk = (ev) => {
    ev.preventDefault();
    const quote = chatState.selectionQuote || "";
    const task = chatState.getCurrentTask ? chatState.getCurrentTask() : null;
    hideSelectionAskBtn();
    try {
      window.getSelection()?.removeAllRanges();
    } catch {}
    if (task && quote) openTaskChat(task, { quote });
  };
  $("selAskBtn")?.addEventListener("pointerdown", triggerSelectionAsk);
  $("btnSelAskDock")?.addEventListener("pointerdown", triggerSelectionAsk);

  let selTimer = null;
  let isMouseSelecting = false;
  const scheduleSelCheck = (delay = 100) => {
    clearTimeout(selTimer);
    selTimer = setTimeout(updateSelectionAskBtn, delay);
  };
  const triggerImmediateSelCheck = () => {
    clearTimeout(selTimer);
    requestAnimationFrame(updateSelectionAskBtn);
  };

  document.addEventListener("mousedown", (ev) => {
    if (ev.target.closest?.("#selAskBtn, #selAskDock")) return;
    clearTimeout(selTimer);
    hideSelectionAskBtn();
    if (!isMobileSelectionUi() && ev.button === 0) {
      isMouseSelecting = true;
    }
  });

  document.addEventListener("mouseup", () => {
    if (isMobileSelectionUi()) return;
    if (isMouseSelecting) {
      isMouseSelecting = false;
      triggerImmediateSelCheck();
    }
  });

  document.addEventListener("dblclick", () => {
    if (!isMobileSelectionUi()) triggerImmediateSelCheck();
  });

  document.addEventListener("selectionchange", () => {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      clearTimeout(selTimer);
      hideSelectionAskBtn();
      return;
    }
    // Keep desktop quiet while actively dragging with mouse; show crisply on mouseup
    if (!isMobileSelectionUi() && isMouseSelecting) return;
    scheduleSelCheck(isMobileSelectionUi() ? 100 : 120);
  });

  document.addEventListener("touchend", () => {
    if (isMobileSelectionUi()) scheduleSelCheck(80);
  });

  window.addEventListener("blur", () => {
    isMouseSelecting = false;
    clearTimeout(selTimer);
    hideSelectionAskBtn();
  });
  window.addEventListener(
    "scroll",
    () => {
      // Desktop floating pill tracks absolute viewport rect so hide on scroll;
      // mobile bottom dock stays anchored safely while user adjusts selection.
      if (!isMobileSelectionUi()) {
        clearTimeout(selTimer);
        hideSelectionAskBtn();
      }
    },
    { passive: true, capture: true }
  );
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopChatPoll();
      for (const entry of bgWatches.values()) {
        if (entry.timer) {
          clearTimeout(entry.timer);
          entry.timer = null;
        }
      }
    } else {
      if (chatState.open && chatState.taskId) fetchTaskChat(chatState.taskId, true);
      for (const tid of Array.from(bgWatches.keys())) {
        pollBackgroundWatch(tid);
      }
    }
  });
}
