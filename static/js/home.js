import {
  $,
  ACTIVE_SET,
  activeStatusLabel,
  badgeHtml,
  esc,
  liveElapsedSec,
  safeHttpUrl,
  shortContentStyle,
  state,
} from "./state.js";

const homeCallbacks = {
  onSubmitSource: null,
  onInspectSource: null,
  onOpenWatchLater: null,
  onOpenTask: null,
  onAskTask: null,
  onMarkAllRead: null,
  onBatchAction: null,
  onFiltersChanged: null,
  onResetFilters: null,
};

const batchState = {
  active: false,
  selected: new Set(),
  busy: false,
};

let activeQueueExpanded = false;

function orderActiveTasks(tasks) {
  const running = tasks.filter((t) => t.status !== "QUEUED");
  running.sort((a, b) => String(a.started_at || a.created_at || "").localeCompare(String(b.started_at || b.created_at || "")));
  const rawQueued = tasks.filter((t) => t.status === "QUEUED");
  const queued = state.sort === "oldest" ? rawQueued : rawQueued.slice().reverse();
  return { running, queued };
}

function fmtCardDate(iso) {
  if (!iso) return "";
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  const todayPrefix = `${y}-${m}-${d}`;
  if (iso.startsWith(todayPrefix)) {
    return `今天 ${iso.slice(11, 16)}`;
  }
  if (iso.startsWith(`${y}-`)) {
    return iso.slice(5, 10);
  }
  return iso.slice(0, 10);
}

function activeHomeViewKey() {
  if (state.statusFilter === "ARCHIVED") return "archived";
  if (state.statusFilter === "ACTIVE") return "active";
  if (state.statusFilter === "FAILED") return "failed";
  if (state.readStateFilter === "unread") return "unread";
  if (state.statusFilter === "SUCCEEDED" && String(state.minScore) === "8") return "featured";
  return "all";
}

function visibleGridTasks() {
  const viewKey = activeHomeViewKey();
  const activeTasks = state.tasks.filter((t) => ACTIVE_SET.has(t.status));
  if (viewKey === "active") {
    const { running, queued } = orderActiveTasks(activeTasks);
    return [...running, ...queued];
  }
  const showActiveStrip = viewKey === "all" && activeTasks.length > 0;
  return showActiveStrip
    ? state.tasks.filter((t) => !ACTIVE_SET.has(t.status))
    : state.tasks;
}

export function isHomeBatchMode() {
  return batchState.active;
}

export function exitHomeBatchMode() {
  if (!batchState.active) return;
  batchState.active = false;
  batchState.selected.clear();
  syncBatchBarUi();
  renderHomeGrid(true);
}

function syncBatchBarUi() {
  const bar = $("homeBatchBar");
  const toggleBtn = $("btnHomeBatchToggle");
  const pane = $("homePane");
  if (toggleBtn) {
    toggleBtn.classList.toggle("active", batchState.active);
    toggleBtn.textContent = batchState.active ? "退出批量" : "批量管理";
  }
  if (pane) pane.classList.toggle("batch-mode", batchState.active);
  if (!bar) return;

  bar.classList.toggle("open", batchState.active);
  const count = batchState.selected.size;
  const countEl = $("homeBatchCount");
  if (countEl) countEl.textContent = `已选 ${count} 项`;

  const isArchivedView = activeHomeViewKey() === "archived";
  const btnRead = $("btnBatchMarkRead");
  const btnUnread = $("btnBatchMarkUnread");
  const btnArchive = $("btnBatchArchive");
  const btnUnarchive = $("btnBatchUnarchive");
  const btnDelete = $("btnBatchDelete");

  const dis = batchState.busy || count === 0;
  if (btnRead) btnRead.disabled = dis;
  if (btnUnread) btnUnread.disabled = dis;
  if (btnArchive) {
    btnArchive.style.display = isArchivedView ? "none" : "inline-flex";
    btnArchive.disabled = dis;
  }
  if (btnUnarchive) {
    btnUnarchive.style.display = isArchivedView ? "inline-flex" : "none";
    btnUnarchive.disabled = dis;
  }
  if (btnDelete) btnDelete.disabled = dis;
}

