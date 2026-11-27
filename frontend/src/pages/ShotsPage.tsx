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
import { JsonEditor } from "../components/json-editor";
import { ChapterRequired } from "../components/chapter-required";
import { ChapterSelector } from "../components/chapter-selector";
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
  Textarea,
} from "../components/ui";
import { useChapter } from "../hooks/use-chapter";
import { useProject } from "../hooks/use-project";
import { formatError, makeDownloadName, parseJson } from "../lib/utils";
import type {
  BatchResponse,
  DialogueLine,
  DirectorPlan,
  ReferenceBinding,
  Shot,
  ShotExpression,
  ShotPosition,
  ShotTransitionFromPrev,
} from "../types/api";

const transitionLabels: Record<ShotTransitionFromPrev, string> = {
  continuous: "连续承接",
  elliptical: "省略承接",
  same_scene_cut: "同场切镜",
  scene_change: "场景切换",
};

function blankShot(chapterId: string): Partial<Shot> {
  return {
    project_id: "",
    chapter_id: chapterId,
    shot_no: 1,
    shot_order: 1,
    source_type: "screenplay",
    source_ref: "",
    scene_asset_id: null,
    character_ids_json: [],
    prop_ids_json: [],
    positions_json: [],
    start_state: "",
    action: "",
    expressions_json: [],
    dialogue_json: [],
    narration: "",
    shot_type: "中景",
    camera_angle: "平视",
    camera_move: "固定",
    duration_sec: 0,
    end_state: "",
    next_hook: "",
    transition_from_prev: "scene_change",
    frame_description: "",
    image_prompt: "",
    video_prompt: "",
    negative_prompt: "",
    reference_bindings_json: [],
    status: "draft",
  };
}

function idList(value: string[] | string | undefined) {
  return parseJson<string[]>(value, []);
}

function jsonList<T extends Record<string, unknown>>(
  value: T[] | string | undefined,
) {
  return parseJson<T[]>(value, []);
}

function firstText(item: Record<string, unknown>, keys: string[]) {
  for (const key of keys) {
    const value = String(item[key] ?? "").trim();
    if (value) return value;
  }
  return "";
}

function formatDialogue(item: DialogueLine) {
  const speaker = firstText(item, ["speaker", "character", "name"]);
  const text = firstText(item, ["text", "content", "line"]);
  if (!text) return "";
  return speaker ? `${speaker}：${text}` : text;
}

function formatPosition(item: ShotPosition) {
  const character = firstText(item, [
    "character",
    "name",
    "speaker",
    "character_name",
  ]);
  const details = [
    firstText(item, ["position", "location", "side", "placement"]),
    firstText(item, ["facing", "direction"]),
    firstText(item, ["gaze", "look", "eye_line"]),
    firstText(item, ["action_direction"]),
  ].filter(Boolean);
  if (!details.length) return "";
  return character ? `${character}：${details.join(" · ")}` : details.join(" · ");
}

function formatExpression(item: ShotExpression) {
  const character = firstText(item, [
    "character",
    "name",
    "speaker",
    "character_name",
  ]);
  const expression = firstText(item, ["expression", "emotion", "mood"]);
  if (!expression) return "";
  return character ? `${character}：${expression}` : expression;
}

const compositionLabels: Record<string, string> = {
  centered: "人物居中",
  "left-weighted": "画面重心偏左",
  "right-weighted": "画面重心偏右",
  "environment-dominant": "环境占主导",
  "negative-space": "留白 / 负空间",
  "foreground-obstructed": "前景遮挡",
  "layered-depth": "前中后景递进",
};

