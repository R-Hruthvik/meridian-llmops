"""Query router: guardrails, retrieval, the agentic query, and SSE streaming.

Split out of :mod:`services.rag_engine.routers.api`. Shared service singletons
and helpers are resolved through the aggregation module at call time via
:class:`LiveRef`, so the test suite's monkeypatches on ``routers.api`` keep
taking effect.
"""

import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors import ProviderNotConfiguredError
from packages.core.models import (
    GuardrailResult,
    QueryRequest,
    QueryResponse,
    ReviewStatus,
    SearchResult,
    ServingProvenance,
    VerificationSummary,
    default_retrieval_top_k,
)
from services.rag_engine.deps import get_db, require_user
from services.rag_engine.routers._state import (
    _is_llm_configured,
    _settings,
    agent_graph_ref,
    index_gate_ref,
    input_guardrails,
    logger,
    retriever_ref,
    tracer_ref,
)
from services.rag_engine.routers.review import review_flagged_chunk_ids

router = APIRouter()

# Resolve shared services/helpers through the aggregation module at call time so
# tests that rebind ``routers.api.<name>`` are honoured.
_index_gate = index_gate_ref
retriever = retriever_ref
tracer = tracer_ref
agent_graph = agent_graph_ref

NOT_CONFIGURED_MESSAGE = ProviderNotConfiguredError.DEFAULT_MESSAGE


def _provider_not_configured_response() -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "error": {
                "code": "provider_not_configured",
                "message": NOT_CONFIGURED_MESSAGE,
                "detail": NOT_CONFIGURED_MESSAGE,
            }
        },
    )


class GuardrailCheckRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=100000)


class GuardrailCheckResult(GuardrailResult):
    """Guardrail result plus which rails actually ran for this check.

    Additive over :class:`GuardrailResult`: existing fields are unchanged,
    so older clients keep working. The check endpoints evaluate input
    rails only, and say so instead of implying input/output coverage.
    """

    rails_checked: list[str] = Field(
        default_factory=list, description="Guardrail rails evaluated for this check"
    )
    mode: Literal["input", "output", "both"] = Field(
        "input", description="Which guardrail side(s) evaluated the text"
    )


def _input_check_result(text: str) -> GuardrailCheckResult:
    result = input_guardrails.evaluate(text)
    return GuardrailCheckResult(
        **result.model_dump(), rails_checked=["input"], mode="input"
    )


@router.get("/v1/guardrails/check", response_model=GuardrailCheckResult, deprecated=True)
async def check_guardrails_get(
    text: str,
    tenant_id: str = Depends(require_user),
):
    """Legacy query-string form; use POST to keep submitted text out of URLs.

    Served here too because the browser reaches the rag engine directly.
    Evaluates the input rails only; the response reports that via
    ``rails_checked``/``mode``.
    """
    return _input_check_result(text)


@router.post("/v1/guardrails/check", response_model=GuardrailCheckResult)
async def check_guardrails_post(
    payload: GuardrailCheckRequest,
    tenant_id: str = Depends(require_user),
):
    """Evaluate text against the input guardrails only.

    The response reports which rails ran (``rails_checked``/``mode``) so
    callers do not mistake this for an input+output evaluation.
    """
    return _input_check_result(payload.text)