export function renderHomeHeroStats() {
  const statsEl = $("homeHeroStats");
  if (!statsEl) return;
  const f = state.facets || {};
  const doneCnt =
    typeof f.succeeded_count === "number"
      ? f.succeeded_count
      : state.tasks.filter((t) => t.status === "SUCCEEDED").length;
  const unreadCnt = typeof f.unread_count === "number" ? f.unread_count : 0;
  const highCnt = typeof f.high_score_count === "number" ? f.high_score_count : 0;
  const activeCnt =
    typeof f.active_count === "number"
      ? f.active_count
      : state.tasks.filter((t) => ACTIVE_SET.has(t.status)).length;
  const parts = [`<span>已沉淀 <b>${doneCnt}</b> 篇研报</span>`];
  if (unreadCnt > 0) parts.push(`<span>未读 <b>${unreadCnt}</b> 篇</span>`);
  if (highCnt > 0) parts.push(`<span>高分精选 <b>${highCnt}</b> 篇</span>`);
  if (activeCnt > 0) {
    parts.push(`<span class="home-stat-live"><i class="live-dot"></i>进行中 <b>${activeCnt}</b></span>`);
  }
  statsEl.innerHTML = parts.join('<span class="home-stat-sep">·</span>');
}

export function renderHomeWatchLaterStrip() {
  const strip = $("homeWatchLaterStrip");
  if (!strip) return;
  const loggedIn = Boolean(state.biliAuth?.logged_in || state.watchLaterCount !== null);
  if (!loggedIn) {
    strip.style.display = "none";
    strip.innerHTML = "";
    return;
  }

  const total = state.watchLaterCount;
  const sumCnt = state.watchLaterSummarizedCount || 0;
  const preview = Array.isArray(state.watchLaterPreview) ? state.watchLaterPreview : [];

  const metaBits = [];
  if (typeof total === "number") metaBits.push(`<b>${total}</b> 条待看`);
  else metaBits.push("已同步 B 站账号");
  if (sumCnt > 0) metaBits.push(`其中 ${sumCnt} 条已总结`);

  const previewHtml = preview.length
    ? `<div class="home-wl-previews">${preview
        .map((it) => {
          const cover = safeHttpUrl(it.cover);
          return `
            <button type="button" class="home-wl-item" data-open-wl="1" title="${esc(it.title || it.bvid)}">
              <span class="home-wl-thumb-wrap">
                ${cover ? `<img class="home-wl-thumb" src="${esc(cover)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" />` : '<span class="home-wl-thumb-fallback">B</span>'}
                ${it.duration_str ? `<span class="home-wl-dur">${esc(it.duration_str)}</span>` : ""}
              </span>
              <span class="home-wl-item-meta">
                <span class="home-wl-item-title">${esc(it.title || it.bvid)}</span>
                ${it.author ? `<span class="home-wl-item-author">${esc(it.author)}</span>` : ""}
              </span>
            </button>`;
        })
        .join("")}</div>`
    : "";

  strip.innerHTML = `
    <div class="home-wl-top">
      <div class="home-wl-head">
        <span class="home-wl-dot"></span>
        <span class="home-wl-label">B 站稍后再看</span>
        <span class="home-wl-meta">${metaBits.join(" · ")}</span>
      </div>
      <button type="button" class="sm home-wl-cta" data-open-wl="1">挑选批量总结 →</button>
    </div>
    ${previewHtml}`;
  strip.style.display = "block";
  strip.querySelectorAll("[data-open-wl]").forEach((el) => {
    el.onclick = () => {
      if (homeCallbacks.onOpenWatchLater) homeCallbacks.onOpenWatchLater();
    };
  });
}

