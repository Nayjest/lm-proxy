"""Core LM-Proxy logic"""

import asyncio
import fnmatch
import json
import logging
import secrets
import time
import hashlib
import inspect
from datetime import datetime
from typing import Optional

import microcore as mc
from fastapi import HTTPException
from openai.types.chat.chat_completion import Choice
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .base_types import ChatCompletionRequest, RequestContext
from .bootstrap import env
from .config import Config
from .utils import get_client_ip
from .errors import OpenAIHTTPException, upstream_status


def parse_routing_rule(rule: str, config: Config) -> tuple[str, str]:
    """
    Parses a routing rule in the format 'connection.model' or 'connection.*'.
    Returns a tuple of (connection_name, model_part).
    Args:
        rule (str): The routing rule string.
        config (Config): The configuration object containing defined connections.
    Raises:
        ValueError: If the rule format is invalid or the connection is unknown.
    """
    if "." not in rule:
        raise ValueError(
            f"Invalid routing rule '{rule}'. Expected format: 'connection.model' or 'connection.*'"
        )
    connection_name, model_part = rule.split(".", 1)
    if connection_name not in config.connections:
        raise ValueError(
            f"Routing selected unknown connection '{connection_name}'. "
            f"Defined connections: {', '.join(config.connections.keys()) or '(none)'}"
        )
    return connection_name, model_part


def resolve_connection_and_model(config: Config, external_model: str) -> tuple[str, str]:
    """
    Resolves the connection name and model name based on routing rules.
    Args:
        config (Config): The configuration object containing routing rules.
        external_model (str): The external model name from the request.
    """
    for model_match, rule in config.routing.items():
        if fnmatch.fnmatchcase(external_model, model_match):
            connection_name, model_part = parse_routing_rule(rule, config)
            resolved_model = external_model if model_part == "*" else model_part
            return connection_name, resolved_model

    raise OpenAIHTTPException(
        f"No routing rule matched model '{external_model}'. "
        'Add a catch-all rule like "*" = "openai.gpt-3.5-turbo" if desired.',
        status_code=404,
        code="model_not_found",
    )


def print_llm_request(ctx: RequestContext):
    """
    Prints the LLM request to stdout when the `print_stream` option is enabled.

    LM-Proxy queries the LLM API function directly instead of using microcore.allm(),
    so microcore request / response handlers are triggered explicitly.
    """
    if env.config.print_stream:
        for handler in mc.env().llm_before_handlers:
            handler(ctx.request.messages, **ctx.llm_params)


def finish_printing_llm_response(ctx: RequestContext):
    """
    Completes printing of the LLM response to stdout, in particular terminates
    the line of the streamed output, when the `print_stream` option is enabled.

    See print_llm_request().
    """
    if env.config.print_stream:
        for handler in mc.env().llm_after_handlers:
            handler(ctx.response)


def error_message(e: Exception) -> str:
    """What the client is told about a failed upstream call."""
    details = f" [{type(e).__name__}]: {e}" if env.debug else ""
    return "Error processing upstream provider response" + details


async def process_stream(
    async_llm_func,
    request: ChatCompletionRequest,
    ctx: RequestContext,
):
    """
    Starts the LLM function and returns the stream of its response.
    Raises its error if it fails before streaming anything.
    """
    prompt = request.messages
    queue = asyncio.Queue()
    end = object()  # marks the end of the stream in the queue
    stream_id = f"chatcmpl-{secrets.token_hex(12)}"
    created = int(time.time())

    async def callback(chunk):
        await queue.put(chunk)

    def make_chunk(delta=None, content=None, finish_reason=None, error=None) -> str:
        if delta is None:
            delta = {"content": str(content)} if content is not None else {}
        obj = {
            "id": stream_id,
            "object": "chat.completion.chunk",
            "created": created,
            "choices": [{"index": 0, "delta": delta}],
        }
        if error is not None:
            obj["error"] = {"message": error_message(error), "type": type(error).__name__}
            if finish_reason is None:
                finish_reason = "error"
        if finish_reason is not None:
            obj["choices"][0]["finish_reason"] = finish_reason
        return "data: " + json.dumps(obj) + "\n\n"

    task = asyncio.create_task(async_llm_func(prompt, **ctx.llm_params, callback=callback))
    task.add_done_callback(lambda _: queue.put_nowait(end))
    first_block = await queue.get()
    if first_block is end and task.exception():
        raise task.exception()

    async def stream(block):
        try:
            yield make_chunk(delta={"role": "assistant"})
            while block is not end:
                yield make_chunk(content=block)
                block = await queue.get()
        finally:
            try:
                result = await task
                ctx.response = result
            except Exception as e:
                ctx.error = e
                yield make_chunk(error=e)
            finish_printing_llm_response(ctx)

        if tool_calls := getattr(ctx.response, "tool_calls", None):
            yield make_chunk(
                delta={
                    "tool_calls": [
                        {
                            "index": i,
                            "id": call.id,
                            "type": "function",
                            "function": {"name": call.name, "arguments": call.arguments},
                        }
                        for i, call in enumerate(tool_calls)
                    ]
                }
            )
        finish_reason = getattr(ctx.response, "finish_reason", None) or "stop"
        yield make_chunk(finish_reason="error" if ctx.error else finish_reason)
        yield "data: [DONE]\n\n"
        await log_non_blocking(ctx)
        if ctx.error:
            if env.debug:
                raise ctx.error
            logging.error(ctx.error)

    return stream(first_block)


