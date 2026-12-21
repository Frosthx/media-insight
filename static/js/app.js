import { closeBiliAuthModal, initBiliAuth, refreshBiliAuthStatus } from "./bili-auth.js";
import {
  closeTaskChat,
  initTaskChat,
  isChatOpen,
  openTaskChat,
  syncChatButtonBadge,
  syncChatWithTask,
} from "./chat.js";
import {
  exitHomeBatchMode,
  initHome,
  isHomeBatchMode,
  renderHomeGrid,
  renderHomeHeroStats,
  renderHomeWatchLaterStrip,
  syncHomeControls,
} from "./home.js";
import { renderMarkdown } from "./markdown.js";
import { closeMermaidLightbox, hydrateRichBlocks, initMermaidLightbox } from "./mermaid.js";
import {
  closeEpisodePicker,
  initEpisodePicker,
  looksLikeCollectionUrl,
  openEpisodePicker,
  openWatchLaterPicker,
} from "./picker.js";
import {
  applyFloatingPlayerPos,
  closeFloatingPlayer,
  fpState,
  initFloatingPlayer,
  openFloatingPlayer,
  runActiveTocUpdate,
  scheduleScrollSync,
  setActiveTocUpdater,
  syncFloatingPlayer,
  updateScrollTopBtn,
} from "./player.js";
import {
  closeSidebarPeek,
  initSidebar,
  isSidebarPinned,
  setSidebarPinned,
  setTocCollapsed,
  syncTocUi,
} from "./sidebar.js";
import {
  $,
  ACTIVE_SET,
  STATUS_MAP,
  activeStatusLabel,
  api,
  badgeHtml,
  esc,
  fmtNum,
  fmtPct,
  fmtTime,
  getToken,
  isLandscape,
  isMobileView,
  isTocOpen,
  liveElapsedSec,
  safeHttpUrl,
  setToken,
  shortContentStyle,
  sourceBadgeHtml,
  state,
  toast,
} from "./state.js";

function renderPaseoProfileBadge() {
  const pills = [$("paseoProfilePill"), $("homePaseoProfilePill")].filter(Boolean);
  if (!pills.length) return;
  const p = state.config?.paseo_profile;
  for (const pill of pills) {
    if (!p) {
      pill.textContent = "Paseo";
      continue;
    }
    const name = p.name || "Media Insight";
    pill.textContent = `Paseo · ${name}`;
    const detail = [p.provider, p.model, p.thinking].filter(Boolean).join(" / ");
    pill.title = p.available === false
      ? `Paseo Profile 异常：${p.error || "未找到"}`
      : `Paseo Profile: ${name}${detail ? ` (${detail})` : ""}`;
  }
}

function renderFacetSelects() {
  const styleEl = $("styleFilter");
  if (!styleEl) return;
  const styles = state.facets?.styles || [];
  const opts = ['<option value="">全部分类</option>'];
  for (const s of styles) {
    opts.push(`<option value="${esc(s.name)}" title="${esc(s.name)}">${esc(shortContentStyle(s.name))} (${s.count})</option>`);
  }
  if (state.styleFilter && !styles.some((s) => s.name === state.styleFilter)) {
    opts.push(`<option value="${esc(state.styleFilter)}">${esc(state.styleFilter)}</option>`);
  }
  styleEl.innerHTML = opts.join("");
  styleEl.value = state.styleFilter || "";
}

function renderFilterSummary() {
  const box = $("filterSummary");
  const txt = $("filterSummaryText");
  if (!box || !txt) return;
  const activeParts = [];
  if (state.styleFilter) activeParts.push(`分类: ${state.styleFilter}`);
  if (state.authorFilter) activeParts.push(`UP: ${state.authorFilter}`);
  if (state.minScore) activeParts.push(`≥ ${state.minScore} 分`);
  if (state.sort && state.sort !== "newest") {
    activeParts.push(state.sort === "score_desc" ? "高分优先" : "最早优先");
  }
  const hasFilter = Boolean(state.query || activeParts.length);
  if (!hasFilter) {
    box.style.display = "none";
    return;
  }
  const summary = activeParts.length
    ? `${activeParts.join(" · ")} · 共 ${state.totalTasks} 条`
    : `匹配 ${state.totalTasks} 条`;
  txt.textContent = summary;
  txt.title = summary;
  box.style.display = "flex";
}

function syncWatchLaterUi() {
  const btn = $("btnWatchLater");
  const badge = $("wlCountBadge");
  const loggedIn = Boolean(state.biliAuth?.logged_in || state.watchLaterCount !== null);
  if (btn) {
    btn.style.display = loggedIn ? "inline-flex" : "none";
  }
  if (badge) {
    if (state.watchLaterCount !== null && state.watchLaterCount >= 0) {
      badge.textContent = String(state.watchLaterCount);
      badge.style.display = "inline-block";
    } else {
      badge.style.display = "none";
    }
  }
  renderHomeWatchLaterStrip();
}

async function refreshWatchLaterIds(forceRefresh = false) {
  try {
    const data = await api(`/api/bilibili/watch-later/ids?refresh=${forceRefresh ? "true" : "false"}`);
    if (!data || !data.logged_in) {
      state.watchLaterBvids = new Set();
      state.watchLaterAidMap = new Map();
      state.watchLaterCount = null;
      state.watchLaterSummarizedCount = 0;
      state.watchLaterPreview = [];
      syncWatchLaterUi();
      return;
    }
    state.watchLaterBvids = new Set(data.bvids || []);
    state.watchLaterAidMap = new Map(Object.entries(data.bvid_to_aid || {}));
    state.watchLaterCount = typeof data.count === "number" ? data.count : state.watchLaterBvids.size;
    state.watchLaterSummarizedCount = typeof data.summarized_count === "number" ? data.summarized_count : 0;
    state.watchLaterPreview = Array.isArray(data.preview) ? data.preview : [];
    syncWatchLaterUi();
  } catch (e) {
    if (!e.isAbort && !e.isAuth && !e.isNetwork) {
      // Non-fatal
    }
  }
}

async function refreshFacets() {
  try {
    const archived = state.statusFilter === "ARCHIVED" ? "true" : "false";
    const data = await api(`/api/tasks/facets?archived=${archived}`);
    state.facets = data || {
      styles: [],
      authors: [],
      total: 0,
      scored_count: 0,
      succeeded_count: 0,
      high_score_count: 0,
      active_count: 0,
      failed_count: 0,
    };
    renderFacetSelects();
    renderHomeHeroStats();
    syncHomeControls();
  } catch (e) {
    if (!e.isAbort && !e.isAuth && !e.isNetwork) {
      // Non-fatal; keep existing facet options
    }
  }
}

function syncSidebarFilterControls() {
  const searchEl = $("searchInput");
  if (searchEl && searchEl.value !== state.query) searchEl.value = state.query || "";
  const styleEl = $("styleFilter");
  if (styleEl) styleEl.value = state.styleFilter || "";
  const scoreEl = $("scoreFilter");
  if (scoreEl) scoreEl.value = state.minScore || "";
  const sortEl = $("sortSelect");
  if (sortEl) sortEl.value = state.sort || "newest";
  const filters = $("statusFilters");
  if (filters) {
    filters.querySelectorAll(".chip").forEach((ch) => {
      ch.classList.toggle("active", (ch.dataset.status || "") === (state.statusFilter || ""));
    });
  }
}

function applyQuickFilter({ style, author } = {}) {
  if (style !== undefined) {
    state.styleFilter = state.styleFilter === style ? "" : style;
  }
  if (author !== undefined) {
    state.authorFilter = state.authorFilter === author ? "" : author;
  }
  syncSidebarFilterControls();
  if (isMobileView()) goHome(true);
  else if (state.selectedId && !isSidebarPinned()) setSidebarPinned(true, false);
  refreshAll();
  const label = style
    ? state.styleFilter ? `已筛选分类：${state.styleFilter}` : "已取消分类筛选"
    : author
      ? state.authorFilter ? `已筛选 UP 主：${state.authorFilter}` : "已取消 UP 主筛选"
      : "";
  if (label) toast(label);
}

function resetFilters() {
  state.query = "";
  state.statusFilter = "";
  state.readStateFilter = "";
  state.styleFilter = "";
  state.authorFilter = "";
  state.minScore = "";
  state.sort = "newest";
  syncSidebarFilterControls();
  syncHomeControls();
  refreshAll();
}

const readTracker = {
  taskId: null,
  lastSentProgress: 0,
  manualOverride: false,
  saveTimer: null,
  shortReadTimer: null,
  resumedTaskId: null,
  pendingPayload: null,
};

