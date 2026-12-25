import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router";
import { toast } from "sonner";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { api } from "../api/client";
import type { Asset, Shot } from "../types/api";
import { KeyframesPage } from "./KeyframesPage";
import { ShotsPage } from "./ShotsPage";
import { VideosPage } from "./VideosPage";

vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));
vi.mock("../hooks/use-project", () => ({
  useProject: () => ({
    activeProject: {
      id: "chapter-1",
      name: "统一分镜项目",
      source_signature: "source-1",
      default_duration_sec: 6,
    },
    activeProjectId: "chapter-1",
  }),
}));
vi.mock("../components/project-required", () => ({
  ProjectRequired: ({ children }: { children: ReactNode }) => children,
}));
vi.mock("../hooks/use-chapter", () => ({
  useChapter: () => ({
    chapters: [
      { id: "chapter-1", project_id: "chapter-1", chapter_no: 1, title: "第一章" },
    ],
    activeChapter: {
      id: "chapter-1",
      project_id: "chapter-1",
      chapter_no: 1,
      title: "第一章",
      source_signature: "source-1",
    },
    activeChapterId: "chapter-1",
    selectChapter: vi.fn(),
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));
vi.mock("../components/chapter-required", () => ({
  ChapterRequired: ({ children }: { children: ReactNode }) => children,
}));
vi.mock("../components/chapter-selector", () => ({
  ChapterSelector: () => null,
}));
vi.mock("../components/shot-media-card", () => ({
  ShotMediaCard: ({
    shot,
    kind,
  }: {
    shot: Shot;
    kind: "keyframe" | "video";
  }) => (
    <div
      aria-label={`分镜 ${shot.shot_no} ${
        kind === "keyframe" ? "关键帧区块" : "视频区块"
      }`}
    />
  ),
}));

const shot: Shot = {
  id: "shot-1",
  project_id: "chapter-1",
      chapter_id: "test-chapter",
  shot_no: 1,
  shot_order: 1,
  source_type: "novel",
  source_ref: "novel",
  source_signature: "source-1",
  character_ids_json: [],
  prop_ids_json: [],
  positions_json: [],
  start_state: "主角站在门外。",
  expressions_json: [],
  dialogue_json: [],
  action: "主角推开房门。",
  narration: "",
  frame_description: "主角站在旧屋门口。",
  image_prompt: "主角站在旧屋门口，动作发生前的稳定起始状态。",
  compiled_image_prompt: "【当前分镜素材参考图】\n首帧关键构图：主角站在旧屋门口。",
  video_prompt: "0-2秒：主角推开房门。",
  compiled_video_prompt: "【执行】\n0-2秒：主角推开房门。\n【镜头与声音】",
  negative_prompt: "身份漂移，服装变化，文字，水印",
  duration_sec: 6,
  shot_type: "中景",
  camera_angle: "平视",
  camera_move: "固定",
  end_state: "主角进入屋内。",
  next_hook: "",
  transition_from_prev: "scene_change",
  reference_bindings_json: [],
  status: "ready",
  own_signature: "shot-signature-1",
  revision: 1,
  created_at: "2026-07-29T00:00:00Z",
  updated_at: "2026-07-29T00:00:00Z",
};

function assetWithImage(
  id: string,
  name: string,
  assetType: Asset["asset_type"],
  imageId: string,
): Asset {
  return {
    id,
    project_id: "chapter-1",
    asset_type: assetType,
    name,
    profile_json: {},
    prompt: `${name}提示词`,
    compiled_prompt: `${name}最终提示词`,
    negative_prompt: "",
    consistency_json: [],
    composition: "",
    importance: "core",
    status: "ready",
    source_signature: "source-1",
    own_signature: `${id}-signature`,
    revision: 1,
    current_image: {
      id: imageId,
      asset_id: id,
      version_no: 1,
      file_url: `/media/${imageId}.png`,
      prompt_snapshot: `${name}参考图`,
      negative_prompt_snapshot: "",
      model: "image-model",
      status: "completed",
      is_current: true,
      input_signature: `${imageId}-signature`,
      source: "generated",
      created_at: "2026-07-29T00:00:00Z",
    },
    created_at: "2026-07-29T00:00:00Z",
    updated_at: "2026-07-29T00:00:00Z",
  };
}

function renderShotsPage() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return render(
    <MemoryRouter initialEntries={["/shots"]}>
      <QueryClientProvider client={queryClient}>
        <ShotsPage />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(api.shots, "list").mockResolvedValue([shot]);
  vi.spyOn(api.assets, "list").mockResolvedValue([]);
  vi.spyOn(api.shots, "extract").mockResolvedValue({
    id: "job-extract",
  } as never);
});

describe("分镜视频统一页面", () => {
  test("test_shot_page_contains_keyframe_and_video_generation", async () => {
    renderShotsPage();

    expect(
      await screen.findByRole("heading", { name: "分镜视频" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "生成全部关键帧" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "生成全部视频" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /优化.*视频提示词/ }),
    ).toBeInTheDocument();
    expect(screen.queryByText("最终视频执行提示词")).not.toBeInTheDocument();
    expect(
      await screen.findByLabelText("分镜 1 关键帧区块"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("分镜 1 视频区块")).toBeInTheDocument();
  });

  test("test_shot_director_plan_section_shows_summary_and_issues", async () => {
    vi.mocked(api.shots.list).mockResolvedValue([
      {
        ...shot,
        director_plan: {
          shotPurpose: "强调孤独",
          audienceFocus: { first: "主角背影" },
          composition: "negative-space",
          cameraMotivation: "固定观察",
          performance: "缓慢转身",
          microPerformance: [
            { trigger: "门开", action: "肩头轻偏", source: "环境刺激" },
          ],
          environmentMotion: "门缓缓滑开",
          visualTone: ["低饱和自然光"],
          timeline: [
            { start: 0, end: 3, action: "站立" },
            { start: 3, end: 6, action: "转身" },
          ],
          dialogueBindings: [
            {
              speaker: "主角",
              text: "走吧",
              startTime: 0.5,
              endTime: 2,
              requiresLipSync: true,
              voiceSource: "character",
            },
          ],
        },
        consistency_issues: [
          {
            code: "continuity_mismatch",
            severity: "warning",
            message: "起始状态与上一镜结束状态缺少承接证据",
            details: {},
          },
        ],
      },
    ]);
    renderShotsPage();

    await screen.findByRole("heading", { name: "分镜视频" });
    expect(
      await screen.findByRole("button", { name: "重新生成导演设计" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/叙事意图：强调孤独/)).toBeInTheDocument();
    expect(screen.getByText(/构图：留白 \/ 负空间/)).toBeInTheDocument();
    expect(
      screen.getByText(/唯一时间轴：0-3秒 站立；3-6秒 转身/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/对白绑定：0.5-2秒 主角：“走吧”/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/起始状态与上一镜结束状态缺少承接证据/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "重新生成导演设计" }),
    ).toBeInTheDocument();
  });

  test("test_shot_director_plan_generate_calls_api", async () => {
    const user = userEvent.setup();
    const spy = vi
      .spyOn(api.shots, "generateDirectorPlan")
      .mockResolvedValue({} as never);
    renderShotsPage();

    await screen.findByRole("heading", { name: "分镜视频" });
    await user.click(
      await screen.findByRole("button", { name: "生成导演设计" }),
    );

    await waitFor(() => expect(spy).toHaveBeenCalledWith("shot-1"));
  });

  test("test_shot_page_regenerate_prompts_uses_chapter_batch", async () => {
    const user = userEvent.setup();
    const batchSpy = vi
      .spyOn(api.shots, "batchPrompts")
      .mockResolvedValue({ batch_id: "batch-1", jobs: [] } as never);
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    renderShotsPage();

    await screen.findByRole("heading", { name: "分镜视频" });
    await user.click(
      screen.getByRole("button", { name: /优化.*视频提示词/ }),
    );

    expect(confirmSpy).toHaveBeenCalled();
    expect(batchSpy).toHaveBeenCalledWith("chapter-1", {
      ids: undefined,
      prompt_types: ["video"],
    });
  });

  test("test_shot_extraction_has_single_screenplay_source_without_selector", async () => {
    const user = userEvent.setup();
    // 已有分镜时重新提取需先经确认
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    renderShotsPage();

    await screen.findByRole("heading", { name: "分镜视频" });
    expect(screen.queryByText("分镜来源")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "从小说提取" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "从当前剧本提取" }),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /提取/ }));

    await waitFor(() => {
      expect(api.shots.extract).toHaveBeenCalledWith("chapter-1", {
        scope: "all",
      });
    });
    confirmSpy.mockRestore();
  });

  test("test_shot_reextract_all_requires_confirmation_when_shots_exist", async () => {
    const user = userEvent.setup();
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderShotsPage();

    // 等待 shots 加载完成，按钮变为「重新提取全部」
    const reextractButton = await screen.findByRole("button", {
      name: "重新提取全部",
    });

    // 取消确认时不执行覆盖性提取
    await user.click(reextractButton);
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(api.shots.extract).not.toHaveBeenCalled();

    // 确认后才执行提取
    confirmSpy.mockReturnValue(true);
    await user.click(reextractButton);
    await waitFor(() => {
      expect(api.shots.extract).toHaveBeenCalledWith("chapter-1", {
        scope: "all",
      });
    });
    confirmSpy.mockRestore();
  });

  test("test_shot_continuity_check_marks_session_and_confirms_rerun", async () => {
    const user = userEvent.setup();
    vi.mocked(toast.success).mockClear();
    const checkSpy = vi
      .spyOn(api.shots, "checkContinuity")
      .mockResolvedValue({} as never);
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    renderShotsPage();

    await screen.findByRole("heading", { name: "分镜视频" });
    // 本会话首次审校不弹确认
    await user.click(screen.getByRole("button", { name: "剧情连贯审校" }));
    // 等待 onSuccess 完成后再操作，确保会话级标记已写入
    await waitFor(() => expect(toast.success).toHaveBeenCalled());
    expect(checkSpy).toHaveBeenCalledTimes(1);
    expect(confirmSpy).not.toHaveBeenCalled();

    // 同会话再次审校需确认会覆盖修正内容
    await user.click(screen.getByRole("button", { name: "剧情连贯审校" }));
    await waitFor(() => expect(checkSpy).toHaveBeenCalledTimes(2));
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    confirmSpy.mockRestore();
  });

  test("test_shot_continuity_check_state_resets_after_remount_without_localstorage", async () => {
    const user = userEvent.setup();
    vi.mocked(toast.success).mockClear();
    const checkSpy = vi
      .spyOn(api.shots, "checkContinuity")
      .mockResolvedValue({} as never);
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { unmount } = renderShotsPage();

    await screen.findByRole("heading", { name: "分镜视频" });
    await user.click(screen.getByRole("button", { name: "剧情连贯审校" }));
    await waitFor(() => expect(toast.success).toHaveBeenCalled());
    unmount();

    // 重新挂载（模拟刷新）后视为未审校，且不再写 localStorage
    renderShotsPage();
    await screen.findByRole("heading", { name: "分镜视频" });
    await user.click(screen.getByRole("button", { name: "剧情连贯审校" }));
    expect(checkSpy).toHaveBeenCalledTimes(2);
    expect(confirmSpy).not.toHaveBeenCalled();
    expect(
      localStorage.getItem("continuity-check-run-chapter-1"),
    ).toBeNull();
    confirmSpy.mockRestore();
  });

  test("test_shot_card_displays_dialogue_aliases_with_full_text", async () => {
    vi.mocked(api.shots.list).mockResolvedValue([
      {
        ...shot,
        dialogue_json: [
          { speaker: "小明", line: "门外有人。" },
          { character: "小红", content: "别出声。" },
          { name: "店主", text: "别碰那个盒子。" },
        ],
      },
    ]);

    renderShotsPage();

    const label = await screen.findByText("对白 / 旁白");
    const dialogue = label.nextElementSibling;
    expect(dialogue).toHaveTextContent("小明：门外有人。");
    expect(dialogue).toHaveTextContent("小红：别出声。");
    expect(dialogue).toHaveTextContent("店主：别碰那个盒子。");
  });

  test("test_shot_card_displays_positions_gaze_and_expressions", async () => {
    vi.mocked(api.shots.list).mockResolvedValue([
      {
        ...shot,
        positions_json: [
          {
            character: "小明",
            position: "画面左侧",
            facing: "面向右侧",
            gaze: "看向小红",
          },
        ],
        expressions_json: [
          { character: "小明", expression: "紧张警觉" },
          { name: "小红", emotion: "压低声音" },
        ],
      },
    ]);

    renderShotsPage();

    await screen.findByText("主角推开房门。");
    expect(document.body).toHaveTextContent("画面左侧");
    expect(document.body).toHaveTextContent("面向右侧");
    expect(document.body).toHaveTextContent("看向小红");
    expect(document.body).toHaveTextContent("紧张警觉");
    expect(document.body).toHaveTextContent("压低声音");
  });

  test("test_shot_edit_modal_hides_legacy_prompt_fields", async () => {
    const user = userEvent.setup();
    renderShotsPage();

    await user.click(await screen.findByRole("button", { name: "编辑" }));

    expect(screen.getByText("负向提示词 / 禁止事项")).toBeInTheDocument();
    expect(screen.queryByText("关键帧图片提示词")).not.toBeInTheDocument();
    expect(screen.queryByText("视频执行提示词")).not.toBeInTheDocument();
  });

  test("test_shot_card_with_bound_assets_displays_only_bound_images", async () => {
    vi.mocked(api.assets.list).mockResolvedValue([
      assetWithImage("scene-1", "青石巷", "scene", "scene-image-1"),
      assetWithImage("character-1", "林舟", "character", "character-image-1"),
      assetWithImage("prop-1", "银色怀表", "prop", "prop-image-1"),
      assetWithImage("character-2", "未出场角色", "character", "character-image-2"),
    ]);
    vi.mocked(api.shots.list).mockResolvedValue([
      {
        ...shot,
        scene_asset_id: "scene-1",
        character_ids_json: ["character-1"],
        prop_ids_json: ["prop-1"],
        reference_bindings_json: [
          {
            role: "scene_layout",
            asset_id: "scene-1",
            asset_image_id: "scene-image-1",
          },
          {
            role: "character_identity",
            asset_id: "character-1",
            asset_image_id: "character-image-1",
          },
          {
            role: "prop_identity",
            asset_id: "prop-1",
            asset_image_id: "prop-image-1",
          },
        ],
      },
    ]);

    renderShotsPage();

    const boundAssets = await screen.findByRole("region", {
      name: "分镜 1 已绑定素材",
    });
    expect(
      within(boundAssets).getByRole("button", { name: "放大青石巷场景参考图" }),
    ).toBeInTheDocument();
    expect(
      within(boundAssets).getByRole("button", { name: "放大林舟角色参考图" }),
    ).toBeInTheDocument();
    expect(
      within(boundAssets).getByRole("button", { name: "放大银色怀表物品参考图" }),
    ).toBeInTheDocument();
    expect(within(boundAssets).queryByText("未出场角色")).not.toBeInTheDocument();
  });

  test("test_shot_card_without_reference_images_displays_semantic_asset_bindings", async () => {
    vi.mocked(api.assets.list).mockResolvedValue([
      assetWithImage("scene-1", "青石巷", "scene", "scene-image-1"),
      assetWithImage("character-1", "林舟", "character", "character-image-1"),
      assetWithImage("prop-1", "银色怀表", "prop", "prop-image-1"),
      assetWithImage("character-2", "未出场角色", "character", "character-image-2"),
    ]);
    vi.mocked(api.shots.list).mockResolvedValue([
      {
        ...shot,
        scene_asset_id: "scene-1",
        character_ids_json: ["character-1"],
        prop_ids_json: ["prop-1"],
        reference_bindings_json: [
          {
            role: "character_identity",
            asset_id: "character-2",
            asset_image_id: "character-image-2",
          },
        ],
      },
    ]);

    renderShotsPage();

    const assetTags = await screen.findByRole("group", {
      name: "分镜 1 素材标签",
    });
    const sceneTag = within(assetTags).getByText("场景 · 青石巷");
    const characterTag = within(assetTags).getByText("角色 · 林舟");
    const propTag = within(assetTags).getByText("物品 · 银色怀表");
    expect(sceneTag.className).toBe(characterTag.className);
    expect(propTag.className).toBe(characterTag.className);

    const boundAssets = screen.getByRole("region", {
      name: "分镜 1 已绑定素材",
    });
    expect(within(boundAssets).getByText("青石巷")).toBeInTheDocument();
    expect(within(boundAssets).getByText("林舟")).toBeInTheDocument();
    expect(within(boundAssets).getByText("银色怀表")).toBeInTheDocument();
    expect(within(boundAssets).getAllByText("尚无绑定图")).toHaveLength(3);
    expect(within(boundAssets).queryByRole("button")).not.toBeInTheDocument();
    expect(within(boundAssets).queryByText("未出场角色")).not.toBeInTheDocument();
  });

  test("test_shot_card_with_mismatched_bound_image_does_not_display_current_image", async () => {
    vi.mocked(api.assets.list).mockResolvedValue([
      assetWithImage("scene-1", "青石巷", "scene", "scene-image-current"),
    ]);
    vi.mocked(api.shots.list).mockResolvedValue([
      {
        ...shot,
        scene_asset_id: "scene-1",
        reference_bindings_json: [
          {
            role: "scene_layout",
            asset_id: "scene-1",
            asset_image_id: "scene-image-bound",
          },
        ],
      },
    ]);

    renderShotsPage();

    const boundAssets = await screen.findByRole("region", {
      name: "分镜 1 已绑定素材",
    });
    expect(within(boundAssets).getByText("绑定图不可用")).toBeInTheDocument();
    expect(
      within(boundAssets).queryByRole("button", {
        name: "放大青石巷场景参考图",
      }),
    ).not.toBeInTheDocument();
  });

  test.each([
    ["/keyframes", <KeyframesPage />],
    ["/videos", <VideosPage />],
  ])("test_legacy_route_%s_redirects_to_shots", async (path, page) => {
    render(
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/keyframes" element={page} />
          <Route path="/videos" element={page} />
          <Route path="/shots" element={<h1>统一分镜视频</h1>} />
        </Routes>
      </MemoryRouter>,
    );

    expect(
      await screen.findByRole("heading", { name: "统一分镜视频" }),
    ).toBeInTheDocument();
  });

  test("test_shot_quality_fix_tracks_job_polling_and_reports_failures", async () => {
    const user = userEvent.setup();
    const reportSpy = vi.spyOn(api.shots, "qualityReport").mockResolvedValue({
      total: 2,
      items: [
        {
          shot_id: "shot-1",
          chapter_no: 1,
          shot_no: 1,
          duration_sec: 15,
          warnings: ["旁白共 63 字，必须拆分为至少 2 个分镜。"],
        },
        {
          shot_id: "shot-2",
          chapter_no: 1,
          shot_no: 2,
          duration_sec: 6,
          warnings: ["包含不可拆分动作"],
        },
      ],
    });
    const fixSpy = vi.spyOn(api.shots, "fixQuality").mockResolvedValue({
      id: "job-fix-1",
      project_id: "chapter-1",
      job_type: "fix_shot_quality",
      target_type: "project",
      target_id: "chapter-1",
      provider_kind: "text",
      status: "queued",
      progress_current: 0,
      progress_total: 2,
      message: "准备中",
      result_json: "{}",
      error: "",
      retry_count: 0,
      created_at: "2026-07-29T00:00:00Z",
      updated_at: "2026-07-29T00:00:00Z",
    });
    let resolveJob!: (value: Awaited<ReturnType<typeof api.jobs.get>>) => void;
    const jobPromise = new Promise<Awaited<ReturnType<typeof api.jobs.get>>>(
      (resolve) => {
        resolveJob = resolve;
      },
    );
    const getJobSpy = vi.spyOn(api.jobs, "get").mockReturnValue(jobPromise);

    renderShotsPage();

    expect(
      await screen.findByText("2 个分镜存在质量问题"),
    ).toBeInTheDocument();
    const fixBtn = screen.getByRole("button", { name: "一键修复" });
    await user.click(fixBtn);

    expect(fixSpy).toHaveBeenCalledWith("chapter-1", {});
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "修复中…" })).toBeDisabled();
    });
    expect(getJobSpy).toHaveBeenCalledWith("job-fix-1");

    resolveJob({
      id: "job-fix-1",
      project_id: "chapter-1",
      job_type: "fix_shot_quality",
      target_type: "project",
      target_id: "chapter-1",
      provider_kind: "text",
      status: "completed",
      progress_current: 2,
      progress_total: 2,
      message: "完成",
      result_json: JSON.stringify({
        fixed: 1,
        skipped: 1,
        failures: [
          {
            shot_id: "shot-2",
            shot_no: 2,
            error: "包含不可拆分动作",
          },
        ],
      }),
      error: "",
      retry_count: 0,
      created_at: "2026-07-29T00:00:00Z",
      updated_at: "2026-07-29T00:00:00Z",
    });

    await waitFor(() => {
      expect(toast.warning).toHaveBeenCalledWith(
        "修复完成：已自动修复 1 个，仍有 1 个需手动处理",
        { description: "镜 2：包含不可拆分动作" },
      );
    });
    expect(screen.getByRole("button", { name: "一键修复" })).not.toBeDisabled();
    expect(reportSpy.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(vi.mocked(api.shots.list).mock.calls.length).toBeGreaterThanOrEqual(
      2,
    );
  });

  test("test_shot_quality_fix_reports_success_when_all_cleared", async () => {
    const user = userEvent.setup();
    vi.spyOn(api.shots, "qualityReport").mockResolvedValue({
      total: 1,
      items: [
        {
          shot_id: "shot-1",
          chapter_no: 1,
          shot_no: 1,
          duration_sec: 15,
          warnings: ["旁白超长"],
        },
      ],
    });
    vi.spyOn(api.shots, "fixQuality").mockResolvedValue({
      id: "job-fix-2",
      project_id: "chapter-1",
      job_type: "fix_shot_quality",
      target_type: "project",
      target_id: "chapter-1",
      provider_kind: "text",
      status: "queued",
      progress_current: 0,
      progress_total: 1,
      message: "准备中",
      result_json: "{}",
      error: "",
      retry_count: 0,
      created_at: "2026-07-29T00:00:00Z",
      updated_at: "2026-07-29T00:00:00Z",
    });
    vi.spyOn(api.jobs, "get").mockResolvedValue({
      id: "job-fix-2",
      project_id: "chapter-1",
      job_type: "fix_shot_quality",
      target_type: "project",
      target_id: "chapter-1",
      provider_kind: "text",
      status: "completed",
      progress_current: 1,
      progress_total: 1,
      message: "完成",
      result_json: JSON.stringify({
        fixed: 1,
        skipped: 0,
        failures: [],
      }),
      error: "",
      retry_count: 0,
      created_at: "2026-07-29T00:00:00Z",
      updated_at: "2026-07-29T00:00:00Z",
    });

    renderShotsPage();

    expect(
      await screen.findByText("1 个分镜存在质量问题"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "一键修复" }));

    await waitFor(() => {
      expect(toast.success).toHaveBeenCalledWith(
        "已成功修复 1 个分镜的质量问题",
      );
    });
  });
});
