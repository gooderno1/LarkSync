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
    fireEvent.click(await screen.findByRole("button",{name:"版本历史"}));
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
    fireEvent.click(await screen.findByRole("button",{name:"版本历史"}));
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

it("创建协作稿和切换原路径分别确认，使用刷新后的文件身份", async () => {
  const calls: Record<string, unknown>[] = [];
  let mode = 0;
  vi.stubGlobal("fetch", async (url: string, options: RequestInit) => {
    const req = JSON.parse(String(options.body || "{}"));
    let result: unknown;
    if (url.endsWith("/collaboration")) {
      calls.push(req);
      if (req.action === "create") mode = 1;
      if (req.action === "switch") mode = 2;
      result = { state: ["new","independent","online"][mode], partner: "试验（副本）.md",
        origin_hash: before, proof: String(mode).repeat(64), warnings: [], can_switch: mode===1, can_undo: mode===2 };
    } else if (url.endsWith("/versions")) result = {remote:[],local:[],can_restore:false};
    else result = {items:[{path:"试验.md",kind:mode===2?"docx":"file",binding:[binding,before,after][mode],pair_role:[null,"source","active"][mode]}]};
    return new Response(JSON.stringify(result));
  });
  render(<QueryClientProvider client={new QueryClient()}><FileWorkspace accountId="account" taskId="task" onClose={vi.fn()} /><ConfirmDialogProvider /></QueryClientProvider>);
  fireEvent.click(await screen.findByText("试验.md"));
  expect(calls).toHaveLength(0);
  fireEvent.click(await screen.findByRole("button",{name:"飞书协作"}));
  fireEvent.click(await screen.findByRole("button",{name:"创建独立协作副本"}));
  await screen.findByRole("alertdialog");
  expect(calls.some(c=>c.action)).toBe(false);
  fireEvent.click(screen.getByRole("button",{name:"确认创建"}));
  fireEvent.click(await screen.findByRole("button",{name:"切换为在线文档同步"}));
  await screen.findByRole("alertdialog");
  expect(calls.some(c=>c.action==="switch")).toBe(false);
  fireEvent.click(screen.getByRole("button",{name:"确认切换"}));
  await screen.findByRole("button",{name:"撤回切换"});
  expect(calls.filter(c=>c.action)).toEqual([
    {path:"试验.md",binding,action:"create",proof:"0".repeat(64)},
    {path:"试验.md",binding:before,action:"switch",proof:"1".repeat(64)},
  ]);
});

it.each([
  ["source", "解除关联", "确认解除", "detach"],
  ["undo_active", "取消本次撤回", "确认取消撤回", "cancel"],
  ["active", "找回本机保留原件", "确认找回", "recover"],
])("协作恢复入口 %s 必须明确确认并刷新状态", async (role,title,confirmLabel,action) => {
  const calls: string[] = [];
  let done = false;
  vi.stubGlobal("fetch", async (url: string, options: RequestInit) => {
    const req = JSON.parse(String(options.body || "{}"));
    let result: unknown;
    if (url.endsWith("/collaboration")) {
      calls.push(req.action || "preview");
      if (req.action) done = true;
      result = { state: role === "source" ? "independent" : role === "undo_active" ? "undoing" : "online",
        partner:"trial（副本）.md",origin_hash:before,proof:after,warnings:[],
        can_detach:role==="source",can_recover:role==="active" && !done,can_undo:role==="active" && done };
    } else if (url.endsWith("/versions")) result = {remote:[],local:[],can_restore:false};
    else result = {items:[{path:"trial.md",binding,kind:role==="source"?"file":"docx",pair_role:role}]};
    return new Response(JSON.stringify(result));
  });
  render(<QueryClientProvider client={new QueryClient()}><FileWorkspace accountId="account" taskId="task" onClose={vi.fn()} /><ConfirmDialogProvider /></QueryClientProvider>);
  fireEvent.click(await screen.findByText("trial.md"));
  fireEvent.click(await screen.findByRole("button",{name:"飞书协作"}));
  fireEvent.click(await screen.findByRole("button",{name:title}));
  await screen.findByRole("alertdialog");
  expect(calls).toEqual(["preview"]);
  fireEvent.click(screen.getByRole("button",{name:confirmLabel}));
  if (action==="recover") {
    await screen.findByRole("button",{name:"撤回切换"});
    expect(calls).toEqual(["preview",action,"preview"]);
  } else {
    await screen.findByText(action==="cancel"?/已取消撤回/:/已解除关联/);
    expect(calls).toEqual(["preview",action]);
  }
});

it("按核对进度筛选，多路径关系只能查看", async () => {
  const calls: string[] = [];
  vi.stubGlobal("fetch", async (path: string, options: RequestInit) => {
    expect(new Headers(options.headers).get("X-LarkSync-Account-ID")).toBe("account");
    expect(options.method || "GET").toBe("GET");
    calls.push(path);
    const shared = path.includes("review=shared");
    const result = {
      reviews: {waiting: 8, review_required: 3, identity_review: 2, failed: 1, shared: 1},
      items: shared ? [] : [{ path:"old.md", kind:"docx", review_pending:true, binding, review_result:"review_required" }],
      groups: shared ? [{kind:"sheet", paths:["direct.xlsx","alias.xlsx"]}] : [], has_more:false,
    };
    return new Response(JSON.stringify(result));
  });
  render(<QueryClientProvider client={new QueryClient()}><FileWorkspace accountId="account" taskId="task" onClose={vi.fn()} /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button",{name:"内容待核对 3"}));
  await waitFor(() => expect(calls.some(url=>url.includes("review=review_required"))).toBe(true));
  fireEvent.click(await screen.findByRole("button",{name:"多路径 1 组"}));
  expect(await screen.findByText("direct.xlsx")).toBeTruthy();
  expect(screen.getByText("alias.xlsx")).toBeTruthy();
  expect(screen.queryByRole("button",{name:"版本历史"})).toBeNull();
  expect(screen.queryByRole("button",{name:"核对旧映射"})).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:"全部文件"}));
  expect(await screen.findByText("old.md")).toBeTruthy();
});


it("内嵌表格只有预览时不把相同摘要当作可采用的证据", async () => {
  vi.stubGlobal("fetch", async (url: string) => {
    const result = url.endsWith("/review") ? {
      current_hash: before, selected_hash: before, resources: 0, resources_match: true,
      proof: binding, can_download: false, can_upload: false, projection_warning: "内嵌表格仅有预览",
    } : url.endsWith("/versions") ? {remote:[],local:[],can_restore:false} :
      {items:[{path:"preview.md",kind:"docx",binding,review_pending:true}]};
    return new Response(JSON.stringify(result));
  });
  render(<QueryClientProvider client={new QueryClient()}><FileWorkspace accountId="account" taskId="task" onClose={vi.fn()} /></QueryClientProvider>);
  fireEvent.click(await screen.findByText("preview.md"));
  fireEvent.click(await screen.findByRole("button",{name:"核对旧映射"}));
  await screen.findByText(/内嵌表格仅有预览/);
  expect(screen.queryByText("确认一致")).toBeNull();
  expect(screen.queryByText("以本地为准")).toBeNull();
  expect(screen.queryByText("采用飞书内容")).toBeNull();
  expect(screen.getByText("另存对照稿")).toBeTruthy();
});
