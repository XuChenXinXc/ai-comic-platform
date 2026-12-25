import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Archive,
  ChevronDown,
  ChevronUp,
  Clapperboard,
  Copy,
  Film,
  GripVertical,
  ImageOff,
  Images,
  Lightbulb,
  Link2,
  Merge,
  Pencil,
  Plus,
  RefreshCw,
  Rocket,
  Scissors,
  Trash2,
  TriangleAlert,
  WandSparkles,
  Wrench,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { toast } from "sonner";
import { api, mediaUrl, queryKeys } from "../api/client";
import { ImagePreview } from "../components/image-preview";
import { ContinuityCheck } from "../components/continuity-check";
import { ChapterRequired } from "../components/chapter-required";
import { ChapterSelector } from "../components/chapter-selector";
import { SafeThinkingOrb } from "../components/libraries/libraries-dev/safe-ai-visuals";
import { SlidingNumber } from "../components/libraries/motion-primitives/sliding-number";
import { ProjectRequired } from "../components/project-required";
import { ShotMediaCard } from "../components/shot-media-card";
import {
  EmptyState,
  ErrorState,
  LoadingState,
  PageHeader,
  StaleNotice,
  StatusBadge,
} from "../components/status";
import {
  Badge,
  Button,
  Card,
  Input,
  Label,
  Modal,
  Select,
} from "../components/ui";
import { useChapter } from "../hooks/use-chapter";
import { useProject } from "../hooks/use-project";
import { useTheme } from "../hooks/use-theme";
import { notifyBatchResult } from "../lib/batch-toast";
import { formatError, makeDownloadName, parseJson } from "../lib/utils";
import type {
  BatchResponse,
  DialogueLine,
  ReferenceBinding,
  Shot,
  ShotExpression,
  ShotPosition,
} from "../types/api";
import {
  blankShot,
  directorPlanSummary,
  formatDialogue,
  formatExpression,
  formatPosition,
  hasDirectorPlan,
  idList,
  jsonList,
  transitionLabels,
} from "./shots/helpers";
import { ShotEditModal } from "./shots/shot-edit-modal";

