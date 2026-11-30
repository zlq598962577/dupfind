/* 结果页：概览、类型 chips、排序 / 筛选 / 搜索、组卡与选择。 */

import {
  $, el, button, toast, formatBytes, formatTime, formatAge, basename, copyText, parseSize,
} from "./dom.js";
import { api } from "./api.js";
import {
  BIG_ITEM_BYTES, DISPOSAL_TEXT, KEEP_TEXT, MAX_BATCH_GROUPS, OTHER_CATEGORIES,
  PAGE_SIZE, STATUS_TEXT, gateMessage, hasReport, matchesCategory, state,
} from "./state.js";
import { syncSelectionBar } from "./disposal.js";
import { reloadReport } from "./reports.js";

/** 结果页顶部的 5 个主类型 chip；「程序数据」默认不显示，走横幅切换。 */
const TYPE_CHIPS = [
  { key: "all", label: "全部" },
  { key: "image", label: "图片" },
  { key: "document", label: "文档" },
  { key: "video", label: "视频" },
  { key: "audio", label: "音频" },
  { key: "other", label: "其他" },
  { key: "program", label: "程序数据" },
];

export function resetFilters() {
  state.status = "all";
  state.category = "all";
  state.disposal = "pending";
  state.search = "";
  state.minSavings = 0;
  state.sort = "savings";
  state.visible = PAGE_SIZE;
  state.openGroups.clear();
  state.selected.clear();
  $("searchInput").value = "";
  $("minSavingsInput").value = "";
  $("sortSelect").value = "savings";
  syncSegment("#statusFilter", "status", state.status);
  syncSegment("#disposalFilter", "disposal", state.disposal);
  syncSelectionBar();
}

function syncSegment(selector, dataKey, value) {
  document.querySelectorAll(`${selector} .segment`).forEach((node) => {
    node.classList.toggle("active", node.dataset[dataKey] === value);
  });
}

// ---------- 概览 ----------

function groupCategoryCounts() {
  const counts = new Map();
  (state.view ? state.view.groups : []).forEach((group) => {
    counts.set(group.category, (counts.get(group.category) || 0) + 1);
  });
  return counts;
}

function renderOverview() {
  const summary = (state.view && state.view.summary) || {};
  $("overviewGroups").textContent = String(summary.groups != null ? summary.groups : "—");
  $("overviewSavings").textContent = formatBytes(summary.savingsBytes || 0);
  // 产品决策：只留一个主数字。summary.savingsBytes 只累加「待处理」的确认组
  // （后端 report_view 已处置/已忽略的组不再计入），所以这里必须写「还能清理」；
  // 写成「清空隔离区后可释放」会在处置完 10 组后显示 0 B，而隔离区里其实堆着几十 GB。
  $("overviewSavingsLabel").textContent = "还能清理";

  const note = $("overviewNote");
  note.replaceChildren();
  if (!state.view) {
    note.append(el("span", "hint", "选择一份结果后显示概览。"));
  } else {
    const scan = state.view.scan || {};
    // 时效常驻：用户第一眼要知道这份结果有多旧（24 小时后就不能清理了）
    const parts = [`扫描于 ${formatTime(scan.startedAt)}（${formatAge(scan.startedAt)}）`];
    if (scan.filesScanned != null) parts.push(`查看 ${scan.filesScanned} 个文件`);
    note.append(el("span", "hint", parts.join(" · ")));
    if (state.view.coverage == null) {
      note.append(el("span", "tag tag-suggest", "旧结果没有覆盖记录"));
    }
  }

  const chips = $("typeChips");
  chips.replaceChildren();
  const counts = groupCategoryCounts();
  // 计数必须与 matchesCategory 同一口径：「全部」= 用户文件类别（不含
  // 代码/配置/程序），否则 chip 上写 132 而列表只出 67，用户会以为丢组了。
  const userGroups = (state.view && state.view.summary && state.view.summary.userGroups) || 0;
  const programGroups = Math.max(0, ((state.view && state.view.summary && state.view.summary.groups) || 0) - userGroups);
  TYPE_CHIPS.forEach((chip) => {
    let count = 0;
    if (chip.key === "all") {
      count = userGroups;
    } else if (chip.key === "program") {
      count = programGroups;
    } else if (chip.key === "other") {
      OTHER_CATEGORIES.forEach((key) => {
        count += counts.get(key) || 0;
      });
    } else {
      count = counts.get(chip.key) || 0;
    }
    const node = el("button", "chip");
    node.type = "button";
    node.classList.toggle("active", state.category === chip.key);
    node.append(el("span", null, chip.label));
    if (chip.key !== "all" || count) node.append(el("span", "chip-count", String(count)));
    node.addEventListener("click", () => setCategory(chip.key));
    chips.append(node);
  });
}

