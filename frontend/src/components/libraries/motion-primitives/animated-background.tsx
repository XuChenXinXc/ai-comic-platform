"use client";

// 来源: Motion Primitives (motion-primitives.com) · animated-background
// Registry: https://motion-primitives.com/c/animated-background.json
// 协议: MIT

import {
  AnimatePresence,
  motion,
  useReducedMotion,
  type Transition,
} from "motion/react";
import {
  Children,
  cloneElement,
  isValidElement,
  useEffect,
  useId,
  useState,
  type ReactElement,
  type ReactNode,
} from "react";
import { cn } from "../../../lib/utils";

type AnimatedItemProps = {
  "data-id": string;
  className?: string;
  children?: ReactNode;
  onClick?: (event: React.MouseEvent<HTMLElement>) => void;
  onMouseEnter?: (event: React.MouseEvent<HTMLElement>) => void;
  onMouseLeave?: (event: React.MouseEvent<HTMLElement>) => void;
};

export type AnimatedBackgroundProps = {
  children:
    | ReactElement<AnimatedItemProps>[]
    | ReactElement<AnimatedItemProps>;
  defaultValue?: string;
  onValueChange?: (newActiveId: string | null) => void;
  className?: string;
  transition?: Transition;
  enableHover?: boolean;
};

export function AnimatedBackground({
  children,
  defaultValue,
  onValueChange,
  className,
  transition,
  enableHover = false,
}: AnimatedBackgroundProps) {
  const [activeId, setActiveId] = useState<string | null>(defaultValue ?? null);
  const uniqueId = useId();
  const reduceMotion = useReducedMotion();

  const handleSetActiveId = (id: string | null) => {
    setActiveId(id);
    if (onValueChange) {
      onValueChange(id);
    }
  };

  useEffect(() => {
    if (defaultValue !== undefined) {
      setActiveId(defaultValue);
    }
  }, [defaultValue]);

  const effectiveTransition: Transition = reduceMotion
    ? { duration: 0.01 }
    : (transition ?? { type: "spring", stiffness: 360, damping: 32, mass: 0.7 });

  return Children.map(children, (child, index) => {
    if (!isValidElement<AnimatedItemProps>(child)) return child;
    const id = child.props["data-id"];
    const originalOnClick = child.props.onClick;
    const originalOnMouseEnter = child.props.onMouseEnter;
    const originalOnMouseLeave = child.props.onMouseLeave;

    const interactionProps = enableHover
      ? {
          onMouseEnter: (event: React.MouseEvent<HTMLElement>) => {
            handleSetActiveId(id);
            originalOnMouseEnter?.(event);
          },
          onMouseLeave: (event: React.MouseEvent<HTMLElement>) => {
            handleSetActiveId(defaultValue ?? null);
            originalOnMouseLeave?.(event);
          },
        }
      : {
          onClick: (event: React.MouseEvent<HTMLElement>) => {
            handleSetActiveId(id);
            originalOnClick?.(event);
          },
        };

    return cloneElement(
      child,
      {
        key: child.key ?? index,
        className: cn("relative", child.props.className),
        ...({ "data-checked": activeId === id ? "true" : "false" } as Record<
          string,
          string
        >),
        ...interactionProps,
      },
      <>
        <AnimatePresence initial={false}>
          {activeId === id && (
            <motion.div
              layoutId={`background-${uniqueId}`}
              className={cn("pointer-events-none absolute inset-0", className)}
              transition={effectiveTransition}
              initial={{ opacity: defaultValue ? 1 : 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
            />
          )}
        </AnimatePresence>
        <div className="relative z-10 flex w-full items-center gap-3">
          {child.props.children}
        </div>
      </>,
    );
  });
}