export function renderHomeStylePills() {
  const box = $("homeStylePills");
  if (!box) return;
  const styles = state.facets?.styles || [];
  if (!styles.length && !state.styleFilter) {
    box.innerHTML = "";
    return;
  }
  const pills = [
    `<button type="button" class="home-pill ${!state.styleFilter ? "active" : ""}" data-style="">全部分类</button>`,
  ];
  const shown = styles.slice(0, 9);
  for (const s of shown) {
    const active = state.styleFilter === s.name;
    pills.push(
      `<button type="button" class="home-pill ${active ? "active" : ""}" data-style="${esc(s.name)}" title="${esc(s.name)}">${esc(shortContentStyle(s.name))}<span class="home-pill-cnt">${s.count}</span></button>`
    );
  }
  if (state.styleFilter && !shown.some((s) => s.name === state.styleFilter)) {
    pills.push(
      `<button type="button" class="home-pill active" data-style="${esc(state.styleFilter)}">${esc(shortContentStyle(state.styleFilter))}</button>`
    );
  }
  box.innerHTML = pills.join("");
  box.querySelectorAll("[data-style]").forEach((btn) => {
    btn.onclick = () => {
      const next = btn.dataset.style || "";
      state.styleFilter = state.styleFilter === next ? "" : next;
      if (homeCallbacks.onFiltersChanged) homeCallbacks.onFiltersChanged();
    };
  });
}

export function syncHomeControls() {
  const searchEl = $("homeSearchInput");
  if (searchEl && searchEl.value !== state.query) searchEl.value = state.query || "";
  const clearBtn = $("homeSearchClear");
  if (clearBtn) clearBtn.style.display = state.query ? "inline-flex" : "none";

  const sortEl = $("homeSortSelect");
  if (sortEl) sortEl.value = state.sort || "newest";

  const viewKey = activeHomeViewKey();
  const f = state.facets || {};
  const unreadCnt = typeof f.unread_count === "number" ? f.unread_count : 0;
  const activeCnt = typeof f.active_count === "number" ? f.active_count : 0;
  const failedCnt = typeof f.failed_count === "number" ? f.failed_count : 0;
  const highCnt = typeof f.high_score_count === "number" ? f.high_score_count : 0;

  const markAllBtn = $("btnHomeMarkAllRead");
  if (markAllBtn) {
    markAllBtn.style.display = unreadCnt > 0 ? "inline-flex" : "none";
  }

  const tabs = $("homeViewTabs");
  if (tabs) {
    tabs.querySelectorAll(".home-tab").forEach((btn) => {
      const k = btn.dataset.view;
      btn.classList.toggle("active", k === viewKey);
      if (k === "unread") {
        btn.innerHTML = unreadCnt > 0 ? `未读 <span class="home-tab-cnt unread">${unreadCnt}</span>` : "未读";
      } else if (k === "featured") {
        btn.innerHTML = highCnt > 0 ? `★ 精选 <span class="home-tab-cnt">${highCnt}</span>` : "★ 精选";
      } else if (k === "active") {
        btn.innerHTML = activeCnt > 0 ? `进行中 <span class="home-tab-cnt live">${activeCnt}</span>` : "进行中";
      } else if (k === "failed") {
        btn.style.display = failedCnt > 0 || viewKey === "failed" ? "inline-flex" : "none";
        btn.innerHTML = failedCnt > 0 ? `失败 <span class="home-tab-cnt err">${failedCnt}</span>` : "失败";
      }
    });
  }

  const authorChip = $("homeAuthorChip");
  if (authorChip) {
    if (state.authorFilter) {
      authorChip.innerHTML = `<span>UP: ${esc(state.authorFilter)}</span><button type="button" id="btnClearHomeAuthor" aria-label="清除 UP 主筛选">✕</button>`;
      authorChip.style.display = "inline-flex";
      const clr = $("btnClearHomeAuthor");
      if (clr) {
        clr.onclick = () => {
          state.authorFilter = "";
          if (homeCallbacks.onFiltersChanged) homeCallbacks.onFiltersChanged();
        };
      }
    } else {
      authorChip.style.display = "none";
      authorChip.innerHTML = "";
    }
  }

  const banner = $("homeFilterBanner");
  const bannerTxt = $("homeFilterBannerText");
  if (banner && bannerTxt) {
    const bits = [];
    if (state.query) bits.push(`关键词 “${state.query}”`);
    if (state.styleFilter) bits.push(`分类：${state.styleFilter}`);
    if (state.authorFilter) bits.push(`UP：${state.authorFilter}`);
    if (state.minScore && viewKey !== "featured") bits.push(`评分 ≥ ${state.minScore}`);
    if (bits.length) {
      bannerTxt.textContent = `${bits.join(" · ")} · 共 ${state.totalTasks} 条`;
      banner.style.display = "flex";
    } else {
      banner.style.display = "none";
    }
  }

  renderHomeHeroStats();
  renderHomeStylePills();
  syncBatchBarUi();
}

