import logging
import re
import threading

_lock = threading.Lock()
_secrets: set[str] = set()

_PATTERNS = [
    (re.compile(r"(?i)(cookie\s*[:=]\s*)([^\r\n]+)"), r"\1[redacted]"),
    (re.compile(r"(?i)(set-cookie\s*[:=]\s*)([^\r\n]+)"), r"\1[redacted]"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)([^\r\n,]+)"), r"\1[redacted]"),
    (re.compile(r"(?i)(password\s*[\"']?\s*[:=]\s*[\"']?)([^\s\"',}]+)"), r"\1[redacted]"),
    (re.compile(r"(?i)(token\s*[\"']?\s*[:=]\s*[\"']?)([^\s\"',}]+)"), r"\1[redacted]"),
    (re.compile(r"(https?://[^\s/]+/)[^\s\"'<>]*(hook|webhook)[^\s\"'<>]*", re.I), r"\1[redacted-webhook]"),
]


def register_secret(value: str | None) -> None:
    if value and len(value) >= 6:
        with _lock:
            _secrets.add(value)


def redact(text: str) -> str:
    if not text:
        return text
    with _lock:
        known = sorted(_secrets, key=len, reverse=True)
    for value in known:
        if value in text:
            text = text.replace(value, "[redacted]")
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    from .sensitive import scrub_text
    return scrub_text(text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        record.msg = redact(message)
        record.args = ()
        if record.exc_info and record.exc_info[1] is not None:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter())
    root.handlers = [handler]
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx", "httpcore"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
