import { $, ACTIVE_SET, api, esc, safeHttpUrl, state, toast } from "./state.js";

const COLLECTION_URL_RE =
  /(?:space\.bilibili\.com\/\d+\/(?:channel\/(?:collectiondetail|seriesdetail)|lists\/\d+|favlist)|(?:www\.)?bilibili\.com\/(?:medialist\/(?:detail|play)\/ml\d+|list\/(?:ml\d+|\d+)))/i;

const PAGE_STEP = 100;
const MAX_BATCH_SELECT = 50;

const pickerState = {
  open: false,
  loading: false,
  refreshing: false,
  mode: "inspect", // "inspect" | "watch_later"
  data: null,
  watchLaterCache: null,
  activeGroupKey: "",
  selectedByGroup: new Map(),
  filterText: "",
  renderLimit: PAGE_STEP,
  reqSeq: 0,
  onSubmitted: null,
  onWatchLaterChanged: null,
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

function isItemSucceeded(item) {
  return item?.existing_task?.status === "SUCCEEDED";
}

function filteredItems(group) {
  if (!group) return [];
  const q = pickerState.filterText.trim().toLowerCase();
  if (!q) return group.items || [];
  return (group.items || []).filter(
    (it) =>
      String(it.title || "").toLowerCase().includes(q) ||
      String(it.author || "").toLowerCase().includes(q) ||
      String(it.badge || "").toLowerCase().includes(q) ||
      String(it.bvid || "").toLowerCase().includes(q)
  );
}

function syncWatchLaterStateFromItems(items) {
  state.watchLaterBvids = new Set(items.map((it) => it.bvid).filter(Boolean));
  state.watchLaterAidMap = new Map(
    items.filter((it) => it.bvid && it.aid).map((it) => [it.bvid, it.aid])
  );
  state.watchLaterCount = state.watchLaterBvids.size;
  state.watchLaterSummarizedCount = items.filter(isItemSucceeded).length;
  state.watchLaterPreview = items
    .filter((it) => !isItemDoneOrActive(it))
    .slice(0, 4)
    .map((it) => ({
      bvid: it.bvid,
      index: it.index,
      title: it.title || it.bvid,
      author: it.author || "",
      duration_str: it.duration_str || "",
      cover: it.cover || "",
    }));
  if (pickerState.onWatchLaterChanged) pickerState.onWatchLaterChanged();
}

function updatePickerFooter() {
  const group = currentGroup();
  const selSet = group ? getSelectedSet(group.key) : new Set();
  const count = selSet.size;
  const isWl = pickerState.mode === "watch_later";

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
  const removeBtn = $("btnPickerRemoveWl");
  if (removeBtn) {
    removeBtn.style.display = isWl ? "inline-flex" : "none";
    removeBtn.disabled = pickerState.loading || count === 0;
    removeBtn.textContent = count > 0 ? `移出稍后再看 (${count})` : "移出稍后再看";
  }
}

function renderPickerBody() {
  const isWl = pickerState.mode === "watch_later";
  const titleEl = $("pickerTitle");
  const refreshBtn = $("btnPickerRefresh");
  const tabsEl = $("pickerTabs");
  const toolbarEl = $("pickerToolbar");
  const listEl = $("pickerList");
  const subtitleEl = $("pickerSubtitle");
  const btnDone = $("btnPickerSelectDone");

  if (titleEl) titleEl.textContent = isWl ? "B 站稍后再看" : "合集 / 分 P 选集提交";
  if (refreshBtn) {
    refreshBtn.style.display = isWl ? "inline-flex" : "none";
    refreshBtn.disabled = pickerState.loading || pickerState.refreshing;
    refreshBtn.textContent = pickerState.refreshing ? "同步中…" : "刷新";
  }
  if (btnDone) btnDone.style.display = isWl ? "inline-flex" : "none";

  if (pickerState.loading) {
    if (subtitleEl) {
      subtitleEl.textContent = isWl
        ? "正在同步 B 站稍后再看列表..."
        : "正在向 B 站请求分 P / 合集目录...";
    }
    if (tabsEl) tabsEl.style.display = "none";
    if (toolbarEl) toolbarEl.style.display = "none";
    if (listEl) listEl.innerHTML = '<div class="empty" style="padding:36px 0;">加载中...</div>';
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

  const allItems = group.items || [];
  const groups = pickerState.data.groups || [];
  const metaParts = [];
  if (!isWl && group.title) metaParts.push(group.title);
  if (group.author || pickerState.data.author) metaParts.push(`UP: ${group.author || pickerState.data.author}`);
  if (group.total && group.total > allItems.length) {
    metaParts.push(`已载入 ${allItems.length} / ${group.total} 集`);
  } else {
    metaParts.push(`共 ${allItems.length} 条`);
  }
  if (isWl) {
    const doneCnt = allItems.filter(isItemSucceeded).length;
    if (doneCnt > 0) metaParts.push(`其中已总结 ${doneCnt} 条`);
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
          pickerState.renderLimit = PAGE_STEP;
          renderPickerBody();
        };
      });
    } else {
      tabsEl.style.display = "none";
    }
  }

  if (toolbarEl) {
    toolbarEl.style.display = allItems.length > 1 ? "flex" : "none";
    const unsummarizedCount = allItems.filter((it) => !isItemDoneOrActive(it)).length;
    const btnUnsum = $("btnPickerSelectUnsum");
    if (btnUnsum) btnUnsum.textContent = `未总结 (${unsummarizedCount})`;
    if (btnDone && isWl) {
      const doneCount = allItems.filter(isItemSucceeded).length;
      btnDone.textContent = `已总结 (${doneCount})`;
    }
  }

  const selSet = getSelectedSet(group.key);
  const items = filteredItems(group);
  if (!items.length) {
    listEl.innerHTML = isWl && !allItems.length
      ? '<div class="empty" style="padding:28px 0;">稍后再看列表为空</div>'
      : '<div class="empty" style="padding:28px 0;">没有匹配的条目</div>';
    updatePickerFooter();
    return;
  }

  const singleHint =
    group.kind === "single"
      ? '<div class="picker-hint">该视频为单集且未关联 B 站合集，可直接提交总结。</div>'
      : "";

  const visibleItems = items.slice(0, pickerState.renderLimit);
  const remaining = items.length - visibleItems.length;

  listEl.innerHTML =
    singleHint +
    visibleItems
      .map((it) => {
        const key = itemKey(it);
        const checked = selSet.has(key);
        const ex = it.existing_task;
        let statusTag = "";
        if (ex) {
          if (ACTIVE_SET.has(ex.status)) {
            statusTag = '<span class="badge st-run">进行中</span>';
          } else if (ex.status === "SUCCEEDED") {
            const hasScore = ex.value_score !== null && ex.value_score !== undefined && ex.value_score !== "";
            const scoreBadge = hasScore ? `<span class="badge st-run">★ ${esc(ex.value_score)}/10</span>` : "";
            statusTag = `<span class="badge st-ok">已总结</span>${scoreBadge}`;
          } else if (ex.status === "FAILED" || ex.status === "TIMED_OUT") {
            statusTag = '<span class="badge st-err">上次失败</span>';
          }
        }
        const curTag = it.is_current && allItems.length > 1 ? '<span class="badge st-pink">当前</span>' : "";
        const viewedTag = isWl && it.viewed ? '<span class="badge st-muted">已看</span>' : "";
        const showAuthor = it.author && (isWl || it.author !== (group.author || pickerState.data.author));
        const coverUrl = safeHttpUrl(it.cover);
        const badgeText = it.badge || `#${it.index}`;
        const leadingVisual = coverUrl
          ? `
            <span class="picker-thumb-wrap">
              <img class="picker-thumb" src="${esc(coverUrl)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" />
              <span class="picker-thumb-idx">${esc(badgeText)}</span>
              ${it.duration_str ? `<span class="picker-thumb-dur">${esc(it.duration_str)}</span>` : ""}
            </span>`
          : `<span class="picker-badge">${esc(badgeText)}</span>`;
        const metaPieces = [
          !coverUrl && it.duration_str ? `<span>${esc(it.duration_str)}</span>` : "",
          showAuthor ? `<span>${esc(it.author)}</span>` : "",
          isWl && it.videos > 1 ? `<span>${esc(it.videos)}P</span>` : "",
        ].filter(Boolean);
        return `
          <label class="picker-item ${checked ? "checked" : ""}" data-key="${esc(key)}">
            <input type="checkbox" ${checked ? "checked" : ""} />
            ${leadingVisual}
            <span class="picker-item-main">
              <span class="picker-item-title" title="${esc(it.title)}">${esc(it.title)}</span>
              ${metaPieces.length ? `<span class="picker-item-meta">${metaPieces.join("")}</span>` : ""}
            </span>
            <span class="picker-item-tags">${curTag}${viewedTag}${statusTag}</span>
          </label>`;
      })
      .join("") +
    (remaining > 0
      ? `<button type="button" class="picker-load-more" id="btnPickerLoadMore">加载更多（剩余 ${remaining} 条）</button>`
      : "");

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

  const moreBtn = $("btnPickerLoadMore");
  if (moreBtn) {
    moreBtn.onclick = () => {
      pickerState.renderLimit += PAGE_STEP;
      renderPickerBody();
    };
  }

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
  pickerState.mode = "inspect";
  pickerState.data = null;
  pickerState.activeGroupKey = "";
  pickerState.selectedByGroup = new Map();
  pickerState.filterText = "";
  pickerState.renderLimit = PAGE_STEP;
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

