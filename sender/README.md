# 单次 BLE PNG 发送

Sender 独立读取已有 PNG，不查询额度、不合并数据、不渲染模板。
支持已验证的 v1.10-gr5513 固件及 0x16 SSD1683 驱动。使用前复制 device_config.example.json 为 device_config.json，并填写实际设备名称和地址。

## 使用

在项目根目录使用现有虚拟环境：

```powershell
.\.venv\Scripts\python.exe -m pip install -r sender/requirements.txt
.\.venv\Scripts\python.exe -m sender.ble_probe
.\.venv\Scripts\python.exe -m sender.image_encoder output/dashboard.png
.\.venv\Scripts\python.exe -m sender.send_image output/dashboard.png --dry-run
.\.venv\Scripts\python.exe -m unittest sender.test_sender sender.test_golden_trace -v
.\.venv\Scripts\python.exe -m sender.golden_trace
```

默认探测仅扫描、枚举和读取白名单设备信息，不订阅通知、不写应用命令。
输出 `output/ble_probe.json`。存在多个价签时可通过 `--address` 精确选择。

发现超时集中配置为 `device_config.json` 的 `scan_timeout: 120`，目标名称和地址均已绑定。
无参数探测与发送都在完整匹配后立即停扫，连接复用当次发现的 Windows BLEDevice，
避免按地址字符串连接触发第二次隐式扫描。连接后另读GATT名称、版本并核对服务。
没有完整地址与名称绑定时保留扫描窗口，避免多个同名价签中误选第一个。
单次扫描超时明确失败，不自动重新扫描；不以持续连接解决发现慢的问题。

检查设备主动上报的 RLE/槽位能力（只订阅 EPD 通知，无 INIT 或其他应用命令）：

```powershell
.\.venv\Scripts\python.exe -m sender.ble_probe --name NRF_EPD_XXXX --address 02:00:00:00:00:01 --listen-seconds 5 --output output/ble_capabilities.json
```

此可选步骤会设置标准通知 CCCD，结束后取消订阅并断开。未收到的能力保留 null，
不会用开源项目的示例通知冒充实机结果；通知不足时不自动发送 INIT 补查。

首次实机传图须经用户确认。推荐使用一次性授权，不修改配置文件中的 `write_enabled: false`：

```powershell
.\.venv\Scripts\python.exe -m sender.send_image output/dashboard.png --allow-once
```

`--allow-once` 只在本次调用的内存副本中开启写入，强制连接重试次数为0，成功或失败均撤销。
报告记录 `one_time_write_permission` 和 `write_permission_revoked`。配置文件始终保持写保护，
下一次不带此参数运行仍会在连接前被拒绝。异常退出不会在磁盘遗留开启的权限。

以下常规入口仍服从配置文件写保护；只有已明确启用长期写入配置时才会实际发送：

```powershell
.\.venv\Scripts\python.exe -m sender.send_image output/dashboard.png
# 可选，仅重试尚未发出应用命令的连接阶段：
.\.venv\Scripts\python.exe -m sender.send_image output/dashboard.png --connect-timeout 25 --connect-retries 1
```

已经激活虚拟环境时，等价入口为 `python -m sender.send_image output/dashboard.png`。
运行前请退出卖家网页的蓝牙连接，唤醒价签，保持在电脑附近。
Windows 蓝牙权限与实际 Windows 用户会影响可用性，受限沙箱的探测失败不代表设备故障。
任意工作目录调用脚本时，配置与报告基于项目路径解析；图片参数按调用者指定的路径解析。

## 行为与结果

仅接受 400×300、无透明像素、纯黑白红的单帧 PNG，拒绝自动缩放、灰度化、抖动和 JPEG。
编码输出位于 `output/ble_encoded/`，`roundtrip.png` 为本地校验预览；源 PNG 不改动。

发送前重新核对固件和 GATT；订阅 EPD 通知，先确认原驱动为十六进制 `16`（SSD1683）。
按照成功网页 Golden Trace 发送两个不同阶段的无参数 `01`：连接初始化和上传初始化。
沿用已存型号，不发送 `01 02` 或 `01 16`；这两阶段不属于失败重试。
其他型号立即停止。设备必须明确报告 `rle=1` 和可用槽位。
完整应用写入顺序为 `01 → 31 00 00 → 01 → 两个位平面 → 31 01 00 → 05`。
使用 `31 00 00` 选择写入槽位0，再次 INIT 并等待新的能力通知，然后发送两个RLE位平面，发送 `31 01 00`
选择槽位0用于显示，最后一次 `05` 普通刷新。会写入/覆盖槽位0图片，不改变驱动或引脚。
收到有效 SID 后调用卖家原有 `/ecc/check` 接口；未授权、需要激活或网络校验失败均停止。
SID 只留在内存和这一次 HTTPS 请求中，不写日志或报告。不会执行激活、签名、OTA 或清残影。

