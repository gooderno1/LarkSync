// @vitest-environment jsdom
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import { TaskSettingsPanel } from "./TaskSettingsPanel";
import type { SyncTask } from "../../types";
import { describeSyncRuntime } from "../../lib/syncRuntime";
import { TASK_PAGE_SHOWCASE_STATUS } from "../../lib/taskPageShowcase";
import { apiFetchForAccount } from "../../lib/api";

vi.mock("../../lib/api", () => ({ apiFetchForAccount: vi.fn() }));

const previewData = {
  max_upload_mib: 256, scanned_count: 18, eligible_count: 5, eligible_bytes: 1024,
  excluded_count: 12, oversized_count: 1, oversized_bytes: 500_000_000,
  bound_count: 4, leaving_count: 7, reference_count: 8, unavailable_reference_count: 1,
  unreadable_count: 0, truncated: false,
  items: [
    { path: "项目/附件.pdf", reason: "unavailable_reference", size_bytes: 0, source_path: "项目/定稿.md" },
    { path: "项目/视频.mp4", reason: "oversized", size_bytes: 500_000_000 },
  ],
};

const task: SyncTask = {
  id: "task-1",
  name: "资料同步",
  local_path: "D:/Docs",
  cloud_folder_token: "folder_token",
  cloud_folder_name: "资料库",
  base_path: null,
  sync_mode: "download_only",
  update_mode: "auto",
  md_sync_mode: "download_only",
  delete_policy: "safe",
  delete_grace_minutes: 30,
  enabled: true,
  created_at: 1,
  updated_at: 2,
  last_run_at: null,
};

