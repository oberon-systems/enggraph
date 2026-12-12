"""Where host agents enroll, rotate their credential and hold their socket.

The gateway exposes this as `/agent/agents/...` with no check of its own, since
agents sign every request. What travels over the socket beyond the greeting and
the pings is the hub's: this holds the socket and hands it every other frame.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    WebSocket,
    WebSocketException,
    status,
)
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import Response

from enggraph.api.agenthub import HUB, Connection
from enggraph.core import agentauth, authn
from enggraph.core.agentauth import AgentAuthError, Credential
from enggraph.core.config import DEFAULT_IGNORED_DIRS, MAX_FILE_BYTES

PROTOCOL = 1
# How long a socket may stay silent before its state is read again.
STATE_CHECK_SECONDS = 30
HELLO_SECONDS = 30
# An agent pings every 20 s; a peer quiet for this long is gone, whatever TCP says.
SILENT_SECONDS = 90
MAX_EXPORTS = 256
MAX_FRAME_CHARS = 1024 * 1024
# The largest body these routes read: every export of a registration, at its
# longest, fits in half of it.
MAX_BODY_BYTES = 2 * 1024 * 1024
TOO_LARGE = b'{"detail":"the body is too large"}'

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


class BodyCap:
    """Answer 413 to a body past the cap on the agent routes, before it is kept.

    These routes are open at the gateway, and a framework reads a whole body
    before any signature or field is looked at.
    """

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        """Wrap the application the routes live in."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Count what is read, and stop reading once it is too much."""
        if scope["type"] != "http" or not scope["path"].startswith("/agents/"):
            await self.app(scope, receive, send)
            return
        refused = False

        async def refuse() -> None:
            nonlocal refused
            refused = True
            headers = [(b"content-type", b"application/json")]
            await send(
                {"type": "http.response.start", "status": 413, "headers": headers}
            )
            await send({"type": "http.response.body", "body": TOO_LARGE})

        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            await refuse()
            return
        taken = 0

        async def counted() -> MutableMapping[str, Any]:
            nonlocal taken
            message = await receive()
            if message["type"] == "http.request" and not refused:
                taken += len(message.get("body", b""))
                if taken > MAX_BODY_BYTES:
                    await refuse()
            # Past the cap the application is told the client left.
            return {"type": "http.disconnect"} if refused else message

        async def unless_refused(message: MutableMapping[str, Any]) -> None:
            if not refused:
                await send(message)

        await self.app(scope, counted, unless_refused)


Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")]
HostPath = Annotated[str, Field(min_length=1, max_length=4096)]


class StrictModel(BaseModel):
    """A body that names nothing this API does not read."""

    model_config = ConfigDict(extra="forbid")


class ExportIn(StrictModel):
    """One directory an agent offers."""

    name: Name
    path: Annotated[str, Field(min_length=1, max_length=4096)]


class RegisterIn(StrictModel):
    """Who asks to enroll, and what it offers."""

    name: Name
    labels: Annotated[list[Label], Field(max_length=16)] = []
    agent_id: uuid.UUID | None = None
    exports: Annotated[list[ExportIn], Field(max_length=MAX_EXPORTS)] = []


class ClaimIn(StrictModel):
    """The one-time code a registration was answered with."""

    code: Annotated[str, Field(min_length=1, max_length=128)]


class ExportsIn(StrictModel):
    """Everything an agent offers now."""

    exports: Annotated[list[ExportIn], Field(max_length=MAX_EXPORTS)]


class ImportIn(StrictModel):
    """The host directories an import looks under; none means every one."""

    under: Annotated[list[HostPath], Field(max_length=MAX_EXPORTS)] = []


router = APIRouter(prefix="/agents")


LOG = logging.getLogger(__name__)
# The signed writes seen lately, each with the moment it may be forgotten.
_seen: dict[tuple[str, str], float] = {}
_seen_lock = threading.Lock()


def unauthorized() -> HTTPException:
    """Return the one refusal a bad signature gets, saying nothing of why."""
    return HTTPException(status.HTTP_401_UNAUTHORIZED, "not authorized")


def credential_out(credential: Credential, key: str) -> dict[str, str | int]:
    """Spell a credential: the header goes verbatim, the key is shown only once."""
    return {
        "credential": credential.header,
        "expires_at": credential.expires_at,
        "key": key,
    }


def exports_of(exports: list[ExportIn]) -> list[dict[str, str]]:
    """Return announced exports as plain values."""
    return [{"name": entry.name, "path": entry.path} for entry in exports]