function setCategory(value) {
  state.category = value;
  state.visible = PAGE_SIZE;
  pruneSelection();
  renderResults();
}

// ---------- 过滤与排序 ----------

function groupMatchesDisposal(group) {
  const value = group.disposalState || "pending";
  if (state.disposal === "all") return true;
  if (state.disposal === "pending") return value === "pending" || value === "partial";
  return value === state.disposal;
}

function groupMatchesSearch(group, keyword) {
  if (!keyword) return true;
  return group.files.some(
    (file) => file.path.toLowerCase().includes(keyword) || file.name.toLowerCase().includes(keyword)
  );
}

function sortGroups(groups) {
  const sorted = groups.slice();
  switch (state.sort) {
    case "size":
      sorted.sort((a, b) => b.size - a.size || a.id - b.id);
      break;
    case "mtime": {
      const newest = (group) => Math.max(0, ...group.files.map((file) => (file.mtime ? Date.parse(file.mtime) : 0)));
      sorted.sort((a, b) => newest(b) - newest(a) || a.id - b.id);
      break;
    }
    case "name":
      sorted.sort((a, b) => (a.files[0].name || "").localeCompare(b.files[0].name || "", "zh-CN") || a.id - b.id);
      break;
    case "files":
      sorted.sort((a, b) => b.files.length - a.files.length || a.id - b.id);
      break;
    default:
      // 默认按释放空间降序：后端 build_view 已按此排序，这里显式再排一次，
      // 保证切换其它排序后切回来仍然是同一个口径
      sorted.sort((a, b) => b.savingsBytes - a.savingsBytes || b.size - a.size || a.id - b.id);
  }
  return sorted;
}

export function filteredGroups() {
  if (!hasReport()) return [];
  const keyword = state.search.trim().toLowerCase();
  const groups = state.view.groups.filter((group) => {
    if (state.status !== "all" && group.status !== state.status) return false;
    if (!matchesCategory(group.category, state.category)) return false;
    if (!groupMatchesDisposal(group)) return false;
    if (group.savingsBytes < state.minSavings) return false;
    return groupMatchesSearch(group, keyword);
  });
  return sortGroups(groups);
}

/** 可勾选处置：确认组、至少两个物理簇、未处置/未忽略，且门禁允许清理。 */
/** 按当前保留策略要移走的文件数；removalCounts 缺失时退回「总数 - 1 个物理簇」。 */
function removalCountFor(group) {
  const counts = group.removalCounts || {};
  return counts[state.keep] != null ? counts[state.keep] : Math.max(0, group.files.length - 1);
}

export function isDisposable(group) {
  if (!state.capabilities || !state.capabilities.canApply) return false;
  const disposalState = group.disposalState || "pending";
  if (disposalState === "handled" || disposalState === "ignored") return false;
  return group.status === "confirmed" && group.physicalCount >= 2;
}

export function selectedGroups() {
  if (!state.view) return [];
  // 只算「现在仍可处置」的组：门禁关闭或组已处置/忽略后，残留的 id
  // 不能再撑起操作栏，否则用户点下去只会被后端拒绝。
  return state.view.groups.filter((group) => state.selected.has(group.id) && isDisposable(group));
}

