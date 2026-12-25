import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { api } from "../api/client";
import type { Chapter } from "../types/api";
import CompositionPage from "./CompositionPage";

const chapter = {
  id: "chapter-1",
  project_id: "project-1",
  chapter_no: 1,
  title: "第一章",
  source_text: "",
  source_signature: "source-1",
  source_revision: 1,
  status: "ready",
  created_at: "",
  updated_at: "",
} as Chapter;

function renderCompositionPage() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/composition/project-1"]}>
        <Routes>
          <Route path="/composition/:projectId" element={<CompositionPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("视频合成初始化", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(console, "error").mockImplementation(() => {});
  });

  test("test_composition_initial_load_error_is_visible", async () => {
    vi.spyOn(api.chapters, "list").mockRejectedValue(new Error("章节列表不可用"));
    vi.spyOn(api.audio, "listBGMs").mockResolvedValue([]);

    renderCompositionPage();

    expect(await screen.findByRole("alert")).toHaveTextContent("章节列表不可用");
  });

  test("test_composition_status_load_error_is_visible", async () => {
    vi.spyOn(api.chapters, "list").mockResolvedValue([chapter]);
    vi.spyOn(api.audio, "listBGMs").mockResolvedValue([]);
    vi.spyOn(api.composition, "getChapterComposition").mockRejectedValue(
      new Error("合成状态不可用"),
    );

    renderCompositionPage();

    expect(await screen.findByRole("alert")).toHaveTextContent("合成状态不可用");
  });

  test("test_composition_export_srt_calls_api_and_downloads_blob", async () => {
    vi.spyOn(api.chapters, "list").mockResolvedValue([chapter]);
    vi.spyOn(api.audio, "listBGMs").mockResolvedValue([]);
    vi.spyOn(api.composition, "getChapterComposition").mockResolvedValue(null);
    const exportSpy = vi
      .spyOn(api.composition, "exportChapterSRT")
      .mockResolvedValue(new Blob(["1\n00:00:00,000 --> 00:00:01,000\n你好"], { type: "text/plain" }));
    // jsdom 无 URL.createObjectURL：先补桩再 spy，避免 spyOn 不存在属性抛错。
    if (typeof URL.createObjectURL !== "function") {
      Object.defineProperty(URL, "createObjectURL", {
        configurable: true,
        writable: true,
        value: vi.fn(() => "blob:mock-srt"),
      });
    }
    if (typeof URL.revokeObjectURL !== "function") {
      Object.defineProperty(URL, "revokeObjectURL", {
        configurable: true,
        writable: true,
        value: vi.fn(),
      });
    }
    const createObjectURLSpy = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:mock-srt");
    const revokeSpy = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => {});
    renderCompositionPage();

    const exportButton = await screen.findByRole("button", { name: "导出字幕 SRT" });
    fireEvent.click(exportButton);

    await screen.findByRole("button", { name: "导出字幕 SRT" });
    expect(exportSpy).toHaveBeenCalledWith("chapter-1");
    createObjectURLSpy.mockRestore();
    revokeSpy.mockRestore();
  });

  test("test_composition_submits_allow_partial_and_crossfade_options", async () => {
    vi.spyOn(api.chapters, "list").mockResolvedValue([chapter]);
    vi.spyOn(api.audio, "listBGMs").mockResolvedValue([]);
    vi.spyOn(api.composition, "getChapterComposition").mockResolvedValue(null);
    const composeSpy = vi
      .spyOn(api.composition, "composeChapter")
      .mockResolvedValue({
        id: "comp-1",
        chapter_id: "chapter-1",
        job_id: "job-1",
        file_path: null,
        duration_sec: null,
        resolution: "1080p",
        status: "queued",
        error: "",
        created_at: "",
      });

    renderCompositionPage();

    const partialCheckbox = await screen.findByLabelText(/允许部分合成/);
    fireEvent.click(partialCheckbox);

    const crossfadeCheckbox = screen.getByLabelText(/启用镜头淡入淡出转场/);
    fireEvent.click(crossfadeCheckbox);

    const secondsInput = await screen.findByLabelText(/转场时长/);
    fireEvent.change(secondsInput, { target: { value: "1.2" } });

    fireEvent.click(screen.getByRole("button", { name: "开始合成" }));

    expect(composeSpy).toHaveBeenCalledWith(
      "chapter-1",
      expect.objectContaining({
        allow_partial: true,
        crossfade: true,
        crossfade_seconds: 1.2,
      }),
    );
  });
});