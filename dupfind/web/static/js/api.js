/* API 客户端：统一错误体、错误码与「需要重新预览」的判定。 */

export class ApiError extends Error {
  constructor(message, options) {
    const opts = options || {};
    super(message);
    this.name = "ApiError";
    this.status = opts.status || 0;
    this.code = opts.code || null;
    this.current = opts.current || null;
  }
}

/** 错误体固定为 {detail:{code,message,current}}；旧接口是 {detail:"..."}。 */
function readError(status, data) {
  const detail = data && (data.detail || data.message);
  if (typeof detail === "string") {
    return new ApiError(detail, { status });
  }
  if (detail && typeof detail === "object") {
    return new ApiError(detail.message || `请求失败（${status}）`, {
      status,
      code: detail.code || null,
      current: detail.current || null,
    });
  }
  return new ApiError(`请求失败（${status}）`, { status });
}

export async function api(path, options) {
  const opts = Object.assign({}, options);
  opts.headers = Object.assign({ "X-Dupfind-Client": "web" }, opts.headers || {});
  if (opts.body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const response = await fetch(path, opts);
  let data = null;
  try {
    data = await response.json();
  } catch (ignored) {
    data = null;
  }
  if (!response.ok) throw readError(response.status, data);
  return data;
}

/** 这些码意味着「手里的计划/预览已作废」，统一动作是重新预览或重新加载。 */
// trash_busy 不在其中：后端语义是「隔离区被占用，稍后再试，预览不作废」
export const STALE_PLAN_CODES = new Set(["plan_changed", "report_changed", "report_changing", "restore_changed", "trash_changed"]);
export const PREVIEW_REQUIRED = "preview_required";

export function isStalePlan(error) {
  return Boolean(error && error.code && STALE_PLAN_CODES.has(error.code));
}

/** 报告本身不可用于清理的码：展示常驻横幅，而不是一闪而过的 toast。 */
export const GATE_CODES = new Set(["report_expired", "report_partial", "report_changed", "report_changing"]);
