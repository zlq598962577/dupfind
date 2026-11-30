/* 扫描向导：文件夹选择、查找方式、进度、完成页覆盖账与跳过面板。 */

import {
  $, el, button, toast, formatBytes, formatDuration, formatTime, parseSize, openModal, closeModal,
} from "./dom.js";
import { api } from "./api.js";
import { PHASE_TEXT, POLL_INTERVAL, state, scanModeFromInputs } from "./state.js";
import { recentRoots, rememberRoot } from "./theme.js";
import { afterScan } from "./reports.js";

let elapsedTimer = null;

export function currentRoot() {
  return $("rootInput").value.trim();
}

export function setRoot(path) {
  const text = String(path || "").trim();
  $("rootInput").value = text;
  $("folderPath").textContent = text || "尚未选择文件夹";
  $("folderPath").classList.toggle("empty", !text);
  renderRecentRoots();
}

export function initScan() {
  $("startBtn").addEventListener("click", startScan);
  $("cancelBtn").addEventListener("click", cancelScan);
  $("browseBtn").addEventListener("click", openBrowser);
  // 浏览面板复用通用 modal：✕、遮罩与 Esc 也会关闭它。通用关闭监听在
  // disposal.js 里（无条件 closeModal），所以这里不能只在冒泡阶段「复位」
  // 状态——那样面板已经被关掉了。遮罩的关闭由这里自己完成。
  const forgetBrowser = () => {
    if (!browseOpen) return;
    resetBrowser();
    closeModal();
    $("browseBtn").focus();
  };
  $("modalCloseBtn").addEventListener("click", forgetBrowser);
  $("modalBackdrop").addEventListener("click", forgetBrowser);
  // 双击「浏览…」时第二击会落在刚出现的遮罩上。捕获阶段拦下窗口期内的
  // 遮罩点击，阻止它到达 disposal.js 的通用关闭监听，否则面板一闪即关。
  document.addEventListener(
    "click",
    (event) => {
      if (!browseOpen || event.target !== $("modalBackdrop")) return;
      if (Date.now() - browseOpenedAt < DOUBLE_CLICK_GUARD_MS) event.stopPropagation();
    },
    true
  );
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") forgetBrowser();
  });
  $("rootInput").addEventListener("input", () => setRoot($("rootInput").value));
  $("noHashInput").addEventListener("change", () => {
    // 跳过校验与「按内容核对」互斥：勾上就切到最快模式，避免两个开关互相矛盾
    if ($("noHashInput").checked) {
      document.querySelectorAll('input[name="scanMode"]').forEach((node) => {
        node.checked = node.value === "fast";
      });
    }
  });
  document.querySelectorAll('input[name="scanMode"]').forEach((node) => {
    node.addEventListener("change", () => {
      if (node.checked && node.value === "thorough") $("noHashInput").checked = false;
    });
  });
  setRoot("");
}

export function renderQuickRoots(volumes, preferred) {
  state.volumes = volumes || [];
  const wrap = $("quickRoots");
  wrap.replaceChildren();
  state.volumes.forEach((volume) => {
    const node = el("button", "quick-root", volume);
    node.type = "button";
    node.addEventListener("click", () => setRoot(volume));
    wrap.append(node);
  });
  if (preferred) setRoot(preferred);
  renderRecentRoots();
}

function renderRecentRoots() {
  const wrap = $("recentRoots");
  const roots = recentRoots().filter((item) => item.toLowerCase() !== currentRoot().toLowerCase());
  wrap.replaceChildren();
  wrap.hidden = roots.length === 0;
  if (roots.length === 0) return;
  wrap.append(el("span", "recent-label", "最近使用"));
  roots.forEach((root) => {
    const node = el("button", "recent-root", root);
    node.type = "button";
    node.title = root;
    node.addEventListener("click", () => setRoot(root));
    wrap.append(node);
  });
}

// ---------- 文件夹浏览（GET /api/browse） ----------

