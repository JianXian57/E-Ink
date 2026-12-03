"""Explicit read-only subscription probe; normal quota collection never enables debug."""
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from collectors.volcengine_collector import collect_subscription, SUBSCRIPTION_PATH
from dashboard.dashboard_data import atomic_json

if __name__ == "__main__":
    result = collect_subscription()
    atomic_json(SUBSCRIPTION_PATH, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
