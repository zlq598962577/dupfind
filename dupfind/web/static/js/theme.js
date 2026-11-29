/* 主题、退出与最近使用文件夹（localStorage，失败时静默）。 */

import { $, toast } from "./dom.js";
import { api } from "./api.js";

const THEME_KEY = "dupfind-theme";
const ROOTS_KEY = "dupfind-recent-roots";

function readStored(key) {
  try {
    return localStorage.getItem(key);
  } catch (ignored) {
    return null;
  }
}

function writeStored(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (ignored) {
    /* 隐私模式下忽略 */
  }
}

export function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const dark = theme === "dark";
  $("themeIcon").textContent = dark ? "◑" : "◐";
  $("themeLabel").textContent = dark ? "浅色" : "深色";
  $("themeToggle").setAttribute("aria-label", dark ? "切换浅色模式" : "切换深色模式");
  writeStored(THEME_KEY, theme);
}

export function initTheme() {
  applyTheme(readStored(THEME_KEY) === "light" ? "light" : "dark");
  $("themeToggle").addEventListener("click", () => {
    applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  });
  $("quitButton").addEventListener("click", quitApp);
}

export async function quitApp() {
  if (!window.confirm("关闭 dupfind？扫描与处置任务会一并停止。")) return;
  try {
    const result = await api("/api/quit", { method: "POST", body: {} });
    if (result && result.stopping) {
      document.body.innerHTML =
        '<main class="panel"><h2>dupfind 已退出</h2><p>可以关闭这个标签页了。</p></main>';
    } else {
      toast("当前运行方式不支持自停，请关闭命令行窗口", true);
    }
  } catch (error) {
    toast(`退出失败：${error.message}`, true);
  }
}

export function recentRoots() {
  const raw = readStored(ROOTS_KEY);
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.filter((item) => typeof item === "string").slice(0, 6) : [];
  } catch (ignored) {
    return [];
  }
}

export function rememberRoot(root) {
  const text = String(root || "").trim();
  if (!text) return;
  const next = [text, ...recentRoots().filter((item) => item.toLowerCase() !== text.toLowerCase())].slice(0, 6);
  writeStored(ROOTS_KEY, JSON.stringify(next));
}
