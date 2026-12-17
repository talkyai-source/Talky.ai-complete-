"""
Assistant WebSocket Endpoint
Real-time chat interface for the AI assistant.
Following official FastAPI WebSocket patterns.
"""
import asyncio
import logging
import json
import os
import uuid
from typing import Optional
from datetime import datetime

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Depends, Query, HTTPException
from fastapi.encoders import jsonable_encoder
from app.core.postgres_adapter import Client

from app.api.v1.dependencies import CurrentUser, get_current_user, get_db_client
from app.api.v1.validation import pagination_offset
from app.core.db_utils import acquire_with_tenant
from app.core.security.principal import (
    PrincipalUnavailable, load_session_principal, assistant_session_context, check_assistant_session,
)
from app.core.security.assistant_session_watch import AssistantSessionWatch
from app.core.security.assistant_runtime import AssistantRuntime, owned_stream, runtime_context
from app.core.config import get_settings
from app.core.jwt_security import JWTValidationError, decode_and_validate_token
from app.infrastructure.assistant.agent import assistant_graph, AgentState
from app.infrastructure.assistant.model_config import get_tenant_assistant_model
from app.infrastructure.assistant.proposals import (
    async_store_proposal as store_proposal,
    get_proposal,
    async_pop_proposal as pop_proposal,
    async_clear_proposal as clear_proposal,
)

from app.services.action_execution import find_owned_action_receipt, public_action_receipt

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/assistant", tags=["Assistant"])


def proposal_receipt_result(proposal_id, receipt=None):
    """A read-only saved outcome; missing evidence never invites another send."""
    if receipt is None:
        return {"type": "proposal_result", "proposal_id": proposal_id, "applied": False,
                "action_id": None, "status": "unavailable", "confirmation_allowed": False,
                "receipt": {}, "error": "No durable outcome is available yet. Check this request again or ask support to review it; do not submit a replacement action."}
    return {"type": "proposal_result", "proposal_id": proposal_id,
            "applied": receipt.get("success") is True and receipt.get("confirmation_allowed") is True, "action_id": receipt.get("action_id"),
            "status": receipt.get("status", "unknown"),
            "confirmation_allowed": receipt.get("confirmation_allowed") is True,
            "receipt": receipt.get("receipt") or {}, "error": receipt.get("error")}


def proposal_apply_result(proposal_id, proposal, result):
    applied = (isinstance(result, dict) and
               (result.get("applied") is True or result.get("success") is True) and not result.get("error"))
    error = (result.get("error") or result.get("message")) if isinstance(result, dict) and not applied else None
    outcome = {"type": "proposal_result", "proposal_id": proposal_id,
               "applied": applied, "changes": proposal["changes"], "campaigns": proposal["campaigns"],
               "action_id": None, "status": "completed" if applied else (result.get("status", "failed") if isinstance(result, dict) else "unknown"),
               "confirmation_allowed": applied, "receipt": {},
               "error": None if applied else (error or "Could not apply the changes.")}
    if isinstance(result, dict) and result.get("action_id"):
        saved = public_action_receipt({"id": result["action_id"], "type": proposal["tool"],
            "status": ("scheduled" if result.get("status") == "scheduled" else "completed") if applied
                else result.get("status", "unknown"), "output_data": result})
        outcome.update(proposal_receipt_result(proposal_id, saved))
    notice = result.get("notice") if isinstance(result, dict) else None
    if outcome.get("applied") and isinstance(notice, str) and notice.strip():
        outcome["notice"] = notice.strip()[:600]
    return outcome


def proposal_outcome_note(outcome):
    if outcome.get("applied"):
        notice = outcome.get("notice")
        tail = f" {notice}" if isinstance(notice, str) and notice else ""
        if outcome.get("receipt", {}).get("provider_status") in {"accepted", "provider_accepted"}:
            return "The provider accepted the request. Delivery is not confirmed." + tail
        return "Applied the proposed changes." + tail
    return outcome.get("error") or "The outcome is unconfirmed. Check the saved request before repeating it."


async def _proposal_status(db_client, tenant_id, user_id, proposal_id):
    try:
        receipt = await find_owned_action_receipt(db_client, tenant_id=tenant_id, user_id=user_id,
                                            proposal_id=proposal_id)
    except Exception:
        receipt = None
    return proposal_receipt_result(proposal_id, receipt)


# =============================================================================
# CONNECTION MANAGER (Official FastAPI Pattern)
# =============================================================================