async def raw_body(request: Request) -> bytes:
    """Return the bytes that were signed."""
    return await request.body()


def require_agent(
    agent_id: uuid.UUID,
    request: Request,
    body: Annotated[bytes, Depends(raw_body)],
    x_credential: Annotated[str, Header()] = "",
    x_timestamp: Annotated[str, Header()] = "",
    x_signature: Annotated[str, Header()] = "",
) -> Credential:
    """Return the credential of the agent the path names, once its request checks."""
    credential = agentauth.verify_request(
        str(agent_id),
        x_credential,
        x_timestamp,
        x_signature,
        request.method,
        agentauth.signed_path(request.url.path),
        body,
    )
    if credential is None:
        raise unauthorized()
    # A read is the same read twice; a refresh answered twice hands out a key.
    if request.method != "GET" and not first_use(str(agent_id), x_signature):
        LOG.warning("agent %s: a signed %s was sent twice", agent_id, request.method)
        raise unauthorized()
    return credential


def first_use(agent_id: str, signature: str) -> bool:
    """Note a signature, and say whether this is the first time it is seen.

    Kept in this process, which is the only one answering agents, for as long
    as the signature could still be accepted.
    """
    moment = time.monotonic()
    with _seen_lock:
        for known in [key for key, until in _seen.items() if until <= moment]:
            del _seen[known]
        if (agent_id, signature) in _seen:
            return False
        _seen[(agent_id, signature)] = moment + 2 * agentauth.SIGNATURE_WINDOW_SECONDS
        return True


SignedAgent = Annotated[Credential, Depends(require_agent)]


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(body: RegisterIn) -> dict[str, str]:
    """Queue an agent for an operator and hand it a one-time claim code."""
    known = None if body.agent_id is None else str(body.agent_id)
    try:
        code = agentauth.register(
            body.name, body.labels, known, exports_of(body.exports)
        )
    except agentauth.QueueFull as error:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "too many registrations are waiting"
        ) from error
    except AgentAuthError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    return {"claim_code": code}


@router.post("/claim")
def claim(body: ClaimIn) -> Response:
    """Answer 409 while waiting, 401 once refused or expired, else the credential.

    The answer is signed under the code, so the agent can tell that what it was
    handed came from the stack it registered with.
    """
    try:
        claimed = agentauth.claim(body.code)
    except agentauth.WaitingError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, "waiting") from error
    if claimed is None:
        raise unauthorized()
    credential, key = claimed
    content = json.dumps(
        {
            "agent_id": credential.owner_id,
            "credential": credential_out(credential, key),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return Response(
        content,
        media_type="application/json",
        headers={"X-Signature": agentauth.claim_signature(body.code, content)},
    )


@router.post("/import")
def import_listing(
    body: ImportIn, authorization: Annotated[str, Header()] = ""
) -> dict[str, Any]:
    """List the projects read from a host directory, for an operator's token.

    The gateway asks nothing about this path, since agents sign theirs, so the
    token is weighed here. Which of them a host holds is for the host to tell.
    """
    scheme, _, token = authorization.partition(" ")
    principal = None
    if scheme.lower() == "bearer":
        principal = authn.verify_token(token.strip())
    if principal is None:
        raise unauthorized()
    # Every project and its host path is listed, so the token is held to all.
    if not principal.operator or authn.ALL_PROJECTS not in principal.projects:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only an operator may do this")
    return {"projects": agentauth.importable(body.under)}


@router.post("/{agent_id}/credential")
def refresh(agent: SignedAgent) -> dict[str, str | int]:
    """Hand the agent a fresh credential in a pending generation."""
    return credential_out(*agentauth.refresh(agent.owner_id))


@router.put("/{agent_id}/exports")
def put_exports(body: ExportsIn, agent: SignedAgent) -> dict[str, Any]:
    """Store what the agent offers now, and say where each export stands."""
    try:
        rows = agentauth.set_exports(agent.owner_id, exports_of(body.exports))
    except AgentAuthError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    HUB.holds(agent.owner_id, {row["name"] for row in rows})
    return {"exports": rows}


def socket_credential(agent_id: uuid.UUID, websocket: WebSocket) -> Credential:
    """Return the credential of a socket's upgrade, signed as a GET with no body."""
    headers = websocket.headers
    credential = agentauth.verify_request(
        str(agent_id),
        headers.get("x-credential", ""),
        headers.get("x-timestamp", ""),
        headers.get("x-signature", ""),
        "GET",
        agentauth.signed_path(websocket.url.path),
        b"",
    )
    if credential is None:
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION)
    # An upgrade heard on the wire, sent again, would take the agent's place.
    if not first_use(str(agent_id), headers.get("x-signature", "")):
        LOG.warning("agent %s: a signed socket upgrade was sent twice", agent_id)
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION)
    return credential


