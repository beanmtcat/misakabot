"""Pydantic AI model factory decoupled from chat/moderation orchestration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypeVar, cast

import httpx2
from google.genai import types as genai_types
from httpcore2 import Origin as CoreOrigin
from httpcore2 import Request as CoreRequest
from httpcore2 import Response as CoreResponse
from httpcore2._async.http_proxy import AsyncHTTPProxy, AsyncTunnelHTTPConnection
from httpcore2._async.interfaces import AsyncConnectionInterface
from httpcore2._synchronization import AsyncShieldCancellation
from openai import AsyncOpenAI
from typing_extensions import override
from pydantic import BaseModel
from pydantic_ai import Agent, NativeOutput, PromptedOutput, ToolOutput
from pydantic_ai.models import Model
from pydantic_ai.models.google import GoogleModel, GoogleModelSettings
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from .config import Settings

OutputMode = Literal["native", "tool", "prompted"]
TModel = TypeVar("TModel", bound=BaseModel)
TDeps = TypeVar("TDeps")


@dataclass
class ModelBundle:
    """Reusable model + settings + owned HTTP client for application lifecycle."""

    model: Model
    model_settings: ModelSettings | None
    output_mode: OutputMode
    provider_name: str
    model_name: str
    _http_client: httpx2.AsyncClient | None = None

    async def aclose(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()


class _ClosingTunnelConnection(AsyncConnectionInterface):
    """Wrap httpcore2's AsyncTunnelHTTPConnection so a failed or cancelled
    CONNECT / TLS upgrade closes the underlying proxy connection instead of
    leaving an ACTIVE proxy socket permanently pinned in the connection pool."""

    def __init__(self, inner: AsyncTunnelHTTPConnection) -> None:
        self._inner: AsyncTunnelHTTPConnection = inner

    @override
    async def handle_async_request(self, request: CoreRequest) -> CoreResponse:
        if bool(getattr(self._inner, "_connected", False)):
            return await self._inner.handle_async_request(request)
        try:
            return await self._inner.handle_async_request(request)
        except BaseException:
            if not bool(getattr(self._inner, "_connected", False)):
                with AsyncShieldCancellation():
                    try:
                        await self._inner.aclose()
                    except Exception:
                        pass
            raise

    @override
    def can_handle_request(self, origin: CoreOrigin) -> bool:
        return self._inner.can_handle_request(origin)

    @override
    async def aclose(self) -> None:
        await self._inner.aclose()

    @override
    def info(self) -> str:
        return self._inner.info()

    @override
    def is_connected(self) -> bool:
        return self._inner.is_connected()

    @override
    def is_available(self) -> bool:
        return self._inner.is_available()

    @override
    def has_expired(self) -> bool:
        return self._inner.has_expired()

    @override
    def is_idle(self) -> bool:
        return self._inner.is_idle()

    @override
    def is_closed(self) -> bool:
        return self._inner.is_closed()

    @override
    def can_multiplex(self) -> bool:
        fn = getattr(self._inner, "can_multiplex", None)
        return bool(fn()) if callable(fn) else False

    @override
    def __repr__(self) -> str:
        return repr(self._inner)


def _install_safe_tunnel_closing(transport: object) -> None:
    """Wrap AsyncHTTPProxy.create_connection so failed HTTPS tunnels are closed."""
    pool = getattr(transport, "_pool", None)
    if not isinstance(pool, AsyncHTTPProxy):
        return
    original_create_connection = pool.create_connection

    def _safe_create_connection(origin: CoreOrigin) -> AsyncConnectionInterface:
        conn = original_create_connection(origin)
        if isinstance(conn, AsyncTunnelHTTPConnection):
            return _ClosingTunnelConnection(conn)
        return conn

    setattr(pool, "create_connection", _safe_create_connection)


def build_httpx2_client(
    *,
    timeout: float | httpx2.Timeout,
    transport: httpx2.AsyncBaseTransport | None = None,
    limits: httpx2.Limits | None = None,
    proxy: str | httpx2.URL | httpx2.Proxy | None = None,
    trust_env: bool = True,
) -> httpx2.AsyncClient:
    """Create an httpx2.AsyncClient hardened against httpcore2 HTTPS-proxy pool leaks."""
    client = (
        httpx2.AsyncClient(
            timeout=timeout,
            trust_env=trust_env,
            transport=transport,
            proxy=proxy,
        )
        if limits is None
        else httpx2.AsyncClient(
            timeout=timeout,
            trust_env=trust_env,
            transport=transport,
            limits=limits,
            proxy=proxy,
        )
    )
    _install_safe_tunnel_closing(getattr(client, "_transport", None))
    mounts_obj: object = getattr(client, "_mounts", None)
    if isinstance(mounts_obj, Mapping):
        mounts = cast(Mapping[object, object], mounts_obj)
        for mounted in mounts.values():
            _install_safe_tunnel_closing(mounted)
    return client


def build_structured_agent(
    model: Model,
    output_cls: type[TModel],
    output_mode: OutputMode,
    *,
    system_prompt: str,
    deps_type: type[TDeps],
    tool_name: str = "final_result",
    retries: int = 1,
) -> Agent[TDeps, TModel]:
    """Construct a typed Pydantic AI Agent using Native, Tool, or Prompted output."""
    if output_mode == "native":
        return Agent(
            model,
            deps_type=deps_type,
            output_type=NativeOutput(output_cls),
            system_prompt=system_prompt,
            retries=retries,
        )
    if output_mode == "prompted":
        return Agent(
            model,
            deps_type=deps_type,
            output_type=PromptedOutput(output_cls),
            system_prompt=system_prompt,
            retries=retries,
        )
    return Agent(
        model,
        deps_type=deps_type,
        output_type=ToolOutput(output_cls, name=tool_name),
        system_prompt=system_prompt,
        retries=retries,
    )


def _resolve_output_mode(configured: str, provider: str) -> OutputMode:
    if configured == "native":
        return "native"
    if configured == "tool":
        return "tool"
    if configured == "prompted":
        return "prompted"
    if provider == "gemini":
        return "native"
    return "tool"


def _google_thinking_value(
    effort: str,
) -> bool | Literal["minimal", "low", "medium", "high", "xhigh"] | None:
    if effort == "none":
        return False
    if effort == "minimal":
        return "minimal"
    if effort == "low":
        return "low"
    if effort == "medium":
        return "medium"
    if effort == "high":
        return "high"
    if effort == "xhigh":
        return "xhigh"
    return None


def _build_google_native_bundle(
    *,
    api_key: str,
    model_name: str,
    base_url: str,
    reasoning_effort: str,
    request_timeout: float,
    http_timeout: float | None = None,
    output_mode: OutputMode,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> ModelBundle:
    if not (api_key and model_name):
        raise RuntimeError("GEMINI_API_KEY and GEMINI_MODEL/CHAT_LLM_MODEL are required for Gemini")
    http_client = build_httpx2_client(
        timeout=http_timeout if http_timeout is not None else request_timeout,
        transport=transport,
    )
    # Only pass base_url to native GoogleProvider if it is a non-default native URL
    # (never pass the OpenAI-compat `/v1beta/openai` URL to google-genai).
    native_base_url: str | None = None
    cleaned_base = base_url.rstrip("/")
    if cleaned_base and not cleaned_base.endswith("/openai"):
        native_base_url = cleaned_base
    provider = GoogleProvider(
        api_key=api_key,
        base_url=native_base_url,
        http_client=http_client,
        # Keep SDK retries bounded so retries + Agent loop stay within total budget.
        retry_options=genai_types.HttpRetryOptions(attempts=2),
    )
    settings_dict: GoogleModelSettings = {"temperature": 1.0, "timeout": request_timeout}
    thinking = _google_thinking_value(reasoning_effort)
    if thinking is not None:
        settings_dict["thinking"] = thinking
    return ModelBundle(
        model=GoogleModel(model_name, provider=provider),
        model_settings=settings_dict,
        output_mode=output_mode,
        provider_name="gemini",
        model_name=model_name,
        _http_client=http_client,
    )


def _build_openai_compatible_bundle(
    *,
    provider_name: str,
    api_key: str,
    model_name: str,
    base_url: str,
    reasoning_effort: str,
    temperature: float,
    request_timeout: float,
    output_mode: OutputMode,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> ModelBundle:
    if not (base_url and api_key and model_name):
        raise RuntimeError(
            f"Base URL, API key and model are required for provider={provider_name}"
        )
    http_client = build_httpx2_client(
        timeout=request_timeout,
        transport=transport,
    )
    # Disable unbounded OpenAI SDK retries; total budget is enforced at Agent run level.
    openai_client = AsyncOpenAI(
        api_key=api_key,
        base_url=base_url.rstrip("/"),
        http_client=http_client,
        max_retries=0,
    )
    provider = OpenAIProvider(openai_client=openai_client)
    settings_dict: OpenAIChatModelSettings = {
        "temperature": temperature,
        "timeout": request_timeout,
    }
    if reasoning_effort:
        # Kimi Coding accepts low/high/max via top-level reasoning_effort; pass via extra_body
        # to avoid OpenAI SDK enum mismatches while preserving OpenAI-compatible wire format.
        settings_dict["extra_body"] = {"reasoning_effort": reasoning_effort}
    return ModelBundle(
        model=OpenAIChatModel(model_name, provider=provider),
        model_settings=settings_dict,
        output_mode=output_mode,
        provider_name=provider_name,
        model_name=model_name,
        _http_client=http_client,
    )


def build_chat_model_bundle(
    settings: Settings,
    *,
    request_timeout: float = 60.0,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> ModelBundle:
    """Build the Pydantic AI model bundle for group chat replies."""
    provider = settings.chat_llm_provider or settings.llm_mode
    output_mode = _resolve_output_mode(settings.chat_output_mode, provider)
    if provider == "gemini":
        model_name = settings.chat_llm_model or settings.gemini_model
        effort = settings.chat_reasoning_effort or settings.gemini_reasoning_effort
        search_timeout = settings.web_search_timeout_seconds
        http_timeout = (
            max(request_timeout, search_timeout + 5.0)
            if settings.web_search_enabled and search_timeout is not None
            else request_timeout
        )
        return _build_google_native_bundle(
            api_key=settings.gemini_api_key,
            model_name=model_name,
            base_url=settings.gemini_api_base_url,
            reasoning_effort=effort,
            request_timeout=request_timeout,
            http_timeout=http_timeout,
            output_mode=output_mode,
            transport=transport,
        )
    if provider == "gemini_openai":
        model_name = settings.chat_llm_model or settings.gemini_model
        effort = settings.chat_reasoning_effort or settings.gemini_reasoning_effort
        return _build_openai_compatible_bundle(
            provider_name="gemini_openai",
            api_key=settings.gemini_api_key,
            model_name=model_name,
            base_url=settings.gemini_api_base_url,
            reasoning_effort=effort,
            temperature=1.0,
            request_timeout=request_timeout,
            output_mode=output_mode,
            transport=transport,
        )
    if provider == "kimi_coding":
        model_name = settings.chat_llm_model or settings.kimi_model
        effort = settings.chat_reasoning_effort or settings.kimi_reasoning_effort
        return _build_openai_compatible_bundle(
            provider_name="kimi_coding",
            api_key=settings.kimi_api_key,
            model_name=model_name,
            base_url=settings.kimi_api_base_url,
            reasoning_effort=effort,
            temperature=1.0,
            request_timeout=request_timeout,
            output_mode=output_mode,
            transport=transport,
        )
    if provider == "openai_compatible":
        model_name = settings.chat_llm_model or settings.llm_model
        effort = settings.chat_reasoning_effort
        return _build_openai_compatible_bundle(
            provider_name="openai_compatible",
            api_key=settings.llm_api_key,
            model_name=model_name,
            base_url=settings.llm_api_base_url,
            reasoning_effort=effort,
            temperature=1.0,
            request_timeout=request_timeout,
            output_mode=output_mode,
            transport=transport,
        )
    raise RuntimeError(f"Unsupported Pydantic AI chat provider: {provider}")


def build_moderation_model_bundle(
    settings: Settings,
    *,
    request_timeout: float = 15.0,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> ModelBundle:
    """Build the independent Pydantic AI model bundle for ad moderation (Stage 4)."""
    provider = settings.llm_mode
    output_mode: OutputMode = "native" if provider == "gemini" else "prompted"
    if provider == "gemini":
        return _build_google_native_bundle(
            api_key=settings.gemini_api_key,
            model_name=settings.gemini_model,
            base_url=settings.gemini_api_base_url,
            reasoning_effort=settings.gemini_reasoning_effort,
            request_timeout=request_timeout,
            output_mode=output_mode,
            transport=transport,
        )
    if provider == "kimi_coding":
        return _build_openai_compatible_bundle(
            provider_name="kimi_coding",
            api_key=settings.kimi_api_key,
            model_name=settings.kimi_model,
            base_url=settings.kimi_api_base_url,
            reasoning_effort=settings.kimi_reasoning_effort,
            temperature=1.0,
            request_timeout=request_timeout,
            output_mode=output_mode,
            transport=transport,
        )
    if provider == "openai_compatible":
        return _build_openai_compatible_bundle(
            provider_name="openai_compatible",
            api_key=settings.llm_api_key,
            model_name=settings.llm_model,
            base_url=settings.llm_api_base_url,
            reasoning_effort="",
            temperature=0.0,
            request_timeout=request_timeout,
            output_mode=output_mode,
            transport=transport,
        )
    raise RuntimeError(f"Unsupported Pydantic AI moderation provider: {provider}")
