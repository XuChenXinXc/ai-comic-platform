import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { ApiError, api } from "../api/client";
import type { ApiProvider } from "../types/api";
import { ProvidersPage } from "./ProvidersPage";

vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

function makeProvider(
  overrides: Partial<ApiProvider> = {},
): ApiProvider {
  return {
    id: "provider-1",
    kind: "text",
    name: "文字模型 A",
    adapter: "mock",
    base_url: "",
    api_key_env: "",
    api_key_configured: false,
    api_key_source: "none",
    model: "mock-v1",
    params: {},
    timeout_sec: 120,
    max_retries: 2,
    enabled: false,
    is_default: false,
    created_at: "",
    updated_at: "",
    ...overrides,
  };
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ProvidersPage />
    </QueryClientProvider>,
  );
}

describe("Provider 直接 API Key", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api.providers, "list").mockResolvedValue([]);
  });

  test("test_new_provider_form_accepts_direct_api_key", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: "添加接口" }));
    const keyInput = screen.getByLabelText("API Key");
    expect(keyInput).toHaveAttribute("type", "password");
    await user.type(keyInput, "direct-provider-secret");
    expect(keyInput).toHaveValue("direct-provider-secret");
  });
});

describe("Provider 编辑与状态展示", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api.providers, "list").mockResolvedValue([]);
  });

  test("test_provider_edit_modal_disables_kind_select", async () => {
    const user = userEvent.setup();
    vi.mocked(api.providers.list).mockResolvedValue([
      makeProvider({ enabled: true }),
    ]);
    renderPage();

    await user.click(
      await screen.findByRole("button", { name: "编辑 文字模型 A" }),
    );
    // 更新接口不提交 kind，编辑模式下接口类型必须禁用
    expect(screen.getByLabelText("接口类型")).toBeDisabled();
  });

  test("test_provider_new_modal_kind_select_is_enabled", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: "添加接口" }));
    expect(screen.getByLabelText("接口类型")).toBeEnabled();
  });

  test("test_provider_card_shows_disabled_badge_for_disabled_provider", async () => {
    vi.mocked(api.providers.list).mockResolvedValue([makeProvider()]);
    renderPage();

    // 停用状态用普通徽标展示，不再向状态枚举组件传中文
    expect(await screen.findByText("已停用")).toBeInTheDocument();
  });

  test("test_provider_save_with_invalid_timeout_shows_front_validation_error", async () => {
    const user = userEvent.setup();
    const createSpy = vi.spyOn(api.providers, "create");
    const { toast } = await import("sonner");
    renderPage();

    await user.click(await screen.findByRole("button", { name: "添加接口" }));
    const timeoutInput = screen.getByLabelText("超时（秒）");
    await user.clear(timeoutInput);
    await user.type(timeoutInput, "0");
    await user.click(screen.getByRole("button", { name: "保存接口" }));

    // 表单层前置 422 校验：非法超时直接 toast，不落到后端请求。
    expect(createSpy).not.toHaveBeenCalled();
    expect(vi.mocked(toast.error)).toHaveBeenCalledWith(
      expect.stringContaining("超时必须是不小于 1 的数字"),
    );
  });

  test("test_provider_save_with_valid_form_sends_create_request", async () => {
    const user = userEvent.setup();
    const createSpy = vi
      .spyOn(api.providers, "create")
      .mockRejectedValue(new ApiError("请求失败（422）", 422));
    renderPage();

    await user.click(await screen.findByRole("button", { name: "添加接口" }));
    await user.click(screen.getByRole("button", { name: "保存接口" }));

    // 合法表单才落到后端请求；422 仍由后端返回并经 toast 展示。
    expect(createSpy).toHaveBeenCalledTimes(1);
  });

  test("test_provider_tts_kind_shows_localized_label_and_edge_tts_adapter", async () => {
    const user = userEvent.setup();
    vi.mocked(api.providers.list).mockResolvedValue([
      makeProvider({ id: "tts-1", kind: "tts", name: "Edge 语音", adapter: "edge_tts" }),
    ]);
    renderPage();

    expect(await screen.findByText("语音合成")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "添加接口" }));
    await user.selectOptions(screen.getByLabelText("接口类型"), "tts");
    expect(screen.getByRole("option", { name: "Edge TTS" })).toBeInTheDocument();
  });
});
