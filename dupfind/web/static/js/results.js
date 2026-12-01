/* 结果页：概览、类型 chips、排序 / 筛选 / 搜索、组卡与选择。 */

import {
  $, el, button, toast, formatBytes, formatTime, formatAge, basename, copyText, parseSize,
  openModal, closeModal,
} from "./dom.js";
import { api } from "./api.js";
import {
  BIG_ITEM_BYTES, DISPOSAL_TEXT, KEEP_TEXT, MAX_BATCH_GROUPS, OTHER_CATEGORIES,
  PAGE_SIZE, PROTECTION_TEXT, STATUS_TEXT, gateMessage, hasReport, matchesCategory, state,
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
  state.keeperChoices.clear();
  state.removeChoices.clear();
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
    const protectedGroups = summary.protectedGroups || 0;
    if (protectedGroups > 0) {
      const tag = el("span", "tag tag-protect", `${protectedGroups} 组含受保护文件，处置时保留`);
      tag.title = "受保护文件不会被移动；含受保护簇的组只移走普通副本";
      note.append(tag);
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

/**
 * 可勾选处置：确认组、至少两个物理簇、未处置/未忽略，且门禁允许清理。
 *
 * ``actionable`` / ``movableClusters`` 是后端唯一依据：保护、隔离区、忽略目录、
 * 硬链接都在里面（M4/M6）。前端**不再自行判断受保护路径** —— 全受保护组的
 * ``movableClusters`` 为 0，绝不能进入批量清单；混合组仍有可移动的普通簇，
 * 可以勾选，由后端强制保留受保护簇、只移走普通副本。
 */
export function isDisposable(group) {
  if (!state.capabilities || !state.capabilities.canApply) return false;
  const disposalState = group.disposalState || "pending";
  if (disposalState === "handled" || disposalState === "ignored") return false;
  // 服务端判定整组不可处置（多份受保护数据、副本全在隔离区等）时绝不提供
  // 勾选：预览只会把它跳过，勾了也只会得到一份空清单。
  if (group.actionable === false) return false;
  if (group.status !== "confirmed" || group.physicalCount < 2) return false;
  // 旧视图没有 movableClusters 时退回物理簇判断，行为与之前一致
  const movable = group.movableClusters != null ? group.movableClusters : group.physicalCount;
  return movable >= 1;
}

/** 组内受保护文件数；后端字段缺失时按文件逐条数。 */
function protectedCount(group) {
  if (group.protectedFiles != null) return group.protectedFiles;
  return (group.files || []).filter((file) => file.protection).length;
}

/**
 * 组内位于基准目录的文件数。
 *
 * 基准目录不是保护：它不阻止清理别处的副本，只标记「这一份是应保留的原件」。
 * 后端 ``referenceFiles`` 缺失时按文件逐条数，与 ``protectedCount`` 同构。
 */
function referenceCount(group) {
  if (group.referenceFiles != null) return group.referenceFiles;
  return (group.files || []).filter((file) => file.reference).length;
}

/** 基准目录名去重（后端给的是目录名，可直接展示）。 */
function referenceSources(group) {
  const names = (group.clusterMeta || []).map((row) => row.reference).filter(Boolean);
  if (names.length === 0) {
    (group.files || []).forEach((file) => {
      if (file.reference) names.push(file.reference);
    });
  }
  return Array.from(new Set(names));
}

/** 基准目录的解释文案：组卡副行、判定依据与预览跳过说明共用。 */
function referenceText(group) {
  const count = referenceCount(group);
  const names = referenceSources(group);
  const where = names.length > 0 ? `：${names.join("、")}` : "";
  if (group.actionable === false && protectedCount(group) === 0) {
    return `组内 ${count} 个文件位于基准目录${where}，整组没有可安全处置的副本。`;
  }
  return `组内 ${count} 个文件位于基准目录${where}，处置时保留基准副本，只移走别处的重复。`;
}

/** 全受保护：有受保护文件且一个可移动的物理簇都没有。 */
function isFullyProtected(group) {
  return protectedCount(group) > 0 && group.movableClusters === 0;
}

/** 后端已判定不能处置的确认组（受保护/隔离区/忽略/硬链接），返回原因。 */
function blockReasonFor(group) {
  if (group.status !== "confirmed") return "";
  if ((group.disposalState || "pending") !== "pending") return "";
  if (group.actionable !== false) return "";
  return group.blockReason || "组内没有可安全处置的副本";
}

/** 受保护文件撞上了哪些保护位置；两个来源都是枚举码，必须翻成中文。 */
function protectionSources(group) {
  const codes = (group.clusterMeta || []).map((row) => row.protected).filter(Boolean);
  if (codes.length === 0) {
    (group.files || []).forEach((file) => {
      if (file.protection) codes.push(file.protection);
    });
  }
  const reasons = codes.map((code) => PROTECTION_TEXT[code] || "受保护位置");
  return Array.from(new Set(reasons));
}

/** 受保护文件的解释文案：默认可见的组卡副行与展开后的判定依据共用。 */
function protectionText(group) {
  const count = protectedCount(group);
  const sources = protectionSources(group);
  const where = sources.length > 0 ? `：${sources.join("、")}` : "";
  if (isFullyProtected(group) || group.actionable === false) {
    return `组内 ${count} 个文件位于受保护位置${where}，不会移动，也无法勾选处置。`;
  }
  return `组内 ${count} 个文件位于受保护位置${where}，处置时保留，只移走普通副本。`;
}

export function selectedGroups() {
  if (!state.view) return [];
  // 只算「现在仍可处置」的组：门禁关闭或组已处置/忽略后，残留的 id
  // 不能再撑起操作栏，否则用户点下去只会被后端拒绝。
  return state.view.groups.filter((group) => state.selected.has(group.id) && isDisposable(group));
}

/**
 * 视图刷新后把已不可处置的组从选择里摘掉。
 *
 * 保护版本、忽略清单、处置状态或门禁都可能让一个组在勾选之后变得不可处置
 * （例如另一处刚把它忽略）。残留的 id 不能继续撑起操作栏——预览只认
 * ``selected``，不清理就会把不可处置组发给后端再被跳过。
 */
export function pruneUnselectable() {
  if (!hasReport() || state.selected.size === 0) return;
  const selectable = new Set(state.view.groups.filter(isDisposable).map((group) => group.id));
  let dropped = 0;
  state.selected.forEach((id) => {
    if (!selectable.has(id)) {
      state.selected.delete(id);
      dropped += 1;
    }
  });
  if (dropped > 0) toast(`已取消 ${dropped} 个不可处置的勾选`);
}

/** 过滤条件变化后把看不见的组从选择里摘掉，绝不处置屏幕外的组。 */
export function pruneSelection() {
  if (state.selected.size === 0 && state.keeperChoices.size === 0 && state.removeChoices.size === 0) return;
  const visible = new Set(filteredGroups().map((group) => group.id));
  let dropped = 0;
  state.selected.forEach((id) => {
    if (!visible.has(id)) {
      state.selected.delete(id);
      dropped += 1;
    }
  });
  // 逐组改选同样随筛选剪枝：屏幕外的组保留着改选，用户切回来时会发现
  // 「自己没改过却选了别的副本」，与勾选残留一样危险。
  let keeperDropped = 0;
  state.keeperChoices.forEach((_, id) => {
    if (!visible.has(id)) {
      state.keeperChoices.delete(id);
      keeperDropped += 1;
    }
  });
  // 逐文件勾选同理：屏幕外的组不能带着「只移走其中一份」的残留进清单。
  let removeDropped = 0;
  state.removeChoices.forEach((_, id) => {
    if (!visible.has(id)) {
      state.removeChoices.delete(id);
      removeDropped += 1;
    }
  });
  if (dropped > 0 || keeperDropped > 0 || removeDropped > 0) {
    const parts = [];
    if (dropped > 0) parts.push(`已取消 ${dropped} 个不在当前筛选内的勾选`);
    if (keeperDropped > 0) parts.push(`已清除 ${keeperDropped} 个逐组保留选择`);
    if (removeDropped > 0) parts.push(`已清除 ${removeDropped} 个逐文件勾选`);
    toast(parts.join("；"));
  }
}

export function selectionStats() {
  const groups = selectedGroups();
  let files = 0;
  let bytes = 0;
  groups.forEach((group) => {
    // 与卡片、预览、执行同一口径：按「当前这把 keeper」算移走数与可释放量。
    files += removalCountFor(group);
    bytes += freedForGroup(group);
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
    // 取消整组勾选 = 这一组不进清单：逐文件勾选一并作废，重新勾选时回到
    // 「整组处置」的默认口径，不会带着用户早已忘记的残留选择。
    state.removeChoices.delete(groupId);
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
        : "当前筛选结果里没有可勾选的组（确认组、未处置、未忽略、无保护拦截）"
    );
  } else if (capped) {
    toast(`已加入 ${added} 组，已达一次 ${MAX_BATCH_GROUPS} 组上限`);
  } else {
    toast(`已加入 ${added} 组`);
  }
}

// ---------- 组卡 ----------

/** 保护类别文案统一来自 state.js（PROTECTION_TEXT），这里不再重复声明。 */

/**
 * 组内物理簇：优先用后端 clusters / clusterMeta（M4 已交付）。
 *
 * 返回 [{ files, meta, index }]，只保留有可见文件的簇。旧报告没有 clusters
 * 时退回「一文件一簇」，meta 为 null，前端不提供逐组改选（不猜保护规则）。
 */
function groupClusters(group) {
  const payload = Array.isArray(group.clusters) ? group.clusters : null;
  const meta = Array.isArray(group.clusterMeta) ? group.clusterMeta : null;
  if (payload) {
    return payload
      .map((files, index) => ({
        files: Array.isArray(files) ? files : [],
        meta: meta && meta[index] ? meta[index] : null,
        index,
      }))
      .filter((cluster) => cluster.files.length > 0);
  }
  return group.files.map((file, index) => ({ files: [file], meta: null, index }));
}

/**
 * 「按全局策略要保留」的路径。
 *
 * 含受保护文件的组必须保留受保护簇（``plan_group`` 的强制规则），
 * ``recommendedKeep`` 与执行同源；无受保护但有基准目录的组必须保留基准簇；
 * 只有都没有时才按用户的 keep 策略取 ``keepers``。前端不自行挑选 keeper，
 * 也不把受保护/基准文件列进「将移走」。
 */
function keepPathFor(group) {
  if (protectedCount(group) > 0) {
    if (group.recommendedKeep) return group.recommendedKeep;
    const meta = (group.clusterMeta || []).find((row) => row.protected);
    if (meta && Array.isArray(meta.paths) && meta.paths.length > 0) return meta.paths[0];
  }
  if (referenceCount(group) > 0) {
    if (group.recommendedKeep) return group.recommendedKeep;
    const meta = (group.clusterMeta || []).find((row) => row.reference);
    if (meta && Array.isArray(meta.paths) && meta.paths.length > 0) return meta.paths[0];
  }
  const keepers = group.keepers || {};
  return Object.prototype.hasOwnProperty.call(keepers, state.keep) ? keepers[state.keep] : null;
}

function clusterIndexFor(clusters, path) {
  if (!path) return -1;
  const key = path.toLowerCase();
  return clusters.findIndex((cluster) => cluster.files.some((file) => file.path.toLowerCase() === key));
}

/**
 * freedByKeeper 的 key 固定是「按最短名称策略在该簇内选出的代表路径」
 * （后端 report_view 的写法），与当前全局策略无关。这里把 key 映射回簇
 * 下标，卡片、抽屉与预览才能共用同一份数字。
 */
function freedByCluster(group, clusters) {
  const map = new Map();
  const freed = group.freedByKeeper || {};
  Object.keys(freed).forEach((path) => {
    const index = clusterIndexFor(clusters, path);
    if (index >= 0) map.set(index, freed[path]);
  });
  return map;
}

/** 与后端 apply.choose_keep 同一套比较键；仅用于显示「这一簇保留哪条路径」。 */
function keeperSortKey(file, mode) {
  const name = file.name || basename(file.path);
  if (mode === "newest") return [file.mtime ? Date.parse(file.mtime) : 0, file.path];
  return [String(file.normalizedName || name).length, name.length, name.toLowerCase(), file.path.toLowerCase()];
}

function compareKeys(a, b) {
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] < b[i]) return -1;
    if (a[i] > b[i]) return 1;
  }
  return 0;
}

