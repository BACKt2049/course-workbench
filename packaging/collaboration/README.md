# 北洋工作台 · 主动协作 4.1.0

**这是 Windows x64 协作界面增量更新，适用于已安装的北洋工作台 4.0.5.1 和 4.0.6。** 主程序版本号保持不变。首次安装请勿使用此更新包。

## 使用方法

1. 保存编辑，退出工作台。下载 `BeiyangWorkbench-Collaboration-4.1.0-win-x64-Update.exe`，用同一发布页的 `SHA256SUMS.txt` 核对文件。
2. 以当前用户身份运行更新包。它会校验原版页面，在原目录备份并替换 `_internal/bridge/workbench.html`。页面被手动修改或备份冲突时会停止。
3. 重新打开工作台，在 **AI 助手 → 协作动态** 查看执行中、需要接手、待验收、交付和截止状态。从“今天”的汇总入口也可以进入。点击任务可查看详情。

更新包不更改主程序、消息读取、数据库、数据目录、后台注册和外部通知设置。需要回退时退出工作台，在更新包所在目录运行 `.\BeiyangWorkbench-Collaboration-4.1.0-win-x64-Update.exe /rollback`。

## 兼容范围

- 桌面端沿用已安装版本的本地接口，执行记录最多取最近 200 条，巡检显示最近一轮状态。旧接口不提供完整的后台授权、消息分类统计或 T3 投递回执。界面更新不会补装后台服务。
- `BeiyangWorkbench-Collaboration-4.1.0-Source.zip` 单独提供协作功能的源码补丁、安装器源码和测试。它适用于本项目已有的源码环境。补丁包含本机三小时异常统计、Codex 进度、可选 T3 通知和只读 `resolve_event`。后台起草仍需在本机明确点选“交给 AI”，北京时间每天最多 3 次。T3 外部唤醒默认关闭。
- 增量包已用两版原始页面验证覆盖、重复安装、回滚、改动保护和合成任务交互。未做真实模型调用或外部通知投递测试。Windows 更新包未做代码签名。

## 开发者验证

源码包内的 `collaboration.patch` 仅包含主动协作和相关测试的变更。基线为 `1f35db7b3b5e4da441bafc182973f3986c5af350`。请在具有该基线和 v4.0.5.1 历史的干净开发环境中检查补丁，保留原有数据目录与个人配置。源码包内的 `packaging/collaboration` 是独立的界面更新器构建工具。

将补丁和上述构建工具按目录结构放到开发环境根目录后，可在 Windows x64 上使用已配置的 Python 3.12、Playwright Chromium 和 .NET Framework 4.x 编译器进行验证。

~~~powershell
git apply --check collaboration.patch
git apply collaboration.patch
python -B packaging/collaboration/build.py
python -B packaging/collaboration/verify.py
~~~

构建工具从两个基线提取页面差异，更新包只包含界面变更片段。测试仅使用临时目录和合成数据。后台起草与通知的使用范围见补丁中的 `docs/background-drafts.md`。