/** 过滤条件变化后把看不见的组从选择里摘掉，绝不处置屏幕外的组。 */
export function pruneSelection() {
  if (state.selected.size === 0) return;
  const visible = new Set(filteredGroups().map((group) => group.id));
  let dropped = 0;
  state.selected.forEach((id) => {
    if (!visible.has(id)) {
      state.selected.delete(id);
      dropped += 1;
    }
  });
  if (dropped > 0) toast(`已取消 ${dropped} 个不在当前筛选内的勾选`);
}

export function selectionStats() {
  const groups = selectedGroups();
  let files = 0;
  let bytes = 0;
  groups.forEach((group) => {
    files += removalCountFor(group);
    bytes += group.savingsBytes;
  });
  return { groups: groups.length, files, bytes };
}

export function toggleSelection(groupId, checked) {
  if (checked) {
    if (state.selected.size >= MAX_BATCH_GROUPS && !state.selected.has(groupId)) {
      toast(`一次最多 ${MAX_BATCH_GROUPS} 组，请分批处理`, true);
      return false;
    }
    state.selected.add(groupId);
  } else {
    state.selected.delete(groupId);
  }
  syncSelectionBar();
  return true;
}

/**
 * 把当前筛选结果里可处置的组加入清单，最多 limit 组。
 *
 * 只取「尚未选中」的：连点「当前筛选前 10 组」应该一批批往后加，
 * 而不是每次都把同样的前 10 组再选一遍（看起来毫无反应）。
 */
export function selectFiltered(limit) {
  if (!hasReport()) return;
  const pool = filteredGroups().filter(isDisposable).filter((group) => !state.selected.has(group.id));
  const targets = pool.slice(0, limit || pool.length);
  let added = 0;
  let capped = false;
  targets.forEach((group) => {
    if (state.selected.size >= MAX_BATCH_GROUPS) {
      capped = true;
      return;
    }
    state.selected.add(group.id);
    added += 1;
  });
  renderResults();
  if (added === 0) {
    const remaining = filteredGroups().filter(isDisposable).length;
    toast(
      remaining > 0
        ? `剩下的 ${remaining} 组已经都在清单里了`
        : "当前筛选结果里没有可勾选的组（确认组、未处置、未忽略）"
    );
  } else if (capped) {
    toast(`已加入 ${added} 组，已达一次 ${MAX_BATCH_GROUPS} 组上限`);
  } else {
    toast(`已加入 ${added} 组`);
  }
}

// ---------- 组卡 ----------

/**
 * 把组内文件按物理簇分组。
 *
 * 后端视图目前不返回 fileId / clusters（M4-B2 未交付），所以这里只能按
 * 路径分组 —— 也就是「一个路径一个簇」。同一物理文件的多个硬链接因此会
 * 显示成多行，而不是合并成「1 个物理簇」；但保留/移走的判定来自后端的
 * keepers / removalCounts（后端按 fileId 算），所以数字仍然正确。
 * 等后端补上 clusters 后，这里直接用它即可。
 */
function fileClusters(group) {
  if (Array.isArray(group.clusters) && group.clusters.length > 0) {
    return group.clusters;
  }
  return group.files.map((file) => [file]);
}

function keepPathFor(group) {
  const keepers = group.keepers || {};
  return Object.prototype.hasOwnProperty.call(keepers, state.keep) ? keepers[state.keep] : null;
}

function clusterContains(cluster, path) {
  if (!path) return false;
  const key = path.toLowerCase();
  return cluster.some((file) => file.path.toLowerCase() === key);
}

/** 一次只定位一个文件：请求期间禁用本次按钮，失败给出后端 message。 */
async function revealFile(file, trigger) {
  if (!hasReport()) return;
  trigger.disabled = true;
  try {
    await api("/api/reveal", {
      method: "POST",
      body: { reportPath: state.view.reportPath, path: file.path },
    });
    toast(`已在资源管理器中定位：${file.name || basename(file.path)}`);
  } catch (error) {
    toast(`无法定位：${error.message}`, true);
  } finally {
    trigger.disabled = false;
  }
}

