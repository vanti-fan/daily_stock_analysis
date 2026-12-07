"""Offline checks for the existing Gate 3 production entry point."""
import ast
import os
import re
from pathlib import Path
import sys
import subprocess

import pytest
import yaml

REF = "refs/heads/feature/telegram-dashboard-v1"
MAIN = "refs/heads/main"
ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/00-daily-analysis.yml"

# Phase 3's acceptance launcher puts this directory on PYTHONPATH for its
# legacy bare fixture imports. Keep that compatibility scoped to the import.
sys.path.insert(0, str(ROOT / "tests"))
try:
    from tests.test_phase3_production_acceptance import production  # noqa: F401
finally:
    sys.path.pop(0)

ROUTES = (
    "NOTIFICATION_REPORT_CHANNELS",
    "NOTIFICATION_ALERT_CHANNELS",
    "NOTIFICATION_SYSTEM_ERROR_CHANNELS",
)
BLOCKED_NEWS = {
    "BOCHA_API_KEYS", "ANSPIRE_API_KEYS", "SERPAPI_API_KEYS", "MINIMAX_API_KEYS",
    "SEARXNG_BASE_URLS", "SEARXNG_PUBLIC_INSTANCES_ENABLED",
}
BLOCKED_CHANNEL = re.compile(
    r"^(WECHAT_|FEISHU_|DINGTALK_|EMAIL_|PUSHOVER_|NTFY_|GOTIFY_|PUSHPLUS_|"
    r"CUSTOM_WEBHOOK_|DISCORD_|ASTRBOT_|SERVERCHAN3_|SLACK_)"
)


def stages():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["analyze"]["steps"]


def analysis_step():
    return next(step for step in stages() if "TELEGRAM_BOT_TOKEN" in step.get("env", {}))


def resolve(expression, ref, values=None):
    if not expression.startswith("${{"):
        return expression
    # Interpret only the literal subset of expressions used by the tested bindings.
    assert expression.endswith("}}")
    body = expression[3:-2].strip().replace("&&", " and ").replace("||", " or ")

    def evaluate(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "github" and node.attr == "ref":
                return ref
            if node.value.id in {"vars", "secrets"}:
                return (values or {}).get(node.attr, "")
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            a, b = evaluate(node.left), evaluate(node.comparators[0])
            if isinstance(node.ops[0], ast.Eq):
                return a == b
            if isinstance(node.ops[0], ast.NotEq):
                return a != b
        if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
            for child in node.values:
                value = evaluate(child)
                if isinstance(node.op, ast.And) != bool(value):
                    break
            return value
        raise AssertionError(f"Unsupported workflow expression node: {ast.dump(node)}")

    return evaluate(ast.parse(body, mode="eval").body)


def resolved_contract(ref, configured):
    env = analysis_step()["env"]
    return {key: resolve(value, ref, configured) for key, value in env.items()
            if key in configured or key in ROUTES or key == "MERGE_EMAIL_NOTIFICATION"}


def test_exact_ref_and_legacy_values():
    env = analysis_step()["env"]
    blocked = {name for name in env if BLOCKED_CHANNEL.match(name)} | BLOCKED_NEWS
    assert BLOCKED_NEWS <= env.keys()
    assert {"FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_FOLDER_TOKEN"} <= blocked
    fixture_values = {
        **dict.fromkeys(blocked, "configured-other-channel"),
        **dict.fromkeys(ROUTES, "telegram,email,dingtalk"),
        "TELEGRAM_BOT_TOKEN": "fixture-bot", "TELEGRAM_CHAT_ID": "987654321",
        "TELEGRAM_MESSAGE_THREAD_ID": "1234",
        "TAVILY_API_KEYS": "fixture-tavily", "BRAVE_API_KEYS": "fixture-brave",
        "SINGLE_STOCK_NOTIFY": "true", "NOTIFICATION_DAILY_DIGEST_ENABLED": "true",
        "MD2IMG_ENGINE": "legacy-engine", "MARKDOWN_TO_IMAGE_CHANNELS": "dingtalk",
    }
    dev = resolved_contract(REF, fixture_values)
    assert all(dev[key] == "" for key in blocked)
    assert all(dev[key] == "telegram" for key in ROUTES)
    assert dev["MERGE_EMAIL_NOTIFICATION"] == "true"
    assert dev["SINGLE_STOCK_NOTIFY"] == dev["NOTIFICATION_DAILY_DIGEST_ENABLED"] == "false"
    assert dev["MARKDOWN_TO_IMAGE_CHANNELS"] == "telegram" and dev["MD2IMG_ENGINE"] == "playwright"
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_MESSAGE_THREAD_ID",
                "TAVILY_API_KEYS", "BRAVE_API_KEYS"):
        assert dev[key] == fixture_values[key]
    for ref in (MAIN, REF + "-other", "refs/tags/example"):
        old = resolved_contract(ref, fixture_values)
        assert all(old[key] == fixture_values[key] for key in blocked | set(ROUTES))
        assert old["MERGE_EMAIL_NOTIFICATION"] == "false"
        assert old["SINGLE_STOCK_NOTIFY"] == old["NOTIFICATION_DAILY_DIGEST_ENABLED"] == "true"
        assert old["MARKDOWN_TO_IMAGE_CHANNELS"] == "" and old["MD2IMG_ENGINE"] == "legacy-engine"
    image_setup = [step for step in stages() if step.get("uses", "").startswith("actions/setup-node@")
                   or "playwright install" in step.get("run", "")]
    assert len(image_setup) == 2
    assert all(resolve(step["if"], REF) and not resolve(step["if"], MAIN) for step in image_setup)


