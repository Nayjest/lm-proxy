from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


def upstream_status(e: Exception) -> int:
    """HTTP status the upstream provider answered with, 502 if it gave none."""
    statuses = (
        getattr(e, "status_code", None),  # OpenAI, Anthropic
        getattr(e, "code", None),  # Google
        getattr(getattr(e, "response", None), "status_code", None),  # httpx, requests
    )
    return next((s for s in statuses if isinstance(s, int) and 400 <= s < 600), 502)


def upstream_message(e: Exception) -> str | None:
    """The upstream provider's message if it rejected the client's request, None otherwise."""
    if upstream_status(e) not in (400, 404, 422):
        return None
    body = getattr(e, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else None
    messages = (
        error.get("message") if isinstance(error, dict) else None,  # OpenAI, Anthropic
        getattr(e, "message", None),  # Google
    )
    return next((m for m in messages if isinstance(m, str)), None)


class OpenAIHTTPException(Exception):
    """
    OpenAI API-compatible exception.
    """

    # HTTPException from FastAPI is not used directly to provide error response format
    # compatible with OpenAI API.

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_type: str = "invalid_request_error",
        code: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        self.code = code
        self.headers = headers or {}

    @classmethod
    def register(cls, app: FastAPI) -> None:
        """Register exception handler with FastAPI app."""
        app.add_exception_handler(cls, cls._handler)

    @staticmethod
    async def _handler(request: Request, exc: "OpenAIHTTPException") -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            headers=exc.headers,
            content={
                "error": {
                    "message": exc.message,
                    "type": exc.error_type,
                    "code": exc.code,
                }
            },
        )
