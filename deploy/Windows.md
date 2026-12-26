# Windows 登录后自动启动

在仓库根目录使用当前用户的普通 PowerShell 窗口。先按[执行器说明](../mobile_codex/README.md)配置 VPS、绑定本人的 QQ 私聊，并核验 OpenSSH 主机指纹和非交互登录。将仓库、Python 和 Codex 放在受信任的固定位置，避免其他用户可以改写启动文件。

两个组件独立安装，只选需要的组件。

| 组件 | 登录后会发生什么 |
| --- | --- |
| `Worker` | 运行 `mobile_codex/worker.py`，自动接收并执行本人从 QQ 提交的排队任务，回传结果。关机和注销期间任务保留在 VPS。 |
| `Desktop` | 运行 `mobile_codex/desktop_watch.py`，监控本机符合条件的 Codex 会话新增记录，向绑定的 QQ 私聊转发问题、完成答复和异常。这也可能涉及其他项目。确认允许这些内容经过 VPS 和 QQ 后再启用。 |

## 设置持久用户变量

使用 Python 3.11 或更高版本的 `pythonw.exe`。脚本将绝对路径写入计划任务。以下命令写入当前用户环境，不会保存 SSH 密钥、QQ 凭据或登录密码。已有配置时跳过对应的设置。仅安装 Desktop 时可跳过 `CODEX_BRIDGE_CLI`。

~~~powershell
$pythonw = (Resolve-Path -LiteralPath (Read-Host 'pythonw.exe 的绝对路径')).ProviderPath
$sshAlias = Read-Host '已核验的 OpenSSH 主机别名'
[Environment]::SetEnvironmentVariable('CODEX_BRIDGE_SSH', $sshAlias, 'User')

$cli = (Resolve-Path -LiteralPath (Read-Host '原生 codex.exe 的绝对路径')).ProviderPath
[Environment]::SetEnvironmentVariable('CODEX_BRIDGE_CLI', $cli, 'User')
~~~

若 VPS 仓库不在 `~/qq-codex-bridge`，同样设置用户变量 `CODEX_BRIDGE_REMOTE_DIR`。需要自定义存储位置时，按执行器说明将 `CODEX_BRIDGE_ROOT`、`CODEX_BRIDGE_STATE`、`CODEX_HOME` 设为绝对路径。临时的 `$env:` 设置不会跨登录保留。

**附件默认关闭。** 允许自动传送符合条件的成品时，先为上述 `pythonw.exe` 同目录的解释器安装并核对依赖，成功后再设置开关。改为 `'0'` 可关闭。该开关同时用于两种组件。压缩文档、图片等可能包含程序无法识别的隐私信息。环境变量改动在下次重新登录后对新进程生效。

~~~powershell
$python = Join-Path (Split-Path -Parent $pythonw) 'python.exe'
& $python -m pip install -r requirements-attachments.txt
if ($LASTEXITCODE -ne 0) { throw '安装附件依赖失败' }
& $python -I -B -c "import PIL, pypdf, defusedxml"
if ($LASTEXITCODE -ne 0) { throw '请检查执行器所在的 Python 环境' }
[Environment]::SetEnvironmentVariable('CODEX_BRIDGE_ATTACHMENTS', '1', 'User')
~~~

## 安装和查看

每行独立执行。加 `-WhatIf` 可预览安装或移除。安装只创建当前用户的登录触发任务，使用普通权限，无需提供密码。下次登录 Windows 时才启动，锁屏后可继续工作。

~~~powershell
.\deploy\windows-autostart.ps1 -Action Install -Component Worker -Pythonw $pythonw
.\deploy\windows-autostart.ps1 -Action Install -Component Desktop -Pythonw $pythonw
~~~

~~~powershell
.\deploy\windows-autostart.ps1 -Action Status -Component Worker
.\deploy\windows-autostart.ps1 -Action Status -Component Desktop
~~~

`ready` 表示计划任务已就绪，`running` 表示进程运行中。重新登录后，在本人 QQ 私聊发送 `Codex 状态` 验证执行器连接。排障可查看 `CODEX_BRIDGE_STATE` 下的 `worker.log` 或 `desktop.log`。

## 分别移除

~~~powershell
.\deploy\windows-autostart.ps1 -Action Remove -Component Desktop
.\deploy\windows-autostart.ps1 -Action Remove -Component Worker
~~~

任务名称根据用户、仓库位置和组件生成。脚本拒绝覆盖同名任务，移除时会核对身份标记、用户和启动命令。移动仓库前先在原目录移除，变更 Python 路径时也需重装。移除会取消将来的启动，保留环境变量、任务文件和日志。已运行的进程可能继续同步，待在途任务结束后注销 Windows 即可停止。
