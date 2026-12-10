import { $, toast } from "./state.js";

let mermaidLoaderPromise = null;

export function loadMermaid() {
  if (mermaidLoaderPromise) return mermaidLoaderPromise;
  mermaidLoaderPromise = new Promise((resolve, reject) => {
    const initAndResolve = (m) => {
      m.initialize({
        startOnLoad: false,
        theme: "base",
        securityLevel: "strict",
        fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif',
        flowchart: {
          useMaxWidth: false,
          htmlLabels: true,
          curve: "basis",
          nodeSpacing: 34,
          rankSpacing: 46,
          padding: 15,
          wrappingWidth: 190,
        },
        sequence: { useMaxWidth: false },
        themeVariables: {
          darkMode: true,
          fontSize: "15px",
          background: "#0b1220",
          mainBkg: "#16233b",
          primaryColor: "#16233b",
          primaryTextColor: "#f1f5f9",
          primaryBorderColor: "#38bdf8",
          secondaryColor: "#1f1d45",
          secondaryTextColor: "#f1f5f9",
          secondaryBorderColor: "#a78bfa",
          tertiaryColor: "#102826",
          tertiaryTextColor: "#e2e8f0",
          tertiaryBorderColor: "#2dd4bf",
          lineColor: "#60a5fa",
          edgeLabelBackground: "#0f172a",
          clusterBkg: "#0f172a",
          clusterBorder: "#334155",
          textColor: "#f1f5f9",
        },
        themeCSS: `
          .node rect, .node polygon, .node circle { rx: 10px; ry: 10px; stroke-width: 1.6px !important; }
          .nodeLabel, .label { font-size: 14.5px !important; font-weight: 500; line-height: 1.45 !important; }
          .edgePath .path { stroke-width: 1.8px !important; }
          .arrowheadPath { fill: #60a5fa !important; stroke: #60a5fa !important; }
        `,
      });
      resolve(m);
    };

    if (window.mermaid) {
      initAndResolve(window.mermaid);
      return;
    }

    const script = document.createElement("script");
    script.src = "/vendor/mermaid.min.js";
    script.async = true;
    const timer = setTimeout(() => {
      script.remove();
      reject(new Error("Mermaid 加载超时"));
    }, 12000);
    script.onload = () => {
      clearTimeout(timer);
      if (window.mermaid) initAndResolve(window.mermaid);
      else reject(new Error("Mermaid 全局对象缺失"));
    };
    script.onerror = () => {
      clearTimeout(timer);
      script.remove();
      reject(new Error("Mermaid 脚本加载失败"));
    };
    document.head.appendChild(script);
  }).catch((err) => {
    mermaidLoaderPromise = null;
    throw err;
  });
  return mermaidLoaderPromise;
}

const mmdView = { scale: 1, x: 0, y: 0, dragging: false, startX: 0, startY: 0, baseX: 0, baseY: 0, rawSvg: "" };

function applyMmdTransform() {
  const c = $("mmdCanvas");
  if (c) c.style.transform = `translate(${mmdView.x}px, ${mmdView.y}px) scale(${mmdView.scale})`;
  const lbl = $("mmdZoomLabel");
  if (lbl) lbl.textContent = `${Math.round(mmdView.scale * 100)}%`;
}

function fitMmdToViewport() {
  const vp = $("mmdViewport");
  const svg = $("mmdCanvas")?.querySelector("svg");
  if (!vp || !svg) return;
  const vw = Math.max(200, vp.clientWidth - 48);
  const vh = Math.max(200, vp.clientHeight - 48);
  const rect = svg.getBoundingClientRect();
  const natW = rect.width / (mmdView.scale || 1) || parseFloat(svg.getAttribute("width")) || 800;
  const natH = rect.height / (mmdView.scale || 1) || parseFloat(svg.getAttribute("height")) || 400;
  const fit = Math.min(vw / natW, vh / natH, 1.8);
  mmdView.scale = Math.max(0.35, Math.min(2.5, Math.round(fit * 100) / 100));
  mmdView.x = 0;
  mmdView.y = 0;
  applyMmdTransform();
}

export function openMermaidLightbox(svgEl) {
  if (!svgEl) return;
  const canvas = $("mmdCanvas");
  if (!canvas) return;
  mmdView.rawSvg = svgEl.outerHTML;

  // Rewrite SVG IDs on the lightbox clone so marker/style IDs never collide with inline diagrams
  const clone = svgEl.cloneNode(true);
  const idMap = new Map();
  const suffix = `-lb-${Date.now().toString(36)}`;
  clone.querySelectorAll("[id]").forEach((el) => {
    const oldId = el.getAttribute("id");
    if (oldId) {
      const nextId = `${oldId}${suffix}`;
      idMap.set(oldId, nextId);
      el.setAttribute("id", nextId);
    }
  });
  if (clone.getAttribute("id")) {
    const oldRoot = clone.getAttribute("id");
    const nextRoot = `${oldRoot}${suffix}`;
    idMap.set(oldRoot, nextRoot);
    clone.setAttribute("id", nextRoot);
  }
  if (idMap.size) {
    let html = clone.outerHTML;
    for (const [oldId, nextId] of idMap.entries()) {
      const escaped = oldId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      html = html
        .replace(new RegExp(`url\\(#${escaped}\\)`, "g"), `url(#${nextId})`)
        .replace(new RegExp(`#${escaped}\\b`, "g"), `#${nextId}`);
    }
    canvas.innerHTML = html;
  } else {
    canvas.innerHTML = "";
    canvas.appendChild(clone);
  }

  mmdView.scale = 1;
  mmdView.x = 0;
  mmdView.y = 0;
  applyMmdTransform();
  $("mermaidModal").classList.add("open");
  requestAnimationFrame(() => fitMmdToViewport());
}

