import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowRight,
  FileText,
  Film,
  FolderPlus,
  Save,
  Trash2,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { toast } from "sonner";
import { api, queryKeys } from "../api/client";
import { AnimatedAccordion } from "../components/libraries/animate-ui/animated-accordion";
import { SafeBotAvatar } from "../components/libraries/libraries-dev/safe-ai-visuals";
import { AnimatedBackground } from "../components/libraries/motion-primitives/animated-background";
import { SlidingNumber } from "../components/libraries/motion-primitives/sliding-number";
import { GlassActionButton, GlassCard } from "../components/liquid-glass";
import { ErrorState, LoadingState, PageHeader } from "../components/status";
import { Button, Card, Input, Label, Select } from "../components/ui";
import { useProject } from "../hooks/use-project";
import { useTheme } from "../hooks/use-theme";
import { ASPECT_RATIO_OPTIONS, COMIC_STYLE_PRESETS } from "../lib/style-presets";
import { formatError } from "../lib/utils";
import type { Project, ProjectInput, ProviderKind } from "../types/api";

const emptyProject: ProjectInput = {
  name: "",
  source_text: "",
  // 留空：后端会用平台默认画风（数据库设置）回填，画风文本不写死在前端。
  style_prompt: "",
  aspect_ratio: "16:9",
  image_size: "2560x1440",
  video_size: "16:9",
  default_duration_sec: 6,
  default_text_provider_id: null,
  default_image_provider_id: null,
  default_video_provider_id: null,
};

function projectFormFromProject(project: Project): ProjectInput {
  return {
    name: project.name,
    source_text: "",
    style_prompt: project.style_prompt,
    aspect_ratio: project.aspect_ratio || "16:9",
    image_size: project.image_size || "2560x1440",
    video_size: project.video_size || "16:9",
    default_duration_sec: project.default_duration_sec ?? 6,
    default_text_provider_id: project.default_text_provider_id,
    default_image_provider_id: project.default_image_provider_id,
    default_video_provider_id: project.default_video_provider_id,
  };
}

