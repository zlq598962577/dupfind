/* 处置流程：清理清单抽屉、预览弹窗、计划令牌、409 重预览、进度、还原与清空确认。 */

import {
  $, el, button, toast, formatBytes, formatDuration, basename,
  openModal, closeModal, openDrawer, closeDrawer, previewRow, previewTable,
} from "./dom.js";
import { api, isStalePlan, PREVIEW_REQUIRED, GATE_CODES } from "./api.js";
import {
  DISPOSAL_PHASE_TEXT, DISPOSAL_TITLE_TEXT, KEEP_TEXT, MAX_BATCH_GROUPS,
  POLL_INTERVAL, gateMessage, hasReport, state, trashErrorForView, trashForView,
} from "./state.js";
import { freedForGroup, keeperInfoFor, removalPathsFor, selectionStats, selectedGroups } from "./results.js";
import { reloadReport } from "./reports.js";

// 从处置进度框打开还原确认框时，取消后要把进度框（含「清空隔离区」）还回去
let restoreReturnProgress = false;
// 还原预览请求序号：连续点不同组的「还原此组」时，旧预览不能覆盖新确认框
let restoreSeq = 0;

export function syncSelectionBar() {
  const stats = selectionStats();
  const bar = $("actionBar");
  bar.hidden = stats.groups === 0;
  $("actionGroups").textContent = `已选 ${stats.groups} 组`;
  $("actionDetail").textContent = `预计移动 ${stats.files} 个文件 · 释放 ${formatBytes(stats.bytes)}`;
  // 栏隐藏时按钮点不到，但门禁切换后要确保它不会带着旧状态被重新显示
  $("actionPreviewBtn").disabled = !state.capabilities || !state.capabilities.canPreview;
}

// ---------- 清理清单抽屉 ----------

export function renderDrawer() {
  const groups = selectedGroups();
  const stats = selectionStats();
  const summary = $("drawerSummary");
  summary.replaceChildren();
  const big = el("div", "drawer-big");
  big.append(el("strong", null, `${stats.groups} 组 · 移走 ${stats.files} 个文件`));
  big.append(el("span", "preview-big", `释放 ${formatBytes(stats.bytes)}`));
  summary.append(big);
  summary.append(el("p", "hint", "文件先移入隔离区（可还原）；清空隔离区后才真正释放空间。"));

  const body = $("drawerBody");
  body.replaceChildren();
  if (groups.length === 0) {
    body.append(el("p", "hint", "清单是空的。在结果页勾选要清理的组。"));
  }
  groups.forEach((group) => {
    const row = el("div", "drawer-row");
    // 与预览/执行同一口径：逐组改选优先，其次全局策略，最后服务端推荐。
    const keeper = keeperInfoFor(group);
    const main = el("div", "drawer-row-main");
    const partial = state.removeChoices.has(group.id);
    main.append(el("span", "drawer-row-title", `${group.files.length} 个文件 · ${formatBytes(group.size)} · 可释放 ${formatBytes(freedForGroup(group))}`));
    if (keeper.path) {
      main.append(el("code", "drawer-row-keep", `保留 ${keeper.path}${keeper.explicit ? "（逐组改选）" : ""}`));
      if (keeper.clusterPaths.length > 1) {
        main.append(el("span", "hint", `同一份数据还有 ${keeper.clusterPaths.length - 1} 个路径，整簇一起保留`));
      }
    }
    if (partial) {
      main.append(el("span", "hint", "只移走勾选的副本，其余保留在原地"));
    }
    row.append(main);
    row.append(
      button("移出", "ghost-btn small", () => {
        state.selected.delete(group.id);
        state.removeChoices.delete(group.id);
        renderDrawer();
        syncSelectionBar();
        document.dispatchEvent(new CustomEvent("dupfind:selection-changed"));
      })
    );
    body.append(row);
  });

  const foot = $("drawerFoot");
  foot.replaceChildren();
  foot.append(button("关闭", "ghost-btn", closeDrawer));
  const go = el("button", "primary-btn danger", "移入隔离区（可还原）");
  go.type = "button";
  go.disabled =
    groups.length === 0 ||
    groups.length > MAX_BATCH_GROUPS ||
    !hasReport() ||
    !state.capabilities ||
    !state.capabilities.canPreview;
  go.addEventListener("click", () => {
    closeDrawer();
    previewDisposal();
  });
  foot.append(go);
}

// ---------- 预览 ----------

export async function previewDisposal() {
  if (!hasReport()) return;
  // 与抽屉/操作栏同一集合：只处置此刻仍可处置的勾选，残留 id 不进预览。
  const groups = selectedGroups();
  if (groups.length === 0) return;
  if (groups.length > MAX_BATCH_GROUPS) {
    toast(`一次最多 ${MAX_BATCH_GROUPS} 组，请分批处理`, true);
    return;
  }
  if (!state.capabilities || !state.capabilities.canPreview) {
    toast(gateMessage() || "当前结果不能预览处置", true);
    return;
  }
  // 逐组改选以 items 形状发给后端（M4）：没改选的组只发 groupId，
  // 保留项仍由服务端按全局策略与保护规则决定，前端不重复推导。
  // 逐文件勾选同理：removePaths 只发勾选的完整物理簇，缺省即整组处置。
  const items = groups.map((group) => {
    const item = { groupId: group.id };
    const chosen = state.keeperChoices.get(group.id);
    if (chosen) item.keepPath = chosen;
    const removePaths = removalPathsFor(group);
    if (removePaths) item.removePaths = removePaths;
    return item;
  });
  const changedCount = groups.filter((group) => state.keeperChoices.has(group.id)).length;
  // 与上面实际发出的 removePaths 同源：勾选已失效、回落到整组处置的组不算部分处置。
  const partialCount = groups.filter((group) => removalPathsFor(group)).length;
  $("actionPreviewBtn").disabled = true;
  try {
    const preview = await api("/api/apply/preview", {
      method: "POST",
      body: {
        reportPath: state.view.reportPath,
        items,
        keep: state.keep,
        trash: trashForView(),
        minSavings: $("minSavingsInput").value.trim() || "0",
        verifyContent: $("verifyContentInput").checked,
      },
    });
    // 计划只随这次预览的弹窗闭包传递：用户关掉弹窗去改筛选后，
    // 旧计划绝不能被下一次点击复用。
    const plan = preview.planId && preview.planToken
      ? { planId: preview.planId, planToken: preview.planToken }
      : null;
    showPreview(preview, plan, { changedCount, partialCount });
  } catch (error) {
    toast(`无法生成预览：${error.message}`, true);
  } finally {
    // 恢复成「门禁允许吗」而不是无条件可用
    $("actionPreviewBtn").disabled = !state.capabilities || !state.capabilities.canPreview;
  }
}