/**
 * 簇内代表路径：与预览返回的 keepPath 用同一条规则（shortest 取最小、
 * newest 取最大），避免「卡片说保留 A、预览说保留 B」这种同簇不同名的错觉。
 */
function representativePath(files, mode) {
  if (!files || files.length === 0) return null;
  const pickMax = mode === "newest";
  let best = files[0];
  let bestKey = keeperSortKey(best, mode);
  files.slice(1).forEach((file) => {
    const key = keeperSortKey(file, mode);
    const cmp = compareKeys(key, bestKey);
    if ((pickMax && cmp > 0) || (!pickMax && cmp < 0)) {
      best = file;
      bestKey = key;
    }
  });
  return best.path;
}

/**
 * 解析「当前这把 keeper」：逐组改选 → 全局策略 → 后端推荐。
 *
 * 全局策略选中的簇可能不可作 keeper（组内有受保护簇时普通簇必须保留，
 * 策略也可能选中隔离区副本）。后端 freedByKeeper 只收录可作 keeper 的簇，
 * 不在此列时回退 recommendedKeep —— 它来自与预览/执行同一个 resolver。
 */
function resolveKeeper(group, clusters) {
  const explicit = state.keeperChoices.get(group.id);
  let index = clusterIndexFor(clusters, explicit);
  if (index >= 0) {
    return { index, path: representativePath(clusters[index].files, state.keep), explicit: true };
  }
  const freed = freedByCluster(group, clusters);
  const policyPath = keepPathFor(group);
  index = clusterIndexFor(clusters, policyPath);
  if (index >= 0 && (freed.size === 0 || freed.has(index))) {
    return { index, path: representativePath(clusters[index].files, state.keep), explicit: false };
  }
  index = clusterIndexFor(clusters, group.recommendedKeep);
  if (index >= 0) {
    return { index, path: representativePath(clusters[index].files, state.keep), explicit: false };
  }
  index = clusters.findIndex((cluster) => !(cluster.meta && cluster.meta.unstable));
  if (index < 0 && clusters.length > 0) index = 0;
  return {
    index,
    path: index >= 0 ? representativePath(clusters[index].files, state.keep) : null,
    explicit: false,
  };
}