export async function openWatchLaterPicker(forceRefresh = false) {
  const modal = $("pickerModal");
  if (!modal) return;

  const hasWarm = Boolean(!forceRefresh && pickerState.watchLaterCache);
  pickerState.open = true;
  pickerState.mode = "watch_later";
  pickerState.activeGroupKey = "watch_later";
  if (!forceRefresh) {
    pickerState.filterText = "";
    const filterInput = $("pickerFilterInput");
    if (filterInput) filterInput.value = "";
  }
  pickerState.renderLimit = PAGE_STEP;
  const seq = ++pickerState.reqSeq;

  if (hasWarm) {
    pickerState.loading = false;
    pickerState.refreshing = true;
    pickerState.data = pickerState.watchLaterCache;
    pickerState.selectedByGroup = new Map([["watch_later", new Set()]]);
  } else {
    pickerState.loading = true;
    pickerState.refreshing = false;
    pickerState.data = null;
    pickerState.selectedByGroup = new Map();
  }

  modal.classList.add("open");
  renderPickerBody();

  try {
    const data = await api(`/api/bilibili/watch-later?refresh=${forceRefresh ? "true" : "false"}`);
    if (seq !== pickerState.reqSeq || !pickerState.open) return;

    const listEl = $("pickerList");
    const prevScroll = hasWarm && listEl ? listEl.scrollTop : 0;
    const prevSel = getSelectedSet("watch_later");
    const items = data.groups?.[0]?.items || [];
    const validKeys = new Set(items.map(itemKey));
    const keptSel = new Set(Array.from(prevSel).filter((k) => validKeys.has(k)));

    pickerState.watchLaterCache = data;
    pickerState.data = data;
    pickerState.loading = false;
    pickerState.refreshing = false;
    pickerState.activeGroupKey = data.default_group || "watch_later";
    pickerState.selectedByGroup.set(pickerState.activeGroupKey, keptSel);
    syncWatchLaterStateFromItems(items);
    renderPickerBody();
    if (prevScroll > 0 && listEl) listEl.scrollTop = prevScroll;
  } catch (e) {
    if (seq !== pickerState.reqSeq) return;
    pickerState.loading = false;
    pickerState.refreshing = false;
    if (hasWarm) {
      renderPickerBody();
      toast(`后台刷新稍后再看失败：${e.message || "网络异常"}`);
    } else {
      closeEpisodePicker();
      toast(e.message || "获取稍后再看失败");
    }
  }
}

