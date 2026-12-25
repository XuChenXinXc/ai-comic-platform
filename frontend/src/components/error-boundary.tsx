import { Component } from "react";
import type { ErrorInfo, ReactNode } from "react";
import { Button } from "./ui";

interface Props {
  children: ReactNode;
  fallback?: (error: Error, resetError: () => void) => ReactNode;
  /** 是否为局部/卡片级组件错误边界。为 true 时渲染紧凑型局部提示，不撑满全屏。 */
  compact?: boolean;
  /** 模块或组件名称，便于用户和日志识别。 */
  moduleName?: string;
}

interface State {
  hasError: boolean;
  error: Error | null;
}

export class ErrorBoundary extends Component<Props, State> {
  constructor(props: Props) {
    super(props);
    this.state = { hasError: false, error: null };
  }

  static getDerivedStateFromError(error: unknown): State {
    const normalized =
      error instanceof Error
        ? error
        : new Error(typeof error === "string" && error ? error : "发生了未知渲染错误");
    return { hasError: true, error: normalized };
  }

  componentDidCatch(error: Error, errorInfo: ErrorInfo) {
    console.error("ErrorBoundary caught an error:", error, errorInfo);
  }

  resetError = () => {
    this.setState({ hasError: false, error: null });
  };

  render() {
    if (this.state.hasError && this.state.error) {
      if (this.props.fallback) {
        return this.props.fallback(this.state.error, this.resetError);
      }

      if (this.props.compact) {
        return (
          <div className="rounded-card border border-red-500/20 bg-red-500/5 p-4 text-center dark:border-red-500/30">
            <div className="flex items-center justify-center gap-2 text-sm font-medium text-red-600 dark:text-red-400">
              <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z" />
              </svg>
              <span>{this.props.moduleName || "组件"}加载异常</span>
            </div>
            <p className="mt-1 text-xs text-muted break-words line-clamp-2">
              {this.state.error.message}
            </p>
            <div className="mt-3 flex justify-center gap-2">
              <Button size="sm" variant="secondary" onClick={this.resetError}>
                重试加载
              </Button>
            </div>
          </div>
        );
      }

      return (
        <div className="flex min-h-screen items-center justify-center bg-canvas px-4">
          <div className="w-full max-w-md rounded-card border border-black/[0.07] bg-paper p-6 shadow-apple dark:border-white/[0.09] dark:bg-[#11141B] dark:shadow-appleDark">
            <div className="mb-4 flex items-center gap-3">
              <div className="flex h-12 w-12 items-center justify-center rounded-full bg-red-500/10">
                <svg
                  className="h-6 w-6 text-red-500"
                  fill="none"
                  stroke="currentColor"
                  viewBox="0 0 24 24"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z"
                  />
                </svg>
              </div>
              <div>
                <h1 className="text-lg font-semibold text-ink">页面出错了</h1>
                <p className="text-sm text-muted">应用遇到了一个意外错误</p>
              </div>
            </div>

            <div className="mb-4 rounded-xl bg-black/[0.03] p-3 dark:bg-white/5">
              <p className="text-sm font-mono text-muted break-words">
                {this.state.error.message}
              </p>
            </div>

            <div className="flex gap-2">
              <Button onClick={this.resetError} className="flex-1">
                重试
              </Button>
              <Button
                variant="secondary"
                onClick={() => window.location.reload()}
                className="flex-1"
              >
                刷新页面
              </Button>
            </div>

            {import.meta.env.DEV && this.state.error.stack && (
              <details className="mt-4">
                <summary className="cursor-pointer text-sm text-muted hover:text-ink">
                  查看详细错误信息
                </summary>
                <pre className="mt-2 overflow-auto rounded-xl bg-black p-3 text-xs text-white/85">
                  {this.state.error.stack}
                </pre>
              </details>
            )}
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}
