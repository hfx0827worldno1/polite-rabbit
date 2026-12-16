# 礼貌兔兔 Windows v1.1.0

贴靠微软商店官方 WhatsApp 桌面版的窗外只读伴读翻译助手：绝不注入目标进程、绝不做内置浏览器套壳扫码登录、绝不自动按回车发送。

## v1.1.0 核心能力（1:1 对齐 Mac 原版）

1. **右侧无缝吸附伴读栏（默认主力）**：
   - 无焦点抢占（`WS_EX_NOACTIVATE`）紧贴官方 WhatsApp 主窗口右边缘，随窗口移动/缩放自动跟随，最小化或切后台自动隐藏，靠屏幕右边缘空间不足时自动触发防出屏内嵌吸附。
   - 原生 COM `IUIAutomation` + 启发式列表气泡双引擎只读抓取可见英文气泡，支持「仅对方 | 双向」、「侧栏 | 悬停」、暂停与设置一键切换。
2. **鼠标悬停气泡中文浮窗**：
   - 切至「悬停」模式后，鼠标停在英文气泡上约 150ms 自动弹出中文浮窗（含复制与朗读按钮），移开自动消失，支持高分屏与多显示器 DPI 坐标对齐且绝不遮挡原气泡。
3. **输入框上方轻量状态胶囊与三语气无损替换**：
   - 完整保留 `Alt+Enter` / 智能 `Tab` / `Alt+T` 中译美式口语（加州达人轻松风 / 商务正式风 / 售后安抚客服风 / 自定义）原地替换与 `Alt+Q` 划词浮窗、Edge 拟人朗读。
   - 仅限官方 WhatsApp 桌面版消息输入框触发（屏蔽同名浏览器标签与搜索框），粘贴前校验剪贴板未被他程序改写；含大图或无法完整备份的截图时主动取消以防原图丢失，严禁自动按回车发送。
4. **本机 SQLite 持久化译文缓存与系统凭据托管**：
   - 译文缓存于 `%APPDATA%\PoliteRabbit\cache.db`（WAL + LRU 默认容量 10,000 条 + 并发去重，新写入与同键更新仅存原文摘要与译文，不落盘原始明文原文；若从旧库升级并希望清理历史明文记录，请先备份后再清空旧库）；同一模型、提示词与翻译方向下，在本地缓存可读且命中、未超出 10,000 条容量淘汰或清空前，同一句话只调用一次 Gemini 接口。
   - Gemini API Key 托管在 Windows 凭据管理器中，`%APPDATA%\PoliteRabbit\config.json` 不落盘明文密钥（旧版明文配置启动时自动回读核验后迁移）。
5. **开机自启、完整托盘菜单与控件树诊断导出**：
   - 单实例互斥防双开、托盘一键切伴读/悬停/仅对方与双向/三语气/暂停/开机自启（`HKCU\...\Run`，校验当前程序路径），并内置「一键导出控件树诊断日志」（全脱敏骨架、白名单控件 ID/类名、零密钥）。

## 怎么用

1. 直接运行单文件成品 `PoliteRabbit-Win.exe`（或源码运行 `python -m pip install -r requirements.txt && python main.py`）。
2. 首次启动打开「礼貌兔兔设置」，填入 Gemini API Key，点「测试连通性」（验证通过自动保存）再点「保存」。非敏感配置保存在 `%APPDATA%\PoliteRabbit\config.json`，密钥保存在 Windows 凭据管理器，缓存保存在 `%APPDATA%\PoliteRabbit\cache.db`。
3. 打开微软商店官方 WhatsApp 桌面版，伴读栏即自动贴靠右侧并翻译当前屏幕气泡；在输入框输入中文后按 `Alt+Enter`（或自选热键）原地转为美式英文，核对后再手动按回车发送。

## 本地自检与云端打包

```bash
python3 -m unittest discover -s tests -v
```

在 Windows 上打包单文件 exe：

```powershell
powershell -ExecutionPolicy Bypass -File build_win.ps1
```

推到 GitHub 总仓 `hfx0827worldno1/polite-rabbit` 后，`.github/workflows/build-windows.yml` 会在云端真实 Windows（`windows-latest`）自动执行全量单测、跨进程 COM UIA 模拟宿主实测、单文件 `PoliteRabbit-Win.exe` 编译及 `--self-check` 冒烟核验。