def read_api_key(request: Request) -> str:
    """
    Extracts the Bearer token from the Authorization header.
    returns '' if not present.
    """
    auth = request.headers.get("authorization")
    if auth and auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def api_key_id(api_key: Optional[str]) -> str | None:
    """
    Generates a consistent hashed identifier for the given API key.
    """
    if not api_key:
        return None
    return hashlib.md5((api_key + env.config.encryption_key).encode("utf-8")).hexdigest()


def fail_if_service_disabled():
    """
    Raises HTTPException if the service is disabled.
    """
    if not env.config.enabled:
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "message": "The service is disabled.",
                    "type": "service_unavailable",
                    "param": None,
                    "code": "service_disabled",
                }
            },
        )


async def check(request: Request) -> tuple[str, str, dict]:
    """
    API key and service availability check for endpoints.
    Args:
        request (Request): The incoming HTTP request object.
    Returns:
        tuple[str, str, dict]: A tuple containing the group name, the API key and user_info object.
    Raises:
        HTTPException: If the service is disabled or the API key is invalid.
    """
    api_key = read_api_key(request)
    result = (env.config.api_key_check)(api_key)
    if isinstance(result, tuple):
        group, user_info = result
    else:
        group: str | bool | None = result
        user_info = {}

    if not group:
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "message": "Incorrect API key provided: "
                    "your API key is invalid, expired, or revoked.",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "invalid_api_key",
                }
            },
        )
    return group, api_key, user_info


async def chat_completions(request: ChatCompletionRequest, raw_request: Request) -> Response:
    """
    Endpoint for chat completions that mimics OpenAI's API structure.
    """
    fail_if_service_disabled()
    group, api_key, user_info = await check(raw_request)
    llm_params = request.model_dump(exclude={"messages"}, exclude_none=True)
    connection, llm_params["model"] = resolve_connection_and_model(
        env.config, llm_params.get("model", "default_model")
    )
    ctx = RequestContext(
        request=request,
        http_request=raw_request,
        api_key_id=api_key_id(api_key),
        group=group if isinstance(group, str) else None,
        remote_addr=get_client_ip(raw_request),
        connection=connection,
        model=llm_params["model"],
        llm_params=llm_params,
        user_info=user_info,
    )
    logging.debug(
        "Resolved routing for [%s] --> connection: %s, model: %s",
        request.model,
        connection,
        llm_params["model"],
    )

    if not env.config.groups[group].allows_connecting_to(connection):
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "message": f"Your API key does not allow using the '{connection}' connection.",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "connection_not_allowed",
                }
            },
        )

    for handler in env.before:
        result = handler(ctx)
        if inspect.isawaitable(result):
            await result

    async_llm_func = env.connections[connection]

    logging.info("Querying LLM... params: %s", ctx.llm_params)
    print_llm_request(ctx)
    try:
        if request.stream:
            return StreamingResponse(
                await process_stream(async_llm_func, request, ctx),
                media_type="text/event-stream",
            )
        out = await async_llm_func(request.messages, **ctx.llm_params)
        ctx.response = out
        finish_printing_llm_response(ctx)
        logging.info("LLM response: %s", out)
    except Exception as e:
        ctx.error = e
        finish_printing_llm_response(ctx)
        await log_non_blocking(ctx)
        logging.exception(e)
        raise OpenAIHTTPException(
            message=error_message(e),
            status_code=upstream_status(e),
            error_type="upstream_error",
            code="upstream_error",
        ) from e
    await log_non_blocking(ctx)
    if hasattr(out, "choices") and len(out.choices) > 0 and isinstance(out.choices[0], Choice):
        return JSONResponse({"choices": [c.model_dump(mode="json") for c in out.choices]})
    message = {"role": "assistant", "content": str(out)}
    if tool_calls := getattr(out, "tool_calls", None):
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in tool_calls
        ]
    return JSONResponse(
        {
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": getattr(out, "finish_reason", None) or "stop",
                }
            ]
        }
    )


async def log(request_ctx: RequestContext):
    """
    Creates log records for current request using all configured log handlers.
    """
    if request_ctx.duration is None and request_ctx.created_at:
        request_ctx.duration = (datetime.now() - request_ctx.created_at).total_seconds()
    for handler in env.loggers:
        # check if it is async, then run both sync and async loggers in non-blocking way (sync too)
        if asyncio.iscoroutinefunction(handler):
            asyncio.create_task(handler(request_ctx))
        else:
            try:
                handler(request_ctx)
            except Exception as e:
                logging.error("Error in logger handler: %s", e)
                raise e


async def log_non_blocking(
    request_ctx: RequestContext,
) -> Optional[asyncio.Task]:
    """
    Non-blocking log function that schedules logging as an asynchronous task.
    """
    if env.loggers:
        task = asyncio.create_task(log(request_ctx))
        return task
