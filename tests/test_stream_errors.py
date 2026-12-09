import json

from lm_proxy.base_types import ChatCompletionRequest, RequestContext
from lm_proxy.bootstrap import bootstrap
from lm_proxy.config import Config
from lm_proxy.core import process_stream


async def llm_failing(_prompt, callback=None, **_kwargs):
    await callback("Hel")
    raise RuntimeError("upstream failed")


async def test_stream_error_chunk_hides_exception_message():
    bootstrap(Config(connections={}), debug=False)
    request = ChatCompletionRequest(
        model="gpt-3.5-turbo", messages=[{"role": "user", "content": "Hi"}], stream=True
    )
    ctx = RequestContext(request=request)
    chunks = [c async for c in await process_stream(llm_failing, request, ctx)]
    errors = [json.loads(c.removeprefix("data: "))["error"] for c in chunks if '"error": {' in c]
    message = "Error processing upstream provider response"
    assert errors == [{"message": message, "type": "RuntimeError"}]