/**
 * 逐组明细：每组保留哪一份、移走哪些文件、释放多少、为什么跳过。
 *
 * 内容在展开时才建 DOM：100 组 × 上百个待移动路径全量渲染会让弹窗卡顿，
 * 而 summary 已给出 keeper 与数量，够用户先扫一遍。
 */
function buildPreviewGroups(preview) {
  const rows = Array.isArray(preview.groups) ? preview.groups : [];
  if (rows.length === 0) return null;
  const block = el("div", "preview-block");
  const head = el("div", "preview-groups-head");
  head.append(el("h3", null, `逐组明细（${rows.length}）`));
  head.append(el("span", "hint", "点开核对每组保留哪一份、将移走哪些文件"));
  block.append(head);

  const list = el("div", "preview-groups");
  rows.forEach((row, index) => {
    const item = el("details", "preview-group");
    const summary = el("summary", "preview-group-head");
    summary.append(el("span", "preview-group-id", `#${row.groupId}`));
    if (row.skipped) {
      summary.append(el("span", "preview-group-skip", `跳过：${row.skippedReason || row.skipped}`));
      item.append(summary);
      list.append(item);
      return;
    }
    summary.append(el("span", "preview-group-keep", `保留 ${basename(row.keepPath || "") || "—"}`));
    summary.append(
      el("span", "preview-group-num", `移走 ${row.filesToMove} 个 · 释放 ${row.freedText || formatBytes(row.freedBytes)}`)
    );
    item.append(summary);
    item.addEventListener("toggle", () => {
      if (!item.open || item.dataset.rendered) return;
      item.dataset.rendered = "1";
      item.append(buildPreviewGroupBody(row));
    });
    // 前两组默认展开：既不淹没弹窗，也让用户一眼看到明细长什么样。
    // 展开内容同步建好，不依赖 toggle 事件在初始 open 时一定触发。
    if (index < 2) {
      item.open = true;
      item.dataset.rendered = "1";
      item.append(buildPreviewGroupBody(row));
    }
    list.append(item);
  });
  block.append(list);
  return block;
}

function buildPreviewGroupBody(row) {
  const body = el("div", "preview-group-body");
  const keepPaths = Array.isArray(row.keepPaths) && row.keepPaths.length ? row.keepPaths : row.keepPath ? [row.keepPath] : [];
  body.append(el("h4", "preview-group-sub", keepPaths.length > 1 ? `保留（${keepPaths.length} 个路径 · 同一份数据）` : "保留"));
  const keepList = el("div", "preview-file-list");
  keepPaths.forEach((path) => {
    const line = el("div", "preview-file preview-file-keep");
    line.append(el("code", "preview-file-path", path));
    keepList.append(line);
  });
  body.append(keepList);

  const removals = Array.isArray(row.removals) ? row.removals : [];
  body.append(el("h4", "preview-group-sub", `将移走（${removals.length} 个文件）`));
  const removalList = el("div", "preview-file-list");
  removals.forEach((removal) => {
    const line = el("div", "preview-file");
    line.append(el("code", "preview-file-path", removal.path));
    line.append(el("span", "preview-file-size", formatBytes(removal.size)));
    removalList.append(line);
  });
  if (removals.length === 0) removalList.append(el("p", "hint", "没有待移动的文件。"));
  body.append(removalList);
  return body;
}

function showPreview(preview, plan, extras) {
  const nodes = [];
  const summary = el("div", "preview-summary");
  summary.append(el("strong", null, `${preview.groupCount} 组 · ${preview.fileCount} 个文件`));
  summary.append(el("span", "preview-big", `释放 ${preview.freedText}`));
  nodes.push(summary);

  nodes.push(previewRow("保留策略", KEEP_TEXT[preview.keepMode] || preview.keepMode));
  const changedCount = (extras && extras.changedCount) || 0;
  if (changedCount > 0) {
    nodes.push(previewRow("逐组改选", `${changedCount} 组（下方逐组明细列出实际保留项）`));
  }
  const partialCount = (extras && extras.partialCount) || 0;
  if (partialCount > 0) {
    nodes.push(previewRow("逐文件勾选", `${partialCount} 组只移走部分副本（下方明细列出每个文件）`));
  }
  nodes.push(previewRow("隔离区", preview.trash));
  nodes.push(previewRow("说明", "文件先移入隔离区，磁盘空间要清空隔离区后才释放"));
  if (preview.estimatedSeconds > 0) {
    nodes.push(previewRow("预计耗时", formatDuration(preview.estimatedSeconds * 1000)));
  }

  if (preview.missingFiles > 0) {
    nodes.push(
      el("p", "hint warn-text", `有 ${preview.missingFiles} 个待移动文件已不在磁盘上（可能被其他程序移动或删除），它们会被跳过，不影响其余文件。`)
    );
  }

  if (preview.skippedByReason && preview.skippedByReason.length > 0) {
    const block = el("div", "preview-block");
    block.append(el("h3", null, "未纳入处置的组"));
    const table = el("div", "preview-table");
    preview.skippedByReason.forEach((item) => {
      const line = el("div", "preview-line");
      line.append(el("span", "preview-key", item.reason));
      line.append(el("span", "preview-num", `${item.groups} 组`));
      table.append(line);
    });
    block.append(table);
    nodes.push(block);
  }

  // 逐组明细（D5）：keeper / removals / freed / skipped 全部来自预览响应，
  // 与计划令牌同源。这里替代旧的「前 12 组跳过」摘要，完整列出每一组。
  const groupsBlock = buildPreviewGroups(preview);
  if (groupsBlock) nodes.push(groupsBlock);

  nodes.push(previewTable("按目录", preview.byDirectory, "directory"));
  nodes.push(previewTable("按扩展名", preview.byExtension, "extension"));

  const foot = [button("取消", "ghost-btn", closeModal)];

  if (preview.fileCount === 0) {
    nodes.push(el("p", "hint", "没有可处置的文件。"));
    openModal("预览", nodes, foot);
    return;
  }

  if (preview.requiresConfirmation) {
    // 只有「规模超过阈值」才要求输入 DELETE；缺 confirm 时后端返回
    // preview_required + current.confirmRequired=true，前端据此回到这里。
    const confirmRow = el("label", "confirm-row");
    confirmRow.append(el("span", null, "本次规模较大，请输入 DELETE 确认："));
    const input = document.createElement("input");
    input.id = "confirmInput";
    input.autocomplete = "off";
    input.placeholder = "DELETE";
    confirmRow.append(input);
    nodes.push(confirmRow);
    const go = el("button", "primary-btn danger", "移入隔离区");
    go.type = "button";
    go.disabled = true;
    input.addEventListener("input", () => {
      go.disabled = input.value.trim() !== "DELETE";
    });
    go.addEventListener("click", () => startDisposal(plan, true));
    foot.push(go);
    openModal("确认处置", nodes, foot);
    input.focus();
    return;
  }

  const go = el("button", "primary-btn danger", "移入隔离区");
  go.type = "button";
  go.addEventListener("click", () => startDisposal(plan, false));
  foot.push(go);
  openModal("确认处置", nodes, foot);
}