export function closeMermaidLightbox() {
  $("mermaidModal")?.classList.remove("open");
}

export function initMermaidLightbox() {
  const vp = $("mmdViewport");
  if (!vp) return;
  const setZoom = (next) => {
    mmdView.scale = Math.max(0.25, Math.min(3.2, Math.round(next * 100) / 100));
    applyMmdTransform();
  };
  $("btnMmdZoomIn").onclick = () => setZoom(mmdView.scale * 1.2);
  $("btnMmdZoomOut").onclick = () => setZoom(mmdView.scale / 1.2);
  $("btnMmdFit").onclick = fitMmdToViewport;
  $("btnMmdReset").onclick = () => {
    mmdView.scale = 1;
    mmdView.x = 0;
    mmdView.y = 0;
    applyMmdTransform();
  };
  $("btnMmdClose").onclick = closeMermaidLightbox;
  $("mermaidModal").onclick = (ev) => {
    if (ev.target === $("mermaidModal")) closeMermaidLightbox();
  };
  $("btnMmdDownload").onclick = () => {
    if (!mmdView.rawSvg) return;
    const blob = new Blob([mmdView.rawSvg], { type: "image/svg+xml;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `diagram_${Date.now()}.svg`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1500);
  };
  vp.addEventListener(
    "wheel",
    (ev) => {
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
      setZoom(mmdView.scale * factor);
    },
    { passive: false }
  );
  vp.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0) return;
    mmdView.dragging = true;
    mmdView.startX = ev.clientX;
    mmdView.startY = ev.clientY;
    mmdView.baseX = mmdView.x;
    mmdView.baseY = mmdView.y;
    vp.classList.add("dragging");
    vp.setPointerCapture(ev.pointerId);
  });
  vp.addEventListener("pointermove", (ev) => {
    if (!mmdView.dragging) return;
    mmdView.x = mmdView.baseX + (ev.clientX - mmdView.startX);
    mmdView.y = mmdView.baseY + (ev.clientY - mmdView.startY);
    applyMmdTransform();
  });
  const endDrag = () => {
    mmdView.dragging = false;
    vp.classList.remove("dragging");
  };
  vp.addEventListener("pointerup", endDrag);
  vp.addEventListener("pointercancel", endDrag);
  vp.addEventListener("dblclick", () => {
    if (Math.abs(mmdView.scale - 1.5) < 0.15) fitMmdToViewport();
    else {
      mmdView.scale = 1.5;
      mmdView.x = 0;
      mmdView.y = 0;
      applyMmdTransform();
    }
  });
}

export async function hydrateRichBlocks(container) {
  if (!container) return;
  container.querySelectorAll(".btn-copy-code").forEach((btn) => {
    btn.onclick = async () => {
      const codeEl = btn.closest(".code-block")?.querySelector("pre code");
      if (!codeEl) return;
      try {
        await navigator.clipboard.writeText(codeEl.textContent || "");
        const old = btn.textContent;
        btn.textContent = "已复制";
        setTimeout(() => {
          btn.textContent = old;
        }, 1400);
      } catch {
        toast("复制失败，请手动选中复制");
      }
    };
  });

  const cards = Array.from(container.querySelectorAll(".mermaid-card"));
  if (!cards.length) return;
  cards.forEach((card) => {
    const toggleBtn = card.querySelector(".btn-toggle-mmd");
    const zoomBtn = card.querySelector(".btn-zoom-mmd");
    const stage = card.querySelector(".mermaid-stage");
    const srcPre = card.querySelector(".mermaid-src");
    if (toggleBtn && srcPre) {
      toggleBtn.onclick = () => {
        const shown = srcPre.style.display !== "none";
        srcPre.style.display = shown ? "none" : "block";
        toggleBtn.textContent = shown ? "源码" : "隐藏源码";
      };
    }
    const openZoom = () => {
      const svg = stage?.querySelector("svg");
      if (svg) openMermaidLightbox(svg);
    };
    if (zoomBtn) zoomBtn.onclick = openZoom;
    if (stage) stage.onclick = openZoom;
  });

  try {
    const mermaid = await loadMermaid();
    for (const card of cards) {
      const srcEl = card.querySelector(".mermaid-src code");
      const stage = card.querySelector(".mermaid-stage");
      if (!srcEl || !stage) continue;
      const def = (srcEl.textContent || "").trim();
      if (!def) continue;
      try {
        const renderId = `mmd-svg-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const { svg } = await mermaid.render(renderId, def);
        if (!card.isConnected) return;
        stage.innerHTML = svg;
      } catch {
        // Keep graceful raw source fallback visible if diagram syntax fails
      }
    }
  } catch {
    // Offline / script load failure: keep clean fallback source block
  }
}