export function ProjectPage() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const { dark } = useTheme();
  const {
    activeProject,
    activeProjectId,
    selectProject,
    projects,
    isLoading,
    error,
  } = useProject();
  const creating = searchParams.get("create") === "1" || !activeProject;
  const [form, setForm] = useState<ProjectInput>(emptyProject);
  // 用户修改过任一字段后置 true：后台任务终态刷新 projects 时不再自动回填表单，
  // 避免正在编辑的值被服务器值静默覆盖（参照 WritingPage 的 dirty 保护模式）。
  const formDirtyRef = useRef(false);
  // 记录表单当前回填所属的项目/模式标识：切换项目或进出新建模式时重置 dirty。
  const hydratedKeyRef = useRef("");

  useEffect(() => {
    if (creating) {
      // 仅在「进入创建模式」时重置一次：activeProject 对象随后台项目列表
      // 刷新反复变化，若每次都重置会把用户正在输入的项目名清空。
      if (hydratedKeyRef.current !== "create") {
        setForm(emptyProject);
        formDirtyRef.current = false;
        hydratedKeyRef.current = "create";
      }
      return;
    }
    if (activeProject) {
      if (hydratedKeyRef.current !== activeProject.id) {
        // 首次进入或切换项目：恢复自动回填并写入服务器值。
        hydratedKeyRef.current = activeProject.id;
        formDirtyRef.current = false;
      }
      // 用户修改过任一字段后保持本地值，等待用户保存或显式切换项目。
      if (!formDirtyRef.current) {
        setForm(projectFormFromProject(activeProject));
      }
    }
  }, [activeProject, creating]);

  const providersQuery = useQuery({
    queryKey: queryKeys.providers,
    queryFn: () => api.providers.list(),
  });
  const providersByKind = useMemo(() => {
    const result: Record<ProviderKind, Array<{ id: string; name: string }>> = {
      text: [],
      image: [],
      video: [],
      tts: [],
    };
    (providersQuery.data || [])
      .filter((provider) => provider.enabled)
      .forEach((provider) => {
        result[provider.kind].push({ id: provider.id, name: provider.name });
      });
    return result;
  }, [providersQuery.data]);

  const saveMutation = useMutation({
    mutationFn: () => {
      if (creating) {
        return api.projects.create(form);
      }
      // 编辑模式不携带 source_text：后端收到该字段会重算签名并清空存量正文。
      const editable: Partial<ProjectInput> = { ...form };
      delete editable.source_text;
      return api.projects.update(activeProjectId, editable);
    },
    onSuccess: async (project) => {
      // 保存成功后恢复自动回填，后续任务（如自动画风识别）可同步表单。
      formDirtyRef.current = false;
      await queryClient.invalidateQueries({ queryKey: queryKeys.projects });
      selectProject(project.id);
      setSearchParams({}, { replace: true });
      toast.success(creating ? "项目已创建" : "项目设置已保存");
    },
    onError: (mutationError) => toast.error(formatError(mutationError)),
  });

  const deleteMutation = useMutation({
    mutationFn: (deletedId: string) => api.projects.remove(deletedId),
    onSuccess: async (_, deletedId) => {
      queryClient.removeQueries({ queryKey: queryKeys.project(deletedId) });
      queryClient.removeQueries({ queryKey: queryKeys.chapters(deletedId) });
      queryClient.removeQueries({ queryKey: queryKeys.assets(deletedId) });
      queryClient.removeQueries({ queryKey: queryKeys.bgms(deletedId) });
      queryClient.removeQueries({ queryKey: queryKeys.audioConfig(deletedId) });
      await queryClient.invalidateQueries({ queryKey: queryKeys.projects });
      const deletedIndex = projects.findIndex((item) => item.id === deletedId);
      const remaining =
        deletedIndex >= 0
          ? projects.filter((item) => item.id !== deletedId)
          : projects;
      if (remaining.length > 0) {
        // 原删除位置顺延的下一个；删除的是最后一个时回退到前一个。
        const next =
          remaining[Math.max(0, Math.min(deletedIndex, remaining.length - 1))];
        selectProject(next.id);
        setSearchParams({}, { replace: true });
      } else {
        // 没有剩余项目时才进入新建模式。
        setSearchParams({ create: "1" }, { replace: true });
      }
      toast.success("项目已删除");
    },
    onError: (mutationError) => toast.error(formatError(mutationError)),
  });

  if (isLoading && !projects.length && searchParams.get("create") !== "1") {
    return <LoadingState label="正在读取项目…" />;
  }

  if (error && !projects.length) {
    return (
      <ErrorState
        message={formatError(error)}
        onRetry={() =>
          void queryClient.invalidateQueries({ queryKey: queryKeys.projects })
        }
      />
    );
  }

  const setField = <K extends keyof ProjectInput>(
    key: K,
    value: ProjectInput[K],
  ) => {
    // 用户修改过任一字段：停止后续自动回填。
    formDirtyRef.current = true;
    setForm((current) => ({ ...current, [key]: value }));
  };

  const canSave = Boolean(form.name.trim());
  const enabledProviderCount =
    providersByKind.text.length +
    providersByKind.image.length +
    providersByKind.video.length +
    providersByKind.tts.length;

  return (
    <div>
      <PageHeader
        eyebrow="Step 01 / Source"
        title={creating ? "创建漫剧项目" : "项目小说"}
        description="管理项目配置；小说原文在写作页按章节编辑。"
        actions={
          <>
            {!creating && activeProjectId && (
              <Button
                variant="secondary"
                onClick={() => navigate(`/composition/${activeProjectId}`)}
              >
                <Film className="h-4 w-4" />
                最终合成
              </Button>
            )}
            {!creating ? (
              <Button
                onClick={() => setSearchParams({ create: "1" })}
                disabled={saveMutation.isPending}
              >
                <FolderPlus className="h-4 w-4" />
                新建项目
              </Button>
            ) : null}
            <Button
              variant="primary"
              busy={saveMutation.isPending}
              disabled={!canSave}
              onClick={() => saveMutation.mutate()}
            >
              <Save className="h-4 w-4" />
              {creating ? "创建并保存" : "保存修改"}
            </Button>
          </>
        }
      />

      {/* ai-workbench 生产协作总览条：⑥ BotAvatar + ③ SlidingNumber，零冗余背景光效 */}
      <Card className="mb-6 flex flex-col justify-between gap-4 p-4 sm:flex-row sm:items-center sm:px-6">
        <div className="flex items-center gap-3.5">
          <SafeBotAvatar
            size={42}
            type="clover"
            state={saveMutation.isPending ? "working" : "default"}
            isDark={dark}
          />
          <div className="min-w-0">
            <p className="text-sm font-semibold text-ink">
              {creating
                ? "新建漫剧生产工作区"
                : `AI 制片桌已就绪 · ${activeProject?.name || "未命名项目"}`}
            </p>
            <p className="mt-0.5 text-xs text-muted">
              小说 → 剧本 → 素材 → 分镜视频 → 配音 → 合成全链本地持久化运行
            </p>
          </div>
        </div>
        <div className="grid grid-cols-3 gap-2 sm:gap-3">
          <div className="rounded-xl border border-black/[0.06] bg-canvas/70 px-3 py-2 text-right dark:border-white/[0.08] dark:bg-white/[0.03]">
            <p className="text-[11px] text-muted">项目总数</p>
            <div className="mt-0.5 flex justify-end font-mono text-base font-semibold text-ink">
              <SlidingNumber value={projects.length} />
            </div>
          </div>
          <div className="rounded-xl border border-black/[0.06] bg-canvas/70 px-3 py-2 text-right dark:border-white/[0.08] dark:bg-white/[0.03]">
            <p className="text-[11px] text-muted">可用模型</p>
            <div className="mt-0.5 flex justify-end font-mono text-base font-semibold text-vermilion">
              <SlidingNumber value={enabledProviderCount} />
            </div>
          </div>
          <div className="rounded-xl border border-black/[0.06] bg-canvas/70 px-3 py-2 text-right dark:border-white/[0.08] dark:bg-white/[0.03]">
            <p className="text-[11px] text-muted">小说修订</p>
            <div className="mt-0.5 flex items-center justify-end font-mono text-base font-semibold text-ink">
              <span>R</span>
              <SlidingNumber value={activeProject?.source_revision ?? 0} />
            </div>
          </div>
        </div>
      </Card>

      <div className="grid gap-6 xl:grid-cols-[minmax(0,1.45fr)_minmax(320px,0.75fr)]">
        <div className="space-y-6">
          <Card className="overflow-hidden">
            <div className="border-b border-line px-5 py-4 sm:px-6">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2 className="font-bold">小说与创作设定</h2>
                  <p className="mt-1 text-xs text-muted">
                    小说原文请在各章节的写作页编辑。
                  </p>
                </div>
              </div>
            </div>
            <div className="space-y-5 p-5 sm:p-6">
              <div>
                <Label htmlFor="project-name">项目名称</Label>
                <Input
                  id="project-name"
                  value={form.name}
                  maxLength={120}
                  placeholder="例如：雨夜旧案"
                  onChange={(event) => setField("name", event.target.value)}
                />
              </div>
              <div className="grid gap-4 sm:grid-cols-2">
                <div>
                  <Label htmlFor="project-aspect-ratio">漫剧画幅比例</Label>
                  <Select
                    id="project-aspect-ratio"
                    value={form.aspect_ratio || "16:9"}
                    onChange={(event) => {
                      const ratio = event.target.value;
                      const matched = ASPECT_RATIO_OPTIONS.find(
                        (item) => item.value === ratio,
                      );
                      formDirtyRef.current = true;
                      setForm((current) => ({
                        ...current,
                        aspect_ratio: ratio,
                        image_size: matched?.imageSize || current.image_size,
                        video_size: matched?.videoSize || ratio,
                      }));
                    }}
                  >
                    {ASPECT_RATIO_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label}
                      </option>
                    ))}
                  </Select>
                  <p className="mt-1.5 text-xs leading-5 text-muted">
                    默认 16:9 横屏漫剧，也支持一键切换 9:16 竖屏短剧构图与视频尺寸。
                  </p>
                </div>
                <div>
                  <Label htmlFor="project-style-prompt">漫剧统一画风</Label>
                  <Input
                    id="project-style-prompt"
                    value={form.style_prompt || ""}
                    maxLength={240}
                    placeholder="留空沿用平台默认画风，或点下方预设"
                    onChange={(event) =>
                      setField("style_prompt", event.target.value)
                    }
                  />
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {COMIC_STYLE_PRESETS.map((preset) => (
                      <button
                        key={preset.id}
                        type="button"
                        title={preset.prompt}
                        onClick={() => setField("style_prompt", preset.prompt)}
                        className={`rounded-full border px-2.5 py-0.5 text-[11px] transition ${
                          form.style_prompt === preset.prompt
                            ? "border-vermilion bg-vermilion/10 font-medium text-vermilion"
                            : "border-line bg-canvas/70 text-muted hover:border-vermilion/40 hover:text-ink"
                        }`}
                      >
                        {preset.label}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
              {!creating && activeProject ? (
                <div>
                  <Label htmlFor="project-storage-path">项目存储路径</Label>
                  <Input
                    id="project-storage-path"
                    value={activeProject.storage_path}
                    readOnly
                    title={activeProject.storage_path}
                  />
                  <p className="mt-2 text-xs leading-5 text-muted">
                    角色、物品、场景、分镜图和分镜视频会分别存放在该目录的子文件夹中。
                  </p>
                </div>
              ) : null}
            </div>
          </Card>

          {/* ⑤ animate-ui Radix 无障碍手风琴：收起次级制作说明，保持主工作区低噪清爽 */}
          <AnimatedAccordion
            items={[
              {
                value: "pipeline",
                title: "7 步标准漫剧生产流说明",
                content:
                  "在「项目小说」确认存储目录与默认模型后，依次推进「剧本生成 → 素材库 → 分镜视频 → 配音工作台 → 视频合成」；也可随时进入「自由制作」独立编排单镜头素材与成片。",
              },
              {
                value: "storage",
                title: "本地目录与资产版本机制",
                content:
                  "每个项目独立落盘角色/场景/物品设定图、关键帧、分镜视频、对白音频与成片，历史版本可随时回溯切换，清理或重试单个失败任务不会覆盖已完成素材。",
              },
            ]}
          />
        </div>

        <div className="space-y-6">
          <Card className="p-5 sm:p-6">
            <div className="flex items-center justify-between gap-3">
              <h2 className="font-bold">默认接口</h2>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => navigate("/providers")}
              >
                管理接口
              </Button>
            </div>
            <div className="mt-5 space-y-4">
              {(
                [
                  ["text", "文字模型", "default_text_provider_id"],
                  ["image", "图片模型", "default_image_provider_id"],
                  ["video", "视频模型", "default_video_provider_id"],
                ] as const
              ).map(([kind, label, field]) => (
                <div key={kind}>
                  <Label htmlFor={`provider-${kind}`}>{label}</Label>
                  <Select
                    id={`provider-${kind}`}
                    value={String(form[field] || "")}
                    onChange={(event) => setField(field, event.target.value || null)}
                  >
                    <option value="">使用系统默认</option>
                    {providersByKind[kind].map((provider) => (
                      <option key={provider.id} value={provider.id}>
                        {provider.name}
                      </option>
                    ))}
                  </Select>
                </div>
              ))}
              {!providersQuery.isLoading &&
              providersByKind.text.length +
                providersByKind.image.length +
                providersByKind.video.length ===
                0 ? (
                <p className="rounded-xl border border-sky-200 bg-sky-50 px-3 py-2 text-xs leading-5 text-sky-800 dark:border-sky-500/25 dark:bg-sky-500/10 dark:text-sky-300">
                  尚未配置接口。可先使用默认 Mock Provider 跑通生产链。
                </p>
              ) : null}
            </div>
          </Card>

          {!creating ? (
            /* 00 liquid-glass 底座：轻折射焦点卡 + 液滴主行动按钮 */
            <GlassCard
              blur={2.5}
              tint={dark ? 0.56 : 0.84}
              className="glass-card-fallback rounded-card p-5 sm:p-6"
            >
              <p className="font-mono text-[11px] font-semibold uppercase tracking-[0.14em] text-vermilion">
                Next step
              </p>
              <h2 className="mt-1 font-bold text-ink">下一步</h2>
              <p className="mt-2 text-sm leading-6 text-muted">
                保存小说后，进入剧本生成；小说分析会在后台自动完成。
              </p>
              <div className="mt-4">
                <GlassActionButton
                  aria-label="进入剧本生成"
                  material="tinted"
                  size="md"
                  icon={<ArrowRight className="h-4 w-4" />}
                  className="w-full justify-between bg-vermilion text-white shadow-cta hover:bg-brand-hover"
                  pendingLabel="正在进入"
                  successLabel="已进入"
                  onAction={() => {
                    navigate("/writing");
                  }}
                >
                  进入剧本生成
                </GlassActionButton>
              </div>
            </GlassCard>
          ) : null}

          {!creating && projects.length > 1 ? (
            <Card className="p-5 sm:p-6">
              <h2 className="font-bold">项目切换</h2>
              <div className="mt-3 space-y-1.5">
                <AnimatedBackground
                  defaultValue={activeProjectId}
                  enableHover
                  className="rounded-2xl bg-vermilion/[0.08] dark:bg-vermilion/20"
                >
                  {projects.map((project) => (
                    <button
                      type="button"
                      key={project.id}
                      data-id={project.id}
                      onClick={() => selectProject(project.id)}
                      className={`flex w-full items-center gap-3 rounded-2xl border px-3 py-3 text-left transition ${
                        activeProjectId === project.id
                          ? "border-vermilion/60 bg-vermilion/[0.04]"
                          : "border-black/[0.06] bg-paper/70 hover:border-vermilion/30 dark:border-white/10 dark:bg-white/[0.03] dark:hover:border-white/20"
                      }`}
                    >
                      <FileText className="h-4 w-4 shrink-0 text-muted" />
                      <span className="min-w-0 flex-1 truncate text-sm font-semibold">
                        {project.name}
                      </span>
                    </button>
                  ))}
                </AnimatedBackground>
              </div>
            </Card>
          ) : null}

          {!creating ? (
            <Button
              variant="danger"
              className="w-full"
              busy={deleteMutation.isPending}
              onClick={() => {
                if (
                  activeProjectId &&
                  window.confirm(
                    `确认删除项目“${activeProject?.name}”及其全部本地媒体吗？此操作不可恢复。`,
                  )
                ) {
                  deleteMutation.mutate(activeProjectId);
                }
              }}
            >
              <Trash2 className="h-4 w-4" />
              删除当前项目
            </Button>
          ) : (
            <Button
              className="w-full"
              disabled={isLoading || !activeProject}
              onClick={() => setSearchParams({}, { replace: true })}
            >
              取消新建
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}
