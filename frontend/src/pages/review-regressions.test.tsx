import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Outlet, Route, Routes } from "react-router";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { api, resolveMediaUrl } from "../api/client";
import { AnimatedAccordion } from "../components/libraries/animate-ui/animated-accordion";
import { AnimatedDialog } from "../components/libraries/animate-ui/animated-dialog";
import { SlidingNumber } from "../components/libraries/motion-primitives/sliding-number";
import { ShotMediaCard } from "../components/shot-media-card";
import {
  useGlobalBorderBeam,
  type AppShellOutletContext,
} from "../hooks/use-shell-context";
import { useTheme } from "../hooks/use-theme";
import { parseJson } from "../lib/utils";
import type { Shot } from "../types/api";

describe("全项目审查关键回归测试", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  test("test_resolve_media_url_encodes_special_path_segments", () => {
    expect(resolveMediaUrl("proj-1/角色/100%#主图.png")).toBe(
      "/media/proj-1/%E8%A7%92%E8%89%B2/100%25%23%E4%B8%BB%E5%9B%BE.png",
    );
  });

  test("test_parse_json_validates_structure_against_fallback", () => {
    expect(parseJson<string[]>('{"a": 1}', [])).toEqual([]);
    expect(parseJson<Record<string, unknown>>("[1, 2]", {})).toEqual({});
    expect(parseJson<string[]>('["ok"]', [])).toEqual(["ok"]);
  });

  test("test_shot_media_card_does_not_fallback_to_stale_keyframe_after_empty_query", async () => {
    vi.spyOn(api.shots.keyframes, "list").mockResolvedValue([]);
    vi.spyOn(api.shots.videos, "list").mockResolvedValue([]);

    const shot: Shot = {
      id: "shot-stale-1",
      project_id: "proj-1",
      chapter_id: "chap-1",
      shot_no: 1,
      shot_order: 1,
      source_type: "screenplay",
      source_ref: "scene:1",
      source_signature: "sig",
      scene_asset_id: "scene-1",
      scene_name: "庭院",
      character_ids_json: "[]",
      prop_ids_json: "[]",
      positions_json: "[]",
      start_state: "起",
      action: "走动",
      expressions_json: "[]",
      dialogue_json: "[]",
      narration: "",
      shot_type: "中景",
      camera_angle: "平视",
      camera_move: "固定",
      duration_sec: 6,
      end_state: "止",
      next_hook: "",
      transition_from_prev: "scene_change",
      frame_description: "庭院首帧",
      image_prompt: "庭院首帧",
      compiled_image_prompt: "庭院首帧",
      video_prompt: "主角走动",
      compiled_video_prompt: "主角走动",
      negative_prompt: "",
      reference_bindings_json: JSON.stringify([
        {
          role: "scene_layout",
          asset_id: "scene-1",
          asset_image_id: "img-1",
        },
      ]),
      status: "ready",
      own_signature: "own",
      revision: 1,
      current_keyframe: {
        id: "kf-stale",
        version_no: 1,
        prompt_snapshot: "",
        negative_prompt_snapshot: "",
        model: "mock",
        status: "completed",
        is_current: true,
        input_signature: "sig",
        source: "generated",
        created_at: "2026-01-01T00:00:00Z",
      },
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    };

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <ShotMediaCard
            shot={shot}
            kind="video"
            assetMap={new Map()}
            selected={false}
            onToggle={() => undefined}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(
        screen.getByText(/缺少已完成的当前关键帧，视频生成暂不可用/),
      ).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "生成新版本" })).toBeDisabled();
  });

  test("test_theme_toggle_syncs_dark_class_and_data_theme_attribute", async () => {
    const user = userEvent.setup();
    function ThemeProbe() {
      const { dark, toggle } = useTheme();
      return (
        <button type="button" onClick={toggle}>
          {dark ? "dark" : "light"}
        </button>
      );
    }

    render(<ThemeProbe />);
    const button = screen.getByRole("button");
    const initial = button.textContent;
    await user.click(button);

    const expectedDark = initial !== "dark";
    expect(document.documentElement.classList.contains("dark")).toBe(expectedDark);
    expect(document.documentElement.dataset.theme).toBe(
      expectedDark ? "dark" : "light",
    );

    // 还原初始主题，避免影响后续测试
    await user.click(button);
  });

  test("test_animated_accordion_expands_and_collapses_accessible_content", async () => {
    const user = userEvent.setup();
    render(
      <AnimatedAccordion
        items={[
          {
            value: "flow",
            title: "制作流程说明",
            content: "七步本地持久化生产链",
          },
        ]}
      />,
    );

    const trigger = screen.getByRole("button", { name: "制作流程说明" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    await user.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("七步本地持久化生产链")).toBeVisible();
  });

  test("test_sliding_number_exposes_accessible_value_in_jsdom", () => {
    render(<SlidingNumber value={42} />);
    expect(screen.getByText("42")).toBeInTheDocument();
  });

  test("test_global_border_beam_context_suppresses_duplicate_page_beam", () => {
    function BeamProbe() {
      const hasGlobal = useGlobalBorderBeam();
      return <span>{hasGlobal ? "suppressed" : "page-active"}</span>;
    }

    function ShellWrapper({ active }: { active: boolean }) {
      return (
        <Outlet
          context={{ hasGlobalBorderBeam: active } satisfies AppShellOutletContext}
        />
      );
    }

    const { unmount } = render(
      <MemoryRouter initialEntries={["/writing"]}>
        <Routes>
          <Route element={<ShellWrapper active={true} />}>
            <Route path="/writing" element={<BeamProbe />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByText("suppressed")).toBeInTheDocument();
    unmount();

    // 独立挂载（无 AppShell Outlet）时默认返回 false，不阻断单页流光
    render(
      <MemoryRouter initialEntries={["/writing"]}>
        <BeamProbe />
      </MemoryRouter>,
    );
    expect(screen.getByText("page-active")).toBeInTheDocument();
  });

  test("test_animated_dialog_opens_and_closes_accessible_content", async () => {
    const user = userEvent.setup();
    render(
      <AnimatedDialog
        triggerLabel="安全与验收说明"
        title="本地接口密钥与内网保护"
        description="所有密钥仅在本机加密保存。"
      >
        <p>本地 Mock 可直接验收</p>
      </AnimatedDialog>,
    );

    await user.click(screen.getByRole("button", { name: "安全与验收说明" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText("本地接口密钥与内网保护")).toBeVisible();
    expect(screen.getByText("本地 Mock 可直接验收")).toBeVisible();

    await user.click(screen.getByRole("button", { name: "关闭窗口" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });
});
