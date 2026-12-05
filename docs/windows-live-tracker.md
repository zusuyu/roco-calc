# RocoLiveTracker：Windows 窗口抓屏 + 在线对局识别一体工具

将 `windows_capture.py`（Windows MSS 窗口客户区抓屏）与 `stream_battle.py`（在线 CPU 识别与对局历史状态机）整合为单一工具：

- **每秒截取 5 帧**（默认 `fps=5`），仅截取游戏内容客户区（推荐 `1920×1080`，不含标题栏）；
- **最多暂存近 3 帧**（默认 `max_buffer_frames=3`），CPU 繁忙时自动淘汰并删除最旧未处理原图；
- **每处理完 1 帧立即删除原图 PNG**，只保留提取出的结构化对局历史（`battle_inferred.json`、`summary.json`、`timeline.json`、`session.json`）。

## 下载与使用

1. 在 GitHub Actions 的 `Build Windows live capture + OCR tracker` 任务产物中下载 `RocoLiveTracker-windows-x64`，解压后运行 `RocoLiveTracker.exe`（已内置 PP-OCRv4 CPU 模型与游戏数据表，无需安装 Python 或 Conda）。
2. 打开游戏并保持 `1920×1080` 窗口正常显示，在下拉列表选择“洛克王国：世界”。
3. 按 **F9** 或点「开始监控并识别 F9」，工具自动最小化；对战过程中实时推测回合与状态，再次按 **F9** 结束。
4. 结束后点击「打开结果目录」，查看生成的 `summary.json` 与 `battle_inferred.json`（目录中不留任何原图 PNG）。

> 若需要启用头像匹配以识别带昵称的精灵，可将本地下载好的 `web/assets/pets/` 放到 `RocoLiveTracker.exe` 同级目录；未放置时自动以纯 OCR 模式运行。
