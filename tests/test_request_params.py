from lm_proxy.base_types import ChatCompletionRequest


def test_seed_is_kept_for_the_upstream_call():
    request = ChatCompletionRequest(model="m", messages=[], seed=42)

    assert request.model_dump(exclude={"messages"}, exclude_none=True)["seed"] == 42
