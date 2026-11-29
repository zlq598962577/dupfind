/* 报告加载与「当前结果」身份条、最近结果列表。 */

import { $, el, toast, formatBytes, formatTime, formatAge, basename } from "./dom.js";
import { api } from "./api.js";
import { state, hasReport } from "./state.js";
import { renderResults, resetFilters } from "./results.js";
import { renderScanDone } from "./scan.js";

// 报告加载请求序号：忽略/处置后的多次 reloadReport 可能乱序返回，
// 旧响应绝不能覆盖新视图
let loadSeq = 0;

const REASON_BADGE = {
  report_expired: "已过期",
  report_partial: "不完整",
  report_changed: "已变化",
  report_changing: "写入中",
  report_missing: "不存在",
  report_invalid: "不可用",
};

/** 当前结果的身份摘要，供顶栏与隔离区视图共用。 */
export function currentResultLabel() {
  if (!hasReport()) return null;
  const view = state.view;
  const summary = view.summary || {};
  const startedAt = (view.scan && view.scan.startedAt) || null;
  return {
    root: view.root || "—",
    name: basename(view.root || view.reportPath || ""),
    startedAt,
    groups: summary.groups || 0,
    confirmed: summary.confirmedGroups || 0,
    savings: summary.savingsBytes || 0,
    reportPath: view.reportPath,
  };
}

export function renderCurrentResult() {
  const chip = $("currentResult");
  const label = currentResultLabel();
  if (!label) {
    chip.hidden = true;
    return;
  }
  chip.hidden = false;
  $("currentResultTitle").textContent = label.name || label.root;
  $("currentResultMeta").textContent = `扫描于 ${formatTime(label.startedAt)} · ${label.groups} 组 · 可清理 ${formatBytes(label.savings)}`;
  const badge = $("currentResultBadge");
  const reason = state.capabilities && state.capabilities.reason;
  const freshness = state.capabilities && state.capabilities.freshness;
  if (reason) {
    badge.hidden = false;
    badge.textContent = REASON_BADGE[reason] || "受限";
    badge.className = "result-chip-badge warn";
  } else if (freshness === "fresh") {
    badge.hidden = false;
    badge.textContent = "可用";
    badge.className = "result-chip-badge ok";
  } else {
    badge.hidden = true;
  }
}

/** 加载报告。失败时清空视图并保留常驻错误——绝不让旧报告继续可操作。 */
export async function loadReport(path, options) {
  const opts = options || {};
  const target = String(path || "").trim();
  if (!target) {
    toast("请选择一份结果", true);
    return false;
  }
  const seq = ++loadSeq;
  try {
    const view = await api(`/api/report?path=${encodeURIComponent(target)}`);
    if (seq !== loadSeq) return false;
    const previousPath = state.view && state.view.reportPath;
    state.view = view;
    state.loadError = null;
    state.capabilities = (view.snapshot && view.snapshot.capabilities) || null;
    if (view.categoryLabels) state.categoryLabels = view.categoryLabels;
    if (Array.isArray(view.userCategories) && view.userCategories.length > 0) {
      state.userCategories = new Set(view.userCategories);
    }
    if (view.ignore && view.ignore.path) state.ignorePath = view.ignore.path;
    if (!opts.keepFilters && previousPath !== view.reportPath) resetFilters();
    // 门禁禁止清理时，残留的勾选必须立刻失效：同路径 reload 不走 resetFilters，
    // 旧选择会让操作栏继续显示「已选 N 组」。
    if (!state.capabilities || !state.capabilities.canApply) state.selected.clear();
    renderCurrentResult();
    renderResults();
    if (!opts.silent) {
      const summary = view.summary || {};
      toast(
        `已加载 ${summary.groups} 组：确认 ${summary.confirmedGroups} · 疑似 ${summary.suspectGroups} · 硬链接 ${summary.sharedGroups}`
      );
    }
    if (view.state && view.state.identityOk === false) {
      toast("结果已重新扫描，旧的处置记录不再适用，相关组已回到待处理", true);
    }
    return true;
  } catch (error) {
    if (seq !== loadSeq) return false;
    // 加载失败：整页只读 + 常驻错误。旧视图必须丢掉，否则用户会对着
    // 上一份报告执行处置。
    state.view = null;
    state.capabilities = null;
    state.selected.clear();
    state.loadError = `无法加载这份结果：${error.message}`;
    renderCurrentResult();
    renderResults();
    toast(`加载结果失败：${error.message}`, true);
    return false;
  }
}

