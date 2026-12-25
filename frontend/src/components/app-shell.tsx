import {
  BookOpenText,
  Boxes,
  Film,
  FolderCog,
  Menu,
  Mic,
  Moon,
  PenLine,
  Plus,
  Settings2,
  Sparkles,
  Sun,
  Video,
  X,
} from "lucide-react";
import { useEffect, useState } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router";
import { useChapter } from "../hooks/use-chapter";
import { isJobActive, useJobPolling } from "../hooks/use-job-polling";
import { useProject } from "../hooks/use-project";
import type { AppShellOutletContext } from "../hooks/use-shell-context";
import { useTheme } from "../hooks/use-theme";
import { cn, formatError } from "../lib/utils";
import { ErrorBoundary } from "./error-boundary";
import { SlidingNumber } from "./libraries/motion-primitives/sliding-number";
import { GlassButton, GlassLens } from "./liquid-glass";
import { TaskLoadingBar } from "./task-loading-bar";
import { Select } from "./ui";

interface ProductionStep {
  to: string;
  label: string;
  short: string;
  icon: React.ComponentType<{ className?: string }>;
  requiresChapter?: boolean;
  requiresProject?: boolean;
}

const productionSteps: ProductionStep[] = [
  { to: "/project", label: "项目小说", short: "项目", icon: BookOpenText },
  { to: "/writing", label: "剧本生成", short: "剧本", icon: Sparkles },
  { to: "/assets", label: "素材库", short: "素材库", icon: Boxes },
  { to: "/shots", label: "分镜视频", short: "分镜", icon: Film },
  { to: "/audio", label: "配音工作台", short: "配音", icon: Mic, requiresChapter: true },
  { to: "/composition", label: "视频合成", short: "合成", icon: Video, requiresProject: true },
  { to: "/custom-shots", label: "自由制作", short: "自由", icon: PenLine },
];

function resolveActiveStep(pathname: string): string | null {
  for (const step of productionSteps) {
    if (pathname === step.to || pathname.startsWith(`${step.to}/`)) {
      return step.to;
    }
  }
  if (pathname.startsWith("/asset-images")) return "/assets";
  if (pathname.startsWith("/keyframes") || pathname.startsWith("/videos")) {
    return "/shots";
  }
  return null;
}