/** 卡片、抽屉与预览共用的逐组 keeper 信息。 */
export function keeperInfoFor(group) {
  const clusters = groupClusters(group);
  const keeper = resolveKeeper(group, clusters);
  const cluster = keeper.index >= 0 ? clusters[keeper.index] : null;
  return {
    ...keeper,
    clusterPaths: cluster ? cluster.files.map((file) => file.path) : [],
    clusterMeta: cluster ? cluster.meta : null,
  };
}

// ---------- 单文件操作：逐簇勾选「将移走」 ----------

/** 簇的稳定键：优先用后端 clusterMeta.key，旧报告退回首路径。 */
function clusterKeyFor(cluster) {
  if (cluster.meta && cluster.meta.key) return cluster.meta.key;
  return cluster.files.length > 0 ? cluster.files[0].path : "";
}

/** 能否移走：只读后端判定（保护 / 隔离区 / 忽略 / 不稳定），不在前端重算。 */
function isClusterRemovable(cluster) {
  const meta = cluster.meta;
  return Boolean(meta) && meta.movable !== false && !meta.unstable;
}

/**
 * 保留簇之外、可以勾选移走的簇，也是缺省「将移走」的集合。
 *
 * ``movable`` 已排除受保护、隔离区与忽略目录里的簇（见
 * ``report_filter.ClusterMeta.movable``）；服务端的单文件选择
 * （``_select_removal_clusters``）同样拒绝受保护与隔离区簇，所以用户能看到、
 * 能勾的就是真正会被移动的。整组处置时服务端会把隔离区簇也算进计划，但
 * 执行时 ``plan_target`` 会以「源文件已位于 trash」跳过 —— 前端不把它们
 * 列进「将移走」，避免承诺一份其实移不动的副本。
 */
