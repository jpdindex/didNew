from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from functools import lru_cache
from threading import Lock
from typing import Any, Literal
from uuid import uuid4
from time import monotonic

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from firebase_admin import auth
from google.api_core.exceptions import FailedPrecondition
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator
from starlette.websockets import WebSocketState

from backend.api.api_player_requests import ManagerUser, manager_user
from backend.api.api_login import registered_login_name
from backend.system.system_firestore import BackendError, CurrentUser, JpdDidData, NotFoundError, RequiredUser, ensure_firebase_app, get_settings, utc_now
from backend.system.system_kpi_rules import KpiRecord, calculate_kpis
from backend.system.system_schema import Half, InputMode, Side, MatchDoc
from backend.system.system_live_room import execute_command, execute_batch, finalize_command, restore_command, correction_access, room_state, update_presence, draft_context, log_draft_event, require_draft_writer, lobby_state


logger = logging.getLogger(__name__)


class ScheduleMatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gmId: str = Field(min_length=15, pattern=r"^[0-9]{8}[A-Za-z0-9]+[0-9]{4}$")
    date: str
    kickoffTime: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    leagueId: str = Field(min_length=1)
    seasonId: str = Field(pattern=r"^[0-9]{8}$")
    round: int | None = Field(default=None, ge=1)
    stadiumId: str = Field(min_length=1)
    homeTeamId: str = Field(min_length=1)
    awayTeamId: str = Field(min_length=1)

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str) -> str:
        # Accept YYYY.MM.DD or YYYY-MM-DD, but always store the single sortable
        # YYYY.MM.DD form so new fixtures sort together with existing ones.
        iso = value.replace(".", "-")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso) or date.fromisoformat(iso).isoformat() != iso:
            raise ValueError("날짜를 YYYY.MM.DD 형식으로 입력하세요.")
        return iso.replace("-", ".")


class ScheduleMatchesCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    matches: list[ScheduleMatchCreate] = Field(min_length=1, max_length=100)


class InputLineup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    playerId: str
    slot: str
    order: int = Field(ge=0)
    type: Literal["START", "BENCH"]
    no: str
    name: str
    pos: str
    inHalf: Half | None = None
    inSeconds: int | None = Field(default=None, ge=0)
    outHalf: Half | None = None
    outSeconds: int | None = Field(default=None, ge=0)


class InputRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = None
    half: Half
    halfSeconds: int = Field(ge=0)
    seq: int = Field(ge=0)
    act: Literal["C", "P", "K", "F", "S", "H", "R", ""]
    res: Literal["O", "X", "B", "GB", "GX", "GOAL", "L", "H", "R", "LX", "HX", "RX", ""]
    area: int = Field(ge=1, le=18)
    posX: float | None = None
    posY: float | None = None
    shootPosX: float | None = None
    shootPosY: float | None = None
    shootDspRange: bool | None = None
    isShot: bool | None = None
    playerId: str | None = None
    # PK = R taken from the penalty spot. act stays "R"; this flag marks it.
    isPk: bool | None = None


class InputCard(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = None
    playerId: str
    half: Half
    halfSeconds: int = Field(ge=0)
    card: Literal["Y", "R"]


class HalfInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seconds: int = Field(ge=0)


class MatchSnapshotInput(BaseModel):
    """Identity fields retained with a Draft to prevent match-target mixups."""

    model_config = ConfigDict(extra="forbid")
    leagueId: str
    seasonId: str
    round: int | None = None
    date: str
    kickoffTime: str | None = None
    stadiumId: str | None = None
    matchType: str | None = None
    homeTeamId: str
    awayTeamId: str


class FormationChangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    half: Half
    seconds: int = Field(ge=0)
    formationKey: str
    assigned: dict[str, str]


class MatchInputPayload(BaseModel):
    """Complete team input snapshot used for both Draft and RAW promotion."""

    model_config = ConfigDict(extra="forbid")
    gmId: str
    side: Side
    inputMode: InputMode
    fieldSide: Literal["left", "right"]
    formationKey: str
    homeScore: int = Field(ge=0)
    awayScore: int = Field(ge=0)
    status: Literal["ready", "H1", "H1_done", "H2", "H2_done", "final"]
    halves: dict[Half, HalfInput]
    lineup: list[InputLineup]
    records: list[InputRecord]
    cards: list[InputCard] = []
    recorderLevel: Literal["basic", "advanced"] = "advanced"
    # Older local Drafts and validation tools did not include this field.
    # New input clients always send it; promotion validates it when present.
    matchSnapshot: MatchSnapshotInput | None = None
    formationChanges: list[FormationChangeInput] = []

    @field_validator("lineup")
    @classmethod
    def unique_lineup_players(cls, value: list[InputLineup]) -> list[InputLineup]:
        if len({player.playerId for player in value}) != len(value):
            raise ValueError("lineup playerId values must be unique")
        return value


# Compatibility for existing importers and checks.
MatchInputCommit = MatchInputPayload


class CommandEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changedAtMs: int = Field(ge=0)
    deviceId: str = Field(min_length=1, max_length=128)
    sequence: int = Field(default=0, ge=0)
    before: dict[str, dict[str, Any] | None] = Field(default_factory=dict)


class DraftWriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commandId: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    baseRevision: int | None = Field(default=None, ge=0)
    roomEpoch: int | None = Field(default=None, ge=0)
    predecessorCommands: dict[str, str] = Field(default_factory=dict)
    edit: CommandEdit | None = None
    payload: MatchInputPayload
    clientState: dict[str, Any]
    # One endpoint serves durable checkpoints and the two lightweight live-sync
    # mutations.  These endpoints are intentionally internal to the frontend.
    # `state_records` is the live collaboration mutation: the clock/lifecycle
    # state and only the changed record documents commit as one ordered command.
    # It avoids serialising a full state write and a full record write for every
    # analyst action.
    syncScope: Literal["checkpoint", "state", "records", "state_records", "cards"] = "checkpoint"
    deletedRecordIds: list[str] = Field(default_factory=list)
    deletedCardIds: list[str] = Field(default_factory=list)
    clearedRecordPlayerIds: list[str] = Field(default_factory=list)
    # A finished-half correction changes goals without touching the clock or
    # lifecycle. Its `state` part then carries only homeScore/awayScore, which
    # every participant (primary, assistant, manager) may write.
    scoreOnly: bool = False


class InputSetupWriteRequest(BaseModel):
    """Durable lobby configuration. It deliberately cannot mutate live Draft state."""

    model_config = ConfigDict(extra="forbid")
    commandId: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    baseRevision: int | None = Field(default=None, ge=0)
    roomEpoch: int | None = Field(default=None, ge=0)
    predecessorCommands: dict[str, str] = Field(default_factory=dict)
    edit: CommandEdit | None = None
    payload: MatchInputPayload
    clientState: dict[str, Any]
    deletedSubIds: list[str] = Field(default_factory=list)
    syncScope: Literal["setup", "substitutions"] = "setup"


class DraftResponse(BaseModel):
    deletedRecordIds: list[str] = Field(default_factory=list)
    deletedCardIds: list[str] = Field(default_factory=list)
    serverTimeMs: int = Field(default_factory=lambda: int(utc_now().timestamp() * 1000))
    status: str
    gmId: str
    side: Side
    payload: MatchInputPayload
    clientState: dict[str, Any]
    sharedState: dict[str, Any] = Field(default_factory=dict)
    revision: int = 0
    commandId: str | None = None
    savedRevision: int | None = None
    roomEpoch: int = 0
    updatedAt: str | None = None
    inputSetup: dict[str, Any] | None = None
    # Browsers poll only while someone else shares this Draft. A solo primary
    # learns about a newly joined analyst from its own save responses.
    participantCount: int = 0


class DraftMissingResponse(BaseModel):
    status: Literal["missing"]
    gmId: str
    side: Side
    revision: int = 0
    roomEpoch: int = 0
    closed: bool = False


class LiveCommandAck(BaseModel):
    serverTimeMs: int = Field(default_factory=lambda: int(utc_now().timestamp() * 1000))
    status: Literal['ack'] = 'ack'
    gmId: str
    side: Side
    commandId: str
    savedRevision: int
    revision: int
    roomEpoch: int
    event: dict[str, Any]


class PromotionResponse(BaseModel):
    status: str
    gmId: str
    side: Side
    recordsSaved: int
    cardsSaved: int
    draftDeleted: bool
    commandId: str | None = None
    savedRevision: int | None = None
    roomEpoch: int | None = None


class FinalizeCommandRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    commandId: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_-]+$')
    baseRevision: int = Field(ge=0)
    roomEpoch: int = Field(ge=0)


class ParticipantJoinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["primary", "assistant", "manager"]
    displayName: str | None = Field(default=None, max_length=100)


class RestoreCommandRequest(FinalizeCommandRequest):
    role: Literal['primary', 'assistant', 'manager'] = 'manager'
    displayName: str | None = Field(default=None, max_length=100)


class CorrectionAccess(BaseModel):
    role: Literal['primary', 'assistant', 'manager']
    level: Literal['basic', 'advanced']
    control: bool


class DraftRestoreResponse(DraftResponse):
    participant: CorrectionAccess


