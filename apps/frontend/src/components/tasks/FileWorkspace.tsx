import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { apiFetchForAccount } from "../../lib/api";
import { CollaborationPanel } from "./CollaborationPanel";
import { LegacyReview } from "./LegacyReview";
import { FileWorksets, PinnedFiles } from "./FileWorksets";
import { FileHistory } from "./FileHistory";
import { surfaceButton, type WorkspaceFile, type WorkspaceScope } from "./workspaceApi";

type Props = WorkspaceScope & { onClose: () => void };
const pageSize = 30;
const reviewLabels = {
  waiting: "等待自动核对", review_required: "内容待核对", identity_review: "保护性拦截",
  failed: "读取失败", shared: "多路径",
} as const;
type ReviewFilter = keyof typeof reviewLabels;
type FilePage = {
  items: WorkspaceFile[];
  has_more: boolean;
  reviews?: Record<ReviewFilter, number>;
  groups?: {kind: string; paths: string[]}[];
};

export function FileWorkspace({ accountId, taskId, onClose }: Props) {
  const [search, setSearch] = useState("");
  const [q, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [pending, setPending] = useState(false);
  const [review, setReview] = useState<ReviewFilter | "">("");
  const [result, setResult] = useState("");
  const [tool, setTool] = useState<"overview" | "history" | "collaboration" | "worksets" | "pins">("overview");
  const [selected, setSelected] = useState<WorkspaceFile>();
  const [busy, setBusy] = useState(false);
  const dialog = useRef<HTMLDivElement>(null);
  const control = useRef({ busy, onClose });
  control.current = { busy, onClose };
  const list = useQuery({
    queryKey: ["workspace", accountId, taskId, q, offset, pending, review],
    queryFn: ({ signal }) => apiFetchForAccount<FilePage>(
      `/sync/tasks/${encodeURIComponent(taskId)}/files?q=${encodeURIComponent(q)}&limit=${pageSize}&offset=${offset}&pending=${pending}&review=${review}`, accountId, { signal }),
    enabled: Boolean(accountId), retry: false, refetchOnWindowFocus: false, gcTime: 0,
  });
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    dialog.current?.querySelector("input")?.focus();
    function handle(event: KeyboardEvent) {
      if (document.querySelector("[data-confirm-dialog]")) return;
      if (event.key === "Escape" && !control.current.busy) control.current.onClose();
      if (event.key !== "Tab") return;
      const targets = dialog.current?.querySelectorAll<HTMLElement>("button:enabled, input:enabled, select:enabled, a[href]");
      if (!targets?.length) return;
      const first = targets[0], last = targets[targets.length - 1];
      if (document.activeElement === (event.shiftKey ? first : last)) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
      }
    }
    document.addEventListener("keydown", handle);
    return () => { document.removeEventListener("keydown", handle); previous?.focus(); };
  }, []);
  const canCollaborate = selected && !selected.review_pending && !selected.via_shortcut && /\.md$/i.test(selected.path) &&
    ((!selected.pair_role && selected.kind === "file") || ["source", "active", "creating", "undo_active"].includes(selected.pair_role || ""));
  const refresh = async (outcome?: string) => {
    const fresh = await list.refetch();
    if (outcome) {
      setSelected(undefined);
      setResult(outcome);
      setTool("history");
      return;
    }
    setSelected(fresh.data?.items.find(row => row.path === selected?.path));
  };
  const openPins = () => { setTool("pins"); setSelected(undefined); setResult(""); };
  const paginate = (value: number) => { setSelected(undefined); setOffset(value); };
  const filter = (value: ReviewFilter | "", onlyPending = false) => {
    paginate(0); setReview(value); setPending(onlyPending); setTool("overview"); setResult("");
  };
  const counts = list.data?.reviews;
  return createPortal(
    <div className="fixed inset-0 z-50 grid place-items-center bg-[#102033]/35 p-4 backdrop-blur-sm">
      <div ref={dialog} role="dialog" aria-modal="true" aria-labelledby="workspace-title" className="flex [color-scheme:light] h-[min(760px,90vh)] w-full max-w-[1100px] flex-col overflow-hidden rounded-2xl bg-white text-sm text-[#102033] shadow-xl">
        <header className="flex items-center justify-between border-b border-[#d7e4f5] px-5 py-4">
          <h2 id="workspace-title" className="font-semibold">文件与版本</h2>
          <div className="flex flex-wrap gap-2">
            <button type="button" className={surfaceButton + " aria-pressed:bg-[#e7f0ff]"} aria-pressed={tool === "pins"} disabled={busy} onClick={openPins}>本机归档</button>
            <button type="button" className={surfaceButton} disabled={busy} onClick={onClose}>关闭</button>
          </div>
        </header>
        {(review || (counts && Object.values(counts).some(n => n > 0))) && (
          <section aria-label="历史核对进度" className="border-b border-[#d7e4f5] bg-[#f6f9fd] px-4 py-3 text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <strong className="mr-1">历史核对</strong>
              <button type="button" disabled={busy} aria-pressed={!review && !pending}
                className={surfaceButton + " aria-pressed:bg-[#e7f0ff]"} onClick={() => filter("")}>全部文件</button>
              {(Object.keys(reviewLabels) as ReviewFilter[]).map(key => (
                <button type="button" key={key} disabled={busy || (!counts?.[key] && review !== key)}
                  aria-pressed={review === key} className={surfaceButton + " aria-pressed:bg-[#e7f0ff]"}
                  onClick={() => filter(key)}>{reviewLabels[key]} {counts?.[key] ?? "…"}{key === "shared" && " 组"}</button>
              ))}
              <button type="button" className="ml-auto text-[#2456d6] hover:underline" disabled={busy || list.isFetching}
                onClick={() => { setSelected(undefined); void list.refetch(); }}>刷新进度</button>
            </div>
            <p className="mt-2 leading-5 text-[#52657a]">已启用的任务按计划分批核对。正文和资源一致的文件会自动退出待核对列表。有差异或无法完整转换时保留两端，读取失败会重试。</p>
          </section>
        )}
        <div className="grid min-h-0 flex-1 grid-rows-[minmax(140px,36%)_1fr] sm:grid-cols-[minmax(230px,30%)_1fr] sm:grid-rows-1">
          <aside className="flex min-h-0 flex-col gap-3 border-r border-[#d7e4f5] bg-[#f6f9fd] p-3">
            <form className="flex gap-2" onSubmit={(event) => { event.preventDefault(); if (!busy) { paginate(0); setQuery(search.trim()); if (q === search.trim() && !offset) void list.refetch(); } }}>
              <input className="min-w-0 flex-1 rounded-lg border border-[#d7e4f5] bg-white px-2 py-2 text-xs text-[#102033] placeholder:text-[#52657a] focus:border-[#3370ff] focus:outline-none" placeholder="输入文件名或路径" aria-label="搜索已同步文件" maxLength={512} value={search} disabled={busy} onChange={e => setSearch(e.target.value)} />
              <button className={surfaceButton} disabled={busy}>查找</button>
            </form>
            <label className="flex items-center gap-2 text-xs text-[#52657a]"><input type="checkbox" className="accent-[#3370ff]" disabled={busy} checked={pending} onChange={e => filter("", e.target.checked)} />只看升级后待核对的文件</label>
            <div className="min-h-0 flex-1 space-y-1 overflow-y-auto">
              {list.isFetching && <p role="status">正在读取文件…</p>}
              {list.error && <p role="alert">{list.error.message}</p>}
              {review === "shared" && <p className="px-2 text-xs leading-5 text-[#52657a]">右侧按组列出指向同一飞书对象的路径，可按任一路径查找。</p>}
              {review !== "shared" && list.data?.items.length === 0 && <p className="p-2 text-xs text-[#52657a]">没有匹配的已同步文件</p>}
              {list.data?.items.map(row =>
                <button type="button" className="block w-full rounded-lg border border-transparent p-2 text-left hover:bg-white aria-pressed:border-[#bfd3ee] aria-pressed:bg-white" key={row.binding} aria-pressed={selected?.binding === row.binding} disabled={busy} onClick={() => { setResult(""); setTool("overview"); setSelected(row); }}>
                  <span className="block break-all font-medium">{row.path}</span>
                  <span className="text-xs text-[#52657a]">{row.kind === "file" ? "普通文件" : "在线文档"}{row.via_shortcut && " · 快捷方式只读"}{row.pair_role === "retained" && " · 保留原件"}{row.pair_role === "copy" && " · 独立协作稿"}{row.pair_role === "active" && " · 协作中"}{row.review_pending && <strong className="ml-2 text-amber-700">{reviewLabels[row.review_result || "waiting"]}</strong>}</span>
                </button>)}
            </div>
            {(offset > 0 || list.data?.has_more) && <div className="flex justify-between">
              <button type="button" className={surfaceButton} disabled={busy || offset === 0} onClick={() => paginate(offset-pageSize)}>上一页</button>
              <button type="button" className={surfaceButton} disabled={busy || !list.data?.has_more} onClick={() => paginate(offset+pageSize)}>下一页</button>
            </div>}
          </aside>
          <section className="min-w-0 overflow-y-auto px-5 py-4">
            {tool === "pins" ? <PinnedFiles accountId={accountId} taskId={taskId} setBusy={setBusy} /> :
            review === "shared" ? <section>
              <h3 className="font-semibold">同一飞书对象的多条本地路径</h3>
              <p className="my-3 text-xs leading-5 text-[#52657a]">这里仅展示现有映射。同步时会核对实际目录和对象，无法唯一确定时保留所有路径。多条映射本身不能证明内容相同。</p>
              {list.data?.groups?.map(group =>
                <ul key={group.paths[0]} className="mb-3 list-inside list-disc space-y-2 rounded-xl border border-[#d7e4f5] bg-[#f6f9fd] p-3 text-xs">
                  {group.paths.map(path => <li key={path} className="select-text break-all">{path}</li>)}
                </ul>
              )}
              {list.data?.groups?.length === 0 && <p>没有匹配的多路径映射</p>}
            </section> : selected ? <div key={selected.binding}>
              <h3 className="mb-4 break-all font-semibold">{selected.path}</h3>
              <nav aria-label="文件操作" className="mb-4 flex flex-wrap gap-2 border-b border-[#d7e4f5] pb-3">
                <button type="button" className={surfaceButton + " aria-pressed:bg-[#e7f0ff] aria-pressed:text-[#2456d6]"} disabled={busy} aria-pressed={tool === "history"} onClick={() => setTool("history")}>版本历史</button>
                {canCollaborate && <button type="button" className={surfaceButton + " aria-pressed:bg-[#e7f0ff] aria-pressed:text-[#2456d6]"} disabled={busy} aria-pressed={tool === "collaboration"} onClick={() => setTool("collaboration")}>飞书协作</button>}
                <button type="button" className={surfaceButton + " aria-pressed:bg-[#e7f0ff] aria-pressed:text-[#2456d6]"} disabled={busy} aria-pressed={tool === "worksets"} onClick={() => setTool("worksets")}>引用与归档</button>
              </nav>
              {tool === "worksets" ? <FileWorksets file={selected} accountId={accountId} taskId={taskId} setBusy={setBusy} openPins={openPins} /> :
                tool === "collaboration" && canCollaborate ?
                <CollaborationPanel file={selected} accountId={accountId} taskId={taskId} setBusy={setBusy} refresh={refresh} /> : <>
              {selected.pair_role === "retained" && <p className="mb-3 text-xs">原件和旧分享链接已保留。请从原路径的「飞书协作」撤回切换。</p>}
              {selected.review_pending && <LegacyReview accountId={accountId} taskId={taskId} file={selected} setBusy={setBusy} onDone={message => { setSelected(undefined); setResult(message); void list.refetch(); }} />}
              {tool === "history" ? <FileHistory accountId={accountId} taskId={taskId} file={selected} setBusy={setBusy} /> :
                <section className="space-y-2 rounded-xl border border-[#d7e4f5] bg-[#f6f9fd] p-4 text-xs leading-5 text-[#34475f]">
                  <h4 className="text-sm font-semibold">{selected.kind === "file" ? "普通文件" : "飞书在线文档的本地副本"}</h4>
                  <p>「引用与归档」可以离线核验本地内容、固定当前文件或完整工作集。</p>
                  <p>「版本历史」可查看本机保护副本{selected.kind === "file" && "，同时读取飞书的历史版本"}。</p>
                  {canCollaborate && <p>「飞书协作」会联网核对文件。创建、切换和撤回都需要确认。</p>}
                </section>}
              </>}
            </div> : <div className="flex h-full flex-col items-center justify-center gap-2 text-center">
              {result && <p className="mb-4 select-text break-all rounded-lg bg-emerald-50 p-3 text-emerald-900" role="status">{result}</p>}
              <strong>选择一个已同步的文件</strong>
              <p className="max-w-sm text-xs leading-5 text-[#52657a]">比较本机与历史版本，或将旧版另存到同步目录外。飞书历史记录的可用范围取决于账号权限和保留期限。</p>
            </div>}
          </section>
        </div>
      </div>
    </div>, document.body,
  );
}
