import { useEffect, useRef, useState } from "react";

import { apiFetchForAccount } from "../lib/api";
import { buildScope, MAX_UPLOAD_MIB, type ScopeDraft } from "../lib/syncScope";
import type { ScopePreview, ScopePreviewInput } from "../types";

type PreviewState = {
  key: string;
  busy?: boolean;
  data?: ScopePreview;
  error?: string;
};

function validatePreview(data: ScopePreview | undefined): ScopePreview {
  if (!data || !Array.isArray(data.items) || typeof data.truncated !== "boolean" ||
    data.max_upload_mib < 1 || data.max_upload_mib > MAX_UPLOAD_MIB ||
    data.items.some((item) => !item || typeof item.path !== "string" ||
      !Number.isInteger(item.size_bytes) || (item.source_path != null && typeof item.source_path !== "string")) ||
    ![data.max_upload_mib, data.scanned_count, data.eligible_count, data.eligible_bytes,
      data.excluded_count, data.oversized_count, data.oversized_bytes, data.bound_count,
      data.leaving_count, data.reference_count, data.unavailable_reference_count, data.unreadable_count]
      .every((value) => Number.isInteger(value) && value >= 0)) {
    throw new Error("预览结果不完整，请重新预览。");
  }
  return data;
}

export function useScopePreview(
  accountId: string, input: ScopePreviewInput, draft: ScopeDraft, context = "",
) {
  const [state, setState] = useState<PreviewState | null>(null);
  const request = useRef<AbortController | null>(null);
  // 账号、目录、方向或草稿任一变化都使上次预览失效，包括尚未返回的响应。
  const key = JSON.stringify([accountId, input, draft, context]);
  useEffect(() => {
    setState(null);
    return () => request.current?.abort();
  }, [key]);
  const current = state?.key === key ? state : null;
  const run = async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setState({ key, busy: true });
    try {
      const scope = buildScope(draft);
      const result = await apiFetchForAccount<{ data: ScopePreview }>("/sync/tasks/scope-preview", accountId, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...input, sync_scope: scope }),
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      const data = validatePreview(result?.data);
      if (scope.max_upload_mib != null && data.max_upload_mib !== scope.max_upload_mib) {
        throw new Error("预览使用的上限与当前设置不一致，请重新预览。");
      }
      setState({ key, data });
    } catch (error) {
      if (!controller.signal.aborted) {
        setState({ key, error: error instanceof Error ? error.message : "预览失败，请重试。" });
      }
    }
  };
  const reset = () => { request.current?.abort(); setState(null); };
  return { run, reset, busy: current?.busy, data: current?.data, error: current?.error };
}
