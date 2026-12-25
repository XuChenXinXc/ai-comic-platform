"use client";

// 来源: Motion Primitives (motion-primitives.com) · sliding-number
// Registry: https://motion-primitives.com/c/sliding-number.json
// 协议: MIT

import { useEffect, useId } from "react";
import {
  motion,
  motionValue,
  useReducedMotion,
  useSpring,
  useTransform,
  type MotionValue,
} from "motion/react";
import useMeasure from "react-use-measure";
import { cn } from "../../../lib/utils";

const TRANSITION = {
  type: "spring" as const,
  stiffness: 280,
  damping: 18,
  mass: 0.3,
};

function Digit({ value, place }: { value: number; place: number }) {
  const valueRoundedToPlace = Math.floor(value / place) % 10;
  const initial = motionValue(valueRoundedToPlace);
  const animatedValue = useSpring(initial, TRANSITION);

  useEffect(() => {
    animatedValue.set(valueRoundedToPlace);
  }, [animatedValue, valueRoundedToPlace]);

  return (
    <span className="relative inline-block w-[1ch] overflow-x-visible overflow-y-clip leading-none tabular-nums">
      <span className="invisible">0</span>
      {Array.from({ length: 10 }, (_, i) => (
        <DigitGlyph key={i} mv={animatedValue} number={i} />
      ))}
    </span>
  );
}

function DigitGlyph({ mv, number }: { mv: MotionValue<number>; number: number }) {
  const uniqueId = useId();
  const [ref, bounds] = useMeasure();

  const y = useTransform(mv, (latest) => {
    if (!bounds.height) return 0;
    const placeValue = latest % 10;
    const offset = (10 + number - placeValue) % 10;
    let memo = offset * bounds.height;

    if (offset > 5) {
      memo -= 10 * bounds.height;
    }

    return memo;
  });

  if (!bounds.height) {
    return (
      <span ref={ref} className="invisible absolute">
        {number}
      </span>
    );
  }

  return (
    <motion.span
      style={{ y }}
      layoutId={`${uniqueId}-${number}`}
      className="absolute inset-0 flex items-center justify-center"
      transition={TRANSITION}
      ref={ref}
    >
      {number}
    </motion.span>
  );
}

export type SlidingNumberProps = {
  value: number;
  padStart?: boolean;
  decimalSeparator?: string;
  className?: string;
};

export function SlidingNumber({
  value,
  padStart = false,
  decimalSeparator = ".",
  className,
}: SlidingNumberProps) {
  const reduceMotion = useReducedMotion();
  const safeValue = Number.isFinite(value) ? value : 0;
  const absValue = Math.abs(safeValue);
  const [integerPart, decimalPart] = absValue.toString().split(".");
  const integerValue = parseInt(integerPart, 10);
  const paddedInteger =
    padStart && integerValue < 10 ? `0${integerPart}` : integerPart;
  const formattedText = `${safeValue < 0 ? "-" : ""}${paddedInteger}${decimalPart ? `${decimalSeparator}${decimalPart}` : ""}`;

  const isJsdom =
    typeof window !== "undefined" &&
    /jsdom/i.test(window.navigator?.userAgent || "");

  // 减弱动效、jsdom 或无 ResizeObserver 环境直接静态呈现，避免测试/低配端异常
  if (reduceMotion || isJsdom || typeof ResizeObserver === "undefined") {
    return (
      <span className={cn("inline-flex items-center tabular-nums", className)}>
        {formattedText}
      </span>
    );
  }

  const integerDigits = paddedInteger.split("");
  const integerPlaces = integerDigits.map((_, i) =>
    Math.pow(10, integerDigits.length - i - 1),
  );

  return (
    <span className={cn("inline-flex items-center tabular-nums", className)}>
      <span className="sr-only">{formattedText}</span>
      <span aria-hidden="true" className="inline-flex items-center">
        {safeValue < 0 && "-"}
        {integerDigits.map((_, index) => (
          <Digit
            key={`pos-${integerPlaces[index]}`}
            value={integerValue}
            place={integerPlaces[index]}
          />
        ))}
        {decimalPart && (
          <>
            <span>{decimalSeparator}</span>
            {decimalPart.split("").map((_, index) => (
              <Digit
                key={`decimal-${index}`}
                value={parseInt(decimalPart, 10)}
                place={Math.pow(10, decimalPart.length - index - 1)}
              />
            ))}
          </>
        )}
      </span>
    </span>
  );
}
