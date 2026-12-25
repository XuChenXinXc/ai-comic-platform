import { api } from "../../api/client";
import type { ApiProvider, AssetType, Project, Shot } from "../../types/api";

export const RUNNING = new Set([
  "queued",
  "running",
  "generating",
  "waiting_provider",
  "downloading",
]);

// 本地存储键统一收敛到 `ai-comic-platform:free-create:` 前缀，避免与其他页面键串味；
// 旧键通过 migrateFreeCreateStorageKeys 一次性迁移（新键已有值时不覆盖）。
const FREE_CREATE_STORAGE_PREFIX = "ai-comic-platform:free-create:";
export const FREE_PROJECT_IDS_KEY = `${FREE_CREATE_STORAGE_PREFIX}project-ids`;
export const FREE_PROJECT_ID_KEY = `${FREE_CREATE_STORAGE_PREFIX}project-id`;
export const FREE_SCENE_DEFAULTED_SHOT_IDS_KEY = `${FREE_CREATE_STORAGE_PREFIX}scene-defaulted-shot-ids`;
export const FREE_IMAGE_PROVIDER_KEY = `${FREE_CREATE_STORAGE_PREFIX}image-provider`;
export const FREE_VIDEO_PROVIDER_KEY = `${FREE_CREATE_STORAGE_PREFIX}video-provider`;
export const FREE_RESOLUTION_KEY = `${FREE_CREATE_STORAGE_PREFIX}resolution`;
export const FREE_ANIME_CADENCE_KEY = `${FREE_CREATE_STORAGE_PREFIX}anime-cadence`;

export const LEGACY_STORAGE_KEY_MAP: Record<string, string> = {
  "free-create-project-ids": FREE_PROJECT_IDS_KEY,
  "free-create-project-id": FREE_PROJECT_ID_KEY,
  "free-create-scene-defaulted-shot-ids": FREE_SCENE_DEFAULTED_SHOT_IDS_KEY,
  "manual-image-provider": FREE_IMAGE_PROVIDER_KEY,
  "manual-video-provider": FREE_VIDEO_PROVIDER_KEY,
  "manual-resolution": FREE_RESOLUTION_KEY,
  "manual-anime-cadence": FREE_ANIME_CADENCE_KEY,
};

/** 旧存储键 → 新前缀键一次性迁移；迁移后删除旧键。行为保持不变，只换键名。 */
export function migrateFreeCreateStorageKeys(): void {
  try {
    for (const [legacyKey, nextKey] of Object.entries(
      LEGACY_STORAGE_KEY_MAP,
    )) {
      const legacyValue = localStorage.getItem(legacyKey);
      if (legacyValue === null) continue;
      if (localStorage.getItem(nextKey) === null) {
        localStorage.setItem(nextKey, legacyValue);
      }
      localStorage.removeItem(legacyKey);
    }
  } catch (error) {
    console.warn("自由制作本地存储键迁移失败：", error);
  }
}

// FREE_PROJECT_IDS 是旧版多项目记录键，现仅作兼容读取（旧项目打标转换用）；
// 当前活跃项目以 FREE_PROJECT_ID 为唯一真源，不再双轨写入。
export const legacyFreeNames = new Set(["手动分镜", "手动"]);

export const assetLabels: Record<AssetType, string> = {
  character: "角色",
  scene: "场景",
  prop: "物品",
};

export const assetTypes = Object.keys(assetLabels) as AssetType[];

export function safeStorageGet(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function safeStorageSet(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // localStorage 不可用时静默降级
  }
}

export function safeStorageRemove(key: string): void {
  try {
    localStorage.removeItem(key);
  } catch {
    // localStorage 不可用时静默降级
  }
}

export function readFreeProjectIds(): string[] {
  migrateFreeCreateStorageKeys();
  try {
    const value = JSON.parse(safeStorageGet(FREE_PROJECT_IDS_KEY) ?? "[]");
    return Array.isArray(value)
      ? value.filter((item): item is string => typeof item === "string")
      : [];
  } catch {
    return [];
  }
}

export function readFreeSceneDefaultedShotIds(): Set<string> {
  migrateFreeCreateStorageKeys();
  try {
    const value = JSON.parse(
      safeStorageGet(FREE_SCENE_DEFAULTED_SHOT_IDS_KEY) ?? "[]",
    );
    return new Set(
      Array.isArray(value)
        ? value.filter((item): item is string => typeof item === "string")
        : [],
    );
  } catch {
    return new Set();
  }
}