class RetrieveRequest(BaseModel):
    """Retrieval-only payload: no LLM call, just ranked chunks.

    ``top_k`` defaults to the configured retrieval default; the remaining
    overrides are optional and validated, and the response reports the
    effective values that were actually used.
    """

    query: str = Field(..., min_length=1, description="Search query")

    @field_validator("query", mode="before")
    @classmethod
    def _strip_query(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value
    top_k: int = Field(
        default_factory=default_retrieval_top_k,
        ge=1,
        le=20,
        description="Number of chunks to return",
    )
    debug: bool = Field(False, description="Include per-stage score detail")
    session_id: str | None = Field(None, description="Session ID for conversation grouping")
    expand: bool | None = Field(
        None, description="Expand results with adjacent chunks (default: off)"
    )
    adjacent_window: int | None = Field(
        None,
        ge=1,
        le=5,
        description="Adjacent chunk window when expanding (default: 1)",
    )
    rerank: bool | None = Field(
        None, description="Force reranking on or off; default follows the configured reranker"
    )
    min_dense_score: float | None = Field(
        None,
        ge=0.0,
        le=1.0,
        description="Dense score floor; chunks with a dense score below it are "
        "excluded (default: configured floor, 0 disables)",
    )


@router.post("/v1/retrieve")
async def retrieve_endpoint(
    payload: RetrieveRequest,
    request: Request,
    tenant_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Runs hybrid retrieval only (dense + BM25 + RRF) and returns ranked chunks.

    The primary debugging tool: inspect which chunks would reach the LLM,
    with per-stage scores and stage timings, before involving generation.
    The response's ``params`` block echoes the effective configuration used for
    this request: top_k, pool, rrf_k, min_dense_score, rerank, review_penalty,
    expand_adjacent and adjacent_window.
    """
    blocked = _index_gate(request)
    if blocked is not None:
        return blocked
    if payload.adjacent_window is not None and not payload.expand:
        raise HTTPException(
            status_code=422,
            detail="adjacent_window requires expand=true",
        )
    flagged_chunk_ids = await _review_flags(db, tenant_id)
    overrides: dict[str, Any] = {}
    if payload.expand is not None:
        overrides["expand_adjacent"] = payload.expand
    if payload.adjacent_window is not None:
        overrides["adjacent_window"] = payload.adjacent_window
    if payload.rerank is not None:
        overrides["rerank"] = payload.rerank
    effective_min_dense_score = (
        payload.min_dense_score
        if payload.min_dense_score is not None
        else _settings.min_dense_score
    )
    overrides["min_dense_score"] = effective_min_dense_score
    result = retriever.retrieve(
        payload.query,
        top_k=payload.top_k,
        tenant_id=tenant_id,
        debug=payload.debug,
        flagged_chunk_ids=flagged_chunk_ids,
        session_id=payload.session_id,
        **overrides,
    )
    params = {**result.params, "min_dense_score": effective_min_dense_score}
    return {
        "query": result.query,
        "top_k": result.top_k,
        "chunks": [ranked.to_dict() for ranked in result.chunks],
        "timings_ms": result.timings_ms,
        "params": params,
    }


def _sse_event(event: str, data: dict[str, Any]) -> str:
    """Encode one Server-Sent Events frame with a named event and JSON payload."""
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


async def _review_flags(db: AsyncSession, tenant_id: str) -> set[str]:
    """Best-effort review-flag lookup; a review store that is not ready must not break retrieval."""
    try:
        return await review_flagged_chunk_ids(db, tenant_id)
    except Exception as error:  # noqa: BLE001 - retrieval proceeds unpenalized when the review store is down
        logger.warning(
            "Review-flag lookup failed; retrieving without penalties (%s)", type(error).__name__
        )
        return set()


class _FinalizedQueryResult(tuple):
    """Carrier for :func:`_finalize_query_result` output."""

    final_answer: Any
    answer: Any
    verification: Any
    final_state: dict[str, Any]

    def __new__(
        cls, final_answer: Any, verification: Any, final_state: dict[str, Any] | None = None
    ):
        obj = super().__new__(cls, (final_answer, verification))
        obj.final_answer = final_answer
        obj.answer = final_answer
        obj.verification = verification
        obj.final_state = final_state if final_state is not None else {}
        return obj

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            if key in ("final_answer", "answer"):
                return self[0]
            if key == "verification":
                return self[1]
            if key == "final_state":
                return self.final_state
            if isinstance(self.final_state, dict) and key in self.final_state:
                return self.final_state[key]
            raise KeyError(key)
        return super().__getitem__(key)


def _resolve_output_guardrails(candidate: Any) -> Any:
    guardrails = candidate
    if guardrails is not None and not hasattr(guardrails, "evaluate"):
        guardrails = None
    if guardrails is None:
        guardrails = globals().get("output_guardrails")
    if guardrails is None or not hasattr(guardrails, "evaluate"):
        try:
            from services.rag_engine.routers import _state as _state_mod

            guardrails = getattr(_state_mod, "output_guardrails", None)
        except Exception:  # noqa: BLE001
            guardrails = None
    if guardrails is None or not hasattr(guardrails, "evaluate"):
        try:
            import sys

            api_mod = sys.modules.get("services.rag_engine.routers.api")
            if api_mod is not None:
                guardrails = getattr(api_mod, "output_guardrails", None)
        except Exception:  # noqa: BLE001
            guardrails = None
    return guardrails


_CARD_TAIL_WINDOW = 64
_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
_TRAILING_TOKEN_RE = re.compile(r"\S+$")
_CARD_TAIL_RE = re.compile(r"\d[\d\s-]*$")
_POLICY_WORDS: list[list[str]] | None = None


def _policy_words() -> list[list[str]]:
    """Prohibited phrases as plain word lists, derived from the output-rail patterns."""
    global _POLICY_WORDS
    if _POLICY_WORDS is None:
        from services.gateway.guardrails.output_rails import PROHIBITED_PHRASES

        _POLICY_WORDS = [
            re.sub(r"\(\?i\)|\\s\+", " ", pattern).strip().lower().split()
            for pattern in PROHIBITED_PHRASES
        ]
    return _POLICY_WORDS


def _stream_holdback(text: str) -> int:
    """Length of the tail of ``text`` that may still complete a policy or PII match.

    Holds the trailing non-whitespace token (and any trailing digit/separator run,
    since card numbers may use spaces) until a boundary arrives, plus any word
    suffix that is still a prefix of a prohibited phrase. This makes split tokens,
    split PII, and split phrases safe without relying on token-specific partial regexes.
    """
    hold = 0
    if text and not text[-1].isspace():
        token_match = _TRAILING_TOKEN_RE.search(text)
        if token_match:
            hold = max(hold, len(text) - token_match.start())
    card_tail = text[-_CARD_TAIL_WINDOW:]
    card_match = _CARD_TAIL_RE.search(card_tail)
    if card_match:
        card_start = len(text) - len(card_tail) + card_match.start()
        hold = max(hold, len(text) - card_start)

    words = [(match.group().lower(), match.start()) for match in _WORD_RE.finditer(text)]
    if words:
        for phrase in _policy_words():
            for matched in range(1, min(len(phrase), len(words)) + 1):
                start_index = len(words) - matched
                if any(
                    words[start_index + offset][0] != phrase[offset]
                    for offset in range(matched - 1)
                ):
                    continue
                if not phrase[matched - 1].startswith(words[-1][0]):
                    continue
                hold = max(hold, len(text) - words[start_index][1])
    return hold


class _StreamingOutputScreen:
    """Screens streamed deltas with a bounded carry so split matches cannot leak."""

    def __init__(self, guardrails: Any):
        self._guardrails = guardrails
        self._carry = ""
        self._blocked = False

    def feed(self, delta: str) -> list[str]:
        if self._blocked:
            return []
        combined = self._carry + delta
        result = self._guardrails.evaluate(combined)
        if not result.allowed:
            self._blocked = True
            self._carry = ""
            return [result.sanitized_text]
        hold = _stream_holdback(combined)
        if hold >= len(combined):
            self._carry = combined
            return []
        emit = combined[: len(combined) - hold] if hold else combined
        self._carry = combined[len(combined) - hold :] if hold else ""
        if not emit:
            return []
        sanitized = self._guardrails.evaluate(emit).sanitized_text
        return [sanitized] if sanitized else []

    def flush(self) -> list[str]:
        if self._blocked or not self._carry:
            return []
        pending, self._carry = self._carry, ""
        sanitized = self._guardrails.evaluate(pending).sanitized_text
        return [sanitized] if sanitized else []


def _finalize_query_result(
    final_state: dict[str, Any],
    output_guardrails_enabled: bool = True,
    output_guardrails: Any = None,
    raw_answer_override: Any = None,
) -> _FinalizedQueryResult:
    """Apply output guardrails and compute the verification summary."""
    if not isinstance(final_state, dict):
        final_state = {}
    guardrails = _resolve_output_guardrails(output_guardrails)
    raw_answer = (
        raw_answer_override
        if isinstance(raw_answer_override, str)
        else final_state.get("draft_answer", "")
    )
    if output_guardrails_enabled and not final_state.get("is_refusal", False):
        out_result = guardrails.evaluate(raw_answer)
        final_answer = out_result.sanitized_text
        if not out_result.allowed:
            final_state["answer_status"] = "refused"
            final_state["is_refusal"] = True
            final_state["verification_result"] = VerificationSummary(
                status="unchecked", scope="unchecked"
            )
    else:
        final_answer = raw_answer

    verification_result = final_state.get("verification_result")
    verification = VerificationSummary.model_validate(
        verification_result.model_dump() if verification_result is not None else {}
    )
    if output_guardrails_enabled and guardrails is not None:
        verification = _sanitize_verification(verification, guardrails)
    return _FinalizedQueryResult(final_answer, verification, final_state)


def _sanitize_verification(
    verification: VerificationSummary, guardrails: Any
) -> VerificationSummary:
    """Mask echoed answer text in the verification summary with the same output rails."""
    for field in ("uncited_claims", "unsupported_claims", "contradictions", "numeric_mismatches"):
        values = getattr(verification, field)
        if values:
            setattr(verification, field, [guardrails.evaluate(v).sanitized_text for v in values])
    if verification.details:
        verification.details = guardrails.evaluate(verification.details).sanitized_text
    return verification


def _dedupe_search_results(chunks: list[SearchResult]) -> list[SearchResult]:
    """Dedupe response chunks by chunk_id, preserving first occurrence."""
    seen: set[str] = set()
    unique: list[SearchResult] = []
    for chunk in chunks:
        if chunk.chunk_id:
            if chunk.chunk_id in seen:
                continue
            seen.add(chunk.chunk_id)
        unique.append(chunk)
    return unique


def _build_query_response(
    *,
    query: str,
    final_answer: Any,
    final_state: dict[str, Any],
    verification: VerificationSummary,
    chunks_data: list[SearchResult],
    flagged_chunk_ids: set[str],
    request_id: str,
    trace_id: str | None,
    elapsed_ms: float,
) -> QueryResponse:
    """Build the full QueryResponse payload shared by streaming and non-streaming routes."""
    timings_ms = dict(final_state.get("timings_ms") or {})
    timings_ms["total"] = elapsed_ms
    provider_value = final_state.get("serving_provider")
    model_value = final_state.get("serving_model")
    if final_state.get("is_refusal", False):
        provider_value, model_value = None, None
    llm_served = bool(provider_value and model_value)
    retry_warnings = list(dict.fromkeys(final_state.get("retry_warnings") or []))
    degraded_reason: str | None = final_state.get("generation_error") or (
        "; ".join(retry_warnings) if retry_warnings else None
    )
    chunks_data = _dedupe_search_results(chunks_data)
    return QueryResponse(
        query=query,
        answer=final_answer,
        source_chunks=chunks_data,
        entities=final_state.get("entities", []),
        cycle_count=final_state.get("cycle_count", 1),
        verified=verification.status == "supported",
        refusal=final_state.get("is_refusal", False),
        execution_time_ms=elapsed_ms,
        serving_provider=provider_value,
        serving_model=model_value,
        serving=ServingProvenance(
            provider=provider_value,
            model=model_value,
            fresh=llm_served,
        ),
        degraded_reason=degraded_reason,
        retry_warnings=retry_warnings,
        answer_status=final_state.get("answer_status", "answered"),
        verification=verification,
        debug=final_state.get("debug", {}),
        sources=chunks_data,
        request_id=request_id,
        trace_id=trace_id,
        review_status=ReviewStatus(flagged_chunk_ids=sorted(flagged_chunk_ids)),
        provider=provider_value,
        model=model_value,
        timings_ms=timings_ms,
        usage=final_state.get("usage"),
    )


@router.post("/v1/query", response_model=QueryResponse)
async def query_endpoint(
    req: QueryRequest,
    request: Request,
    tenant_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Executes the self-healing Agentic RAG pipeline with guardrails and tracing."""
    blocked = _index_gate(request)
    if blocked is not None:
        return blocked
    if not _is_llm_configured():
        return _provider_not_configured_response()
    start_time = time.perf_counter()
    request_id = str(uuid.uuid4())
    trace_ctx = tracer.trace(name="rag-query-pipeline", tenant_id=tenant_id, query=req.query)
    client_guardrails_enabled = not (
        req.enforce_guardrails is False and _settings.allow_client_disable_guardrails
    )
    input_guardrails_enabled = _settings.enable_input_guardrails and client_guardrails_enabled
    output_guardrails_enabled = _settings.enable_output_guardrails and client_guardrails_enabled

    with trace_ctx as trace:
        # 1. Input Guardrails
        if input_guardrails_enabled:
            with trace.span("input-guardrails") as span:
                guard_result = input_guardrails.evaluate(req.query)
                span.set_attribute("allowed", guard_result.allowed)
                if not guard_result.allowed:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Prompt injection detected: {', '.join(guard_result.policy_violations)}",
                    )
                sanitized_query = guard_result.sanitized_text
        else:
            sanitized_query = req.query

        # 2. LangGraph Agent Execution
        with trace.span("langgraph-cyclic-agent") as span:
            flagged_chunk_ids = await _review_flags(db, tenant_id)
            initial_state: dict[str, Any] = {
                "query": sanitized_query,
                "current_search_query": sanitized_query,
                "retrieved_chunks": [],
                "entities": [],
                "draft_answer": "",
                "cycle_count": 0,
                "max_cycles": req.max_cycles,
                "is_refusal": False,
                "tenant_id": tenant_id,
                "flagged_chunk_ids": sorted(flagged_chunk_ids),
                "answer_status": "answered",
                "verification_result": None,
                "timings_ms": {},
                "request_id": request_id,
                "serving_provider": None,
                "serving_model": None,
                "usage": None,
                "debug": {},
                "retry_warnings": [],
                "llm_reformulation_failed": False,
                "session_id": req.session_id,
            }
            final_state = await agent_graph.ainvoke(
                initial_state,
                config={"configurable": {"top_k": req.top_k, "token_sink": None}},
            )
            span.set_attribute("cycle_count", final_state["cycle_count"])
            verification_result = final_state.get("verification_result")
            span.set_attribute(
                "verification_status",
                verification_result.status if verification_result else "unchecked",
            )

        # 3. Output Guardrails
        with trace.span("output-guardrails") as span:
            finalized = _finalize_query_result(final_state, output_guardrails_enabled)
            final_answer = finalized.final_answer
            verification = finalized.verification
            span.set_attribute("allowed", not final_state.get("is_refusal", False))

    elapsed_ms = (time.perf_counter() - start_time) * 1000
    chunks_data = [
        SearchResult.model_validate(chunk) for chunk in final_state.get("retrieved_chunks", [])
    ]
    flagged_chunk_ids = flagged_chunk_ids & {
        chunk.chunk_id for chunk in chunks_data
    }
    logger.info("RAG query completed", extra={"request_id": request_id, "trace_id": trace.id})
    return _build_query_response(
        query=req.query,
        final_answer=final_answer,
        final_state=final_state,
        verification=verification,
        chunks_data=chunks_data,
        flagged_chunk_ids=flagged_chunk_ids,
        request_id=request_id,
        trace_id=trace.id,
        elapsed_ms=elapsed_ms,
    )


async def _stream_query_response(
    req: QueryRequest,
    tenant_id: str,
    sanitized_query: str,
    request_id: str,
    output_guardrails_enabled: bool,
    flagged_chunk_ids: set[str] | None = None,
    request: Request | None = None,
) -> AsyncIterator[str]:
    """Yield SSE frames for one agentic RAG pipeline run.

    The graph runs concurrently with a pump that forwards generation deltas, so
    ``token`` frames are emitted as the provider produces them: the first token
    no longer waits for generation or verification to finish. ``retrieval_complete``
    is gated ahead of the first token frame. If the graph raises, an ``error``
    frame precedes ``done`` so the stream always terminates cleanly.
    """
    start_time = time.perf_counter()
    initial_state: dict[str, Any] = {
        "query": sanitized_query,
        "current_search_query": sanitized_query,
        "retrieved_chunks": [],
        "entities": [],
        "draft_answer": "",
        "cycle_count": 0,
        "max_cycles": req.max_cycles,
        "is_refusal": False,
        "tenant_id": tenant_id,
        "flagged_chunk_ids": sorted(flagged_chunk_ids or set()),
        "answer_status": "answered",
        "verification_result": None,
        "timings_ms": {},
        "request_id": request_id,
        "serving_provider": None,
        "serving_model": None,
        "usage": None,
        "debug": {},
        "retry_warnings": [],
        "llm_reformulation_failed": False,
        "session_id": req.session_id,
    }
    events: asyncio.Queue[Any] = asyncio.Queue()
    token_sink: asyncio.Queue[Any] = asyncio.Queue()
    retrieval_ready = asyncio.Event()
    outcome: dict[str, Any] = {"final_state": {}, "error": None}

    screen: _StreamingOutputScreen | None = None
    if output_guardrails_enabled:
        guardrails = _resolve_output_guardrails(None)
        if guardrails is None:
            error_payload = {"code": "stream_error", "message": "Output guardrails unavailable."}
            yield _sse_event("error", error_payload)
            return
        screen = _StreamingOutputScreen(guardrails)

    async def pump_tokens() -> None:
        try:
            await retrieval_ready.wait()
            while True:
                delta = await token_sink.get()
                if delta is None:
                    if screen is not None:
                        for piece in screen.flush():
                            await events.put(_sse_event("token", {"delta": piece}))
                    return
                pieces = screen.feed(delta) if screen is not None else [delta]
                for piece in pieces:
                    await events.put(_sse_event("token", {"delta": piece}))
        except Exception as exc:  # noqa: BLE001 - surfaced to the client as an error frame
            outcome["error"] = outcome["error"] or exc

    async def run_graph() -> None:
        final_state: dict[str, Any] = {}
        try:
            await events.put(_sse_event("stage", {"name": "retrieving", "status": "started"}))
            async for update in agent_graph.astream(
                initial_state,
                config={"configurable": {"top_k": req.top_k, "token_sink": token_sink}},
                stream_mode="updates",
            ):
                for node_name, node_update in update.items():
                    if node_update:
                        final_state.update(node_update)
                    if node_name == "retrieve":
                        chunks = (node_update or {}).get("retrieved_chunks", [])
                        retrieval_ready.set()
                        await events.put(
                            _sse_event(
                                "retrieval_complete",
                                {
                                    "chunk_ids": [chunk.chunk_id for chunk in chunks],
                                    "timings_ms": (node_update or {}).get("timings_ms", {}),
                                },
                            )
                        )
                        await events.put(
                            _sse_event(
                                "stage",
                                {
                                    "name": "retrieving",
                                    "status": "complete",
                                    "timings_ms": (node_update or {}).get("timings_ms", {}),
                                },
                            )
                        )
                        await events.put(_sse_event("stage", {"name": "generating", "status": "started"}))
                    elif node_name == "generate":
                        await events.put(
                            _sse_event(
                                "stage",
                                {
                                    "name": "generating",
                                    "status": "complete",
                                    "timings_ms": (node_update or {}).get("timings_ms", {}),
                                },
                            )
                        )
                        await events.put(_sse_event("stage", {"name": "verifying", "status": "started"}))
                    elif node_name == "verify":
                        await events.put(
                            _sse_event(
                                "stage",
                                {
                                    "name": "verifying",
                                    "status": "complete",
                                    "timings_ms": (node_update or {}).get("timings_ms", {}),
                                },
                            )
                        )
        except Exception as exc:  # noqa: BLE001 - surfaced to the client as an error frame
            outcome["error"] = outcome["error"] or exc
        finally:
            # Always unblock the pump and flush its remaining frames, even on failure.
            retrieval_ready.set()
            token_sink.put_nowait(None)
        outcome["final_state"] = final_state
        try:
            await pump_task
        finally:
            # Always wake the event loop reader so a pump failure cannot hang the stream.
            events.put_nowait(None)

    pump_task = asyncio.create_task(pump_tokens())
    graph_task = asyncio.create_task(run_graph())
    try:
        while True:
            if request is not None and await request.is_disconnected():
                break
            item = await events.get()
            if item is None:
                break
            yield item
    finally:
        for task in (graph_task, pump_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(graph_task, pump_task, return_exceptions=True)

    final_state = outcome["final_state"]
    error = outcome["error"]
    if error is not None:
        logger.warning("Query stream failed: %s", error, exc_info=error)
        error_payload = {"code": "stream_error", "message": str(error) or "Query stream failed."}
        yield _sse_event("error", error_payload)
        return

    finalized = _finalize_query_result(final_state, output_guardrails_enabled)
    final_answer = finalized.final_answer
    verification = finalized.verification
    yield _sse_event(
        "verification_complete",
        {
            "status": verification.status,
            "citations": [chunk.chunk_id for chunk in final_state.get("retrieved_chunks", [])],
        },
    )
    elapsed_ms = (time.perf_counter() - start_time) * 1000
    chunks_data = [
        SearchResult.model_validate(chunk) for chunk in final_state.get("retrieved_chunks", [])
    ]
    flagged = set(flagged_chunk_ids or set()) & {chunk.chunk_id for chunk in chunks_data}
    payload = _build_query_response(
        query=req.query,
        final_answer=final_answer,
        final_state=final_state,
        verification=verification,
        chunks_data=chunks_data,
        flagged_chunk_ids=flagged,
        request_id=request_id,
        trace_id=None,
        elapsed_ms=elapsed_ms,
    ).model_dump(mode="json", fallback=str)
    yield _sse_event("done", payload)


@router.post("/v1/query/stream")
async def query_stream_endpoint(
    req: QueryRequest,
    request: Request,
    tenant_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Streams the agentic RAG pipeline as Server-Sent Events.

    Emits ``retrieval_complete``, ``token``, ``verification_complete``, and
    ``done`` frames. See :func:`_stream_query_response` for what is streamed
    live versus delivered once generation completes.
    """
    blocked = _index_gate(request)
    if blocked is not None:
        return blocked
    if not _is_llm_configured():
        return _provider_not_configured_response()
    client_guardrails_enabled = not (
        req.enforce_guardrails is False and _settings.allow_client_disable_guardrails
    )
    input_guardrails_enabled = _settings.enable_input_guardrails and client_guardrails_enabled
    output_guardrails_enabled = _settings.enable_output_guardrails and client_guardrails_enabled

    sanitized_query = req.query
    if input_guardrails_enabled:
        guard_result = input_guardrails.evaluate(req.query)
        if not guard_result.allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Prompt injection detected: {', '.join(guard_result.policy_violations)}",
            )
        sanitized_query = guard_result.sanitized_text

    request_id = str(uuid.uuid4())
    flagged_chunk_ids = await _review_flags(db, tenant_id)
    await db.close()
    return StreamingResponse(
        _stream_query_response(
            req=req,
            tenant_id=tenant_id,
            sanitized_query=sanitized_query,
            request_id=request_id,
            output_guardrails_enabled=output_guardrails_enabled,
            flagged_chunk_ids=flagged_chunk_ids,
            request=request,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
