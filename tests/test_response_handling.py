import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import microcore as mc
import pytest
from starlette.requests import Request

from lm_proxy.base_types import ChatCompletionRequest
from lm_proxy.bootstrap import bootstrap
from lm_proxy.config import Config
from lm_proxy.core import chat_completions
from lm_proxy.errors import OpenAIHTTPException


class HtmlUpstreamHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        self.rfile.read(length)
        body = b"<html><body>Upstream error page</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


@pytest.fixture
def html_upstream_base():
    server = HTTPServer(("127.0.0.1", 0), HtmlUpstreamHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()
    thread.join()


async def call_completions(connection, *, debug=False):
    bootstrap(
        Config(
            connections={"upstream": connection},
            routing={"*": "upstream.*"},
            api_key_check=lambda api_key: "default",
        ),
        debug=debug,
    )
    request = ChatCompletionRequest(
        model="any", messages=[{"role": "user", "content": "Hi"}]
    )
    return await chat_completions(
        request, Request(scope={"type": "http", "headers": []})
    )


async def test_provider_agnostic_tool_call_response():
    async def connection(*_args, **_kwargs):
        return mc.LLMResponse(
            "",
            tool_calls=[
                mc.ToolCall(
                    name="get_weather", arguments='{"city": "Paris"}', id="call_1"
                )
            ],
            finish_reason="tool_calls",
        )

    response = await call_completions(connection)
    choice = json.loads(response.body)["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"] == [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'},
        }
    ]


async def test_plain_string_response():
    async def connection(*_args, **_kwargs):
        return "Hello"

    response = await call_completions(connection)
    choice = json.loads(response.body)["choices"][0]
    assert choice["message"] == {"role": "assistant", "content": "Hello"}
    assert choice["finish_reason"] == "stop"


async def test_non_json_upstream_response_returns_502(html_upstream_base):
    with pytest.raises(OpenAIHTTPException) as exc_info:
        await call_completions(
            {
                "api_type": "openai",
                "api_base": html_upstream_base,
                "api_key": "test",
                "init_params": {"max_retries": 0},
            },
            debug=True,
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.error_type == "upstream_error"
    assert "'str' object has no attribute 'choices'" in exc_info.value.message
