import type { Config } from "tailwindcss";

/**
 * 设计令牌（ai-workbench 配方：冷净素面工作区 + 浅钴蓝焦点 + 液态玻璃底座）。
 * 同步响应 `.dark` 与 `[data-theme="dark"]`，兼顾现有页面与 liquid-glass / libraries-dev 暗黑规范。
 */
export default {
  darkMode: ["variant", ["&:is(.dark *)", "&:is([data-theme='dark'] *)"]],
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        canvas: "rgb(var(--c-canvas) / <alpha-value>)",
        ink: "rgb(var(--c-ink) / <alpha-value>)",
        sidebar: "rgb(var(--c-sidebar) / <alpha-value>)",
        vermilion: "rgb(var(--c-brand) / <alpha-value>)",
        paper: "rgb(var(--c-paper) / <alpha-value>)",
        line: "rgb(var(--c-line) / <alpha-value>)",
        muted: "rgb(var(--c-muted) / <alpha-value>)",
        brand: {
          DEFAULT: "#1e50a2",
          hover: "#18428a",
        },
        card: "rgb(var(--c-card) / <alpha-value>)",
        cardDark: "rgb(var(--c-card-dark) / <alpha-value>)",
      },
      fontFamily: {
        sans: [
          "-apple-system",
          "SF Pro Display",
          "SF Pro Text",
          "PingFang SC",
          "Microsoft YaHei",
          "Noto Sans SC",
          "Helvetica Neue",
          "Arial",
          "sans-serif",
        ],
        mono: [
          "ui-monospace",
          "SFMono-Regular",
          "JetBrains Mono",
          "Menlo",
          "Consolas",
          "monospace",
        ],
      },
      boxShadow: {
        panel: "0 14px 38px rgba(15, 23, 42, 0.06)",
        apple: "0 14px 44px rgba(15, 23, 42, 0.055)",
        appleDark: "0 20px 64px rgba(0, 0, 0, 0.36)",
        cta: "0 8px 24px rgba(30, 80, 162, 0.24)",
        card: "0 2px 10px rgba(15, 23, 42, 0.04)",
      },
      borderRadius: {
        card: "20px",
        sheet: "26px",
        field: "14px",
      },
    },
  },
  plugins: [],
} satisfies Config;
