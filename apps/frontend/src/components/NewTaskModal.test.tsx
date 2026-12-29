// @vitest-environment jsdom
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { apiFetchForAccount } from "../lib/api";
import { NewTaskModal } from "./NewTaskModal";

vi.mock("../lib/api", () => ({ apiFetchForAccount: vi.fn() }));
vi.mock("../hooks/useAccounts", () => ({ useAccounts: () => ({ activeAccountId: "account-B" }) }));
vi.mock("../hooks/useAuth", () => ({ useAuth: () => ({ connected: true }) }));
vi.mock("../hooks/useDriveTree", () => ({ useDriveTree: () => ({ tree: null, treeLoading: false }) }));
vi.mock("../hooks/useConfig", () => ({ useConfig: () => ({ config: { default_max_upload_mib: 512 } }) }));
vi.mock("./ui/toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));

afterEach(cleanup);
it("previews selected paths before creating a task and sends the same scope without changing its direction", async () => {
  const api = vi.mocked(apiFetchForAccount).mockResolvedValueOnce({ data: {
    max_upload_mib: 512, scanned_count: 15, eligible_count: 0, eligible_bytes: 0,
    excluded_count: 15, oversized_count: 0, oversized_bytes: 0, bound_count: 0,
    leaving_count: 0, reference_count: 0, unavailable_reference_count: 0,
    unreadable_count: 0, truncated: false, items: [],
  } }).mockResolvedValueOnce({});
  const onCreated = vi.fn();
  const view = render(<NewTaskModal open onClose={vi.fn()} onCreated={onCreated} />);
  const next = () => view.getByRole("button", { name: "下一步" }) as HTMLButtonElement;
  fireEvent.change(view.getByPlaceholderText("点击右侧按钮选择目录"), { target: { value: "C:/data" } });
  fireEvent.click(next());
  fireEvent.change(view.getByPlaceholderText(/drive\/folder/), { target: { value: "folder" } });
  fireEvent.click(view.getByText("使用链接"));
  fireEvent.click(next());
  fireEvent.click(next());
  expect(view.getByText("全局 512 MiB")).toBeTruthy();
  fireEvent.click(view.getByText("仅选定内容"));
  fireEvent.click(view.getByText("添加同步项"));
  fireEvent.change(view.getByLabelText("同步项 1 的类型"), { target: { value: "folder" } });
  fireEvent.change(view.getByLabelText("同步项 1 的路径"), { target: { value: "发布" } });
  expect(next().disabled).toBe(true);
  expect((view.getByRole("button", { name: /5.*确认/ }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(view.getByText("预览范围"));
  await waitFor(() => expect(next().disabled).toBe(false));
  fireEvent.click(next());
  fireEvent.click(view.getByRole("button", { name: "创建任务" }));
  await waitFor(() => expect(onCreated).toHaveBeenCalledOnce());
  const sync_scope = {
    mode: "selected", root: "", included: [{ path: "发布", kind: "folder" }], max_upload_mib: null, size_exempt: [],
  };
  expect(api.mock.calls.map(([path, account]) => [path, account])).toEqual([
    ["/sync/tasks/scope-preview", "account-B"], ["/sync/tasks", "account-B"],
  ]);
  const [preview, create] = api.mock.calls.map(([, , init]) => JSON.parse(String(init?.body)));
  expect(preview).toMatchObject({ local_path: "C:/data", sync_scope, sync_mode: "download_only", md_sync_mode: "download_only" });
  expect(preview).not.toHaveProperty("cloud_folder_token");
  expect(create).toMatchObject({ sync_scope, sync_mode: "download_only", enabled: true, delete_policy: "safe" });
});
