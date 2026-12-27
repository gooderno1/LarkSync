# LarkSync 同步逻辑说明

本文档描述 **当前实现** 的同步逻辑（与代码一致），用于排查“本地/云端谁更新”判断、接口调用次数与本地状态落库策略。

## Windows 关窗待机（v1.2.0）

- Windows 正式桌面应用默认启用。管理窗口关闭、所有请求断开约 25 秒后，若没有同步、待上传更改、授权、诊断监听、维护回填或更新下载，托盘请求后端正常退出。主界面、CLI、浏览器及 WebSocket 保持原端口。首次请求需等待后端重新就绪。
- 托盘按账号、任务及本地根目录持续监听，写入运行数据目录的 `runtime/standby.sqlite3`。队列保留事件类型、原路径、目标路径、时间与目录标识。原引擎按序处理，涉及待上传文件的记录在处理周期结束后确认。异常退出时未确认记录可重放。下载回写静默期和内部临时文件不触发反向上传。
- 有效文件事件立即唤醒后端。上传仍使用原间隔和 2 秒静默期。初次本地扫描完成后，无待处理删除、没有事件的间隔上传检查在恢复时合并记录。例子为 10:00、10:01 均无变化，10:01:05 保存后，仍在 10:02 检查。每天定时任务、下载和待处理删除保留原到期时间，提前 8 秒预热，已过期则立即补跑。临近到期时保持后端运行。
- 维护唤醒最长间隔约 15 分钟，更新检查按已有配置。关闭整个托盘应用仍会退出同步。macOS、开发模式继续使用原常驻后端。排查问题可在启动进程前设置 `LARKSYNC_KEEP_BACKEND_RUNNING=1`，取消该环境变量后下次启动恢复自动待机。
- 下载按页收集临时 SQLite 清单，每 256 条处理一批。保留全局的文档链接、同名路径和云端标识索引。同名优先已绑定的云端文件，再按更新时间与文档类型决策。扫描中断、分页游标缺失或重复时，停止本轮，禁止按残缺列表推断删除。
- 普通文件和导出文件以 128 KiB 块写入同目录临时文件。流读取成功后检查可用的未编码 Content-Length，设置云端修改时间并替换目标。失败保留原文件。

## 对象同步方向（v0.10.0-dev.1）

- 入口：「同步任务 → 任务设置 → 文档与文件夹规则」。浏览范围包含任务内本地文件及已建立同步映射的云端对象；尚未同步的对象可直接输入其预期本地相对路径。
- 字段：`path_sync_rules` 为规则数组，每条包含 `path`、`kind`（`file` / `folder`）、`sync_mode`（`bidirectional` / `download_only` / `upload_only`）。API 每任务最多接受 500 条。
- 路径：相对于任务本地根目录，以 `/` 分隔。拒绝绝对路径、父目录跳转、通配符、重复目标和指向任务外的目录链接。
- 优先级：文件精确匹配 > 最近的子文件夹规则 > 父文件夹规则 > 任务默认方向。文件夹规则包含后续新增的子项；忽略规则优先于对象规则。
- 示例：任务默认双向，`归档` 设为仅下载，`归档/设计说明.md` 设为仅上传。归档中的其他文档只下载，设计说明只上传，归档以外仍双向。
- 调度：任务默认仅下载时，也会为允许上传的独立对象开启上传调度及监听；默认仅上传任务同样支持独立下载对象。手动、首次无删除补齐、强制冲突处理均按对象方向过滤。
- Markdown：仅下载对象不会回写正文、重建上行块状态或上传镜像。默认仅下载任务中单独允许上传的对象按绑定处理，未绑定的 MD 原样上传。引用目标的权限仍由它自己的路径决定。
- 删除：沿用任务删除策略与宽限时间，但仅在对象允许的方向执行。父文件夹包含禁止该方向的规则或忽略子项时，禁止递归删除父文件夹，允许方向的其他子项独立处理。规则变更后，待执行墓碑重新校验，禁止的删除会取消。
- 持久化：schema v14 为任务增加 JSON 文本列，旧任务默认无独立规则。清空数组恢复任务默认方式；单条“恢复继承”恢复最近父规则或任务默认方式。
- 限制：当前规则固定在相对路径上，不跟随云端 token 或文件重命名。移动、重命名或调整任务根目录后应检查规则目标。

