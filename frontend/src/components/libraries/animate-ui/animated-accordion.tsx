"use client";

// 来源: Animate UI (animate-ui.com) · @animate-ui/react/primitives/radix-ui/accordion
// 协议: MIT + Commons Clause（允许用于任何商业产品/网站，禁止单独转售组件源码本身）

import {
  AccordionContent,
  AccordionHeader,
  AccordionItem,
  AccordionTrigger,
  Root as Accordion,
} from "@animate-ui/react/primitives/radix-ui/accordion";
import { ChevronDown } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "../../../lib/utils";

export type AnimatedAccordionEntry = {
  value: string;
  title: string;
  content: ReactNode;
};

export function AnimatedAccordion({
  items,
  defaultValue,
  className,
}: {
  items: readonly AnimatedAccordionEntry[];
  defaultValue?: string;
  className?: string;
}) {
  return (
    <Accordion
      type="single"
      collapsible
      defaultValue={defaultValue}
      className={cn(
        "w-full divide-y divide-black/[0.07] rounded-2xl border border-black/[0.08] bg-paper dark:divide-white/10 dark:border-white/10 dark:bg-[#11141B]",
        className,
      )}
    >
      {items.map((item) => (
        <AccordionItem key={item.value} value={item.value} className="px-4 sm:px-5">
          <AccordionHeader className="flex">
            <AccordionTrigger className="group flex w-full cursor-pointer items-center justify-between gap-3 py-3.5 text-left text-[13px] font-semibold text-ink outline-none transition-colors hover:text-vermilion focus-visible:ring-2 focus-visible:ring-vermilion">
              <span>{item.title}</span>
              <ChevronDown
                aria-hidden="true"
                className="h-4 w-4 shrink-0 text-muted transition-transform duration-200 group-data-[state=open]:rotate-180"
              />
            </AccordionTrigger>
          </AccordionHeader>
          <AccordionContent className="overflow-hidden pb-3.5 text-xs leading-6 text-muted">
            {item.content}
          </AccordionContent>
        </AccordionItem>
      ))}
    </Accordion>
  );
}
