/* ------------------------------------------------------------------ */
/*  配置 Hook：OAuth + 同步策略                                         */
/* ------------------------------------------------------------------ */

import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { apiFetch } from "../lib/api";
import { isTimeValue } from "../lib/formatters";

type ConfigData = {
  auth_authorize_url?: string;
  auth_token_url?: string;
  auth_client_id?: string;
  auth_redirect_uri?: string;
  sync_mode?: string;
  ignore_hidden_cache_paths?: boolean;
  token_store?: string;
  upload_interval_value?: number;
  upload_interval_unit?: string;
  upload_daily_time?: string;
  default_max_upload_mib?: number;
  download_interval_value?: number;
  download_interval_unit?: string;
  download_daily_time?: string;
  sync_log_retention_days?: number;
  sync_log_warn_size_mb?: number;
  system_log_retention_days?: number;
  auto_update_enabled?: boolean;
  update_check_interval_hours?: number;
  last_update_check?: number;
  allow_dev_to_stable?: boolean;
  upload_md_to_cloud?: boolean;
  device_display_name?: string;
  delete_policy?: "off" | "safe" | "strict";
  delete_grace_minutes?: number;
};

export function useConfig(enabled = true) {
  const qc = useQueryClient();

  const configQuery = useQuery<ConfigData>({
    enabled,
    queryKey: ["config"],
    queryFn: () => apiFetch<ConfigData>("/config"),
    staleTime: 60_000,
  });

  const saveMutation = useMutation({
    mutationFn: (body: Record<string, unknown>) => {
      // client-side validation
      const uv = body.upload_interval_value as number | null;
      if (uv !== null && uv !== undefined && (Number.isNaN(uv) || uv <= 0)) {
        throw new Error("本地上行间隔必须是大于 0 的数值。");
      }
      const dv = body.download_interval_value as number | null;
      if (dv !== null && dv !== undefined && (Number.isNaN(dv) || dv <= 0)) {
        throw new Error("云端下行间隔必须是大于 0 的数值。");
      }
      if (
        body.upload_interval_unit === "days" &&
        !isTimeValue((body.upload_daily_time as string) || "")
      ) {
        throw new Error("本地上行设置为按天时必须填写有效时间（HH:MM）。");
      }
      if (
        body.download_interval_unit === "days" &&
        !isTimeValue((body.download_daily_time as string) || "")
      ) {
        throw new Error("云端下行设置为按天时必须填写有效时间（HH:MM）。");
      }
      const syncLogRetention = body.sync_log_retention_days as number | null;
      if (syncLogRetention != null && syncLogRetention < 0) {
        throw new Error("同步日志保留天数不能为负数。");
      }
      const syncLogWarn = body.sync_log_warn_size_mb as number | null;
      if (syncLogWarn != null && syncLogWarn < 0) {
        throw new Error("同步日志提醒阈值不能为负数。");
      }
      const systemLogRetention = body.system_log_retention_days as number | null;
      if (systemLogRetention != null && systemLogRetention <= 0) {
        throw new Error("系统日志保留天数必须大于 0。");
      }
      const updateInterval = body.update_check_interval_hours as number | null;
      if (updateInterval != null && updateInterval <= 0) {
        throw new Error("更新检查间隔必须大于 0。");
      }
      const deleteGrace = body.delete_grace_minutes as number | null;
      if (deleteGrace != null && deleteGrace < 0) {
        throw new Error("删除宽限时间不能为负数。");
      }
      const deletePolicy = body.delete_policy as string | null;
      if (
        deletePolicy != null &&
        deletePolicy !== "off" &&
        deletePolicy !== "safe" &&
        deletePolicy !== "strict"
      ) {
        throw new Error("删除策略参数无效。");
      }
      return apiFetch("/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    },
    onSuccess: (_, body) => {
      qc.invalidateQueries({ queryKey: ["config"] });
      if (body.default_max_upload_mib !== undefined) qc.invalidateQueries({ queryKey: ["tasks"] });
    },
  });

  return {
    config: configQuery.data || {},
    configLoading: configQuery.isLoading,
    configError: configQuery.error?.message ?? null,
    saveConfig: saveMutation.mutateAsync,
    saving: saveMutation.isPending,
    saveError: saveMutation.error?.message ?? null,
  };
}
