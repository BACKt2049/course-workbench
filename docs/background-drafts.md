# 后台文字草稿

在桌面工作台打开一条已接纳的待办，填好要求和备注，点击 **交给 AI**。工作台会先保存编辑，再给这一版任务加委托标记。可以在同一处 **撤回委托**。如果编辑、取消或接管任务，原来的认领失效。需要再次起草时重新点击按钮。直接把标记写进文字、导入的聊天内容或其他任务的授权都不能触发执行。

- Windows 在当前用户登录时和每 10 分钟检查一次，每轮最多选一条。可关闭工作台和 T3。电脑关机、睡眠或退出登录时不执行，不主动唤醒电脑。
- 每个北京时间自然日最多发起 3 次后台执行。按优先级、截止日期、委托时间排序。超出额度的委托留到次日，已开始的失败、取消和超时也计入当天。不会自动重试同一次委托。
- 仅使用 Codex CLI 当前账户起草文字。发送经筛选的标题、可共享要求、备注和截止时间。聊天来源的详情、原始会话和附件不主动带入。请勿将敏感内容粘进委托字段。仅本机来源及已停用来源禁止交接。
- 单次生成最长 8 分钟。执行时查看任务详情的 **成果与进度**。成功后在 **打开工作区** 中按所示相对路径找到 `AI 初稿.md`。保持原有验收流程，交付和外部平台提交需单独处理。
- 切换到待验收会产生新版本。详情页若仍显示旧版，可点击 **任务已更新，重新载入后验收**。已关闭的旧委托不会因恢复来源或重启自动执行。

## 本机管理

在项目根目录执行。把 `$data` 设为包含已有 `inbox.db` 的目录。以下命令只管理后台草稿，保留前台手动操作。

~~~powershell
$python = (Resolve-Path .venv\Scripts\python.exe).Path
& $python -I -B scripts\beiyang_background.py status --data-dir $data
& $python -I -B scripts\beiyang_background.py pause --data-dir $data
& $python -I -B scripts\beiyang_background.py resume --data-dir $data
~~~

`pause` 阻止后续认领，运行中的草稿在下一次检查时停止。已经发给模型的内容无法撤回。`resume` 只恢复仍有效的队列。状态文件 `agent-background/last.json` 只记录巡检时间和状态。

## 注册和排查

安装包含上述按钮的桌面工作台，准备项目虚拟环境并登录 Codex CLI。将 `$codex` 设为本机可信的原生 `codex.exe` 完整路径。注册脚本使用当前用户的普通权限，不保存登录密码。

~~~powershell
.\scripts\register_beiyang_background.ps1 -DataDir $data -CodexExe $codex
Get-ScheduledTaskInfo -TaskName 'BeiyangWorkbench-AutoDraft'
~~~

保留项目目录和虚拟环境。更换路径或卸载前可以先暂停，再从任务计划程序移除本项目的 `BeiyangWorkbench-AutoDraft`。应用升级后请确认详情页仍含委托按钮。
