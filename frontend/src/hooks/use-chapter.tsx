import { useQuery } from "@tanstack/react-query";
import {
  createContext,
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

/** 按项目分别记住上次选中的章节，切项目时不会串到别的书。 */
function readStored(projectId: string) {
  if (!projectId) return "";
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    const map = raw ? (JSON.parse(raw) as Record<string, string>) : {};
    return map[projectId] || "";
  } catch {
    return "";
  }
}

function writeStored(projectId: string, chapterId: string) {
  if (!projectId) return;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    const map = raw ? (JSON.parse(raw) as Record<string, string>) : {};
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
  const [activeChapterId, setActiveChapterId] = useState("");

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

  // 切项目时恢复该项目上次选中的章节
  useEffect(() => {
    setActiveChapterId(readStored(activeProjectId));
  }, [activeProjectId]);

  // 章节列表变化后校正选中项：仅在当前项目的数据已就绪且归属一致时校正/回落，
  // 避免加载中或旧项目数据残留时将新项目的章节错位重置为旧项目的首章并污染 localStorage。
  useEffect(() => {
    if (!activeProjectId) {
      if (activeChapterId) setActiveChapterId("");
      return;
    }
    // 数据正在加载或正在重新请求（isFetching 且可能残留上个项目数据）时挂起校正
    if (chaptersQuery.isLoading || chaptersQuery.isPending) return;

    // 确保当前章节数据确实归属于当前选中的项目（避免切项目瞬间的竞态残留）
    if (chapters.length > 0 && chapters[0].project_id !== activeProjectId) {
      return;
    }

    if (!chapters.length) {
      if (activeChapterId) setActiveChapterId("");
      return;
    }
    if (!chapters.some((item) => item.id === activeChapterId)) {
      setActiveChapterId(chapters[0].id);
    }
  }, [activeChapterId, activeProjectId, chapters, chaptersQuery.isLoading, chaptersQuery.isPending]);

  useEffect(() => {
    if (!activeProjectId) return;
    // 只有当当前活跃章节确实属于当前项目，或者为空串时，才写回 localStorage
    if (
      !activeChapterId ||
      chapters.some((item) => item.id === activeChapterId && item.project_id === activeProjectId)
    ) {
      writeStored(activeProjectId, activeChapterId);
    }
  }, [activeProjectId, activeChapterId, chapters]);

  const value = useMemo<ChapterContextValue>(
    () => ({
      chapters,
      activeChapter:
        chapters.find((item) => item.id === activeChapterId) || null,
      activeChapterId,
      selectChapter: setActiveChapterId,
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
