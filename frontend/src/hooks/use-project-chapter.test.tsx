import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { api } from "../api/client";
import { ChapterProvider, useChapter } from "./use-chapter";
import { ProjectProvider, useProject } from "./use-project";

describe("ProjectProvider 与 ChapterProvider 状态韧性", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  test("test_project_provider_preserves_stored_selection_when_list_fails", async () => {
    localStorage.setItem("ai-comic-platform:selected-project", "proj-saved");
    vi.spyOn(api.projects, "list").mockRejectedValue(new Error("网络异常"));

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <ProjectProvider>{children}</ProjectProvider>
      </QueryClientProvider>
    );

    const { result } = renderHook(() => useProject(), { wrapper });

    await waitFor(() => expect(result.current.error).toBeTruthy());
    expect(result.current.activeProjectId).toBe("proj-saved");
    expect(localStorage.getItem("ai-comic-platform:selected-project")).toBe(
      "proj-saved",
    );
  });

  test("test_chapter_provider_preserves_stored_selection_when_list_fails", async () => {
    localStorage.setItem("ai-comic-platform:selected-project", "proj-1");
    localStorage.setItem(
      "ai-comic-platform:selected-chapter",
      JSON.stringify({ "proj-1": "chap-saved" }),
    );
    vi.spyOn(api.projects, "list").mockResolvedValue([
      {
        id: "proj-1",
        name: "项目1",
        storage_path: "",
        source_text: "",
        source_signature: "",
        source_revision: 1,
        style_prompt: "",
        aspect_ratio: "16:9",
        image_size: "1024",
        video_size: "720p",
        default_duration_sec: 6,
        is_free_create: false,
        created_at: "",
        updated_at: "",
      },
    ]);
    vi.spyOn(api.chapters, "list").mockRejectedValue(new Error("章节服务波动"));

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <ProjectProvider>
          <ChapterProvider>{children}</ChapterProvider>
        </ProjectProvider>
      </QueryClientProvider>
    );

    const { result } = renderHook(() => useChapter(), { wrapper });

    await waitFor(() => expect(result.current.error).toBeTruthy());
    expect(result.current.activeChapterId).toBe("chap-saved");
    expect(
      JSON.parse(
        localStorage.getItem("ai-comic-platform:selected-chapter") || "{}",
      ),
    ).toEqual({ "proj-1": "chap-saved" });
  });
});
