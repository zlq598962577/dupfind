/* 入口：装配视图切换、初始化各模块、首屏加载。 */

import { $, toast } from "./dom.js";
import { api } from "./api.js";
import { state } from "./state.js";
import { initTheme } from "./theme.js";
import { initScan, renderQuickRoots } from "./scan.js";
import { initReports, loadReport, refreshReports, renderCurrentResult } from "./reports.js";
import { initResults, renderResults } from "./results.js";
import { initDisposal } from "./disposal.js";
import { initTasks, refreshTasks } from "./tasks.js";
import { initTrash, refreshTrash } from "./trash.js";

// ---------- 视图切换 ----------

const VIEWS = {
  scan: "viewScan",
  results: "viewResults",
  trash: "viewTrash",
};

export function showView(name) {
  const target = VIEWS[name] ? name : "scan";
  state.activeView = target;
  Object.entries(VIEWS).forEach(([key, id]) => {
    $(id).hidden = key !== target;
  });
  document.querySelectorAll("#appNav .nav-btn").forEach((node) => {
    node.classList.toggle("active", node.dataset.view === target);
  });
  if (target === "results") {
    renderResults();
    renderCurrentResult();
  } else if (target === "trash") {
    refreshTrash();
  } else {
    refreshTasks();
    refreshReports();
  }
}

function initNav() {
  $("appNav").addEventListener("click", (event) => {
    const node = event.target.closest(".nav-btn");
    if (!node) return;
    showView(node.dataset.view);
  });
  document.addEventListener("dupfind:open-scan", () => showView("scan"));
  document.addEventListener("dupfind:open-results", () => showView("results"));
  document.addEventListener("dupfind:open-trash", () => showView("trash"));
  document.addEventListener("dupfind:open-scan-ledger", () => {
    // 覆盖账长在扫描视图的完成页里：切过去并确保它展开
    showView("scan");
    const done = $("scanDone");
    done.hidden = false;
    const ledger = done.querySelector(".ledger");
    if (ledger) ledger.open = true;
    done.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  document.addEventListener("dupfind:load-report", async (event) => {
    const detail = event.detail || {};
    const ok = await loadReport(detail.path);
    if (ok) showView("results");
  });
}

// ---------- 首屏 ----------

async function loadMeta() {
  try {
    const meta = await api("/api/meta");
    state.volumes = meta.volumes || [];
    const preferred = state.volumes.find((volume) => volume.toUpperCase() !== "C:\\") || state.volumes[0];
    renderQuickRoots(state.volumes, preferred);
    if (meta.defaults && meta.defaults.minSize && !$("minSizeInput").value) {
      $("minSizeInput").value = meta.defaults.minSize;
    }
    if (meta.confirmThreshold) state.confirmThreshold = meta.confirmThreshold;
    if (meta.ignorePath) state.ignorePath = meta.ignorePath;
    $("serverPill").textContent = `dupfind ${meta.version || ""} · 本地`.replace("  ·", " ·");

    await refreshReports();
    await refreshTasks();
    if (meta.lastReport) {
      // 只恢复「当前结果」身份条，不自动跳到结果页：用户刷新时可能正想继续扫描
      const ok = await loadReport(meta.lastReport, { silent: true });
      if (ok) renderCurrentResult();
    }
  } catch (error) {
    $("serverPill").textContent = "服务未就绪";
    toast(`无法连接本地服务：${error.message}`, true);
  }
}

function init() {
  initTheme();
  initNav();
  initScan();
  initResults();
  initDisposal();
  initReports();
  initTasks();
  initTrash();
  showView("scan");
  loadMeta();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
