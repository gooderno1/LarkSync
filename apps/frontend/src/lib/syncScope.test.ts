import { describe, expect, it } from "vitest";

import { buildScope, createScopeDraft, parseUploadLimit } from "./syncScope";

describe("scope input", () => {
  it("accepts integer limits, and keeps inheritance distinct from a missing number", () => {
    expect(parseUploadLimit("1")).toBe(1);
    expect(parseUploadLimit("1048576")).toBe(1048576);
    expect(buildScope(createScopeDraft()).max_upload_mib).toBeNull();
    for (const value of ["", "0", "-1", "2.5", "256 MiB", "1048577"]) {
      expect(() => buildScope({ ...createScopeDraft(), max_upload_mib: value })).toThrow(/MiB/);
    }
  });

  it("uses task-relative paths and keeps size exemptions separate", () => {
    const scope = buildScope({
      ...createScopeDraft(), mode: "selected", root: "项目/",
      included: [{ path: "项目\\正式版", kind: "folder" }],
      size_exempt: [{ path: "其他/视频.mp4", kind: "file" }],
    });
    expect(scope.root).toBe("项目");
    expect(scope.included).toEqual([{ path: "项目/正式版", kind: "folder" }]);
    expect(scope.size_exempt).toEqual([{ path: "其他/视频.mp4", kind: "file" }]);
  });

  it("rejects malformed paths and out-of-project selections", () => {
    for (const path of ["D:/项目/报告", "../报告", "项目/../其他", "项目2/报告", "项目/*.pdf", "项目/<>", "项目/报告."]) {
      expect(() => buildScope({ ...createScopeDraft(), mode: "selected", root: "项目", included: [{ path, kind: "file" }] })).toThrow();
    }
  });

  it("does not erase a dormant selection when changing just the size limit", () => {
    const draft = { ...createScopeDraft(), root: "项目", included: [{ path: "项目/发布", kind: "folder" as const }] };
    expect(buildScope({ ...draft, max_upload_mib: "512" })).toEqual({ ...draft, max_upload_mib: 512 });
  });
});
