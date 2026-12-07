import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import stage_public_artifact as publication

ROOT = Path(__file__).resolve().parents[1]
BATCH = "a" * 32
PRIVATE = "SYNTHETIC_CREDENTIAL_AND_UNCLEARED_NEWS"
RUN_FOLDER = "1234-2"


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _read_evidence(folder):
    files = list(folder.iterdir())
    assert [p.name for p in files] == ["public-run-evidence.json"]
    return json.loads(files[0].read_text(encoding="utf-8"))


def _cli(root, output):
    return subprocess.run(
        [sys.executable, "-m", "scripts.stage_public_artifact",
         "--reports-dir", str(root), "--output-dir", str(output)],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )


def test_cli_publishes_only_schema_projected_evidence(tmp_path, monkeypatch):
    root = tmp_path / "reports"
    out = tmp_path / "staged"
    dash = root / "dashboard" / BATCH
    monkeypatch.setenv("GITHUB_RUN_ID", "1234")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    index = _write(
        root / "raw_data" / RUN_FOLDER / "run-index.json",
        {"archive_version": "1.0", "bundle_count": 1, "bundles": [{"secret_path": PRIVATE}]},
    )
    _write(root / "raw_data" / "9999-1" / "run-index.json",
           {"archive_version": "1.0", "bundle_count": 2, "bundles": [{}, {}]})
    _write(root / "raw_data" / RUN_FOLDER / "news_events.json", {"content": PRIVATE})
    _write(root / "provider-health.json", {
        "schema_version": "1.0", "journal_present": True,
        "providers": [
            {"provider": PRIVATE, "url": PRIVATE, "status_counts": {"SUCCESS": 2, PRIVATE: 5, "TIMEOUT": 1}},
            {"provider": "synthetic", "status_counts": {"SUCCESS": 1, "PAYMENT_REQUIRED": PRIVATE}},
        ],
    })
    _write(dash / "dashboard.json", {
        "mode": "LIVE", "batch_id": BATCH, "status": "COMPLETE",
        "expected_png": [PRIVATE + ".png"], "rendered_png": [PRIVATE + ".png"],
        "source_manifest": [{"auth": PRIVATE}],
    })
    _write(dash / "data-quality.json", {
        "scenario": "LIVE", "quality_version": "1.0", "planned": 4,
        "quote_price_usable": 3, "ai_completed": 2,
        "stocks": [{"name": PRIVATE, "price": 10000.1}],
    })
    _write(dash / "telegram-delivery.json", {
        "channel": "telegram", "batch_id": BATCH, "status": "COMPLETE",
        "attempts": {PRIVATE: "ACCEPTED", PRIVATE + "_B": "UNCONFIRMED"},
        "markdown_accepted": True, "phone_receipt": PRIVATE, "chat_id": PRIVATE,
    })
    for path in (dash / "full-report.md", dash / (PRIVATE + ".png"),
                 tmp_path / "logs" / "debug.log", root / "arbitrary.md",
                 root / "provider-health-other.json", dash / "attachment.zip"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(PRIVATE, encoding="utf-8")

    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    run = _cli(root, out)
    assert run.returncode == 0, run.stderr
    evidence = _read_evidence(out)
    assert evidence["provider_health"]["status_counts"] == {"SUCCESS": 3, "TIMEOUT": 1}
    assert evidence["dashboard_and_delivery"]["data_quality"] == {
        "available": True, "stock_count": 4, "quote_price_usable_count": 3, "ai_completed_count": 2,
    }
    assert evidence["dashboard_and_delivery"]["rendered_pages"] == 1
    assert evidence["dashboard_and_delivery"]["telegram_delivery_attempt_status_counts"] == {
        "ACCEPTED": 1, "UNCONFIRMED": 1,
    }
    assert evidence["dashboard_and_delivery"]["telegram_phone_receipt"] == "NOT_VERIFIED"
    assert evidence["archive"] == {
        "bundle_count": 1, "index_available": True, "replay_payload_included": False,
        "run_index_sha256": hashlib.sha256(index.read_bytes()).hexdigest(),
    }
    assert PRIVATE not in json.dumps(evidence)
    assert PRIVATE not in run.stdout + run.stderr
    assert before == {p: p.read_bytes() for p in before}


def test_cli_refuses_prepopulated_output_and_output_under_reports(tmp_path):
    root = tmp_path / "reports"
    root.mkdir()
    out = tmp_path / "staged"
    out.mkdir()
    existing = out / "secret.txt"
    existing.write_text(PRIVATE, encoding="utf-8")
    refused = _cli(root, out)
    assert refused.returncode != 0
    assert existing.read_text(encoding="utf-8") == PRIVATE
    assert not (out / "public-run-evidence.json").exists()
    assert PRIVATE not in refused.stdout + refused.stderr
    assert _cli(root, root / "staged").returncode != 0


def test_symlink_inputs_skipped_without_exposing_even_aggregate_counts(tmp_path, monkeypatch):
    root = tmp_path / "reports"
    root.mkdir()
    other = tmp_path / "private"
    health = _write(other / "health.json", {
        "schema_version": "1.0", "journal_present": True,
        "providers": [{"status_counts": {"SUCCESS": 11}}],
    })
    dash = other / "dashboard"
    _write(dash / BATCH / "dashboard.json", {
        "mode": "LIVE", "batch_id": BATCH, "status": "COMPLETE", "rendered_png": [PRIVATE],
    })
    _write(other / "raw_data" / RUN_FOLDER / "run-index.json",
           {"archive_version": "1.0", "bundle_count": 1, "bundles": [{}]})
    (root / "provider-health.json").symlink_to(health)
    (root / "dashboard").symlink_to(dash, target_is_directory=True)
    (root / "raw_data").symlink_to(other / "raw_data", target_is_directory=True)
    monkeypatch.setenv("GITHUB_RUN_ID", "1234")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    out = tmp_path / "staged"
    assert _cli(root, out).returncode == 0
    evidence = _read_evidence(out)
    assert evidence["provider_health"] == {"available": False}
    assert evidence["dashboard_and_delivery"]["rendered_pages"] == 0
    assert evidence["archive"]["index_available"] is False


def test_foreign_archive_and_invalid_dashboard_are_not_evidence(tmp_path, monkeypatch):
    root = tmp_path / "reports"
    monkeypatch.setenv("GITHUB_RUN_ID", "1234")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    _write(root / "raw_data" / "1234-1" / "run-index.json",
           {"archive_version": "1.0", "bundle_count": 1, "bundles": [{}]})
    _write(root / "dashboard" / BATCH / "dashboard.json", {
        "mode": "LIVE", "batch_id": BATCH, "status": "COMPLETE",
        "expected_png": ["page1.png"], "rendered_png": ["page2.png"],
    })
    out = tmp_path / "staged"
    assert _cli(root, out).returncode == 0
    evidence = _read_evidence(out)
    assert evidence["archive"]["index_available"] is False
    assert evidence["dashboard_and_delivery"]["dashboard_status_counts"] == {}
    assert evidence["dashboard_and_delivery"]["rendered_pages"] == 0


@pytest.mark.parametrize("health", ["oversize", "malformed", "wrong schema", "missing"])
def test_missing_invalid_or_oversize_health_does_not_copy_original(tmp_path, health):
    path = tmp_path / "reports" / "provider-health.json"
    path.parent.mkdir()
    if health == "oversize":
        path.write_text(PRIVATE + "X" * publication._MAX_JSON_BYTES, encoding="utf-8")
    elif health == "malformed":
        path.write_text("{" + PRIVATE, encoding="utf-8")
    elif health == "wrong schema":
        _write(path, {"schema_version": PRIVATE, "providers": []})
    out = tmp_path / "staged"
    completed = _cli(path.parent, out)
    assert completed.returncode == 0
    assert _read_evidence(out)["provider_health"] == {"available": False}
    assert PRIVATE not in completed.stdout + completed.stderr
