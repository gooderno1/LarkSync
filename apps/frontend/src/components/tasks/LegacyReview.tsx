import { useState } from "react";
import { confirm } from "../ui/confirm-dialog";
import { fileRequest, selection, primaryButton, surfaceButton, type FileContext } from "./workspaceApi";

type Report = {
  proof: string; current_hash: string | null; selected_hash: string; diff?: string; truncated?: boolean;
  can_upload: boolean; can_download: boolean; resources: number; resources_match: boolean;
  saved_path?: string; verified: boolean; transport_only?: boolean; projection_warning?: string;
};
type Action = "local" | "cloud" | "copy" | "verify";

export function LegacyReview(props: FileContext & { onDone: (message: string) => void }) {
  const [preview, setPreview] = useState<Report>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const matches = preview && !preview.projection_warning && (preview.transport_only || preview.current_hash === preview.selected_hash) && preview.resources_match;
  async function handle(action?: Action) {
    if (busy) return;
    setBusy(true);
    props.setBusy(true);
    setError("");
    try {
      if ((action === "local" || action === "cloud") && !await confirm({
        tone: "warning",
        title: action === "local" ? "下次同步时更新飞书在线文档？" : "用飞书内容更新本地文件？",
        description: props.file.path + "\n确认前会再次核对并保存两端副本。" +
          (action === "local" ? "同步会将本地 Markdown 转换为在线文档，排版和引用可能变化。" : "飞书转换稿会成为本地文件，原有排版和引用可能变化。"),
        confirmLabel: action === "local" ? "确认使用本地" : "确认采用飞书",
      })) return;
      const result = await fileRequest<Report>(props, "review", {
        ...selection(props.file), action, proof: action ? preview?.proof : undefined,
      });
      if (result.verified) {
        const title = action === "local" ? "已保存两端副本，下次同步将按本地内容更新原在线文档。" :
          action === "cloud" ? "本地文件已更新，原文已保留在本机历史中。" :
          result.transport_only ? "正文仅有换行或编码标记差异，资源一致，本地原文已保留。" : "已核对旧映射，两端内容一致。";
        props.onDone(title + (result.saved_path ? " 对照稿已保存到 " + result.saved_path : ""));
      } else setPreview(result);
    } catch (reason) {
      setPreview(undefined);
      setError(reason instanceof Error ? reason.message : "核对失败，请刷新后重试");
    } finally { setBusy(false); props.setBusy(false); }
  }

  return <section className="mb-5 space-y-3 rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs leading-5 text-amber-950">
    <h4 className="text-sm font-semibold">升级前建立的在线文档映射</h4>
    <p>自动写入和删除已暂停。核对会读取飞书内容和附件，生成临时 Markdown 对照稿。即使与本地一致，也无法证明升级前的原文完整。</p>
    <button type="button" className={surfaceButton} disabled={busy} onClick={() => void handle()}>核对旧映射</button>
    {busy && <span className="ml-3" role="status">正在核对，请稍候…</span>}
    {error && <p role="alert">{error}</p>}
    {preview && <>
      <p className="break-all">本地摘要 {preview.current_hash || "本地文件缺失"}<br />对照稿摘要 {preview.selected_hash}</p>
      {preview.projection_warning ? <p role="alert">{preview.projection_warning}。仅可另存对照稿，原文件和映射保持不变。</p> :
      <p>{preview.transport_only ? "正文仅有换行或编码标记差异，确认会保留本地原始字节" : matches ? "正文及资源一致" : "正文或资源有差异"}，对照稿中有 {preview.resources} 个资源文件。</p>}
      {preview.diff && <pre className="max-h-44 select-text overflow-auto rounded-lg bg-white p-3">{preview.diff}</pre>}
      {preview.truncated && <p>只显示部分差异，请另存后核对。</p>}
      {!preview.diff && !matches && <p>当前仅显示摘要，建议另存对照稿后核对全文与资源。</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className={primaryButton} disabled={busy} onClick={() => void handle("copy")}>另存对照稿</button>
        {matches && <button type="button" className={surfaceButton} disabled={busy} onClick={() => void handle("verify")}>确认一致</button>}
        {!matches && !preview.projection_warning && preview.can_upload && <button type="button" className={surfaceButton} disabled={busy} onClick={() => void handle("local")}>以本地为准</button>}
        {!matches && !preview.projection_warning && preview.can_download && <button type="button" className={surfaceButton} disabled={busy} onClick={() => void handle("cloud")}>采用飞书内容</button>}
      </div>
      {preview.saved_path && <p className="select-text break-all" role="status">对照稿已另存到 {preview.saved_path}</p>}
    </>}
  </section>;
}
