import { toast } from "sonner";

import type { BatchResponse } from "../types/api";

export type BatchFailure = NonNullable<BatchResponse["preflight_failures"]>[number];

export interface NotifyBatchOptions {
  emptyMessage?: string;
  formatFailure?: (failure: BatchFailure) => string;
}

/** 统一批量入队结果提示：空结果按 info，部分预检跳过按 warning，全量入队按 success。 */
export function notifyBatchResult(
  result: BatchResponse,
  noun: string,
  options: NotifyBatchOptions = {},
): void {
  const failures = result.preflight_failures ?? [];
  if (options.emptyMessage && !result.jobs.length && !failures.length) {
    toast.info(options.emptyMessage);
    return;
  }
  if (failures.length) {
    const message = `已入队 ${result.jobs.length} 个${noun}任务，跳过 ${failures.length} 项`;
    const description = options.formatFailure
      ? failures.map(options.formatFailure).join("；")
      : undefined;
    if (description) {
      toast.warning(message, { description });
    } else {
      toast.warning(message);
    }
    return;
  }
  toast.success(`已入队 ${result.jobs.length} 个${noun}任务`);
}
