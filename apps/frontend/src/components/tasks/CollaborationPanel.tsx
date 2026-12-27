import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { confirm } from "../ui/confirm-dialog";
import { fileRequest, selection, primaryButton, surfaceButton, type FileContext } from "./workspaceApi";

type Report = {
  state: "new" | "independent" | "online" | "creating" | "undoing";
  partner: string; origin_hash: string; proof: string;
  can_switch: boolean; can_undo: boolean; can_detach?: boolean; can_recover?: boolean; warnings: string[];
  different: boolean; diff?: string; truncated?: boolean;
};
type Action = "create" | "switch" | "undo" | "resume" | "cancel" | "detach" | "recover";
const labels = {
  detach: ["解除关联", "确认解除", "停止跟踪两份文件的协作关系。两份文件都保留，恢复各自的同步和删除规则。未核对的在线文档会暂停写入。"],
  cancel: ["取消本次撤回", "确认取消撤回", "使用中断前的本机历史恢复两份文件，继续使用在线文档同步。飞书上的新改动需要重新同步。"],
  recover: ["找回本机保留原件", "确认找回", "将已核对的转换来源版本放回缺失的副本路径。不会写入飞书，也不会覆盖现有文件。"],
  create: ["创建独立协作副本", "确认创建", "在同一飞书目录导入新的在线文档。原件继续独立同步，副本有自己的分享链接，并遵循所在文件夹的权限。排版、图片、附件和链接可能变化。"],
  switch: ["切换为在线文档同步", "确认切换", "原路径将与在线文档双向同步。原始 Markdown 和原分享链接保留在转换前的版本，本机副本路径用于保留原件。"],
  undo: ["撤回切换", "确认撤回", "原路径恢复为 Markdown 原件。协作期间的内容将保存在副本路径，继续与在线文档同步。两份文件均先保存本地历史。"],
  resume: ["继续未完成的操作", "确认继续", "再次核验两端文件，完成上次中断的本地映射调整。不会创建新的飞书文档。"],
};
const states: Record<Report["state"], string> = {
  new: "从原件创建协作稿", independent: "原件与协作稿各自同步", online: "原路径已同步在线文档",
  creating: "协作副本等待写入", undoing: "正在撤回切换",
};

export function CollaborationPanel(props: FileContext & { refresh: (outcome?: string) => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const query = useQuery({
    queryKey: ["collaboration", props.accountId, props.taskId, props.file.binding],
    queryFn: ({ signal }) => fileRequest<Report>(props, "collaboration", selection(props.file), signal),
    gcTime: 0, retry: false, refetchOnWindowFocus: false,
  });
  const report = query.data;
  async function apply(action: Action) {
    if (!report || busy) return;
    setBusy(true);
    props.setBusy(true);
    setError("");
    try {
      const [title, confirmLabel, message] = labels[action];
      if (!await confirm({
        title: title + "？", confirmLabel, tone: "warning",
        description: [props.file.path, report.partner, message, ...report.warnings].join("\n"),
      })) return;
      await fileRequest<Report>(props, "collaboration", {
        ...selection(props.file), action, proof: report.proof,
      });
      await props.refresh(action === "detach" ? "已解除关联，两份文件分别管理。未完成核对的在线文档可在文件列表中单独处理。" :
        action === "cancel" ? "已取消撤回，本地文件已恢复。请重新同步飞书的后续修改。" : undefined);
      if (action === "recover") await query.refetch();
    } catch (e) {
      setError(e instanceof Error ? e.message : "未确认操作，请先查看最新文件关系。");
    } finally { setBusy(false); props.setBusy(false); }
  }
  const action: Action | undefined = report?.can_recover ? "recover" : report?.state === "new" ? "create" : report?.can_switch ? "switch" :
    report?.can_undo ? "undo" : report?.state === "creating" || report?.state === "undoing" ? "resume" : undefined;

  return <section className="space-y-4 text-xs leading-5 text-[#34475f]">
    {query.isFetching && <p role="status">正在核对飞书原件和文件映射…</p>}
    {(error || query.error) && <p role="alert" className="rounded-lg bg-amber-50 p-3 text-amber-900">{error || query.error?.message}</p>}
    {report && <>
      <div className="space-y-2 rounded-xl border border-[#d7e4f5] bg-[#f6f9fd] p-4">
        <h4 className="text-sm font-semibold text-[#102033]">{states[report.state]}</h4>
        <p className="break-all">原路径 {props.file.path}<br />副本路径 {report.partner}</p>
        {report.state === "new" && <p>导入同一飞书目录后，两个文件各有自己的版本和分享链接。协作修改不会自动合并回原件。</p>}
        {report.state === "online" && <p>旧分享链接仍指向保留的原始 Markdown。请使用新在线文档的链接开展协作，保留原件路径已暂停同步。</p>}
        {report.can_switch && <p>正文已核对，允许切换。切换后原路径与在线文档同步，副本路径保留转换前的原件。</p>}
        <details><summary className="cursor-pointer text-[#2456d6]">来源版本摘要</summary><code className="select-text break-all">SHA-256 {report.origin_hash}</code></details>
      </div>
      {report.warnings.map(w => <p key={w} className="rounded-lg bg-amber-50 p-3 text-amber-950">{w}</p>)}
      {report.diff && <pre className="max-h-52 select-text overflow-auto rounded-lg bg-[#f6f9fd] p-3">{report.diff}</pre>}
      {report.truncated && <p>差异只展示前一部分，请核对完整文件。</p>}
      {report.different && !report.diff && <p>字节有差异，请分别打开两份文件核对。</p>}
    </>}
    <div className="flex flex-wrap gap-2">
      {action && !error && !query.error && <button type="button" className={primaryButton} disabled={busy || query.isFetching} onClick={() => void apply(action)}>{labels[action][0]}</button>}
      {report?.can_detach && !error && <button type="button" className={surfaceButton} disabled={busy || query.isFetching} onClick={() => void apply("detach")}>解除关联</button>}
      {report?.state === "undoing" && !error && <button type="button" className={surfaceButton} disabled={busy || query.isFetching} onClick={() => void apply("cancel")}>取消本次撤回</button>}
      <button type="button" className={surfaceButton} disabled={busy || query.isFetching} onClick={() => void props.refresh().then(() => { setError(""); void query.refetch(); })}>刷新核对</button>
      {busy && <span role="status">正在处理，请稍候…</span>}
    </div>
  </section>;
}
