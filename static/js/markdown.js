import { esc } from "./state.js";

const CALLOUT_META = {
  note: ["ℹ", "说明"],
  tip: ["💡", "实用建议"],
  important: ["✦", "核心要点"],
  warning: ["⚠", "注意提醒"],
  caution: ["⛔", "风险警示"],
};

export function inlineMd(text) {
  const slots = [];
  const stash = (html) => {
    const idx = slots.length;
    slots.push(html);
    return `\u0000SLOT${idx}\u0000`;
  };
  let s = esc(text).replace(/`([^`]+)`/g, (_, inner) => stash(`<code>${inner}</code>`));
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, href) => {
    const isTs = /^\d{1,2}:\d{2}(?::\d{2})?$/.test(label.trim()) && /(?:\?|&amp;)t=\d+/.test(href);
    const cls = isTs ? ' class="ts-chip"' : "";
    return stash(`<a${cls} href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`);
  });
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/~~([^~]+)~~/g, "<del>$1</del>");
  s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
  s = s.replace(/\u0000SLOT(\d+)\u0000/g, (_, idx) => slots[Number(idx)] || "");
  return s;
}

export function stripMd(text) {
  return String(text || "").replace(/\[([^\]]+)\]\([^)]+\)/g, "$1").replace(/[`*_~]/g, "").trim();
}