export function writeFreeSceneDefaultedShotIds(ids: Set<string>) {
  safeStorageSet(FREE_SCENE_DEFAULTED_SHOT_IDS_KEY, JSON.stringify([...ids]));
}

export function nextFreeProjectName(existingNames: string[]): string {
  const names = new Set(existingNames.map((name) => name.trim()));
  if (!names.has("自由制作")) return "自由制作";
  let index = 2;
  while (names.has(`自由制作 ${index}`)) index += 1;
  return `自由制作 ${index}`;
}

export function nextShotTransition(
  existingShotCount: number,
): Shot["transition_from_prev"] {
  return existingShotCount === 0 ? "scene_change" : "continuous";
}

export function isTianyueVideoProvider(
  provider: ApiProvider | undefined,
): boolean {
  return Boolean(
    provider?.base_url?.toLowerCase().includes("api.tianyue.xyz"),
  );
}

/**
 * 校验自由制作分镜位时长是否合法。
 * NaN、Infinity 等非法数值与小于 5 秒统一视为非法：
 * 批量生成跳过该槽，单槽保存与生成按钮禁用，保证两处判定一致。
 * 天岳固定 15 秒模式由调用方先行豁免，本函数只判断数值本身。
 */
export function isSlotDurationValid(duration: number): boolean {
  return Number.isFinite(duration) && duration >= 5 && duration <= 15;
}

// 任务状态轮询连续失败达到该次数后停止轮询，等待用户手动重试
export const POLL_FAILURE_LIMIT = 3;

export function freeProjectPayload(name: string) {
  return {
    name,
    source_text: "",
    style_prompt: "",
    aspect_ratio: "16:9",
    image_size: "2048x1152",
    video_size: "16:9",
    default_duration_sec: 6,
    is_free_create: true,
  };
}

export type FreeProjectBootstrap = {
  projects: Project[];
  projectId: string;
  chapterId: string;
};

async function bootstrapFreeProjects(): Promise<FreeProjectBootstrap> {
  migrateFreeCreateStorageKeys();
  // 兼容旧数据：早期自由制作项目只靠名称或本地存储识别。
  // 这里一次性把尚未打标的旧项目转成自由制作项目，之后统一按标记区分。
  const savedIds = readFreeProjectIds();
  const allProjects = await api.projects.list();
  const pendingConversion = allProjects.filter(
    (project) =>
      !project.is_free_create &&
      (legacyFreeNames.has(project.name) ||
        /^自由制作(\s+\d+)?$/.test(project.name.trim()) ||
        savedIds.includes(project.id)),
  );
  for (const project of pendingConversion) {
    await api.projects.update(project.id, { is_free_create: true });
  }

  let list = await api.projects.list({ kind: "free" });
  const usedNames = new Set(list.map((project) => project.name.trim()));
  for (const project of list.filter((item) =>
    legacyFreeNames.has(item.name),
  )) {
    const nextName = nextFreeProjectName([...usedNames]);
    usedNames.add(nextName);
    await api.projects.update(project.id, { name: nextName });
    project.name = nextName;
  }

  if (!list.length) {
    const created = await api.projects.create(
      freeProjectPayload(nextFreeProjectName(list.map((p) => p.name))),
    );
    list = [created];
  }

  const storedId = safeStorageGet(FREE_PROJECT_ID_KEY);
  const project = list.find((item) => item.id === storedId) ?? list[0];
  const chapters = await api.chapters.list(project.id);
  let chapter = chapters[0] ?? null;
  if (!chapter) {
    chapter = await api.chapters.create(project.id, { title: "第1章" });
  }
  return { projects: list, projectId: project.id, chapterId: chapter.id };
}

// 模块级 in-flight promise：保证迁移/初始化写操作单飞。
// StrictMode 双挂载或快速进出页面时复用同一次执行，避免并发重复创建
// 「自由制作」项目；执行结束后清空，后续挂载仍按原语义重新读取。
let freeProjectBootstrapInFlight: Promise<FreeProjectBootstrap> | null = null;

export function runFreeProjectBootstrap(): Promise<FreeProjectBootstrap> {
  if (!freeProjectBootstrapInFlight) {
    freeProjectBootstrapInFlight = bootstrapFreeProjects().finally(() => {
      freeProjectBootstrapInFlight = null;
    });
  }
  return freeProjectBootstrapInFlight;
}
