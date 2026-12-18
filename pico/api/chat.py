import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, sessionmaker

from pico.core.classification import max_classification
from pico.core.config import settings
from pico.core.content_scanner import get_content_scanner
from pico.core.errors import EntityNotFoundError, ValidationError
from pico.core.id_gen import generate_id
from pico.db.session import get_db
from pico.providers.errors import ProviderCancelledError
from pico.providers.factory import ProviderFactory
from pico.providers.types import (
    ChatMessage,
    DoneEvent,
    GenerationOptions,
    MetaEvent,
    TokenEvent,
)
from pico.repositories.conversation_repo import ConversationRepository
from pico.repositories.event_ledger_repo import EventLedgerRepository
from pico.repositories.message_repo import MessageRepository
from pico.repositories.routing_decision_repo import RoutingDecisionRepository
from pico.scheduler import (
    PriorityClass,
    SchedulingRequest,
    WorkerRole,
    get_scheduler,
)
from pico.schemas.chat import ChatStreamRequest
from pico.services.context_compiler import ContextCompiler
from pico.services.routing_service import (
    RoutingService,
    StepRoutingDecision,
    build_routing_metadata,
)

router = APIRouter(prefix="/api/chat", tags=["Chat"])


def format_sse(event_type: str, data: dict[str, Any]) -> str:
    """Format SSE payload adhering to the text/event-stream standard."""
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"


