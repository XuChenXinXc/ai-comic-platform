# 素材设定图提示词模板（templates/）

本目录存放角色、场景、物品三类设定图的**最终提示词正文模板**，由
`app/services/prompt_template_renderer.py` 在编译最终提示词时读取渲染。

## 模板语法（极简）

- `{slot}`：占位符，渲染时替换为 context 中同名槽位的值；模板引用了未提供的槽位会报错。
- `[[if:slot]]…[[/if:slot]]`：条件块，slot 为空（空串或假值）时整块删除，支持跨行与段落内嵌。
- 段落之间以空行分隔，输出以两个换行符连接。

## 模板与渲染入口

| 模板文件 | 素材类型 | 渲染入口 |
|---|---|---|
| `character_sheet.md` | character 角色设定图 | `render_asset_body(asset_type="character", …)` |
| `scene_sheet.md` | scene 场景设定图（无人空镜） | `render_asset_body(asset_type="scene", …)` |
| `prop_sheet.md` | prop 物品设定图 | `render_asset_body(asset_type="prop", …)` |

`compile_asset_prompt` 默认走模板渲染（`use_template=True`）；内置函数
（`_character_setting_sheet` / `_scene_setting_sheet` / `_prop_setting_sheet`）保留为
`use_template=False` 的回退路径，测试 `tests/test_prompt_template_renderer.py` 用逐字一致断言
锁定两条路径输出相同。

## 槽位来源

槽位值由渲染器的 `*_context` 函数基于素材档案（`profile_json`）及项目视觉画风配置动态计算：

- 列表字段（如 `immutable_features`、`furnishings`）先顿号拼接；
- 信息区采用结构化分段槽位（如 `{identity_section}`、`{core_setting_lines}`、`{info_card_lines}`），缺失字段自然省略而非强行填入无意义占位语；
- 场景槽位经过人物标记过滤（`_scene_environment_text`），档案里混入的人物姓名、动作、站位不会进入设定图；
- 渲染质感与材质纪律（如 `{character_render_line}`、`{scene_render_line}`、`{prop_render_line}`、`{prop_material_discipline}`）随项目画风与视觉圣经动态适配，不再写死单一画法（如硬编码「二维笔触与色块」）。

### 角色模板槽位

- 结构与档案：`name`、`title_suffix`、`identity_section`、`appearance_section`、`costume_section`、`info_card_lines`、`detail`
- 版面与一致性：`expression_line`、`expression_guard_line`、`costume_guard_prefix`、`color_fact_line`、`anchors`、`composition`、`character_render_line`、`negative_prompt`

### 场景模板槽位

- 空间与档案（均经人物标记过滤）：`name`、`core_setting_lines`、`spatial_relation_lines`、`material_section_lines`、`color_fact_text`、`environment_detail`、`info_card_lines`
- 视角与一致性：`main_view`、`standard_view_1`、`standard_view_2`、`detail_zone_line`、`lighting_facts`、`anchors`、`composition`、`scene_render_line`、`negative_prompt`

### 物品模板槽位

- 结构与材质：`name`、`title_suffix`、`core_setting_lines`、`structure_line`、`material_line`、`prop_material_discipline`、`detail`、`info_card_lines`
- 视角与一致性：`prop_main_material_rule`、`detail_zone_line`、`scale_line`、`anchors`、`composition`、`prop_render_line`、`negative_prompt`

## 默认约束（最高档，整项目统一）

三份模板的版式结构、适配底色（默认纯白，水墨/古风宣纸米白）、三视图/多角度、无人空镜、资料卡等约束由模板文件统一控制，整项目生效，无逐素材开关。

### 视觉语义边界（Phase 2：资产模块只记事实，不写画法）

- 角色模板只输出身份事实（外貌/服装/固有色），不写布光、氛围、造型气质或妆容画法；
  灯光段只陈述光源方向与时间事实，光影表达方式完全由项目统一画风决定。
- 场景模板只输出空间事实 + 受控变量（固有色、时间 `time_of_day`、天气 `weather`、
  光源方向 `light_direction`），不写主光效果、辅光、氛围、色彩气质等自由艺术指导。
- 道具模板含「材质降维」段：金属/玻璃/塑料/屏幕只记录是否透明、是否发光、
  光滑或哑光、颜色、磨损等事实；明确不使用真实 PBR 反射、镜面高光、透明折射、
  逼真材质贴图，材质表达由项目统一画风决定。
- 三类默认负向（`resolve_asset_negative_prompt`）默认追加「写实PBR、镜面反射、
  透明折射、逼真材质贴图、3D建模渲染」；项目画风启用 PBR（半写实3D国漫、三维CG等，
  `VisualStyleSpec.material.pbr` 为 True）时自动剔除这组写实渲染排除词，
  避免负向与正向主画风互相否定。
- `asset_extract.md` / `asset_prompt.md` 已加硬约束：身份/空间/结构事实字段禁止写入
  绘画方式、线条、上色、光影、写实度或材质渲染词汇（如写实金属反射、玻璃通透折射、
  每根发丝、精致、电影感）——这些由项目统一画风唯一决定。

## 分镜图（关键帧）与视频规范

分镜图沿用 `compile_keyframe_prompt` 的内置实现（`shot_image_prompt.md` 为生成规范），
分镜视频沿用 `compile_video_prompt` 与 `shot_video_prompt.md` / `shot_video_optimize.md`：
两者均不再写死固定画法（如硬编码笔触风格）或套话式固定运镜模板，而是结合项目视觉画风、
`VisualBible`、人物/道具一致性与导演计划（`director_plan`）动态生成镜头画面与运动提示词。
调整模板或渲染规则后请运行：

```bash
pytest tests/test_prompt_template_renderer.py tests/test_prompt_templates.py -q
```