class DraftEnterResponse(BaseModel):
    """Everything the input screen needs after a durable participant join."""

    status: Literal["ok"] = "ok"
    gmId: str
    side: Side
    participant: dict[str, Any]
    draft: DraftResponse | DraftMissingResponse
    squads: dict[Side, list[dict[str, Any]]]
    inputSetup: dict[Side, dict[str, Any] | None]


class RecorderProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=100)


class InputPreviewRequest(BaseModel):
    """Ephemeral input-screen calculation. Nothing is persisted by this route."""

    model_config = ConfigDict(extra="forbid")
    records: list[InputRecord]
    half: Half | None = None


router = APIRouter(tags=["match-input"])


class BatchCommand(BaseModel):
    kind: Literal['draft', 'setup']
    request: dict[str, Any]


class BatchWriteRequest(BaseModel):
    commands: list[BatchCommand] = Field(min_length=1, max_length=20)


class DraftSocketHub:
    """Best-effort live fan-out. Firestore remains the durable Draft authority."""

    def __init__(self) -> None:
        self._lock = Lock()
        # A WebSocket may not be written by multiple coroutines at once. Event
        # fan-out used to spawn concurrent sends for records/cards/setup, so a
        # busy pair of analysts could lose an ACK although Firestore had saved
        # the mutation. Keep one send lock per browser connection.
        self._clients: dict[tuple[str, Side], dict[int, tuple[WebSocket, asyncio.AbstractEventLoop, asyncio.Lock]]] = defaultdict(dict)

    async def connect(self, gm_id: str, side: Side, socket: WebSocket) -> None:
        with self._lock:
            self._clients[(gm_id, side)][id(socket)] = (socket, asyncio.get_running_loop(), asyncio.Lock())

    def disconnect(self, gm_id: str, side: Side, socket: WebSocket) -> None:
        with self._lock:
            clients = self._clients.get((gm_id, side))
            if not clients:
                return
            clients.pop(id(socket), None)
            if not clients:
                self._clients.pop((gm_id, side), None)

    @staticmethod
    def _json_value(value: Any) -> Any:
        # Firestore timestamps (DatetimeWithNanoseconds) are datetime/date
        # subclasses. Send them as ISO strings instead of failing the frame.
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, BaseModel):
            return value.model_dump(mode='json')
        if isinstance(value, (set, frozenset, tuple)):
            return list(value)
        raise TypeError(f'{type(value).__name__} is not JSON serializable')

    def _encode(self, gm_id: str, side: Side, message: dict[str, Any]) -> str | None:
        """Serialize before touching the connection.

        A frame that cannot be encoded is a server bug in that one message, not
        a broken connection. Drop only the frame so later ACK/pong still flow.
        """
        try:
            return json.dumps(message, separators=(',', ':'), ensure_ascii=False, default=self._json_value)
        except (TypeError, ValueError):
            logger.exception('Draft live socket frame not serializable: %s/%s type=%s', gm_id, side, message.get('type'))
            return None

    async def _transmit(self, gm_id: str, side: Side, socket: WebSocket, send_lock: asyncio.Lock, text: str, message_type: Any) -> bool:
        try:
            async with send_lock:
                await socket.send_text(text)
            return True
        except Exception as exc:
            # A transport failure ends this client's fan-out. Stay quiet only
            # for a connection that is known to be closed; anything else,
            # including an unexpected RuntimeError, must leave a trace.
            if not self._closed(socket, exc):
                logger.exception('Draft live socket send failed: %s/%s type=%s', gm_id, side, message_type)
            self.disconnect(gm_id, side, socket)
            return False

    @staticmethod
    def _closed(socket: WebSocket, exc: Exception) -> bool:
        if isinstance(exc, WebSocketDisconnect):
            return True
        return any(getattr(socket, state, None) == WebSocketState.DISCONNECTED
                   for state in ('client_state', 'application_state'))

    async def send(self, gm_id: str, side: Side, socket: WebSocket, message: dict[str, Any]) -> bool:
        with self._lock:
            client = self._clients.get((gm_id, side), {}).get(id(socket))
        if not client:
            return False
        text = self._encode(gm_id, side, message)
        if text is None:
            return False
        return await self._transmit(gm_id, side, socket, client[2], text, message.get('type'))

    def publish(self, gm_id: str, side: Side, message: dict[str, Any], *, exclude: WebSocket | None = None) -> None:
        with self._lock:
            clients = list(self._clients.get((gm_id, side), {}).values())
        targets = [client for client in clients if client[0] is not exclude]
        if not targets:
            return
        # Encode once for every receiver; an unencodable event keeps all sockets.
        text = self._encode(gm_id, side, message)
        if text is None:
            return
        for socket, loop, send_lock in targets:
            loop.call_soon_threadsafe(asyncio.create_task, self._transmit(gm_id, side, socket, send_lock, text, message.get('type')))


draft_sockets = DraftSocketHub()


class DraftMutationLocks:
    """Serialise durable mutations per team Draft, never across matches."""

    def __init__(self) -> None:
        self._guard = Lock()
        self._locks: dict[tuple[str, Side], Lock] = {}

    @contextmanager
    def hold(self, gm_id: str, side: Side):
        key = (gm_id, side)
        with self._guard:
            lock = self._locks.setdefault(key, Lock())
        with lock:
            yield


draft_mutations = DraftMutationLocks()


async def _socket_user(socket: WebSocket) -> CurrentUser:
    hello = json.loads(await asyncio.wait_for(socket.receive_text(), timeout=5))
    if not isinstance(hello, dict) or hello.get("type") != "authenticate":
        raise ValueError("authentication message required")
    settings = get_settings()
    origin = socket.headers.get("origin")
    uid = str(hello.get("uid") or "").strip()
    if settings.app_env == "local" and origin in settings.cors_origins:
        return CurrentUser(uid=uid or "local-did-input", claims={"auth": "local_frontend"})
    token = str(hello.get("token") or "").strip()
    decoded = await asyncio.to_thread(auth.verify_id_token, token, app=ensure_firebase_app(settings))
    verified_uid = decoded.get("uid")
    if not isinstance(verified_uid, str) or not verified_uid:
        raise ValueError("authentication required")
    if uid and uid != verified_uid:
        log_draft_event('socket_identity_mismatch', socket.path_params.get('gm_id'), socket.path_params.get('side'),
                        uid=verified_uid, clientUid=uid)
    return CurrentUser(uid=verified_uid, claims=dict(decoded))