async function startDisposal(plan, confirm) {
  if (!plan) {
    // 没有可执行计划：绝不能退回「按当前参数重算」
    closeModal();
    toast("没有可执行的计划，请重新预览", true);
    return;
  }
  closeModal();
  showProgressModal("apply");
  // 请求返回前就占住 id：否则 tasks.js 的轮询会看到「running 但 id 为 null」
  // 而接管，与本函数的 pollDisposal 形成两条链
  state.disposalTaskId = "starting";
  try {
    const task = await api("/api/apply", {
      method: "POST",
      body: { planId: plan.planId, planToken: plan.planToken, confirm },
    });
    state.disposalTaskId = task.id;
    renderDisposalProgress(task);
    pollDisposal(task.id);
  } catch (error) {
    state.disposalTaskId = null;
    $("progressModal").hidden = true;
    await handleDisposalError(error, { kind: "apply" });
  }
}

/** 统一 409 / 门禁流程：能重预览就重预览，不能就说明原因。 */
async function handleDisposalError(error, context) {
  const ctx = context || {};
  if (error.code === PREVIEW_REQUIRED) {
    if (error.current && error.current.confirmRequired) {
      toast("本次规模较大，请回到预览弹窗输入 DELETE 再执行", true);
    } else {
      toast(`${error.message}（已为你重新打开预览）`, true);
      if (ctx.kind === "apply") previewDisposal();
    }
    return;
  }
  if (error.code === "trash_busy") {
    // 隔离区被占用是「稍后再试」，预览并没有作废：重新预览只会再撞一次，
    // 还白白消耗计划。保留当前计划，等用户稍后自己点。
    toast(`${error.message}（计划仍然有效，稍后再试即可）`, true);
    return;
  }
  if (error.code && GATE_CODES.has(error.code)) {
    // 报告本身不可清理（过期/不完整/已变化）：刷新视图，让常驻横幅与
    // 按钮禁用生效，而不是只弹一次 toast 后页面继续显示「可清理」。
    toast(error.message, true);
    await reloadReport();
    return;
  }
  if (isStalePlan(error)) {
    // 计划/报告/隔离区变了：刷新视图，让用户在新状态上重新预览
    toast(`${error.message}（已刷新结果）`, true);
    await reloadReport();
    if (ctx.kind === "apply" && state.selected.size > 0) previewDisposal();
    return;
  }
  toast(error.message, true);
}

// ---------- 进度 ----------

function showProgressModal(kind) {
  if (state.disposalTimer) {
    clearTimeout(state.disposalTimer);
    state.disposalTimer = null;
  }
  state.disposalTaskId = null;
  $("progressTitle").textContent = DISPOSAL_TITLE_TEXT[kind] || "处置中";
  $("disposalPhase").textContent = "准备中";
  $("disposalDetail").textContent = kind === "apply" ? "0 / 0 组" : "";
  $("disposalBar").firstElementChild.style.width = "0%";
  $("disposalStats").replaceChildren();
  $("progressFoot").replaceChildren();
  if (kind === "apply") {
    const stop = el("button", "secondary-btn", "停止");
    stop.type = "button";
    stop.id = "stopDisposalBtn";
    stop.addEventListener("click", cancelDisposal);
    $("progressFoot").append(stop);
  }
  $("progressModal").hidden = false;
}

export function renderDisposalProgress(task) {
  $("disposalPhase").textContent = DISPOSAL_PHASE_TEXT[task.phase] || task.phase || "处理中";
  const isApply = task.kind === "apply";
  const total = task.totalGroups || 0;
  const done = task.processedGroups || 0;
  $("disposalDetail").textContent = isApply ? `${done} / ${total} 组` : "";
  const percent = !isApply || total === 0
    ? (task.state === "running" ? 0 : 100)
    : Math.min(100, Math.round((done / total) * 100));
  $("disposalBar").firstElementChild.style.width = `${percent}%`;

  const stats = $("disposalStats");
  stats.replaceChildren();
  if (!isApply) {
    if (task.kind === "restore") {
      if (task.state === "running") {
        stats.append(el("span", "hint", "正在按 manifest 还原文件…"));
        return;
      }
      const moved = Math.max(0, (task.restoredFiles || 0) - (task.alreadyRestored || 0));
      statRow(stats, [
        ["已还原", `${moved} 个`],
        ["已在原处", String(task.alreadyRestored || 0)],
        ["总大小", task.restoredText || "0 B"],
        ["缺失", String(task.missingFiles || 0)],
        ["失败", String(task.failedFiles || 0)],
      ]);
      if (task.stateSynced === false) {
        stats.append(el("p", "hint warn-text", "处置状态未能同步：页面可能仍把这些组显示为已处置。"));
      }
    } else if (task.kind === "empty") {
      if (task.state === "running") {
        stats.append(el("span", "hint", "正在删除隔离区文件…"));
        return;
      }
      statRow(stats, [
        ["已删除", `${task.emptiedFiles || 0} 个`],
        ["实际释放", task.emptiedText || "0 B"],
        ["失败", String(task.failedFiles || 0)],
      ]);
      if (task.sharedFiles) {
        stats.append(
          el("p", "hint warn-text", `另有 ${task.sharedFiles} 个文件的硬链接仍在隔离区外，${formatBytes(task.sharedBytes || 0)} 未真正释放。`)
        );
      }
    }
    return;
  }
  statRow(stats, [
    ["已移动", `${task.movedFiles} 个`],
    ["释放", task.movedText || "0 B"],
    ["跳过", String(task.skippedFiles || 0)],
    ["失败", String(task.failedFiles || 0)],
  ]);
  if (task.state === "running" && done > 0 && total > done && task.durationMs > 0) {
    const remaining = Math.round((task.durationMs / done) * (total - done));
    stats.append(el("span", "hint", `预计剩余 ${formatDuration(remaining)}`));
  }
}

