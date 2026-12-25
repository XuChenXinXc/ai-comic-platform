import type { Dispatch, SetStateAction } from "react";

import { JsonEditor } from "../../components/json-editor";
import {
  Button,
  Input,
  Label,
  Modal,
  Select,
  Textarea,
} from "../../components/ui";
import { parseJson } from "../../lib/utils";
import type {
  Asset,
  ReferenceBinding,
  Shot,
  ShotTransitionFromPrev,
} from "../../types/api";
import { idList } from "./helpers";

export interface ShotEditModalProps {
  editing: Shot | "new" | null;
  onClose: () => void;
  form: Partial<Shot>;
  setForm: Dispatch<SetStateAction<Partial<Shot>>>;
  assets: Asset[];
  jsonValid: boolean;
  setJsonSectionValidity: (section: string, valid: boolean) => void;
  saving: boolean;
  onSave: () => void;
}

/** 同步素材选择与 reference_bindings_json，避免更换场景/角色/物品时提交陈旧绑定。 */
function syncAssetBindings(
  rawBindings: Partial<Shot>["reference_bindings_json"],
  role: "scene_layout" | "character_identity" | "prop_identity",
  nextIds: string[],
  assets: Asset[],
): ReferenceBinding[] {
  const existing = parseJson<ReferenceBinding[]>(rawBindings, []);
  const nextSet = new Set(nextIds);
  const kept = existing.filter(
    (binding) =>
      binding.role !== role ||
      (Boolean(binding.asset_id) && nextSet.has(binding.asset_id!)),
  );
  const existingForRole = new Set(
    kept
      .filter((binding) => binding.role === role && binding.asset_id)
      .map((binding) => binding.asset_id!),
  );
  for (const id of nextIds) {
    if (existingForRole.has(id)) continue;
    const asset = assets.find((item) => item.id === id);
    const currentImage = asset?.current_image;
    if (currentImage?.id && currentImage.status === "completed") {
      kept.push({
        role,
        asset_id: id,
        asset_image_id: currentImage.id,
      });
    }
  }
  return kept;
}