describe("TaskSettingsPanel", () => {
  it("opens the chosen subdirectory and keeps the selected item distinct from size exemptions", async () => {
    const api = vi.mocked(apiFetchForAccount).mockReset().mockResolvedValueOnce({
      path: "项目", items: [{ path: "项目/正式版", kind: "folder", sync_mode: "download_only" }], total: 1,
    }).mockResolvedValueOnce({ data: previewData });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(<QueryClientProvider client={client}>
      <TaskSettingsPanel task={{ ...task, account_id: "account-A" }} onClose={vi.fn()} onDelete={vi.fn()} onSave={vi.fn()} />
    </QueryClientProvider>);
    try {
      fireEvent.click(view.getByRole("button", { name: "仅选定内容" }));
      fireEvent.change(view.getByLabelText("限定子目录"), { target: { value: "项目" } });
      fireEvent.click(view.getByRole("button", { name: "浏览添加同步项" }));
      fireEvent.click(await view.findByRole("button", { name: "选择 项目/正式版" }));
      const [route, account] = api.mock.calls[0];
      expect(new URLSearchParams(route.split("?")[1]).get("path")).toBe("项目");
      expect(account).toBe("account-A");
      fireEvent.click(view.getByText(/大小例外（0）/));
      fireEvent.click(view.getByText("添加例外项"));
      fireEvent.change(view.getByLabelText("例外项 1 的路径"), { target: { value: "项目/正式版/附件.zip" } });
      fireEvent.click(view.getByRole("button", { name: "预览范围" }));
      await waitFor(() => expect(api).toHaveBeenCalledTimes(2));
      expect(JSON.parse(String(api.mock.calls[1][2]?.body)).sync_scope).toMatchObject({
        included: [{ path: "项目/正式版", kind: "folder" }],
        size_exempt: [{ path: "项目/正式版/附件.zip", kind: "file" }],
      });
    } finally { cleanup(); client.clear(); }
  });
  it("requires a successful preview for exactly the draft being saved", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const preview = vi.mocked(apiFetchForAccount).mockReset()
      .mockRejectedValueOnce(new Error("目录不可用"))
      .mockResolvedValueOnce({ data: previewData })
      .mockResolvedValueOnce({ data: { ...previewData, max_upload_mib: 768 } });
    const view = render(<TaskSettingsPanel task={{ ...task, account_id: "account-A", enabled: false }}
      onClose={vi.fn()} onDelete={vi.fn()} onSave={onSave} />);
    try {
      const save = view.getByRole("button", { name: "保存更改" }) as HTMLButtonElement;
      fireEvent.click(view.getByRole("button", { name: "仅选定内容" }));
      fireEvent.change(view.getByLabelText("限定子目录"), { target: { value: "项目" } });
      expect(view.getByText(/未选中任何内容/)).toBeTruthy();
      fireEvent.click(view.getByRole("button", { name: "添加同步项" }));
      fireEvent.change(view.getByLabelText("同步项 1 的路径"), { target: { value: "项目/定稿.md" } });
      expect(save.disabled).toBe(true);
      fireEvent.click(view.getByRole("button", { name: "预览范围" }));
      await view.findByText("目录不可用");
      expect(save.disabled).toBe(true);
      fireEvent.click(view.getByRole("button", { name: "预览范围" }));
      await waitFor(() => expect(save.disabled).toBe(false));
      expect(preview).toHaveBeenCalledWith("/sync/tasks/scope-preview", "account-A", expect.objectContaining({ method: "POST" }));
      expect(view.getByText(/项目\/附件.pdf/)).toBeTruthy();
      expect(view.getByText(/已有 7 条关联路径不再上传/)).toBeTruthy();
      expect(view.getByText(/限定区域及其上级目录/)).toBeTruthy();
      expect(view.getByText(/项目\/附件.pdf/).closest("details")?.open).toBe(true);
      expect(view.getByText(/项目\/视频.mp4/).closest("details")?.open).toBe(true);
      fireEvent.click(view.getByLabelText("自定义上传上限"));
      fireEvent.change(view.getByLabelText("单文件上传上限"), { target: { value: "768" } });
      expect(save.disabled).toBe(true);
      fireEvent.click(view.getByRole("button", { name: "预览范围" }));
      await waitFor(() => expect(save.disabled).toBe(false));
      fireEvent.click(save);
      const sync_scope = { mode: "selected", root: "项目", included: [{ path: "项目/定稿.md", kind: "file" }], max_upload_mib: 768, size_exempt: [] };
      expect(JSON.parse(String(preview.mock.calls[2][2]?.body))).toMatchObject({ task_id: "task-1", local_path: task.local_path, sync_scope });
      await waitFor(() => expect(onSave).toHaveBeenCalledWith({ sync_scope }));
    } finally { cleanup(); }
  });

  it("never accepts stale or malformed preview responses", async () => {
    let resolveOld!: (data: unknown) => void;
    vi.mocked(apiFetchForAccount).mockReset()
      .mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }))
      .mockResolvedValueOnce({ data: {} });
    const view = render(<TaskSettingsPanel task={task} onClose={vi.fn()} onDelete={vi.fn()} onSave={vi.fn()} />);
    try {
      fireEvent.click(view.getByLabelText("自定义上传上限"));
      fireEvent.click(view.getByRole("button", { name: "预览范围" }));
      fireEvent.change(view.getByLabelText("单文件上传上限"), { target: { value: "128" } });
      fireEvent.click(view.getByRole("button", { name: "预览范围" }));
      await view.findByText(/预览结果不完整/);
      resolveOld({ data: previewData });
      await waitFor(() => expect((view.getByText("保存更改") as HTMLButtonElement).disabled).toBe(true));
      expect(view.queryByText(/项目\/附件.pdf/)).toBeNull();
    } finally { cleanup(); }
  });

  it("blocks implicit repair and keeps the task paused when replacing corrupted rules", async () => {
    vi.mocked(apiFetchForAccount).mockReset().mockResolvedValue({ data: previewData });
    const onSave = vi.fn().mockResolvedValue(undefined);
    const view = render(<TaskSettingsPanel task={{ ...task, enabled: false, sync_scope_error: "同步范围数据异常" }}
      onClose={vi.fn()} onDelete={vi.fn()} onSave={onSave} />);
    try {
      expect(view.getByText(/同步范围数据异常/)).toBeTruthy();
      const save = view.getByRole("button", { name: "保存更改" }) as HTMLButtonElement;
      fireEvent.click(view.getByLabelText("自定义上传上限"));
      expect(save.disabled).toBe(true);
      fireEvent.click(view.getByRole("button", { name: "预览范围" }));
      await waitFor(() => expect(save.disabled).toBe(false));
      fireEvent.click(save);
      await waitFor(() => expect(onSave).toHaveBeenCalledWith({ sync_scope: expect.objectContaining({ max_upload_mib: 256 }) }));
    } finally { cleanup(); }
  });
  it("keeps a deliberate MD download-only policy when other files change direction", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const view = render(
      <TaskSettingsPanel task={{ ...task, sync_mode: "bidirectional" }}
        onClose={vi.fn()} onDelete={vi.fn()} onSave={onSave} />
    );
    try {
      fireEvent.click(view.getByRole("button", { name: /^仅上传/ }));
      fireEvent.click(view.getByRole("button", { name: /保存更改/ }));
      await waitFor(() => expect(onSave).toHaveBeenCalledWith({ sync_mode: "upload_only" }));
    } finally {
      cleanup();
    }
  });
  it("keeps unknown scan totals and live elapsed time in settings", () => {
    const source = TASK_PAGE_SHOWCASE_STATUS.task_001;
    const runtimeView = describeSyncRuntime({ ...source, runtime: {
      ...source.runtime!, phase: "scanning_local", total: null, discovered: 42,
    } }, Date.now(), Date.now());
    const html = renderToStaticMarkup(<TaskSettingsPanel task={task} runtimeView={runtimeView}
      onClose={vi.fn()} onDelete={vi.fn()} onSave={vi.fn().mockResolvedValue(undefined)} />);
    expect(html).toContain("扫描本地");
    expect(html).toContain("已发现 42 项");
    expect(html).toContain("已用时间 1 分 34 秒");
    expect(html).not.toContain('role="progressbar"');
    expect(html).not.toContain("最近处理");
  });
  it("renders one coherent settings workflow with a single save action", () => {
    const html = renderToStaticMarkup(
      <TaskSettingsPanel
        task={task}
        onClose={vi.fn()}
        onDelete={vi.fn()}
        onSave={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    expect(html).toContain('data-task-settings-panel="true"');
    expect(html).toContain("任务设置");
    expect(html).toContain("内容流向");
    expect(html).toContain("写入方式");
    expect(html).toContain("删除联动");
    expect(html).toContain("变更摘要");
    expect(html).toContain("维护操作");
    expect(html).toContain("保存更改");
    expect(html).toContain("尚未修改");
    expect(html).toContain("grid-cols-[minmax(0,1fr)_272px]");
    expect(html).toContain('aria-label="关闭任务设置"');
    expect(html).toContain('aria-pressed="true"');
    expect(html).toContain("当前任务为仅下载，不会写入云端");
    expect((html.match(/disabled=""/g) || []).length).toBeGreaterThanOrEqual(1);
    expect((html.match(/保存更改/g) || [])).toHaveLength(1);
    expect(html).not.toContain(">应用<");
    expect(html).not.toContain("最近处理：0/0");
  });
});
