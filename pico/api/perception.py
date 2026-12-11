import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from pico.api.operator import AuthorizationContext, get_authorization_context, is_loopback_client
from pico.core.errors import AuthorizationError, EntityNotFoundError
from pico.db.session import get_db
from pico.perception.contracts import (
    AudioSessionStartRequest,
    AudioSessionStartResponse,
    AudioSessionStatusResponse,
    AudioSessionStopRequest,
    AudioSessionStopResponse,
    AudioSynthesisRequest,
    AudioSynthesisResponse,
    CrossModalCorrelationRequest,
    CrossModalCorrelationResponse,
    EnvironmentalIngestRequest,
    MotionIngestRequest,
    MovementInterpretationRequest,
    MovementInterpretationResponse,
    PerceptionEventListResponse,
    PerceptionEventResponse,
    PerceptionSubsystemStatus,
    VisionCaptureRequest,
    VisionCaptureResponse,
)
from pico.perception.desktop.capture import CaptureCancelledError, CaptureConcurrencyError
from pico.perception.desktop.intent import CaptureMode
from pico.perception.pipeline import PerceptionPipeline
from pico.repositories.perception_event_repo import PerceptionEventRepository
from pico.services.desktop_perception_service import DesktopPerceptionService


class AudioDeliverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=128)


class AudioDeliverResponse(BaseModel):
    session_id: str
    conversation_id: str
    message_id: str
    transcription: str
    data_classification: str
    delivered: bool
    created_at: str


router = APIRouter(prefix="/api/perception", tags=["Multimodal Perception"])


@router.get(
    "/status",
    response_model=PerceptionSubsystemStatus,
    summary="Get overall perception subsystem readiness and adapter availability",
)
def get_perception_status(db: Session = Depends(get_db)) -> PerceptionSubsystemStatus:
    pipeline = PerceptionPipeline(db=db)
    return pipeline.get_status()


# --- Audio Endpoints ---
@router.post(
    "/audio/session/start",
    response_model=AudioSessionStartResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Start push-to-talk audio recording session",
)
def start_audio_session(
    payload: AudioSessionStartRequest,
    request: Request,
    auth_ctx: AuthorizationContext = Depends(get_authorization_context),
    db: Session = Depends(get_db),
) -> AudioSessionStartResponse:
    if not is_loopback_client(request):
        raise AuthorizationError("Audio session start is strictly restricted to local loopback connections.")

    caller_operator_id: str | None = None
    if auth_ctx.is_authorized:
        caller_operator_id = (
            auth_ctx.session.approver if (auth_ctx.session and auth_ctx.session.approver) else auth_ctx.principal
        )
    elif is_loopback_client(request):
        caller_operator_id = "local_operator"

    if payload.conversation_id:
        from pico.repositories.conversation_repo import ConversationRepository

        conv_repo = ConversationRepository(db)
        if not conv_repo.get_by_id(payload.conversation_id):
            raise EntityNotFoundError("Conversation", payload.conversation_id)

    pipeline = PerceptionPipeline(db=db)
    return pipeline.start_audio_session(
        payload,
        operator_id=caller_operator_id,
        conversation_id=payload.conversation_id,
    )


@router.post(
    "/audio/session/{session_id}/stop",
    response_model=AudioSessionStopResponse,
    summary="Stop push-to-talk audio session and transcribe speech",
)
async def stop_audio_session(
    session_id: str,
    payload: AudioSessionStopRequest,
    db: Session = Depends(get_db),
) -> AudioSessionStopResponse:
    pipeline = PerceptionPipeline(db=db)
    return await pipeline.stop_audio_session(session_id, payload)


@router.post(
    "/audio/session/{session_id}/cancel",
    response_model=AudioSessionStartResponse,
    summary="Cancel active audio recording session",
)
def cancel_audio_session(
    session_id: str,
    db: Session = Depends(get_db),
) -> AudioSessionStartResponse:
    pipeline = PerceptionPipeline(db=db)
    return pipeline.cancel_audio_session(session_id)


@router.get(
    "/audio/session/{session_id}",
    response_model=AudioSessionStatusResponse,
    summary="Get audio session lifecycle status (read-only)",
)
def get_audio_session_status(
    session_id: str,
    db: Session = Depends(get_db),
) -> AudioSessionStatusResponse:
    pipeline = PerceptionPipeline(db=db)
    return pipeline.get_audio_session_status(session_id)