export async function reloadReport(options) {
  if (!state.view) return;
  await loadReport(state.view.reportPath, Object.assign({ silent: true, keepFilters: true }, options));
}

export function openResults() {
  document.dispatchEvent(new CustomEvent("dupfind:open-results"));
}

// ---------- 最近结果 ----------

const REPORT_REASON_TEXT = {
  not_found: "结果目录还不存在：完成一次扫描后会自动创建。",
  not_a_directory: "结果目录路径指向了一个文件，无法列出结果。",
  permission_denied: "没有权限读取结果目录，请检查目录权限。",
  io_error: "读取结果目录时出错，请稍后重试。",
};

export async function refreshReports() {
  const list = $("reportList");
  let data;
  try {
    data = await api("/api/reports?limit=20");
  } catch (error) {
    list.replaceChildren(el("p", "hint error-text", `无法列出最近结果：${error.message}`));
    return;
  }
  state.reportDir = data.reportDir;
  $("reportDirPath").textContent = data.reportDir || "";
  list.replaceChildren();

  if (!data.readable) {
    $("reportDirHint").textContent = "不可用";
    list.append(el("p", "hint", REPORT_REASON_TEXT[data.reason] || "结果目录不可用。"));
    return;
  }
  $("reportDirHint").textContent = data.total ? `${data.total} 份` : "暂无";
  if (!data.reports || data.reports.length === 0) {
    list.append(el("p", "hint", "还没有扫描结果。选择文件夹开始第一次扫描。"));
    return;
  }
  const currentPath = state.view && state.view.reportPath;
  data.reports.forEach((report) => {
    const row = el("button", "report-row");
    row.type = "button";
    row.classList.toggle("active", Boolean(currentPath) && currentPath.toLowerCase() === report.path.toLowerCase());
    row.title = report.path;
    const main = el("span", "report-row-main");
    main.append(el("span", "report-name", report.name));
    main.append(el("span", "report-meta", `${formatTime(report.modifiedAt)} · ${formatAge(report.modifiedAt)} · ${formatBytes(report.size)}`));
    row.append(main);
    row.append(el("span", "report-go", "打开"));
    row.addEventListener("click", async () => {
      const ok = await loadReport(report.path);
      if (ok) openResults();
    });
    list.append(row);
  });
  if (data.truncated) {
    list.append(el("p", "hint", `只列出了前 ${data.limit} 份（共 ${data.total} 份）。`));
  }
}

// ---------- 初始化 ----------

export function initReports() {
  $("currentResult").addEventListener("click", openResults);
  $("gateRescanBtn").addEventListener("click", () => {
    document.dispatchEvent(new CustomEvent("dupfind:open-scan"));
  });
  document.addEventListener("dupfind:tasks-changed", () => refreshReports());
}

/** 扫描结束后：加载新报告、渲染完成页（含覆盖账），留在扫描视图。
 *
 * 不自动跳到结果页：完成页就是「先给结果，再给这次扫描看到了什么」，
 * 跳走会让覆盖账与跳过面板永远没人看。用户点「查看结果」再跳。
 */
export async function afterScan(task) {
  if (task.state === "failed") {
    renderScanDone(null, task);
    refreshReports();
    return;
  }
  let loaded = false;
  if (task.reportPath) {
    loaded = await loadReport(task.reportPath, { silent: true });
  }
  renderScanDone(loaded ? state.view : null, task);
  if (loaded) renderCurrentResult();
  refreshReports();
}
