import { ApiError, api, queryKeys } from "../../api/client";
import type { Asset, Shot } from "../../types/api";
import {
  readFreeSceneDefaultedShotIds,
  writeFreeSceneDefaultedShotIds,
} from "./storage";

export function selectedAssetContext(
  assets: Asset[],
  sceneId: string,
  characterIds: string[],
  propIds: string[],
): string {
  const groups = [
    ...assets
      .filter((asset) => asset.id === sceneId)
      .map((asset) => ({ label: "场景", asset })),
    ...assets
      .filter((asset) => characterIds.includes(asset.id))
      .map((asset) => ({ label: "角色", asset })),
    ...assets
      .filter((asset) => propIds.includes(asset.id))
      .map((asset) => ({ label: "物品", asset })),
  ];
  return groups
    .map(
      ({ label, asset }) =>
        `${label}「${asset.name}」设定：${asset.prompt.trim() || "以名称为准"}`,
    )
    .join("\n");
}

export function firstSceneAssetId(assets: Asset[]): string {
  return assets.find((asset) => asset.asset_type === "scene")?.id ?? "";
}

function mergeAssetContext(context: string, prompt: string): string {
  const trimmedPrompt = prompt.trim();
  const trimmedContext = context.trim();
  if (!trimmedPrompt) return "";
  if (!trimmedContext) return trimmedPrompt;
  if (trimmedPrompt.startsWith(trimmedContext)) return trimmedPrompt;
  return [trimmedContext, trimmedPrompt].join("\n\n");
}

export function customShotPayload({
  sceneAssetId,
  characterIds,
  propIds,
  duration,
  imagePrompt,
  videoPrompt,
  assetContext,
  transitionFromPrev = "scene_change",
}: {
  sceneAssetId: string;
  characterIds: string[];
  propIds: string[];
  duration: number;
  imagePrompt: string;
  videoPrompt: string;
  assetContext: string;
  transitionFromPrev?: Shot["transition_from_prev"];
}): Partial<Shot> {
  const payload: Partial<Shot> = {
    source_type: "screenplay",
    source_ref: "manual",
    duration_sec: duration,
    image_prompt_override: mergeAssetContext(assetContext, imagePrompt),
    video_prompt_override: mergeAssetContext(assetContext, videoPrompt),
    character_ids: characterIds,
    prop_ids: propIds,
    transition_from_prev: transitionFromPrev,
  };
  if (sceneAssetId) {
    payload.scene_asset_id = sceneAssetId;
  }
  return payload;
}

export const FREE_SHOT_SLOT_COUNT = 8;

export function missingFreeShotNumbers(shots: Shot[]): number[] {
  const existing = new Set(
    shots
      .filter((shot) => shot.source_ref === "manual")
      .map((shot) => shot.shot_no),
  );
  const missing: number[] = [];
  for (let no = 1; no <= FREE_SHOT_SLOT_COUNT; no += 1) {
    if (!existing.has(no)) missing.push(no);
  }
  return missing;
}

export function freeShotSlotPayload(
  no: number,
): ReturnType<typeof customShotPayload> {
  return {
    ...customShotPayload({
      sceneAssetId: "",
      characterIds: [],
      propIds: [],
      duration: 6,
      imagePrompt: "",
      videoPrompt: "",
      assetContext: "",
      transitionFromPrev: no === 1 ? "scene_change" : "continuous",
    }),
    shot_no: no,
    shot_order: no,
  };
}

// 章节级 8 槽补齐单飞：同章节并发挂载复用同一次执行；
// 409（分镜编号已存在，含「分镜编号已存在」中文文案）视为已有，不报错。
const freeSlotEnsureInFlight = new Map<string, Promise<void>>();

export function ensureFreeShotSlots(
  chapterId: string,
  queryClient?: {
    invalidateQueries: (
      filters: Record<string, unknown>,
    ) => Promise<unknown> | unknown;
  },
): Promise<void> {
  const existing = freeSlotEnsureInFlight.get(chapterId);
  if (existing) return existing;
  // holder 先初始化再启动异步体：并发挂载在同步段内复用同一 promise，
  // 保证 8 槽补齐单飞；finally 用 holder.current 比对，避免自引用 TDZ。
  const holder: { current: Promise<void> | null } = { current: null };
  holder.current = (async () => {
    try {
      const list = await api.shots.list(chapterId);
      const missing = missingFreeShotNumbers(list);
      for (const no of missing) {
        try {
          await api.shots.create(chapterId, freeShotSlotPayload(no));
        } catch (error) {
          // 补齐窗口内已有同号分镜：视为已有，继续补下一个，不中断 8 槽语义。
          if (error instanceof ApiError && error.status === 409) continue;
          if (
            error instanceof Error &&
            error.message.includes("分镜编号已存在")
          ) {
            continue;
          }
          throw error;
        }
      }
      if (queryClient) {
        await queryClient.invalidateQueries({
          queryKey: queryKeys.shots(chapterId),
        });
      }
    } finally {
      if (freeSlotEnsureInFlight.get(chapterId) === holder.current) {
        freeSlotEnsureInFlight.delete(chapterId);
      }
    }
  })();
  freeSlotEnsureInFlight.set(chapterId, holder.current);
  return holder.current;
}

