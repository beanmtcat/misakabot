import json
import os
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from misakabot.config import Settings
from misakabot.llm import (
    GEMINI_API_BASE_URL,
    GeminiGroupReplyClient,
    GeminiModerationClient,
    KimiCodingGroupReplyClient,
    KimiCodingModerationClient,
)
from misakabot.main import build_group_reply_client, build_moderation_client
from misakabot.normalizer import normalize_message
from misakabot.signals import detect_suspicion


class GeminiConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(
            telegram_bot_token="123:token", admin_user_ids=frozenset(),
            llm_mode="gemini", gemini_api_key="test-key", gemini_model="test-gemini",
        )

    def test_environment_and_default_endpoint(self) -> None:
        with patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "123:token", "LLM_MODE": "gemini",
            "GEMINI_API_KEY": "test-key", "GEMINI_MODEL": "test-gemini",
        }, clear=True):
            settings = Settings.from_environment()
        self.assertEqual(settings.llm_mode, "gemini")
        self.assertEqual(settings.gemini_api_key, "test-key")
        self.assertEqual(settings.gemini_model, "test-gemini")
        self.assertEqual(settings.gemini_api_base_url, GEMINI_API_BASE_URL)

    def test_builders_select_gemini_without_kimi_credentials(self) -> None:
        moderation = build_moderation_client(self.settings)
        reply = build_group_reply_client(self.settings)
        self.assertIsInstance(moderation, GeminiModerationClient)
        self.assertIsInstance(reply, GeminiGroupReplyClient)
        self.assertEqual(moderation.base_url, GEMINI_API_BASE_URL)
        self.assertEqual(reply.model, "test-gemini")

    def test_custom_endpoint_reaches_both_clients(self) -> None:
        with patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "123:token", "LLM_MODE": "gemini",
            "GEMINI_API_KEY": "test-key", "GEMINI_MODEL": "test-gemini",
            "GEMINI_API_BASE_URL": "https://gateway.example/v1/",
        }, clear=True):
            settings = Settings.from_environment()
        self.assertEqual(build_moderation_client(settings).base_url, "https://gateway.example/v1")
        self.assertEqual(build_group_reply_client(settings).base_url, "https://gateway.example/v1")

    def test_missing_required_configuration_fails_startup(self) -> None:
        for field in ("gemini_api_key", "gemini_model", "gemini_api_base_url"):
            with self.subTest(field=field):
                settings = replace(self.settings, **{field: ""})
                with self.assertRaisesRegex(RuntimeError, "GEMINI_"):
                    build_moderation_client(settings)
                self.assertIsNone(build_group_reply_client(settings))

    def test_group_replies_can_be_disabled(self) -> None:
        self.assertIsNone(build_group_reply_client(replace(self.settings, bot_reply_enabled=False)))

    def test_kimi_builders_are_preserved(self) -> None:
        settings = replace(self.settings, llm_mode="kimi_coding", kimi_api_key="kimi-key", kimi_model="k3.1-pro")
        self.assertIsInstance(build_moderation_client(settings), KimiCodingModerationClient)
        self.assertIsInstance(build_group_reply_client(settings), KimiCodingGroupReplyClient)


