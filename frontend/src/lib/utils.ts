import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

export function formatDate(value?: string | null) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

export function formatError(error: unknown) {
  if (error instanceof Error) return error.message;
  return "操作失败，请稍后重试";
}

export function parseJson<T>(value: unknown, fallback: T): T {
  if (value == null || value === "") return fallback;
  let parsed: unknown = value;
  if (typeof value === "string") {
    try {
      parsed = JSON.parse(value);
    } catch {
      return fallback;
    }
  }
  if (Array.isArray(fallback)) {
    return (Array.isArray(parsed) ? parsed : fallback) as T;
  }
  if (fallback !== null && typeof fallback === "object") {
    return (
      parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)
        ? parsed
        : fallback
    ) as T;
  }
  return parsed as T;
}

export function prettyJson(value: unknown) {
  return JSON.stringify(parseJson(value, value), null, 2) ?? "";
}

export function makeDownloadName(name: string, extension: string) {
  const safe = name.replace(/[\\/:*?"<>|]+/g, "-").trim() || "download";
  return `${safe}.${extension}`;
}

/** Provider 表单前置校验（不改后端契约）：拦截明显非法的空名称/数值/JSON，提前报 422 类错误。 */
export function validateProviderForm(input: {
  name: string;
  timeout_sec: number;
  max_retries: number;
  paramsError: string;
}): string | null {
  if (!input.name.trim()) return "配置名称不能为空";
  if (!Number.isFinite(input.timeout_sec) || input.timeout_sec < 1) {
    return "超时必须是不小于 1 的数字";
  }
  if (!Number.isInteger(input.max_retries) || input.max_retries < 0) {
    return "最大重试次数必须是不小于 0 的整数";
  }
  if (input.paramsError) return `默认请求参数不是合法 JSON：${input.paramsError}`;
  return null;
}