RLE 包不拆开编码记录；默认每包最多242压缩字节（含命令和flag总计244）。
遇到较小的实际 MTU/写入上限时在本地重新生成适配的完整编码记录，绝不超长发送。
控制命令使用 `response=True`；每个位平面独立计数，连续10个图像包使用 `response=False`，
第11包使用 `response=True`，随后重复这一节奏。所有写调用按顺序 await，确认包完成后才继续。
上传 INIT 写响应后至少等待0.20秒，末包后等待0.30秒，不额外添加图像包间休眠。
两次 INIT 都必须返回新的槽位、MTU/RLE 和授权通知；选槽、显示选槽及刷新都等待新的槽位回执。
没有日历、轮播、休眠、清屏、OTA、引脚、恢复出厂或局部刷新命令。
写入、初始化或刷新失败均不重放；重连重试仅发生在任何应用命令发出之前。
连接期间使用项目内锁避免启动第二个发送实例。

`output/ble_send_result.json` 区分：

- `data_write_complete`：全部图像写调用完成，不等于物理屏幕刷新完成。
- `image_payload_bytes_written`：提交完成的压缩字节数。
- `image_payload_bytes_acknowledged`：仅计数带 ATT 写响应图像包的负载；当前图片为477字节，不能代表整幅图像已提交显示。
- `gatt_writes_acknowledged`：当前图片为7次（5次控制和2次图像），不等于固件图像CRC或屏幕完成回执。
- `slot_observations`：记录实际槽位数量、掩码和选择值；当前依次观察到掩码1、0、1，不推断其未公开业务含义。
- `observed_capabilities`：失败时也保存安全的型号/RLE/槽位观察值，不保存 SID 或原始通知。
- `refresh_command_accepted`：普通刷新命令收到 GATT 写响应。
- `screen_refresh_confirmed`：默认 null；固件缺少已验证的物理刷新完成回执，需人工观察。
- `status=awaiting_visual_confirmation`：数据和刷新请求已发完，不能据此断言屏幕实际显示正确。

发送后观察 30 秒并主动断开。断线、忙或超时明确记录失败阶段，不能自动连续刷新。
`output/ble_send_plan.json` 只是离线计划，不代表连接或传图成功。

## 文件

`ble_probe.py` 负责只读及可选被动通知探测；`image_encoder.py` 负责纯本地位平面与 RLE 校验导出；
`rle_codec.py` 负责独立的有界压缩、解压和记录边界分包；
`protocol_adapter.py` 负责已核对协议、通知解析与卖家授权；`ble_sender.py` 负责单次 BLE 生命周期；
`python -m sender.send_image` 为命令入口；`common.py` 只提供 Sender 路径和报告写入；
`device_config.json` 保存目标与超时；`test_sender.py`、`test_golden_trace.py` 不连接硬件、网络或采集器。
离线编码对照使用 [AgentMing 的参考实现](reference/agentming/bleprobe.py)，原 MIT 许可证随文件保留。

## Golden Trace 离线验证

真实成功记录为 `output/ble_trace.json`，含私有授权标识，只留在本机，已添加忽略规则。
`python -m sender.golden_trace` 通过字段白名单生成
`sender/fixtures/epdiy_success.sanitized.json` 和 `output/ble_golden_comparison.json`。
脱敏样例保留完整图像包、槽位通知和相对时序，删除 SID、设备标识、绝对时间及无关配置/遥测。
测试仅用明确标注的合成授权值；生产发送器不读取 Golden Trace 或固定图像字节。
实机回放需在本机保留 `fixtures/dashboard_golden.png` 和对应脱敏记录。这些文件可能含历史看板数据，留在本机。
Golden离线比较默认使用此基准图，当前 `output/dashboard.png` 可正常随模板字体变化而更新。
当前成功记录58条：42 TX（其中1条为开启通知）、16 RX，实际应用写入41次。
图像BW26包6108字节，红色10包2246字节，RLE共8354字节，所有图像包和写响应模式均逐字节/逐项一致。
槽位原始文本为 `slots=8 0x1 0` 和 `slots=8 0x0 0`，旧正则拒绝合法的 `0x` 前缀是原阻塞原因。
干净克隆缺少本机实机回放文件时仅跳过回放用例，常规测试使用合成图片和虚拟设备配置。

正常连接收到的 `t=... bat=...` 会在结束后写入独立 `data/device_state.json`。
电压缓存有效期为 6 小时。无法验证设备身份或电压时，渲染空心电池图标。