function removableClusters(clusters, keepIndex) {
  return clusters.filter((cluster, index) => index !== keepIndex && isClusterRemovable(cluster));
}

/** 旧报告没有 clusterMeta：此时不提供逐文件勾选，退回整组口径。 */
function clustersHaveMeta(clusters) {
  return clusters.some((cluster) => Boolean(cluster.meta));
}

/**
 * 当前「将移走」的簇 key 集合：逐文件勾选优先，缺省即整组
 * （保留簇之外全部可移动簇）。这是卡片、抽屉与预览的唯一口径。
 */
function removalKeysFor(group, clusters, keeper) {
  const list = clusters || groupClusters(group);
  const resolved = keeper || resolveKeeper(group, list);
  const chosen = state.removeChoices.get(group.id);
  if (chosen) {
    // 显式勾选按簇 key 记录：只认当前仍可移走的簇，重扫/改选后自动失效。
    const available = new Set(removableClusters(list, resolved.index).map(clusterKeyFor));
    const keys = new Set();
    chosen.forEach((key) => {
      if (available.has(key)) keys.add(key);
    });
    return keys;
  }
  return new Set(removableClusters(list, resolved.index).map(clusterKeyFor));
}

/** 勾选/取消一个簇（硬链接整簇联动）；一份都不移走时取消整组勾选。 */
function toggleClusterRemoval(group, cluster, checked) {
  const clusters = groupClusters(group);
  const keeper = resolveKeeper(group, clusters);
  const keys = removalKeysFor(group, clusters, keeper);
  const key = clusterKeyFor(cluster);
  if (checked) keys.add(key);
  else keys.delete(key);
  if (keys.size === 0) {
    // 一份都不移走 = 这一组没有处置内容：从清单里摘掉，不留空计划。
    state.removeChoices.delete(group.id);
    state.selected.delete(group.id);
    toast(`第 ${group.id} 组没有勾选任何副本，已从清单移除`);
    renderResults();
    return;
  }
  const full = removableClusters(clusters, keeper.index).length;
  if (keys.size === full) {
    // 与整组默认一致：不留多余状态，改策略/换保留项时自然回落
    state.removeChoices.delete(group.id);
  } else {
    state.removeChoices.set(group.id, keys);
  }
  // 勾了文件就顺手把这一组加入清单：用户点的是「处置这些副本」
  if (checked && !state.selected.has(group.id) && isDisposable(group)) toggleSelection(group.id, true);
  renderResults();
}

/**
 * 发给预览的 ``removePaths``：整组处置时返回 null（保持旧行为），
 * 逐文件勾选时返回所选簇的**全部**路径（硬链接不能拆半）。
 *
 * 勾选全部失效（重扫后簇 key 对不上）时同样返回 null：空数组在服务端是
 * 「显式什么都不移」，会整单 422；此时应当回到整组处置，与 ``syncKeeperScope``
 * 清掉失效条目的行为一致。
 */
export function removalPathsFor(group) {
  if (!state.removeChoices.has(group.id)) return null;
  const clusters = groupClusters(group);
  const keys = removalKeysFor(group, clusters);
  if (keys.size === 0) return null;
  return clusters
    .filter((cluster) => keys.has(clusterKeyFor(cluster)))
    .flatMap((cluster) => cluster.files.map((file) => file.path));
}

/** 按当前 keeper 与勾选可释放的字节数（与预览 freed、执行结果同源）。 */
export function freedForGroup(group) {
  const clusters = groupClusters(group);
  const keeper = resolveKeeper(group, clusters);
  if (clustersHaveMeta(clusters)) {
    const keys = removalKeysFor(group, clusters, keeper);
    return clusters.reduce(
      (sum, cluster) =>
        keys.has(clusterKeyFor(cluster)) && cluster.meta && cluster.meta.occupancy != null
          ? sum + cluster.meta.occupancy
          : sum,
      0
    );
  }
  const freed = freedByCluster(group, clusters);
  if (freed.has(keeper.index)) return freed.get(keeper.index);
  return group.savingsBytes || 0;
}

