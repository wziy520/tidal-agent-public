"""OpenAI-compatible error envelope and mappings."""

from __future__ import annotations

from tidal.errors import ForbiddenError, TidalError

_TYPE_BY_STATUS = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    429: "rate_limit_error",
    502: "upstream_error",
    503: "service_unavailable",
    504: "upstream_timeout",
}


class OpenAIError(Exception):
    """An error that serialises to the OpenAI error body."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 400,
        error_type: str | None = None,
        code: str | None = None,
        param: str | None = None,
        retry_after: int | None = None,
        usage: dict | None = None,
    ) -> None:
        self.message = message
        self.status = status
        self.type = error_type or _TYPE_BY_STATUS.get(status, "api_error")
        self.code = code
        self.param = param
        self.retry_after = retry_after
        # Some upstreams include partial token usage on an error body (400/429);
        # those tokens were consumed and must still be metered (spec 1.6).
        self.usage = usage
        super().__init__(message)

    def body(self) -> dict:
        return {
            "error": {
                "message": self.message,
                "type": self.type,
                "code": self.code,
                "param": self.param,
            }
        }

    def headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.retry_after is not None:
            headers["Retry-After"] = str(max(0, int(self.retry_after)))
        if self.status == 401:
            headers["WWW-Authenticate"] = 'Bearer error="invalid_token"'
        return headers


def from_tidal_error(exc: TidalError) -> OpenAIError:
    status = exc.http_status
    error_type = _TYPE_BY_STATUS.get(status, "api_error")
    if isinstance(exc, ForbiddenError):
        error_type = "permission_error"
    retry_after = getattr(exc, "retry_after_s", None)
    return OpenAIError(
        exc.message or exc.code,
        status=status,
        error_type=error_type,
        code=exc.code,
        retry_after=retry_after,
    )


def no_healthy_endpoint() -> OpenAIError:
    return OpenAIError(
        "no healthy upstream endpoint available",
        status=503,
        code="no_healthy_endpoint",
        retry_after=30,
    )


def model_not_found(model: str) -> OpenAIError:
    return OpenAIError(
        f"model {model!r} does not exist",
        status=404,
        code="model_not_found",
        param="model",
    )


def alias_unresolved(model: str) -> OpenAIError:
    return OpenAIError(
        f"model alias {model!r} does not resolve to a deployment",
        status=400,
        code="alias_unresolved",
        param="model",
    )


def model_not_allowed(model: str) -> OpenAIError:
    return OpenAIError(
        f"model {model!r} is not allowed for this key",
        status=403,
        error_type="permission_error",
        code="model_not_allowed",
        param="model",
    )


def budget_unavailable(retry_after_s: int = 5) -> OpenAIError:
    return OpenAIError(
        "budget backend unavailable",
        status=503,
        code="budget_unavailable",
        retry_after=retry_after_s,
    )


def upstream_timeout() -> OpenAIError:
    return OpenAIError("upstream timed out", status=504, code="upstream_timeout")


def upstream_unavailable(detail: str = "") -> OpenAIError:
    message = "upstream unavailable" + (f": {detail}" if detail else "")
    return OpenAIError(message, status=502, code="upstream_unavailable")