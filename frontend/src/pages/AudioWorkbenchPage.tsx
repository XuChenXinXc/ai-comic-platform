import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router";
import { toast } from "sonner";
import { api, queryKeys, resolveMediaUrl } from "../api/client";
import { ConfirmModal } from "../components/confirm-modal";
import { SafeVoiceBeam } from "../components/libraries/libraries-dev/safe-ai-visuals";
import { SlidingNumber } from "../components/libraries/motion-primitives/sliding-number";
import { PageHeader } from "../components/status";
import { Button, Modal } from "../components/ui";
import { useJobPolling } from "../hooks/use-job-polling";
import { useOptionalProject } from "../hooks/use-project";
import { useTheme } from "../hooks/use-theme";
import { formatError } from "../lib/utils";
import type { Chapter, ApiProvider } from "../types/api";

interface Dialogue {
  shot_id?: string;
  shot_no: number;
  dialogue_line_id?: string;
  line_order?: number;
  speaker: string;
  text: string;
}

interface ShotAudio {
  id: string;
  shot_id: string;
  dialogue_line_id?: string | null;
  line_order?: number;
  speaker_name?: string;
  dialogue_text: string;
  voice_id: string;
  file_path: string | null;
  media_url?: string | null;
  duration_sec: number | null;
  status: string;
  error?: string | null;
}

function dialogueLineKey(dialogue: Dialogue, index?: number): string {
  if (dialogue.dialogue_line_id) return dialogue.dialogue_line_id;
  return index !== undefined ? `shot:${dialogue.shot_no}:${index}` : `shot:${dialogue.shot_no}`;
}

interface EdgeTTSVoice {
  name: string;
  display_name: string;
  gender: string;
  description: string;
}

const OPENAI_VOICES = [
  { id: "alloy", name: "Alloy（中性）" },
  { id: "echo", name: "Echo（男性）" },
  { id: "fable", name: "Fable（英式男性）" },
  { id: "onyx", name: "Onyx（低沉男性）" },
  { id: "nova", name: "Nova（女性）" },
  { id: "shimmer", name: "Shimmer（柔和女性）" },
];

// 过滤映射中的空键/空值/非字符串项，保证写入服务端的键值均为非空字符串。
function sanitizeVoiceMapping(mapping: Record<string, string>): Record<string, string> {
  const next: Record<string, string> = {};
  for (const [speaker, voice] of Object.entries(mapping)) {
    if (speaker && typeof voice === "string" && voice) {
      next[speaker] = voice;
    }
  }
  return next;
}

