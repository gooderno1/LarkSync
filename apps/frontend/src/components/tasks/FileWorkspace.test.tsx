// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FileWorkspace } from "./FileWorkspace";
import { ConfirmDialogProvider } from "../ui/confirm-dialog";

const version = "9007199254740993123";
const binding = "b".repeat(64);
const before = "a".repeat(64);
const after = "e".repeat(64);

function setup(kind = "file") {
  const requests: {path: string; body: Record<string, unknown>}[] = [];
  vi.stubGlobal("fetch", async (path: string, options: RequestInit) => {
    expect(new Headers(options.headers).get("X-LarkSync-Account-ID")).toBe("account");
    const body = JSON.parse(String(options.body || "{}"));
    requests.push({ path, body });
    const row = { version, source: kind === "file" ? "remote" : "local", size: 22, action: "上传" };
    let result: unknown = { items: [{ path: "draft.md", kind, binding }], has_more: false };
    if (path.endsWith("/versions")) result = {
      remote: kind === "file" ? [row] : [], local: kind === "file" ? [] : [row],
      can_restore: kind === "file",
    };
    if (path.endsWith("/compare")) result = { current_hash: before, selected_hash: after, current_size: 33, selected_size: 22, diff: "-old\n+new" };
    if (path.endsWith("/copy")) result = { path: "outside/draft.md" };
    if (path.endsWith("/restore")) result = { version: "42" };
    return new Response(JSON.stringify(result), { status: 200 });
  });
  render(<QueryClientProvider client={new QueryClient()}><FileWorkspace accountId="account" taskId="task" onClose={vi.fn()} /><ConfirmDialogProvider /></QueryClientProvider>);
  return requests;
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("文件工作区", () => {
  it("先查看再另存，恢复原文件必须单独确认且携带完整版本号与双侧哈希", async () => {
    const requests = setup();
    fireEvent.click(await screen.findByText("draft.md"));
    fireEvent.click(await screen.findByRole("button", {name: "比较"}));
    expect((await screen.findByText(/-old/)).textContent).toContain("+new");
    fireEvent.click(screen.getByRole("button",{name:"另存副本"}));
    await screen.findByText(/outside\/draft.md/);
    expect(requests.some(x => x.path.endsWith("/restore"))).toBe(false);
    fireEvent.click(screen.getByRole("button",{name:"恢复到原文件"}));
    await screen.findByRole("alertdialog");
    expect(requests.some(x => x.path.endsWith("/restore"))).toBe(false);
    fireEvent.click(screen.getByRole("button",{name:"确认恢复"}));
    await waitFor(() => expect(requests.find(x => x.path.endsWith("/restore"))?.body).toEqual({
      path:"draft.md", binding, choice: {source:"remote",version}, selected_hash:after, current_hash:before,
    }));
    await screen.findByText(/恢复完成/);
  });

  it("在线文档副本不显示原位覆盖", async () => {
    setup("docx");
    fireEvent.click(await screen.findByText("draft.md"));
    fireEvent.click(await screen.findByRole("button", {name:"比较"}));
    await screen.findByRole("button",{name:"另存副本"});
    expect(screen.queryByText("恢复到原文件")).toBeNull();
  });
});

it("旧文档先核对差异，只提供同步方向允许的选择", async () => {
  const calls: string[] = [];
  vi.stubGlobal("fetch", async (url: string, options: RequestInit) => {
    const req = JSON.parse(String(options.body || "{}"));
    calls.push(req.action || url);
    const result = url.endsWith("/review") ? {
      current_hash: before, selected_hash: after, resources: 0, resources_match: true,
      proof: binding, can_download: true, can_upload: false, diff: "-online\n+offline",
      saved_path: req.action ? "saved/legacy.md" : undefined, verified: false,
    } : url.endsWith("/versions") ? {remote:[],local:[],can_restore:false} :
      {items:[{path:"legacy.md",kind:"docx",binding,review_pending:true}]};
    return new Response(JSON.stringify(result));
  });
  render(<QueryClientProvider client={new QueryClient()}><FileWorkspace accountId="account" taskId="task" onClose={vi.fn()} /><ConfirmDialogProvider /></QueryClientProvider>);
  fireEvent.click(await screen.findByText("legacy.md"));
  fireEvent.click(await screen.findByRole("button",{name:"核对旧映射"}));
  await screen.findByText(/-online/);
  expect(screen.queryByText("以本地为准")).toBeNull();
  expect(screen.getByText("采用飞书内容")).toBeTruthy();
  fireEvent.click(screen.getByRole("button",{name:"另存对照稿"}));
  await screen.findByText(/saved\/legacy.md/);
  expect(calls.includes("copy")).toBe(true);
  expect(calls.includes("cloud")).toBe(false);
});
