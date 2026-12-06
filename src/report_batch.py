"""Collect the archives and provider observations produced by one report run."""
from contextvars import ContextVar
from datetime import timezone
import logging
import os
from pathlib import Path
from threading import Lock
from uuid import uuid4
from zoneinfo import ZoneInfo

from src import raw_data_archive as archive

logger = logging.getLogger(__name__)
_current = ContextVar("report_batch", default=None)


def current_batch():
    return _current.get()


class ReportBatch:
    def __init__(self, reference_time, *, batch_id=None, root=None, profile="LIVE"):
        self.root = Path(root) if root is not None else archive.archive_root()
        self.batch_id = batch_id or uuid4().hex
        self.profile = profile
        if reference_time.tzinfo is None:
            reference_time = reference_time.replace(tzinfo=timezone.utc)
        self.as_of = reference_time.astimezone(ZoneInfo("Asia/Shanghai")).date()
        self.policy = {k: os.environ.get(k, "").lower() == "true" for k in archive.BATCH_POLICY}
        self.rows = []
        self.market = None
        self.path = None
        self.error = None
        self.dashboard = None
        self.defer_telegram = False
        self._lock = Lock()
        self._records = []
        self._targets = {}
        self._events = []
        self._sealed = False

    def call(self, fn, *args, **kwargs):
        """Bind only the report context in a worker or existing market call."""
        token = _current.set(self)
        try:
            return fn(*args, **kwargs)
        finally:
            _current.reset(token)

    def record(self, stage, subject, path):
        with self._lock:
            if not self._sealed:
                self._records.append((stage, subject.get("query_id"), path))

    def record_target(self, query_id, trade_date):
        with self._lock:
            if not self._sealed:
                self._targets[query_id] = trade_date.isoformat() if trade_date else None

    def observe(self, event):
        with self._lock:
            if not self._sealed:
                self._events.append(event)

    def set_rows(self, rows, query_ids):
        with self._lock:
            self.rows = [
                {**row, "query_id": query_ids.get(row["code"]),
                 "expected_trade_date": self._targets.get(query_ids.get(row["code"]))}
                for row in rows
            ]

    def set_market(self, region, query_id, *, available):
        self.market = {"region": region, "query_id": query_id, "available": bool(available)}

    def has_market_member(self, region, query_id):
        """Check whether this run already recorded verified structured market data."""
        with self._lock:
            paths = [path for stage, query, path in self._records
                     if stage == "market" and query == query_id and path is not None]
        for path in paths:
            try:
                manifest = (path / "manifest.json").relative_to(self.root).as_posix()
                ref, meta, _ = archive.read_bundle(self.root, manifest)
                if (ref["identity"] == region and meta.get("batch_id") == self.batch_id
                        and meta.get("structured_available")):
                    return True
            except (OSError, ValueError, TypeError, KeyError):
                continue
        return False

    def _members(self, records):
        query_ids = {r["query_id"] for r in self.rows if r.get("query_id")}
        market_query = (self.market or {}).get("query_id")
        selected = [
            (stage, query_id, path) for stage, query_id, path in records
            if query_id is not None and query_id in ({market_query} if stage == "market" else query_ids)
        ]
        members, errors = [], []
        for stage, query_id, path in selected:
            if path is None:
                errors.append({"stage": stage, "query_id": query_id, "reason": "archive_write_failed"})
                continue
            manifest = (path / "manifest.json").relative_to(self.root).as_posix()
            item, metadata, _ = archive.read_bundle(self.root, manifest)
            if metadata.get("batch_id") != self.batch_id:
                raise ValueError("Archive member batch identity mismatch")
            members.append(item)
        if (self.market or {}).get("available") and not any(x["kind"] == "market" for x in members):
            errors.append({"stage": "market", "query_id": market_query, "reason": "missing_market_archive"})
        return sorted(members, key=lambda x: x["manifest"]), errors

    def current_members(self):
        with self._lock:
            records = list(self._records)
        return self._members(records)[0]

    def seal(self):
        """Publish a sealed manifest once. Late worker events cannot change it."""
        with self._lock:
            if self._sealed or (not self.rows and not self.market):
                return self.path
            self._sealed = True
            records, events = list(self._records), list(self._events)
        try:
            from src.provider_health_monitor import build_report

            members, errors = self._members(records)
            health = build_report(events=events, profile=self.profile)
            self.path = self.call(
                archive.archive_batch, self.root, query_id=self.batch_id, rows=self.rows,
                as_of=self.as_of.isoformat(), policy=self.policy, members=members,
                health=health, market=self.market, errors=errors, profile=self.profile,
            )
            return self.path
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.error = type(exc).__name__
            logger.warning("Report batch %s could not be sealed: %s", self.batch_id, self.error)
            return None

    def finish(self):
        """Finalize the archive and prepare the configured local report."""
        self.seal()
        try:
            from src.unified_dashboard import prepare_live
            self.dashboard = prepare_live(self)
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            logger.warning("Report dashboard %s could not be prepared: %s", self.batch_id, type(exc).__name__)
        return self.dashboard