def exports_held(agent_id: str) -> set[str]:
    """Return the names of the exports an agent has announced."""
    return {
        row["name"] for row in agentauth.list_exports() if row["agent_id"] == agent_id
    }


def frame_of(message: dict[str, object]) -> dict[str, object] | None:
    """Read a text frame as JSON; anything else is not for this protocol."""
    text = message.get("text")
    if not isinstance(text, str) or len(text) > MAX_FRAME_CHARS:
        return None
    try:
        frame = json.loads(text)
    except ValueError:
        return None
    return frame if isinstance(frame, dict) else None


async def greet(websocket: WebSocket, credential: Credential) -> bool:
    """Wait for the hello that opens a socket, note it and answer it."""
    try:
        async with asyncio.timeout(HELLO_SECONDS):
            message = await websocket.receive()
    except TimeoutError:
        return False
    frame = frame_of(message) if message["type"] == "websocket.receive" else None
    if frame is None or frame.get("type") != "hello":
        return False
    version = frame.get("version")
    announced = version[:64] if isinstance(version, str) else None
    if not await asyncio.to_thread(agentauth.seen, credential, announced):
        return False
    await websocket.send_json(
        {
            "type": "hello",
            "protocol": PROTOCOL,
            "limits": {
                "max_file_bytes": MAX_FILE_BYTES,
                "skip_dirs": sorted(DEFAULT_IGNORED_DIRS),
            },
        }
    )
    return True


def hand_over(
    connection: Connection, message: dict[str, object]
) -> dict[str, object] | None:
    """Give the hub what is its own, and return the frame that is not."""
    data = message.get("bytes")
    if isinstance(data, bytes):
        connection.data(data)
        return None
    frame = frame_of(message)
    if frame is None:
        return None
    if "id" in frame:
        connection.answer(frame, len(str(message.get("text", ""))))
        return None
    if frame.get("type") in ("changed", "resync", "head"):
        connection.event(frame)
        return None
    return frame


async def hold(websocket: WebSocket, credential: Credential, held: set[str]) -> None:
    """Answer pings until the agent leaves, its credential lapses or it is cut off."""
    connection = HUB.attach(credential.owner_id, websocket)
    HUB.holds(credential.owner_id, held)
    try:
        await serve(websocket, credential, connection)
    finally:
        HUB.detach(connection)


async def serve(
    websocket: WebSocket, credential: Credential, connection: Connection
) -> None:
    """Read the socket until it ends: what is not the hub's is ours to answer."""
    # One receive lives across wakes: cancelling it could lose a frame.
    receiving = asyncio.ensure_future(websocket.receive())
    heard = agentauth.now()
    try:
        while True:
            left = credential.expires_at - agentauth.now()
            if left <= 0:
                await websocket.close(status.WS_1000_NORMAL_CLOSURE, "expired")
                return
            done, _ = await asyncio.wait(
                {receiving}, timeout=min(left, STATE_CHECK_SECONDS)
            )
            if not done:
                silent = agentauth.now() - heard > SILENT_SECONDS
                if silent or not await asyncio.to_thread(
                    agentauth.standing, credential
                ):
                    await websocket.close(status.WS_1008_POLICY_VIOLATION)
                    return
                continue
            message = receiving.result()
            if message["type"] == "websocket.disconnect":
                return
            heard = agentauth.now()
            receiving = asyncio.ensure_future(websocket.receive())
            frame = hand_over(connection, message)
            if frame is None or frame.get("type") != "ping":
                continue
            if not await asyncio.to_thread(agentauth.seen, credential):
                await websocket.close(status.WS_1008_POLICY_VIOLATION)
                return
            await connection.send(json.dumps({"type": "pong"}))
    finally:
        receiving.cancel()


@router.websocket("/{agent_id}/socket")
async def socket(websocket: WebSocket, agent_id: uuid.UUID) -> None:
    """Hold one signed socket open; a refused upgrade never gets as far as accept."""
    credential = await asyncio.to_thread(socket_credential, agent_id, websocket)
    held = await asyncio.to_thread(exports_held, credential.owner_id)
    await websocket.accept()
    if not await greet(websocket, credential):
        await websocket.close(status.WS_1008_POLICY_VIOLATION)
        return
    await hold(websocket, credential, held)
