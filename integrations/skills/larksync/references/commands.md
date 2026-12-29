# CLI 调用参考

`CLI` 代表原生可执行程序，或 `python /absolute/path/to/skill/scripts/larksync_cli.py`。
全局参数放在子命令之前：`CLI --base-url http://localhost:18765 --account-id ID task-list`。
不传账号时，单账号自动选择，多账号返回 `ACCOUNT_REQUIRED`。CLI 不更改 UI 活动账号。

## 首次连接

```text
CLI capabilities
CLI check
CLI account-list
CLI app-list
CLI auth-start --register --brand feishu
CLI auth-poll --kind registration --session-id SESSION
CLI auth-start --app-profile-id APP
CLI auth-poll --kind device --session-id SESSION
CLI --account-id ACCOUNT auth-verify
CLI --account-id ACCOUNT drive-list --folder-token https://example.feishu.cn/drive/folder/TOKEN --page-size 100
CLI --account-id ACCOUNT drive-list --folder-token TOKEN --page-token NEXT
```

注册、授权均由用户在返回的官方链接扫码完成。会话状态为 pending / slow_down 时遵循 interval 或 retry_after；
registered 后取 `session.app_profile.id` 开始授权；authorized 后取 `session.account.id` 绑定后续调用。
denied / expired / failed 时报告原因，需要时重新开始；不要循环重试已终止的会话。
取消：`auth-cancel --kind device|registration --session-id SESSION`。
重新授权：`CLI --account-id ACCOUNT auth-reauthorize`，随后用 device 类型轮询。

## 任务 JSON

新建示例；Windows 路径在 JSON 中转义反斜杠，也可使用 `/`：

```json
{
  "name": "团队知识库",
  "local_path": "D:/Knowledge/Feishu",
  "cloud_folder_token": "https://example.feishu.cn/drive/folder/TOKEN",
  "sync_mode": "download_only",
  "delete_policy": "off",
  "enabled": true,
  "ignored_subpaths": ["私人资料"],
  "path_sync_rules": [
    {"path": "参考资料", "kind": "folder", "sync_mode": "download_only"}
  ]
}
```

macOS 路径示例 `/Users/alice/Knowledge/Feishu`。请替换示例路径和 token。
`local_path` 与 `cloud_folder_token` 为新建必填项。支持 token 或 HTTPS 飞书/Lark 文件夹链接；文档、Wiki 链接不支持作为同步根目录。

| 字段 | 允许值 / 说明 |
| --- | --- |
| name / cloud_folder_name | 显示名称 |
| base_path | Markdown 资源路径基准，绝对路径 |
| sync_mode | download_only / upload_only / bidirectional |
| update_mode | auto / partial / full |
| md_sync_mode | 新任务仅下载用 download_only，允许上传默认 native。旧版 enhanced 与 doc_only 仅决定已有在线文档是否保留镜像。新 MD 按普通文件上传 |
| delete_policy | off / safe / strict；新建默认 off |
| delete_grace_minutes | 非负整数 |
| enabled / is_test | JSON true / false |
| ignored_subpaths | 相对路径数组，[] 清空；不是通配符 |
| path_sync_rules | 最多 500 条；path、kind（file / folder）、sync_mode；[] 清空 |
| sync_scope | 决定同步范围和单文件上传上限。更新时完整替换，省略时保持，传 `{}` 恢复默认 |

```text
CLI task-plan --spec-file task.json
CLI --account-id ACCOUNT task-create --spec-file task.json
CLI --account-id ACCOUNT task-get --task-id TASK
CLI --account-id ACCOUNT task-update --task-id TASK --spec-file patch.json --dry-run
CLI --account-id ACCOUNT task-update --task-id TASK --spec-file patch.json
CLI --account-id ACCOUNT task-wait --task-id TASK --timeout 60
CLI --account-id ACCOUNT task-run --task-id TASK --wait --timeout 60
CLI --account-id ACCOUNT task-pause --task-id TASK
CLI --account-id ACCOUNT task-resume --task-id TASK
CLI --account-id ACCOUNT task-diagnostics --task-id TASK --run-id RUN
CLI --account-id ACCOUNT task-entries --task-id TASK --path docs --offset 0 --limit 100
CLI --account-id ACCOUNT task-delete --task-id TASK
```

修改 JSON 仅含要改字段，例如 `{"name":"新名称","ignored_subpaths":[]}`。
`--spec-file -` 从 stdin 读 JSON；不要与字段 flags 混用。
预览中的 `may_start_sync` 是可能性；修改省略的方向、删除策略保持现状。服务器仍负责路径冲突、运行模式、规则与账号权限校验。

## 范围与单文件上传上限

使用配套的 v1.4.0 或更新版本。先运行 `CLI capabilities` 查看 `sync_scope` 能力。写入限制前 CLI 会检查本机服务的 OpenAPI。返回 `INCOMPATIBLE_BACKEND` 时未提交修改，不要去掉限制重试。