export function AppShell() {
  const navigate = useNavigate();
  const location = useLocation();
  const { dark, toggle } = useTheme();
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  // 桌面/移动导航只渲染其中一套：媒体查询类在 jsdom 中不生效，
  // 若两套同时挂在 DOM 会导致无障碍树出现重复链接（测试与读屏都会出错）。
  const [isDesktop, setIsDesktop] = useState<boolean>(() => {
    if (typeof window === "undefined") return true;
    if (typeof window.matchMedia !== "function") return true;
    return window.matchMedia("(min-width: 1024px)").matches;
  });
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const query = window.matchMedia("(min-width: 1024px)");
    const onChange = (event: MediaQueryListEvent) => setIsDesktop(event.matches);
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, []);
  const {
    projects,
    activeProjectId,
    activeProject,
    selectProject,
    error,
  } = useProject();
  const { activeChapterId } = useChapter();
  const jobsQuery = useJobPolling(activeProjectId);
  const activeJobs = (jobsQuery.data || []).filter((job) =>
    isJobActive(job.status),
  ).length;
  const activeStep = resolveActiveStep(location.pathname);

  const handleSelectProject = (nextProjectId: string) => {
    selectProject(nextProjectId);
    if (!nextProjectId) return;
    if (location.pathname.startsWith("/composition/")) {
      navigate(`/composition/${nextProjectId}`);
    } else if (location.pathname.startsWith("/audio/")) {
      navigate("/writing");
    }
  };

  const stepTarget = (item: ProductionStep) => {
    let linkTo = item.to;
    let isDisabled = false;
    // 无项目时一并 disabled；requiresChapter 必须同时有项目和章节，避免落到裸 "/audio" 死链。
    if (item.requiresChapter) {
      if (activeProjectId && activeChapterId) {
        linkTo = `${item.to}/${activeProjectId}/${activeChapterId}`;
      } else {
        isDisabled = true;
      }
    }
    if (item.requiresProject) {
      if (activeProjectId) {
        linkTo = `${item.to}/${activeProjectId}`;
      } else {
        isDisabled = true;
      }
    }
    return { linkTo, isDisabled };
  };

  const renderStep = (item: ProductionStep, mobile: boolean) => {
    const { linkTo, isDisabled } = stepTarget(item);
    const Icon = item.icon;
    if (mobile) {
      return (
        <NavLink
          key={item.to}
          to={linkTo}
          aria-label={item.label}
          aria-disabled={isDisabled || undefined}
          tabIndex={isDisabled ? -1 : undefined}
          onClick={(event) => {
            if (isDisabled) {
              event.preventDefault();
              return;
            }
            setMobileMenuOpen(false);
          }}
          className={({ isActive }) =>
            cn(
              "inline-flex shrink-0 items-center gap-1.5 rounded-full px-3.5 py-2 text-xs font-semibold transition",
              isDisabled
                ? "cursor-not-allowed bg-black/[0.04] text-black/30 dark:bg-white/[0.06] dark:text-white/30"
                : isActive
                  ? "bg-vermilion text-white shadow-sm"
                  : "bg-black/[0.05] text-ink hover:bg-black/10 dark:bg-white/[0.08] dark:text-white dark:hover:bg-white/15",
            )
          }
        >
          <Icon className="h-3.5 w-3.5 shrink-0" />
          {item.label}
        </NavLink>
      );
    }

    const isSelected = activeStep === item.to;
    return (
      <NavLink
        key={item.to}
        to={linkTo}
        aria-label={item.label}
        aria-disabled={isDisabled || undefined}
        tabIndex={isDisabled ? -1 : undefined}
        onClick={(event) => {
          if (isDisabled) event.preventDefault();
        }}
        className={({ isActive }) =>
          cn(
            "relative inline-flex h-8 shrink-0 items-center gap-1.5 rounded-full px-2.5 text-[13px] font-semibold whitespace-nowrap transition-colors duration-200 select-none 2xl:px-3 [[data-glass-moving]_&]:transition-none",
            isSelected || isActive
              ? "text-ink dark:text-white [[data-glass-traveling]_&]:text-muted"
              : "text-muted hover:text-ink dark:hover:text-white",
            isDisabled && "pointer-events-none opacity-40",
          )
        }
      >
        {isSelected ? (
          <span
            aria-hidden="true"
            data-glass-highlight=""
            className="absolute inset-0 rounded-full bg-paper shadow-sm dark:bg-[#1E2534] [[data-glass-moving]_&]:opacity-0"
          />
        ) : null}
        <Icon className="relative z-20 h-3.5 w-3.5 shrink-0 opacity-80" />
        {/* 1024px~1535px 桌面使用短文案，确保 7 步主导航完整可见无裁切；aria-label 保持完整语义 */}
        <span className="relative z-20 2xl:hidden">{item.short}</span>
        <span className="relative z-20 hidden 2xl:inline">{item.label}</span>
      </NavLink>
    );
  };

  return (
    <div className="min-h-screen bg-canvas text-ink">
      <header className="glass sticky top-0 z-50">
        <div className="mx-auto flex h-[68px] max-w-[1440px] items-center gap-3 px-5 lg:gap-4 lg:px-8">
          <button
            type="button"
            className="mr-1 inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-full border border-black/10 bg-paper/80 text-ink lg:hidden dark:border-white/10 dark:bg-white/10 dark:text-white"
            aria-label="打开导航"
            onClick={() => setMobileMenuOpen((value) => !value)}
          >
            {mobileMenuOpen ? <X className="h-5 w-5" /> : <Menu className="h-5 w-5" />}
          </button>

          <NavLink
            to="/project"
            className="flex min-w-[92px] shrink-0 items-center gap-2.5"
            onClick={() => setMobileMenuOpen(false)}
          >
            <span
              aria-hidden="true"
              className="flex h-7 w-7 items-center justify-center rounded-xl bg-vermilion text-xs font-bold text-white shadow-sm"
            >
              漫
            </span>
            <span className="text-[19px] font-semibold tracking-[-0.035em] text-ink">
              漫制局
            </span>
          </NavLink>

          {isDesktop ? (
            <nav
              className="nav-scroll hidden min-w-0 flex-1 overflow-x-auto py-1 lg:flex"
              aria-label="生产步骤导航"
            >
              {/* 00 liquid-glass 底座：液态折射滑块承托 7 步主导航 */}
              <div
                data-glass-host=""
                className="relative isolate mx-auto inline-flex items-center gap-0.5 rounded-full border border-black/[0.06] bg-black/[0.045] p-1 dark:border-white/[0.08] dark:bg-white/[0.07]"
              >
                <GlassLens value={activeStep} orientation="horizontal" />
                {productionSteps.map((item) => renderStep(item, false))}
              </div>
            </nav>
          ) : null}

          <div className="ml-auto flex shrink-0 items-center gap-2">
            <div className="hidden items-center gap-2 md:flex">
              <Select
                aria-label="选择项目"
                value={activeProjectId}
                onChange={(event) => handleSelectProject(event.target.value)}
                className="h-9 max-w-[152px] rounded-full border-black/10 bg-paper/85 text-[13px] shadow-sm hover:border-vermilion/35 2xl:max-w-[188px] dark:border-white/12 dark:bg-white/[0.07] dark:text-white"
              >
                {!projects.length ? <option value="">尚无项目</option> : null}
                {projects.map((project) => (
                  <option key={project.id} value={project.id}>
                    {project.name}
                  </option>
                ))}
              </Select>
              <GlassButton
                size="sm"
                material="clear"
                pull={false}
                className="h-9 px-3.5 text-[13px] font-semibold"
                onClick={() => navigate("/project?create=1")}
              >
                <Plus className="h-3.5 w-3.5" />
                新建
              </GlassButton>
            </div>

            <NavLink
              to="/jobs"
              aria-label={
                activeJobs
                  ? `任务中心，${activeJobs} 个任务进行中`
                  : "任务中心"
              }
              className={({ isActive }) =>
                cn(
                  "pill relative hidden h-9 items-center gap-2 rounded-full border border-black/10 bg-paper/90 px-3.5 text-[13px] font-semibold text-ink shadow-sm hover:border-vermilion/40 hover:text-vermilion md:inline-flex dark:border-white/12 dark:bg-white/[0.07] dark:text-white dark:hover:border-vermilion/50",
                  isActive &&
                    "border-vermilion/40 bg-vermilion text-white hover:text-white dark:border-vermilion/60 dark:bg-vermilion",
                )
              }
            >
              任务中心
              {activeJobs ? (
                <span className="badge-pop inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-red-500 px-1.5 font-mono text-[11px] font-semibold text-white">
                  <SlidingNumber value={activeJobs} />
                </span>
              ) : null}
            </NavLink>

            <NavLink
              to="/providers"
              aria-label="接口配置"
              title="接口配置"
              className={({ isActive }) =>
                cn(
                  "pill hidden h-9 w-9 items-center justify-center rounded-full border border-black/10 bg-paper/90 text-ink shadow-sm hover:border-vermilion/40 hover:text-vermilion lg:inline-flex 2xl:w-auto 2xl:gap-1.5 2xl:px-3 dark:border-white/12 dark:bg-white/[0.07] dark:text-white",
                  isActive &&
                    "border-vermilion/40 bg-vermilion text-white hover:text-white dark:border-vermilion/60 dark:bg-vermilion",
                )
              }
            >
              <Settings2 className="h-4 w-4" />
              <span className="hidden text-[13px] font-medium 2xl:inline">
                接口配置
              </span>
            </NavLink>

            <NavLink
              to="/settings"
              aria-label="平台设置"
              title="平台设置"
              className={({ isActive }) =>
                cn(
                  "pill hidden h-9 w-9 items-center justify-center rounded-full border border-black/10 bg-paper/90 text-ink shadow-sm hover:border-vermilion/40 hover:text-vermilion lg:inline-flex 2xl:w-auto 2xl:gap-1.5 2xl:px-3 dark:border-white/12 dark:bg-white/[0.07] dark:text-white",
                  isActive &&
                    "border-vermilion/40 bg-vermilion text-white hover:text-white dark:border-vermilion/60 dark:bg-vermilion",
                )
              }
            >
              <FolderCog className="h-4 w-4" />
              <span className="hidden text-[13px] font-medium 2xl:inline">
                平台设置
              </span>
            </NavLink>

            <button
              type="button"
              className="pill inline-flex h-9 w-9 items-center justify-center rounded-full border border-black/10 bg-paper/90 text-ink shadow-sm hover:border-vermilion/40 hover:text-vermilion dark:border-white/12 dark:bg-white/[0.07] dark:text-white"
              aria-label="切换明暗主题"
              onClick={toggle}
            >
              {dark ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
            </button>
          </div>
        </div>

        {mobileMenuOpen ? (
          <div className="border-t border-black/[0.06] px-5 py-4 lg:hidden dark:border-white/10">
            <div className="grid grid-cols-1 gap-2">
              <div className="flex items-center gap-2">
                <Select
                  aria-label="选择项目"
                  value={activeProjectId}
                  onChange={(event) => handleSelectProject(event.target.value)}
                  className="h-10 flex-1 rounded-full border-black/10 bg-paper/85 text-[13px] shadow-sm dark:border-white/15 dark:bg-white/10 dark:text-white"
                >
                  {!projects.length ? <option value="">尚无项目</option> : null}
                  {projects.map((project) => (
                    <option key={project.id} value={project.id}>
                      {project.name}
                    </option>
                  ))}
                </Select>
                <button
                  type="button"
                  className="rounded-full border border-black/10 px-3.5 py-2.5 text-[13px] font-semibold dark:border-white/15"
                  onClick={() => {
                    setMobileMenuOpen(false);
                    navigate("/project?create=1");
                  }}
                >
                  新建
                </button>
              </div>
            </div>
            {activeProject ? (
              <p className="mt-3 truncate font-mono text-xs text-muted">
                小说修订 R{activeProject.source_revision}
              </p>
            ) : null}
            {error ? (
              <p className="mt-2 text-xs text-[#e0442e]">{formatError(error)}</p>
            ) : null}
          </div>
        ) : null}

        {/* 移动端常驻：生产步骤横向滚动 + 工具入口，保证窄屏下导航始终可达。 */}
        {!isDesktop ? (
          <div className="lg:hidden">
            <nav
              className="nav-scroll flex items-center gap-1.5 overflow-x-auto px-4 py-2"
              aria-label="生产步骤导航"
            >
              {productionSteps.map((item) => renderStep(item, true))}
            </nav>
            <div className="grid grid-cols-3 gap-2 px-4 pb-3">
              <NavLink
                to="/jobs"
                className="rounded-full border border-black/10 px-3 py-2 text-center text-xs font-semibold dark:border-white/15"
                onClick={() => setMobileMenuOpen(false)}
              >
                任务中心
              </NavLink>
              <NavLink
                to="/providers"
                className="rounded-full border border-black/10 px-3 py-2 text-center text-xs font-semibold dark:border-white/15"
                onClick={() => setMobileMenuOpen(false)}
              >
                接口配置
              </NavLink>
              <NavLink
                to="/settings"
                className="rounded-full border border-black/10 px-3 py-2 text-center text-xs font-semibold dark:border-white/15"
                onClick={() => setMobileMenuOpen(false)}
              >
                平台设置
              </NavLink>
            </div>
          </div>
        ) : null}
      </header>

      <main className="min-w-0">
        <div className="mx-auto w-full max-w-[1440px] px-5 py-6 lg:px-8 lg:py-8">
          <TaskLoadingBar jobs={jobsQuery.data || []} />
          <ErrorBoundary key={location.pathname} moduleName="当前页面">
            <Outlet
              context={
                { hasGlobalBorderBeam: activeJobs > 0 } satisfies AppShellOutletContext
              }
            />
          </ErrorBoundary>
        </div>
      </main>
    </div>
  );
}