function buildFileRow(file, role) {
  const row = el("div", `file-row role-${role}`);
  const pathCell = el("div", "file-path");
  const code = el("code", null, file.path);
  code.title = file.path;
  pathCell.append(code);
  const tags = el("div", "file-tags");
  if (file.shared) tags.append(el("span", "tag tag-shared", "硬链接"));
  if (file.unstable) tags.append(el("span", "tag tag-unstable", "不稳定"));
  if (tags.children.length > 0) pathCell.append(tags);

  const meta = el("div", "file-meta");
  meta.append(el("span", "file-cell", formatBytes(file.sizeOnDisk != null ? file.sizeOnDisk : file.size)));
  meta.append(el("span", "file-cell", formatTime(file.mtime)));

  const tools = el("div", "file-tools");
  tools.append(button("定位", "ghost-btn tiny", (event) => revealFile(file, event.currentTarget)));
  tools.append(button("复制路径", "ghost-btn tiny", () => copyText(file.path)));

  row.append(pathCell, meta, tools);
  return row;
}

/** 人话判定依据：把 status / 硬链接 / 不稳定翻译成用户能理解的一句话。 */
function evidenceText(group) {
  if (group.status === "confirmed") return "内容相同（已逐字节比对）";
  if (group.status === "suspect") return "只是名字像（内容未核实，不能清理）";
  if (group.status === "shared") return "同一个文件的两个名字（不占额外空间）";
  return STATUS_TEXT[group.status] || group.status;
}

function buildGroupCard(group) {
  const card = el("article", "group");
  const disposalState = group.disposalState || "pending";
  card.dataset.status = group.status;
  card.dataset.disposal = disposalState;
  if (disposalState === "handled" || disposalState === "ignored") card.classList.add("disposed");
  if (state.selected.has(group.id)) card.classList.add("selected");

  const head = el("button", "group-head");
  head.type = "button";
  head.setAttribute("aria-expanded", state.openGroups.has(group.id) ? "true" : "false");

  if (isDisposable(group)) {
    const check = el("input", "group-check");
    check.type = "checkbox";
    check.checked = state.selected.has(group.id);
    check.setAttribute("aria-label", `选择第 ${group.id} 组`);
    check.addEventListener("click", (event) => event.stopPropagation());
    check.addEventListener("change", () => {
      if (!toggleSelection(group.id, check.checked)) check.checked = false;
      card.classList.toggle("selected", check.checked);
    });
    head.append(check);
  } else {
    head.append(el("span", "group-check-spacer"));
  }

  head.append(el("span", `badge badge-${group.status}`, STATUS_TEXT[group.status] || group.status));
  head.append(el("span", "tag tag-category", state.categoryLabels[group.category] || group.category));
  if (disposalState !== "pending") {
    head.append(el("span", `badge badge-${disposalState}`, DISPOSAL_TEXT[disposalState] || disposalState));
  }

  const keepPath = keepPathFor(group);
  const keepName = keepPath ? basename(keepPath) : "";
  const removals = removalCountFor(group);
  const main = el("span", "group-main");
  const title = keepName
    ? `「${keepName}」等 ${group.files.length} 个内容相同的文件`
    : `${group.files.length} 个文件 · 每个 ${formatBytes(group.size)}`;
  main.append(el("span", "group-title", title));
  const sub = el("span", "group-sub");
  if (keepPath) {
    sub.append(document.createTextNode(`保留 ${keepName} · 移走 ${removals} 份 · `));
  }
  sub.append(el("span", "save" + (group.savingsBytes > 0 ? "" : " zero"), `可释放 ${formatBytes(group.savingsBytes)}`));
  main.append(sub);
  head.append(main);

  const metrics = el("span", "group-metrics");
  [
    ["大小", formatBytes(group.size)],
    ["可节省", formatBytes(group.savingsBytes)],
  ].forEach(([label, value]) => {
    const metric = el("span", "metric");
    metric.append(el("span", "metric-label", label));
    metric.append(el("span", "metric-value" + (label === "可节省" ? " save" : ""), value));
    metrics.append(metric);
  });
  head.append(metrics);
  head.append(el("span", "chev", "⌄"));

  const body = el("div", "group-body");
  body.hidden = !state.openGroups.has(group.id);
  body.append(buildEvidence(group, keepPath));

  if (state.openGroups.has(group.id)) {
    body.append(buildSideBySide(group, keepPath));
    body.append(buildGroupFooter(group, disposalState));
  }

  head.addEventListener("click", () => {
    const open = !state.openGroups.has(group.id);
    if (open) state.openGroups.add(group.id);
    else state.openGroups.delete(group.id);
    body.hidden = !open;
    card.classList.toggle("open", open);
    head.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      // 展开时才渲染逐文件表格：几百组同时展开会明显卡顿
      body.replaceChildren();
      body.append(buildEvidence(group, keepPath));
      body.append(buildSideBySide(group, keepPath));
      body.append(buildGroupFooter(group, disposalState));
    }
  });
  if (state.openGroups.has(group.id)) card.classList.add("open");

  card.append(head, body);
  return card;
}

