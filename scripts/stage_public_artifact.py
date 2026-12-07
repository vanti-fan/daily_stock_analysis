"""Stage only explicitly public, typed run evidence from the production job.

The raw archive, logs, Markdown and rendered pages stay out of public artifacts.
Those files can carry supplier data, news excerpts, or credentials in text that
cannot reliably be classified by file type or removed by a commit-time scan.
"""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

_MAX_JSON_BYTES = 1024 * 1024
_STATUS_FIELDS = (
    "CACHE_HIT", "SUCCESS", "SKIPPED", "PAYMENT_REQUIRED", "ACCESS_DENIED",
    "RATE_LIMITED", "TIMEOUT", "EMPTY", "NETWORK_ERROR", "UPSTREAM_ERROR",
    "PARTIAL", "UNKNOWN_ERROR", "UNPAIRED", "INCOMPLETE",
)
_DASHBOARD_STATUS = ("COMPLETE", "PARTIAL")
_DELIVERY_STATUS = ("PENDING", "COMPLETE", "PARTIAL", "FAILED")
_ATTEMPT_STATUS = ("IN_FLIGHT", "ACCEPTED", "UNCONFIRMED")


def _directory(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _json_and_bytes(path: Path) -> tuple[dict, bytes] | None:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        # Nonblocking/no-follow also reject a leaf changed into a pipe or link
        # between the directory entry check and open on the GitHub Linux runner.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as f:
            metadata = os.fstat(f.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _MAX_JSON_BYTES:
                return None
            contents = f.read(_MAX_JSON_BYTES + 1)
        if len(contents) > _MAX_JSON_BYTES:
            return None
        value = json.loads(contents)
        return (value, contents) if isinstance(value, dict) else None
    except (OSError, ValueError, RecursionError):
        return None


def _json_file(path: Path) -> dict | None:
    item = _json_and_bytes(path)
    return item[0] if item else None


def _status_counts(counter: Counter, value: object, allowed: tuple[str, ...]) -> None:
    if isinstance(value, str) and value in allowed:
        counter[value] += 1


def _provider_summary(health: dict | None) -> dict:
    if not health or health.get("schema_version") != "1.0" or not isinstance(health.get("providers"), list):
        return {"available": False}
    summary = Counter()
    for provider in health["providers"]:
        counts = provider.get("status_counts") if isinstance(provider, dict) else None
        if not isinstance(counts, dict):
            continue
        for name in _STATUS_FIELDS:
            count = counts.get(name)
            if type(count) is int and 0 <= count <= 1_000_000:
                summary[name] += count
    return {
        "available": True,
        "journal_present": health.get("journal_present") is True,
        "scope": "observed manager and adapter attempts; not HTTP request counts",
        "status_counts": dict(summary),
    }


def _dashboard_summary(dashboard: Path | None) -> dict:
    dashboard_statuses, delivery_statuses, attempts = Counter(), Counter(), Counter()
    expected = rendered = markdown_accepted = 0
    planned = quote_usable = ai_completed = quality_batches = 0
    if dashboard is not None and _directory(dashboard):
        for folder in dashboard.iterdir():
            if not re.fullmatch(r"[0-9a-f]{32}", folder.name) or not _directory(folder):
                continue
            manifest = _json_file(folder / "dashboard.json")
            if not manifest or manifest.get("mode") != "LIVE" or manifest.get("batch_id") != folder.name:
                continue
            if manifest.get("status") not in _DASHBOARD_STATUS:
                continue
            expected_names, rendered_names = (manifest.get(k) for k in ("expected_png", "rendered_png"))
            if not all(isinstance(names, list) and all(
                    isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9_-]+\.png", n) for n in names
            ) for names in (expected_names, rendered_names)) or not set(rendered_names) <= set(expected_names):
                continue
            _status_counts(dashboard_statuses, manifest.get("status"), _DASHBOARD_STATUS)
            expected += len(set(expected_names))
            rendered += len(set(rendered_names))
            quality = _json_file(folder / "data-quality.json")
            if quality and quality.get("scenario") == "LIVE" and quality.get("quality_version") == "1.0":
                p, q, a = (quality.get(k) for k in ("planned", "quote_price_usable", "ai_completed"))
                if all(type(n) is int for n in (p, q, a)) and 0 <= q <= p <= 10_000 and 0 <= a <= p:
                    planned += p
                    quote_usable += q
                    ai_completed += a
                    quality_batches += 1
            delivery = _json_file(folder / "telegram-delivery.json")
            if not delivery or delivery.get("channel") != "telegram" or delivery.get("batch_id") != folder.name:
                continue
            _status_counts(delivery_statuses, delivery.get("status"), _DELIVERY_STATUS)
            values = delivery.get("attempts")
            if isinstance(values, dict):
                for state in values.values():
                    _status_counts(attempts, state, _ATTEMPT_STATUS)
            markdown_accepted += delivery.get("markdown_accepted") is True
    return {
        "dashboard_status_counts": dict(dashboard_statuses),
        "expected_pages": expected,
        "rendered_pages": rendered,
        "telegram_delivery_status_counts": dict(delivery_statuses),
        "telegram_delivery_attempt_status_counts": dict(attempts),
        "telegram_markdown_accepted_count": markdown_accepted,
        "telegram_phone_receipt": "NOT_VERIFIED",
        "data_quality": {
            "available": quality_batches > 0,
            "stock_count": planned,
            "quote_price_usable_count": quote_usable,
            "ai_completed_count": ai_completed,
        },
    }


def _archive_summary(reports_dir: Path | None) -> dict:
    # Match the current runner's existing archive namespace, never traverse a
    # previous run or copy manifests that can contain supplier file paths.
    run = os.getenv("GITHUB_RUN_ID", "")
    attempt = os.getenv("GITHUB_RUN_ATTEMPT", "")
    if reports_dir is not None and re.fullmatch(r"[0-9]{1,20}", run) and re.fullmatch(r"[0-9]{1,10}", attempt):
        root = reports_dir / "raw_data"
        folder = root / f"{run}-{attempt}"
        item = _json_and_bytes(folder / "run-index.json") if _directory(root) and _directory(folder) else None
        if item:
            index, payload = item
            bundles = index.get("bundles")
            count = index.get("bundle_count")
            if (index.get("archive_version") == "1.0" and isinstance(bundles, list)
                    and type(count) is int and len(bundles) == count
                    and all(isinstance(bundle, dict) for bundle in bundles)):
                return {
                    "index_available": True,
                    "bundle_count": count,
                    "run_index_sha256": sha256(payload).hexdigest(),
                    "replay_payload_included": False,
                }
    return {"index_available": False, "replay_payload_included": False}


def stage(reports_dir: Path, output_dir: Path) -> None:
    """Generate a single public evidence JSON file, never copying an input file."""
    if output_dir.resolve().is_relative_to(reports_dir.resolve()):
        raise ValueError("Output must be separate from the reports directory")
    if _directory(reports_dir):
        health = _provider_summary(_json_file(reports_dir / "provider-health.json"))
        dashboard = _dashboard_summary(reports_dir / "dashboard")
    else:
        health = _provider_summary(None)
        dashboard = _dashboard_summary(None)
    evidence = {
        "schema_version": "1.0",
        "scope": "public production evidence projection; no input file copies",
        "excluded": ["raw_archive", "news", "report_text_and_images", "program_logs"],
        "provider_health": health,
        "dashboard_and_delivery": dashboard,
        "archive": _archive_summary(reports_dir if _directory(reports_dir) else None),
    }
    # Refuse any existing directory, including stale artifacts, symlinks, or a
    # pre-populated path. The upload step requires this command to succeed.
    output_dir.mkdir(mode=0o700)
    with (output_dir / "public-run-evidence.json").open("x", encoding="utf-8") as f:
        f.write(json.dumps(evidence, ensure_ascii=True, allow_nan=False, indent=2, sort_keys=True) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        stage(args.reports_dir, args.output_dir)
    except (OSError, RuntimeError, ValueError):
        # Neither source nor publication path or exception values are logged.
        print("Public artifact staging failed; do not upload.")
        return 1
    print("Public artifact evidence staged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
