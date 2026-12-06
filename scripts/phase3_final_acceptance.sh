#!/usr/bin/env bash
# Run the locked Phase 3 suite; the caller must isolate networking before entry.
set -euo pipefail
if [[ $# != 1 || $1 != /* || -e $1 ]]; then
  echo 'Usage: phase3_final_acceptance.sh /absolute/new-evidence-directory' >&2
  exit 2
fi
out="$1"
cd "$(dirname -- "${BASH_SOURCE[0]}")/.."
python="${DSA_ACCEPTANCE_PYTHON:-python}"
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
export PYTHONPATH="$PWD/tests:$PWD"
export PYTHONPATH="$PWD/tests:$PWD"
export PYTHONUNBUFFERED=1
export LITELLM_LOCAL_MODEL_COST_MAP=True
export DSA_B4_CHROMIUM_TEST=1
export PYTHONDONTWRITEBYTECODE=1
# Reject an ordinary networked runner before loading any application code.
# Require a namespace with only its loopback device, not merely missing secrets.
interfaces="$(awk -F: 'NR > 2 {gsub(/[[:space:]]/, "", $1); print $1}' /proc/net/dev)"
if [[ "$interfaces" != lo ]]; then
  echo 'Offline acceptance requires an isolated Linux network namespace (lo only).' >&2
  exit 3
fi
mkdir -p "$out"
export DSA_B1_EVIDENCE_DIR="$out/b1-production"
mkdir "$DSA_B1_EVIDENCE_DIR"
{
  git rev-parse HEAD
  git rev-parse 'HEAD^{tree}'
  git status --short
  "$python" --version
  node --version
  playwright --version
  fc-match 'Noto Sans CJK SC'
  echo 'Network namespace interfaces: lo only'
} > "$out/environment.txt"
git diff --stat HEAD > "$out/source-diff-stat.txt"
"$python" -m pip list --format=freeze --disable-pip-version-check > "$out/python-versions.txt"
node - "$(npm root -g)" <<'JS' > "$out/chromium-version.txt"
const path = require("node:path");
const { chromium } = require(path.join(process.argv[2], "playwright"));
(async () => {
  const browser = await chromium.launch({headless: true});
  try { console.log(browser.version()); }
  finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
JS
"$python" -m compileall -q main.py src scripts tests/test_phase3_production_acceptance.py
"$python" -m pytest -q -p no:cacheprovider --junitxml="$out/baseline-junit.xml" \
  tests/test_pipeline_notification_image_routing.py \
  tests/test_notification_routing.py \
  tests/test_phase3_delivery.py \
  tests/test_phase3_b4_dashboard.py \
  tests/test_chip_data_quality.py \
  tests/test_chip_distribution_manager.py \
  tests/test_chip_structure_fallback.py \
  tests/test_data_quality_manager.py \
  tests/test_data_source_audit.py \
  tests/test_financial_dashboard.py \
  tests/test_financial_data_model.py \
  tests/test_gate2_integration.py \
  tests/test_intelligent_fallback.py \
  tests/test_market_data_quality.py \
  tests/test_news_source_quality.py \
  tests/test_provider_health_monitor.py \
  tests/test_pytdx_fetcher.py \
  tests/test_raw_data_archive.py \
  tests/test_search_news_freshness.py \
  tests/test_search_retrieval_time.py \
  tests/test_search_tavily_provider.py \
  tests/test_search_tools_persistence.py \
  tests/test_tencent_fetcher.py \
  2>&1 | tee "$out/baseline-pytest.log"
"$python" -m pytest -q -p no:cacheprovider --junitxml="$out/b1-junit.xml" \
  tests/test_phase3_production_acceptance.py 2>&1 | tee "$out/b1-pytest.log"
"$python" -m src.archive_replay --help > "$out/replay-cli-help.txt"
"$python" -m scripts.phase3_offline_acceptance --output "$out/fixed-fixture" \
  2>&1 | tee "$out/fixed-fixture.log"
"$python" - "$out" <<'PY'
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

out = Path(sys.argv[1])
summary = {}
for label, minimum in (("baseline", 324), ("b1", 10)):
    cases = ET.parse(out / f"{label}-junit.xml").findall(".//testcase")
    identities = {(case.attrib["classname"], case.attrib["name"]) for case in cases}
    if len(identities) != len(cases) or len(cases) < minimum:
        raise SystemExit(f"{label}: expected at least {minimum} distinct tests, got {len(identities)}")
    if any(case.find(tag) is not None for case in cases for tag in ("skipped", "failure", "error")):
        raise SystemExit(f"{label}: not every test passed")
    summary[label] = {"tests_passed": len(cases), "minimum_preserved": minimum}
    if label == "b1":
        matrix = {}
        for case in cases:
            case_name = case.attrib["name"]
            m = re.match(r"test_B1_(AT[0-9]{2})_", case_name)
            if not m:
                raise SystemExit(f"B1: missing AT identity for {case_name}")
            evidence = out / "b1-production" / case_name
            counters = json.loads((evidence / "counters.json").read_text(encoding="utf-8"))
            if counters["real_business_api_calls"] != 0 or counters["blocked_network_attempts"]:
                raise SystemExit(f"B1: attempted external business access in {case_name}")
            if not (evidence / "call-chain.json").is_file():
                raise SystemExit(f"B1: missing production trace for {case_name}")
            matrix.setdefault(m.group(1), []).append({
                "case": case_name, "status": "PASS", "real_business_api_calls": 0,
            })
        if set(matrix) != {f"AT{i:02}" for i in range(1, 11)}:
            raise SystemExit(f"B1: incomplete acceptance matrix: {sorted(matrix)}")
        summary[label]["matrix"] = matrix
(out / "test-counts.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
files = sorted(path for path in out.rglob("*") if path.is_file())
if any(path.is_symlink() for path in files):
    raise SystemExit("Evidence contains a symbolic link")
manifest = out / "SHA256SUMS"
manifest.write_text("".join(f"{sha256(path.read_bytes()).hexdigest()}  {path.relative_to(out).as_posix()}\n"
                            for path in files), encoding="utf-8")
zip_path = out / "DSA_Phase3_Final_Acceptance_Evidence.zip"
with ZipFile(zip_path, "x", compression=ZIP_DEFLATED, compresslevel=6) as archive:
    for path in (*files, manifest):
        archive.write(path, path.relative_to(out).as_posix())
with ZipFile(zip_path) as archive:
    if archive.testzip() is not None:
        raise SystemExit("Evidence ZIP CRC check failed")
(out / "evidence-zip.sha256").write_text(f"{sha256(zip_path.read_bytes()).hexdigest()}  {zip_path.name}\n",
                                        encoding="utf-8")
print(json.dumps(summary))
PY
