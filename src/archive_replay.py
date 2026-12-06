"""Read one sealed report batch without initializing live providers."""
from dataclasses import dataclass
from datetime import date
import json
import os
from pathlib import Path
import re

from src import raw_data_archive as archive
from src.data_quality_manager import build_report


class ReplayError(ValueError):
    """The selected archive cannot be used for a report."""


_STATUSES = {"SUCCESS", "TIMEOUT", "FAILED", "ERROR", "INCOMPLETE", "UNSUPPORTED"}
_MEMBER_FILES = {
    "stock-inputs": {"ohlcv_daily.csv", "quote.json", "technical.json", "chip.json", "fundamental.json"},
    "stock-research": {"ai_research.json"},
    "stock-news": {"news_events.json"},
    "market": {"market_data.json", "market_snapshot.json", "market_research.json"},
}


def _iso_date(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ReplayError("Invalid batch date")
    return date.fromisoformat(value)


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value)


def _checked_json(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(pairs) != len(obj):
            raise ReplayError("Duplicate archive JSON key")
        return obj

    def invalid_number(_):
        raise ReplayError("Non-finite number in archive")

    result = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_number)
    if result is not None and not isinstance(result, dict):
        raise ReplayError("Expected an archive object or null")
    return result


@dataclass(frozen=True)
class VerifiedBatch:
    root: Path
    manifest: dict
    seal: dict
    health: dict
    index: tuple
    _json: dict

    @property
    def batch_id(self):
        return self.manifest["batch_id"]

    @property
    def as_of(self):
        return _iso_date(self.manifest["as_of"])

    @property
    def rows(self):
        return self.manifest["rows"]

    def read_json(self, folder, name):
        return self._json[folder].get(name)

    def quality(self):
        return build_report(
            self.root, self.rows, as_of=self.as_of, index=self.index,
            policy=self.manifest["policy"], read_json=self.read_json,
        )


def _read_seal(root, batch_id):
    folder = root / "report-batch" / "watchlist" / batch_id
    if any(p.is_symlink() for p in (folder, *folder.parents)):
        raise ReplayError("Archive batch path contains a symbolic link")
    if not folder.is_dir():
        raise ReplayError("No sealed manifest for the selected batch")
    paths = [p for p in folder.iterdir() if not p.name.startswith(".staging-")]
    if len(paths) != 1:
        raise ReplayError("Missing or ambiguous sealed manifest")
    seal, metadata, files = archive.read_bundle(root, (paths[0] / "manifest.json").relative_to(root).as_posix())
    batch = _checked_json(files["batch.json"])
    if not batch or batch.get("schema_version") != archive.BATCH_VERSION or batch.get("state") != "SEALED":
        raise ReplayError("Legacy or unsealed batch cannot be replayed")
    if (batch.get("batch_id") != batch_id or metadata.get("batch_id") != batch_id
            or seal["query_id"] != batch_id or set(files) != {"batch.json", "provider_health.json"}):
        raise ReplayError("Sealed manifest identity or files do not match")
    health = _checked_json(files["provider_health.json"])
    if not health or health.get("schema_version") != "1.0" or not isinstance(health.get("providers"), list):
        raise ReplayError("Invalid archived provider health snapshot")
    return seal, batch, health


def _subjects(batch):
    _iso_date(batch.get("as_of"))
    policy = batch.get("policy")
    if not isinstance(policy, dict) or set(policy) != set(archive.BATCH_POLICY) or any(type(x) is not bool for x in policy.values()):
        raise ReplayError("Invalid archived policy")
    rows, market = batch.get("rows"), batch.get("market")
    if not isinstance(rows, list) or (not rows and not market):
        raise ReplayError("Invalid batch subjects")
    subjects, codes = {}, set()
    for row in rows:
        if not isinstance(row, dict):
            raise ReplayError("Invalid archived stock")
        code, query = row.get("code"), row.get("query_id")
        if (not isinstance(code, str) or not code or code in codes or row.get("status") not in _STATUSES
                or (query is not None and (not _valid_id(query) or query in subjects))
                or (row.get("status") == "SUCCESS" and query is None)):
            raise ReplayError("Duplicate or invalid stock subject")
        codes.add(code)
        if row.get("expected_trade_date") is not None:
            _iso_date(row["expected_trade_date"])
        if query is not None:
            subjects[query] = code
    if market is not None and (
        not isinstance(market, dict) or not _valid_id(market.get("query_id"))
        or market["query_id"] in subjects or not isinstance(market.get("region"), str)
        or not market["region"] or type(market.get("available")) is not bool
    ):
        raise ReplayError("Invalid market subject")
    return subjects, market


