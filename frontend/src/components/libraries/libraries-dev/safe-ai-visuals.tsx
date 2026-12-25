"use client";

import { Sparkles, Waves } from "lucide-react";
import { useReducedMotion } from "motion/react";
import type { ReactNode } from "react";
import { cn } from "../../../lib/utils";
import {
  BorderBeam,
  BotAvatar,
  ThinkingOrb,
  VoiceBeam,
  type BorderBeamColorVariant,
  type BorderBeamSize,
  type BotAvatarState,
  type BotAvatarType,
  type OrbSize,
  type OrbState,
  type VoiceBeamColorVariant,
} from "./index";

function canUseCanvas2d(): boolean {
  if (typeof window === "undefined" || typeof document === "undefined") {
    return false;
  }
  if (/jsdom/i.test(window.navigator?.userAgent || "")) {
    return false;
  }
  return true;
}

/**
 * 唯一边框流光组件（ai-workbench 互斥选型：仅用 libraries-dev/BorderBeam）。
 * 减弱动效或未激活时自动降级为静面圆角容器。
 */
export function SafeBorderBeam({
  active = true,
  isDark = false,
  colorVariant = "ocean",
  size = "md",
  className,
  children,
}: {
  active?: boolean;
  isDark?: boolean;
  colorVariant?: BorderBeamColorVariant;
  size?: BorderBeamSize;
  className?: string;
  children: ReactNode;
}) {
  const reduceMotion = useReducedMotion();
  if (!active || reduceMotion || !canUseCanvas2d()) {
    return <div className={cn("relative", className)}>{children}</div>;
  }
  return (
    <BorderBeam
      size={size}
      colorVariant={colorVariant}
      theme={isDark ? "dark" : "light"}
      className={className}
    >
      {children}
    </BorderBeam>
  );
}

/**
 * AI 实时思考/生成状态粒子球（Canvas 2D，零 WebGL 冲突）。
 * 减弱动效或无 Canvas 环境降级为清晰静态徽标。
 */
export function SafeThinkingOrb({
  state = "working",
  size = 20,
  isDark = false,
  color,
  className,
}: {
  state?: OrbState;
  size?: OrbSize;
  isDark?: boolean;
  color?: string;
  className?: string;
}) {
  const reduceMotion = useReducedMotion();
  const resolvedColor = color ?? (isDark ? "#4F8BFF" : "#1E50A2");
  if (reduceMotion || !canUseCanvas2d()) {
    return (
      <span
        aria-hidden="true"
        style={{ width: size, height: size }}
        className={cn(
          "inline-flex shrink-0 items-center justify-center rounded-full bg-vermilion/15 text-vermilion",
          className,
        )}
      >
        <Sparkles className="h-3.5 w-3.5" />
      </span>
    );
  }
  return (
    <span aria-hidden="true" className={cn("inline-flex shrink-0", className)}>
      <ThinkingOrb
        state={state}
        size={size}
        theme={isDark ? "dark" : "light"}
        color={resolvedColor}
      />
    </span>
  );
}

/**
 * AI 制片协作者头像（Canvas 2D，零 WebGL 冲突）。
 */
export function SafeBotAvatar({
  size = 42,
  type = "clover",
  state = "default",
  isDark = false,
  color,
  className,
}: {
  size?: number;
  type?: BotAvatarType;
  state?: BotAvatarState;
  isDark?: boolean;
  color?: string;
  className?: string;
}) {
  const reduceMotion = useReducedMotion();
  const resolvedColor = color ?? (isDark ? "#4F8BFF" : "#1E50A2");
  if (reduceMotion || !canUseCanvas2d()) {
    return (
      <span
        aria-hidden="true"
        style={{ width: size, height: size }}
        className={cn(
          "inline-flex shrink-0 items-center justify-center rounded-2xl border border-vermilion/25 bg-vermilion/10 text-vermilion",
          className,
        )}
      >
        <Sparkles className="h-5 w-5" />
      </span>
    );
  }
  return (
    <span aria-hidden="true" className={cn("inline-flex shrink-0", className)}>
      <BotAvatar size={size} type={type} state={state} color={resolvedColor} />
    </span>
  );
}

/**
 * 配音工作台专属声波光晕（VoiceBeam，纯 CSS/Canvas 2D）。
 * 减弱动效时降级为柔和静面波纹指示。
 */
export function SafeVoiceBeam({
  active = false,
  level = 0.25,
  isDark = false,
  colorVariant = "ocean",
  className,
  children,
}: {
  active?: boolean;
  level?: number;
  isDark?: boolean;
  colorVariant?: VoiceBeamColorVariant;
  className?: string;
  children: ReactNode;
}) {
  const reduceMotion = useReducedMotion();
  if (reduceMotion || !canUseCanvas2d()) {
    return (
      <div
        className={cn(
          "relative flex items-center gap-3 rounded-2xl border border-vermilion/20 bg-vermilion/[0.06] px-4 py-3",
          className,
        )}
      >
        <Waves aria-hidden="true" className="h-4 w-4 shrink-0 text-vermilion" />
        <div className="min-w-0 flex-1">{children}</div>
      </div>
    );
  }
  return (
    <VoiceBeam
      active={active}
      level={active ? level : 0.14}
      idle={0.22}
      colorVariant={colorVariant}
      theme={isDark ? "dark" : "light"}
      borderRadius={20}
      strength={active ? 0.95 : 0.45}
      className={cn("w-full rounded-[20px]", className)}
    >
      {children}
    </VoiceBeam>
  );
}
