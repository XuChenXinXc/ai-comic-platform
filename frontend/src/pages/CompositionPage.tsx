import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { useParams } from "react-router";
import { toast } from "sonner";
import { api, queryKeys, resolveMediaUrl } from "../api/client";
import { PageHeader } from "../components/status";
import { Modal } from "../components/ui";
import { useJobPolling } from "../hooks/use-job-polling";
import { formatError } from "../lib/utils";

interface CompositionConfig {
  resolution: "720p" | "1080p" | "4k";
  include_audio: boolean;
  burn_subtitles: boolean;
  bgm_id: string;
  bgm_volume: number;
  anime_cadence: boolean;
}

export default function CompositionPage() {
  const { projectId } = useParams<{ projectId: string }>();
  // Query 真源：章节/BGM/合成记录纳入 React Query；合成终态靠 useJobPolling 失效。
  const queryClient = useQueryClient();
  useJobPolling(projectId ?? "");
  const chaptersQuery = useQuery({
    queryKey: queryKeys.chapters(projectId ?? ""),
    queryFn: () => api.chapters.list(projectId!),
    enabled: Boolean(projectId),
  });
  const bgmsQuery = useQuery({
    queryKey: queryKeys.bgms(projectId ?? ""),
    queryFn: () => api.audio.listBGMs(projectId!),
    enabled: Boolean(projectId),
  });
  const chapters = useMemo(
    () => chaptersQuery.data ?? [],
    [chaptersQuery.data],
  );
  const bgms = useMemo(() => bgmsQuery.data ?? [], [bgmsQuery.data]);
  const [selectedChapter, setSelectedChapter] = useState<string>("");
  // 合成记录 Query：无记录时后端返回 null（200）；404 只能是章节缺失。
  const compositionQuery = useQuery({
    queryKey: queryKeys.composition(selectedChapter),
    queryFn: () => api.composition.getChapterComposition(selectedChapter),
    enabled: Boolean(selectedChapter),
    // 非终态时 3s 兜底轮询；终态靠 useJobPolling 前缀失效。
    // processing 虽非标准 Job 状态，仍视为非终态继续跟进。
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status &&
        !["completed", "failed", "cancelled", "interrupted"].includes(status)
        ? 3_000
        : false;
    },
  });
  const compositionStatus = compositionQuery.data ?? null;
  // 初始化失败口径：章节/BGM 任一失败即 alert；合成失败单独展示。
  const loadError = chaptersQuery.error
    ? formatError(chaptersQuery.error)
    : bgmsQuery.error
      ? formatError(bgmsQuery.error)
      : null;
  const compositionError = compositionQuery.error
    ? formatError(compositionQuery.error)
    : null;
  const [config, setConfig] = useState<CompositionConfig>({
    resolution: "1080p",
    include_audio: true,
    burn_subtitles: true,
    bgm_id: "",
    bgm_volume: 0.3,
    anime_cadence: false,
  });
  const [composing, setComposing] = useState(false);
  const [uploadingBGM, setUploadingBGM] = useState(false);
  // 合成 Job 轮询已收敛为 compositionQuery 的 refetchInterval 兜底，
  // 此处不再自建 setInterval，避免与 Query 轮询双轨。
  // BGM 名称内联输入（上传时使用；留空则回退文件名）
  const [bgmName, setBgmName] = useState("");
  // 待确认删除的 BGM ID（删除确认弹窗）
  const [confirmDeleteBgmId, setConfirmDeleteBgmId] = useState<string | null>(null);
  const confirmDeleteBgm = bgms.find(bgm => bgm.id === confirmDeleteBgmId) || null;

  // BGM 音量默认值：沿用项目音频配置（audio-config 真源），失败时记 warn 保留默认。
  const audioConfigQuery = useQuery({
    queryKey: queryKeys.audioConfig(projectId ?? ""),
    queryFn: () => api.audio.getConfig(projectId!),
    enabled: Boolean(projectId),
    retry: 1,
  });
  useEffect(() => {
    const audioConfig = audioConfigQuery.data;
    if (audioConfig && typeof audioConfig.bgm_volume === "number") {
      setConfig((prev) =>
        prev.bgm_volume === audioConfig.bgm_volume
          ? prev
          : { ...prev, bgm_volume: audioConfig.bgm_volume },
      );
    }
  }, [audioConfigQuery.data]);
  useEffect(() => {
    if (audioConfigQuery.error) {
      console.warn("项目音频配置读取失败，已使用默认 BGM 音量：", audioConfigQuery.error);
    }
  }, [audioConfigQuery.error]);

  // 默认选中首章：章节列表就绪且当前选中不在列表中时回落首章。
  // selectedChapter 经 ref 读取：effect 只随 chapters 变化执行，避免 setState 循环。
  const selectedChapterRef = useRef(selectedChapter);
  selectedChapterRef.current = selectedChapter;
  useEffect(() => {
    const current = selectedChapterRef.current;
    if (!chapters.length) {
      if (current) setSelectedChapter("");
      return;
    }
    if (!chapters.some((chapter) => chapter.id === current)) {
      setSelectedChapter(chapters[0].id);
    }
  }, [chapters]);

  const handleCompose = async () => {
    if (!selectedChapter) {
      toast.error("请选择章节");
      return;
    }

    setComposing(true);

    try {
      const result = await api.composition.composeChapter(selectedChapter, {
        resolution: config.resolution,
        include_audio: config.include_audio,
        burn_subtitles: config.burn_subtitles,
        bgm_id: config.bgm_id || undefined,
        bgm_volume: config.bgm_volume,
        anime_cadence: config.anime_cadence,
      });

      // 合成后失效 composition 查询，由 Query 真源（含非终态 3s 兜底轮询）跟进终态；
      // 任务终态再由 useJobPolling 前缀失效刷新。此处不再自建 interval。
      queryClient.setQueryData(queryKeys.composition(selectedChapter), result);
      await queryClient.invalidateQueries({
        queryKey: queryKeys.composition(selectedChapter),
      });
      toast.success("合成任务已创建，请在任务列表查看进度");
    } catch (error) {
      console.error(error);
      toast.error(`合成失败：${formatError(error)}`);
    } finally {
      setComposing(false);
    }
  };

  // SRT 导出：复用 client.exportChapterSRT（blob 下载），失败 toast。
  const [exportingSRT, setExportingSRT] = useState(false);
  const handleExportSRT = async () => {
    if (!selectedChapter) {
      toast.error("请选择章节");
      return;
    }
    setExportingSRT(true);
    try {
      const blob = await api.composition.exportChapterSRT(selectedChapter);
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `chapter-${selectedChapter}.srt`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1_000);
      toast.success("字幕 SRT 已导出");
    } catch (error) {
      console.error(error);
      toast.error(`字幕导出失败：${formatError(error)}`);
    } finally {
      setExportingSRT(false);
    }
  };

  const handleUploadBGM = async () => {
    const input = document.createElement("input");
    input.type = "file";
    input.accept = "audio/*";
    input.onchange = async (e) => {
      const file = (e.target as HTMLInputElement).files?.[0];
      if (!file || !projectId) return;

      // 名称来自内联输入；留空回退为文件名（去掉扩展名）。
      const name = bgmName.trim() || file.name.replace(/\.[^.]+$/, "");
      if (!name) {
        toast.error("请输入 BGM 名称");
        return;
      }

      setUploadingBGM(true);

      try {
        const bgm = await api.audio.uploadBGM(projectId, file, name, []);
        // 上传后失效 bgms 查询，由 Query 真源刷新列表。
        await queryClient.invalidateQueries({
          queryKey: queryKeys.bgms(projectId),
        });
        void bgm;
        setBgmName("");
        toast.success("BGM 上传成功");
      } catch (error) {
        console.error(error);
        toast.error(`上传失败：${formatError(error)}`);
      } finally {
        setUploadingBGM(false);
      }
    };
    input.click();
  };

  const handleDeleteBGM = (bgmId: string) => {
    setConfirmDeleteBgmId(bgmId);
  };

  const handleConfirmDeleteBGM = async () => {
    const bgmId = confirmDeleteBgmId;
    if (!bgmId) return;
    setConfirmDeleteBgmId(null);

    try {
      await api.audio.deleteBGM(bgmId);
      // 删除后失效 bgms 查询，由 Query 真源刷新列表。
      await queryClient.invalidateQueries({
        queryKey: queryKeys.bgms(projectId ?? ""),
      });
      if (config.bgm_id === bgmId) {
        setConfig(prev => ({ ...prev, bgm_id: "" }));
      }
      toast.success("BGM 已删除");
    } catch (error) {
      console.error(error);
      toast.error(`删除失败：${formatError(error)}`);
    }
  };

  return (
    <div className="mx-auto max-w-5xl">
      <PageHeader
        eyebrow="Step 07 / Composition"
        title="最终合成"
        description="生成完整的章节视频（包含配音、BGM、字幕）"
      />

      {loadError ? (
        <div
          role="alert"
          className="mb-6 rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-500/25 dark:bg-red-500/10 dark:text-red-300"
        >
          视频合成初始化失败：{loadError}
        </div>
      ) : null}
      {/* 章节选择 */}
      <div className="bg-paper rounded-card border border-black/[0.06] shadow-card p-5 mb-6 dark:border-white/10 dark:bg-[#101010]">
        <h2 className="text-lg font-semibold mb-4">选择章节</h2>
        <select
          value={selectedChapter}
          onChange={(e) => setSelectedChapter(e.target.value)}
          className="h-11 w-full rounded-2xl border border-black/10 bg-black/[0.02] px-4 text-sm text-ink outline-none transition focus:border-vermilion focus:ring-2 focus:ring-vermilion/15 dark:border-white/10 dark:bg-white/5"
        >
          <option value="">请选择章节</option>
          {chapters.map(chapter => (
            <option key={chapter.id} value={chapter.id}>
              第 {chapter.chapter_no} 章 - {chapter.title || "（无标题）"}
            </option>
          ))}
        </select>
      </div>

      {/* 合成配置 */}
      {selectedChapter && (
        <div className="bg-paper rounded-card border border-black/[0.06] shadow-card p-5 mb-6 dark:border-white/10 dark:bg-[#101010]">
          <h2 className="text-lg font-semibold mb-4">合成配置</h2>

          <div className="space-y-4">
            <div>
              <label className="block text-sm font-medium mb-2">分辨率</label>
              <div className="flex gap-4">
                {["720p", "1080p", "4k"].map(res => (
                  <label key={res} className="flex items-center gap-2">
                    <input
                      type="radio"
                      checked={config.resolution === res}
                      onChange={() => setConfig(prev => ({ ...prev, resolution: res as CompositionConfig["resolution"] }))}
                    />
                    <span>{res}</span>
                  </label>
                ))}
              </div>
            </div>

            <div className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={config.include_audio}
                onChange={(e) => setConfig(prev => ({ ...prev, include_audio: e.target.checked }))}
              />
              <label className="text-sm font-medium">包含配音</label>
            </div>

            <div className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={config.burn_subtitles}
                onChange={(e) => setConfig(prev => ({ ...prev, burn_subtitles: e.target.checked }))}
              />
              <label className="text-sm font-medium">烧录字幕</label>
            </div>

            <div className="flex items-start gap-2">
              <input
                type="checkbox"
                id="anime-cadence"
                checked={config.anime_cadence}
                onChange={(e) => setConfig(prev => ({ ...prev, anime_cadence: e.target.checked }))}
                className="mt-0.5"
              />
              <label htmlFor="anime-cadence" className="text-sm">
                <span className="font-medium">动画节奏化（去 AI 味）</span>
                <span className="block text-xs text-muted mt-0.5">
                  成片抽帧到 12fps 模拟手绘张数感，并叠加轻微颗粒，降低视频顺滑塑料感
                </span>
              </label>
            </div>

            <div>
              <div className="flex items-center justify-between mb-2">
                <label className="block text-sm font-medium">背景音乐（可选）</label>
                <button
                  onClick={handleUploadBGM}
                  disabled={uploadingBGM}
                  className="text-sm text-vermilion hover:text-brand-hover disabled:text-muted"
                >
                  {uploadingBGM ? "上传中..." : "+ 上传 BGM"}
                </button>
              </div>
              {/* BGM 名称内联输入：上传时使用，留空回退文件名 */}
              <input
                type="text"
                value={bgmName}
                onChange={(e) => setBgmName(e.target.value)}
                placeholder="上传时使用的 BGM 名称（留空使用文件名）"
                className="mb-2 h-11 w-full rounded-2xl border border-black/10 bg-black/[0.02] px-4 text-sm text-ink outline-none transition focus:border-vermilion focus:ring-2 focus:ring-vermilion/15 dark:border-white/10 dark:bg-white/5"
              />
              <select
                value={config.bgm_id}
                onChange={(e) => setConfig(prev => ({ ...prev, bgm_id: e.target.value }))}
                className="h-11 w-full rounded-2xl border border-black/10 bg-black/[0.02] px-4 text-sm text-ink outline-none transition focus:border-vermilion focus:ring-2 focus:ring-vermilion/15 dark:border-white/10 dark:bg-white/5"
              >
                <option value="">无</option>
                {bgms.map(bgm => (
                  <option key={bgm.id} value={bgm.id}>
                    {bgm.name} {bgm.duration_sec && `(${bgm.duration_sec.toFixed(0)}s)`}
                  </option>
                ))}
              </select>

              {bgms.length > 0 && (
                <div className="mt-2 space-y-1">
                  {bgms.map(bgm => (
                    <div key={bgm.id} className="flex items-center justify-between text-sm py-1">
                      <span>{bgm.name}</span>
                      <button
                        onClick={() => handleDeleteBGM(bgm.id)}
                        className="text-red-500 hover:text-red-600"
                      >
                        删除
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {config.bgm_id && (
              <div>
                <label className="block text-sm font-medium mb-2">
                  BGM 音量: {(config.bgm_volume * 100).toFixed(0)}%
                </label>
                <input
                  type="range"
                  min="0"
                  max="1"
                  step="0.1"
                  value={config.bgm_volume}
                  onChange={(e) => setConfig(prev => ({ ...prev, bgm_volume: parseFloat(e.target.value) }))}
                  className="w-full"
                />
              </div>
            )}
          </div>

          <div className="mt-6 flex flex-wrap items-center gap-3">
            <button
              onClick={handleCompose}
              disabled={composing || !selectedChapter}
              className="bg-vermilion text-white px-6 py-2 rounded-full hover:bg-brand-hover disabled:bg-black/10 dark:disabled:bg-white/10 disabled:cursor-not-allowed"
            >
              {composing ? "创建中..." : "开始合成"}
            </button>
            <button
              onClick={() => void handleExportSRT()}
              disabled={exportingSRT || !selectedChapter}
              className="px-6 py-2 rounded-full border border-line bg-paper text-sm hover:bg-black/5 disabled:cursor-not-allowed disabled:text-muted dark:hover:bg-white/10"
            >
              {exportingSRT ? "导出中..." : "导出字幕 SRT"}
            </button>
          </div>
        </div>
      )}

      {/* 合成记录读取失败（章节缺失等）单独展示，不与初始化失败混淆。 */}
      {compositionError ? (
        <div
          role="alert"
          className="mb-6 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900 dark:border-amber-500/25 dark:bg-amber-500/10 dark:text-amber-200"
        >
          合成记录读取失败：{compositionError}
        </div>
      ) : null}
      {/* 合成状态 */}
      {compositionStatus && (
        <div className="bg-paper rounded-card border border-black/[0.06] shadow-card p-5 dark:border-white/10 dark:bg-[#101010]">
          <h2 className="text-lg font-semibold mb-4">合成状态</h2>

          <div className="space-y-2">
            <div className="flex items-center gap-2">
              <span className="text-sm font-medium">状态:</span>
              <span className={`px-2.5 py-1 rounded-full text-xs font-semibold ${
                compositionStatus.status === "completed"
                  ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/10 dark:text-emerald-300"
                  : compositionStatus.status === "failed"
                  ? "bg-red-100 text-red-700"
                  : compositionStatus.status === "cancelled" || compositionStatus.status === "interrupted"
                  ? "bg-canvas/70 dark:bg-white/[0.06] text-muted"
                  : "bg-yellow-100 text-yellow-700"
              }`}>
                {compositionStatus.status === "completed" ? "已完成" :
                 compositionStatus.status === "failed" ? "失败" :
                 compositionStatus.status === "cancelled" ? "已取消" :
                 compositionStatus.status === "interrupted" ? "已中断" :
                 compositionStatus.status === "queued" ? "等待中" :
                 compositionStatus.status === "running" ||
                 compositionStatus.status === "waiting_provider" ||
                 compositionStatus.status === "downloading" ||
                 compositionStatus.status === "processing"
                   ? "合成中"
                   : "等待中"}
              </span>
            </div>

            {compositionStatus.error && (
              <div className="text-sm text-red-600">
                错误: {compositionStatus.error}
              </div>
            )}

            {compositionStatus.file_path && compositionStatus.status === "completed" && (
              <div className="mt-4">
                {/* 项目内相对路径 → resolveMediaUrl 统一入口（路径清洗，避免手工拼接越界） */}
                {(() => {
                  const compositionMediaUrl = resolveMediaUrl(
                    `${projectId}/${compositionStatus.file_path}`,
                  );
                  return (
                    <>
                      <video
                        controls
                        src={compositionMediaUrl}
                        className="w-full max-w-2xl rounded-2xl border border-black/[0.06] dark:border-white/10"
                      />
                      <a
                        href={compositionMediaUrl}
                        download
                        className="inline-block bg-emerald-500 text-white px-6 py-2 rounded-full hover:bg-emerald-600"
                      >
                        下载成品视频
                      </a>
                    </>
                  );
                })()}
                <p className="text-sm text-muted mt-2">
                  文件路径: {compositionStatus.file_path}
                </p>
              </div>
            )}

            {compositionStatus.job_id && compositionStatus.status === "processing" && (
              <p className="text-sm text-muted mt-2">
                任务 ID: {compositionStatus.job_id}（可在任务列表查看详情）
              </p>
            )}
          </div>
        </div>
      )}

      {/* 删除 BGM 确认弹窗 */}
      <Modal
        open={confirmDeleteBgm !== null}
        onClose={() => setConfirmDeleteBgmId(null)}
        title="删除 BGM"
        description={confirmDeleteBgm ? `确定删除「${confirmDeleteBgm.name}」？` : undefined}
        footer={
          <>
            <button
              type="button"
              onClick={() => setConfirmDeleteBgmId(null)}
              className="px-4 py-2 rounded-full border border-line bg-paper text-sm hover:bg-black/5 dark:hover:bg-white/10"
            >
              取消
            </button>
            <button
              type="button"
              onClick={() => void handleConfirmDeleteBGM()}
              className="px-4 py-2 rounded-full bg-red-500 text-white text-sm hover:bg-red-600"
            >
              删除
            </button>
          </>
        }
      >
        <p className="text-sm text-muted">删除后无法恢复。</p>
      </Modal>
    </div>
  );
}