/** 8 槽草稿水合：创建后重取一次，按 shot_no 对齐草稿并应用场景默认值；跳过用户已修改的槽位。 */
export async function hydrateFreeSlotDrafts(
  chapterId: string,
  projectId: string,
  setDrafts: (
    updater:
      | FreeShotSlotDraft[]
      | ((current: FreeShotSlotDraft[]) => FreeShotSlotDraft[]),
  ) => void,
  isCancelled?: () => boolean,
  dirtyIndices?: Set<number>,
): Promise<void> {
  const list = await api.shots.list(chapterId);
  if (isCancelled?.()) return;
  const assetList = await api.assets.list(projectId);
  if (isCancelled?.()) return;
  const defaultSceneAssetId = firstSceneAssetId(assetList);
  const defaultedShotIds = readFreeSceneDefaultedShotIds();
  let defaultsApplied = false;
  const nextDrafts = Array.from({ length: FREE_SHOT_SLOT_COUNT }, (_, index) => {
    const shot = list.find(
      (item) => item.source_ref === "manual" && item.shot_no === index + 1,
    );
    if (!shot) return emptyFreeShotDraft();
    const draft = draftFromFreeShot(shot, assetList);
    const nextDraft = applyFreeSceneDefault(
      draft,
      defaultSceneAssetId,
      defaultedShotIds.has(shot.id),
    );
    if (nextDraft !== draft) {
      defaultedShotIds.add(shot.id);
      defaultsApplied = true;
    }
    return nextDraft;
  });
  setDrafts((current) =>
    nextDrafts.map((draft, index) =>
      dirtyIndices?.has(index) && current[index] ? current[index] : draft,
    ),
  );
  if (defaultsApplied) {
    writeFreeSceneDefaultedShotIds(defaultedShotIds);
  }
}

export type FreeShotSlotDraft = {
  sceneAssetId: string;
  characterIds: string[];
  propIds: string[];
  imagePrompt: string;
  videoPrompt: string;
  duration: number;
};

export const emptyFreeShotDraft = (): FreeShotSlotDraft => ({
  sceneAssetId: "",
  characterIds: [],
  propIds: [],
  imagePrompt: "",
  videoPrompt: "",
  duration: 6,
});

export function applyFreeSceneDefault(
  draft: FreeShotSlotDraft,
  defaultSceneAssetId: string,
  alreadyDefaulted: boolean,
): FreeShotSlotDraft {
  if (
    alreadyDefaulted ||
    draft.sceneAssetId ||
    !defaultSceneAssetId ||
    draft.imagePrompt.trim() ||
    draft.videoPrompt.trim()
  ) {
    return draft;
  }
  return { ...draft, sceneAssetId: defaultSceneAssetId };
}

function stripMergedContext(text: string, context: string): string {
  const trimmedContext = context.trim();
  if (!trimmedContext || !text.trim().startsWith(trimmedContext)) return text;
  return text
    .slice(text.indexOf(trimmedContext) + trimmedContext.length)
    .replace(/^\s+/, "");
}

export function draftFromFreeShot(
  shot: Shot,
  assets: Asset[] = [],
): FreeShotSlotDraft {
  const assetContext = selectedAssetContext(
    assets,
    shot.scene_asset_id ?? "",
    shot.character_ids ?? [],
    shot.prop_ids ?? [],
  );
  return {
    sceneAssetId: shot.scene_asset_id ?? "",
    characterIds: shot.character_ids ?? [],
    propIds: shot.prop_ids ?? [],
    imagePrompt: stripMergedContext(
      shot.image_prompt_override || "",
      assetContext,
    ),
    videoPrompt: stripMergedContext(
      shot.video_prompt_override || "",
      assetContext,
    ),
    duration: shot.duration_sec ?? 6,
  };
}
