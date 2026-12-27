// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { FileWorkspace } from "./FileWorkspace";
import { ConfirmDialogProvider } from "../ui/confirm-dialog";

const binding = "a".repeat(64), proof = "b".repeat(64), id = "c".repeat(64);
const entry = "报告/核验.md";
const pin = {id, entry, mode:"workset", files:2, links:1, pdf_pages:1, total_bytes:573, created_at:1781000000};

function renderFiles(missing = false, deleted = false) {
  const calls: {op:string;body:Record<string,unknown>}[]=[];
  vi.stubGlobal("fetch",async (url:string,init:RequestInit) => {
    expect(new Headers(init.headers).get("X-LarkSync-Account-ID")).toBe("test-account");
    const op = url.split("?")[0].split("/").pop() || "";
    const body = JSON.parse(String(init.body || "{}"));
    calls.push({op,body});
    let result:unknown;
    if(op==="files") result={items:deleted?[]:[{path:entry,kind:"file",binding}],has_more:false};
    if(op==="versions") result={local:[],remote:[]};
    if(op==="references" || op==="verify-references") result={
      entry,proof,original:"confirmed",pdf_pages:1,complete:!missing,total_bytes:573,
      unresolved:missing?1:0,unsynced:0,external:0,nonstandard:0,duplicate_names:0,
      references:[{syntax:"markdown",source:entry,target:"证据.pdf",status:missing?"missing":"local",page:7,fragment:"page=7"}],
      members:[{path:entry,sha256:proof,baseline:"confirmed",cloud:op==="references"?"unknown":"same",size:50},
        {path:"证据.pdf",sha256:id,baseline:"confirmed",cloud:"unknown",size:523}],
    };
    if(op==="pin")result=pin;
    if(op==="pins")result=[pin];
    if(op==="recover")result={directory:"protected/recovered",entry,verified:2,references:1};
    return new Response(JSON.stringify(result));
  });
  render(<QueryClientProvider client={new QueryClient()}><FileWorkspace accountId="test-account" taskId="task" onClose={vi.fn()} /><ConfirmDialogProvider /></QueryClientProvider>);
  return calls;
}
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it("核验不会自动外联，确认固定携带整个工作集的摘要", async ()=>{
  const calls=renderFiles();
  fireEvent.click(await screen.findByText(entry));
  fireEvent.click(await screen.findByRole("button",{name:"引用与归档"}));
  await screen.findByText(/证据.pdf#page=7/);
  expect(calls.map(c=>c.op)).toEqual(["files","references"]);
  fireEvent.click(screen.getByRole("button",{name:"固定完整工作集"}));
  await screen.findByRole("alertdialog");
  expect(calls.some(c=>c.op==="pin")).toBe(false);
  fireEvent.click(screen.getByRole("button",{name:"确认固定"}));
  await screen.findByText(/已固定到本机/);
  expect(calls.map(c=>c.op)).toEqual(["files","references","pin"]);
  expect(calls.find(c=>c.op==="pin")?.body).toEqual({path:entry,binding,proof,mode:"workset"});
});

it("缺失引用只允许单独固定当前文件",async ()=>{
  renderFiles(true);
  fireEvent.click(await screen.findByText(entry));
  fireEvent.click(await screen.findByRole("button",{name:"引用与归档"}));
  const button=await screen.findByRole("button",{name:"固定完整工作集"});
  expect((button as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByRole("button",{name:"仅固定当前文件"})).toBeTruthy();
  expect(screen.getByText(/未找到文件/)).toBeTruthy();
});

it("映射被删除后仍可确认恢复到新目录",async ()=>{
  const calls=renderFiles(false,true);
  fireEvent.click(await screen.findByRole("button",{name:"本机归档"}));
  fireEvent.click(await screen.findByRole("button",{name:"恢复到新目录"}));
  await screen.findByRole("alertdialog");
  expect(calls.some(c=>c.op==="recover")).toBe(false);
  fireEvent.click(screen.getByRole("button",{name:"确认恢复"}));
  await screen.findByText(/protected\/recovered/);
  expect(calls.find(c=>c.op==="recover")?.body).toEqual({id});
  expect(calls.some(c=>c.op==="versions")).toBe(false);
});