class ConnectionManager:
    """
    Manages WebSocket connections following FastAPI official documentation.
    https://fastapi.tiangolo.com/advanced/websockets/#handling-disconnections-and-multiple-clients
    """
    
    def __init__(self):
        self.active_connections: dict[str, WebSocket] = {}
    
    async def connect(self, websocket: WebSocket, connection_id: str):
        """Accept WebSocket connection and store it."""
        await websocket.accept()
        self.active_connections[connection_id] = websocket
        logger.info(f"WebSocket connected: {connection_id}")
    
    def disconnect(self, connection_id: str):
        """Remove a connection from active connections."""
        if connection_id in self.active_connections:
            del self.active_connections[connection_id]
            logger.info(f"WebSocket disconnected: {connection_id}")
    
    async def send_json(self, connection_id: str, data: dict) -> bool:
        """
        Send JSON data to a specific connection.
        
        Returns True if send was successful, False if connection was closed.
        Handles WebSocketDisconnect and RuntimeError gracefully.
        """
        if connection_id not in self.active_connections:
            return False
        
        try:
            await self.active_connections[connection_id].send_json(jsonable_encoder(data))
            return True
        except WebSocketDisconnect:
            # Client disconnected - remove from active connections
            logger.debug(f"Connection {connection_id} already disconnected during send")
            self.disconnect(connection_id)
            return False
        except RuntimeError as e:
            # "Cannot call 'send' once a close message has been sent"
            if "close message" in str(e):
                logger.debug(f"Connection {connection_id} already closed: {e}")
                self.disconnect(connection_id)
                return False
            raise  # Re-raise other RuntimeErrors
        except Exception as e:
            # Handle any other unexpected send errors
            logger.warning(f"Unexpected error sending to {connection_id}: {e}")
            self.disconnect(connection_id)
            return False


manager = ConnectionManager()


def _first_row(data):
    """Normalize PostgREST-style responses across list and single-object shapes."""
    if isinstance(data, list):
        return data[0] if data else None
    if isinstance(data, dict):
        return data
    return None


# =============================================================================
# WEBSOCKET ENDPOINT (Official FastAPI Pattern)
# =============================================================================

def _read_cookie_token(websocket: WebSocket) -> Optional[str]:
    """
    AH-Phase-F2: read the talky_at HttpOnly cookie from the WebSocket
    handshake. Browsers send cookies for the WS destination origin
    (api.talkleeai.com) on the handshake automatically, the same way
    they do for fetch. Path-scoped to /api/v1, which covers the WS
    endpoint at /api/v1/assistant/chat, so the cookie is present
    when the user has an active REST session.

    Returns the cookie value or None.
    """
    raw = websocket.cookies.get("talky_at")
    if not raw:
        return None
    stripped = raw.strip()
    return stripped or None


async def _resolve_ws_token(websocket: WebSocket, url_token: Optional[str]) -> Optional[str]:
    """
    Resolve the auth token without exposing it in the WebSocket URL.

    Priority order:
      1. `talky_at` HttpOnly cookie  — preferred. Same auth surface as
         REST endpoints, no JS-readable token.
      2. First-message {"type":"auth","token":"…"}  — frame fallback for
         clients that can't carry cookies (admin frontend, native
         shells). 5-second wait after accept().

    The `?token=` URL-query backwards-compat from Phase A was cut on
    2026-05-21 (vuln-fix sprint). 24h soak completed; the deprecation
    WARN line `assistant_ws: deprecated ?token= URL query used`
    appeared only in synthetic tests during that window. The
    `url_token` parameter is still on the signature so we can log
    attempts that still try to use the old form.
    """
    cookie_token = _read_cookie_token(websocket)
    if cookie_token:
        return cookie_token

    if url_token:
        logger.warning(
            "assistant_ws: rejected ?token= URL query — that path was "
            "cut on 2026-05-21; client must use cookie or first-message auth"
        )
        # Do NOT return the url_token. Fall through so the missing-auth
        # close path runs and the client sees a 1008 — that surfaces the
        # problem instead of silently letting old clients keep working.

    try:
        first_frame = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
    except asyncio.TimeoutError:
        logger.info("assistant_ws: client did not send auth frame within 5s")
        return None
    except WebSocketDisconnect:
        return None
    except Exception as e:
        logger.info("assistant_ws: failed to parse first frame: %s", e)
        return None

    if not isinstance(first_frame, dict):
        return None
    if first_frame.get("type") != "auth":
        return None
    token = first_frame.get("token")
    if not isinstance(token, str) or not token.strip():
        return None
    return token


