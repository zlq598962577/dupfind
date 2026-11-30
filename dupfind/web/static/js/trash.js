/* 隔离区中心：全量口径（文件系统枚举）+ 本结果口径（按隔离区记录）。
 *
 * 两个口径必须分开显示，绝不混成一个数：
 * - 全量来自 /api/trash（trash_center）：枚举隔离区里的全部 payload 与逻辑
 *   批次，是「清空会删除什么、可以释放多少」的唯一依据；
 * - 「本结果可还原」来自 /api/restore/preview：按 manifest 记录逐条核对，
 *   只含 src 能归属到当前结果的文件，是全量的子集。它只用于还原入口与
 *   导航角标，不能冒充隔离区总量。
 */

import { $, el, formatBytes, formatTime, toast } from "./dom.js";
import { api } from "./api.js";
import { hasReport, state, trashErrorForView, trashForView } from "./state.js";

const REASON_TEXT = {
  not_found: "隔离区目录还不存在：完成一次处置后会自动创建。",
  trash_invalid: "这个目录不是 dupfind 的隔离区（缺少身份标记或记录不合法），拒绝处理。",
};

let refreshSeq = 0;

/** Windows 路径比较：大小写不敏感、统一反斜杠、去掉尾部分隔符。 */
function pathKey(path) {
  return String(path || "").replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
}

/** 后端 `_manifest_report_key` 只接受绝对盘符路径；相对路径的旧记录无从归属。 */
function isAbsoluteReportPath(path) {
  return /^[A-Za-z]:[\\/]/.test(String(path || ""));
}

/** 批次归属：manifest 的 report 与当前结果同一路径才算「本结果」。
 *  没有当前结果时无从判断，一律归「无法归属」，不能冒充「其他结果」。 */
function batchOwnership(batch, reportKey) {
  if (!batch.report || !isAbsoluteReportPath(batch.report) || !reportKey) return "unscoped";
  return pathKey(batch.report) === reportKey ? "own" : "other";
}

export function updateTrashNav() {
  // 角标是「本结果可还原的文件数」，不是隔离区总量（其他结果批次与未登记
  // 文件不在其中）。数量为 0 时也要显示隔离区目录是否存在，否则隔离区里
  // 堆着别的批次时用户会以为它空了。
  const badge = $("trashNavCount");
  const exists = Boolean(state.trash && state.trash.exists);
  // null = 还没核对（未加载结果或还原预览失败），不能当成 0 断言「没有」。
  const known = Boolean(hasReport() && state.trash && state.trash.restoreFiles != null);
  const count = known ? state.trash.restoreFiles : 0;
  if (count > 0) {
    badge.hidden = false;
    badge.textContent = String(count);
    badge.title = "本结果可还原的文件数（不含其他结果批次与未登记文件）";
  } else if (exists) {
    badge.hidden = false;
    badge.textContent = known ? "·" : "?";
    badge.title = known
      ? "隔离区里有文件，但没有属于本结果的可还原文件"
      : "无法按记录核对本结果可还原的文件（还原预览失败或未加载结果）";
  } else {
    badge.hidden = true;
    badge.title = "";
  }
}

function trashFigure(stats, label, value, hint) {
  const node = el("div", "trash-figure");
  node.append(el("span", "trash-figure-label", label));
  node.append(el("strong", "trash-figure-value", value));
  if (hint) node.append(el("span", "trash-figure-hint", hint));
  stats.append(node);
}

function renderBatchRow(batch, reportKey) {
  const row = el("div", "trash-batch");
  const head = el("div", "trash-batch-head");
  head.append(el("span", "trash-batch-title", batch.path));
  const ownership = batchOwnership(batch, reportKey);
  const tagClass = ownership === "own" ? "tag tag-keep" : ownership === "unscoped" ? "tag tag-unstable" : "tag";
  const tagText = ownership === "own" ? "属于本结果" : ownership === "unscoped" ? "无法归属" : "其他结果";
  const tag = el("span", tagClass, tagText);
  if (ownership === "unscoped") tag.title = "记录里没有可用的报告路径（旧版本、相对路径或未加载结果），无法判断属于哪份结果";
  head.append(tag);
  row.append(head);

  const parts = [];
  if (batch.modifiedAt) parts.push(formatTime(batch.modifiedAt));
  if (batch.actions) parts.push(`${batch.actions} 个动作记录`);
  if (batch.size) parts.push(`记录 ${formatBytes(batch.size)}`);
  if (batch.journalOnly) parts.push("仅 journal（快照未落盘）");
  row.append(el("span", "trash-batch-meta", parts.join(" · ") || "—"));
  return row;
}

