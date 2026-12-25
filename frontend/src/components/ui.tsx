import {
  Root as RadixTabs,
  TabsList,
  TabsTrigger,
} from "@animate-ui/react/primitives/radix-ui/tabs";
import { cva, type VariantProps } from "class-variance-authority";
import { LoaderCircle, X } from "lucide-react";
import { motion, useReducedMotion } from "motion/react";
import {
  forwardRef,
  useEffect,
  useId,
  useRef,
  type ButtonHTMLAttributes,
  type HTMLAttributes,
  type InputHTMLAttributes,
  type LabelHTMLAttributes,
  type ReactNode,
  type SelectHTMLAttributes,
  type TextareaHTMLAttributes,
} from "react";
import { createPortal } from "react-dom";
import { cn } from "../lib/utils";

const buttonVariants = cva(
  "inline-flex min-h-10 items-center justify-center gap-2 rounded-full border text-sm font-semibold transition-all duration-200 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-vermilion focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-45",
  {
    variants: {
      variant: {
        primary:
          "border-transparent bg-vermilion px-4 text-white shadow-cta hover:bg-brand-hover",
        secondary:
          "border-black/10 bg-paper px-4 text-ink shadow-sm hover:border-vermilion/40 hover:text-vermilion dark:border-white/12 dark:bg-white/[0.08] dark:text-white dark:hover:border-vermilion/50 dark:hover:bg-white/[0.12]",
        ghost:
          "border-transparent bg-transparent px-3 text-muted hover:bg-black/[0.05] hover:text-ink dark:hover:bg-white/10 dark:hover:text-white",
        danger:
          "border-[#f0b7b1] bg-transparent px-4 text-[#c93c30] hover:bg-[#fff1ee] dark:border-[#8a3a34] dark:text-[#ff8f85] dark:hover:bg-white/5",
        dark:
          "border-white/15 bg-white/10 px-4 text-white hover:bg-white/15",
      },
      size: {
        sm: "min-h-8 px-3 text-xs",
        md: "",
        lg: "min-h-12 px-5",
        icon: "h-10 w-10 min-h-10 px-0",
      },
    },
    defaultVariants: {
      variant: "secondary",
      size: "md",
    },
  },
);

export interface ButtonProps
  extends ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {
  busy?: boolean;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, busy, children, disabled, ...props }, ref) => (
    <button
      ref={ref}
      className={cn(buttonVariants({ variant, size }), className)}
      disabled={disabled || busy}
      {...props}
    >
      {busy ? <LoaderCircle className="h-4 w-4 animate-spin" /> : null}
      {children}
    </button>
  ),
);
Button.displayName = "Button";

export const Input = forwardRef<
  HTMLInputElement,
  InputHTMLAttributes<HTMLInputElement>
>(({ className, ...props }, ref) => (
  <input
    ref={ref}
    className={cn(
      "h-11 w-full rounded-field border border-black/10 bg-black/[0.02] px-4 text-sm text-ink outline-none transition placeholder:text-black/35 focus:border-vermilion focus:bg-paper focus:ring-2 focus:ring-vermilion/15 disabled:bg-black/[0.03] dark:border-white/12 dark:bg-white/[0.04] dark:placeholder:text-white/30 dark:focus:bg-white/[0.07]",
      className,
    )}
    {...props}
  />
));
Input.displayName = "Input";

export const Textarea = forwardRef<
  HTMLTextAreaElement,
  TextareaHTMLAttributes<HTMLTextAreaElement>
>(({ className, ...props }, ref) => (
  <textarea
    ref={ref}
    className={cn(
      "min-h-28 w-full resize-y rounded-field border border-black/10 bg-black/[0.02] px-4 py-3 text-sm leading-6 text-ink outline-none transition placeholder:text-black/35 focus:border-vermilion focus:bg-paper focus:ring-2 focus:ring-vermilion/15 disabled:bg-black/[0.03] dark:border-white/12 dark:bg-white/[0.04] dark:placeholder:text-white/30 dark:focus:bg-white/[0.07]",
      className,
    )}
    {...props}
  />
));
Textarea.displayName = "Textarea";

