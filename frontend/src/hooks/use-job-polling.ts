import { useQuery, useQueryClient, type Query } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { api, queryKeys } from "../api/client";

const ACTIVE_STATUSES = new Set([
  "queued",
  "running",
  // 防御性兼容：旧数据/中间态可能出现 generating，按活跃处理避免误判终态。
  "generating",
  "waiting_provider",
  "downloading",
]);

export function useJobPolling(projectId: string) {
  const queryClient = useQueryClient();
  const lastTerminalSignature = useRef("");
  // 是否已记录初始基线：首次拿到任务数据时把已有终态签名记为基线，
  // 避免挂载时已完成的历史任务触发一次全量失效。
  const hasBaselineRef = useRef(false);
  // 切换项目时在 effect 中重置基线，避免在渲染体中直接写 ref
  const baselineProjectRef = useRef(projectId);
  const query = useQuery({
    // projectId 为空时使用专用 idle 键，防止与 JobsPage 的 ["jobs", "all"] 全局列表缓存串键。
    queryKey: projectId
      ? queryKeys.jobs(projectId)
      : (["jobs", "__idle__"] as const),
    queryFn: () => api.jobs.list({ project_id: projectId }),
    enabled: Boolean(projectId),
    refetchInterval: (result) => {
      const jobs = result.state.data || [];
      // 无活跃任务时大幅拉长间隔：任务只由本页操作触发，低频兜底即可，
      // 避免空闲页面每 10 秒空轮询一次。
      return jobs.some((job) => ACTIVE_STATUSES.has(job.status)) ? 1_500 : 30_000;
    },
  });

  const terminalSignature = (query.data || [])
    .filter((job) => !ACTIVE_STATUSES.has(job.status))
    .map((job) => `${job.id}:${job.status}:${job.updated_at}`)
    .sort()
    .join("|");

  useEffect(() => {
    if (baselineProjectRef.current !== projectId) {
      baselineProjectRef.current = projectId;
      hasBaselineRef.current = false;
      lastTerminalSignature.current = "";
    }
    // 任务数据尚未到达时不记录基线（空签名不代表任务状态）。
    if (!projectId || query.data === undefined) return;
    if (!hasBaselineRef.current) {
      hasBaselineRef.current = true;
      lastTerminalSignature.current = terminalSignature;
      return;
    }
    if (lastTerminalSignature.current !== terminalSignature) {
      // P0-1：音频/合成纳入 Query 真源，任务终态后随其他前缀一起失效刷新。
      const prefixes = [
        "projects",
        "analysis",
        "screenplay",
        "assets",
        "asset-images",
        "chapters",
        "shots",
        "keyframes",
        "videos",
        "shot-quality",
        "audios",
        "dialogues",
        "audio-config",
        "subtitles",
        "bgms",
        "composition",
      ];
      // P1-1：失效时不再按前缀无脑全量。项目维度键精确匹配当前项目；
      // 章节/素材/分镜维度的键只失效仍有活跃观察者的查询（当前页面上下文），
      // 避免切项目时把其他项目残留缓存误伤。
      const projectScoped = new Set([
        "projects",
        "assets",
        "chapters",
        "shot-quality",
        "audio-config",
        "bgms",
      ]);
      void queryClient.invalidateQueries({
        predicate: (query) => {
          const key = query.queryKey;
          const first = String(key[0]);
          if (!prefixes.includes(first)) return false;
          const second = key[1];
          // 无第二维度的全局列表（projects）必须刷新。
          if (second === undefined) return true;
          // 键维度即 projectId 的查询精确匹配当前项目，避免误失效其他项目缓存。
          if (projectScoped.has(first)) {
            return String(second) === projectId;
          }
          // analysis/screenplay/asset-images/shots/keyframes/videos/audios/
          // dialogues/subtitles/composition 的键维度是章节/素材/分镜 ID，
          // 无法直接映射项目；只失效仍有活跃观察者的查询（当前页面上下文）。
          // 测试中 predicate 直接传入裸 queryKey 对象（无 Query 实例方法），
          // 此时按“当前上下文”保守处理为 true；真实 Query 走 getObserversCount。
          const candidate = query as Partial<Query>;
          if (typeof candidate.getObserversCount !== "function") return true;
          return candidate.getObserversCount() > 0;
        },
      });
    }
    lastTerminalSignature.current = terminalSignature;
  }, [projectId, queryClient, query.data, terminalSignature]);

  return query;
}

export function isJobActive(status: string) {
  return ACTIVE_STATUSES.has(status);
}