function clearReadTimers() {
  clearTimeout(readTracker.saveTimer);
  readTracker.saveTimer = null;
  clearTimeout(readTracker.shortReadTimer);
  readTracker.shortReadTimer = null;
}

function applyLocalTaskReadUpdate(updatedTask) {
  if (!updatedTask || !updatedTask.task_id) return;
  const tid = updatedTask.task_id;
  let wasUnread = false;
  const idx = state.tasks.findIndex((t) => t.task_id === tid);
  if (idx >= 0) {
    wasUnread = state.tasks[idx].status === "SUCCEEDED" && !state.tasks[idx].is_read;
    state.tasks[idx] = {
      ...state.tasks[idx],
      is_read: Boolean(updatedTask.is_read),
      read_progress: Number(updatedTask.read_progress || 0),
      last_read_at: updatedTask.last_read_at || state.tasks[idx].last_read_at,
    };
  }
  if (state.selectedTaskObj && state.selectedTaskObj.task_id === tid) {
    wasUnread = wasUnread || (state.selectedTaskObj.status === "SUCCEEDED" && !state.selectedTaskObj.is_read);
    state.selectedTaskObj = {
      ...state.selectedTaskObj,
      is_read: Boolean(updatedTask.is_read),
      read_progress: Number(updatedTask.read_progress || 0),
      last_read_at: updatedTask.last_read_at || state.selectedTaskObj.last_read_at,
    };
  }
  const nowRead = Boolean(updatedTask.is_read);
  if (state.facets && typeof state.facets.unread_count === "number") {
    if (wasUnread && nowRead) state.facets.unread_count = Math.max(0, state.facets.unread_count - 1);
    else if (!wasUnread && !nowRead && updatedTask.status === "SUCCEEDED") state.facets.unread_count += 1;
  }
  renderList();
  renderHomeGrid();
}

async function persistReadState(taskId, payload, { keepalive = false, quiet = true } = {}) {
  if (!taskId) return null;
  readTracker.pendingPayload = null;
  try {
    const res = await api(`/api/tasks/${encodeURIComponent(taskId)}/read`, {
      method: "POST",
      body: JSON.stringify(payload),
      keepalive,
    });
    if (res && res.task) {
      if (readTracker.taskId === taskId) {
        readTracker.lastSentProgress = Number(res.task.read_progress || 0);
      }
      applyLocalTaskReadUpdate(res.task);
      return res.task;
    }
  } catch (e) {
    if (!quiet && !e.isAbort) toast(e.message || "更新已读状态失败");
  }
  return null;
}

function measureReaderProgress() {
  const mob = isMobileView();
  const bodyEl = $("detailBody");
  const y = mob ? window.scrollY : bodyEl ? bodyEl.scrollTop : 0;
  const maxScroll = mob
    ? Math.max(0, document.documentElement.scrollHeight - window.innerHeight)
    : bodyEl
      ? Math.max(0, bodyEl.scrollHeight - bodyEl.clientHeight)
      : 0;
  if (maxScroll <= 60) return { pct: 100, maxScroll };
  const pct = Math.max(0, Math.min(100, Math.round((y / maxScroll) * 1000) / 10));
  return { pct, maxScroll };
}

function flushReadProgress(keepalive = false) {
  clearReadTimers();
  if (!readTracker.taskId || !readTracker.pendingPayload || readTracker.manualOverride) return;
  const tid = readTracker.taskId;
  const payload = readTracker.pendingPayload;
  readTracker.pendingPayload = null;
  persistReadState(tid, payload, { keepalive, quiet: true });
}

function handleReaderScrollProgress() {
  const task = getCurrentTaskObj();
  if (!task || task.status !== "SUCCEEDED" || !task.summary_path || state.detailTab !== "report") return;
  if (readTracker.taskId !== task.task_id) return;
  if (readTracker.manualOverride) return;

  const { pct, maxScroll } = measureReaderProgress();
  if (maxScroll <= 60) return; // Handled by shortReadTimer
  if (pct < 15) return; // Ignore shallow accidental clicks

  if (pct >= 85 && !task.is_read) {
    clearTimeout(readTracker.saveTimer);
    readTracker.saveTimer = null;
    readTracker.pendingPayload = null;
    persistReadState(task.task_id, { is_read: true, read_progress: 100 }, { quiet: true });
    return;
  }

  if (task.is_read) return;
  if (Math.abs(pct - readTracker.lastSentProgress) < 4) return;
  readTracker.pendingPayload = { read_progress: pct };
  clearTimeout(readTracker.saveTimer);
  readTracker.saveTimer = setTimeout(() => {
    if (readTracker.taskId === task.task_id && readTracker.pendingPayload && !readTracker.manualOverride) {
      persistReadState(task.task_id, readTracker.pendingPayload, { quiet: true });
    }
  }, 1100);
}

function setupReadTrackingForTask(task) {
  clearReadTimers();
  if (!task || task.status !== "SUCCEEDED" || !task.summary_path || state.detailTab !== "report") {
    return;
  }
  if (readTracker.taskId !== task.task_id) {
    readTracker.taskId = task.task_id;
    readTracker.lastSentProgress = Number(task.read_progress || 0);
    readTracker.manualOverride = false;
    readTracker.pendingPayload = null;
  }

  // Resume scroll position once per visit when in-progress
  if (
    readTracker.resumedTaskId !== task.task_id &&
    !task.is_read &&
    Number(task.read_progress || 0) >= 15 &&
    Number(task.read_progress || 0) < 90
  ) {
    readTracker.resumedTaskId = task.task_id;
    const { maxScroll } = measureReaderProgress();
    if (maxScroll > 120) {
      const targetY = Math.round((Number(task.read_progress) / 100) * maxScroll);
      if (isMobileView()) window.scrollTo({ top: targetY, behavior: "auto" });
      else if ($("detailBody")) $("detailBody").scrollTop = targetY;
      toast(`已续接上次阅读位置 (${Math.round(task.read_progress)}%)`);
    }
  } else if (readTracker.resumedTaskId !== task.task_id) {
    readTracker.resumedTaskId = task.task_id;
  }

  // Short report auto-read after 4s if it fits without scrolling
  if (!task.is_read && !readTracker.manualOverride) {
    const { maxScroll } = measureReaderProgress();
    if (maxScroll <= 60) {
      readTracker.shortReadTimer = setTimeout(() => {
        const cur = getCurrentTaskObj();
        if (
          cur &&
          cur.task_id === task.task_id &&
          !cur.is_read &&
          !readTracker.manualOverride &&
          !document.hidden &&
          state.detailTab === "report"
        ) {
          persistReadState(task.task_id, { is_read: true, read_progress: 100 }, { quiet: true });
        }
      }, 4000);
    }
  }
}

function renderInsightOverview(insight) {
  if (!insight) return "";
  const sc = insight.value_score;
  const hasScore = sc !== null && sc !== undefined && sc !== "";
  const scCls = sc >= 8 ? "high" : sc <= 5 ? "low" : "";
  const hasBadges = Boolean(insight.content_style || hasScore || insight.watch_recommendation);
  if (!hasBadges && !insight.value_verdict) return "";
  return `
    <section class="intel-card">
      ${hasBadges ? `
        <div class="intel-head">
          ${insight.content_style ? `<span class="badge st-run filter-link" data-filter-style="${esc(insight.content_style)}" title="点击按此分类筛选列表">${esc(insight.content_style)}</span>` : ""}
          ${hasScore ? `<span class="score-pill ${scCls}">AI 价值 ${esc(sc)}/10</span>` : ""}
          ${insight.watch_recommendation ? `<span class="badge st-ok">${esc(insight.watch_recommendation)}</span>` : ""}
        </div>` : ""}
      ${insight.value_verdict ? `<div class="intel-verdict">${esc(insight.value_verdict)}</div>` : ""}
    </section>`;
}