function buildEvidence(group, keepPath) {
  const wrap = el("div", "evidence");
  wrap.append(el("span", "evidence-text", evidenceText(group)));
  if (keepPath) {
    wrap.append(el("span", "evidence-keep", `按「${KEEP_TEXT[state.keep]}」保留：${keepPath}`));
  }
  return wrap;
}

/** 并排「将保留 / 将移走」；硬链接整簇一起展示。 */
function buildSideBySide(group, keepPath) {
  const clusters = fileClusters(group);
  const keep = clusters.find((cluster) => clusterContains(cluster, keepPath)) || clusters[0] || [];
  const others = clusters.filter((cluster) => cluster !== keep);

  const wrap = el("div", "compare");
  const left = el("div", "compare-col keep");
  left.append(el("h4", null, `将保留（${keep.length} 个路径）`));
  keep.forEach((file) => left.append(buildFileRow(file, "keep")));
  if (keep.length === 0) left.append(el("p", "hint", "没有可保留的文件。"));

  const right = el("div", "compare-col remove");
  const removable = group.disposalState === "handled" ? [] : others;
  // 后端视图没有 fileId，这里只能一文件一簇；数量以后端 removalCounts 为准，
  // 否则「移走 1 份」的卡片展开后写「2 个物理簇」会自相矛盾。
  right.append(el("h4", null, `将移走（${removalCountFor(group)} 份）`));
  removable.forEach((cluster) => cluster.forEach((file) => right.append(buildFileRow(file, "remove"))));
  if (group.files.some((file) => file.shared)) {
    right.append(el("p", "hint", "标「硬链接」的路径与保留项是同一份数据，不会单独占用空间。"));
  }
  if (removable.length === 0) {
    right.append(el("p", "hint", group.disposalState === "handled" ? "这一组已经处置过了。" : "没有可移走的副本。"));
  }
  wrap.append(left, right);
  return wrap;
}

