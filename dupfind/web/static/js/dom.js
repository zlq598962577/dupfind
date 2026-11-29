/* DOM 与格式化工具：无依赖，纯函数 + 少量全局单例（toast / modal / drawer）。 */

export const $ = (id) => document.getElementById(id);

export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

export function button(label, className, onClick) {
  const node = el("button", className || "secondary-btn small", label);
  node.type = "button";
  if (onClick) node.addEventListener("click", onClick);
  return node;
}

export function formatBytes(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let index = 0;
  let current = value;
  while (current >= 1024 && index < units.length - 1) {
    current /= 1024;
    index += 1;
  }
  const digits = current >= 100 || index === 0 ? 0 : 1;
  return `${current.toFixed(digits)} ${units[index]}`;
}

export function parseSize(text) {
  const raw = String(text == null ? "" : text).trim();
  if (!raw) return 0;
  const match = /^(\d+(?:\.\d+)?)\s*(b|kb|mb|gb|tb|kib|mib|gib|tib)?$/i.exec(raw);
  if (!match) throw new Error(`无法解析大小: ${raw}`);
  const factors = {
    b: 1, kb: 1024, mb: 1024 ** 2, gb: 1024 ** 3, tb: 1024 ** 4,
    kib: 1024, mib: 1024 ** 2, gib: 1024 ** 3, tib: 1024 ** 4,
  };
  const unit = (match[2] || "b").toLowerCase();
  return Math.floor(Number(match[1]) * factors[unit]);
}

export function formatTime(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function formatAge(iso) {
  if (!iso) return "时间未知";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "时间未知";
  const seconds = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
  if (seconds < 60) return "刚刚";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.round(hours / 24)} 天前`;
}

export function formatDuration(ms) {
  const seconds = Math.max(0, Math.round(Number(ms) / 1000));
  if (seconds < 60) return `${seconds} 秒`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `约 ${minutes} 分钟`;
  return `约 ${(minutes / 60).toFixed(1)} 小时`;
}

export function basename(path) {
  const text = String(path || "");
  const parts = text.split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : text;
}

let toastTimer = null;
export function toast(message, isError) {
  const node = $("toast");
  node.textContent = message;
  node.classList.toggle("error", Boolean(isError));
  node.classList.add("show");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove("show"), isError ? 5000 : 2800);
}

export function previewRow(label, value) {
  const row = el("div", "preview-row");
  row.append(el("span", "preview-label", label));
  row.append(el("span", "preview-value", value));
  return row;
}

/** 通用预览表格：rows 里每项按 keyName 取左列，files/text 组成右列。 */
export function previewTable(title, rows, keyName, emptyText) {
  const wrap = el("div", "preview-block");
  wrap.append(el("h3", null, title));
  if (!rows || rows.length === 0) {
    wrap.append(el("p", "hint", emptyText || "无"));
    return wrap;
  }
  const table = el("div", "preview-table");
  rows.forEach((row) => {
    const line = el("div", "preview-line");
    line.append(el("span", "preview-key", String(row[keyName])));
    line.append(el("span", "preview-num", `${row.files} 个 · ${row.text}`));
    table.append(line);
  });
  wrap.append(table);
  return wrap;
}

// ---------- 模态框 ----------

export function openModal(title, bodyNodes, footNodes) {
  $("modalTitle").textContent = title;
  const body = $("modalBody");
  body.replaceChildren();
  (bodyNodes || []).forEach((node) => body.append(node));
  const foot = $("modalFoot");
  foot.replaceChildren();
  (footNodes || []).forEach((node) => foot.append(node));
  $("modal").hidden = false;
}

export function closeModal() {
  $("modal").hidden = true;
}

export function openDrawer() {
  $("drawer").hidden = false;
}

export function closeDrawer() {
  $("drawer").hidden = true;
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制路径");
    return true;
  } catch (ignored) {
    // 非安全上下文（http://localhost 之外的地址）没有 clipboard API
    toast("浏览器不允许写剪贴板，请手动复制", true);
    return false;
  }
}