export async function refreshTrash() {
  // 并发刷新只保留最后一次：序号不匹配的旧响应在 await 后直接丢弃，
  // 避免旧隔离区 / 旧报告的数字覆盖新结果。
  const seq = ++refreshSeq;
  const trash = trashForView();
  const reportPath = hasReport() ? state.view.reportPath : null;
  $("trashPath").textContent = trash || "—";
  const stats = $("trashStats");
  const batches = $("trashBatches");
  const scope = $("trashScope");
  stats.replaceChildren();
  batches.replaceChildren();
  scope.textContent = "";

  if (!trash) {
    // 有结果却没有隔离区路径 = 后端找不到同盘可写位置，不能再用盘符猜一个。
    const reason = trashErrorForView();
    stats.append(
      el(
        "p",
        "hint",
        reason
          ? `无法确定默认隔离区：${reason}`
          : "还没有当前结果：先加载一份结果，隔离区路径由结果所在磁盘决定。"
      )
    );
    state.trash = null;
    $("emptyBtn").disabled = true;
    $("restoreAllBtn").disabled = true;
    updateTrashNav();
    return false;
  }

  let center;
  try {
    center = await api(`/api/trash?trash=${encodeURIComponent(trash)}`);
  } catch (error) {
    if (seq !== refreshSeq) return false;
    state.trash = null;
    stats.append(el("p", "hint error-text", `无法读取隔离区：${error.message}`));
    scope.textContent = "隔离区全量口径不可用；为避免误删，清空按钮已禁用。";
    $("emptyBtn").disabled = true;
    $("restoreAllBtn").disabled = !hasReport();
    updateTrashNav();
    return false;
  }
  if (seq !== refreshSeq) return false;

  // 本结果口径单独请求：它失败不影响全量数字的展示
  let restorePreview = null;
  let restoreError = null;
  if (reportPath) {
    try {
      // 用后端返回的路径（绝对化后的）而不是请求参数：两处必须是同一个字符串。
      const params = new URLSearchParams({ reportPath, trash: center.trash || trash });
      restorePreview = await api(`/api/restore/preview?${params.toString()}`);
    } catch (error) {
      restoreError = error;
    }
    if (seq !== refreshSeq) return false;
  }

  const allBatches = Array.isArray(center.batches) ? center.batches : [];
  state.trash = {
    path: center.trash || trash,
    // 界面显示后端实际返回的路径：它才是预览/执行会用的那一个。
    // （正常情况下与请求参数相同；后端做了绝对化/统一格式时以它为准。）
    exists: Boolean(center.exists),
    reason: center.reason || null,
    message: center.message || null,
    fileCount: center.fileCount || 0,
    reclaimableBytes: center.reclaimableBytes || 0,
    bytes: center.bytes || 0,
    logicalBytes: center.logicalBytes || 0,
    manifestCount: center.manifestCount || 0,
    truncated: Boolean(center.truncated),
    fingerprintError: center.fingerprintError || null,
    batches: allBatches,
    restoreFiles: restorePreview ? restorePreview.totalFiles || 0 : null,
    restoreBytes: restorePreview ? restorePreview.totalBytes || 0 : null,
    restoreAlready: restorePreview ? restorePreview.totalAlready || 0 : 0,
  };
  // 页面顶部显示后端实际返回的隔离区路径：预览/执行用的就是它。
  $("trashPath").textContent = state.trash.path || "—";

  const reportKey = reportPath ? pathKey(reportPath) : "";
  const ownBatches = allBatches.filter((batch) => batchOwnership(batch, reportKey) === "own");
  const otherBatches = allBatches.filter((batch) => batchOwnership(batch, reportKey) === "other");
  const unscopedBatches = allBatches.filter((batch) => batchOwnership(batch, reportKey) === "unscoped");
  // 非法隔离区的统计字段都是初始化的 0；显示 0 会被误读成「目录是空的」。
  const invalid = center.reason === "trash_invalid";

  // 主数字：隔离区全量。空间只保留这一个口径（清空后可释放），
  // 「本结果可还原」只给文件数，避免两个空间数字并排误导。
  trashFigure(
    stats,
    "隔离区全量",
    invalid ? "—" : `${state.trash.fileCount} 个文件`,
    invalid
      ? "目录不是合法隔离区，无法统计"
      : state.trash.exists
        ? `清空后可释放 ${formatBytes(state.trash.reclaimableBytes)}`
        : "隔离区目录还不存在"
  );
  if (reportPath) {
    trashFigure(
      stats,
      "本结果可还原",
      restorePreview ? `${state.trash.restoreFiles} 个` : "—",
      restorePreview
        ? "按记录核对还能还原的文件（所有隔离区合计）"
        : "无法按记录核对，见下方提示"
    );
  } else {
    trashFigure(stats, "本结果可还原", "—", "先加载一份结果后才能按记录核对");
  }
  const batchHint = [];
  if (reportPath) batchHint.push(`本结果 ${ownBatches.length} 份`);
  if (otherBatches.length) batchHint.push(`其他结果 ${otherBatches.length} 份`);
  if (unscopedBatches.length) batchHint.push(`无法归属 ${unscopedBatches.length} 份`);
  trashFigure(
    stats,
    "逻辑批次",
    invalid ? "—" : `${allBatches.length} 份`,
    invalid ? "目录不是合法隔离区，无法统计" : batchHint.join(" · ") || "没有批次记录"
  );

  scope.textContent = reportPath
    ? "口径说明：「隔离区全量」按文件系统枚举，清空删除的就是这些文件；「本结果可还原」按隔离区里的记录逐条核对，只含能归属当前结果的文件，是跨隔离区的合计。两个数字不能互相替代。"
    : "当前没有可用的结果：只能看到隔离区全量；无法按记录核对「本结果可还原」。";

  if (center.reason === "trash_invalid") {
    stats.append(el("p", "hint error-text", `隔离区不可用：${center.message || REASON_TEXT.trash_invalid}`));
  } else if (!state.trash.exists) {
    stats.append(el("p", "hint", REASON_TEXT.not_found));
  } else if (restoreError) {
    stats.append(el("p", "hint warn-text", `无法核对本结果可还原的文件：${restoreError.message}`));
  }
  if (state.trash.truncated) {
    stats.append(
      el("p", "hint error-text", "隔离区文件数超过 Web 统计上限，上面的数字只是下限；清空会被拒绝，请用 CLI 分批处理。")
    );
  } else if (state.trash.fingerprintError) {
    stats.append(
      el("p", "hint error-text", `隔离区指纹不可用（${state.trash.fingerprintError}），无法在执行前复核隔离区是否变化；清空已禁用，请用 CLI 显式处理。`)
    );
  }
  if (restorePreview && restorePreview.truncated) {
    stats.append(el("p", "hint warn-text", "还原记录超出 Web 统计上限，本结果可还原的数字只是下限；请用 CLI 查看完整情况。"));
  }
  if (restorePreview && restorePreview.totalUnreadable) {
    stats.append(el("p", "hint warn-text", `另有 ${restorePreview.totalUnreadable} 份隔离区记录无法读取，未计入「本结果可还原」。`));
  }

  if (!state.trash.exists) {
    // 原因已在上面说明，这里不再重复
  } else if (state.trash.reason === "trash_invalid") {
    // 同上：非法隔离区的 message 已经在上面显示
  } else if (allBatches.length === 0) {
    batches.append(el("p", "hint", "隔离区里还没有批次记录（可能只有未登记文件）。"));
  } else {
    batches.append(el("h4", "trash-batches-title", "隔离区里的批次（逻辑批次：快照 + journal）"));
    allBatches.forEach((batch) => batches.append(renderBatchRow(batch, reportKey)));
  }

  updateTrashNav();
  // 存在但不是合法隔离区、枚举被截断、或指纹不可用时，无法安全清空：
  // 按钮同步禁用，不让用户点下去才看到错误。没有当前报告仍允许清空
  // （隔离区里可能有其他结果的批次与未登记文件）。
  $("emptyBtn").disabled =
    !state.trash.exists ||
    state.trash.reason === "trash_invalid" ||
    state.trash.truncated ||
    Boolean(state.trash.fingerprintError);
  $("restoreAllBtn").disabled = !hasReport();
  return true;
}

export function initTrash() {
  $("trashRefreshBtn").addEventListener("click", async () => {
    const ok = await refreshTrash();
    if (ok) toast("已刷新隔离区");
  });
  document.addEventListener("dupfind:trash-changed", () => refreshTrash());
  updateTrashNav();
}