/** 将移走的文件数；旧视图缺字段时退回后端的 removalCounts。 */
export function removalCountFor(group) {
  const clusters = groupClusters(group);
  const keeper = resolveKeeper(group, clusters);
  if (keeper.index >= 0 && clustersHaveMeta(clusters)) {
    const keys = removalKeysFor(group, clusters, keeper);
    return clusters.reduce(
      (sum, cluster) => (keys.has(clusterKeyFor(cluster)) ? sum + cluster.files.length : sum),
      0
    );
  }
  if (keeper.index >= 0) {
    return clusters.reduce(
      (sum, cluster, index) =>
        index === keeper.index || (cluster.meta && cluster.meta.unstable) ? sum : sum + cluster.files.length,
      0
    );
  }
  const counts = group.removalCounts || {};
  return counts[state.keep] != null ? counts[state.keep] : Math.max(0, group.files.length - 1);
}

/** 将保留的文件数：组内总数减去将移走的份数。 */
export function keptCountFor(group) {
  const clusters = groupClusters(group);
  if (!clustersHaveMeta(clusters)) {
    const total = (group.files || []).length;
    return Math.max(0, total - removalCountFor(group));
  }
  const keeper = resolveKeeper(group, clusters);
  const keys = removalKeysFor(group, clusters, keeper);
  return clusters.reduce(
    (sum, cluster) => (keys.has(clusterKeyFor(cluster)) ? sum : sum + cluster.files.length),
    0
  );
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

function buildFileRow(file, role, options) {
  const opts = options || {};
  const row = el("div", `file-row role-${role}`);
  if (opts.removal) {
    // 逐文件复选框：硬链接簇内每个路径都代表同一份数据，勾选任一即整簇
    // 一起移走（服务端也不接受拆半的簇），所以它们始终联动。
    const label = el("label", "file-remove-check");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = opts.removal.checked;
    input.disabled = opts.removal.disabled;
    input.setAttribute(
      "aria-label",
      `移走 ${file.path}`
    );
    if (opts.removal.onToggle) {
      input.addEventListener("change", () => opts.removal.onToggle(input.checked));
    }
    label.append(input);
    row.append(label);
  }
  const pathCell = el("div", "file-path");
  const code = el("code", null, file.path);
  code.title = file.path;
  pathCell.append(code);
  const tags = el("div", "file-tags");
  if (file.protection) {
    const tag = el("span", "tag tag-protect", "受保护，将保留");
    tag.title = PROTECTION_TEXT[file.protection] || "受保护位置";
    tags.append(tag);
  }
  if (file.reference) {
    const tag = el("span", "tag tag-reference", "基准目录，将保留");
    tag.title = `位于基准目录：${file.reference}`;
    tags.append(tag);
  }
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

  const protectedN = protectedCount(group);
  const referenceN = referenceCount(group);
  const blockReason = blockReasonFor(group);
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
  } else if (
    (protectedN > 0 || referenceN > 0) &&
    group.status === "confirmed" &&
    disposalState === "pending"
  ) {
    // 受保护/基准导致的不可勾选：保留复选框但禁用，用户能看出「这一组本来有处置入口」。
    const check = el("input", "group-check group-check-disabled");
    check.type = "checkbox";
    check.disabled = true;
    check.title = blockReason || "组内含受保护或基准目录文件，不可勾选";
    check.setAttribute("aria-label", `第 ${group.id} 组不可勾选：${check.title}`);
    head.append(check);
  } else {
    head.append(el("span", "group-check-spacer"));
  }

  head.append(el("span", `badge badge-${group.status}`, STATUS_TEXT[group.status] || group.status));
  head.append(el("span", "tag tag-category", state.categoryLabels[group.category] || group.category));
  if (disposalState !== "pending") {
    head.append(el("span", `badge badge-${disposalState}`, DISPOSAL_TEXT[disposalState] || disposalState));
  }
  if (protectedN > 0) {
    const tag = el("span", "tag tag-protect", isFullyProtected(group) ? "全受保护" : `受保护 · ${protectedN}`);
    tag.title = protectionText(group);
    head.append(tag);
  }
  if (referenceN > 0) {
    const tag = el("span", "tag tag-reference", `基准目录 · ${referenceN}`);
    tag.title = referenceText(group);
    head.append(tag);
  }

  const keeper = keeperInfoFor(group);
  const keepPath = keeper.path;
  const keepName = keepPath ? basename(keepPath) : "";
  const removals = removalCountFor(group);
  const freed = freedForGroup(group);
  const main = el("span", "group-main");
  const title = keepName
    ? `「${keepName}」等 ${group.files.length} 个内容相同的文件`
    : `${group.files.length} 个文件 · 每个 ${formatBytes(group.size)}`;
  main.append(el("span", "group-title", title));
  const sub = el("span", "group-sub");
  if (blockReason) {
    // 未展开也要能看到「为什么不能勾选」，而不是只给一个灰色复选框
    sub.append(el("span", "group-block", `不可处置：${blockReason}`));
  } else {
    // 已处置 / 已忽略的组不再承诺「移走 N 份」，否则展开后写「将移走 0 份」会自相矛盾
    if (keepPath && disposalState === "pending") {
      sub.append(
        document.createTextNode(
          `保留 ${keepName} · 将移走 ${removals} / 保留 ${keptCountFor(group)} · `
        )
      );
    }
    sub.append(el("span", "save" + (freed > 0 ? "" : " zero"), `可释放 ${formatBytes(freed)}`));
    if (protectedN > 0) {
      sub.append(el("span", "protect-note", " · 受保护文件将保留"));
    }
    if (referenceN > 0) {
      sub.append(el("span", "reference-note", " · 基准目录副本将保留"));
    }
  }
  main.append(sub);
  head.append(main);

  const metrics = el("span", "group-metrics");
  [
    ["大小", formatBytes(group.size)],
    ["可节省", blockReason ? "—" : formatBytes(freed)],
  ].forEach(([label, value]) => {
    const metric = el("span", "metric");
    metric.append(el("span", "metric-label", label));
    metric.append(el("span", "metric-value" + (label === "可节省" && !blockReason ? " save" : ""), value));
    metrics.append(metric);
  });
  head.append(metrics);
  head.append(el("span", "chev", "⌄"));

  const body = el("div", "group-body");
  body.hidden = !state.openGroups.has(group.id);
  body.append(buildEvidence(group, keeper));

  if (state.openGroups.has(group.id)) {
    body.append(buildSideBySide(group, keeper));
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
      body.append(buildEvidence(group, keeper));
      body.append(buildSideBySide(group, keeper));
      body.append(buildGroupFooter(group, disposalState));
    }
  });
  if (state.openGroups.has(group.id)) card.classList.add("open");

  card.append(head, body);
  return card;
}