function statRow(container, pairs) {
  pairs.forEach(([label, value]) => {
    const node = el("span");
    node.append(document.createTextNode(`${label} `));
    node.append(el("b", null, value));
    container.append(node);
  });
}

async function cancelDisposal() {
  const taskId = state.disposalTaskId;
  const node = $("stopDisposalBtn");
  if (!taskId) return;
  if (node) {
    node.disabled = true;
    node.textContent = "停止中…";
  }
  try {
    const result = await api(`/api/disposal/${encodeURIComponent(taskId)}/cancel`, { method: "POST" });
    if (result.cancelled) {
      $("disposalPhase").textContent = "正在停止…（当前组完成后生效）";
    } else {
      toast("任务已经结束，无需停止");
    }
  } catch (error) {
    if (node) {
      node.disabled = false;
      node.textContent = "停止";
    }
    toast(`停止失败：${error.message}`, true);
  }
}

/**
 * 接管一个已经在后台运行的任务（页面刷新后）。
 *
 * 不能只清空进度框的按钮：apply 任务要保留「停止」，否则用户看着进度
 * 却无法叫停；restore/empty 不需要停止按钮。进度框的骨架与标题都由
 * showProgressModal 按 kind 建好，这里只补任务 id 与首次渲染。
 */
export function adoptDisposalTask(task) {
  if (!task || task.state !== "running" || state.disposalTaskId) return;
  showProgressModal(task.kind);
  state.disposalTaskId = task.id;
  renderDisposalProgress(task);
  pollDisposal(task.id);
}

export function pollDisposal(taskId, attempt) {
  const tries = attempt || 0;
  // 与 pollScan 同理：先清旧定时器，避免两条轮询链互相覆盖
  if (state.disposalTimer) {
    clearTimeout(state.disposalTimer);
    state.disposalTimer = null;
  }
  state.disposalTimer = setTimeout(async () => {
    if (state.disposalTaskId !== taskId) return;
    try {
      const task = await api(`/api/disposal/${encodeURIComponent(taskId)}`);
      if (state.disposalTaskId !== taskId) return;
      renderDisposalProgress(task);
      if (task.state === "running") {
        pollDisposal(taskId, 0);
        return;
      }
      await finishDisposal(task);
    } catch (error) {
      // 服务端任务很可能还在跑：不能立刻关进度框、丢掉任务 id
      if (tries >= 10) {
        $("disposalPhase").textContent = "进度未知";
        $("disposalStats").append(
          el("p", "hint error-text", `无法获取任务进度（${error.message}）。任务可能仍在后台执行，请稍后刷新页面查看。`)
        );
        $("progressFoot").replaceChildren(button("关闭", "secondary-btn", () => { $("progressModal").hidden = true; }));
        state.disposalTaskId = null;
        return;
      }
      toast("处置进度查询失败，正在重试…", true);
      pollDisposal(taskId, tries + 1);
    }
  }, POLL_INTERVAL);
}

async function finishDisposal(task) {
  state.disposalTaskId = null;
  state.lastDisposal = task;
  const foot = $("progressFoot");
  foot.replaceChildren();
  const movedAnything = task.movedFiles > 0;
  if (task.state === "failed") {
    $("disposalPhase").textContent = "失败";
    $("disposalStats").append(el("p", "hint error-text", task.error || task.message || "未知错误"));
  } else {
    $("disposalPhase").textContent = task.state === "cancelled" ? "已停止" : task.message || "完成";
    $("disposalBar").firstElementChild.style.width = "100%";
  }

  if (task.kind === "apply" && !task.stateWritten) {
    $("disposalStats").append(
      el("p", "hint error-text", "处置状态未能写入磁盘：下次加载结果时这些组可能仍显示为待处理，可在卡片上手动标记「已忽略」修正。")
    );
  }

  foot.append(button("关闭", "secondary-btn", () => { $("progressModal").hidden = true; }));

  if (movedAnything) {
    const restoreIds = (task.handledGroupIds || []).concat(task.partialGroupIds || []);
    foot.append(
      button("还原本次处置", "secondary-btn", () => confirmRestore(restoreIds.length ? restoreIds : null))
    );
    foot.append(button("清空隔离区", "primary-btn danger", () => confirmEmpty(task.trash)));
  }

  if (task.kind === "apply") {
    if (movedAnything) toast(`已移动 ${task.movedFiles} 个文件到隔离区（清空后才释放空间）`);
    state.selected.clear();
    state.removeChoices.clear();
    // 本次批次已执行完：逐组改选随之作废，否则还原后还会带着一批用户
    // 早已忘记的选择，下一次预览就按旧 keeper 走。
    (task.handledGroupIds || []).concat(task.partialGroupIds || []).forEach((id) => {
      state.keeperChoices.delete(id);
    });
    if (state.view) {
      await reloadReport({ keepFilters: true });
      if (task.remainingGroupIds && task.remainingGroupIds.length > 0) {
        toast(`${task.remainingGroupIds.length} 组仍未处理，可继续勾选处置`);
      }
    }
    document.dispatchEvent(new CustomEvent("dupfind:trash-changed"));
    return;
  }

  if (task.kind === "restore") {
    if (state.view) await reloadReport({ keepFilters: true });
    document.dispatchEvent(new CustomEvent("dupfind:trash-changed"));
    if (task.state === "failed") return;
    const moved = Math.max(0, (task.restoredFiles || 0) - (task.alreadyRestored || 0));
    const parts = [`已还原 ${moved} 个文件`];
    if (task.alreadyRestored) parts.push(`其中 ${task.alreadyRestored} 个已在原处`);
    parts.push(task.restoredText || "0 B");
    if (task.missingFiles) parts.push(`${task.missingFiles} 个缺失`);
    toast(parts.join(" · "));
    return;
  }

  // empty：完成后刷新隔离区视图与当前结果（状态可能已回填）
  document.dispatchEvent(new CustomEvent("dupfind:trash-changed"));
  if (task.state === "failed") return;
  toast(task.message || "隔离区已清空");
  state.selected.clear();
  state.removeChoices.clear();
  if (state.view) await reloadReport({ keepFilters: true });
}

