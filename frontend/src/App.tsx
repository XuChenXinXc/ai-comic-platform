import { MotionConfig } from "motion/react";
import { Navigate, Route, Routes } from "react-router";
import { AppShell } from "./components/app-shell";
import { ErrorBoundary } from "./components/error-boundary";
import { GlassStyles } from "./components/liquid-glass";
import { AssetImagesPage } from "./pages/AssetImagesPage";
import { AssetsPage } from "./pages/AssetsPage";
import AudioWorkbenchPage from "./pages/AudioWorkbenchPage";
import CompositionPage from "./pages/CompositionPage";
import { CustomShotsPage } from "./pages/CustomShotsPage";
import { JobsPage } from "./pages/JobsPage";
import { KeyframesPage } from "./pages/KeyframesPage";
import { PlatformSettingsPage } from "./pages/PlatformSettingsPage";
import { ProjectPage } from "./pages/ProjectPage";
import { ProvidersPage } from "./pages/ProvidersPage";
import { ShotsPage } from "./pages/ShotsPage";
import { VideosPage } from "./pages/VideosPage";
import { WritingPage } from "./pages/WritingPage";

export function App() {
  return (
    <MotionConfig reducedMotion="user">
      <GlassStyles />
      <ErrorBoundary>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<Navigate to="/project" replace />} />
            <Route path="/project" element={<ProjectPage />} />
            <Route path="/writing" element={<WritingPage />} />
            <Route path="/assets" element={<AssetsPage />} />
            <Route path="/asset-images" element={<AssetImagesPage />} />
            <Route path="/shots" element={<ShotsPage />} />
            <Route path="/custom-shots" element={<CustomShotsPage />} />
            <Route path="/keyframes" element={<KeyframesPage />} />
            <Route path="/videos" element={<VideosPage />} />
            <Route path="/audio/:projectId/:chapterId" element={<AudioWorkbenchPage />} />
            <Route path="/composition/:projectId" element={<CompositionPage />} />
            <Route path="/providers" element={<ProvidersPage />} />
            <Route path="/jobs" element={<JobsPage />} />
            <Route path="/settings" element={<PlatformSettingsPage />} />
          </Route>
          <Route path="*" element={<Navigate to="/project" replace />} />
        </Routes>
      </ErrorBoundary>
    </MotionConfig>
  );
}
