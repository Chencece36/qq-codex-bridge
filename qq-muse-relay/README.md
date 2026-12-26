# QQ 私聊网关

网关在 Linux 上使用 Python 3.11 或更高版本与 QQ 官方机器人接口通信。它主动连接 QQ WebSocket，不监听公网端口。仅处理绑定用户的私聊和按钮事件。群聊和其他账号的事件直接丢弃。

## 部署

1. 在 QQ 开放平台创建机器人，启用私聊和所需的交互能力。按平台要求配置机器人出口和可用权限。
2. 使用独立的普通 Linux 用户，将仓库放在该用户的主目录下。以下命令从仓库根目录执行。将应用凭据放在仓库外的私有配置文件中。

~~~sh
python3 -m venv .venv
.venv/bin/python -m pip install websocket-client
umask 077
mkdir -p ~/.config/qq-codex-bridge
touch ~/.config/qq-codex-bridge/bridge.env
chmod 600 ~/.config/qq-codex-bridge/bridge.env
~~~

3. 编辑该文件。每行填写一个值，不加引号，不解析 shell 表达式。三个空值必须填写，其中 QQ_OWNER_OPENID 是该机器人收到的私聊用户标识。

~~~ini
QQ_APP_ID=
QQ_APP_SECRET=
QQ_OWNER_OPENID=
QQ_PROACTIVE=0
QQ_MUSE_ENABLED=0
~~~

4. 先启动一个网关实例，完成首次绑定后再启动电脑端或运行 SSH 命令。长期运行时可由服务管理器托管同一命令。确保 SSH 任务和网关使用同一 Linux 用户及配置。

~~~sh
.venv/bin/python -I -B qq-muse-relay/front/qq_front.py
~~~

5. 用绑定的 QQ 私聊发送「Codex 状态」。网关将指令交给 mobile_codex。正常回复使用原消息的被动回复额度。长任务或电脑离线可能导致窗口过期。只有账号具备主动消息权限且本人启用 QQ_PROACTIVE=1 时才会使用主动发送。客户端未提供按钮时可用文字回答。

FRONT_HOME 默认在 ~/.local/share/qq-codex-bridge，可指定其他绝对目录。首次运行时由网关创建，也可预先建好权限为 700 的空目录。网关把角色、应用 ID 和私聊用户标识的联合摘要写入 .identity。网关和 SSH 入口都核对这份摘要。轮换应用密钥不影响绑定。切换机器人、用户或模式时请用新目录。旧版非空目录不会自动绑定，请单独保管或清理。

已处理的发件包保留成功、失败或状态未知的回执。网络超时可能发生在 QQ 已经接收之后，程序会记录为未知并避免自动重发。中断留下的 .sending 表示投递结果待核对，程序不会自动重发。超过 24 小时仍不确定时，清理程序会移除包内正文并保留一份状态未知的回执。此规则仅针对网关发件包，任务记录和本机文件另行保留。

## 原始文件

绑定用户单独发来的附件由网关接收。每条最多处理四件，每件至多 100 MiB，实际还受 QQ 平台限制。请把电脑任务指令和文件分开发。收件区的附件不会自动执行，也不会作为 Codex 指令。

在 Windows 配置已核验主机密钥的 OpenSSH 别名 CODEX_BRIDGE_SSH。若仓库不在默认的 ~/qq-codex-bridge，另设 CODEX_BRIDGE_REMOTE_DIR。下面的命令依次列出收件、保存原始附件到一个新文件、暂存待发送成品。

~~~powershell
python -I stage_qq_windows.py --list
python -I stage_qq_windows.py --get HANDLE saved.pdf
python -I stage_qq_windows.py report.pdf
~~~

将 HANDLE 换成列表中的 upload_id。暂存命令只返回收据。任务成品由 mobile_codex 校验后放入发件队列，网关用 QQ 原生消息投递。签名匹配且不超过 30 MiB 的 JPEG、PNG 和 GIF 走图片消息，MP4 走视频消息，其他文件按原件发送。多件结果按回执推进，可能超过单条消息的被动回复额度。需要连续主动发送时请核对机器人权限和 `QQ_PROACTIVE` 配置。文件句柄 24 小时后失效，收件区和发件区的原件各限 1 GiB。网关启动时和运行期间每 5 分钟清理过期原件，停机期间到期的文件在下次启动后清理。签名下载地址不会提供给本地客户端。

## 独立 Muse 模式

给 Muse 使用另一套 QQ 机器人、独立的低权限 Linux 用户、私有目录和 SSH 别名。不要把能访问电脑任务队列的 SSH 身份交给 Muse。该用户的配置使用 QQ_MUSE_ENABLED=1，其他部署步骤相同。只运行网关，勿在该用户下启动 Codex 执行器。此模式下私聊进入单独的收件队列，禁用 Codex 命令和按钮处理。

在 Muse 运行环境使用该专属别名。实现只提供收发接口，不包含模型。外部助手负责定期拉取、决定如何回复以及提供回复正文。

~~~sh
python3 -I qq-muse-relay/muse.py poll
python3 -I qq-muse-relay/muse.py reply MESSAGE_ID < answer.txt
python3 -I qq-muse-relay/muse.py reply MESSAGE_ID --choice 摘要 --choice 详细说明 < question.txt
~~~

poll 返回 JSON，message 为空表示暂无消息。取到消息后，用返回的 id 替换 MESSAGE_ID，并在十分钟内回复一条不超过 1600 字符的 UTF-8 文本。未答的消息会在租约到期后再次可取，收件保留 24 小时。回复对象由原始私聊确定，每条只能提交一次。queued 表示进入出站队列，尚未确认 QQ 投递。附件可用前述下载命令获取。

上面两条 reply 命令每次任选一种。带选项的回复接受 2 到 10 个互不重复的单行选项，每项至多 100 字符，问题、提示和编号选项合计至多 1450 字符。支持按钮时，点击只会把序号填进输入框，用户可编辑后发送。也可以直接回复数字。下一次 poll 会收到这条普通私聊，选项含义由外部助手结合上下文判断。按钮不能启动任务或批准权限。

## 离线验证

~~~sh
python3 -I -B qq-muse-relay/test_gateway.py
~~~

测试使用临时数据库和模拟的 QQ 及 SSH 接口，包括故意制造的发送超时。无需填写真实账号。