function directorPlanSummary(plan: DirectorPlan): string[] {
  const lines = [
    `叙事意图：${plan.shotPurpose || ""}`,
    `视觉主次：${[plan.audienceFocus?.first, plan.audienceFocus?.second, plan.audienceFocus?.third].filter(Boolean).join(" → ") || "—"}`,
    `构图：${(compositionLabels[plan.composition] ?? plan.composition) || "—"}`,
  ];
  if (plan.cameraMotivation) lines.push(`运镜动机：${plan.cameraMotivation}`);
  const layers = [plan.foreground, plan.midground, plan.background].filter(
    Boolean,
  );
  if (layers.length) lines.push(`景深：${layers.join(" / ")}`);
  if (plan.performance) lines.push(`表演：${plan.performance}`);
  for (const item of plan.microPerformance ?? []) {
    if (!item?.action) continue;
    lines.push(
      `微动作：${item.trigger ? `${item.trigger}时 ` : ""}${item.action}`,
    );
  }
  if (plan.environmentMotion) lines.push(`环境动态：${plan.environmentMotion}`);
  if (plan.visualTone?.length) lines.push(`影像规则：${plan.visualTone.join("；")}`);
  const timeline = (plan.timeline ?? [])
    .map((segment) => `${segment.start}-${segment.end}秒 ${segment.action}`)
    .join("；");
  if (timeline) lines.push(`唯一时间轴：${timeline}`);
  const dialogue = (plan.dialogueBindings ?? [])
    .map(
      (item) =>
        `${item.startTime}-${item.endTime}秒 ${item.speaker}：“${item.text}”${
          item.requiresLipSync ? "" : "（闭口/外部发声）"
        }`,
    )
    .join("；");
  if (dialogue) lines.push(`对白绑定：${dialogue}`);
  return lines;
}

