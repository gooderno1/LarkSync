import { useState } from "react";

import type { useScopePreview } from "../../hooks/useScopePreview";
import { DEFAULT_UPLOAD_MIB, MAX_SCOPE_ENTRIES, MAX_UPLOAD_MIB, type ScopeDraft } from "../../lib/syncScope";
import type { ScopeEntry, ScopePreview, SyncTask } from "../../types";
import { TaskEntryBrowser } from "./PathSyncRulesEditor";

const field = "h-8 min-w-0 rounded-lg border border-[#c9d8ec] bg-white px-2 text-xs text-[#334762] outline-none focus:border-[#3370ff]";
const button = "rounded-lg border border-[#c9d8ec] bg-white px-3 py-1.5 text-xs font-medium text-[#334762] hover:bg-[#eef5ff] disabled:opacity-50";

function ScopeList({ label, entries, onChange, task, placeholder, startDirectory }: {
  label: string;
  entries: ScopeEntry[];
  onChange: (entries: ScopeEntry[]) => void;
  task?: SyncTask;
  placeholder: string;
  startDirectory?: string;
}) {
  const [browsing, setBrowsing] = useState(false);
  const full = entries.length >= MAX_SCOPE_ENTRIES;
  const update = (index: number, patch: Partial<ScopeEntry>) =>
    onChange(entries.map((entry, i) => i === index ? { ...entry, ...patch } : entry));
  return (
    <div className="mt-2">
      <div className="flex flex-wrap items-center gap-2">
        <span className="flex-1 font-medium">{label}（{entries.length}）</span>
        {task && <button type="button" className={button} disabled={full} aria-expanded={browsing}
          onClick={() => setBrowsing(!browsing)}>{browsing ? "收起目录" : `浏览添加${label}`}</button>}
        <button type="button" className={button} disabled={full}
          onClick={() => onChange([...entries, { path: "", kind: "file" }])}>添加{label}</button>
      </div>
      {task && browsing && !full && <TaskEntryBrowser key={startDirectory} startDirectory={startDirectory} task={task} rules={task.path_sync_rules ?? []}
        onSelect={({ path, kind }) => { onChange([...entries, { path, kind }]); setBrowsing(false); }} />}
      <div className="max-h-52 overflow-y-auto">
        {entries.map((entry, index) => (
          <div key={index} className="mt-2 flex items-center gap-2">
            <select aria-label={`${label} ${index + 1} 的类型`} className={field} value={entry.kind}
              onChange={(event) => update(index, { kind: event.target.value as ScopeEntry["kind"] })}>
              <option value="file">单个文件</option>
              <option value="folder">文件夹及子项</option>
            </select>
            <input aria-label={`${label} ${index + 1} 的路径`} className={`${field} flex-1`}
              value={entry.path} placeholder={placeholder} title={entry.path}
              onChange={(event) => update(index, { path: event.target.value })} />
            <button type="button" aria-label={`移除${label} ${index + 1}`} className="shrink-0 text-[#52657a] hover:text-[#3370ff]"
              onClick={() => onChange(entries.filter((_, i) => i !== index))}>移除</button>
          </div>
        ))}
      </div>
      {full && <p className="mt-1 text-[#b45309]">已达到 {MAX_SCOPE_ENTRIES} 项上限。</p>}
    </div>
  );
}

const sampleGroups = [
  ["unavailable_reference", "引用待确认", true],
  ["oversized", "超出上限", true],
  ["unreadable", "读取失败", false],
  ["leaving", "不再上传的关联路径", false],
  ["bound", "已有云端关联", false],
  ["eligible", "符合上传规则", false],
  ["excluded", "已排除", false],
] as const;

