import { $, fmtSec, isMobileView, state } from "./state.js";

export const fpState = { task: null, expanded: false, large: false, pos: null, dragging: false };

let scrollRafPending = false;
let activeTocUpdater = null;

export function setActiveTocUpdater(fn) {
  activeTocUpdater = fn;
}

export function runActiveTocUpdate() {
  if (activeTocUpdater) activeTocUpdater();
}

export function applyFloatingPlayerPos() {
  const card = $("fpCard");
  if (!card) return;
  if (!fpState.pos) {
    card.style.left = "";
    card.style.top = "";
    card.style.right = "24px";
    card.style.bottom = "22px";
    return;
  }
  const rect = card.getBoundingClientRect();
  const w = rect.width || (fpState.large ? 520 : 360);
  const h = rect.height || Math.round((w * 9) / 16) + 38;
  const maxX = Math.max(12, window.innerWidth - w - 12);
  const maxY = Math.max(58, window.innerHeight - h - 12);
  const x = Math.max(12, Math.min(maxX, Math.round(fpState.pos.x)));
  const y = Math.max(58, Math.min(maxY, Math.round(fpState.pos.y)));
  fpState.pos = { x, y };
  card.style.left = `${x}px`;
  card.style.top = `${y}px`;
  card.style.right = "auto";
  card.style.bottom = "auto";
}

export function setFloatingPlayerSize(large) {
  fpState.large = Boolean(large);
  const card = $("fpCard");
  const btn = $("btnFpSize");
  if (card) card.classList.toggle("size-lg", fpState.large);
  if (btn) btn.textContent = fpState.large ? "缩小" : "放大";
  try {
    localStorage.setItem("mi_player_size", fpState.large ? "lg" : "sm");
  } catch {}
  if (fpState.expanded) requestAnimationFrame(applyFloatingPlayerPos);
}

export function closeFloatingPlayer() {
  fpState.expanded = false;
  const root = $("floatingPlayerRoot");
  const stage = $("fpStage");
  if (root) root.classList.remove("expanded");
  if (stage) stage.innerHTML = "";
}

export function openFloatingPlayer(task, startSec = 0, partOverride = null) {
  if (!task || !task.bvid) return;
  fpState.task = task;
  fpState.expanded = true;
  const root = $("floatingPlayerRoot");
  const stage = $("fpStage");
  const statusEl = $("fpStatus");
  const extLink = $("fpExtLink");
  if (root) root.classList.add("active", "has-video", "expanded");

  const p = Math.max(1, parseInt(partOverride || task.part, 10) || 1);
  const sec = Math.max(0, Math.floor(startSec || 0));
  const src = `https://player.bilibili.com/player.html?bvid=${encodeURIComponent(task.bvid)}&p=${p}&t=${sec}&high_quality=1&danmaku=0&autoplay=1&_ts=${Date.now()}`;
  if (stage) {
    stage.innerHTML = `<iframe src="${src}" referrerpolicy="no-referrer" allowfullscreen="true" scrolling="no" allow="autoplay; fullscreen; picture-in-picture"></iframe>`;
  }
  if (statusEl) statusEl.textContent = sec > 0 ? `已定位 ${fmtSec(sec)}` : "正在播放";
  if (extLink) {
    const base = `https://www.bilibili.com/video/${encodeURIComponent(task.bvid)}`;
    const qs = new URLSearchParams();
    if (p > 1) qs.set("p", String(p));
    if (sec > 0) qs.set("t", String(sec));
    extLink.href = qs.toString() ? `${base}?${qs.toString()}` : base;
  }
  requestAnimationFrame(applyFloatingPlayerPos);
}

export function updateScrollTopBtn() {
  const btn = $("btnScrollTop");
  if (!btn) return;
  const bodyEl = $("detailBody");
  const mob = isMobileView();
  const y = mob ? window.scrollY : bodyEl ? bodyEl.scrollTop : 0;
  const maxScroll = mob
    ? Math.max(0, document.documentElement.scrollHeight - window.innerHeight)
    : bodyEl
      ? Math.max(0, bodyEl.scrollHeight - bodyEl.clientHeight)
      : 0;
  btn.classList.toggle("show", Boolean(state.selectedId) && y > 180);
  const arc = $("scrollProgressArc");
  if (arc) {
    const pct = maxScroll > 0 ? Math.max(0, Math.min(1, y / maxScroll)) : 0;
    arc.style.strokeDashoffset = String((125.66 * (1 - pct)).toFixed(2));
  }
}