## 1. 触发方式与时间戳确认频率

- **云端 -> 本地**：默认每天 **01:00** 触发一次下载（本地时区），也支持手动“立即同步”。
- **本地 -> 云端**：默认每 **2 秒**触发一次上传周期（仅处理本地变更队列），并由 Watcher 负责捕获变更。
- **启动保护**：任务每次正式运行前会检查 `sync_tasks.last_run_at`。新建任务或距离上次运行超过 **48 小时** 时，会先执行一轮无删除补齐；该轮只补齐本地/云端缺失内容，不创建或执行删除墓碑，完成后再进入常规同步。
- **触发频率可配置**：
  - `upload_interval_value` + `upload_interval_unit`：可选 `seconds` / `hours` / `days`。
  - `upload_daily_time`：当单位为 `days` 时生效（默认 `01:00`）。
  - `download_interval_value` + `download_interval_unit`：可选 `seconds` / `hours` / `days`。
  - `download_daily_time`：当单位为 `days` 时生效（默认 `01:00`）。
- **时间戳确认频率**：
  - 每次下载/上传周期都会对本地/云端 mtime 进行一次比较。
  - Watcher 捕获到变动后，将路径加入“待上传队列”，待下一个周期处理。

## 2. 本地状态存档（数据库）

### 2.1 SyncLink（sync_links）
用于“本地路径 <-> 云端文件”的映射与**最近同步时间**记录。

- `account_id` 和 `local_path` 共同定位账号内的绑定。
- `cloud_token` / `cloud_type`
- `updated_at`：
  - **下载后**：写入云端 `modified_time`（用于判断“本地是否更新”）
  - **上传后**记录确认时间。实际上传原文的 `local_hash`、`local_size` 和 `local_mtime` 来自同一快照。

### 2.2 SyncBlockState（sync_block_states）
用于 Markdown 局部更新（partial）时的**块级状态**。

- 每个 Markdown 会拆分为块（paragraph/list/table/code 等）
- 存储：`block_hash`、`block_count`、`updated_at`、`file_hash`
- 作用：
  - 判断“内容是否变化”（当前文件 hash 是否与块状态一致）
  - 计算块级 diff，按块更新云端文档

## 3. 云端 -> 本地（下载流程）

### 3.1 流程概述

1. 递归扫描云端目录树（Drive API）。
2. 对每个文件计算云端 `modified_time`。
3. 若本地文件存在且 **本地 mtime > 云端 mtime + 1s**，判定“本地较新”，跳过下载。
4. Docx 走转码引擎生成 Markdown；普通文件直接下载。
5. 写入本地后，强制设置 mtime = 云端 `modified_time`。
6. 更新 `sync_links.updated_at = 云端 mtime`。
7. 若为双向/仅上传模式且 `update_mode != full`，重建块级状态（SyncBlockState）。

### 3.2 主要接口调用与次数（单次任务）

**目录扫描**
- `GET /open-apis/drive/explorer/v2/root_folder/meta`：1 次（获取根目录）
- `GET /open-apis/drive/v1/files`：每个文件夹分页 1 次（page_size=200）

**Docx 下载**
- `GET /open-apis/docx/v1/documents/{document_id}/blocks`：按 500 分页（= `ceil(blocks/500)`）
- 图片下载：
  - `GET /open-apis/drive/v1/medias/{file_token}/download`（优先）
  - 失败时回退 `GET /open-apis/drive/v1/files/{file_token}/download`
  - **每张图片 1 次**
- 附件下载：
  - `GET /open-apis/drive/v1/files/{file_token}/download`（优先）
  - 失败时回退 media download
  - **每个附件 1 次**

**普通文件下载**
- `GET /open-apis/drive/v1/files/{file_token}/download`：每个文件 1 次

## 4. 本地 -> 云端（上传流程）

### 4.1 Watcher 触发逻辑

- Debounce：**2 秒窗口**，同一路径重复事件只触发一次。
- 忽略机制（防循环）：当程序自己写入文件时，路径加入 **5 秒静默期**。
- 修复：对于“原子保存”（临时文件 -> rename）的场景，去抖和忽略**以 dest_path 为准**，避免漏掉真实变更。
- Watcher 只负责把变更路径加入“待上传队列”，真正的上传由 **2 秒周期调度**统一触发。