export default function AudioWorkbenchPage() {
  const navigate = useNavigate();
  const { projectId, chapterId } = useParams<{ projectId: string; chapterId: string }>();
  // 组件挂载状态：卸载后停止批量生成循环与状态更新，避免对已卸载组件 setState。
  const mountedRef = useRef(true);
  // 章节实时镜像：在途生成/删除响应落地前校验章节未变，
  // 防止切换到新章节后把旧章节结果写入同名分镜。
  const chapterIdRef = useRef(chapterId);
  chapterIdRef.current = chapterId;
  // 响应落地守卫：组件仍挂载且章节未切换时才允许写入状态。
  const canCommit = () => mountedRef.current && chapterIdRef.current === chapterId;
  // Query 真源：对话/章节配音/音频配置纳入 React Query，
  // 配音终态靠 useJobPolling 的 audios/dialogues 前缀失效刷新。
  const queryClient = useQueryClient();
  const { dark } = useTheme();
  const projectCtx = useOptionalProject();
  const activeProjectId = projectCtx?.activeProjectId ?? "";
  // AppShell 已对 activeProjectId 轮询；仅在跨项目直达链接或独立渲染时补挂本页轮询，避免双倍请求。
  useJobPolling(projectId && projectId !== activeProjectId ? projectId : "");
  const dialoguesQuery = useQuery({
    queryKey: queryKeys.dialogues(chapterId ?? ""),
    queryFn: () => api.audio.extractDialogues(chapterId!),
    enabled: Boolean(chapterId),
  });
  const chapterAudiosQuery = useQuery({
    queryKey: queryKeys.audios(chapterId ?? ""),
    queryFn: () => api.audio.getChapterAudios(chapterId!),
    enabled: Boolean(chapterId),
    // 兜底轮询：有非终态配音时每 2s 刷新；无 pending 时停轮询。
    // 终态以 useJobPolling 的前缀失效为准，此处只做低频兜底。
    refetchInterval: (query) => {
      const items = query.state.data ?? [];
      return items.some(
        (item) =>
          (item.audio && !["completed", "failed"].includes(item.audio.status)) ||
          (item.line_audios ?? []).some(
            (line) => !["completed", "failed"].includes(line.status),
          ),
      )
        ? 2_000
        : false;
    },
  });
  const audioConfigQuery = useQuery({
    queryKey: queryKeys.audioConfig(projectId ?? ""),
    queryFn: () => api.audio.getConfig(projectId!),
    enabled: Boolean(projectId),
    // 配置缺失时后端返回默认配置（200），不抛错；仅网络/服务端错误走 error。
    retry: 1,
  });
  const dialogues = useMemo(
    () => dialoguesQuery.data ?? [],
    [dialoguesQuery.data],
  );
  const { audioStatus, shotsWithLineAudios } = useMemo(() => {
    const acc: Record<string, ShotAudio> = {};
    const lineShots = new Set<number>();
    for (const item of chapterAudiosQuery.data ?? []) {
      const lineAudios = item.line_audios ?? [];
      if (lineAudios.length > 0) {
        lineShots.add(item.shot_no);
        for (const lineAudio of lineAudios) {
          if (lineAudio.dialogue_line_id) {
            acc[lineAudio.dialogue_line_id] = {
              ...lineAudio,
              shot_id: lineAudio.shot_id || item.shot_id,
            };
          }
        }
      }
      if (item.audio) {
        acc[`shot:${item.shot_no}`] = { ...item.audio, shot_id: item.shot_id };
      }
    }
    return { audioStatus: acc, shotsWithLineAudios: lineShots };
  }, [chapterAudiosQuery.data]);
  // 对话提取失败（如剧本未生成）沿用旧加载提示口径：alert + 返回剧本页指引。
  const dialoguesError = dialoguesQuery.error
    ? formatError(dialoguesQuery.error)
    : null;
  const [chapter, setChapter] = useState<Chapter | null>(null);
  const [ttsProviders, setTtsProviders] = useState<ApiProvider[]>([]);
  const [edgeTTSVoices, setEdgeTTSVoices] = useState<EdgeTTSVoice[]>([]);
  const [edgeVoicesLoaded, setEdgeVoicesLoaded] = useState(false);
  const [ttsMode, setTtsMode] = useState<"edge" | "provider">("edge"); // 默认使用 Edge TTS
  const [selectedProvider, setSelectedProvider] = useState<string>("");
  const [voiceMapping, setVoiceMapping] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(false);
  const [generating, setGenerating] = useState<Set<string>>(new Set());
  const [batchProgress, setBatchProgress] = useState<{ done: number; total: number } | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [confirmDeleteDialogue, setConfirmDeleteDialogue] = useState<{
    dialogue: Dialogue;
    audioId: string;
  } | null>(null);
  // 批量生成结果面板（失败/跳过明细较长时用 Modal 展示）
  const [batchResult, setBatchResult] = useState<{ summary: string; details: string[] } | null>(null);

  const resolveDialogueAudio = (dialogue: Dialogue): ShotAudio | undefined => {
    if (dialogue.dialogue_line_id && audioStatus[dialogue.dialogue_line_id]) {
      return audioStatus[dialogue.dialogue_line_id];
    }
    if (!shotsWithLineAudios.has(dialogue.shot_no)) {
      return audioStatus[`shot:${dialogue.shot_no}`];
    }
    return undefined;
  };

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // 非终态配音的刷新由 chapterAudiosQuery 的 refetchInterval 兜底
  // （有 pending 时 2s，无 pending 时停），终态靠 useJobPolling 前缀失效。
  // 此处不再自建 setInterval，避免与 Query 轮询双轨。

  // 章节/Provider/Edge声音仍走轻量 effect（无专用 queryKey，不纳入任务失效域）；
  // dialogues/audios/audio-config 已是 Query 真源，此处只消费 Query 数据派生音色映射。
  useEffect(() => {
    if (!projectId || !chapterId) return;
    // 竞态防护：切换章节/卸载后丢弃旧响应，避免旧章节数据覆盖新章节。
    let cancelled = false;
    setLoadError(null);
    setEdgeVoicesLoaded(false);
    setGenerating(new Set());
    setLoading(false);
    setBatchProgress(null);
    Promise.all([
      api.chapters.get(chapterId),
      api.providers.list("tts"),
      api.audio.getEdgeTTSVoices(),
    ]).then(([chapterData, providersData, edgeVoicesData]) => {
      if (cancelled) return;
      setChapter(chapterData);
      setTtsProviders(providersData);
      setEdgeTTSVoices(edgeVoicesData);
      setEdgeVoicesLoaded(true);
    }).catch((error) => {
      if (cancelled) return;
      console.error(error);
      setEdgeVoicesLoaded(true);
      setLoadError(formatError(error));
    });
    return () => {
      cancelled = true;
    };
  }, [projectId, chapterId]);

  // 音色映射派生：dialogues + edgeVoices + audioConfig 三者就绪后计算默认值，
  // 服务端映射覆盖默认；用户手动修改后以本地 voiceMapping 为准（dirty 守卫）。
  const [voiceMappingDirty, setVoiceMappingDirty] = useState(false);
  const configData = audioConfigQuery.data;
  const edgeVoicesData = edgeTTSVoices;
  const providersData = ttsProviders;
  useEffect(() => {
    if (voiceMappingDirty) return;
    if (!projectId || !configData || dialoguesQuery.isPending || !edgeVoicesLoaded) {
      return;
    }
    if (configData.tts_provider_id) {
      setSelectedProvider(configData.tts_provider_id);
      setTtsMode("provider");
    } else {
      setTtsMode("edge");
      if (providersData.length > 0) {
        setSelectedProvider((current) => current || providersData[0].id);
      }
    }

    // 为每个说话人设置默认音色（dialogues 即 dialoguesQuery.data 的 memo 别名）
    const uniqueSpeakers = Array.from(new Set(dialogues.map(d => d.speaker)));
    const defaultMapping: Record<string, string> = {};

    // 根据模式设置默认音色
    if (edgeVoicesData.length > 0 && !configData.tts_provider_id) {
      // 优先使用 Edge TTS
      uniqueSpeakers.forEach((speaker, idx) => {
        defaultMapping[speaker] = `edge-tts:${edgeVoicesData[idx % edgeVoicesData.length].name}`;
      });
    } else {
      // 回退到 OpenAI 音色
      uniqueSpeakers.forEach((speaker, idx) => {
        defaultMapping[speaker] = OPENAI_VOICES[idx % OPENAI_VOICES.length].id;
      });
    }

    // 恢复服务端持久化的音色映射（覆盖默认值）
    for (const [speaker, voice] of Object.entries(configData.voice_mapping || {})) {
      if (typeof voice === "string" && voice) {
        defaultMapping[speaker] = voice;
      }
    }

    // 一次性迁移旧版 localStorage 音色映射：服务端映射为空且本地有值时写入服务端，成功后删除本地键。
    const legacyMappingRaw = localStorage.getItem(`audio-voice-mapping-${projectId}`);
    if (legacyMappingRaw && Object.keys(configData.voice_mapping || {}).length === 0) {
      let hasLegacyValues = false;
      try {
        const parsed = JSON.parse(legacyMappingRaw) as unknown;
        if (parsed && typeof parsed === "object") {
          for (const [speaker, voice] of Object.entries(
            parsed as Record<string, unknown>,
          )) {
            if (typeof voice === "string" && voice) {
              defaultMapping[speaker] = voice;
              hasLegacyValues = true;
            }
          }
        }
      } catch (error) {
        // 损坏的本地缓存记 warn 后忽略，不阻断正常加载。
        console.warn("旧版音色映射本地缓存解析失败，已忽略：", error);
      }
      if (hasLegacyValues) {
        void api.audio
          .updateConfig(projectId, { voice_mapping: sanitizeVoiceMapping(defaultMapping) })
          .then((updated) => {
            queryClient.setQueryData(queryKeys.audioConfig(projectId), updated);
            // 迁移成功后移除旧本地键；失败时保留，下次进入页面重试。
            localStorage.removeItem(`audio-voice-mapping-${projectId}`);
          })
          .catch((error) => {
            // 迁移失败记 warn 后静默保留本地键，避免提示打断正常使用。
            console.warn("旧版音色映射迁移到服务端失败，已保留本地键下次重试：", error);
          });
      }
    }
    setVoiceMapping(defaultMapping);
  }, [projectId, configData, dialoguesQuery.isPending, edgeVoicesLoaded, dialogues, edgeVoicesData, providersData, voiceMappingDirty, queryClient]);

  // 更新本地映射并持久化到服务端；保存失败仅提示，不回滚本地即时状态。
  const persistVoiceMapping = (next: Record<string, string>) => {
    setVoiceMapping(next);
    setVoiceMappingDirty(true);
    if (!projectId) return;
    api.audio
      .updateConfig(projectId, { voice_mapping: sanitizeVoiceMapping(next) })
      .then((updated) => {
        queryClient.setQueryData(queryKeys.audioConfig(projectId), updated);
      })
      .catch((error) => {
        if (!canCommit()) return;
        console.error(error);
        toast.error(`音色映射保存失败：${formatError(error)}`);
      });
  };

  // 章节切换时重置音色派生：新章节的说话人集合不同，旧映射不得残留。
  useEffect(() => {
    setVoiceMappingDirty(false);
    setVoiceMapping({});
  }, [projectId, chapterId]);

  const handleDeleteAudio = (dialogue: Dialogue) => {
    const audio = resolveDialogueAudio(dialogue);
    if (!audio?.id) return;
    setConfirmDeleteDialogue({ dialogue, audioId: audio.id });
  };

  const handleConfirmDeleteAudio = async () => {
    const pending = confirmDeleteDialogue;
    if (!pending) return;
    setConfirmDeleteDialogue(null);

    try {
      await api.audio.deleteShotAudio(pending.audioId);
      if (!canCommit()) return;
      // 删除后失效 audios 查询，由 Query 真源刷新；此处不再手工拼接 audioStatus。
      await queryClient.invalidateQueries({
        queryKey: queryKeys.audios(chapterId ?? ""),
      });
      toast.success(`分镜 ${pending.dialogue.shot_no} 配音已删除`);
    } catch (error) {
      if (!canCommit()) return;
      console.error(error);
      toast.error(`删除失败：${formatError(error)}`);
    }
  };

  const handleGenerateSingle = async (dialogue: Dialogue, dialogueIdx?: number) => {
    const voiceId = voiceMapping[dialogue.speaker];

    if (!voiceId) {
      toast.error("请为该角色选择音色");
      return;
    }

    // 检查是否需要 Provider
    const isEdgeTTS = voiceId.startsWith("edge-tts:");
    if (!isEdgeTTS && !selectedProvider) {
      toast.error("请先选择 TTS Provider");
      return;
    }

    const rowKey = dialogueLineKey(dialogue, dialogueIdx);
    setGenerating(prev => new Set(prev).add(rowKey));

    try {
      let targetShotId = dialogue.shot_id;
      if (!targetShotId) {
        const shots = await api.shots.list(chapterId!);
        if (!canCommit()) return;
        targetShotId = shots.find(s => s.shot_no === dialogue.shot_no)?.id;
      }
      if (!targetShotId) {
        toast.error(`未找到分镜 ${dialogue.shot_no}`);
        return;
      }

      await api.audio.generateShotAudio(targetShotId, {
        dialogue_text: dialogue.text,
        voice_id: voiceId,
        tts_provider_id: isEdgeTTS ? undefined : selectedProvider,
        ...(dialogue.dialogue_line_id ? { dialogue_line_id: dialogue.dialogue_line_id } : {}),
        ...(dialogue.speaker ? { speaker_name: dialogue.speaker } : {}),
        ...(dialogue.line_order !== undefined ? { line_order: dialogue.line_order } : {}),
      });

      if (!canCommit()) return;
      // 生成后失效 audios 查询，由 Query 真源（含 2s pending 兜底轮询）刷新终态。
      await queryClient.invalidateQueries({
        queryKey: queryKeys.audios(chapterId ?? ""),
      });

      toast.success(`分镜 ${dialogue.shot_no} 配音生成成功`);
    } catch (error) {
      if (!canCommit()) return;
      console.error(error);
      toast.error(`生成失败：${formatError(error)}`);
    } finally {
      if (canCommit()) {
        setGenerating(prev => {
          const newSet = new Set(prev);
          newSet.delete(rowKey);
          return newSet;
        });
      }
    }
  };

  const handleBatchGenerate = async () => {
    setLoading(true);
    setBatchProgress({ done: 0, total: dialogues.length });

    try {
      const needsShotLookup = dialogues.some((item) => !item.shot_id);
      const shots = needsShotLookup ? await api.shots.list(chapterId!) : [];
      if (!canCommit()) return;
      const failures: string[] = [];
      const skipped: string[] = [];
      let done = 0;

      for (let dialogueIdx = 0; dialogueIdx < dialogues.length; dialogueIdx += 1) {
        const dialogue = dialogues[dialogueIdx];
        if (!canCommit()) return; // 用户已离开页面：停止批量生成
        const targetShotId =
          dialogue.shot_id || shots.find(s => s.shot_no === dialogue.shot_no)?.id;
        if (!targetShotId) {
          skipped.push(`分镜 ${dialogue.shot_no}：找不到分镜`);
          done += 1;
          setBatchProgress({ done, total: dialogues.length });
          continue;
        }

        const voiceId = voiceMapping[dialogue.speaker];
        if (!voiceId) {
          skipped.push(`分镜 ${dialogue.shot_no}（${dialogue.speaker}）：未选择音色`);
          done += 1;
          setBatchProgress({ done, total: dialogues.length });
          continue;
        }

        const isEdgeTTS = voiceId.startsWith("edge-tts:");
        if (!isEdgeTTS && !selectedProvider) {
          skipped.push(
            `分镜 ${dialogue.shot_no}（${dialogue.speaker}）：需要先选择 TTS Provider`,
          );
          done += 1;
          setBatchProgress({ done, total: dialogues.length });
          continue;
        }

        const rowKey = dialogueLineKey(dialogue, dialogueIdx);
        setGenerating((prev) => new Set(prev).add(rowKey));
        try {
          await api.audio.generateShotAudio(targetShotId, {
            dialogue_text: dialogue.text,
            voice_id: voiceId,
            tts_provider_id: isEdgeTTS ? undefined : selectedProvider,
            ...(dialogue.dialogue_line_id ? { dialogue_line_id: dialogue.dialogue_line_id } : {}),
            ...(dialogue.speaker ? { speaker_name: dialogue.speaker } : {}),
            ...(dialogue.line_order !== undefined ? { line_order: dialogue.line_order } : {}),
          });

          if (!canCommit()) return;
          // 逐条生成后即时失效一次，Query 真源（含 pending 兜底轮询）接管后续终态。
          await queryClient.invalidateQueries({
            queryKey: queryKeys.audios(chapterId ?? ""),
          });
        } catch (error) {
          console.error(`分镜 ${dialogue.shot_no} 生成失败:`, error);
          failures.push(`分镜 ${dialogue.shot_no}：${error instanceof Error ? error.message : "未知错误"}`);
        } finally {
          if (canCommit()) {
            setGenerating((prev) => {
              const next = new Set(prev);
              next.delete(rowKey);
              return next;
            });
          }
        }
        done += 1;
        setBatchProgress({ done, total: dialogues.length });
      }

      if (!canCommit()) return;
      const succeededCount = Math.max(0, done - failures.length - skipped.length);
      const summary =
        `批量生成完成：成功 ${succeededCount} 条，失败 ${failures.length} 条` +
        (skipped.length ? `，跳过 ${skipped.length} 条` : "");
      const details = [
        ...failures.map(item => `失败：${item}`),
        ...skipped.map(item => `跳过：${item}`),
      ];
      if (details.length === 0) {
        toast.success(`批量生成完成：成功 ${succeededCount} 条`);
      } else {
        // 失败/跳过明细较长，用结果面板展示而不是 alert。
        setBatchResult({ summary, details });
      }
    } catch (error) {
      if (!canCommit()) return;
      console.error(error);
      toast.error(`批量生成失败：${formatError(error)}`);
    } finally {
      if (canCommit()) {
        setLoading(false);
        setBatchProgress(null);
      }
    }
  };

  // 加载提示口径：章节/Provider 失败（loadError）与对话提取失败（dialoguesError）
  // 共用同一 alert + 返回剧本页指引；audios/config 失败不阻断页面（徽标/映射就绪后回填）。
  const effectiveLoadError = loadError ?? dialoguesError;

  const persistAudioConfig = (patch: {
    tts_provider_id?: string | null;
    voice_mapping?: Record<string, string>;
  }) => {
    if (!projectId) return;
    api.audio
      .updateConfig(projectId, patch)
      .then((updated) => {
        queryClient.setQueryData(queryKeys.audioConfig(projectId), updated);
      })
      .catch((error) => {
        if (!canCommit()) return;
        console.error(error);
        toast.error(`音频配置保存失败：${formatError(error)}`);
      });
  };

  const switchTtsMode = (mode: "edge" | "provider") => {
    setTtsMode(mode);
    // 切换模式时换算音色体系（Edge ↔ OpenAI），同步持久化声部与 tts_provider_id。
    const next: Record<string, string> = {};
    const fallbackEdgeVoice = edgeTTSVoices[0]?.name;
    for (const [speaker, current] of Object.entries(voiceMapping)) {
      const isEdge = current.startsWith("edge-tts:");
      if (mode === "edge") {
        next[speaker] = isEdge ? current : fallbackEdgeVoice ? `edge-tts:${fallbackEdgeVoice}` : current;
      } else {
        next[speaker] = isEdge ? OPENAI_VOICES[0].id : current;
      }
    }
    setVoiceMapping(next);
    setVoiceMappingDirty(true);
    persistAudioConfig({
      voice_mapping: sanitizeVoiceMapping(next),
      tts_provider_id: mode === "edge" ? null : selectedProvider || null,
    });
  };

  const uniqueSpeakers = Array.from(new Set(dialogues.map(d => d.speaker)));
  const completedAudioCount = dialogues.filter((dialogue, index) => {
    const key = dialogueLineKey(dialogue, index);
    const status =
      audioStatus[key]?.status ??
      (!shotsWithLineAudios.has(dialogue.shot_no)
        ? audioStatus[`shot:${dialogue.shot_no}`]?.status
        : undefined);
    return status === "completed";
  }).length;
  const isSynthesizing = loading || generating.size > 0;

  return (
    <div>
      <PageHeader
        eyebrow="Step 05 / Audio"
        title="配音工作台"
        description={`章节：${chapter?.title || (chapter?.chapter_no ? `第 ${chapter.chapter_no} 章` : "加载中…")}`}
      />

      {/* ⑥ libraries-dev/VoiceBeam：配音工作台声波光晕 + ③ SlidingNumber 进度计数 */}
      <div className="mb-6">
        <SafeVoiceBeam
          active={isSynthesizing}
          level={isSynthesizing ? 0.72 : 0.16}
          isDark={dark}
          colorVariant="ocean"
        >
          <div className="flex flex-col justify-between gap-3 rounded-[20px] border border-black/[0.07] bg-paper/95 px-5 py-4 sm:flex-row sm:items-center dark:border-white/[0.09] dark:bg-[#11141B]/95">
            <div>
              <p className="text-sm font-semibold text-ink">
                {isSynthesizing
                  ? "语音合成引擎活跃中…"
                  : ttsMode === "edge"
                    ? "Edge TTS 语音引擎就绪"
                    : "自定义 TTS 接口就绪"}
              </p>
              <p className="mt-0.5 text-xs text-muted">
                角色数 {uniqueSpeakers.length} · 支持按对白逐条试听、重生成与整章一键合成
              </p>
            </div>
            <div className="flex items-center gap-3">
              <div className="rounded-xl border border-black/[0.06] bg-canvas/70 px-3.5 py-2 text-right dark:border-white/[0.08] dark:bg-white/[0.03]">
                <p className="text-[11px] text-muted">已完成配音</p>
                <div className="mt-0.5 flex items-baseline justify-end gap-1 font-mono text-base font-semibold text-vermilion">
                  <SlidingNumber value={completedAudioCount} />
                  <span className="text-xs text-muted">/ {dialogues.length}</span>
                </div>
              </div>
            </div>
          </div>
        </SafeVoiceBeam>
      </div>

      {effectiveLoadError ? (
        <div
          role="alert"
          className="mb-6 flex flex-col gap-3 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900 sm:flex-row sm:items-center sm:justify-between dark:border-amber-500/25 dark:bg-amber-500/10 dark:text-amber-200"
        >
          <div>
            <p className="font-semibold">配音工作台加载提示：{effectiveLoadError}</p>
            <p className="mt-1 text-xs text-amber-800/80 dark:text-amber-300/80">
              角色配音依赖章节剧本提取的对话台词。请先在【剧本生成】页面生成剧本；已生成的剧本可点击【确认剧本】冻结。
            </p>
          </div>
          <Button
            size="sm"
            variant="primary"
            className="shrink-0"
            onClick={() => navigate("/writing")}
          >
            前往剧本生成
          </Button>
        </div>
      ) : null}
      <div className="grid items-start gap-6 xl:grid-cols-[minmax(320px,0.72fr)_minmax(0,1.28fr)]">
      {/* 配置面板 */}
      <div className="rounded-card border border-black/[0.07] bg-paper p-5 shadow-apple xl:sticky xl:top-24 dark:border-white/[0.09] dark:bg-[#11141B] dark:shadow-appleDark">
        <h2 className="text-lg font-semibold mb-4">配置</h2>

        {/* TTS 模式选择 */}
        <div className="mb-4">
          <label className="block text-sm font-medium mb-2">TTS 模式</label>
          <div className="flex flex-wrap gap-4">
            <label className="flex items-center gap-2 cursor-pointer">
              <input
                type="radio"
                value="edge"
                checked={ttsMode === "edge"}
                onChange={(e) => switchTtsMode(e.target.value as "edge" | "provider")}
                className="h-4 w-4 accent-vermilion"
              />
              <span className="text-sm">
                Edge TTS（免费，推荐）
                <span className="text-xs text-muted ml-1">微软提供，音质优秀</span>
              </span>
            </label>
            <label className="flex items-center gap-2 cursor-pointer">
              <input
                type="radio"
                value="provider"
                checked={ttsMode === "provider"}
                onChange={(e) => switchTtsMode(e.target.value as "edge" | "provider")}
                className="h-4 w-4 accent-vermilion"
              />
              <span className="text-sm">
                自定义 Provider
                <span className="text-xs text-muted ml-1">需要配置 API Key</span>
              </span>
            </label>
          </div>
        </div>

        {/* Provider 选择（仅在 provider 模式下显示） */}
        {ttsMode === "provider" && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mb-4">
            <div>
              <label className="block text-sm font-medium mb-2">TTS Provider</label>
              <select
                value={selectedProvider}
                onChange={(e) => {
                  const nextId = e.target.value;
                  setSelectedProvider(nextId);
                  persistAudioConfig({ tts_provider_id: nextId || null });
                }}
                className="h-11 w-full rounded-2xl border border-black/10 bg-black/[0.02] px-4 text-sm text-ink outline-none transition focus:border-vermilion focus:ring-2 focus:ring-vermilion/15 dark:border-white/10 dark:bg-white/5"
              >
                <option value="">请选择</option>
                {ttsProviders.map(provider => (
                  <option key={provider.id} value={provider.id}>
                    {provider.name} ({provider.adapter})
                  </option>
                ))}
              </select>
              {ttsProviders.length === 0 && (
                <p className="text-sm text-red-500 mt-1">
                  未配置 TTS Provider，请前往"接口配置"页面添加
                </p>
              )}
            </div>
          </div>
        )}

        <div className="mb-5">
          <label className="block text-sm font-medium mb-2">角色音色分配</label>
          <div className="space-y-3">
            {uniqueSpeakers.map(speaker => (
              <div key={speaker} className="flex items-center gap-2.5">
                <span className="w-20 shrink-0 truncate text-sm font-medium">{speaker}:</span>
                <select
                  value={
                    voiceMapping[speaker] ||
                    (ttsMode === "edge"
                      ? edgeTTSVoices[0]?.name
                        ? `edge-tts:${edgeTTSVoices[0].name}`
                        : ""
                      : "alloy")
                  }
                  onChange={(e) => persistVoiceMapping({
                    ...voiceMapping,
                    [speaker]: e.target.value,
                  })}
                  className="h-10 min-w-0 flex-1 rounded-field border border-black/10 bg-black/[0.02] px-3.5 text-sm text-ink outline-none transition focus:border-vermilion focus:bg-paper focus:ring-2 focus:ring-vermilion/15 dark:border-white/12 dark:bg-white/[0.04]"
                >
                  {ttsMode === "edge" ? (
                    // Edge TTS 声音列表
                    edgeTTSVoices.map(voice => (
                      <option key={voice.name} value={`edge-tts:${voice.name}`}>
                        {voice.display_name}
                      </option>
                    ))
                  ) : (
                    // OpenAI 声音列表
                    OPENAI_VOICES.map(voice => (
                      <option key={voice.id} value={voice.id}>
                        {voice.name}
                      </option>
                    ))
                  )}
                </select>
              </div>
            ))}
          </div>
          {ttsMode === "edge" && edgeTTSVoices.length === 0 && (
            <p className="text-sm text-yellow-600 dark:text-amber-400 mt-2">
              正在加载 Edge TTS 声音列表...
            </p>
          )}
        </div>

        <Button
          type="button"
          variant="primary"
          className="w-full"
          busy={loading}
          onClick={handleBatchGenerate}
          disabled={loading || generating.size > 0 || (ttsMode === "provider" && !selectedProvider) || dialogues.length === 0}
        >
          {loading
            ? batchProgress
              ? `批量生成中 ${batchProgress.done}/${batchProgress.total}...`
              : "批量生成中..."
            : "批量生成全部配音"}
        </Button>
      </div>

      {/* 对话列表 */}
      <div className="rounded-card border border-black/[0.07] bg-paper shadow-apple dark:border-white/[0.09] dark:bg-[#11141B] dark:shadow-appleDark">
        <div className="border-b border-line px-5 py-4">
          <h2 className="text-lg font-semibold">对话列表 ({dialogues.length})</h2>
        </div>

        <div className="divide-y divide-line">
          {dialogues.map((dialogue, dialogueIdx) => {
            const voiceId = voiceMapping[dialogue.speaker];
            const isEdgeTTS = voiceId?.startsWith("edge-tts:");
            const voiceName = isEdgeTTS
              ? edgeTTSVoices.find(v => voiceId === `edge-tts:${v.name}`)?.display_name || "未知"
              : OPENAI_VOICES.find(v => v.id === voiceId)?.name || "未知";
            const currentAudio = resolveDialogueAudio(dialogue);
            const rowKey = dialogueLineKey(dialogue, dialogueIdx);
            const isRowGenerating = generating.has(rowKey);

            return (
              <div key={rowKey} className="p-4 hover:bg-black/5 dark:hover:bg-white/10">
                <div className="flex items-start justify-between gap-4">
                  <div className="flex-1">
                    <div className="flex items-center gap-2 mb-2">
                      <span className="text-sm font-medium text-muted">
                        分镜 {dialogue.shot_no}
                        {dialogue.line_order !== undefined
                          ? ` · 第 ${dialogue.line_order + 1} 句`
                          : ""}
                      </span>
                      <span className="text-xs font-semibold px-2.5 py-1 bg-sky-50 text-sky-700 rounded-full dark:bg-sky-500/10 dark:text-sky-300">
                        {dialogue.speaker}
                      </span>
                      <span className="text-xs text-muted">
                        → {voiceName}
                      </span>
                      {isEdgeTTS && (
                        <span className="text-xs px-1.5 py-0.5 bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300 rounded">
                          免费
                        </span>
                      )}
                    </div>
                    <p className="text-ink">{dialogue.text}</p>

                    {currentAudio && (
                      <div className="mt-2 text-sm">
                        <span className={`px-2.5 py-1 rounded-full text-xs font-semibold ${
                          currentAudio.status === "completed"
                            ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300"
                            : currentAudio.status === "failed"
                              ? "bg-red-50 text-red-700 dark:bg-red-500/10 dark:text-red-300"
                              : "bg-amber-50 text-amber-700 dark:bg-amber-500/10 dark:text-amber-300"
                        }`}>
                          {currentAudio.status === "completed"
                            ? "已生成"
                            : currentAudio.status === "failed"
                              ? "生成失败"
                              : "生成中"}
                        </span>
                        {currentAudio.error && (
                          <p className="mt-1 text-xs text-red-600 dark:text-red-400">
                            {currentAudio.error}
                          </p>
                        )}
                        {currentAudio.duration_sec != null &&
                          currentAudio.duration_sec > 0 && (
                            <span className="ml-2 text-muted">
                              时长: {currentAudio.duration_sec.toFixed(1)}s
                            </span>
                          )}
                        {(currentAudio.media_url || currentAudio.file_path) && (
                          <audio
                            controls
                            preload="none"
                            src={resolveMediaUrl(
                              currentAudio.media_url ||
                                `${projectId}/${currentAudio.file_path}`,
                            )}
                            className="mt-2 h-8 w-full max-w-md"
                          />
                        )}
                      </div>
                    )}
                  </div>

                  <div className="flex shrink-0 flex-col items-end gap-1.5">
                    <Button
                      type="button"
                      size="sm"
                      variant={currentAudio?.file_path ? "secondary" : "primary"}
                      busy={isRowGenerating}
                      onClick={() => handleGenerateSingle(dialogue, dialogueIdx)}
                      disabled={
                        loading ||
                        isRowGenerating ||
                        (ttsMode === "provider" && !selectedProvider)
                      }
                    >
                      {isRowGenerating
                        ? "生成中..."
                        : currentAudio?.file_path
                          ? "重新生成"
                          : "生成配音"}
                    </Button>
                    {currentAudio?.id && (
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={loading || isRowGenerating}
                        onClick={() => handleDeleteAudio(dialogue)}
                        className="min-h-7 px-2.5 text-xs text-[#c93c30] hover:bg-red-50 dark:text-red-400 dark:hover:bg-red-500/10"
                      >
                        删除配音
                      </Button>
                    )}
                  </div>
                </div>
              </div>
            );
          })}

          {dialogues.length === 0 && (
            <div className="p-8 text-center text-muted">
              <p>该章节暂无对话</p>
              <p className="text-sm mt-1">请先在"文字工作台"确认剧本</p>
            </div>
          )}
        </div>
      </div>
      </div>

      {/* 删除配音确认弹窗 */}
      <ConfirmModal
        open={confirmDeleteDialogue !== null}
        onClose={() => setConfirmDeleteDialogue(null)}
        onConfirm={() => void handleConfirmDeleteAudio()}
        title="删除配音"
        description={
          confirmDeleteDialogue
            ? `确定删除分镜 ${confirmDeleteDialogue.dialogue.shot_no} 的配音？`
            : undefined
        }
        confirmText="删除"
        confirmVariant="danger"
      >
        <p className="text-sm text-muted">删除后需要重新生成配音。</p>
      </ConfirmModal>

      {/* 批量生成结果面板 */}
      <Modal
        open={batchResult !== null}
        onClose={() => setBatchResult(null)}
        title="批量生成结果"
      >
        {batchResult ? (
          <div>
            <p className="text-sm font-medium mb-3">{batchResult.summary}</p>
            <ul className="text-sm text-muted space-y-1 max-h-80 overflow-y-auto">
              {batchResult.details.map((item, idx) => (
                <li key={idx}>{item}</li>
              ))}
            </ul>
          </div>
        ) : null}
      </Modal>
    </div>
  );
}
