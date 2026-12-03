"""Compact old automation data snapshots while retaining their full contents."""
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import stat

from core.atomic_files import atomic_bytes


RUN_ID = re.compile(r"\d{8}T\d{6}-[0-9a-f]{8}")


def _month(run_id):
    if not isinstance(run_id, str) or RUN_ID.fullmatch(run_id) is None:
        raise ValueError("Invalid snapshot run ID")
    return datetime.strptime(run_id.split("-")[0], "%Y%m%dT%H%M%S").strftime("%Y-%m")


def _regular_file(path):
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISREG(info.st_mode) or reparse:
        raise ValueError("Snapshot or archive is not a regular file")
    return info


def _serialize(record):
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _read_archive(path, month):
    try:
        _regular_file(path)
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    records = {}
    for line in raw.split("\n"):
        if not line:
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("Invalid snapshot archive record")
        run_id = record.get("run_id")
        if _month(run_id) != month or run_id in records or not isinstance(record.get("snapshot"), dict):
            raise ValueError("Invalid or duplicate snapshot archive record")
        saved_at = record.get("saved_at")
        if not isinstance(saved_at, str) or datetime.fromisoformat(saved_at).utcoffset() is None:
            raise ValueError("Snapshot archive timestamp must include a time zone")
        _serialize(record)
        records[run_id] = record
    return records


def archive_data_snapshots(state_dir, now, *, retention, checkpoint=None):
    """Archive old JSON records. The caller must hold the automation task lock."""
    snapshots = state_dir / "snapshots"
    archive_dir = state_dir / "snapshot_archive"
    result = {"archived": 0, "months_written": 0, "errors": 0}
    try:
        for folder in (snapshots, archive_dir):
            if folder.resolve() != state_dir.resolve() / folder.name:
                raise ValueError("Snapshot directory is redirected")
        paths = sorted(path for path in snapshots.iterdir()
                       if path.suffix == ".json" and RUN_ID.fullmatch(path.stem))
    except FileNotFoundError:
        return result
    except (OSError, ValueError, RuntimeError):
        return {**result, "errors": 1}
    if not paths:
        return result

    # Also retain the most recent file if the checkpoint is missing or predates it.
    keep = {paths[-1].name}
    if isinstance(checkpoint, str):
        keep.add(Path(checkpoint).name)
    cutoff = (now - retention).timestamp()
    months = defaultdict(list)
    for path in paths:
        if path.name in keep:
            continue
        try:
            info = _regular_file(path)
            if info.st_mtime > cutoff:
                continue
            raw = path.read_bytes()
            snapshot = json.loads(raw)
            if not isinstance(snapshot, dict) or not {"data", "summary", "image_sha256"} <= snapshot.keys():
                raise ValueError("Invalid data snapshot")
            record = {"run_id": path.stem,
                      "saved_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
                      "snapshot": snapshot}
            _serialize(record)
            months[_month(path.stem)].append((path, hashlib.sha256(raw).digest(), record))
        except (OSError, ValueError):
            result["errors"] += 1

    for month, entries in sorted(months.items()):
        archive = archive_dir / f"{month}.jsonl"
        try:
            records = _read_archive(archive, month)
            existing_count = len(records)
            for _, _, record in entries:
                existing = records.setdefault(record["run_id"], record)
                if _serialize(existing["snapshot"]) != _serialize(record["snapshot"]):
                    raise ValueError("Archived run ID has different snapshot contents")
            expected = [_serialize(records[key]) for key in sorted(records)]
            if len(records) != existing_count:
                atomic_bytes(archive, ("\n".join(expected) + "\n").encode("utf-8"))
                result["months_written"] += 1
            verified = _read_archive(archive, month)
            if [_serialize(verified[key]) for key in sorted(verified)] != expected:
                raise ValueError("Archive read-back failed verification")
        except (OSError, ValueError):
            result["errors"] += 1
            continue
        for path, digest, _ in entries:
            try:
                _regular_file(path)
                if hashlib.sha256(path.read_bytes()).digest() != digest:
                    raise ValueError("Source changed during archiving")
                path.unlink()
                result["archived"] += 1
            except (OSError, ValueError):
                result["errors"] += 1
    return result