### 4.2 Markdown 文件上传

#### 4.2.1 原生文件

- 新建 MD 和已有普通文件绑定走普通文件传输。上传与下载不读取文本编码，不改写正文、页码和相对路径，不导入或创建镜像。云端可否点击相对路径由飞书客户端决定。
- 新任务允许上传时默认 `native`。新建任务向导的初始方向仍为仅下载。已有任务的方向和 MD 选项独立保留。
- `download_only` 禁止 MD 上行。允许上传其他文件但禁传 MD 时，MD 本身和可能连带删除 MD 的目录不会向云端传播删除。其他允许上传的子文件仍可单独处理。旧任务的 `enhanced` 仅对已绑定在线文档更新原文镜像。`doc_only` 仍不创建镜像。两种旧选项也按原件上传未绑定的新 MD。
- 同名文件没有经过验证的绑定时保留双方，禁止删除旧文件或重建对象规避失败。

#### 4.2.2 已绑定的飞书在线文档
支持 `update_mode = auto / partial / full`。

**partial / auto（块级更新）**
- 按 Markdown block 计算 diff，仅更新变化块。
- 若块级映射不一致，自动 bootstrap 重建基线后再尝试。

**接口调用（按变化块数量）**
- 每个变化块：
  - `POST /open-apis/docx/v1/documents/blocks/convert`：1 次（把 Markdown block 转为 blocks）
  - `POST /open-apis/docx/v1/documents/{document_id}/blocks/{root_block_id}/children`：1 次（创建新块，可能分 chunk）
  - 删除旧块：`DELETE /open-apis/docx/v1/documents/{document_id}/blocks/{root_block_id}/children/batch_delete`（按 50 一批）
- 图片/附件：
  - 图片：`POST /open-apis/drive/v1/medias/upload_all` + `PATCH /open-apis/docx/v1/documents/{document_id}/blocks/{block_id}`
  - 附件：`POST /open-apis/drive/v1/files/upload_all`（或分片） + `PATCH /open-apis/docx/v1/documents/{document_id}/blocks/{block_id}`

**full（全量覆盖）**
1. 读取当前文档 blocks。
2. 全量 convert -> create 新块。
3. 删除旧块。

**接口调用**
- `GET /open-apis/docx/v1/documents/{document_id}/blocks`：按 500 分页
- `POST /open-apis/docx/v1/documents/blocks/convert`：1 次（整篇）
- `POST /open-apis/docx/v1/documents/{document_id}/blocks/{root_block_id}/children`：按块 chunk 数量
- `DELETE /open-apis/docx/v1/documents/{document_id}/blocks/{root_block_id}/children/batch_delete`：按 50 一批
- 图片/附件上传与 patch 同上

### 4.3 普通文件上传

- 不超过 20 MiB 走 `upload_all`，大文件依次执行 `upload_prepare`、`upload_part` 和 `upload_finish`。已绑定对象使用原文件身份。
- 覆盖前核对远端内容与基线，完成后回读验证。第一次创建未获得可靠结果时停止自动重放。

## 5. 同步判定

- 已绑定本地文件以内容哈希为准。时间和大小用于筛选，不能独立授权覆盖。双端均变化时保留本地内容并登记冲突。冲突操作完成前核对绑定与原冲突内容。
- Docx 更新受文档版本和附件完整性约束。旧绑定缺少已确认版本时不能按时间接管当前内容。
- 详情与校验范围见[原生文件核验及数据保护说明](design/native-file-verification.md)。

## 6. 关键参数（当前实现）

- Watcher debounce：2 秒
- Watcher ignore（静默期）：5 秒
- 启动保护阈值：48 小时；触发后先执行无删除补齐，再进入常规同步。
- 主动导入按任务回执轮询，默认最多 60 次，间隔 2 秒。存在截断或资源警告时不确认转换。
- Docx list_blocks page_size：500
- 默认调度：
  - 上传：`upload_interval_value=2`, `upload_interval_unit=seconds`
  - 下载：`download_interval_value=1`, `download_interval_unit=days`, `download_daily_time=01:00`