export function patchHomeElapsed() {
  const pane = $("homePane");
  if (!pane) return;
  for (const t of state.tasks) {
    const el = pane.querySelector(`[data-home-elapsed-id="${CSS.escape(t.task_id)}"]`);
    const sec = liveElapsedSec(t);
    if (el) el.textContent = sec > 0 ? `${sec}s` : "";
  }
}

function renderActiveRowHtml(t, queueIndex = null) {
  const sec = liveElapsedSec(t);
  const elapsed = sec > 0 ? `${sec}s` : "";
  const badge =
    t.status === "TRANSCRIBING" && t.progress_detail && String(t.progress_detail).includes("%")
      ? `<span class="badge st-run">${esc(t.progress_detail)}</span>`
      : badgeHtml(t.status);
  const idxHtml = queueIndex !== null ? `<span class="home-queue-idx">#${queueIndex}</span>` : "";
  return `
    <button type="button" class="home-active-row ${t.status === "QUEUED" ? "is-queued" : ""}" data-task-id="${esc(t.task_id)}">
      ${idxHtml}
      ${badge}
      <span class="home-active-name">${esc(t.title || t.bvid || t.source)}</span>
      ${t.author ? `<span class="home-active-author-txt">${esc(t.author)}</span>` : ""}
      ${elapsed ? `<span class="home-active-elapsed" data-home-elapsed-id="${esc(t.task_id)}">${esc(elapsed)}</span>` : ""}
    </button>`;
}

