"""Durable, bounded Telegram handoff for one sealed dashboard batch."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re

from src.data_quality_manager import write_report

logger = logging.getLogger(__name__)


def _leaf(name, suffix):
    return isinstance(name, str) and bool(re.fullmatch(r"[A-Za-z0-9._-]+", name)) and name.endswith(suffix)


def deliver_telegram(
    directory, manifest, *, send_document, send_fallback, fallback_text="", enabled=True,
):
    """Over a batch, attempt each unique artifact at most once.

    An interrupted attempt is an unknown Telegram outcome, not evidence that a
    retry is safe. A separate ledger records API acceptance, not phone receipt.
    """
    if not enabled:
        return False
    folder = Path(directory)
    if manifest.get("mode") != "LIVE":
        return False
    folder.mkdir(parents=True, exist_ok=True)
    log_path = folder / "telegram-delivery.json"
    lock = folder / ".telegram-delivery.lock"
    try:
        lock.mkdir()
    except FileExistsError:
        logger.warning("Dashboard delivery already locked; no duplicate attempt")
        return False
    try:
        key = manifest["batch_id"]
        ledger = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else {
            "batch_id": key, "channel": "telegram", "status": "PENDING", "attempts": {},
            "phone_receipt": "NOT_VERIFIED",
        }
        if ledger["batch_id"] != key or not isinstance(ledger["attempts"], dict):
            raise ValueError("Delivery ledger unavailable or belongs to another batch")

        def attempt(name, transmit):
            previous = ledger["attempts"].get(name)
            if previous:
                # Do not resend even after a timeout or an interrupted process.
                return previous == "ACCEPTED"
            ledger["attempts"][name] = "IN_FLIGHT"
            write_report(log_path, ledger)
            try:
                accepted = bool(transmit())
            except Exception as exc:
                logger.warning("Dashboard transport failed (%s)", type(exc).__name__)
                accepted = False
            ledger["attempts"][name] = "ACCEPTED" if accepted else "UNCONFIRMED"
            write_report(log_path, ledger)
            return accepted

        expected = list(dict.fromkeys(manifest["expected_png"]))
        rendered = set(manifest["rendered_png"])
        delivered = []
        for page in expected:
            if _leaf(page, ".png") and page in rendered and (folder / page).is_file():
                if attempt(page, lambda page=page: send_document(page, (folder / page).read_bytes())):
                    delivered.append(page)

        report = manifest.get("markdown")
        report_ok = False
        if _leaf(report, ".md") and (folder / report).is_file():
            report_ok = attempt(report, lambda: send_document(report, (folder / report).read_bytes()))
        complete = (
            manifest.get("status") == "COMPLETE" and bool(expected)
            and len(delivered) == len(expected) and report_ok
        )
        fallback_ok = False
        if not report_ok and fallback_text.strip():
            fallback_ok = attempt("TEXT_FALLBACK", lambda: send_fallback(fallback_text))
        ledger.update(
            status="COMPLETE" if complete else "PARTIAL" if (delivered or report_ok or fallback_ok) else "FAILED",
            expected_png=expected, accepted_png=delivered,
            unsent_png=[name for name in expected if name not in delivered],
            markdown_accepted=report_ok, fallback_accepted=fallback_ok,
        )
        write_report(log_path, ledger)
        return bool(report_ok or fallback_ok or complete)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        logger.warning("Dashboard delivery ledger is not usable (%s)", type(exc).__name__)
        return False
    finally:
        os.rmdir(lock)
