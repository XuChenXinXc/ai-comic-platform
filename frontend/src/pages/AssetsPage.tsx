import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ImagePlus,
  ImageOff,
  Merge,
  Pencil,
  Plus,
  Trash2,
  WandSparkles,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { toast } from "sonner";
import { api, mediaUrl, queryKeys } from "../api/client";
import { AssetImagePanel } from "./AssetImagesPage";
import { ChapterSelector } from "../components/chapter-selector";
import { ConfirmModal } from "../components/confirm-modal";
import { ImagePreview } from "../components/image-preview";
import { JsonEditor } from "../components/json-editor";
import { SlidingNumber } from "../components/libraries/motion-primitives/sliding-number";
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
  Modal,
  Select,
  Tabs,
  Textarea,
} from "../components/ui";
import { useChapter } from "../hooks/use-chapter";
import { useProject } from "../hooks/use-project";
import { notifyBatchResult } from "../lib/batch-toast";
import { formatError, parseJson } from "../lib/utils";
import type { Asset, AssetType } from "../types/api";

function profileSummaryValues(value: unknown): string[] {
  if (typeof value === "string") return value.trim() ? [value.trim()] : [];
  if (Array.isArray(value)) return value.flatMap(profileSummaryValues);
  if (value && typeof value === "object") {
    return Object.values(value).flatMap(profileSummaryValues);
  }
  return [];
}

const labels: Record<AssetType, { name: string; single: string; description: string }> =
  {
    character: {
      name: "角色",
      single: "角色",
      description: "稳定外貌、服装、标志性特征与表演习惯。",
    },
    scene: {
      name: "场景",
      single: "场景",
      description: "空间布局、时间天气、光线与色彩氛围。",
    },
    prop: {
      name: "物品",
      single: "物品",
      description: "承担剧情功能或影响跨镜头一致性的关键物品。",
    },
  };

function blankAsset(projectId: string, type: AssetType): Partial<Asset> {
  return {
    project_id: projectId,
    asset_type: type,
    name: "",
    profile_json: {},
    prompt: "",
    negative_prompt: "",
    consistency_json: [],
    composition: "",
    importance: "normal",
    status: "draft",
  };
}