/** 浏览面板开着时：复位状态、放弃迟到的响应，把焦点还给入口按钮。 */
let browseOpen = false;
let browseSeq = 0;
let browsePath = null;
let browseOpenedAt = 0;
/** 打开后这段时间内忽略遮罩点击：双击「浏览…」的第二击会落在刚出现的遮罩上。 */
const DOUBLE_CLICK_GUARD_MS = 250;

function resetBrowser() {
  browseOpen = false;
  browseSeq += 1;
}

function closeBrowser() {
  resetBrowser();
  closeModal();
  $("browseBtn").focus();
}

function chooseCurrent(chooseBtn) {
  if (!browsePath) return;
  const target = browsePath;
  resetBrowser();
  setRoot(target);
  closeModal();
  toast(`已选择文件夹：${target}`);
  $("browseBtn").focus();
}

function openBrowser() {
  // 其他确认框开着时不抢占：焦点可能从背景 Tab 到入口按钮
  if (!$("modal").hidden) return;
  browseOpen = true;
  browsePath = null;
  browseOpenedAt = Date.now();
  loadBrowse(null);
}

/**
 * 加载并渲染浏览面板。path 省略时显示盘符与常用位置。
 * 每次请求带序号：快速连点下钻时，旧响应不能覆盖新目录。
 */
async function loadBrowse(path) {
  const seq = ++browseSeq;
  // 首次打开把焦点放在「取消」；层间导航把焦点留在面板里，键盘用户可以继续下钻。
  const firstOpen = $("modal").hidden;
  const container = el("div", "browse");
  container.tabIndex = -1;
  container.append(el("p", "hint", "正在读取文件夹…"));

  const cancelBtn = el("button", "ghost-btn", "取消");
  cancelBtn.type = "button";
  cancelBtn.addEventListener("click", closeBrowser);

  const chooseBtn = el("button", "primary-btn", "选择此文件夹");
  chooseBtn.type = "button";
  chooseBtn.disabled = true;
  chooseBtn.addEventListener("click", () => chooseCurrent(chooseBtn));

  openModal("选择文件夹", [container], [cancelBtn, chooseBtn]);
  if (firstOpen) cancelBtn.focus();

  let data = null;
  let error = null;
  try {
    data = await api(path ? `/api/browse?path=${encodeURIComponent(path)}` : "/api/browse");
  } catch (caught) {
    error = caught;
  }
  if (seq !== browseSeq || !browseOpen) return;

  if (error) {
    renderBrowseError(container, error, chooseBtn);
    return;
  }
  browsePath = data.path || null;
  chooseBtn.disabled = !browsePath;
  renderBrowse(container, data);
  if (!firstOpen) container.focus();
}

function renderBrowseError(container, error, chooseBtn) {
  container.replaceChildren();
  container.append(el("p", "hint error-text", `无法读取文件夹：${error.message}`));
  if (browsePath) {
    // 失败时停在最后一次成功的位置，选择按钮仍可用；必须让用户看到会选中什么。
    container.append(el("p", "hint", `仍可选择上一次成功打开的文件夹：${browsePath}`));
  }
  const actions = el("div", "browse-actions");
  actions.append(button("返回盘符与常用位置", "secondary-btn small", () => loadBrowse(null)));
  container.append(actions);
  chooseBtn.disabled = !browsePath;
}

/** 子目录路径由当前路径 + 名字拼出，不依赖后端 path 字段的具体格式。 */
function joinPath(base, name) {
  return `${String(base || "").replace(/[\\/]+$/, "")}\\${name}`;
}

function browseSection(title, items, onPick) {
  const section = el("div", "browse-section");
  section.append(el("h3", null, title));
  const chips = el("div", "browse-chips");
  (items || []).forEach((item) => {
    const node = el("button", "quick-root", item.label);
    node.type = "button";
    node.title = item.path;
    node.addEventListener("click", () => onPick(item.path));
    chips.append(node);
  });
  if (!items || items.length === 0) chips.append(el("span", "hint", "没有可用的位置"));
  section.append(chips);
  return section;
}

