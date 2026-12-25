import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CheckCircle,
  ChevronDown,
  ChevronUp,
  Mic,
  Plus,
  RefreshCw,
  Save,
  Trash2,
  WandSparkles,
} from "lucide-react";
import {
  useEffect,
  useRef,
  useState,
} from "react";
import { useNavigate } from "react-router";
import { toast } from "sonner";
import { ApiError, api, queryKeys } from "../api/client";
import { JsonEditor } from "../components/json-editor";
import {
  SafeBorderBeam,
  SafeThinkingOrb,
} from "../components/libraries/libraries-dev/safe-ai-visuals";
import { ProjectRequired } from "../components/project-required";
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
  Tabs,
  Textarea,
} from "../components/ui";
import { useChapter } from "../hooks/use-chapter";
import { useProject } from "../hooks/use-project";
import { useGlobalBorderBeam } from "../hooks/use-shell-context";
import { useTheme } from "../hooks/use-theme";
import { formatError } from "../lib/utils";
import type {
  ContentRecord,
  ScreenplayContent,
  ScreenplayScene,
  VisualBible,
} from "../types/api";
import { ChapterRequired } from "../components/chapter-required";
import { ChapterSelector } from "../components/chapter-selector";
import {
  compactVisualBible,
  emptyScreenplay,
  isChapterMissing,
  nullable,
  parseDialogueLine,
  recordContent,
  recordVersion,
  screenplayContent,
  type NullableResult,
  type WritingTab,
} from "./writing/helpers";
import {
  VisualBibleDerivedPreview,
  VisualBibleNumber,
  VisualBibleSection,
  VisualBibleText,
  VisualBibleTriState,
} from "./writing/visual-bible-editor";

export {
  compactVisualBible,
  isChapterMissing,
  nullable,
  parseDialogueLine,
  type NullableResult,
};

/** 保留输入中尾部逗号/顿号，失焦或外部变更时再同步格式化，避免输入分隔符被吞掉。 */
function DelimitedInput({
  id,
  value,
  placeholder,
  onChange,
}: {
  id?: string;
  value: string[];
  placeholder?: string;
  onChange: (items: string[]) => void;
}) {
  const formatted = value.join("、");
  const [text, setText] = useState(formatted);
  const focusedRef = useRef(false);
  useEffect(() => {
    if (!focusedRef.current) setText(formatted);
  }, [formatted]);
  return (
    <Input
      id={id}
      value={text}
      placeholder={placeholder}
      onFocus={() => {
        focusedRef.current = true;
      }}
      onBlur={() => {
        focusedRef.current = false;
        setText(formatted);
      }}
      onChange={(event) => {
        const raw = event.target.value;
        setText(raw);
        onChange(
          raw
            .split(/[、,，]/)
            .map((item) => item.trim())
            .filter(Boolean),
        );
      }}
    />
  );
}

/** 多行文本域：输入过程中保留尾部空行与未输入完的新行，避免按 Enter 换行被立即吞掉。 */
function BufferedLinesTextarea({
  rows,
  value,
  onChange,
}: {
  rows: number;
  value: string;
  onChange: (raw: string) => void;
}) {
  const [text, setText] = useState(value);
  const focusedRef = useRef(false);
  useEffect(() => {
    if (!focusedRef.current) setText(value);
  }, [value]);
  return (
    <Textarea
      rows={rows}
      value={text}
      onFocus={() => {
        focusedRef.current = true;
      }}
      onBlur={() => {
        focusedRef.current = false;
        setText(value);
      }}
      onChange={(event) => {
        const raw = event.target.value;
        setText(raw);
        onChange(raw);
      }}
    />
  );
}