// ---------- 还原 ----------

export async function confirmRestore(groupIds, trashOverride) {
  if (!hasReport()) return;
  const seq = ++restoreSeq;
  const reportPath = state.view.reportPath;
  const params = new URLSearchParams({ reportPath });
  const trash = trashOverride || trashForView();
  if (trash) params.set("trash", trash);
  (groupIds || []).forEach((id) => params.append("groupIds", String(id)));
  let preview;
  try {
    preview = await api(`/api/restore/preview?${params.toString()}`);
  } catch (error) {
    if (seq !== restoreSeq) return;
    if (error.code && (GATE_CODES.has(error.code) || isStalePlan(error))) {
      // 报告/状态已变化：刷新结果视图与还原入口，而不是让页面继续
      // 显示上一份状态下的按钮。
      toast(`无法预览还原：${error.message}（已刷新结果）`, true);
      await reloadReport();
      return;
    }
    toast(`无法预览还原：${error.message}`, true);
    return;
  }
  if (seq !== restoreSeq) return;

  const unsafe = new Set(preview.unsafeGroupIds || []);
  const requested = groupIds || null;
  const previewGroups = Array.isArray(preview.groupIds) ? preview.groupIds : [];
  // 执行只发「预览里真正统计过、且不是 unsafe」的组；报告级也不能留空，
  // 否则服务端会用另一个隔离区重新推导
  const baseIds = requested || previewGroups;
  const effectiveIds = baseIds.filter((id) => !unsafe.has(id));
  const allRequestedUnsafe = baseIds.length > 0 && effectiveIds.length === 0;
  // 执行只认预览签发的令牌（契约 §6）。默认 skip 预览遇到冲突文件时，
  // 后端会在同一次响应里附带 rename 令牌；弹窗里切换「保留两者」直接换
  // 令牌执行，保证执行内容与用户看到的预览数字来自同一次枚举。
  const tokenVariants =
    preview.restoreTokens && typeof preview.restoreTokens === "object"
      ? preview.restoreTokens
      : {};
  const tokenFor = (mode) => {
    const variant = tokenVariants[mode];
    if (
      variant &&
      variant.kind === "restore_token" &&
      variant.digest &&
      Array.isArray(variant.effectiveGroupIds) &&
      variant.trash &&
      variant.trash.path
    ) {
      return variant;
    }
    const primary = preview.restoreToken;
    if (
      primary &&
      primary.kind === "restore_token" &&
      primary.digest &&
      (primary.onConflict || "skip") === mode &&
      Array.isArray(primary.effectiveGroupIds) &&
      primary.trash &&
      primary.trash.path
    ) {
      return primary;
    }
    return null;
  };
  const totalAlready = preview.totalAlready || 0;
  const totalRejected = preview.totalRejected || 0;
  // 可还原的隔离区：可直接还原的文件、已在原处的文件，以及（选「保留两者」
  // 时）原位置有同名文件的冲突文件。只看 files/alreadyRestored 会让
  // 「只有冲突文件」的批次被当成「没有可还原的文件」。
  const usable = (preview.trashes || []).filter(
    (item) => item.exists && (item.files > 0 || item.alreadyRestored > 0 || item.conflicts > 0)
  );
  const detailBuckets = (preview.trashes || []).filter(
    (item) =>
      item.exists &&
      (item.files > 0 || item.alreadyRestored > 0 || item.missing > 0 ||
        item.conflicts > 0 || item.rejected > 0 || item.skippedPending > 0 || item.unreadable > 0)
  );

  const nodes = [];
  const scopeText = requested && requested.length ? `选中的 ${requested.length} 组` : "本结果全部已处置组";
  nodes.push(previewRow("范围", scopeText));
  nodes.push(previewRow("将还原", preview.totalFiles > 0 ? `${preview.totalFiles} 个文件 · ${preview.totalText}` : "0 个文件"));
  if (totalAlready > 0) {
    nodes.push(previewRow("已在原处", `${totalAlready} 个（会写回记录并把组恢复为待处理）`));
  }

  detailBuckets.forEach((item) => {
    nodes.push(previewRow("隔离区", item.path));
    const details = [];
    if (item.alreadyRestored) details.push(`${item.alreadyRestored} 个已在原处`);
    if (item.missing) details.push(`${item.missing} 个缺失`);
    if (item.conflicts) details.push(`${item.conflicts} 个原位置已有文件`);
    if (item.skippedPending) details.push(`${item.skippedPending} 个未实际移动`);
    if (item.rejected) details.push(`${item.rejected} 个记录不合法（会被拒绝）`);
    if (item.unreadable) details.push(`${item.unreadable} 份记录无法读取`);
    if (details.length) nodes.push(el("p", "hint", `另有：${details.join(" · ")}。`));
  });

  if (preview.unscopedManifests) {
    nodes.push(
      el("p", "hint warn-text", `隔离区里还有 ${preview.unscopedManifests} 份记录无法归属到本结果（旧版本、相对路径或仅 journal），Web 不会动它们；可用 dupfind restore <隔离区> --report <本结果> 或整区还原。`)
    );
  }
  if (preview.totalOtherReportManifests) {
    nodes.push(el("p", "hint", `隔离区里有 ${preview.totalOtherReportManifests} 份其他结果的批次，不受本次还原影响。`));
  }
  if (totalRejected) {
    nodes.push(el("p", "hint warn-text", `有 ${totalRejected} 个动作记录不合法（路径越界/镜像不符），已被排除。`));
  }
  if (preview.staleGroupIds && preview.staleGroupIds.length) {
    nodes.push(el("p", "hint warn-text", `状态里有 ${preview.staleGroupIds.length} 个组号不在当前结果中（结果可能已重新扫描），已忽略。`));
  }
  if (unsafe.size > 0) {
    let detail;
    if (!requested) detail = `第 ${[...unsafe].join("、")} 组已从本次还原中排除。`;
    else if (allRequestedUnsafe) detail = "选中的组全部被排除，没有可还原的组。";
    else detail = `已从本次还原中排除 ${[...unsafe].join("、")} 组。`;
    nodes.push(el("p", "hint error-text", `隔离区记录与当前结果不一致（结果可能已重新扫描）：${detail}`));
  }
  if (preview.crossTrashGroupIds && preview.crossTrashGroupIds.length) {
    nodes.push(
      el("p", "hint error-text", `第 ${preview.crossTrashGroupIds.join("、")} 组分布在多个隔离区；Web 暂不支持跨隔离区合并还原，请用 CLI 分别还原。`)
    );
  }
  if (preview.truncated) {
    nodes.push(el("p", "hint error-text", "隔离区记录数量或体积超出 Web 预览上限，无法安全统计；请用 CLI 整区还原。"));
  }
  if (preview.totalUnreadable) {
    nodes.push(el("p", "hint warn-text", `另有 ${preview.totalUnreadable} 份隔离区记录无法读取，未计入统计。`));
  }
  if (preview.missingGroupIds && preview.missingGroupIds.length) {
    nodes.push(el("p", "hint", `第 ${preview.missingGroupIds.join("、")} 组在隔离区里没有找到相关记录。`));
  }

  // 还原冲突：默认跳过，可选「保留两者（自动改名）」；不提供覆盖。
  // 预览的 totalFiles 只统计「可直接还原」的文件，冲突文件单独计在
  // conflicts 里 —— 选「保留两者」后它们也会被还原，按钮的可用性必须
  // 跟着选项重算，否则用户选了保留两者却按不动「还原」。
  let onConflict = "skip";
  const totalConflicts = (preview.trashes || []).reduce((sum, item) => sum + (item.conflicts || 0), 0);
  const conflictRow = el("div", "choice-row conflict-choice");
  const conflictChoices = [
    ["skip", "跳过", "原位置已有文件时保留它，不还原这一份"],
    ["rename", "保留两者", "自动改名后还原，两份都留下"],
  ];
  const restoreButton = el("button", "primary-btn", "还原");
  restoreButton.type = "button";
  restoreButton.disabled = true;
  const bucketUsableWith = (item) =>
    item.exists && (item.files > 0 || item.alreadyRestored > 0 || (onConflict === "rename" && item.conflicts > 0));
  const refreshRestoreButton = () => {
    const candidates = (preview.trashes || []).filter(bucketUsableWith);
    const pending = preview.totalFiles + (onConflict === "rename" ? totalConflicts : 0);
    const token = tokenFor(onConflict);
    const blockedNow =
      candidates.length !== 1 ||
      !token ||
      (preview.crossTrashGroupIds || []).length > 0 ||
      allRequestedUnsafe ||
      Boolean(preview.truncated);
    restoreButton.dataset.blocked = blockedNow ? "1" : "0";
    restoreButton.disabled =
      blockedNow ||
      !token ||
      token.effectiveGroupIds.length === 0 ||
      (pending === 0 && totalAlready === 0);
  };
  conflictChoices.forEach(([value, label, hint]) => {
    const option = el("label", "choice");
    const input = document.createElement("input");
    input.type = "radio";
    input.name = "onConflict";
    input.value = value;
    input.checked = value === "skip";
    input.addEventListener("change", () => {
      if (input.checked) {
        onConflict = value;
        refreshRestoreButton();
        refreshHints();
      }
    });
    const text = el("span", "choice-text");
    text.append(el("b", null, label));
    text.append(el("small", null, hint));
    option.append(input, text);
    conflictRow.append(option);
  });
  if (totalConflicts > 0) {
    const conflictBlock = el("div", "preview-block");
    conflictBlock.append(el("h3", null, `原位置已有同名文件时（${totalConflicts} 个）`));
    conflictBlock.append(conflictRow);
    nodes.push(conflictBlock);
  }

  const foot = [button("取消", "ghost-btn", cancelModal)];

  const emptyHint = el("p", "hint", "");
  const multiHint = el("p", "hint error-text", "检测到多个隔离区都有可还原文件，Web 一次只能还原一个；请用 CLI 分别还原。");
  const tokenHint = el("p", "hint error-text", "");
  nodes.push(emptyHint, multiHint, tokenHint);
  const refreshHints = () => {
    const candidates = (preview.trashes || []).filter(bucketUsableWith);
    emptyHint.hidden = candidates.length !== 0;
    emptyHint.textContent =
      totalConflicts > 0 && onConflict === "skip"
        ? "原位置已有同名文件：选择「保留两者」可改名还原。"
        : "没有可还原的文件。";
    multiHint.hidden = candidates.length <= 1;
    // 没有对应模式的令牌就不能执行。已有专门提示的情形（截断/跨区/unsafe）
    // 不重复刷一行；其余（缺 marker、rename 令牌缺失）在这里说明原因。
    const missingToken = !tokenFor(onConflict);
    const alreadyExplained =
      Boolean(preview.truncated) ||
      (preview.crossTrashGroupIds || []).length > 0 ||
      allRequestedUnsafe;
    tokenHint.hidden = !missingToken || alreadyExplained;
    if (!tokenHint.hidden) {
      if (!preview.restoreToken) {
        tokenHint.textContent = `无法安全执行还原：${
          preview.restoreTokenError || "本次预览没有签发还原令牌"
        }。请重新预览或改用 CLI。`;
      } else {
        tokenHint.textContent = "本次预览没有为「保留两者」签发令牌；请重新预览后再执行。";
      }
    }
  };
  restoreButton.addEventListener("click", () => {
    const target = (preview.trashes || []).find(bucketUsableWith);
    const token = tokenFor(onConflict);
    if (!target || !token) {
      toast("还原预览已失效，请重新预览", true);
      return;
    }
    // payload 的 groupIds 必须与令牌 effectiveGroupIds 完全一致（契约 §6.2
    // 第 2 条）；trash 也用令牌里冻结的那个隔离区。
    startRestore(token.trash.path, token, reportPath, requested);
  });
  refreshRestoreButton();
  refreshHints();
  foot.push(restoreButton);
  restoreReturnProgress = !$("progressModal").hidden;
  $("progressModal").hidden = true;
  openModal("确认还原", nodes, foot);
}