@router.websocket("/match-input/drafts/{gm_id}/{side}/live")
async def live_draft_socket(websocket: WebSocket, gm_id: str, side: Side) -> None:
    await websocket.accept()
    session_id = str(uuid4())
    watcher = None
    root_watch = None
    user = None
    presence_registered = False
    stage = 'authenticate'
    started = monotonic()
    log_draft_event('socket_started', gm_id, side, sessionId=session_id)
    try:
        user = await _socket_user(websocket)
        stage = 'match_lookup'
        log_draft_event('socket_authenticated', gm_id, side, uid=user.uid, sessionId=session_id)
        await asyncio.to_thread(lambda: JpdDidData().get_match(gm_id))
        await draft_sockets.connect(gm_id, side, websocket)
        stage = 'presence_register'
        await asyncio.to_thread(update_presence, JpdDidData(), gm_id, side, user.uid, session_id, True)
        presence_registered = True
        log_draft_event('socket_ready', gm_id, side, uid=user.uid, sessionId=session_id,
                        elapsedMs=round((monotonic() - started) * 1000))
        stage = 'subscribe'
        await websocket.send_json({"type": "ready", "gmId": gm_id, "side": side})
        loop = asyncio.get_running_loop()
        changed_event = asyncio.Event()
        change_lock = Lock()
        pending_document = None
        accepting_changes = True
        subscription = {'revision': None, 'roomEpoch': None, 'document': None}

        def changed(snapshots, *args):
            nonlocal pending_document
            with change_lock:
                if not accepting_changes:
                    return
                notify = pending_document is None
                pending_document = (snapshots[0].to_dict() or {}) if snapshots else {}
                if notify:
                    loop.call_soon_threadsafe(changed_event.set)

        root = JpdDidData()._input_setup_reference(gm_id, side)
        root_watch = await asyncio.to_thread(root.on_snapshot, changed)

        async def watch_room():
            nonlocal pending_document
            last_room = None
            last_roster = None
            while True:
                try:
                    try:
                        await asyncio.wait_for(changed_event.wait(), timeout=10)
                        changed_event.clear()
                        with change_lock:
                            document = pending_document
                            pending_document = None
                        if document is not None:
                            subscription['document'] = document
                            deleted = bool(document.get('matchDeleted'))
                            if not document:
                                try:
                                    await asyncio.to_thread(JpdDidData().ensure_match_not_deleted, gm_id)
                                except BackendError as exc:
                                    if exc.code != 'match_deleted':
                                        raise
                                    deleted = True
                            if deleted:
                                await draft_sockets.send(gm_id, side, websocket, {'type': 'deleted', 'gmId': gm_id, 'side': side})
                                return
                    except asyncio.TimeoutError:
                        document = None
                    if document is not None and subscription['revision'] is not None:
                        revision = int(document.get('revision') or 0)
                        epoch = int(document.get('roomEpoch') or 0)
                        previous = subscription['revision']
                        if document.get('liveClosed'):
                            await draft_sockets.send(gm_id, side, websocket, {'type': 'closed', 'gmId': gm_id, 'side': side})
                        elif revision > previous or epoch != subscription['roomEpoch']:
                            event = document.get('lastEvent') or {}
                            consecutive = revision == previous + 1 or (event.get('type') == 'batch' and event.get('fromRevision') <= previous)
                            if epoch == subscription['roomEpoch'] and consecutive and event.get('revision') == revision:
                                await draft_sockets.send(gm_id, side, websocket, {'type': 'mutation', 'event': event})
                            else:
                                await draft_sockets.send(gm_id, side, websocket, {'type': 'resync', 'gmId': gm_id, 'side': side, 'revision': revision, 'roomEpoch': epoch})
                        subscription.update(revision=max(previous, revision), roomEpoch=epoch)
                    # Presence refresh is independent of input storage. Do not
                    # read every event table for each socket/command anymore.
                    roster = json.dumps((document or {}).get('participants'), default=str, sort_keys=True)
                    if document is None or last_room is None or roster != last_roster:
                        room = await asyncio.to_thread(room_state, JpdDidData(), gm_id, side)
                        if room != last_room:
                            await draft_sockets.send(gm_id, side, websocket, {'type': 'room', 'gmId': gm_id, 'side': side, 'room': room})
                            last_room = room
                        if document is not None:
                            last_roster = roster
                except Exception:
                    logger.exception('Live Room subscription failed: %s/%s', gm_id, side)
                    await asyncio.sleep(1)
        watcher = asyncio.create_task(watch_room())
        while True:
            stage = 'receive'
            message = json.loads(await websocket.receive_text())
            if isinstance(message, dict) and message.get('type') == 'subscribe':
                subscription['revision'] = max(0, int(message.get('revision') or 0))
                subscription['roomEpoch'] = max(0, int(message.get('roomEpoch') or 0))
                if subscription['document'] is not None:
                    with change_lock:
                        if pending_document is None:
                            pending_document = subscription['document']
                    changed_event.set()
                continue
            if isinstance(message, dict) and message.get("type") == "heartbeat":
                stage = 'heartbeat'
                try:
                    await asyncio.to_thread(update_presence, JpdDidData(), gm_id, side, user.uid, session_id, True)
                except BackendError as exc:
                    if exc.code != 'presence_busy':
                        raise
                    # A missed advisory lease refresh must not tear down input
                    # transport. The next existing heartbeat retries membership
                    # and presence; commands retain their own authority checks.
                await draft_sockets.send(gm_id, side, websocket, {"type": "pong"})
                continue
            if not isinstance(message, dict) or message.get("type") != "command":
                continue
            command_id = str(message.get("commandId") or "")
            try:
                if message.get('command') == 'batch':
                    batch = BatchWriteRequest.model_validate({'commands': message.get('commands')})
                    response = await asyncio.to_thread(_save_batch_mutation, gm_id, side, batch, user)
                    if response.get('event'):
                        draft_sockets.publish(gm_id, side, {'type': 'mutation', 'event': response['event']}, exclude=websocket)
                    await draft_sockets.send(gm_id, side, websocket, {'type': 'batch_ack', 'commandId': command_id, **response})
                    continue
                if message.get("command") != "mutation":
                    await draft_sockets.send(gm_id, side, websocket, {"type": "error", "commandId": command_id, "message": "unknown command"})
                    continue
                mutation = message.get("mutation")
                if mutation == "draft":
                    request = DraftWriteRequest.model_validate(message.get("request"))
                    if request.commandId != command_id:
                        raise BackendError('Command envelope mismatch', status_code=422, code='command_id_mismatch')
                    response = await asyncio.to_thread(_save_draft_mutation, gm_id, side, request, user)
                    if isinstance(response, LiveCommandAck):
                        draft_sockets.publish(gm_id, side, {'type': 'mutation', 'event': response.event}, exclude=websocket)
                        await draft_sockets.send(gm_id, side, websocket, {'type': 'mutation', **response.model_dump(mode='json')})
                        continue
                    if request.syncScope == "state":
                        event = {
                            "type": "state", "gmId": gm_id, "side": side,
                            "sharedState": response.sharedState, "revision": response.revision,
                        }
                    elif request.syncScope == "cards":
                        event = {
                            "type": "cards", "gmId": gm_id, "side": side,
                            "cards": response.payload.cards, "revision": response.revision,
                        }
                    else:
                        event = {"type": "draft", "response": response.model_dump(mode="json")}
                    # The writer must receive its ACK directly. Other clients
                    # receive a separate fan-out message. Waiting for a shared
                    # background broadcast made successful card/sub/ACT saves
                    # appear to fail whenever another send was in progress.
                    await draft_sockets.send(gm_id, side, websocket, {"type": "mutation", "event": event, "commandId": command_id,
                        'savedRevision': response.savedRevision, 'roomEpoch': response.roomEpoch})
                    draft_sockets.publish(gm_id, side, {"type": "mutation", "event": event}, exclude=websocket)
                elif mutation == "setup":
                    request = InputSetupWriteRequest.model_validate(message.get("request"))
                    if request.commandId != command_id:
                        raise BackendError('Command envelope mismatch', status_code=422, code='command_id_mismatch')
                    setup = await asyncio.to_thread(_save_setup_mutation, gm_id, side, request, user)
                    if isinstance(setup, LiveCommandAck):
                        draft_sockets.publish(gm_id, side, {'type': 'mutation', 'event': setup.event}, exclude=websocket)
                        await draft_sockets.send(gm_id, side, websocket, {'type': 'mutation', **setup.model_dump(mode='json')})
                        continue
                    event = {"type": "setup", "gmId": gm_id, "side": side, "setup": setup}
                    await draft_sockets.send(gm_id, side, websocket, {"type": "mutation", "event": event, "commandId": command_id,
                        'savedRevision': (setup or {}).get('savedRevision'), 'roomEpoch': (setup or {}).get('roomEpoch')})
                    draft_sockets.publish(gm_id, side, {"type": "mutation", "event": event}, exclude=websocket)
                else:
                    await draft_sockets.send(gm_id, side, websocket, {"type": "error", "commandId": command_id, "message": "unknown mutation"})
            except Exception as exc:
                await draft_sockets.send(gm_id, side, websocket, {"type": "error", "commandId": command_id, "message": str(exc), "code": getattr(exc, 'code', 'internal_error'), 'status': getattr(exc, 'status_code', 500)})
    except BackendError as exc:
        log_draft_event('socket_rejected', gm_id, side, uid=user.uid if user else None,
                        sessionId=session_id, stage=stage, code=exc.code, status=exc.status_code)
        logger.info("Draft live socket rejected: %s/%s code=%s", gm_id, side, exc.code)
        await draft_sockets.send(gm_id, side, websocket, {
            'type': 'error', 'code': exc.code, 'status': exc.status_code, 'message': str(exc),
        })
        try:
            await websocket.close(code=1013 if exc.code == 'presence_busy' else 1008)
        except (WebSocketDisconnect, RuntimeError):
            pass
    except WebSocketDisconnect as exc:
        log_draft_event('socket_disconnected', gm_id, side, uid=user.uid if user else None,
                        sessionId=session_id, stage=stage, closeCode=exc.code)
        logger.info("Draft live socket disconnected: %s/%s code=%s", gm_id, side, exc.code)
    except (asyncio.TimeoutError, ValueError, RuntimeError) as exc:
        log_draft_event('socket_stopped', gm_id, side, uid=user.uid if user else None,
                        sessionId=session_id, stage=stage, errorType=type(exc).__name__)
        # Refresh, route changes and a browser retry can close the transport
        # between accept/authentication/receive. That is a normal disconnect,
        # not an application error and must never trigger a second close.
        logger.warning("Draft live socket stopped: %s/%s (%s)", gm_id, side, exc)
    except Exception:
        log_draft_event('socket_failed', gm_id, side, level=logging.ERROR, uid=user.uid if user else None,
                        sessionId=session_id, stage=stage)
        # Do not swallow an unexpected transport failure. Its traceback is the
        # only reliable way to distinguish a client close from a server error.
        logger.exception("Draft live socket crashed: %s/%s", gm_id, side)
    finally:
        draft_sockets.disconnect(gm_id, side, websocket)
        if watcher:
            with change_lock:
                accepting_changes = False
                pending_document = None
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        if root_watch:
            try:
                await asyncio.to_thread(root_watch.unsubscribe)
            except Exception:
                logger.exception('Live Room unsubscribe failed: %s/%s', gm_id, side)
        if user and presence_registered:
            try:
                await asyncio.to_thread(update_presence, JpdDidData(), gm_id, side, user.uid, session_id, False)
            except Exception:
                logger.warning('Presence expires automatically: %s/%s', gm_id, side)


def _publish_draft_response(response: DraftResponse, command_id: str | None = None) -> None:
    message: dict[str, Any] = {"type": "draft", "response": response.model_dump(mode="json")}
    if command_id:
        message["commandId"] = command_id
    draft_sockets.publish(response.gmId, response.side, message)