export const Select = forwardRef<
  HTMLSelectElement,
  SelectHTMLAttributes<HTMLSelectElement>
>(({ className, ...props }, ref) => (
  <select
    ref={ref}
    className={cn(
      "h-11 w-full rounded-field border border-black/10 bg-black/[0.02] px-4 text-sm text-ink outline-none transition focus:border-vermilion focus:bg-paper focus:ring-2 focus:ring-vermilion/15 disabled:bg-black/[0.03] dark:border-white/12 dark:bg-white/[0.04] dark:focus:bg-white/[0.07]",
      className,
    )}
    {...props}
  />
));
Select.displayName = "Select";

export function Label({
  className,
  children,
  ...props
}: LabelHTMLAttributes<HTMLLabelElement>) {
  return (
    <label
      className={cn("mb-2 block text-[13px] font-semibold text-ink", className)}
      {...props}
    >
      {children}
    </label>
  );
}

export function Card({ className, ...props }: HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn(
        "rounded-card border border-black/[0.07] bg-paper shadow-apple dark:border-white/[0.09] dark:bg-[#11141B] dark:shadow-appleDark",
        className,
      )}
      {...props}
    />
  );
}

export function Badge({
  className,
  ...props
}: HTMLAttributes<HTMLSpanElement>) {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-full border border-black/10 bg-black/[0.03] px-2.5 py-1 text-[11px] font-semibold leading-none text-muted dark:border-white/12 dark:bg-white/[0.07] dark:text-white/70",
        className,
      )}
      {...props}
    />
  );
}

export interface TabsProps {
  value: string;
  onChange: (value: string) => void;
  items: Array<{ value: string; label: string; count?: number }>;
  className?: string;
}

/**
 * ⑤ animate-ui（Radix 无障碍 Tabs 原语）+ motion/react 共享 layoutId 滑块。
 * 保持与历史受控接口、键盘方向导航及 aria-selected 测试断言完全一致。
 */
export function Tabs({ value, onChange, items, className }: TabsProps) {
  const layoutGroupId = useId();
  const reduceMotion = useReducedMotion();
  return (
    <RadixTabs value={value} onValueChange={onChange} className="inline-block max-w-full">
      <TabsList
        className={cn(
          "inline-flex max-w-full items-center gap-1 overflow-x-auto rounded-full border border-black/[0.06] bg-black/[0.045] p-1 dark:border-white/[0.08] dark:bg-white/[0.07]",
          className,
        )}
      >
        {items.map((item) => {
          const active = value === item.value;
          return (
            <TabsTrigger
              key={item.value}
              value={item.value}
              className={cn(
                "relative whitespace-nowrap rounded-full px-4 py-1.5 text-sm font-semibold text-muted transition-colors outline-none hover:text-ink focus-visible:ring-2 focus-visible:ring-vermilion dark:hover:text-white",
                active && "text-ink dark:text-white",
              )}
            >
              {active ? (
                <motion.span
                  aria-hidden="true"
                  layoutId={`tab-pill-${layoutGroupId}`}
                  transition={
                    reduceMotion
                      ? { duration: 0.01 }
                      : { type: "spring", stiffness: 420, damping: 34, mass: 0.6 }
                  }
                  className="absolute inset-0 rounded-full bg-paper shadow-sm dark:bg-[#1E2534]"
                />
              ) : null}
              <span className="relative z-10 inline-flex items-center">
                {item.label}
                {item.count !== undefined ? (
                  <span className="ml-2 font-mono text-[11px] font-medium tabular-nums text-muted">
                    {item.count}
                  </span>
                ) : null}
              </span>
            </TabsTrigger>
          );
        })}
      </TabsList>
    </RadixTabs>
  );
}

export interface ModalProps {
  open: boolean;
  onClose: () => void;
  title: string;
  description?: string;
  children: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
  /** 为 false 时禁用背景点击、Escape 和关闭按钮（用于提交中防误关）。 */
  closable?: boolean;
}

const openModalStack: string[] = [];
let savedBodyOverflow: string | null = null;

