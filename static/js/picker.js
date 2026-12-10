import { $, ACTIVE_SET, api, esc, state, toast } from "./state.js";

const COLLECTION_URL_RE =
  /(?:space\.bilibili\.com\/\d+\/(?:channel\/(?:collectiondetail|seriesdetail)|lists\/\d+|favlist)|(?:www\.)?bilibili\.com\/(?:medialist\/(?:detail|play)\/ml\d+|list\/(?:ml\d+|\d+)))/i;

const pickerState = {
  open: false,
  loading: false,
  data: null,
  activeGroupKey: "",
  selectedByGroup: new Map(),
  filterText: "",
  reqSeq: 0,
  onSubmitted: null,
};

export function looksLikeCollectionUrl(raw) {
  return COLLECTION_URL_RE.test(String(raw || ""));
}

function itemKey(item) {
  return `${item.bvid}#${item.part || 1}`;
}

function currentGroup() {
  if (!pickerState.data || !Array.isArray(pickerState.data.groups)) return null;
  return (
    pickerState.data.groups.find((g) => g.key === pickerState.activeGroupKey) ||
    pickerState.data.groups[0] ||
    null
  );
}

function getSelectedSet(groupKey) {
  if (!pickerState.selectedByGroup.has(groupKey)) {
    pickerState.selectedByGroup.set(groupKey, new Set());
  }
  return pickerState.selectedByGroup.get(groupKey);
}

function isItemDoneOrActive(item) {
  const st = item?.existing_task?.status;
  return st === "SUCCEEDED" || ACTIVE_SET.has(st);
}

function filteredItems(group) {
  if (!group) return [];
  const q = pickerState.filterText.trim().toLowerCase();
  if (!q) return group.items || [];
  return (group.items || []).filter(
    (it) =>
      String(it.title || "").toLowerCase().includes(q) ||
      String(it.badge || "").toLowerCase().includes(q) ||
      String(it.bvid || "").toLowerCase().includes(q)
  );
}

function updatePickerFooter() {
  const group = currentGroup();
  const selSet = group ? getSelectedSet(group.key) : new Set();
  const count = selSet.size;
  const countEl = $("pickerSelectedCount");
  if (countEl) {
    const total = group ? (group.items || []).length : 0;
    countEl.textContent = count > 0 ? `已选 ${count} / ${total} 项` : `未选择（共 ${total} 项）`;
  }
  const submitBtn = $("btnPickerSubmit");
  if (submitBtn) {
    submitBtn.disabled = pickerState.loading || count === 0;
    submitBtn.textContent = count > 0 ? `批量提交 (${count})` : "批量提交";
  }
}

