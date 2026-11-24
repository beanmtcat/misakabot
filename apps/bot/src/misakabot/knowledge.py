"""Reviewed local retrieval for vendor documentation."""

from __future__ import annotations

import re
from functools import lru_cache
from importlib.resources import files
from typing import TypedDict

from .json_data import json_object


DMIT_GETTING_STARTED_URL = "https://docs.dmit.io/zh/guide/getting-started"
_DMIT_DATA_FILE = "data/dmit_docs_zh.json"
_ALIAS_NOTE = "在本群语境中，“大妈”是 DMIT 的常用简称。"


class DmitDocument(TypedDict):
    title: str
    url: str
    content: str


class DmitKnowledgeHit(TypedDict):
    title: str
    url: str
    snippet: str
    score: int


def extract_snippet_around_terms(text: str, terms: set[str], max_chars: int = 1200) -> str:
    """Return a bounded window centered around the best keyword hit instead of only the prefix."""
    if len(text) <= max_chars:
        return text
    lower = text.casefold()
    hit_pos = -1
    for term in sorted(terms, key=len, reverse=True):
        pos = lower.find(term)
        if pos >= 0:
            hit_pos = pos
            break
    if hit_pos < 0:
        return text[:max_chars]
    half = max_chars // 2
    start = max(0, hit_pos - half)
    end = min(len(text), start + max_chars)
    start = max(0, end - max_chars)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end]}{suffix}"


def _terms(text: str) -> set[str]:
    """Use short Chinese n-grams plus Latin words for dependency-free retrieval."""
    terms = {match.group().casefold() for match in re.finditer(r"[a-zA-Z0-9_./-]{2,}", text)}
    for match in re.finditer(r"[\u4e00-\u9fff]{2,}", text):
        run = match.group()
        terms.add(run)
        terms.update(run[index : index + 2] for index in range(len(run) - 1))
    return terms


@lru_cache(maxsize=1)
def dmit_documents() -> tuple[DmitDocument, ...]:
    """Load the packaged Chinese DMIT Docs snapshot produced by the sync tool."""
    resource = files("misakabot").joinpath(_DMIT_DATA_FILE)
    payload = json_object(resource.read_text(encoding="utf-8"))
    documents = payload.get("documents", [])
    if not isinstance(documents, list):
        return ()
    return tuple(
        {"title": str(item["title"]), "url": str(item["url"]), "content": str(item["content"])}
        for item in documents
        if isinstance(item, dict) and {"title", "url", "content"} <= item.keys()
    )


def search_dmit_knowledge(query: str, limit: int = 3, chunk_size: int = 1200) -> list[DmitKnowledgeHit]:
    """Return ranked, snippet-centered hits for on-demand tool retrieval (empty if unrelated)."""
    query_terms = _terms(query.replace("大妈", "DMIT"))
    if not query_terms:
        return []
    ranked: list[tuple[int, DmitDocument]] = []
    for document in dmit_documents():
        title = document["title"].casefold()
        content = document["content"].casefold()
        score = sum(20 for term in query_terms if term in title)
        score += sum(min(content.count(term), 3) * 3 for term in query_terms if term in content)
        if score:
            ranked.append((score, document))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [
        {
            "title": document["title"],
            "url": document["url"],
            "snippet": extract_snippet_around_terms(document["content"], query_terms, max_chars=chunk_size),
            "score": score,
        }
        for score, document in ranked[:limit]
    ]


def dmit_knowledge_for_query(query: str, limit: int = 3, chunk_size: int = 1800) -> tuple[str, ...]:
    """Return relevant, source-linked chunks rather than the whole document set."""
    hits = search_dmit_knowledge(query, limit=limit, chunk_size=chunk_size)
    if not hits:
        return (
            (
                f"{_ALIAS_NOTE}\nDMIT 官方中文文档已收录，但未找到与当前问题直接对应的条目。"
                f"请以官方文档或工单为准：{DMIT_GETTING_STARTED_URL}"
            ),
        )
    return tuple(
        (
            f"{_ALIAS_NOTE}\n[DMIT 官方文档：{hit['title']}]\n"
            f"来源：{hit['url']}\n{hit['snippet']}"
        )
        for hit in hits
    )
