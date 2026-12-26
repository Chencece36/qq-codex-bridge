# 让原会话读取普通选择

桌面监听器只读本机 Codex 会话新增的事件。启动前请确认该配置目录中的主会话可以向绑定的 QQ 私聊同步标题、问题、答复及状态。若有不同保密要求，建议单独使用一个 Codex 配置目录。仅使用手机发起的独立任务时，可以完全跳过本节。

按[执行器说明](../mobile_codex/README.md)配置 Windows，在仓库根目录运行 `python -I -B mobile_codex/desktop_watch.py`。监听器和原会话工具须使用相同的 `CODEX_BRIDGE_STATE`。工具从当前进程读取 `CODEX_THREAD_ID` 或 `CODEX_SESSION_ID`，不要手填或更改线程标识。

每组普通问题只选下面一种方式，不要重复发送。登录、凭据、安全确认和系统授权留在原客户端。不要将真实的敏感信息写进题目、选项或答复。

## 双端题卡

适用于需要在 QQ 回答后自动收起电脑题卡的情况。本机需要可用的 Tk 窗口环境。仅在有活动回合的桌面主会话中执行。把示例中的路径换成绝对路径，将问题作为 UTF-8 JSON 通过标准输入交给工具。自由回答题可省略 `options`。

~~~powershell
$before = $OutputEncoding
try {
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    $question = '{"questions":[{"title":"图表用什么配色？","options":["蓝色","绿色"]}]}'
    $question | & '<Python 可执行文件绝对路径>' -I -B '<仓库绝对路径>\mobile_codex\desktop_choice.py'
} finally {
    $OutputEncoding = $before
}
~~~

同一题只接受先写入的有效答案。整组完成后独立窗口会收起，QQ 上的历史消息仍可能可见。等待时保留原进程。只在 `status` 为 `done` 且 `answers` 中的 `idx` 和 `title` 与本次问题逐项相符时读取 `answer`。关闭、断线、冲突、超时或题目不符时不要代选。若明确在发布前返回 `offline`、`no_session` 或 `no_active_turn`，检查监听器和当前会话，或者改用本机原生提问。

## 原生题卡

保留 Codex 原生题卡时，可在主会话指令中加入下列示例。QQ 的答复不能自动关闭原生控件。不要为同一组问题再启动双端题卡。

~~~text
仅在本机直接发起的主会话中，需要普通选择或补充信息时，优先用 request_user_input_async 提问。不要重复向 QQ 发消息。
等候期间若桌面还未回答，在当前线程的命令行运行
& '<Python 可执行文件绝对路径>' -I -B '<仓库绝对路径>\mobile_codex\desktop_answer.py' --wait 60
仅在当前问题和 idx 均匹配时使用 answers。pending 或 partial 时可继续读取。local 表示以桌面答复为准。未连接、超时或冲突时不要代选。不要更改线程标识。
QQ 回答限普通选择或补充信息。系统权限、登录、安全确认、身份验证必须留在原客户端完成。不得把敏感数据写入问题。
~~~

监听器通过本机会话文件识别事件，格式变化可能影响识别。首次启动不会补发已有历史。面板的桌面运行状态每隔约 45 秒续期，超过 120 秒未更新就不再显示。卡住提醒默认 15 分钟，每个回合最多提醒一次。可在状态目录的 `stall-minutes.txt` 写入 5 至 120 之间的整数。正在等待普通选择时暂停提醒。

原会话需要有运行上述命令的能力。收到 QQ 回执只表示网关记录了答案，不代表助手已经消费。读取结果仅供同一主会话使用。