export function Modal({
  open,
  onClose,
  title,
  description,
  children,
  footer,
  wide,
  closable = true,
}: ModalProps) {
  const modalId = useId();
  const titleId = `${modalId}-title`;
  const dialogRef = useRef<HTMLElement | null>(null);
  const reduceMotion = useReducedMotion();
  // 焦点只依赖 open：onClose 常为内联函数，避免输入重渲染反复抢回焦点。
  useEffect(() => {
    if (!open) return;
    const focusable = dialogRef.current?.querySelector<HTMLElement>(
      "button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])",
    );
    focusable?.focus();
  }, [open]);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const closableRef = useRef(closable);
  closableRef.current = closable;
  useEffect(() => {
    if (!open) return;
    if (openModalStack.length === 0) {
      savedBodyOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
    }
    openModalStack.push(modalId);
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.key === "Escape" &&
        closableRef.current &&
        openModalStack[openModalStack.length - 1] === modalId
      ) {
        onCloseRef.current();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      const idx = openModalStack.lastIndexOf(modalId);
      if (idx !== -1) openModalStack.splice(idx, 1);
      if (openModalStack.length === 0) {
        document.body.style.overflow = savedBodyOverflow ?? "";
        savedBodyOverflow = null;
      }
    };
  }, [open, modalId]);

  if (!open) return null;
  return createPortal(
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: reduceMotion ? 0.01 : 0.18 }}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4 backdrop-blur-sm"
      role="presentation"
      onMouseDown={(event) => {
        if (closable && event.currentTarget === event.target) onClose();
      }}
    >
      <motion.section
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        initial={reduceMotion ? { opacity: 1 } : { opacity: 0, y: 12, scale: 0.985 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        transition={
          reduceMotion
            ? { duration: 0.01 }
            : { type: "spring", stiffness: 380, damping: 32, mass: 0.7 }
        }
        className={cn(
          "flex max-h-[92vh] w-full flex-col overflow-hidden rounded-sheet border border-black/10 bg-paper shadow-[0_28px_100px_rgba(15,23,42,0.24)] dark:border-white/12 dark:bg-[#131720]",
          wide ? "max-w-5xl" : "max-w-2xl",
        )}
      >
        <header className="flex items-start justify-between gap-4 border-b border-black/[0.06] px-6 pb-4 pt-6 md:px-8 md:pt-7 dark:border-white/[0.08]">
          <div>
            <p className="font-mono text-[11px] font-semibold uppercase tracking-[0.16em] text-vermilion">
              Local production desk
            </p>
            <h2
              id={titleId}
              className="mt-1.5 text-2xl font-semibold tracking-[-0.035em] text-ink md:text-[26px]"
            >
              {title}
            </h2>
            {description ? (
              <p className="mt-1.5 text-sm leading-6 text-muted">{description}</p>
            ) : null}
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label="关闭"
            disabled={!closable}
            className="bg-black/[0.05] hover:bg-black/10 dark:bg-white/10 dark:hover:bg-white/15"
            onClick={() => {
              if (closable) onClose();
            }}
          >
            <X className="h-5 w-5" />
          </Button>
        </header>
        <div className="min-h-0 flex-1 overflow-y-auto px-6 py-5 md:px-8">
          {children}
        </div>
        {footer ? (
          <footer className="flex flex-wrap justify-end gap-3 border-t border-black/[0.06] bg-canvas/70 px-6 py-4 md:px-8 dark:border-white/[0.08] dark:bg-white/[0.03]">
            {footer}
          </footer>
        ) : null}
      </motion.section>
    </motion.div>,
    document.body,
  );
}

export function Divider({ className }: { className?: string }) {
  return <div className={cn("h-px bg-line", className)} />;
}

export function Progress({ value }: { value: number }) {
  const normalized = Math.max(0, Math.min(100, value));
  return (
    <div
      className="h-1.5 overflow-hidden rounded-full bg-black/10 dark:bg-white/10"
      role="progressbar"
      aria-valuenow={normalized}
      aria-valuemin={0}
      aria-valuemax={100}
    >
      <div
        className="h-full rounded-full bg-vermilion transition-[width] duration-500"
        style={{ width: `${normalized}%` }}
      />
    </div>
  );
}
