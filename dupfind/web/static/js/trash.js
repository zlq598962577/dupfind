/* 隔离区中心：常驻入口、汇总、批次与清空护栏。
 *
 * 数据来自 /api/restore/preview（只读还原预览）。它统计的是「本结果
 * 可还原的文件」：能归属到当前结果、且 src 属于该组的 manifest 动作。
 * 它**不是**隔离区全量统计 —— 未登记文件、其他结果的批次、记录不合法
 * 的文件都不在其中，而清空会把它们一并删除。所以这里的数字与文案必须
 * 明确写成「本结果可还原」，绝不能冒充「隔离区总大小」。
 * 真正的文件系统口径（清空前预览）需要后端 inspect_trash / empty 预览
 * 端点，本批尚未提供。
 */

import { $, el, formatBytes, toast } from "./dom.js";
import { api } from "./api.js";
import { hasReport, state, trashForView } from "./state.js";

const REASON_TEXT = {
  not_found: "隔离区目录还不存在：完成一次处置后会自动创建。",
  permission_denied: "没有权限读取隔离区，请检查目录权限。",
  io_error: "读取隔离区时出错，请稍后重试。",
};

let refreshing = false;

export function updateTrashNav() {
  // 角标是「本结果可还原的文件数」，不是隔离区总量（其他结果批次与未登记
  // 文件不在其中）。数量为 0 时也要显示隔离区目录是否存在，否则隔离区里
  // 堆着别的批次时用户会以为它空了。
  const badge = $("trashNavCount");
  const count = state.trash ? state.trash.totalFiles : 0;
  const exists = Boolean(state.trash && state.trash.exists);
  if (count > 0) {
    badge.hidden = false;
    badge.textContent = String(count);
    badge.title = "本结果可还原的文件数";
  } else if (exists) {
    badge.hidden = false;
    badge.textContent = "·";
    badge.title = "隔离区里有文件，但没有属于本结果的可还原文件";
  } else {
    badge.hidden = true;
    badge.title = "";
  }
}

export async function refreshTrash() {
  if (refreshing) return;
  const trash = trashForView();
  $("trashPath").textContent = trash || "—";
  const stats = $("trashStats");
  const batches = $("trashBatches");
  const scope = $("trashScope");
  stats.replaceChildren();
  batches.replaceChildren();

  if (!trash) {
    stats.append(el("p", "hint", "还没有当前结果：隔离区入口按当前扫描的盘符派生，先加载一份结果。"));
    scope.textContent = "";
    state.trash = null;
    $("emptyBtn").disabled = true;
    $("restoreAllBtn").disabled = true;
    updateTrashNav();
    return;
  }
  scope.textContent = hasReport()
    ? "统计口径：本结果可还原的文件（按隔离区里的记录逐条核对）。清空会连同未登记文件与其他结果的批次一起删除，那些不在下面的数字里。"
    : "当前没有可用的结果：无法归属任何批次，只能看到隔离区目录是否存在。";

  refreshing = true;
  try {
    const params = new URLSearchParams({ reportPath: state.view ? state.view.reportPath : "" , trash });
    const preview = await api(`/api/restore/preview?${params.toString()}`);
    const bucket = (preview.trashes || []).find((item) => item.exists) || null;
    state.trash = {
      path: trash,
      totalFiles: preview.totalFiles || 0,
      totalBytes: preview.totalBytes || 0,
      totalAlready: preview.totalAlready || 0,
      truncated: Boolean(preview.truncated),
      exists: Boolean(bucket),
      bucket,
      preview,
    };

    const summary = el("div", "trash-summary");
    const figure = (label, value, hint) => {
      const node = el("div", "trash-figure");
      node.append(el("span", "trash-figure-label", label));
      node.append(el("strong", "trash-figure-value", value));
      if (hint) node.append(el("span", "trash-figure-hint", hint));
      stats.append(node);
    };
    figure("本结果可还原", `${preview.totalFiles || 0} 个`, "隔离区里还能还原的文件");
    figure("对应大小", formatBytes(preview.totalBytes || 0), "这些文件的大小，不是清空后可释放量");
    figure("已在原处", `${preview.totalAlready || 0} 个`, "已还原、无需再动");
    if (preview.totalOtherReportManifests) {
      figure("其他结果批次", `${preview.totalOtherReportManifests} 份`, "清空时会一并删除，不在此数字内");
    }
    stats.append(summary);

    if (preview.truncated) {
      stats.append(el("p", "hint error-text", "隔离区记录超出 Web 统计上限，下面的数字只是下限；请用 CLI 查看完整情况。"));
    }
    if (preview.totalUnreadable) {
      stats.append(el("p", "hint warn-text", `另有 ${preview.totalUnreadable} 份隔离区记录无法读取，未计入统计。`));
    }

    if (bucket) {
      const row = el("div", "trash-batch");
      row.append(el("span", "trash-batch-title", bucket.path));
      const parts = [];
      if (bucket.files) parts.push(`${bucket.files} 个可还原文件`);
      if (bucket.bytes) parts.push(formatBytes(bucket.bytes));
      if (bucket.groups) parts.push(`${bucket.groups} 组来自本结果`);
      if (bucket.alreadyRestored) parts.push(`${bucket.alreadyRestored} 个已在原处`);
      if (bucket.missing) parts.push(`${bucket.missing} 个缺失`);
      if (bucket.conflicts) parts.push(`${bucket.conflicts} 个原位置已有文件`);
      if (bucket.unscopedManifests) parts.push(`${bucket.unscopedManifests} 份记录无法归属`);
      if (bucket.otherReportManifests) parts.push(`${bucket.otherReportManifests} 份属于其他结果`);
      if (bucket.unreadable) parts.push(`${bucket.unreadable} 份无法读取`);
      row.append(el("span", "trash-batch-meta", parts.join(" · ") || "没有可还原的文件"));
      batches.append(row);
    } else {
      batches.append(el("p", "hint", "隔离区目录还不存在：完成一次处置后会自动创建。"));
    }
  } catch (error) {
    state.trash = null;
    stats.append(el("p", "hint error-text", `无法读取隔离区：${error.message}`));
  } finally {
    refreshing = false;
    updateTrashNav();
    // 只要隔离区目录存在就允许清空：里面可能有本结果之外的批次或未登记
    // 文件，按「本结果可还原 0 个」禁用会让用户永远清不掉它们。
    $("emptyBtn").disabled = !state.trash || !state.trash.exists;
    $("restoreAllBtn").disabled = !hasReport();
  }
}

export function initTrash() {
  $("trashRefreshBtn").addEventListener("click", () => {
    refreshTrash();
    toast("已刷新隔离区");
  });
  document.addEventListener("dupfind:trash-changed", () => refreshTrash());
  updateTrashNav();
}
