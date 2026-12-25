import { parseJson } from "../../lib/utils";
import type {
  DialogueLine,
  DirectorPlan,
  Shot,
  ShotExpression,
  ShotPosition,
  ShotTransitionFromPrev,
} from "../../types/api";

export const transitionLabels: Record<ShotTransitionFromPrev, string> = {
  continuous: "连续承接",
  elliptical: "省略承接",
  same_scene_cut: "同场切镜",
  scene_change: "场景切换",
};

export function blankShot(chapterId: string): Partial<Shot> {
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

export function idList(value: string[] | string | undefined) {
  return parseJson<string[]>(value, []);
}

export function jsonList<T extends Record<string, unknown>>(
  value: T[] | string | undefined,
) {
  return parseJson<T[]>(value, []);
}

export function firstText(item: Record<string, unknown>, keys: string[]) {
  for (const key of keys) {
    const value = String(item[key] ?? "").trim();
    if (value) return value;
  }
  return "";
}

export function formatDialogue(item: DialogueLine) {
  const speaker = firstText(item, ["speaker", "character", "name"]);
  const text = firstText(item, ["text", "content", "line"]);
  if (!text) return "";
  return speaker ? `${speaker}：${text}` : text;
}

export function formatPosition(item: ShotPosition) {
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

export function formatExpression(item: ShotExpression) {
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

export function hasDirectorPlan(plan?: DirectorPlan | null): plan is DirectorPlan {
  if (!plan || typeof plan !== "object") return false;
  return Boolean(
    plan.shotPurpose?.trim() ||
      plan.composition?.trim() ||
      plan.cameraMotivation?.trim() ||
      plan.performance?.trim() ||
      plan.environmentMotion?.trim() ||
      plan.visualTone?.length ||
      plan.timeline?.length ||
      plan.dialogueBindings?.length ||
      plan.audienceFocus?.first?.trim() ||
      plan.audienceFocus?.second?.trim() ||
      plan.audienceFocus?.third?.trim(),
  );
}

export const compositionLabels: Record<string, string> = {
  centered: "人物居中",
  "left-weighted": "画面重心偏左",
  "right-weighted": "画面重心偏右",
  "environment-dominant": "环境占主导",
  "negative-space": "留白 / 负空间",
  "foreground-obstructed": "前景遮挡",
  "layered-depth": "前中后景递进",
};

export function directorPlanSummary(plan: DirectorPlan): string[] {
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
