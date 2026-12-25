import { useOutletContext } from "react-router";

export interface AppShellOutletContext {
  /** 顶栏下方全局 TaskLoadingBar 是否已激活唯一的 BorderBeam 流光边框。 */
  hasGlobalBorderBeam: boolean;
}

/**
 * 读取 AppShell 下发的全局 BorderBeam 状态。
 * 当页面在单元测试中独立挂载（无 AppShell Outlet）时安全回退为 false。
 */
export function useGlobalBorderBeam(): boolean {
  const ctx = useOutletContext<AppShellOutletContext | null>();
  return Boolean(ctx?.hasGlobalBorderBeam);
}