function buildGroupFooter(group, disposalState) {
  const wrap = el("div", "group-footer");
  const note = el("p", "note");
  if (disposalState === "handled") {
    note.textContent = "该组已处置：文件已在隔离区，清空隔离区后才真正释放空间。";
  } else if (disposalState === "ignored") {
    note.textContent = "该组已被忽略，不会进入批量处置；点「恢复为待处理」可撤销。";
  } else if (group.status === "shared") {
    note.textContent = "该组为硬链接，不占用额外空间，无需处置。";
  } else if (!isDisposable(group) && group.status === "confirmed") {
    note.textContent = state.capabilities && !state.capabilities.canApply
      ? "当前结果不可清理（见顶部提示）。"
      : "该组没有可移动的重复文件（硬链接或不稳定），无需处置。";
  }
  if (note.textContent) wrap.append(note);

  if (group.disposal) {
    const record = group.disposal;
    const parts = [DISPOSAL_TEXT[disposalState] || disposalState];
    if (record.handledAt) parts.push(formatTime(record.handledAt));
    if (record.movedFiles) parts.push(`移动 ${record.movedFiles} 个文件 · ${formatBytes(record.movedBytes || 0)}`);
    wrap.append(el("p", "note disposal-note", `处置记录：${parts.join(" · ")}`));
  }
  if (group.ignoredFiles > 0) {
    wrap.append(el("p", "note", `另有 ${group.ignoredFiles} 个副本位于已忽略的目录，未计入可节省空间，也不会被处置。`));
  }

  const actions = el("div", "group-actions");
  if (disposalState === "ignored") {
    actions.append(button("恢复为待处理", "secondary-btn small", () => setGroupState(group.id, "pending")));
  } else {
    if ((disposalState === "handled" || disposalState === "partial") && state.capabilities && state.capabilities.canRestore) {
      actions.append(button("还原此组", "secondary-btn small", () => document.dispatchEvent(new CustomEvent("dupfind:restore-group", { detail: { groupId: group.id } }))));
    }
    if (disposalState !== "handled") {
      actions.append(button("忽略此组", "secondary-btn small", () => setGroupState(group.id, "ignored")));
    }
  }
  if (actions.children.length > 0) wrap.append(actions);
  return wrap;
}

async function setGroupState(groupId, nextState) {
  if (!hasReport()) return;
  try {
    await api("/api/report/state", { method: "POST", body: { reportPath: state.view.reportPath, groupId, state: nextState } });
    toast(nextState === "ignored" ? `第 ${groupId} 组已忽略` : `第 ${groupId} 组已恢复为待处理`);
    await reloadReport();
  } catch (error) {
    toast(`状态更新失败：${error.message}`, true);
  }
}

// ---------- 渲染 ----------

function renderBanners() {
  const summary = (state.view && state.view.summary) || {};
  const hidden = summary.hiddenByTypeGroups || 0;
  if (hidden > 0 && state.category === "all") {
    $("typeBannerText").textContent = `另有 ${hidden} 组程序数据（代码 / 配置 / 程序）默认不显示，点「程序数据」可查看`;
    $("typeBanner").hidden = false;
  } else {
    $("typeBanner").hidden = true;
  }

  const disposal = summary.disposal || {};
  const handled = disposal.handled || 0;
  const partial = disposal.partial || 0;
  const ignored = disposal.ignored || 0;
  $("stateBannerText").textContent = `已处置 ${handled} 组 · 部分处置 ${partial} 组 · 已忽略 ${ignored} 组`;
  $("stateBanner").hidden = handled + partial + ignored === 0;

  const gate = gateMessage();
  $("gateBannerText").textContent = gate;
  $("gateBanner").hidden = !gate;
}

function renderEmpty(empty) {
  const node = $("emptyState");
  node.hidden = !empty;
  if (!empty) return;
  const title = $("emptyTitle");
  const text = $("emptyText");
  const actions = $("emptyActions");
  actions.replaceChildren();
  if (!hasReport()) {
    title.textContent = state.loadError ? "结果加载失败" : "还没有结果";
    text.textContent = state.loadError || "选择文件夹开始扫描，或在左侧「最近结果」里打开一份结果。";
    actions.append(button("去扫描", "primary-btn", () => document.dispatchEvent(new CustomEvent("dupfind:open-scan"))));
    return;
  }
  const coverage = state.view.coverage;
  title.textContent = "没有匹配的分组";
  text.textContent = "试试切换处置状态 / 类型、放宽结论筛选，或调低最小可节省空间。";
  actions.append(button("重置筛选", "secondary-btn", () => { resetFilters(); renderResults(); }));
  if (coverage && Number(coverage.nameFilteredOut || 0) > 0) {
    actions.append(
      button("看看跳过了什么", "secondary-btn", () => {
        // 覆盖账在扫描视图的完成页里：切过去并把「这次扫描」展开
        document.dispatchEvent(new CustomEvent("dupfind:open-scan-ledger"));
      })
    );
  }
}