function renderActiveQueueStrip(activeTasks, showStrip) {
  const strip = $("homeActiveStrip");
  if (!strip) return;
  if (!showStrip || !activeTasks.length) {
    activeQueueExpanded = false;
    strip.style.display = "none";
    strip.innerHTML = "";
    return;
  }

  const prevScrollEl = strip.querySelector(".home-queued-scroll");
  const prevScrollTop = prevScrollEl ? prevScrollEl.scrollTop : 0;

  const { running, queued } = orderActiveTasks(activeTasks);
  if (!queued.length) activeQueueExpanded = false;

  const titleLabel =
    running.length > 0
      ? `正在执行 (${running.length})`
      : `等待执行 (${queued.length})`;

  const runningHtml = running.length
    ? `<div class="home-active-list">${running.map((t) => renderActiveRowHtml(t, null)).join("")}</div>`
    : "";

  const queuedSectionHtml = queued.length
    ? `
      <div class="home-queued-wrap">
        <div class="home-queued-bar">
          <button type="button" class="home-queued-toggle" id="btnToggleQueuedList" aria-expanded="${activeQueueExpanded ? "true" : "false"}">
            <span>另有 <b>${queued.length}</b> 条排队中（按执行顺序）</span>
            <span class="home-queued-arrow">${activeQueueExpanded ? "收起 ▴" : "展开队列 ▾"}</span>
          </button>
          <button type="button" class="link-btn" id="btnGoActiveTab">前往进行中 →</button>
        </div>
        ${activeQueueExpanded
          ? `<div class="home-queued-scroll">${queued.map((t, i) => renderActiveRowHtml(t, i + 1)).join("")}</div>`
          : ""}
      </div>`
    : "";

  strip.style.display = "block";
  strip.innerHTML = `
    <div class="home-active-hdr">
      <span class="home-active-title"><i class="live-dot"></i>${titleLabel}</span>
      <span class="home-active-tip">点击可查看实时日志</span>
    </div>
    ${runningHtml}
    ${queuedSectionHtml}`;

  if (activeQueueExpanded && prevScrollTop > 0) {
    const nextScrollEl = strip.querySelector(".home-queued-scroll");
    if (nextScrollEl) nextScrollEl.scrollTop = prevScrollTop;
  }

  strip.querySelectorAll("[data-task-id]").forEach((row) => {
    row.onclick = () => {
      if (homeCallbacks.onOpenTask) homeCallbacks.onOpenTask(row.dataset.taskId);
    };
  });

  const toggleBtn = $("btnToggleQueuedList");
  if (toggleBtn) {
    toggleBtn.onclick = () => {
      activeQueueExpanded = !activeQueueExpanded;
      renderHomeGrid(true);
    };
  }

  const goActiveBtn = $("btnGoActiveTab");
  if (goActiveBtn) {
    goActiveBtn.onclick = () => {
      state.statusFilter = "ACTIVE";
      state.readStateFilter = "";
      state.minScore = "";
      if (homeCallbacks.onFiltersChanged) homeCallbacks.onFiltersChanged();
    };
  }
}

function renderReportCard(t) {
  const ins = t.insight_summary || null;
  const isDone = t.status === "SUCCEEDED";
  const isActive = ACTIVE_SET.has(t.status);
  const isFailed = t.status === "FAILED" || t.status === "TIMED_OUT" || t.status === "NEEDS_ASR";
  const isRead = Boolean(t.is_read);
  const prog = Math.max(0, Math.min(100, Math.round(Number(t.read_progress || 0))));
  const isUnread = isDone && !isRead;
  const inProgress = isUnread && prog >= 15 && prog < 95;
  const isBatchChecked = batchState.active && batchState.selected.has(t.task_id);

  const score = ins?.value_score;
  const hasScore = score !== null && score !== undefined && score !== "";
  const scoreCls = score >= 8 ? "high" : score <= 5 ? "low" : "";
  const styleFull = ins?.content_style || t.content_style || "";
  const styleShort = styleFull ? shortContentStyle(styleFull) : "";
  const watchRec = ins?.watch_recommendation || t.watch_recommendation || "";
  const verdict = String(t.value_verdict || "").trim();

  const badges = [];
  if (batchState.active) {
    badges.push(
      `<span class="home-batch-check ${isBatchChecked ? "checked" : ""}" aria-hidden="true">${isBatchChecked ? "✓" : ""}</span>`
    );
  }
  if (!isDone) {
    badges.push(badgeHtml(t.status));
  }
  if (hasScore) {
    badges.push(`<span class="home-score-pill ${scoreCls}">★ ${esc(score)}/10</span>`);
  }
  if (styleShort) {
    badges.push(
      `<button type="button" class="badge st-style home-card-filter" data-card-style="${esc(styleFull)}" title="筛选分类：${esc(styleFull)}">${esc(styleShort)}</button>`
    );
  }
  if (watchRec) {
    badges.push(`<span class="home-rec-pill">${esc(watchRec)}</span>`);
  }

  let excerptHtml = "";
  if (verdict) {
    excerptHtml = `<p class="home-card-verdict">${esc(verdict)}</p>`;
  } else if (isFailed && t.error_message) {
    excerptHtml = `<p class="home-card-verdict is-err">${esc(t.error_message)}</p>`;
  } else if (isActive) {
    const stLabel = activeStatusLabel(t);
    const sec = liveElapsedSec(t);
    const elapsed = sec > 0 ? `${sec}s` : "";
    excerptHtml = `<p class="home-card-verdict">${esc(stLabel)} <span data-home-elapsed-id="${esc(t.task_id)}">${esc(elapsed)}</span></p>`;
  }

  const footLeft = [];
  if (t.author) {
    footLeft.push(
      `<button type="button" class="home-card-author" data-card-author="${esc(t.author)}" title="筛选该 UP 主">${esc(t.author)}</button>`
    );
  }
  if (t.duration_str) {
    footLeft.push(`<span class="home-card-dur">${esc(t.duration_str)}</span>`);
  }

  const askBtn =
    !batchState.active && isDone && t.summary_path
      ? `<button type="button" class="home-card-ask" data-card-ask="${esc(t.task_id)}" title="打开研报并直接发起 AI 追问">✦ 追问</button>`
      : "";

  const progressBarHtml = inProgress
    ? `<div class="home-card-progress" title="已读 ${prog}%"><span style="width:${prog}%"></span></div>`
    : "";

  const cardClasses = [
    "home-card",
    isFailed ? "is-failed" : "",
    isDone && isRead ? "is-read" : "",
    isBatchChecked ? "is-batch-selected" : "",
  ]
    .filter(Boolean)
    .join(" ");

  return `
    <article class="${cardClasses}" data-task-id="${esc(t.task_id)}" tabindex="0" role="button">
      ${badges.length ? `<div class="home-card-badges">${badges.join("")}</div>` : ""}
      <h3 class="home-card-title">${isUnread ? `<span class="unread-dot" title="${inProgress ? `在读 · 已读 ${prog}%` : "未读"}"></span>` : ""}${esc(t.title || t.bvid || t.source)}</h3>
      ${excerptHtml}
      <div class="home-card-foot">
        <div class="home-card-meta">${footLeft.join('<span class="home-meta-dot">·</span>')}</div>
        <div class="home-card-foot-right">
          ${askBtn}
          <span class="home-card-date">${esc(fmtCardDate(t.created_at))}</span>
        </div>
      </div>
      ${progressBarHtml}
    </article>`;
}

