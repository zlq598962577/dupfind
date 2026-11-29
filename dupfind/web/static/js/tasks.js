/* 任务面板：消费 /api/tasks，刷新后接管运行中的扫描与处置。 */

import { $, el, formatDuration, formatTime } from "./dom.js";
import { api } from "./api.js";
import { PHASE_TEXT, state } from "./state.js";
import { adoptScanTask } from "./scan.js";
import { renderDisposalProgress, pollDisposal, adoptDisposalTask } from "./disposal.js";

const SCAN_STATE_TEXT = { running: "进行中", succeeded: "已完成", cancelled: "已取消", failed: "失败" };
const DISPOSAL_KIND_TEXT = { apply: "移入隔离区", restore: "还原", empty: "清空隔离区" };

let refreshTimer = null;

function taskRow(title, meta, badgeText, badgeClass, onClick) {
  const row = el("button", "task-row");
  row.type = "button";
  const main = el("span", "task-row-main");
  main.append(el("span", "task-row-title", title));
  main.append(el("span", "task-row-meta", meta));
  row.append(main);
  row.append(el("span", `task-badge ${badgeClass || ""}`, badgeText));
  if (onClick) row.addEventListener("click", onClick);
  else row.disabled = true;
  return row;
}

/**
 * 任务行文案只用 /api/tasks 摘要里真实存在的字段。
 *
 * 摘要字段由 server.py 的 TASK_SUMMARY_FIELDS 决定：扫描只有 phase /
 * processedGroups / durationMs，没有 filesScanned / candidateGroups /
 * confirmedGroups；处置的大小只有 *Text 字符串，没有 *Bytes。读不存在的
 * 字段会恒得 0，把「已扫十几万文件」显示成「0 个文件」。
 */
function scanMeta(task) {
  const parts = [PHASE_TEXT[task.phase] || task.phase || "—"];
  if (task.state === "running" && task.processedGroups) {
    parts.push(`已核对 ${task.processedGroups} 组`);
  } else if (task.state !== "running") {
    parts.push(`用时 ${formatDuration(task.durationMs || 0)}`);
  }
  parts.push(formatTime(task.startedAt));
  return parts.join(" · ");
}

function disposalMeta(task) {
  const parts = [DISPOSAL_KIND_TEXT[task.kind] || task.kind];
  if (task.kind === "apply") {
    parts.push(`${task.processedGroups || 0} / ${task.totalGroups || 0} 组`);
    if (task.movedFiles) parts.push(`移动 ${task.movedFiles} 个 · ${task.movedText || "0 B"}`);
  } else if (task.kind === "restore") {
    if (task.restoredFiles) parts.push(`还原 ${task.restoredFiles} 个 · ${task.restoredText || "0 B"}`);
  } else if (task.kind === "empty") {
    if (task.emptiedText) parts.push(`释放 ${task.emptiedText}`);
  }
  if (task.state !== "running") parts.push(`用时 ${formatDuration(task.durationMs || 0)}`);
  parts.push(formatTime(task.startedAt));
  return parts.join(" · ");
}

let refreshing = false;

export async function refreshTasks() {
  // 视图切换、2 秒定时器、tasks-changed 都会调用：并发时两个调用都会看到
  // 「running 且 id 为 null」并各自接管，导致双轮询。
  if (refreshing) return;
  refreshing = true;
  const list = $("taskList");
  let data;
  try {
    data = await api("/api/tasks?limit=20");
  } catch (error) {
    list.replaceChildren(el("p", "hint error-text", `无法读取任务：${error.message}`));
    refreshing = false;
    return;
  }
  const scans = data.scan || [];
  const disposals = data.disposal || [];
  list.replaceChildren();

  const runningScan = scans.find((task) => task.state === "running");
  if (runningScan && !state.taskId) {
    // 刷新页面后接管仍在跑的扫描：进度条与轮询都要恢复，否则用户
    // 只能盯着「开始扫描」按钮，不知道后台还在跑
    adoptScanTask(runningScan);
  }
  const runningDisposal = disposals.find((task) => task.state === "running");
  if (runningDisposal && !state.disposalTaskId) {
    // 接管运行中的处置：打开进度框继续轮询，避免用户重复发起同一隔离区的任务。
    // 停止按钮等控件由 adoptDisposalTask 按 kind 重建，不能在这里清空就算。
    adoptDisposalTask(runningDisposal);
  }

  if (scans.length === 0 && disposals.length === 0) {
    list.append(el("p", "hint", "还没有任务。"));
    refreshing = false;
    return;
  }

  if (scans.length) {
    list.append(el("h4", "task-group-title", "扫描"));
    scans.slice(0, 5).forEach((task) => {
      const badgeClass = task.state === "running" ? "running" : task.state === "failed" ? "failed" : "";
      const row = taskRow(
        task.root || "扫描",
        scanMeta(task),
        SCAN_STATE_TEXT[task.state] || task.state,
        badgeClass,
        task.state === "succeeded" && task.reportPath
          ? () => document.dispatchEvent(new CustomEvent("dupfind:open-report", { detail: { path: task.reportPath } }))
          : null
      );
      list.append(row);
    });
  }
  if (disposals.length) {
    list.append(el("h4", "task-group-title", "处置"));
    disposals.slice(0, 5).forEach((task) => {
      const badgeClass = task.state === "running" ? "running" : task.state === "failed" ? "failed" : "";
      const label = task.state === "running" ? "进行中" : task.state === "failed" ? "失败" : "完成";
      list.append(taskRow(task.trash || DISPOSAL_KIND_TEXT[task.kind] || "处置", disposalMeta(task), label, badgeClass, null));
    });
  }

  // 有运行中的任务时保持轮询，任务一结束面板就自动更新
  const anyRunning = scans.some((task) => task.state === "running") || disposals.some((task) => task.state === "running");
  if (refreshTimer) clearTimeout(refreshTimer);
  refreshTimer = anyRunning ? setTimeout(refreshTasks, 2000) : null;
  refreshing = false;
}

export function initTasks() {
  document.addEventListener("dupfind:tasks-changed", () => refreshTasks());
  document.addEventListener("dupfind:open-report", (event) => {
    const detail = event.detail || {};
    if (detail.path) document.dispatchEvent(new CustomEvent("dupfind:load-report", { detail }));
  });
}