export function renderResults() {
  const list = $("groupList");
  list.replaceChildren();
  renderOverview();
  renderBanners();

  if (!hasReport()) {
    $("toolbar").hidden = true;
    $("loadMoreWrap").hidden = true;
    renderEmpty(true);
    syncSelectionBar();
    return;
  }

  $("toolbar").hidden = false;
  renderDirectoryPanel(state.view);
  const groups = filteredGroups();
  $("resultCount").textContent = `${groups.length} 组`;
  updateCounts();

  const visible = groups.slice(0, state.visible);
  visible.forEach((group) => list.append(buildGroupCard(group)));
  renderEmpty(groups.length === 0);
  $("loadMoreWrap").hidden = groups.length <= state.visible;
  $("loadMoreBtn").textContent = `加载更多（剩余 ${Math.max(0, groups.length - state.visible)} 组）`;
  syncSelectionBar();
}

function updateCounts() {
  const summary = (state.view && state.view.summary) || {};
  // 「全部结论」的计数要和默认列表一致：默认只显示用户文件类别，
  // 用 summary.groups（含程序数据）会让 chip 写 50、列表只出 30。
  const counts = {
    all: summary.userGroups != null ? summary.userGroups : summary.groups || 0,
    confirmed: summary.confirmedGroups || 0,
    suspect: summary.suspectGroups || 0,
    shared: summary.sharedGroups || 0,
  };
  document.querySelectorAll("#statusFilter [data-count]").forEach((node) => {
    node.textContent = counts[node.dataset.count] != null ? counts[node.dataset.count] : 0;
  });
  const disposal = summary.disposal || {};
  const disposalCounts = {
    pending: (disposal.pending || 0) + (disposal.partial || 0),
    handled: disposal.handled || 0,
    ignored: disposal.ignored || 0,
    disposalAll: summary.groups || 0,
  };
  document.querySelectorAll("#disposalFilter [data-count]").forEach((node) => {
    const value = disposalCounts[node.dataset.count];
    node.textContent = value != null ? value : 0;
  });
}

// ---------- 目录面板 ----------

async function addIgnoredDir(path) {
  try {
    await api("/api/ignore", { method: "POST", body: { path } });
    toast(`已忽略目录：${path}（之后的扫描也会跳过）`);
    await reloadReport();
  } catch (error) {
    toast(`忽略失败：${error.message}`, true);
  }
}

async function removeIgnoredDir(path) {
  try {
    await api(`/api/ignore?path=${encodeURIComponent(path)}`, { method: "DELETE" });
    toast(`已取消忽略：${path}`);
    await reloadReport();
  } catch (error) {
    toast(`取消失败：${error.message}`, true);
  }
}

function renderDirectoryPanel(view) {
  const panel = $("dirPanel");
  const topDirs = view.topDirs || [];
  const ignored = (view.ignore && view.ignore.directories) || [];
  if (topDirs.length === 0 && ignored.length === 0) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  const list = $("dirList");
  list.replaceChildren();
  const header = el("div", "dir-row dir-head");
  header.append(el("span", "dir-name", "目录"), el("span", "dir-meta", "规模"), el("span", "dir-actions", ""));
  list.append(header);

  topDirs.forEach((entry) => {
    const row = el("div", "dir-row");
    row.append(el("span", "dir-name", entry.dir));
    const meta = el("span", "dir-meta");
    meta.append(document.createTextNode(`${entry.groups} 组 · 可节省 ${formatBytes(entry.savingsBytes)}`));
    if (entry.suggestIgnore) meta.append(el("span", "tag tag-suggest", "建议忽略"));
    row.append(meta);
    const actions = el("span", "dir-actions");
    if (!/^[A-Za-z]:\\?$/.test(entry.path || "")) {
      actions.append(button(entry.suggestIgnore ? "忽略此目录" : "忽略", "ghost-btn small", () => addIgnoredDir(entry.path)));
    }
    row.append(actions);
    list.append(row);
  });

  const ignoredList = $("ignoredList");
  ignoredList.replaceChildren();
  ignoredList.hidden = ignored.length === 0;
  if (ignored.length === 0) return;
  ignoredList.append(el("h4", null, `已忽略的目录（${ignored.length}）`));
  ignored.forEach((entry) => {
    const row = el("div", "dir-row dir-ignored-row");
    row.append(el("span", "dir-name", entry.path));
    row.append(
      el("span", "dir-meta", entry.groups ? `${entry.groups} 组 · 隐藏 ${formatBytes(entry.savingsBytes)}` : "当前结果中没有命中")
    );
    const actions = el("span", "dir-actions");
    actions.append(button("取消忽略", "ghost-btn small", () => removeIgnoredDir(entry.path)));
    row.append(actions);
    ignoredList.append(row);
  });
}