export function ShotsPage() {
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const stage = searchParams.get("stage");
  const { activeProject, activeProjectId } = useProject();
  const { activeChapterId, activeChapter } = useChapter();
  const { dark } = useTheme();
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [continuityOpen, setContinuityOpen] = useState(false);
  const [scope, setScope] = useState<"all" | "scene">("all");
  const [sceneNo, setSceneNo] = useState("");
  const [exporting, setExporting] = useState(false);
  const [editing, setEditing] = useState<Shot | "new" | null>(null);
  const [form, setForm] = useState<Partial<Shot>>(
    blankShot(activeChapterId),
  );
  const [jsonValidity, setJsonValidity] = useState<Record<string, boolean>>({});
  const [draggedId, setDraggedId] = useState("");
  // 会话级审校标记：不落 localStorage。
  // 分镜列表重新加载或提取后视为未审校（见下方 query.data 监听）。
  const continuityCheckedRef = useRef(false);

  const query = useQuery({
    queryKey: queryKeys.shots(activeChapterId),
    queryFn: () => api.shots.list(activeChapterId),
    enabled: Boolean(activeChapterId),
  });
  const assetsQuery = useQuery({
    queryKey: queryKeys.assets(activeProjectId),
    queryFn: () => api.assets.list(activeProjectId),
    enabled: Boolean(activeProjectId),
  });
  const shots = useMemo(() => query.data || [], [query.data]);
  const assets = useMemo(() => assetsQuery.data || [], [assetsQuery.data]);
  const assetMap = useMemo(
    () => new Map(assets.map((asset) => [asset.id, asset])),
    [assets],
  );
  const hasExecutablePrompt = (shot: Shot, kind: "image" | "video") =>
    kind === "image"
      ? Boolean(shot.image_prompt_override?.trim() || shot.image_prompt.trim())
      : Boolean(shot.video_prompt_override?.trim() || shot.video_prompt.trim());
  const batchIds = useMemo(() => {
    if (selected.size) return [...selected];
    if (scope !== "scene" || !sceneNo) return undefined;
    return shots
      .filter((shot) => shot.scene_no === Number(sceneNo))
      .map((shot) => shot.id);
  }, [sceneNo, scope, selected, shots]);
  const batchDisabled =
    !shots.length ||
    (!selected.size &&
      scope === "scene" &&
      (!sceneNo || batchIds?.length === 0));

  useEffect(() => {
    setSelected(new Set());
    setSceneNo("");
    setEditing(null);
  }, [activeChapterId]);

  useEffect(() => {
    setActiveFixJobId("");
  }, [activeProjectId]);

  // 分镜列表重新加载（提取、编辑保存、章节或项目切换）后，
  // 此前的审校结论不再适用，重置会话级审校标记。
  useEffect(() => {
    continuityCheckedRef.current = false;
  }, [query.data]);

  useEffect(() => {
    setSelected((prev) => {
      if (prev.size === 0) return prev;
      const validIds = new Set(shots.map((item) => item.id));
      let changed = false;
      const next = new Set<string>();
      prev.forEach((id) => {
        if (validIds.has(id)) next.add(id);
        else changed = true;
      });
      return changed ? next : prev;
    });
  }, [shots]);

  // P0-3：?stage=keyframes|videos 做单次滚动消费（KeyframesPage/VideosPage 跳转入口）。
  // 消费后清除 stage 参数，避免后续列表刷新把用户拉回顶部。
  useEffect(() => {
    if (!shots.length || !["keyframes", "videos"].includes(stage || "")) return;
    document
      .getElementById(`stage-${stage}`)
      // scroll-mt 兜底 + scrollIntoView 双保险：sticky 顶栏（68px）下锚点不被遮挡。
      ?.scrollIntoView({ behavior: "smooth", block: "start" });
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete("stage");
        return next;
      },
      { replace: true },
    );
  }, [stage, shots.length, setSearchParams]);

  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: queryKeys.shots(activeChapterId) });

  const showBatchFeedback = (
    result: BatchResponse,
    noun: "关键帧" | "视频",
  ) =>
    notifyBatchResult(result, noun, {
      formatFailure: ({ target_id, error }) => {
        const shot = shots.find((item) => item.id === target_id);
        return `分镜 ${shot?.shot_no ?? target_id}：${error}`;
      },
    });

  const taskMutation = useMutation({
    mutationFn: async ({
      action,
      shot,
    }: {
      action: "extract" | "extractScene";
      shot?: Shot;
    }) => {
      if (action === "extract") {
        return api.shots.extract(activeChapterId, {
          scope: "all",
        });
      }
      if (action === "extractScene" && shot) {
        return api.shots.extract(activeChapterId, {
          scope: "scene",
          scene_no: shot.scene_no || undefined,
        });
      }
      throw new Error("缺少待提取的分镜");
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success("分镜任务已进入队列");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  // 已有分镜时重新提取会覆盖全部分镜及其提示词，先经用户确认
  const handleExtractAll = () => {
    if (
      shots.length &&
      !window.confirm(
        "重新提取将覆盖现有的全部分镜及其提示词（含已编辑内容），确定继续吗？",
      )
    ) {
      return;
    }
    taskMutation.mutate({ action: "extract" });
  };

  const handleContinuityCheck = () => {
    // 本会话已审校过当前分镜列表时，再次审校前先确认会覆盖修正内容
    if (
      continuityCheckedRef.current &&
      !window.confirm(
        "再次执行剧情连贯审校会重新生成并覆盖修正内容，确定继续吗？",
      )
    ) {
      return;
    }
    continuityFixMutation.mutate();
  };

  const mediaBatchMutation = useMutation({
    mutationFn: (kind: "keyframe" | "video") =>
      kind === "keyframe"
        ? api.shots.keyframes.batch(activeChapterId, {
            ids: batchIds,
            // 缺素材图时自动入队素材图生成，避免纯文字降级出图
            auto_prepare_references: true,
          })
        : api.shots.videos.batch(activeChapterId, { ids: batchIds }),
    onSuccess: async (result, kind) => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      showBatchFeedback(result, kind === "keyframe" ? "关键帧" : "视频");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  // 剧情连贯审校：把相邻分镜的起止状态与旁白交给文字模型逐对检查，
  // 修正直接写回源字段；视频提示词在生成视频时会按最新源字段自动重新编译。
  const continuityFixMutation = useMutation({
    mutationFn: () =>
      api.shots.checkContinuity(activeProjectId, {
        // 默认限定当前章节分镜，避免跨章误修改其他章节分镜。
        ids: batchIds ?? shots.map((item) => item.id),
        apply_fixes: true,
        insert_transitions: false,
      }),
    onSuccess: async () => {
      // 会话级标记（不写 localStorage）：同会话再次审校前需确认
      continuityCheckedRef.current = true;
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success("剧情连贯审校已入队", {
        description: "修正写回源字段后，生成视频时会自动进入新的视频提示词",
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  // 优化视频提示词：基于当前提示词（含手工编辑内容）做自然语言优化，
  // 素材引用与剧情事实保持不变；无提示词的分镜会先从源字段重新生成。
  const promptBatchMutation = useMutation({
    mutationFn: () =>
      api.shots.batchPrompts(activeChapterId, {
        ids: batchIds,
        prompt_types: ["video"],
      }),
    onSuccess: async (result) => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success(`已入队 ${result.jobs.length} 个提示词任务`, {
        description: "完成后请重新生成视频，优化才会进入画面",
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const handlePromptBatch = () => {
    if (
      !window.confirm(
        "将对当前视频提示词做自然语言优化，保留手工编辑的内容与素材引用，确定继续吗？",
      )
    ) {
      return;
    }
    promptBatchMutation.mutate();
  };

  // 一键全链编排：三步链式任务（补提示词/导演计划 → 补缺失素材图+批量关键帧
  // → 关键帧完成后批量视频），已有当前媒体的分镜自动跳过。
  const pipelineMutation = useMutation({
    mutationFn: () => api.shots.pipeline(activeChapterId),
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success("一键全链生成已入队", {
        description:
          "任务将依次执行：补齐提示词与导演设计 → 素材图与关键帧（含自动视觉质检）→ 分镜视频；可在任务中心查看进度。",
        duration: 8000,
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  // 导演设计层：按分镜事实与相邻镜关系生成叙事意图/构图/运镜动机/
  // 微表演/唯一时间轴/对白绑定，完成后分镜列表由任务轮询自动刷新。
  const directorPlanMutation = useMutation({
    mutationFn: (shotId: string) => api.shots.generateDirectorPlan(shotId),
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success("导演设计已入队", {
        description: "完成后本镜视频提示词将按导演设计渲染，可通过重新生成修正",
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  // 批量导演设计：按批量范围（所选 / 当前场次 / 全部）入队。
  const directorPlanBatchMutation = useMutation({
    mutationFn: () =>
      api.shots.batchDirectorPlans(activeChapterId, { ids: batchIds }),
    onSuccess: async (result) => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success(`已入队 ${result.jobs.length} 个导演设计任务`, {
        description:
          "完成后视频提示词将切换为「叙事意图 + 镜头构图 + 人物表演 + 唯一时间轴」新结构",
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  // 分镜质量报告：提取阶段的警告不阻断保存，这里主动扫描存量分镜。
  const [activeFixJobId, setActiveFixJobId] = useState("");
  const handledFixJobIdsRef = useRef<Set<string>>(new Set());

  const qualityQuery = useQuery({
    queryKey: ["shot-quality", activeProjectId],
    queryFn: () => api.shots.qualityReport(activeProjectId),
    enabled: Boolean(activeChapterId) && shots.length > 0,
  });
  const qualityIssues = qualityQuery.data?.items ?? [];

  const fixJobQuery = useQuery({
    queryKey: ["shot-quality-fix-job", activeFixJobId],
    queryFn: () => api.jobs.get(activeFixJobId),
    enabled: Boolean(activeFixJobId),
    refetchInterval: (result) => {
      const status = result.state.data?.status;
      return status &&
        !["completed", "failed", "cancelled", "interrupted"].includes(status)
        ? 1_500
        : false;
    },
  });
  const fixJobRunning = Boolean(
    activeFixJobId &&
      (!fixJobQuery.data ||
        ["queued", "running", "generating", "waiting_provider", "downloading"].includes(
          fixJobQuery.data.status,
        )),
  );

  useEffect(() => {
    const fixJob = fixJobQuery.data;
    if (!fixJob || !activeFixJobId || fixJob.id !== activeFixJobId) return;
    if (
      !["completed", "failed", "cancelled", "interrupted"].includes(
        fixJob.status,
      )
    ) {
      return;
    }
    if (handledFixJobIdsRef.current.has(fixJob.id)) return;
    handledFixJobIdsRef.current.add(fixJob.id);
    setActiveFixJobId("");
    void queryClient.invalidateQueries({
      queryKey: ["shot-quality", activeProjectId],
    });
    void queryClient.invalidateQueries({
      queryKey: queryKeys.shots(activeChapterId),
    });

    if (fixJob.status === "failed") {
      toast.error(fixJob.error || "分镜质量修复任务失败");
      return;
    }
    if (fixJob.status === "cancelled" || fixJob.status === "interrupted") {
      toast.warning(fixJob.message || "分镜质量修复任务已中止");
      return;
    }

    const result = parseJson<{
      fixed?: number;
      skipped?: number;
      failures?: Array<{ shot_no?: number; shot_id?: string; error?: string }>;
    }>(fixJob.result_json, {});
    const fixedCount = Number(result.fixed ?? 0);
    const failures = Array.isArray(result.failures) ? result.failures : [];
    if (failures.length > 0) {
      const description = failures
        .map(
          (item) =>
            `${item.shot_no ? `镜 ${item.shot_no}` : item.shot_id || "未知分镜"}：${item.error || "无法自动修复"}`,
        )
        .join("；");
      toast.warning(
        `修复完成：已自动修复 ${fixedCount} 个，仍有 ${failures.length} 个需手动处理`,
        { description },
      );
      return;
    }
    if (fixedCount > 0) {
      toast.success(`已成功修复 ${fixedCount} 个分镜的质量问题`);
    }
  }, [
    activeChapterId,
    activeFixJobId,
    activeProjectId,
    fixJobQuery.data,
    queryClient,
  ]);

  const qualityFixMutation = useMutation({
    mutationFn: async () => {
      // 入队前先刷新质量报告，避免用旧数量误导“本次修复几个”
      await qualityQuery.refetch();
      return api.shots.fixQuality(activeProjectId, {});
    },
    onSuccess: async (job) => {
      setActiveFixJobId(job.id);
      await queryClient.invalidateQueries({
        queryKey: ["shot-quality", activeProjectId],
      });
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success(`已入队 ${job.progress_total ?? qualityIssues.length} 个分镜的修复任务`, {
        description: "完成后会在5-15秒范围内调整时长，超长对白或旁白会自动拆成连续分镜",
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const exportZip = async () => {
    if (!activeProject) return;
    setExporting(true);
    try {
      await api.projects.exportVideos(
        activeProject.id,
        makeDownloadName(`${activeProject.name}-分镜视频`, "zip"),
      );
      toast.success("ZIP 导出已开始下载");
    } catch (error) {
      toast.error(formatError(error));
    } finally {
      setExporting(false);
    }
  };

  const saveMutation = useMutation({
    mutationFn: (vars: {
      mode: "new" | "edit";
      shotId?: string;
      chapterId: string;
      body: Partial<Shot>;
    }) =>
      vars.mode === "new"
        ? api.shots.create(vars.chapterId, vars.body)
        : api.shots.update(vars.shotId!, vars.body),
    onSuccess: async (_, vars) => {
      await invalidate();
      toast.success(vars.mode === "new" ? "分镜已添加" : "分镜已保存");
      setEditing(null);
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const applyCameraSuggestionMutation = useMutation({
    mutationFn: async ({
      shot,
      cameraMove,
    }: {
      shot: Shot;
      cameraMove: string;
    }) => api.shots.update(shot.id, { camera_move: cameraMove }),
    onSuccess: async (_, variables) => {
      await invalidate();
      toast.success(`运镜已改为「${variables.cameraMove}」`);
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const structureMutation = useMutation<
    unknown,
    Error,
    { action: "split" | "copy" | "delete"; id: string }
  >({
    mutationFn: async ({
      action,
      id,
    }: {
      action: "split" | "copy" | "delete";
      id: string;
    }) => {
      if (action === "split") return await api.shots.split(id);
      if (action === "copy") return await api.shots.copy(id);
      return await api.shots.remove(id);
    },
    onSuccess: async (_, variables) => {
      if (variables.action === "delete") {
        setSelected((prev) => {
          if (!prev.has(variables.id)) return prev;
          const next = new Set(prev);
          next.delete(variables.id);
          return next;
        });
      }
      await invalidate();
      toast.success(
        variables.action === "split"
          ? "分镜已拆分"
          : variables.action === "copy"
            ? "分镜已复制"
            : "分镜已删除",
      );
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const mergeMutation = useMutation({
    mutationFn: () => api.shots.merge(activeChapterId, [...selected]),
    onSuccess: async () => {
      setSelected(new Set());
      await invalidate();
      toast.success("分镜已合并");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const reorderMutation = useMutation({
    mutationFn: (ids: string[]) => api.shots.reorder(activeChapterId, ids),
    onSuccess: async () => {
      await invalidate();
      toast.success("分镜顺序已更新");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const reorder = (fromId: string, toId: string) => {
    if (reorderMutation.isPending || !fromId || fromId === toId) return;
    const ids = shots.map((shot) => shot.id);
    const from = ids.indexOf(fromId);
    const to = ids.indexOf(toId);
    if (from < 0 || to < 0) return;
    const [moved] = ids.splice(from, 1);
    ids.splice(to, 0, moved);
    reorderMutation.mutate(ids);
  };

  const move = (index: number, direction: -1 | 1) => {
    const target = index + direction;
    if (target < 0 || target >= shots.length) return;
    reorder(shots[index].id, shots[target].id);
  };

  const openNew = () => {
    setForm({
      ...blankShot(activeChapterId),
      shot_no: shots.length + 1,
      shot_order: shots.length + 1,
    });
    setJsonValidity({});
    setEditing("new");
  };
  const openEdit = (shot: Shot) => {
    setForm({
      ...shot,
      character_ids_json: idList(shot.character_ids_json),
      prop_ids_json: idList(shot.prop_ids_json),
      positions_json: jsonList(shot.positions_json),
      expressions_json: jsonList(shot.expressions_json),
      dialogue_json: jsonList(shot.dialogue_json),
      reference_bindings_json: parseJson<ReferenceBinding[]>(
        shot.reference_bindings_json,
        [],
      ),
    });
    setJsonValidity({});
    setEditing(shot);
  };
  const setJsonSectionValidity = (section: string, valid: boolean) => {
    setJsonValidity((current) => ({ ...current, [section]: valid }));
  };
  const jsonValid = Object.values(jsonValidity).every(Boolean);

  return (
    <ProjectRequired>
      <ChapterRequired>
      <div>
        <PageHeader
          eyebrow="Step 04 / Storyboard"
          title="分镜视频"
          description="提取时自动补齐 V2 关键帧与视频提示词，并在同一条流水线中完成关键帧和单镜视频生成。"
          actions={
            <>
              <ChapterSelector />
              <Button
                busy={
                  taskMutation.isPending &&
                  taskMutation.variables?.action === "extract"
                }
                onClick={handleExtractAll}
              >
                <WandSparkles className="h-4 w-4" />
                {shots.length ? "重新提取全部" : "提取分镜"}
              </Button>
              <Button
                variant="primary"
                busy={pipelineMutation.isPending}
                disabled={!shots.length}
                title="一键全链生成：自动补齐提示词与导演设计 → 素材图与关键帧（含自动视觉质检）→ 分镜视频；已有结果的镜自动跳过"
                onClick={() => pipelineMutation.mutate()}
              >
                <Rocket className="h-4 w-4" />
                一键全链生成
              </Button>
              <Button busy={exporting} onClick={() => void exportZip()}>
                <Archive className="h-4 w-4" />
                导出当前版本 ZIP
              </Button>
            </>
          }
        />

        {qualityIssues.length > 0 && (
          <Card className="mb-5 border-amber-300/60 bg-amber-50/60 p-4 dark:border-amber-500/30 dark:bg-amber-500/5">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2 text-sm font-medium text-amber-900 dark:text-amber-200">
                  {fixJobRunning ? (
                    <SafeThinkingOrb state="working" size={20} isDark={dark} />
                  ) : (
                    <TriangleAlert className="h-4 w-4 shrink-0" />
                  )}
                  {qualityIssues.length} 个分镜存在质量问题
                </div>
                <ul className="mt-2 space-y-1 text-xs text-amber-800/90 dark:text-amber-200/80">
                  {qualityIssues.slice(0, 4).map((issue) => (
                    <li key={issue.shot_id}>
                      <span className="font-medium">
                        {issue.chapter_no ? `第${issue.chapter_no}章 ` : ""}
                        镜 {issue.shot_no}
                      </span>
                      （{issue.duration_sec}秒）：{issue.warnings[0]}
                    </li>
                  ))}
                  {qualityIssues.length > 4 && (
                    <li className="opacity-70">
                      还有 {qualityIssues.length - 4} 个分镜存在问题…
                    </li>
                  )}
                </ul>
              </div>
              <Button
                variant="secondary"
                busy={qualityFixMutation.isPending || fixJobRunning}
                title="在5-15秒范围内自动修复时长与时间轴，超长对白/旁白自动拆分，不改动剧情内容"
                onClick={() => qualityFixMutation.mutate()}
              >
                <Wrench className="h-4 w-4" />
                {fixJobRunning ? "修复中…" : "一键修复"}
              </Button>
            </div>
          </Card>
        )}

        <Card className="mb-5 overflow-hidden">
          <div className="grid gap-4 p-4 lg:grid-cols-[minmax(280px,1fr)_auto] lg:items-end">
            <div className="flex flex-wrap items-end gap-3">
              <div>
                <Label htmlFor="shot-batch-scope">批量范围</Label>
                <Select
                  id="shot-batch-scope"
                  value={scope}
                  className="w-40"
                  onChange={(event) =>
                    setScope(event.target.value as "all" | "scene")
                  }
                >
                  <option value="all">全部分镜</option>
                  <option value="scene">指定场次</option>
                </Select>
              </div>
              {scope === "scene" && !selected.size ? (
                <div>
                  <Label htmlFor="shot-batch-scene">场次编号</Label>
                  <Input
                    id="shot-batch-scene"
                    type="number"
                    min={1}
                    className="w-32"
                    value={sceneNo}
                    onChange={(event) => setSceneNo(event.target.value)}
                  />
                </div>
              ) : null}
            </div>
            <div className="flex flex-wrap items-center justify-start gap-2 lg:justify-end">
              <Button size="sm" onClick={openNew}>
                <Plus className="h-4 w-4" />
                手工新增
              </Button>
              <Button
                size="sm"
                variant="secondary"
                busy={continuityFixMutation.isPending}
                disabled={batchDisabled}
                title="把相邻分镜的起止状态与旁白交给文字模型逐对审校并自动修正源字段；生成视频时会按最新源字段自动重写视频提示词"
                onClick={handleContinuityCheck}
              >
                <Link2 className="h-4 w-4" />
                剧情连贯审校
              </Button>
              <Button
                size="sm"
                variant="secondary"
                busy={directorPlanBatchMutation.isPending}
                disabled={batchDisabled}
                title="按分镜事实与相邻镜关系生成导演设计（叙事意图 / 构图 / 运镜动机 / 微表演 / 唯一时间轴 / 对白绑定）；完成后视频提示词切换为新结构"
                onClick={() => directorPlanBatchMutation.mutate()}
              >
                <WandSparkles className="h-4 w-4" />
                {selected.size
                  ? `生成所选导演设计（${selected.size}）`
                  : scope === "scene"
                    ? "生成当前场次导演设计"
                    : "生成全部导演设计"}
              </Button>
              <Button
                size="sm"
                variant="secondary"
                busy={promptBatchMutation.isPending}
                disabled={batchDisabled}
                title="对当前视频提示词做自然语言优化：保留手工编辑内容与素材引用，去除机械化表述；没有提示词的分镜会先从源字段生成"
                onClick={handlePromptBatch}
              >
                <RefreshCw className="h-4 w-4" />
                {selected.size
                  ? `优化所选视频提示词（${selected.size}）`
                  : scope === "scene"
                    ? "优化当前场次视频提示词"
                    : "优化全部视频提示词"}
              </Button>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => setContinuityOpen(true)}
              >
                <Clapperboard className="h-4 w-4" />
                连贯性检查
              </Button>
              {selected.size >= 2 ? (
                <Button
                  size="sm"
                  busy={mergeMutation.isPending}
                  onClick={() => {
                    if (
                      window.confirm(
                        `确认合并所选 ${selected.size} 个分镜吗？请确保它们在叙事上连续。`,
                      )
                    ) {
                      mergeMutation.mutate();
                    }
                  }}
                >
                  <Merge className="h-4 w-4" />
                  合并所选
                </Button>
              ) : null}
              {shots.length ? (
                <label className="flex items-center gap-2 px-2 text-xs font-semibold text-muted">
                  <input
                    type="checkbox"
                    className="accent-vermilion"
                    checked={shots.every((shot) => selected.has(shot.id))}
                    onChange={(event) =>
                      setSelected(
                        event.target.checked
                          ? new Set(shots.map((shot) => shot.id))
                          : new Set(),
                      )
                    }
                  />
                  全选
                </label>
              ) : null}
            </div>
          </div>

          <div className="flex flex-col gap-4 border-t border-line bg-paper/40 p-4 xl:flex-row xl:items-center xl:justify-between dark:bg-white/[0.03]">
            {/* ai-workbench 生产进度计数：③ SlidingNumber，零冗余装饰 */}
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <div className="rounded-xl border border-black/[0.06] bg-paper/90 px-3 py-2 dark:border-white/[0.08] dark:bg-[#11141B]">
                <p className="text-[11px] text-muted">分镜总数</p>
                <div className="mt-0.5 font-mono text-base font-semibold text-ink">
                  <SlidingNumber value={shots.length} />
                </div>
              </div>
              <div className="rounded-xl border border-black/[0.06] bg-paper/90 px-3 py-2 dark:border-white/[0.08] dark:bg-[#11141B]">
                <p className="text-[11px] text-muted">已补提示词</p>
                <div className="mt-0.5 font-mono text-base font-semibold text-ink">
                  <SlidingNumber
                    value={
                      shots.filter(
                        (shot) =>
                          hasExecutablePrompt(shot, "image") &&
                          hasExecutablePrompt(shot, "video"),
                      ).length
                    }
                  />
                </div>
              </div>
              <div className="rounded-xl border border-black/[0.06] bg-paper/90 px-3 py-2 dark:border-white/[0.08] dark:bg-[#11141B]">
                <p className="text-[11px] text-muted">已完成关键帧</p>
                <div className="mt-0.5 font-mono text-base font-semibold text-vermilion">
                  <SlidingNumber
                    value={
                      shots.filter(
                        (shot) => shot.current_keyframe?.status === "completed",
                      ).length
                    }
                  />
                </div>
              </div>
              <div className="rounded-xl border border-black/[0.06] bg-paper/90 px-3 py-2 dark:border-white/[0.08] dark:bg-[#11141B]">
                <p className="text-[11px] text-muted">已完成视频</p>
                <div className="mt-0.5 font-mono text-base font-semibold text-emerald-600 dark:text-emerald-400">
                  <SlidingNumber
                    value={
                      shots.filter(
                        (shot) => shot.current_video?.status === "completed",
                      ).length
                    }
                  />
                </div>
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              <Button
                busy={
                  mediaBatchMutation.isPending &&
                  mediaBatchMutation.variables === "keyframe"
                }
                disabled={batchDisabled}
                onClick={() => mediaBatchMutation.mutate("keyframe")}
              >
                <Images className="h-4 w-4" />
                {selected.size
                  ? `生成所选关键帧（${selected.size}）`
                  : scope === "scene"
                    ? "生成当前场次关键帧"
                    : "生成全部关键帧"}
              </Button>
              <Button
                variant="primary"
                busy={
                  mediaBatchMutation.isPending &&
                  mediaBatchMutation.variables === "video"
                }
                disabled={batchDisabled}
                onClick={() => mediaBatchMutation.mutate("video")}
              >
                <Film className="h-4 w-4" />
                {selected.size
                  ? `生成所选视频（${selected.size}）`
                  : scope === "scene"
                    ? "生成当前场次视频"
                    : "生成全部视频"}
              </Button>
            </div>
          </div>
        </Card>

        {query.isLoading ? <LoadingState label="正在读取分镜…" /> : null}
        {query.error ? (
          <ErrorState
            message={formatError(query.error)}
            onRetry={() => void query.refetch()}
          />
        ) : null}
        {!query.isLoading && !query.error && !shots.length ? (
          <EmptyState
            title="还没有分镜"
            description="先生成剧本并提取场景素材，然后启动分镜提取；也可以手工建立第一镜。"
            action={
              <div className="flex flex-wrap justify-center gap-2">
                <Button
                  variant="primary"
                  busy={taskMutation.isPending}
                  onClick={() => taskMutation.mutate({ action: "extract" })}
                >
                  提取全部分镜
                </Button>
                <Button onClick={openNew}>手工新增</Button>
              </div>
            }
          />
        ) : null}

        <div className="space-y-0">
          {shots.map((shot, index) => {
            const connectsToPrevious =
              shots[index].transition_from_prev === "continuous";
            const cardSpacing =
              index === 0 ? "" : connectsToPrevious ? "" : "mt-4";
            const cardShape = connectsToPrevious ? "rounded-none border-t-0" : "";
            const characterIds = idList(shot.character_ids_json);
            const propIds = idList(shot.prop_ids_json);
            const referenceBindings = parseJson<ReferenceBinding[]>(
              shot.reference_bindings_json,
              [],
            );
            const boundAssets = [
              ...(shot.scene_asset_id
                ? [
                    {
                      role: "scene_layout" as const,
                      assetId: shot.scene_asset_id,
                    },
                  ]
                : []),
              ...characterIds.map((assetId) => ({
                role: "character_identity" as const,
                assetId,
              })),
              ...propIds.map((assetId) => ({
                role: "prop_identity" as const,
                assetId,
              })),
            ]
              .filter(
                (item, itemIndex, items) =>
                  items.findIndex(
                    (candidate) =>
                      candidate.role === item.role &&
                      candidate.assetId === item.assetId,
                  ) === itemIndex,
              )
              .map(({ role, assetId }) => {
                const asset = assetMap.get(assetId);
                const typeLabel =
                  role === "scene_layout"
                    ? "场景"
                    : role === "character_identity"
                      ? "角色"
                      : "物品";
                return {
                  asset,
                  assetId,
                  assetName:
                    asset?.name || `未知${typeLabel} ${assetId.slice(0, 6)}`,
                  binding: referenceBindings.find(
                    (binding) =>
                      binding.role === role && binding.asset_id === assetId,
                  ),
                  role,
                  typeLabel,
                };
              });
            const dialogue = jsonList<DialogueLine>(shot.dialogue_json);
            const positions = jsonList<ShotPosition>(shot.positions_json)
              .map(formatPosition)
              .filter(Boolean);
            const expressions = jsonList<ShotExpression>(shot.expressions_json)
              .map(formatExpression)
              .filter(Boolean);
            const scene = shot.scene_asset_id
              ? assetMap.get(shot.scene_asset_id)
              : undefined;
            const stale =
              shot.is_stale ||
              (shot.source_type === "novel" &&
                shot.source_signature &&
                shot.source_signature !== activeChapter?.source_signature);

            return (
              <Card
                key={shot.id}
                className={`overflow-hidden ${cardSpacing} ${cardShape}`}
                draggable={!reorderMutation.isPending}
                onDragStart={() => {
                  if (!reorderMutation.isPending) setDraggedId(shot.id);
                }}
                onDragEnd={() => setDraggedId("")}
                onDragOver={(event) => event.preventDefault()}
                onDrop={() => reorder(draggedId, shot.id)}
              >
                <div className="grid md:grid-cols-[64px_minmax(0,1fr)]">
                  <div className="flex items-center gap-3 border-b border-line bg-[#121621] px-4 py-3 text-white md:flex-col md:border-b-0 md:border-r md:px-2 md:py-5">
                    <GripVertical className="h-5 w-5 cursor-grab text-white/35" />
                    <span className="text-xl font-semibold">
                      {String(shot.shot_no).padStart(2, "0")}
                    </span>
                    <input
                      type="checkbox"
                      className="accent-vermilion"
                      checked={selected.has(shot.id)}
                      aria-label={`选择分镜 ${shot.shot_no}`}
                      onChange={(event) =>
                        setSelected((current) => {
                          const next = new Set(current);
                          if (event.target.checked) next.add(shot.id);
                          else next.delete(shot.id);
                          return next;
                        })
                      }
                    />
                  </div>
                  <div>
                    <div className="flex flex-col justify-between gap-4 border-b border-line px-5 py-4 xl:flex-row xl:items-start">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <h2 className="font-bold">
                            {scene?.name || shot.scene_name || "未绑定场景"}
                          </h2>
                          <StatusBadge status={shot.status} />
                          <Badge>
                            {shot.duration_sec}s · {shot.shot_type || "未定景别"}
                          </Badge>
                          <Badge>
                            {transitionLabels[shot.transition_from_prev] ??
                              "场景切换"}
                          </Badge>
                          {stale ? (
                            <Badge className="border-sky-200 dark:border-sky-500/25 bg-sky-50 dark:bg-sky-500/10 text-sky-800 dark:text-sky-300">
                              来源已变化
                            </Badge>
                          ) : null}
                        </div>
                        <p className="mt-2 text-sm font-semibold leading-6 text-ink">
                          {shot.action || shot.frame_description || "尚未填写镜头动作"}
                        </p>
                        {boundAssets.length ? (
                          <div
                            className="mt-2 flex flex-wrap gap-1.5"
                            role="group"
                            aria-label={`分镜 ${shot.shot_no} 素材标签`}
                          >
                            {boundAssets.map(
                              ({ assetId, assetName, role, typeLabel }) => (
                                <Badge key={`${role}-${assetId}`}>
                                  {typeLabel} · {assetName}
                                </Badge>
                              ),
                            )}
                          </div>
                        ) : null}
                      </div>
                      <div className="flex shrink-0 flex-wrap gap-1">
                        <Button
                          size="icon"
                          variant="ghost"
                          aria-label="上移分镜"
                          disabled={index === 0 || reorderMutation.isPending}
                          onClick={() => move(index, -1)}
                        >
                          <ChevronUp className="h-4 w-4" />
                        </Button>
                        <Button
                          size="icon"
                          variant="ghost"
                          aria-label="下移分镜"
                          disabled={
                            index === shots.length - 1 || reorderMutation.isPending
                          }
                          onClick={() => move(index, 1)}
                        >
                          <ChevronDown className="h-4 w-4" />
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => openEdit(shot)}
                        >
                          <Pencil className="h-4 w-4" />
                          编辑
                        </Button>
                      </div>
                    </div>

                    <section
                      className="border-b border-line bg-canvas/70 px-5 py-4"
                      aria-label={`分镜 ${shot.shot_no} 已绑定素材`}
                    >
                      <div className="mb-3 flex items-center justify-between gap-3">
                        <p className="text-[10px] font-bold uppercase tracking-[0.14em] text-muted">
                          已绑定素材
                        </p>
                        <span className="text-[11px] text-muted">
                          {boundAssets.length} 项
                        </span>
                      </div>
                      {boundAssets.length ? (
                        <div className="flex gap-3 overflow-x-auto pb-1">
                          {boundAssets.map(
                            ({
                              asset,
                              assetId,
                              assetName,
                              binding,
                              role,
                              typeLabel,
                            }) => {
                            const currentImage = asset?.current_image;
                            const imageUrl =
                              binding &&
                              currentImage &&
                              currentImage.id === binding.asset_image_id &&
                              currentImage.status === "completed"
                                ? mediaUrl(currentImage)
                                : "";
                            const previewAlt = `${assetName}${typeLabel}参考图`;
                            const unavailableLabel = binding?.asset_image_id
                              ? "绑定图不可用"
                              : "尚无绑定图";

                            return (
                              <div
                                key={`${role}-${assetId}`}
                                className="w-28 shrink-0"
                              >
                                <div className="aspect-[4/3] overflow-hidden rounded-xl border border-line bg-[#0b0b0d]">
                                  {imageUrl ? (
                                    <ImagePreview
                                      src={imageUrl}
                                      alt={previewAlt}
                                      buttonClassName="h-full"
                                      imageClassName="h-full w-full object-cover"
                                      loading="lazy"
                                    />
                                  ) : (
                                    <div
                                      className="flex h-full flex-col items-center justify-center gap-1 px-2 text-center text-white/55"
                                      title={unavailableLabel}
                                    >
                                      <ImageOff className="h-5 w-5" />
                                      <span className="text-[10px]">
                                        {unavailableLabel}
                                      </span>
                                    </div>
                                  )}
                                </div>
                                <p className="mt-2 truncate text-xs font-semibold text-ink" title={assetName}>
                                  {assetName}
                                </p>
                                <p className="mt-0.5 text-[10px] text-muted">
                                  {typeLabel}
                                </p>
                              </div>
                            );
                            },
                          )}
                        </div>
                      ) : (
                        <p className="text-xs text-muted">
                          当前分镜尚未绑定场景、角色或物品素材。
                        </p>
                      )}
                    </section>

                    <div className="grid gap-4 px-5 py-5">
                      <div className="space-y-3">
                        <div>
                          <p className="text-[10px] font-bold uppercase tracking-[0.14em] text-muted">
                            镜头执行
                          </p>
                          <p className="mt-2 text-xs leading-5 text-muted">
                            {shot.camera_angle || "未定角度"} ·{" "}
                            {shot.camera_move || "未定运镜"}
                          </p>
                        </div>
                        {positions.length ? (
                          <div>
                            <p className="text-[10px] font-bold uppercase tracking-[0.14em] text-muted">
                              站位 / 视线
                            </p>
                            <p className="mt-2 whitespace-pre-wrap text-xs leading-5 text-muted">
                              {positions.join("\n")}
                            </p>
                          </div>
                        ) : null}
                        {expressions.length ? (
                          <div>
                            <p className="text-[10px] font-bold uppercase tracking-[0.14em] text-muted">
                              人物表情
                            </p>
                            <p className="mt-2 whitespace-pre-wrap text-xs leading-5 text-muted">
                              {expressions.join("\n")}
                            </p>
                          </div>
                        ) : null}
                        <div>
                          <p className="text-[10px] font-bold uppercase tracking-[0.14em] text-muted">
                            对白 / 旁白
                          </p>
                          <p className="mt-2 line-clamp-4 whitespace-pre-wrap text-xs leading-5 text-muted">
                            {dialogue
                              .map(formatDialogue)
                              .filter(Boolean)
                              .join("\n") ||
                              shot.narration ||
                              "本镜无对白"}
                          </p>
                        </div>
                        <div>
                          <div className="flex items-center justify-between gap-3">
                            <p className="text-[10px] font-bold uppercase tracking-[0.14em] text-muted">
                              导演设计
                            </p>
                            <Button
                              size="sm"
                              variant="ghost"
                              busy={
                                directorPlanMutation.isPending &&
                                directorPlanMutation.variables === shot.id
                              }
                              title="按分镜事实与相邻镜关系生成导演设计（叙事意图 / 构图 / 运镜动机 / 微表演 / 唯一时间轴 / 对白绑定）"
                              onClick={() =>
                                directorPlanMutation.mutate(shot.id)
                              }
                            >
                              <WandSparkles className="h-4 w-4" />
                              {hasDirectorPlan(shot.director_plan)
                                ? "重新生成导演设计"
                                : "生成导演设计"}
                            </Button>
                          </div>
                          {hasDirectorPlan(shot.director_plan) ? (
                            <div className="mt-2 space-y-1 text-xs leading-5 text-muted">
                              {directorPlanSummary(shot.director_plan!).map(
                                (line, lineIndex) => (
                                  <p key={lineIndex} className="break-words">
                                    {line}
                                  </p>
                                ),
                              )}
                            </div>
                          ) : (
                            <p className="mt-2 text-xs text-muted">
                              尚未生成导演设计，视频提示词使用旧模板渲染；生成后将切换为
                              「叙事意图 + 镜头构图 + 人物表演 + 唯一时间轴」的新结构。
                            </p>
                          )}
                          {shot.consistency_issues?.length ? (
                            <ul className="mt-2 space-y-1">
                              {shot.consistency_issues.map((issue, issueIndex) => {
                                const recommendedMove =
                                  issue.details?.recommended_camera_move;
                                const adoptable =
                                  typeof recommendedMove === "string" &&
                                  recommendedMove.length > 0;
                                return (
                                  <li
                                    key={`${issue.code}-${issueIndex}`}
                                    className={`flex items-start gap-1 text-xs leading-5 ${
                                      issue.severity === "blocking"
                                        ? "text-red-700"
                                        : issue.severity === "suggestion"
                                          ? "text-sky-700"
                                          : "text-amber-700"
                                    }`}
                                  >
                                    {issue.severity === "suggestion" ? (
                                      <Lightbulb className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                                    ) : (
                                      <TriangleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                                    )}
                                    <span className="min-w-0">
                                      {issue.severity === "blocking"
                                        ? "阻断："
                                        : ""}
                                      {issue.message}
                                    </span>
                                    {adoptable ? (
                                      <Button
                                        size="sm"
                                        variant="ghost"
                                        className="ml-auto shrink-0 px-1.5 py-0 text-xs"
                                        busy={
                                          applyCameraSuggestionMutation.isPending &&
                                          applyCameraSuggestionMutation.variables
                                            ?.shot.id === shot.id
                                        }
                                        title={`采纳建议，把运镜改为「${String(recommendedMove)}」`}
                                        onClick={() =>
                                          applyCameraSuggestionMutation.mutate({
                                            shot,
                                            cameraMove: String(recommendedMove),
                                          })
                                        }
                                      >
                                        采纳
                                      </Button>
                                    ) : null}
                                  </li>
                                );
                              })}
                            </ul>
                          ) : null}
                        </div>
                      </div>
                    </div>
                    {stale ? (
                      <div className="px-5 pb-4">
                        <StaleNotice
                          compact
                          reason="该分镜来源已变化。旧文本和媒体不会删除，请核对或按场重生成。"
                        />
                      </div>
                    ) : null}

                    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line bg-paper/35 px-5 py-3 dark:bg-white/[0.04]">
                      <div className="flex flex-wrap gap-1">
                        <Button
                          variant="ghost"
                          size="sm"
                          busy={
                            structureMutation.isPending &&
                            structureMutation.variables?.action === "split" &&
                            structureMutation.variables.id === shot.id
                          }
                          onClick={() =>
                            structureMutation.mutate({
                              action: "split",
                              id: shot.id,
                            })
                          }
                        >
                          <Scissors className="h-4 w-4" />
                          拆分
                        </Button>
                        <Button
                          variant="ghost"
                          size="sm"
                          busy={
                            structureMutation.isPending &&
                            structureMutation.variables?.action === "copy" &&
                            structureMutation.variables.id === shot.id
                          }
                          onClick={() =>
                            structureMutation.mutate({
                              action: "copy",
                              id: shot.id,
                            })
                          }
                        >
                          <Copy className="h-4 w-4" />
                          复制
                        </Button>
                        {shot.scene_no ? (
                          <Button
                            variant="ghost"
                            size="sm"
                            busy={
                              taskMutation.isPending &&
                              taskMutation.variables?.action === "extractScene" &&
                              taskMutation.variables.shot?.id === shot.id
                            }
                            onClick={() =>
                              taskMutation.mutate({
                                action: "extractScene",
                                shot,
                              })
                            }
                          >
                            重生成本场
                          </Button>
                        ) : null}
                      </div>
                      <div className="flex gap-1">
                        <Button
                          variant="ghost"
                          size="sm"
                          className="text-[#c93c30] dark:text-red-400"
                          busy={
                            structureMutation.isPending &&
                            structureMutation.variables?.action === "delete" &&
                            structureMutation.variables.id === shot.id
                          }
                          onClick={() => {
                            if (
                              window.confirm(
                                `确认删除分镜 ${shot.shot_no} 及其媒体版本吗？`,
                              )
                            ) {
                              structureMutation.mutate({
                                action: "delete",
                                id: shot.id,
                              });
                            }
                          }}
                        >
                          <Trash2 className="h-4 w-4" />
                          删除
                        </Button>
                      </div>
                    </div>

                    <div className="grid gap-4 border-t border-line bg-canvas/70 p-4 2xl:grid-cols-2">
                      <ShotMediaCard
                        shot={shot}
                        kind="keyframe"
                        assetMap={assetMap}
                        selected={selected.has(shot.id)}
                        onToggle={(checked) =>
                          setSelected((current) => {
                            const next = new Set(current);
                            if (checked) next.add(shot.id);
                            else next.delete(shot.id);
                            return next;
                          })
                        }
                        embedded
                        anchorId={index === 0 ? "stage-keyframes" : undefined}
                      />
                      <ShotMediaCard
                        shot={shot}
                        kind="video"
                        assetMap={assetMap}
                        selected={selected.has(shot.id)}
                        onToggle={(checked) =>
                          setSelected((current) => {
                            const next = new Set(current);
                            if (checked) next.add(shot.id);
                            else next.delete(shot.id);
                            return next;
                          })
                        }
                        embedded
                        anchorId={index === 0 ? "stage-videos" : undefined}
                      />
                    </div>
                  </div>
                </div>
              </Card>
            );
          })}
        </div>

        <ShotEditModal
          editing={editing}
          onClose={() => setEditing(null)}
          form={form}
          setForm={setForm}
          assets={assets}
          jsonValid={jsonValid}
          setJsonSectionValidity={setJsonSectionValidity}
          saving={saveMutation.isPending}
          onSave={() => {
            if (!editing) return;
            saveMutation.mutate({
              mode: editing === "new" ? "new" : "edit",
              shotId: editing === "new" ? undefined : editing.id,
              chapterId: activeChapterId,
              body: form,
            });
          }}
        />

        <Modal
          open={continuityOpen}
          onClose={() => setContinuityOpen(false)}
          title="连贯性检查"
          description="连播预览整场视频，或用相邻镜头首末帧对比检查视觉衔接是否突兀。"
          wide
        >
          <ContinuityCheck shots={shots} />
        </Modal>
      </div>
      </ChapterRequired>
    </ProjectRequired>
  );
}
