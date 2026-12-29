/* ------------------------------------------------------------------ */
/*  静态标签映射 & 常量                                                 */
/* ------------------------------------------------------------------ */

import type { Tone } from "../types";

export const modeLabels: Record<string, string> = {
  bidirectional: "双向同步",
  download_only: "仅下载",
  upload_only: "仅上传",
};

export const updateModeLabels: Record<string, string> = {
  auto: "自动",
  partial: "局部",
  full: "全量",
};

export const mdSyncModeLabels: Record<string, string> = {
  native: "原样同步 MD",
  enhanced: "原样同步 · 旧文档保留镜像",
  download_only: "MD 仅下载",
  doc_only: "原样同步 · 旧文档不建镜像",
};

export function syncModeSupportsUpload(syncMode: string): boolean {
  return syncMode === "bidirectional" || syncMode === "upload_only";
}

export function syncModeSupportsDownload(syncMode: string): boolean {
  return syncMode === "bidirectional" || syncMode === "download_only";
}

export const intervalUnitLabels: Record<string, string> = {
  seconds: "秒",
  hours: "小时",
  days: "天",
};

export const statusLabelMap: Record<string, string> = {
  downloaded: "下载",
  uploaded: "上传",
  reviewed: "已核对",
  review_required: "内容待核对",
  identity_review: "映射保护",
  needs_review: "待核对",
  upload_verified: "已核验一致",
  deleted: "删除成功",
  delete_pending: "待删除",
  delete_failed: "删除失败",
  failed: "失败",
  skipped: "跳过",
  started: "开始",
  success: "完成",
  cancelled: "取消",
  mirrored: "镜像",
  mirror_verified: "镜像一致",
  quota_deferred: "空间不足，暂缓上传",
  queued: "等待上传",
  conflict: "冲突",
  linked: "关联文档",
  creating: "创建中",
  created: "已创建",
  reimporting: "导入重建",
  bootstrapped: "初始化块状态",
};

export const stateLabels: Record<string, string> = {
  idle: "空闲",
  running: "同步中",
  success: "完成",
  failed: "失败",
  cancelled: "已取消",
  paused: "已停用",
  needs_review: "待核对",
};

export const stateTones: Record<string, Tone> = {
  idle: "neutral",
  running: "info",
  success: "success",
  failed: "danger",
  cancelled: "warning",
  paused: "warning",
  needs_review: "warning",
};
