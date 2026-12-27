import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { confirm } from "../ui/confirm-dialog";
import { formatTimestamp } from "../../lib/formatters";
import { fileRequest, primaryButton, selection, surfaceButton, type FileContext } from "./workspaceApi";

type Choice = { source: "local" | "remote"; version: string };
type Version = Choice & { size?: number | null; edited_at?: number | null; action: string; deleted: boolean };
type Page = { local: Version[]; remote: Version[]; next_cursor?: string | null; warning?: string; can_restore: boolean };
type Preview = {
  current_hash: string | null; selected_hash: string; current_size: number | null;
  selected_size: number; diff: string | null; truncated: boolean;
};
function size(n?: number | null) { return n == null ? "大小未知" : n.toLocaleString() + " 字节"; }
function label(choice: Choice) {
  return choice.source === "local" ? "本机 " + choice.version.slice(0,12) : "飞书 " + choice.version;
}

export function FileHistory(props: FileContext) {
  const { accountId, taskId, file } = props;
  const [cursors, setCursors] = useState<string[]>([]);
  const [choice, setChoice] = useState<Choice>();
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [working, setWorking] = useState(false);
  const cursor = cursors[cursors.length - 1];
  const common = ["file-versions", accountId, taskId, file.binding];
  const query = useQuery({
    queryKey: [...common, "list", cursor],
    queryFn: ({ signal }) => fileRequest<Page>(props, "versions", { ...selection(file), cursor }, signal),
    retry: false, gcTime: 0, refetchOnWindowFocus: false,
  });
  const preview = useQuery({
    queryKey: [...common, "preview", choice?.source, choice?.version],
    queryFn: ({ signal }) => fileRequest<Preview>(props, "compare", { ...selection(file), choice }, signal),
    enabled: Boolean(choice), retry: false, gcTime: 0, refetchOnWindowFocus: false,
  });
  const data = query.data;
  const comparison = preview.data;
  const previewCard = useRef<HTMLElement>(null);
  useEffect(() => {
    if (comparison) previewCard.current?.scrollIntoView?.({ block: "nearest" });
  }, [comparison]);
  const identical = comparison && comparison.current_hash === comparison.selected_hash;
  function clear() { setChoice(undefined); setError(""); setNotice(""); }
  function changePage(next: string[]) { clear(); setCursors(next); }
  async function apply(inPlace: boolean) {
    if (!choice || !comparison || working) return;
    props.setBusy(true);
    setWorking(true);
    setError("");
    try {
      const request = { ...selection(file), choice, selected_hash: comparison.selected_hash };
      if (!inPlace) {
        const saved = await fileRequest<{path: string}>(props, "copy", request);
        setNotice("已另存到 " + saved.path);
        return;
      }
      if (!await confirm({
        title: "恢复本地和飞书原文件？", tone: "warning", confirmLabel: "确认恢复",
        description: file.path + "\n所选版本为 " + label(choice) + "。将保存当前本地内容，并在同一飞书文件中生成新版本。请先确认没有其他人正在编辑。" + (choice.source === "local" ? "\n本机副本按路径保存，请核对内容确属当前文件。" : ""),
      })) return;
      const result = await fileRequest<{version: string}>(props, "restore", { ...request, current_hash: comparison.current_hash });
      clear();
      setNotice("恢复完成，飞书新版本为 " + result.version);
      if (!cursor) void query.refetch();
      setCursors([]);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "操作未确认，请核对两端文件");
      if (inPlace) { setChoice(undefined); void query.refetch(); }
    } finally {
      setWorking(false);
      props.setBusy(false);
    }
  }

  function rows(title: string, items: Version[]) {
    return <section className="space-y-1">
      <h4 className="mb-1 font-semibold">{title}</h4>
      {!items.length && <p className="text-xs text-[#52657a]">暂无记录</p>}
      {items.map((row, i) => <div key={row.version + "-" + i} className="flex items-center justify-between gap-2 rounded-lg border border-[#e0e9f6] px-3 py-2">
        <div className="min-w-0 text-xs">
          <p className="break-all font-medium">{label(row)} · {row.action}</p>
          <p className="mt-1 text-[#52657a]">{formatTimestamp(row.edited_at)} · {size(row.size)}</p>
        </div>
        <button type="button" className={surfaceButton + " shrink-0"} disabled={working || row.deleted} onClick={() => {
          clear();
          if (choice?.source === row.source && choice.version === row.version) void preview.refetch();
          setChoice({ source: row.source, version: row.version });
        }}>{row.deleted ? "已删除" : "比较"}</button>
      </div>)}
    </section>;
  }

  return <div className="space-y-4">
    <div className="flex items-center justify-between gap-3">
      <p className="text-xs leading-5 text-[#52657a]">另存不会改变原文件。仅双向同步的普通文件可以恢复到原位置。</p>
      <button type="button" className={surfaceButton + " shrink-0"} disabled={working || query.isFetching} onClick={() => { clear(); void query.refetch(); }}>刷新</button>
    </div>
    {query.isFetching && <p role="status">正在查询版本…</p>}
    {data?.warning && <p className="rounded-lg bg-amber-50 p-3 text-xs leading-5 text-amber-900">{data.warning}</p>}
    {(query.error || preview.error || error) && <p role="alert" className="text-red-700">{error || query.error?.message || preview.error?.message}</p>}
    {notice && <p role="status" className="select-text break-all rounded-lg bg-emerald-50 p-3 text-emerald-900">{notice}</p>}
    {preview.isFetching && <p role="status">正在校验字节并比较…</p>}
    {choice && comparison && !preview.isFetching && !preview.error && <section ref={previewCard} className="space-y-2 rounded-xl border border-[#bfd3ee] bg-[#f6f9fd] p-3">
      <h4 className="break-all font-semibold">{label(choice)} · {identical ? "字节完全相同" : comparison.current_hash ? "内容有差异" : "本地文件缺失"}</h4>
      <div className="select-text space-y-1 break-all text-xs text-[#52657a]">
        <p>所选版本 · {size(comparison.selected_size)} · SHA-256 {comparison.selected_hash}</p>
        {comparison.current_hash && <p>当前本地 · {size(comparison.current_size)} · SHA-256 {comparison.current_hash}</p>}
      </div>
      {comparison.diff && <pre className="max-h-56 select-text overflow-auto rounded-lg bg-white p-3 text-xs">{comparison.diff}</pre>}
      {comparison.truncated && <p className="text-xs">仅显示部分差异，请另存后核对全文。</p>}
      <div className="flex flex-wrap gap-2">
        <button className={primaryButton} type="button" disabled={working} onClick={() => void apply(false)}>另存副本</button>
        {data?.can_restore && comparison.current_hash && !identical && comparison.selected_size > 0 &&
          <button className={surfaceButton} type="button" disabled={working} onClick={() => void apply(true)}>恢复到原文件</button>}
        {working && <span role="status" className="self-center text-xs">正在处理，请勿重复操作</span>}
      </div>
    </section>}
    {data && file.kind === "file" && <>
      {rows("飞书历史", data.remote)}
      {(cursor || data.next_cursor) && <div className="flex gap-2">
        <button className={surfaceButton} type="button" disabled={working || !cursor} onClick={() => changePage(cursors.slice(0,-1))}>较新版本</button>
        <button className={surfaceButton} type="button" disabled={working || !data.next_cursor || cursors.includes(data.next_cursor)} onClick={() => data.next_cursor && changePage([...cursors,data.next_cursor])}>更早版本</button>
      </div>}
    </>}
    {data && rows("本机保护副本", data.local)}
    {Boolean(data?.local.length) && <p className="text-xs leading-5 text-[#52657a]">本机副本按任务及路径保存。若文件曾被重命名或重新绑定，请先另存并核对来源，再决定是否恢复。</p>}
  </div>;
}