export function WritingPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { dark } = useTheme();
  const hasGlobalBorderBeam = useGlobalBorderBeam();
  const { activeProject, activeProjectId } = useProject();
  const { activeChapterId, activeChapter } = useChapter();
  const [tab, setTab] = useState<WritingTab>("screenplay");
  const [analysis, setAnalysis] = useState<unknown>({});
  const [analysisValid, setAnalysisValid] = useState(true);
  const [screenplay, setScreenplay] =
    useState<ScreenplayContent>(emptyScreenplay);
  const [stylePrompt, setStylePrompt] = useState("");
  const [stylePromptDirty, setStylePromptDirty] = useState(false);
  const [visualBible, setVisualBible] = useState<VisualBible | null>(null);
  const [visualBibleDirty, setVisualBibleDirty] = useState(false);
  const [visualBibleOpen, setVisualBibleOpen] = useState(false);
  const [chapterSource, setChapterSource] = useState("");
  const [chapterSourceDirty, setChapterSourceDirty] = useState(false);
  const [dirty, setDirty] = useState<Record<WritingTab, boolean>>({
    analysis: false,
    screenplay: false,
  });
  const [serverUpdateAvailable, setServerUpdateAvailable] = useState<
    Record<WritingTab, boolean>
  >({
    analysis: false,
    screenplay: false,
  });
  const hydratedVersion = useRef<Record<WritingTab, string>>({
    analysis: "",
    screenplay: "",
  });
  const editRevision = useRef<Record<WritingTab, number>>({
    analysis: 0,
    screenplay: 0,
  });
  const saveInFlight = useRef(false);
  const activeProjectIdRef = useRef(activeProjectId);
  activeProjectIdRef.current = activeProjectId;
  const activeChapterIdRef = useRef(activeChapterId);
  activeChapterIdRef.current = activeChapterId;
  // 记录上一个项目与章节：切换时把未保存草稿存回原项目/原章节，避免静默丢稿或串写。
  const previousProjectIdRef = useRef(activeProjectId);
  const previousChapterIdRef = useRef(activeChapterId);
  const hydratedChapterSourceIdRef = useRef<string>("");
  // 正文输入实时镜像：切换章节时用于把旧章节未保存正文存回原章节。
  const chapterSourceRef = useRef(chapterSource);
  chapterSourceRef.current = chapterSource;
  // 画风/视觉圣经输入实时镜像：保存请求在途时比对提交快照与最新值，仅当无新增编辑时才清 dirty。
  const stylePromptRef = useRef(stylePrompt);
  stylePromptRef.current = stylePrompt;
  const visualBibleRef = useRef(visualBible);
  visualBibleRef.current = visualBible;
  // 草稿所基于的修订号独立于查询缓存，后台刷新不能替旧草稿放行版本门禁。
  const loadedScreenplayRevision = useRef<Record<string, number>>({});

  const analysisQuery = useQuery({
    queryKey: queryKeys.analysis(activeChapterId),
    queryFn: () => nullable(api.analysis.get(activeChapterId)),
    enabled: Boolean(activeProjectId && activeChapterId && tab === "analysis"),
    retry: (count, error) =>
      error instanceof ApiError && error.status === 404 ? false : count < 2,
  });
  const screenplayQuery = useQuery({
    queryKey: queryKeys.screenplay(activeChapterId),
    queryFn: () => nullable(api.screenplay.get(activeChapterId)),
    enabled: Boolean(activeProjectId && activeChapterId),
    retry: (count, error) =>
      error instanceof ApiError && error.status === 404 ? false : count < 2,
  });
  const chapterMissing = isChapterMissing(
    analysisQuery.data,
    screenplayQuery.data,
  );
  const analysisRecord = analysisQuery.data?.data ?? null;
  const screenplayRecord = screenplayQuery.data?.data ?? null;

  useEffect(() => {
    const previousProject = previousProjectIdRef.current;
    previousProjectIdRef.current = activeProjectId;
    if (!previousProject || previousProject === activeProjectId) return;
    // 切项目前先保存旧项目未落库的统一画风，不丢弃草稿；
    // 章节草稿由下方 activeChapterId 切换 effect 负责存回原章节。
    if (stylePromptDirty && !stylePromptMutation.isPending) {
      stylePromptMutation.mutate({
        projectId: previousProject,
        value: stylePromptRef.current,
      });
    }
    setStylePrompt("");
    setStylePromptDirty(false);
    setVisualBible(null);
    setVisualBibleDirty(false);
    setVisualBibleOpen(false);
    // editRevision 单调递增不归零，防止在途保存回调与新项目/新章节修订号撞号。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeProjectId]);

  useEffect(() => {
    if (!stylePromptDirty) {
      setStylePrompt(activeProject?.style_prompt || "");
    }
  }, [activeProject?.style_prompt, stylePromptDirty]);

  useEffect(() => {
    if (!visualBibleDirty) {
      setVisualBible(activeProject?.visual_bible ?? null);
    }
  }, [activeProject?.visual_bible, visualBibleDirty]);

  useEffect(() => {
    const nextChapterId = activeChapter?.id || "";
    if (hydratedChapterSourceIdRef.current !== nextChapterId) {
      hydratedChapterSourceIdRef.current = nextChapterId;
      setChapterSource(activeChapter?.source_text || "");
      setChapterSourceDirty(false);
      return;
    }
    if (!chapterSourceDirty) {
      setChapterSource(activeChapter?.source_text || "");
    }
  }, [activeChapter?.id, activeChapter?.source_text, chapterSourceDirty]);

  useEffect(() => {
    if (
      !activeChapterId ||
      (analysisRecord?.chapter_id &&
        analysisRecord.chapter_id !== activeChapterId)
    ) {
      return;
    }
    const version = recordVersion(analysisRecord);
    if (dirty.analysis) {
      if (
        hydratedVersion.current.analysis &&
        hydratedVersion.current.analysis !== version
      ) {
        setServerUpdateAvailable((current) =>
          current.analysis ? current : { ...current, analysis: true },
        );
      }
      return;
    }
    setAnalysis(recordContent(analysisRecord, {}));
    hydratedVersion.current.analysis = version;
    setServerUpdateAvailable((current) =>
      current.analysis ? { ...current, analysis: false } : current,
    );
  }, [activeChapterId, analysisRecord, dirty.analysis]);

  useEffect(() => {
    if (
      !activeChapterId ||
      (screenplayRecord?.chapter_id &&
        screenplayRecord.chapter_id !== activeChapterId)
    ) {
      return;
    }
    const version = recordVersion(screenplayRecord);
    if (dirty.screenplay) {
      if (
        hydratedVersion.current.screenplay &&
        hydratedVersion.current.screenplay !== version
      ) {
        setServerUpdateAvailable((current) =>
          current.screenplay ? current : { ...current, screenplay: true },
        );
      }
      return;
    }
    setScreenplay(screenplayContent(screenplayRecord));
    hydratedVersion.current.screenplay = version;
    loadedScreenplayRevision.current[activeChapterId] = screenplayRecord?.revision ?? 0;
    setServerUpdateAvailable((current) =>
      current.screenplay ? { ...current, screenplay: false } : current,
    );
  }, [activeChapterId, dirty.screenplay, screenplayRecord]);

  const currentRecord =
    tab === "analysis" ? analysisRecord : screenplayRecord;
  const hasCurrentContent =
    tab === "analysis"
      ? Boolean(
          analysis &&
            typeof analysis === "object" &&
            Object.keys(analysis as Record<string, unknown>).length,
        )
      : Boolean(
          screenplay.scenes.length ||
            screenplay.title?.trim() ||
            screenplay.logline?.trim(),
        );
  const stale = Boolean(
    currentRecord &&
      (currentRecord.is_stale ||
        (currentRecord.source_signature &&
          currentRecord.source_signature !== activeChapter?.source_signature)),
  );

  const stylePromptMutation = useMutation({
    mutationFn: ({
      projectId,
      value,
    }: {
      projectId: string;
      value: string;
    }) => api.projects.update(projectId, { style_prompt: value }),
    onSuccess: async (project, { projectId, value }) => {
      if (
        activeProjectIdRef.current === projectId &&
        stylePromptRef.current === value
      ) {
        setStylePrompt(project.style_prompt);
        setStylePromptDirty(false);
      }
      await queryClient.invalidateQueries({ queryKey: queryKeys.projects });
      // 回显块读取已保存画风：显式失效预览查询，避免 30 秒缓存内看到旧推导。
      await queryClient.invalidateQueries({
        queryKey: ["projects", projectId, "visual-bible-preview"],
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const visualBibleMutation = useMutation({
    mutationFn: ({
      projectId,
      value,
    }: {
      projectId: string;
      value: VisualBible | null;
    }) => api.projects.update(projectId, { visual_bible: value }),
    onSuccess: async (project, { projectId, value }) => {
      if (
        activeProjectIdRef.current === projectId &&
        JSON.stringify(compactVisualBible(visualBibleRef.current) ?? null) ===
          JSON.stringify(value ?? null)
      ) {
        setVisualBible(project.visual_bible ?? null);
        setVisualBibleDirty(false);
      }
      await queryClient.invalidateQueries({ queryKey: queryKeys.projects });
      // 视觉圣经保存/重置后同步刷新自动推导回显。
      await queryClient.invalidateQueries({
        queryKey: ["projects", projectId, "visual-bible-preview"],
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const generateMutation = useMutation({
    mutationFn: ({
      chapterId,
      contentType,
    }: {
      chapterId: string;
      contentType: WritingTab;
    }) =>
      contentType === "analysis"
        ? api.analysis.generate(chapterId)
        : api.screenplay.generate(chapterId),
    onSuccess: async (result, { contentType }) => {
      void result;
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success(
        contentType === "analysis"
          ? "小说分析已进入任务队列"
          : "剧本生成已进入任务队列",
      );
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const saveMutation = useMutation({
    mutationFn: ({
      chapterId,
      status,
      contentType,
      content,
      expectedRevision,
      skipReview,
    }: {
      chapterId: string;
      status: "ready" | "confirmed";
      contentType: WritingTab;
      content: unknown;
      editRevision: number;
      expectedRevision?: number;
      skipReview?: boolean;
    }) =>
      contentType === "analysis"
        ? api.analysis.update(chapterId, {
            content_json: content,
            status,
          })
        : api.screenplay.update(chapterId, {
            content_json: content,
            status,
            ...(expectedRevision !== undefined
              ? { expected_revision: expectedRevision }
              : {}),
            ...(skipReview ? { skip_review: true } : {}),
          }),
    onSuccess: async (
      record,
      { chapterId, status, contentType, editRevision: submittedRevision },
    ) => {
      const queryKey =
        contentType === "analysis"
          ? queryKeys.analysis(chapterId)
          : queryKeys.screenplay(chapterId);
      const isCurrentChapter = activeChapterIdRef.current === chapterId;
      const hasNewerEdits =
        editRevision.current[contentType] !== submittedRevision;

      if (contentType === "screenplay") {
        // 本次自身保存成功已推进服务端修订号，后续继续保存须携带新修订号，避免自触发 409。
        loadedScreenplayRevision.current[chapterId] = record.revision;
      }

      if (isCurrentChapter) {
        hydratedVersion.current[contentType] = recordVersion(record);
        if (!hasNewerEdits) {
          if (contentType === "analysis") {
            setAnalysis(recordContent(record, {}));
            setAnalysisValid(true);
          } else {
            setScreenplay(
              screenplayContent(
                record as ContentRecord<ScreenplayContent>,
              ),
            );
          }
          setDirty((current) => ({ ...current, [contentType]: false }));
          setServerUpdateAvailable((current) => ({
            ...current,
            [contentType]: false,
          }));
        } else {
          setServerUpdateAvailable((current) => ({ ...current, [contentType]: true }));
        }
      }

      queryClient.setQueryData(queryKey, { data: record, missing: false });
      await queryClient.invalidateQueries({
        queryKey,
      });
      toast.success(
        status === "confirmed" && record.status === "confirmed"
          ? record.repair_rounds
            ? `已自动修正并复核通过，剧本已确认（${record.repair_rounds} 轮修正）`
            : "剧本已通过复核并确认"
          : "修改已保存",
      );
    },
    onError: async (error, { chapterId, contentType, status, editRevision: submittedRevision }) => {
      toast.error(formatError(error));
      if (contentType === "screenplay") {
        if (status === "confirmed") {
          const payload = error instanceof ApiError ? error.details : null;
          const saved = payload && typeof payload === "object" && "saved_screenplay" in payload
            ? payload.saved_screenplay as ContentRecord<ScreenplayContent> | undefined
            : undefined;
          if (saved?.chapter_id === chapterId && typeof saved.revision === "number") {
            queryClient.setQueryData(queryKeys.screenplay(chapterId), {
              data: saved, missing: false,
            });
            if (activeChapterIdRef.current === chapterId) {
              if (editRevision.current.screenplay === submittedRevision) {
                // 这是本次提交产生的修正稿；没有新编辑时接续它，重试使用新修订号。
                hydratedVersion.current.screenplay = recordVersion(saved);
                loadedScreenplayRevision.current[chapterId] = saved.revision;
                setScreenplay(screenplayContent(saved));
                setDirty((current) => ({ ...current, screenplay: false }));
                setServerUpdateAvailable((current) => ({ ...current, screenplay: false }));
              } else {
                setServerUpdateAvailable((current) => ({ ...current, screenplay: true }));
              }
            }
          }
        }
        // 无论是普通保存还是确认触发 409，都刷新剧本查询展示冲突状态并保留本地编辑。
        await queryClient.invalidateQueries({ queryKey: queryKeys.screenplay(chapterId) });
      }
    },
    onSettled: () => {
      saveInFlight.current = false;
    },
  });

  // 切换章节时：若存在未保存草稿，先保存到原章节，再重置本地草稿状态，
  // 避免把上一章内容串写到新章节。
  useEffect(() => {
    const previous = previousChapterIdRef.current;
    previousChapterIdRef.current = activeChapterId;
    if (!previous || previous === activeChapterId) return;
    // 未保存的「小说原文」存回原章节，避免切章静默丢稿（包含清空文本的合法修改）。
    if (chapterSourceDirty) {
      void api.chapters
        .update(previous, { source_text: chapterSourceRef.current })
        .then(() =>
          queryClient.invalidateQueries({ queryKey: ["chapters", activeProjectId] }),
        )
        .catch((error) =>
          toast.error(`章节正文保存失败：${formatError(error)}`),
        );
    }
    const tabsToSave: WritingTab[] = [];
    if (dirty.analysis) tabsToSave.push("analysis");
    if (dirty.screenplay) tabsToSave.push("screenplay");

    if (!saveInFlight.current) {
      for (const tab of tabsToSave) {
        // 切章自动保存仅保存未落库草稿，避免在离章后台触发重型剧本确认复核。
        saveMutation.mutate({
          chapterId: previous,
          status: "ready",
          contentType: tab,
          content: tab === "analysis" ? analysis : screenplay,
          editRevision: editRevision.current[tab],
          expectedRevision: tab === "screenplay"
            ? loadedScreenplayRevision.current[previous] ?? 0
            : undefined,
        });
      }
    }
    // 无论是否保存，都把本地草稿清空，防止旧章节内容残留显示在新章节上。
    setAnalysis({});
    setAnalysisValid(true);
    setScreenplay(emptyScreenplay);
    setDirty({ analysis: false, screenplay: false });
    setServerUpdateAvailable({ analysis: false, screenplay: false });
    setChapterSourceDirty(false);
    hydratedVersion.current = { analysis: "", screenplay: "" };
    // editRevision 保持单调递增（不归零），避免旧章节在途保存回调与新章节初值 0 撞号。
    // 该 effect 只在章节切换时运行，刻意不依赖 dirty/analysis/screenplay。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeChapterId]);

  const sceneMutation = useMutation({
    mutationFn: ({
      chapterId,
      sceneNo,
    }: {
      chapterId: string;
      sceneNo: number;
    }) => api.screenplay.regenerateScene(chapterId, sceneNo),
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success("单场重生成已进入任务队列");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const markDirty = (contentType: WritingTab) => {
    editRevision.current[contentType] += 1;
    setDirty((current) =>
      current[contentType] ? current : { ...current, [contentType]: true },
    );
  };

  const persistStylePrompt = async () => {
    if (!stylePromptDirty || stylePromptMutation.isPending) {
      return !stylePromptMutation.isPending;
    }
    try {
      await stylePromptMutation.mutateAsync({
        projectId: activeProjectId,
        value: stylePrompt,
      });
      return true;
    } catch (error) {
      // P2-2：画风持久化失败记 warn（toast 由 mutation onError 统一出），调用方据此中断保存。
      console.warn("统一画风保存失败：", error);
      return false;
    }
  };

  const saveCurrent = async (status: "ready" | "confirmed", skipReview = false) => {
    if (saveInFlight.current) return;
    saveInFlight.current = true;
    const sourceText = chapterSourceRef.current;
    const submission = {
      chapterId: activeChapterId,
      status,
      contentType: tab,
      content: tab === "analysis" ? analysis : screenplay,
      editRevision: editRevision.current[tab],
      expectedRevision: tab === "screenplay"
        ? loadedScreenplayRevision.current[activeChapterId] ?? 0
        : undefined,
      skipReview,
    };
    if (!(await persistStylePrompt())) {
      saveInFlight.current = false;
      return;
    }
    if (activeChapterIdRef.current !== submission.chapterId) {
      saveInFlight.current = false;
      return;
    }
    if (status === "confirmed" && chapterSourceRef.current !== sourceText) {
      toast.warning("正文已有新修改，请再次确认剧本以使用最新正文");
      saveInFlight.current = false;
      return;
    }
    if (status === "confirmed" && chapterSourceDirty) {
      try {
        await chapterSourceMutation.mutateAsync({ chapterId: submission.chapterId, sourceText });
        if (chapterSourceRef.current !== sourceText) {
          toast.warning("正文在保存期间又有修改，请再次确认剧本以使用最新正文");
          saveInFlight.current = false;
          return;
        }
      } catch {
        saveInFlight.current = false;
        return;
      }
    }
    if (activeChapterIdRef.current !== submission.chapterId) {
      saveInFlight.current = false;
      return;
    }
    saveMutation.mutate(submission);
  };

  const generateCurrent = async () => {
    const sourceText = chapterSourceRef.current;
    if (!(await persistStylePrompt())) return;
    if (activeChapterIdRef.current !== activeChapterId) return;
    if (chapterSourceRef.current !== sourceText) {
      toast.warning("正文已有新修改，请再次生成以使用最新正文");
      return;
    }
    if (chapterSourceDirty) {
      try {
        await chapterSourceMutation.mutateAsync({ chapterId: activeChapterId, sourceText });
        if (chapterSourceRef.current !== sourceText) {
          toast.warning("正文在保存期间又有修改，请再次生成以使用最新正文");
          return;
        }
      } catch {
        return;
      }
    }
    if (activeChapterIdRef.current !== activeChapterId) return;
    generateMutation.mutate({
      chapterId: activeChapterId,
      contentType: tab,
    });
  };

  const editScreenplay = (
    update: (current: ScreenplayContent) => ScreenplayContent,
  ) => {
    setScreenplay(update);
    markDirty("screenplay");
  };

  const updateScene = (
    index: number,
    patch: Partial<ScreenplayScene>,
  ) => {
    editScreenplay((current) => ({
      ...current,
      scenes: current.scenes.map((scene, sceneIndex) =>
        sceneIndex === index ? { ...scene, ...patch } : scene,
      ),
    }));
  };

  const moveScene = (index: number, direction: -1 | 1) => {
    editScreenplay((current) => {
      const next = [...current.scenes];
      const target = index + direction;
      if (target < 0 || target >= next.length) return current;
      [next[index], next[target]] = [next[target], next[index]];
      return {
        ...current,
        scenes: next.map((scene, sceneIndex) => ({
          ...scene,
          scene_no: sceneIndex + 1,
        })),
      };
    });
  };

  const keepLocalEdits = () => {
    hydratedVersion.current[tab] = recordVersion(currentRecord);
    if (tab === "screenplay") {
      loadedScreenplayRevision.current[activeChapterId] = currentRecord?.revision ?? 0;
    }
    setServerUpdateAvailable((current) => ({
      ...current,
      [tab]: false,
    }));
  };

  const loadServerVersion = () => {
    if (tab === "analysis") {
      setAnalysis(recordContent(analysisRecord, {}));
      setAnalysisValid(true);
    } else {
      setScreenplay(screenplayContent(screenplayRecord));
      loadedScreenplayRevision.current[activeChapterId] = screenplayRecord?.revision ?? 0;
    }
    hydratedVersion.current[tab] = recordVersion(currentRecord);
    setDirty((current) => ({ ...current, [tab]: false }));
    setServerUpdateAvailable((current) => ({
      ...current,
      [tab]: false,
    }));
  };

  const chapterSourceMutation = useMutation({
    mutationFn: ({ chapterId, sourceText }: { chapterId: string; sourceText: string }) =>
      api.chapters.update(chapterId, {
        source_text: sourceText,
      }),
    onSuccess: async (_, { chapterId, sourceText }) => {
      await queryClient.invalidateQueries({
        queryKey: ["chapters", activeProjectId],
      });
      if (activeChapterIdRef.current === chapterId && chapterSourceRef.current === sourceText) {
        setChapterSourceDirty(false);
      }
      toast.success("章节正文已保存");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  // —— 视觉圣经：自动推导 + 可编辑 ——
  const hasVisualBible = Boolean(
    activeProject?.visual_bible &&
      Object.keys(activeProject.visual_bible).length > 0,
  );
  // 自动推导预览：与回显块共用同一查询（React Query 共享缓存）。
  // 表单输入框用它回显「未手动设置的字段」的推导值，保存时不会误存。
  const visualBiblePreviewQuery = useQuery({
    queryKey: ["projects", activeProjectId, "visual-bible-preview"],
    queryFn: () => api.projects.visualBiblePreview(activeProjectId ?? ""),
    enabled: Boolean(activeProjectId),
    staleTime: 30_000,
  });
  const derivedPreview = visualBiblePreviewQuery.data?.derived;

  const editVisualBible = (
    update: (current: VisualBible) => VisualBible,
  ) => {
    setVisualBible((current) => update(current ?? {}));
    setVisualBibleDirty(true);
  };

  const editLine = (patch: Partial<NonNullable<VisualBible["line"]>>) =>
    editVisualBible((current) => ({
      ...current,
      line: { ...current.line, ...patch },
    }));
  const editColoring = (patch: Partial<NonNullable<VisualBible["coloring"]>>) =>
    editVisualBible((current) => ({
      ...current,
      coloring: { ...current.coloring, ...patch },
    }));
  const editShading = (patch: Partial<NonNullable<VisualBible["shading"]>>) =>
    editVisualBible((current) => ({
      ...current,
      shading: { ...current.shading, ...patch },
    }));
  const editMaterial = (patch: Partial<NonNullable<VisualBible["material"]>>) =>
    editVisualBible((current) => ({
      ...current,
      material: { ...current.material, ...patch },
    }));
  const editLighting = (patch: Partial<NonNullable<VisualBible["lighting"]>>) =>
    editVisualBible((current) => ({
      ...current,
      lighting: { ...current.lighting, ...patch },
    }));
  const editDepthOfField = (
    patch: Partial<NonNullable<VisualBible["depth_of_field"]>>,
  ) =>
    editVisualBible((current) => ({
      ...current,
      depth_of_field: { ...current.depth_of_field, ...patch },
    }));
  const editRealism = (patch: Partial<NonNullable<VisualBible["realism"]>>) =>
    editVisualBible((current) => ({
      ...current,
      realism: { ...current.realism, ...patch },
    }));

  const validateVisualBibleRealism = (draft: VisualBible | null) => {
    const invalid = (value: number | null | undefined) =>
      value !== null &&
      value !== undefined &&
      (Number.isNaN(value) || value < 0 || value > 1);
    if (invalid(draft?.realism?.character)) {
      toast.error("写实度·角色 必须是 0 到 1 之间的数值");
      return false;
    }
    if (invalid(draft?.realism?.environment)) {
      toast.error("写实度·环境 必须是 0 到 1 之间的数值");
      return false;
    }
    return true;
  };

  const saveVisualBible = async () => {
    if (visualBibleMutation.isPending) return;
    if (!validateVisualBibleRealism(visualBible)) return;
    const payload = compactVisualBible(visualBible);
    try {
      await visualBibleMutation.mutateAsync({
        projectId: activeProjectId,
        value: payload,
      });
      toast.success(payload ? "视觉圣经已保存" : "已重置为自动推导");
    } catch (error) {
      // 失败提示由 mutation 的 onError 统一处理；保留本地编辑等待重试。
      console.warn("视觉圣经保存失败：", error);
    }
  };

  const resetVisualBible = async () => {
    if (visualBibleMutation.isPending) return;
    try {
      await visualBibleMutation.mutateAsync({
        projectId: activeProjectId,
        value: null,
      });
      toast.success("已重置为自动推导");
    } catch (error) {
      // 失败提示由 mutation 处理；重置失败时恢复服务端值，避免界面与服务端状态不一致。
      console.warn("视觉圣经重置失败：", error);
      setVisualBible(activeProject?.visual_bible ?? null);
      setVisualBibleDirty(false);
    }
  };

  return (
    <ProjectRequired>
      <ChapterRequired>
      <div>
        <PageHeader
          eyebrow="Step 02 / Writing"
          title="剧本生成"
          description="生成剧本时会在后台自动完成小说分析，再使用本次分析结果生成结构化场次剧本。"
          actions={
            <>
              <ChapterSelector />
              {screenplayRecord &&
                (screenplayRecord.status === "confirmed" ||
                  screenplayRecord.status === "ready") &&
                activeProjectId &&
                activeChapterId &&
                navigate && (
                  <Button
                    variant="secondary"
                    onClick={() =>
                      navigate(`/audio/${activeProjectId}/${activeChapterId}`)
                    }
                  >
                    <Mic className="h-4 w-4" />
                    配音工作台
                  </Button>
                )}
              <Button
                busy={
                  stylePromptMutation.isPending ||
                  (generateMutation.isPending &&
                    generateMutation.variables?.chapterId === activeChapterId &&
                    generateMutation.variables.contentType === tab)
                }
                disabled={saveMutation.isPending || chapterSourceMutation.isPending}
                onClick={() => void generateCurrent()}
              >
                {hasCurrentContent ? (
                  <RefreshCw className="h-4 w-4" />
                ) : (
                  <WandSparkles className="h-4 w-4" />
                )}
                {hasCurrentContent ? "重新生成" : "开始生成"}
              </Button>
              <Button
                busy={
                  stylePromptMutation.isPending ||
                  (saveMutation.isPending &&
                    saveMutation.variables?.chapterId === activeChapterId &&
                    saveMutation.variables?.status === "ready" &&
                    saveMutation.variables.contentType === tab)
                }
                disabled={
                  saveMutation.isPending ||
                  stylePromptMutation.isPending ||
                  (tab === "analysis" && !analysisValid)
                }
                onClick={() => void saveCurrent("ready")}
              >
                <Save className="h-4 w-4" />
                保存
              </Button>
              {tab === "screenplay" && hasCurrentContent ? (
                <Button
                  variant="primary"
                  busy={
                    stylePromptMutation.isPending ||
                    (saveMutation.isPending &&
                      saveMutation.variables?.chapterId === activeChapterId &&
                      saveMutation.variables?.status === "confirmed" &&
                      saveMutation.variables.contentType === tab)
                  }
                  disabled={
                    saveMutation.isPending || stylePromptMutation.isPending ||
                    chapterSourceMutation.isPending || screenplayRecord?.status === "generating"
                  }
                  onClick={() => void saveCurrent("confirmed")}
                >
                  <CheckCircle className="h-4 w-4" />
                  {saveMutation.isPending && saveMutation.variables?.status === "confirmed"
                    ? "复核并自动修正中…"
                    : "确认剧本"}
                </Button>
              ) : null}
            </>
          }
        />

        <div className="mb-5 flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-black/[0.06] bg-paper/80 px-3.5 py-2 shadow-card dark:border-white/[0.08] dark:bg-[#11141B]/80">
          <Tabs
            value={tab}
            onChange={(value) => setTab(value as typeof tab)}
            items={[
              {
                value: "screenplay",
                label: "剧本生成",
                count: screenplay.scenes.length,
              },
            ]}
          />
          {currentRecord ? (
            <div className="flex items-center gap-2 pr-1">
              <StatusBadge status={
                tab === "screenplay" && currentRecord.status === "confirmed" &&
                (currentRecord.requires_source_review || dirty.screenplay || chapterSourceDirty)
                  ? "待复核"
                  : currentRecord.status
              } />
              <span className="font-mono text-xs text-muted">
                修订 R{currentRecord.revision}
              </span>
            </div>
          ) : null}
        </div>

        {chapterMissing && activeChapterId ? (
          <div className="mb-5">
            <EmptyState
              title="章节不存在或已删除"
              description="当前章节的内容读取返回 404（后端仅在章节缺失时抛 404，内容缺失会返回空记录）。请返回章节列表重新选择，或新建章节后再试。"
              action={
                <Button variant="primary" onClick={() => navigate("/project")}>
                  返回项目选择章节
                </Button>
              }
            />
          </div>
        ) : null}

        {stale ? (
          <div className="mb-5">
            <StaleNotice reason="小说正文已修改，当前文字结果基于旧来源。请核对后保留，或重新生成。" />
          </div>
        ) : null}

        {screenplayRecord?.status === "generating" ? (
          <div className="mb-5">
            {/* 同屏最多激活 1 组 BorderBeam：顶部全局任务条已点亮时此处静面降级 */}
            <SafeBorderBeam
              active={!hasGlobalBorderBeam}
              isDark={dark}
              size="md"
              colorVariant="ocean"
              className="rounded-2xl"
            >
              <div className="flex items-center gap-3 rounded-2xl border border-vermilion/20 bg-paper px-4 py-3 dark:border-vermilion/30 dark:bg-[#111520]">
                <SafeThinkingOrb state="searching" size={32} isDark={dark} />
                <div className="min-w-0 flex-1">
                  <p className="text-sm font-semibold text-ink">
                    AI 正在拆解章节剧情与场景对白…
                  </p>
                  <p className="mt-0.5 text-xs text-muted">
                    分析与剧本生成完成后会自动刷新，当前页面保持可阅读状态。
                  </p>
                </div>
              </div>
            </SafeBorderBeam>
          </div>
        ) : null}

        {tab === "screenplay" && screenplayRecord?.error ? (
          <div role="alert" className="mb-5 rounded-2xl border border-amber-300 p-4 text-sm">
            <p className="font-semibold">剧本尚未通过复核</p>
            <p className="mt-2 whitespace-pre-wrap">{screenplayRecord.error}</p>
            <p className="mt-2 text-muted">已保留待处理版本。请按问题核对原文和剧本，修正后再次确认；若只是复核服务临时失败，可直接重试。</p>
            <div className="mt-3 flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                variant="primary"
                busy={
                  saveMutation.isPending &&
                  saveMutation.variables?.status === "confirmed" &&
                  !saveMutation.variables?.skipReview
                }
                disabled={saveMutation.isPending || chapterSourceMutation.isPending}
                onClick={() => void saveCurrent("confirmed", false)}
              >
                重试复核并确认
              </Button>
              <Button
                size="sm"
                variant="secondary"
                busy={
                  saveMutation.isPending &&
                  saveMutation.variables?.status === "confirmed" &&
                  Boolean(saveMutation.variables?.skipReview)
                }
                disabled={saveMutation.isPending || chapterSourceMutation.isPending}
                onClick={() => void saveCurrent("confirmed", true)}
              >
                跳过复核强制确认
              </Button>
            </div>
          </div>
        ) : tab === "screenplay" && screenplayRecord?.requires_source_review ? (
          <p className="mb-5 text-sm text-muted">
            当前剧本需要复核。确认时会对照原文检查，自动修正发现的问题，通过后完成确认。
          </p>
        ) : null}

        {serverUpdateAvailable[tab] ? (
          <div
            role="alert"
            className="mb-5 flex flex-col gap-3 rounded-2xl border border-sky-200 bg-sky-50 px-4 py-4 sm:flex-row sm:items-center sm:justify-between dark:border-sky-500/25 dark:bg-sky-500/10"
          >
            <div>
              <h2 className="text-sm font-semibold text-sky-800 dark:text-sky-300">
                服务端已有新版本
              </h2>
              <p className="mt-1 text-xs leading-5 text-sky-700/80 dark:text-sky-300/80">
                后台任务已返回新结果。你的本地编辑仍保留，选择后再决定是否替换。
              </p>
            </div>
            <div className="flex shrink-0 flex-wrap gap-2">
              <Button size="sm" onClick={keepLocalEdits}>
                保留本地编辑
              </Button>
              <Button size="sm" variant="primary" onClick={loadServerVersion}>
                载入服务端版本
              </Button>
            </div>
          </div>
        ) : null}

        <div className="grid min-w-0 gap-6 xl:grid-cols-[minmax(300px,0.72fr)_minmax(0,1.55fr)]">
          <Card className="h-fit overflow-hidden xl:sticky xl:top-9">
            <div className="flex items-center justify-between border-b border-line px-5 py-4">
              <div>
                <h2 className="font-bold">小说原文</h2>
                <p className="mt-1 text-xs text-muted">
                  章节正文 · 修订 R{activeChapter?.source_revision ?? 0}
                </p>
              </div>
              <div className="flex items-center gap-3">
                <span className="text-xs text-muted">
                  {chapterSource.length.toLocaleString("zh-CN")} 字符
                </span>
                <Button
                  size="sm"
                  busy={chapterSourceMutation.isPending}
                  disabled={!chapterSourceDirty}
                  onClick={() => chapterSourceMutation.mutate({
                    chapterId: activeChapterId, sourceText: chapterSource,
                  })}
                >
                  <Save className="h-4 w-4" />
                  保存正文
                </Button>
              </div>
            </div>
            <Textarea
              rows={18}
              className="max-h-[70vh] resize-y rounded-none border-0 border-b border-line bg-transparent px-5 py-5 text-sm leading-7 text-ink dark:bg-transparent"
              value={chapterSource}
              placeholder="粘贴本章小说原文…"
              onChange={(event) => {
                setChapterSource(event.target.value);
                setChapterSourceDirty(true);
              }}
            />
          </Card>

          <div className="min-w-0">
            {tab === "analysis" ? (
              <>
                {analysisQuery.isLoading ? (
                  <LoadingState label="正在读取小说分析…" />
                ) : null}
                {analysisQuery.error ? (
                  <ErrorState
                    message={formatError(analysisQuery.error)}
                    onRetry={() => void analysisQuery.refetch()}
                  />
                ) : null}
                {!analysisQuery.isLoading && !analysisQuery.error ? (
                  <Card className="p-5 sm:p-6">
                    {!analysisRecord &&
                    Object.keys((analysis as Record<string, unknown>) || {})
                      .length === 0 ? (
                      <EmptyState
                        compact
                        title="还没有小说分析"
                        description="启动文字任务后，结构化结果会自动回填；任务失败不会覆盖你已保存的内容。"
                        action={
                          <Button
                            variant="primary"
                            busy={
                              stylePromptMutation.isPending ||
                              (generateMutation.isPending &&
                                generateMutation.variables?.chapterId ===
                                  activeChapterId &&
                                generateMutation.variables.contentType === tab)
                            }
                            onClick={() => void generateCurrent()}
                          >
                            生成小说分析
                          </Button>
                        }
                      />
                    ) : (
                      <JsonEditor
                        key={activeProjectId}
                        label="故事概述、人物关系、剧情结构与制作风险"
                        value={analysis}
                        onChange={(value) => {
                          setAnalysis(value);
                          markDirty("analysis");
                        }}
                        onValidityChange={(valid) => {
                          setAnalysisValid(valid);
                          if (!valid) markDirty("analysis");
                        }}
                        rows={28}
                      />
                    )}
                    {analysisRecord?.error ? (
                      <p className="mt-4 rounded-xl border border-red-200 bg-red-50 p-3 text-xs leading-5 text-red-700 dark:border-red-500/25 dark:bg-red-500/10 dark:text-red-300">
                        {analysisRecord.error}
                      </p>
                    ) : null}
                  </Card>
                ) : null}
              </>
            ) : (
              <>
                {screenplayQuery.isLoading ? (
                  <LoadingState label="正在读取剧本…" />
                ) : null}
                {screenplayQuery.error ? (
                  <ErrorState
                    message={formatError(screenplayQuery.error)}
                    onRetry={() => void screenplayQuery.refetch()}
                  />
                ) : null}
                {!screenplayQuery.isLoading && !screenplayQuery.error ? (
                  <div className="space-y-4">
                    <Card className="space-y-5 p-5 sm:p-6">
                      <div>
                        <Label htmlFor="style-prompt">统一画风 STYLE_ANCHOR</Label>
                        <Textarea
                          id="style-prompt"
                          value={stylePrompt}
                          rows={4}
                          placeholder="描述整个项目唯一且稳定的画面语言…"
                          onChange={(event) => {
                            setStylePrompt(event.target.value);
                            setStylePromptDirty(true);
                          }}
                        />
                        <p className="mt-2 text-xs leading-5 text-muted">
                          该画风会编译进所有素材图、关键帧和视频提示词。
                        </p>
                      </div>
                      <div className="border-t border-line pt-4">
                        <button
                          type="button"
                          aria-expanded={visualBibleOpen}
                          onClick={() => setVisualBibleOpen((open) => !open)}
                          className="flex w-full cursor-pointer items-center justify-between gap-3 rounded-2xl border border-black/[0.06] bg-black/[0.02] px-4 py-3 text-left transition hover:bg-black/[0.04] dark:border-white/10 dark:bg-white/5 dark:hover:bg-white/[0.08]"
                        >
                          <span className="flex items-center gap-2">
                            <span className="text-sm font-bold">
                              视觉圣经 VisualBible
                            </span>
                            {hasVisualBible ? (
                              <Badge className="border-green-200 bg-green-50 text-green-700 dark:border-green-500/25 dark:bg-green-500/10 dark:text-green-300">
                                已自定义
                              </Badge>
                            ) : (
                              <Badge>自动推导</Badge>
                            )}
                          </span>
                          <ChevronDown
                            className={`h-4 w-4 shrink-0 text-muted transition-transform ${
                              visualBibleOpen ? "rotate-180" : ""
                            }`}
                          />
                        </button>
                        {visualBibleOpen ? (
                          <div className="mt-4 space-y-5">
                            <p className="text-xs leading-5 text-muted">
                              结构化画风规范会编译进素材图、关键帧与视频提示词；输入框显示当前画风的自动推导值，手动修改并保存后才会覆盖推导。
                            </p>
                            {!hasVisualBible && activeProjectId ? (
                              <VisualBibleDerivedPreview projectId={activeProjectId} />
                            ) : null}
                            <VisualBibleSection title="线条 line">
                              <VisualBibleText
                                id="vb-line-type"
                                label="类型 type"
                                value={
                                  visualBible?.line?.type ??
                                  derivedPreview?.line?.type ??
                                  ""
                                }
                                placeholder="如：粗笔焦墨"
                                onChange={(value) => editLine({ type: value })}
                              />
                              <VisualBibleText
                                id="vb-line-thickness"
                                label="粗细 thickness"
                                value={
                                  visualBible?.line?.thickness ??
                                  derivedPreview?.line?.thickness ??
                                  ""
                                }
                                onChange={(value) =>
                                  editLine({ thickness: value })
                                }
                              />
                              <VisualBibleText
                                id="vb-line-continuity"
                                label="连贯性 continuity"
                                value={
                                  visualBible?.line?.continuity ??
                                  derivedPreview?.line?.continuity ??
                                  ""
                                }
                                onChange={(value) =>
                                  editLine({ continuity: value })
                                }
                              />
                            </VisualBibleSection>
                            <VisualBibleSection title="上色 coloring">
                              <VisualBibleText
                                id="vb-coloring-method"
                                label="方法 method"
                                value={
                                  visualBible?.coloring?.method ??
                                  derivedPreview?.coloring?.method ??
                                  ""
                                }
                                onChange={(value) =>
                                  editColoring({ method: value })
                                }
                              />
                              <VisualBibleText
                                id="vb-coloring-saturation"
                                label="饱和度 saturation"
                                value={
                                  visualBible?.coloring?.saturation ??
                                  derivedPreview?.coloring?.saturation ??
                                  ""
                                }
                                onChange={(value) =>
                                  editColoring({ saturation: value })
                                }
                              />
                              <VisualBibleText
                                id="vb-coloring-color-count"
                                label="色彩数量 color_count"
                                value={
                                  visualBible?.coloring?.color_count ??
                                  derivedPreview?.coloring?.color_count ??
                                  ""
                                }
                                onChange={(value) =>
                                  editColoring({ color_count: value })
                                }
                              />
                            </VisualBibleSection>
                            <VisualBibleSection title="明暗 shading">
                              <VisualBibleText
                                id="vb-shading-method"
                                label="方法 method"
                                value={
                                  visualBible?.shading?.method ??
                                  derivedPreview?.shading?.method ??
                                  ""
                                }
                                onChange={(value) =>
                                  editShading({ method: value })
                                }
                              />
                              <VisualBibleText
                                id="vb-shading-gradient"
                                label="渐变 gradient"
                                value={
                                  visualBible?.shading?.gradient ??
                                  derivedPreview?.shading?.gradient ??
                                  ""
                                }
                                onChange={(value) =>
                                  editShading({ gradient: value })
                                }
                              />
                              <VisualBibleTriState
                                id="vb-shading-realistic"
                                label="写实明暗 realistic_shading"
                                value={
                                  visualBible?.shading?.realistic_shading ??
                                  derivedPreview?.shading?.realistic_shading ??
                                  null
                                }
                                onChange={(value) =>
                                  editShading({ realistic_shading: value })
                                }
                              />
                            </VisualBibleSection>
                            <VisualBibleSection title="材质 material">
                              <VisualBibleText
                                id="vb-material-method"
                                label="方法 method"
                                value={
                                  visualBible?.material?.method ??
                                  derivedPreview?.material?.method ??
                                  ""
                                }
                                onChange={(value) =>
                                  editMaterial({ method: value })
                                }
                              />
                              <VisualBibleTriState
                                id="vb-material-pbr"
                                label="PBR pbr"
                                value={
                                  visualBible?.material?.pbr ??
                                  derivedPreview?.material?.pbr ??
                                  null
                                }
                                onChange={(value) => editMaterial({ pbr: value })}
                              />
                              <VisualBibleTriState
                                id="vb-material-reflection"
                                label="摄影级反射 photographic_reflection"
                                value={
                                  visualBible?.material
                                    ?.photographic_reflection ??
                                  derivedPreview?.material
                                    ?.photographic_reflection ??
                                  null
                                }
                                onChange={(value) =>
                                  editMaterial({
                                    photographic_reflection: value,
                                  })
                                }
                              />
                            </VisualBibleSection>
                            <VisualBibleSection title="光照 lighting">
                              <VisualBibleText
                                id="vb-lighting-realism"
                                label="写实度 realism"
                                value={
                                  visualBible?.lighting?.realism ??
                                  derivedPreview?.lighting?.realism ??
                                  ""
                                }
                                onChange={(value) =>
                                  editLighting({ realism: value })
                                }
                              />
                              <VisualBibleTriState
                                id="vb-lighting-volumetric"
                                label="体积光 volumetric"
                                value={
                                  visualBible?.lighting?.volumetric ??
                                  derivedPreview?.lighting?.volumetric ??
                                  null
                                }
                                onChange={(value) =>
                                  editLighting({ volumetric: value })
                                }
                              />
                              <VisualBibleTriState
                                id="vb-lighting-glow"
                                label="电影级辉光 cinematic_glow"
                                value={
                                  visualBible?.lighting?.cinematic_glow ??
                                  derivedPreview?.lighting?.cinematic_glow ??
                                  null
                                }
                                onChange={(value) =>
                                  editLighting({ cinematic_glow: value })
                                }
                              />
                            </VisualBibleSection>
                            <VisualBibleSection title="景深 depth_of_field">
                              <VisualBibleTriState
                                id="vb-dof-enabled"
                                label="启用 enabled"
                                value={
                                  visualBible?.depth_of_field?.enabled ??
                                  derivedPreview?.depth_of_field?.enabled ??
                                  null
                                }
                                onChange={(value) =>
                                  editDepthOfField({ enabled: value })
                                }
                              />
                            </VisualBibleSection>
                            <VisualBibleSection title="写实度 realism">
                              <VisualBibleNumber
                                id="vb-realism-character"
                                label="角色 character（0-1）"
                                value={
                                  visualBible?.realism?.character ??
                                  derivedPreview?.realism?.character ??
                                  null
                                }
                                onChange={(value) =>
                                  editRealism({ character: value })
                                }
                              />
                              <VisualBibleNumber
                                id="vb-realism-environment"
                                label="环境 environment（0-1）"
                                value={
                                  visualBible?.realism?.environment ??
                                  derivedPreview?.realism?.environment ??
                                  null
                                }
                                onChange={(value) =>
                                  editRealism({ environment: value })
                                }
                              />
                            </VisualBibleSection>
                            <VisualBibleSection title="质感与禁用风格 texture / forbidden_styles">
                              <VisualBibleText
                                id="vb-texture"
                                label="质感 texture"
                                value={
                                  visualBible?.texture ??
                                  derivedPreview?.texture ??
                                  ""
                                }
                                placeholder="如：宣纸颗粒、绢本质感"
                                onChange={(value) =>
                                  editVisualBible((current) => ({
                                    ...current,
                                    texture: value,
                                  }))
                                }
                              />
                              <div>
                                <Label htmlFor="vb-forbidden-styles">
                                  禁用风格 forbidden_styles（逗号或顿号分隔）
                                </Label>
                                <DelimitedInput
                                  id="vb-forbidden-styles"
                                  value={
                                    visualBible?.forbidden_styles ??
                                    derivedPreview?.forbidden_styles ??
                                    []
                                  }
                                  placeholder="如：低多边形、赛博朋克"
                                  onChange={(items) =>
                                    editVisualBible((current) => ({
                                      ...current,
                                      forbidden_styles: items,
                                    }))
                                  }
                                />
                              </div>
                            </VisualBibleSection>
                            <div className="flex flex-wrap gap-2 border-t border-line pt-4">
                              <Button
                                variant="ghost"
                                busy={visualBibleMutation.isPending}
                                onClick={() => void resetVisualBible()}
                              >
                                重置为自动推导
                              </Button>
                              <Button
                                variant="primary"
                                busy={visualBibleMutation.isPending}
                                onClick={() => void saveVisualBible()}
                              >
                                <Save className="h-4 w-4" />
                                保存视觉圣经
                              </Button>
                            </div>
                          </div>
                        ) : null}
                      </div>
                      <div className="grid gap-4 sm:grid-cols-2">
                        <div>
                          <Label htmlFor="screenplay-title">剧本标题</Label>
                          <Input
                            id="screenplay-title"
                            value={screenplay.title || ""}
                            onChange={(event) =>
                              editScreenplay((current) => ({
                                ...current,
                                title: event.target.value,
                              }))
                            }
                          />
                        </div>
                        <div>
                          <Label htmlFor="screenplay-logline">一句话梗概</Label>
                          <Input
                            id="screenplay-logline"
                            value={screenplay.logline || ""}
                            onChange={(event) =>
                              editScreenplay((current) => ({
                                ...current,
                                logline: event.target.value,
                              }))
                            }
                          />
                        </div>
                      </div>
                    </Card>

                    {!screenplay.scenes.length ? (
                      <EmptyState
                        title="还没有剧本场次"
                        description="可以整体生成剧本，也可以先手工添加一个场次再逐步完善。"
                        action={
                          <div className="flex flex-wrap justify-center gap-2">
                            <Button
                              variant="primary"
                              busy={
                                stylePromptMutation.isPending ||
                                (generateMutation.isPending &&
                                  generateMutation.variables?.chapterId ===
                                    activeChapterId &&
                                  generateMutation.variables.contentType === tab)
                              }
                              onClick={() => void generateCurrent()}
                            >
                              生成完整剧本
                            </Button>
                            <Button
                              onClick={() =>
                                editScreenplay((current) => ({
                                  ...current,
                                  scenes: [
                                    {
                                      scene_no: 1,
                                      scene_name: "新场次",
                                      characters: [],
                                      props: [],
                                      source_refs: [],
                                      dialogue: [],
                                      narration: [],
                                      target_duration_sec: 15,
                                    },
                                  ],
                                }))
                              }
                            >
                              手工添加场次
                            </Button>
                          </div>
                        }
                      />
                    ) : null}

                    {screenplay.scenes.map((scene, index) => (
                      <Card key={`${scene.scene_no}-${index}`} className="overflow-hidden">
                        <details open={index === 0}>
                          <summary className="flex cursor-pointer list-none items-center gap-3 px-5 py-4 hover:bg-black/[0.025]">
                            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-ink text-xs font-bold text-white dark:bg-white dark:text-black">
                              {String(scene.scene_no).padStart(2, "0")}
                            </span>
                            <div className="min-w-0 flex-1">
                              <h3 className="truncate font-bold">
                                {scene.scene_name || "未命名场次"}
                              </h3>
                              <p className="mt-0.5 truncate text-xs text-muted">
                                {(scene.characters || []).join("、") || "尚未填写人物"}
                              </p>
                            </div>
                            <ChevronDown className="h-4 w-4 text-muted" />
                          </summary>
                          <div className="space-y-5 border-t border-line px-5 py-5 sm:px-6">
                            <div className="grid gap-4 sm:grid-cols-2">
                              <div>
                                <Label>场景名称</Label>
                                <Input
                                  value={scene.scene_name}
                                  onChange={(event) =>
                                    updateScene(index, {
                                      scene_name: event.target.value,
                                    })
                                  }
                                />
                              </div>
                              <div>
                                <Label>时间与天气</Label>
                                <Input
                                  value={scene.time_weather || ""}
                                  onChange={(event) =>
                                    updateScene(index, {
                                      time_weather: event.target.value,
                                    })
                                  }
                                />
                              </div>
                              <div className="sm:col-span-2">
                                <Label>出场人物（用顿号或逗号分隔）</Label>
                                <DelimitedInput
                                  value={scene.characters || []}
                                  onChange={(items) =>
                                    updateScene(index, { characters: items })
                                  }
                                />
                              </div>
                              <div>
                                <Label>关键物品（用顿号或逗号分隔）</Label>
                                <DelimitedInput
                                  value={scene.props || []}
                                  onChange={(items) =>
                                    updateScene(index, { props: items })
                                  }
                                />
                              </div>
                              <div>
                                <Label>目标时长（秒）</Label>
                                <Input
                                  type="number"
                                  min={15}
                                  max={600}
                                  value={scene.target_duration_sec || 15}
                                  onChange={(event) =>
                                    updateScene(index, {
                                      target_duration_sec: Math.max(
                                        15,
                                        Math.min(600, Number(event.target.value) || 15),
                                      ),
                                    })
                                  }
                                />
                              </div>
                              <div className="sm:col-span-2">
                                <Label>原文段落编号（用顿号或逗号分隔）</Label>
                                <DelimitedInput
                                  value={scene.source_refs || []}
                                  onChange={(items) =>
                                    updateScene(index, { source_refs: items })
                                  }
                                />
                              </div>
                              <div className="sm:col-span-2">
                                <Label>场次目标</Label>
                                <Textarea
                                  rows={2}
                                  value={scene.objective || ""}
                                  onChange={(event) =>
                                    updateScene(index, {
                                      objective: event.target.value,
                                    })
                                  }
                                />
                              </div>
                              <div className="sm:col-span-2">
                                <Label>人物动作与画面叙事</Label>
                                <Textarea
                                  rows={4}
                                  value={scene.action || ""}
                                  onChange={(event) =>
                                    updateScene(index, {
                                      action: event.target.value,
                                    })
                                  }
                                />
                              </div>
                              <div>
                                <Label>情绪</Label>
                                <Input
                                  value={scene.emotion || ""}
                                  onChange={(event) =>
                                    updateScene(index, {
                                      emotion: event.target.value,
                                    })
                                  }
                                />
                              </div>
                              <div>
                                <Label>下一场衔接</Label>
                                <Input
                                  value={scene.transition_to_next || ""}
                                  onChange={(event) =>
                                    updateScene(index, {
                                      transition_to_next: event.target.value,
                                    })
                                  }
                                />
                              </div>
                              <div>
                                <Label>对白（每行一条）</Label>
                                <BufferedLinesTextarea
                                  rows={5}
                                  value={(scene.dialogue || [])
                                    .map((item) => {
                                      if (typeof item === "string") return item;
                                      const speaker = String(
                                        item.speaker || item.character || "",
                                      ).trim();
                                      const text = String(
                                        item.text || item.content || item.line || "",
                                      );
                                      return speaker ? `${speaker}：${text}` : text;
                                    })
                                    .join("\n")}
                                  onChange={(raw) =>
                                    updateScene(index, {
                                      dialogue: raw
                                        .split("\n")
                                        .filter((line) => line.trim())
                                        .map((line) => parseDialogueLine(line)),
                                    })
                                  }
                                />
                              </div>
                              <div>
                                <Label>旁白（每行一条）</Label>
                                <BufferedLinesTextarea
                                  rows={5}
                                  value={(scene.narration || []).join("\n")}
                                  onChange={(raw) =>
                                    updateScene(index, {
                                      narration: raw
                                        .split("\n")
                                        .filter((line) => line.trim()),
                                    })
                                  }
                                />
                              </div>
                            </div>
                            <div className="flex flex-wrap justify-between gap-2 border-t border-line pt-4">
                              <div className="flex gap-1">
                                <Button
                                  size="icon"
                                  variant="ghost"
                                  disabled={index === 0}
                                  aria-label="场次上移"
                                  onClick={() => moveScene(index, -1)}
                                >
                                  <ChevronUp className="h-4 w-4" />
                                </Button>
                                <Button
                                  size="icon"
                                  variant="ghost"
                                  disabled={index === screenplay.scenes.length - 1}
                                  aria-label="场次下移"
                                  onClick={() => moveScene(index, 1)}
                                >
                                  <ChevronDown className="h-4 w-4" />
                                </Button>
                                <Button
                                  variant="ghost"
                                  size="sm"
                                  busy={
                                    sceneMutation.isPending &&
                                    sceneMutation.variables?.chapterId ===
                                      activeChapterId &&
                                    sceneMutation.variables.sceneNo ===
                                      scene.scene_no
                                  }
                                  onClick={() =>
                                    sceneMutation.mutate({
                                      chapterId: activeChapterId,
                                      sceneNo: scene.scene_no,
                                    })
                                  }
                                >
                                  <RefreshCw className="h-4 w-4" />
                                  重生成本场
                                </Button>
                              </div>
                              <Button
                                variant="ghost"
                                size="sm"
                                className="text-[#c93c30] dark:text-red-400"
                                onClick={() =>
                                  editScreenplay((current) => ({
                                    ...current,
                                    scenes: current.scenes
                                      .filter((_, sceneIndex) => sceneIndex !== index)
                                      .map((item, sceneIndex) => ({
                                        ...item,
                                        scene_no: sceneIndex + 1,
                                      })),
                                  }))
                                }
                              >
                                <Trash2 className="h-4 w-4" />
                                删除场次
                              </Button>
                            </div>
                          </div>
                        </details>
                      </Card>
                    ))}

                    {screenplay.scenes.length ? (
                      <Button
                        className="w-full border-dashed"
                        onClick={() =>
                          editScreenplay((current) => ({
                            ...current,
                            scenes: [
                              ...current.scenes,
                              {
                                scene_no: current.scenes.length + 1,
                                scene_name: "新场次",
                                characters: [],
                                props: [],
                                source_refs: [],
                                dialogue: [],
                                narration: [],
                                target_duration_sec: 15,
                              },
                            ],
                          }))
                        }
                      >
                        <Plus className="h-4 w-4" />
                        添加场次
                      </Button>
                    ) : null}
                  </div>
                ) : null}
              </>
            )}
          </div>
        </div>
      </div>
      </ChapterRequired>
    </ProjectRequired>
  );
}