function buildEvidence(group, keeper) {
  const wrap = el("div", "evidence");
  wrap.append(el("span", "evidence-text", evidenceText(group)));
  const protectedN = protectedCount(group);
  const referenceN = referenceCount(group);
  if (keeper.path) {
    const policyPath = keepPathFor(group);
    // 全局策略选中的簇不可作 keeper 时（组内有受保护/基准副本），显示的是
    // 后端 resolver 强制保留的那一份，文案不能再说成「按策略保留」。
    const forced = !keeper.explicit && Boolean(policyPath) && policyPath.toLowerCase() !== keeper.path.toLowerCase();
    if (keeper.explicit) {
      const line = el("div", "evidence-choice");
      line.append(el("span", "evidence-keep", `已改选保留：${keeper.path}`));
      line.append(
        button("恢复全局策略", "ghost-btn tiny", () => {
          state.keeperChoices.delete(group.id);
          renderResults();
        })
      );
      wrap.append(line);
    } else if (forced || protectedN > 0 || referenceN > 0) {
      const label = protectedN > 0 ? "受保护副本必须保留" : "基准目录副本必须保留";
      wrap.append(el("span", "evidence-keep", `${label}：${keeper.path}`));
    } else {
      wrap.append(el("span", "evidence-keep", `按「${KEEP_TEXT[state.keep]}」保留：${keeper.path}`));
    }
  }
  if (protectedN > 0) {
    wrap.append(el("span", "evidence-protect", protectionText(group)));
  }
  if (referenceN > 0) {
    wrap.append(el("span", "evidence-reference", referenceText(group)));
  }
  return wrap;
}

/** 并排「将保留 / 将移走」；保留列单选 keeper，移走列逐簇/逐文件勾选。 */
function buildSideBySide(group, keeper) {
  const clusters = groupClusters(group);
  if (clusters.length === 0) return el("p", "hint", "没有可展示的文件。");
  const keepIndex = keeper.index;
  const blocked = group.actionable === false;
  const protectedN = protectedCount(group);
  const referenceN = referenceCount(group);
  const suppressed = group.disposalState === "handled" || group.disposalState === "ignored";
  // 旧报告没有 clusterMeta：没有保护/隔离区判定就不提供逐文件勾选，
  // 退回整组口径（与之前的界面一致）。
  const selectable = clustersHaveMeta(clusters) && !blocked && !suppressed && isDisposable(group);
  const selectedKeys = selectable ? removalKeysFor(group, clusters, keeper) : new Set();

  const wrap = el("div", "compare");
  const left = el("div", "compare-col keep");
  if (blocked) {
    // 不可处置的组没有 keeper：列出全部文件让用户看到组内还有什么，
    // 而不是拿一个「推荐保留」却根本不会执行。
    left.append(el("h4", null, "组内文件（不会移动）"));
    clusters.forEach((cluster) => cluster.files.forEach((file) => left.append(buildFileRow(file, "keep"))));
  } else {
    let keepTitle = `将保留（${keptCountFor(group)} 个路径）`;
    if (protectedN > 0) {
      keepTitle = `将保留（受保护 · ${keptCountFor(group)} 个路径）`;
    } else if (referenceN > 0) {
      keepTitle = `将保留（基准目录 · ${keptCountFor(group)} 个路径）`;
    }
    left.append(el("h4", null, keepTitle));
    left.append(buildClusterBlock(group, clusters[keepIndex], true));
  }

  const right = el("div", "compare-col remove");
  const others = blocked || suppressed ? [] : clusters.filter((_, index) => index !== keepIndex);
  right.append(el("h4", null, `将移走（${blocked ? 0 : removalCountFor(group)} 份）`));
  others.forEach((cluster) => {
    const key = clusterKeyFor(cluster);
    const checked = selectedKeys.has(key);
    const movable = isClusterRemovable(cluster);
    let title = "勾选后只移走这一份（硬链接整簇一起）";
    if (!movable) {
      title = clusterUnmovableReason(cluster.meta);
    } else if (!selectable) {
      title = clusterChoiceBlockedReason(group, cluster.meta) || "该组当前不可勾选处置";
    } else if (checked) {
      title = "取消后这一份保留在原地";
    }
    // 旧报告没有逐簇信息时不渲染勾选框：一列永远禁用的复选框只会让人以为
    // 这里能操作，实际仍是整组处置。
    const removal = selectable
      ? {
        checked,
        disabled: !movable,
        title,
        onToggle: (next) => toggleClusterRemoval(group, cluster, next),
      }
      : null;
    right.append(buildClusterBlock(group, cluster, false, removal));
  });
  if (group.files.some((file) => file.shared)) {
    right.append(el("p", "hint", "标「硬链接」的路径与保留项是同一份数据，不会单独占用空间。"));
  }
  if (others.length === 0) {
    let hint = "没有可移走的副本。";
    if (group.disposalState === "handled") hint = "这一组已经处置过了。";
    else if (group.disposalState === "ignored") hint = "该组已被忽略，不会处置。";
    else if (blocked) hint = blockReasonFor(group) || "没有可安全移走的副本。";
    right.append(el("p", "hint", hint));
  } else if (selectable) {
    right.append(el("p", "hint", "逐份勾选：不勾的副本会留在原地，组内至少保留一份。"));
  }
  wrap.append(left, right);
  return wrap;
}

