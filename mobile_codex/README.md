# QQ 私聊与本机 Codex

这个目录提供两条可单独启用的路径。

* 启动 `worker.py` 后，本人可以在 QQ 私聊里用 `Codex` 命令创建独立任务。电脑离线时任务留在 VPS 队列。
* 启动 `desktop_watch.py` 后，监听器会读取本机 Codex 会话新增的记录，向绑定的 QQ 私聊发送问题、完成答复、异常和符合条件的附件。**启动前请确认这些内容可以经过 VPS 和 QQ。** 这是独立开关，单独运行任务执行器不会启用桌面监听。

普通选择可以直接点击，或回复序号和选项文字。桌面会话中的权限批准、身份验证仍由本人在原界面处理。手机发起的独立任务可以通过专门的审批卡确认明确的请求。

## 运行条件

Windows 使用 Python 3.11 或更高版本、Windows OpenSSH 客户端和已登录的原生 `codex.exe`。需要支持 `app-server --stdio`、工作区沙箱、交互提问和权限请求的 CLI。启动时会核对配置与写入范围，不能隔离时该任务会停止。可单独设置 `CODEX_HOME`，使用独立的 Codex 配置与登录状态。避免让执行器访问个人资料目录。工作区写入限制并不能代替操作系统级的读取权限隔离。

Linux VPS 需要 Python 3.11 或更高版本与 OpenSSH。网关还需安装 `websocket-client`。基础文本模式只需 Python 标准库。额外的附件校验依赖安装在 Windows，双端题卡还需要可用的 Tk 窗口环境。完整仓库应分别放在 Windows 和 VPS 上。以下命令从仓库根目录运行。

## VPS

为此网关使用独立的非特权系统用户。先按[仓库说明](../README.md)配置 QQ 机器人的本人私聊、事件订阅及发送权限。使用该用户的 `~/.config/qq-codex-bridge/bridge.env`，确保文件属于当前用户且没有组或其他用户的读写权限，例如 `chmod 600 ~/.config/qq-codex-bridge/bridge.env`。每行采用 `KEY=value` 格式，不加引号和 `export`。

| 配置项 | 作用 |
| --- | --- |
| `QQ_APP_ID`、`QQ_APP_SECRET` | 网关使用的应用配置，保存在 VPS 的私有配置文件 |
| `QQ_OWNER_OPENID` | 唯一允许的 QQ 私聊用户标识，不能为空。队列绑定该用户，变更用户请另用数据目录 |
| `QQ_PROACTIVE` | 设置为 `1` 才允许主动发送。桌面通知和过期后的结果回传依赖平台实际赋予的主动发送权限 |
| `QQ_MUSE_ENABLED` | 本目录使用 `0`。启用独立 Muse 网关时，请使用其他系统用户、应用和数据目录 |
| `FRONT_HOME` | 默认 `~/.local/share/qq-codex-bridge`。自定义时写绝对路径。首次使用空目录，权限为 `700`。网关与 SSH 会话必须使用同一用户和目录 |