def _publish_cards_response(response: DraftResponse) -> None:
    """Publish only card state after a card-only HTTP mutation.

    Card mutations intentionally omit the records subcollection from their
    response to keep the write small. Publishing that response as a complete
    Draft makes subscribers interpret the omitted records list as an empty
    record table. Cards have their own merge authority, so emit only that
    authority's event.
    """
    draft_sockets.publish(response.gmId, response.side, {
        "type": "cards", "gmId": response.gmId, "side": response.side,
        "cards": response.payload.cards, "revision": response.revision,
    })


def _publish_state_response(response: DraftResponse) -> None:
    """Publish state-only mutations without replacing the records stream."""
    draft_sockets.publish(response.gmId, response.side, {
        "type": "state", "gmId": response.gmId, "side": response.side,
        "sharedState": response.sharedState, "revision": response.revision,
    })


def _display_name(document: dict, fallback: str) -> str:
    return str(document.get("nameKr") or document.get("name") or document.get("nameShort") or fallback)


def _draft_response(document: dict[str, Any], input_setup: dict[str, Any] | None = None) -> DraftResponse:
    updated_at = document.get("updatedAt")
    return DraftResponse(
        status="ok", gmId=document["gmId"], side=document["side"],
        payload=MatchInputPayload.model_validate(document["payload"]),
        clientState=document.get("clientState") or {},
        sharedState=document.get("sharedState") or {},
        revision=int(document.get("revision") or 0),
        roomEpoch=int(document.get('roomEpoch') or 0),
        deletedRecordIds=document.get('_deletedRecordIds') or [],
        deletedCardIds=document.get('_deletedCardIds') or [],
        updatedAt=updated_at.isoformat() if updated_at else None,
        inputSetup=document.get('_liveSetup', input_setup),
        participantCount=len(participants) if isinstance(participants := document.get("participants"), dict) else 0,
    )