def _is_origin_allowed(websocket: WebSocket) -> bool:
    """
    Check the WebSocket Origin header against the same allowed_origins
    list the REST CORS middleware uses. Without this check, any
    cross-origin browser tab can open a WS to our backend with the
    user's cookies (the talky_at HttpOnly cookie travels on WS just
    like it does on fetch) and gain agent-tool access.

    Origin is sent by all spec-compliant browsers on WebSocket
    handshakes. Non-browser clients (curl, wscat) typically omit it;
    those are treated as allowed because they're the operational /
    debugging path and don't carry browser cookies.
    """
    origin = websocket.headers.get("origin")
    if not origin:
        return True  # non-browser client; no cross-origin cookie risk
    settings = get_settings()
    allowed = settings.allowed_origins
    return origin in allowed


@router.websocket("/chat")
async def assistant_chat(
    websocket: WebSocket,
    token: Optional[str] = Query(None, description="DEPRECATED — send {type:auth,token} as first frame instead. Removed after 2026-05-21 soak."),
    conversation_id: Optional[str] = Query(None, description="Existing conversation ID")
):
    """
    WebSocket endpoint for assistant chat.

    Authentication flow (Phase A hardening, 2026-05-20):

    1. Browser handshake must carry an Origin in the configured CORS
       allow-list. Cross-origin attempts close with code 1008.
    2. Server accepts the upgrade, then waits up to 5 seconds for the
       client to send `{"type":"auth","token":"<JWT>"}`.
    3. Token is verified through `decode_and_validate_token` — the
       same path REST endpoints use. The previous Supabase
       `db_client.auth.get_user(token)` path could drift from the
       REST verification (claims, blacklist, MFA enforcement) and
       become a backdoor.

    Message Format (Client -> Server):
        {"type":"auth","token":"<JWT>"}        — once, immediately after onopen
        {"type":"user_message","content":"…"}  — subsequent chat
        {"type":"ping"}                        — keepalive

    Message Format (Server -> Client):
        {"type":"connected","conversation_id":"…","message":"…"}
        {"type":"assistant_message","content":"…"}
        {"type":"assistant_typing","content":bool}
        {"type":"error","content":"…"}
    """
    connection_id = str(uuid.uuid4())

    # STEP 0: Reject cross-origin upgrades BEFORE accepting.
    if not _is_origin_allowed(websocket):
        origin = websocket.headers.get("origin")
        logger.warning("assistant_ws: rejecting cross-origin upgrade from %r", origin)
        await websocket.close(code=1008, reason="Origin not allowed")
        return

    # STEP 1: Accept WebSocket connection (per FastAPI docs)
    await manager.connect(websocket, connection_id)
    identity_context = None
    authority_watch = None
    runtime = None
    runtime_token = None

    try:
        # STEP 2: Resolve auth token (first-message preferred, ?token= fallback for 24h soak)
        resolved_token = await _resolve_ws_token(websocket, token)
        if not resolved_token:
            await manager.send_json(connection_id, {
                "type": "error",
                "content": "Authentication required. Send {type:'auth',token:'<JWT>'} as the first message."
            })
            await websocket.close(code=1008, reason="Missing auth")
            return

        # STEP 3: Verify the token through the same path REST endpoints use.
        try:
            payload = decode_and_validate_token(resolved_token)
        except JWTValidationError as jwt_err:
            logger.info("assistant_ws: token verification failed: %s", jwt_err.detail)
            await manager.send_json(connection_id, {
                "type": "error",
                "content": "Invalid or expired token. Please sign in again."
            })
            await websocket.close(code=1008, reason="Invalid token")
            return

        user_id = payload.get("sub")
        if not isinstance(user_id, str) or not user_id.strip():
            await manager.send_json(connection_id, {
                "type": "error",
                "content": "Invalid token: missing subject."
            })
            await websocket.close(code=1008, reason="Invalid token")
            return
        user_id = str(user_id)

        # STEP 4: Resolve the tenant. No tenant context exists yet on a WS, so
        # this MUST NOT go through the tenant-scoped .table() adapter: under
        # forced RLS that query runs as the nil tenant and the user's own
        # profile is invisible (every socket closed here 2026-08-30 → 09-08).
        db_client = get_db_client()
        try:
            async with acquire_with_tenant(db_client.pool, None) as conn:
                principal = await load_session_principal(conn, payload)
            tenant_id = principal["tenant_id"]
        except PrincipalUnavailable:
            await manager.send_json(connection_id, {"type": "error", "content": "Your account access or login session has ended. Please sign in again."})
            await websocket.close(code=1008, reason="Session unavailable")
            return
        except Exception as profile_err:
            logger.error("assistant_ws: profile lookup failed: %s", profile_err)
            await manager.send_json(connection_id, {
                "type": "error",
                "content": "The assistant is temporarily unavailable. Please try again."
            })
            await websocket.close(code=1011, reason="Profile lookup failed")
            return

        if not tenant_id:
            logger.warning("assistant_ws: no tenant profile for user %s", user_id)
            await manager.send_json(connection_id, {
                "type": "error",
                "content": "User profile not found."
            })
            await websocket.close(code=1008, reason="No tenant")
            return

        # Legal acceptance (switch off: no read, no change). The start_campaign
        # tool places real calls, so a user who has not accepted gets no chat.
        from types import SimpleNamespace
        from app.core.security.legal_gate import acceptance_missing
        try:
            legal_missing = await acceptance_missing(SimpleNamespace(
                id=user_id, tenant_id=tenant_id, role=principal.get("role")), db_client.pool)
        except Exception as legal_err:
            logger.error("assistant_ws: legal acceptance lookup failed type=%s", type(legal_err).__name__)
            await websocket.close(code=1011, reason="Account verification unavailable")
            return
        if legal_missing:
            await manager.send_json(connection_id, {
                "type": "error", "code": "legal_acceptance_required",
                "content": "Accept the current Terms and Privacy Policy to continue."})
            await websocket.close(code=1008, reason="legal_acceptance_required")
            return

        identity_context = assistant_session_context.set({
            "sub": user_id, "sid": payload["sid"], "tenant_id": tenant_id,
        })
        try:
            runtime = await AssistantRuntime.register(db_client.pool,
                assistant_session_context.get(), endpoint_kind="chat")
        except Exception as exc:
            await websocket.close(code=1008 if isinstance(exc, PrincipalUnavailable) else 1011,
                                  reason="Session unavailable")
            return
        runtime_token = runtime_context.set(runtime)
        authority_watch = AssistantSessionWatch(websocket, db_client.pool,
                                               assistant_session_context.get())

        async def require_current_socket():
            try:
                await check_assistant_session(db_client.pool, user_id, tenant_id)
            except Exception:
                await manager.send_json(connection_id, {"type": "error", "content": "Your account access or login session changed. Please sign in again."})
                await websocket.close(code=1008, reason="Session unavailable")
                raise WebSocketDisconnect(code=1008)

        # Set the RLS tenant context for this WS connection's task. The agent's
        # tools and the conversation-history queries below go through
        # db_client.table(), which resolves the tenant from the
        # get_current_tenant_id() contextvar. HTTP requests get it from
        # middleware; a WebSocket does NOT — so without this, every .table()
        # query runs as the NIL tenant under RLS and returns 0 rows (e.g.
        # get_campaigns finds nothing, history won't load). Contextvars set here
        # propagate into the awaited assistant_graph.ainvoke() run.
        from app.core.security.tenant_isolation import set_current_tenant_id
        set_current_tenant_id(tenant_id)

        # STEP 3: Send connected confirmation
        await manager.send_json(connection_id, {
            "type": "connected",
            "message": "Connected to Talk-Lee Assistant",
            "conversation_id": conversation_id or "new"
        })
        
        # Initialize conversation
        # Only adopt a conversation the tenant-scoped lookup actually returned.
        # An id that is missing, belongs to another tenant, or whose lookup
        # failed starts a new conversation instead of being updated by id.
        current_conversation_id = None
        messages_history = []
        
        if conversation_id:
            try:
                conv_response = db_client.table("assistant_conversations").select(
                    "messages"
                ).eq("id", conversation_id).eq("tenant_id", tenant_id).eq(
                    "user_id", user_id
                ).single().execute()
                
                if conv_response.data:
                    current_conversation_id = conversation_id
                    raw_messages = conv_response.data.get("messages", [])
                    if isinstance(raw_messages, str):
                        try:
                            raw_messages = json.loads(raw_messages)
                        except json.JSONDecodeError:
                            logger.warning(
                                "Assistant conversation %s has non-JSON messages payload",
                                conversation_id,
                            )
                            raw_messages = []
                    messages_history = raw_messages if isinstance(raw_messages, list) else []
            except Exception:
                pass  # Continue with empty history
        
        async def persist_conversation(title_hint: str = "") -> None:
            """Upsert the conversation's message history. Reused by the chat turn
            and by proposal apply/reject so every path keeps history in sync."""
            nonlocal current_conversation_id
            try:
                if current_conversation_id:
                    db_client.table("assistant_conversations").update({
                        # asyncpg binds jsonb params as JSON TEXT — a raw list
                        # raises DataError('expected str, got list') and the
                        # conversation silently never persists.
                        "messages": json.dumps(messages_history),
                        "message_count": len(messages_history),
                        "last_message_at": datetime.utcnow().isoformat()
                    }).eq("id", current_conversation_id).eq("tenant_id", tenant_id).eq(
                        "user_id", user_id
                    ).execute()
                else:
                    title = (title_hint or "New conversation")[:50]
                    if title_hint and len(title_hint) > 50:
                        title += "..."
                    new_conv = db_client.table("assistant_conversations").insert({
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "messages": json.dumps(messages_history),
                        "message_count": len(messages_history),
                        "title": title,
                        "started_at": datetime.utcnow().isoformat(),
                        "last_message_at": datetime.utcnow().isoformat()
                    }).single().execute()

                    created_conv = _first_row(new_conv.data)
                    if created_conv and created_conv.get("id"):
                        current_conversation_id = str(created_conv["id"])
                        await manager.send_json(connection_id, {
                            "type": "conversation_created",
                            "conversation_id": current_conversation_id
                        })
                    else:
                        logger.warning(
                            "Assistant conversation insert returned unexpected payload shape: %r",
                            new_conv.data,
                        )
            except Exception:
                logger.exception(
                    "Failed to persist assistant conversation state",
                    extra={"conversation_id": current_conversation_id},
                )

        # STEP 4: Main message loop (per FastAPI docs)
        while True:
            # Wait for message from client
            data = await websocket.receive_json()
            await require_current_socket()
            
            if data.get("type") == "user_message":
                user_content = data.get("content", "").strip()
                
                if not user_content:
                    continue
                
                logger.info(f"Received message: {user_content[:50]}...")
                
                # Add to history
                user_message = {
                    "role": "user",
                    "content": user_content,
                    "timestamp": datetime.utcnow().isoformat()
                }
                messages_history.append(user_message)
                
                # Send typing indicator
                await manager.send_json(connection_id, {
                    "type": "assistant_typing",
                    "content": True
                })
                
                # Process with the streaming ReAct loop (true token-by-token).
                try:
                    from app.infrastructure.assistant.streaming import stream_assistant_reply

                    # Last 40 messages (incl. the just-added user turn) as context —
                    # matches the voice path. The old 10-message window forgot
                    # multi-step flows (e.g. campaign slot answers) after 5 turns.
                    chat_messages = [
                        {"role": m.get("role", "user"), "content": m.get("content", "")}
                        for m in messages_history[-40:]
                    ]

                    # Streaming bubble state. The model may emit a short text
                    # "preamble" before a tool call; each text turn becomes its
                    # own bubble (start -> token* -> end), tool turns just toggle
                    # the typing indicator.
                    current_msg_id: Optional[str] = None
                    buf: list[str] = []  # tokens for the currently-open bubble

                    tenant_model = await get_tenant_assistant_model(db_client, tenant_id)
                    await require_current_socket()
                    async with owned_stream(stream_assistant_reply(
                        chat_messages=chat_messages,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        conversation_id=current_conversation_id,
                        db_client=db_client,
                        model=tenant_model,
                    )) as reply_stream:
                        async for ev in reply_stream:
                            etype = ev.get("type")
                            if etype != "token":
                                await require_current_socket()

                            if etype == "token":
                                if current_msg_id is None:
                                    current_msg_id = str(uuid.uuid4())
                                    buf = []
                                    # first token: drop the thinking indicator and
                                    # open a fresh assistant bubble on the client
                                    await manager.send_json(connection_id, {
                                        "type": "assistant_typing", "content": False
                                    })
                                    await manager.send_json(connection_id, {
                                        "type": "assistant_message_start", "id": current_msg_id
                                    })
                                buf.append(ev.get("delta", ""))
                                await manager.send_json(connection_id, {
                                    "type": "assistant_token",
                                    "id": current_msg_id,
                                    "delta": ev.get("delta", ""),
                                })

                            elif etype == "tool_start":
                                # close any open preamble bubble, then show the
                                # thinking indicator while the tool runs
                                if current_msg_id is not None:
                                    text = "".join(buf)
                                    await manager.send_json(connection_id, {
                                        "type": "assistant_message_end",
                                        "id": current_msg_id,
                                        "content": text,
                                    })
                                    if text.strip():
                                        messages_history.append({
                                            "role": "assistant",
                                            "content": text,
                                            "timestamp": datetime.utcnow().isoformat(),
                                        })
                                    current_msg_id = None
                                    buf = []
                                await manager.send_json(connection_id, {
                                    "type": "assistant_typing", "content": True
                                })

                            elif etype == "final":
                                final_text = ev.get("content", "") or "".join(buf)
                                if current_msg_id is not None:
                                    await manager.send_json(connection_id, {
                                        "type": "assistant_message_end",
                                        "id": current_msg_id,
                                        "content": final_text,
                                    })
                                else:
                                    # no tokens streamed this turn (e.g. empty answer)
                                    msg_id = str(uuid.uuid4())
                                    if not final_text.strip():
                                        final_text = "I processed your request."
                                    await manager.send_json(connection_id, {
                                        "type": "assistant_message_start", "id": msg_id
                                    })
                                    await manager.send_json(connection_id, {
                                        "type": "assistant_message_end",
                                        "id": msg_id, "content": final_text,
                                    })
                                if final_text.strip():
                                    messages_history.append({
                                        "role": "assistant",
                                        "content": final_text,
                                        "timestamp": datetime.utcnow().isoformat(),
                                    })
                                current_msg_id = None
                                buf = []

                            elif etype == "proposal":
                                # An edit tool returned a preview. Close any open
                                # preamble bubble, register the proposal server-side,
                                # and send a diff card for the user to Apply/Reject.
                                if current_msg_id is not None:
                                    text = "".join(buf)
                                    await manager.send_json(connection_id, {
                                        "type": "assistant_message_end",
                                        "id": current_msg_id,
                                        "content": text,
                                    })
                                    if text.strip():
                                        messages_history.append({
                                            "role": "assistant",
                                            "content": text,
                                            "timestamp": datetime.utcnow().isoformat(),
                                        })
                                    current_msg_id = None
                                    buf = []
                                await manager.send_json(connection_id, {
                                    "type": "assistant_typing", "content": False
                                })
                                proposal = await store_proposal(
                                    tool=ev.get("tool", ""),
                                    args=ev.get("args") or {},
                                    result=ev.get("result") or {},
                                    tenant_id=tenant_id,
                                    actor_user_id=user_id,
                                    conversation_id=current_conversation_id,
                                )
                                await manager.send_json(connection_id, {
                                    "type": "edit_proposal",
                                    "proposal_id": proposal["proposal_id"],
                                    "tool": proposal["tool"],
                                    "note": proposal["note"],
                                    "warnings": proposal["warnings"],
                                    "changes": proposal["changes"],
                                    "campaigns": proposal["campaigns"],
                                    "duplicate": proposal.get("duplicate"),
                                })
                                # Record a marker so reloading the thread stays coherent.
                                messages_history.append({
                                    "role": "assistant",
                                    "content": "_Proposed changes — awaiting your approval._",
                                    "timestamp": datetime.utcnow().isoformat(),
                                })

                            elif etype == "error":
                                err_text = ev.get("content", "Sorry, I encountered an error.")
                                await manager.send_json(connection_id, {
                                    "type": "assistant_typing", "content": False
                                })
                                await manager.send_json(connection_id, {
                                    "type": "assistant_message", "content": err_text
                                })
                                messages_history.append({
                                    "role": "assistant",
                                    "content": err_text,
                                    "timestamp": datetime.utcnow().isoformat(),
                                })

                    # Persist chat state without breaking the already-sent assistant reply.
                    await persist_conversation(user_content)

                except WebSocketDisconnect:
                    # Client disconnected during processing - just exit cleanly
                    logger.info(f"Client {connection_id} disconnected during agent processing")
                    raise  # Re-raise to exit the main loop
                
                except Exception as agent_error:
                    logger.error(f"Agent error: {agent_error}", exc_info=True)
                    # Only try to send if connection is still active
                    await manager.send_json(connection_id, {
                        "type": "assistant_message",
                        "content": "Sorry, I encountered an error. Please try again."
                    })
                
                finally:
                    # Stop typing indicator - send_json handles closed connections gracefully
                    await manager.send_json(connection_id, {
                        "type": "assistant_typing",
                        "content": False
                    })
            
            elif data.get("type") == "proposal_status":
                await manager.send_json(connection_id, await _proposal_status(
                    db_client, tenant_id, user_id, data.get("proposal_id")))

            elif data.get("type") == "apply_proposal":
                proposal_id = data.get("proposal_id")
                # Atomic consume (Case 4): pop, so a concurrent second apply of
                # the same proposal (two tabs / double-click) gets None below and
                # cannot double-insert. On dispatch failure the proposal is gone —
                # the user re-asks, same as a restart.
                proposal = (
                    await pop_proposal(proposal_id, tenant_id, user_id)
                    if isinstance(proposal_id, str)
                    else None
                )
                if not proposal:
                    await manager.send_json(connection_id, await _proposal_status(
                        db_client, tenant_id, user_id, proposal_id))
                    continue
                try:
                    from app.infrastructure.assistant.tools.dispatch import dispatch_tool
                    apply_args = {**proposal["args"], "confirm": True}
                    # Overwrite-existing chosen on a duplicate card: resolve the
                    # target id from the SERVER-stored proposal (never from a
                    # client-echoed id) and switch the tool to update-in-place.
                    if data.get("mode") == "overwrite" and proposal["tool"] == "create_campaign":
                        dup = proposal.get("duplicate") or {}
                        if dup.get("campaign_id"):
                            apply_args["overwrite_campaign_id"] = dup["campaign_id"]
                    result = await dispatch_tool(
                        proposal["tool"], tenant_id, db_client,
                        current_conversation_id, apply_args,
                        actor_user_id=user_id,
                        trusted_proposal_apply=True,
                        proposal_id=proposal_id,
                    )
                    outcome = proposal_apply_result(proposal_id, proposal, result)
                    await manager.send_json(connection_id, outcome)
                    applied = outcome["applied"]
                    note = proposal_outcome_note(outcome)
                    messages_history.append({
                        "role": "assistant",
                        "content": note,
                        "timestamp": datetime.utcnow().isoformat(),
                    })
                    logger.info(
                        "assistant_proposal_apply tool=%s applied=%s tenant=%s conv=%s",
                        proposal["tool"], applied, tenant_id, current_conversation_id,
                    )
                    await persist_conversation()
                except Exception as apply_err:
                    logger.error("apply_proposal failed: %s", apply_err, exc_info=True)
                    # proposal already consumed by pop_proposal above.
                    await manager.send_json(connection_id, await _proposal_status(
                        db_client, tenant_id, user_id, proposal_id))

            elif data.get("type") == "reject_proposal":
                proposal_id = data.get("proposal_id")
                if isinstance(proposal_id, str):
                    await clear_proposal(proposal_id, tenant_id, user_id)
                await manager.send_json(connection_id, {
                    "type": "proposal_result",
                    "proposal_id": proposal_id,
                    "applied": False,
                })
                messages_history.append({
                    "role": "assistant",
                    "content": "Okay — I won't make those changes.",
                    "timestamp": datetime.utcnow().isoformat(),
                })
                await persist_conversation()

            elif data.get("type") == "ping":
                await manager.send_json(connection_id, {"type": "pong"})
    
    except asyncio.CancelledError:
        if authority_watch is None or not authority_watch.terminated:
            raise
    except WebSocketDisconnect:
        # Normal disconnection - per FastAPI docs, catch this exception
        logger.info(f"Client {connection_id} disconnected")
    
    except Exception as e:
        logger.error(f"WebSocket error: {e}", exc_info=True)
    
    finally:
        try:
            if authority_watch is not None:
                await authority_watch.stop()
            if runtime is not None:
                await runtime.stop_tasks()
                await runtime.record_stopped(close_frame_status=(
                    authority_watch.close_frame_status if authority_watch else "not_attempted"))
        finally:
            if runtime_token is not None:
                runtime_context.reset(runtime_token)
            if identity_context is not None:
                assistant_session_context.reset(identity_context)
            manager.disconnect(connection_id)


