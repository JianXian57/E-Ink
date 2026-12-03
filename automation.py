"""Compatibility entry point used by the installed Windows scheduled task."""
from scheduler.runner import main


if __name__ == "__main__":
    raise SystemExit(main())