async function startRestore(trash, token, reportPath, reopenIds) {
  // 已进入执行：confirmRestore 设置的「取消后把旧进度框还回去」不再适用。
  // 不复位的话，执行完成后关闭任何弹窗（包括浏览面板）都会把旧进度框重新弹出来。
  restoreReturnProgress = false;
  if (!state.view || state.view.reportPath !== reportPath) {
    closeModal();
    toast("结果已切换，请重新打开还原预览", true);
    return;
  }
  const groupIds = token && Array.isArray(token.effectiveGroupIds)
    ? token.effectiveGroupIds
    : [];
  if (!token || !token.digest || groupIds.length === 0) {
    closeModal();
    toast("没有可执行的还原令牌，请重新预览", true);
    return;
  }
  closeModal();
  showProgressModal("restore");
  try {
    // 只发令牌：reportPath/onConflict/dryRun 等 legacy 字段不再参与执行，
    // 组集合与冲突策略都由预览时冻结的令牌决定（契约 §6）。trash 只是
    // 请求模型的必填项，服务端执行用的是令牌里登记的那个隔离区。
    const body = {
      trash,
      restoreId: token.digest,
      restoreToken: token,
      groupIds,
    };
    const task = await api("/api/restore", { method: "POST", body });
    state.disposalTaskId = task.id;
    renderDisposalProgress(task);
    pollDisposal(task.id);
  } catch (error) {
    $("progressModal").hidden = true;
    await handleRestoreError(error, { reportPath, reopenIds, trash });
  }
}

