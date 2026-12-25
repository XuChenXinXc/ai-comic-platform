import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const backendUrl = process.env.VITE_BACKEND_URL || "http://127.0.0.1:8012";

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 3000,
    proxy: {
      "/api": {
        target: backendUrl,
        changeOrigin: true,
      },
      "/media": {
        target: backendUrl,
        changeOrigin: true,
      },
    },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks(rawId) {
          const id = rawId.replace(/\\/g, "/");
          if (!id.includes("/node_modules/")) return undefined;
          if (id.includes("/@tanstack/react-query/")) return "query";
          if (id.includes("/lucide-react/")) return "icons";
          if (
            id.includes("/border-beam/") ||
            id.includes("/thinking-orbs/") ||
            id.includes("/bot-avatars/") ||
            id.includes("/voice-glow/")
          ) {
            return "ai-visuals";
          }
          if (
            id.includes("/motion/") ||
            id.includes("/motion-dom/") ||
            id.includes("/motion-utils/")
          ) {
            return "motion";
          }
          return undefined;
        },
      },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: "./src/test/setup.ts",
    css: true,
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