export function scheduleScrollSync() {
  if (scrollRafPending) return;
  scrollRafPending = true;
  requestAnimationFrame(() => {
    scrollRafPending = false;
    updateScrollTopBtn();
    if (activeTocUpdater) activeTocUpdater();
  });
}

export function syncFloatingPlayer(task) {
  const root = $("floatingPlayerRoot");
  if (!root) return;
  if (!task) {
    fpState.task = null;
    closeFloatingPlayer();
    root.classList.remove("active", "has-video");
    updateScrollTopBtn();
    return;
  }
  root.classList.add("active");
  if (!task.bvid) {
    fpState.task = null;
    closeFloatingPlayer();
    root.classList.remove("has-video");
    return;
  }
  const switched = !fpState.task || fpState.task.task_id !== task.task_id || fpState.task.bvid !== task.bvid;
  fpState.task = task;
  root.classList.add("has-video");
  if (switched && fpState.expanded) {
    closeFloatingPlayer();
  }
}

export function initFloatingPlayer() {
  try {
    const savedSize = localStorage.getItem("mi_player_size");
    setFloatingPlayerSize(savedSize === "lg");
    const rawPos = localStorage.getItem("mi_player_pos");
    if (rawPos) {
      const p = JSON.parse(rawPos);
      if (p && Number.isFinite(p.x) && Number.isFinite(p.y)) fpState.pos = { x: p.x, y: p.y };
    }
  } catch {}

  const pill = $("fpDockPill");
  const scrollTopBtn = $("btnScrollTop");
  const card = $("fpCard");
  const dragBar = $("fpDragBar");
  const sizeBtn = $("btnFpSize");
  const closeBtn = $("btnFpClose");

  if (pill) pill.onclick = () => { if (fpState.task) openFloatingPlayer(fpState.task, 0); };
  if (scrollTopBtn) {
    scrollTopBtn.onclick = () => {
      const bodyEl = $("detailBody");
      if (isMobileView()) window.scrollTo({ top: 0, behavior: "smooth" });
      else if (bodyEl) bodyEl.scrollTo({ top: 0, behavior: "smooth" });
    };
  }
  window.addEventListener("scroll", scheduleScrollSync, { passive: true });
  if (sizeBtn) sizeBtn.onclick = () => setFloatingPlayerSize(!fpState.large);
  if (closeBtn) closeBtn.onclick = () => closeFloatingPlayer();

  if (dragBar && card) {
    let startX = 0;
    let startY = 0;
    let origX = 0;
    let origY = 0;
    dragBar.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0 || ev.target.closest(".fp-controls")) return;
      const rect = card.getBoundingClientRect();
      fpState.dragging = true;
      startX = ev.clientX;
      startY = ev.clientY;
      origX = rect.left;
      origY = rect.top;
      fpState.pos = { x: origX, y: origY };
      card.classList.add("dragging");
      applyFloatingPlayerPos();
      dragBar.setPointerCapture(ev.pointerId);
    });
    dragBar.addEventListener("pointermove", (ev) => {
      if (!fpState.dragging) return;
      fpState.pos = { x: origX + (ev.clientX - startX), y: origY + (ev.clientY - startY) };
      applyFloatingPlayerPos();
    });
    const endDrag = () => {
      if (!fpState.dragging) return;
      fpState.dragging = false;
      card.classList.remove("dragging");
      if (fpState.pos) {
        try {
          localStorage.setItem("mi_player_pos", JSON.stringify(fpState.pos));
        } catch {}
      }
    };
    dragBar.addEventListener("pointerup", endDrag);
    dragBar.addEventListener("pointercancel", endDrag);
    dragBar.addEventListener("dblclick", (ev) => {
      if (ev.target.closest(".fp-controls")) return;
      fpState.pos = null;
      try {
        localStorage.removeItem("mi_player_pos");
      } catch {}
      applyFloatingPlayerPos();
    });
  }
}