/**
 * 执行还原失败的统一处理：令牌失效或隔离区/报告变化（409/422）时，
 * 说明原因、刷新结果视图，并按原范围重新打开还原预览入口。
 *
 * 预览是唯一签发点，旧令牌一旦与环境不一致就不能再执行；自动重开
 * 预览让用户在新状态上重新核对，而不是对着已关闭的进度框无从下手。
 */
async function handleRestoreError(error, context) {
  const ctx = context || {};
  if (error.code === "trash_busy") {
    // 隔离区忙是「稍后再试」：后端把令牌回存了，预览不作废。
    toast(`${error.message}（预览仍然有效，稍后再试即可）`, true);
    return;
  }
  if (error.code && GATE_CODES.has(error.code)) {
    toast(error.message, true);
    await reloadReport();
    return;
  }
  const refreshable =
    error.code === PREVIEW_REQUIRED ||
    isStalePlan(error) ||
    error.status === 409 ||
    error.status === 422;
  if (refreshable) {
    toast(`${error.message}（已刷新结果，并重新打开还原预览）`, true);
    await reloadReport();
    if (
      ctx.reopenIds !== undefined &&
      state.view &&
      state.view.reportPath === ctx.reportPath
    ) {
      confirmRestore(ctx.reopenIds, ctx.trash);
    }
    return;
  }
  toast(`还原失败：${error.message}`, true);
}

export function restoreReportScope() {
  confirmRestore(null);
}

// ---------- 清空 ----------

/** Windows 路径比较：大小写不敏感、统一反斜杠、去掉尾部分隔符。 */
function pathKey(path) {
  return String(path || "").replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
}

/** 后端 `_manifest_report_key` 只接受绝对盘符路径；相对路径的旧记录无从归属。 */
function isAbsoluteReportPath(path) {
  return /^[A-Za-z]:[\\/]/.test(String(path || ""));
}

/** 把 /api/trash 的逻辑批次按 manifest 的 report 分成三类。
 *
 * `reportPath` 由调用方在发起请求前捕获：两个 await 期间用户可能切换结果，
 * 不能用新报告去比旧隔离区的批次。
 */
function emptyBatchBuckets(center, reportPath) {
  const reportKey = reportPath ? pathKey(reportPath) : "";
  const own = [];
  const other = [];
  const unscoped = [];
  const batches = center && Array.isArray(center.batches) ? center.batches : [];
  batches.forEach((batch) => {
    if (!batch.report || !isAbsoluteReportPath(batch.report) || !reportKey) unscoped.push(batch);
    else if (pathKey(batch.report) === reportKey) own.push(batch);
    else other.push(batch);
  });
  return { own, other, unscoped };
}

function actionsOf(batches) {
  return batches.reduce((sum, batch) => sum + (batch.actions || 0), 0);
}

/**
 * 清空确认：给事实，用「按钮 + 勾选」，不要求输入 DELETE（产品已拍板）。
 *
 * 数字来自 /api/empty/preview（文件系统口径）：清空删的是隔离区里的全部
 * payload，包括未登记文件与其他结果的批次。主数字是唯一空间口径
 * （可释放），批次归属另取 /api/trash 的逻辑批次按 manifest 的 report 分类。
 * 「本结果可还原」不在这里出现：它只是全量的子集，不能冒充清空范围。
 */
let emptySeq = 0;

