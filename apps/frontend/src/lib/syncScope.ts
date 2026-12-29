import type { ScopeEntry, SyncScope } from "../types";
import { normalizeRulePath } from "./pathSyncRules";

export const DEFAULT_UPLOAD_MIB = 256;
export const MAX_UPLOAD_MIB = 1048576;
export const MAX_SCOPE_ENTRIES = 2048;
export type ScopeDraft = Omit<SyncScope, "max_upload_mib"> & { max_upload_mib: string | null };

export function createScopeDraft(scope?: SyncScope | null): ScopeDraft {
  return {
    mode: scope?.mode ?? "all",
    root: scope?.root ?? "",
    included: (scope?.included ?? []).map(({ path, kind }) => ({ path, kind })),
    max_upload_mib: scope?.max_upload_mib == null ? null : String(scope.max_upload_mib),
    size_exempt: (scope?.size_exempt ?? []).map(({ path, kind }) => ({ path, kind })),
  };
}

export function scopesEqual(a: ScopeDraft, b: ScopeDraft) {
  return a.mode === b.mode && a.root === b.root && a.max_upload_mib === b.max_upload_mib &&
    JSON.stringify(a.included) === JSON.stringify(b.included) &&
    JSON.stringify(a.size_exempt) === JSON.stringify(b.size_exempt);
}

export function parseUploadLimit(value: string): number {
  const size = Number(value);
  if (!/^\d+$/.test(value) || !Number.isInteger(size) || size < 1 || size > MAX_UPLOAD_MIB) {
    throw new Error(`单文件上传上限须为 1 至 ${MAX_UPLOAD_MIB} MiB 的整数。`);
  }
  return size;
}

function normalizeScopePath(value: string): string {
  const path = normalizeRulePath(value);
  if (path.length > 32767 || /["<>|]/.test(path) || path.split("/").some((part) =>
    part.trim() !== part || part.endsWith(".") || [...part].some((char) => char.charCodeAt(0) < 32))) {
    throw new Error("请使用有效的相对路径，各级名称不能以空格或句点结尾。");
  }
  return path;
}

function normalizeEntries(entries: ScopeEntry[], root = ""): ScopeEntry[] {
  if (entries.length > MAX_SCOPE_ENTRIES) throw new Error(`每个列表最多添加 ${MAX_SCOPE_ENTRIES} 项。`);
  const paths = new Set<string>();
  return entries.map(({ path: input, kind }) => {
    if (!input.trim()) throw new Error("请填完空白路径，或移除该行。");
    const path = normalizeScopePath(input);
    if (root && !path.startsWith(root + "/")) throw new Error(`同步项的路径需要以「${root}/」开头。`);
    if (paths.has(path)) throw new Error(`「${path}」已在列表中，请移除重复项。`);
    paths.add(path);
    return { path, kind };
  });
}

export function buildScope(draft: ScopeDraft): SyncScope {
  const root = draft.root.trim() ? normalizeScopePath(draft.root) : "";
  return {
    mode: draft.mode, root,
    included: normalizeEntries(draft.included, root),
    max_upload_mib: draft.max_upload_mib == null ? null : parseUploadLimit(draft.max_upload_mib),
    size_exempt: normalizeEntries(draft.size_exempt),
  };
}

export function scopeSummary(draft: Pick<ScopeDraft, "mode" | "root" | "included">) {
  if (draft.mode === "all") return "全部内容";
  return `${draft.root.trim() || "任务根目录"}内仅选 ${draft.included.length} 项`;
}
