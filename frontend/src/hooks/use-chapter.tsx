import { useQuery } from "@tanstack/react-query";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { api, queryKeys } from "../api/client";
import type { Chapter } from "../types/api";
import { useProject } from "./use-project";

const STORAGE_KEY = "ai-comic-platform:selected-chapter";

interface ChapterContextValue {
  chapters: Chapter[];
  activeChapter: Chapter | null;
  activeChapterId: string;
  selectChapter: (id: string) => void;
  isLoading: boolean;
  error: unknown;
  refetch: () => void;
}

const ChapterContext = createContext<ChapterContextValue | null>(null);

function readStoredMap(): Record<string, string> {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as Record<string, string>;
    }
  } catch {
    // 忽略损坏的本地存储
  }
  return {};
}

/** 按项目分别记住上次选中的章节，切项目时不会串到别的书。 */
function readStored(projectId: string) {
  if (!projectId) return "";
  const map = readStoredMap();
  const value = map[projectId];
  return typeof value === "string" ? value : "";
}

function writeStored(projectId: string, chapterId: string) {
  if (!projectId) return;
  try {
    const map = readStoredMap();
    if (chapterId) {
      map[projectId] = chapterId;
    } else {
      delete map[projectId];
    }
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(map));
  } catch {
    // localStorage 不可用时忽略：章节选择退化为仅当前会话有效
  }
}

export function ChapterProvider({ children }: { children: ReactNode }) {
  const { activeProjectId } = useProject();
  // 把章节选中态与所属 projectId 绑定，切换项目首帧立即从新项目缓存读取，
  // 杜绝旧项目 chapterId 残留并在缓存命中时把新项目误重置为第一章。
  const [selection, setSelection] = useState<{
    projectId: string;
    chapterId: string;
  }>(() => ({
    projectId: activeProjectId,
    chapterId: readStored(activeProjectId),
  }));

  const activeChapterId = !activeProjectId
    ? ""
    : selection.projectId === activeProjectId
      ? selection.chapterId
      : readStored(activeProjectId);

  const selectChapter = useCallback(
    (id: string) => {
      setSelection({ projectId: activeProjectId, chapterId: id });
    },
    [activeProjectId],
  );

  const chaptersQuery = useQuery({
    queryKey: queryKeys.chapters(activeProjectId),
    queryFn: () => api.chapters.list(activeProjectId),
    enabled: Boolean(activeProjectId),
  });
  const chapters = useMemo(
    () => chaptersQuery.data || [],
    [chaptersQuery.data],
  );
  const refetchChapters = chaptersQuery.refetch;

  // 切项目后把 selection 对齐到新项目存储值，保持后续依赖稳定
  useEffect(() => {
    setSelection((prev) =>
      prev.projectId === activeProjectId
        ? prev
        : { projectId: activeProjectId, chapterId: readStored(activeProjectId) },
    );
  }, [activeProjectId]);

  // 章节列表变化后校正选中项：仅在当前项目的数据已就绪且归属一致时校正/回落，
  // 避免加载中或旧项目数据残留时将新项目的章节错位重置为旧项目的首章并污染 localStorage。
  useEffect(() => {
    if (!activeProjectId) {
      return;
    }
    if (chaptersQuery.isLoading || chaptersQuery.isPending || chaptersQuery.isError) {
      return;
    }
    if (chapters.length > 0 && chapters[0].project_id !== activeProjectId) {
      return;
    }
    if (!chapters.length) {
      if (activeChapterId) {
        setSelection({ projectId: activeProjectId, chapterId: "" });
      }
      return;
    }
    if (!chapters.some((item) => item.id === activeChapterId)) {
      setSelection({ projectId: activeProjectId, chapterId: chapters[0].id });
    }
  }, [
    activeChapterId,
    activeProjectId,
    chapters,
    chaptersQuery.isError,
    chaptersQuery.isLoading,
    chaptersQuery.isPending,
  ]);

  useEffect(() => {
    if (!activeProjectId) return;
    if (
      chaptersQuery.isLoading ||
      chaptersQuery.isPending ||
      chaptersQuery.isError
    ) {
      return;
    }
    if (chapters.length > 0 && chapters[0].project_id !== activeProjectId) {
      return;
    }
    if (
      (!activeChapterId && chapters.length === 0) ||
      chapters.some(
        (item) =>
          item.id === activeChapterId && item.project_id === activeProjectId,
      )
    ) {
      writeStored(activeProjectId, activeChapterId);
    }
  }, [
    activeProjectId,
    activeChapterId,
    chapters,
    chaptersQuery.isError,
    chaptersQuery.isLoading,
    chaptersQuery.isPending,
  ]);

  const value = useMemo<ChapterContextValue>(
    () => ({
      chapters,
      activeChapter:
        chapters.find((item) => item.id === activeChapterId) || null,
      activeChapterId,
      selectChapter,
      isLoading: chaptersQuery.isLoading,
      error: chaptersQuery.error,
      refetch: () => {
        void refetchChapters();
      },
    }),
    [
      activeChapterId,
      chapters,
      chaptersQuery.error,
      chaptersQuery.isLoading,
      refetchChapters,
      selectChapter,
    ],
  );

  return (
    <ChapterContext.Provider value={value}>{children}</ChapterContext.Provider>
  );
}

export function useChapter() {
  const value = useContext(ChapterContext);
  if (!value) throw new Error("useChapter 必须在 ChapterProvider 内使用");
  return value;
}
