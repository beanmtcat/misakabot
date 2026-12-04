from __future__ import annotations

import html
import random
import re
import tempfile
import unittest
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pydantic_ai.models
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from misakabot.ai_models import ModelBundle
from misakabot.context_builder import ContextBuilder
from misakabot.domain import ReplyRequest
from misakabot.group_reply import GroupReplyService
from misakabot.pydantic_chat import DaySummaryReport, PydanticGroupReplyClient, ReplyResult
from misakabot.repository import AuditRepository
from misakabot.telegram_format import (
    can_send_telegram_html,
    markdown_to_telegram_html,
    telegram_html_visible_length,
)

pydantic_ai.models.ALLOW_MODEL_REQUESTS = False

_ALLOWED_TAGS = frozenset({"b", "code", "pre", "a", "blockquote"})
_TAG_STRIP_RE = re.compile(r"</?(?:b|code|pre|a|blockquote)(?:\s+[^>]*)?>")


class _StrictTelegramHTMLValidator(HTMLParser):
    """Validate Telegram HTML tag allowlist, balanced nesting, and escaped text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.visible_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _ALLOWED_TAGS:
            self.errors.append(f"disallowed start tag: {tag}")
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag not in _ALLOWED_TAGS:
            self.errors.append(f"disallowed end tag: {tag}")
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"mismatched end tag </{tag}> with stack {self.stack}")
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        if "<" in data:
            self.errors.append(f"unescaped '<' in data: {data!r}")
        self.visible_parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self.visible_parts.append(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self.visible_parts.append(html.unescape(f"&#{name};"))


def _validate_telegram_html(rendered: str) -> tuple[list[str], str]:
    parser = _StrictTelegramHTMLValidator()
    parser.feed(rendered)
    parser.close()
    errors = list(parser.errors)
    if parser.stack:
        errors.append(f"unclosed tags: {parser.stack}")
    outside_tags = _TAG_STRIP_RE.sub("", rendered)
    if "<" in outside_tags:
        errors.append(f"raw '<' remained outside allowed tags: {outside_tags!r}")
    return errors, "".join(parser.visible_parts)


class TelegramFormatTests(unittest.IsolatedAsyncioTestCase):
    def test_markdown_to_telegram_html_formats_structure_and_escapes_html(self) -> None:
        raw = (
            "## 排查步骤\n"
            "- 先检查 **Nginx 配置**，确保 `a < b && c > d` 正常。\n"
            "- 参考 [Debian 官方页面](https://www.debian.org/releases/) 或 [危险链接](javascript:alert(1))。\n\n"
            "> 提示：修改前先备份 `<conf>` 文件。\n\n"
            "```bash\n"
            "# 重载配置\n"
            "nginx -t && nginx -s reload\n"
            "```\n"
            "---\n"
            "变量名 foo_bar_baz 不应被误改。"
        )
        rendered = markdown_to_telegram_html(raw)
        self.assertIn("<b>排查步骤</b>", rendered)
        self.assertIn("• 先检查 <b>Nginx 配置</b>，确保 <code>a &lt; b &amp;&amp; c &gt; d</code> 正常。", rendered)
        self.assertIn(
            'Debian 官方页面（<a href="https://www.debian.org/releases/">https://www.debian.org/releases/</a>）',
            rendered,
        )
        self.assertNotIn("javascript:", rendered)
        self.assertIn("危险链接", rendered)
        self.assertIn("<blockquote>提示：修改前先备份 <code>&lt;conf&gt;</code> 文件。</blockquote>", rendered)
        self.assertIn(
            '<pre><code class="language-bash"># 重载配置\nnginx -t &amp;&amp; nginx -s reload</code></pre>',
            rendered,
        )
        self.assertNotIn("---", rendered)
        self.assertIn("foo_bar_baz", rendered)
        errors, _ = _validate_telegram_html(rendered)
        self.assertEqual(errors, [])

    def test_l1_markdown_links_expose_full_url_deduplicate_and_escape_special_chars(self) -> None:
        # 1. Label differs from URL -> full URL MUST appear in visible text as clickable link
        phish = markdown_to_telegram_html("看这里：[官方下载](https://evil.example/x)")
        self.assertEqual(
            phish,
            '看这里：官方下载（<a href="https://evil.example/x">https://evil.example/x</a>）',
        )
        errors, visible_phish = _validate_telegram_html(phish)
        self.assertEqual(errors, [])
        self.assertIn("https://evil.example/x", visible_phish)

        # 2. Label equals URL -> URL shown only once (no duplicate)
        same = markdown_to_telegram_html("[https://a.com/b](https://a.com/b)")
        self.assertEqual(same, '<a href="https://a.com/b">https://a.com/b</a>')
        self.assertEqual(same.count("https://a.com/b"), 2)  # once in href, once in visible text
        errors_same, visible_same = _validate_telegram_html(same)
        self.assertEqual(errors_same, [])
        self.assertEqual(visible_same, "https://a.com/b")

        # Spoofed URL label pointing to a DIFFERENT URL still shows the real target URL!
        spoof_url = markdown_to_telegram_html("[https://good.example](https://evil.example)")
        self.assertEqual(
            spoof_url,
            'https://good.example（<a href="https://evil.example">https://evil.example</a>）',
        )

        # 3. Non-http(s) links never generate <a> and never show pseudo-URLs
        for raw, expected_label, forbidden in (
            ("[点我](javascript:alert(1))", "点我", "javascript:"),
            ("[**点我** & <x>](javascript:alert(1))", "<b>点我</b> &amp; &lt;x&gt;", "javascript:"),
            ("[x](data:text/html,<script>1</script>)", "x", "data:text/html"),
            ("[频道](tg://resolve?domain=foo)", "频道", "tg://"),
        ):
            with self.subTest(raw=raw):
                out = markdown_to_telegram_html(raw)
                self.assertEqual(out, expected_label)
                self.assertNotIn("<a", out)
                self.assertNotIn(forbidden, out)
                errs, _ = _validate_telegram_html(out)
                self.assertEqual(errs, [])

        # 4. URLs containing &, ", <, > are escaped in BOTH href and visible text and stay valid HTML
        special = markdown_to_telegram_html('[查询](https://example.com/s?a=1&b="2"&c=<3>)')
        escaped_url = "https://example.com/s?a=1&amp;b=&quot;2&quot;&amp;c=&lt;3&gt;"
        self.assertEqual(
            special,
            f'查询（<a href="{escaped_url}">{escaped_url}</a>）',
        )
        errs_special, visible_special = _validate_telegram_html(special)
        self.assertEqual(errs_special, [])
        self.assertEqual(visible_special, '查询（https://example.com/s?a=1&b="2"&c=<3>）')

    def test_l1_fuzz_extreme_markdown_always_produces_valid_balanced_telegram_html(self) -> None:
        rng = random.Random(20261205)
        fragments = [
            "**",
            "__",
            "`",
            "```",
            "```python\n",
            "\n```",
            "# ",
            "### ",
            "- ",
            "* ",
            "> ",
            "---",
            "<script>alert(1)</script>",
            "<a>",
            "</b>",
            "<",
            ">",
            "&",
            '"',
            "[官方](https://example.com/a?x=1&y=\"2\"&z=<3>)",
            "[https://a.com/b](https://a.com/b)",
            "[坏链接](javascript:alert(1))",
            "[坏数据](data:text/html,<b>hi</b>)",
            "[空链接]()",
            "普通中文文本",
            "foo_bar_baz",
            "\n",
            "\n\n",
        ]
        for idx in range(2000):
            sample = "".join(rng.choices(fragments, k=rng.randint(1, 14)))
            rendered = markdown_to_telegram_html(sample)
            if not rendered:
                continue
            errors, _ = _validate_telegram_html(rendered)
            self.assertEqual(errors, [], msg=f"case #{idx} failed for input {sample!r} -> {rendered!r}")

    def test_reply_result_schema_excludes_private_telegram_html(self) -> None:
        schema = ReplyResult.model_json_schema()
        props = schema.get("properties", {})
        self.assertIsInstance(props, dict)
        self.assertNotIn("_telegram_html", props)
        self.assertNotIn("telegram_html", props)

    async def test_pydantic_chat_generates_html_while_keeping_plain_answer_and_url_whitelist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = AuditRepository(Path(tmp) / "fmt.sqlite3")
            repo.initialize()
            called = 0

            async def search_runner(query: str) -> tuple[str, list[tuple[str, str]]]:
                return "官方信息。", [("Debian", "https://www.debian.org/releases/")]

            def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                nonlocal called
                called += 1
                if called == 1:
                    return ModelResponse(parts=[ToolCallPart("web_search", {"query": "debian"}, tool_call_id="s1")])
                return ModelResponse(parts=[
                    ToolCallPart("deliver_reply", {
                        "answer": (
                            "## 结论\n\n"
                            "- 官方页面：[Debian Releases](https://www.debian.org/releases/)\n"
                            "- 伪造来源：[假链接](https://fabricated.invalid/bad)\n"
                            "- 命令：`cat /etc/debian_version`"
                        ),
                        "source_message_ids": [],
                        "needs_clarification": False,
                        "cited_doc_urls": ["https://www.debian.org/releases/", "https://fabricated.invalid/bad"],
                    }, tool_call_id="final")
                ])

            client = PydanticGroupReplyClient(
                ModelBundle(model=FunctionModel(model), model_settings=None, output_mode="tool", provider_name="gemini", model_name="test"),
                repo,
                ContextBuilder(repo),
                web_search_enabled=True,
                web_search_runner=search_runner,
            )
            result = await client.reply_structured(
                ReplyRequest(
                    chat_id=-100,
                    user_id=42,
                    message_id=1,
                    user_message="查 Debian 版本",
                    now=datetime(2026, 12, 5, 1, 0, tzinfo=timezone.utc),
                )
            )
            # Plain-text answer remains clean (no raw markdown, no fabricated URL)
            self.assertNotIn("##", result.answer)
            self.assertNotIn("**", result.answer)
            self.assertNotIn("fabricated.invalid", result.answer)
            self.assertEqual(result.cited_doc_urls, ["https://www.debian.org/releases/"])
            # Formatted Telegram HTML preserves structure & visible verified URL, excludes fabricated URL
            assert result.telegram_html is not None
            self.assertIn("<b>结论</b>", result.telegram_html)
            self.assertIn(
                'Debian Releases（<a href="https://www.debian.org/releases/">https://www.debian.org/releases/</a>）',
                result.telegram_html,
            )
            self.assertIn("<code>cat /etc/debian_version</code>", result.telegram_html)
            self.assertNotIn("fabricated.invalid", result.telegram_html)

    async def test_group_reply_sends_html_and_falls_back_to_plain_text_on_bad_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = AuditRepository(Path(tmp) / "reply.sqlite3")
            repo.initialize()

            def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                return ModelResponse(parts=[
                    ToolCallPart("deliver_reply", {
                        "answer": "**步骤**\n- 运行 `docker ps`",
                        "source_message_ids": [],
                        "needs_clarification": False,
                        "cited_doc_urls": [],
                    })
                ])

            client = PydanticGroupReplyClient(
                ModelBundle(model=FunctionModel(model), model_settings=None, output_mode="tool", provider_name="test", model_name="test"),
                repo,
                ContextBuilder(repo),
            )
            bot = Mock()
            bot.send_chat_action = AsyncMock()
            service = GroupReplyService(
                bot=bot,
                repository=repo,
                client=client,
                bot_user_id=999,
                bot_username="misaka_bot",
                knowledge_group_ids=frozenset(),
            )

            # 1. Normal HTML send + plain text recorded in DB history
            msg1 = Mock()
            msg1.chat.id = -100
            msg1.message_id = 10
            msg1.text = "猫猫，怎么看容器"
            msg1.caption = None
            msg1.reply_to_message = None
            msg1.from_user = Mock(id=42, full_name="Alice", username="alice")
            sent1 = Mock(message_id=11)
            msg1.reply = AsyncMock(return_value=sent1)

            await service.handle(msg1)
            msg1.reply.assert_awaited_once()
            args1, kwargs1 = msg1.reply.call_args
            self.assertEqual(kwargs1.get("parse_mode"), ParseMode.HTML)
            self.assertIn("<b>步骤</b>", args1[0])
            self.assertIn("<code>docker ps</code>", args1[0])
            # DB history stores plain text without HTML tags
            hist = repo.assistant_context(-100, 42)
            self.assertTrue(hist)
            self.assertNotIn("<b>", hist[-1][1])
            self.assertIn("docker ps", hist[-1][1])

            # 2. Automatic fallback to plain text if Telegram rejects HTML markup
            msg2 = Mock()
            msg2.chat.id = -100
            msg2.message_id = 12
            msg2.text = "猫猫，怎么看容器"
            msg2.caption = None
            msg2.reply_to_message = None
            msg2.from_user = Mock(id=42, full_name="Alice", username="alice")
            sent2 = Mock(message_id=13)
            bad_req = TelegramBadRequest(
                method=SendMessage(chat_id=-100, text="x"),
                message="Bad Request: can't parse entities",
            )
            msg2.reply = AsyncMock(side_effect=[bad_req, sent2])

            await service.handle(msg2)
            self.assertEqual(msg2.reply.await_count, 2)
            second_args, second_kwargs = msg2.reply.call_args_list[1]
            self.assertNotIn("parse_mode", second_kwargs)
            self.assertNotIn("<b>", second_args[0])
            self.assertIn("docker ps", second_args[0])

    async def test_l2_visible_length_check_allows_heavy_tags_and_falls_back_over_4096_visible(self) -> None:
        # Raw HTML > 4096 chars due to dense <b>/<code> tags, but visible text < 4096 chars -> send HTML!
        heavy_html = " ".join("<b>x</b><code>y&lt;z</code>" for _ in range(200))
        self.assertGreater(len(heavy_html), 4096)
        self.assertLess(telegram_html_visible_length(heavy_html), 4096)
        self.assertTrue(can_send_telegram_html(heavy_html))

        # Visible text > 4096 chars -> must fall back to plain text
        too_long_html = "<b>" + ("a" * 4097) + "</b>"
        self.assertEqual(telegram_html_visible_length(too_long_html), 4097)
        self.assertFalse(can_send_telegram_html(too_long_html))

        with tempfile.TemporaryDirectory() as tmp:
            repo = AuditRepository(Path(tmp) / "len.sqlite3")
            repo.initialize()
            dummy_model = FunctionModel(
                lambda messages, info: ModelResponse(parts=[
                    ToolCallPart("deliver_reply", {
                        "answer": "ok",
                        "source_message_ids": [],
                        "needs_clarification": False,
                        "cited_doc_urls": [],
                    })
                ])
            )
            client = PydanticGroupReplyClient(
                ModelBundle(model=dummy_model, model_settings=None, output_mode="tool", provider_name="test", model_name="test"),
                repo,
                ContextBuilder(repo),
            )
            bot = Mock()
            bot.send_chat_action = AsyncMock()
            service = GroupReplyService(
                bot=bot,
                repository=repo,
                client=client,
                bot_user_id=999,
                bot_username="misaka_bot",
                knowledge_group_ids=frozenset(),
            )

            # Patch reply_structured to return heavy-markup HTML (>4096 raw, <4096 visible)
            res_heavy = ReplyResult(answer="plain heavy")
            res_heavy.telegram_html = heavy_html
            client.reply_structured = AsyncMock(return_value=res_heavy)  # type: ignore[method-assign]
            msg_heavy = Mock()
            msg_heavy.chat.id = -100
            msg_heavy.message_id = 20
            msg_heavy.text = "猫猫，测试长格式"
            msg_heavy.caption = None
            msg_heavy.reply_to_message = None
            msg_heavy.from_user = Mock(id=42, full_name="Alice", username="alice")
            msg_heavy.reply = AsyncMock(return_value=Mock(message_id=21))
            await service.handle(msg_heavy)
            _, kw_heavy = msg_heavy.reply.call_args
            self.assertEqual(kw_heavy.get("parse_mode"), ParseMode.HTML)

            # Patch reply_structured to return >4096 visible chars -> falls back to plain text
            res_long = ReplyResult(answer="plain fallback")
            res_long.telegram_html = too_long_html
            client.reply_structured = AsyncMock(return_value=res_long)  # type: ignore[method-assign]
            msg_long = Mock()
            msg_long.chat.id = -100
            msg_long.message_id = 22
            msg_long.text = "猫猫，测试超长"
            msg_long.caption = None
            msg_long.reply_to_message = None
            msg_long.from_user = Mock(id=42, full_name="Alice", username="alice")
            msg_long.reply = AsyncMock(return_value=Mock(message_id=23))
            await service.handle(msg_long)
            args_long, kw_long = msg_long.reply.call_args
            self.assertNotIn("parse_mode", kw_long)
            self.assertEqual(args_long[0], "plain fallback")

            # Verify /summary uses the exact same visible-length rule (both HTML and plain fallback)
            report_heavy = DaySummaryReport(
                summary="plain summary", coverage_start="00:00", coverage_end="12:00",
                message_count=5, truncated=False,
            )
            report_heavy.telegram_html = heavy_html
            client.summarize_day_discussions = AsyncMock(return_value=report_heavy)  # type: ignore[method-assign]
            msg_sum = Mock()
            msg_sum.chat.id = -100
            msg_sum.reply = AsyncMock(return_value=Mock(message_id=24))
            await service.handle_day_summary_command(msg_sum, "today")
            _, kw_sum = msg_sum.reply.call_args
            self.assertEqual(kw_sum.get("parse_mode"), ParseMode.HTML)

            report_long = DaySummaryReport(
                summary="plain long summary", coverage_start="00:00", coverage_end="12:00",
                message_count=5, truncated=False,
            )
            report_long.telegram_html = too_long_html
            client.summarize_day_discussions = AsyncMock(return_value=report_long)  # type: ignore[method-assign]
            msg_sum_long = Mock()
            msg_sum_long.chat.id = -100
            msg_sum_long.reply = AsyncMock(return_value=Mock(message_id=25))
            await service.handle_day_summary_command(msg_sum_long, "today")
            args_sum_long, kw_sum_long = msg_sum_long.reply.call_args
            self.assertNotIn("parse_mode", kw_sum_long)
            self.assertEqual(args_sum_long[0], "plain long summary")
