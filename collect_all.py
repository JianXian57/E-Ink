#!/usr/bin/env python3
"""AI 额度看板 —— 统一数据采集入口。

用法（Windows，建议在项目目录执行）：
    python collect_all.py                        # 查询四个非 Codex 平台
    python collect_all.py --provider deepseek    # 只查单平台（可重复传参）
    python collect_all.py --provider deepseek --provider joyagent
    python collect_all.py --joyagent-login       # JoyAgent 手动登录 + 查积分
    python collect_all.py --halion-login         # Halion 手动登录 + 查钱包余额
    python collect_all.py --output PATH          # 指定输出路径

输出：data/ai_usage.json（统一 schema，采集层与展示模板彻底分离，见 README）。

约定：
- 各平台独立查询、独立错误状态，一个平台失败不影响其他平台。
- 查询失败不用 0 占位；updated_at 只在成功时写入，避免过期数据伪装实时。
- 秘钥只从环境变量读取，日志/JSON/异常不落秘钥。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from collectors import common  # noqa: E402
from collectors import deepseek_collector, joyagent_collector, volcengine_collector  # noqa: E402
from collectors import halion_collector
from provider_registry import load_registry, enabled_ids, collect_registered

PROVIDERS = tuple(key for key in load_registry() if key != 'codex')
_PROVIDER_TYPES = {key: value['data_type'] for key, value in load_registry().items()}


def _collect_one(key: str, *, joyagent_interactive: bool = False, halion_interactive: bool = False) -> dict:
    """单平台查询；任何异常都收敛为该平台的独立错误状态。"""
    result = common.make_provider_result(_PROVIDER_TYPES[key], common.STATUS_ERROR)
    try:
        if key == "joyagent":
            return collect_registered(key, interactive_login=joyagent_interactive)
        if key == "halion":
            return collect_registered(key, interactive_login=halion_interactive)
        return collect_registered(key)
    except Exception as exc:  # noqa: BLE001
        result["error_detail"] = (
            f"未处理异常：{type(exc).__name__}: {common.redact(str(exc)[:200])}"
        )
        return result
    return result


def _print_summary(key: str, res: dict) -> None:
    status = res.get("status")
    if status == common.STATUS_OK:
        if key == "deepseek":
            print(f"  [OK] DeepSeek 余额 {res.get('total_balance')} {res.get('currency')}（可用: {res.get('is_available')}）")
        elif key == "volcengine_agent_plan":
            periods = ", ".join(
                f"{p.get('label')}: {p.get('used_percent')}%" for p in res.get("periods") or []
            ) or "无周期数据"
            print(f"  [OK] 火山 Agent Plan tier={res.get('tier')} {periods}")
        elif key == "joyagent":
            print(f"  [OK] JoyAgent 剩余积分 {res.get('remaining_points')}（来源: {res.get('source')}）")
        elif key == "halion":
            print(f"  [OK] Halion 钱包余额 {res.get('available_balance')} {res.get('currency')}（Dashboard 已核对）")
        else:
            print(f"  [OK] {key}: {res.get('available_value')} {res.get('unit')} ({res.get('value_kind')})")
    else:
        print(f"  [{status}] {res.get('error_detail') or ''}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="AI 额度看板数据采集（DeepSeek / 火山 Agent Plan / 京东 JoyAgent / Halion）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--provider",
        action="append",
        choices=PROVIDERS,
        help="只查询指定平台（可重复）；省略则查询全部",
    )
    parser.add_argument("--output", default=None, help="输出 JSON 路径（默认 data/ai_usage.json）")
    parser.add_argument(
        "--joyagent-login",
        action="store_true",
        help="打开浏览器完成 JoyAgent 手动登录，然后查询积分",
    )
    parser.add_argument("--halion-login", action="store_true", help="在独立 Halion 浏览器中手动登录并核对钱包余额")
    args = parser.parse_args(argv)
    if args.joyagent_login and args.halion_login:
        parser.error("Choose one platform login at a time")

    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass

    common.setup_logging()
    env_file = common.load_env_file()
    if env_file:
        print(f"已加载配置文件: {env_file}")

    selected = (["joyagent"] if args.joyagent_login else ["halion"] if args.halion_login
                else (args.provider or [key for key in enabled_ids() if key != 'codex']))

    # 基于已有输出做合并：本次未查询的平台保留上次结果（各自 updated_at 仍标注真实
    # 采集时间，不会把旧数据伪装成实时）；选中平台用本次新结果覆盖。
    providers_snapshot: dict = {}
    for key in PROVIDERS:
        providers_snapshot[key] = common.make_provider_result(
            _PROVIDER_TYPES[key], common.STATUS_UNKNOWN
        )

    successes = 0
    for key in selected:
        print(f"查询 {key} ...")
        res = _collect_one(key, joyagent_interactive=bool(args.joyagent_login), halion_interactive=bool(args.halion_login))
        providers_snapshot[key] = res
        if res.get("status") == common.STATUS_OK:
            successes += 1
        _print_summary(key, res)

    output_path = Path(args.output) if args.output else common.DEFAULT_OUTPUT_PATH
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if output_path.is_file():
        try:
            previous = json.loads(output_path.read_text(encoding="utf-8"))
            for key, prev in (previous.get("providers") or {}).items():
                if key in providers_snapshot and key not in selected and isinstance(prev, dict):
                    providers_snapshot[key] = prev
        except (OSError, ValueError):
            pass  # 已有文件损坏时按全新输出处理

    document = {
        "collected_at": common.iso_now(),
        "providers": providers_snapshot,
    }
    tmp_path = output_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, output_path)

    print(f"\n已写入: {output_path}")
    return 0 if successes > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
