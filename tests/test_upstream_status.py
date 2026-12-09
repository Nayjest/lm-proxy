import httpx
import openai
import pytest
import requests
from starlette.requests import Request

from lm_proxy.base_types import ChatCompletionRequest
from lm_proxy.bootstrap import bootstrap
from lm_proxy.config import Config
from lm_proxy.core import chat_completions
from lm_proxy.errors import OpenAIHTTPException, upstream_message
from tests.conftest import ServerFixture


class ProviderError(Exception):
    def __init__(self, **attrs):
        self.__dict__.update(attrs)


def openai_error(status: int, body=None) -> openai.APIStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", "http://upstream"))
    return openai.APIStatusError("refused", response=response, body=body)


@pytest.mark.parametrize(
    "error, status",
    [
        (openai_error(429), 429),
        (openai_error(402), 402),
        (ProviderError(code=400), 400),  # Google
        (ProviderError(response=httpx.Response(503)), 503),  # httpx, requests
        (ProviderError(status_code=200, code="rate_limit_exceeded"), 502),
        (openai.APIConnectionError(request=httpx.Request("POST", "http://upstream")), 502),
        (RuntimeError("no status"), 502),
    ],
)
async def test_upstream_status_is_passed_through(error, status):
    async def failing_connection(*_args, **_kwargs):
        raise error

    bootstrap(
        Config(
            connections={"upstream": failing_connection},
            routing={"*": "upstream.*"},
            api_key_check=lambda api_key: "default",
        ),
        debug=False,
    )
    with pytest.raises(OpenAIHTTPException) as exc_info:
        await chat_completions(
            ChatCompletionRequest(model="any", messages=[{"role": "user", "content": "Hi"}]),
            Request(scope={"type": "http", "headers": []}),
        )
    assert exc_info.value.status_code == status


def test_provider_rejection_keeps_its_status(server_config_fn: ServerFixture):
    """The provider refuses a request without messages."""
    cfg = server_config_fn
    response = requests.post(
        f"http://127.0.0.1:{cfg.port}/v1/chat/completions",
        json={"model": cfg.model, "messages": []},
        headers={"Authorization": f"Bearer {cfg.api_key}"},
        timeout=120,
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "upstream_error"
    message = response.json()["error"]["message"]
    assert message.startswith("Error processing upstream provider response: ")
    assert "messages" in message


@pytest.mark.parametrize(
    "error, message",
    [
        (openai_error(400, {"message": "no messages"}), "no messages"),
        (ProviderError(status_code=422, body={"error": {"message": "bad"}}), "bad"),  # Anthropic
        (ProviderError(code=404, message="no such model"), "no such model"),  # Google
        (openai_error(400, {"detail": "unknown shape"}), "refused"),
        (ProviderError(status_code=400), None),
        (openai_error(401, {"message": "wrong key"}), None),
        (openai_error(429, {"message": "out of quota"}), None),
        (RuntimeError("internals"), None),
    ],
)
def test_only_request_errors_show_the_provider_message(error, message):
    assert upstream_message(error) == message


async def test_stream_error_chunk_shows_the_provider_message():
    async def failing_connection(_prompt, callback=None, **_kwargs):
        await callback("Hel")
        raise openai_error(400, {"message": "no such tool"})

    bootstrap(
        Config(
            connections={"upstream": failing_connection},
            routing={"*": "upstream.*"},
            api_key_check=lambda api_key: "default",
        ),
        debug=False,
    )
    response = await chat_completions(
        ChatCompletionRequest(
            model="any", messages=[{"role": "user", "content": "Hi"}], stream=True
        ),
        Request(scope={"type": "http", "headers": []}),
    )
    stream = "".join([chunk async for chunk in response.body_iterator])
    message = "Error processing upstream provider response: no such tool"
    assert f'"error": {{"message": "{message}", "type": "APIStatusError"}}' in stream
