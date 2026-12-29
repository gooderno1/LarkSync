/* ------------------------------------------------------------------ */
/*  LarkSync 前端共享类型                                              */
/* ------------------------------------------------------------------ */

export type ShortcutInfo = {
  target_token: string;
  target_type: string;
};

export type DriveNode = {
  token: string;
  name: string;
  type: string;
  parent_token?: string | null;
  url?: string | null;
  created_time?: string | null;
  modified_time?: string | null;
  owner_id?: string | null;
  shortcut_info?: ShortcutInfo | null;
  children?: DriveNode[];
};

export type ConflictItem = {
  id: string;
  local_path: string;
  cloud_token: string;
  local_hash: string;
  db_hash: string;
  cloud_version: number;
  db_version: number;
  local_preview?: string | null;
  cloud_preview?: string | null;
  created_at: number;
  resolved: boolean;
  resolved_action?: string | null;
};

export type ConflictResolutionAction = "use_local" | "use_cloud";

export type ProblemAvailableAction = {
  key: "retry_task" | "open_local_folder" | "use_local" | "use_cloud";
  label: string;
  tone: string;
  requires_confirmation: boolean;
};

export type ProblemItem = {
  id: string;
  fingerprint: string;
  category: string;
  severity: "critical" | "high" | "medium" | "low";
  state: "open" | "in_progress" | "waiting" | "resolved" | "ignored";
  title: string;
  summary: string;
  task_id?: string | null;
  object_kind: string;
  object_key: string;
  object_path?: string | null;
  first_seen_at: number;
  last_seen_at: number;
  occurrence_count: number;
  latest_run_id?: string | null;
  latest_event_id?: string | null;
  classifier_version: string;
  resolution_verification?: string | null;
  resolved_at?: number | null;
  ignored_reason?: string | null;
  ignored_at?: number | null;
  resolution_key?: string | null;
  operation_family?: string | null;
  actionability?: "manual_required" | "auto_recovering" | "diagnostic_only" | string;
  resolved_by_run_id?: string | null;
  resolved_by_event_id?: string | null;
  last_good_at?: number | null;
  available_actions: ProblemAvailableAction[];
};

export type ProblemOccurrence = {
  id: string;
  problem_id: string;
  source_kind: string;
  source_id: string;
  run_id?: string | null;
  event_id?: string | null;
  occurred_at: number;
  evidence: Record<string, unknown>;
};

export type ProblemActionRecord = {
  id: string;
  problem_id: string;
  action_key: string;
  requested_at: number;
  started_at?: number | null;
  finished_at?: number | null;
  result: string;
  error_code?: string | null;
  error_message?: string | null;
  verification_result?: string | null;
};

export type ProblemDetail = {
  problem: ProblemItem;
  history: {
    occurrences: ProblemOccurrence[];
    actions: ProblemActionRecord[];
  };
};

export type ProblemSummary = {
  total: number;
  unresolved: number;
  by_state: Record<string, number>;
  by_category: Record<string, number>;
  by_severity: Record<string, number>;
};

export type MdSyncMode = "native" | "enhanced" | "download_only" | "doc_only";

export type PathSyncRule = {
  path: string;
  kind: "file" | "folder";
  sync_mode: "bidirectional" | "download_only" | "upload_only";
};

export type SyncTaskEntry = { path: string; kind: "file" | "folder"; sync_mode: string };
export type SyncTaskEntries = { path: string; items: SyncTaskEntry[]; total: number };

export type ScopeEntry = Pick<PathSyncRule, "path" | "kind">;
export type SyncScope = {
  mode: "all" | "selected";
  root: string;
  included: ScopeEntry[];
  max_upload_mib: number | null;
  size_exempt: ScopeEntry[];
};

export type ScopePreviewInput = {
  task_id?: string;
  local_path: string;
  sync_mode: string;
  md_sync_mode: string;
  ignored_subpaths?: string[];
  path_sync_rules?: PathSyncRule[];
  default_max_upload_mib?: number;
};

export type ScopePreview = {
  max_upload_mib: number;
  scanned_count: number;
  eligible_count: number;
  eligible_bytes: number;
  excluded_count: number;
  oversized_count: number;
  oversized_bytes: number;
  bound_count: number;
  leaving_count: number;
  reference_count: number;
  unavailable_reference_count: number;
  unreadable_count: number;
  truncated: boolean;
  items: {
    path: string;
    reason: "oversized" | "leaving" | "excluded" | "unavailable_reference" | "unreadable" | "bound" | "eligible";
    size_bytes: number;
    source_path?: string | null;
  }[];
};

export type SyncTask = {
  id: string;
  account_id?: string;
  name?: string | null;
  local_path: string;
  cloud_folder_token: string;
  cloud_folder_name?: string | null;
  base_path?: string | null;
  sync_mode: string;
  update_mode?: string | null;
  md_sync_mode?: MdSyncMode | null;
  ignored_subpaths?: string[] | null;
  path_sync_rules?: PathSyncRule[];
  sync_scope?: SyncScope | null;
  sync_scope_error?: string | null;
  default_max_upload_mib?: number;
  delete_policy?: "off" | "safe" | "strict" | null;
  delete_grace_minutes?: number | null;
  is_test?: boolean;
  enabled: boolean;
  created_at: number;
  updated_at: number;
  last_run_at?: number | null;
};