# =============================================================================
# REST ENDPOINTS
# =============================================================================

@router.get("/conversations")
async def list_conversations(
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
    page: int = Query(1, ge=1, le=10001),
    page_size: int = Query(20, ge=1, le=100)
):
    """List user's assistant conversations.

    ``get_current_user`` is required so the per-request RLS tenant
    context is set; otherwise the SELECT returns 0 rows and the UI
    sees an empty conversation list. Same fix pattern as the campaign
    endpoints.
    """
    offset = pagination_offset(page, page_size)

    response = db_client.table("assistant_conversations").select(
        "id, title, message_count, last_message_at, created_at",
        count="exact"
    ).eq("tenant_id", current_user.tenant_id).eq("user_id", str(current_user.id)).order(
        "last_message_at", desc=True
    ).range(offset, offset + page_size - 1).execute()

    return {
        "conversations": response.data,
        "total": response.count,
        "page": page,
        "page_size": page_size
    }


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client)
):
    """Get a specific conversation with messages.

    Explicit tenant filter — assistant_conversations has RLS DISABLED on prod,
    so without the .eq("tenant_id") any authenticated user could read any
    conversation by ID (IDOR). Do NOT rely on RLS here.
    """
    response = db_client.table("assistant_conversations").select(
        "id, title, messages, context, message_count, started_at, last_message_at"
    ).eq("id", conversation_id).eq("tenant_id", current_user.tenant_id).eq(
        "user_id", str(current_user.id)
    ).single().execute()

    if not response.data:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Conversation not found")

    return response.data


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client)
):
    """Delete a conversation.

    Explicit tenant filter — assistant_conversations has RLS DISABLED on prod,
    so without the .eq("tenant_id") this DELETE would remove ANY tenant's
    conversation by ID. Do NOT rely on RLS here.
    """
    db_client.table("assistant_conversations").delete().eq(
        "id", conversation_id
    ).eq("tenant_id", current_user.tenant_id).eq("user_id", str(current_user.id)).execute()

    return {"success": True, "message": "Conversation deleted"}


