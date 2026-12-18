from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, TypeVar

import portalocker

from dojoagents.sessions.atomic import (
    AtomicJsonStore,
    CorruptStoreError,
    FileStoreError,
    _atomic_write_json,
)
from dojoagents.sessions.identifiers import validate_session_id
from dojoagents.logging import LOGGER
from dojoagents.sessions.errors import (
    SessionConflictError,
    SessionDataCorruptError,
    SessionLeaseLostError,
    SessionNotFoundError,
)
from dojoagents.sessions.models import (
    BeginRunCommand,
    BlobRef,
    CheckpointRecord,
    CheckpointWrite,
    CommitTurnCommand,
    ContextComponent,
    ContextUsageQuery,
    ContextUsageSnapshot,
    ContextUsageSummary,
    EventPage,
    FinishRunCommand,
    HistoryPage,
    HistoryQuery,
    LeaseRequest,
    ObjectQuery,
    RunRecord,
    RunToolRecord,
    RunHandle,
    SessionCreateSpec,
    SessionEvent,
    SessionLease,
    SessionListQuery,
    SessionMessageRecord,
    SessionObjectPage,
    SessionObjectRecord,
    SessionObjectSpec,
    SessionPage,
    SessionPatch,
    SessionPrincipal,
    SessionRecord,
    SessionScope,
    StoreHealth,
    TurnPage,
    TurnQuery,
    TurnRecord,
    UsageQuery,
    UsageGroup,
    UsageRecord,
    UsageSummary,
    UsageTotals,
    cursor_scope_hash,
    decode_cursor,
    encode_cursor,
    utc_now,
)
from dojoagents.utils.async_runtime import run_sync_bounded

T = TypeVar("T")


def _encode(value: Any) -> Any:
    if hasattr(value, "__dataclass_fields__"):
        return _encode(asdict(value))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, frozenset)):
        return [_encode(item) for item in value]
    return value


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _scope(data: dict[str, Any]) -> SessionScope:
    return SessionScope(**data)


def _session(data: dict[str, Any]) -> SessionRecord:
    return SessionRecord(
        **{
            **data,
            "owner": _scope(data["owner"]),
            "created_at": _dt(data["created_at"]),
            "updated_at": _dt(data["updated_at"]),
        }
    )


def _message(data: dict[str, Any]) -> SessionMessageRecord:
    return SessionMessageRecord(**{**data, "created_at": _dt(data["created_at"])})


def _run(data: dict[str, Any]) -> RunRecord:
    return RunRecord(
        **{
            **data,
            "created_at": _dt(data["created_at"]),
            "updated_at": _dt(data["updated_at"]),
            "finished_at": _dt(data.get("finished_at")),
            "deadline_at": _dt(data.get("deadline_at")),
            "next_recovery_at": _dt(data.get("next_recovery_at")),
            "recovery_blocked_at": _dt(data.get("recovery_blocked_at")),
            "last_recovered_at": _dt(data.get("last_recovered_at")),
        }
    )


def _event(data: dict[str, Any]) -> SessionEvent:
    return SessionEvent(**{**data, "created_at": _dt(data["created_at"])})


def _turn(data: dict[str, Any]) -> TurnRecord:
    return TurnRecord(
        **{
            **data,
            "tool_trace": tuple(data.get("tool_trace", [])),
            "created_at": _dt(data["created_at"]),
            "updated_at": _dt(data["updated_at"]),
        }
    )


def _usage(data: dict[str, Any]) -> UsageRecord:
    return UsageRecord(
        **{
            **data,
            "created_at": _dt(data["created_at"]),
            "started_at": _dt(data.get("started_at")),
            "completed_at": _dt(data.get("completed_at")),
        }
    )


def _context_usage(data: dict[str, Any]) -> ContextUsageSnapshot:
    return ContextUsageSnapshot(
        **{
            **data,
            "components": tuple(ContextComponent(**item) for item in data.get("components", ())),
            "captured_at": _dt(data["captured_at"]),
            "reconciled_at": _dt(data.get("reconciled_at")),
        }
    )


def _checkpoint(data: dict[str, Any]) -> CheckpointRecord:
    return CheckpointRecord(
        **{
            **data,
            "created_at": _dt(data["created_at"]),
            "updated_at": _dt(data["updated_at"]),
        }
    )


def _blob(data: dict[str, Any]) -> BlobRef:
    return BlobRef(
        **{
            **data,
            "owner": _scope(data["owner"]),
            "created_at": _dt(data["created_at"]),
        }
    )


def _object(data: dict[str, Any]) -> SessionObjectRecord:
    blob = data.get("blob_ref")
    return SessionObjectRecord(
        **{
            **data,
            "blob_ref": _blob(blob) if blob else None,
            "created_at": _dt(data["created_at"]),
            "updated_at": _dt(data["updated_at"]),
        }
    )


def _lease(data: dict[str, Any]) -> SessionLease:
    return SessionLease(
        **{
            **data,
            "acquired_at": _dt(data["acquired_at"]),
            "expires_at": _dt(data["expires_at"]),
            "heartbeat_at": _dt(data["heartbeat_at"]),
        }
    )