function renderBrowse(container, data) {
  container.replaceChildren();

  const head = el("div", "browse-head");
  const current = el("code", "browse-current", data.path || "此电脑");
  current.title = data.path || "";
  if (!data.path) {
    head.append(current);
  } else {
    // 盘符根（parent 为 null）没有上一级；相对盘符路径 "F:" 是旧后端的残留，
    // 回传会被解析成服务进程的当前目录，一并当作首屏。
    const parent = data.parent && !/^[A-Za-z]:$/.test(data.parent) ? data.parent : null;
    const up = el("button", "secondary-btn small", parent ? "↑ 上一级" : "← 盘符与常用位置");
    up.type = "button";
    up.addEventListener("click", () => loadBrowse(parent));
    head.append(up, current);
  }
  container.append(head);

  if (!data.path) {
    // 首屏：盘符与常用位置，让用户不用打字
    container.append(browseSection("盘符", data.volumes, (target) => loadBrowse(target)));
    container.append(browseSection("常用位置", data.places, (target) => loadBrowse(target)));
    return;
  }

  if (data.directories.length === 0) {
    container.append(el("p", "browse-empty", "这个文件夹里没有子文件夹。可以直接选择当前文件夹。"));
  } else {
    const list = el("div", "browse-list");
    data.directories.forEach((dir) => {
      const target = joinPath(data.path, dir.name);
      const row = el("button", "browse-row");
      row.type = "button";
      row.title = target;
      row.append(el("span", "browse-name", dir.name));
      if (dir.skipped) {
        // 与扫描同一份目录黑名单：这里只提示「默认会跳过」，不禁止进入或选择
        const tag = el("span", "tag tag-suggest", "默认会跳过");
        tag.title = dir.skipReason || "";
        row.append(tag);
      }
      row.append(el("span", "browse-go", "›"));
      row.addEventListener("click", () => loadBrowse(target));
      list.append(row);
    });
    container.append(list);
  }
  if (data.truncated) {
    container.append(
      el("p", "hint warn-text", "目录太多，只列出了前一部分；可以直接选择当前文件夹，或换一层再找。")
    );
  }
}

// ---------- 进度 ----------

function stopElapsed() {
  if (elapsedTimer) {
    clearInterval(elapsedTimer);
    elapsedTimer = null;
  }
}

function startElapsed() {
  stopElapsed();
  state.scanStartedAt = Date.now();
  const tick = () => {
    const seconds = Math.max(0, Math.round((Date.now() - state.scanStartedAt) / 1000));
    $("liveElapsed").textContent = formatDuration(seconds * 1000);
  };
  tick();
  elapsedTimer = setInterval(tick, 1000);
}

export function setScanning(running) {
  $("startBtn").disabled = running;
  $("startBtn").textContent = running ? "扫描中…" : "开始扫描";
  $("cancelBtn").hidden = !running;
  $("cancelBtn").disabled = false;
  $("cancelBtn").textContent = "取消扫描";
  if (!running) stopElapsed();
}

export function updateProgress(task) {
  $("progress").hidden = false;
  const phase = task.phase === "done" ? "done" : task.phase || "scanning";
  $("phaseLabel").textContent = PHASE_TEXT[phase] || phase;

  const files = task.filesScanned || 0;
  const candidates = task.candidateGroups || 0;
  const confirmed = task.confirmedGroups || 0;
  const processed = task.processedGroups || 0;

  const bar = $("progressBar");
  if (phase === "verifying" || phase === "grouping") {
    bar.classList.remove("indeterminate");
    const percent = candidates > 0 ? Math.min(100, Math.round((processed / candidates) * 100)) : 0;
    bar.firstElementChild.style.width = `${percent}%`;
    $("progressDetail").textContent = `${processed} / ${candidates} 组 · ${files} 个文件`;
  } else if (phase === "done") {
    bar.classList.remove("indeterminate");
    bar.firstElementChild.style.width = "100%";
    $("progressDetail").textContent =
      candidates > 0 ? `${candidates} 个候选组 · ${files} 个文件` : `${files} 个文件`;
  } else {
    bar.classList.add("indeterminate");
    bar.firstElementChild.style.width = "";
    $("progressDetail").textContent = `${files} 个文件`;
  }

  $("liveCandidates").textContent = candidates;
  $("liveConfirmed").textContent = confirmed;
  $("liveExcluded").textContent = (task.excludedDirs || 0) + (task.excludedFiles || 0);
  $("liveDenied").textContent = task.accessDenied || 0;
  $("scanHint").textContent =
    phase === "verifying" || phase === "grouping"
      ? "正在逐字节核对同大小文件的候选组"
      : "遍历阶段文件总数未知，暂不显示剩余时间";
}

