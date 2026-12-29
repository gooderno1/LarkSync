# LarkSync

<p align="center">
  <img src="assets/branding/LarkSync_Logo_Horizontal_Lockup_FullColor.png" alt="LarkSync Logo" width="520" />
</p>

**把飞书 / Lark 云文档同步到本地，让你的编辑器、知识库和 AI 都能直接使用。**

LarkSync 连接一台 Windows 或 macOS 设备与飞书。新建 Markdown 默认按原文件同步。飞书在线文档在本地对应 Markdown 和资源文件，已有绑定继续生效。

[下载安装包](https://github.com/gooderno1/LarkSync/releases) · [快速开始](docs/QUICK_START.md) · [通过 AI 使用](docs/AI_GUIDE.md) · [反馈问题](https://github.com/gooderno1/LarkSync/issues)

> **V1.4.0 正式版**（2026-12-29）可以只同步项目里的正式资料，预览超限文件、关联路径和引用风险。默认单文件上传上限为 256 MiB，旧任务也会继承。更新前请备份资料和应用数据。升级与收窄范围都不会清理飞书历史内容。查看 [同步范围与上传上限](docs/USAGE.md#同步范围与上传上限) 和 [正式版下载](https://github.com/gooderno1/LarkSync/releases/tag/v1.4.0)。

## 它能帮你做什么

| 你的需求 | LarkSync 提供的能力 |
| --- | --- |
| 只同步正式资料 | 限定一个子目录，选中正式文件夹与必要原件。其他项目保留原方向。预览时显示超限文件、旧关联和有风险的本地引用 |
| 控制大文件 | 默认单文件上传上限 256 MiB。支持任务单独设定，以及按文件、目录豁免大小检查。不会自动清理两端文件 |
| 原样同步 Markdown | 开启上传后，新建 MD 按普通文件保存，保留编码、换行、表格和原链接。已有飞书云文档仍对应本地 MD |
| 保护同步中的编辑 | 使用同一份上传快照，覆盖前保留旧版，附件或版本核对失败时停写，避免同名误删 |
| 找回旧版 | 在「版本历史」比较飞书普通文件版本和本机保护副本，先另存核对。符合条件的双向普通文件可恢复到原对象 |
| 保留原件并创建协作稿 | 在「飞书协作」主动创建独立在线文档。原链接仍指向原件，通过核验后可确认切换或撤回 |
| 保留 Markdown 及所引用的资料 | 在「引用与归档」检查本地路径、重复文件名和 PDF 页码，固定当前文件或完整工作集，随后从「本机归档」恢复到独立目录 |
| 处理升级前的在线文档 | 仅上传目录也可只读核对旧映射。优先核对未检查的文件，重启可继续，内容有差异时保留双方 |
| 识别同一对象的历史路径 | 优先匹配已确认的原位置。无法确定的改名、快捷方式和关联删除进入映射保护 |
| 让 Codex、WorkBuddy 读取飞书知识库 | 先同步到本地，AI 按需读取 Markdown 和文件，减少重复访问云端 |
| 用 Obsidian / VS Code 整理资料 | 保留目录结构、图片相对路径和云端修改时间 |
| 本地编辑，飞书继续协作 | 仅下载、仅上传、双向同步；文档和子文件夹可单独设置方向 |
| 关窗后持续同步 | Windows 托盘记录本地变化，在同步到期或收到请求时唤醒后台。大目录分批处理，普通文件与导出文件分块写入 |
| 管理多个账号的资料 | 账号、任务和凭据隔离；多个账号同时运行 |
| 多次引用同一份 PDF | 转换在线文档前核对原件归属及内容，复用同一文件地址，按出现位置保留页码。缺少可核验原件时停止转换 |
| 处理上传受限 | 空间不足时暂缓本批后续上传，定时任务间隔重试。单文件过大时继续其他文件。可分别查看原因和原始记录 |
| 保护云端新版本 | 删除前复核普通文件内容、在线文档修订和目录成员。无法确认当前版本时保留云端内容 |
| 看懂升级后的提示 | 可证实的旧版核对提示转入「文件与版本」，真实故障保留在问题中心。原有运行记录保留 |
| 知道同步是否成功 | 运行记录、文件级诊断、冲突处理与问题中心；网络、转换及本地读写异常按同文件、同方向的后续成功证据自动结案，兼容历史残留告警 |
| 看懂当前同步在做什么 | 总览、任务列表、详情、活动管理及设置统一展示阶段、处理数量、已用时间和等待原因；顶栏与托盘包含扫描及收尾状态 |
| 直接告诉 AI 建立或维护任务 | 配置预览、扫码授权、目录发现、创建、修改、暂停、恢复、运行及诊断 |

![同步状态与运行结果示例](assets/promotion/log-center-success.png)

*截图展示同步结果，当前版本的界面布局可能有所调整。*

## 开始使用

1. 在 [V1.4.0 发布页](https://github.com/gooderno1/LarkSync/releases/tag/v1.4.0) 选择 Windows `LarkSync-Setup-v1.4.0.exe`，或匹配 Apple Silicon（`arm64`）/ Intel（`x86_64`）的 macOS DMG；可使用同名 `.sha256` 校验下载文件。macOS 首次打开的系统放行步骤见 [快速开始](docs/QUICK_START.md)。
2. 启动应用，点击“开始扫码连接”。首次通常需要先扫码创建个人应用，再扫码授权账号；无需安装 `lark-cli`。组织限制自动注册时，使用手动添加应用入口。
3. 选择飞书文件夹和本地目录，创建一个**仅下载**任务。第一次建议从少量文档开始。
4. 确认运行成功，并在本地看到 Markdown 和资源文件，再交给 AI 阅读或配置更多任务。

详细流程见 [快速开始](docs/QUICK_START.md)，授权问题见 [账号与 OAuth 指南](docs/OAUTH_GUIDE.md)。

## 让 AI 帮你配置和管理

把本仓库链接发给 Codex 或 WorkBuddy，可以直接这样说：

> 请阅读 https://github.com/gooderno1/LarkSync 的 README 和 docs/AI_GUIDE.md，帮我安装适合当前系统的版本并配置 LarkSync 技能。把我指定的飞书文件夹同步到指定本地目录，先仅下载、关闭删除联动；列出缺少的信息，预览配置后按我的授权建立任务，并确认首次同步结果。

安装 [通用 Skill](integrations/skills/larksync/SKILL.md) 后，可继续通过对话操作：

- “把这个飞书文件夹同步到 `D:/Knowledge/Team`，排除 `私人资料`。”
- “暂停团队知识库任务，其他任务继续。”
- “把这个任务的 `参考资料` 子文件夹设为仅下载。”
- “检查刚才同步失败的文件，告诉我需要处理什么。”

**Codex**：安装 `integrations/skills/larksync` 到用户技能目录 `~/.agents/skills/larksync`，重新加载技能。**WorkBuddy**：将完整技能目录放入项目的 `.codebuddy/skills/larksync`，或在技能界面导入 [V1.4.0 通用技能包](https://github.com/gooderno1/LarkSync/releases/download/v1.4.0/LarkSync-Agent-Skill-1.4.0.zip)。客户端识别和调用步骤见 [AI 使用指南](docs/AI_GUIDE.md)。

应用负责保存凭据和执行同步；AI 使用附带的控制台 CLI 或技能中的纯 Python CLI。多账号必须明确选择账号；配置预览不写入；返回 `sync_complete: true` 才表示本次同步完成。

## 使用边界

- 新建任务初始选择仅下载。开启上传后，新建 MD 默认保存一份飞书原文件，不自动创建原件库、镜像或协作稿。已有在线文档与旧增强模式的行为见 [同步逻辑](docs/SYNC_LOGIC.md)。
- 在线文档转 Markdown 可能损失排版。保留链接文字和 PDF 页码不保证在飞书中可以直接跳转。飞书版本的可见范围和保留期依赖实际权限和服务。详情见 [能力验证与限制](docs/design/native-file-verification.md)。
- 双向同步和上传会修改云端。冲突会保留副本，删除联动由策略控制；首次 AI 建任务默认仅下载且删除联动关闭。
- 当前上传 / 下载频率是**全局设置**，会影响全部任务，不支持为每个任务独立设置时间表。
- AI 可以发起授权并读取状态，扫码仍由用户在飞书 / Lark 官方页面完成。组织权限限制可能需要管理员处理。
- 归档仅保存在本机。移除任务、更换目录或清理应用数据前请先恢复并另存重要归档。设备故障需依靠独立备份。详见 [安全与隐私](docs/SECURITY_AND_PRIVACY.md)。
- 许可证为 **CC BY-NC-SA 4.0**，商业使用需另行取得许可，详见 [LICENSE](LICENSE)。

## 从源码运行与参与开发

开发和打包验证基线为 **Python 3.14.x + Node.js 25.x**。独立技能 CLI 仅需 Python 3.10+，桌面安装版无需另装 Python 或 Node.js。

```text
npm install
npm --prefix apps/frontend ci
python -m pip install -r apps/backend/requirements.txt
npm run dev
```

默认管理界面 `http://localhost:3666`，后端 `http://localhost:18765`。已有正式版运行时，使用 `npm run dev:test` 启动隔离数据和端口的测试实例。Windows 打包：`python scripts/build_installer.py --nsis`；macOS 打包：`python scripts/build_installer.py --dmg`。

AI / 开发者先读 [AGENTS.md](AGENTS.md)。仅安装和使用无需本地产品规格；源码贡献可依据公开设计与测试开展，私有 `docs/local_specs/` 不随仓库分发。

| 文档 | 内容 |
| --- | --- |
| [快速开始](docs/QUICK_START.md) / [使用教程](docs/USAGE.md) | 安装、扫码、任务、配置与排障 |
| [AI 使用指南](docs/AI_GUIDE.md) / [CLI 契约](docs/CLI_AGENT_CONTRACT.md) | Codex / WorkBuddy 接入和机器可读调用 |
| [同步逻辑](docs/SYNC_LOGIC.md) / [安全与隐私](docs/SECURITY_AND_PRIVACY.md) | 同步行为、支持范围和数据边界 |
| [FAQ](docs/FAQ.md) / [反馈与排障](docs/FEEDBACK.md) | 常见问题和诊断资料 |
| [真实数据测试](docs/REAL_DATA_TESTING.md) / [发布标准](docs/RELEASE_STANDARD.md) | 隔离测试、构建和交付 |
| [变更记录](CHANGELOG.md) / [开发日志](DEVELOPMENT_LOG.md) | 版本变化、验证证据与已知限制 |