function renderContextTab(context, task, ocrNotes) {
  if (!context && !ocrNotes) {
    return '<div class="empty">该历史任务尚未采集数据与热评上下文，点击上方「重跑」即可补全。</div>';
  }
  const item = context?.item || {};
  const creator = context?.creator || {};
  const comm = context?.community || {};
  const metrics = comm.metrics || {};
  const works = creator.recent_works || [];
  const links = item.extracted_links || [];
  const pinned = comm.pinned_comments || [];
  const hot = comm.top_comments || [];
  const tagsHtml = (item.tags || []).map((t) => `<span class="tag-pill">#${esc(t)}</span>`).join("");
  const desc = String(item.description || "").trim();
  const showDesc = Boolean(desc && desc !== "-");
  const srcBadge = sourceBadgeHtml(task?.transcript_source, task?.transcript_source_label);

  const statsHtml = (comm.views != null || item.series_title || tagsHtml || showDesc || srcBadge) ? `
    <div class="ctx-section">
      <h3><span>作品数据与简介</span><span style="display:flex;align-items:center;gap:6px;">${srcBadge}${item.published_at ? `<span style="font-size:11.5px;font-weight:400;color:var(--muted);">发布于 ${esc(fmtTime(item.published_at))}</span>` : ""}</span></h3>
      ${comm.views != null ? `
        <div class="stat-row">
          <span>播放 <b>${esc(fmtNum(comm.views))}</b></span>
          <span>点赞 <b>${esc(fmtNum(comm.likes))}</b></span>
          <span>投币 <b>${esc(fmtNum(comm.coins))}</b></span>
          <span>收藏 <b>${esc(fmtNum(comm.favorites))}</b></span>
          <span>转发 <b>${esc(fmtNum(comm.shares))}</b></span>
          ${comm.danmaku != null ? `<span>弹幕 <b>${esc(fmtNum(comm.danmaku))}</b></span>` : ""}
          ${comm.comments_count != null ? `<span>评论 <b>${esc(fmtNum(comm.comments_count))}</b></span>` : ""}
        </div>
        <div class="stat-row" style="margin-top:6px;color:var(--muted);">
          <span>点赞率 <b>${esc(fmtPct(metrics.like_rate))}</b></span>
          <span>收藏率 <b>${esc(fmtPct(metrics.favorite_rate))}</b></span>
          <span>投币/点赞 <b>${esc(fmtPct(metrics.coin_to_like_ratio))}</b></span>
        </div>` : ""}
      ${item.series_title ? `<div style="margin-top:8px;font-size:12.5px;color:#cbd5e1;">合集：<b>${esc(item.series_title)}</b>${item.series_episode_count ? `（共 ${esc(item.series_episode_count)} 期）` : ""}</div>` : ""}
      ${tagsHtml ? `<div style="margin-top:8px;">${tagsHtml}</div>` : ""}
      ${showDesc ? `<div class="ctx-desc">${esc(desc)}</div>` : ""}
    </div>` : "";

  const worksHtml = works.length ? `
    <div class="ctx-sub-label">近期投稿轨迹 (${works.length})</div>
    ${works.map((w) => `
      <div class="work-item">
        <div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline;">
          <a href="https://www.bilibili.com/video/${encodeURIComponent(w.bvid || "")}" target="_blank" rel="noopener noreferrer">
            ${w.is_current ? '<span class="badge st-run" style="margin-right:6px;">本期</span>' : ""}${esc(w.title || w.bvid)}
          </a>
          <span style="font-size:11.5px;color:var(--muted);white-space:nowrap;">${w.views != null ? `${esc(fmtNum(w.views))} 播放` : ""}</span>
        </div>
        <div style="font-size:11.5px;color:var(--muted);margin-top:3px;">${esc((w.published_at || "").slice(0, 10))}${w.series ? ` · ${esc(w.series)}` : ""}</div>
      </div>`).join("")}` : "";

  const safeCreatorUrl = safeHttpUrl(creator.profile_url);
  const creatorHtml = (creator.name || works.length) ? `
    <div class="ctx-section">
      <h3>UP 主档案与近期投稿</h3>
      <div class="stat-row" style="margin-bottom:8px;">
        <span>${safeCreatorUrl ? `<a href="${esc(safeCreatorUrl)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent);text-decoration:none;font-weight:600;">${esc(creator.name || "")} ↗</a>` : `<b>${esc(creator.name || "")}</b>`}</span>
        ${creator.verified_info ? `<span class="badge st-pink">${esc(creator.verified_info)}</span>` : ""}
        ${creator.followers != null ? `<span>粉丝 <b>${esc(fmtNum(creator.followers))}</b></span>` : ""}
        ${creator.total_works != null ? `<span>投稿 <b>${esc(fmtNum(creator.total_works))}</b></span>` : ""}
        ${creator.total_likes != null ? `<span>获赞 <b>${esc(fmtNum(creator.total_likes))}</b></span>` : ""}
        ${creator.level ? `<span>Lv<b>${esc(creator.level)}</b></span>` : ""}
      </div>
      ${creator.bio ? `<div style="font-size:12.5px;color:#cbd5e1;white-space:pre-wrap;">${esc(creator.bio)}</div>` : '<div style="font-size:12px;color:var(--muted);">暂无个人签名</div>'}
      ${worksHtml}
    </div>` : "";

  const LINK_KIND_LABELS = {
    commercial_or_affiliate: "商业/推广",
    code_or_project: "代码/项目",
    social_or_doc: "资料/主页",
    external: "外链",
  };
  const linksHtml = links.length ? `
    <div class="ctx-section">
      <h3>提取外链与商业信号 (${links.length})</h3>
      ${links.map((l) => {
        const safeUrl = safeHttpUrl(l.url);
        const kindLbl = LINK_KIND_LABELS[l.kind] || l.kind || "外链";
        return `
        <div class="work-item" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span class="badge ${l.kind === "commercial_or_affiliate" ? "st-warn" : l.kind === "code_or_project" ? "st-ok" : "st-muted"}">${esc(kindLbl)}</span>
          ${safeUrl
            ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" style="word-break:break-all;font-size:12.5px;">${esc(l.url)}</a>`
            : `<span style="word-break:break-all;font-size:12.5px;color:var(--muted);">${esc(l.url || "")}</span>`}
        </div>`;
      }).join("")}
    </div>` : "";

  const renderCmt = (c, isPinned) => `
    <div class="cmt-item">
      <div class="cmt-meta">
        ${isPinned ? '<span class="badge st-warn">置顶</span>' : ""}
        ${c.is_up ? '<span class="badge st-pink">UP主</span>' : ""}
        <b style="color:#e2e8f0;">${esc(c.author || "用户")}</b>
        <span>👍 ${esc(fmtNum(c.likes))}</span>
        ${c.replies_count ? `<span>💬 ${esc(c.replies_count)}</span>` : ""}
        <span style="margin-left:auto;">${esc((c.created_at || "").slice(0, 10))}</span>
      </div>
      <div class="cmt-body">${esc(c.content || "")}</div>
    </div>`;

  const commentsHtml = (pinned.length || hot.length) ? `
    <div class="ctx-section">
      <h3><span>评论区原声（置顶 ${pinned.length} / 热评 ${hot.length}）</span>${comm.comments_count != null ? `<span style="font-size:11.5px;font-weight:400;color:var(--muted);">共 ${esc(fmtNum(comm.comments_count))} 条</span>` : ""}</h3>
      ${pinned.map((c) => renderCmt(c, true)).join("")}
      ${hot.map((c) => renderCmt(c, false)).join("")}
    </div>` : "";

  const ocrHtml = ocrNotes ? `
    <div class="ctx-section">
      <h3>画面 OCR 增量提取</h3>
      <details class="ocr-details">
        <summary>展开查看 macOS Vision 提取的硬字幕校对与画面文字</summary>
        <pre class="ocr-pre">${esc(ocrNotes)}</pre>
      </details>
    </div>` : "";

  return `${statsHtml}${creatorHtml}${linksHtml}${commentsHtml}${ocrHtml}`;
}

