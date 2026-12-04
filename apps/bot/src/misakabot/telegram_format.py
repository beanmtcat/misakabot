"""Safe Markdown-to-Telegram-HTML formatting for readable group chat replies."""

from __future__ import annotations

import html
import re
from urllib.parse import urlparse

_FENCED_CODE_RE = re.compile(r"```([A-Za-z0-9_+-]{0,20})[ \t]*\r?\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\r\n]+)`")
_MARKDOWN_LINK_RE = re.compile(
    r"\[([^\]]+)\]\((?=[^)\s])([^()\s]*(?:\([^()\s]*\)[^()\s]*)*)\)"
)
_EMPTY_LINK_RE = re.compile(r"\[([^\]]+)\]\(\s*\)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*$")
_BULLET_RE = re.compile(r"^\s*[-*•]\s+(.+)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_HR_RE = re.compile(r"^\s*(?:---+|===+|\*\*\*+)\s*$")
_BOLD_STAR_RE = re.compile(r"\*\*([^\n*](?:[^\n]*?[^\n*])?)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__([^\n_](?:[^\n]*?[^\n_])?)__(?!\w)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

TELEGRAM_MAX_MESSAGE_LENGTH = 4096


def _is_safe_http_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _apply_inline_bold(escaped_text: str) -> str:
    text = _BOLD_STAR_RE.sub(r"<b>\1</b>", escaped_text)
    return _BOLD_UNDER_RE.sub(r"<b>\1</b>", text)


def telegram_html_visible_length(rendered_html: str) -> int:
    """Return visible character length after stripping HTML tags and unescaping entities."""
    plain = html.unescape(_HTML_TAG_RE.sub("", rendered_html))
    return len(plain)


def can_send_telegram_html(
    rendered_html: str | None,
    *,
    max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH,
) -> bool:
    """Check whether rendered Telegram HTML fits within Telegram's visible-text limit."""
    if not rendered_html:
        return False
    return 0 < telegram_html_visible_length(rendered_html) <= max_length


def markdown_to_telegram_html(text: str) -> str:
    """Convert common LLM Markdown into safe Telegram ParseMode.HTML.

    Guarantees that all raw `<`, `>`, and `&` characters outside generated tags
    are escaped so arbitrary model output will not break Telegram HTML parsing.
    """
    cleaned = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return ""

    code_blocks: list[str] = []

    def _stash_code_block(match: re.Match[str]) -> str:
        lang = match.group(1).strip()
        body = html.escape(match.group(2).rstrip("\n"), quote=False)
        token = f"\x00CB{len(code_blocks)}\x00"
        if lang:
            code_blocks.append(f'<pre><code class="language-{lang}">{body}</code></pre>')
        else:
            code_blocks.append(f"<pre><code>{body}</code></pre>")
        return f"\n\n{token}\n\n"

    working = _FENCED_CODE_RE.sub(_stash_code_block, cleaned)

    inline_codes: list[str] = []

    def _stash_inline_code(match: re.Match[str]) -> str:
        body = html.escape(match.group(1), quote=False)
        token = f"\x00IC{len(inline_codes)}\x00"
        inline_codes.append(f"<code>{body}</code>")
        return token

    working = _INLINE_CODE_RE.sub(_stash_inline_code, working)
    working = _EMPTY_LINK_RE.sub(r"\1", working)

    links: list[str] = []

    def _stash_link(match: re.Match[str]) -> str:
        raw_label = match.group(1).strip()
        label = _apply_inline_bold(html.escape(raw_label, quote=False))
        url = match.group(2).strip()
        token = f"\x00LN{len(links)}\x00"
        if not _is_safe_http_url(url):
            links.append(label)
            return token
        escaped_url = html.escape(url, quote=True)
        plain_label = _BOLD_STAR_RE.sub(r"\1", _BOLD_UNDER_RE.sub(r"\1", raw_label)).strip()
        if not plain_label or plain_label == url or plain_label.rstrip("/") == url.rstrip("/"):
            links.append(f'<a href="{escaped_url}">{escaped_url}</a>')
        else:
            links.append(f'{label}（<a href="{escaped_url}">{escaped_url}</a>）')
        return token

    working = _MARKDOWN_LINK_RE.sub(_stash_link, working)

    out_lines: list[str] = []
    quote_buffer: list[str] = []

    def _flush_quote() -> None:
        if not quote_buffer:
            return
        out_lines.append("<blockquote>" + "\n".join(quote_buffer) + "</blockquote>")
        quote_buffer.clear()

    for raw_line in working.split("\n"):
        if _HR_RE.match(raw_line):
            _flush_quote()
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            continue

        quote_match = _QUOTE_RE.match(raw_line)
        if quote_match is not None:
            escaped_q = _apply_inline_bold(html.escape(quote_match.group(1).strip(), quote=False))
            quote_buffer.append(escaped_q)
            continue
        _flush_quote()

        heading_match = _HEADING_RE.match(raw_line)
        if heading_match is not None:
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            heading_text = _apply_inline_bold(html.escape(heading_match.group(1).strip(), quote=False))
            # Avoid nested <b><b>...</b></b> if the heading itself was wrapped in **...**
            if heading_text.startswith("<b>") and heading_text.endswith("</b>") and heading_text.count("<b>") == 1:
                out_lines.append(heading_text)
            else:
                out_lines.append(f"<b>{heading_text}</b>")
            continue

        bullet_match = _BULLET_RE.match(raw_line)
        if bullet_match is not None:
            bullet_body = _apply_inline_bold(html.escape(bullet_match.group(1).strip(), quote=False))
            out_lines.append(f"• {bullet_body}")
            continue

        escaped_line = _apply_inline_bold(html.escape(raw_line, quote=False))
        out_lines.append(escaped_line)

    _flush_quote()

    rendered = "\n".join(out_lines)
    for idx, snippet in enumerate(links):
        rendered = rendered.replace(f"\x00LN{idx}\x00", snippet)
    for idx, snippet in enumerate(inline_codes):
        rendered = rendered.replace(f"\x00IC{idx}\x00", snippet)
    for idx, snippet in enumerate(code_blocks):
        rendered = rendered.replace(f"\x00CB{idx}\x00", snippet)

    rendered = re.sub(r"\n{3,}", "\n\n", rendered)
    return rendered.strip()
