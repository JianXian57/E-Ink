# E-Ink 电子水墨屏

对于商超常见的电子标签，重烧录后可做自定义电子水墨屏。本项目针对 XX型号水墨屏 提供了一套 生成图片、通过蓝牙、定期向水墨屏进行推送的机制，让水墨屏变更为一个AI额度的看板。

目前看板设计如图所示：
看板图

E-Ink 在 Windows 上定期查询 AI 额度和 API 余额，渲染为 400×300 黑白红 PNG，并可通过蓝牙更新已绑定的三色墨水屏。只生成图片时无需连接设备。

| 默认数据源 | 本地认证方式 |
| --- | --- |
| Codex | 已登录的 Codex CLI |
| DeepSeek | `DEEPSEEK_API_KEY` |
| GPTeam | `GPTEAM_API_KEY` |
| Halion | 独立 Chrome 登录状态 |
| CodeKey | `CODEKEY_API_KEY` |

在 `provider_config.json` 中启用或停用来源，在 `display_config.json` 中调整名称和展示位置。JoyAgent、火山引擎 Agent Plan 和 SheepAPI 默认停用。

## Windows 安装

需要 Windows 10/11、Python 3.10+、微软雅黑 Bold 与 Arial Bold。Halion 需要本机安装 Chrome。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dashboard.txt -r sender/requirements.txt
Copy-Item config.example.env .env
```

在 `.env` 填入启用来源的密钥。Codex 先用 CLI 登录。Halion 首次运行下列命令，在打开的独立 Chrome 窗口里手动完成登录：

```powershell
.\.venv\Scripts\python.exe -m collectors.collect_all --halion-login
```

## 运行

```powershell
# 查询实时数据并生成 output/dashboard.png
.\dashboard.cmd preview

# 直接从已有本地数据重新渲染
.\.venv\Scripts\python.exe -m dashboard.merge_data
.\.venv\Scripts\python.exe -m renderer.cli
```

要使用蓝牙，将 [设备配置示例](sender/device_config.example.json) 复制为 `sender/device_config.json`，填入实际蓝牙名称和地址。当前发送器支持已验证的 `v1.10-gr5513` 固件和 `0x16` SSD1683 驱动，保持配置中的 `write_enabled: false`。单次传图使用下列入口，设备回执表示已接受刷新请求，屏幕显示需通过目视确认。

```powershell
.\.venv\Scripts\python.exe -m sender.send_image output/dashboard.png --allow-once
```

定时更新、任务管理和日志见 [Windows 自动更新](docs/automation.md)。设备协议和本地测试见 [BLE 发送](sender/README.md)。

## 目录结构

- 根目录的 `dashboard.cmd` 是手动入口，支持 `once`、`force`、`preview` 和 `status`。定时任务使用 `automation.py`。
- `scheduler/` 管理更新判断和本地历史，`collectors/` 管理采集器和单源查询。
- `dashboard/` 负责数据合并和校验，`renderer/` 负责生成图片，`sender/` 负责蓝牙传图。
- `core/` 存放共享配置和文件工具，`tools/windows/` 存放低频 Windows 脚本。

## 测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
.\.venv\Scripts\python.exe -m unittest sender.test_sender sender.test_golden_trace
```

常规测试使用合成数据与模拟蓝牙。可选的实机记录回放需要本机保留原始测试图片和脱敏通信记录，在干净克隆中会自动跳过。安装后的 `.env`、设备地址、登录资料、实际数据、生成图片和任务日志均由 Git 忽略。
