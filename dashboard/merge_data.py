"""Read existing files only; never starts collectors or contacts APIs."""
import argparse
from dashboard.dashboard_data import ROOT, atomic_json, merge_sources


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", default=ROOT / "codex_quota.json")
    parser.add_argument("--usage", default=ROOT / "data/ai_usage.json")
    parser.add_argument("--attempts", default=ROOT / "data/collection_attempts.json")
    parser.add_argument("--output", default=ROOT / "data/merged_dashboard_data.json")
    parser.add_argument("--stale-hours", type=float, default=None, help='Override provider registry cache TTL for offline inspection')
    args = parser.parse_args()
    if args.stale_hours is not None and not 0 < args.stale_hours < float("inf"):
        parser.error("--stale-hours must be positive and finite")
    document = merge_sources(args.codex, args.usage, args.attempts, stale_hours=args.stale_hours)
    atomic_json(args.output, document)
    print("Merged:", args.output)
    for key, value in document["providers"].items():
        print(f"  {key}: {value['status']} (collected_at={value['collected_at']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
