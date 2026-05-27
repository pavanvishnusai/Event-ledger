import contextvars
import json
import logging
from datetime import datetime, timezone
from typing import Any

TRACE_ID_HEADER = "X-Trace-Id"

_TRACE_ID_CONTEXT: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="-")
_METHOD_CONTEXT: contextvars.ContextVar[str] = contextvars.ContextVar("http_method", default="-")
_PATH_CONTEXT: contextvars.ContextVar[str] = contextvars.ContextVar("http_path", default="-")


def get_trace_id() -> str:
    return _TRACE_ID_CONTEXT.get()


def bind_trace_id(trace_id: str) -> contextvars.Token[str]:
    return _TRACE_ID_CONTEXT.set(trace_id)


def reset_trace_id(token: contextvars.Token[str]) -> None:
    _TRACE_ID_CONTEXT.reset(token)


def bind_request_context(method: str, path: str) -> tuple[contextvars.Token[str], contextvars.Token[str]]:
    method_token = _METHOD_CONTEXT.set(method)
    path_token = _PATH_CONTEXT.set(path)
    return method_token, path_token


def reset_request_context(tokens: tuple[contextvars.Token[str], contextvars.Token[str]]) -> None:
    method_token, path_token = tokens
    _METHOD_CONTEXT.reset(method_token)
    _PATH_CONTEXT.reset(path_token)


def log_fields(**kwargs: Any) -> dict[str, dict[str, Any]]:
    return {"log_fields": kwargs}


class JsonFormatter(logging.Formatter):
    def __init__(self, service_name: str):
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "service": self.service_name,
            "traceId": _TRACE_ID_CONTEXT.get(),
            "message": record.getMessage(),
            "method": _METHOD_CONTEXT.get(),
            "path": _PATH_CONTEXT.get(),
        }

        record_fields = getattr(record, "log_fields", None)
        if isinstance(record_fields, dict):
            payload.update(record_fields)

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


def configure_logging(service_name: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(service_name))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
