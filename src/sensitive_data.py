"""Small shared redactor for logs and structured evidence (not a license filter)."""
from __future__ import annotations

import re
from collections.abc import Iterable
from os import environ
from urllib.parse import quote, quote_plus

REDACTED = "[REDACTED]"
_ENV_SECRET = re.compile(
    r"(?:^|_)(?:API_?KEYS?|ACCESS_?TOKEN|BOT_?TOKEN|APP_?SECRET|APP_?KEY|"
    r"BEARER_?TOKEN|AUTH_?TOKEN|SUBSCRIPTION_?TOKEN|WEBHOOK_?URLS?|"
    r"WEBHOOK_?SECRET|PASSWORD|PRIVATE_?KEY|HMAC_?SECRET|SENDKEY|TOKEN|SECRET|KEYS?)$"
)
_KEY_NAMES = (
    r"(?:[a-z][\w.-]*[-_])?(?:api[-_]?keys?|(?:access|bot|auth|refresh|folder|bearer)[-_]?token|"
    r"token|client[-_]?secret|app[-_]?secret|secret|password|passwd|credential|"
    r"authorization|cookie|x[-_]subscription[-_]token|chat[-_]id|(?:message[-_])?thread[-_]id)|sig(?:nature)?|access[-_]?key|key"
)
_JSON_VALUE = re.compile(
    rf"""(?P<label>(?<![\w.-])(?P<q>["'])(?:{_KEY_NAMES})(?P=q)\s*:\s*)(?P<v>["'])(?:\\.|(?!(?P=v))[^\r\n])*(?P=v)""",
    re.I,
)
_PARAM_VALUE = re.compile(
    rf"(?P<label>(?:[?&]|&amp;|%3[fF]|%26)(?:{_KEY_NAMES})(?:=|%3[dD]))[^&\s#\"'<>\[\]]+",
    re.I,
)
_HEADER_VALUE = re.compile(
    r"(\b(?:authorization|proxy-authorization|x-api-key|x-subscription-token)\s*:\s*)"
    r"(?!\[REDACTED\])[^\s,;\[\]{}][^\r\n,;\[\]{}]*",
    re.I,
)
_COOKIE = re.compile(r"(\b(?:set-)?cookie\s*:\s*)(?!\[REDACTED\])[^\s\[{}][^\r\n]*", re.I)
_ASSIGNMENT_VALUE = re.compile(
    rf"(?P<label>(?<![\w.-])(?:{_KEY_NAMES})\s*=\s*)(?P<value>[\"']?[A-Za-z0-9%+./_-][A-Za-z0-9%+./_=:-]*)",
    re.I,
)
_NUMERIC_JSON_ID = re.compile(
    r"""(?P<label>["'](?:chat_id|message_thread_id|thread_id)["']\s*:\s*)-?\d+(?![.\d])""", re.I,
)
_BOT_PATH = re.compile(
    r"((?:https?://)?api\.telegram\.org(?::\d+)?/bot)[^/\s?\"'<>]+",
    re.I,
)
_AUTH_IN_URL = re.compile(r"(https?://)[^/\s@\"'<>]+:[^/\s@\"'<>]+@", re.I)
_BEARER = re.compile(r"\b((?:Bearer|Basic)\s+)[A-Za-z0-9+/._~=:-]+", re.I)
_KNOWN = re.compile(
    r"(?<![\w-])(?:\d{7,14}(?::|%3A)[A-Za-z0-9_-]{30,}|AIza[A-Za-z0-9_-]{35}|"
    r"tvly-[A-Za-z0-9_-]{16,}|(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{24,}|"
    r"sk-(?:proj-|ant-api\d+-|or-v1-)?[A-Za-z0-9_-]{23,})(?![\w-])",
    re.I,
)


def configured_secret_values() -> tuple[str, ...]:
    """Return process-configured credential scalars for internal matching only.

    Names are selected narrowly, without exposing the environment or matching
    generic configuration. Short values are not globally replaced (for example
    a six-digit stock code), but still match in a credential context.
    """
    values = set()
    for name, value in environ.copy().items():
        if not _ENV_SECRET.search(name) and name not in {
            "TELEGRAM_CHAT_ID", "TELEGRAM_MESSAGE_THREAD_ID", "LONGBRIDGE_OAUTH_TOKEN_CACHE_B64",
        }:
            continue
        if name.endswith("CHAT_ID") or name.endswith("THREAD_ID"):
            if value.strip():
                values.add(value.strip())
            continue
        for entry in re.split(r"[,\r\n]", value):
            token = entry.strip()
            if len(token) >= 8:
                values.add(token)
    return tuple(sorted(values, key=lambda item: (-len(item), item)))


def _replace_literal(text: str, value: str) -> str:
    # IDs and topic numbers are redacted in named fields/headers, not wherever
    # the same digits appear in prices, trade dates, stock codes or page counts.
    if value.lstrip("-").isdigit():
        if len(value) < 9:
            return text
        return re.sub(r"(?<![\w.])" + re.escape(value) + r"(?![\w.])", REDACTED, text)
    for variant in dict.fromkeys((value, quote(value, safe=""), quote_plus(value, safe=""))):
        if variant:
            text = text.replace(variant, REDACTED)
    return text


def redact_sensitive_text(text: str, *, secrets: Iterable[str] = ()) -> str:
    """Redact credential strings without changing normal report text/URLs."""
    if not text:
        return text
    text = _BOT_PATH.sub(r"\1" + REDACTED, text)
    text = _AUTH_IN_URL.sub(r"\1" + REDACTED + "@", text)
    text = _JSON_VALUE.sub(lambda match: match["label"] + match["v"] + REDACTED + match["v"], text)
    text = _NUMERIC_JSON_ID.sub(lambda match: match["label"] + '"' + REDACTED + '"', text)
    text = _PARAM_VALUE.sub(lambda match: match["label"] + REDACTED, text)
    text = _HEADER_VALUE.sub(r"\1" + REDACTED, text)
    text = _COOKIE.sub(r"\1" + REDACTED, text)
    text = _BEARER.sub(r"\1" + REDACTED, text)
    text = _ASSIGNMENT_VALUE.sub(lambda match: match["label"] + REDACTED, text)
    text = _KNOWN.sub(REDACTED, text)
    for value in secrets:
        if value:
            text = _replace_literal(text, value)
    return text


def request_failure_summary(exc: BaseException) -> str:
    """Report safe status/type only, never a remote exception message or body."""
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(exc, "response", None), "status_code", None)
    label = type(exc).__name__
    return f"{label} (HTTP {status})" if isinstance(status, int) and 100 <= status <= 599 else label