function parseTaskHash() {
  const raw = (window.location.hash || "").trim();
  const m = raw.match(/^#task\/([^&#/?]+)/);
  if (!m) return null;
  try {
    return decodeURIComponent(m[1]).trim() || null;
  } catch {
    return m[1].trim() || null;
  }
}

function setTaskHash(taskId, replace = false) {
  const base = window.location.pathname + window.location.search;
  const target = taskId ? `${base}#task/${encodeURIComponent(taskId)}` : base;
  const current = window.location.pathname + window.location.search + window.location.hash;
  if (current === target) return;
  if (replace) history.replaceState(null, "", target);
  else history.pushState(null, "", target);
}

function getCurrentTaskObj() {
  if (!state.selectedId) return null;
  return state.tasks.find((t) => t.task_id === state.selectedId) || state.selectedTaskObj || null;
}

function setViewingDetail(on) {
  const layout = $("layout");
  const homePane = $("homePane");
  if (on) {
    exitHomeBatchMode();
    if (layout && !layout.classList.contains("mode-detail")) {
      state.homeScrollY = isMobileView() ? window.scrollY : homePane ? homePane.scrollTop : 0;
    }
    if (layout) {
      layout.classList.remove("mode-home");
      layout.classList.add("mode-detail", "viewing-detail");
    }
    document.body.classList.add("viewing-detail");
    if (isMobileView()) window.scrollTo(0, 0);
  } else {
    closeFloatingPlayer();
    closeTaskChat();
    closeSidebarPeek();
    document.body.classList.remove("toc-drawer-open", "viewing-detail");
    if (layout) {
      layout.classList.remove("mode-detail", "viewing-detail");
      layout.classList.add("mode-home");
    }
    if (isMobileView()) {
      window.scrollTo(0, state.homeScrollY || 0);
    } else if (homePane) {
      homePane.scrollTop = state.homeScrollY || 0;
    }
  }
}

function goHome(pushHistory = true) {
  flushReadProgress(true);
  readTracker.taskId = null;
  readTracker.resumedTaskId = null;
  readTracker.manualOverride = false;
  if (state.selectAbort) state.selectAbort.abort();
  state.selectedId = null;
  state.selectedTaskObj = null;
  state.selectedResult = null;
  state.selectedEvents = [];
  state.showToc = false;
  syncTocUi();
  setActiveTocUpdater(null);
  syncFloatingPlayer(null);
  setViewingDetail(false);
  document.title = "Media Insight";
  if (pushHistory) setTaskHash(null, false);
  renderList();
  renderHomeGrid(true);
}

function patchListElapsed() {
  const box = $("taskList");
  if (!box) return;
  for (const t of state.tasks) {
    const el = box.querySelector(`[data-elapsed-id="${CSS.escape(t.task_id)}"]`);
    const sec = liveElapsedSec(t);
    if (el) el.textContent = sec > 0 ? `${sec}s` : "";
  }
}

function renderList() {
  const box = $("taskList");
  const listKey =
    state.selectedId +
    "|" +
    state.tasks
      .map(
        (t) =>
          `${t.task_id}:${t.status}:${t.archived ? 1 : 0}:${t.is_read ? 1 : 0}:${Math.round(t.read_progress || 0)}:${t.title || ""}:${t.progress_detail || ""}:${t.elapsed_seconds ? 1 : 0}:${t.insight_summary?.value_score ?? ""}:${t.insight_summary?.content_style || ""}:${t.transcript_source || ""}`
      )
      .join(",");
  if (listKey === state.lastListKey) {
    patchListElapsed();
    return;
  }
  state.lastListKey = listKey;
  const prevScroll = box.scrollTop;
  if (!state.tasks.length) {
    box.innerHTML = '<div class="empty">暂无匹配任务</div>';
    return;
  }
  box.innerHTML = state.tasks
    .map((t) => {
      const ins = t.insight_summary;
      const shortStyle = ins?.content_style ? shortContentStyle(ins.content_style) : "";
      const hasScore = ins && ins.value_score !== null && ins.value_score !== undefined && ins.value_score !== "";
      const insBadges = ins
        ? `
          ${hasScore ? `<span class="badge st-run">★ ${esc(ins.value_score)}/10</span>` : ""}
          ${shortStyle ? `<span class="badge st-style" title="${esc(ins.content_style)}">${esc(shortStyle)}</span>` : ""}
        `
        : "";
      const isRunning = ACTIVE_SET.has(t.status);
      const srcBadge = isRunning ? "" : sourceBadgeHtml(t.transcript_source, t.transcript_source_label);
      const metaLeft = t.author ? `<span>${esc(t.author)}</span>` : "";
      const elapsedSec = liveElapsedSec(t);
      const elapsedRight = elapsedSec > 0
        ? `<span data-elapsed-id="${esc(t.task_id)}" style="margin-left:auto;">${elapsedSec}s</span>`
        : "";
      const subMetaRow =
        metaLeft || elapsedRight ? `<div class="task-meta" style="margin-top:5px;">${metaLeft}${elapsedRight}</div>` : "";
      const statusLabel = activeStatusLabel(t);
      const bottomLeft = ACTIVE_SET.has(t.status) ? statusLabel : t.progress_detail || statusLabel;
      const statusBadge = t.status === "SUCCEEDED" ? "" : badgeHtml(t.status);
      const badgeRowContent = `${statusBadge}${srcBadge}${insBadges}`.trim();
      const badgeRow = badgeRowContent ? `<div class="task-meta">${badgeRowContent}</div>` : "";
      const isUnread = t.status === "SUCCEEDED" && !t.is_read;
      return `
        <div class="task-card ${t.task_id === state.selectedId ? "selected" : ""} ${t.status === "SUCCEEDED" && t.is_read ? "is-read" : ""}" data-id="${esc(t.task_id)}">
          <div class="task-title">${isUnread ? '<span class="unread-dot" title="未读"></span>' : ""}${esc(t.title || t.bvid || t.source)}</div>
          ${badgeRow}
          ${subMetaRow}
          <div class="task-meta" style="margin-top:4px;">
            <span>${esc(bottomLeft)}</span>
            <span style="margin-left:auto;">${esc(fmtTime(t.created_at))}</span>
          </div>
        </div>`;
    })
    .join("");
  box.scrollTop = prevScroll;
  box.querySelectorAll(".task-card").forEach((el) => {
    el.onclick = () => selectTask(el.dataset.id, true);
  });
}

function patchActiveDetailInPlace(task) {
  const elapsedEl = $("activeElapsedLabel");
  if (elapsedEl) {
    const stLabel = activeStatusLabel(task);
    const elapsedSec = liveElapsedSec(task);
    elapsedEl.textContent = `${stLabel}${elapsedSec > 0 ? `（累计耗时 ${elapsedSec}s）` : ""}`;
  }
  const evBox = $("activeEventsBox");
  if (evBox && state.selectedEvents.length) {
    const evSig = `${state.selectedEvents.length}:${state.selectedEvents[state.selectedEvents.length - 1]?.ts || ""}`;
    if (evBox.dataset.evSig !== evSig) {
      const nearBottom = evBox.scrollHeight - evBox.scrollTop - evBox.clientHeight < 48;
      evBox.dataset.evSig = evSig;
      evBox.innerHTML = state.selectedEvents
        .map(
          (e) =>
            `<div class="ev-line">[${esc((e.ts || "").slice(11, 19))}] ${esc(e.stage || "")} · ${esc(e.detail || e.event_type || "")}</div>`
        )
        .join("");
      if (nearBottom) evBox.scrollTop = evBox.scrollHeight;
    }
  }
}

function renderDetail(force = false) {
  const pane = $("readerPane");
  const task = getCurrentTaskObj();
  if (!task) {
    state.lastDetailKey = "";
    state.lastRenderedId = null;
    setActiveTocUpdater(null);
    syncFloatingPlayer(null);
    pane.innerHTML = '<div class="empty">在左侧提交视频或选择任意历史任务查看总结</div>';
    return;
  }
  document.title = `${task.title || task.bvid || "研报"} · Media Insight`;
  const isActive = ACTIVE_SET.has(task.status);
  const hasResult = Boolean(state.selectedResult && state.selectedResult.task.task_id === task.task_id);
  if (state.lastRenderedId !== task.task_id) state.detailTab = "report";
  const hasActiveEvents = isActive && !hasResult && state.selectedEvents.length > 0;
  const detailKey = [
    task.task_id,
    task.status,
    task.archived ? "a1" : "a0",
    task.title || "",
    task.summary_path || "",
    task.transcript_source || "",
    hasResult ? "1" : "0",
    state.detailTab,
    isActive ? (hasActiveEvents ? "ev1" : "ev0") : task.error_message || "",
  ].join("|");
  if (!force && detailKey === state.lastDetailKey) {
    if (isActive && !hasResult) patchActiveDetailInPlace(task);
    return;
  }

  const prevBody = pane.querySelector(".detail-body");
  const sameTask = state.lastRenderedId === task.task_id;
  const savedScroll = sameTask ? (isMobileView() ? window.scrollY : prevBody ? prevBody.scrollTop : 0) : 0;
  state.lastDetailKey = detailKey;
  state.lastRenderedId = task.task_id;

  const safeCanonicalUrl = safeHttpUrl(task.canonical_url);
  const videoLink = safeCanonicalUrl
    ? `<a href="${esc(safeCanonicalUrl)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent);font-size:12px;">打开原视频 ↗</a>`
    : "";
  let bodyHtml = "";
  let toc = [];
  let tabsHtml = "";
  if (hasResult) {
    const resInsight = state.selectedResult.insight || null;
    const resContext = state.selectedResult.context || null;
    const resOcrNotes = state.selectedResult.ocr_notes || null;
    const resTask = state.selectedResult.task || task;
    if (resInsight || resContext || resOcrNotes) {
      tabsHtml = `
        <div class="detail-tabs">
          <button class="detail-tab ${state.detailTab === "report" ? "active" : ""}" data-tab="report">深度研报</button>
          <button class="detail-tab ${state.detailTab === "context" ? "active" : ""}" data-tab="context">数据与热评</button>
        </div>`;
    }
    if (state.detailTab === "context" && (resInsight || resContext || resOcrNotes)) {
      bodyHtml = renderContextTab(resContext, resTask, resOcrNotes);
      toc = [];
    } else {
      const parsed = renderMarkdown(state.selectedResult.body_markdown, { skipTitle: task.title || "" });
      const intelHtml = renderInsightOverview(resInsight);
      bodyHtml = `${intelHtml}<article class="md">${parsed.html}</article>`;
      toc = parsed.toc;
    }
  } else if (isActive) {
    const stLabel = activeStatusLabel(task);
    const elapsedSec = liveElapsedSec(task);
    bodyHtml = `<div class="empty" style="padding:20px 16px 8px;">${badgeHtml(task.status)}<p id="activeElapsedLabel" style="margin:10px 0 0;">${esc(stLabel)}${elapsedSec > 0 ? `（累计耗时 ${elapsedSec}s）` : ""}</p></div>`;
  } else if (task.error_message) {
    bodyHtml = `<div class="empty">${badgeHtml(task.status)}<p style="color:#fca5a5;margin-top:10px;">${esc(task.error_code || "ERROR")}: ${esc(task.error_message)}</p></div>`;
  } else {
    bodyHtml = '<div class="empty">正在加载总结内容...</div>';
  }

  const tocOpen = isTocOpen();
  const hasTocCls = toc.length ? "has-toc" : "no-toc";
  const tocPanelHtml = toc.length
    ? `
      <nav class="toc-panel" id="tocPanel">
        ${toc.map((h, idx) => `<a class="toc-item lvl-${h.level} ${idx === 0 ? "active" : ""}" data-target="${h.id}" title="${esc(h.text)}">${esc(h.text)}</a>`).join("")}
      </nav>`
    : "";
  const drawerHdrHtml = `<div class="drawer-hdr"><span>目录 (${toc.length})</span><button class="sm" id="btnCloseDrawer">✕</button></div>`;
  const tocRailHtml = `
    <aside class="reader-toc-rail ${tocOpen || isLandscape() ? "" : "hidden"} ${toc.length ? "" : "empty-toc"}" id="readerTocRail">
      ${drawerHdrHtml}
      <div class="toc-landscape-wrap">
        <div class="toc-rail-hdr">
          <button type="button" class="toc-toggle-btn" id="btnTocCollapse" title="收起目录" aria-label="收起目录">
            <svg width="15" height="15" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="11 5 6 10 11 15"/><polyline points="16 5 11 10 16 15"/></svg>
          </button>
          <span class="toc-title">目录 (${toc.length})</span>
        </div>
        ${tocPanelHtml}
      </div>
      <button type="button" class="toc-expand-stub" id="btnTocExpand" title="展开目录" aria-label="展开目录">
        <svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <line x1="3" y1="5" x2="12" y2="5"/><line x1="3" y1="10" x2="10" y2="10"/><line x1="3" y1="15" x2="12" y2="15"/>
          <polyline points="13.5 7 16.8 10 13.5 13"/>
        </svg>
      </button>
    </aside>`;
  const evSig = state.selectedEvents.length
    ? `${state.selectedEvents.length}:${state.selectedEvents[state.selectedEvents.length - 1]?.ts || ""}`
    : "";
  const evHtml = hasActiveEvents
    ? `<div class="events-box" id="activeEventsBox" data-ev-sig="${esc(evSig)}">${state.selectedEvents.map((e) => `<div class="ev-line">[${esc((e.ts || "").slice(11, 19))}] ${esc(e.stage || "")} · ${esc(e.detail || e.event_type || "")}</div>`).join("")}</div>`
    : "";
  const tocFabHtml = toc.length
    ? `
      <button class="fab-btn fab-toc" id="tocFab" aria-label="打开目录" title="目录">
        <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
          <circle cx="4" cy="6" r="1.2" fill="currentColor" stroke="none"/><line x1="9" y1="6" x2="20" y2="6"/>
          <circle cx="4" cy="12" r="1.2" fill="currentColor" stroke="none"/><line x1="9" y1="12" x2="20" y2="12"/>
          <circle cx="4" cy="18" r="1.2" fill="currentColor" stroke="none"/><line x1="9" y1="18" x2="16" y2="18"/>
        </svg>
      </button>`
    : "";
  const fabHtml = `
    <div class="fab-stack ${tocOpen && !isLandscape() ? "hidden" : ""}" id="fabStack">
      ${tocFabHtml}
      <button class="fab-btn" id="backFab" aria-label="返回列表" title="返回列表">
        <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/>
        </svg>
      </button>
    </div>`;

  pane.innerHTML = `
    <div class="detail-hdr ${hasTocCls}">
      <div class="detail-hdr-inner">
        <div class="detail-top">
          <h2 class="detail-title">${esc(task.title || task.bvid || task.source)}</h2>
          <div class="task-meta" style="margin-top:6px;">
            ${badgeHtml(task.status)}
            ${isActive ? "" : sourceBadgeHtml(task.transcript_source, task.transcript_source_label)}
            ${task.author ? `<span class="filter-link" data-filter-author="${esc(task.author)}" title="点击筛选该 UP 主的全部记录">UP: ${esc(task.author)}</span>` : ""}
            ${task.duration_str ? `<span>时长 ${esc(task.duration_str)}</span>` : ""}
            ${task.model ? `<span>${esc(task.model)}</span>` : ""}${videoLink}
          </div>
        </div>
        <div class="detail-actions">
          ${hasResult ? '<button class="sm primary-outline" id="btnOpenChat" title="基于 Paseo 持久化会话继续追问这篇研报">✦ 追问</button>' : ""}
          <button class="sm" id="btnRerun">重跑</button>
          ${isActive && !hasResult ? "" : '<button class="sm" id="btnEvents">日志</button>'}
          ${isActive
            ? '<button class="sm danger" id="btnCancel">中止任务</button>'
            : task.archived
              ? '<button class="sm" id="btnUnarchive">取消归档</button><button class="sm danger" id="btnDelete">彻底删除</button>'
              : task.status === "SUCCEEDED"
                ? '<button class="sm" id="btnArchive">归档</button>'
                : '<button class="sm danger" id="btnDelete">删除</button>'}
        </div>
      </div>
    </div>
    <div class="detail-body" id="detailBody">
      <div class="toc-backdrop ${tocOpen && !isLandscape() ? "open" : ""}" id="tocBackdrop"></div>
      <div class="reader-wrap ${hasTocCls}" id="readerWrap">
        ${tocRailHtml}
        <div class="reader-main">${tabsHtml}${bodyHtml}${evHtml}</div>
      </div>
    </div>${fabHtml}`;

  const bodyEl = $("detailBody");
  const evBox = $("activeEventsBox");
  if (evBox) evBox.scrollTop = evBox.scrollHeight;
  if (savedScroll > 0) {
    if (isMobileView()) window.scrollTo(0, savedScroll);
    else if (bodyEl) bodyEl.scrollTop = savedScroll;
  }

  const on = (id, fn) => {
    const el = $(id);
    if (el) el.onclick = fn;
  };
  hydrateRichBlocks(pane).then(() => {
    runActiveTocUpdate();
    setupReadTrackingForTask(task);
  });
  syncChatButtonBadge(task.task_id);
  pane.querySelectorAll("[data-filter-style]").forEach((el) => {
    el.onclick = () => applyQuickFilter({ style: el.dataset.filterStyle || "" });
  });
  pane.querySelectorAll("[data-filter-author]").forEach((el) => {
    el.onclick = () => applyQuickFilter({ author: el.dataset.filterAuthor || "" });
  });
  pane.querySelectorAll(".detail-tab").forEach((btn) => {
    btn.onclick = () => {
      const next = btn.dataset.tab || "report";
      if (next !== state.detailTab) {
        state.detailTab = next;
        renderDetail(true);
      }
    };
  });
  syncFloatingPlayer(task);
  syncChatWithTask(task);

  if (task.bvid) {
    const mdEl = pane.querySelector(".md");
    if (mdEl) {
      mdEl.addEventListener("click", (ev) => {
        if (!isLandscape() || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
        const a = ev.target.closest("a[href]");
        if (!a) return;
        try {
          const u = new URL(a.href);
          const host = u.hostname.toLowerCase();
          const isBili = host === "bilibili.com" || host.endsWith(".bilibili.com");
          const tParam = u.searchParams.get("t");
          const pParam = u.searchParams.get("p");
          if (isBili && u.pathname.includes(task.bvid) && tParam !== null) {
            const sec = parseInt(tParam, 10);
            if (!Number.isNaN(sec)) {
              ev.preventDefault();
              openFloatingPlayer(task, sec, pParam);
            }
          }
        } catch {}
      });
    }
  }

  on("backFab", () => goHome(true));
  on("tocFab", () => { state.showToc = true; syncTocUi(); });
  on("tocBackdrop", () => { state.showToc = false; syncTocUi(); });
  on("btnCloseDrawer", () => { state.showToc = false; syncTocUi(); });
  on("btnTocCollapse", () => setTocCollapsed(true));
  on("btnTocExpand", () => setTocCollapsed(false));

  const tocRailEl = $("readerTocRail");
  if (tocRailEl) {
    let sx = 0;
    let sy = 0;
    tocRailEl.addEventListener("touchstart", (ev) => {
      if (isLandscape() || !ev.touches.length) return;
      sx = ev.touches[0].clientX;
      sy = ev.touches[0].clientY;
    }, { passive: true });
    tocRailEl.addEventListener("touchend", (ev) => {
      if (isLandscape() || !ev.changedTouches.length) return;
      const dx = ev.changedTouches[0].clientX - sx;
      const dy = Math.abs(ev.changedTouches[0].clientY - sy);
      if (dx > 56 && dx > dy * 1.3) {
        state.showToc = false;
        syncTocUi();
      }
    }, { passive: true });
  }
  syncTocUi();

  setActiveTocUpdater(null);
  if (toc.length && bodyEl) {
    const tocLinks = Array.from(pane.querySelectorAll(".toc-item"));
    const headings = toc.map((h) => document.getElementById(h.id)).filter(Boolean);
    tocLinks.forEach((a) => {
      a.onclick = () => {
        const target = document.getElementById(a.dataset.target);
        if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
        tocLinks.forEach((x) => x.classList.toggle("active", x === a));
        if (!isLandscape()) { state.showToc = false; syncTocUi(); }
      };
    });
    const updateActiveToc = () => {
      if (!headings.length) return;
      const mob = isMobileView();
      const atBottom = mob
        ? window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 24
        : bodyEl.scrollTop + bodyEl.clientHeight >= bodyEl.scrollHeight - 24;
      let activeId = atBottom ? headings[headings.length - 1].id : headings[0]?.id || "";
      if (!atBottom) {
        const top = mob ? 72 : bodyEl.getBoundingClientRect().top + 36;
        for (const h of headings) {
          if (h.getBoundingClientRect().top <= top) activeId = h.id;
          else break;
        }
      }
      tocLinks.forEach((x) => x.classList.toggle("active", x.dataset.target === activeId));
    };
    setActiveTocUpdater(updateActiveToc);
    updateActiveToc();
  }
  if (bodyEl) {
    bodyEl.addEventListener(
      "scroll",
      () => {
        scheduleScrollSync();
        handleReaderScrollProgress();
      },
      { passive: true }
    );
  }
  updateScrollTopBtn();

  const bindAction = (btnId, handler) => {
    const el = $(btnId);
    if (!el) return;
    el.onclick = async () => {
      if (el.disabled) return;
      el.disabled = true;
      try { await handler(); }
      catch (e) { if (!e.isAbort) toast(e.message || "操作失败"); }
      finally { if (el.isConnected) el.disabled = false; }
    };
  };

  on("btnOpenChat", () => openTaskChat(task));
  bindAction("btnRerun", async () => {
    const r = await api(`/api/tasks/${encodeURIComponent(task.task_id)}/rerun`, {
      method: "POST",
      body: JSON.stringify({
        prompt: state.config.default_prompt,
        reuse_transcript: true,
      }),
    });
    toast("重跑任务已入队");
    await refreshAll();
    selectTask(r.task.task_id, true);
  });
  on("btnEvents", async () => {
    state.showEvents = true;
    $("eventsModalMeta").innerHTML = badgeHtml(task.status);
    $("eventsModalBody").innerHTML = '<div class="empty" style="padding:24px 0;">加载中...</div>';
    $("eventsModal").classList.add("open");
    const ok = await fetchEvents(task.task_id);
    renderEventsModal(task, ok);
  });
  bindAction("btnCancel", async () => {
    await api(`/api/tasks/${encodeURIComponent(task.task_id)}/cancel`, { method: "POST" });
    toast("已发送中止请求");
    await refreshAll();
  });
  bindAction("btnArchive", async () => {
    await api(`/api/tasks/${encodeURIComponent(task.task_id)}/archive`, { method: "POST" });
    goHome(true);
    toast("已归档，可在「已归档」中找回");
    await refreshAll();
  });
  bindAction("btnUnarchive", async () => {
    await api(`/api/tasks/${encodeURIComponent(task.task_id)}/unarchive`, { method: "POST" });
    goHome(true);
    toast("已取消归档，恢复至主列表");
    await refreshAll();
  });
  bindAction("btnDelete", async () => {
    const msg =
      task.status === "SUCCEEDED"
        ? "将彻底删除该记录及本地笔记目录，无法恢复，确认？"
        : "确认删除这条任务记录？";
    if (!confirm(msg)) return;
    await api(`/api/tasks/${encodeURIComponent(task.task_id)}`, { method: "DELETE" });
    goHome(true);
    toast(task.status === "SUCCEEDED" ? "已彻底删除记录与本地笔记" : "已删除任务记录");
    await refreshAll();
  });
}

function renderEventsModal(task, loadedOk = true) {
  if (!state.showEvents) return;
  if (task) $("eventsModalMeta").innerHTML = badgeHtml(task.status);
  const box = $("eventsModalBody");
  if (!loadedOk) {
    box.innerHTML = '<div class="empty" style="padding:28px 0;color:#fca5a5;">日志加载失败，请稍后重试</div>';
    return;
  }
  if (!state.selectedEvents.length) {
    box.innerHTML = '<div class="empty" style="padding:28px 0;">暂无执行日志</div>';
    return;
  }
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.innerHTML = state.selectedEvents
    .map(
      (e) =>
        `<div class="ev-line">[${esc((e.ts || "").slice(11, 19))}] <strong>${esc(e.stage || "-")}</strong> · ${esc(e.detail || e.event_type || "")}</div>`
    )
    .join("");
  if (nearBottom) box.scrollTop = box.scrollHeight;
}

function closeEventsModal() {
  state.showEvents = false;
  $("eventsModal").classList.remove("open");
}

async function fetchEvents(id) {
  if (state.eventsAbort) state.eventsAbort.abort();
  const ac = new AbortController();
  state.eventsAbort = ac;
  const seq = ++state.eventsSeq;
  try {
    const d = await api(`/api/tasks/${encodeURIComponent(id)}/events?tail=120`, { signal: ac.signal });
    if (seq !== state.eventsSeq || state.selectedId !== id) return true;
    state.selectedEvents = d.events || [];
    return true;
  } catch (e) {
    if (e.isAbort) return true;
    if (seq === state.eventsSeq && state.selectedId === id) state.selectedEvents = [];
    return false;
  }
}

async function selectTask(id, opts = {}) {
  const options = typeof opts === "boolean" ? { pushHistory: true } : opts || {};
  const pushHistory = options.pushHistory !== false;
  const openChatAfter = Boolean(options.openChat);
  if (state.selectedId && state.selectedId !== id) {
    flushReadProgress(true);
    readTracker.resumedTaskId = null;
  }
  if (state.selectAbort) state.selectAbort.abort();
  const ac = new AbortController();
  state.selectAbort = ac;
  const seq = ++state.selectSeq;
  state.selectedId = id;
  state.selectedResult = null;
  state.selectedEvents = [];
  let task = state.tasks.find((t) => t.task_id === id) || null;
  state.selectedTaskObj = task;
  setViewingDetail(true);
  if (pushHistory) setTaskHash(id, false);
  if (!isMobileView() && !isSidebarPinned()) closeSidebarPeek();
  renderList();
  renderDetail();
  if (!task) {
    try {
      task = await api(`/api/tasks/${encodeURIComponent(id)}`, { signal: ac.signal });
      if (seq !== state.selectSeq || state.selectedId !== id) return;
      state.selectedTaskObj = task;
      renderDetail();
    } catch (e) {
      if (e.isAbort) return;
      toast("未找到该研报记录，已返回主页");
      goHome(false);
      setTaskHash(null, true);
      return;
    }
  }
  if (task.summary_path) {
    try {
      const res = await api(`/api/tasks/${encodeURIComponent(id)}/result`, { signal: ac.signal });
      if (seq !== state.selectSeq || state.selectedId !== id) return;
      state.selectedResult = res;
    } catch (e) {
      if (e.isAbort) return;
      toast(e.message);
    }
  }
  if (seq !== state.selectSeq || state.selectedId !== id) return;
  if (state.showEvents || ACTIVE_SET.has(task.status)) await fetchEvents(id);
  if (seq !== state.selectSeq || state.selectedId !== id) return;
  renderDetail();
  if (openChatAfter && task && task.summary_path) {
    openTaskChat(task);
  }
}

function schedulePoll() {
  clearTimeout(state.pollTimer);
  if (document.hidden) return;
  const hasActive =
    state.tasks.some((t) => ACTIVE_SET.has(t.status)) ||
    (state.facets && state.facets.active_count > 0);
  state.pollTimer = setTimeout(() => refreshAll(true), hasActive ? 3000 : 15000);
}

async function refreshAll(silent = false) {
  if (silent && document.hidden) return;
  if (state.listAbort) state.listAbort.abort();
  const ac = new AbortController();
  state.listAbort = ac;
  const seq = ++state.listSeq;
  const qs = new URLSearchParams({ limit: "200" });
  if (state.query) qs.set("q", state.query);
  if (state.statusFilter) qs.set("status", state.statusFilter);
  if (state.readStateFilter) qs.set("read_state", state.readStateFilter);
  if (state.styleFilter) qs.set("style", state.styleFilter);
  if (state.authorFilter) qs.set("author", state.authorFilter);
  if (state.minScore) qs.set("min_score", state.minScore);
  if (state.sort && state.sort !== "newest") qs.set("sort", state.sort);
  let authBlocked = false;
  try {
    const prevDoneCount = state.tasks.filter((t) => t.status === "SUCCEEDED").length;
    const prevActiveCount = state.tasks.filter((t) => ACTIVE_SET.has(t.status)).length;
    const data = await api(`/api/tasks?${qs.toString()}`, { signal: ac.signal });
    if (seq !== state.listSeq) return;
    state.pollFailures = 0;
    state.tasks = data.items || [];
    state.totalTasks = typeof data.total === "number" ? data.total : state.tasks.length;
    renderFilterSummary();
    renderList();
    renderHomeGrid();
    const newDoneCount = state.tasks.filter((t) => t.status === "SUCCEEDED").length;
    const newActiveCount = state.tasks.filter((t) => ACTIVE_SET.has(t.status)).length;
    if (!silent || newDoneCount !== prevDoneCount || newActiveCount !== prevActiveCount) {
      refreshFacets();
    }
    const curId = state.selectedId;
    const cur = state.tasks.find((t) => t.task_id === curId) || state.selectedTaskObj;
    if (cur && cur.task_id === curId) {
      state.selectedTaskObj = cur;
      if (cur.summary_path && (!state.selectedResult || state.selectedResult.task.task_id !== cur.task_id)) {
        const res = await api(`/api/tasks/${encodeURIComponent(cur.task_id)}/result`, { signal: ac.signal });
        if (seq !== state.listSeq || state.selectedId !== curId) return;
        state.selectedResult = res;
      }
      if (state.showEvents || ACTIVE_SET.has(cur.status)) {
        const evOk = await fetchEvents(cur.task_id);
        if (seq !== state.listSeq || state.selectedId !== curId) return;
        if (state.showEvents) renderEventsModal(cur, evOk);
      }
      renderDetail();
    } else if (curId) {
      renderDetail();
    }
  } catch (e) {
    if (e.isAbort) return;
    if (e.isAuth) {
      authBlocked = true;
      if (!silent) toast(e.message);
    } else {
      state.pollFailures = (state.pollFailures || 0) + 1;
      if (!silent || !e.isNetwork || state.pollFailures === 3) {
        toast(e.message);
      }
    }
  }
  if (!authBlocked) schedulePoll();
}

async function handleIncomingShare() {
  const qs = new URLSearchParams(window.location.search);
  const parts = [qs.get("share_url"), qs.get("share_text"), qs.get("share_title")]
    .map((s) => (s || "").trim())
    .filter(Boolean);
  if (!parts.length) return false;
  history.replaceState({}, "", window.location.pathname);
  const source = Array.from(new Set(parts)).join(" ");
  toast("已接收分享，正在提交总结...");
  try {
    const res = await api("/api/tasks", {
      method: "POST",
      body: JSON.stringify({
        source,
        prompt: state.config.default_prompt,
        cli: state.config.default_cli,
        model: null,
        reuse_transcript: true,
      }),
    });
    toast(res.deduplicated ? "已有相同任务正在执行，已直接定位" : "已接收分享并入队总结");
    await refreshAll();
    selectTask(res.task.task_id, true);
  } catch (e) {
    if ($("sourceInput")) $("sourceInput").value = source;
    if ($("homeSourceInput")) $("homeSourceInput").value = source;
    goHome(false);
    toast(`分享提交失败：${e.message}`);
  }
  return true;
}

function syncTokenBtn(authenticated = true) {
  const btn = $("btnToken");
  const dot = $("tokenAuthDot");
  const enabled = Boolean(state.config?.auth_enabled);
  if (btn) btn.style.display = enabled ? "inline-flex" : "none";
  if (dot) dot.classList.toggle("ok", Boolean(enabled && authenticated && getToken()));
}

function openTokenModal() {
  const tok = getToken();
  const inp = $("tokenInput");
  if (inp) {
    inp.value = tok;
    inp.type = "password";
  }
  const toggleBtn = $("btnTokenToggle");
  if (toggleBtn) toggleBtn.textContent = "显示";
  const clearBtn = $("btnTokenClear");
  if (clearBtn) clearBtn.style.display = tok ? "inline-flex" : "none";
  $("tokenModal")?.classList.add("open");
}

function closeTokenModal() {
  const inp = $("tokenInput");
  if (inp) inp.type = "password";
  const toggleBtn = $("btnTokenToggle");
  if (toggleBtn) toggleBtn.textContent = "显示";
  $("tokenModal")?.classList.remove("open");
}

function consumeHashToken() {
  const rawHash = window.location.hash || "";
  if (!rawHash || rawHash.length < 2) return false;
  const params = new URLSearchParams(rawHash.slice(1));
  const tok = (params.get("token") || "").trim();
  if (!tok) return false;
  setToken(tok);
  params.delete("token");
  const restHash = params.toString();
  const cleanUrl = window.location.pathname + window.location.search + (restHash ? `#${restHash}` : "");
  history.replaceState(null, "", cleanUrl);
  toast("已通过配对链接写入访问令牌");
  return true;
}

async function reloadAppData() {
  try {
    state.config = await api("/api/config");
    renderPaseoProfileBadge();
    syncTokenBtn(true);
  } catch (e) {
    if (e.isAuth) {
      state.config.auth_enabled = true;
      syncTokenBtn(false);
    }
    if (!e.isAbort) toast(e.message);
  }
  refreshBiliAuthStatus().then(() => refreshWatchLaterIds(false));
  await refreshAll();
}

function bindGlobalEvents() {
  $("submitForm").onsubmit = async (ev) => {
    ev.preventDefault();
    const src = $("sourceInput").value.trim();
    if (!src) return;
    if (looksLikeCollectionUrl(src)) {
      openEpisodePicker(src);
      return;
    }
    $("btnSubmit").disabled = true;
    try {
      const res = await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify({
          source: src,
          prompt: state.config.default_prompt,
          reuse_transcript: true,
        }),
      });
      $("sourceInput").value = "";
      toast(res.deduplicated ? "已有相同任务正在执行，已直接定位" : "任务已入队，后台开始总结");
      await refreshAll();
      selectTask(res.task.task_id, true);
    } catch (e) {
      toast(e.message);
    } finally {
      $("btnSubmit").disabled = false;
    }
  };

  $("btnInspect").onclick = () => {
    openEpisodePicker($("sourceInput").value.trim());
  };
  $("btnWatchLater").onclick = () => {
    if (state.biliAuth && !state.biliAuth.logged_in) {
      toast("请先扫码登录 B 站后再读取稍后再看");
      $("biliAuthModal")?.classList.add("open");
      return;
    }
    openWatchLaterPicker(false);
  };
  window.addEventListener("bili-auth-changed", () => {
    refreshWatchLaterIds(true);
  });

  let searchTimer = null;
  $("searchInput").oninput = (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = e.target.value.trim();
      refreshAll();
    }, 250);
  };

  $("statusFilters")
    .querySelectorAll(".chip")
    .forEach((ch) => {
      ch.onclick = () => {
        $("statusFilters")
          .querySelectorAll(".chip")
          .forEach((x) => x.classList.remove("active"));
        ch.classList.add("active");
        state.statusFilter = ch.dataset.status || "";
        state.readStateFilter = "";
        refreshAll();
      };
    });

  $("styleFilter").onchange = (e) => {
    state.styleFilter = e.target.value || "";
    refreshAll();
  };
  $("scoreFilter").onchange = (e) => {
    state.minScore = e.target.value || "";
    refreshAll();
  };
  $("sortSelect").onchange = (e) => {
    state.sort = e.target.value || "newest";
    refreshAll();
  };
  $("btnResetFilters").onclick = resetFilters;

  $("btnToken").onclick = openTokenModal;
  $("btnTokenCancel").onclick = closeTokenModal;
  $("btnTokenClose").onclick = closeTokenModal;
  $("tokenModal").onclick = (ev) => {
    if (ev.target === $("tokenModal")) closeTokenModal();
  };
  $("btnTokenToggle").onclick = () => {
    const inp = $("tokenInput");
    if (!inp) return;
    const showing = inp.type === "text";
    inp.type = showing ? "password" : "text";
    $("btnTokenToggle").textContent = showing ? "显示" : "隐藏";
  };
  $("btnTokenClear").onclick = () => {
    setToken("");
    if ($("tokenInput")) $("tokenInput").value = "";
    if ($("btnTokenClear")) $("btnTokenClear").style.display = "none";
    syncTokenBtn(false);
    toast("已清除本地访问令牌");
  };
  $("btnTokenSave").onclick = () => {
    setToken($("tokenInput").value.trim());
    closeTokenModal();
    reloadAppData();
  };

  $("btnEventsClose").onclick = closeEventsModal;
  $("eventsModal").onclick = (ev) => {
    if (ev.target === $("eventsModal")) closeEventsModal();
  };

  document.querySelectorAll("[data-go-home]").forEach((el) => {
    el.onclick = () => {
      if (state.selectedId) {
        goHome(true);
      } else {
        const hp = $("homePane");
        if (isMobileView()) window.scrollTo({ top: 0, behavior: "smooth" });
        else if (hp) hp.scrollTo({ top: 0, behavior: "smooth" });
      }
    };
  });

  window.addEventListener("hashchange", () => {
    const hashId = parseTaskHash();
    if (hashId) {
      if (hashId !== state.selectedId) selectTask(hashId, { pushHistory: false });
    } else if (state.selectedId) {
      goHome(false);
    }
  });

  window.addEventListener("keydown", (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && (ev.code === "Backslash" || ev.key === "\\")) {
      if (!isMobileView() && state.selectedId) {
        ev.preventDefault();
        setSidebarPinned(!isSidebarPinned(), false);
      }
      return;
    }
    if (ev.key === "Escape") {
      if ($("mermaidModal").classList.contains("open")) { closeMermaidLightbox(); return; }
      if (isChatOpen()) { closeTaskChat(); return; }
      if ($("pickerModal").classList.contains("open")) { closeEpisodePicker(); return; }
      if ($("tokenModal").classList.contains("open")) { closeTokenModal(); return; }
      if (state.showEvents) { closeEventsModal(); return; }
      if ($("biliAuthModal").classList.contains("open")) { closeBiliAuthModal(); return; }
      if (isHomeBatchMode()) { exitHomeBatchMode(); return; }
      if (!isLandscape() && state.showToc) { state.showToc = false; syncTocUi(); return; }
      if ($("layout").classList.contains("sidebar-peek")) { closeSidebarPeek(); }
    }
  });

  let resizeRafPending = false;
  window.addEventListener("resize", () => {
    if (resizeRafPending) return;
    resizeRafPending = true;
    requestAnimationFrame(() => {
      resizeRafPending = false;
      const land = isLandscape();
      if (land !== state.lastLandscape) {
        state.lastLandscape = land;
        state.showToc = null;
        if (!land) closeFloatingPlayer();
        syncTocUi();
      }
      if (fpState.expanded) applyFloatingPlayerPos();
      updateScrollTopBtn();
    });
  });

  window.addEventListener(
    "scroll",
    () => {
      if (isMobileView() && state.selectedId) {
        handleReaderScrollProgress();
      }
    },
    { passive: true }
  );
  window.addEventListener("pagehide", () => flushReadProgress(true));

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      flushReadProgress(true);
      clearTimeout(state.pollTimer);
    } else {
      const now = Date.now();
      if (now - state.lastVisibleRefreshAt > 1500) {
        state.lastVisibleRefreshAt = now;
        refreshAll(true);
        refreshBiliAuthStatus();
        refreshWatchLaterIds(false);
      } else {
        schedulePoll();
      }
    }
  });
}

