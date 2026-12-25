import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Film, ImageOff, Plus, Trash2, WandSparkles } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import {
  api,
  mediaUrl,
  queryKeys,
  resolveMediaUrl,
} from "../api/client";
import {
  EmptyState,
  ErrorState,
  LoadingState,
  PageHeader,
  StatusBadge,
} from "../components/status";
import {
  Button,
  Card,
  Input,
  Label,
  Modal,
  Select,
  Tabs,
  Textarea,
} from "../components/ui";
import { ImagePreview } from "../components/image-preview";
import { AnimatedAccordion } from "../components/libraries/animate-ui/animated-accordion";
import {
  SafeBorderBeam,
  SafeThinkingOrb,
} from "../components/libraries/libraries-dev/safe-ai-visuals";
import { SlidingNumber } from "../components/libraries/motion-primitives/sliding-number";
import { GlassCard } from "../components/liquid-glass";
import { useGlobalBorderBeam } from "../hooks/use-shell-context";
import { useTheme } from "../hooks/use-theme";
import { notifyBatchResult } from "../lib/batch-toast";
import { formatError } from "../lib/utils";
import type {
  AssetType,
  BatchResponse,
  Project,
  Shot,
} from "../types/api";
import {
  assetLabels,
  assetTypes,
  FREE_ANIME_CADENCE_KEY,
  FREE_IMAGE_PROVIDER_KEY,
  FREE_PROJECT_ID_KEY,
  FREE_PROJECT_IDS_KEY,
  FREE_RESOLUTION_KEY,
  FREE_SCENE_DEFAULTED_SHOT_IDS_KEY,
  FREE_VIDEO_PROVIDER_KEY,
  freeProjectPayload,
  isSlotDurationValid,
  isTianyueVideoProvider,
  LEGACY_STORAGE_KEY_MAP,
  migrateFreeCreateStorageKeys,
  nextFreeProjectName,
  nextShotTransition,
  POLL_FAILURE_LIMIT,
  RUNNING,
  runFreeProjectBootstrap,
  safeStorageGet,
  safeStorageRemove,
  safeStorageSet,
} from "./custom-shots/storage";
import {
  applyFreeSceneDefault,
  customShotPayload,
  draftFromFreeShot,
  emptyFreeShotDraft,
  ensureFreeShotSlots,
  firstSceneAssetId,
  FREE_SHOT_SLOT_COUNT,
  type FreeShotSlotDraft,
  freeShotSlotPayload,
  hydrateFreeSlotDrafts,
  missingFreeShotNumbers,
  selectedAssetContext,
} from "./custom-shots/slot-helpers";

export {
  applyFreeSceneDefault,
  customShotPayload,
  draftFromFreeShot,
  emptyFreeShotDraft,
  ensureFreeShotSlots,
  firstSceneAssetId,
  FREE_PROJECT_ID_KEY,
  FREE_PROJECT_IDS_KEY,
  FREE_SCENE_DEFAULTED_SHOT_IDS_KEY,
  FREE_SHOT_SLOT_COUNT,
  type FreeShotSlotDraft,
  freeShotSlotPayload,
  hydrateFreeSlotDrafts,
  isSlotDurationValid,
  isTianyueVideoProvider,
  LEGACY_STORAGE_KEY_MAP,
  migrateFreeCreateStorageKeys,
  missingFreeShotNumbers,
  nextFreeProjectName,
  nextShotTransition,
  runFreeProjectBootstrap,
  selectedAssetContext,
};

export function CustomShotsPage() {
  return <CustomShotsInner />;
}