/** 簇为什么不能被勾选移走：只翻译服务端字段。 */
function clusterUnmovableReason(meta) {
  if (!meta) return "旧报告没有逐簇信息，只能整组处置";
  if (meta.unstable) return "内容在校验期间变化过，不能处置";
  if (meta.inTrash) return "已在隔离区里，无需再次移动";
  if (meta.protected) return `受保护（${PROTECTION_TEXT[meta.protected] || meta.protected}），只能保留`;
  return "这一份不可移走";
}

/** 簇级「保留这份」单选 + 该簇全部路径。可选性只读服务端的 canKeep/actionable。 */
function buildClusterBlock(group, cluster, isKeep, removal) {
  const meta = cluster.meta;
  const block = el("div", "cluster" + (isKeep ? " cluster-keep" : ""));
  const head = el("div", "cluster-head");

  const choice = el("label", "cluster-choice");
  const radio = document.createElement("input");
  radio.type = "radio";
  radio.name = `keeper-${group.id}`;
  radio.checked = isKeep;
  radio.disabled = !meta || !isDisposable(group) || meta.canKeep === false;
  if (radio.disabled) choice.classList.add("disabled");
  radio.addEventListener("change", () => {
    if (!radio.checked) return;
    // 发簇内任一成员路径即可：服务端按物理簇解析，保留的是整簇。
    state.keeperChoices.set(group.id, cluster.files[0].path);
    // 改选保留项后旧的逐文件勾选可能把新 keeper 也选进了「移走」：
    // 直接作废这一组的勾选，回到「整组处置」的默认口径。
    state.removeChoices.delete(group.id);
    renderResults();
  });
  choice.append(radio, document.createTextNode("保留这份"));
  head.append(choice);

  if (cluster.files.length > 1) {
    head.append(el("span", "tag tag-shared", `${cluster.files.length} 个路径 · 同一份数据`));
  }
  if (meta && meta.protected) {
    head.append(el("span", "tag tag-protected", `受保护 · ${PROTECTION_TEXT[meta.protected] || meta.protected}`));
  }
  if (meta && meta.reference) {
    const tag = el("span", "tag tag-reference", "基准目录");
    tag.title = `位于基准目录：${meta.reference}`;
    head.append(tag);
  }
  if (meta && meta.inTrash) head.append(el("span", "tag tag-intrash", "隔离区副本"));
  if (meta && meta.unstable) head.append(el("span", "tag tag-unstable", "不稳定"));
  const reason = clusterChoiceBlockedReason(group, meta);
  if (reason) head.append(el("span", "cluster-reason", reason));
  if (meta && meta.freedIfKept != null) {
    head.append(el("span", "cluster-freed", `保留它可释放 ${formatBytes(meta.freedIfKept)}`));
  }
  if (removal) {
    // 移走列簇头：整簇勾选（硬链接不能拆半，勾任一成员即整簇）。
    const toggle = el("label", "cluster-remove" + (removal.checked ? " checked" : ""));
    if (removal.disabled) toggle.classList.add("disabled");
    toggle.title = removal.title || "";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = removal.checked;
    box.disabled = removal.disabled;
    box.setAttribute("aria-label", `移走这一簇 ${cluster.files[0] ? cluster.files[0].path : ""}`);
    box.addEventListener("change", () => removal.onToggle(box.checked));
    toggle.append(box, document.createTextNode(removal.checked ? "移走整簇" : "移走"));
    head.append(toggle);
  }
  block.append(head);
  cluster.files.forEach((file) => {
    // 保留列没有「移走」这个动作，就不渲染复选框：一个永远禁用的勾选框
    // 只会让用户以为这里能操作。
    const rowRemoval = removal
      ? {
        checked: removal.checked,
        disabled: removal.disabled,
        onToggle: removal.onToggle,
      }
      : undefined;
    block.append(buildFileRow(file, isKeep ? "keep" : "remove", rowRemoval));
  });
  return block;
}