export function stopPolling() {
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
  state.taskId = null;
}

export function pollScan(taskId) {
  // 先清掉旧定时器：startScan 与「刷新后接管」可能各起一条轮询链，
  // 两条链共用 state.pollTimer 会互相覆盖，stopPolling 只能清掉一条。
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
  state.taskId = taskId;
  state.pollTimer = setTimeout(async () => {
    try {
      const task = await api(`/api/scan/${encodeURIComponent(taskId)}`);
      state.scanPollFails = 0;
      updateProgress(task);
      if (task.state === "running") {
        pollScan(taskId);
        return;
      }
      stopPolling();
      setScanning(false);
      await finishScan(task);
    } catch (error) {
      // 服务端任务很可能还在跑：一次瞬时失败就清掉任务身份、把按钮恢复成
      // 「开始扫描」，用户再点就会对同一目录起第二个并发扫描。
      const tries = state.scanPollFails || 0;
      if (tries < 10) {
        state.scanPollFails = tries + 1;
        toast("进度查询失败，正在重试…", true);
        pollScan(taskId);
        return;
      }
      state.scanPollFails = 0;
      stopPolling();
      setScanning(false);
      $("scanHint").textContent = "无法获取进度，任务可能仍在后台执行，请稍后刷新页面查看";
      toast(`进度查询失败：${error.message}`, true);
    }
  }, POLL_INTERVAL);
}

async function finishScan(task) {
  if (task.state === "failed") {
    renderScanDone(null, task);
    toast(`扫描失败：${task.error || "未知错误"}`, true);
    document.dispatchEvent(new CustomEvent("dupfind:tasks-changed"));
    return;
  }
  if (task.state === "cancelled") {
    toast("扫描已取消，已保存不完整结果", false);
  } else {
    toast(`扫描完成：${task.filesScanned} 个文件，${task.confirmedGroups} 个确认组`);
  }
  document.dispatchEvent(new CustomEvent("dupfind:tasks-changed"));
  await afterScan(task);
}

async function startScan() {
  const root = currentRoot();
  if (!root) {
    toast("请先选择或填写扫描文件夹", true);
    $("rootInput").focus();
    return;
  }
  if (state.taskId) {
    toast("已有扫描在进行中，请先取消", true);
    return;
  }
  let minSize = "1KB";
  let maxDepth = null;
  try {
    minSize = $("minSizeInput").value.trim() || "1KB";
    parseSize(minSize);
    const depthRaw = $("maxDepthInput").value.trim();
    if (depthRaw) {
      maxDepth = Number(depthRaw);
      if (!Number.isInteger(maxDepth) || maxDepth < 0) throw new Error("递归深度必须是非负整数");
    }
  } catch (error) {
    toast(error.message, true);
    return;
  }

  const thorough = document.querySelector('input[name="scanMode"]:checked').value === "thorough";
  const mode = scanModeFromInputs($("noHashInput").checked, thorough);
  rememberRoot(root);

  $("scanDone").hidden = true;
  setScanning(true);
  $("progress").hidden = false;
  $("progressBar").classList.add("indeterminate");
  $("phaseLabel").textContent = PHASE_TEXT.scanning;
  $("progressDetail").textContent = "0 个文件";
  startElapsed();

  try {
    const task = await api("/api/scan", {
      method: "POST",
      body: {
        root,
        minSize,
        noHash: mode === "no_hash",
        // 「按内容核对」= 忽略文件名规则，同大小文件全部进入内容比对
        contentOnly: mode === "thorough",
        maxDepth,
      },
    });
    updateProgress(task);
    pollScan(task.id);
    document.dispatchEvent(new CustomEvent("dupfind:tasks-changed"));
  } catch (error) {
    setScanning(false);
    $("progress").hidden = true;
    toast(`无法启动扫描：${error.message}`, true);
  }
}

