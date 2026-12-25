import { ApiError } from "../../api/client";
import { parseJson } from "../../lib/utils";
import type { ContentRecord, ScreenplayContent, VisualBible } from "../../types/api";

export type NullableResult<T> = { data: T | null; missing: boolean };

export async function nullable<T>(
  promise: Promise<T>,
): Promise<NullableResult<T>> {
  try {
    return { data: await promise, missing: false };
  } catch (error) {
    // 后端规则：章节不存在 → 404「章节不存在」；内容缺失 → 返回空记录（200），不抛 404。
    // 因此 404 只能解释为章节缺失，不吞为普通空态。
    if (error instanceof ApiError && error.status === 404) {
      return { data: null, missing: true };
    }
    throw error;
  }
}

export function recordContent<T>(record?: ContentRecord<T> | null, fallback?: T): T {
  if (!record) return fallback as T;
  return parseJson(record.content ?? record.content_json, fallback as T);
}

export function isChapterMissing(
  ...results: Array<NullableResult<unknown> | undefined>
): boolean {
  return results.some((result) => result?.missing === true);
}

export const emptyScreenplay: ScreenplayContent = {
  title: "",
  logline: "",
  scenes: [],
};

export type WritingTab = "analysis" | "screenplay";

export function recordVersion(record?: ContentRecord<unknown> | null) {
  if (!record) return "missing";
  return [
    record.project_id,
    record.chapter_id || "",
    record.revision,
    record.updated_at,
    record.status,
  ].join(":");
}

export function screenplayContent(
  record?: ContentRecord<ScreenplayContent> | null,
): ScreenplayContent {
  const next = recordContent(record, emptyScreenplay);
  return {
    ...emptyScreenplay,
    ...next,
    scenes: Array.isArray(next?.scenes) ? next.scenes : [],
  };
}

// 对白行按首个冒号切分说话人：仅当冒号前文本短（≤12 字符）且不含句末标点
// （。！？，;）时才视为 speaker，否则整句作台词、speaker 为空。
const SPEAKER_TERMINAL_PUNCTUATION = /[。！？，;]/;

export function parseDialogueLine(line: string): {
  speaker: string;
  text: string;
} {
  const colonIndex = line.search(/[：:]/);
  if (colonIndex > 0) {
    const candidate = line.slice(0, colonIndex).trim();
    const text = line.slice(colonIndex + 1).trim();
    if (
      candidate &&
      candidate.length <= 12 &&
      !SPEAKER_TERMINAL_PUNCTUATION.test(candidate)
    ) {
      return { speaker: candidate, text };
    }
  }
  return { speaker: "", text: line.trim() };
}

// —— 视觉圣经 VisualBible 编辑辅助函数 ——

// 三态布尔与 boolean | null | undefined 互转：未设置 / 禁用 / 启用。
export function toTriState(value: boolean | null | undefined): string {
  if (value === null || value === undefined) return "";
  return value ? "true" : "false";
}

export function fromTriState(value: string): boolean | undefined {
  if (value === "") return undefined;
  return value === "true";
}

/** 删除对象中值为 undefined 的键，仅保留已设置字段。 */
export function omitUnset<T extends Record<string, unknown>>(source: T): Partial<T> {
  const result: Partial<T> = {};
  (Object.keys(source) as Array<keyof T>).forEach((key) => {
    if (source[key] !== undefined) result[key] = source[key];
  });
  return result;
}

/** 将编辑草稿压缩为仅含已设置字段的结构体；全空时返回 null（等价自动推导）。 */
export function compactVisualBible(
  draft: VisualBible | null,
): VisualBible | null {
  if (!draft) return null;
  const pickString = (value: string | null | undefined) =>
    value === null || value === undefined || value === "" ? undefined : value;
  const pickBool = (value: boolean | null | undefined) =>
    value === null || value === undefined ? undefined : value;
  const pickNumber = (value: number | null | undefined) =>
    value === null || value === undefined || Number.isNaN(value)
      ? undefined
      : value;

  const line = omitUnset({
    type: pickString(draft.line?.type),
    thickness: pickString(draft.line?.thickness),
    continuity: pickString(draft.line?.continuity),
  });
  const coloring = omitUnset({
    method: pickString(draft.coloring?.method),
    saturation: pickString(draft.coloring?.saturation),
    color_count: pickString(draft.coloring?.color_count),
  });
  const shading = omitUnset({
    method: pickString(draft.shading?.method),
    gradient: pickString(draft.shading?.gradient),
    realistic_shading: pickBool(draft.shading?.realistic_shading),
  });
  const material = omitUnset({
    method: pickString(draft.material?.method),
    pbr: pickBool(draft.material?.pbr),
    photographic_reflection: pickBool(draft.material?.photographic_reflection),
  });
  const lighting = omitUnset({
    realism: pickString(draft.lighting?.realism),
    volumetric: pickBool(draft.lighting?.volumetric),
    cinematic_glow: pickBool(draft.lighting?.cinematic_glow),
  });
  const depthOfField = omitUnset({
    enabled: pickBool(draft.depth_of_field?.enabled),
  });
  const realism = omitUnset({
    character: pickNumber(draft.realism?.character),
    environment: pickNumber(draft.realism?.environment),
  });

  const bible: VisualBible = {};
  if (Object.keys(line).length) bible.line = line;
  if (Object.keys(coloring).length) bible.coloring = coloring;
  if (Object.keys(shading).length) bible.shading = shading;
  if (Object.keys(material).length) bible.material = material;
  if (Object.keys(lighting).length) bible.lighting = lighting;
  if (Object.keys(depthOfField).length) bible.depth_of_field = depthOfField;
  if (Object.keys(realism).length) bible.realism = realism;
  if (draft.texture !== undefined && draft.texture !== null && draft.texture !== "") {
    bible.texture = draft.texture;
  }
  const forbiddenStyles = (draft.forbidden_styles || []).filter(Boolean);
  if (forbiddenStyles.length) bible.forbidden_styles = forbiddenStyles;
  return Object.keys(bible).length ? bible : null;
}