/** 单选为什么不可用：只翻译服务端字段，不在前端重算保护规则。 */
function clusterChoiceBlockedReason(group, meta) {
  if (!meta) return "";
  if (!isDisposable(group)) {
    const disposalState = group.disposalState || "pending";
    if (disposalState === "handled" || disposalState === "partial") return "已处置，不能改选";
    if (disposalState === "ignored") return "已忽略，不能改选";
    if (state.capabilities && !state.capabilities.canApply) return "当前结果不可清理，只读";
    return "";
  }
  if (group.actionable === false) return group.blockReason || "该组不可处置";
  if (meta.canKeep === false) {
    if (meta.inTrash) return "隔离区副本不能作为保留项";
    if (meta.protected) return "受保护副本只能保留";
    if (meta.reference) return "基准目录副本只能保留";
    return "组内有受保护或基准目录副本，必须保留它";
  }
  return "";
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
    const reason = blockReasonFor(group);
    note.textContent = reason
      ? `该组不可处置：${reason}`
      : state.capabilities && !state.capabilities.canApply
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
    if (disposalState === "handled" || disposalState === "partial") {
      // 状态失同步的手工兜底（GAP-ANALYSIS §5 P2）：还原已落盘但状态没回填时，
      // 用户此前只能走 CLI 或手改 state.json。这里只改状态，不动文件。
      actions.append(button("恢复为待处理", "secondary-btn small", () => confirmResetGroup(group)));
    }
    if (disposalState !== "handled") {
      actions.append(button("忽略此组", "secondary-btn small", () => setGroupState(group.id, "ignored")));
    }
  }
  if (actions.children.length > 0) wrap.append(actions);
  return wrap;
}

/** 「恢复为待处理」的二次确认：如实说明它只改状态、以及两个后果。 */
function confirmResetGroup(group) {
  const nodes = [];
  nodes.push(
    el(
      "p",
      "note",
      "这会把本组的状态改回「待处理」，已移入隔离区的文件不会被还原，也不会被删除。",
    ),
  );
  nodes.push(
    el(
      "p",
      "note",
      "适用场景：还原已经完成、但结果页仍显示为已处置（状态回填失败）。如果文件其实还在隔离区，恢复后将不再从本页提供「还原此组」——需要还原请先还原、再恢复，或使用命令行；此时再次处置也不会重复移动它们。",
    ),
  );
  nodes.push(el("p", "note", "恢复后本组会重新计入可节省空间，也可以再次预览处置；再次处置仍要经过预览确认。"));
  const cancel = button("取消", "ghost-btn", closeModal);
  const go = el("button", "primary-btn", "恢复为待处理");
  go.type = "button";
  go.addEventListener("click", () => {
    closeModal();
    setGroupState(group.id, "pending");
  });
  openModal("恢复为待处理", nodes, [cancel, go]);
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
    text.textContent = state.loadError || "选择文件夹开始扫描，或在扫描页的「报告历史」里打开一份结果。";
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

/**
 * 报告身份变了（切结果 / 重扫覆盖）就丢弃逐组改选；仍存在但路径已不在
 * 报告里的改选也一并清掉，避免预览时才收到 invalid_keeper。
 */
function syncKeeperScope() {
  const view = state.view;
  const stamp = view ? `${view.reportPath}|${(view.scan && view.scan.startedAt) || ""}` : null;
  if (stamp !== state.keeperStamp) {
    state.keeperChoices.clear();
    state.removeChoices.clear();
    state.keeperStamp = stamp;
  }
  if (!view) return;
  const byId = new Map(view.groups.map((group) => [group.id, group]));
  state.keeperChoices.forEach((path, groupId) => {
    const group = byId.get(groupId);
    const key = String(path).toLowerCase();
    const known =
      group &&
      groupClusters(group).some((cluster) => cluster.files.some((file) => file.path.toLowerCase() === key));
    if (!known) state.keeperChoices.delete(groupId);
  });
  // 逐文件勾选按簇 key 记录：重扫后簇成员变了，旧的勾选不能再代表同一份数据。
  state.removeChoices.forEach((keys, groupId) => {
    const group = byId.get(groupId);
    const known =
      group &&
      groupClusters(group).some(
        (cluster) => cluster.meta && cluster.meta.key && keys.has(cluster.meta.key)
      );
    if (!known) state.removeChoices.delete(groupId);
  });
}

export function renderResults() {
  syncKeeperScope();
  const list = $("groupList");
  list.replaceChildren();
  // 每次重绘先对齐选择：报告刷新/忽略/处置后，已选组可能已经不可处置
  pruneUnselectable();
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
    // 改全局策略 = 从这一刻起「按策略重算」：逐组改选不持久化，也不该
    // 悄悄盖过用户刚选的策略，统一清空并明确告知。
    const cleared = state.keeperChoices.size;
    state.keeperChoices.clear();
    renderResults();
    if (cleared > 0) {
      toast(`已按「${KEEP_TEXT[state.keep]}」重算保留项（清除 ${cleared} 处逐组改选）`);
    }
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
    state.removeChoices.clear();
    renderResults();
  });

  // 排序/保留策略也会影响「将移走」的展示：切换后重排可见组
  document.addEventListener("dupfind:selection-changed", () => {
    if (state.view) renderResults();
  });
}