function renderPickerBody() {
  const tabsEl = $("pickerTabs");
  const toolbarEl = $("pickerToolbar");
  const listEl = $("pickerList");
  const subtitleEl = $("pickerSubtitle");

  if (pickerState.loading) {
    if (subtitleEl) subtitleEl.textContent = "正在向 B 站请求分 P / 合集目录...";
    if (tabsEl) tabsEl.style.display = "none";
    if (toolbarEl) toolbarEl.style.display = "none";
    if (listEl) listEl.innerHTML = '<div class="empty" style="padding:36px 0;">解析中...</div>';
    updatePickerFooter();
    return;
  }

  const group = currentGroup();
  if (!group) {
    if (tabsEl) tabsEl.style.display = "none";
    if (toolbarEl) toolbarEl.style.display = "none";
    if (listEl) listEl.innerHTML = '<div class="empty" style="padding:36px 0;">未找到可选条目</div>';
    updatePickerFooter();
    return;
  }

  const groups = pickerState.data.groups || [];
  const metaParts = [];
  if (group.title) metaParts.push(group.title);
  if (group.author || pickerState.data.author) metaParts.push(`UP: ${group.author || pickerState.data.author}`);
  if (group.total && group.total > (group.items || []).length) {
    metaParts.push(`已载入 ${group.items.length} / ${group.total} 集`);
  } else {
    metaParts.push(`共 ${(group.items || []).length} 集`);
  }
  if (subtitleEl) subtitleEl.textContent = metaParts.join(" · ");

  if (tabsEl) {
    if (groups.length > 1) {
      tabsEl.style.display = "flex";
      tabsEl.innerHTML = groups
        .map(
          (g) =>
            `<button type="button" class="detail-tab ${g.key === group.key ? "active" : ""}" data-group="${esc(g.key)}">${esc(g.label)}</button>`
        )
        .join("");
      tabsEl.querySelectorAll("[data-group]").forEach((btn) => {
        btn.onclick = () => {
          pickerState.activeGroupKey = btn.dataset.group;
          renderPickerBody();
        };
      });
    } else {
      tabsEl.style.display = "none";
    }
  }

  if (toolbarEl) {
    toolbarEl.style.display = (group.items || []).length > 1 ? "flex" : "none";
    const unsummarizedCount = (group.items || []).filter((it) => !isItemDoneOrActive(it)).length;
    const btnUnsum = $("btnPickerSelectUnsum");
    if (btnUnsum) btnUnsum.textContent = `未总结 (${unsummarizedCount})`;
  }

  const selSet = getSelectedSet(group.key);
  const items = filteredItems(group);
  if (!items.length) {
    listEl.innerHTML = '<div class="empty" style="padding:28px 0;">没有匹配的分集</div>';
    updatePickerFooter();
    return;
  }

  const singleHint =
    group.kind === "single"
      ? '<div class="picker-hint">该视频为单集且未关联 B 站合集，可直接提交总结。</div>'
      : "";

  listEl.innerHTML =
    singleHint +
    items
      .map((it) => {
        const key = itemKey(it);
        const checked = selSet.has(key);
        const ex = it.existing_task;
        let statusTag = "";
        if (ex) {
          if (ACTIVE_SET.has(ex.status)) {
            statusTag = '<span class="badge st-run">进行中</span>';
          } else if (ex.status === "SUCCEEDED") {
            const sc = ex.value_score != null ? ` ★${ex.value_score}` : "";
            statusTag = `<span class="badge st-ok">已总结${esc(sc)}</span>`;
          } else if (ex.status === "FAILED" || ex.status === "TIMED_OUT") {
            statusTag = '<span class="badge st-err">上次失败</span>';
          }
        }
        const curTag = it.is_current && (group.items || []).length > 1 ? '<span class="badge st-pink">当前</span>' : "";
        return `
          <label class="picker-item ${checked ? "checked" : ""}" data-key="${esc(key)}">
            <input type="checkbox" ${checked ? "checked" : ""} />
            <span class="picker-badge">${esc(it.badge || `#${it.index}`)}</span>
            <span class="picker-item-main">
              <span class="picker-item-title">${esc(it.title)}</span>
              <span class="picker-item-meta">
                ${it.duration_str ? `<span>${esc(it.duration_str)}</span>` : ""}
                ${it.author && it.author !== (group.author || pickerState.data.author) ? `<span>${esc(it.author)}</span>` : ""}
              </span>
            </span>
            <span class="picker-item-tags">${curTag}${statusTag}</span>
          </label>`;
      })
      .join("");

  listEl.querySelectorAll(".picker-item").forEach((row) => {
    const key = row.dataset.key;
    const cb = row.querySelector('input[type="checkbox"]');
    cb.onchange = () => {
      if (cb.checked) selSet.add(key);
      else selSet.delete(key);
      row.classList.toggle("checked", cb.checked);
      updatePickerFooter();
    };
  });

  updatePickerFooter();
}

export function closeEpisodePicker() {
  pickerState.open = false;
  pickerState.reqSeq += 1;
  $("pickerModal")?.classList.remove("open");
}

export async function openEpisodePicker(source) {
  const src = String(source || "").trim();
  if (!src) {
    toast("请先粘贴 B 站视频、分 P 或合集链接");
    return;
  }
  const modal = $("pickerModal");
  if (!modal) return;

  pickerState.open = true;
  pickerState.loading = true;
  pickerState.data = null;
  pickerState.activeGroupKey = "";
  pickerState.selectedByGroup = new Map();
  pickerState.filterText = "";
  const filterInput = $("pickerFilterInput");
  if (filterInput) filterInput.value = "";
  const seq = ++pickerState.reqSeq;

  modal.classList.add("open");
  renderPickerBody();

  try {
    const data = await api("/api/bilibili/inspect", {
      method: "POST",
      body: JSON.stringify({ source: src }),
    });
    if (seq !== pickerState.reqSeq || !pickerState.open) return;

    pickerState.data = data;
    pickerState.loading = false;
    pickerState.activeGroupKey = data.default_group || data.groups?.[0]?.key || "";

    // Smart initial selection per group without accidentally queuing huge playlists
    for (const g of data.groups || []) {
      const set = new Set();
      const items = g.items || [];
      if (items.length === 1) {
        set.add(itemKey(items[0]));
      } else {
        const cur = items.find((it) => it.is_current);
        if (cur) {
          set.add(itemKey(cur));
        } else {
          const unsummarized = items.filter((it) => !isItemDoneOrActive(it));
          if (unsummarized.length > 0 && unsummarized.length <= 5) {
            unsummarized.forEach((it) => set.add(itemKey(it)));
          }
        }
      }
      pickerState.selectedByGroup.set(g.key, set);
    }

    renderPickerBody();
  } catch (e) {
    if (seq !== pickerState.reqSeq) return;
    pickerState.loading = false;
    closeEpisodePicker();
    toast(e.message || "解析合集/分 P 失败");
  }
}

export function initEpisodePicker({ onSubmitted } = {}) {
  pickerState.onSubmitted = onSubmitted || null;

  $("btnPickerClose")?.addEventListener("click", closeEpisodePicker);
  $("btnPickerCancel")?.addEventListener("click", closeEpisodePicker);
  $("pickerModal")?.addEventListener("click", (ev) => {
    if (ev.target === $("pickerModal")) closeEpisodePicker();
  });

  $("pickerFilterInput")?.addEventListener("input", (ev) => {
    pickerState.filterText = ev.target.value || "";
    renderPickerBody();
  });

  $("btnPickerSelectAll")?.addEventListener("click", () => {
    const group = currentGroup();
    if (!group) return;
    const sel = getSelectedSet(group.key);
    filteredItems(group).forEach((it) => sel.add(itemKey(it)));
    renderPickerBody();
  });

  $("btnPickerSelectUnsum")?.addEventListener("click", () => {
    const group = currentGroup();
    if (!group) return;
    const sel = getSelectedSet(group.key);
    sel.clear();
    filteredItems(group)
      .filter((it) => !isItemDoneOrActive(it))
      .forEach((it) => sel.add(itemKey(it)));
    renderPickerBody();
  });

  $("btnPickerInvert")?.addEventListener("click", () => {
    const group = currentGroup();
    if (!group) return;
    const sel = getSelectedSet(group.key);
    filteredItems(group).forEach((it) => {
      const k = itemKey(it);
      if (sel.has(k)) sel.delete(k);
      else sel.add(k);
    });
    renderPickerBody();
  });

  $("btnPickerClear")?.addEventListener("click", () => {
    const group = currentGroup();
    if (!group) return;
    getSelectedSet(group.key).clear();
    renderPickerBody();
  });

  $("btnPickerSubmit")?.addEventListener("click", async () => {
    const group = currentGroup();
    if (!group) return;
    const sel = getSelectedSet(group.key);
    const chosen = (group.items || []).filter((it) => sel.has(itemKey(it)));
    if (!chosen.length) return;
    if (chosen.length > 50) {
      toast("单次批量提交最多支持 50 集，请分批勾选");
      return;
    }

    const btn = $("btnPickerSubmit");
    if (btn.disabled) return;
    btn.disabled = true;
    btn.textContent = "提交中...";
    try {
      const res = await api("/api/tasks/batch", {
        method: "POST",
        body: JSON.stringify({
          items: chosen.map((it) => ({
            source: it.url,
            title: it.submit_title || it.title,
            author: it.author || group.author || pickerState.data?.author || null,
            duration_str: it.duration_str || null,
          })),
          prompt: state.config.default_prompt,
          cli: $("cliSelect")?.value || state.config.default_cli,
          model: $("modelInput")?.value.trim() || null,
          reuse_transcript: true,
        }),
      });
      const created = res.created || [];
      const dupes = res.deduplicated || [];
      const failed = res.failed || [];
      const parts = [];
      if (created.length) parts.push(`已入队 ${created.length} 集`);
      if (dupes.length) parts.push(`复用进行中 ${dupes.length} 集`);
      if (failed.length) parts.push(`失败 ${failed.length} 集`);
      toast(parts.join(" · ") || "提交完成");

      const srcEl = $("sourceInput");
      if (srcEl && (created.length || dupes.length)) srcEl.value = "";
      closeEpisodePicker();
      const firstTask = created[0] || dupes[0] || null;
      if (pickerState.onSubmitted) {
        await pickerState.onSubmitted(firstTask ? firstTask.task_id : null);
      }
    } catch (e) {
      toast(e.message || "批量提交失败");
      updatePickerFooter();
    }
  });
}
