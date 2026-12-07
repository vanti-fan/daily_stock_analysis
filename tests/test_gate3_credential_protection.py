"""Credential-remediation checks: synthetic data, no outbound provider calls."""
import csv
import json
import logging
from io import StringIO
from types import SimpleNamespace
from urllib.parse import quote
from unittest.mock import Mock

import pytest
import requests

from src.logging_config import DEFAULT_QUIET_LOGGERS, LITELLM_LOGGERS, setup_logging
from src.notification_sender.telegram_sender import TelegramSender
from src.raw_data_archive import csv_bytes, json_bytes
from src.search_service import BraveSearchProvider, TavilySearchProvider
from src.sensitive_data import REDACTED, redact_sensitive_text

SECRET = "synth_secret_payload/with+space here"
TG_TOKEN = "123456789:" + "A" * 35
HTTP_BODY = "synthetic upstream payload not allowed in logs"


@pytest.mark.parametrize(
    "replay, forbidden",
    [
        ("POST https://api.telegram.org/bot" + TG_TOKEN + "/sendMessage", TG_TOKEN),
        ("https://user:pass@vendor.example/?code=002938", "user:pass"),
        ("https://example.test/?ticker=002938&Api-Key=bad-auth-value", "bad-auth-value"),
        ("request=https%3A%2F%2Fexample.test%2F%3Ftoken%3Dopaque%26x%3D1", "opaque"),
        ("headers={'X-Subscription-Token': 'ordinary-provider-credential'}", "ordinary-provider-credential"),
        ("Authorization: Bearer test-secret-abc", "test-secret-abc"),
        ("Cookie: token1=123; token2=456", "token2=456"),
        ("chat_id=-1234567890 thread_id=21", "-1234567890"),
        ('{"chat_id": -10000000001, "message_thread_id": 3374}', "3374"),
    ],
)
def test_redactor_covers_common_credential_surfaces(replay, forbidden):
    clean = redact_sensitive_text(replay)
    assert REDACTED in clean
    assert forbidden not in clean
    assert redact_sensitive_text(clean) == clean


def test_log_formatter_redacts_console_info_file_debug_file_and_exception(tmp_path, monkeypatch, capsys):
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    loggers = [logging.getLogger(name) for name in DEFAULT_QUIET_LOGGERS + LITELLM_LOGGERS]
    old_levels = [logger.level for logger in loggers]
    console_text = ""
    try:
        setup_logging(log_prefix="security", log_dir=str(tmp_path), debug=True)
        # Simulates startup loading credential configuration after installing sinks.
        monkeypatch.setenv("TEST_VENDOR_API_KEY", SECRET)
        logger = logging.getLogger("dsa.security_test")
        logger.info("price 47.40, provider URL https://example.test/?code=002938")
        logger.debug("echo provider credential %r", SECRET)
        try:
            raise RuntimeError(
                f"provider failure at https://api.telegram.org/bot{TG_TOKEN}/sendMessage "
                f"with encoded credential {quote(SECRET, safe='')}"
            )
        except RuntimeError:
            logger.exception("request failed")
        for handler in root.handlers:
            handler.flush()
        console_text = capsys.readouterr().out
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            if handler not in handlers:
                handler.close()
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(level)
        for logger, old_level in zip(loggers, old_levels):
            logger.setLevel(old_level)
    logs = sorted(tmp_path.glob("*.log"))
    assert len(logs) == 2
    for emitted in [console_text] + [log.read_text(encoding="utf-8") for log in logs]:
        assert TG_TOKEN not in emitted
        assert SECRET not in emitted
        assert quote(SECRET, safe="") not in emitted
        assert "RuntimeError" in emitted and REDACTED in emitted
        assert "47.40" in emitted and "https://example.test/?code=002938" in emitted


def test_archive_sanitizes_nested_credentials_and_csv_without_replacing_prices(monkeypatch):
    monkeypatch.setenv("TEST_VENDOR_API_KEY", SECRET)
    monkeypatch.setenv("TELEGRAM_MESSAGE_THREAD_ID", "938")
    payload = json.loads(json_bytes({
        "quote": {"price": 47.40, "volume": 938, "code": "002938",
                  "links": ["https://market.example/?key=no-label-secret&symbol=002938",
                            "https://market.example/news/brief?symbol=002938"],
                  "error": [f"upstream emitted {quote(SECRET, safe='')}"],
                  "api_key": "remove-field"},
    }))
    q = payload["quote"]
    assert (q["price"], q["volume"], q["code"]) == (47.40, 938, "002938")
    assert "api_key" not in q
    assert q["links"][1] == "https://market.example/news/brief?symbol=002938"
    assert q["links"][0] == f"https://market.example/?key={REDACTED}&symbol=002938"
    assert q["error"] == ["upstream emitted " + REDACTED]
    parsed = next(csv.DictReader(StringIO(csv_bytes([
        {"code": "002938", "close": 47.40, "data_source": "provider " + SECRET}
    ]).decode())))
    assert parsed["data_source"] == "provider " + REDACTED
    assert parsed["code"] == "002938" and float(parsed["close"]) == 47.40


def test_telegram_errors_do_not_log_raw_timeout_or_response(monkeypatch, caplog):
    sender = TelegramSender(SimpleNamespace(
        telegram_bot_token=TG_TOKEN, telegram_chat_id="synthetic-chat", telegram_message_thread_id=None,
    ))
    response = requests.Response()
    response.status_code = 401
    response._content = (HTTP_BODY + " " + TG_TOKEN).encode()
    request = Mock(side_effect=[requests.Timeout(f"POST /bot{TG_TOKEN}/sendMessage"), response, response])
    monkeypatch.setattr("src.notification_sender.telegram_sender.requests.post", request)
    monkeypatch.setattr("src.notification_sender.telegram_sender.time.sleep", lambda seconds: None)
    with caplog.at_level(logging.DEBUG):
        assert not sender.send_to_telegram("report")
        assert not sender._send_telegram_photo(b"PNG")
    assert request.call_count == 3
    assert TG_TOKEN not in caplog.text and HTTP_BODY not in caplog.text
    assert "attempt 1/3" in caplog.text and "HTTP 401" in caplog.text


def test_brave_error_response_and_key_pool_only_log_status(monkeypatch, caplog):
    response = requests.Response()
    response.status_code = 429
    response._content = (HTTP_BODY + " " + SECRET).encode()
    request = Mock(return_value=response)
    monkeypatch.setattr("src.search_service.requests.get", request)
    provider = BraveSearchProvider([SECRET])
    with caplog.at_level(logging.DEBUG):
        result = provider.search("test", 2)
    assert request.call_count == 1
    assert not result.success and result.error_message == "HTTP 429"
    assert SECRET[:8] not in caplog.text and HTTP_BODY not in caplog.text
    assert "HTTP 429" in caplog.text and "credential failure count" in caplog.text


def test_tavily_exception_detail_neither_logged_nor_returned(monkeypatch, caplog):
    response = requests.Response()
    response.status_code = 429
    search = Mock(side_effect=requests.HTTPError(HTTP_BODY + " " + SECRET, response=response))
    monkeypatch.setattr("tavily.TavilyClient", lambda **kwargs: SimpleNamespace(search=search))
    provider = TavilySearchProvider([SECRET])
    with caplog.at_level(logging.DEBUG):
        result = provider.search("test", 2)
    assert search.call_count == 1 and not result.success
    assert result.error_message == "HTTPError (HTTP 429)"
    assert SECRET[:8] not in caplog.text and HTTP_BODY not in caplog.text
