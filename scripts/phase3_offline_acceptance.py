"""Render and compare a sealed fixed batch locally; no external calls."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import socket
from unittest.mock import patch


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def hashes(root):
    return {path.relative_to(root).as_posix(): sha(path) for path in sorted(root.rglob("*")) if path.is_file()}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def no_network(self, address):
    raise AssertionError("Unexpected network call during Phase 3 fixed fixture verification")


def verify(output):
    from PIL import Image
    from src import financial_dashboard as fd, raw_data_archive as archive
    from src.archive_replay import main as replay_main
    from src.dashboard_delivery import deliver_telegram
    from src.report_batch import ReportBatch
    from src.unified_dashboard import DashboardOutput

    output.mkdir(parents=True, exist_ok=False)
    root = output / "source-archive"
    stamp = "2026-12-03"
    batch = ReportBatch(datetime(2026, 12, 3, 9, tzinfo=timezone.utc), batch_id="phase3-fixed-review",
                        root=root, profile="OFFLINE_FIXTURE")
    codes = ["002938", "601958"]
    status_rows = []
    for index, code in enumerate(codes):
        query = f"fixed-{code}"
        subject = {"code": code, "query_id": query}
        price = 20.0 + index
        name = f"固定样本{index + 1}"
        quote = {**subject, "market": "cn", "name": name, "currency": "CNY", "source": "fixture",
                 "quote_date": stamp, "price": price, "volume": 0, "change_pct": 0.0, "is_stale": False}
        saved = batch.call(archive.archive_inputs, root, **subject, market="cn", name=name,
                           quote=quote, expected_trade_date=stamp)
        batch.record("stock-inputs", subject, saved)
        batch.record_target(query, date.fromisoformat(stamp))
        if index == 0:
            research = batch.call(archive.archive_research, root, **subject, result={
                "code": code, "success": True, "model_used": "FIXTURE_NO_LLM", "sentiment_score": 48,
                "analysis_summary": "固定长文，用于验证分页。" * 110,
            })
            batch.record("stock-research", subject, research)
        status_rows.append({"code": code, "name": name, "status": "SUCCESS" if index == 0 else "TIMEOUT"})

    batch.set_rows(status_rows, {code: f"fixed-{code}" for code in codes})
    require(batch.seal() is not None, "Fixture archive did not seal")
    before = hashes(root)
    with patch.object(fd, "OUTPUT", output / "live"), patch.object(fd, "configured", return_value=True):
        live = batch.finish()
    require(live is not None, "Live report entry failed")
    replay_dir = output / "replay"
    require(replay_main(["--archive-root", str(root), "--batch-id", batch.batch_id,
                         "--output-dir", str(replay_dir)]) == 0, "Replay CLI failed")
    replay = DashboardOutput(replay_dir, json.loads((replay_dir / "dashboard.json").read_text(encoding="utf-8")))

    for name in ("full-report.md", "data-quality.json", "provider-health.json"):
        require(sha(live.directory / name) == sha(replay.directory / name), f"Live/replay mismatch: {name}")
    expected = live.manifest["expected_png"]
    require(expected and expected == replay.manifest["expected_png"], "Page manifest order mismatch")
    require(live.manifest["rendered_png"] == replay.manifest["rendered_png"] == expected, "Incomplete rendering")
    quality = json.loads((live.directory / "data-quality.json").read_text(encoding="utf-8"))
    require(quality["stocks"][1]["ai_status"] == "NOT_COMPLETED", "Timed-out AI was misrepresented")
    require(hashes(root) == before, "Replay changed its source archive")

    for folder in (live.directory, replay.directory):
        for name in expected:
            with Image.open(folder / name) as png:
                png.load()
                require(png.width == 2160 and 0 < png.height <= 3600, f"PNG bounds: {name}")
    calls = []
    def fake_sender(name, data):
        require(bool(data), "Empty artifact reached simulated transport")
        calls.append(name)
        return name != expected[0]

    def unexpected_text(text):
        raise AssertionError("Markdown receipt should prevent unnecessary text fallback")

    for _ in range(2):
        require(deliver_telegram(live.directory, live.manifest, send_document=fake_sender,
                                 send_fallback=unexpected_text), "Markdown fallback was not retained")
    require(len(calls) == len(expected) + 1 and len(set(calls)) == len(calls), "Duplicate or missing attempt")
    ledger = json.loads((live.directory / "telegram-delivery.json").read_text(encoding="utf-8"))
    require(ledger["status"] == "PARTIAL" and ledger["unsent_png"] == [expected[0]], "Misreported partial delivery")
    require(not deliver_telegram(replay.directory, replay.manifest, send_document=fake_sender,
                                 send_fallback=unexpected_text), "Offline replay dispatched")
    require(len(calls) == len(expected) + 1, "Replay reached mock transport")
    result = {
        "batch_id": batch.batch_id, "profile": "OFFLINE_FIXTURE", "pages_per_mode": len(expected),
        "content_hashes_match": True, "source_unchanged": True, "simulated_uploads": len(calls),
        "delivery_status": ledger["status"], "phone_receipt": "NOT_VERIFIED", "live_action": False,
        "source_hashes": before,
    }
    (output / "comparison.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "source_hashes"}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory for fixed-sample evidence")
    args = parser.parse_args()
    original_connect = socket.socket.connect
    def guard(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            return no_network(self, address)
        return original_connect(self, address)
    with patch.object(socket.socket, "connect", guard), patch.object(socket.socket, "connect_ex", guard):
        verify(args.output)


if __name__ == "__main__":
    main()