def _regions(value):
    return {part.strip().lower() for part in value.split(",") if part.strip()}


def _read_members(root, batch_id, refs, subjects, market):
    if not isinstance(refs, list):
        raise ReplayError("Invalid sealed member list")
    index, contents, identities, paths = [], {}, set(), set()
    for ref in refs:
        if (not isinstance(ref, dict) or not isinstance(ref.get("manifest"), str)
                or not isinstance(ref.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", ref["sha256"])
                or ref["manifest"] in paths):
            raise ReplayError("Invalid or duplicate archive member")
        paths.add(ref["manifest"])
        item, meta, files = archive.read_bundle(root, ref["manifest"], sha256=ref["sha256"])
        if item != ref or meta.get("batch_id") != batch_id:
            raise ReplayError("Archive member is outside the selected batch")
        kind, identity, query = item["kind"], item["identity"], item["query_id"]
        key = (kind, identity, query)
        if kind == "market":
            if not market or not market["available"] or query != market["query_id"] or _regions(identity) != _regions(market["region"]):
                raise ReplayError("Market archive does not match this batch")
        elif kind not in _MEMBER_FILES or subjects.get(query) != identity:
            raise ReplayError("Stock archive does not match this batch")
        if key in identities and kind != "stock-news":
            raise ReplayError("Ambiguous archive for batch subject")
        identities.add(key)
        expected = _MEMBER_FILES[kind]
        if set(files) != expected and not (kind == "stock-inputs" and set(files) == expected | {"financial_data.json"}):
            raise ReplayError("Missing or unexpected member payload")
        payloads = {name: _checked_json(raw) for name, raw in files.items() if name.endswith(".json")}
        research = payloads.get("ai_research.json")
        if research is not None and (research.get("code") != identity or research.get("query_id") != query):
            raise ReplayError("Research payload identity does not match")
        payloads["manifest.json"] = {"metadata": meta}
        contents[(root / ref["manifest"]).parent] = payloads
        index.append(item)
    return tuple(index), contents


def load_batch(root, batch_id):
    """Verify the seal and its pinned members before exposing any payload."""
    root = Path(root).absolute()
    if not _valid_id(batch_id):
        raise ReplayError("Invalid batch path or identifier")
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise ReplayError("Archive root contains a symbolic link")
    root = Path(os.path.abspath(root))
    try:
        seal, batch, health = _read_seal(root, batch_id)
        subjects, market = _subjects(batch)
        index, contents = _read_members(root, batch_id, batch.get("members"), subjects, market)
        return VerifiedBatch(root, batch, seal, health, index, contents)
    except ReplayError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ReplayError(str(exc)) from exc


def main(argv=None):
    import argparse
    import sys

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, required=True)
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        batch = load_batch(args.archive_root, args.batch_id)
        target = args.output_dir.resolve()
        if target == batch.root or batch.root in target.parents or args.output_dir.is_symlink() or target.exists():
            raise ReplayError("Replay output must be new and outside the source archive")
        from src.unified_dashboard import build_dashboard, save_dashboard

        result = save_dashboard(build_dashboard(batch), target, mode="REPLAY")
        print(f"Replayed {batch.batch_id}: {len(result.manifest['rendered_png'])} rendered pages")
        technical_failure = any(
            item["stage"] in {"render", "report_module"} for item in result.manifest["limitations"]
        )
        return int(technical_failure or result.manifest["rendered_png"] != result.manifest["expected_png"])
    except (OSError, ReplayError) as exc:
        print(f"Replay unavailable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
