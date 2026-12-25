import { useCallback, useEffect, useState } from "react";

/**
 * 仅在元素首次进入视口（含 200px 提前量）后转为 true，用于懒加载卡片内的媒体版本列表，
 * 避免长列表首屏同时并发几十个请求；测试环境无 IntersectionObserver 时默认立即可见。
 * 使用 callback ref 确保条件渲染晚挂载的节点也能被立即观察。
 */
export function useInViewOnce<T extends HTMLElement = HTMLDivElement>(
  rootMargin = "200px",
) {
  const [element, setElement] = useState<T | null>(null);
  const [inView, setInView] = useState(
    () => typeof IntersectionObserver === "undefined",
  );
  const ref = useCallback((node: T | null) => {
    setElement(node);
  }, []);

  useEffect(() => {
    if (inView) return;
    if (typeof IntersectionObserver === "undefined") {
      setInView(true);
      return;
    }
    if (!element) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setInView(true);
          observer.disconnect();
        }
      },
      { rootMargin },
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, [element, inView, rootMargin]);

  return { ref, inView };
}