export type AccountSummary = {
  id: string;
  app_profile_id: string;
  brand: "feishu" | "lark";
  open_id: string;
  account_name?: string | null;
  avatar_url?: string | null;
  tenant_name?: string | null;
  tenant_key?: string | null;
  tenant_display_id?: string | null;
  tenant_tag?: number | null;
  tenant_avatar_url?: string | null;
  tenant_avatar_cache_path?: string | null;
  tenant_metadata_status?: "ready" | "permission_required" | "unavailable" | "failed" | null;
  tenant_metadata_error_code?: string | null;
  tenant_permission_url?: string | null;
  tenant_metadata_updated_at?: number | null;
  account_alias?: string | null;
  state: "connected" | "auth_required" | "migration_pending" | "removed";
  granted_scopes: string[];
  paused: boolean;
  auth_protocol: "legacy_v1" | "device_v2";
  access_expires_at?: number | null;
  refresh_expires_at?: number | null;
  last_auth_error?: string | null;
  unread_total: number;
  unread_errors: number;
  unread_messages: number;
  is_active: boolean;
  app_display_name?: string | null;
  app_id?: string | null;
  app_source?: string | null;
  app_created_at?: number | null;
};

export type AppProfile = {
  id: string;
  brand: "feishu" | "lark";
  app_id: string;
  display_name?: string | null;
  source: string;
  enabled: boolean;
  has_secret: boolean;
  created_at: number;
  updated_at: number;
  linked_account_count: number;
  recoverable_account_count: number;
};

export type AccountNotification = {
  id: string;
  account_id: string;
  category: string;
  severity: string;
  title: string;
  body: string;
  source_kind?: string | null;
  source_id?: string | null;
  task_id?: string | null;
  action_target?: string | null;
  created_at: number;
  read_at?: number | null;
};

export type SyncFileEvent = {
  path: string;
  status: string;
  message?: string | null;
  timestamp?: number | null;
};

export type SyncRuntimeSnapshot = {
  schema_version: number;
  execution_id: string;
  active: boolean;
  phase: "preparing" | "scanning_cloud" | "scanning_local" | "checking" | "downloading" | "uploading" | "deleting" | "processing" | "finalizing" | "finished";
  direction: "upload" | "download" | null;
  pass_kind: "regular" | "reconcile";
  segment_id: number;
  processed: number;
  total: number | null;
  discovered: number;
  processed_total: number;
  current_item: string | null;
  operation: string | null;
  started_at: number;
  sampled_at: number;
  elapsed_seconds: number;
  activity_at: number;
  progress_at: number;
  wait: {
    reason: "local_rate_limit" | "rate_limit" | "retry" | "remote_export" | "remote_import";
    since: number;
    resume_at: number | null;
    attempt: number | null;
  } | null;
};

export type SyncTaskStatus = {
  task_id: string;
  state: "idle" | "running" | "success" | "failed" | "cancelled" | "needs_review";
  started_at?: number | null;
  finished_at?: number | null;
  total_files: number;
  completed_files: number;
  failed_files: number;
  skipped_files: number;
  uploaded_files: number;
  downloaded_files: number;
  deleted_files: number;
  conflict_files: number;
  review_files?: number;
  protected_files?: number;
  delete_pending_files: number;
  delete_failed_files: number;
  last_error?: string | null;
  current_run_id?: string | null;
  last_files: SyncFileEvent[];
  runtime?: SyncRuntimeSnapshot | null;
};

export type SyncTaskDiagnosticCounts = {
  total: number;
  processed: number;
  completed: number;
  failed: number;
  skipped: number;
  uploaded: number;
  downloaded: number;
  deleted: number;
  conflicts: number;
  review?: number;
  protected?: number;
  delete_pending: number;
  delete_failed: number;
};

export type SyncTaskOverview = {
  task: SyncTask;
  status: SyncTaskStatus;
  last_event_at?: number | null;
  last_result?: string | null;
  problem_count: number;
  counts: SyncTaskDiagnosticCounts;
  current_file?: SyncFileEvent | null;
  check_state?: {
    state: "idle" | "checking" | "no_change" | "changes_found" | "failed" | string;
    trigger_source: string;
    started_at?: number | null;
    finished_at?: number | null;
    last_change_at?: number | null;
    change_count: number;
    consecutive_no_change: number;
    last_error?: string | null;
  } | null;
};

export type SyncTaskRunSummary = {
  run_id: string;
  state: "idle" | "running" | "success" | "failed" | "cancelled" | "needs_review";
  run_kind?: "activity" | "legacy_check";
  has_activity?: boolean;
  started_at?: number | null;
  finished_at?: number | null;
  last_event_at?: number | null;
  last_error?: string | null;
  problem_count: number;
  counts: SyncTaskDiagnosticCounts;
  current_file?: SyncFileEvent | null;
};

export type SyncTaskDiagnostics = {
  overview: SyncTaskOverview;
  selected_run?: SyncTaskRunSummary | null;
  recent_runs: SyncTaskRunSummary[];
  recent_events: SyncLogEntry[];
  problems: SyncLogEntry[];
};

export type CloudSelection = {
  token: string;
  name: string;
  path: string;
};

export type NavKey =
  | "dashboard"
  | "tasks"
  | "activity"
  | "conflicts"
  | "settings"
  | "maintenance";

export type Tone = "neutral" | "info" | "success" | "warning" | "danger";

export type SyncLogEntry = {
  uploadLimit?: "quota" | "size" | null;
  account_id?: string;
  eventId?: string | null;
  taskId: string;
  taskName: string;
  timestamp: number;
  status: string;
  path: string;
  message?: string | null;
  runId?: string | null;
};
