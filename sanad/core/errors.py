"""One shape for every failure: {"error": {"code", "message", "details"}}."""

from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

log = structlog.get_logger("app")


class AppError(Exception):
    """An error with a stable code. The apps switch on the code and show the message."""

    def __init__(self, code: str, message: str, status: int = 400, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


class NotFound(AppError):
    def __init__(self, what: str = "This") -> None:
        super().__init__("NOT_FOUND", f"{what} does not exist, or it belongs to somebody else.", 404)


class Forbidden(AppError):
    def __init__(self, message: str = "Your role does not allow this.") -> None:
        super().__init__("FORBIDDEN", message, 403)


class Unauthorized(AppError):
    def __init__(self, message: str = "Please sign in.") -> None:
        super().__init__("UNAUTHORIZED", message, 401)


class Invalid(AppError):
    def __init__(self, message: str, code: str = "INVALID", details: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, 422, details)


class LimitReached(AppError):
    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__("LIMIT_REACHED", message, 402, details)


def error_body(code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or {}}}


_CODES = {
    400: "BAD_REQUEST", 401: "UNAUTHORIZED", 403: "FORBIDDEN", 404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED", 409: "CONFLICT", 413: "TOO_LARGE", 429: "RATE_LIMITED",
}  # fmt: skip


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        headers = {"Retry-After": str(exc.details["retryAfter"])} if exc.status == 429 else None
        return JSONResponse(error_body(exc.code, exc.message, exc.details), exc.status, headers)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [
            {
                "field": ".".join(str(p) for p in err.get("loc", ()) if p not in ("body", "query", "path")),
                "message": str(err.get("msg", "Invalid value")).removeprefix("Value error, "),
            }
            for err in exc.errors()
        ]
        message = fields[0]["message"] if len(fields) == 1 else "Some fields are not right."
        return JSONResponse(error_body("VALIDATION_ERROR", message, {"fields": fields}), 422)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _CODES.get(exc.status_code, "HTTP_ERROR")
        return JSONResponse(error_body(code, str(exc.detail)), exc.status_code, exc.headers)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled_error", path=request.url.path, error=type(exc).__name__)
        return JSONResponse(error_body("INTERNAL_ERROR", "Something went wrong. Please try again."), 500)
