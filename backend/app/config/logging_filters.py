"""Privacy-safe logging filters to redact URL tokens and secrets from application & access logs."""

import logging
import re

_QUERY_SECRET_RE = re.compile(
    r"(?i)((?:[?&](?:flow_token|flow_call_token|token)=)|(?:/flow/c/))([^&\s\"'/]+)"
)


def redact_sensitive_text(text: str) -> str:
    """Redact sensitive flow/WebSocket token parameters from log strings."""
    return _QUERY_SECRET_RE.sub(r"\1[REDACTED]", text)


def _redact_arg(arg: object) -> object:
    if isinstance(arg, str):
        return redact_sensitive_text(arg)
    if arg is None or isinstance(arg, (int, float, bool)):
        return arg
    rendered = str(arg)
    redacted = redact_sensitive_text(rendered)
    return redacted if redacted != rendered else arg


class SensitiveQueryRedactionFilter(logging.Filter):
    """Logging filter that strips flow/WebSocket query tokens from messages and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive_text(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: _redact_arg(val) for key, val in record.args.items()}
        return True


def install_log_redaction_filters() -> None:
    """Attach SensitiveQueryRedactionFilter to app, root, HTTPX, and Uvicorn loggers."""
    target_loggers = (
        logging.getLogger(),
        logging.getLogger("rusti_calling"),
        logging.getLogger("uvicorn"),
        logging.getLogger("uvicorn.access"),
        logging.getLogger("uvicorn.error"),
        logging.getLogger("httpx"),
        logging.getLogger("httpx2"),
    )
    for target in target_loggers:
        if not any(isinstance(f, SensitiveQueryRedactionFilter) for f in target.filters):
            target.addFilter(SensitiveQueryRedactionFilter())
        for handler in target.handlers:
            if not any(isinstance(f, SensitiveQueryRedactionFilter) for f in handler.filters):
                handler.addFilter(SensitiveQueryRedactionFilter())