export function renderMarkdown(md, opts = {}) {
  const depth = opts.depth || 0;
  const skipNorm = opts.skipTitle ? stripMd(opts.skipTitle).replace(/\s+/g, " ").trim() : "";
  const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
  const out = [];
  const toc = [];
  let i = 0;
  let mermaidSeq = 0;
  let seenBlock = false;

  while (i < lines.length) {
    const line = lines[i];
    const trimmedLine = line.trim();
    const fenceMatch = /^```([^\s`]*)$/.exec(trimmedLine);
    if (fenceMatch && line.trimStart().startsWith("```")) {
      seenBlock = true;
      const lang = (fenceMatch[1] || "").toLowerCase();
      const code = [];
      i++;
      while (i < lines.length && !lines[i].trimStart().startsWith("```")) {
        code.push(lines[i]);
        i++;
      }
      const rawCode = code.join("\n");
      if (lang === "mermaid") {
        const mid = `mmd-${mermaidSeq++}`;
        out.push(
          `<div class="mermaid-card" data-mermaid-id="${mid}">` +
            `<div class="code-hdr">` +
              `<span>Mermaid 图表 · 点击画面可放大平移</span>` +
              `<span style="display:flex;gap:6px;align-items:center;">` +
                `<button type="button" class="sm btn-zoom-mmd">放大查看</button>` +
                `<button type="button" class="sm btn-toggle-mmd">源码</button>` +
              `</span>` +
            `</div>` +
            `<div class="mermaid-stage" title="点击放大查看图表"><pre class="mermaid-fallback"><code>${esc(rawCode)}</code></pre></div>` +
            `<pre class="mermaid-src" style="display:none;margin:0;border:none;border-top:1px solid var(--border);border-radius:0;"><code>${esc(rawCode)}</code></pre>` +
          `</div>`
        );
      } else {
        out.push(
          `<div class="code-block">` +
            `<div class="code-hdr"><span>${esc(lang || "text")}</span><button type="button" class="sm btn-copy-code">复制</button></div>` +
            `<pre><code>${esc(rawCode)}</code></pre>` +
          `</div>`
        );
      }
      i++;
      continue;
    }

    if (/^---+$|^\*\*\*+$/.test(trimmedLine)) {
      seenBlock = true;
      out.push("<hr />");
      i++;
      continue;
    }

    const hm = /^(#{1,4})\s+(.+)$/.exec(line);
    if (hm) {
      const n = hm[1].length;
      const plainText = stripMd(hm[2]);
      if (!seenBlock && depth === 0 && n === 1 && skipNorm && plainText.replace(/\s+/g, " ").trim() === skipNorm) {
        seenBlock = true;
        i++;
        continue;
      }
      seenBlock = true;
      const id = `sec-${toc.length}`;
      if (depth === 0 && n <= 3) toc.push({ id, level: n, text: plainText });
      out.push(`<h${n}${depth === 0 ? ` id="${id}"` : ""}>${inlineMd(hm[2])}</h${n}>`);
      i++;
      continue;
    }

    if (line.startsWith(">")) {
      seenBlock = true;
      const rawBq = [];
      while (i < lines.length && lines[i].startsWith(">")) {
        rawBq.push(lines[i].replace(/^>\s?/, ""));
        i++;
      }
      const calloutMatch = /^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:\s+(.*))?$/i.exec((rawBq[0] || "").trim());
      if (calloutMatch) {
        const kind = calloutMatch[1].toLowerCase();
        const [icon, defTitle] = CALLOUT_META[kind] || ["ℹ", kind.toUpperCase()];
        const customTitle = (calloutMatch[2] || "").trim();
        const bodyLines = rawBq.slice(1).filter((l, idx, arr) => !(idx === 0 && !l.trim() && arr.length > 1));
        const innerHtml = depth < 2
          ? renderMarkdown(bodyLines.join("\n"), { depth: depth + 1 }).html
          : bodyLines.map((l) => inlineMd(l)).join("<br />");
        out.push(
          `<div class="callout callout-${kind}">` +
            `<div class="callout-title"><span>${icon}</span><span>${inlineMd(customTitle || defTitle)}</span></div>` +
            `<div class="callout-body">${innerHtml}</div>` +
          `</div>`
        );
      } else {
        const innerHtml = depth < 2
          ? renderMarkdown(rawBq.join("\n"), { depth: depth + 1 }).html
          : rawBq.map((l) => inlineMd(l)).join("<br />");
        out.push(`<blockquote>${innerHtml}</blockquote>`);
      }
      continue;
    }

    if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      seenBlock = true;
      const splitRow = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const headers = splitRow(line);
      const aligns = splitRow(lines[i + 1]).map((sep) => {
        const s = sep.trim();
        if (s.startsWith(":") && s.endsWith(":")) return "center";
        if (s.endsWith(":")) return "right";
        return "left";
      });
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        rows.push(splitRow(lines[i]));
        i++;
      }
      const alignAttr = (idx) => (aligns[idx] && aligns[idx] !== "left" ? ` style="text-align:${aligns[idx]};"` : "");
      out.push(
        `<div class="table-wrap"><table><thead><tr>${headers.map((h, idx) => `<th${alignAttr(idx)}>${inlineMd(h)}</th>`).join("")}</tr></thead><tbody>` +
        rows.map((r) => `<tr>${headers.map((_, idx) => `<td${alignAttr(idx)}>${inlineMd(r[idx] ?? "")}</td>`).join("")}</tr>`).join("") +
        "</tbody></table></div>"
      );
      continue;
    }

    if (/^\s*[-*+]\s+/.test(line)) {
      seenBlock = true;
      const items = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        items.push(`<li>${inlineMd(lines[i].replace(/^\s*[-*+]\s+/, ""))}</li>`);
        i++;
      }
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      seenBlock = true;
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${inlineMd(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
        i++;
      }
      out.push(`<ol>${items.join("")}</ol>`);
      continue;
    }

    if (!line.trim()) {
      i++;
      continue;
    }

    seenBlock = true;
    const para = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(```|#{1,4}\s|>|---+$|\*\*\*+$|\s*[-*+]\s+|\s*\d+\.\s+)/.test(lines[i])
    ) {
      if (lines[i].includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) break;
      para.push(inlineMd(lines[i]));
      i++;
    }
    out.push(`<p>${para.join("<br />")}</p>`);
  }

  return { html: out.join("\n"), toc };
}
