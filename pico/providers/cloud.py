import asyncio
import http
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

from pico.core.classification import normalize_classification
from pico.core.content_scanner import ContentScanner, get_content_scanner
from pico.providers.base import ModelProvider
from pico.providers.errors import (
    ProviderCancelledError,
    ProviderConfigurationError,
    ProviderConnectionError,
    ProviderResponseError,
    ProviderTimeoutError,
)
from pico.providers.types import (
    ChatMessage,
    DoneEvent,
    GenerationOptions,
    MetaEvent,
    ProviderCapability,
    ProviderMetadata,
    StreamEvent,
    TokenEvent,
)

logger = logging.getLogger(__name__)


class CloudProvider(ModelProvider):
    """Configurable OpenAI-compatible cloud provider adapter."""

    def __init__(
        self,
        base_url: str | None = None,
        model_name: str | None = None,
        api_key: str | None = None,
        enabled: bool = False,
        timeout: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        content_scanner: ContentScanner | None = None,
        security_event_sink: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.base_url = (base_url or "https://api.openai.com/v1").rstrip("/")
        self.model_name = model_name or "gpt-4o-mini"
        self._api_key = api_key
        self.enabled = enabled
        self.timeout = timeout
        self._http_client = http_client
        self._scanner: ContentScanner | None = content_scanner or get_content_scanner()
        self._security_event_sink = security_event_sink
        self._metadata = ProviderMetadata(
            name="cloud",
            default_model=self.model_name,
            capabilities=[
                ProviderCapability.STREAMING,
                ProviderCapability.JSON_SCHEMA,
            ],
            is_local=False,
        )

    @property
    def metadata(self) -> ProviderMetadata:
        return self._metadata

    async def check_health(self) -> bool:
        """Check if cloud provider is enabled and configured."""
        return bool(self.enabled and self._api_key)

    def _emit_security_event(self, event: dict[str, Any]) -> None:
        """Log a redacted security event and invoke optional sink without raw secrets/PII."""
        logger.warning("Cloud boundary security event: %s", json.dumps(event, sort_keys=True))
        if self._security_event_sink is not None:
            try:
                self._security_event_sink(event)
            except Exception:
                logger.exception("Security event sink failed.")

    def _sanitize_error_detail(
        self,
        status_code: int,
        raw_body: bytes,
        reason_phrase: str | None = None,
    ) -> str:
        """Produce a safe diagnostic description of an upstream HTTP error without

        leaking raw response bodies, prompt contents, or credentials.
        """
        phrase = reason_phrase
        if not phrase:
            try:
                phrase = http.HTTPStatus(status_code).phrase
            except (ValueError, KeyError):
                phrase = "Error"

        diagnostic_parts = [f"Cloud provider returned HTTP {status_code} ({phrase})"]

        # Attempt to extract safe structured classification identifiers without exposing raw messages or bodies
        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict):
                error_obj = parsed.get("error")
                if isinstance(error_obj, dict):
                    err_type = error_obj.get("type")
                    err_code = error_obj.get("code")
                    safe_details = []
                    if isinstance(err_type, str) and re.match(r"^[a-zA-Z0-9_\-\.]{1,64}$", err_type.strip()):
                        safe_details.append(f"type: {err_type.strip()}")
                    if isinstance(err_code, str) and re.match(r"^[a-zA-Z0-9_\-\.]{1,64}$", err_code.strip()):
                        safe_details.append(f"code: {err_code.strip()}")
                    if safe_details:
                        diagnostic_parts.append(f"[{', '.join(safe_details)}]")
        except Exception:
            pass

        sanitized = " ".join(diagnostic_parts)
        if self._api_key:
            sanitized = sanitized.replace(self._api_key, "[REDACTED]")
        return re.sub(r"Bearer\s+[A-Za-z0-9_\-\.]+", "Bearer [REDACTED]", sanitized)

    async def stream_chat(
        self,
        messages: list[ChatMessage],
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[StreamEvent]:
        # Guard: Cloud must be explicitly enabled
        if not self.enabled:
            raise ProviderConfigurationError(
                "Cloud provider is disabled by policy. Set CLOUD_ENABLED=true to enable cloud models."
            )

        # Guard: API key must be present (never reveal secret in error messages)
        if not self._api_key or not self._api_key.strip():
            raise ProviderConfigurationError(
                "Cloud provider API key is not configured. Set CLOUD_API_KEY in environment."
            )

        # Defense-in-depth security guard: Never send SECRET, SENSITIVE, or INTERNAL content to cloud
        for idx, m in enumerate(messages):
            norm = normalize_classification(m.data_classification)
            if norm != "PUBLIC":
                raise ProviderConfigurationError(
                    f"Data classification violation: Message classified as '{norm}' cannot be sent to cloud inference."
                )

            # Independent final content scan (fail closed if scanner is unavailable, errors, or indeterminate)
            if self._scanner is None:
                event = {
                    "event_type": "cloud_dispatch_blocked",
                    "message_index": idx,
                    "role": m.role,
                    "original_classification": norm,
                    "detected_classification": "SENSITIVE",
                    "effective_classification": "SENSITIVE",
                    "detection_category": "error",
                    "rule_ids": ["SCANNER_UNAVAILABLE"],
                    "reason": "Content scanner unavailable at cloud boundary; failed closed.",
                }
                self._emit_security_event(event)
                raise ProviderConfigurationError(
                    "Cloud dispatch blocked: content scanner is unavailable (fail-closed)."
                )

            try:
                scan_result = self._scanner.scan(m.content, existing_classification=norm)
            except Exception as exc:
                err_name = type(exc).__name__
                event = {
                    "event_type": "cloud_dispatch_blocked",
                    "message_index": idx,
                    "role": m.role,
                    "original_classification": norm,
                    "detected_classification": "SENSITIVE",
                    "effective_classification": "SENSITIVE",
                    "detection_category": "error",
                    "rule_ids": ["SCANNER_EXCEPTION"],
                    "error": err_name,
                    "reason": f"Content scanner raised {err_name} at cloud boundary; failed closed.",
                }
                self._emit_security_event(event)
                raise ProviderConfigurationError(
                    f"Cloud dispatch blocked: content scanner failed ({err_name})."
                ) from exc

            if scan_result.indeterminate or scan_result.effective_classification != "PUBLIC":
                event = {
                    "event_type": "cloud_dispatch_blocked",
                    "message_index": idx,
                    "role": m.role,
                    "original_classification": scan_result.original_classification,
                    "detected_classification": scan_result.detected_classification,
                    "effective_classification": scan_result.effective_classification,
                    "detection_category": scan_result.detection_category,
                    "rule_ids": scan_result.rule_ids,
                    "confidence": scan_result.confidence,
                    "scanner_version": scan_result.scanner_version,
                    "indeterminate": scan_result.indeterminate,
                    "reason": scan_result.reason,
                }
                self._emit_security_event(event)
                raise ProviderConfigurationError(
                    f"Cloud dispatch blocked: independent scanner classified message as "
                    f"'{scan_result.effective_classification}' ({scan_result.detection_category})."
                )

        start_time = time.perf_counter()

        cloud_messages = [
            {"role": m.role, "content": m.content}
            for m in messages
        ]

        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": cloud_messages,
            "stream": True,
        }

        if options:
            if options.temperature is not None:
                payload["temperature"] = options.temperature
            if options.top_p is not None:
                payload["top_p"] = options.top_p
            if options.max_tokens is not None:
                payload["max_tokens"] = options.max_tokens
            if options.json_schema is not None:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"schema": options.json_schema, "name": "output_schema"},
                }

        yield MetaEvent(
            provider="cloud",
            model=self.model_name,
            metadata={"cloud": True},
        )

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        client = self._http_client or httpx.AsyncClient(timeout=self.timeout)
        should_close_client = self._http_client is None

        try:
            url = f"{self.base_url}/chat/completions"
            async with client.stream("POST", url, json=payload, headers=headers) as response:
                if response.status_code != 200:
                    body = await response.aread()
                    error_detail = self._sanitize_error_detail(
                        response.status_code,
                        body,
                        reason_phrase=response.reason_phrase,
                    )
                    raise ProviderResponseError(error_detail)

                accumulated_text: list[str] = []
                finish_reason = "stop"

                async for line in response.aiter_lines():
                    if not line:
                        continue
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue

                    raw_data = line[5:].strip()
                    if raw_data == "[DONE]":
                        break

                    try:
                        chunk = json.loads(raw_data)
                    except json.JSONDecodeError as exc:
                        raise ProviderResponseError("Malformed SSE chunk received from cloud provider.") from exc

                    if isinstance(chunk, dict) and "error" in chunk:
                        err_obj = chunk["error"]
                        err_parts = ["Cloud provider streamed an error event"]
                        if isinstance(err_obj, dict):
                            safe_details = []
                            err_type = err_obj.get("type")
                            err_code = err_obj.get("code")
                            if isinstance(err_type, str) and re.match(r"^[a-zA-Z0-9_\-\.]{1,64}$", err_type.strip()):
                                safe_details.append(f"type: {err_type.strip()}")
                            if isinstance(err_code, str) and re.match(r"^[a-zA-Z0-9_\-\.]{1,64}$", err_code.strip()):
                                safe_details.append(f"code: {err_code.strip()}")
                            if safe_details:
                                err_parts.append(f"[{', '.join(safe_details)}]")
                        raise ProviderResponseError(" ".join(err_parts))

                    choices = chunk.get("choices", [])
                    if not choices:
                        continue

                    choice = choices[0]
                    delta = choice.get("delta", {})
                    content_piece = delta.get("content", "")
                    if content_piece:
                        accumulated_text.append(content_piece)
                        yield TokenEvent(delta=content_piece)

                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]

                latency_ms = (time.perf_counter() - start_time) * 1000.0
                prompt_tokens = sum(max(1, len(m.content) // 4) for m in messages)
                completion_tokens = max(1, sum(len(c) for c in accumulated_text) // 4)

                yield DoneEvent(
                    finish_reason=finish_reason,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=prompt_tokens + completion_tokens,
                    latency_ms=round(latency_ms, 2),
                )

        except httpx.ConnectError as exc:
            raise ProviderConnectionError(
                f"Failed to connect to cloud provider at {self.base_url}."
            ) from exc
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                f"Cloud provider request timed out after {self.timeout}s."
            ) from exc
        except asyncio.CancelledError:
            raise ProviderCancelledError("Cloud inference was cancelled")
        finally:
            if should_close_client:
                await client.aclose()
