import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ConflictResolutionPage } from "./ConflictResolutionPage";
import type { ProblemItem } from "../types";

const problem: ProblemItem = {
  id: "problem-1",
  fingerprint: "fingerprint",
  category: "upload",
  severity: "high",
  state: "open",
  title: "上传失败 · a.md",
  summary: "文件没有成功写入云端。",
  task_id: "task-1",
  object_kind: "sync_object",
  object_key: "a.md",
  object_path: "a.md",
  first_seen_at: 1,
  last_seen_at: 3,
  occurrence_count: 2,
  latest_run_id: "run-1",
  latest_event_id: "event-1",
  classifier_version: "problem-classifier-v1",
  resolution_verification: null,
  resolved_at: null,
  ignored_reason: null,
  available_actions: [
    { key: "retry_task", label: "重试任务", tone: "primary", requires_confirmation: false },
    { key: "open_local_folder", label: "打开本地目录", tone: "neutral", requires_confirmation: false },
  ],
};
let mockProblem: ProblemItem = problem;
let storageCounts: Record<string, number> | undefined;

vi.mock("../hooks/useTasks", () => ({
  useTasks: () => ({ tasks: [{ id: "task-1", name: "项目文档同步" }] }),
}));

vi.mock("../hooks/useProblems", () => ({
  useProblems: () => ({
    problems: [mockProblem],
    storageCounts,
    total: 1,
    summary: { unresolved: 1, by_state: { open: 1 }, by_category: { upload: 1 }, by_severity: { high: 1 } },
    detail: {
      problem: mockProblem,
      history: {
        occurrences: [{ id: "occ-1", problem_id: "problem-1", source_kind: "sync_event", source_id: "event-1", occurred_at: 3, evidence: { status: "failed", message: "HTTP 503" } }],
        actions: [],
      },
    },
    loading: false,
    fetching: false,
    error: null,
    detailLoading: false,
    detailError: null,
    actionPending: false,
    verifyPending: false,
    lifecyclePending: false,
    executeAction: vi.fn(),
    verifyProblem: vi.fn(),
    ignoreProblem: vi.fn(),
    restoreProblem: vi.fn(),
    refresh: vi.fn(),
  }),
}));

vi.mock("../components/ui/toast", () => ({
  useToast: () => ({ toast: vi.fn() }),
}));

describe("ConflictResolutionPage smoke", () => {
  beforeEach(() => {
    mockProblem = problem;
    storageCounts = undefined;
  });

  it("shows account-wide limits separately without losing the underlying history", () => {
    storageCounts = { all: 120, quota: 57, size: 3, related: 52, other: 8 };
    const html = renderToStaticMarkup(<ConflictResolutionPage layoutMode="standard" />);
    expect(html).toContain("空间不足");
    expect(html).toContain("57 个文件");
    expect(html).toContain("单文件过大");
    expect(html).toContain("3 个文件");
    expect(html).toContain("其他问题");
    expect(html).toContain("全部记录");
    expect(html).toContain("52 条");
  });

  it("renders the standard two-column problem center with backend actions", () => {
    const html = renderToStaticMarkup(<ConflictResolutionPage layoutMode="standard" />);

    expect(html).toContain("问题中心");
    expect(html).toContain("上传失败 · a.md");
    expect(html).toContain("对象问题");
    expect(html).toContain("问题层级");
    expect(html).toContain("诊断");
    expect(html).toContain("证据");
    expect(html).toContain("处理记录");
    expect(html).toContain("重试任务");
    expect(html).toContain("打开本地目录");
    expect(html).toContain("忽略问题");
    expect(html).toContain("上一页");
    expect(html).toContain("下一页");
    expect(html).toContain('data-problem-center="true"');
    expect(html).toContain('data-window-layout="standard"');
    expect(html).toContain("grid-cols-[304px_minmax(664px,1fr)]");
    expect(html).not.toContain("保留双方");
    expect(html).not.toContain("批量处理");
  });

  it("renders compact as a queue-only master state", () => {
    const html = renderToStaticMarkup(<ConflictResolutionPage layoutMode="compact" />);

    expect(html).toContain('data-window-layout="compact"');
    expect(html).toContain('data-problem-queue="true"');
    expect(html).not.toContain('data-problem-workbench="true"');
    expect(html).not.toContain('data-problem-actions="true"');
  });

  it("renders wide with queue, diagnosis and action columns", () => {
    const html = renderToStaticMarkup(<ConflictResolutionPage layoutMode="wide" />);

    expect(html).toContain('data-window-layout="wide"');
    expect(html).toContain("grid-cols-[304px_minmax(512px,1fr)_328px]");
    expect(html).toContain('data-problem-workbench="true"');
    expect(html).toContain('data-problem-actions="true"');
  });

  it("renders ignored reason and restore action without treating it as resolved", () => {
    mockProblem = {
      ...problem,
      state: "ignored",
      ignored_reason: "历史问题，当前无需处理",
      ignored_at: 4,
      available_actions: [],
    };

    const html = renderToStaticMarkup(<ConflictResolutionPage layoutMode="standard" />);

    expect(html).toContain("该问题已人工忽略");
    expect(html).toContain("历史问题，当前无需处理");
    expect(html).toContain("恢复处理");
    expect(html).not.toContain("确认忽略");
  });
});

it.each([
  ["pending_review_reclassified", "已转入历史核对"],
  ["shared_binding_reclassified", "已转入多路径核对"],
  ["review_completed", "已完成核对"],
  ["review_read_restored", "读取已恢复，内容仍待核对"],
])("独立展示核对依据，不把核对当成同步成功 %s", (verification,label) => {
  mockProblem = {...problem,state:"resolved",resolved_at:20,resolution_verification:verification,available_actions:[]};
  const html=renderToStaticMarkup(<ConflictResolutionPage layoutMode="standard" />);
  expect(html).toContain(label);
  expect(html).not.toContain("自动确认恢复");
  if (verification.endsWith("_reclassified")) expect(html).not.toContain("上传失败 · a.md");
});
