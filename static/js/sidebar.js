import { $, isLandscape, isMobileView, isTocOpen } from "./state.js";

let sidebarHideTimer = null;
let sidebarOpenTimer = null;
let sidebarHovered = false;
let suppressPeekUntilLeave = false;

export function syncTocUi() {
  const tocRail = $("readerTocRail");
  const bd = $("tocBackdrop");
  const stack = $("fabStack");
  const open = isTocOpen();
  const drawerOpen = Boolean(open && !isLandscape() && tocRail && !tocRail.classList.contains("empty-toc"));
  if (tocRail) tocRail.classList.toggle("hidden", !open && !isLandscape());
  if (bd) bd.classList.toggle("open", drawerOpen);
  if (stack) stack.classList.toggle("hidden", drawerOpen);
  document.body.classList.toggle("toc-drawer-open", drawerOpen);
}

export function setTocCollapsed(collapsed) {
  $("layout").classList.toggle("toc-collapsed", Boolean(collapsed));
  try {
    localStorage.setItem("mi_toc_collapsed", collapsed ? "1" : "0");
  } catch {}
}

export function isSidebarPinned() {
  return $("layout").classList.contains("sidebar-pinned");
}

export function closeSidebarPeek() {
  clearTimeout(sidebarOpenTimer);
  clearTimeout(sidebarHideTimer);
  sidebarHovered = false;
  $("layout").classList.remove("sidebar-peek");
}

export function setSidebarPinned(pinned, fromCollapseClick = false) {
  clearTimeout(sidebarOpenTimer);
  clearTimeout(sidebarHideTimer);
  $("layout").classList.toggle("sidebar-pinned", pinned);
  $("layout").classList.remove("sidebar-peek");
  sidebarHovered = false;
  if (pinned) {
    suppressPeekUntilLeave = false;
  } else if (fromCollapseClick) {
    suppressPeekUntilLeave = true;
  }
  try {
    localStorage.setItem("mi_sidebar_pinned", pinned ? "1" : "0");
  } catch {}
}

function scheduleSidebarPeekOpen(delayMs = 75) {
  if (isMobileView() || isSidebarPinned() || suppressPeekUntilLeave) return;
  clearTimeout(sidebarHideTimer);
  clearTimeout(sidebarOpenTimer);
  sidebarOpenTimer = setTimeout(() => {
    if (!isMobileView() && !isSidebarPinned() && !suppressPeekUntilLeave) {
      $("layout").classList.add("sidebar-peek");
    }
  }, delayMs);
}

function scheduleSidebarHide(delayMs = 240) {
  clearTimeout(sidebarOpenTimer);
  if (isMobileView() || isSidebarPinned()) return;
  clearTimeout(sidebarHideTimer);
  sidebarHideTimer = setTimeout(() => {
    if (sidebarHovered || isSidebarPinned()) return;
    const sb = $("sidebar");
    if (sb && document.activeElement && sb.contains(document.activeElement) && /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) {
      return;
    }
    $("layout").classList.remove("sidebar-peek");
  }, delayMs);
}

export function initSidebar() {
  let savedPinned = false;
  try { savedPinned = localStorage.getItem("mi_sidebar_pinned") === "1"; } catch {}
  setSidebarPinned(savedPinned);

  let savedTocCollapsed = false;
  try { savedTocCollapsed = localStorage.getItem("mi_toc_collapsed") === "1"; } catch {}
  setTocCollapsed(savedTocCollapsed);

  const expandBtn = $("btnSidebarExpand");
  const collapseBtn = $("btnSidebarCollapse");
  const sb = $("sidebar");

  if (expandBtn) {
    expandBtn.addEventListener("mouseenter", () => {
      sidebarHovered = true;
      scheduleSidebarPeekOpen(75);
    });
    expandBtn.addEventListener("mouseleave", () => {
      suppressPeekUntilLeave = false;
      sidebarHovered = false;
      scheduleSidebarHide(240);
    });
    expandBtn.addEventListener("click", () => {
      suppressPeekUntilLeave = false;
      setSidebarPinned(true);
    });
  }
  if (collapseBtn) {
    collapseBtn.addEventListener("click", (ev) => setSidebarPinned(false, ev.detail > 0));
  }
  if (sb) {
    sb.addEventListener("mouseenter", () => {
      if (isSidebarPinned()) return;
      sidebarHovered = true;
      clearTimeout(sidebarHideTimer);
      if ($("layout").classList.contains("sidebar-peek")) {
        $("layout").classList.add("sidebar-peek");
      }
    });
    sb.addEventListener("mouseleave", () => {
      if (isSidebarPinned()) return;
      sidebarHovered = false;
      scheduleSidebarHide(240);
    });
    sb.addEventListener("focusout", () => {
      setTimeout(() => {
        if (!sidebarHovered && (!document.activeElement || !sb.contains(document.activeElement))) {
          scheduleSidebarHide(120);
        }
      }, 0);
    });
  }

  const applyReaderWidth = (w) => {
    const val = ["default", "wide", "full"].includes(w) ? w : "default";
    $("layout").dataset.width = val;
    const seg = $("widthSeg");
    if (seg) {
      seg.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.width === val));
    }
    try { localStorage.setItem("mi_reader_width", val); } catch {}
  };
  let savedWidth = "default";
  try { savedWidth = localStorage.getItem("mi_reader_width") || "default"; } catch {}
  applyReaderWidth(savedWidth);

  const widthSeg = $("widthSeg");
  if (widthSeg) {
    widthSeg.querySelectorAll("button").forEach((b) => {
      b.onclick = () => applyReaderWidth(b.dataset.width);
    });
  }
}