def _raw_values(
    payload: MatchInputPayload,
    *,
    status: str,
    halves: set[Half] | None = None,
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]], list[tuple[str, dict[str, Any]]]]:
    """Convert the durable Draft contract into the existing recording/raw schema."""
    now = utc_now()
    selected_halves = halves or {"H1", "H2"}
    lineup = {
        item.playerId: {
            "slot": item.slot, "order": item.order, "type": item.type, "no": item.no,
            "name": item.name, "pos": item.pos, "inHalf": item.inHalf, "inSeconds": item.inSeconds,
            "outHalf": item.outHalf, "outSeconds": item.outSeconds,
        }
        for item in payload.lineup
    }
    records: list[tuple[str, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    for item in payload.records:
        if item.half not in selected_halves:
            continue
        record_id = item.id or uuid4().hex
        if record_id in seen_ids:
            # Early drafts created by the former screen-local counter can contain
            # rec_1 in both halves. Preserve both events while assigning a raw ID.
            record_id = uuid4().hex
        seen_ids.add(record_id)
        records.append((record_id, {
            **item.model_dump(exclude={"id"}, mode="python"),
            "source": "did", "createdAt": now,
        }))
    cards = [
        (f"{item.half}_{item.halfSeconds}_{item.playerId}_{index}", {
            **item.model_dump(exclude={"id"}, mode="python"), "createdAt": now,
        })
        for index, item in enumerate(payload.cards)
        if item.half in selected_halves
    ]
    all_halves = {
        half: {"startedAt": None, "seconds": payload.halves.get(half, HalfInput(seconds=0)).seconds}
        for half in ("H1", "H2")
    }
    recording = {
        "side": payload.side,
        "status": status,
        "inputMode": payload.inputMode,
        "fieldSide": payload.fieldSide,
        "fieldSideEx": None,
        "formationKey": payload.formationKey,
        "lineup": lineup,
        "halves": all_halves,
        "h1Locked": False,
        "h2Locked": False,
        "maxSeq": max((record[1]["seq"] for record in records), default=0),
        # Any raw replacement invalidates derived KPI/rating values.
        "kpi": None, "kpiComputedAt": None, "kpiVersion": 0, "kpiSourceFingerprint": None,
        "teamRating": None, "ratingBasedOn": None,
        "legacyGiId": None, "legacyRecorderId": None, "syncedAt": None,
        "createdAt": now, "updatedAt": now,
    }
    return recording, records, cards


def _draft_recorders(
    draft: dict[str, Any],
    existing: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Merge Draft participants into the RAW recorders map (main first).

    A correction Draft restored from RAW starts without participants, so the
    roster already in RAW is kept and only newly joined analysts are added.
    Everyone who ever entered stays on the roster, managers included.
    The original main keeps its rank; a later primary is recorded as sub.
    Managers (advanced analysts entering a full or finished session) are kept
    as their own rank because they can write records too.
    """
    recorders = {
        uid: dict(entry) for uid, entry in (existing or {}).items()
        if isinstance(entry, dict) and entry.get("rank") in {"main", "sub", "manager"}
    }
    has_main = any(entry["rank"] == "main" for entry in recorders.values())
    participants = draft.get("participants") if isinstance(draft.get("participants"), dict) else {}
    for uid, values in participants.items():
        if uid in recorders or not isinstance(values, dict) or values.get("role") not in {"primary", "assistant", "manager"}:
            continue
        if values["role"] == "manager":
            rank = "manager"
        else:
            rank = "main" if values["role"] == "primary" and not has_main else "sub"
        has_main = has_main or rank == "main"
        recorders[uid] = {"rank": rank, "joinedAt": values.get("joinedAt") or utc_now(), "name": values.get("name")}
    recorder_ids = sorted(recorders, key=lambda uid: recorders[uid]["rank"] != "main")
    return recorders, recorder_ids


def final_recording_lineup(lineup: dict[str, dict], setup: dict | None) -> dict[str, dict]:
    """Keep initial positions and apply the durable substitutions to final RAW."""
    if not setup:
        # Older RAW/checkpoints can retain IN/OUT times without a live setup.
        # Recover only paired events; never infer an appearance from activity.
        setup = {"subs": JpdDidData._subs_from_input_lineup([
            {"playerId": pid, **row} for pid, row in lineup.items()
        ])}
    substitutions = setup.get("subs") or []
    baseline = {
        row["playerId"]: row for row in (setup.get("lineup") or [])
        if row.get("playerId") in lineup
    } if setup.get("lineupIsBaseline") else {}
    if not substitutions and not baseline:
        return lineup
    positions = {
        pid: {key: baseline.get(pid, {}).get(key, row[key]) for key in ("slot", "order", "type")}
        for pid, row in lineup.items()
    }
    # Some older setup snapshots saved post-substitution assignments as the
    # baseline. Undo swaps where an outgoing player occupies the bench slot.
    for sub in reversed(substitutions):
        out_player, in_player = sub["outPlayer"], sub["inPlayer"]
        out_slot, in_slot = positions.get(out_player), positions.get(in_player)
        if out_slot and in_slot and out_slot["type"] == "BENCH" and in_slot["type"] == "START":
            positions[out_player], positions[in_player] = in_slot, out_slot
    incoming = {sub["inPlayer"]: sub for sub in reversed(substitutions)}
    outgoing = {sub["outPlayer"]: sub for sub in reversed(substitutions)}
    result = {}
    for pid, row in lineup.items():
        player = {**row, **positions[pid]}
        if pid in incoming:
            player["type"] = "BENCH"
        elif pid in outgoing:
            player["type"] = "START"
        entering, leaving = incoming.get(pid), outgoing.get(pid)
        if entering:
            player.update(inHalf=entering["half"], inSeconds=entering["seconds"])
        elif player["type"] == "START":
            player.update(inHalf="H1", inSeconds=0)
        if leaving:
            player.update(outHalf=leaving["half"], outSeconds=leaving["seconds"])
        result[pid] = player
    return result


def validate_final_lineup(lineup: dict[str, dict], records: list[tuple[str, dict]]) -> None:
    """Reject unexplained appearances before replacing the existing RAW tree."""
    computed = calculate_kpis([
        KpiRecord(id=rid, half=row["half"], seconds=row["halfSeconds"], seq=row["seq"],
                  act=row["act"], res=row["res"], area=row["area"], player_id=row.get("playerId"),
                  is_shot=row.get("isShot"))
        for rid, row in records
    ])
    invalid = []
    for pid, kpis in computed.player_kpis.items():
        if not any(kpis.get(key, 0) for key in ("TAP", "SHOT", "GOAL")):
            continue
        entry = lineup.get(pid, {})
        if entry.get("type") == "START":
            continue
        if (entry.get("type") == "BENCH" and entry.get("inHalf")
                and entry.get("inSeconds") is not None):
            continue
        invalid.append(f'{entry.get("name") or pid} ({pid})')
    if invalid:
        raise BackendError(
            '활동 기록이 있는 선수의 선발·교체 정보가 누락되었습니다. 라인업과 교체 이력을 확인하세요: '
            + ', '.join(invalid), status_code=422, code='finalize_invalid_lineup')


_RANK_ROLES = {"main": "primary", "sub": "assistant", "manager": "manager"}


def _promote(
    data: JpdDidData,
    payload: MatchInputPayload,
    draft: dict[str, Any],
    user_id: str,
    *,
    status: Literal["H1_done", "final"],
    halves: set[Half],
    delete_draft: bool,
) -> PromotionResponse:
    match = data.get_match(payload.gmId)
    snapshot = payload.matchSnapshot
    if snapshot and (
        snapshot.homeTeamId != match.homeTeamId
        or snapshot.awayTeamId != match.awayTeamId
        or snapshot.leagueId != match.leagueId
        or snapshot.seasonId != match.seasonId
    ):
        raise BackendError("Draft match snapshot no longer matches the selected match", status_code=409, code="draft_match_mismatch")
    recording, records, cards = _raw_values(payload, status=status, halves=halves)
    if status == "final":
        recording["lineup"] = final_recording_lineup(recording["lineup"], draft.get("_liveSetup"))
        validate_final_lineup(recording["lineup"], records)
    existing_recorders = data.get_recording_heads_many([payload.gmId])[payload.gmId][payload.side].get("recorders")
    recording["recorders"], recording["recorderIds"] = _draft_recorders(draft, existing_recorders)
    recording["teamId"], recording["opponentTeamId"] = (
        (match.homeTeamId, match.awayTeamId) if payload.side == "H" else (match.awayTeamId, match.homeTeamId)
    )
    data.replace_recording_raw(
        payload.gmId, payload.side, recording=recording, records=records, cards=cards,
        score={"home": payload.homeScore, "away": payload.awayScore},
    )
    if status == "final":
        # The completed-match lobby reads this compact display snapshot instead
        # of reopening RAW merely to reconstruct formation and player order.
        final_payload = payload.model_dump(mode="python")
        final_payload["lineup"] = [
            {"playerId": pid, **entry} for pid, entry in recording["lineup"].items()
        ]
        data.save_final_input_lobby_snapshot(payload.gmId, payload.side, match, final_payload)
    if delete_draft:
        data.delete_input_draft(payload.gmId, payload.side)
    data.sync_input_summary_from_recording(
        payload.gmId,
        payload.side,
        recorders=recording["recorders"],
        score={"home": payload.homeScore, "away": payload.awayScore},
    )
    return PromotionResponse(
        status="ok", gmId=payload.gmId, side=payload.side,
        recordsSaved=len(records), cardsSaved=len(cards), draftDeleted=delete_draft,
    )


@router.post("/match-input/schedules", include_in_schema=False, status_code=201, dependencies=[Depends(manager_user)])
def create_schedule_matches(request: ScheduleMatchesCreateRequest) -> dict:
    now = utc_now()
    matches: dict[str, MatchDoc] = {}
    for item in request.matches:
        if item.gmId in matches:
            raise BackendError("gm_id가 중복됩니다.", status_code=422, code="duplicate_match_id")
        if item.gmId[:8] != item.seasonId or int(item.seasonId[4:]) != int(item.seasonId[:4]) + 1:
            raise BackendError("gm_id와 시즌을 확인하세요.", status_code=422, code="invalid_match_season")
        if item.homeTeamId == item.awayTeamId:
            raise BackendError("홈팀과 원정팀이 같을 수 없습니다.", status_code=422, code="invalid_match_teams")
        matches[item.gmId] = MatchDoc(
            **item.model_dump(exclude={"gmId"}), matchType="league",
            score={"home": 0, "away": 0}, createdAt=now, updatedAt=now,
        )
    JpdDidData().create_schedule_matches(matches)
    return {"status": "ok", "gmIds": list(matches)}


@router.delete("/match-input/schedules/{gm_id}", include_in_schema=False, dependencies=[Depends(manager_user)])
def delete_schedule_match(gm_id: str) -> dict:
    def notify():
        for side in ('H', 'A'):
            draft_sockets.publish(gm_id, side, {'type': 'deleted', 'gmId': gm_id, 'side': side})
    with draft_mutations.hold(gm_id, 'H'), draft_mutations.hold(gm_id, 'A'):
        JpdDidData().delete_schedule_match(gm_id, notify=notify)
    return {"status": "ok", "gmId": gm_id}


@router.get("/match-input/calendar", include_in_schema=False)
def list_input_calendar(year: int = Query(..., ge=2000, le=2100), month: int = Query(..., ge=1, le=12), _: RequiredUser = None) -> dict:
    return {"status": "ok", "fixtures": JpdDidData().list_calendar_fixtures(year, month)}


@router.get("/match-input/matches", include_in_schema=False)
def list_input_matches(year: int = Query(..., ge=2000, le=2100), month: int = Query(..., ge=1, le=12), _: RequiredUser = None,
                       day: str | None = Query(default=None, alias="date", pattern=r"^\d{4}-\d{2}-\d{2}$")) -> dict:
    data = JpdDidData()
    day = day if isinstance(day, str) else None
    if day:
        try:
            selected = date.fromisoformat(day)
        except ValueError as exc:
            raise BackendError("Invalid calendar date", status_code=422, code="match_date_invalid") from exc
        if selected.year != year or selected.month != month:
            raise BackendError("Selected date is outside the requested month", status_code=422, code="match_date_invalid")
    summary_query_available = True
    try:
        summaries = data.list_input_summaries_for_day(day) if day else data.list_input_summaries_for_month(year, month)
    except FailedPrecondition:
        # A newly deployed collection-group index can take a short time to
        # become queryable. Keep the schedule available during that window.
        logger.info("Schedule summary index is still building; using legacy monthly query")
        summaries = []
        summary_query_available = False
    # Older summaries saved both score fields from the last Draft to write.
    # Recover only active sides whose summary predates side-specific scores.
    legacy_scores = []
    for summary in summaries:
        for side, key in (("H", "home"), ("A", "away")):
            state = (summary.get("inputStatus") or {}).get(side) or {}
            if state.get("lifecycleStatus") not in (None, "ready") and state.get("rawStatus") != "final" and "score" not in state:
                legacy_scores.append((summary, side, key))
    if legacy_scores:
        drafts = data.get_input_draft_participants_many(list({item["gmId"] for item, _, _ in legacy_scores}))
        for summary, side, key in legacy_scores:
            own_score = (drafts.get(summary["gmId"], {}).get(side, {}).get("score") or {}).get(key)
            if isinstance(own_score, int):
                summary["score"] = {**summary["score"], key: own_score}
    if not day and summary_query_available and data.input_summary_backfill_complete_for_month(year, month):
        # The schedule read model carries every card's participant roster and
        # state. Once a season migration is complete this is the normal path:
        # one collection-group range query, not a per-match source walk.
        return {"status": "ok", "matches": sorted(summaries, key=lambda item: (item.get("date", ""), item.get("kickoffTime") or "", item.get("gmId", "")))}

    # During a partial migration, keep every fixture visible. The legacy
    # assembler supplies missing summaries; already-backfilled rows replace
    # their legacy copy below so their display and authority stay in sync.
    summaries_by_gm = {
        str(item.get("gmId")): item
        for item in summaries
        if isinstance(item.get("gmId"), str) and item.get("gmId")
    }
    month_matches = data.list_matches_for_day(day) if day else data.list_matches_for_month(year, month)
    if not month_matches:
        return {"status": "ok", "matches": []}

    # New fixtures publish their summary atomically, even in a month without
    # a migration marker. Only fixtures still missing a summary need RAW/Draft
    # and presentation reads. Keep matches as the authority for membership so
    # orphaned summaries cannot reintroduce deleted fixtures.
    covered_matches = [summaries_by_gm[gm_id] for gm_id, _ in month_matches if gm_id in summaries_by_gm]
    month_matches = [(gm_id, match) for gm_id, match in month_matches if gm_id not in summaries_by_gm]
    if not month_matches:
        return {"status": "ok", "matches": sorted(covered_matches, key=lambda item: (item["date"], item.get("kickoffTime") or "", item["gmId"]))}

    team_ids = {
        team_id
        for _, match in month_matches
        for team_id in (match.homeTeamId, match.awayTeamId)
    }
    stadium_ids = {match.stadiumId for _, match in month_matches if match.stadiumId}
    teams = data.get_documents_by_ids("teams", team_ids)
    stadiums = data.get_documents_by_ids("stadiums", stadium_ids)
    gm_ids = [gm_id for gm_id, _ in month_matches]
    heads_by_match = data.get_recording_heads_many(gm_ids)
    collaboration_by_match = data.get_input_draft_participants_many(gm_ids)

    matches = []
    for gm_id, match in month_matches:
        home = teams.get(match.homeTeamId, {})
        away = teams.get(match.awayTeamId, {})
        stadium = stadiums.get(match.stadiumId, {})
        heads = heads_by_match.get(gm_id, {"H": {}, "A": {}})
        recording_status = {side: heads[side].get("status") for side in ("H", "A")}
        collaboration = collaboration_by_match.get(gm_id, {"H": {}, "A": {}})
        # A finalized Draft is deleted after promotion; RAW keeps the final
        # analyst roster so the schedule can still show who worked it. A later
        # correction Draft only adds people (e.g. a manager) to that roster.
        for side in ("H", "A"):
            recorders = heads[side].get("recorders") or {}
            if not recorders:
                continue
            roster = [
                {"uid": uid, "role": _RANK_ROLES.get(entry.get("rank"), "assistant"), "name": entry.get("name")}
                for uid, entry in recorders.items() if isinstance(entry, dict)
            ]
            known = {item["uid"] for item in roster}
            roster += [item for item in collaboration[side].get("participants") or [] if item.get("uid") not in known]
            collaboration[side] = {**collaboration[side], "participants": roster}

        score = {"home": match.score.home, "away": match.score.away}
        for side, key in (("H", "home"), ("A", "away")):
            own_score = (collaboration[side].get("score") or {}).get(key)
            if recording_status[side] != "final" and isinstance(own_score, int):
                score[key] = own_score

        def _input_state(side: Side) -> dict[str, Any]:
            raw_status = recording_status[side]
            lifecycle = "final" if raw_status == "final" else collaboration[side].get("status") or "ready"
            return {
                "rawStatus": raw_status,
                "completed": lifecycle == "final",
                "lifecycleStatus": lifecycle,
            }
        matches.append({
            "gmId": gm_id, "date": match.date, "kickoffTime": match.kickoffTime,
            "leagueId": match.leagueId, "seasonId": match.seasonId, "round": match.round,
            "stadiumId": match.stadiumId, "stadiumName": _display_name(stadium, match.stadiumId),
            "home": {"teamId": match.homeTeamId, "name": _display_name(home, match.homeTeamId)},
            "away": {"teamId": match.awayTeamId, "name": _display_name(away, match.awayTeamId)},
            "score": score,
            "inputStatus": {
                "H": _input_state("H"),
                "A": _input_state("A"),
            },
            "collaboration": collaboration,
        })
    merged = covered_matches + matches
    return {"status": "ok", "matches": sorted(merged, key=lambda item: (item["date"], item["kickoffTime"] or "", item["gmId"]))}


@router.get("/match-input/analyst-dashboard", include_in_schema=False)
def read_analyst_dashboard(
    date_from: str | None = Query(default=None, max_length=20),
    date_to: str | None = Query(default=None, max_length=20),
    level: Literal["basic", "advanced"] | None = Query(default=None),
    lifecycle: Literal["ready", "H1", "H1_done", "H2", "H2_done", "final"] | None = Query(default=None),
    round_from: int | None = Query(default=None, ge=1, le=99),
    round_to: int | None = Query(default=None, ge=1, le=99),
    league: str | None = Query(default=None, max_length=64),
    season: str | None = Query(default=None, max_length=16),
    _: RequiredUser = None,
) -> dict:
    return JpdDidData().build_analyst_dashboard(
        date_from=date_from, date_to=date_to, level=level, lifecycle=lifecycle,
        round_from=round_from, round_to=round_to, league=league, season=season,
    )


@router.get("/match-input/matches/{gm_id}/bootstrap", include_in_schema=False)
def read_match_input_bootstrap(
    gm_id: str,
    side: Side = Query(...),
    phase: Literal["setup", "preview"] = Query(default="setup"),
    half: Literal["H1", "H2"] | None = Query(default=None),
    _: RequiredUser = None,
) -> dict:
    """Paint setup first; the half preview is a separate bootstrap request."""
    data = JpdDidData()
    if phase == "preview":
        if half not in {"H1", "H2"}:
            raise BackendError("Preview requires H1 or H2", status_code=422, code="preview_half_required")
        data.get_match(gm_id)
        return {"status": "ok", "gmId": gm_id, "side": side, "dashboardKpiHalves": [half],
                "dashboardKpis": data.read_match_dashboard_kpis_bootstrap(gm_id, [half])}
    return {"status": "ok", **data.build_input_bootstrap(gm_id, side)}


@router.get("/match-input/matches/{gm_id}/dashboard-kpis", include_in_schema=False)
def read_match_dashboard_kpis(
    gm_id: str,
    half: Literal["all", "H1", "H2"] = Query(default="all"),
    _: RequiredUser = None,
) -> dict:
    data = JpdDidData()
    data.get_match(gm_id)
    return {
        "status": "ok", "gmId": gm_id, "half": half,
        "kpis": data.read_match_dashboard_kpis(gm_id, half=half),
    }


@router.get("/match-input/matches/{gm_id}/lobby-state", include_in_schema=False)
def read_lobby_state(gm_id: str, _: RequiredUser = None) -> dict:
    return {'status': 'ok', 'gmId': gm_id, 'sides': lobby_state(JpdDidData(), gm_id)}


@router.get("/match-input/matches/{gm_id}/input-setup", include_in_schema=False)
def read_lobby_setup(gm_id: str, _: RequiredUser = None) -> dict:
    return {'status': 'ok', 'gmId': gm_id, 'inputSetup': JpdDidData().get_input_setup(gm_id)}


@router.get("/match-input/matches/{gm_id}/squads", include_in_schema=False)
def read_match_squads(gm_id: str, _: RequiredUser = None) -> dict:
    data = JpdDidData()
    match = data.get_match(gm_id)
    result, cached = data.get_or_create_input_squads(gm_id, match)
    return {
        "status": "ok", "gmId": gm_id, "homeTeamId": match.homeTeamId, "awayTeamId": match.awayTeamId,
        "H": result["H"], "A": result["A"],
        "cached": cached,
        "inputStatus": data.get_recording_input_states(gm_id),
        "inputSetup": data.get_input_setup(gm_id),
        "matchSnapshot": {
            "leagueId": match.leagueId, "seasonId": match.seasonId, "round": match.round,
            "date": match.date, "kickoffTime": match.kickoffTime, "stadiumId": match.stadiumId,
            "matchType": match.matchType, "homeTeamId": match.homeTeamId, "awayTeamId": match.awayTeamId,
        },
    }


@router.get("/match-input/drafts/{gm_id}/{side}", response_model=DraftResponse | DraftMissingResponse, include_in_schema=False)
def get_draft(gm_id: str, side: Side, _: RequiredUser = None) -> DraftResponse | DraftMissingResponse:
    try:
        data = JpdDidData()
        document = data.get_input_draft(gm_id, side)
        # read_snapshot maps exhausted transient contention to BackendError
        # draft_snapshot_busy/503. Let the common error handler return it;
        # only a genuine NotFound may become a missing Draft below.
        # A primary can be registered before its first lifecycle snapshot. That
        # is a normal empty collaborative Draft, not a malformed API response.
        if not document.get("payload"):
            return DraftMissingResponse(status="missing", gmId=gm_id, side=side)
        return _draft_response(document)
    except NotFoundError:
        # A side without a draft is the normal first-entry condition.
        room = room_state(data, gm_id, side)
        return DraftMissingResponse(status="missing", gmId=gm_id, side=side, revision=room['revision'], roomEpoch=room['roomEpoch'], closed=room['closed'])


@router.get("/match-input/matches/{gm_id}/recordings/{side}/input-state", response_model=DraftResponse, include_in_schema=False)
def get_final_raw_input_state(gm_id: str, side: Side, _: RequiredUser = None) -> DraftResponse:
    """Read a final RAW recording as an input-screen snapshot without creating a Draft."""
    return _draft_response(JpdDidData().read_input_state_from_raw(gm_id, side))


@router.get("/match-input/approvals", include_in_schema=False, dependencies=[Depends(manager_user)])
def list_approvals() -> dict:
    data = JpdDidData()
    drafts = data.list_input_drafts(recorder_level="basic", status="final")
    gm_ids = {str(item.get("gmId") or "") for item in drafts}
    matches = data.get_documents_by_ids("matches", gm_ids)

    match_by_draft: dict[str, dict] = {}
    team_ids: set[str] = set()
    for item in drafts:
        gm_id = str(item.get("gmId") or "")
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        snapshot = payload.get("matchSnapshot") if isinstance(payload.get("matchSnapshot"), dict) else {}
        match = matches.get(gm_id) or snapshot
        match_by_draft[gm_id] = match
        team_ids.update(str(match.get(key) or "") for key in ("homeTeamId", "awayTeamId"))

    teams = data.get_documents_by_ids("teams", team_ids)
    result = []
    for item in drafts:
        gm_id = str(item.get("gmId") or "")
        side = item.get("side")
        match = match_by_draft.get(gm_id, {})
        team_id = str((match.get("awayTeamId") if side == "A" else match.get("homeTeamId")) or "")
        team = teams.get(team_id, {})
        team_name = str(team.get("nameKr") or team.get("name") or team.get("nameShort") or team_id or "팀 정보 없음")
        result.append({
            "gmId": gm_id,
            "side": side,
            "teamId": team_id,
            "teamName": team_name,
            "updatedAt": item.get("updatedAt"),
            "payload": item["payload"],
        })
    return {"status": "ok", "drafts": result}


@router.post("/match-input/preview", include_in_schema=False)
def calculate_input_preview(request: InputPreviewRequest, _: RequiredUser = None) -> Response:
    """Calculate preview KPI and per-record eligibility without Firestore I/O."""
    # Use the actual calculation inputs as the version, including unsaved edits.
    source = tuple(
        (
            item.id or f"record-{index}", item.half, item.halfSeconds, item.seq,
            item.act, item.res, item.area, item.playerId,
            item.shootPosX, item.shootPosY, item.shootDspRange, item.isShot,
        )
        for index, item in enumerate(request.records)
        if request.half is None or item.half == request.half
    )
    if len(source) <= 2_000:
        # Concurrent requests with this version share the first calculation.
        with _preview_locks[hash(source) % len(_preview_locks)]:
            body = _cached_preview_body(source)
    else:
        body = _preview_body(source)
    return Response(content=body, media_type="application/json")


_preview_locks = tuple(Lock() for _ in range(16))
_preview_json = TypeAdapter(dict)


def _preview_body(source: tuple[tuple, ...]) -> bytes:
    records = [
        KpiRecord(
            id=record_id, half=half, seconds=seconds, seq=seq, act=act, res=res, area=area,
            player_id=player_id, shoot_pos_x=shoot_x, shoot_pos_y=shoot_y,
            shoot_dsp_range=shoot_dsp_range, is_shot=is_shot,
        )
        for (record_id, half, seconds, seq, act, res, area, player_id,
             shoot_x, shoot_y, shoot_dsp_range, is_shot) in source
    ]
    result = calculate_kpis(records)
    return _preview_json.dump_json({
        "status": "ok",
        "kpis": result.team_kpi,
        "flags": {
            record_id: {
                "isTap": flag.is_tap, "isDap": flag.is_dap, "isDapSuccess": flag.is_dap_success,
                "isShot": flag.is_shot, "isGoal": flag.is_goal,
            }
            for record_id, flag in result.flags.items()
        },
        "paths": [
            {"id": path.id, "recordIds": list(path.record_ids), "type": path.path_type, "ttp": path.ttp}
            for path in result.paths
        ],
    })


_cached_preview_body = lru_cache(maxsize=32)(_preview_body)


@router.get("/match-input/recorder-profile", include_in_schema=False)
def get_recorder_profile(user: RequiredUser = None) -> dict:
    profile = JpdDidData().get_recorder_profile(user.uid)
    return {"status": "ok", "name": profile.get("name") or user.uid, "level": "advanced" if profile.get("level") == "advanced" else "basic"}


@router.post("/match-input/recorder-profile", include_in_schema=False)
def ensure_recorder_profile(request: RecorderProfileRequest, user: RequiredUser = None) -> dict:
    name = registered_login_name(user.uid) or user.claims.get('name') or user.claims.get('email') or request.name
    profile = JpdDidData().ensure_recorder_profile(user.uid, name=name)
    return {"status": "ok", "name": profile.get("name") or user.uid, "level": "advanced" if profile.get("level") == "advanced" else "basic"}


def _join_draft_with_diagnostics(data, gm_id, side, request, user, *, source):
    attempt_id = str(uuid4())
    started = monotonic()
    fields = {'uid': user.uid, 'attemptId': attempt_id, 'source': source, 'requestedRole': request.role}
    log_draft_event('join_started', gm_id, side, **fields)
    try:
        document = data.join_input_draft_participant(
            gm_id, side, user_id=user.uid, role=request.role, display_name=request.displayName,
        )
    except Exception as exc:
        log_draft_event('join_failed', gm_id, side, level=logging.WARNING, **fields,
                        code=getattr(exc, 'code', 'internal_error'), errorType=type(exc).__name__,
                        elapsedMs=round((monotonic() - started) * 1000))
        raise
    log_draft_event('join_succeeded', gm_id, side, **fields, **draft_context(document, user.uid),
                    elapsedMs=round((monotonic() - started) * 1000))
    return document


@router.post("/match-input/drafts/{gm_id}/{side}/participants", include_in_schema=False)
def join_draft_participant(gm_id: str, side: Side, request: ParticipantJoinRequest, user: RequiredUser = None) -> dict:
    data = JpdDidData()
    # The selected fixture must exist even before its first Draft is created.
    data.get_match(gm_id)
    document = _join_draft_with_diagnostics(data, gm_id, side, request, user, source='participants')
    return {
        "status": "ok", "gmId": gm_id, "side": side,
        "primaryUid": document.get("primaryUid"), "participants": document.get("participants", {}),
        'revision': int(document.get('revision') or 0), 'roomEpoch': int(document.get('roomEpoch') or 0),
        "role": (document.get("participants", {}).get(user.uid) or {}).get("role"),
        # Lifecycle (clock, half end, final update) belongs to the primary. A
        # manager in a correction Draft has no primary above it, so it owns it.
        "control": document.get("primaryUid") == user.uid or (
            not document.get("primaryUid") and (document.get("participants", {}).get(user.uid) or {}).get("role") == 'manager'),
    }


@router.post("/match-input/drafts/{gm_id}/{side}/enter", response_model=DraftEnterResponse, include_in_schema=False)
def enter_draft(gm_id: str, side: Side, request: ParticipantJoinRequest, user: RequiredUser = None) -> DraftEnterResponse:
    """Join once, then load the input screen's independent data in parallel.

    The existing participant, draft, squads, and setup routes remain available
    as recovery paths.  This route removes their sequential round trips from
    the normal DidInput entry path.
    """
    data = JpdDidData()
    match = data.get_match(gm_id)
    participant_document = _join_draft_with_diagnostics(data, gm_id, side, request, user, source='enter')
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="input-enter") as executor:
        squads_future = executor.submit(data.get_or_create_input_squads, gm_id, match)
        setup_future = executor.submit(data.get_input_setup, gm_id)
        draft_future = executor.submit(data.get_input_draft, gm_id, side, include_setup=False)
        squads, _ = squads_future.result()
        input_setup = setup_future.result()
        try:
            document = draft_future.result()
        except NotFoundError:
            draft: DraftResponse | DraftMissingResponse = DraftMissingResponse(status="missing", gmId=gm_id, side=side)
        else:
            draft = (
                _draft_response(document, input_setup.get(side))
                if document.get("payload")
                else DraftMissingResponse(status="missing", gmId=gm_id, side=side)
            )
    participants = participant_document.get("participants", {})
    return DraftEnterResponse(
        gmId=gm_id,
        side=side,
        participant={
            "primaryUid": participant_document.get("primaryUid"),
            "participants": participants,
            "role": (participants.get(user.uid) or {}).get("role"),
            "control": participant_document.get("primaryUid") == user.uid or (
                not participant_document.get("primaryUid") and (participants.get(user.uid) or {}).get("role") == 'manager'),
        },
        draft=draft,
        squads=squads,
        inputSetup=input_setup,
    )


@router.post('/match-input/drafts/{gm_id}/{side}/correction-access', include_in_schema=False)
def read_correction_access(gm_id: str, side: Side, request: ParticipantJoinRequest, user: RequiredUser = None) -> dict:
    data = JpdDidData()
    fields = ['primaryUid', 'participants', 'revision', 'roomEpoch', 'status', 'sharedState.halfStatus', 'payload.status']
    current = data._input_setup_reference(gm_id, side).get(field_paths=fields, retry=None, timeout=10).to_dict() or {}
    participant = data.resolve_input_draft_participant(
        gm_id, side, current, user_id=user.uid, role=request.role, display_name=request.displayName, correction=True,
    )
    return {**correction_access(participant, user.uid), 'revision': int(current.get('revision') or 0),
            'roomEpoch': int(current.get('roomEpoch') or 0)}


@router.post("/match-input/drafts/{gm_id}/{side}/restore-raw", response_model=DraftRestoreResponse, include_in_schema=False)
def restore_raw_to_draft(gm_id: str, side: Side, user: RequiredUser = None, request: RestoreCommandRequest | None = None) -> DraftRestoreResponse:
    if not request:
        raise BackendError('RAW restoration requires a command ID and server version', status_code=422, code='command_required')
    data = JpdDidData()
    def admit(current):
        return data.resolve_input_draft_participant(
            gm_id, side, current, user_id=user.uid, role=request.role, display_name=request.displayName, correction=True,
        )

    receipt = restore_command(data, gm_id, side, request, user.uid, admission=admit)
    document = data.get_input_draft(gm_id, side)
    response = _draft_response(document)
    response.commandId = receipt['commandId']
    response.savedRevision = receipt['savedRevision']
    _publish_draft_response(response)
    access = correction_access(document, user.uid)
    if not access['control'] or access['level'] != 'advanced':
        raise BackendError('RAW correction access changed', status_code=403, code='primary_required')
    return DraftRestoreResponse(**dict(response), participant=access)


@router.post("/match-input/drafts/{gm_id}/{side}/promote-h1", response_model=PromotionResponse, include_in_schema=False)
def promote_h1(gm_id: str, side: Side, user: RequiredUser = None) -> PromotionResponse:
    data = JpdDidData()
    draft = data.get_input_draft(gm_id, side)
    if draft.get("primaryUid") and draft["primaryUid"] != user.uid:
        raise BackendError("Only the primary analyst can confirm halftime", status_code=403, code="primary_required")
    payload = MatchInputPayload.model_validate(draft["payload"])
    if payload.recorderLevel != "advanced":
        raise BackendError("Only the primary analyst can confirm halftime", status_code=409, code="primary_required")
    # H1 end is a Draft checkpoint, never a partial RAW write.
    return PromotionResponse(status="ok", gmId=gm_id, side=side, recordsSaved=0, cardsSaved=0, draftDeleted=False)


@router.post("/match-input/drafts/{gm_id}/{side}/finalize", response_model=PromotionResponse, include_in_schema=False)
def finalize_advanced(gm_id: str, side: Side, user: RequiredUser = None, request: FinalizeCommandRequest | None = None) -> PromotionResponse:
    data = JpdDidData()
    if not request:
        raise BackendError('Final update requires a command ID and server version', status_code=422, code='command_required')

    def promote(draft):
        try:
            payload = MatchInputPayload.model_validate(draft['payload'])
        except ValidationError as error:
            raise BackendError('최종 갱신용 Draft의 형식이 올바르지 않습니다.',
                               status_code=422, code='finalize_invalid_draft') from error
        return _promote(data, payload, draft, user.uid, status='final', halves={'H1', 'H2'}, delete_draft=False).model_dump(mode='json')
    return PromotionResponse.model_validate(finalize_command(data, gm_id, side, request, user.uid, promote))


@router.post("/match-input/approvals/{gm_id}/{side}/promote", response_model=PromotionResponse, include_in_schema=False)
def approve_basic(gm_id: str, side: Side, user: ManagerUser) -> PromotionResponse:
    data = JpdDidData()
    draft = data.get_input_draft(gm_id, side)
    payload = MatchInputPayload.model_validate(draft["payload"])
    if payload.recorderLevel != "basic" or payload.status != "final":
        raise BackendError("Only submitted basic drafts can be approved", status_code=409, code="draft_not_awaiting_approval")
    return _promote(data, payload, draft, user.uid, status="final", halves={"H1", "H2"}, delete_draft=True)


def _save_batch_mutation(gm_id: str, side: Side, request: BatchWriteRequest, user: CurrentUser) -> dict:
    commands = []
    for entry in request.commands:
        parsed = (DraftWriteRequest if entry.kind == 'draft' else InputSetupWriteRequest).model_validate(entry.request)
        if not parsed.commandId or parsed.payload.gmId != gm_id or parsed.payload.side != side:
            raise BackendError('Batch command target/ID mismatch', status_code=422, code='draft_target_mismatch')
        commands.append((entry.kind, parsed))
    with draft_mutations.hold(gm_id, side):
        data = JpdDidData()
        match = data.get_match(gm_id)
        for _, parsed in commands:
            snapshot = parsed.payload.matchSnapshot
            if snapshot and (snapshot.homeTeamId != match.homeTeamId or snapshot.awayTeamId != match.awayTeamId):
                raise BackendError('Draft match snapshot mismatch', status_code=422, code='draft_match_mismatch')
        return execute_batch(data, gm_id, side, commands, user.uid)


@router.post('/match-input/drafts/{gm_id}/{side}/commands', include_in_schema=False)
def save_batch(gm_id: str, side: Side, request: BatchWriteRequest, user: RequiredUser = None) -> dict:
    response = _save_batch_mutation(gm_id, side, request, user)
    if response.get('event'):
        draft_sockets.publish(gm_id, side, {'type': 'mutation', 'event': response['event']})
    return response


def _save_draft_mutation(gm_id: str, side: Side, request: DraftWriteRequest, user: CurrentUser) -> DraftResponse | LiveCommandAck:
    if request.payload.gmId != gm_id or request.payload.side != side:
        raise BackendError("Draft path and payload must identify the same match side", status_code=422, code="draft_target_mismatch")
    # Every entry point (REST and socket) takes this same lock.  Firestore
    # document revisions therefore cannot race when the two analysts submit at
    # almost the same instant.
    with draft_mutations.hold(gm_id, side):
        data = JpdDidData()
        match = data.get_match(gm_id)
        snapshot = request.payload.matchSnapshot
        if snapshot and (snapshot.homeTeamId != match.homeTeamId or snapshot.awayTeamId != match.awayTeamId):
            raise BackendError("Draft match snapshot does not match this fixture", status_code=422, code="draft_match_mismatch")
        if request.commandId:
            receipt = execute_command(data, gm_id, side, 'draft', request, user.uid, defer_summary=True)
            return _command_ack(gm_id, side, receipt)
        current = data._input_setup_reference(gm_id, side).get().to_dict() or {}
        require_draft_writer(current, user.uid, control=request.syncScope in {'state', 'checkpoint'})
        document = data.save_input_draft(
            gm_id, side, payload=request.payload.model_dump(mode="python"), client_state=request.clientState,
            user_id=user.uid, sync_scope=request.syncScope, deleted_record_ids=request.deletedRecordIds,
            deleted_card_ids=request.deletedCardIds, cleared_record_player_ids=request.clearedRecordPlayerIds,
            include_events=request.syncScope not in {"state", "cards"},
        )
        input_setup = None if request.syncScope in {"state", "cards"} else data.get_input_setup(gm_id).get(side)
        return _draft_response(document, input_setup)


def _save_setup_mutation(gm_id: str, side: Side, request: InputSetupWriteRequest, user: CurrentUser) -> dict[str, Any] | LiveCommandAck | None:
    if request.payload.gmId != gm_id or request.payload.side != side:
        raise BackendError("Draft path and payload must identify the same match side", status_code=422, code="draft_target_mismatch")
    with draft_mutations.hold(gm_id, side):
        data = JpdDidData()
        if request.commandId:
            data.get_match(gm_id)
            receipt = execute_command(data, gm_id, side, 'setup', request, user.uid)
            return _command_ack(gm_id, side, receipt)
        draft = data.get_input_draft(gm_id, side)
        require_draft_writer(draft, user.uid, control=request.syncScope == 'setup')
        return data.save_input_setup(
            gm_id,
            side,
            payload=request.payload.model_dump(mode="python"),
            client_state=request.clientState,
            deleted_sub_ids=request.deletedSubIds,
            merge_substitutions=request.syncScope == "substitutions",
        )


def _command_ack(gm_id, side, receipt) -> LiveCommandAck:
    return LiveCommandAck(gmId=gm_id, side=side, commandId=receipt['commandId'], savedRevision=receipt['savedRevision'],
        revision=receipt['savedRevision'], roomEpoch=receipt.get('roomEpoch', 0), event=receipt.get('event') or {
            'type': 'resync', 'gmId': gm_id, 'side': side, 'revision': receipt['savedRevision']})


@router.put("/match-input/drafts/{gm_id}/{side}", response_model=DraftResponse | LiveCommandAck, include_in_schema=False)
def save_draft(gm_id: str, side: Side, request: DraftWriteRequest, user: RequiredUser = None) -> DraftResponse | LiveCommandAck:
    response = _save_draft_mutation(gm_id, side, request, user)
    if isinstance(response, LiveCommandAck):
        draft_sockets.publish(gm_id, side, {'type': 'mutation', 'event': response.event})
        return response
    # A card-only mutation response does not include the Draft's record
    # subcollection. Never broadcast it as a complete Draft or connected
    # analysts will replace their ACT list with that intentionally empty list.
    if request.syncScope == "cards":
        _publish_cards_response(response)
    elif request.syncScope == "state":
        _publish_state_response(response)
    else:
        _publish_draft_response(response)
    return response


@router.put("/match-input/drafts/{gm_id}/{side}/setup", include_in_schema=False)
def save_draft_setup(gm_id: str, side: Side, request: InputSetupWriteRequest, user: RequiredUser = None) -> dict | LiveCommandAck:
    """Write formation/lineup only after a real configuration action.

    This is intentionally hidden from Swagger: it is a browser collaboration
    transport, not an operator action. Records, timer and lifecycle are never
    touched here.
    """
    setup = _save_setup_mutation(gm_id, side, request, user)
    if isinstance(setup, LiveCommandAck):
        draft_sockets.publish(gm_id, side, {'type': 'mutation', 'event': setup.event})
        return setup
    if setup:
        draft_sockets.publish(gm_id, side, {"type": "setup", "gmId": gm_id, "side": side, "setup": setup})
    return {"status": "ok", "gmId": gm_id, "side": side, "inputSetup": setup}


@router.get('/match-input/drafts/{gm_id}/{side}/room', include_in_schema=False)
def get_live_room(gm_id: str, side: Side, user: RequiredUser = None) -> dict:
    room = room_state(JpdDidData(), gm_id, side)
    if user.uid not in room['participants']:
        raise BackendError('Join the Draft first', status_code=403, code='participant_required')
    return room


@router.get('/match-input/assignments', include_in_schema=False, dependencies=[Depends(manager_user)])
def list_input_assignments() -> dict:
    return {'status': 'ok', 'assignments': JpdDidData().list_input_assignments()}


@router.delete('/match-input/drafts/{gm_id}/{side}/participants/{uid}', include_in_schema=False)
def release_input_assignment(gm_id: str, side: Side, uid: str, user: ManagerUser) -> dict:
    document = JpdDidData().release_input_assignment(gm_id, side, user_id=uid, released_by=user.uid)
    return {'status': 'ok', 'gmId': gm_id, 'side': side,
            'primaryUid': document.get('primaryUid'), 'participants': document.get('participants', {})}