export function renderHomeGrid(force = false) {
  const grid = $("homeTaskGrid");
  if (!grid) return;

  // Prune batch selection to tasks currently present in list
  if (batchState.active) {
    const validIds = new Set(state.tasks.map((t) => t.task_id));
    for (const id of Array.from(batchState.selected)) {
      if (!validIds.has(id)) batchState.selected.delete(id);
    }
  }
  syncHomeControls();

  const viewKey = activeHomeViewKey();
  const activeTasks = state.tasks.filter((t) => ACTIVE_SET.has(t.status));
  const showActiveStrip = viewKey === "all" && activeTasks.length > 0;
  const gridTasks = visibleGridTasks();

  const batchSig = batchState.active ? `B1:${Array.from(batchState.selected).sort().join(",")}` : "B0";
  const homeKey =
    viewKey +
    "|" +
    batchSig +
    "|" +
    (showActiveStrip ? "1" : "0") +
    "|" +
    (activeQueueExpanded ? "Q1" : "Q0") +
    "|" +
    state.tasks
      .map(
        (t) =>
          `${t.task_id}:${t.status}:${t.archived ? 1 : 0}:${t.is_read ? 1 : 0}:${Math.round(t.read_progress || 0)}:${t.title || ""}:${t.progress_detail || ""}:${t.value_verdict || ""}:${t.insight_summary?.value_score ?? ""}:${t.insight_summary?.content_style || ""}:${t.insight_summary?.watch_recommendation || ""}`
      )
      .join(",");

  if (!force && homeKey === state.lastHomeKey) {
    patchHomeElapsed();
    return;
  }
  state.lastHomeKey = homeKey;

  renderActiveQueueStrip(activeTasks, showActiveStrip);

  if (!gridTasks.length) {
    let emptyText = "暂无研报，在上方粘贴 B 站链接或从「稍后再看」挑选视频开始总结";
    if (viewKey === "unread") emptyText = "所有研报都已读完，干净清爽";
    else if (viewKey === "featured") emptyText = "暂无 ≥ 8 分的高分精选研报";
    else if (viewKey === "active") emptyText = "当前没有进行中的任务";
    else if (viewKey === "failed") emptyText = "没有失败任务";
    else if (viewKey === "archived") emptyText = "暂无已归档研报";
    else if (state.query || state.styleFilter || state.authorFilter) emptyText = "没有匹配当前筛选条件的研报";
    else if (showActiveStrip) emptyText = "任务正在上方实时执行中，完成后将自动出现在这里";
    grid.innerHTML = `<div class="home-empty">${emptyText}</div>`;
    return;
  }

  grid.innerHTML = gridTasks.map(renderReportCard).join("");

  grid.querySelectorAll(".home-card").forEach((card) => {
    const id = card.dataset.taskId;
    const toggleOrOpen = () => {
      if (batchState.active) {
        if (batchState.selected.has(id)) batchState.selected.delete(id);
        else batchState.selected.add(id);
        renderHomeGrid(true);
        return;
      }
      if (homeCallbacks.onOpenTask) homeCallbacks.onOpenTask(id);
    };
    card.onclick = toggleOrOpen;
    card.onkeydown = (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        toggleOrOpen();
      }
    };
  });

  if (!batchState.active) {
    grid.querySelectorAll("[data-card-style]").forEach((btn) => {
      btn.onclick = (ev) => {
        ev.stopPropagation();
        const s = btn.dataset.cardStyle || "";
        state.styleFilter = state.styleFilter === s ? "" : s;
        if (homeCallbacks.onFiltersChanged) homeCallbacks.onFiltersChanged();
      };
    });

    grid.querySelectorAll("[data-card-author]").forEach((btn) => {
      btn.onclick = (ev) => {
        ev.stopPropagation();
        const a = btn.dataset.cardAuthor || "";
        state.authorFilter = state.authorFilter === a ? "" : a;
        if (homeCallbacks.onFiltersChanged) homeCallbacks.onFiltersChanged();
      };
    });

    grid.querySelectorAll("[data-card-ask]").forEach((btn) => {
      btn.onclick = (ev) => {
        ev.stopPropagation();
        const id = btn.dataset.cardAsk;
        if (homeCallbacks.onAskTask) homeCallbacks.onAskTask(id);
      };
    });
  }
}