async function cancelScan() {
  if (!state.taskId) return;
  $("cancelBtn").disabled = true;
  $("cancelBtn").textContent = "取消中…";
  try {
    await api(`/api/scan/${encodeURIComponent(state.taskId)}/cancel`, { method: "POST" });
    $("phaseLabel").textContent = "正在取消…";
  } catch (error) {
    $("cancelBtn").disabled = false;
    $("cancelBtn").textContent = "取消扫描";
    toast(`取消失败：${error.message}`, true);
  }
}

/** 刷新后接管仍在运行的扫描：重建进度条并继续轮询。 */
export function adoptScanTask(task) {
  if (!task || task.state !== "running" || state.taskId) return;
  setScanning(true);
  $("progress").hidden = false;
  state.scanStartedAt = task.startedAt ? new Date(task.startedAt).getTime() : Date.now();
  startElapsed();
  updateProgress(task);
  pollScan(task.id);
}

// ---------- 完成页 ----------

const SKIP_ROWS = [
  ["nameFilteredOut", "名字不像，未做内容比对", "这些文件和别的文件大小相同，但文件名差太多，按快速模式跳过了内容核对。想更完整可以改用「按内容核对」重扫。"],
  ["sampleOnly", "只比对了头尾", "头尾采样已经不同，判定不是重复，没有再做全量比对。"],
  ["contentCompareFailed", "读取失败", "读取文件内容时被拒绝或出错，无法确认是否重复。"],
  ["shared", "同一个文件的多个名字", "硬链接指向同一份数据，不占额外空间，无需处置。"],
  ["hashSkipped", "跳过内容校验", "本次选择了跳过内容校验，结论只能是「疑似」。"],
  ["unprocessed", "未处理", "扫描未完成或中途取消，这些文件没有得出结论。"],
];

function coverageRows(coverage) {
  if (!coverage) return [];
  return SKIP_ROWS.map(([key, label, detail]) => ({
    key,
    label,
    detail,
    count: Number(coverage[key] || 0),
  })).filter((row) => row.count > 0);
}

/** 完成页：先给结果（来自报告视图），再给这次扫描的覆盖账。 */
export function renderScanDone(view, task) {
  const card = $("scanDone");
  card.replaceChildren();
  card.hidden = false;

  const summary = (view && view.summary) || {};
  const head = el("div", "done-head");
  if (task && task.state === "failed") {
    head.append(el("h3", "error-text", "扫描失败"));
    head.append(el("p", "hint error-text", task.error || "未知错误"));
    card.append(head);
    return;
  }
  const cancelled = task && task.state === "cancelled";
  head.append(el("h3", null, cancelled ? "扫描已取消，已保存不完整结果" : "扫描完成"));
  const found = el("p", "done-figure");
  found.append(el("strong", null, String(summary.groups != null ? summary.groups : "—")));
  found.append(document.createTextNode(" 组重复 · 可清理 "));
  const save = el("strong", "save", formatBytes(summary.savingsBytes || 0));
  found.append(save);
  head.append(found);
  if (task) {
    head.append(
      el(
        "p",
        "hint",
        `共查看 ${task.filesScanned || 0} 个文件 · 用时 ${formatDuration(task.durationMs || 0)} · 开始于 ${formatTime(task.startedAt)}`
      )
    );
  }
  card.append(head);

  const actions = el("div", "form-actions");
  const open = el("button", "primary-btn", "查看结果");
  open.type = "button";
  open.addEventListener("click", () => document.dispatchEvent(new CustomEvent("dupfind:open-results")));
  actions.append(open);
  const rescan = el("button", "secondary-btn", "换个文件夹重扫");
  rescan.type = "button";
  rescan.addEventListener("click", () => document.dispatchEvent(new CustomEvent("dupfind:open-scan")));
  actions.append(rescan);
  card.append(actions);

  card.append(buildCoverageLedger(view && view.coverage, task));
}