function selectCapped(sel, candidates) {
  sel.clear();
  if (candidates.length > MAX_BATCH_SELECT) {
    candidates.slice(0, MAX_BATCH_SELECT).forEach((it) => sel.add(itemKey(it)));
    toast(`已勾选前 ${MAX_BATCH_SELECT} 项（单次批量操作上限 ${MAX_BATCH_SELECT} 项）`);
  } else {
    candidates.forEach((it) => sel.add(itemKey(it)));
  }
}

export function initEpisodePicker({ onSubmitted, onWatchLaterChanged } = {}) {
  pickerState.onSubmitted = onSubmitted || null;
  pickerState.onWatchLaterChanged = onWatchLaterChanged || null;

  $("btnPickerClose")?.addEventListener("click", closeEpisodePicker);
  $("btnPickerCancel")?.addEventListener("click", closeEpisodePicker);
  $("btnPickerRefresh")?.addEventListener("click", () => {
    if (pickerState.mode === "watch_later" && !pickerState.loading) {
      openWatchLaterPicker(true);
    }
  });
  $("pickerModal")?.addEventListener("click", (ev) => {
    if (ev.target === $("pickerModal")) closeEpisodePicker();
  });

  $("pickerFilterInput")?.addEventListener("input", (ev) => {
    pickerState.filterText = ev.target.value || "";
    pickerState.renderLimit = PAGE_STEP;
    renderPickerBody();
  });

  $("btnPickerSelectAll")?.addEventListener("click", () => {
    const group = currentGroup();
    if (!group) return;
    selectCapped(getSelectedSet(group.key), filteredItems(group));
    renderPickerBody();
  });

  $("btnPickerSelectUnsum")?.addEventListener("click", () => {
    const group = currentGroup();
    if (!group) return;
    selectCapped(
      getSelectedSet(group.key),
      filteredItems(group).filter((it) => !isItemDoneOrActive(it))
    );
    renderPickerBody();
  });

  $("btnPickerSelectDone")?.addEventListener("click", () => {
    const group = currentGroup();
    if (!group) return;
    selectCapped(
      getSelectedSet(group.key),
      filteredItems(group).filter(isItemSucceeded)
    );
    renderPickerBody();
  });

  $("btnPickerInvert")?.addEventListener("click", () => {
    const group = currentGroup();
    if (!group) return;
    const sel = getSelectedSet(group.key);
    const items = filteredItems(group);
    const next = [];
    for (const it of items) {
      if (!sel.has(itemKey(it))) next.push(it);
    }
    selectCapped(sel, next);
    renderPickerBody();
  });

  $("btnPickerClear")?.addEventListener("click", () => {
    const group = currentGroup();
    if (!group) return;
    getSelectedSet(group.key).clear();
    renderPickerBody();
  });

  $("btnPickerRemoveWl")?.addEventListener("click", async () => {
    if (pickerState.mode !== "watch_later") return;
    const group = currentGroup();
    if (!group) return;
    const sel = getSelectedSet(group.key);
    const chosen = (group.items || []).filter((it) => sel.has(itemKey(it)));
    if (!chosen.length) return;
    if (chosen.length > MAX_BATCH_SELECT) {
      toast(`单次最多批量移出 ${MAX_BATCH_SELECT} 条，请分批操作`);
      return;
    }
    if (chosen.length > 5 && !confirm(`确认从 B 站稍后再看中移出这 ${chosen.length} 个视频？`)) {
      return;
    }

    const btn = $("btnPickerRemoveWl");
    if (btn.disabled) return;
    btn.disabled = true;
    btn.textContent = "移出中...";
    try {
      const res = await api("/api/bilibili/watch-later/remove", {
        method: "POST",
        body: JSON.stringify({
          items: chosen.map((it) => ({ bvid: it.bvid, aid: it.aid || null })),
        }),
      });
      const removedBvids = new Set((res.removed || []).map((r) => r.bvid).filter(Boolean));
      const removedAids = new Set((res.removed || []).map((r) => r.aid).filter(Boolean));
      group.items = (group.items || []).filter(
        (it) => !removedBvids.has(it.bvid) && !removedAids.has(it.aid)
      );
      group.items.forEach((it, idx) => {
        it.index = idx + 1;
        it.badge = `#${idx + 1}`;
      });
      group.total = group.items.length;
      sel.clear();
      if (pickerState.watchLaterCache) pickerState.watchLaterCache = pickerState.data;
      syncWatchLaterStateFromItems(group.items);

      const okCnt = (res.removed || []).length;
      const failCnt = (res.failed || []).length;
      const msg = failCnt
        ? `已移出 ${okCnt} 条，失败 ${failCnt} 条`
        : `已从稍后再看移出 ${okCnt} 条`;
      toast(msg);
      renderPickerBody();
    } catch (e) {
      toast(e.message || "移出稍后再看失败");
      updatePickerFooter();
    }
  });

  $("btnPickerSubmit")?.addEventListener("click", async () => {
    const group = currentGroup();
    if (!group) return;
    const sel = getSelectedSet(group.key);
    const chosen = (group.items || []).filter((it) => sel.has(itemKey(it)));
    if (!chosen.length) return;
    if (chosen.length > MAX_BATCH_SELECT) {
      toast(`单次批量提交最多支持 ${MAX_BATCH_SELECT} 集，请分批勾选`);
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

      const submitMode = pickerState.mode;
      const srcEl = $("sourceInput");
      if (submitMode === "inspect" && srcEl && (created.length || dupes.length)) {
        srcEl.value = "";
      }
      const homeSrcEl = $("homeSourceInput");
      if (submitMode === "inspect" && homeSrcEl && (created.length || dupes.length)) {
        homeSrcEl.value = "";
      }
      if (submitMode === "watch_later" && (created.length || dupes.length)) {
        // Optimistically update existing_task in cache so Home preview & modal reflect newly queued items immediately
        const submittedByUrl = new Map(
          [...created, ...dupes].map((t) => [t.bvid, t])
        );
        for (const it of group.items || []) {
          const matched = submittedByUrl.get(it.bvid);
          if (matched) {
            it.existing_task = {
              task_id: matched.task_id,
              status: matched.status,
              value_score: null,
              content_style: "",
            };
          }
        }
        if (pickerState.watchLaterCache) pickerState.watchLaterCache = pickerState.data;
        syncWatchLaterStateFromItems(group.items || []);
      }
      closeEpisodePicker();
      const firstTask = created[0] || dupes[0] || null;
      if (pickerState.onSubmitted) {
        await pickerState.onSubmitted(firstTask ? firstTask.task_id : null, submitMode);
      }
    } catch (e) {
      toast(e.message || "批量提交失败");
      updatePickerFooter();
    }
  });
}