// ---------- 事件 ----------

export function initResults() {
  $("statusFilter").addEventListener("click", (event) => {
    const node = event.target.closest(".segment");
    if (!node) return;
    state.status = node.dataset.status;
    state.visible = PAGE_SIZE;
    syncSegment("#statusFilter", "status", state.status);
    pruneSelection();
    renderResults();
  });

  $("disposalFilter").addEventListener("click", (event) => {
    const node = event.target.closest(".segment");
    if (!node) return;
    state.disposal = node.dataset.disposal;
    state.visible = PAGE_SIZE;
    syncSegment("#disposalFilter", "disposal", state.disposal);
    pruneSelection();
    renderResults();
  });

  $("typeShowAllBtn").addEventListener("click", () => setCategory("program"));
  $("stateShowHandledBtn").addEventListener("click", () => {
    state.disposal = "handled";
    syncSegment("#disposalFilter", "disposal", state.disposal);
    renderResults();
  });
  $("stateShowIgnoredBtn").addEventListener("click", () => {
    state.disposal = "ignored";
    syncSegment("#disposalFilter", "disposal", state.disposal);
    renderResults();
  });
  $("stateRestoreBtn").addEventListener("click", () => {
    document.dispatchEvent(new CustomEvent("dupfind:restore-report"));
  });

  let searchTimer = null;
  $("searchInput").addEventListener("input", (event) => {
    const value = event.target.value;
    if (searchTimer) clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.search = value;
      state.visible = PAGE_SIZE;
      pruneSelection();
      renderResults();
    }, 200);
  });

  $("minSavingsInput").addEventListener("input", () => {
    const node = $("minSavingsInput");
    try {
      state.minSavings = parseSize(node.value);
      node.classList.remove("invalid");
      node.title = "";
    } catch (error) {
      // 非法值不能静默归零：预览会用这个字符串发请求，服务端回 422。
      // 标红并保留旧阈值，让用户知道输入没被接受。
      node.classList.add("invalid");
      node.title = error.message;
      return;
    }
    state.visible = PAGE_SIZE;
    pruneSelection();
    renderResults();
  });

  $("sortSelect").addEventListener("change", () => {
    state.sort = $("sortSelect").value;
    renderResults();
  });

  $("keepSelect").addEventListener("change", () => {
    state.keep = $("keepSelect").value;
    renderResults();
  });

  $("bigOnlyBtn").addEventListener("click", () => {
    $("minSavingsInput").value = "1MB";
    state.minSavings = BIG_ITEM_BYTES;
    state.visible = PAGE_SIZE;
    pruneSelection();
    renderResults();
  });

  $("resetFiltersBtn").addEventListener("click", () => {
    resetFilters();
    renderResults();
  });

  $("loadMoreBtn").addEventListener("click", () => {
    state.visible += PAGE_SIZE;
    renderResults();
  });

  $("selectPageBtn").addEventListener("click", () => selectFiltered(PAGE_SIZE));
  $("selectTop10Btn").addEventListener("click", () => selectFiltered(10));
  $("clearSelectionBtn").addEventListener("click", () => {
    state.selected.clear();
    renderResults();
  });

  // 排序/保留策略也会影响「将移走」的展示：切换后重排可见组
  document.addEventListener("dupfind:selection-changed", () => {
    if (state.view) renderResults();
  });
}
