"""AI 额度看板 —— 数据采集层。

三个独立 Collector（互不耦合）+ 公共组件：
- deepseek_collector        DeepSeek 官方 API 账户余额
- volcengine_collector      火山引擎 Agent Plan 订阅套餐额度（经官方 Ark CLI）
- joyagent_collector        京东 JoyAgent 积分余额（Playwright 登录态）

采集层只负责查询与规范化，输出统一 JSON；展示（墨水屏模板）另行处理。
"""