export async function confirmEmpty(trash) {
  const seq = ++emptySeq;
  const target = trash || trashForView();
  if (!target) {
    const reason = trashErrorForView();
    toast(reason ? `无法确定隔离区位置：${reason}` : "无法确定隔离区位置", true);
    return;
  }
  // 捕获发起时的结果：await 期间切换结果时，批次归属不能被新报告污染。
  const reportPath = state.view ? state.view.reportPath : "";
  $("progressModal").hidden = true;

  let facts = null;
  let factsError = null;
  try {
    const params = new URLSearchParams({ trash: target, keepManifests: "true" });
    facts = await api(`/api/empty/preview?${params.toString()}`);
  } catch (error) {
    factsError = error.message;
  }
  // 连续触发时只有最后一次能打开确认框，旧调用直接放弃，避免旧弹窗盖住新弹窗。
  if (seq !== emptySeq) return;
  // 批次归属只用于分区展示；取不到不影响主数字，但会如实提示
  let center = null;
  try {
    center = await api(`/api/trash?trash=${encodeURIComponent(target)}`);
  } catch (ignored) {
    center = null;
  }
  if (seq !== emptySeq) return;

  const nodes = [];
  nodes.push(el("p", "danger-lead", "清空隔离区会永久删除其中全部文件，不会进入 Windows 回收站，也无法恢复。"));
  nodes.push(previewRow("隔离区", target));

  if (!facts) {
    nodes.push(el("p", "hint error-text", `无法预览清空：${factsError || "未知错误"}`));
    nodes.push(el("p", "hint", "看不到将删除多少文件时不允许清空。请稍后重试，或用 CLI 检查隔离区。"));
  } else {
    const files = facts.fileCount || 0;
    const summary = el("div", "preview-summary danger");
    summary.append(el("strong", null, `将永久删除 ${files} 个文件`));
    summary.append(el("span", "preview-big", `释放 ${facts.reclaimableText || formatBytes(facts.reclaimableBytes || 0)}`));
    nodes.push(summary);
    nodes.push(previewRow("统计口径", "隔离区全量：按文件系统枚举，清空删除的就是这些文件"));

    const buckets = emptyBatchBuckets(center, reportPath);
    const batchLine = (items) =>
      items.length ? `${items.length} 份批次 · ${actionsOf(items)} 个动作记录` : "0 份";
    const block = el("div", "preview-block");
    block.append(el("h3", null, "清空会删除哪些文件"));
    block.append(el("p", "hint", "清空只删除隔离区里的文件；批次记录（manifest）会保留，但记录指向的文件已不存在，之后不能还原。"));
    const table = el("div", "preview-table");
    [
      ["可归属本结果的批次", center ? batchLine(buckets.own) : "无法读取批次信息"],
      ["其他结果的批次", center ? batchLine(buckets.other) : "无法读取批次信息"],
      ["未登记文件", `${facts.unregisteredFiles || 0} 个 · ${formatBytes(facts.unregisteredBytes || 0)}（逻辑大小）`],
    ].forEach(([label, value]) => {
      const line = el("div", "preview-line");
      line.append(el("span", "preview-key", label));
      line.append(el("span", "preview-num", value));
      table.append(line);
    });
    if (buckets.unscoped.length) {
      const line = el("div", "preview-line");
      line.append(el("span", "preview-key", "无法归属的批次"));
      line.append(el("span", "preview-num", `${buckets.unscoped.length} 份（旧记录或缺少报告路径）`));
      table.append(line);
    }
    block.append(table);
    nodes.push(block);

    if (buckets.own.length) {
      nodes.push(
        el("p", "hint warn-text", `属于本结果的 ${buckets.own.length} 份批次记录会保留，但它们对应的文件将被删除、之后不能还原；需要时请重新扫描。`)
      );
    }
    if (!center) {
      nodes.push(el("p", "hint warn-text", "无法读取批次归属，上面的批次分类不可用；文件总数与未登记文件数仍然有效。"));
    }
    if (facts.truncated) {
      nodes.push(
        el("p", "hint error-text", "隔离区文件数超过 Web 统计上限，上面的数字只是下限，无法安全清空；请按页面提示用 CLI 分批处理。")
      );
    } else if (facts.fingerprintError || !facts.fingerprint) {
      nodes.push(
        el("p", "hint error-text", `清空指纹不可用（${facts.fingerprintError || "未知原因"}）：执行前无法复核隔离区是否又发生了变化，已禁止清空。请用 CLI 显式处理。`)
      );
    }

    // 逻辑大小与物理占用只进折叠的技术详情，不作为界面承诺（产品口径）
    const tech = el("details", "preview-block");
    tech.append(el("summary", "hint", "技术详情"));
    tech.append(previewRow("逻辑大小", formatBytes(facts.logicalBytes || 0)));
    tech.append(previewRow("物理占用", formatBytes(facts.bytes || 0)));
    if (facts.skippedLinks) tech.append(previewRow("跳过链接", `${facts.skippedLinks} 个（不跟随，避免越界删除）`));
    nodes.push(tech);
  }

  const ack = el("label", "ack-row");
  const ackInput = document.createElement("input");
  ackInput.type = "checkbox";
  ackInput.id = "emptyAck";
  const ackText = el("span", null, "我已知晓，无法恢复");
  ack.append(ackInput, ackText);
  nodes.push(ack);

  // 没有指纹就不能在锁内复核「预览之后世界有没有变」，按契约不变量 6 不得清空。
  const blocked = !facts || !facts.fingerprint || Boolean(facts.truncated);
  const cancel = button("取消", "ghost-btn", closeModal);
  const go = el("button", "primary-btn danger", facts ? `永久删除 ${facts.fileCount || 0} 个文件` : "永久删除隔离区内容");
  go.type = "button";
  go.disabled = true;
  ackInput.addEventListener("change", () => {
    go.disabled = !ackInput.checked || blocked;
  });
  go.addEventListener("click", async () => {
    if (!facts || !facts.fingerprint || facts.truncated) return;
    closeModal();
    showProgressModal("empty");
    try {
      const body = { trash: target, confirm: true };
      // 带指纹让后端在锁内复核：预览之后别的窗口又移入/还原了文件时拒绝清空
      if (facts.fingerprint) body.fingerprint = facts.fingerprint;
      const task = await api("/api/empty", { method: "POST", body });
      state.disposalTaskId = task.id;
      renderDisposalProgress(task);
      pollDisposal(task.id);
    } catch (error) {
      $("progressModal").hidden = true;
      toast(`清空失败：${error.message}`, true);
    }
  });
  openModal("清空隔离区", nodes, [cancel, go]);
  // 取消默认聚焦，避免回车误删
  cancel.focus();
}

// ---------- 初始化 ----------

/** 关闭确认弹窗；若是从处置进度框进来的还原预览，取消后要把进度框还回去
 * （里面还有「清空隔离区」按钮，否则用户只能重新触发一次处置才看得到）。 */
function cancelModal() {
  closeModal();
  if (restoreReturnProgress) {
    restoreReturnProgress = false;
    $("progressModal").hidden = false;
  }
}

export function initDisposal() {
  $("actionPreviewBtn").addEventListener("click", previewDisposal);
  $("actionCancelBtn").addEventListener("click", () => {
    state.selected.clear();
    state.removeChoices.clear();
    document.dispatchEvent(new CustomEvent("dupfind:selection-changed"));
  });
  $("actionListBtn").addEventListener("click", () => {
    renderDrawer();
    openDrawer();
  });
  $("drawerCloseBtn").addEventListener("click", closeDrawer);
  $("drawerBackdrop").addEventListener("click", closeDrawer);
  $("modalCloseBtn").addEventListener("click", cancelModal);
  $("modalBackdrop").addEventListener("click", cancelModal);
  $("emptyBtn").addEventListener("click", () => confirmEmpty(trashForView()));
  $("restoreAllBtn").addEventListener("click", () => confirmRestore(null));
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (!$("modal").hidden) cancelModal();
    else if (!$("drawer").hidden) closeDrawer();
  });
  document.addEventListener("dupfind:restore-group", (event) => {
    const detail = event.detail || {};
    if (detail.groupId) confirmRestore([detail.groupId]);
  });
  document.addEventListener("dupfind:restore-report", () => confirmRestore(null));
}