@router.get("/actions")
async def list_actions(
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
    type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    lead_id: Optional[uuid.UUID] = Query(None),
    from_date: Optional[datetime] = Query(None),
    to_date: Optional[datetime] = Query(None),
    sort_by: str = Query("created_at", pattern="^(created_at|started_at|completed_at|type|status)$"),
    sort_dir: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1, le=10001),
    page_size: int = Query(20, ge=1, le=100),
):
    """Tenant activity metadata. Provider payloads and recipient/content are private."""
    offset = pagination_offset(page, page_size)
    from app.core.db_utils import acquire_with_tenant
    if not current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Tenant context required")
    if sort_by not in {"created_at", "started_at", "completed_at", "type", "status"} or sort_dir not in {"asc", "desc"}:
        raise HTTPException(status_code=422, detail="Unsupported action sort")
    if any(value is not None and (value.tzinfo is None or value.utcoffset() is None) for value in (from_date, to_date)):
        raise HTTPException(status_code=422, detail="Action date filters require a UTC offset")
    if from_date and to_date and from_date > to_date:
        raise HTTPException(status_code=422, detail="Action date range is reversed")
    predicates, values = ["tenant_id=$1::uuid"], [str(current_user.tenant_id)]
    def add(predicate, value):
        values.append(value)
        predicates.append(predicate.format(index=len(values)))
    if type:
        add("type=${index}", type)
    if status:
        statuses = list(dict.fromkeys(status.split(",")))
        if not set(statuses) <= {"pending", "running", "completed", "failed", "unknown", "scheduled", "cancelled"}:
            raise HTTPException(status_code=422, detail="Unsupported action status")
        add("status=ANY(${index}::text[])", statuses)
    if lead_id:
        add("lead_id=${index}::uuid", str(lead_id))
    if from_date:
        add("created_at>=${index}::timestamptz", from_date)
    if to_date:
        add("created_at<=${index}::timestamptz", to_date)
    where = " AND ".join(predicates)
    async with acquire_with_tenant(db_client.pool, str(current_user.tenant_id)) as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM assistant_actions WHERE " + where, *values)
        rows = await conn.fetch(
            "SELECT id,type,status,triggered_by,lead_id,output_data,created_at,started_at,completed_at "
            f"FROM assistant_actions WHERE {where} ORDER BY {sort_by} {sort_dir} NULLS LAST,id {sort_dir} "
            f"LIMIT ${len(values)+1} OFFSET ${len(values)+2}", *values, page_size, offset)
    return {"actions": [public_action_receipt(dict(row)) for row in rows],
            "total": total, "page": page, "page_size": page_size}


@router.get("/actions/{action_id}")
async def get_action_receipt(
    action_id: uuid.UUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Only the originating authenticated actor may recover their action receipt."""
    receipt = await find_owned_action_receipt(db_client, tenant_id=current_user.tenant_id,
                                       user_id=current_user.id, action_id=action_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail="Action receipt not found")
    return receipt