1. 用 `CLI --account-id ACCOUNT task-get --task-id TASK` 读取任务、当前 `sync_scope` 和 `default_max_upload_mib`。确认最终交付文件的实际路径。同步范围不会按时间、版本号或文件名自动猜测定稿。
2. 将拟用范围写入 `preview.json`，执行 `CLI --account-id ACCOUNT task-scope-preview --spec-file preview.json`。该命令请求本机服务读取本地文件、引用和映射，不运行同步，不改设置，不调用飞书。已有任务的 `local_path` 应与当前任务一致。新任务省略 `task_id`，建议传入拟用的 `sync_mode`、`md_sync_mode`、`ignored_subpaths` 及 `path_sync_rules`，使预览和最终设置一致。

```json
{
  "task_id": "TASK",
  "local_path": "D:/Knowledge/Feishu",
  "sync_scope": {
    "mode": "selected",
    "root": "专项",
    "included": [{"path": "专项/正式交付", "kind": "folder"}],
    "max_upload_mib": 100,
    "size_exempt": [{"path": "专项/正式交付/大图.pdf", "kind": "file"}]
  }
}
```

3. 检查 `result.data` 中可上传的 `eligible_count`、`eligible_bytes`，超限的 `oversized_count`、`oversized_bytes`，以及 `leaving_count`、`unavailable_reference_count` 和 `unreadable_count`。最后三项分别提示已有绑定离开范围、引用不可用和无法读取。预览依据本机现状，字节数无法直接换算为飞书占用或可释放容量。
4. 仅将 `preview.json` 中的 `sync_scope` 键和完整对象放进 `patch.json`。用 `CLI --account-id ACCOUNT task-update --task-id TASK --spec-file patch.json --dry-run` 离线检查参数。获得用户授权后去掉 `--dry-run` 提交，并回读任务。不要在补丁中加入 `task_id`、`default_max_upload_mib` 或 `sync_scope_error`。

| 字段 | 规则 |
| --- | --- |
| `mode` | 默认 `all`。使用 `selected` 时只同步限定目录内选中的对象，目录外沿用原规则 |
| `root` | 相对任务根目录。默认空字符串，此时限定整个任务 |
| `included` | 每项以 `file` 指定文件，或以 `folder` 递归纳入子树。使用任务相对路径，需包含 `root` 前缀。选中模式下空数组排除限定目录全部内容 |
| `max_upload_mib` | 单文件严格大于上限时跳过上传。等于上限仍可上传。整数范围 1 至 1048576，省略或 `null` 继承全局值，初始默认 256 MiB |
| `size_exempt` | 文件或文件夹只豁免大小检查，仍受范围、忽略项和同步方向约束。与 `included` 分别最多 2048 条，各自不可重复 |

上例仅纳入“专项/正式交付”子树，“专项”外继续按原范围同步。100 MiB 上限作用于整个任务，“大图.pdf”保留大小例外。任务改为全局继承时应在完整对象中写入 `"max_upload_mib": null`。预览可在顶层传入 `default_max_upload_mib` 尝试全局值，预览不会保存。获得全局调整授权后才执行 `CLI config-set --default-max-upload-mib 100`，再用 `CLI config-get` 核验。

修改任务时省略 `enabled` 可保持原有启停状态。启用任务保存后可能立即运行。账号已暂停时保存不会自动运行。若 `sync_scope_error` 有值，任务已停用，先重设完整范围，核实后再按授权单独启用。设置范围或上限不会删除存量文件、附件或版本，也不会自动释放云端空间。

## 返回和边界

- `ok: false`：看 error_code / next_step。exit 1 为环境/API错误，exit 2 为输入错误。
- `ok: true`：请求成功。同步是否完成必须检查 `sync_complete`；授权是否完成检查 `session.status`。
- `task-wait` 默认等 60 秒，最长 3600 秒；超时返回 `timed_out: true`，不会取消任务。用 `--run-id` 绑定特定运行；被新运行替换会报 RUN_REPLACED。
- `schema` 返回当前服务 OpenAPI，包含任务模型和所有接口字段。`capabilities` 离线可用。
- `auth-verify` 仅验证 Drive 读取；它不创建文档来探测写权限。
- `config-set --download-value 1 --download-unit days --download-time 01:00` 是全局频率修改；全部任务受影响。
- 旧 `bootstrap-*` / `workflow-*` 兼容保留。bootstrap 会修改全局频率；`completed` 只指配置/编排完成，不能用来判断文件已同步。新任务优先采用上述任务 API。
- 旧 workflow 运行记录存放在 `LARKSYNC_CLI_DATA_DIR`，默认用户数据目录 `LarkSync/cli`，不写技能安装目录。