@router.post(
    "/audio/session/{session_id}/deliver",
    response_model=AudioDeliverResponse,
    summary="Deliver transcribed speech from completed audio session into conversation message history",
)
def deliver_audio_transcript(
    session_id: str,
    payload: AudioDeliverRequest,
    request: Request,
    auth_ctx: AuthorizationContext = Depends(get_authorization_context),
    db: Session = Depends(get_db),
) -> AudioDeliverResponse:
    if not is_loopback_client(request):
        raise AuthorizationError("Voice transcript delivery is strictly restricted to local loopback connections.")

    # Transcript delivery requires an active paired operator session or native desktop bridge proof.
    # Generic approval tokens (X-Pico-Approval-Token) authorize single tool/workflow executions,
    # and MUST NOT act as a generic substitute for operator identity in transcript delivery.
    if not auth_ctx.is_authorized or auth_ctx.method not in ("operator_session", "bridge_proof"):
        raise AuthorizationError(
            "Voice transcript delivery requires an authenticated local operator session or native desktop bridge proof."
        )

    caller_operator_id = (
        auth_ctx.session.approver if (auth_ctx.session and auth_ctx.session.approver) else auth_ctx.principal
    )

    from pico.services.voice_service import VoiceService

    voice_svc = VoiceService()
    result = voice_svc.deliver_transcript_to_conversation(
        session_id=session_id,
        conversation_id=payload.conversation_id,
        db=db,
        caller_operator_id=caller_operator_id,
    )
    return AudioDeliverResponse(**result)


@router.post(
    "/audio/synthesize",
    response_model=AudioSynthesisResponse,
    summary="Synthesize spoken audio from text using local TTS adapter",
)
async def synthesize_speech(
    payload: AudioSynthesisRequest,
    db: Session = Depends(get_db),
) -> AudioSynthesisResponse:
    pipeline = PerceptionPipeline(db=db)
    return await pipeline.synthesize_speech(payload)


# --- Vision Endpoints ---
@router.post(
    "/vision/capture",
    response_model=VisionCaptureResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Ingest on-demand visual snapshot (camera or screenshot)",
)
async def ingest_vision_snapshot(
    payload: VisionCaptureRequest,
    db: Session = Depends(get_db),
) -> VisionCaptureResponse:
    pipeline = PerceptionPipeline(db=db)
    return await pipeline.ingest_vision_snapshot(payload)


# --- Motion Endpoints ---
@router.post(
    "/motion/ingest",
    response_model=PerceptionEventResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Ingest PIR motion sensor trigger signal (Tier 1 Motion Detection)",
)
def ingest_pir_motion(
    payload: MotionIngestRequest,
    db: Session = Depends(get_db),
) -> PerceptionEventResponse:
    pipeline = PerceptionPipeline(db=db)
    event = pipeline.ingest_pir_motion(payload)
    return PerceptionEventResponse(
        event_id=event.event_id,
        correlation_id=event.correlation_id,
        timestamp=event.timestamp,
        modality=event.modality,
        event_type=event.event_type,
        source_device_id=event.source_device_id,
        data_classification=event.data_classification,
        confidence=event.confidence,
        structured_data=event.structured_data,
        provenance=event.provenance,
        retention_policy=event.retention_policy,
        session_id=event.session_id,
        parent_event_ids=event.parent_event_ids,
    )


@router.post(
    "/motion/interpret",
    response_model=MovementInterpretationResponse,
    summary="Interpret movement direction and magnitude between frames (Tier 2 Movement Interpretation)",
)
def interpret_movement(
    payload: MovementInterpretationRequest,
    db: Session = Depends(get_db),
) -> MovementInterpretationResponse:
    pipeline = PerceptionPipeline(db=db)
    return pipeline.interpret_movement(payload)


# --- Environmental Endpoints ---
@router.post(
    "/environmental/ingest",
    response_model=PerceptionEventResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Ingest environmental telemetry reading (MQTT / ESP32 / Sensor)",
)
def ingest_environmental(
    payload: EnvironmentalIngestRequest,
    db: Session = Depends(get_db),
) -> PerceptionEventResponse:
    pipeline = PerceptionPipeline(db=db)
    event, _ = pipeline.ingest_environmental(payload)
    return PerceptionEventResponse(
        event_id=event.event_id,
        correlation_id=event.correlation_id,
        timestamp=event.timestamp,
        modality=event.modality,
        event_type=event.event_type,
        source_device_id=event.source_device_id,
        data_classification=event.data_classification,
        confidence=event.confidence,
        structured_data=event.structured_data,
        provenance=event.provenance,
        retention_policy=event.retention_policy,
        session_id=event.session_id,
        parent_event_ids=event.parent_event_ids,
    )