function formatBytes(bytes: number) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KiB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
  return `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
}

export function ScopePreviewResult({ data }: { data: ScopePreview }) {
  return (
    <div className="mt-3 space-y-2 rounded-lg border border-[#d7e4f5] bg-[#f8fbff] p-3 text-xs leading-5 text-[#334762]">
      <p className="font-semibold">已扫描本地 {data.scanned_count} 项 · 单文件上限 {data.max_upload_mib} MiB</p>
      <dl className="grid grid-cols-2 gap-2">
        <div><dt className="text-[#52657a]">符合上传规则</dt><dd>{data.eligible_count} 项 · {formatBytes(data.eligible_bytes)}</dd></div>
        <div><dt className="text-[#52657a]">其中已关联云端</dt><dd>{data.bound_count} 项</dd></div>
        <div><dt className="text-[#52657a]">已排除</dt><dd>{data.excluded_count} 项</dd></div>
        <div><dt className="text-[#52657a]">超过上限</dt><dd>{data.oversized_count} 项 · {formatBytes(data.oversized_bytes)}</dd></div>
      </dl>
      <p className="text-[#52657a]">统计包含已同步文件。实际上传量取决于后续变更，调整范围不会释放云端空间。</p>
      <p className={data.leaving_count ? "text-[#b45309]" : ""}>已有 {data.leaving_count} 条关联路径不再上传，保留两端文件和关联。路径含历史映射，数量可能超过本地扫描数。</p>
      <p className={data.unavailable_reference_count ? "text-[#b45309]" : ""}>
        已检查选中 Markdown 的 {data.reference_count} 处本地引用，其中 {data.unavailable_reference_count} 处可能无法打开。
      </p>
      {data.unreadable_count > 0 && <p className="text-[#b45309]">有 {data.unreadable_count} 项无法读取，预览可能不完整。</p>}
      {data.truncated && <p className="text-[#52657a]">样例仅展示部分路径。</p>}
      {sampleGroups.map(([reason, label, expanded]) => {
        const items = data.items.filter((item) => item.reason === reason);
        if (!items.length) return null;
        return (
          <details key={reason} open={expanded}>
            <summary className="cursor-pointer font-medium text-[#3370ff]">{label} · {items.length} 条样例</summary>
            <ul className="mt-1 max-h-32 divide-y divide-[#d7e4f5] overflow-y-auto">
              {items.map((item, i) => (
                <li key={i} className="flex items-start gap-2 py-1">
                  <span className="min-w-0 flex-1 break-all">{item.source_path && `${item.source_path} → `}{item.path}</span>
                  {reason !== "unavailable_reference" && reason !== "unreadable" &&
                    <span className="shrink-0">{formatBytes(item.size_bytes)}</span>}
                </li>
              ))}
            </ul>
          </details>
        );
      })}
    </div>
  );
}

type EditorProps = {
  task?: SyncTask;
  draft: ScopeDraft;
  onChange: (scope: ScopeDraft) => void;
  preview: ReturnType<typeof useScopePreview>;
  defaultLimit?: number;
  required: boolean;
  disabled?: boolean;
};

export function SyncScopeEditor({ task, draft, onChange, preview, defaultLimit = DEFAULT_UPLOAD_MIB, required, disabled }: EditorProps) {
  const [choosingRoot, setChoosingRoot] = useState(false);
  const update = (patch: Partial<ScopeDraft>) => onChange({ ...draft, ...patch });
  const selected = draft.mode === "selected";
  const selectMode = (mode: ScopeDraft["mode"]) => {
    if (mode === draft.mode) return;
    // 返回全部内容时，不提交用户尚未填完且已隐藏的路径。
    if (mode === "all") {
      const saved = task?.sync_scope;
      update({ mode, root: saved?.root ?? "", included: saved?.included ?? [] });
    } else {
      update({ mode });
    }
  };
  return (
    <fieldset disabled={disabled} className="min-w-0 space-y-3 py-3 text-xs leading-5 text-[#334762]" data-sync-scope="true">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold text-[#102033]">同步范围与上传上限</h4>
        <div role="group" aria-label="同步范围" className="inline-flex rounded-lg bg-[#edf3fb] p-1">
          {(["all", "selected"] as const).map((mode) => (
            <button type="button" key={mode} aria-pressed={draft.mode === mode}
              className="rounded-md px-3 py-1 font-medium aria-pressed:bg-white aria-pressed:text-[#2456d6] aria-pressed:shadow-sm"
              onClick={() => selectMode(mode)}>{mode === "all" ? "全部内容" : "仅选定内容"}</button>
          ))}
        </div>
      </div>
      {task?.sync_scope_error && <p role="alert" className="rounded-lg bg-[#fff1f2] p-2 text-[#be123c]">
        {task.sync_scope_error}。请重新指定范围并预览，保存后任务保持暂停。
      </p>}
      {selected && (
        <div className="rounded-lg border border-[#d7e4f5] bg-[#f8fbff] p-3">
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex flex-1 items-center gap-2">限定子目录
              <input className={`${field} flex-1`} value={draft.root} placeholder="留空则限制整个任务"
                onChange={(event) => update({ root: event.target.value })} />
            </label>
            {task && <button type="button" className={button} aria-expanded={choosingRoot}
              onClick={() => setChoosingRoot(!choosingRoot)}>{choosingRoot ? "收起目录" : "选择子目录"}</button>}
          </div>
          {task && choosingRoot && <TaskEntryBrowser task={task} rules={task.path_sync_rules ?? []} foldersOnly
            onSelect={({ path }) => { update({ root: path }); setChoosingRoot(false); }} />}
          <p className="mt-1 text-[#52657a]">所有路径相对任务根目录填写。限定目录外沿用原规则，目录内仅同步下列内容。选中文件夹会包含以后新增的文件。</p>
          <p className="mt-1 text-[#52657a]">即使已开启删除联动，限定区域及其上级目录也不会联动删除。</p>
          <p className="mt-1 text-[#52657a]">要持续同步最新版，请选定固定的发布目录或文件。移动或改名后需要重新选择。</p>
          <ScopeList label="同步项" task={task} startDirectory={draft.root} entries={draft.included} onChange={(included) => update({ included })}
            placeholder={`${draft.root.trim() || "项目"}/正式版/报告.pdf`} />
          {!draft.included.length && <p className="mt-2 font-medium text-[#b45309]">未选中任何内容，{draft.root.trim() ? "限定子目录" : "整个任务"}将停止同步。</p>}
        </div>
      )}
      <div>
        <div className="flex flex-wrap items-center gap-3">
          <span className="font-medium">单文件上传上限</span>
          <span className="text-[#52657a]">全局 {defaultLimit} MiB</span>
          <label className="inline-flex items-center gap-1.5">
            <input type="checkbox" checked={draft.max_upload_mib !== null}
              onChange={(event) => update({ max_upload_mib: event.target.checked ? String(defaultLimit) : null })} />
            自定义上传上限
          </label>
          {draft.max_upload_mib !== null && <label className="inline-flex items-center gap-1">
            <input aria-label="单文件上传上限" type="number" min={1} max={MAX_UPLOAD_MIB} step={1}
              className={`${field} w-24`} value={draft.max_upload_mib} onChange={(event) => update({ max_upload_mib: event.target.value })} />
            MiB
          </label>}
        </div>
        <p className="mt-1 text-[#52657a]">上限适用于整个任务。超出上限的文件跳过上传，下载不受大小限制。退出同步不会删除本地或云端文件。</p>
        <details className="mt-1" open={draft.size_exempt.length > 0 || undefined}>
          <summary className="cursor-pointer font-medium text-[#3370ff]">大小例外（{draft.size_exempt.length}）</summary>
          <p className="mt-1 text-[#52657a]">例外仅跳过大小检查，仍遵守同步范围、方向和忽略规则。路径相对任务根目录填写。</p>
          <ScopeList label="例外项" task={task} entries={draft.size_exempt} placeholder="项目/原件.pdf"
            onChange={(size_exempt) => update({ size_exempt })} />
        </details>
      </div>
      <div aria-live="polite">
        <div className="flex flex-wrap items-center gap-2">
          <button className={button} type="button" disabled={preview.busy} onClick={() => void preview.run()}>
            {preview.busy ? "正在扫描…" : "预览范围"}
          </button>
          <span className={required && !preview.data ? "text-[#b45309]" : "text-[#52657a]"}>
            {required && !preview.data ? "请先预览当前范围，再保存。" : "仅检查本地文件和已有记录，不执行同步。"}
          </span>
        </div>
        {preview.error && <p role="alert" className="mt-1 text-[#be123c]">{preview.error}</p>}
        {preview.data && <ScopePreviewResult data={preview.data} />}
      </div>
    </fieldset>
  );
}
