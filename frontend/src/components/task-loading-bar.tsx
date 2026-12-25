import { ListChecks } from "lucide-react";
import { Link } from "react-router";
import { isJobActive } from "../hooks/use-job-polling";
import { useTheme } from "../hooks/use-theme";
import { jobTypeLabel } from "../lib/job-labels";
import type { Job } from "../types/api";
import type { OrbState } from "./libraries/libraries-dev";
import {
  SafeBorderBeam,
  SafeThinkingOrb,
} from "./libraries/libraries-dev/safe-ai-visuals";
import { SlidingNumber } from "./libraries/motion-primitives/sliding-number";
import { StatusBadge } from "./status";
import { Progress } from "./ui";

const TERMINAL_STATUSES = new Set([
  "completed",
  "failed",
  "cancelled",
  "interrupted",
]);

function orbStateForJob(jobType?: string): OrbState {
  if (!jobType) return "working";
  if (jobType.includes("audio") || jobType.includes("tts")) return "listening";
  if (jobType.includes("compose")) return "composing";
  if (
    jobType.includes("analysis") ||
    jobType.includes("screenplay") ||
    jobType.includes("review")
  ) {
    return "searching";
  }
  return "working";
}

function batchProgress(jobs: Job[], activeJobs: Job[]) {
  const batchIds = new Set(
    activeJobs
      .map((job) => job.batch_id)
      .filter((value): value is string => Boolean(value)),
  );
  if (batchIds.size !== 1) return null;
  const [batchId] = batchIds;
  if (!activeJobs.every((job) => job.batch_id === batchId)) return null;
  const batchJobs = jobs.filter((job) => job.batch_id === batchId);
  if (batchJobs.length <= 1) return null;
  const processed = batchJobs.filter((job) =>
    TERMINAL_STATUSES.has(job.status),
  ).length;
  return {
    label: `批次进度 ${processed}/${batchJobs.length}`,
    value: Math.round((processed / batchJobs.length) * 100),
  };
}

function jobProgress(job: Job) {
  if (job.progress_total <= 1) return null;
  return {
    label: `任务进度 ${job.progress_current}/${job.progress_total}`,
    value: Math.round((job.progress_current / job.progress_total) * 100),
  };
}

export function TaskLoadingBar({ jobs }: { jobs: Job[] }) {
  const { dark } = useTheme();
  const activeJobs = jobs.filter((job) => isJobActive(job.status));
  if (!activeJobs.length) return null;

  const singleJob = activeJobs.length === 1 ? activeJobs[0] : null;
  const progress =
    batchProgress(jobs, activeJobs) ||
    (singleJob ? jobProgress(singleJob) : null);
  const title = singleJob
    ? jobTypeLabel(singleJob.job_type)
    : `${activeJobs.length} 个任务处理中`;
  const description = progress?.label
    ? `${progress.label} · ${singleJob?.message || "后台任务持续执行中"}`
    : singleJob
      ? [singleJob.target_name, singleJob.message].filter(Boolean).join(" · ")
      : [...new Set(activeJobs.map((job) => jobTypeLabel(job.job_type)))].join(
          "、",
        );

  return (
    <aside
      role="status"
      aria-live="polite"
      className="mb-5 lg:sticky lg:top-[82px] lg:z-20"
    >
      {/* ⑥ libraries-dev/BorderBeam：全屏唯一流光边框，仅在 AI 后台任务进行中激活 */}
      <SafeBorderBeam
        active
        isDark={dark}
        size="md"
        colorVariant="ocean"
        className="rounded-2xl"
      >
        <div className="overflow-hidden rounded-2xl border border-vermilion/20 bg-paper/95 shadow-panel backdrop-blur-md dark:border-vermilion/30 dark:bg-[#111520]/95">
          <div className="flex items-center gap-3.5 px-4 py-3">
            <SafeThinkingOrb
              state={orbStateForJob(singleJob?.job_type)}
              size={32}
              isDark={dark}
            />
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2">
                <p className="text-sm font-semibold text-ink">{title}</p>
                {singleJob ? <StatusBadge status={singleJob.status} /> : null}
                {progress ? (
                  <span className="ml-auto inline-flex items-center font-mono text-xs font-semibold text-vermilion sm:ml-1">
                    <SlidingNumber value={progress.value} />%
                  </span>
                ) : null}
              </div>
              <p className="mt-0.5 truncate text-xs text-muted">
                {description || "后台任务持续执行中"}
              </p>
            </div>
            <Link
              to="/jobs"
              aria-label="查看任务中心"
              className="flex shrink-0 items-center gap-1.5 rounded-full border border-black/10 bg-paper px-3.5 py-2 text-xs font-semibold text-ink shadow-sm transition hover:border-vermilion/40 hover:text-vermilion dark:border-white/15 dark:bg-white/[0.08] dark:text-white dark:hover:border-vermilion/50"
            >
              <ListChecks className="h-4 w-4" />
              <span className="hidden sm:inline">任务中心</span>
            </Link>
          </div>
          <div className="px-4 pb-3">
            {progress ? (
              <Progress value={progress.value} />
            ) : (
              <div
                role="progressbar"
                aria-label="任务正在处理"
                className="h-1.5 overflow-hidden rounded-full bg-black/10 dark:bg-white/10"
              >
                <div className="progress-shine h-full w-1/2 rounded-full bg-vermilion" />
              </div>
            )}
          </div>
        </div>
      </SafeBorderBeam>
    </aside>
  );
}
