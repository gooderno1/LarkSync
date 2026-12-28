import { apiFetchForAccount } from "../../lib/api";

export type WorkspaceScope = { taskId: string; accountId: string };
export type WorkspaceFile = { path: string; kind: "docx" | "doc" | "file"; binding: string; review_pending?: boolean; review_result?: "review_required" | "identity_review" | "failed" | null; via_shortcut?: boolean; pair_role?: string | null };
export type FileContext = WorkspaceScope & { file: WorkspaceFile; setBusy: (value: boolean) => void };

export const surfaceButton = "rounded-lg border border-[#bfd3ee] bg-white px-3 py-1.5 text-xs font-semibold text-[#2456d6] hover:bg-[#eef5ff] disabled:cursor-not-allowed disabled:opacity-50";
export const primaryButton = "rounded-lg bg-[#3370ff] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#2456d6] disabled:cursor-not-allowed disabled:opacity-50";

export function fileRequest<T>(scope: WorkspaceScope, action: string, body: unknown, signal?: AbortSignal) {
  return apiFetchForAccount<T>(`/sync/tasks/${encodeURIComponent(scope.taskId)}/files/${action}`, scope.accountId, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal,
  });
}
export function selection(file: WorkspaceFile) {
  return { path: file.path, binding: file.binding };
}
