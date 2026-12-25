import fs from "node:fs";
import path from "node:path";
import { defineConfig, devices } from "@playwright/test";

const backendPort = process.env.E2E_BACKEND_PORT || "8013";
const frontendPort = process.env.E2E_FRONTEND_PORT || "3013";
const backendOrigin = `http://127.0.0.1:${backendPort}`;
const frontendOrigin = `http://127.0.0.1:${frontendPort}`;
const e2eWorkspaceDir = path.resolve(
  process.cwd(),
  "test-results",
  "e2e-workspace",
);
fs.mkdirSync(e2eWorkspaceDir, { recursive: true });
const e2eDbPath = path
  .join(e2eWorkspaceDir, "e2e-platform.db")
  .replace(/\\/g, "/");

const backendPython =
  process.platform === "win32"
    ? "../backend/.venv/Scripts/python.exe"
    : "../backend/.venv/bin/python";
const backendCommand =
  process.env.E2E_BACKEND_COMMAND ??
  `"${backendPython}" -m uvicorn app.main:app --app-dir ../backend --host 127.0.0.1 --port ${backendPort}`;

export default defineConfig({
  testDir: "./tests/e2e",
  fullyParallel: false,
  retries: process.env.CI ? 2 : 0,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL: frontendOrigin,
    trace: "on-first-retry",
    screenshot: "only-on-failure",
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
  webServer: [
    {
      command: backendCommand,
      url: `${backendOrigin}/api/health`,
      reuseExistingServer: false,
      timeout: 120_000,
      stdout: "pipe",
      stderr: "pipe",
      env: {
        ...process.env,
        APP_WORKSPACE_DIR: e2eWorkspaceDir,
        APP_DATABASE_URL: `sqlite:///${e2eDbPath}`,
        APP_CORS_ORIGINS: frontendOrigin,
      },
    },
    {
      command: `npm run dev -- --port ${frontendPort} --strictPort`,
      url: frontendOrigin,
      reuseExistingServer: false,
      timeout: 120_000,
      stdout: "pipe",
      stderr: "pipe",
      env: {
        ...process.env,
        VITE_BACKEND_URL: backendOrigin,
      },
    },
  ],
});