export function AssetsPage() {
  const queryClient = useQueryClient();
  const { activeProjectId } = useProject();
  const { activeChapterId } = useChapter();
  const [type, setType] = useState<AssetType>("character");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [editing, setEditing] = useState<Asset | "new" | null>(null);
  const [confirmAction, setConfirmAction] = useState<
    | { kind: "merge"; count: number }
    | { kind: "delete"; asset: Asset }
    | null
  >(null);
  const [form, setForm] = useState<Partial<Asset>>(
    blankAsset(activeProjectId, "character"),
  );
  const [consistencyText, setConsistencyText] = useState("");
  const [profileValid, setProfileValid] = useState(true);

  const query = useQuery({
    queryKey: queryKeys.assets(activeProjectId),
    queryFn: () => api.assets.list(activeProjectId),
    enabled: Boolean(activeProjectId),
  });
  const allAssets = useMemo(() => query.data || [], [query.data]);
  const filtered = useMemo(
    () => allAssets.filter((asset) => asset.asset_type === type),
    [allAssets, type],
  );
  const assetStats = useMemo(
    () => ({
      total: allAssets.length,
      imaged: allAssets.filter(
        (asset) => asset.current_image?.status === "completed",
      ).length,
      core: allAssets.filter((asset) => asset.importance === "core").length,
      stale: allAssets.filter((asset) => Boolean(asset.is_stale)).length,
    }),
    [allAssets],
  );

  useEffect(() => {
    setSelected(new Set());
  }, [activeProjectId, type]);

  useEffect(() => {
    setEditing(null);
    setConfirmAction(null);
  }, [activeProjectId]);

  const invalidate = () =>
    queryClient.invalidateQueries({
      predicate: (query) =>
        Array.isArray(query.queryKey) &&
        query.queryKey[0] === "assets" &&
        query.queryKey[1] === activeProjectId,
    });

  const taskMutation = useMutation({
    mutationFn: async ({
      action,
    }: {
      action: "extractCurrent" | "extractAll";
    }) => {
      if (action === "extractAll") {
        return api.assets.extract(activeChapterId);
      }
      return api.assets.extract(activeChapterId, { asset_types: [type] });
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      toast.success("任务已进入队列，可在任务中心查看进度");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const imageBatchMutation = useMutation({
    mutationFn: () =>
      api.assets.images.batch(activeProjectId, {
        ids: selected.size ? [...selected] : undefined,
        asset_type: selected.size ? undefined : type,
      }),
    onSuccess: async (result) => {
      await queryClient.invalidateQueries({
        queryKey: queryKeys.jobs(activeProjectId),
      });
      notifyBatchResult(result, "素材图片", {
        formatFailure: ({ target_id, error }) => {
          const asset = allAssets.find((item) => item.id === target_id);
          return `素材 ${asset?.name ?? target_id}：${error}`;
        },
      });
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const saveMutation = useMutation({
    mutationFn: (vars: {
      mode: "new" | "edit";
      assetId?: string;
      projectId: string;
      body: Partial<Asset>;
    }) =>
      vars.mode === "new"
        ? api.assets.create(vars.projectId, vars.body)
        : api.assets.update(vars.assetId!, vars.body),
    onSuccess: async (_, vars) => {
      await invalidate();
      toast.success(vars.mode === "new" ? "素材已添加" : "素材已保存");
      setEditing(null);
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => api.assets.remove(id),
    onSuccess: async () => {
      await invalidate();
      toast.success("素材已删除");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const mergeMutation = useMutation({
    mutationFn: (ids: string[]) => api.assets.merge(activeProjectId, ids),
    onSuccess: async () => {
      setSelected(new Set());
      await invalidate();
      toast.success("重复素材已合并");
    },
    onError: (error) => toast.error(formatError(error)),
  });

  const openNew = () => {
    setForm(blankAsset(activeProjectId, type));
    setConsistencyText("");
    setProfileValid(true);
    setEditing("new");
  };
  const openEdit = (asset: Asset) => {
    const keywords = parseJson<string[]>(
      asset.consistency_keywords ?? asset.consistency_json,
      [],
    );
    setForm({
      ...asset,
      profile_json: parseJson(asset.profile ?? asset.profile_json, {}),
      consistency_json: keywords,
    });
    setConsistencyText(keywords.join("\n"));
    setProfileValid(true);
    setEditing(asset);
  };

  return (
    <ProjectRequired>
      <div>
        <PageHeader
          eyebrow="Step 03 / Asset library"
          title="素材库"
          description="提取小说中的角色、场景与物品后自动补齐最终提示词，并在同一页面管理素材图片和历史版本。"
          actions={
            <>
              <ChapterSelector />
              <Button onClick={openNew}>
                <Plus className="h-4 w-4" />
                新增{labels[type].single}
              </Button>
              <Button
                busy={
                  taskMutation.isPending &&
                  taskMutation.variables?.action === "extractCurrent"
                }
                disabled={!activeChapterId}
                title={
                  activeChapterId
                    ? undefined
                    : "请先在剧本或项目管理中创建章节后再提取素材"
                }
                onClick={() =>
                  taskMutation.mutate({ action: "extractCurrent" })
                }
              >
                <WandSparkles className="h-4 w-4" />
                提取当前分类
              </Button>
              <Button
                variant="primary"
                busy={imageBatchMutation.isPending}
                disabled={!filtered.length}
                onClick={() => imageBatchMutation.mutate()}
              >
                <ImagePlus className="h-4 w-4" />
                {selected.size
                  ? `生成所选素材图（${selected.size}）`
                  : `批量生成${labels[type].name}图`}
              </Button>
            </>
          }
        />

        {/* ai-workbench 资产质量概览：与下方分类 Tabs 职责分离，不重复切换行 */}
        <div className="mb-5 grid grid-cols-2 gap-3 lg:grid-cols-4">
          <div className="rounded-2xl border border-black/[0.07] bg-paper/90 px-4 py-3 dark:border-white/[0.09] dark:bg-[#11141B]">
            <p className="text-xs font-medium text-muted">资产总数</p>
            <div className="mt-1 font-mono text-2xl font-semibold text-ink">
              <SlidingNumber value={assetStats.total} />
            </div>
          </div>
          <div className="rounded-2xl border border-black/[0.07] bg-paper/90 px-4 py-3 dark:border-white/[0.09] dark:bg-[#11141B]">
            <p className="text-xs font-medium text-muted">已生成参考图</p>
            <div className="mt-1 flex items-baseline gap-1 font-mono text-2xl font-semibold text-vermilion">
              <SlidingNumber value={assetStats.imaged} />
              <span className="text-xs font-medium text-muted">
                / {assetStats.total}
              </span>
            </div>
          </div>
          <div className="rounded-2xl border border-black/[0.07] bg-paper/90 px-4 py-3 dark:border-white/[0.09] dark:bg-[#11141B]">
            <p className="text-xs font-medium text-muted">核心设定</p>
            <div className="mt-1 font-mono text-2xl font-semibold text-ink">
              <SlidingNumber value={assetStats.core} />
            </div>
          </div>
          <div className="rounded-2xl border border-black/[0.07] bg-paper/90 px-4 py-3 dark:border-white/[0.09] dark:bg-[#11141B]">
            <p className="text-xs font-medium text-muted">待核对更新</p>
            <div
              className={`mt-1 font-mono text-2xl font-semibold ${
                assetStats.stale > 0
                  ? "text-amber-600 dark:text-amber-400"
                  : "text-emerald-600 dark:text-emerald-400"
              }`}
            >
              <SlidingNumber value={assetStats.stale} />
            </div>
          </div>
        </div>

        <div className="mb-5 flex flex-col justify-between gap-3 lg:flex-row lg:items-center">
          <Tabs
            value={type}
            onChange={(value) => setType(value as AssetType)}
            items={(Object.keys(labels) as AssetType[]).map((item) => ({
              value: item,
              label: labels[item].name,
              count: allAssets.filter((asset) => asset.asset_type === item).length,
            }))}
          />
          <div className="flex flex-wrap items-center gap-2">
            {selected.size >= 2 ? (
              <Button
                size="sm"
                busy={mergeMutation.isPending}
                onClick={() =>
                  setConfirmAction({ kind: "merge", count: selected.size })
                }
              >
                <Merge className="h-4 w-4" />
                合并所选
              </Button>
            ) : null}
            <Button
              variant="ghost"
              size="sm"
              busy={
                taskMutation.isPending &&
                taskMutation.variables?.action === "extractAll"
              }
              disabled={!activeChapterId}
              title={
                activeChapterId
                  ? undefined
                  : "请先在剧本或项目管理中创建章节后再提取素材"
              }
              onClick={() => taskMutation.mutate({ action: "extractAll" })}
            >
              一键提取全部素材
            </Button>
          </div>
        </div>

        <p className="mb-5 text-sm text-muted">{labels[type].description}</p>

        {query.isLoading ? <LoadingState label="正在读取素材库…" /> : null}
        {query.error ? (
          <ErrorState
            message={formatError(query.error)}
            onRetry={() => void query.refetch()}
          />
        ) : null}
        {!query.isLoading && !query.error && !filtered.length ? (
          <EmptyState
            title={`还没有${labels[type].name}`}
            description={`可以从当前小说提取${labels[type].name}，也可以手工新增。提取时同类型同名项会合并更新。`}
            action={
              <div className="flex flex-wrap justify-center gap-2">
                <Button
                  variant="primary"
                  busy={taskMutation.isPending}
                  disabled={!activeChapterId}
                  title={
                    activeChapterId
                      ? undefined
                      : "请先在剧本或项目管理中创建章节后再提取素材"
                  }
                  onClick={() =>
                    taskMutation.mutate({ action: "extractCurrent" })
                  }
                >
                  提取{labels[type].name}
                </Button>
                <Button onClick={openNew}>手工新增</Button>
              </div>
            }
          />
        ) : null}

        <div className="grid gap-4 xl:grid-cols-2">
          {filtered.map((asset) => {
            const profile = parseJson<Record<string, unknown>>(
              asset.profile ?? asset.profile_json,
              {},
            );
            const description = Object.values(profile)
              .flatMap(profileSummaryValues)
              .slice(0, 3)
              .join(" · ");
            const stale = Boolean(asset.is_stale);
            return (
              <Card key={asset.id} className="overflow-hidden">
                <div className="grid sm:grid-cols-[150px_minmax(0,1fr)]">
                  <div className="relative min-h-40 border-b border-line bg-[#0b0b0d] sm:border-b-0 sm:border-r">
                    {asset.current_image && mediaUrl(asset.current_image) ? (
                      <ImagePreview
                        src={mediaUrl(asset.current_image)}
                        alt={`${asset.name}当前参考图`}
                        buttonClassName="h-full"
                        imageClassName="h-full min-h-40 w-full object-cover"
                      />
                    ) : (
                      <div className="flex h-full min-h-40 items-center justify-center text-white/35">
                        <ImageOff className="h-7 w-7" />
                      </div>
                    )}
                    <label className="absolute left-3 top-3 z-10 flex h-7 w-7 cursor-pointer items-center justify-center rounded border border-white/20 bg-black/55">
                      <input
                        type="checkbox"
                        className="accent-vermilion"
                        checked={selected.has(asset.id)}
                        aria-label={`选择 ${asset.name}`}
                        onChange={(event) =>
                          setSelected((current) => {
                            const next = new Set(current);
                            if (event.target.checked) next.add(asset.id);
                            else next.delete(asset.id);
                            return next;
                          })
                        }
                      />
                    </label>
                  </div>
                  <div className="min-w-0 p-5">
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <h2 className="truncate text-lg font-bold">{asset.name}</h2>
                          {asset.importance === "core" ? (
                            <Badge className="border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-300">
                              核心
                            </Badge>
                          ) : null}
                          <StatusBadge status={asset.status} />
                        </div>
                        <p className="mt-2 line-clamp-2 text-sm leading-6 text-muted">
                          {description || "尚未填写完整素材描述"}
                        </p>
                      </div>
                      <Button
                        size="icon"
                        variant="ghost"
                        aria-label={`编辑 ${asset.name}`}
                        onClick={() => openEdit(asset)}
                      >
                        <Pencil className="h-4 w-4" />
                      </Button>
                    </div>

                    {stale ? (
                      <div className="mt-3">
                        <StaleNotice
                          compact
                          reason="小说来源已变化，请核对该素材是否仍参与当前剧情。"
                        />
                      </div>
                    ) : null}

                    <div className="mt-4 rounded-2xl border border-black/[0.06] bg-paper/60 p-3 dark:border-white/10 dark:bg-white/[0.05]">
                      <p className="text-[10px] font-bold uppercase tracking-[0.14em] text-muted">
                        最终提示词
                      </p>
                      <p className="mt-2 max-h-44 overflow-y-auto whitespace-pre-wrap text-xs leading-5 text-muted">
                        {asset.compiled_prompt || asset.prompt}
                      </p>
                    </div>
                  </div>
                </div>
                <AssetImagePanel asset={asset} />
                {asset.asset_type === "scene" ? (
                  <SceneFamilyHint asset={asset} />
                ) : null}
              </Card>
            );
          })}
        </div>

        <Modal
          open={Boolean(editing)}
          closable={!saveMutation.isPending}
          onClose={() => {
            if (!saveMutation.isPending) setEditing(null);
          }}
          title={editing === "new" ? `新增${labels[type].single}` : "编辑素材"}
          description="保存档案和视觉细节后，最终提示词会自动按固定模板更新。"
          wide
          footer={
            <>
              {editing && editing !== "new" ? (
                <Button
                  variant="danger"
                  className="mr-auto"
                  disabled={saveMutation.isPending}
                  busy={
                    deleteMutation.isPending &&
                    deleteMutation.variables === editing.id
                  }
                  onClick={() =>
                    setConfirmAction({ kind: "delete", asset: editing })
                  }
                >
                  <Trash2 className="h-4 w-4" />
                  删除
                </Button>
              ) : null}
              <Button
                disabled={saveMutation.isPending}
                onClick={() => setEditing(null)}
              >
                取消
              </Button>
              <Button
                variant="primary"
                busy={saveMutation.isPending}
                disabled={!form.name?.trim() || !profileValid}
                onClick={() => {
                  if (!editing) return;
                  const keywords = consistencyText
                    .split("\n")
                    .map((item) => item.trim())
                    .filter(Boolean);
                  saveMutation.mutate({
                    mode: editing === "new" ? "new" : "edit",
                    assetId: editing === "new" ? undefined : editing.id,
                    projectId: activeProjectId,
                    body: { ...form, consistency_json: keywords },
                  });
                }}
              >
                保存素材
              </Button>
            </>
          }
        >
          <div className="grid gap-5 lg:grid-cols-2">
            <div className="space-y-5">
              <div className="grid gap-4 sm:grid-cols-2">
                <div>
                  <Label htmlFor="asset-name">名称</Label>
                  <Input
                    id="asset-name"
                    value={form.name || ""}
                    onChange={(event) =>
                      setForm((current) => ({
                        ...current,
                        name: event.target.value,
                      }))
                    }
                  />
                </div>
                <div>
                  <Label htmlFor="asset-importance">重要程度</Label>
                  <Select
                    id="asset-importance"
                    value={form.importance || "normal"}
                    onChange={(event) =>
                      setForm((current) => ({
                        ...current,
                        importance: event.target.value as Asset["importance"],
                      }))
                    }
                  >
                    <option value="normal">普通素材</option>
                    <option value="core">核心素材</option>
                  </Select>
                </div>
              </div>
              {form.asset_type === "scene" ? (
                <div className="rounded-2xl border border-black/[0.06] bg-paper/60 p-4 space-y-3 dark:border-white/10 dark:bg-white/[0.04]">
                  <div>
                    <Label htmlFor="asset-scene-family">场景族名称（scene_family）</Label>
                    <Input
                      id="asset-scene-family"
                      placeholder="同一建筑群/院落填相同族名，如：苏府建筑群"
                      value={
                        typeof parseJson<Record<string, unknown>>(form.profile_json, {})
                          .scene_family === "string"
                          ? String(
                              parseJson<Record<string, unknown>>(form.profile_json, {})
                                .scene_family,
                            )
                          : ""
                      }
                      onChange={(event) => {
                        const value = event.target.value;
                        setForm((current) => {
                          const profile = {
                            ...parseJson<Record<string, unknown>>(current.profile_json, {}),
                          };
                          if (value.trim()) {
                            profile.scene_family = value;
                          } else {
                            delete profile.scene_family;
                            delete profile.family_anchor;
                          }
                          return { ...current, profile_json: profile };
                        });
                      }}
                    />
                  </div>
                  <label className="flex items-center gap-2 text-xs text-muted cursor-pointer">
                    <input
                      type="checkbox"
                      className="h-4 w-4 accent-vermilion"
                      checked={Boolean(
                        parseJson<Record<string, unknown>>(form.profile_json, {})
                          .family_anchor,
                      )}
                      onChange={(event) => {
                        const checked = event.target.checked;
                        setForm((current) => {
                          const profile = {
                            ...parseJson<Record<string, unknown>>(current.profile_json, {}),
                          };
                          if (checked) {
                            profile.family_anchor = true;
                          } else {
                            delete profile.family_anchor;
                          }
                          return { ...current, profile_json: profile };
                        });
                      }}
                    />
                    <span>设为族锚点场景（family_anchor，同族其他空间生图将参考本场景）</span>
                  </label>
                </div>
              ) : null}
              <JsonEditor
                label="素材档案"
                value={parseJson(form.profile_json, {})}
                onChange={(value) =>
                  setForm((current) => ({
                    ...current,
                    profile_json: value as Record<string, unknown>,
                  }))
                }
                onValidityChange={setProfileValid}
                rows={19}
              />
            </div>
            <div className="space-y-4">
              <div>
                <Label htmlFor="asset-prompt">视觉细节补充</Label>
                <Textarea
                  id="asset-prompt"
                  rows={7}
                  value={form.prompt || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      prompt: event.target.value,
                    }))
                  }
                />
              </div>
              <div>
                <Label htmlFor="asset-negative">负向提示词</Label>
                <Textarea
                  id="asset-negative"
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
              <div>
                <Label htmlFor="asset-consistency">
                  一致性关键词（每行一个）
                </Label>
                <Textarea
                  id="asset-consistency"
                  rows={4}
                  value={consistencyText}
                  onChange={(event) => setConsistencyText(event.target.value)}
                />
              </div>
              <div>
                <Label htmlFor="asset-composition">构图建议</Label>
                <Textarea
                  id="asset-composition"
                  rows={3}
                  value={form.composition || ""}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      composition: event.target.value,
                    }))
                  }
                />
              </div>
            </div>
          </div>
        </Modal>

        <ConfirmModal
          open={confirmAction !== null}
          onClose={() => setConfirmAction(null)}
          onConfirm={() => {
            const action = confirmAction;
            if (!action) return;
            if (action.kind === "merge") {
              mergeMutation.mutate([...selected], {
                onSuccess: () => setConfirmAction(null),
              });
            } else {
              deleteMutation.mutate(action.asset.id, {
                onSuccess: () => {
                  setConfirmAction(null);
                  setEditing(null);
                },
              });
            }
          }}
          title={confirmAction?.kind === "merge" ? "合并所选素材" : "删除素材"}
          description={
            confirmAction?.kind === "merge"
              ? `确认合并所选 ${confirmAction.count} 个${labels[type].name}吗？将保留第一项为主记录。`
              : confirmAction?.kind === "delete"
                ? `确认删除“${confirmAction.asset.name}”吗？其历史媒体版本也会一并删除。`
                : undefined
          }
          confirmText={confirmAction?.kind === "merge" ? "确认合并" : "确认删除"}
          confirmVariant={confirmAction?.kind === "delete" ? "danger" : "primary"}
          busy={mergeMutation.isPending || deleteMutation.isPending}
        >
          <p className="text-sm text-muted">
            {confirmAction?.kind === "merge"
              ? "其余选中记录的关联引用与资料将并入主记录。"
              : "此操作不可撤销。"}
          </p>
        </ConfirmModal>
      </div>
    </ProjectRequired>
  );
}

/** 场景族信息提示：锚点场景与族成员生成时的参考关系。 */
function SceneFamilyHint({ asset }: { asset: Asset }) {
  const profile = parseJson<Record<string, unknown>>(
    asset.profile ?? asset.profile_json,
    {},
  );
  const family = typeof profile.scene_family === "string" ? profile.scene_family.trim() : "";
  if (!family) return null;
  const isAnchor = Boolean(profile.family_anchor);
  return (
    <div className="border-t border-black/[0.06] bg-canvas/70 p-5 dark:border-white/10 dark:bg-white/[0.03]">
      <p className="text-xs font-bold uppercase tracking-[0.14em] text-muted">
        场景族（Scene Family）
      </p>
      <p className="mt-1 text-xs leading-5 text-muted">
        {isAnchor
          ? `「${family}」锚点场景：同族其他空间生成时将参考本场景图。`
          : `「${family}」：生成场景图时将参考族内锚点场景的当前图，保证同一建筑群外观一致。`}
      </p>
    </div>
  );
}
