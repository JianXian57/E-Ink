# E-Ink 电子水墨屏

对于商超常见的电子标签，重烧录后可做自定义电子水墨屏。本项目针对 **4.2 英寸、400×300 黑白红三色 BLE 电子价签**（实测屏幕驱动为 SSD1683，编号 `0x16`，固件为 `v1.10-gr5513`） 提供了一套 生成图片、通过蓝牙、定期向水墨屏进行推送的机制，让水墨屏变更为一个AI额度的看板。

## 简介

### 看板图

![E-Ink 项目生成的 400×300 黑白红看板示例](docs/dashboard-example.png)

图片目前设计从上至下、从左至右分块如下：
+ 顶部：日期、最后更新时间、电池电量（来源于电压）
+ API余额：展示 DeepSeek API 余额，可自行添加数据源
+ 日历
+ Codex：标题栏显示剩余重置卡数量，以及最旧重置卡过期时间（快过期那张）；左栏是剩余5h额度以及刷新的时间，右栏是周额度以及刷新的时间。【适用于ChatGPT Plus套餐】
+ 自定义栏：一个自定义栏，可以存放一些内容

E-Ink 在 Windows 上定期查询 AI 额度和 API 余额，渲染为 400×300 黑白红 PNG，并可通过蓝牙更新已绑定的三色墨水屏。只生成图片时无需连接设备。

### 数据源

| 本文介绍的数据源 | 本地认证方式 |
| --- | --- |
| Codex | 已登录的 Codex CLI |
| DeepSeek | `DEEPSEEK_API_KEY` |

基于本项目，借助 AI 助手您可以自己设计自己想要的格式。主要逻辑已经写好。

在 `provider_config.json` 中启用或停用来源，在 `display_config.json` 中调整名称和展示位置。如果只需要本文介绍的两项数据，可只启用 `codex` 和 `deepseek`。

## Windows 安装

需要 Windows 10/11、Python 3.10+、微软雅黑 Bold 与 Arial Bold。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dashboard.txt -r sender/requirements.txt
Copy-Item config.example.env .env
```

在 `.env` 中填写 `DEEPSEEK_API_KEY`。Codex 额度查询复用已登录的 Codex CLI。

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

## 感谢

感谢项目协作者：GPT-6.2 Sol High。

## 许可证

E-Ink 采用 [MIT 许可证](LICENSE)。随项目附带的 AgentMing 参考代码保留其[原许可证](sender/reference/agentming/LICENSE)。