/** 分镜新增与编辑弹窗：保留受控字段绑定与 JSON 段校验语义。 */
export function ShotEditModal({
  editing,
  onClose,
  form,
  setForm,
  assets,
  jsonValid,
  setJsonSectionValidity,
  saving,
  onSave,
}: ShotEditModalProps) {
  return (
    <Modal
      open={Boolean(editing)}
      closable={!saving}
      onClose={() => {
        if (!saving) onClose();
      }}
      title={editing === "new" ? "新增分镜" : `编辑分镜 ${form.shot_no}`}
      description="一个镜头只写一个主要动作；明确人物站位、视线、方向、起止状态与下一镜衔接。"
      wide
      footer={
        <>
          <Button disabled={saving} onClick={onClose}>
            取消
          </Button>
          <Button
            variant="primary"
            busy={saving}
            disabled={
              !form.action?.trim() ||
              !form.duration_sec ||
              form.duration_sec < 5 ||
              form.duration_sec > 15 ||
              !jsonValid
            }
            onClick={onSave}
          >
            保存分镜
          </Button>
        </>
      }
    >
      <div className="space-y-6">
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          <div>
            <Label>分镜编号</Label>
            <Input
              type="number"
              min={1}
              disabled={editing !== "new"}
              value={form.shot_no || 1}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  shot_no: Number(event.target.value),
                }))
              }
            />
          </div>
          <div>
            <Label>场次编号</Label>
            <Input
              type="number"
              min={1}
              value={form.scene_no || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  scene_no: event.target.value
                    ? Number(event.target.value)
                    : null,
                }))
              }
            />
          </div>
          <div>
            <Label>场景素材</Label>
            <Select
              value={form.scene_asset_id || ""}
              onChange={(event) => {
                const nextId = event.target.value || null;
                setForm((current) => ({
                  ...current,
                  scene_asset_id: nextId,
                  reference_bindings_json: syncAssetBindings(
                    current.reference_bindings_json,
                    "scene_layout",
                    nextId ? [nextId] : [],
                    assets,
                  ),
                }));
              }}
            >
              <option value="">未绑定</option>
              {assets
                .filter((asset) => asset.asset_type === "scene")
                .map((asset) => (
                  <option key={asset.id} value={asset.id}>
                    {asset.name}
                  </option>
                ))}
            </Select>
          </div>
        </div>

        <div className="grid gap-5 lg:grid-cols-2">
          <div>
            <Label>出场角色</Label>
            <div className="grid max-h-40 gap-2 overflow-y-auto rounded-xl border border-line bg-paper p-3 sm:grid-cols-2">
              {assets
                .filter((asset) => asset.asset_type === "character")
                .map((asset) => {
                  const ids = idList(form.character_ids_json);
                  return (
                    <label
                      key={asset.id}
                      className="flex items-center gap-2 text-sm"
                    >
                      <input
                        type="checkbox"
                        className="accent-vermilion"
                        checked={ids.includes(asset.id)}
                        onChange={(event) =>
                          setForm((current) => {
                            const currentIds = idList(
                              current.character_ids_json,
                            );
                            const nextIds = event.target.checked
                              ? [...currentIds, asset.id]
                              : currentIds.filter((id) => id !== asset.id);
                            return {
                              ...current,
                              character_ids_json: nextIds,
                              reference_bindings_json: syncAssetBindings(
                                current.reference_bindings_json,
                                "character_identity",
                                nextIds,
                                assets,
                              ),
                            };
                          })
                        }
                      />
                      {asset.name}
                    </label>
                  );
                })}
              {!assets.some((asset) => asset.asset_type === "character") ? (
                <p className="text-xs text-muted">素材库中还没有角色。</p>
              ) : null}
            </div>
          </div>
          <div>
            <Label>使用物品</Label>
            <div className="grid max-h-40 gap-2 overflow-y-auto rounded-xl border border-line bg-paper p-3 sm:grid-cols-2">
              {assets
                .filter((asset) => asset.asset_type === "prop")
                .map((asset) => {
                  const ids = idList(form.prop_ids_json);
                  return (
                    <label
                      key={asset.id}
                      className="flex items-center gap-2 text-sm"
                    >
                      <input
                        type="checkbox"
                        className="accent-vermilion"
                        checked={ids.includes(asset.id)}
                        onChange={(event) =>
                          setForm((current) => {
                            const currentIds = idList(current.prop_ids_json);
                            const nextIds = event.target.checked
                              ? [...currentIds, asset.id]
                              : currentIds.filter((id) => id !== asset.id);
                            return {
                              ...current,
                              prop_ids_json: nextIds,
                              reference_bindings_json: syncAssetBindings(
                                current.reference_bindings_json,
                                "prop_identity",
                                nextIds,
                                assets,
                              ),
                            };
                          })
                        }
                      />
                      {asset.name}
                    </label>
                  );
                })}
              {!assets.some((asset) => asset.asset_type === "prop") ? (
                <p className="text-xs text-muted">素材库中还没有剧情物品。</p>
              ) : null}
            </div>
          </div>
        </div>

        <div className="grid gap-4 lg:grid-cols-2">
          <div>
            <Label>开场状态</Label>
            <Textarea
              rows={3}
              value={form.start_state || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  start_state: event.target.value,
                }))
              }
            />
          </div>
          <div>
            <Label>结束状态</Label>
            <Textarea
              rows={3}
              value={form.end_state || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  end_state: event.target.value,
                }))
              }
            />
          </div>
          <div className="lg:col-span-2">
            <Label>主要动作</Label>
            <Textarea
              rows={4}
              value={form.action || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  action: event.target.value,
                }))
              }
            />
          </div>
          <div className="lg:col-span-2">
            <Label>关键帧画面描述</Label>
            <Textarea
              rows={4}
              value={form.frame_description || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  frame_description: event.target.value,
                }))
              }
            />
          </div>
        </div>

        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <Label>景别</Label>
            <Input
              value={form.shot_type || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  shot_type: event.target.value,
                }))
              }
            />
          </div>
          <div>
            <Label>镜头角度</Label>
            <Input
              value={form.camera_angle || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  camera_angle: event.target.value,
                }))
              }
            />
          </div>
          <div>
            <Label>运镜</Label>
            <Input
              value={form.camera_move || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  camera_move: event.target.value,
                }))
              }
            />
          </div>
          <div>
            <Label>时长（秒）</Label>
            <Input
              type="number"
              min={5}
              max={15}
              step={1}
              value={form.duration_sec || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  duration_sec: Number(event.target.value),
                }))
              }
            />
          </div>
        </div>

        <div className="grid gap-4 sm:grid-cols-2">
          <div>
            <Label>与上一镜衔接</Label>
            <Select
              value={form.transition_from_prev || "scene_change"}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  transition_from_prev: event.target
                    .value as ShotTransitionFromPrev,
                }))
              }
            >
              <option value="continuous">连续承接（使用上一镜末帧）</option>
              <option value="elliptical">省略承接</option>
              <option value="same_scene_cut">同场切镜</option>
              <option value="scene_change">场景切换</option>
            </Select>
            <p className="mt-2 text-xs leading-5 text-muted">
              选“连续承接”时，前端列表会与上一镜紧贴，视频生成会引用上一镜最后一帧。
            </p>
          </div>
        </div>

        <div className="grid gap-4 lg:grid-cols-2">
          <JsonEditor
            label="人物站位"
            value={parseJson(form.positions_json, [])}
            onChange={(value) =>
              setForm((current) => ({
                ...current,
                positions_json: value as Array<Record<string, unknown>>,
              }))
            }
            onValidityChange={(valid) =>
              setJsonSectionValidity("positions", valid)
            }
            rows={8}
          />
          <JsonEditor
            label="人物表情"
            value={parseJson(form.expressions_json, [])}
            onChange={(value) =>
              setForm((current) => ({
                ...current,
                expressions_json: value as Array<Record<string, unknown>>,
              }))
            }
            onValidityChange={(valid) =>
              setJsonSectionValidity("expressions", valid)
            }
            rows={8}
          />
          <JsonEditor
            label="对白"
            value={parseJson(form.dialogue_json, [])}
            onChange={(value) =>
              setForm((current) => ({
                ...current,
                dialogue_json: value as Array<Record<string, unknown>>,
              }))
            }
            onValidityChange={(valid) =>
              setJsonSectionValidity("dialogue", valid)
            }
            rows={8}
          />
          <div>
            <Label>旁白</Label>
            <Textarea
              rows={10}
              value={form.narration || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  narration: event.target.value,
                }))
              }
            />
          </div>
        </div>

        <div className="grid gap-4 lg:grid-cols-2">
          <div>
            <Label>下一镜连续性钩子</Label>
            <Textarea
              rows={3}
              value={form.next_hook || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  next_hook: event.target.value,
                }))
              }
            />
          </div>
          <div>
            <Label>来源位置</Label>
            <Textarea
              rows={3}
              value={form.source_ref || ""}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  source_ref: event.target.value,
                }))
              }
            />
          </div>
        </div>

        <div className="grid gap-4">
          <div>
            <Label>负向提示词 / 禁止事项</Label>
            <Textarea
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
        </div>

        <JsonEditor
          label="明确参考图绑定"
          value={parseJson(form.reference_bindings_json, [])}
          onChange={(value) =>
            setForm((current) => ({
              ...current,
              reference_bindings_json: value as ReferenceBinding[],
            }))
          }
          onValidityChange={(valid) =>
            setJsonSectionValidity("references", valid)
          }
          rows={9}
        />
      </div>
    </Modal>
  );
}