在 VPS 上启动一个网关实例。需要先为目标 Python 环境安装网关依赖。推荐使用虚拟环境。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install websocket-client
.venv/bin/python -I -B qq-muse-relay/front/qq_front.py
```

网关第一次启动时会绑定运行角色、应用 ID 和私聊用户 ID。先启动网关，再从另一个终端查看队列计数和连接状态。绑定缺失或不匹配时，SSH 入口将拒绝访问。

```sh
python3 -I -B mobile_codex/server.py status
```

`server.py serve` 和 `desktop_relay.py` 由 Windows 端通过 SSH 按需启动，使用标准输入输出。无需单独启动这两个常驻服务。网关负责调用队列维护函数。部署时可以将网关交给系统服务管理器，保持相同的非特权用户和私有配置目录。

## Windows

在 Windows 用户的 OpenSSH 配置中准备一个已核验主机指纹、支持非交互登录的主机别名。它应指向前述 VPS 用户。把连接身份和密钥保留在 OpenSSH 配置里。请事先在可信渠道核对主机指纹。执行器要求严格校验已知主机，不会自动接受新主机。

| 环境变量 | 值 |
| --- | --- |
| `CODEX_BRIDGE_SSH` | 必填，现有的 SSH 主机别名 |
| `CODEX_BRIDGE_REMOTE_DIR` | VPS 上的仓库根目录，默认 `~/qq-codex-bridge`。接受不含空格的绝对路径或以 `~/` 开头的路径 |
| `CODEX_BRIDGE_CLI` | 手机任务模式必填，指向已核验的原生 `codex.exe` 绝对路径 |
| `CODEX_BRIDGE_ATTACHMENTS` | 仅 `1` 开启手机任务和桌面自动回传原件，默认关闭。变更后重启相应程序。已经提交至网关的消息不会撤回 |
| `CODEX_BRIDGE_ROOT` | 任务文件根目录，默认 `~/.local/share/qq-codex-bridge/jobs` |
| `CODEX_BRIDGE_STATE` | 本地私有状态目录，默认 `~/.local/state/qq-codex-bridge`。执行器、监听器和本地答复工具须一致 |
| `CODEX_HOME` | 默认 `~/.codex`。桌面监听器从其下的 `sessions` 目录增量读取 |

在 PowerShell 中设置当前终端使用的值。以下命令不会安装或注册任何常驻任务。

```powershell
$env:CODEX_BRIDGE_SSH = Read-Host '已配置的 SSH 主机别名'
$env:CODEX_BRIDGE_CLI = (Resolve-Path -LiteralPath (Read-Host '原生 codex.exe 的绝对路径')).Path
python -I -B mobile_codex/worker.py --check
```

预检退出码为 `0` 表示已找到可执行文件、SSH 状态查询已成功返回。结果保存在 `CODEX_BRIDGE_STATE` 下的 `preflight.json`。预检不验证模型调用或 QQ 端到端投递。按需运行以下入口。需要两者同时运行时，在环境变量一致的两个 PowerShell 终端分别启动。按 Ctrl+C 停止前请先检查有没有正在执行的任务。

```powershell
python -I -B mobile_codex/worker.py
```

```powershell
python -I -B mobile_codex/desktop_watch.py
```

## 使用与验证

1. 向本人私聊发送 `Codex 状态`。确认电脑在线后，发送 `Codex 请先让我选红色或蓝色，收到选择后用一句话报告结果`。
2. 普通题的正文显示完整内容，按钮用“选项一”等编号。无按钮可直接回 `1` 或 `红色`。另答时发送 `答 其他内容`。如有多个问题，发送 `Codex 待答` 后按题号回复。
3. 手机任务的审批卡应保留“仅本次允许”和“拒绝”字样。先核对操作、路径和授权范围。键入时只接受完整审批词，序号不能授权。命令及文件批准限当次请求，权限工具获批的范围可能持续到本回合结束。审批超时不会自动批准。
4. 发送 `Codex 结果 编号` 查看结果，追加页码可翻页。`Codex 取消 编号` 只取消等待队列中的任务。`Codex 继续 你的要求` 引用最近一次成功任务的独立目录。建议按钮点击后才创建后续任务，`Codex 关闭建议` 可关闭建议。
5. 桌面监听首次启动从现有文件末尾开始，不补发历史。监听器根据会话记录判断事件，无法读取未写入记录的系统弹窗。原线程可用双端普通题卡，任一端回答后另一端停止待答。也可保留原生问答并由原线程读取 QQ 答复。两种方式每题只用一种，见[桌面接入示例](../deploy/Desktop.md)。

## 附件回传

在 Windows 上用运行执行器和监听器的同一个 Python 环境安装依赖。确认该环境可在隔离模式导入库，再为相应进程开启附件。建议使用专用虚拟环境，避免仅安装到用户级目录。

~~~powershell
python -m pip install -r requirements-attachments.txt
python -I -B -c "import PIL, pypdf, defusedxml"
$env:CODEX_BRIDGE_ATTACHMENTS = '1'
~~~

- 每行一个本轮交付链接，如 `[图表](成果/图表.png)`，也可单独写文件名。不要用示例、输入文件、草稿或代码块指定交付物。手机任务在独立任务目录及其指定的成品子目录取件。桌面模式核对当前工作目录、回合时间和文件标识。无法读取的沙盒路径不能直接作为本机文件发送。
- 支持 PDF，PNG、JPEG、GIF、WebP，DOCX、XLSX、PPTX、ODT、ODS、ODP，Markdown、TXT、CSV、TSV，以及 MP4、MP3、WAV。桌面模式将 Markdown 原样复制为 TXT。文件名前附任务编号，本机原件不改名。
- 同一批次按不含扩展名的文件名合并，忽略大小写。优先顺序为 PDF、图片、办公文档、普通文本、表格文本、音视频。需要收到两份时请分别命名，例如 `报告.pdf` 和 `报告插图.png`。
- 不设每批固定件数，单件最多 100 MiB。Windows 对暂存副本执行摘要和格式检查，VPS 核对临时上传标识、文件名、长度及摘要。VPS 两个收发区各限 1 GiB，句柄 24 小时后过期。多件回传可能超出被动回复额度，需机器人有主动发送权限，并在 VPS 配置中启用 `QQ_PROACTIVE=1`。入站收件规则见[网关说明](../qq-muse-relay/README.md#原始文件)。
- 桌面正文按页确认后才回传附件。独立任务先发送首屏结果，文件逐件等待前一条回执。状态未知时请先核对 QQ 和网关记录，避免重复。单个文件的校验失败不会取消其余合格文件。内容检测无法识别所有敏感信息，尤其是图片、压缩文档和元数据。

## 更新与回退

等任务、待答题和发件队列处理完，暂停 Windows 执行器与监听器，再停止网关。保留当前代码版本，备份仓库外的私有配置和状态目录。先更新 VPS，再让 Windows 使用同一版本，按需安装附件依赖。先启动网关，运行 `worker.py --check`，再启动所需的 Windows 组件。用无敏感内容的一条文字和一件小附件验证。

需要回退时先停收新任务，核对全部回执并停止两端组件，然后恢复两端同一旧版本。旧版本无法识别新格式的分帧回执和等待中附件，切勿带着未清的队列降级。已投递的内容不会随代码回退撤销，不要覆盖新状态或重放旧队列。

## 数据边界

* 任务目录以自动生成的六位编号命名。每个任务保留 `answer.txt`。运行中的任务遇到异常中断后，不会自动重做可能已产生副作用的操作。
* VPS 的 `FRONT_HOME/mobile_codex/queue.db` 保存任务、结果和投递状态。网关定期清理超过 30 天的已结束任务，部分去重标识仍保留。桌面数据库、任务成果、网关收发文件和平台消息有各自的留存周期。私有配置、运行目录、数据库、日志和附件都应放在仓库外。
* 同一数据目录只能由同一位用户、同一台执行器使用。切换设备时先停止旧执行器，核对未完成工作，再使用新的私有状态目录和独立队列。

## 离线测试

在单独的开发环境运行 `python -m pip install pytest -r requirements-attachments.txt`，从仓库根目录运行以下命令。测试使用临时目录、模拟事件和模拟 QQ HTTP 客户端，无需安装或启动真实机器人。

```sh
python -B -m pytest -p no:cacheprovider -q mobile_codex
```
