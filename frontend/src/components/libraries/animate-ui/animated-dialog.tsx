"use client";

// 来源: Animate UI (animate-ui.com) · @animate-ui/react/primitives/radix-ui/dialog
// 协议: MIT + Commons Clause（允许用于任何商业产品/网站，禁止单独转售组件源码本身）

import {
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogOverlay,
  DialogPortal,
  DialogTitle,
  DialogTrigger,
  Root as Dialog,
} from "@animate-ui/react/primitives/radix-ui/dialog";
import type { ReactNode } from "react";
import { cn } from "../../../lib/utils";

export function AnimatedDialog({
  triggerLabel,
  title,
  description,
  children,
  triggerClassName,
}: {
  triggerLabel: string;
  title: string;
  description: string;
  children?: ReactNode;
  triggerClassName?: string;
}) {
  return (
    <Dialog>
      <DialogTrigger
        className={cn(
          "inline-flex h-9 cursor-pointer items-center justify-center rounded-full border border-black/10 bg-paper px-4 text-xs font-semibold text-ink transition-colors hover:border-vermilion/40 hover:text-vermilion focus-visible:ring-2 focus-visible:ring-vermilion dark:border-white/15 dark:bg-white/[0.06] dark:hover:bg-white/10",
          triggerClassName,
        )}
      >
        {triggerLabel}
      </DialogTrigger>
      <DialogPortal>
        <DialogOverlay className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[3px]" />
        <DialogContent className="fixed top-1/2 left-1/2 z-50 w-[min(92vw,460px)] -translate-x-1/2 -translate-y-1/2 rounded-sheet border border-black/10 bg-paper p-6 shadow-2xl outline-none dark:border-white/12 dark:bg-[#131720]">
          <DialogTitle className="text-lg font-semibold tracking-[-0.02em] text-ink">
            {title}
          </DialogTitle>
          <DialogDescription className="mt-2 text-sm leading-6 text-muted">
            {description}
          </DialogDescription>
          {children ? <div className="mt-4">{children}</div> : null}
          <div className="mt-5 flex justify-end">
            <DialogClose className="inline-flex h-9 cursor-pointer items-center rounded-full bg-vermilion px-4 text-xs font-semibold text-white transition-opacity hover:opacity-90">
              关闭窗口
            </DialogClose>
          </div>
        </DialogContent>
      </DialogPortal>
    </Dialog>
  );
}