# --- Event Trace & Cross-Modal Correlation ---
@router.get(
    "/events",
    response_model=PerceptionEventListResponse,
    summary="Query recent normalized perception events across all modalities",
)
def list_perception_events(
    modality: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    source_device_id: str | None = Query(default=None),
    session_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> PerceptionEventListResponse:
    repo = PerceptionEventRepository(db)
    items = repo.list_events(
        modality=modality,
        event_type=event_type,
        source_device_id=source_device_id,
        session_id=session_id,
        limit=limit,
        offset=offset,
    )
    total = repo.count(
        modality=modality,
        event_type=event_type,
        source_device_id=source_device_id,
        session_id=session_id,
    )
    res_items = [
        PerceptionEventResponse(
            event_id=item.id,
            correlation_id=item.correlation_id,
            timestamp=item.created_at,
            modality=item.modality,
            event_type=item.event_type,
            source_device_id=item.source_device_id,
            data_classification=item.data_classification,
            confidence=(
                None
                if (item.confidence is None or item.confidence < 0.0 or (item.structured_data or {}).get("confidence_available") is False)
                else item.confidence
            ),
            confidence_available=(
                False
                if (item.confidence is None or item.confidence < 0.0 or (item.structured_data or {}).get("confidence_available") is False)
                else True
            ),
            structured_data=item.structured_data,
            provenance=item.provenance,
            retention_policy=item.retention_policy,
            session_id=item.session_id,
            parent_event_ids=item.parent_event_ids or [],
        )
        for item in items
    ]
    return PerceptionEventListResponse(items=res_items, total=total, limit=limit, offset=offset)


@router.post(
    "/correlate",
    response_model=CrossModalCorrelationResponse,
    summary="Correlate target perception event with other modalities within a temporal window (Tier 3 Cross-Modal)",
)
def correlate_events(
    payload: CrossModalCorrelationRequest,
    db: Session = Depends(get_db),
) -> CrossModalCorrelationResponse:
    pipeline = PerceptionPipeline(db=db)
    return pipeline.correlate_event(
        target_event_id=payload.target_event_id,
        time_window_seconds=payload.time_window_seconds,
    )


# --- P11.5 Contextual Desktop Perception Endpoints ---


class DesktopIndicatorAckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capture_mode: CaptureMode = Field(default=CaptureMode.ACTIVE_WINDOW)
    ttl_seconds: int = Field(default=10, ge=1, le=15)


class DesktopIntentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    acknowledgment_id: str = Field(min_length=4, max_length=64)
    capture_mode: CaptureMode = Field(default=CaptureMode.ACTIVE_WINDOW)
    ttl_seconds: int = Field(default=5, ge=1, le=5)


class DesktopIntentResponse(BaseModel):
    intent_id: str
    acknowledgment_id: str
    capture_mode: str
    indicator_acknowledged: bool
    expires_at: str


class DesktopObserveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    observation_intent_id: str = Field(min_length=4, max_length=64)
    capture_mode: CaptureMode = Field(default=CaptureMode.ACTIVE_WINDOW)
    max_ocr_chars: int = Field(default=4096, ge=128, le=8192)
    requested_classification: str | None = Field(default=None)


class DesktopObserveResponse(BaseModel):
    event_id: str
    capture_mode: str
    width: int
    height: int
    ocr_engine: str
    ocr_available: bool
    ocr_confidence: float | None = None
    ocr_confidence_available: bool = False
    character_count: int
    truncated: bool
    extracted_text: str
    data_classification: str
    source_provenance: str
    raw_buffer_scrubbed: bool


class DesktopExplainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    observation_intent_id: str = Field(min_length=4, max_length=64)
    question: str = Field(min_length=1, max_length=1024)
    capture_mode: CaptureMode = Field(default=CaptureMode.ACTIVE_WINDOW)
    max_ocr_chars: int = Field(default=4096, ge=128, le=8192)
    requested_classification: str | None = Field(default=None)


class DesktopExplainResponse(BaseModel):
    event_id: str
    question: str
    observation_summary: str
    explanation: str
    uncertainty_note: str
    data_classification: str
    provider_used: str
    model_used: str
    local_only: bool
    raw_buffer_scrubbed: bool
    tools_dispatched: bool
    ocr_available: bool


def _require_desktop_operator(request: Request, auth_ctx: AuthorizationContext) -> str:
    """Strictly restrict desktop perception to verified loopback bridge proof or paired local operator session.

    Approval-token-only callers, unauthenticated callers, and non-loopback callers fail closed.
    """
    if not is_loopback_client(request) or not auth_ctx.is_loopback:
        raise AuthorizationError("Desktop perception is strictly restricted to local loopback connections.")
    if not auth_ctx.is_authorized:
        raise AuthorizationError(
            "Desktop perception requires an authenticated native bridge proof or paired local operator session."
        )
    if auth_ctx.method == "bridge_proof":
        if not bool(getattr(request.state, "bridge_verified", False)) or auth_ctx.principal != "desktop_bridge":
            raise AuthorizationError("Invalid native desktop bridge proof.")
        return "desktop_bridge"
    if auth_ctx.method == "operator_session":
        if auth_ctx.session is None or auth_ctx.principal != "local_operator":
            raise AuthorizationError("Invalid local operator session.")
        return f"local_operator:{auth_ctx.session.session_id}"
    raise AuthorizationError(
        f"Authentication method '{auth_ctx.method}' is not permitted for desktop perception."
    )


def _require_native_bridge_only(request: Request, auth_ctx: AuthorizationContext) -> str:
    """Strictly require verified native desktop companion bridge proof."""
    operator_id = _require_desktop_operator(request, auth_ctx)
    if auth_ctx.method != "bridge_proof" or operator_id != "desktop_bridge":
        raise AuthorizationError(
            "Native capture indicator acknowledgment requires verified X-Pico-Bridge-Proof: v2 from the desktop companion."
        )
    return operator_id


@router.get(
    "/desktop/status",
    summary="Get P11.5 desktop perception readiness, capture modes, and OCR availability",
)
def get_desktop_perception_status(db: Session = Depends(get_db)) -> dict:
    service = DesktopPerceptionService(db=db)
    return service.get_status()


@router.post(
    "/desktop/indicator/acknowledge",
    summary="Acknowledge native desktop companion ObservingDesktop indicator transition (bridge proof only)",
)
def acknowledge_desktop_indicator(
    payload: DesktopIndicatorAckRequest,
    request: Request,
    auth_ctx: AuthorizationContext = Depends(get_authorization_context),
    db: Session = Depends(get_db),
) -> dict:
    bridge_principal = _require_native_bridge_only(request, auth_ctx)
    service = DesktopPerceptionService(db=db)
    state = service.intent_manager.acknowledge_native_indicator(
        bridge_principal=bridge_principal,
        capture_mode=payload.capture_mode,
        ttl_seconds=payload.ttl_seconds,
    )
    return {
        "acknowledgment_id": state.ack_id,
        "active": state.active,
        "capture_mode": state.capture_mode.value,
        "expires_at": state.expires_at.isoformat() if state.expires_at else None,
    }


@router.post(
    "/desktop/indicator/clear",
    summary="Clear active native desktop companion capture indicator",
)
def clear_desktop_indicator(
    request: Request,
    auth_ctx: AuthorizationContext = Depends(get_authorization_context),
    db: Session = Depends(get_db),
) -> dict:
    _require_desktop_operator(request, auth_ctx)
    service = DesktopPerceptionService(db=db)
    service.intent_manager.clear_native_indicator()
    return {"active": False}


@router.post(
    "/desktop/intent",
    response_model=DesktopIntentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Issue single-use ObservationIntent after verified native indicator acknowledgment",
)
def issue_desktop_observation_intent(
    payload: DesktopIntentRequest,
    request: Request,
    auth_ctx: AuthorizationContext = Depends(get_authorization_context),
    db: Session = Depends(get_db),
) -> DesktopIntentResponse:
    operator_id = _require_desktop_operator(request, auth_ctx)
    service = DesktopPerceptionService(db=db)
    intent = service.intent_manager.issue_intent(
        operator_id=operator_id,
        acknowledgment_id=payload.acknowledgment_id,
        capture_mode=payload.capture_mode,
        ttl_seconds=payload.ttl_seconds,
    )
    return DesktopIntentResponse(
        intent_id=intent.intent_id,
        acknowledgment_id=intent.acknowledgment_id,
        capture_mode=intent.capture_mode.value,
        indicator_acknowledged=intent.indicator_acknowledged,
        expires_at=intent.expires_at.isoformat(),
    )


@router.post(
    "/desktop/intent/{intent_id}/cancel",
    summary="Cancel an active or pending ObservationIntent owned by the authenticated operator",
)
def cancel_desktop_observation_intent(
    intent_id: str,
    request: Request,
    auth_ctx: AuthorizationContext = Depends(get_authorization_context),
    db: Session = Depends(get_db),
) -> dict:
    operator_id = _require_desktop_operator(request, auth_ctx)
    service = DesktopPerceptionService(db=db)
    service.intent_manager.cancel_intent(intent_id, operator_id=operator_id)
    return {"intent_id": intent_id, "cancelled": True}


@router.post(
    "/desktop/intent/{intent_id}/status",
    summary="Query intent-scoped capture indicator and lifecycle state for the owning operator",
)
def get_desktop_observation_intent_status(
    intent_id: str,
    request: Request,
    auth_ctx: AuthorizationContext = Depends(get_authorization_context),
    db: Session = Depends(get_db),
) -> dict:
    operator_id = _require_desktop_operator(request, auth_ctx)
    service = DesktopPerceptionService(db=db)
    return service.intent_manager.get_intent_status(intent_id, operator_id=operator_id)


@router.post(
    "/desktop/observe",
    response_model=DesktopObserveResponse,
    summary="Execute explicit-consent active-window capture and local OCR extraction",
)
async def observe_desktop_window(
    payload: DesktopObserveRequest,
    request: Request,
    auth_ctx: AuthorizationContext = Depends(get_authorization_context),
    db: Session = Depends(get_db),
) -> DesktopObserveResponse:
    operator_id = _require_desktop_operator(request, auth_ctx)
    service = DesktopPerceptionService(db=db)
    try:
        obs = await asyncio.to_thread(
            service.observe_active_desktop,
            intent_id=payload.observation_intent_id,
            operator_id=operator_id,
            capture_mode=payload.capture_mode,
            max_ocr_chars=payload.max_ocr_chars,
            requested_classification=payload.requested_classification,
        )
    except CaptureConcurrencyError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    except CaptureCancelledError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return DesktopObserveResponse(
        event_id=obs.event_id,
        capture_mode=obs.capture_mode,
        width=obs.width,
        height=obs.height,
        ocr_engine=obs.ocr_engine,
        ocr_available=obs.ocr_available,
        ocr_confidence=obs.ocr_confidence,
        ocr_confidence_available=obs.ocr_confidence_available,
        character_count=obs.character_count,
        truncated=obs.truncated,
        extracted_text=obs.extracted_text,
        data_classification=obs.data_classification,
        source_provenance=obs.source_provenance,
        raw_buffer_scrubbed=obs.raw_buffer_scrubbed,
    )


@router.post(
    "/desktop/explain",
    response_model=DesktopExplainResponse,
    summary="Capture, extract OCR, compile quarantined context, and explain locally",
)
async def explain_desktop_window(
    payload: DesktopExplainRequest,
    request: Request,
    auth_ctx: AuthorizationContext = Depends(get_authorization_context),
    db: Session = Depends(get_db),
) -> DesktopExplainResponse:
    operator_id = _require_desktop_operator(request, auth_ctx)
    service = DesktopPerceptionService(db=db)
    try:
        res = await service.explain_desktop_observation(
            intent_id=payload.observation_intent_id,
            operator_id=operator_id,
            question=payload.question,
            capture_mode=payload.capture_mode,
            max_ocr_chars=payload.max_ocr_chars,
            requested_classification=payload.requested_classification,
        )
    except CaptureConcurrencyError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    except CaptureCancelledError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return DesktopExplainResponse(
        event_id=res.event_id,
        question=res.question,
        observation_summary=res.observation_summary,
        explanation=res.explanation,
        uncertainty_note=res.uncertainty_note,
        data_classification=res.data_classification,
        provider_used=res.provider_used,
        model_used=res.model_used,
        local_only=res.local_only,
        raw_buffer_scrubbed=res.raw_buffer_scrubbed,
        tools_dispatched=res.tools_dispatched,
        ocr_available=res.ocr_available,
    )