export function initHome(callbacks = {}) {
  Object.assign(homeCallbacks, callbacks);

  const form = $("homeSubmitForm");
  const input = $("homeSourceInput");
  if (form && input) {
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const src = input.value.trim();
      if (!src) return;
      if (homeCallbacks.onSubmitSource) {
        const ok = await homeCallbacks.onSubmitSource(src);
        if (ok) input.value = "";
      }
    };
    input.addEventListener("keydown", (ev) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
        ev.preventDefault();
        form.requestSubmit();
      }
    });
  }

  const inspectBtn = $("homeBtnInspect");
  if (inspectBtn) {
    inspectBtn.onclick = () => {
      const src = ($("homeSourceInput")?.value || "").trim();
      if (homeCallbacks.onInspectSource) homeCallbacks.onInspectSource(src);
    };
  }

  let searchTimer = null;
  const searchEl = $("homeSearchInput");
  if (searchEl) {
    searchEl.oninput = (ev) => {
      const val = ev.target.value.trim();
      const clearBtn = $("homeSearchClear");
      if (clearBtn) clearBtn.style.display = val ? "inline-flex" : "none";
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.query = val;
        if (homeCallbacks.onFiltersChanged) homeCallbacks.onFiltersChanged();
      }, 220);
    };
  }

  const clearSearchBtn = $("homeSearchClear");
  if (clearSearchBtn) {
    clearSearchBtn.onclick = () => {
      state.query = "";
      if (searchEl) searchEl.value = "";
      clearSearchBtn.style.display = "none";
      if (homeCallbacks.onFiltersChanged) homeCallbacks.onFiltersChanged();
    };
  }

  const tabs = $("homeViewTabs");
  if (tabs) {
    tabs.querySelectorAll(".home-tab").forEach((btn) => {
      btn.onclick = () => {
        const v = btn.dataset.view || "all";
        if (v === "unread") {
          state.statusFilter = "";
          state.readStateFilter = "unread";
          state.minScore = "";
        } else if (v === "featured") {
          state.statusFilter = "SUCCEEDED";
          state.readStateFilter = "";
          state.minScore = "8";
        } else if (v === "active") {
          state.statusFilter = "ACTIVE";
          state.readStateFilter = "";
          state.minScore = "";
        } else if (v === "failed") {
          state.statusFilter = "FAILED";
          state.readStateFilter = "";
          state.minScore = "";
        } else if (v === "archived") {
          state.statusFilter = "ARCHIVED";
          state.readStateFilter = "";
          state.minScore = "";
        } else {
          state.statusFilter = "";
          state.readStateFilter = "";
          state.minScore = "";
        }
        if (batchState.active) batchState.selected.clear();
        if (homeCallbacks.onFiltersChanged) homeCallbacks.onFiltersChanged();
      };
    });
  }

  const sortEl = $("homeSortSelect");
  if (sortEl) {
    sortEl.onchange = (ev) => {
      state.sort = ev.target.value || "newest";
      if (homeCallbacks.onFiltersChanged) homeCallbacks.onFiltersChanged();
    };
  }

  const resetBtn = $("homeBtnResetFilters");
  if (resetBtn) {
    resetBtn.onclick = () => {
      if (homeCallbacks.onResetFilters) homeCallbacks.onResetFilters();
    };
  }

  const markAllBtn = $("btnHomeMarkAllRead");
  if (markAllBtn) {
    markAllBtn.onclick = () => {
      if (homeCallbacks.onMarkAllRead) homeCallbacks.onMarkAllRead();
    };
  }

  const batchToggleBtn = $("btnHomeBatchToggle");
  if (batchToggleBtn) {
    batchToggleBtn.onclick = () => {
      batchState.active = !batchState.active;
      if (!batchState.active) batchState.selected.clear();
      syncBatchBarUi();
      renderHomeGrid(true);
    };
  }

  $("btnBatchDone")?.addEventListener("click", exitHomeBatchMode);
  $("btnBatchSelectAll")?.addEventListener("click", () => {
    for (const t of visibleGridTasks()) batchState.selected.add(t.task_id);
    renderHomeGrid(true);
  });
  $("btnBatchInvert")?.addEventListener("click", () => {
    for (const t of visibleGridTasks()) {
      if (batchState.selected.has(t.task_id)) batchState.selected.delete(t.task_id);
      else batchState.selected.add(t.task_id);
    }
    renderHomeGrid(true);
  });
  $("btnBatchClear")?.addEventListener("click", () => {
    batchState.selected.clear();
    renderHomeGrid(true);
  });

  const runBatch = async (action) => {
    if (batchState.busy || !batchState.selected.size || !homeCallbacks.onBatchAction) return;
    batchState.busy = true;
    syncBatchBarUi();
    try {
      const ok = await homeCallbacks.onBatchAction(Array.from(batchState.selected), action);
      if (ok) {
        batchState.selected.clear();
      }
    } finally {
      batchState.busy = false;
      syncBatchBarUi();
      renderHomeGrid(true);
    }
  };

  $("btnBatchMarkRead")?.addEventListener("click", () => runBatch("mark_read"));
  $("btnBatchMarkUnread")?.addEventListener("click", () => runBatch("mark_unread"));
  $("btnBatchArchive")?.addEventListener("click", () => runBatch("archive"));
  $("btnBatchUnarchive")?.addEventListener("click", () => runBatch("unarchive"));
  $("btnBatchDelete")?.addEventListener("click", () => runBatch("delete"));
}