def test_public_upload_uses_only_successful_staged_directory():
    steps = stages()
    stage_index, stage = next((i, s) for i, s in enumerate(steps) if s.get("id") == "stage_public_evidence")
    upload_index, upload = next((i, s) for i, s in enumerate(steps)
                                if s.get("uses", "").startswith("actions/upload-artifact@"))
    assert stage_index < upload_index
    assert 'scripts.stage_public_artifact' in stage["run"]
    assert '--output-dir "$RUNNER_TEMP/dsa-public-artifact"' in stage["run"]
    assert stage["if"] == "${{ !cancelled() }}"
    assert upload["if"] == "${{ !cancelled() && steps.stage_public_evidence.outcome == 'success' }}"
    assert upload["with"]["path"] == "${{ runner.temp }}/dsa-public-artifact/public-run-evidence.json"
    assert upload["with"]["if-no-files-found"] == "error"


@pytest.mark.parametrize("bot,chat", [("", ""), ("fixture-bot", ""), ("   ", "1234")])
def test_missing_dev_telegram_stops_before_python(tmp_path, bot, chat):
    script = analysis_step()["run"]
    script = re.sub(r"\$\{\{ github.event.inputs.(?:mode|force_run).*? \}\}", "full", script)
    completed = subprocess.run(
        ["/bin/bash", "-e", "-c", script], cwd=tmp_path,
        env={"GITHUB_REF": REF, "TELEGRAM_BOT_TOKEN": bot, "TELEGRAM_CHAT_ID": chat,
             "PATH": "/nonexistent"},
        text=True, capture_output=True,
    )
    assert completed.returncode == 1
    assert "Development run blocked" in completed.stdout
    assert not completed.stderr


def test_workflow_masks_direct_output_and_preserves_failure(tmp_path):
    token = "synthetic-high-entropy-bot-credential"
    (tmp_path / "main.py").write_text(
        "import os, sys\n"
        "value = os.environ['TELEGRAM_BOT_TOKEN']\n"
        "print(f'POST https://api.telegram.org/bot{value}/sendMessage')\n"
        "print(f'SDK exception: {value}', file=sys.stderr)\n"
        "sys.exit(17)\n",
        encoding="utf-8",
    )
    script = analysis_step()["run"]
    script = re.sub(r"\$\{\{ github.event.inputs.(?:mode|force_run).*? \}\}", "full", script)
    completed = subprocess.run(
        ["/bin/bash", "-e", "-c", script], cwd=tmp_path,
        env={"GITHUB_REF": REF, "TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": "1234",
             "PYTHONPATH": str(ROOT), "PATH": str(Path(sys.executable).parent) + os.pathsep + "/usr/bin:/bin"},
        text=True, capture_output=True,
    )
    assert completed.returncode == 17
    assert token not in completed.stdout + completed.stderr
    assert "bot[REDACTED]/sendMessage" in completed.stdout
    assert "SDK exception: [REDACTED]" in completed.stdout


def test_dev_workflow_resolves_one_combined_telegram_batch(production, monkeypatch):
    from src.feishu_doc import FeishuDocManager
    from src.search_service import get_search_service
    from src import financial_dashboard

    if os.environ.get("DSA_TEST_REAL_CHROMIUM") != "1":
        from PIL import Image

        # Fixture only at the browser boundary. Production builds the actual
        # pages, persists them, and passes them through its real delivery ledger.
        def render_fixture(pages, output, *, failures=None):
            paths = []
            for name, _html in pages:
                path = output / (name + ".png")
                Image.new("RGB", (2160, 24), "white").save(path)
                paths.append(path)
            return paths

        monkeypatch.setattr(financial_dashboard, "render_pages", render_fixture)

    keys = analysis_step()["env"]
    blocked = {key for key in keys if BLOCKED_CHANNEL.match(key)} | BLOCKED_NEWS
    source = {
        **dict.fromkeys(blocked, "fixture-must-not-be-injected"),
        **dict.fromkeys(ROUTES, "dingtalk"),
        "TELEGRAM_BOT_TOKEN": "fixture-bot-not-real", "TELEGRAM_CHAT_ID": "987654321",
        "TELEGRAM_MESSAGE_THREAD_ID": "1234",
        "TAVILY_API_KEYS": "fixture-key", "BRAVE_API_KEYS": "",
        "MARKDOWN_TO_IMAGE_CHANNELS": "dingtalk", "MD2IMG_ENGINE": "legacy-engine",
        "SINGLE_STOCK_NOTIFY": "true", "NOTIFICATION_DAILY_DIGEST_ENABLED": "true",
    }
    resolved = resolved_contract(REF, source)
    for key, value in resolved.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(FeishuDocManager, "create_daily_doc",
                        lambda *args, **kwargs: pytest.fail("Feishu must not write in the dev workflow"))
    production.flags(DSA_FINANCIAL_DASHBOARD=True)
    batch = production.run()
    assert batch and batch.path and batch.dashboard
    assert all(s["merge"] is True for s in production.trace if s["stage"] == "pipeline")
    assert sum(e["stage"] == "delivery" and e["when"] == "enter" for e in production.trace) == 1
    expected_png = batch.dashboard.manifest["expected_png"]
    assert expected_png
    assert len(production.media) == len(expected_png) + 1  # dashboard pages plus full Markdown
    assert (batch.dashboard.directory / "telegram-delivery.json").is_file()
    assert production.results == [True]
    assert not production.messages and not production.other and not production.network
    assert [provider.name for provider in get_search_service()._providers] == ["Tavily"]
