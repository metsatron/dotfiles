"""Offline regressions for the vision model reroute in the retry layer."""
import asyncio
import unittest

from nanobot.config.schema import ProviderConfig
from nanobot.providers.base import LLMProvider, LLMResponse


class StubProvider(LLMProvider):
    def __init__(self, vision_model, script):
        self.vision_model = vision_model
        self.script = script
        self.calls = []

    async def _call(self, **kw):
        self.calls.append(kw.get("model"))
        return self.script.pop(0)

    def is_transient_response(self, response):
        return False

    async def chat(self, *args, **kwargs):
        raise NotImplementedError

    def get_default_model(self):
        return "stub"


def err():
    return LLMResponse(content="upstream 400 invalid_request", finish_reason="error")


def ok(content):
    return LLMResponse(content=content, finish_reason="stop")


def img_messages():
    # Fresh list per test: the strip path mutates the original messages by
    # design, so a shared fixture would leak state between cases.
    return [{"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]}]


async def run(provider, messages, model=None):
    return await provider._run_with_retry(
        provider._call,
        dict(messages=messages, model=model),
        messages,
        retry_mode="standard",
        on_retry_wait=None,
        on_retry_exhausted=None,
        on_retry_status=None,
    )


class VisionRetryTests(unittest.TestCase):
    def run_async(self, coro):
        return asyncio.run(coro)

    def test_vision_reroute_answers_with_images_intact(self):
        msgs = img_messages()
        provider = StubProvider("vision-x", [err(), ok("seen by vision")])
        result = self.run_async(run(provider, msgs, model="text-only-m"))
        self.assertEqual(result.finish_reason, "stop")
        self.assertEqual(result.content, "seen by vision")
        self.assertEqual(provider.calls, ["text-only-m", "vision-x"])
        self.assertEqual(msgs[0]["content"][1]["type"], "image_url")

    def test_no_vision_model_keeps_legacy_strip_path(self):
        msgs = img_messages()
        provider = StubProvider(None, [err(), ok("stripped retry")])
        result = self.run_async(run(provider, msgs, model="text-only-m"))
        self.assertEqual(result.content, "stripped retry")
        self.assertEqual(provider.calls, ["text-only-m", "text-only-m"])
        self.assertNotEqual(msgs[0]["content"][1]["type"], "image_url")

    def test_failing_vision_model_falls_through_to_strip(self):
        msgs = img_messages()
        provider = StubProvider("vision-x", [err(), err(), ok("stripped retry")])
        result = self.run_async(run(provider, msgs, model="text-only-m"))
        self.assertEqual(result.content, "stripped retry")
        self.assertEqual(provider.calls, ["text-only-m", "vision-x", "text-only-m"])

    def test_already_vision_request_does_not_reroute(self):
        msgs = img_messages()
        provider = StubProvider("vision-x", [err(), ok("stripped retry")])
        result = self.run_async(run(provider, msgs, model="vision-x"))
        self.assertEqual(result.content, "stripped retry")
        self.assertEqual(provider.calls, ["vision-x", "vision-x"])

    def test_image_free_request_never_reroutes(self):
        provider = StubProvider("vision-x", [err()])
        result = self.run_async(
            run(provider, [{"role": "user", "content": "plain"}], model="text-only-m"))
        self.assertEqual(result.finish_reason, "error")
        self.assertEqual(provider.calls, ["text-only-m"])

    def test_schema_accepts_camel_case_vision_model(self):
        config = ProviderConfig.model_validate({"visionModel": "deepseek-v4.1-flash"})
        self.assertEqual(config.vision_model, "deepseek-v4.1-flash")
        self.assertIsNone(ProviderConfig.model_validate({}).vision_model)

    def test_factory_threads_vision_model_into_compat_provider(self):
        import inspect
        from nanobot.providers.factory import _make_provider_core
        source = inspect.getsource(_make_provider_core)
        self.assertIn("vision_model=p.vision_model if p else None", source)
        from nanobot.providers.openai_compat_provider import OpenAICompatProvider
        provider = OpenAICompatProvider(api_key="k", default_model="m", vision_model="vm")
        self.assertEqual(provider.vision_model, "vm")
        self.assertIsNone(
            OpenAICompatProvider(api_key="k", default_model="m").vision_model)


if __name__ == "__main__":
    unittest.main()
