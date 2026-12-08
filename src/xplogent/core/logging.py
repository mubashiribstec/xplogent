"""Logging setup — a single place to configure Xplogent's logger."""

from __future__ import annotations

import logging
import os
import re

_CONFIGURED = False


def setup_logging(level: str | None = None) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    lvl = (level or os.environ.get("XPLOGENT_LOG_LEVEL", "INFO")).upper()
    logging.basicConfig(
        level=getattr(logging, lvl, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s — %(message)s",
        datefmt="%H:%M:%S",
    )
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    setup_logging()
    return logging.getLogger(f"xplogent.{name}")


# Secrets that end up in URLs: the dashboard token on WebSocket URLs (?token=…), the
# Telnyx webhook path secret, and any key= / secret= query value. uvicorn's access log
# writes the full path, so these are masked before a line reaches server.log.
_URL_SECRETS = re.compile(r"((?:[?&](?:token|access_token|key|secret|api_key)=))[^&\s\"']+"
                          r"|(/telephony/webhook/)[^/?\s\"']+", re.I)


def redact(text: str) -> str:
    return _URL_SECRETS.sub(lambda m: (m.group(1) or m.group(2)) + "***", text)


class RedactFilter(logging.Filter):
    """Mask URL secrets in a record's message and arguments (uvicorn's access formatter
    unpacks the arguments, so they are rewritten in place, not flattened)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: redact(v) if isinstance(v, str) else v for k, v in record.args.items()}
        return True


_REDACT = RedactFilter()


def install_redaction() -> None:
    """Put the filter on uvicorn's loggers (idempotent)."""
    for name in ("uvicorn.access", "uvicorn.error", "uvicorn"):
        lg = logging.getLogger(name)
        if _REDACT not in lg.filters:
            lg.addFilter(_REDACT)
