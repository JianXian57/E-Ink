# Windows 自动更新

任务名 `AI-Eink-Dashboard`，当前用户登录延迟60秒运行一次，另有每30分钟无限重复触发器。
任务使用项目绝对路径、现有 `.venv\Scripts\pythonw.exe` 和项目工作目录，不要求管理员，不用SYSTEM，
不保存Windows密码，也不修改任何平台认证。使用当前用户的 [InteractiveToken](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskschedulerschema-logontype-principaltype-element)，注销后不运行；登录后恢复。
周期触发器未设置Duration，因此[无限重复](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskschedulerschema-duration-repetitiontype-element)。

## 使用

在项目目录中运行，或双击对应CMD：

| 操作 | 命令 | 双击入口 |
|---|---|---|
| 正常检查 | `.venv\Scripts\python.exe automation.py --once` | `dashboard.cmd once` |
| 强制刷新 | `.venv\Scripts\python.exe automation.py --force` | `dashboard.cmd force` |
| 仅预览 | `.venv\Scripts\python.exe automation.py --dry-run` | `dashboard.cmd preview` |
| 最近结果 | `.venv\Scripts\python.exe automation.py --status` | `dashboard.cmd status` |

每次正常/预览调用都查询五个平台。30分钟查询周期由任务计划控制，调度器不以“采集结束时间”再次限流，
避免40秒采集耗时导致每隔一次定时触发被误跳过。强制模式绕过变化阈值和防抖，仍受单实例锁、认证、
新鲜度、关键字段、设备身份和BLE协议校验保护。预览不调用Sender、不更改成功上屏记录。

## 任务安装、查看和暂停

在当前已登录用户的PowerShell中执行（不需要管理员窗口）：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\manage_automation_task.ps1 -Action Install
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\manage_automation_task.ps1 -Action Status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\manage_automation_task.ps1 -Action Disable
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\manage_automation_task.ps1 -Action Enable
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\manage_automation_task.ps1 -Action Uninstall
```

如果`powershell.exe`不在PATH，用`& "$env:WINDIR\System32\WindowsPowerShell\v1.0\powershell.exe"`替换命令开头。
ExecutionPolicy Bypass仅作用于这次进程，不修改系统策略。
`Disable`暂停未来触发，已在运行的一轮会安全完成；`Enable`恢复。`Uninstall`只移除本项目任务，保留数据和认证。
安装器检测同名任务的执行路径和所有者；发现不是本项目/当前用户时拒绝覆盖。
任务计划 `IgnoreNew` 加Python跨进程文件锁，防止定时、登录、手动入口同时运行。
锁由操作系统释放，进程退出后无需删除锁文件。
不唤醒电脑；错过计划后由StartWhenAvailable恢复，仍执行变化判断。

## 集中参数与刷新规则

修改 `automation_config.json`。更改查询周期、任务名、登录延迟后重新执行Install。

- 查询周期30分钟；常规刷新最少120分钟；重要变化防抖300秒。
- Codex 剩余比例相对上次上屏变化至少 10 个百分点。
- 金额变化阈值由 provider_config.json 按数据源配置，使用来源的原始单位。
- 阈值0表示关闭该数值触发条件。
- 首次无有效成功快照、日期变化、已知额度窗口重置、重置卡数量/可靠到期状态变化、套餐到期状态变化可触发。
- 普通刷新要求“已超过120分钟且可见内容变化”。顶部更新时间、采集时间、generated_at、写盘和电池缓存变化不参与判断。
- 只比较渲染后的金额、积分、百分比等可见值；看不出的精度变化不会重复传图。
- BLE最多扫描120秒；仅匹配现有绑定标识；每轮发送重试0次。
- 自动流程刷新回执后观察时间0秒，立即断开；保留同连接电池最终渲染，无额外连接。
- 没有硬件刷新完成回执：成功记录表示“图像写入完成且普通刷新请求获确认”，`hardware_refresh_confirmed=null`。

## 数据和失败

仍调用原有Collector。Codex使用原探针代码、仅将输出暂存后原子发布；其他平台复用refresh_data入口。
各平台独立执行一遍，失败不阻止其他查询。失败时保留原成功原始缓存，但collection_attempts保留当前失败
状态和真实时间。单平台缺失可显示占位符，关键安全检查失败或没有可用展示数据时保留屏幕。
火山 `partial` 仍按模板实际字段检查，缺失used/reset_at可以放行，警告保留。
JSON和PNG用同目录临时文件+原子替换。完整成功后才提交独立快照及状态；失败不覆盖之前上屏记录。
不记录子进程原始stdout/stderr，不记录Key/Cookie/Token。故障日志保留阶段、退出状态和异常类型。

状态与记录：

- `data/automation/state.json`：最后查询时间、发送尝试、成功传图时间、决策和最近成功摘要。
- `data/automation/snapshots/`：保留最近 24 小时的传图数据快照，以及最近一次成功传图的独立记录。
- `data/automation/snapshot_archive/YYYY-MM.jsonl`：每轮将更早的数据按运行月份归档，每行保存运行 ID、原文件修改时间和完整快照。写入后读取校验，再清理散文件。已有同 ID 记录会校验内容，归档失败时保留对应源文件。
- `output/automation/snapshots/`：实际发送过的 PNG，每轮自动清理超过 24 小时的历史图。当前看板 `output/dashboard.png` 独立保留。
- `output/automation/last_run.json`：最近完成一轮的状态、各平台真实采集时间、警告、原因和BLE结果。
- `output/automation/automation.log`：JSON行日志，单文件1MiB、保留3份轮转。
- `output/automation/lock_skip.json`：并发拦截记录。
- `output/automation/preflight.json`：关键字段与新鲜度检查。
- `output/automation/task_status.json`：任务实际配置及下一次触发时间。
- `output/ble_send_result.json`：现有Sender的完整脱敏结果。

last_run中的next_expected_check_at是完成时间加查询周期的估计；实际时间以Task Status的NextRunTime为准。
出错后不会在本轮重试；下一周期重新检查。登录失效需用户手动登录现有独立浏览器/CLI，自动化不重建凭证。
暂停自动更新不会阻止用户显式运行手动命令。

## 本轮验收

125项离线测试覆盖刷新规则、精度舍入、防抖、额度重置、到期变化、失败缓存、原子写入、跨进程锁及既有Golden协议。
真实仅预览成功，无BLE；任务计划持锁启动记录task_lock_held，无采集/传图。
任务计划独立启动一次完整流程，2026-11-06 00:03:08（北京时间）完成：8,795字节、38包，普通刷新回执成功、断开确认、权限撤销。
当前任务启用，下一次触发00:30:15。未通过注销/重新登录或等待30分钟再刷屏验证触发，登录和周期配置由任务实际XML/CIM核对。
后续实际周期无需保持终端打开；本轮没有开发常驻服务或WebUI。
