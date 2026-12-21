export const STATUS_MAP = {
  QUEUED: ["排队中", "st-warn"],
  FETCHING_META: ["获取元数据", "st-run"],
  ENRICHING: ["补全上下文", "st-run"],
  FETCHING_SUB: ["抓取字幕", "st-run"],
  TRANSCRIBING: ["本地转写中", "st-run"],
  EXTRACTING_OCR: ["画面识别中", "st-run"],
  CLEANING: ["清洗字幕", "st-run"],
  RENDERING_PROMPT: ["渲染模板", "st-run"],
  SUMMARIZING: ["AI总结中", "st-run"],
  FINALIZING: ["写入归档", "st-run"],
  SUCCEEDED: ["已完成", "st-ok"],
  FAILED: ["失败", "st-err"],
  TIMED_OUT: ["超时", "st-err"],
  NEEDS_ASR: ["无字幕", "st-warn"],
  CANCELED: ["已取消", "st-muted"],
};

export const ACTIVE_SET = new Set([
  "QUEUED",
  "FETCHING_META",
  "ENRICHING",
  "FETCHING_SUB",
  "TRANSCRIBING",
  "EXTRACTING_OCR",
  "CLEANING",
  "RENDERING_PROMPT",
  "SUMMARIZING",
  "FINALIZING",
]);

export const SOURCE_MAP = {
  bili_ai: ["B站AI字幕", "st-muted"],
  bili_cc: ["B站CC字幕", "st-muted"],
  "bili_ai+ocr": ["B站AI字幕 + 画面OCR", "st-ocr"],
  "bili_cc+ocr": ["B站CC字幕 + 画面OCR", "st-ocr"],
  local_asr: ["本地ASR", "st-asr"],
  "local_asr+ocr": ["本地ASR + 画面OCR", "st-ocr"],
  hardsub_ocr: ["画面硬字幕OCR", "st-ocr"],
  ocr_only: ["画面OCR", "st-ocr"],
};

export const isLandscape = () => window.innerWidth > window.innerHeight && window.innerWidth >= 640;
export const isMobileView = () => window.innerWidth <= 860;
export const $ = (id) => document.getElementById(id);

export const state = {
  tasks: [],
  totalTasks: 0,
  selectedId: null,
  selectedTaskObj: null,
  selectedResult: null,
  selectedEvents: [],
  statusFilter: "",
  readStateFilter: "",
  styleFilter: "",
  authorFilter: "",
  minScore: "",
  sort: "newest",
  query: "",
  facets: {
    styles: [],
    authors: [],
    total: 0,
    scored_count: 0,
    succeeded_count: 0,
    high_score_count: 0,
    active_count: 0,
    failed_count: 0,
    unread_count: 0,
  },
  config: {
    prompts: ["auto"],
    clis: ["paseo"],
    default_cli: "paseo",
    default_prompt: "auto",
    paseo_profile: { name: "Media Insight" },
  },
  pollTimer: null,
  pollFailures: 0,
  showEvents: false,
  showToc: null,
  lastLandscape: isLandscape(),
  lastListKey: "",
  lastHomeKey: "",
  lastDetailKey: "",
  lastRenderedId: null,
  listScrollY: 0,
  homeScrollY: 0,
  rerunTaskId: null,
  detailTab: "report",
  biliAuth: null,
  watchLaterBvids: new Set(),
  watchLaterAidMap: new Map(),
  watchLaterCount: null,
  watchLaterSummarizedCount: 0,
  watchLaterPreview: [],
  qrPollTimer: null,
  qrSessionId: 0,
  listSeq: 0,
  selectSeq: 0,
  eventsSeq: 0,
  listAbort: null,
  selectAbort: null,
  eventsAbort: null,
  lastVisibleRefreshAt: 0,
};

export const isTocOpen = () => (isLandscape() ? true : Boolean(state.showToc));

let memToken = "";
export const getToken = () => {
  try {
    return localStorage.getItem("bili_api_token") || memToken;
  } catch {
    return memToken;
  }
};
export const setToken = (val) => {
  const cleaned = String(val || "").trim();
  memToken = cleaned;
  try {
    if (cleaned) localStorage.setItem("bili_api_token", cleaned);
    else localStorage.removeItem("bili_api_token");
  } catch {}
};