function buildCoverageLedger(coverage, task) {
  const block = el("details", "ledger");
  block.open = true;
  block.append(el("summary", null, "这次扫描看到了什么"));
  if (coverage == null) {
    block.append(el("p", "hint", "旧结果没有覆盖记录（这份报告生成时还没有覆盖账）。"));
  } else {
    const total = Number(coverage.sameSizeFiles || 0);
    const compared = Number(coverage.contentCompared || 0);
    const grid = el("div", "ledger-grid");
    const tile = (label, value, hint) => {
      const node = el("div", "ledger-tile");
      node.append(el("span", "ledger-label", label));
      node.append(el("strong", "ledger-value", String(value)));
      if (hint) node.append(el("span", "ledger-hint", hint));
      grid.append(node);
    };
    tile("同大小的文件", total, "只有大小相同的文件才可能重复");
    tile("已完整核对", compared, "逐字节比对过，无论是否相同");
    const rows = coverageRows(coverage);
    // 只有「同一个文件的多个名字」不算未核对；跳过内容校验本质就是没核对，
    // 排除它会让 tile 显示 0，而下方跳过面板列着几千个文件。
    const skippedTotal = rows
      .filter((row) => row.key !== "shared")
      .reduce((sum, row) => sum + row.count, 0);
    tile("未核对", skippedTotal, "见下方「跳过」面板");
    block.append(grid);

    if (task) {
      // 排除/无权限/出错来自扫描任务快照：报告里的 scan 字段也有，
      // 但任务快照是这次运行的直接结果，与进度条上的数字同源
      block.append(
        el(
          "p",
          "hint",
          `排除目录 ${task.excludedDirs || 0} 个 · 排除文件 ${task.excludedFiles || 0} 个 · ` +
            `无权限 ${task.accessDenied || 0} · 读取出错 ${task.errors || 0}`
        )
      );
    }
    if (task && task.partial) {
      block.append(el("p", "hint warn-text", "这次扫描没有完成：统计只是已发现的部分，不是全卷。"));
    }
    block.append(buildSkipPanel(rows));
  }
  return block;
}

/** 跳过面板：默认只展开影响最大的 3 类，其余折叠成「其他 N 类」。 */
function buildSkipPanel(rows) {
  const wrap = el("div", "skip-panel");
  wrap.append(el("h3", null, "跳过 / 未核对的原因"));
  const relevant = rows.filter((row) => row.key !== "shared");
  if (relevant.length === 0) {
    block(hintText("没有跳过的文件，所有同大小文件都完成了内容核对。"));
    return wrap;
  }
  const sorted = relevant.slice().sort((a, b) => b.count - a.count);
  const top = sorted.slice(0, 3);
  const rest = sorted.slice(3);
  top.forEach((row) => wrap.append(skipRow(row)));
  if (rest.length > 0) {
    const more = el("details", "skip-more");
    more.append(el("summary", null, `其他 ${rest.length} 类`));
    rest.forEach((row) => more.append(skipRow(row)));
    wrap.append(more);
  }
  return wrap;

  function hintText(text) {
    return el("p", "hint", text);
  }
  function block(node) {
    wrap.append(node);
  }
}

function skipRow(row) {
  const node = el("div", "skip-row");
  const head = el("div", "skip-row-head");
  head.append(el("span", "skip-label", row.label));
  head.append(el("span", "skip-count", `${row.count} 个文件`));
  node.append(head);
  node.append(el("p", "skip-detail", row.detail));
  return node;
}