function CustomShotsInner() {
  const queryClient = useQueryClient();
  const { dark } = useTheme();
  const hasGlobalBorderBeam = useGlobalBorderBeam();
  const [projects, setProjects] = useState<Project[]>([]);
  const [manualProjectId, setManualProjectId] = useState("");
  const [manualChapterId, setManualChapterId] = useState("");
  const [workspaceError, setWorkspaceError] = useState("");
  // 分镜位初始化失败原因（初始化成功后自动清除）
  const [slotInitError, setSlotInitError] = useState("");
  // 自建轮询连续失败后的错误状态（可手动重试）
  const [pollError, setPollError] = useState("");
  const [newProjectOpen, setNewProjectOpen] = useState(false);
  const [newProjectName, setNewProjectName] = useState("");
  const [assetType, setAssetType] = useState<AssetType>("character");
  const [assetName, setAssetName] = useState("");
  const [assetPrompt, setAssetPrompt] = useState("");
  const [slotDrafts, setSlotDrafts] = useState<FreeShotSlotDraft[]>(() =>
    Array.from({ length: FREE_SHOT_SLOT_COUNT }, emptyFreeShotDraft),
  );
  const [savingSlotIndex, setSavingSlotIndex] = useState<number | null>(null);
  const [generatingAssetIds, setGeneratingAssetIds] = useState<Set<string>>(
    new Set(),
  );
  const [imageProviderId, setImageProviderId] = useState(() => {
    migrateFreeCreateStorageKeys();
    return safeStorageGet(FREE_IMAGE_PROVIDER_KEY) ?? "";
  });
  const [videoProviderId, setVideoProviderId] = useState(() => {
    migrateFreeCreateStorageKeys();
    return safeStorageGet(FREE_VIDEO_PROVIDER_KEY) ?? "";
  });
  const [resolution, setResolution] = useState<"720p" | "1080p" | "4k">(
    () => {
      migrateFreeCreateStorageKeys();
      const stored = safeStorageGet(FREE_RESOLUTION_KEY);
      return stored === "720p" || stored === "1080p" || stored === "4k"
        ? stored
        : "1080p";
    },
  );
  // 动画节奏化：成片抽帧到 12fps（一拍二手绘张数感）+ 轻微颗粒，降低视频 AI 味
  const [animeCadence, setAnimeCadence] = useState(() => {
    migrateFreeCreateStorageKeys();
    return safeStorageGet(FREE_ANIME_CADENCE_KEY) === "1";
  });
  const [composing, setComposing] = useState(false);
  const [composition, setComposition] = useState<{
    id?: string;
    status: string;
    file_path: string | null;
    error: string;
    job_id: string | null;
    updated_at?: string;
  } | null>(null);
  const dirtySlotIndicesRef = useRef<Set<number>>(new Set());
  const switchGenRef = useRef(0);
  const assetJobsRef = useRef<Set<string>>(new Set());
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const composePollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const assetPollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const freeProjects = projects;
  const suggestedProjectName = nextFreeProjectName(
    projects.map((project) => project.name),
  );

  useEffect(() => {
    let cancelled = false;
    // 迁移/初始化逻辑通过模块级单飞执行，
    // 并发挂载时复用同一次请求，避免重复创建自由制作项目。
    runFreeProjectBootstrap()
      .then(({ projects, projectId, chapterId }) => {
        if (cancelled) return;
        setProjects(projects);
        setManualProjectId(projectId);
        setManualChapterId(chapterId);
        safeStorageSet(FREE_PROJECT_ID_KEY, projectId);
      })
      .catch((error) => {
        if (cancelled) return;
        setWorkspaceError(
          error instanceof Error ? error.message : "创建自由制作项目失败",
        );
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const shotsQuery = useQuery({
    queryKey: queryKeys.shots(manualChapterId),
    queryFn: () => api.shots.list(manualChapterId),
    enabled: Boolean(manualChapterId),
  });
  const shots = shotsQuery.data ?? [];
  const manualShots = shots.filter((shot) => shot.source_ref === "manual");

  // 进入页面固定预置 8 个分镜位；空位只作为草稿，不填内容就不参与生成与合成。
  // P1-2 幂等：创建前重取一次，补齐缺失槽位；409（分镜编号已存在）视为已有，不报错；
  // 模块级单飞保证同章节并发挂载只执行一次，避免重复创建。
  useEffect(() => {
    if (!manualChapterId) return;
    let cancelled = false;
    setSlotInitError("");
    const run = ensureFreeShotSlots(manualChapterId, queryClient).then(() => {
      if (cancelled) return;
      return hydrateFreeSlotDrafts(
        manualChapterId,
        manualProjectId,
        setSlotDrafts,
        () => cancelled,
        dirtySlotIndicesRef.current,
      );
    });
    run.catch((error) => {
      // 不再静默吞错：明确提示初始化失败及原因，草稿保留，用户可重试
      if (cancelled) return;
      setSlotInitError(
        error instanceof Error ? error.message : "未知错误",
      );
    });
    return () => {
      cancelled = true;
    };
  }, [manualChapterId, manualProjectId, queryClient]);

  const assetsQuery = useQuery({
    queryKey: queryKeys.assets(manualProjectId),
    queryFn: () => api.assets.list(manualProjectId),
    enabled: Boolean(manualProjectId),
  });
  const assets = assetsQuery.data ?? [];
  const currentAssets = assets.filter(
    (asset) => asset.asset_type === assetType,
  );
  // 数据源收敛（不拆页结构）：Provider 列表走共享 providers 查询键，
  // 与其他页面同源，避免自由制作页自建 ["providers", kind] 私有键导致缓存分裂。
  const imageProvidersQuery = useQuery({
    queryKey: queryKeys.providers,
    queryFn: () => api.providers.list(),
  });
  const videoProvidersQuery = imageProvidersQuery;
  const imageProviders = (imageProvidersQuery.data ?? []).filter(
    (provider) => provider.enabled && provider.kind === "image",
  );
  const videoProviders = (videoProvidersQuery.data ?? []).filter(
    (provider) => provider.enabled && provider.kind === "video",
  );
  const manualProject = projects.find(
    (project) => project.id === manualProjectId,
  );
  const effectiveVideoProviderId =
    videoProviderId ||
    manualProject?.default_video_provider_id ||
    videoProviders.find((provider) => provider.is_default)?.id ||
    "";
  const effectiveVideoProvider = videoProviders.find(
    (provider) => provider.id === effectiveVideoProviderId,
  );
  const tianyueFixedVideo = isTianyueVideoProvider(effectiveVideoProvider);

  useEffect(() => {
    if (imageProviders.length === 0) return;
    if (
      imageProviderId &&
      !imageProviders.some((provider) => provider.id === imageProviderId)
    ) {
      setImageProviderId("");
      safeStorageRemove(FREE_IMAGE_PROVIDER_KEY);
    }
  }, [imageProviders, imageProviderId]);

  useEffect(() => {
    if (videoProviders.length === 0) return;
    if (
      videoProviderId &&
      !videoProviders.some((provider) => provider.id === videoProviderId)
    ) {
      setVideoProviderId("");
      safeStorageRemove(FREE_VIDEO_PROVIDER_KEY);
    }
  }, [videoProviders, videoProviderId]);

  const changeImageProvider = (value: string) => {
    setImageProviderId(value);
    safeStorageSet(FREE_IMAGE_PROVIDER_KEY, value);
  };

  const changeVideoProvider = (value: string) => {
    setVideoProviderId(value);
    safeStorageSet(FREE_VIDEO_PROVIDER_KEY, value);
  };

  const changeResolution = (value: "720p" | "1080p" | "4k") => {
    setResolution(value);
    safeStorageSet(FREE_RESOLUTION_KEY, value);
  };

  const changeAnimeCadence = (value: boolean) => {
    setAnimeCadence(value);
    safeStorageSet(FREE_ANIME_CADENCE_KEY, value ? "1" : "0");
  };

  const invalidateShots = async () => {
    await queryClient.invalidateQueries({
      queryKey: queryKeys.shots(manualChapterId),
    });
  };

  const invalidateAssets = async () => {
    await queryClient.invalidateQueries({
      queryKey: queryKeys.assets(manualProjectId),
    });
  };

  const manualChapterIdRef = useRef(manualChapterId);
  manualChapterIdRef.current = manualChapterId;

  const startCompositionPolling = (jobId: string, chapterId: string) => {
    if (composePollRef.current) clearInterval(composePollRef.current);
    let failures = 0;
    composePollRef.current = setInterval(async () => {
      if (manualChapterIdRef.current !== chapterId) {
        if (composePollRef.current) clearInterval(composePollRef.current);
        composePollRef.current = null;
        return;
      }
      try {
        const job = await api.jobs.get(jobId);
        if (manualChapterIdRef.current !== chapterId) return;
        failures = 0;
        setComposition((prev) =>
          prev ? { ...prev, status: job.status, job_id: jobId } : prev,
        );
        if (
          ["completed", "failed", "cancelled", "interrupted"].includes(
            job.status,
          )
        ) {
          if (composePollRef.current) clearInterval(composePollRef.current);
          composePollRef.current = null;
          const record = await api.composition.getChapterComposition(chapterId);
          if (record && manualChapterIdRef.current === chapterId) {
            setComposition(record);
          }
        }
      } catch (error) {
        failures += 1;
        console.warn(`合成任务状态轮询失败（${failures} 次）：`, error);
        if (failures < POLL_FAILURE_LIMIT) return;
        if (composePollRef.current) clearInterval(composePollRef.current);
        composePollRef.current = null;
        toast.warning(
          `合成任务状态连续 ${failures} 次获取失败，请在任务中心查看进度`,
        );
      }
    }, 3000);
  };

  useEffect(() => {
    return () => {
      if (pollRef.current) {
        clearInterval(pollRef.current);
        pollRef.current = null;
      }
      if (composePollRef.current) {
        clearInterval(composePollRef.current);
        composePollRef.current = null;
      }
      if (assetPollRef.current) {
        clearInterval(assetPollRef.current);
        assetPollRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (!manualChapterId) return;
    // 切换章节/项目后旧响应不得落地，否则会把上一章合成记录（含旧项目
    // file_path）显示到新章节，拼出错误媒体 URL。
    let cancelled = false;
    setComposition(null);
    api.composition
      .getChapterComposition(manualChapterId)
      .then((record) => {
        if (cancelled) return;
        setComposition(record);
        if (
          record?.job_id &&
          ["pending", "processing", "queued", "running"].includes(record.status)
        ) {
          startCompositionPolling(record.job_id, manualChapterId);
        }
      })
      .catch((error) => {
        if (cancelled) return;
        setComposition(null);
        // 查询失败要明确提示，避免用户误以为「无合成记录」。
        toast.warning(`合成记录读取失败：${formatError(error)}`);
      });
    return () => {
      cancelled = true;
    };
  }, [manualChapterId]);

  const stopTimers = () => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
    if (composePollRef.current) {
      clearInterval(composePollRef.current);
      composePollRef.current = null;
    }
    if (assetPollRef.current) {
      clearInterval(assetPollRef.current);
      assetPollRef.current = null;
    }
    assetJobsRef.current = new Set();
    setGeneratingAssetIds(new Set());
    setPollError("");
  };

  const resetWorkspaceState = () => {
    stopTimers();
    dirtySlotIndicesRef.current = new Set();
    setAssetName("");
    setAssetPrompt("");
    // 切换项目时清空工作区瞬时状态（复用素材库/分镜页的选中清空模式）：
    // 草稿已在切换前落库，此处只清表单与合成快照，不清 localStorage UI 偏好。
    setSlotDrafts(
      Array.from({ length: FREE_SHOT_SLOT_COUNT }, emptyFreeShotDraft),
    );
    setComposition(null);
  };

  const startPolling = () => {
    if (pollRef.current) return;
    const pollChapterId = manualChapterId;
    const pollProjectId = manualProjectId;
    // 连续失败计数：达到阈值后停止轮询并显示错误，允许用户手动重试
    let failures = 0;
    pollRef.current = setInterval(async () => {
      if (manualChapterIdRef.current !== pollChapterId) {
        if (pollRef.current) clearInterval(pollRef.current);
        pollRef.current = null;
        return;
      }
      let running = true;
      try {
        await Promise.all([invalidateShots(), invalidateAssets()]);
        // 新生成的版本在完成前还不是 current_*，不能用分镜状态判断；
        // 以任务列表为准，同时追踪 auto_prepare_references 触发的素材图任务。
        const jobs = await api.jobs.list({ project_id: pollProjectId });
        running = jobs.some(
          (job) =>
            [
              "generate_keyframe",
              "generate_video",
              "generate_asset_image",
            ].includes(job.job_type) && RUNNING.has(job.status),
        );
        failures = 0;
        setPollError("");
      } catch (error) {
        failures += 1;
        if (failures >= POLL_FAILURE_LIMIT) {
          // 连续失败达到阈值：停止轮询并显示错误状态，不再无限重试
          if (pollRef.current) {
            clearInterval(pollRef.current);
            pollRef.current = null;
          }
          setPollError(
            `已连续 ${failures} 次无法获取任务状态：${
              error instanceof Error ? error.message : "未知错误"
            }`,
          );
          return;
        }
        running = true;
      }
      if (!running && pollRef.current) {
        clearInterval(pollRef.current);
        pollRef.current = null;
        await Promise.all([invalidateShots(), invalidateAssets()]);
      }
    }, 3000);
  };

  const startAssetPolling = () => {
    if (assetPollRef.current) return;
    const pollProjectId = manualProjectId;
    const pollChapterId = manualChapterId;
    let failures = 0;
    assetPollRef.current = setInterval(async () => {
      if (manualChapterIdRef.current !== pollChapterId) {
        if (assetPollRef.current) clearInterval(assetPollRef.current);
        assetPollRef.current = null;
        return;
      }
      try {
        await invalidateAssets();
        const jobs = await api.jobs.list({
          project_id: pollProjectId,
          job_type: "generate_asset_image",
        });
        const pending = jobs.filter(
          (job) =>
            assetJobsRef.current.has(job.id) && RUNNING.has(job.status),
        );
        if (pending.length === 0) {
          if (assetPollRef.current) clearInterval(assetPollRef.current);
          assetPollRef.current = null;
          assetJobsRef.current = new Set();
          setGeneratingAssetIds(new Set());
          await invalidateAssets();
        }
        failures = 0;
      } catch (error) {
        // P2-2：轮询失败不再静默吞错；连续失败才停轮询并 toast，避免单次抖动打断生成。
        failures += 1;
        console.warn(`素材图任务轮询失败（${failures} 次）：`, error);
        if (failures < POLL_FAILURE_LIMIT) return;
        if (assetPollRef.current) clearInterval(assetPollRef.current);
        assetPollRef.current = null;
        assetJobsRef.current = new Set();
        setGeneratingAssetIds(new Set());
        toast.warning(`素材图任务状态连续 ${failures} 次获取失败，已停止轮询`);
      }
    }, 3000);
  };

  const switchProject = async (projectId: string) => {
    if (!projectId || projectId === manualProjectId) return;
    const gen = ++switchGenRef.current;
    // 切换前先保存已填写的分镜位草稿，避免未保存内容被 resetWorkspaceState 静默丢弃
    const hasFilledDrafts = slotDrafts.some(
      (draft) => draft.imagePrompt.trim() || draft.videoPrompt.trim(),
    );
    if (hasFilledDrafts) {
      const saved = await saveFilledDrafts();
      if (switchGenRef.current !== gen) return;
      if (saved.failedSlotNumbers.length > 0) {
        // 保存失败时明确告知将丢弃未保存草稿，由用户决定是否继续
        const discardConfirmed = window.confirm(
          "部分分镜草稿保存失败，切换项目将丢弃未保存的草稿。确定继续切换吗？",
        );
        if (!discardConfirmed) return;
      }
    }
    try {
      const chapters = await api.chapters.list(projectId);
      if (switchGenRef.current !== gen) return;
      let chapter = chapters[0] ?? null;
      if (!chapter) {
        chapter = await api.chapters.create(projectId, { title: "第1章" });
      }
      if (switchGenRef.current !== gen) return;
      resetWorkspaceState();
      setManualProjectId(projectId);
      setManualChapterId(chapter.id);
      safeStorageSet(FREE_PROJECT_ID_KEY, projectId);
    } catch (error) {
      if (switchGenRef.current !== gen) return;
      toast.error(
        `切换自由制作项目失败：${error instanceof Error ? error.message : "未知错误"}`,
      );
    }
  };

  const createProjectMutation = useMutation({
    mutationFn: async () => {
      const name =
        newProjectName.trim() ||
        nextFreeProjectName(projects.map((project) => project.name));
      const project = await api.projects.create(freeProjectPayload(name));
      const chapter = await api.chapters.create(project.id, {
        title: "第1章",
      });
      return { project, chapter };
    },
    onSuccess: ({ project, chapter }) => {
      setProjects((current) =>
        current.some((item) => item.id === project.id)
          ? current
          : [...current, project],
      );
      resetWorkspaceState();
      setManualProjectId(project.id);
      setManualChapterId(chapter.id);
      safeStorageSet(FREE_PROJECT_ID_KEY, project.id);
      setNewProjectOpen(false);
      setNewProjectName("");
      toast.success("新的自由制作项目已创建");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const deleteProjectMutation = useMutation({
    mutationFn: () => api.projects.remove(manualProjectId),
    onSuccess: () => {
      // FREE_PROJECT_IDS 仅作兼容读取，不再双轨维护；删除后清理当前活跃键即可。
      safeStorageRemove(FREE_PROJECT_ID_KEY);
      toast.success("自由制作项目已删除");
      window.location.reload();
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const createAssetMutation = useMutation({
    mutationFn: () =>
      api.assets.create(manualProjectId, {
        asset_type: assetType,
        name: assetName.trim(),
        prompt: assetPrompt.trim(),
        profile_json: {},
        status: "ready",
      }),
    onSuccess: async (asset) => {
      await invalidateAssets();
      setAssetName("");
      setAssetPrompt("");
      toast.success(`${assetLabels[assetType]}「${asset.name}」已添加`);
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const generateAssetImageMutation = useMutation({
    mutationFn: (assetId: string) =>
      api.assets.images.generate(assetId, {
        provider_id: imageProviderId || undefined,
      }),
    onSuccess: (job, assetId) => {
      setGeneratingAssetIds((current) => new Set(current).add(assetId));
      assetJobsRef.current.add(job.id);
      toast.success("素材图生成已入队");
      startAssetPolling();
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const assetBatchMutation = useMutation({
    mutationFn: () =>
      api.assets.images.batch(manualProjectId, {
        only_missing: true,
        provider_id: imageProviderId || undefined,
      }),
    onSuccess: async (result) => {
      for (const job of result.jobs) {
        assetJobsRef.current.add(job.id);
      }
      setGeneratingAssetIds((current) => {
        const next = new Set(current);
        for (const asset of assets) {
          if (asset.current_image?.status !== "completed") next.add(asset.id);
        }
        return next;
      });
      await invalidateAssets();
      startAssetPolling();
      notifyBatchResult(result, "素材图", {
        emptyMessage: "所有素材都已生成参考图",
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const removeAssetMutation = useMutation({
    mutationFn: (id: string) => api.assets.remove(id),
    onSuccess: async (_data, id) => {
      await invalidateAssets();
      setSlotDrafts((current) =>
        current.map((draft) => ({
          ...draft,
          sceneAssetId: draft.sceneAssetId === id ? "" : draft.sceneAssetId,
          characterIds: draft.characterIds.filter((item) => item !== id),
          propIds: draft.propIds.filter((item) => item !== id),
        })),
      );
      toast.success("素材已删除");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const updateSlotDraft = (
    index: number,
    patch: Partial<FreeShotSlotDraft>,
  ) => {
    dirtySlotIndicesRef.current.add(index);
    setSlotDrafts((current) =>
      current.map((draft, itemIndex) =>
        itemIndex === index ? { ...draft, ...patch } : draft,
      ),
    );
  };

  const slotShot = (index: number) =>
    manualShots.find((shot) => shot.shot_no === index + 1);

  const buildSlotDiffPayload = (
    index: number,
    shot: Shot,
  ): Partial<Shot> | null => {
    const draft = slotDrafts[index];
    if (!draft) return null;
    const serverDraft = draftFromFreeShot(shot, assets);
    const effectiveDuration = tianyueFixedVideo ? 15 : draft.duration;
    const expectedTransition = index === 0 ? "scene_change" : "continuous";
    const sameList = (left: string[], right: string[]) =>
      left.length === right.length &&
      left.every((item, idx) => item === right[idx]);

    const imageRelatedChanged =
      draft.sceneAssetId !== serverDraft.sceneAssetId ||
      !sameList(draft.characterIds, serverDraft.characterIds) ||
      !sameList(draft.propIds, serverDraft.propIds) ||
      effectiveDuration !== serverDraft.duration ||
      draft.imagePrompt.trim() !== serverDraft.imagePrompt.trim() ||
      (shot.transition_from_prev || "scene_change") !== expectedTransition;
    const videoPromptChanged =
      draft.videoPrompt.trim() !== serverDraft.videoPrompt.trim();

    if (!imageRelatedChanged && !videoPromptChanged) {
      return null;
    }
    // 仅修改视频提示词时只提交 video_prompt_override，避免误失效已生成的关键帧。
    if (!imageRelatedChanged && videoPromptChanged) {
      return { video_prompt_override: draft.videoPrompt.trim() };
    }
    const payload = customShotPayload({
      sceneAssetId: draft.sceneAssetId,
      characterIds: draft.characterIds,
      propIds: draft.propIds,
      duration: effectiveDuration,
      imagePrompt: draft.imagePrompt,
      videoPrompt: draft.videoPrompt,
      // 素材设定通过参考图传给模型，不拼进用户填写的提示词，避免干扰视频提示词。
      assetContext: "",
      transitionFromPrev: expectedTransition,
    });
    return { ...payload, scene_asset_id: draft.sceneAssetId || null };
  };

  const saveSlot = async (index: number): Promise<boolean> => {
    const shot = slotShot(index);
    // 无对应分镜位记录（初始化失败等）时视为保存失败，无法持久化
    if (!shot) return false;
    const payload = buildSlotDiffPayload(index, shot);
    if (!payload) {
      dirtySlotIndicesRef.current.delete(index);
      return true;
    }
    setSavingSlotIndex(index);
    try {
      await api.shots.update(shot.id, payload);
      dirtySlotIndicesRef.current.delete(index);
      await invalidateShots();
      return true;
    } catch (error) {
      // 明确反馈保存失败，避免用户误以为已保存。
      toast.error(`分镜 ${index + 1} 保存失败：${formatError(error)}`);
      return false;
    } finally {
      setSavingSlotIndex(null);
    }
  };

  // 批量保存已填写的分镜位草稿；返回保存成功的槽位索引集合与失败槽位编号列表。
  const saveFilledDrafts = async (): Promise<{
    savedIndices: Set<number>;
    failedSlotNumbers: number[];
  }> => {
    const savedIndices = new Set<number>();
    const failedSlotNumbers: number[] = [];
    const tasks: Promise<void>[] = [];

    slotDrafts.forEach((draft, index) => {
      if (!draft.imagePrompt.trim() && !draft.videoPrompt.trim()) {
        savedIndices.add(index);
        return;
      }
      if (!slotShot(index)) {
        failedSlotNumbers.push(index + 1);
        return;
      }
      tasks.push(
        saveSlot(index).then((success) => {
          if (success) {
            savedIndices.add(index);
          } else {
            failedSlotNumbers.push(index + 1);
          }
        }),
      );
    });
    await Promise.all(tasks);
    return { savedIndices, failedSlotNumbers };
  };

  const mediaMutation = useMutation({
    mutationFn: ({ id, kind }: { id: string; kind: "keyframe" | "video" }) =>
      kind === "keyframe"
        ? api.shots.keyframes.generate(id, {
            provider_id: imageProviderId || undefined,
            // 缺素材图时自动入队素材图生成，避免纯文字降级出图
            auto_prepare_references: true,
          })
        : api.shots.videos.generate(id, {
            provider_id: videoProviderId || undefined,
          }),
    onSuccess: async (_, variables) => {
      await invalidateShots();
      startPolling();
      toast.success(
        variables.kind === "keyframe" ? "分镜图生成已入队" : "视频生成已入队",
      );
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const generateSlotMedia = async (
    index: number,
    kind: "keyframe" | "video",
  ) => {
    const shot = slotShot(index);
    if (!shot) return;
    // 保存失败则不再入队生成，避免用未保存的内容触发生成。
    const saved = await saveSlot(index);
    if (!saved) return;
    mediaMutation.mutate({ id: shot.id, kind });
  };

  const mediaBatchMutation = useMutation({
    mutationFn: async (kind: "keyframe" | "video") => {
      const { savedIndices, failedSlotNumbers } = await saveFilledDrafts();
      if (failedSlotNumbers.length > 0) {
        toast.error(
          `分镜 ${failedSlotNumbers.join("、")} 草稿保存失败，已跳过批量生成`,
        );
      }
      const ids = slotDrafts
        .map((draft, index) => ({ draft, shot: slotShot(index), index }))
        .filter(({ draft, shot, index }) => {
          if (!shot) return false;
          if (!savedIndices.has(index)) return false;
          // 时长非法（含 NaN）的槽位不参与批量生成，与单槽校验口径一致
          if (!tianyueFixedVideo && !isSlotDurationValid(draft.duration)) {
            return false;
          }
          if (kind === "keyframe") return Boolean(draft.imagePrompt.trim());
          return (
            Boolean(draft.videoPrompt.trim()) &&
            shot.current_keyframe?.status === "completed"
          );
        })
        .map(({ shot }) => shot!.id);
      if (ids.length === 0) {
        return {
          batch_id: "",
          jobs: [],
          preflight_failures: [],
        } as BatchResponse;
      }
      return kind === "keyframe"
        ? api.shots.keyframes.batch(manualChapterId, {
            ids,
            only_missing: true,
            provider_id: imageProviderId || undefined,
            auto_prepare_references: true,
          })
        : api.shots.videos.batch(manualChapterId, {
            ids,
            only_missing: true,
            provider_id: videoProviderId || undefined,
          });
    },
    onSuccess: async (result, kind) => {
      await invalidateShots();
      startPolling();
      const noun = kind === "keyframe" ? "分镜图" : "分镜视频";
      notifyBatchResult(result, noun, {
        emptyMessage: `所有${noun}都已生成`,
        formatFailure: ({ target_id, error }) => {
          const shot = manualShots.find((item) => item.id === target_id);
          return `分镜 ${shot?.shot_no ?? target_id}：${error}`;
        },
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const handleCompose = async () => {
    const targetChapterId = manualChapterId;
    if (!targetChapterId) return;
    setComposing(true);
    try {
      // 草稿保存失败（含无对应分镜位记录的槽位）时停止合成，避免成片缺失最新草稿。
      const saved = await saveFilledDrafts();
      if (manualChapterIdRef.current !== targetChapterId) return;
      if (saved.failedSlotNumbers.length > 0) {
        toast.error("部分分镜草稿保存失败，请修正后重新合成");
        return;
      }
      // 自由制作页固定预置 8 个槽位，未填槽位没有视频，必须显式 allow_partial=true。
      const result = await api.composition.composeChapter(targetChapterId, {
        resolution,
        include_audio: false,
        burn_subtitles: false,
        allow_partial: true,
        crossfade: true,
        crossfade_seconds: 0.5,
        anime_cadence: animeCadence,
      });
      if (manualChapterIdRef.current !== targetChapterId) return;
      setComposition(result);
      toast.success("合成任务已创建，正在合成成片");
      if (result.job_id) {
        startCompositionPolling(result.job_id, targetChapterId);
      }
    } catch (error) {
      if (manualChapterIdRef.current !== targetChapterId) return;
      console.error(error);
      toast.error(`合成失败：${error instanceof Error ? error.message : "未知错误"}`);
    } finally {
      setComposing(false);
    }
  };

  const canAddAsset = Boolean(assetName.trim() && assetPrompt.trim());
  const filledAnySlots = slotDrafts.filter((draft) =>
    Boolean(draft.imagePrompt.trim() || draft.videoPrompt.trim()),
  ).length;
  const filledImageSlots = slotDrafts.filter((draft) =>
    draft.imagePrompt.trim(),
  ).length;
  const filledVideoSlots = slotDrafts.filter(
    (draft, index) =>
      Boolean(draft.videoPrompt.trim()) &&
      slotShot(index)?.current_keyframe?.status === "completed",
  ).length;
  const completedKeyframeSlots = slotDrafts.filter(
    (_, index) => slotShot(index)?.current_keyframe?.status === "completed",
  ).length;
  const completedVideoSlots = slotDrafts.filter(
    (_, index) => slotShot(index)?.current_video?.status === "completed",
  ).length;
  const hasInvalidFilledDuration = slotDrafts.some(
    (draft) =>
      (draft.imagePrompt.trim() || draft.videoPrompt.trim()) &&
      !tianyueFixedVideo &&
      !isSlotDurationValid(draft.duration),
  );

  if (workspaceError) {
    return (
      <EmptyState
        title="自由制作项目创建失败"
        description={workspaceError}
      />
    );
  }
  if (!manualChapterId) {
    return <LoadingState label="正在准备自由制作工作区…" />;
  }

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Free creation"
        title="自由制作"
        description="自由制作项目与左侧常规项目相互独立，只在本页展示；固定 8 个分镜位，填写需要制作的分镜即可，未填写的空位自动忽略。"
        actions={
          <>
            <div className="w-48 sm:w-52">
              <Select
                aria-label="选择自由制作项目"
                value={manualProjectId}
                onChange={(event) => void switchProject(event.target.value)}
              >
                {freeProjects.map((project) => (
                  <option key={project.id} value={project.id}>
                    {project.name}
                  </option>
                ))}
              </Select>
            </div>
            <Button
              variant="primary"
              onClick={() => setNewProjectOpen(true)}
            >
              <Plus className="h-4 w-4" />
              新建
            </Button>
            <Button
              variant="danger"
              busy={deleteProjectMutation.isPending}
              onClick={() => {
                if (
                  window.confirm(
                    `确认删除自由制作项目“${manualProject?.name ?? ""}”及其全部本地媒体吗？此操作不可恢复。`,
                  )
                ) {
                  deleteProjectMutation.mutate();
                }
              }}
            >
              <Trash2 className="h-4 w-4" />
              删除当前项目
            </Button>
          </>
        }
      />

      {/* ai-workbench 自由制作实时概览：③ SlidingNumber，零背景噪音 */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <div className="rounded-2xl border border-black/[0.07] bg-paper/90 p-4 dark:border-white/[0.09] dark:bg-[#11141B]">
          <p className="text-xs font-medium text-muted">自定义素材</p>
          <div className="mt-1.5 font-mono text-2xl font-semibold text-ink">
            <SlidingNumber value={assets.length} />
          </div>
        </div>
        <div className="rounded-2xl border border-black/[0.07] bg-paper/90 p-4 dark:border-white/[0.09] dark:bg-[#11141B]">
          <p className="text-xs font-medium text-muted">已填分镜位</p>
          <div className="mt-1.5 flex items-baseline gap-1 font-mono text-2xl font-semibold text-ink">
            <SlidingNumber value={filledAnySlots} />
            <span className="text-xs font-medium text-muted">
              / {FREE_SHOT_SLOT_COUNT}
            </span>
          </div>
        </div>
        <div className="rounded-2xl border border-black/[0.07] bg-paper/90 p-4 dark:border-white/[0.09] dark:bg-[#11141B]">
          <p className="text-xs font-medium text-muted">已完成分镜图</p>
          <div className="mt-1.5 font-mono text-2xl font-semibold text-vermilion">
            <SlidingNumber value={completedKeyframeSlots} />
          </div>
        </div>
        <div className="rounded-2xl border border-black/[0.07] bg-paper/90 p-4 dark:border-white/[0.09] dark:bg-[#11141B]">
          <p className="text-xs font-medium text-muted">已完成视频</p>
          <div className="mt-1.5 font-mono text-2xl font-semibold text-emerald-600 dark:text-emerald-400">
            <SlidingNumber value={completedVideoSlots} />
          </div>
        </div>
      </div>

      <Card className="p-5">
        <div className="mb-4">
          <h2 className="text-lg font-bold">模型配置</h2>
          <p className="mt-1 text-sm text-muted">
            统一控制本页所有生成：素材参考图、分镜图和分镜视频都会使用这里选择的模型。
          </p>
        </div>
        <div className="grid gap-4 sm:grid-cols-2">
          <div>
            <Label htmlFor="free-image-provider">图片模型</Label>
            <Select
              id="free-image-provider"
              value={imageProviderId}
              onChange={(event) => changeImageProvider(event.target.value)}
            >
              <option value="">项目默认</option>
              {imageProviders.map((provider) => (
                <option key={provider.id} value={provider.id}>
                  {provider.name}（{provider.model}）
                </option>
              ))}
            </Select>
          </div>
          <div>
            <Label htmlFor="free-video-provider">视频模型</Label>
            <Select
              id="free-video-provider"
              value={videoProviderId}
              onChange={(event) => changeVideoProvider(event.target.value)}
            >
              <option value="">项目默认</option>
              {videoProviders.map((provider) => (
                <option key={provider.id} value={provider.id}>
                  {provider.name}（{provider.model}）
                </option>
              ))}
            </Select>
          </div>
        </div>
      </Card>

      <Card className="p-5">
        <div className="mb-4 flex flex-col justify-between gap-3 sm:flex-row sm:items-center">
          <div>
            <h2 className="text-lg font-bold">自定义素材</h2>
            <p className="mt-1 text-sm text-muted">
              为素材填写名称和生图提示词，可直接生成参考图，并在分镜中选择使用。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <Button
              variant="primary"
              busy={assetBatchMutation.isPending}
              onClick={() => assetBatchMutation.mutate()}
            >
              <WandSparkles className="h-4 w-4" />
              一键生成素材图
            </Button>
            <Tabs
              value={assetType}
              onChange={(value) => {
                setAssetType(value as AssetType);
                setAssetName("");
                setAssetPrompt("");
              }}
              items={assetTypes.map((type) => ({
                value: type,
                label: assetLabels[type],
                count: assets.filter(
                  (asset) => asset.asset_type === type,
                ).length,
              }))}
            />
          </div>
        </div>

        <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,2fr)_auto]">
          <div>
            <Label htmlFor="free-asset-name">{assetLabels[assetType]}名称</Label>
            <Input
              id="free-asset-name"
              value={assetName}
              onChange={(event) => setAssetName(event.target.value)}
              placeholder={`例如：林小满 / 山间道观 / 青铜匕首`}
            />
          </div>
          <div>
            <Label htmlFor="free-asset-prompt">生图提示词</Label>
            <Textarea
              id="free-asset-prompt"
              rows={2}
              value={assetPrompt}
              onChange={(event) => setAssetPrompt(event.target.value)}
              placeholder="描述外貌、服装、空间布局、材质等用于生图的细节…"
            />
          </div>
          <div className="flex items-end">
            <Button
              variant="primary"
              busy={createAssetMutation.isPending}
              disabled={!canAddAsset}
              onClick={() => createAssetMutation.mutate()}
            >
              <Plus className="h-4 w-4" />
              添加{assetLabels[assetType]}
            </Button>
          </div>
        </div>

        {assetsQuery.isLoading ? (
          <LoadingState label="正在读取素材…" />
        ) : currentAssets.length === 0 ? (
          <p className="mt-4 text-sm text-muted">
            还没有{assetLabels[assetType]}，填写名称和生图提示词后即可添加。
          </p>
        ) : (
          <div className="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {currentAssets.map((asset) => {
              const generating = generatingAssetIds.has(asset.id);
              return (
                <div
                  key={asset.id}
                  className="rounded-xl border border-line bg-paper/60 p-3 dark:bg-white/[0.05]"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="truncate text-sm font-bold">{asset.name}</p>
                      <p className="mt-1 line-clamp-3 whitespace-pre-wrap text-xs leading-5 text-muted">
                        {asset.prompt || "未填写生图提示词"}
                      </p>
                    </div>
                    <Button
                      variant="ghost"
                      size="icon"
                      aria-label={`删除${assetLabels[assetType]} ${asset.name}`}
                      busy={
                        removeAssetMutation.isPending &&
                        removeAssetMutation.variables === asset.id
                      }
                      onClick={() => {
                        if (
                          window.confirm(
                            `确认删除${assetLabels[assetType]}「${asset.name}」吗？`,
                          )
                        ) {
                          removeAssetMutation.mutate(asset.id);
                        }
                      }}
                    >
                      <Trash2 className="h-4 w-4 text-[#c93c30] dark:text-red-400" />
                    </Button>
                  </div>

                  {asset.current_image && mediaUrl(asset.current_image) ? (
                    <ImagePreview
                      src={mediaUrl(asset.current_image)}
                      alt={`${asset.name}参考图`}
                      buttonClassName="mt-3 h-24 w-full"
                      imageClassName="h-24 w-full object-cover"
                    />
                  ) : (
                    <div className="mt-3 flex h-24 w-full items-center justify-center rounded border border-line bg-canvas">
                      <ImageOff className="h-5 w-5 text-muted" />
                    </div>
                  )}

                  <div className="mt-3 flex items-center justify-between gap-2">
                    {asset.prompt.trim() ? (
                      <Button
                        size="sm"
                        busy={generating}
                        disabled={generating}
                        onClick={() =>
                          generateAssetImageMutation.mutate(asset.id)
                        }
                      >
                        <WandSparkles className="h-4 w-4" />
                        {generating ? "生成中" : "用提示词生图"}
                      </Button>
                    ) : (
                      <span className="text-xs text-muted">缺少生图提示词</span>
                    )}
                    {asset.current_image ? (
                      <StatusBadge
                        status={asset.current_image.status}
                        className="text-xs"
                      />
                    ) : null}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </Card>

      {/* 分镜位初始化失败时明确提示原因，不再静默吞错 */}
      {slotInitError ? (
        <ErrorState title="分镜位初始化失败" message={slotInitError} />
      ) : null}
      {/* 轮询连续失败后停止并显示错误，可手动重试 */}
      {pollError ? (
        <ErrorState
          title="任务状态更新失败"
          message={pollError}
          onRetry={() => {
            setPollError("");
            startPolling();
          }}
        />
      ) : null}

      <Card className="p-5">
        <div className="mb-4 flex flex-col justify-between gap-3 lg:flex-row lg:items-center">
          <div>
            <h2 className="text-lg font-bold">分镜编排</h2>
            <p className="mt-1 text-sm text-muted">
              固定 8 个分镜位：填写提示词并保存后即可生成；未填写的空位不会参与生成和成片合成。
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="primary"
              busy={
                mediaBatchMutation.isPending &&
                mediaBatchMutation.variables === "keyframe"
              }
              disabled={filledImageSlots === 0 || hasInvalidFilledDuration}
              onClick={() => mediaBatchMutation.mutate("keyframe")}
            >
              一键生成分镜图
            </Button>
            <Button
              busy={
                mediaBatchMutation.isPending &&
                mediaBatchMutation.variables === "video"
              }
              disabled={filledVideoSlots === 0 || hasInvalidFilledDuration}
              onClick={() => mediaBatchMutation.mutate("video")}
            >
              一键生成分镜视频
            </Button>
          </div>
        </div>

        {/* 1~8 分镜位快速定位锚点条：降低长页上下滚动定位成本 */}
        <div
          aria-label="分镜位快速定位"
          className="mb-4 flex flex-wrap items-center gap-1.5 rounded-2xl border border-black/[0.06] bg-canvas/70 p-2 dark:border-white/[0.08] dark:bg-white/[0.03]"
        >
          <span className="px-2 text-[11px] font-semibold text-muted">
            快速跳转
          </span>
          {slotDrafts.map((draft, index) => {
            const shot = slotShot(index);
            const hasVideo = shot?.current_video?.status === "completed";
            const hasKf = shot?.current_keyframe?.status === "completed";
            const isFilled = Boolean(
              draft.imagePrompt.trim() || draft.videoPrompt.trim(),
            );
            const dotClass = hasVideo
              ? "bg-emerald-500"
              : hasKf
                ? "bg-vermilion"
                : isFilled
                  ? "bg-sky-400"
                  : "bg-black/20 dark:bg-white/25";
            return (
              <button
                key={index}
                type="button"
                onClick={() =>
                  document
                    .getElementById(`free-shot-slot-${index + 1}`)
                    ?.scrollIntoView({ behavior: "smooth", block: "start" })
                }
                className="inline-flex items-center gap-1.5 rounded-full border border-black/[0.07] bg-paper px-2.5 py-1 font-mono text-xs font-semibold text-ink transition hover:border-vermilion/40 hover:text-vermilion dark:border-white/10 dark:bg-[#11141B] dark:text-white"
              >
                <span className={`h-1.5 w-1.5 rounded-full ${dotClass}`} />
                {String(index + 1).padStart(2, "0")}
              </button>
            );
          })}
        </div>

        <div className="grid grid-cols-1 gap-4">
          {slotDrafts.map((draft, index) => {
            const shot = slotShot(index);
            const keyframe = shot?.current_keyframe;
            const video = shot?.current_video;
            const keyframeRunning = RUNNING.has(keyframe?.status ?? "");
            const videoRunning = RUNNING.has(video?.status ?? "");
            const keyframeReady = keyframe?.status === "completed";
            const durationValid =
              tianyueFixedVideo || isSlotDurationValid(draft.duration);
            const slotBoundAssets = assets.filter((asset) =>
              [draft.sceneAssetId, ...draft.characterIds, ...draft.propIds].includes(
                asset.id,
              ),
            );
            const slotMissingImages = slotBoundAssets
              .filter((asset) => asset.current_image?.status !== "completed")
              .map((asset) => asset.name);
            const missingScene =
              (draft.characterIds.length > 0 || draft.propIds.length > 0) &&
              !draft.sceneAssetId;
            return (
              <div
                key={index}
                id={`free-shot-slot-${index + 1}`}
                className="scroll-mt-24 rounded-xl border border-line bg-paper/70 p-4 dark:bg-white/[0.06]"
              >
                <div className="mb-3 flex flex-wrap items-center gap-2">
                  <span className="text-sm font-bold">分镜 {index + 1}</span>
                  <StatusBadge
                    status={keyframe?.status || "empty"}
                    className="text-xs"
                  />
                  <span className="text-xs text-muted">分镜图</span>
                  <StatusBadge
                    status={video?.status || "empty"}
                    className="text-xs"
                  />
                  <span className="text-xs text-muted">视频</span>
                  <div className="ml-auto flex flex-wrap gap-2">
                    <Button
                      size="sm"
                      busy={savingSlotIndex === index}
                      disabled={!durationValid}
                      onClick={() => void saveSlot(index)}
                    >
                      保存
                    </Button>
                    <Button
                      variant="primary"
                      size="sm"
                      disabled={
                        !durationValid || !draft.imagePrompt.trim() || keyframeRunning
                      }
                      onClick={() => void generateSlotMedia(index, "keyframe")}
                    >
                      生成分镜图
                    </Button>
                    <Button
                      size="sm"
                      disabled={
                        !durationValid ||
                        !draft.videoPrompt.trim() ||
                        !keyframeReady ||
                        videoRunning
                      }
                      onClick={() => void generateSlotMedia(index, "video")}
                    >
                      生成视频
                    </Button>
                  </div>
                </div>

                <div className="flex flex-col gap-4 lg:flex-row lg:items-start">
                  <div className="flex shrink-0 gap-4">
                    <div className="flex aspect-video w-48 items-center justify-center overflow-hidden rounded-xl border border-line bg-canvas">
                      {keyframeReady && keyframe ? (
                        <ImagePreview
                          src={mediaUrl(keyframe)}
                          alt={`分镜 ${index + 1} 分镜图`}
                          buttonClassName="h-full w-full"
                          imageClassName="h-full w-full object-contain"
                        />
                      ) : (
                        <ImageOff className="h-6 w-6 text-muted" />
                      )}
                    </div>
                    <div className="flex aspect-video w-48 items-center justify-center overflow-hidden rounded-xl border border-line bg-canvas">
                      {video?.status === "completed" && video ? (
                        <video
                          src={mediaUrl(video)}
                          controls
                          className="h-full w-full object-contain"
                          preload="metadata"
                        />
                      ) : (
                        <Film className="h-6 w-6 text-muted" />
                      )}
                    </div>
                  </div>

                  <div className="min-w-0 flex-1 space-y-3">
                    <div className="grid gap-3 sm:grid-cols-2">
                      <div>
                        <Label htmlFor={`slot-${index}-scene`}>场景</Label>
                        <Select
                          id={`slot-${index}-scene`}
                          value={draft.sceneAssetId}
                          onChange={(event) =>
                            updateSlotDraft(index, {
                              sceneAssetId: event.target.value,
                            })
                          }
                        >
                          <option value="">不使用场景素材</option>
                          {assets
                            .filter((asset) => asset.asset_type === "scene")
                            .map((asset) => (
                              <option key={asset.id} value={asset.id}>
                                {asset.name}
                              </option>
                            ))}
                        </Select>
                      </div>
                      {tianyueFixedVideo ? (
                        <div>
                          <Label>视频时长</Label>
                          <div className="text-sm leading-6 text-muted">
                            15 秒（模型固定）
                          </div>
                        </div>
                      ) : (
                        <div>
                          <Label htmlFor={`slot-${index}-duration`}>时长（秒）</Label>
                          <Input
                            id={`slot-${index}-duration`}
                            type="number"
                            min={5}
                            max={15}
                            step={1}
                            value={draft.duration}
                            onChange={(event) =>
                              updateSlotDraft(index, {
                                duration: Number(event.target.value),
                              })
                            }
                          />
                        </div>
                      )}
                    </div>
                    <div className="grid gap-3 sm:grid-cols-2">
                      <div>
                        <Label>出场角色</Label>
                        <div className="max-h-20 space-y-1 overflow-y-auto rounded-xl border border-line bg-paper p-2">
                          {assets
                            .filter((asset) => asset.asset_type === "character")
                            .map((asset) => (
                              <label
                                key={asset.id}
                                className="flex items-center gap-2 text-xs"
                              >
                                <input
                                  type="checkbox"
                                  className="accent-vermilion"
                                  checked={draft.characterIds.includes(asset.id)}
                                  onChange={(event) =>
                                    updateSlotDraft(index, {
                                      characterIds: event.target.checked
                                        ? [...draft.characterIds, asset.id]
                                        : draft.characterIds.filter(
                                            (id) => id !== asset.id,
                                          ),
                                    })
                                  }
                                />
                                {asset.name}
                              </label>
                            ))}
                          {!assets.some(
                            (asset) => asset.asset_type === "character",
                          ) ? (
                            <p className="text-xs text-muted">还没有角色素材。</p>
                          ) : null}
                        </div>
                      </div>
                      <div>
                        <Label>使用物品</Label>
                        <div className="max-h-20 space-y-1 overflow-y-auto rounded-xl border border-line bg-paper p-2">
                          {assets
                            .filter((asset) => asset.asset_type === "prop")
                            .map((asset) => (
                              <label
                                key={asset.id}
                                className="flex items-center gap-2 text-xs"
                              >
                                <input
                                  type="checkbox"
                                  className="accent-vermilion"
                                  checked={draft.propIds.includes(asset.id)}
                                  onChange={(event) =>
                                    updateSlotDraft(index, {
                                      propIds: event.target.checked
                                        ? [...draft.propIds, asset.id]
                                        : draft.propIds.filter(
                                            (id) => id !== asset.id,
                                          ),
                                    })
                                  }
                                />
                                {asset.name}
                              </label>
                            ))}
                          {!assets.some(
                            (asset) => asset.asset_type === "prop",
                          ) ? (
                            <p className="text-xs text-muted">还没有物品素材。</p>
                          ) : null}
                        </div>
                      </div>
                    </div>
                    <div>
                      <Label htmlFor={`slot-${index}-image-prompt`}>
                        分镜图提示词
                      </Label>
                      <Textarea
                        id={`slot-${index}-image-prompt`}
                        rows={4}
                        value={draft.imagePrompt}
                        onChange={(event) =>
                          updateSlotDraft(index, {
                            imagePrompt: event.target.value,
                          })
                        }
                        placeholder="描述这一镜的分镜图内容、构图、人物与场景…"
                      />
                    </div>
                    <div>
                      <Label htmlFor={`slot-${index}-video-prompt`}>
                        分镜视频提示词
                      </Label>
                      <Textarea
                        id={`slot-${index}-video-prompt`}
                        rows={4}
                        value={draft.videoPrompt}
                        onChange={(event) =>
                          updateSlotDraft(index, {
                            videoPrompt: event.target.value,
                          })
                        }
                        placeholder="描述这一镜视频要发生的动作、时间轴与镜头…"
                      />
                    </div>
                    {missingScene ? (
                      <p className="text-xs leading-5 text-amber-700">
                        已选角色或物品时，请同时绑定场景素材，否则无法生成分镜图。
                      </p>
                    ) : null}
                    {slotMissingImages.length > 0 ? (
                      <p className="text-xs leading-5 text-amber-700">
                        以下素材还没有完成参考图：{slotMissingImages.join("、")}
                        ；请先在「自定义素材」中点击「用提示词生图」。
                      </p>
                    ) : null}
                    {keyframe?.error || video?.error ? (
                      <p className="text-xs leading-5 text-red-600">
                        {keyframe?.error || video?.error}
                      </p>
                    ) : null}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </Card>

      <Card className="p-5">
        <h2 className="mb-4 text-lg font-bold">合成成片</h2>
        <div className="flex flex-wrap items-end gap-4">
          <div>
            <Label htmlFor="free-compose-resolution">分辨率</Label>
            <Select
              id="free-compose-resolution"
              value={resolution}
              onChange={(event) =>
                changeResolution(event.target.value as "720p" | "1080p" | "4k")
              }
            >
              <option value="720p">720p</option>
              <option value="1080p">1080p</option>
              <option value="4k">4K</option>
            </Select>
          </div>
          <div className="flex items-start gap-2">
            <input
              id="free-compose-anime-cadence"
              type="checkbox"
              checked={animeCadence}
              onChange={(event) => changeAnimeCadence(event.target.checked)}
              className="mt-1 h-4 w-4 accent-vermilion"
            />
            <div>
              <Label htmlFor="free-compose-anime-cadence">
                动画节奏化（去 AI 味）
              </Label>
              <p className="text-xs text-muted">
                抽帧到 12fps 模拟手绘张数感 + 轻微颗粒，降低顺滑塑料感
              </p>
            </div>
          </div>
          <Button
            variant="primary"
            busy={composing}
            onClick={handleCompose}
          >
            开始合成
          </Button>
        </div>

        {composition ? (() => {
          const isCompRunning = RUNNING.has(composition.status);
          const compBody = (
            <div className="space-y-2">
              <div className="flex items-center gap-2">
                {isCompRunning ? (
                  <SafeThinkingOrb state="composing" size={20} isDark={dark} />
                ) : null}
                <span className="text-sm font-medium">状态:</span>
                <StatusBadge status={composition.status} className="text-xs" />
              </div>
              {composition.error ? (
                <p className="text-sm text-red-600 dark:text-red-400">
                  错误: {composition.error}
                </p>
              ) : null}
              {composition.file_path &&
              composition.status === "completed" &&
              manualProjectId ? (
                <div className="mt-3">
                  {(() => {
                    const baseUrl = resolveMediaUrl(
                      `${manualProjectId}/${composition.file_path}`,
                    );
                    const versionTag =
                      composition.updated_at || composition.id || "";
                    const videoUrl = versionTag
                      ? `${baseUrl}?v=${encodeURIComponent(versionTag)}`
                      : baseUrl;
                    return (
                      <>
                        <video
                          key={`${composition.id ?? ""}:${composition.updated_at ?? ""}`}
                          controls
                          src={videoUrl}
                          className="w-full max-w-2xl rounded-2xl border border-black/[0.06] dark:border-white/10"
                        />
                        <div className="mt-3">
                          <a
                            href={videoUrl}
                            download
                            className="inline-block rounded-full bg-emerald-600 px-5 py-2 text-sm font-semibold text-white shadow-sm transition hover:bg-emerald-700"
                          >
                            下载成片
                          </a>
                        </div>
                      </>
                    );
                  })()}
                </div>
              ) : null}
            </div>
          );

          if (isCompRunning) {
            return (
              <div className="mt-4">
                <SafeBorderBeam
                  active={!hasGlobalBorderBeam}
                  isDark={dark}
                  size="md"
                  colorVariant="ocean"
                  className="rounded-2xl"
                >
                  <div className="rounded-2xl border border-vermilion/25 bg-paper p-4 dark:border-vermilion/35 dark:bg-[#111520]">
                    {compBody}
                  </div>
                </SafeBorderBeam>
              </div>
            );
          }

          if (composition.status === "completed") {
            return (
              <GlassCard
                blur={2}
                tint={dark ? 0.62 : 0.88}
                className="glass-card-fallback mt-4 rounded-2xl p-4"
              >
                {compBody}
              </GlassCard>
            );
          }

          return <div className="mt-4">{compBody}</div>;
        })() : null}
      </Card>

      {/* ⑤ animate-ui Radix 无障碍手风琴：收纳自由制作说明，保持工作台首屏简洁 */}
      <AnimatedAccordion
        items={[
          {
            value: "slots",
            title: "8 槽位自动跳过与参考图规则",
            content:
              "未填写分镜图或视频提示词的空槽位不会参与批量生成和成片合成；如槽位绑定了角色或物品，请同时选择场景素材并先完成参考图生成，以确保画面一致性。",
          },
          {
            value: "cadence",
            title: "动画节奏化（12fps 去 AI 味）说明",
            content:
              "开启后成片会按一拍二节奏抽帧至 12fps 并叠加极轻微胶片颗粒，减少 AI 视频常见的过度顺滑塑料感，可在最终合成前按需开关。",
          },
        ]}
      />

      <Modal
        open={newProjectOpen}
        closable={!createProjectMutation.isPending}
        onClose={() => {
          if (!createProjectMutation.isPending) setNewProjectOpen(false);
        }}
        title="新建自由制作项目"
        description="每个项目独立保存角色、场景、物品、分镜与成片；自由制作项目不会出现在左侧常规项目列表中。"
        footer={
          <>
            <Button
              disabled={createProjectMutation.isPending}
              onClick={() => setNewProjectOpen(false)}
            >
              取消
            </Button>
            <Button
              variant="primary"
              busy={createProjectMutation.isPending}
              onClick={() => createProjectMutation.mutate()}
            >
              创建项目
            </Button>
          </>
        }
      >
        <div>
          <Label htmlFor="new-free-project-name">项目名称</Label>
          <Input
            id="new-free-project-name"
            value={newProjectName}
            maxLength={120}
            placeholder={suggestedProjectName}
            onChange={(event) => setNewProjectName(event.target.value)}
          />
          <p className="mt-2 text-xs leading-5 text-muted">
            留空将使用“{suggestedProjectName}”。
          </p>
        </div>
      </Modal>
    </div>
  );
}
