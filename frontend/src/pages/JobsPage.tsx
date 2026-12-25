import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Ban,
  Eye,
  RefreshCw,
  RotateCcw,
} from "lucide-react";
import { useMemo, useState } from "react";
import { toast } from "sonner";
import { api, queryKeys } from "../api/client";
import { SafeThinkingOrb } from "../components/libraries/libraries-dev/safe-ai-visuals";
import { AnimatedBackground } from "../components/libraries/motion-primitives/animated-background";
import { SlidingNumber } from "../components/libraries/motion-primitives/sliding-number";
import {
  EmptyState,
  ErrorState,
  LoadingState,
  PageHeader,
  StatusBadge,
} from "../components/status";
import {
  Badge,
  Button,
  Card,
  Modal,
  Progress,
  Select,
} from "../components/ui";
import { isJobActive } from "../hooks/use-job-polling";
import { useTheme } from "../hooks/use-theme";
import { JOB_TYPE_LABELS } from "../lib/job-labels";
import { formatDate, formatError, prettyJson } from "../lib/utils";
import type { Job } from "../types/api";

export function JobsPage() {
  const queryClient = useQueryClient();
  const { dark } = useTheme();
  const projectsQuery = useQuery({
    queryKey: ["projects", "all-kinds"],
    queryFn: async () => {
      const [regular, free] = await Promise.all([
        api.projects.list({ kind: "regular" }),
        api.projects.list({ kind: "free" }),
      ]);
      return [...regular, ...free];
    },
  });
  const projects = projectsQuery.data ?? [];
  const [projectFilter, setProjectFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState("all");
  const [typeFilter, setTypeFilter] = useState("all");
  const [detailSnapshot, setDetailSnapshot] = useState<Job | null>(null);
  const [busyActions, setBusyActions] = useState<Set<string>>(new Set());

  const queryProjectId = projectFilter === "all" ? undefined : projectFilter;
  const query = useQuery({
    queryKey: queryKeys.jobs(queryProjectId),
    queryFn: () =>
      api.jobs.list({
        project_id: queryProjectId,
      }),
    refetchInterval: (result) =>
      (result.state.data || []).some((job) => isJobActive(job.status))
        ? 1_500
        : 10_000,
  });
  const jobs = useMemo(
    () =>
      (query.data || []).filter(
        (job) =>
          (statusFilter === "all" ||
            (statusFilter === "active"
              ? isJobActive(job.status)
              : statusFilter === "failed"
                ? ["failed", "interrupted"].includes(job.status)
                : job.status === statusFilter)) &&
          (typeFilter === "all" || job.job_type === typeFilter),
      ),
    [query.data, statusFilter, typeFilter],
  );
  const detail = useMemo(() => {
    if (!detailSnapshot) return null;
    return (
      (query.data || []).find((item) => item.id === detailSnapshot.id) ??
      detailSnapshot
    );
  }, [detailSnapshot, query.data]);
  const jobTypes = useMemo(
    () => [...new Set((query.data || []).map((job) => job.job_type))].sort(),
    [query.data],
  );
  const batches = useMemo(() => {
    const grouped = new Map<string, Job[]>();
    (query.data || []).forEach((job) => {
      if (!job.batch_id) return;
      grouped.set(job.batch_id, [...(grouped.get(job.batch_id) || []), job]);
    });
    return [...grouped.entries()]
      .filter(([, batchJobs]) => batchJobs.length > 1)
      .sort(
        (a, b) =>
          new Date(b[1][0].created_at).getTime() -
          new Date(a[1][0].created_at).getTime(),
      )
      .slice(0, 4);
  }, [query.data]);

  const mutation = useMutation({
    mutationFn: ({
      action,
      id,
    }: {
      action: "retry" | "cancel";
      id: string;
    }) =>
      action === "retry" ? api.jobs.retry(id) : api.jobs.cancel(id),
    onMutate: (variables) => {
      const key = `${variables.action}:${variables.id}`;
      setBusyActions((current) => new Set(current).add(key));
    },
    onSuccess: async (_, variables) => {
      await queryClient.invalidateQueries({ queryKey: ["jobs"] });
      toast.success(variables.action === "retry" ? "任务已重新入队" : "任务已取消");
    },
    onError: (error) => toast.error(formatError(error)),
    onSettled: (_, __, variables) => {
      const key = `${variables.action}:${variables.id}`;
      setBusyActions((current) => {
        const next = new Set(current);
        next.delete(key);
        return next;
      });
    },
  });

  const batchRetryMutation = useMutation({
    mutationFn: async (variables: { batchId: string; jobs: Job[] }) => {
      const settled = await Promise.allSettled(
        variables.jobs.map((job) => api.jobs.retry(job.id)),
      );
      const succeeded = settled.filter((r) => r.status === "fulfilled").length;
      const failedReasons = settled
        .filter((r): r is PromiseRejectedResult => r.status === "rejected")
        .map((r) => formatError(r.reason));
      return { succeeded, failedReasons };
    },
    onSuccess: async ({ succeeded, failedReasons }) => {
      await queryClient.invalidateQueries({ queryKey: ["jobs"] });
      if (failedReasons.length === 0) {
        toast.success(`已重新入队 ${succeeded} 个失败项`);
      } else if (succeeded > 0) {
        toast.warning(
          `已重试 ${succeeded} 项，${failedReasons.length} 项失败：${failedReasons[0]}`,
        );
      } else {
        toast.error(`批量重试失败：${failedReasons[0] || "未知错误"}`);
      }
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const allJobs = query.data || [];
  const totalCount = allJobs.length;
  const activeCount = allJobs.filter((job) => isJobActive(job.status)).length;
  const completedCount = allJobs.filter((job) => job.status === "completed").length;
  const failedCount = allJobs.filter((job) =>
    ["failed", "interrupted"].includes(job.status),
  ).length;

  return (
    <div>
      <PageHeader
        eyebrow="Workspace / Job control"
        title="任务中心"
        description="所有外部调用都在这里持久化、轮询和诊断。批量任务逐项执行，失败项不会回滚已完成结果。"
        actions={
          <Button onClick={() => void query.refetch()}>
            <RefreshCw className="h-4 w-4" />
            立即刷新
          </Button>
        }
      />

      {/* 任务状态指标概览：③ AnimatedBackground 悬停高亮 + ③ SlidingNumber 滚动数字 */}
      <div className="mb-6 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <AnimatedBackground
          defaultValue={statusFilter}
          enableHover
          className="rounded-2xl bg-vermilion/[0.08] dark:bg-vermilion/20"
        >
          {[
            { id: "all", label: "全部任务", count: totalCount, tone: "text-ink" },
            { id: "active", label: "进行中", count: activeCount, tone: "text-vermilion" },
            { id: "completed", label: "已完成", count: completedCount, tone: "text-emerald-600 dark:text-emerald-400" },
            { id: "failed", label: "失败 / 中断", count: failedCount, tone: "text-red-600 dark:text-red-400" },
          ].map((metric) => (
            <button
              key={metric.id}
              type="button"
              data-id={metric.id}
              onClick={() => setStatusFilter(metric.id)}
              className={`rounded-2xl border p-4 text-left transition ${
                statusFilter === metric.id
                  ? "border-vermilion/55 bg-paper shadow-sm dark:border-vermilion/60 dark:bg-[#141925]"
                  : "border-black/[0.07] bg-paper/90 hover:border-vermilion/30 dark:border-white/[0.09] dark:bg-[#11141B]"
              }`}
            >
              <div className="flex w-full items-center justify-between gap-2">
                <div>
                  <p className="text-xs font-medium text-muted">{metric.label}</p>
                  <div className={`mt-1.5 font-mono text-2xl font-semibold ${metric.tone}`}>
                    <SlidingNumber value={metric.count} />
                  </div>
                </div>
                {metric.id === "active" && activeCount > 0 ? (
                  <SafeThinkingOrb state="working" size={20} isDark={dark} />
                ) : null}
              </div>
            </button>
          ))}
        </AnimatedBackground>
      </div>

      <Card className="mb-6 flex flex-col gap-4 p-4 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex flex-wrap gap-3">
          <Select
            aria-label="按项目筛选"
            value={projectFilter}
            className="w-52"
            onChange={(event) => {
              setProjectFilter(event.target.value);
              setTypeFilter("all");
            }}
          >
            <option value="all">全部项目</option>
            {projects.map((project) => (
              <option key={project.id} value={project.id}>
                {project.name}
                {project.is_free_create ? "（自由制作）" : ""}
              </option>
            ))}
          </Select>
          <Select
            aria-label="按任务类型筛选"
            value={typeFilter}
            className="w-52"
            onChange={(event) => setTypeFilter(event.target.value)}
          >
            <option value="all">全部任务类型</option>
            {jobTypes.map((type) => (
              <option key={type} value={type}>
                {JOB_TYPE_LABELS[type] || type}
              </option>
            ))}
          </Select>
        </div>
        <div className="flex items-center gap-2 text-xs text-muted">
          {query.isFetching ? (
            <SafeThinkingOrb state="searching" size={20} isDark={dark} />
          ) : (
            <span className="h-2 w-2 rounded-full bg-emerald-500" />
          )}
          {query.isFetching ? "正在同步任务状态" : "任务状态自动轮询"}
        </div>
      </Card>

      {batches.length && statusFilter === "all" && typeFilter === "all" ? (
        <section className="mb-7">
          <h2 className="mb-3 text-sm font-bold">最近批次</h2>
          <div className="grid gap-3 lg:grid-cols-2 2xl:grid-cols-4">
            {batches.map(([batchId, batchJobs]) => {
              const completed = batchJobs.filter(
                (job) => job.status === "completed",
              ).length;
              const failed = batchJobs.filter((job) =>
                ["failed", "interrupted"].includes(job.status),
              ).length;
              const cancelled = batchJobs.filter(
                (job) => job.status === "cancelled",
              ).length;
              const progress = Math.round(
                ((completed + failed + cancelled) / batchJobs.length) * 100,
              );
              return (
                <Card key={batchId} className="p-4">
                  <div className="flex items-start justify-between gap-3">
                    <div>
                      <p className="font-mono text-[10px] text-muted">
                        {batchId.slice(0, 12)}
                      </p>
                      <h3 className="mt-1 text-sm font-bold">
                        {JOB_TYPE_LABELS[batchJobs[0].job_type] ||
                          batchJobs[0].job_type}
                      </h3>
                    </div>
                    {failed ? (
                      <Badge className="border-red-200 dark:border-red-500/25 bg-red-50 dark:bg-red-500/10 text-[#c93c30] dark:text-red-400">
                        {failed} 失败
                      </Badge>
                    ) : null}
                  </div>
                  <div className="mt-4">
                    <Progress value={progress} />
                    <div className="mt-2 flex justify-between text-[11px] text-muted">
                      <span>
                        {completed} 成功 / {failed} 失败
                      </span>
                      <span>{batchJobs.length} 项</span>
                    </div>
                    {failed ? (
                      <Button
                        className="mt-3 w-full"
                        size="sm"
                        busy={
                          batchRetryMutation.isPending &&
                          batchRetryMutation.variables?.batchId === batchId
                        }
                        onClick={() =>
                          batchRetryMutation.mutate({
                            batchId,
                            jobs: batchJobs.filter((job) =>
                              ["failed", "interrupted"].includes(job.status),
                            ),
                          })
                        }
                      >
                        <RotateCcw className="h-4 w-4" />
                        仅重试失败项
                      </Button>
                    ) : null}
                  </div>
                </Card>
              );
            })}
          </div>
        </section>
      ) : null}

      {query.isLoading ? <LoadingState label="正在读取任务记录…" /> : null}
      {query.error ? (
        <ErrorState
          message={formatError(query.error)}
          onRetry={() => void query.refetch()}
        />
      ) : null}
      {!query.isLoading && !query.error && !jobs.length ? (
        <EmptyState
          title="没有符合条件的任务"
          description={
            query.data?.length
              ? "调整项目、类型或状态筛选条件。"
              : "从任一生产页面发起生成后，任务会显示在这里。"
          }
        />
      ) : null}

      <div className="space-y-3">
        {jobs.map((job) => {
          const progress = job.progress_total
            ? Math.round((job.progress_current / job.progress_total) * 100)
            : isJobActive(job.status)
              ? 8
              : job.status === "completed"
                ? 100
                : 0;
          return (
            <Card key={job.id} className="overflow-hidden p-4 sm:p-5">
              <div className="grid gap-4 xl:grid-cols-[minmax(230px,0.8fr)_minmax(220px,0.9fr)_minmax(200px,1fr)_auto] xl:items-center">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="truncate text-sm font-bold">
                      {JOB_TYPE_LABELS[job.job_type] || job.job_type}
                    </h2>
                    <StatusBadge status={job.status} />
                  </div>
                  <p className="mt-1 truncate font-mono text-[10px] text-muted">
                    {job.id}
                  </p>
                </div>
                <div className="min-w-0 text-xs">
                  <p className="truncate font-semibold text-ink">
                    {job.target_name ||
                      `${job.target_type || "项目"} ${job.target_id?.slice(0, 8) || ""}`}
                  </p>
                  <p className="mt-1 truncate text-muted">
                    {job.provider_name ||
                      job.provider_kind ||
                      "未指定 Provider"}
                    {job.retry_count ? ` · 已重试 ${job.retry_count} 次` : ""}
                  </p>
                </div>
                <div className="min-w-0">
                  <Progress value={progress} />
                  <div className="mt-2 flex min-w-0 justify-between gap-2 text-[10px] text-muted">
                    <span className="min-w-0 truncate" title={job.error || job.message || undefined}>
                      {job.error || job.message || "等待状态更新"}
                    </span>
                    <span className="shrink-0">
                      {job.progress_current}/{job.progress_total}
                    </span>
                  </div>
                </div>
                <div className="flex justify-end gap-1">
                  <Button
                    variant="ghost"
                    size="icon"
                    aria-label="查看任务详情"
                    onClick={() => setDetailSnapshot(job)}
                  >
                    <Eye className="h-4 w-4" />
                  </Button>
                  {["failed", "interrupted"].includes(job.status) ? (
                    <Button
                      size="sm"
                      busy={busyActions.has(`retry:${job.id}`)}
                      onClick={() =>
                        mutation.mutate({ action: "retry", id: job.id })
                      }
                    >
                      <RotateCcw className="h-4 w-4" />
                      重试
                    </Button>
                  ) : null}
                  {isJobActive(job.status) ? (
                    <Button
                      size="sm"
                      variant="ghost"
                      className="text-[#c93c30] dark:text-red-400"
                      busy={busyActions.has(`cancel:${job.id}`)}
                      onClick={() =>
                        mutation.mutate({ action: "cancel", id: job.id })
                      }
                    >
                      <Ban className="h-4 w-4" />
                      取消
                    </Button>
                  ) : null}
                </div>
              </div>
            </Card>
          );
        })}
      </div>

      <Modal
        open={Boolean(detail)}
        onClose={() => setDetailSnapshot(null)}
        title="任务诊断"
        description={
          detail
            ? `${JOB_TYPE_LABELS[detail.job_type] || detail.job_type} · ${detail.id}`
            : ""
        }
        footer={<Button onClick={() => setDetailSnapshot(null)}>关闭</Button>}
      >
        {detail ? (
          <div className="space-y-5">
            <dl className="grid gap-4 text-sm sm:grid-cols-2">
              <div>
                <dt className="text-xs text-muted">状态</dt>
                <dd className="mt-1">
                  <StatusBadge status={detail.status} />
                </dd>
              </div>
              <div>
                <dt className="text-xs text-muted">Provider task ID</dt>
                <dd className="mt-1 break-all font-mono text-xs">
                  {detail.provider_task_id || "—"}
                </dd>
              </div>
              <div>
                <dt className="text-xs text-muted">提交时间</dt>
                <dd className="mt-1">{formatDate(detail.created_at)}</dd>
              </div>
              <div>
                <dt className="text-xs text-muted">完成时间</dt>
                <dd className="mt-1">{formatDate(detail.finished_at)}</dd>
              </div>
            </dl>
            {detail.error ? (
              <div className="rounded-xl border border-red-200 dark:border-red-500/25 bg-red-50 dark:bg-red-500/10 p-4 text-sm leading-6 text-red-700 dark:text-red-300">
                {detail.error}
              </div>
            ) : null}
            <div>
              <p className="mb-2 text-xs font-bold text-muted">结果 / 恢复信息</p>
              <pre className="max-h-80 overflow-auto rounded-xl border border-line bg-[#0b0b0d] p-4 text-xs leading-5 text-white/85">
                {prettyJson(detail.result_json || {})}
              </pre>
            </div>
          </div>
        ) : null}
      </Modal>
    </div>
  );
}