@router.post("/stream", summary="Stream chat inference with per-step routing")
async def chat_stream(
    payload: ChatStreamRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Stream model response using Server-Sent Events (SSE).

    Workflow:
    1. Validate that the conversation exists.
    2. Persist the user message exactly once.
    3. Resolve the model profile using the deterministic router.
    4. Stream SSE events (meta, token, done, error).
    5. Persist the assistant message and routing decision upon successful completion.
    """
    conv_repo = ConversationRepository(db)
    msg_repo = MessageRepository(db)

    # 1. Validate that conversation exists
    conversation = conv_repo.get_by_id(payload.conversation_id)
    if not conversation:
        raise EntityNotFoundError("Conversation", payload.conversation_id)

    # 2. Scan incoming user message & persist with monotonic effective classification
    routing_service = RoutingService()
    scanner = get_content_scanner()
    user_scan = scanner.scan(
        payload.message,
        caller_classification=payload.data_classification,
    )
    classification = user_scan.effective_classification

    user_msg_id = generate_id("msg")
    user_message = msg_repo.create(
        message_id=user_msg_id,
        conversation_id=payload.conversation_id,
        role="user",
        content=payload.message,
        data_classification=classification,
    )

    if user_scan.upgraded:
        ledger_repo = EventLedgerRepository(db)
        ledger_repo.append(
            event_type="content_classification_upgraded",
            correlation_id=payload.conversation_id,
            payload_json={
                "source": f"msg:{user_msg_id}",
                "original_classification": user_scan.original_classification,
                "detected_classification": user_scan.detected_classification,
                "effective_classification": user_scan.effective_classification,
                "detection_category": user_scan.detection_category,
                "rule_ids": user_scan.rule_ids,
                "confidence": user_scan.confidence,
                "scanner_version": user_scan.scanner_version,
                "reason": user_scan.reason,
            },
            data_classification=classification,
        )

    # 3. Compile context via ContextCompiler (budgeting, ranking, provenance, fail-closed classification)
    compiler = ContextCompiler()
    compiled_context = compiler.compile_conversation_context(
        db=db,
        conversation_id=payload.conversation_id,
        user_message_id=user_msg_id,
        user_content=payload.message,
        user_classification=classification,
    )
    chat_messages = compiled_context.messages
    effective_classification = compiled_context.effective_classification
    context_classifications = [it.data_classification for it in compiled_context.items]

    # 4. Resolve routing decision based strictly on compiled effective classification
    decision: StepRoutingDecision = routing_service.resolve_route(
        task_category=payload.task_category or "general_chat",
        data_classification=effective_classification,
        context_classifications=context_classifications,
        requested_profile=payload.requested_profile,
    )
    route_repo = RoutingDecisionRepository(db)
    route_metadata = build_routing_metadata(decision)
    route_repo.create(
        decision_id=decision.decision_id,
        conversation_id=payload.conversation_id,
        message_id=user_msg_id,
        step_index=0,
        task_category=decision.task_category,
        data_classification=decision.data_classification,
        selected_profile=decision.selected_profile,
        provider=decision.provider,
        model_name=decision.model_name,
        decision_rule=decision.decision_rule,
        cloud_approved=decision.cloud_approved,
        outcome="pending",
        metadata_json=route_metadata,
    )

    # Explicit options for generation
    options = GenerationOptions(
        temperature=payload.temperature,
        max_tokens=payload.max_tokens,
        stream=True,
    )

    # Factory bound to the current database engine
    stream_session_factory = sessionmaker(
        bind=db.get_bind(),
        autocommit=False,
        autoflush=False,
    )

    # Check for test/app-level provider override
    override_provider = getattr(request.app.state, "provider_override", None)

    async def sse_event_generator() -> AsyncIterator[str]:
        accumulated_chunks: list[str] = []
        assistant_msg_id: str | None = None

        try:
            # Emit meta event with effective classification
            meta_data = {
                "decision_id": decision.decision_id,
                "provider": decision.provider,
                "model": decision.model_name,
                "data_classification": decision.data_classification,
                "selected_profile": decision.selected_profile,
                "decision_rule": decision.decision_rule,
                "user_message_id": user_msg_id,
                "conversation_id": payload.conversation_id,
            }
            yield format_sse("meta", meta_data)

            # Fail-closed guard: ensure non-local provider cannot be dispatched for non-PUBLIC context
            if decision.provider == "cloud" and effective_classification != "PUBLIC":
                raise ValidationError(
                    f"Security policy violation: Cloud provider resolved for non-PUBLIC context ('{effective_classification}')."
                )

            if override_provider is not None:
                is_local = getattr(override_provider.metadata, "is_local", True)
                if not is_local and effective_classification != "PUBLIC":
                    raise ValidationError(
                        f"Security policy violation: Non-local provider override attempted on '{effective_classification}' context."
                    )

            scheduler = getattr(request.app.state, "scheduler", None) or get_scheduler()
            est_prompt_tokens = max(1, sum(len(m.content) // 4 for m in chat_messages))
            sched_req = SchedulingRequest(
                request_id=generate_id("sched"),
                role=WorkerRole.INTERACTIVE,
                priority=PriorityClass.INTERACTIVE,
                provider=decision.provider,
                model_name=decision.model_name,
                task_category=decision.task_category,
                data_classification=effective_classification,
                prompt_tokens=est_prompt_tokens,
                max_tokens=options.max_tokens or getattr(settings, "SCHEDULER_COMPLETION_BUDGET_TOKENS", 512),
                timeout_seconds=settings.OLLAMA_TIMEOUT_SECONDS,
                queue_timeout_seconds=getattr(settings, "SCHEDULER_QUEUE_TIMEOUT_SECONDS", 30.0),
                correlation_id=payload.conversation_id,
            )

            async for event in scheduler.schedule_stream(
                request=sched_req,
                messages=chat_messages,
                options=options,
                override_provider=override_provider,
            ):
                # Check for client disconnect
                if await request.is_disconnected():
                    raise asyncio.CancelledError()

                if isinstance(event, MetaEvent):
                    continue  # already emitted meta header
                elif isinstance(event, TokenEvent):
                    accumulated_chunks.append(event.delta)
                    yield format_sse("token", {"delta": event.delta})
                elif isinstance(event, DoneEvent):
                    full_response = "".join(accumulated_chunks)

                    # Persist assistant response and update routing decision in dedicated short session
                    write_db = stream_session_factory()
                    try:
                        write_msg_repo = MessageRepository(write_db)
                        write_route_repo = RoutingDecisionRepository(write_db)

                        assistant_scan = scanner.scan(
                            full_response,
                            existing_classification=effective_classification,
                        )
                        assistant_classification = max_classification(
                            effective_classification,
                            assistant_scan.effective_classification,
                        )
                        assistant_msg_id = generate_id("msg")
                        write_msg_repo.create(
                            message_id=assistant_msg_id,
                            conversation_id=payload.conversation_id,
                            role="assistant",
                            content=full_response,
                            data_classification=assistant_classification,
                            token_count=event.completion_tokens,
                        )

                        updated_record = write_route_repo.update_outcome(
                            decision_id=decision.decision_id,
                            outcome="success",
                            message_id=assistant_msg_id,
                            prompt_tokens=event.prompt_tokens,
                            completion_tokens=event.completion_tokens,
                            latency_ms=event.latency_ms,
                            estimated_cost_cents=decision.estimated_cost_cents,
                        )
                        if not updated_record:
                            write_route_repo.create(
                                decision_id=decision.decision_id,
                                conversation_id=payload.conversation_id,
                                message_id=assistant_msg_id,
                                task_category=decision.task_category,
                                data_classification=decision.data_classification,
                                selected_profile=decision.selected_profile,
                                provider=decision.provider,
                                model_name=decision.model_name,
                                decision_rule=decision.decision_rule,
                                cloud_approved=decision.cloud_approved,
                                outcome="success",
                                prompt_tokens=event.prompt_tokens,
                                completion_tokens=event.completion_tokens,
                                latency_ms=event.latency_ms,
                                estimated_cost_cents=decision.estimated_cost_cents,
                                metadata_json=route_metadata,
                            )
                    finally:
                        write_db.close()

                    done_payload = {
                        "message_id": assistant_msg_id,
                        "finish_reason": event.finish_reason,
                        "prompt_tokens": event.prompt_tokens,
                        "completion_tokens": event.completion_tokens,
                        "total_tokens": event.total_tokens,
                        "latency_ms": event.latency_ms,
                    }
                    yield format_sse("done", done_payload)
                    return

        except (asyncio.CancelledError, ProviderCancelledError):
            # Client disconnected: update decision to cancelled without saving assistant message
            write_db = stream_session_factory()
            try:
                write_route_repo = RoutingDecisionRepository(write_db)
                updated_record = write_route_repo.update_outcome(
                    decision_id=decision.decision_id,
                    outcome="cancelled",
                    error_message="Client disconnected during streaming.",
                )
                if not updated_record:
                    write_route_repo.create(
                        decision_id=decision.decision_id,
                        conversation_id=payload.conversation_id,
                        message_id=None,
                        task_category=decision.task_category,
                        data_classification=decision.data_classification,
                        selected_profile=decision.selected_profile,
                        provider=decision.provider,
                        model_name=decision.model_name,
                        decision_rule=decision.decision_rule,
                        cloud_approved=decision.cloud_approved,
                        outcome="cancelled",
                        error_message="Client disconnected during streaming.",
                        metadata_json=route_metadata,
                    )
            finally:
                write_db.close()
            raise

        except Exception as exc:
            # Provider failure: update decision to failed without fabricating assistant message
            err_code = getattr(exc, "code", "INFERENCE_ERROR")
            err_msg = str(exc)

            write_db = stream_session_factory()
            try:
                write_route_repo = RoutingDecisionRepository(write_db)
                updated_record = write_route_repo.update_outcome(
                    decision_id=decision.decision_id,
                    outcome="failed",
                    error_message=err_msg,
                )
                if not updated_record:
                    write_route_repo.create(
                        decision_id=decision.decision_id,
                        conversation_id=payload.conversation_id,
                        message_id=None,
                        task_category=decision.task_category,
                        data_classification=decision.data_classification,
                        selected_profile=decision.selected_profile,
                        provider=decision.provider,
                        model_name=decision.model_name,
                        decision_rule=decision.decision_rule,
                        cloud_approved=decision.cloud_approved,
                        outcome="failed",
                        error_message=err_msg,
                        metadata_json=route_metadata,
                    )
            finally:
                write_db.close()

            yield format_sse("error", {"code": err_code, "message": err_msg})

    return StreamingResponse(
        sse_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