class FileSessionStore:
    """Atomic JSON implementation of the backend-neutral SessionStore contract.

    Message bodies use the legacy-readable per-session Strands layout. A root
    ownership marker and a session UID suffix on collisions keep equal external
    session IDs from different principals isolated.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        cursor_secret: bytes,
        context_usage_history_limit: int = 1000,
    ) -> None:
        if not cursor_secret:
            raise ValueError("cursor_secret must be non-empty")
        if context_usage_history_limit <= 0:
            raise ValueError("context_usage_history_limit must be positive")
        self.root = Path(root).expanduser().resolve()
        self.cursor_secret = cursor_secret
        self.context_usage_history_limit = context_usage_history_limit
        self._documents = AtomicJsonStore(self.root, schema_version=1)
        self._state_path = self._documents.path_for("state")
        self._lock_path = self.root / ".session-store.lock"
        self._started = False

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "sessions": {},
            "owner_index": {},
            "message_index": {},
            "message_roots": {},
            "runs": {},
            "run_tools": {},
            "events": {},
            "turns": {},
            "usage": {},
            "context_usage": {},
            "context_usage_idempotency": {},
            "checkpoints": {},
            "objects": {},
            "leases": {},
            "lease_counters": {},
        }

    @staticmethod
    def _owner_key(principal: SessionPrincipal, session_id: str) -> str:
        raw = json.dumps(
            [principal.tenant_id, principal.user_id, session_id],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _run_key(principal: SessionPrincipal, run_id: str) -> str:
        raw = json.dumps(
            [principal.tenant_id, principal.user_id, run_id],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _read_state_sync(self) -> dict[str, Any]:
        try:
            state = self._documents._read_sync(self._state_path, "state")
        except CorruptStoreError as exc:
            try:
                if json.loads(self._state_path.read_text(encoding="utf-8")) == {}:
                    return self._empty_state()
            except (OSError, json.JSONDecodeError):
                pass
            raise SessionDataCorruptError(str(exc)) from exc
        except FileStoreError as exc:
            raise SessionDataCorruptError(str(exc)) from exc
        if state is None:
            return self._empty_state()
        if not isinstance(state, dict):
            raise SessionDataCorruptError("session store state must be a mapping")
        defaults = self._empty_state()
        defaults.update(state)
        return defaults

    @staticmethod
    def _message_ref(message: SessionMessageRecord) -> dict[str, Any]:
        return {"agent_id": message.agent_id, "sequence": message.sequence}

    @staticmethod
    def _message_root_marker(session: SessionRecord) -> dict[str, str]:
        return {"session_uid": session.session_uid, "session_id": session.session_id}

    @staticmethod
    def _validate_path_identifier(value: str, kind: str) -> str:
        try:
            validated = validate_session_id(value)
            if "\0" in validated:
                raise ValueError("NUL is not allowed in a path identifier")
            return validated
        except ValueError as exc:
            raise SessionDataCorruptError(f"invalid {kind} id in session store: {value!r}") from exc

    def _claim_message_root_sync(self, path: Path, session: SessionRecord) -> bool:
        marker_path = path / ".dojo-canonical-session.json"
        marker = self._message_root_marker(session)
        if marker_path.exists():
            try:
                existing = json.loads(marker_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise SessionDataCorruptError(f"invalid message root marker: {marker_path}") from exc
            if existing == marker:
                return True
            return False
        if path.exists() and any(path.iterdir()):
            return False
        _atomic_write_json(marker_path, marker)
        return True

    def _message_root_sync(self, state: dict[str, Any], session: SessionRecord) -> Path:
        roots = state.get("message_roots")
        if not isinstance(roots, dict):
            raise SessionDataCorruptError("session message roots must be a mapping")
        stored_name = roots.get(session.session_uid)
        if stored_name is not None:
            if not isinstance(stored_name, str):
                raise SessionDataCorruptError(f"invalid message root for session {session.session_id!r}")
            stored_name = self._validate_path_identifier(stored_name, "message root")
            path = self.root / stored_name
            if not self._claim_message_root_sync(path, session):
                raise SessionDataCorruptError(f"message root belongs to another session: {path}")
            return path

        session_id = self._validate_path_identifier(session.session_id, "session")
        primary = self.root / f"session_{session_id}"
        if self._claim_message_root_sync(primary, session):
            path = primary
        else:
            session_uid = self._validate_path_identifier(session.session_uid, "session uid")
            path = self.root / f"session_{session_id}__{session_uid}"
            if not self._claim_message_root_sync(path, session):
                raise SessionDataCorruptError(f"unable to claim message root for session {session.session_id!r}")
        roots[session.session_uid] = path.name
        return path

    def _message_path_sync(
        self,
        state: dict[str, Any],
        session: SessionRecord,
        agent_id: str,
        sequence: int,
    ) -> Path:
        safe_agent_id = self._validate_path_identifier(agent_id, "agent")
        if not isinstance(sequence, int) or sequence < 0:
            raise SessionDataCorruptError(f"invalid message sequence: {sequence!r}")
        return self._message_root_sync(state, session) / "agents" / f"agent_{safe_agent_id}" / "messages" / f"message_{sequence}.json"

    @staticmethod
    def _message_document(message: SessionMessageRecord) -> dict[str, Any]:
        from dojoagents.sessions.compat.strands import canonical_to_strands

        timestamp = message.created_at.isoformat()
        return {
            "message": canonical_to_strands(message),
            "message_id": message.sequence,
            "redact_message": None,
            "created_at": timestamp,
            "updated_at": timestamp,
            "dojo_canonical": _encode(message),
        }

    def _read_message_sync(
        self,
        state: dict[str, Any],
        session: SessionRecord,
        agent_id: str,
        sequence: int,
    ) -> SessionMessageRecord:
        path = self._message_path_sync(state, session, agent_id, sequence)
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise SessionDataCorruptError(f"indexed message is missing: {path}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionDataCorruptError(f"invalid message file: {path}") from exc
        canonical = document.get("dojo_canonical") if isinstance(document, dict) else None
        if not isinstance(canonical, dict):
            raise SessionDataCorruptError(f"message file has no canonical record: {path}")
        try:
            message = _message(canonical)
        except (KeyError, TypeError, ValueError) as exc:
            raise SessionDataCorruptError(f"invalid canonical message record: {path}") from exc
        if message.session_uid != session.session_uid or message.session_id != session.session_id or message.agent_id != agent_id or message.sequence != sequence:
            raise SessionDataCorruptError(f"message file identity mismatch: {path}")
        return message

    def _write_message_sync(
        self,
        state: dict[str, Any],
        session: SessionRecord,
        message: SessionMessageRecord,
        *,
        indexed: bool,
    ) -> None:
        if message.session_uid != session.session_uid or message.session_id != session.session_id:
            raise SessionConflictError("message does not belong to run session")
        path = self._message_path_sync(state, session, message.agent_id, message.sequence)
        if indexed:
            existing = self._read_message_sync(state, session, message.agent_id, message.sequence)
            if existing != message:
                if replace(existing, state=message.state) != message:
                    raise SessionConflictError("message sequence conflict")
            else:
                return
        _atomic_write_json(path, self._message_document(message))

    @staticmethod
    def _message_refs_sync(state: dict[str, Any], session_uid: str) -> list[dict[str, Any]]:
        index = state.get("message_index")
        if not isinstance(index, dict):
            raise SessionDataCorruptError("session message index must be a mapping")
        refs = index.setdefault(session_uid, [])
        if not isinstance(refs, list) or any(not isinstance(item, dict) or not isinstance(item.get("agent_id"), str) or not isinstance(item.get("sequence"), int) for item in refs):
            raise SessionDataCorruptError(f"invalid message index for session {session_uid!r}")
        return refs

    def _migrate_legacy_messages_sync(self, state: dict[str, Any]) -> None:
        legacy = state.get("messages")
        if legacy is None:
            return
        if not isinstance(legacy, dict):
            raise SessionDataCorruptError("legacy session messages must be a mapping")
        for session_uid, items in legacy.items():
            session_data = state["sessions"].get(session_uid)
            if session_data is None or not isinstance(items, list):
                raise SessionDataCorruptError(f"invalid legacy messages for session {session_uid!r}")
            session = _session(session_data)
            refs = self._message_refs_sync(state, session_uid)
            for item in items:
                try:
                    message = _message(item)
                except (KeyError, TypeError, ValueError) as exc:
                    raise SessionDataCorruptError(f"invalid legacy message for session {session.session_id!r}") from exc
                ref = self._message_ref(message)
                indexed = ref in refs
                self._write_message_sync(state, session, message, indexed=indexed)
                if not indexed:
                    refs.append(ref)
            refs.sort(key=lambda item: (item["agent_id"], item["sequence"]))
            state["sessions"][session_uid] = _encode(replace(session, message_count=len(refs)))
        state.pop("messages", None)

    def _transaction_sync(self, write: bool, callback: Callable[[dict[str, Any]], T]) -> T:
        self.root.mkdir(parents=True, exist_ok=True)
        # portalocker defaults to NON_BLOCKING; under heartbeat + event flush contention
        # a short timeout surfaces as AlreadyLocked([Errno 35] Resource temporarily unavailable)
        # and strands wraps that into a fatal EventLoopException.
        last_exc: Exception | None = None
        for attempt in range(1, 8):
            try:
                with portalocker.Lock(str(self._lock_path), mode="a+", timeout=60):
                    state = self._read_state_sync()
                    result = callback(state)
                    if write:
                        self._documents._write_sync(self._state_path, state)
                    return result
            except portalocker.exceptions.AlreadyLocked as exc:
                last_exc = exc
                LOGGER.warning(
                    "Session store lock busy (attempt %d/7); retrying: path=%s",
                    attempt,
                    self._lock_path,
                )
                time.sleep(min(0.05 * (2 ** (attempt - 1)), 1.0))
        assert last_exc is not None
        raise last_exc

    async def _transaction(self, write: bool, callback: Callable[[dict[str, Any]], T]) -> T:
        return await run_sync_bounded(self._transaction_sync, write, callback)

    def _session_for(self, state: dict[str, Any], principal: SessionPrincipal, session_id: str) -> SessionRecord:
        uid = state["owner_index"].get(self._owner_key(principal, session_id))
        data = state["sessions"].get(uid) if uid else None
        if data is None:
            raise SessionNotFoundError(f"session {session_id!r} not found")
        return _session(data)

    def _session_for_run(self, state: dict[str, Any], principal: SessionPrincipal, run_id: str) -> tuple[SessionRecord, RunRecord]:
        data = state["runs"].get(self._run_key(principal, run_id))
        if data is None:
            raise SessionNotFoundError(f"run {run_id!r} not found")
        run = _run(data)
        session = _session(state["sessions"][run.session_uid])
        if session.owner != SessionScope.from_principal(principal):
            raise SessionNotFoundError(f"run {run_id!r} not found")
        return session, run

    @staticmethod
    def _check_version(actual: int, expected: int) -> None:
        if actual != expected:
            raise SessionConflictError(f"expected version {expected}, got {actual}")

    @staticmethod
    def _checkpoint_key(namespace: str, key: str) -> str:
        return hashlib.sha256(f"{namespace}\0{key}".encode("utf-8")).hexdigest()

    @staticmethod
    def _validate_lease(state: dict[str, Any], session_uid: str, lease: SessionLease) -> SessionLease:
        current_data = state["leases"].get(session_uid)
        if current_data is None:
            raise SessionLeaseLostError("session lease is no longer active")
        current = _lease(current_data)
        if current.lease_id != lease.lease_id or current.fencing_token != lease.fencing_token:
            raise SessionLeaseLostError("session lease fencing token is stale")
        if current.expires_at <= utc_now():
            raise SessionLeaseLostError("session lease has expired")
        return current

    @staticmethod
    def _matched_lease(state: dict[str, Any], session_uid: str, lease: SessionLease) -> SessionLease:
        """Identity check without expiry — used to revive same-holder leases after expiry."""
        current_data = state["leases"].get(session_uid)
        if current_data is None:
            raise SessionLeaseLostError("session lease is no longer active")
        current = _lease(current_data)
        if current.lease_id != lease.lease_id or current.fencing_token != lease.fencing_token:
            raise SessionLeaseLostError("session lease fencing token is stale")
        if current.holder_id != lease.holder_id:
            raise SessionLeaseLostError("session lease holder mismatch")
        return current

    @staticmethod
    def _lease_duration_seconds(lease: SessionLease) -> float:
        return max((lease.expires_at - lease.heartbeat_at).total_seconds(), 60.0)

    @classmethod
    def _extend_lease(
        cls,
        state: dict[str, Any],
        session_uid: str,
        current: SessionLease,
        *,
        now: datetime | None = None,
    ) -> SessionLease:
        moment = now or utc_now()
        duration = cls._lease_duration_seconds(current)
        renewed = replace(
            current,
            expires_at=moment + timedelta(seconds=duration),
            heartbeat_at=moment,
        )
        state["leases"][session_uid] = _encode(renewed)
        return renewed

    async def startup(self) -> None:
        def initialize(state: dict[str, Any]) -> None:
            self._migrate_legacy_messages_sync(state)

        await self._transaction(True, initialize)
        self._started = True

    async def health(self) -> StoreHealth:
        try:
            await self._transaction(False, lambda state: len(state["sessions"]))
            return StoreHealth(healthy=True, provider="file", schema_version=1)
        except Exception as exc:
            LOGGER.exception("FileSessionStore health check failed")
            return StoreHealth(healthy=False, provider="file", schema_version=1, detail=str(exc))

    async def shutdown(self) -> None:
        self._started = False

    async def create_session(self, principal: SessionPrincipal, spec: SessionCreateSpec) -> SessionRecord:
        def operation(state: dict[str, Any]) -> SessionRecord:
            owner_key = self._owner_key(principal, spec.session_id)
            if owner_key in state["owner_index"]:
                raise SessionConflictError(f"session {spec.session_id!r} already exists")
            now = utc_now()
            record = SessionRecord(
                session_uid=str(uuid.uuid4()),
                session_id=spec.session_id,
                owner=SessionScope.from_principal(principal),
                harness_id=spec.harness_id,
                harness_version=spec.harness_version,
                harness_state_schema_version=spec.harness_state_schema_version,
                title=spec.title,
                model=spec.model,
                metadata=spec.metadata,
                created_at=now,
                updated_at=now,
            )
            state["sessions"][record.session_uid] = _encode(record)
            state["owner_index"][owner_key] = record.session_uid
            return record

        return await self._transaction(True, operation)

    async def get_session(self, principal: SessionPrincipal, session_id: str) -> SessionRecord:
        return await self._transaction(False, lambda state: self._session_for(state, principal, session_id))

    async def list_sessions(self, principal: SessionPrincipal, query: SessionListQuery) -> SessionPage:
        def operation(state: dict[str, Any]) -> SessionPage:
            owner = SessionScope.from_principal(principal)
            records = [
                _session(data) for data in state["sessions"].values() if _scope(data["owner"]) == owner and (query.archived is None or bool(data["archived"]) == query.archived)
            ]
            records.sort(key=lambda item: (item.updated_at, item.session_uid), reverse=True)
            filters = {"archived": query.archived}
            scope_hash = cursor_scope_hash(principal.tenant_id, principal.user_id, filters)
            if query.cursor:
                payload = decode_cursor(query.cursor, self.cursor_secret, scope_hash)
                marker = (
                    datetime.fromisoformat(payload["sort"][0]),
                    str(payload["sort"][1]),
                )
                records = [item for item in records if (item.updated_at, item.session_uid) < marker]
            page_items = records[: query.limit]
            next_cursor = None
            if len(records) > query.limit:
                last = page_items[-1]
                next_cursor = encode_cursor(
                    {
                        "sort": [last.updated_at.isoformat(), last.session_uid],
                        "direction": "next",
                        "scope_hash": scope_hash,
                    },
                    self.cursor_secret,
                )
            return SessionPage(items=tuple(page_items), next_cursor=next_cursor)

        return await self._transaction(False, operation)

    async def update_session(
        self,
        principal: SessionPrincipal,
        session_id: str,
        patch: SessionPatch,
        expected_version: int,
    ) -> SessionRecord:
        def operation(state: dict[str, Any]) -> SessionRecord:
            current = self._session_for(state, principal, session_id)
            self._check_version(current.version, expected_version)
            updated = replace(
                current,
                title=current.title if patch.title is None else patch.title,
                archived=current.archived if patch.archived is None else patch.archived,
                metadata=current.metadata if patch.metadata is None else patch.metadata,
                version=current.version + 1,
                updated_at=utc_now(),
            )
            state["sessions"][current.session_uid] = _encode(updated)
            return updated

        return await self._transaction(True, operation)

    async def archive_session(self, principal: SessionPrincipal, session_id: str, expected_version: int) -> SessionRecord:
        return await self.update_session(principal, session_id, SessionPatch(archived=True), expected_version)

    async def load_history(self, principal: SessionPrincipal, session_id: str, query: HistoryQuery) -> HistoryPage:
        def operation(state: dict[str, Any]) -> HistoryPage:
            session = self._session_for(state, principal, session_id)
            refs = self._message_refs_sync(state, session.session_uid)
            records = [self._read_message_sync(state, session, item["agent_id"], item["sequence"]) for item in refs]
            records = [item for item in records if item.state == "committed" and item.visibility == "conversation"]
            if query.agent_id:
                records = [item for item in records if item.agent_id == query.agent_id]
            records.sort(key=lambda item: item.sequence)
            if query.cursor:
                scope_hash = cursor_scope_hash(
                    principal.tenant_id,
                    principal.user_id,
                    {"session_id": session_id, "agent_id": query.agent_id},
                )
                marker = int(decode_cursor(query.cursor, self.cursor_secret, scope_hash)["sort"][0])
                records = [item for item in records if item.sequence > marker]
            page = records[: query.limit]
            next_cursor = None
            if len(records) > query.limit:
                scope_hash = cursor_scope_hash(
                    principal.tenant_id,
                    principal.user_id,
                    {"session_id": session_id, "agent_id": query.agent_id},
                )
                next_cursor = encode_cursor(
                    {
                        "sort": [page[-1].sequence],
                        "direction": "next",
                        "scope_hash": scope_hash,
                    },
                    self.cursor_secret,
                )
            return HistoryPage(tuple(page), next_cursor)

        return await self._transaction(False, operation)

    async def list_turns(self, principal: SessionPrincipal, session_id: str, query: TurnQuery) -> TurnPage:
        def operation(state: dict[str, Any]) -> TurnPage:
            session = self._session_for(state, principal, session_id)
            marker = query.after_sequence
            scope_hash = cursor_scope_hash(principal.tenant_id, principal.user_id, {"session_id": session_id})
            if query.cursor:
                marker = max(marker, int(decode_cursor(query.cursor, self.cursor_secret, scope_hash)["sort"][0]))
            records = sorted(
                (item for item in state["turns"].get(session.session_uid, []) if item["sequence"] > marker),
                key=lambda item: item["sequence"],
            )
            page = [_turn(item) for item in records[: query.limit]]
            next_cursor = None
            if len(records) > query.limit:
                next_cursor = encode_cursor(
                    {
                        "sort": [page[-1].sequence],
                        "direction": "next",
                        "scope_hash": scope_hash,
                    },
                    self.cursor_secret,
                )
            return TurnPage(tuple(page), next_cursor)

        return await self._transaction(False, operation)

    async def read_events(self, principal: SessionPrincipal, run_id: str, after_seq: int, limit: int) -> EventPage:
        def operation(state: dict[str, Any]) -> EventPage:
            self._session_for_run(state, principal, run_id)
            records = sorted(
                (_event(item) for item in state["events"].get(self._run_key(principal, run_id), [])),
                key=lambda item: item.sequence,
            )
            records = [item for item in records if item.sequence > after_seq]
            page = records[:limit]
            return EventPage(
                tuple(page),
                str(page[-1].sequence) if len(records) > limit and page else None,
            )

        return await self._transaction(False, operation)

    async def read_offline_events(self, principal: SessionPrincipal, run_id: str, *, after_seq: int, limit: int) -> EventPage:
        return await self.read_events(principal, run_id, after_seq, limit)

    async def get_usage(self, principal: SessionPrincipal, session_id: str, query: UsageQuery) -> UsageSummary:
        def operation(state: dict[str, Any]) -> UsageSummary:
            session = self._session_for(state, principal, session_id)
            records = [_usage(item) for item in state["usage"].get(session.session_uid, [])]
            if query.run_id:
                records = [item for item in records if item.run_id == query.run_id or (query.include_children and item.parent_run_id == query.run_id)]
            if query.provider:
                records = [item for item in records if item.provider == query.provider]
            if query.turn_id:
                records = [item for item in records if item.turn_id == query.turn_id]
            if query.model:
                records = [item for item in records if item.model == query.model]
            if query.category:
                records = [item for item in records if item.category == query.category]
            if query.quality:
                records = [item for item in records if item.quality == query.quality]
            if query.status:
                records = [item for item in records if item.status == query.status]
            if query.agent_id:
                records = [item for item in records if item.agent_id == query.agent_id]
            if query.from_time:
                records = [item for item in records if (item.completed_at or item.created_at) >= query.from_time]
            if query.to_time:
                records = [item for item in records if (item.completed_at or item.created_at) <= query.to_time]
            records.sort(
                key=lambda item: (
                    item.completed_at or item.created_at,
                    item.invocation_index,
                    item.usage_id,
                )
            )

            def totals(items: list[UsageRecord]) -> UsageTotals:
                return UsageTotals(
                    input_tokens=sum(item.input_tokens for item in items),
                    output_tokens=sum(item.output_tokens for item in items),
                    total_tokens=sum(item.effective_total_tokens for item in items),
                    reasoning_tokens=sum(item.reasoning_tokens for item in items),
                    cache_read_tokens=sum(item.cache_read_tokens for item in items),
                    cache_write_tokens=sum(item.cache_write_tokens for item in items),
                    calls=len(items),
                    cost_microunits=sum(item.cost_microunits or 0 for item in items),
                )

            grouped: dict[tuple[str, ...], list[UsageRecord]] = {}
            for item in records:
                key = tuple(str(getattr(item, dimension) or "") for dimension in query.group_by)
                grouped.setdefault(key, []).append(item)
            groups = tuple(
                UsageGroup(
                    dimensions=dict(zip(query.group_by, key)),
                    totals=totals(items),
                )
                for key, items in sorted(grouped.items())
            )
            all_totals = totals(records)
            scope_filters = {
                "session_id": session_id,
                "run_id": query.run_id,
                "turn_id": query.turn_id,
                "provider": query.provider,
                "model": query.model,
                "category": query.category,
                "quality": query.quality,
                "status": query.status,
                "agent_id": query.agent_id,
                "group_by": list(query.group_by),
            }
            scope_hash = cursor_scope_hash(principal.tenant_id, principal.user_id, scope_filters)
            offset = 0
            if query.cursor:
                cursor = decode_cursor(query.cursor, self.cursor_secret, scope_hash)
                sort = cursor.get("sort")
                if not isinstance(sort, list) or not sort or not isinstance(sort[0], int):
                    raise ValueError("invalid usage cursor")
                offset = sort[0]
            page = records[offset : offset + query.limit]
            next_cursor = None
            if offset + len(page) < len(records):
                next_cursor = encode_cursor(
                    {
                        "sort": [offset + len(page)],
                        "direction": "next",
                        "scope_hash": scope_hash,
                    },
                    self.cursor_secret,
                )
            return UsageSummary(
                input_tokens=all_totals.input_tokens,
                output_tokens=all_totals.output_tokens,
                cache_tokens=sum(item.cache_tokens for item in records),
                cost=sum(item.cost or 0 for item in records),
                records=tuple(page) if query.include_records else (),
                total_tokens=all_totals.total_tokens,
                reasoning_tokens=all_totals.reasoning_tokens,
                cache_read_tokens=all_totals.cache_read_tokens,
                cache_write_tokens=all_totals.cache_write_tokens,
                calls=all_totals.calls,
                cost_microunits=all_totals.cost_microunits,
                groups=groups,
                actual_calls=sum(item.quality == "actual" for item in records),
                estimated_calls=sum(item.quality == "estimated" for item in records),
                unavailable_calls=sum(item.quality == "unavailable" for item in records),
                has_legacy_unattributed=any(item.category == "legacy_unattributed" for item in records),
                tracking_started_at=(min(item.completed_at or item.created_at for item in records) if records else None),
                next_cursor=next_cursor,
            )

        return await self._transaction(False, operation)

    async def get_context_usage(
        self,
        principal: SessionPrincipal,
        session_id: str,
        query: ContextUsageQuery,
    ) -> ContextUsageSummary:
        def operation(state: dict[str, Any]) -> ContextUsageSummary:
            session = self._session_for(state, principal, session_id)
            records = [
                _context_usage(item)
                for item in state["context_usage"].get(
                    session.session_uid,
                    [],
                )
            ]
            if query.run_id:
                records = [item for item in records if item.run_id == query.run_id or (query.include_children and item.parent_run_id == query.run_id)]
            if query.turn_id:
                records = [item for item in records if item.turn_id == query.turn_id]
            if query.provider:
                records = [item for item in records if item.provider == query.provider]
            if query.model:
                records = [item for item in records if item.model == query.model]
            if query.agent_id:
                records = [item for item in records if item.agent_id == query.agent_id]
            if query.from_time:
                records = [item for item in records if item.captured_at >= query.from_time]
            if query.to_time:
                records = [item for item in records if item.captured_at <= query.to_time]
            records.sort(
                key=lambda item: (
                    item.captured_at,
                    item.invocation_index,
                    item.snapshot_id,
                )
            )
            primary_records = [item for item in records if item.invocation_category in {"agent_inference", "agent_recovery"}]
            display_records = primary_records or records
            latest = display_records[-1] if display_records else None
            latest_turn_records = [item for item in display_records if item.turn_id == latest.turn_id] if latest is not None else []
            turn_peak = (
                max(
                    latest_turn_records,
                    key=lambda item: (
                        item.used_tokens,
                        item.captured_at,
                        item.invocation_index,
                    ),
                )
                if latest_turn_records
                else None
            )
            session_peak = (
                max(
                    display_records,
                    key=lambda item: (
                        item.used_tokens,
                        item.captured_at,
                        item.invocation_index,
                    ),
                )
                if display_records
                else None
            )
            scope_filters = {
                "session_id": session_id,
                "run_id": query.run_id,
                "turn_id": query.turn_id,
                "provider": query.provider,
                "model": query.model,
                "agent_id": query.agent_id,
                "include_children": query.include_children,
                "detail": query.detail,
            }
            scope_hash = cursor_scope_hash(
                principal.tenant_id,
                principal.user_id,
                scope_filters,
            )
            offset = 0
            if query.cursor:
                decoded = decode_cursor(
                    query.cursor,
                    self.cursor_secret,
                    scope_hash,
                )
                sort = decoded.get("sort")
                if not isinstance(sort, list) or not sort or not isinstance(sort[0], int):
                    raise ValueError("invalid context usage cursor")
                offset = sort[0]
            page = records[offset : offset + query.limit] if query.include_history else []
            next_cursor = None
            if query.include_history and offset + len(page) < len(records):
                next_cursor = encode_cursor(
                    {
                        "sort": [offset + len(page)],
                        "direction": "next",
                        "scope_hash": scope_hash,
                    },
                    self.cursor_secret,
                )
            return ContextUsageSummary(
                latest=latest,
                turn_peak=turn_peak,
                session_peak=session_peak,
                history=tuple(page),
                next_cursor=next_cursor,
            )

        return await self._transaction(False, operation)

    async def begin_run(self, principal: SessionPrincipal, command: BeginRunCommand) -> RunRecord:
        def operation(state: dict[str, Any]) -> RunRecord:
            session = self._session_for(state, principal, command.session_id)
            for data in state["runs"].values():
                existing = _run(data)
                if existing.session_uid == session.session_uid and existing.idempotency_key == command.idempotency_key:
                    return existing
            run_key = self._run_key(principal, command.run_id)
            if run_key in state["runs"]:
                raise SessionConflictError(f"run {command.run_id!r} already exists")
            now = utc_now()
            record = RunRecord(
                run_id=command.run_id,
                session_uid=session.session_uid,
                status="running",
                model=command.model,
                idempotency_key=command.idempotency_key,
                created_at=now,
                updated_at=now,
            )
            state["runs"][run_key] = _encode(record)
            return record

        return await self._transaction(True, operation)

    async def begin_run_with_lease(self, principal: SessionPrincipal, command: BeginRunCommand) -> RunHandle:
        def operation(state: dict[str, Any]) -> RunHandle:
            session = self._session_for(state, principal, command.session_id)
            existing = next(
                (_run(data) for data in state["runs"].values() if data["session_uid"] == session.session_uid and data["idempotency_key"] == command.idempotency_key),
                None,
            )
            run_key = self._run_key(principal, command.run_id)
            if existing is None:
                if run_key in state["runs"]:
                    raise SessionConflictError(f"run {command.run_id!r} already exists")
                now = utc_now()
                existing = RunRecord(
                    run_id=command.run_id,
                    session_uid=session.session_uid,
                    status="running",
                    model=command.model,
                    idempotency_key=command.idempotency_key,
                    recoverable=command.recoverable,
                    request=command.request,
                    request_schema_version=(1 if command.request is not None else None),
                    deadline_at=command.deadline_at,
                    created_at=now,
                    updated_at=now,
                )
                state["runs"][run_key] = _encode(existing)
            elif existing.run_id != command.run_id:
                raise SessionConflictError("run idempotency key is already bound to another run")
            elif existing.status not in {"running", "cancellation_requested"}:
                raise SessionConflictError(f"run is already {existing.status}")

            now = utc_now()
            current_data = state["leases"].get(session.session_uid)
            current = _lease(current_data) if current_data else None
            if current is not None and current.expires_at > now:
                if current.holder_id != command.holder_id:
                    raise SessionConflictError("session already has an active lease")
                lease = replace(
                    current,
                    expires_at=now + timedelta(seconds=command.lease_seconds),
                    heartbeat_at=now,
                )
            else:
                token = int(state["lease_counters"].get(session.session_uid, 0)) + 1
                state["lease_counters"][session.session_uid] = token
                lease = SessionLease(
                    lease_id=str(uuid.uuid4()),
                    session_uid=session.session_uid,
                    holder_id=command.holder_id,
                    fencing_token=token,
                    acquired_at=now,
                    expires_at=now + timedelta(seconds=command.lease_seconds),
                    heartbeat_at=now,
                )
            state["leases"][session.session_uid] = _encode(lease)
            if command.initial_messages:
                refs = self._message_refs_sync(state, session.session_uid)
                next_sequence = max((int(item["sequence"]) for item in refs), default=0) + 1
                for offset, message in enumerate(command.initial_messages):
                    stored = replace(
                        message,
                        sequence=next_sequence + offset,
                        run_id=existing.run_id,
                        state="pending",
                        lease_id=lease.lease_id,
                        fencing_token=lease.fencing_token,
                    )
                    ref = self._message_ref(stored)
                    if ref not in refs:
                        self._write_message_sync(state, session, stored, indexed=False)
                        refs.append(ref)
                state["message_index"][session.session_uid] = refs
                existing = replace(
                    existing,
                    checkpoint_ordinal=len(command.initial_messages),
                )
                state["runs"][run_key] = _encode(existing)
            return RunHandle(run=existing, lease=lease)

        return await self._transaction(True, operation)

    async def get_run(self, principal: SessionPrincipal, run_id: str) -> RunRecord:
        return await self._transaction(False, lambda state: self._session_for_run(state, principal, run_id)[1])

    async def list_runs(self, principal: SessionPrincipal, session_id: str) -> tuple[RunRecord, ...]:
        def operation(state: dict[str, Any]) -> tuple[RunRecord, ...]:
            session = self._session_for(state, principal, session_id)
            records = [_run(data) for data in state["runs"].values() if data["session_uid"] == session.session_uid]
            records.sort(key=lambda item: (item.created_at, item.run_id))
            return tuple(records)

        return await self._transaction(False, operation)

    async def request_cancel(self, principal: SessionPrincipal, run_id: str) -> RunRecord:
        def operation(state: dict[str, Any]) -> RunRecord:
            _, run = self._session_for_run(state, principal, run_id)
            if run.status == "cancellation_requested":
                return run
            if run.status != "running":
                raise SessionConflictError(f"run is already {run.status}")
            updated = replace(
                run,
                status="cancellation_requested",
                cancellation_requested=True,
                version=run.version + 1,
                updated_at=utc_now(),
            )
            state["runs"][self._run_key(principal, run_id)] = _encode(updated)
            return updated

        return await self._transaction(True, operation)

    async def append_events(self, principal: SessionPrincipal, run_id: str, events) -> None:
        def operation(state: dict[str, Any]) -> None:
            session, _ = self._session_for_run(state, principal, run_id)
            stored = state["events"].setdefault(self._run_key(principal, run_id), [])
            for event in events:
                if event.run_id != run_id:
                    raise SessionConflictError("event run_id does not match target run")
                current_lease_data = state["leases"].get(session.session_uid)
                if current_lease_data is None:
                    raise SessionLeaseLostError("session lease is no longer active")
                current_lease = _lease(current_lease_data)
                if event.lease_id != current_lease.lease_id or event.fencing_token != current_lease.fencing_token:
                    raise SessionLeaseLostError("event lease fencing token is stale")
                now = utc_now()
                # Long agent runs can miss the heartbeat window while flushing large
                # event batches. Same fencing token ⇒ extend instead of killing the run.
                if current_lease.expires_at <= now:
                    LOGGER.warning(
                        "Extending expired session lease during event append: session_uid=%s run_id=%s",
                        session.session_uid,
                        run_id,
                    )
                    current_lease = self._extend_lease(state, session.session_uid, current_lease, now=now)
                duplicate = next(
                    (item for item in stored if item["sequence"] == event.sequence or (event.idempotency_key and item.get("idempotency_key") == event.idempotency_key)),
                    None,
                )
                encoded = _encode(event)
                if duplicate is not None:
                    if duplicate != encoded:
                        raise SessionConflictError("event sequence or idempotency key conflict")
                    continue
                stored.append(encoded)
            stored.sort(key=lambda item: item["sequence"])

        await self._transaction(True, operation)

    async def append_usage(
        self,
        principal: SessionPrincipal,
        run_id: str,
        lease: SessionLease,
        records,
    ) -> tuple[UsageRecord, ...]:
        def operation(state: dict[str, Any]) -> tuple[UsageRecord, ...]:
            session, run = self._session_for_run(state, principal, run_id)
            self._validate_lease(state, session.session_uid, lease)
            if run.status not in {"running", "cancellation_requested"}:
                raise SessionConflictError(f"run is already {run.status}")
            stored = state["usage"].setdefault(session.session_uid, [])
            persisted: list[UsageRecord] = []
            for usage in records:
                if usage.session_uid != session.session_uid or usage.run_id != run_id:
                    raise SessionConflictError("usage does not belong to run session")
                duplicate = next(
                    (item for item in stored if item["usage_id"] == usage.usage_id or (usage.idempotency_key and item.get("idempotency_key") == usage.idempotency_key)),
                    None,
                )
                encoded = _encode(usage)
                if duplicate is not None:
                    if _usage(duplicate) != usage:
                        raise SessionConflictError("usage idempotency conflict")
                    persisted.append(_usage(duplicate))
                    continue
                stored.append(encoded)
                persisted.append(usage)
            stored.sort(
                key=lambda item: (
                    item.get("completed_at") or item.get("created_at") or "",
                    item.get("invocation_index", 0),
                    item["usage_id"],
                )
            )
            return tuple(persisted)

        return await self._transaction(True, operation)

    async def append_context_usage(
        self,
        principal: SessionPrincipal,
        run_id: str,
        lease: SessionLease,
        snapshots,
    ) -> tuple[ContextUsageSnapshot, ...]:
        def operation(
            state: dict[str, Any],
        ) -> tuple[ContextUsageSnapshot, ...]:
            session, run = self._session_for_run(state, principal, run_id)
            self._validate_lease(state, session.session_uid, lease)
            if run.status not in {"running", "cancellation_requested"}:
                raise SessionConflictError(f"run is already {run.status}")
            stored = state["context_usage"].setdefault(
                session.session_uid,
                [],
            )
            idempotency_index = state["context_usage_idempotency"].setdefault(session.session_uid, {})
            persisted: list[ContextUsageSnapshot] = []
            for snapshot in snapshots:
                if snapshot.session_uid != session.session_uid or snapshot.run_id != run_id:
                    raise SessionConflictError("context usage does not belong to run session")
                duplicate = next(
                    (
                        item
                        for item in stored
                        if item["snapshot_id"] == snapshot.snapshot_id or (snapshot.idempotency_key and item.get("idempotency_key") == snapshot.idempotency_key)
                    ),
                    None,
                )
                encoded = _encode(snapshot)
                encoded_hash = hashlib.sha256(
                    json.dumps(
                        encoded,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                indexed_hash = idempotency_index.get(snapshot.idempotency_key)
                if indexed_hash is not None:
                    if indexed_hash != encoded_hash:
                        raise SessionConflictError("context usage idempotency conflict")
                    if duplicate is None:
                        persisted.append(snapshot)
                        continue
                if duplicate is not None:
                    if duplicate != encoded:
                        raise SessionConflictError("context usage idempotency conflict")
                    idempotency_index[snapshot.idempotency_key] = encoded_hash
                    persisted.append(_context_usage(duplicate))
                    continue
                stored.append(encoded)
                idempotency_index[snapshot.idempotency_key] = encoded_hash
                persisted.append(snapshot)
            stored.sort(
                key=lambda item: (
                    item.get("captured_at") or "",
                    item.get("invocation_index", 0),
                    item["snapshot_id"],
                )
            )
            if len(stored) > self.context_usage_history_limit:
                retained_ids = {item["snapshot_id"] for item in stored[-self.context_usage_history_limit :]}
                by_turn: dict[str, list[dict[str, Any]]] = {}
                for item in stored:
                    by_turn.setdefault(
                        str(item.get("turn_id") or ""),
                        [],
                    ).append(item)
                for turn_items in by_turn.values():
                    retained_ids.add(turn_items[-1]["snapshot_id"])
                    peak = max(
                        turn_items,
                        key=lambda item: int(item.get("actual_input_tokens") if item.get("actual_input_tokens") is not None else item.get("estimated_input_tokens") or 0),
                    )
                    retained_ids.add(peak["snapshot_id"])
                stored[:] = [item for item in stored if item["snapshot_id"] in retained_ids]
            return tuple(persisted)

        return await self._transaction(True, operation)

    async def append_run_messages(
        self,
        principal: SessionPrincipal,
        run_id: str,
        lease: SessionLease,
        messages,
    ) -> tuple[SessionMessageRecord, ...]:
        def operation(state: dict[str, Any]) -> tuple[SessionMessageRecord, ...]:
            session, run = self._session_for_run(state, principal, run_id)
            self._validate_lease(state, session.session_uid, lease)
            if run.status != "running":
                raise SessionConflictError(f"run is already {run.status}")
            refs = self._message_refs_sync(state, session.session_uid)
            existing_records = [
                self._read_message_sync(
                    state,
                    session,
                    item["agent_id"],
                    item["sequence"],
                )
                for item in refs
            ]
            next_sequence = max((item.sequence for item in existing_records), default=0) + 1
            persisted = []
            new_count = 0
            for message in messages:
                duplicate = next(
                    (item for item in existing_records if message.message_id and item.message_id == message.message_id),
                    None,
                )
                if duplicate is not None:
                    if duplicate.role != message.role or duplicate.content != message.content:
                        raise SessionConflictError("message idempotency conflict")
                    persisted.append(duplicate)
                    continue
                stored = replace(
                    message,
                    sequence=next_sequence + new_count,
                    run_id=run_id,
                    state="pending",
                    lease_id=lease.lease_id,
                    fencing_token=lease.fencing_token,
                )
                self._write_message_sync(state, session, stored, indexed=False)
                refs.append(self._message_ref(stored))
                existing_records.append(stored)
                persisted.append(stored)
                new_count += 1
            refs.sort(key=lambda item: (item["agent_id"], item["sequence"]))
            state["message_index"][session.session_uid] = refs
            state["runs"][self._run_key(principal, run_id)] = _encode(
                replace(
                    run,
                    checkpoint_ordinal=len([item for item in existing_records if item.run_id == run_id]),
                    updated_at=utc_now(),
                )
            )
            return tuple(persisted)

        return await self._transaction(True, operation)

    async def load_run_messages(
        self,
        principal: SessionPrincipal,
        run_id: str,
    ) -> tuple[SessionMessageRecord, ...]:
        def operation(state: dict[str, Any]) -> tuple[SessionMessageRecord, ...]:
            session, _ = self._session_for_run(state, principal, run_id)
            records = [
                self._read_message_sync(
                    state,
                    session,
                    item["agent_id"],
                    item["sequence"],
                )
                for item in self._message_refs_sync(state, session.session_uid)
            ]
            return tuple(
                sorted(
                    (item for item in records if item.run_id == run_id and item.state == "pending"),
                    key=lambda item: item.sequence,
                )
            )

        return await self._transaction(False, operation)

    async def start_run_tool(
        self,
        principal: SessionPrincipal,
        run_id: str,
        lease: SessionLease,
        call_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        mutation: bool,
    ) -> RunToolRecord:
        def operation(state: dict[str, Any]) -> RunToolRecord:
            session, run = self._session_for_run(state, principal, run_id)
            self._validate_lease(state, session.session_uid, lease)
            key = f"{self._run_key(principal, run_id)}:{call_id}"
            canonical = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            arguments_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            existing_data = state["run_tools"].get(key)
            now = utc_now()
            if existing_data is not None:
                existing = RunToolRecord(
                    **{
                        **existing_data,
                        "started_at": _dt(existing_data.get("started_at")),
                        "finished_at": _dt(existing_data.get("finished_at")),
                        "created_at": _dt(existing_data["created_at"]),
                        "updated_at": _dt(existing_data["updated_at"]),
                    }
                )
                if existing.tool_name != tool_name or existing.arguments_hash != arguments_hash or existing.mutation != mutation:
                    raise SessionConflictError("tool call idempotency conflict")
                if existing.state in {"succeeded", "failed", "unknown"}:
                    return existing
                updated = replace(
                    existing,
                    state=("unknown" if mutation and existing.fencing_token != lease.fencing_token else "running"),
                    lease_id=lease.lease_id,
                    fencing_token=lease.fencing_token,
                    updated_at=now,
                )
            else:
                updated = RunToolRecord(
                    run_id=run_id,
                    session_id=session.session_id,
                    call_id=call_id,
                    tool_name=tool_name,
                    arguments=dict(arguments),
                    arguments_hash=arguments_hash,
                    mutation=mutation,
                    state="running",
                    idempotency_key=f"{run_id}:tool:{call_id}",
                    lease_id=lease.lease_id,
                    fencing_token=lease.fencing_token,
                    started_at=now,
                    created_at=now,
                    updated_at=now,
                )
            state["run_tools"][key] = _encode(updated)
            return updated

        return await self._transaction(True, operation)

    async def finish_run_tool(
        self,
        principal: SessionPrincipal,
        run_id: str,
        lease: SessionLease,
        call_id: str,
        result: Any,
        ok: bool,
    ) -> RunToolRecord:
        def operation(state: dict[str, Any]) -> RunToolRecord:
            session, _ = self._session_for_run(state, principal, run_id)
            self._validate_lease(state, session.session_uid, lease)
            key = f"{self._run_key(principal, run_id)}:{call_id}"
            data = state["run_tools"].get(key)
            if data is None:
                raise SessionConflictError("tool call was not prepared")
            record = RunToolRecord(
                **{
                    **data,
                    "started_at": _dt(data.get("started_at")),
                    "finished_at": _dt(data.get("finished_at")),
                    "created_at": _dt(data["created_at"]),
                    "updated_at": _dt(data["updated_at"]),
                }
            )
            if record.state == "unknown":
                raise SessionConflictError("mutation tool outcome is unknown")
            if record.state in {"succeeded", "failed"}:
                if record.result != result:
                    raise SessionConflictError("tool result idempotency conflict")
                return record
            now = utc_now()
            updated = replace(
                record,
                state="succeeded" if ok else "failed",
                result=result,
                finished_at=now,
                updated_at=now,
            )
            state["run_tools"][key] = _encode(updated)
            return updated

        return await self._transaction(True, operation)

    async def load_run_tools(
        self,
        principal: SessionPrincipal,
        run_id: str,
    ) -> tuple[RunToolRecord, ...]:
        def operation(state: dict[str, Any]) -> tuple[RunToolRecord, ...]:
            self._session_for_run(state, principal, run_id)
            prefix = f"{self._run_key(principal, run_id)}:"
            records = []
            for key, data in state["run_tools"].items():
                if key.startswith(prefix):
                    records.append(
                        RunToolRecord(
                            **{
                                **data,
                                "started_at": _dt(data.get("started_at")),
                                "finished_at": _dt(data.get("finished_at")),
                                "created_at": _dt(data["created_at"]),
                                "updated_at": _dt(data["updated_at"]),
                            }
                        )
                    )
            return tuple(sorted(records, key=lambda item: item.created_at))

        return await self._transaction(False, operation)

    async def commit_turn(self, principal: SessionPrincipal, command: CommitTurnCommand) -> TurnRecord:
        def operation(state: dict[str, Any]) -> TurnRecord:
            session, run = self._session_for_run(state, principal, command.run_id)
            stored_turns = state["turns"].setdefault(session.session_uid, [])
            duplicate = next(
                (item for item in stored_turns if item["turn_id"] == command.turn.turn_id),
                None,
            )
            if duplicate is not None:
                existing = _turn(duplicate)
                if existing != command.turn:
                    raise SessionConflictError("turn idempotency conflict")
                return existing
            self._validate_lease(state, session.session_uid, command.lease)
            if run.status != "running":
                raise SessionConflictError(f"run is already {run.status}")
            if command.turn.session_uid != session.session_uid or command.turn.run_id != run.run_id:
                raise SessionConflictError("turn does not belong to run session")
            if any(item["sequence"] == command.turn.sequence for item in stored_turns):
                raise SessionConflictError("turn sequence conflict")
            stored_turns.append(_encode(command.turn))
            stored_turns.sort(key=lambda item: item["sequence"])

            stored_messages = self._message_refs_sync(state, session.session_uid)
            for message in command.messages:
                ref = self._message_ref(message)
                indexed = ref in stored_messages
                self._write_message_sync(state, session, message, indexed=indexed)
                if not indexed:
                    stored_messages.append(ref)
            stored_messages.sort(key=lambda item: (item["agent_id"], item["sequence"]))
            for ref in stored_messages:
                pending = self._read_message_sync(
                    state,
                    session,
                    ref["agent_id"],
                    ref["sequence"],
                )
                if pending.run_id == run.run_id and pending.state == "pending":
                    self._write_message_sync(
                        state,
                        session,
                        replace(pending, state="committed"),
                        indexed=True,
                    )

            stored_usage = state["usage"].setdefault(session.session_uid, [])
            for usage in command.usage:
                duplicate_usage = next(
                    (item for item in stored_usage if item["usage_id"] == usage.usage_id or (usage.idempotency_key and item["idempotency_key"] == usage.idempotency_key)),
                    None,
                )
                encoded = _encode(usage)
                if duplicate_usage is not None and _usage(duplicate_usage) != usage:
                    raise SessionConflictError("usage idempotency conflict")
                if duplicate_usage is None:
                    stored_usage.append(encoded)

            stored_events = state["events"].setdefault(
                self._run_key(principal, run.run_id),
                [],
            )
            terminal_event = command.terminal_event
            if terminal_event is None:
                sequence = (
                    max(
                        (int(item["sequence"]) for item in stored_events),
                        default=0,
                    )
                    + 1
                )
                terminal_event = SessionEvent(
                    run_id=run.run_id,
                    sequence=sequence,
                    event_type="done",
                    payload={
                        "type": "done",
                        "run_id": run.run_id,
                        "seq": sequence,
                        "session_id": session.session_id,
                        "schema_version": "2.0",
                    },
                    lease_id=command.lease.lease_id,
                    fencing_token=command.lease.fencing_token,
                    idempotency_key=f"{run.run_id}:event:{sequence}",
                )
            if terminal_event is not None:
                encoded_event = _encode(terminal_event)
                duplicate_event = next(
                    (item for item in stored_events if item["sequence"] == terminal_event.sequence),
                    None,
                )
                if duplicate_event is not None and duplicate_event != encoded_event:
                    raise SessionConflictError("terminal event idempotency conflict")
                if duplicate_event is None:
                    stored_events.append(encoded_event)

            now = utc_now()
            state["runs"][self._run_key(principal, run.run_id)] = _encode(
                replace(
                    run,
                    status="completed",
                    version=run.version + 1,
                    updated_at=now,
                    finished_at=now,
                )
            )
            state["sessions"][session.session_uid] = _encode(
                replace(
                    session,
                    message_count=len(
                        [
                            item
                            for item in (
                                self._read_message_sync(
                                    state,
                                    session,
                                    ref["agent_id"],
                                    ref["sequence"],
                                )
                                for ref in stored_messages
                            )
                            if item.state == "committed" and item.visibility == "conversation"
                        ]
                    ),
                    turn_count=len(stored_turns),
                    version=session.version + 1,
                    updated_at=now,
                )
            )
            state["leases"].pop(session.session_uid, None)
            return command.turn

        return await self._transaction(True, operation)

    async def _finish_run(self, principal: SessionPrincipal, command: FinishRunCommand, status: str) -> RunRecord:
        def operation(state: dict[str, Any]) -> RunRecord:
            session, run = self._session_for_run(state, principal, command.run_id)
            if run.status == status:
                return run
            self._validate_lease(state, session.session_uid, command.lease)
            if run.status not in {"running", "cancellation_requested"}:
                raise SessionConflictError(f"run is already {run.status}")
            now = utc_now()
            updated = replace(
                run,
                status=status,
                error=command.error,
                version=run.version + 1,
                updated_at=now,
                finished_at=now,
            )
            state["runs"][self._run_key(principal, run.run_id)] = _encode(updated)
            stored_events = state["events"].setdefault(
                self._run_key(principal, run.run_id),
                [],
            )
            terminal_event = command.terminal_event
            if terminal_event is None:
                sequence = (
                    max(
                        (int(item["sequence"]) for item in stored_events),
                        default=0,
                    )
                    + 1
                )
                terminal_event = SessionEvent(
                    run_id=run.run_id,
                    sequence=sequence,
                    event_type="error",
                    payload={
                        "type": "error",
                        "run_id": run.run_id,
                        "seq": sequence,
                        "session_id": session.session_id,
                        "schema_version": "2.0",
                        "message": str((command.error or {}).get("message") or status),
                        "code": str((command.error or {}).get("code") or status),
                    },
                    lease_id=command.lease.lease_id,
                    fencing_token=command.lease.fencing_token,
                    idempotency_key=f"{run.run_id}:event:{sequence}",
                )
            if terminal_event is not None:
                if not any(item["sequence"] == terminal_event.sequence for item in stored_events):
                    stored_events.append(_encode(terminal_event))
            for ref in self._message_refs_sync(state, session.session_uid):
                pending = self._read_message_sync(
                    state,
                    session,
                    ref["agent_id"],
                    ref["sequence"],
                )
                if pending.run_id == run.run_id and pending.state == "pending":
                    self._write_message_sync(
                        state,
                        session,
                        replace(pending, state="abandoned"),
                        indexed=True,
                    )
            state["leases"].pop(session.session_uid, None)
            return updated

        return await self._transaction(True, operation)

    async def fail_run(self, principal: SessionPrincipal, command: FinishRunCommand) -> RunRecord:
        return await self._finish_run(principal, command, "failed")

    async def cancel_run(self, principal: SessionPrincipal, command: FinishRunCommand) -> RunRecord:
        return await self._finish_run(principal, command, "cancelled")

    async def get_checkpoint(self, principal: SessionPrincipal, session_id: str, namespace: str, key: str) -> CheckpointRecord | None:
        def operation(state: dict[str, Any]) -> CheckpointRecord | None:
            session = self._session_for(state, principal, session_id)
            data = state["checkpoints"].get(session.session_uid, {}).get(self._checkpoint_key(namespace, key))
            return _checkpoint(data) if data else None

        return await self._transaction(False, operation)

    async def list_checkpoints(self, principal: SessionPrincipal, session_id: str) -> tuple[CheckpointRecord, ...]:
        def operation(state: dict[str, Any]) -> tuple[CheckpointRecord, ...]:
            session = self._session_for(state, principal, session_id)
            records = [_checkpoint(data) for data in state["checkpoints"].get(session.session_uid, {}).values()]
            records.sort(key=lambda item: (item.namespace, item.key))
            return tuple(records)

        return await self._transaction(False, operation)

    async def put_checkpoint(
        self,
        principal: SessionPrincipal,
        checkpoint: CheckpointWrite,
        expected_version: int | None,
    ) -> CheckpointRecord:
        def operation(state: dict[str, Any]) -> CheckpointRecord:
            session = self._session_for(state, principal, checkpoint.session_id)
            records = state["checkpoints"].setdefault(session.session_uid, {})
            storage_key = self._checkpoint_key(checkpoint.namespace, checkpoint.key)
            current_data = records.get(storage_key)
            current = _checkpoint(current_data) if current_data else None
            if current is None:
                if expected_version is not None:
                    raise SessionConflictError("checkpoint does not exist at expected version")
                now = utc_now()
                record = CheckpointRecord(
                    session_uid=session.session_uid,
                    session_id=session.session_id,
                    namespace=checkpoint.namespace,
                    key=checkpoint.key,
                    payload=checkpoint.payload,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            else:
                if expected_version is None:
                    raise SessionConflictError("checkpoint already exists")
                self._check_version(current.version, expected_version)
                record = replace(
                    current,
                    payload=checkpoint.payload,
                    version=current.version + 1,
                    updated_at=utc_now(),
                )
            records[storage_key] = _encode(record)
            return record

        return await self._transaction(True, operation)

    async def reserve_object(self, principal: SessionPrincipal, spec: SessionObjectSpec) -> SessionObjectRecord:
        def operation(state: dict[str, Any]) -> SessionObjectRecord:
            session = self._session_for(state, principal, spec.session_id)
            now = utc_now()
            record = SessionObjectRecord(
                object_id=str(uuid.uuid4()),
                session_uid=session.session_uid,
                session_id=session.session_id,
                kind=spec.kind,
                name=spec.name,
                content_type=spec.content_type,
                metadata=spec.metadata,
                created_at=now,
                updated_at=now,
            )
            state["objects"][record.object_id] = _encode(record)
            return record

        return await self._transaction(True, operation)

    def _object_for(self, state: dict[str, Any], principal: SessionPrincipal, object_id: str) -> SessionObjectRecord:
        data = state["objects"].get(object_id)
        if data is None:
            raise SessionNotFoundError(f"object {object_id!r} not found")
        record = _object(data)
        session = _session(state["sessions"][record.session_uid])
        if session.owner != SessionScope.from_principal(principal):
            raise SessionNotFoundError(f"object {object_id!r} not found")
        return record

    async def commit_object(
        self,
        principal: SessionPrincipal,
        object_id: str,
        blob_ref: BlobRef,
        expected_version: int,
    ) -> SessionObjectRecord:
        def operation(state: dict[str, Any]) -> SessionObjectRecord:
            current = self._object_for(state, principal, object_id)
            if current.status == "committed" and current.blob_ref == blob_ref:
                return current
            self._check_version(current.version, expected_version)
            if blob_ref.owner != SessionScope.from_principal(principal):
                raise SessionNotFoundError("blob not found")
            updated = replace(
                current,
                status="committed",
                blob_ref=blob_ref,
                version=current.version + 1,
                updated_at=utc_now(),
            )
            state["objects"][object_id] = _encode(updated)
            return updated

        return await self._transaction(True, operation)

    async def get_object(self, principal: SessionPrincipal, object_id: str) -> SessionObjectRecord:
        return await self._transaction(False, lambda state: self._object_for(state, principal, object_id))

    async def list_objects(self, principal: SessionPrincipal, session_id: str, query: ObjectQuery) -> SessionObjectPage:
        def operation(state: dict[str, Any]) -> SessionObjectPage:
            session = self._session_for(state, principal, session_id)
            records = [
                _object(item)
                for item in state["objects"].values()
                if item["session_uid"] == session.session_uid and (query.kind is None or item["kind"] == query.kind) and (query.status is None or item["status"] == query.status)
            ]
            records.sort(key=lambda item: (item.created_at, item.object_id))
            scope_hash = cursor_scope_hash(
                principal.tenant_id,
                principal.user_id,
                {"session_id": session_id, "kind": query.kind, "status": query.status},
            )
            if query.cursor:
                payload = decode_cursor(query.cursor, self.cursor_secret, scope_hash)
                marker = (
                    datetime.fromisoformat(payload["sort"][0]),
                    str(payload["sort"][1]),
                )
                records = [item for item in records if (item.created_at, item.object_id) > marker]
            page = records[: query.limit]
            next_cursor = None
            if len(records) > query.limit:
                last = page[-1]
                next_cursor = encode_cursor(
                    {
                        "sort": [last.created_at.isoformat(), last.object_id],
                        "direction": "next",
                        "scope_hash": scope_hash,
                    },
                    self.cursor_secret,
                )
            return SessionObjectPage(tuple(page), next_cursor)

        return await self._transaction(False, operation)

    async def mark_object_deleted(self, principal: SessionPrincipal, object_id: str, expected_version: int) -> SessionObjectRecord:
        def operation(state: dict[str, Any]) -> SessionObjectRecord:
            current = self._object_for(state, principal, object_id)
            if current.status == "deleted":
                return current
            self._check_version(current.version, expected_version)
            updated = replace(
                current,
                status="deleted",
                version=current.version + 1,
                updated_at=utc_now(),
            )
            state["objects"][object_id] = _encode(updated)
            return updated

        return await self._transaction(True, operation)

    async def acquire_lease(self, principal: SessionPrincipal, request: LeaseRequest) -> SessionLease:
        def operation(state: dict[str, Any]) -> SessionLease:
            session = self._session_for(state, principal, request.session_id)
            now = utc_now()
            current_data = state["leases"].get(session.session_uid)
            current = _lease(current_data) if current_data else None
            if current is not None and current.expires_at > now:
                if current.holder_id != request.holder_id:
                    raise SessionConflictError("session already has an active lease")
                renewed = replace(
                    current,
                    expires_at=now + timedelta(seconds=request.lease_seconds),
                    heartbeat_at=now,
                )
                state["leases"][session.session_uid] = _encode(renewed)
                return renewed
            token = int(state["lease_counters"].get(session.session_uid, 0)) + 1
            state["lease_counters"][session.session_uid] = token
            lease = SessionLease(
                lease_id=str(uuid.uuid4()),
                session_uid=session.session_uid,
                holder_id=request.holder_id,
                fencing_token=token,
                acquired_at=now,
                expires_at=now + timedelta(seconds=request.lease_seconds),
                heartbeat_at=now,
            )
            state["leases"][session.session_uid] = _encode(lease)
            return lease

        return await self._transaction(True, operation)

    async def renew_lease(self, principal: SessionPrincipal, lease: SessionLease) -> SessionLease:
        def operation(state: dict[str, Any]) -> SessionLease:
            session_data = state["sessions"].get(lease.session_uid)
            if session_data is None:
                raise SessionNotFoundError("session lease not found")
            session = _session(session_data)
            if session.owner != SessionScope.from_principal(principal):
                raise SessionNotFoundError("session lease not found")
            # Same holder + fencing token may renew even after expiry. Previously
            # _validate_lease rejected expired leases, so heartbeat could only cancel
            # the agent run — the failure mode behind SessionLeaseLost mid-pipeline.
            current = self._matched_lease(state, lease.session_uid, lease)
            now = utc_now()
            if current.expires_at <= now:
                LOGGER.warning(
                    "Renewing expired session lease for same holder: session_uid=%s holder_id=%s",
                    lease.session_uid,
                    lease.holder_id,
                )
            return self._extend_lease(state, lease.session_uid, current, now=now)

        return await self._transaction(True, operation)

    async def release_lease(self, principal: SessionPrincipal, lease: SessionLease) -> None:
        def operation(state: dict[str, Any]) -> None:
            session_data = state["sessions"].get(lease.session_uid)
            if session_data is None or _session(session_data).owner != SessionScope.from_principal(principal):
                raise SessionNotFoundError("session lease not found")
            if lease.session_uid not in state["leases"]:
                return
            self._validate_lease(state, lease.session_uid, lease)
            state["leases"].pop(lease.session_uid, None)

        await self._transaction(True, operation)
