"use client";

// 来源: Animate UI (animate-ui.com) · @animate-ui/react/primitives/radix-ui/tabs
// 协议: MIT + Commons Clause（允许用于任何商业产品/网站，禁止单独转售组件源码本身）

import {
  Root as RadixTabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@animate-ui/react/primitives/radix-ui/tabs";
import type { ReactNode } from "react";
import { cn } from "../../../lib/utils";

export type AnimatedTabEntry = {
  value: string;
  label: string;
  count?: number;
  body?: ReactNode;
};

export function AnimatedTabs({
  items,
  value,
  defaultValue,
  onValueChange,
  className,
}: {
  items: readonly AnimatedTabEntry[];
  value?: string;
  defaultValue?: string;
  onValueChange?: (value: string) => void;
  className?: string;
}) {
  const hasBodies = items.some((item) => item.body !== undefined);
  return (
    <RadixTabs
      value={value}
      defaultValue={value === undefined ? (defaultValue ?? items[0]?.value) : undefined}
      onValueChange={onValueChange}
      className={cn("w-full", className)}
    >
      <TabsList className="inline-flex max-w-full items-center gap-1 overflow-x-auto rounded-full border border-black/[0.06] bg-black/[0.045] p-1 dark:border-white/[0.08] dark:bg-white/[0.07]">
        {items.map((item) => (
          <TabsTrigger
            key={item.value}
            value={item.value}
            className="whitespace-nowrap rounded-full px-4 py-1.5 text-sm font-semibold text-muted transition-all outline-none hover:text-ink data-[state=active]:bg-paper data-[state=active]:text-ink data-[state=active]:shadow-sm focus-visible:ring-2 focus-visible:ring-vermilion dark:data-[state=active]:bg-[#1B2230] dark:data-[state=active]:text-white"
          >
            {item.label}
            {item.count !== undefined ? (
              <span className="ml-1.5 text-[11px] font-medium tabular-nums opacity-70">
                {item.count}
              </span>
            ) : null}
          </TabsTrigger>
        ))}
      </TabsList>
      {hasBodies
        ? items.map((item) =>
            item.body !== undefined ? (
              <TabsContent
                key={item.value}
                value={item.value}
                className="mt-3 rounded-2xl border border-black/[0.07] bg-paper p-4 text-sm leading-6 text-ink dark:border-white/10 dark:bg-[#11141B]"
              >
                {item.body}
              </TabsContent>
            ) : null,
          )
        : null}
    </RadixTabs>
  );
}