export const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

export function safeHttpUrl(raw) {
  if (!raw) return "";
  try {
    const u = new URL(String(raw).trim());
    if (u.protocol === "http:" || u.protocol === "https:") return u.href;
  } catch {}
  return "";
}

let toastTimer = null;
export function toast(msg) {
  const el = $("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
}

export async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  const token = getToken();
  if (token) headers["X-API-Key"] = token;
  if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  let res;
  try {
    res = await fetch(path, { ...opts, headers });
  } catch (fetchErr) {
    if (fetchErr && fetchErr.name === "AbortError") {
      const err = new Error("aborted");
      err.isAbort = true;
      throw err;
    }
    const err = new Error("连接服务失败，请检查 Tailscale 或网络");
    err.isNetwork = true;
    throw err;
  }
  if (res.status === 401) {
    clearTimeout(state.pollTimer);
    const btnToken = $("btnToken");
    if (btnToken) btnToken.style.display = "inline-flex";
    const tokenDot = $("tokenAuthDot");
    if (tokenDot) tokenDot.classList.remove("ok");
    const modal = $("tokenModal");
    if (modal && !modal.classList.contains("open")) {
      const inp = $("tokenInput");
      if (inp) {
        inp.value = token;
        inp.type = "password";
      }
      const toggleBtn = $("btnTokenToggle");
      if (toggleBtn) toggleBtn.textContent = "显示";
      const clearBtn = $("btnTokenClear");
      if (clearBtn) clearBtn.style.display = token ? "inline-flex" : "none";
      modal.classList.add("open");
    }
    const err = new Error("需要配置有效的访问令牌");
    err.isAuth = true;
    throw err;
  }
  if (!res.ok) {
    let detail = `请求失败 (${res.status})`;
    try {
      const j = await res.json();
      if (j.detail) detail = j.detail;
    } catch {}
    throw new Error(detail);
  }
  return opts.raw ? res : res.json();
}

export function badgeHtml(st) {
  const [label, cls] = STATUS_MAP[st] || [st, "st-muted"];
  return `<span class="badge ${cls}">${esc(label)}</span>`;
}

export function sourceBadgeHtml(src, fallbackLabel) {
  if (!src && !fallbackLabel) return "";
  const entry = SOURCE_MAP[src];
  const label = entry ? entry[0] : fallbackLabel || src;
  const cls = entry ? entry[1] : "st-muted";
  return `<span class="badge ${cls}" title="内容识别来源">${esc(label)}</span>`;
}

export function fmtTime(iso) {
  return iso ? iso.replace("T", " ").slice(0, 16) : "";
}

export function fmtNum(n) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return "-";
  const v = Number(n);
  if (v >= 100000000) return (v / 100000000).toFixed(1) + "亿";
  if (v >= 10000) return (v / 10000).toFixed(1) + "万";
  return String(v);
}

export function fmtPct(r) {
  if (r === null || r === undefined || Number.isNaN(Number(r))) return "-";
  return (Number(r) * 100).toFixed(1) + "%";
}

export function fmtSec(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
}

export function liveElapsedSec(task) {
  if (!task) return 0;
  const stored = Number(task.elapsed_seconds || 0);
  if (ACTIVE_SET.has(task.status) && task.status !== "QUEUED" && task.started_at) {
    const startedMs = Date.parse(task.started_at);
    if (Number.isFinite(startedMs)) {
      const live = Math.max(0, (Date.now() - startedMs) / 1000);
      return Math.round(Math.max(stored, live));
    }
  }
  return Math.round(stored);
}

export function activeStatusLabel(task) {
  if (!task) return "";
  if (task.status === "TRANSCRIBING" && task.progress_detail && String(task.progress_detail).includes("%")) {
    return String(task.progress_detail);
  }
  return (STATUS_MAP[task.status] && STATUS_MAP[task.status][0]) || task.status;
}

export function shortContentStyle(s) {
  let t = String(s || "").replace(/[（(][^）)]*[）)]/g, "").trim();
  if (t.length > 10 && t.includes("/")) {
    const parts = t.split("/").map((x) => x.trim()).filter(Boolean);
    if (parts[0] && parts[0].length <= 10) t = parts[0];
  }
  return t.length > 12 ? t.slice(0, 12) : t;
}