export function ShotsPage() {
  const queryClient = useQueryClient();
  const [searchParams] = useSearchParams();
  const stage = searchParams.get("stage");
  const { activeProject, activeProjectId } = useProject();
  const { activeChapterId, activeChapter } = useChapter();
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

  // 分镜列表重新加载（提取、编辑保存、章节或项目切换）后，
  // 此前的审校结论不再适用，重置会话级审校标记。
  useEffect(() => {
    continuityCheckedRef.current = false;
  }, [query.data]);

  // P0-3：?stage=keyframes|videos 做滚动消费（KeyframesPage/VideosPage 跳转入口）。
  // stage 仅触发一次滚动定位，不改路由表、不引入分区折叠状态。
  useEffect(() => {
    if (!shots.length || !["keyframes", "videos"].includes(stage || "")) return;
    document
      .getElementById(`stage-${stage}`)
      // scroll-mt 兜底 + scrollIntoView 双保险：sticky 顶栏（68px）下锚点不被遮挡。
      ?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [stage, shots.length]);

  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: queryKeys.shots(activeChapterId) });

  const showBatchFeedback = (
    result: BatchResponse,
    noun: "关键帧" | "视频",
  ) => {
    const failures = result.preflight_failures ?? [];
    if (failures.length) {
      const description = failures
        .map(({ target_id, error }) => {
          const shot = shots.find((item) => item.id === target_id);
          return `分镜 ${shot?.shot_no ?? target_id}：${error}`;
        })
        .join("；");
      toast.warning(
        `已入队 ${result.jobs.length} 个${noun}任务，跳过 ${failures.length} 项`,
        { description },
      );
      return;
    }
    toast.success(`已入队 ${result.jobs.length} 个${noun}任务`);
  };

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
        ids: batchIds,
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
  const qualityQuery = useQuery({
    queryKey: ["shot-quality", activeProjectId],
    queryFn: () => api.shots.qualityReport(activeProjectId),
    enabled: Boolean(activeChapterId) && shots.length > 0,
  });
  const qualityIssues = qualityQuery.data?.items ?? [];

  const qualityFixMutation = useMutation({
    mutationFn: async () => {
      // 入队前先刷新质量报告，避免用旧数量误导“本次修复几个”
      await qualityQuery.refetch();
      return api.shots.fixQuality(activeProjectId, {});
    },
    onSuccess: async (job) => {
      await queryClient.invalidateQueries({
        queryKey: ["shot-quality", activeProjectId],
      });
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success(`已入队 ${job.progress_total ?? qualityIssues.length} 个分镜的修复任务`, {
        description: "完成后会在5-15秒范围内调整时长，超长对白会自动拆成多个分镜",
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
    mutationFn: () =>
      editing === "new"
        ? api.shots.create(activeChapterId, form)
        : api.shots.update((editing as Shot).id, form),
    onSuccess: async () => {
      await invalidate();
      toast.success(editing === "new" ? "分镜已添加" : "分镜已保存");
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
    }) => api.shots.update(shot.id, { ...shot, camera_move: cameraMove }),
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
    if (!fromId || fromId === toId) return;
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
          eyebrow="Step 05 / Storyboard"
          title="分镜视频"
          description="提取时自动补齐 V2 关键帧与视频提示词，并在同一条流水线中完成关键帧和单镜视频生成。"
          actions={
            <>
              <ChapterSelector />
              <Button onClick={openNew}>
                <Plus className="h-4 w-4" />
                手工新增
              </Button>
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
                variant="secondary"
                busy={pipelineMutation.isPending}
                disabled={!shots.length}
                title="一键全链生成：自动补齐提示词与导演设计 → 素材图与关键帧（含自动视觉质检）→ 分镜视频；已有结果的镜自动跳过"
                onClick={() => pipelineMutation.mutate()}
              >
                <Rocket className="h-4 w-4" />
                一键全链生成
              </Button>
              <Button
                variant="secondary"
                busy={continuityFixMutation.isPending}
                disabled={!shots.length}
                title="把相邻分镜的起止状态与旁白交给文字模型逐对审校并自动修正源字段；生成视频时会按最新源字段自动重写视频提示词"
                onClick={handleContinuityCheck}
              >
                <Link2 className="h-4 w-4" />
                剧情连贯审校
              </Button>
              <Button
                variant="secondary"
                busy={directorPlanBatchMutation.isPending}
                disabled={!shots.length}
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
                variant="secondary"
                busy={promptBatchMutation.isPending}
                disabled={!shots.length}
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
                variant="secondary"
                onClick={() => setContinuityOpen(true)}
              >
                <Clapperboard className="h-4 w-4" />
                连贯性检查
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
                  <TriangleAlert className="h-4 w-4 shrink-0" />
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
                busy={qualityFixMutation.isPending}
                title="在5-15秒范围内修复时长与时间轴，超长对白自动拆分，不改动剧情内容"
                onClick={() => qualityFixMutation.mutate()}
              >
                <Wrench className="h-4 w-4" />
                一键修复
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

          <div className="flex flex-col gap-4 border-t border-line bg-paper/40 p-4 xl:flex-row xl:items-center xl:justify-between dark:bg-white/[0.04]">
            <div className="flex flex-wrap gap-2 text-xs text-muted">
              <Badge>{shots.length} 个分镜</Badge>
              <Badge>
                {
                  shots.filter(
                    (shot) =>
                      hasExecutablePrompt(shot, "image") &&
                      hasExecutablePrompt(shot, "video"),
                  ).length
                }{" "}
                个已自动补齐提示词
              </Badge>
              <Badge>
                {
                  shots.filter(
                    (shot) => shot.current_keyframe?.status === "completed",
                  ).length
                }{" "}
                个当前关键帧
              </Badge>
              <Badge>
                {
                  shots.filter(
                    (shot) => shot.current_video?.status === "completed",
                  ).length
                }{" "}
                个当前视频
              </Badge>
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
                draggable
                onDragStart={() => setDraggedId(shot.id)}
                onDragEnd={() => setDraggedId("")}
                onDragOver={(event) => event.preventDefault()}
                onDrop={() => reorder(draggedId, shot.id)}
              >
                <div className="grid md:grid-cols-[64px_minmax(0,1fr)]">
                  <div className="flex items-center gap-3 border-b border-line bg-[#111113] px-4 py-3 text-white md:flex-col md:border-b-0 md:border-r md:px-2 md:py-5">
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
                              {shot.director_plan
                                ? "重新生成导演设计"
                                : "生成导演设计"}
                            </Button>
                          </div>
                          {shot.director_plan ? (
                            <div className="mt-2 space-y-1 text-xs leading-5 text-muted">
                              {directorPlanSummary(shot.director_plan).map(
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
                                          applyCameraSuggestionMutation.isPending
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

        <Modal
          open={Boolean(editing)}
          onClose={() => setEditing(null)}
          title={editing === "new" ? "新增分镜" : `编辑分镜 ${form.shot_no}`}
          description="一个镜头只写一个主要动作；明确人物站位、视线、方向、起止状态与下一镜衔接。"
          wide
          footer={
            <>
              <Button onClick={() => setEditing(null)}>取消</Button>
              <Button
                variant="primary"
                busy={saveMutation.isPending}
                disabled={
                  !form.action?.trim() ||
                  !form.duration_sec ||
                  form.duration_sec < 5 ||
                  form.duration_sec > 15 ||
                  !jsonValid
                }
                onClick={() => saveMutation.mutate()}
              >
                保存分镜
              </Button>
            </>
          }
        >
          <div className="space-y-6">
            <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
              <div>
                <Label>分镜编号</Label>
                <Input
                  type="number"
                  min={1}
                  disabled={editing !== "new"}
                  value={form.shot_no || 1}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      shot_no: Number(event.target.value),
                    }))
                  }
                />
              </div>
              <div>
                <Label>场次编号</Label>
                <Input
                  type="number"
                  min={1}
                  value={form.scene_no || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      scene_no: event.target.value
                        ? Number(event.target.value)
                        : null,
                    }))
                  }
                />
              </div>
              <div>
                <Label>场景素材</Label>
                <Select
                  value={form.scene_asset_id || ""}
                  onChange={(event) => {
                    const nextId = event.target.value || null;
                    setForm((current) => ({
                      ...current,
                      scene_asset_id: nextId,
                    }));
                  }}
                >
                  <option value="">未绑定</option>
                  {assets
                    .filter((asset) => asset.asset_type === "scene")
                    .map((asset) => (
                      <option key={asset.id} value={asset.id}>
                        {asset.name}
                      </option>
                    ))}
                </Select>
              </div>
            </div>

            <div className="grid gap-5 lg:grid-cols-2">
              <div>
                <Label>出场角色</Label>
                <div className="grid max-h-40 gap-2 overflow-y-auto rounded-xl border border-line bg-paper p-3 sm:grid-cols-2">
                  {assets
                    .filter((asset) => asset.asset_type === "character")
                    .map((asset) => {
                      const ids = idList(form.character_ids_json);
                      return (
                        <label
                          key={asset.id}
                          className="flex items-center gap-2 text-sm"
                        >
                          <input
                            type="checkbox"
                            className="accent-vermilion"
                            checked={ids.includes(asset.id)}
                            onChange={(event) =>
                              setForm((current) => {
                                const currentIds = idList(
                                  current.character_ids_json,
                                );
                                return {
                                  ...current,
                                  character_ids_json: event.target.checked
                                    ? [...currentIds, asset.id]
                                    : currentIds.filter((id) => id !== asset.id),
                                };
                              })
                            }
                          />
                          {asset.name}
                        </label>
                      );
                    })}
                  {!assets.some((asset) => asset.asset_type === "character") ? (
                    <p className="text-xs text-muted">素材库中还没有角色。</p>
                  ) : null}
                </div>
              </div>
              <div>
                <Label>使用物品</Label>
                <div className="grid max-h-40 gap-2 overflow-y-auto rounded-xl border border-line bg-paper p-3 sm:grid-cols-2">
                  {assets
                    .filter((asset) => asset.asset_type === "prop")
                    .map((asset) => {
                      const ids = idList(form.prop_ids_json);
                      return (
                        <label
                          key={asset.id}
                          className="flex items-center gap-2 text-sm"
                        >
                          <input
                            type="checkbox"
                            className="accent-vermilion"
                            checked={ids.includes(asset.id)}
                            onChange={(event) =>
                              setForm((current) => {
                                const currentIds = idList(current.prop_ids_json);
                                return {
                                  ...current,
                                  prop_ids_json: event.target.checked
                                    ? [...currentIds, asset.id]
                                    : currentIds.filter((id) => id !== asset.id),
                                };
                              })
                            }
                          />
                          {asset.name}
                        </label>
                      );
                    })}
                  {!assets.some((asset) => asset.asset_type === "prop") ? (
                    <p className="text-xs text-muted">素材库中还没有剧情物品。</p>
                  ) : null}
                </div>
              </div>
            </div>

            <div className="grid gap-4 lg:grid-cols-2">
              <div>
                <Label>开场状态</Label>
                <Textarea
                  rows={3}
                  value={form.start_state || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      start_state: event.target.value,
                    }))
                  }
                />
              </div>
              <div>
                <Label>结束状态</Label>
                <Textarea
                  rows={3}
                  value={form.end_state || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      end_state: event.target.value,
                    }))
                  }
                />
              </div>
              <div className="lg:col-span-2">
                <Label>主要动作</Label>
                <Textarea
                  rows={4}
                  value={form.action || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      action: event.target.value,
                    }))
                  }
                />
              </div>
              <div className="lg:col-span-2">
                <Label>关键帧画面描述</Label>
                <Textarea
                  rows={4}
                  value={form.frame_description || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      frame_description: event.target.value,
                    }))
                  }
                />
              </div>
            </div>

            <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
              <div>
                <Label>景别</Label>
                <Input
                  value={form.shot_type || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      shot_type: event.target.value,
                    }))
                  }
                />
              </div>
              <div>
                <Label>镜头角度</Label>
                <Input
                  value={form.camera_angle || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      camera_angle: event.target.value,
                    }))
                  }
                />
              </div>
              <div>
                <Label>运镜</Label>
                <Input
                  value={form.camera_move || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      camera_move: event.target.value,
                    }))
                  }
                />
              </div>
              <div>
                <Label>时长（秒）</Label>
                <Input
                  type="number"
                  min={5}
                  max={15}
                  step={1}
                  value={form.duration_sec || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      duration_sec: Number(event.target.value),
                    }))
                  }
                />
              </div>
            </div>

            <div className="grid gap-4 sm:grid-cols-2">
              <div>
                <Label>与上一镜衔接</Label>
                <Select
                  value={form.transition_from_prev || "scene_change"}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      transition_from_prev: event.target
                        .value as ShotTransitionFromPrev,
                    }))
                  }
                >
                  <option value="continuous">连续承接（使用上一镜末帧）</option>
                  <option value="elliptical">省略承接</option>
                  <option value="same_scene_cut">同场切镜</option>
                  <option value="scene_change">场景切换</option>
                </Select>
                <p className="mt-2 text-xs leading-5 text-muted">
                  选“连续承接”时，前端列表会与上一镜紧贴，视频生成会引用上一镜最后一帧。
                </p>
              </div>
            </div>

            <div className="grid gap-4 lg:grid-cols-2">
              <JsonEditor
                label="人物站位"
                value={parseJson(form.positions_json, [])}
                onChange={(value) =>
                  setForm((current) => ({
                    ...current,
                    positions_json: value as Array<Record<string, unknown>>,
                  }))
                }
                onValidityChange={(valid) =>
                  setJsonSectionValidity("positions", valid)
                }
                rows={8}
              />
              <JsonEditor
                label="人物表情"
                value={parseJson(form.expressions_json, [])}
                onChange={(value) =>
                  setForm((current) => ({
                    ...current,
                    expressions_json: value as Array<Record<string, unknown>>,
                  }))
                }
                onValidityChange={(valid) =>
                  setJsonSectionValidity("expressions", valid)
                }
                rows={8}
              />
              <JsonEditor
                label="对白"
                value={parseJson(form.dialogue_json, [])}
                onChange={(value) =>
                  setForm((current) => ({
                    ...current,
                    dialogue_json: value as Array<Record<string, unknown>>,
                  }))
                }
                onValidityChange={(valid) =>
                  setJsonSectionValidity("dialogue", valid)
                }
                rows={8}
              />
              <div>
                <Label>旁白</Label>
                <Textarea
                  rows={10}
                  value={form.narration || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      narration: event.target.value,
                    }))
                  }
                />
              </div>
            </div>

            <div className="grid gap-4 lg:grid-cols-2">
              <div>
                <Label>下一镜连续性钩子</Label>
                <Textarea
                  rows={3}
                  value={form.next_hook || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      next_hook: event.target.value,
                    }))
                  }
                />
              </div>
              <div>
                <Label>来源位置</Label>
                <Textarea
                  rows={3}
                  value={form.source_ref || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      source_ref: event.target.value,
                    }))
                  }
                />
              </div>
            </div>

            <div className="grid gap-4">
              <div>
                <Label>负向提示词 / 禁止事项</Label>
                <Textarea
                  rows={4}
                  value={form.negative_prompt || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      negative_prompt: event.target.value,
                    }))
                  }
                />
              </div>
            </div>

            <JsonEditor
              label="明确参考图绑定"
              value={parseJson(form.reference_bindings_json, [])}
              onChange={(value) =>
                setForm((current) => ({
                  ...current,
                  reference_bindings_json: value as ReferenceBinding[],
                }))
              }
              onValidityChange={(valid) =>
                setJsonSectionValidity("references", valid)
              }
              rows={9}
            />
          </div>
        </Modal>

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