async function init() {
  initMermaidLightbox();
  initFloatingPlayer();
  initSidebar();
  initBiliAuth();
  initTaskChat({
    getCurrentTask: getCurrentTaskObj,
    onJumpToTaskChat: async (taskId) => {
      if (!taskId) return;
      if (state.selectedId === taskId) {
        const cur = getCurrentTaskObj();
        if (cur) openTaskChat(cur);
        return;
      }
      await selectTask(taskId, { pushHistory: true, openChat: true });
    },
  });
  initHome({
    onSubmitSource: async (src) => {
      if (looksLikeCollectionUrl(src)) {
        openEpisodePicker(src);
        return false;
      }
      const btn = $("homeBtnSubmit");
      if (btn) btn.disabled = true;
      try {
        const res = await api("/api/tasks", {
          method: "POST",
          body: JSON.stringify({
            source: src,
            prompt: state.config.default_prompt,
            reuse_transcript: true,
          }),
        });
        toast(res.deduplicated ? "已有相同任务正在执行" : "任务已入队，正在后台总结");
        await refreshAll();
        return true;
      } catch (e) {
        toast(e.message);
        return false;
      } finally {
        if (btn) btn.disabled = false;
      }
    },
    onInspectSource: (src) => openEpisodePicker(src),
    onOpenWatchLater: () => {
      if (state.biliAuth && !state.biliAuth.logged_in) {
        toast("请先扫码登录 B 站后再读取稍后再看");
        $("biliAuthModal")?.classList.add("open");
        return;
      }
      openWatchLaterPicker(false);
    },
    onOpenTask: (id) => selectTask(id, { pushHistory: true }),
    onAskTask: (id) => selectTask(id, { pushHistory: true, openChat: true }),
    onMarkAllRead: async () => {
      const cnt = state.facets?.unread_count || 0;
      if (cnt <= 0) {
        toast("当前没有未读研报");
        return;
      }
      if (cnt > 5 && !confirm(`确认将全部 ${cnt} 篇未读研报标记为已读？`)) {
        return;
      }
      try {
        const res = await api("/api/tasks/mark-all-read", { method: "POST" });
        toast(res.updated > 0 ? `已将 ${res.updated} 篇研报标为已读` : "当前没有未读研报");
        await refreshAll();
      } catch (e) {
        toast(e.message || "全部标为已读失败");
      }
    },
    onBatchAction: async (taskIds, action) => {
      if (!taskIds.length) return false;
      if (action === "delete") {
        if (!confirm(`确认彻底删除选中的 ${taskIds.length} 条记录？已完成的研报会同步删除本地笔记目录且无法恢复。`)) {
          return false;
        }
      }
      try {
        const res = await api("/api/tasks/batch-action", {
          method: "POST",
          body: JSON.stringify({ task_ids: taskIds, action }),
        });
        const labels = {
          mark_read: "已标为已读",
          mark_unread: "已标为未读",
          archive: "已归档",
          unarchive: "已取消归档",
          delete: "已删除",
        };
        const skippedMsg = res.skipped_count ? `（跳过 ${res.skipped_count} 条）` : "";
        toast(`${labels[action] || "操作完成"} ${res.updated_count} 条${skippedMsg}`);
        await refreshAll();
        return true;
      } catch (e) {
        toast(e.message || "批量操作失败");
        return false;
      }
    },
    onFiltersChanged: () => {
      syncSidebarFilterControls();
      refreshAll();
    },
    onResetFilters: resetFilters,
  });
  initEpisodePicker({
    onSubmitted: async (_firstTaskId, mode) => {
      await refreshAll();
      if (mode === "watch_later") {
        // Stay on current page/report; do not interrupt reading when batch-submitting from Watch Later
        return;
      }
    },
    onWatchLaterChanged: () => {
      syncWatchLaterUi();
    },
  });
  bindGlobalEvents();

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
  consumeHashToken();
  await reloadAppData();
  const handled = await handleIncomingShare();
  if (!handled) {
    const hashId = parseTaskHash();
    if (hashId) {
      selectTask(hashId, { pushHistory: false });
    } else {
      goHome(false);
    }
  }
}

init();
