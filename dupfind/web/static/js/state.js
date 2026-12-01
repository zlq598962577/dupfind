/* 共享状态与常量：只放数据，不放渲染逻辑。 */

export const PAGE_SIZE = 20;
export const MAX_BATCH_GROUPS = 100;
export const DEFAULT_BATCH_GROUPS = 10;
export const POLL_INTERVAL = 700;
export const BIG_ITEM_BYTES = 1024 * 1024;

/** 代码 / 配置 / 程序：默认折叠在「程序数据」里，不算用户文件。 */
export const PROGRAM_CATEGORIES = new Set(["code", "config", "program"]);
/** 「其他」chip 覆盖的类别：无法归入四大主类型，但仍是用户文件。 */
export const OTHER_CATEGORIES = new Set(["archive", "installer", "font", "other"]);

export const STATUS_TEXT = { confirmed: "确认", suspect: "疑似", shared: "硬链接" };
/** 保护类别（后端 files[].protection 的稳定枚举）→ 用户能理解的标签。 */
export const PROTECTION_TEXT = {
  hard: "系统保护",
  soft: "程序数据保护",
  program_data: "程序数据目录",
};
export const PHASE_TEXT = {
  scanning: "查看文件夹",
  grouping: "整理候选",
  verifying: "核对内容",
  done: "完成",
};
export const KEEP_TEXT = { shortest: "最短名称", newest: "最新修改" };
export const DISPOSAL_PHASE_TEXT = {
  planning: "准备中",
  applying: "移动中",
  restoring: "还原中",
  emptying: "清空中",
  done: "完成",
};
export const DISPOSAL_TEXT = {
  pending: "待处理",
  handled: "已处置",
  partial: "部分处置",
  ignored: "已忽略",
};
export const DISPOSAL_TITLE_TEXT = { apply: "移入隔离区", restore: "还原", empty: "清空隔离区" };

/** 门禁原因 → 用户能懂的一句话 + 能否还原。 */
export const GATE_TEXT = {
  report_expired: "这份结果已超过 24 小时或时间无法确认，只能查看；重新扫描后才能清理。",
  report_partial: "这次扫描没有完成，只能查看结果，不能清理。",
  report_changed: "报告内容已变化，请重新加载或重新扫描后再清理。",
  report_changing: "报告正在被写入，稍后重试。",
  report_missing: "报告文件不存在，请选择其它结果。",
  report_invalid: "报告格式非法，请重新扫描。",
};

export const state = {
  /** 当前报告视图（/api/report 的返回） */
  view: null,
  /** snapshot.capabilities：统一门禁 */
  capabilities: null,
  /** 加载失败时常驻错误文案；非空时结果视图整页只读 */
  loadError: null,
  status: "all",
  category: "all",
  disposal: "pending",
  search: "",
  minSavings: 0,
  sort: "savings",
  keep: "shortest",
  visible: PAGE_SIZE,
  openGroups: new Set(),
  selected: new Set(),
  /** 逐组改选的 keeper：groupId → 用户点选的簇内路径（M4 D2，不持久化）。 */
  keeperChoices: new Map(),
  /**
   * 逐组「将移走」的物理簇：groupId → Set<簇 key>。
   *
   * 缺省（没有该组）表示整组处置：保留簇之外的可移动簇全部移走。用户逐文件
   * 勾选后才有条目；硬链接簇按整簇记录，簇 key 来自后端的 clusterMeta.key。
   */
  removeChoices: new Map(),
  /** 逐组改选所属的报告身份（reportPath|startedAt）；换了报告就清空。 */
  keeperStamp: null,
  taskId: null,
  pollTimer: null,
  /** 扫描进度查询连续失败次数：瞬时失败不该让前端放弃轮询 */
  scanPollFails: 0,
  scanStartedAt: 0,
  volumes: [],
  confirmThreshold: { files: 20, bytes: 1 << 30, groups: 100 },
  disposalTaskId: null,
  disposalTimer: null,
  lastDisposal: null,
  userCategories: new Set(["image", "video", "audio", "document", "archive", "installer", "font", "other"]),
  categoryLabels: {},
  ignorePath: "",
  activeView: "scan",
  /** 隔离区视图的缓存数据（来自还原预览） */
  trash: null,
  recentRoots: [],
  reportDir: null,
  /** 接管中的处置任务快照；用于刷新后继续显示进度 */
  adoptedTask: null,
};

export function hasReport() {
  return Boolean(state.view) && !state.loadError;
}

/** 当前报告使用的隔离区路径。
 *
 * 由后端在 /api/report 的 ``trash`` 字段里解析好：报告记录优先，盘符根
 * 不可写时回退到同盘可写位置。前端不再自己拼 ``<盘符>:\\_dupfind_trash``，
 * 否则标准用户扫 C 盘时「界面显示的路径」与「实际写入位置」会分裂。
 * 每次现算：换报告后不能沿用上一次的隔离区。
 */
export function trashForView() {
  if (!state.view) return "";
  // 空字符串表示后端无法确定隔离区：不能拿盘符再猜一个「看起来能用」的路径。
  return state.view.trash || "";
}

/** 后端无法解析默认隔离区时的原因；无当前结果或解析成功时返回 ""。 */
export function trashErrorForView() {
  if (!hasReport()) return "";
  return (state.view && state.view.trashError) || "";
}

export function canOperate(kind) {
  if (!hasReport() || !state.capabilities) return false;
  const key = { preview: "canPreview", apply: "canApply", restore: "canRestore", ignore: "canIgnore" }[kind];
  return key ? Boolean(state.capabilities[key]) : false;
}

export function gateMessage() {
  if (state.loadError) return state.loadError;
  if (!state.capabilities) return "";
  const reason = state.capabilities.reason;
  if (!reason) return "";
  return GATE_TEXT[reason] || "当前结果不可清理，请重新扫描。";
}

export function isProgramCategory(category) {
  return PROGRAM_CATEGORIES.has(category);
}

export function matchesCategory(category, selected) {
  if (selected === "all") return !isProgramCategory(category);
  if (selected === "other") return OTHER_CATEGORIES.has(category);
  if (selected === "program") return isProgramCategory(category);
  return category === selected;
}

/** 与扫描默认一致：内容核对 / 只看文件名 / 跳过校验。 */
export function scanModeFromInputs(noHash, thorough) {
  if (noHash) return "no_hash";
  return thorough ? "thorough" : "fast";
}