class ReasoningEffortTests(unittest.IsolatedAsyncioTestCase):
    BASE_ENV = {"TELEGRAM_BOT_TOKEN": "123:token"}

    def test_environment_values_are_normalised_per_provider(self) -> None:
        with patch.dict(os.environ, {
            **self.BASE_ENV, "GEMINI_REASONING_EFFORT": " Low ", "KIMI_REASONING_EFFORT": "HIGH",
        }, clear=True):
            settings = Settings.from_environment()
        self.assertEqual(settings.gemini_reasoning_effort, "low")
        self.assertEqual(settings.kimi_reasoning_effort, "high")

    async def test_gemini_4_hydrogen_model_and_xhigh_effort(self) -> None:
        from misakabot.ai_models import build_chat_model_bundle

        with patch.dict(os.environ, {
            **self.BASE_ENV,
            "LLM_MODE": "gemini",
            "GEMINI_API_KEY": "test-key",
            "GEMINI_MODEL": "gemini-4-hydrogen",
            "GEMINI_REASONING_EFFORT": "xhigh",
            "CHAT_BACKEND": "pydantic_ai",
        }, clear=True):
            settings = Settings.from_environment()
        self.assertEqual(settings.gemini_model, "gemini-4-hydrogen")
        self.assertEqual(settings.gemini_reasoning_effort, "xhigh")
        bundle = build_chat_model_bundle(settings)
        try:
            self.assertEqual(bundle.provider_name, "gemini")
            self.assertEqual(bundle.model_name, "gemini-4-hydrogen")
            self.assertEqual(bundle.model_settings.get("thinking") if bundle.model_settings else None, "xhigh")
        finally:
            await bundle.aclose()

    async def test_gemini_helium_model_and_minimal_effort(self) -> None:
        from misakabot.ai_models import build_chat_model_bundle

        with patch.dict(os.environ, {
            **self.BASE_ENV,
            "LLM_MODE": "gemini",
            "GEMINI_API_KEY": "test-key",
            "GEMINI_MODEL": "gemini-helium",
            "GEMINI_REASONING_EFFORT": "minimal",
            "CHAT_BACKEND": "pydantic_ai",
        }, clear=True):
            settings = Settings.from_environment()
        self.assertEqual(settings.gemini_model, "gemini-helium")
        self.assertEqual(settings.gemini_reasoning_effort, "minimal")
        bundle = build_chat_model_bundle(settings)
        try:
            self.assertEqual(bundle.provider_name, "gemini")
            self.assertEqual(bundle.model_name, "gemini-helium")
            self.assertEqual(bundle.model_settings.get("thinking") if bundle.model_settings else None, "minimal")
        finally:
            await bundle.aclose()

    def test_unset_keeps_provider_default(self) -> None:
        with patch.dict(os.environ, self.BASE_ENV, clear=True):
            settings = Settings.from_environment()
        self.assertEqual((settings.gemini_reasoning_effort, settings.kimi_reasoning_effort), ("", ""))

    def test_values_from_the_other_provider_are_rejected_at_startup(self) -> None:
        for name, value in (("GEMINI_REASONING_EFFORT", "max"), ("KIMI_REASONING_EFFORT", "medium"),
                            ("KIMI_REASONING_EFFORT", "none"), ("GEMINI_REASONING_EFFORT", "off")):
            with self.subTest(name=name, value=value), patch.dict(
                os.environ, {**self.BASE_ENV, name: value}, clear=True
            ), self.assertRaisesRegex(ValueError, name):
                _ = Settings.from_environment()

    def test_builders_pass_only_the_matching_provider_setting(self) -> None:
        settings = Settings(
            telegram_bot_token="123:token", admin_user_ids=frozenset(),
            llm_mode="gemini", gemini_api_key="g-key", gemini_model="test-gemini",
            kimi_api_key="k-key", kimi_model="k3.1-pro",
            gemini_reasoning_effort="low", kimi_reasoning_effort="high",
        )
        self.assertEqual(build_moderation_client(settings).reasoning_effort, "low")
        self.assertEqual(build_group_reply_client(settings).reasoning_effort, "low")
        kimi = replace(settings, llm_mode="kimi_coding")
        self.assertEqual(build_moderation_client(kimi).reasoning_effort, "high")
        self.assertEqual(build_group_reply_client(kimi).reasoning_effort, "high")
        default = replace(settings, gemini_reasoning_effort="")
        self.assertIsNone(build_moderation_client(default).reasoning_effort)

    async def test_request_payload_includes_effort_only_when_configured(self) -> None:
        seen: list[dict[str, object]] = []
        verdict = json.dumps({"is_ad": False, "confidence": 0.1, "category": "other", "evidence": [], "reason": ""})

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": verdict}}]})

        transport = httpx.MockTransport(handler)
        message = normalize_message("你好")
        for effort in ("low", None):
            for client in (
                GeminiModerationClient("key", "gemini", transport=transport, reasoning_effort=effort),
                KimiCodingModerationClient("key", "k3.1-pro", transport=transport, reasoning_effort=effort),
            ):
                _ = await client.judge(message, detect_suspicion(message))
            for client in (
                GeminiGroupReplyClient("key", "gemini", transport=transport, reasoning_effort=effort),
                KimiCodingGroupReplyClient("key", "k3.1-pro", transport=transport, reasoning_effort=effort),
            ):
                _ = await client.reply("你好")
        self.assertEqual([payload.get("reasoning_effort") for payload in seen[:4]], ["low"] * 4)
        self.assertTrue(all("reasoning_effort" not in payload for payload in seen[4:]))
        self.assertEqual(len(seen), 8)


class GeminiApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_moderation_endpoint_schema_profile_and_result(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), f"{GEMINI_API_BASE_URL}/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer test-key")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "test-gemini")
            self.assertEqual(payload["temperature"], 1)
            self.assertEqual(payload["response_format"]["type"], "json_schema")
            schema = payload["response_format"]["json_schema"]["schema"]
            self.assertEqual(schema["properties"]["is_ad"]["type"], "boolean")
            self.assertEqual(
                schema["required"],
                ["is_ad", "confidence", "category", "evidence", "reason"],
            )
            content = json.loads(payload["messages"][-1]["content"])
            self.assertEqual(content["sender_display_name"], "拍照看简介")
            self.assertEqual(content["raw_text"], "你好")
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
                "is_ad": True, "confidence": 0.96, "category": "profile_promotion",
                "evidence": ["昵称推广"], "reason": "昵称引流",
            })}}]})

        client = GeminiModerationClient("test-key", "test-gemini", transport=httpx.MockTransport(handler))
        message = normalize_message("你好", sender_name="拍照看简介")
        verdict = await client.judge(message, detect_suspicion(message))
        self.assertTrue(verdict.is_ad)
        self.assertEqual(verdict.confidence, 0.96)
        self.assertEqual(verdict.evidence, ("昵称推广",))

    async def test_reply_preserves_context_memory_and_knowledge(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), "https://gateway.example/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer test-key")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "test-gemini")
            self.assertNotIn("response_format", payload)
            messages = payload["messages"]
            self.assertEqual(messages[1], {"role": "user", "content": "上一个问题"})
            self.assertEqual(messages[2], {"role": "assistant", "content": "上一个回答"})
            context = json.loads(messages[-1]["content"])
            self.assertEqual(context["user_message"], "大妈流量超了怎么办")
            self.assertEqual(context["bot_message_being_replied_to"], "前文")
            self.assertEqual(context["user_opt_in_memories"], ["偏好中文"])
            self.assertEqual(context["approved_knowledge"], ["DMIT 官方说明"])
            return httpx.Response(200, json={"choices": [{"message": {"content": "## 说明\n**请查控制台**"}}]})

        client = GeminiGroupReplyClient(
            "test-key", "test-gemini", base_url="https://gateway.example/v1/",
            transport=httpx.MockTransport(handler),
        )
        answer = await client.reply(
            "大妈流量超了怎么办", "前文",
            conversation=(("user", "上一个问题"), ("assistant", "上一个回答")),
            memories=("偏好中文",), knowledge=("DMIT 官方说明",),
        )
        self.assertEqual(answer, "说明\n请查控制台")

    async def test_rate_limit_retried_for_both_clients(self) -> None:
        for moderation in (True, False):
            with self.subTest(moderation=moderation):
                requests = []

                def handler(request: httpx.Request) -> httpx.Response:
                    requests.append(request)
                    if len(requests) == 1:
                        return httpx.Response(429, json={"error": {"message": "rate limited"}})
                    content = '{"is_ad":false,"confidence":0.9}' if moderation else "你好"
                    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

                transport = httpx.MockTransport(handler)
                with patch("misakabot.llm.asyncio.sleep", new_callable=AsyncMock):
                    if moderation:
                        client = GeminiModerationClient("test-key", "test-gemini", transport=transport)
                        message = normalize_message("普通消息")
                        self.assertFalse((await client.judge(message, detect_suspicion(message))).is_ad)
                    else:
                        client = GeminiGroupReplyClient("test-key", "test-gemini", transport=transport)
                        self.assertEqual(await client.reply("你好"), "你好")
                self.assertEqual(len(requests), 2)

    async def test_invalid_key_is_not_retried(self) -> None:
        handler = Mock(return_value=httpx.Response(401, json={"error": "invalid key"}))
        client = GeminiGroupReplyClient("test-key", "test-gemini", transport=httpx.MockTransport(handler))
        with self.assertRaises(httpx.HTTPStatusError):
            await client.reply("你好")
        self.assertEqual(handler.call_count, 1)

    async def test_location_error_logged_for_object_and_array_responses(self) -> None:
        error = {"error": {
            "code": 400, "status": "FAILED_PRECONDITION",
            "message": "User location is not supported for the API use.",
            "details": [{"private": "not-for-logs"}],
        }}
        for payload in (error, [error]):
            with self.subTest(payload=payload):
                handler = Mock(return_value=httpx.Response(400, json=payload))
                client = GeminiGroupReplyClient(
                    "test-key", "test-gemini", transport=httpx.MockTransport(handler),
                )
                with self.assertLogs("misakabot.llm", level="WARNING") as logs:
                    with self.assertRaises(httpx.HTTPStatusError):
                        await client.reply("private user message")
                output = " ".join(logs.output)
                self.assertIn("llm.request_failed status_code=400", output)
                self.assertIn("FAILED_PRECONDITION", output)
                self.assertIn("User location is not supported", output)
                self.assertNotIn("not-for-logs", output)
                self.assertNotIn("private user message", output)
                self.assertEqual(handler.call_count, 1)

    async def test_provider_error_log_redacts_key_and_escapes_newlines(self) -> None:
        key = "AIza-private-key-for-test"
        client = GeminiGroupReplyClient(
            key, "test-gemini",
            transport=httpx.MockTransport(lambda _: httpx.Response(400, json={
                "error": {"message": f"Bad credential {key}\nBearer another-token"},
            })),
        )
        with self.assertLogs("misakabot.llm", level="WARNING") as logs:
            with self.assertRaises(httpx.HTTPStatusError):
                await client.reply("你好")
        output = " ".join(logs.output)
        self.assertNotIn(key, output)
        self.assertNotIn("another-token", output)
        self.assertNotIn("\n", output)
        self.assertIn("[REDACTED]", output)

    async def test_non_json_error_keeps_original_http_exception(self) -> None:
        client = GeminiGroupReplyClient(
            "test-key", "test-gemini",
            transport=httpx.MockTransport(lambda _: httpx.Response(400, text="<html>private debug data</html>")),
        )
        with self.assertLogs("misakabot.llm", level="WARNING") as logs:
            with self.assertRaises(httpx.HTTPStatusError) as caught:
                await client.reply("你好")
        self.assertEqual(caught.exception.response.status_code, 400)
        self.assertIn("provider_error=unavailable", logs.output[0])
        self.assertNotIn("private debug data", " ".join(logs.output))

    async def test_provider_error_log_is_bounded(self) -> None:
        client = GeminiGroupReplyClient(
            "test-key", "test-gemini",
            transport=httpx.MockTransport(lambda _: httpx.Response(400, json={
                "error": {"message": "x" * 10000},
            })),
        )
        with self.assertLogs("misakabot.llm", level="WARNING") as logs:
            with self.assertRaises(httpx.HTTPStatusError):
                await client.reply("你好")
        self.assertLess(len(logs.output[0]), 1400)

    async def test_null_provider_error_message_still_logs_status_and_code(self) -> None:
        client = GeminiGroupReplyClient(
            "test-key", "test-gemini",
            transport=httpx.MockTransport(lambda _: httpx.Response(400, json={
                "error": {"code": 400, "status": "INVALID_ARGUMENT", "message": None},
            })),
        )
        with self.assertLogs("misakabot.llm", level="WARNING") as logs:
            with self.assertRaises(httpx.HTTPStatusError):
                await client.reply("你好")
        self.assertIn("INVALID_ARGUMENT", logs.output[0])
        self.assertNotIn("provider_error=unavailable", logs.output[0])

    async def test_blocked_and_malformed_results_are_rejected(self) -> None:
        for response in ({"choices": []}, {"choices": [{"message": {"content": None}, "finish_reason": "content_filter"}]}, {"choices": [{"message": {"content": "不是 JSON"}}]}):
            with self.subTest(response=response):
                client = GeminiModerationClient("test-key", "test-gemini", transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response)))
                message = normalize_message("普通消息")
                with self.assertRaises(ValueError):
                    await client.judge(message, detect_suspicion(message))

    async def test_reply_rejects_empty_content(self) -> None:
        client = GeminiGroupReplyClient("test-key", "test-gemini", transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"choices": [{"message": {"content": " "}}]})))
        with self.assertRaisesRegex(ValueError, "empty"):
            await client.reply("你好")
