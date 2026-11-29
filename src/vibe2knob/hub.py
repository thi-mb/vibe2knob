"""The hub: owns the Live link, the model calls and the chats, and serves every client.

It speaks protocol.py with each connected client, but knows nothing about the transport:
server.py feeds it raw messages and drains each Connection's outbox onto a WebSocket.

Threads: everything here runs on the asyncio loop except
- model turns, which run in a worker pool (ChatEngine.send blocks while it streams),
- Live reads, which run in the same pool (the link serialises them),
- the Live link's own watcher thread, whose callbacks hop onto the loop.
Workers never send to a client directly. They hand messages to `publish`, which queues
them on the loop in order, so a turn's deltas reach every client in the order written.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from pydantic import BaseModel, ValidationError

from . import __version__, pricing
from .actions import action_from_step, apply_action, skip_action, undo_action
from .chat import (
    AssistantTurn, Chat, ChatEngine, ChatTitled, TurnActions, TurnDone, TurnError, TurnLooked,
    TurnStatus, TurnSteps, TurnText,
)
from .knowledge import Term, load_terms
from .protocol import (
    PROTOCOL_VERSION,
    ActionConfirm,
    ActionSkip,
    ActionUndo,
    ChatActions,
    ChatChanged,
    ChatClose,
    ChatClosed,
    ChatCreate,
    ChatDelta,
    ChatDone,
    ChatSend,
    ChatSetMode,
    ChatHistory,
    ChatOpen,
    ChatLooked,
    ChatStatus,
    ChatSteps,
    ChatSummary,
    ChatTurn,
    ChatUpdate,
    ErrorMessage,
    Hello,
    LiveStatus,
    LiveStatusChanged,
    LiveUseExample,
    Settings,
    SettingsChanged,
    SettingsTest,
    SettingsUpdate,
    StepApply,
    TrackRef,
    Tracks,
    TracksList,
    UsageBudget,
    UsageGet,
    VoiceTranscribe,
    VoiceTranscript,
    Welcome,
    parse_client,
)
from .providers import Provider, ProviderError, get_provider
from .providers.claude import DEFAULT_MODEL, ClaudeProvider
from .providers.ollama import DEFAULT_MODEL as OLLAMA_DEFAULT_MODEL
from .session import as_summary
from .store import StoredSettings, Store
from .usage import UsageRecord, backfill, month_cost, report, total
from .voice import Transcriber, VoiceError, default_transcriber

log = logging.getLogger("vibe2knob.hub")

CONNECTED = "connected"  # live_bridge.link.CONNECTED; the hub doesn't import live_bridge

ProviderFactory = Callable[[StoredSettings, "str | None"], Provider]
ExampleFactory = Callable[[dict], object]  # a track-state dict -> a LiveLink showing only it


# The panel's Claude model until the user picks one. The CLI keeps the provider's own default.
PANEL_MODEL = "claude-haiku-5-5"


def panel_model(settings: StoredSettings) -> str | None:
    """The model the panel's chats run on, so Settings can show it and never disagree."""
    if settings.model:
        return settings.model
    if settings.provider == "claude":
        return os.environ.get("VIBE2KNOB_MODEL") or PANEL_MODEL
    return OLLAMA_DEFAULT_MODEL


def make_provider(settings: StoredSettings, api_key: str | None) -> Provider:
    """The model the settings ask for. Raises ProviderError when it can't be used."""
    if settings.provider == "claude":
        if not api_key:
            raise ProviderError("No Anthropic API key yet. Add one in Settings.")
        return ClaudeProvider(model=panel_model(settings), api_key=api_key)
    return get_provider(settings.provider, panel_model(settings))


class Connection:
    """One client. The hub puts messages in `outbox`; the transport sends them."""

    def __init__(self, client: str | None = None):
        self.client = client
        self.outbox: asyncio.Queue[str] = asyncio.Queue()

    def send(self, message: BaseModel) -> None:
        self.outbox.put_nowait(message.model_dump_json())


class Hub:
    def __init__(self, store: Store, live=None, *, make_provider: ProviderFactory = make_provider,
                 examples: list[dict] | None = None, make_example: ExampleFactory | None = None,
                 terms: list[Term] | None = None, transcriber: Transcriber | None = None,
                 workers: int = 4):
        """`live` is a live_bridge LiveLink (LiveBridge or FakeLive), or None for no Live.

        `examples` are track-state dicts the user can try while Live is offline;
        `make_example` turns one into a link (live_bridge's FakeLive over that one track).
        """
        self.store = store
        self.live = live
        self.examples = {e["track"]["name"]: e for e in (examples or [])}
        self.make_example = make_example
        self.example: str | None = None
        self.example_live = None
        self.make_provider = make_provider
        self.terms = terms if terms is not None else load_terms()
        self.transcriber = transcriber if transcriber is not None else default_transcriber()
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hub-work")
        self.connections: set[Connection] = set()
        self.chats: dict[str, Chat] = {}
        self.busy: set[str] = set()
        self.settings = store.load_settings()
        self.live_status = LiveStatus(connected=False, detail="Not connected yet.")
        self.loop: asyncio.AbstractEventLoop | None = None
        self._unsubscribe: list[Callable[[], None]] = []
        self._tasks: set[asyncio.Task] = set()
        chats, problems = store.load_chats()
        for problem in problems:
            log.warning(problem)
        self.chats = {c.id: c for c in chats}
        self._usage_lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._chat_locks: dict[str, asyncio.Lock] = {}
        self._voice_sem: asyncio.Semaphore | None = None
        self._can_write_cache: tuple[int, bool] | None = None  # (id(link), can_write) while connected
        self.windows: dict[str, int] = {}  # context windows the providers reported, by model
        self.usage_records = self._load_usage(chats)
        self.chat_usage: dict[str, list[UsageRecord]] = defaultdict(list)
        for r in self.usage_records:
            if r.chat_id:
                self.chat_usage[r.chat_id].append(r)

    def _load_usage(self, chats: list[Chat]) -> list[UsageRecord]:
        """The ledger, started from the saved chats the first time this hub runs."""
        try:
            if not self.store.usage.exists():
                self.store.usage.append(backfill(chats + self.store.load_closed_chats(),
                                                 self.default_model(), self.settings.provider))
            return self.store.usage.read()
        except OSError:
            log.warning("Couldn't read the usage ledger", exc_info=True)
            return []

    def _record_usage(self, record: UsageRecord | None) -> None:
        """Keep a call's usage (from a worker thread). Usage must never break a chat."""
        if record is None:
            return
        try:
            self.store.usage.append([record])
        except OSError:
            log.warning("Couldn't write the usage ledger", exc_info=True)
        with self._usage_lock:
            self.usage_records.append(record)
            if record.chat_id:
                self.chat_usage[record.chat_id].append(record)

    def default_model(self) -> str | None:
        """The model old turns, saved before usage recorded the model, most likely ran on.

        Until the panel had its own default, a Claude chat with no model picked ran on the
        provider's default (or $VIBE2KNOB_MODEL).
        """
        if self.settings.model:
            return self.settings.model
        if self.settings.provider == "claude":
            return os.environ.get("VIBE2KNOB_MODEL") or DEFAULT_MODEL
        return None

    def summary(self, chat: Chat) -> ChatSummary:
        """A chat's tab, with what it used and how much the next message resends."""
        out = chat.summary()
        with self._usage_lock:
            records = list(self.chat_usage.get(chat.id, []))
        if records:
            out.usage = total(records)
            titles = [r for r in records if r.kind == "title"]
            out.title_usage = total(titles) if titles else None
            # The tab names the model the chat's answers came from, not the title model.
            out.usage.model = total(r for r in records if r.kind != "title").model
        last = chat.last_answer()
        if last is not None and last.usage:
            record = last.usage_record(model=self.default_model())
            out.context_tokens = record.prompt_tokens + record.output_tokens
            model = record.model or self.default_model()
            out.context_window = self.windows.get(model or "") or pricing.context_window(model)
        return out

    # Lifecycle

    async def start(self) -> None:
        """Attach to the running loop and start watching Live."""
        self.loop = asyncio.get_running_loop()
        self._voice_sem = asyncio.Semaphore(1)
        if self.live is not None:
            self._unsubscribe = [
                self.live.subscribe_status(lambda *_: self._live_changed()),
                self.live.subscribe_selection(lambda *_: self._live_changed()),
            ]
            self.live.start()
        await self.refresh_live_status()

    async def stop(self) -> None:
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        if self.live is not None:
            await asyncio.get_running_loop().run_in_executor(None, self.live.close)
        self.pool.shutdown(wait=False, cancel_futures=True)

    def connect(self, client: str | None = None) -> Connection:
        conn = Connection(client)
        self.connections.add(conn)
        return conn

    def disconnect(self, conn: Connection) -> None:
        self.connections.discard(conn)

    # Sending

    def broadcast(self, message: BaseModel, *, exclude: Connection | None = None) -> None:
        for conn in list(self.connections):
            if conn is not exclude:
                conn.send(message)

    def publish(self, message: BaseModel) -> None:
        """Broadcast from any thread, keeping the order messages were published in."""
        assert self.loop is not None, "Hub.start() hasn't run"
        self.loop.call_soon_threadsafe(self.broadcast, message)

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.pool, fn, *args)

    # Receiving

    async def handle(self, conn: Connection, raw: str | bytes) -> None:
        """Handle one message from a client. Problems go back to it as error messages."""
        try:
            data = json.loads(raw)
        except ValueError:
            conn.send(ErrorMessage(code="bad_request", message="That wasn't JSON."))
            return
        if not isinstance(data, dict):
            conn.send(ErrorMessage(code="bad_request", message="Expected a JSON object."))
            return
        request_id = data.get("request_id") if isinstance(data.get("request_id"), str) else None
        if data.get("v", PROTOCOL_VERSION) != PROTOCOL_VERSION:
            conn.send(ErrorMessage(
                request_id=request_id, code="unsupported_version",
                message=f"This hub speaks protocol v{PROTOCOL_VERSION}, not v{data.get('v')}.",
            ))
            return
        try:
            message = parse_client(raw)
        except ValidationError as e:
            conn.send(ErrorMessage(request_id=request_id, code="bad_request",
                                   message=_short_validation(e)))
            return
        handler = getattr(self, "_on_" + type(message).__name__, None)
        if handler is None:  # in the protocol, but this hub doesn't do it yet
            conn.send(ErrorMessage(request_id=request_id, code="bad_request",
                                   message=f"{message.type} isn't supported by this hub yet."))
            return
        try:
            await handler(conn, message)
        except Exception as e:  # noqa: BLE001 - one bad request must not drop the client
            log.exception("Handling %s failed", type(message).__name__)
            conn.send(ErrorMessage(request_id=request_id, code="internal", message=str(e)))

    async def _on_Hello(self, conn: Connection, m: Hello) -> None:
        conn.client = m.client
        conn.send(Welcome(
            hub_version=__version__,
            chats=[self.summary(c) for c in self.chats.values()],
            live=self.live_status,
            settings=await self._run(self.settings_view),
            examples=[_track_ref({**e["track"], "index": i}, e["track"].get("devices", []))
                      for i, e in enumerate(self.examples.values())],
            voice=await self._run(self.transcriber.status),
        ))
        budget = await self._run(self.budget)
        if budget is not None:
            conn.send(budget)

    def _chat_lock(self, chat_id: str) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock

    async def _on_ChatCreate(self, conn: Connection, m: ChatCreate) -> None:
        chat = Chat(context=m.context, mode=self.settings.default_mode)
        await self._run(self._save_chat, chat)
        self.chats[chat.id] = chat
        self.broadcast(ChatChanged(request_id=m.request_id, chat=self.summary(chat)))

    async def _on_ChatSetMode(self, conn: Connection, m: ChatSetMode) -> None:
        async with self._chat_lock(m.chat_id):
            chat = self._chat(conn, m.chat_id, m.request_id)
            if chat is None:
                return
            chat.mode = m.mode
            await self._run(self._save_chat, chat)
            self.broadcast(ChatChanged(request_id=m.request_id, chat=self.summary(chat)))

    async def _on_ChatUpdate(self, conn: Connection, m: ChatUpdate) -> None:
        async with self._chat_lock(m.chat_id):
            chat = self._chat(conn, m.chat_id, m.request_id)
            if chat is None:
                return
            if m.title is not None:
                chat.title = m.title.strip()[:60] or None
            if m.context is not None:
                chat.context = m.context
            await self._run(self._save_chat, chat)
            self.broadcast(ChatChanged(request_id=m.request_id, chat=self.summary(chat)))

    async def _on_ChatOpen(self, conn: Connection, m: ChatOpen) -> None:
        chat = self._chat(conn, m.chat_id, m.request_id)
        if chat is None:
            return
        turns = [_chat_turn(t, self.default_model()) for t in list(chat.turns)]
        conn.send(ChatHistory(request_id=m.request_id, chat_id=chat.id, turns=turns))

    async def _on_ChatClose(self, conn: Connection, m: ChatClose) -> None:
        async with self._chat_lock(m.chat_id):
            if self._chat(conn, m.chat_id, m.request_id) is None:
                return
            if m.chat_id in self.busy:
                conn.send(ErrorMessage(request_id=m.request_id, code="bad_request",
                                       message="That chat is still answering."))
                return
            del self.chats[m.chat_id]
            await self._run(self.store.close_chat, m.chat_id)
            self._chat_locks.pop(m.chat_id, None)
            self.broadcast(ChatClosed(request_id=m.request_id, chat_id=m.chat_id))

    async def _on_ChatSend(self, conn: Connection, m: ChatSend) -> None:
        chat = self._chat(conn, m.chat_id, m.request_id)
        if chat is None:
            return
        text = m.text.strip()
        if not text:
            conn.send(ErrorMessage(request_id=m.request_id, code="bad_request",
                                   message="The message is empty."))
            return
        if chat.id in self.busy:
            conn.send(ErrorMessage(request_id=m.request_id, code="bad_request",
                                   message="That chat is still answering."))
            return
        try:
            provider = await self._run(self._provider)
        except ProviderError as e:
            conn.send(ErrorMessage(request_id=m.request_id, code="provider", message=str(e)))
            return
        self.busy.add(chat.id)
        self.pool.submit(self._turn, chat, text, provider)

    async def _on_TracksList(self, conn: Connection, m: TracksList) -> None:
        try:
            tracks = await self._run(self._read_tracks)
        except Exception as e:  # noqa: BLE001 - whatever the link raised, Live isn't readable
            conn.send(ErrorMessage(request_id=m.request_id, code="live", message=str(e)))
            return
        conn.send(Tracks(request_id=m.request_id, tracks=tracks))

    async def _on_LiveUseExample(self, conn: Connection, m: LiveUseExample) -> None:
        if m.name is not None and (m.name not in self.examples or self.make_example is None):
            conn.send(ErrorMessage(request_id=m.request_id, code="not_found",
                                   message=f"No example track {m.name!r}."))
            return
        self.example = m.name
        self.example_live = self.make_example(self.examples[m.name]) if m.name else None
        # Every client hears the switch, including the one that asked for it.
        self.live_status = await self._run(self._read_live_status)
        self.broadcast(LiveStatusChanged(live=self.live_status))

    async def _on_SettingsUpdate(self, conn: Connection, m: SettingsUpdate) -> None:
        changes = m.model_dump(exclude_unset=True, include={"provider", "model"})
        if "provider" in changes and changes["provider"] is None:
            del changes["provider"]
        if changes.get("provider", self.settings.provider) != self.settings.provider:
            changes.setdefault("model", None)  # a model name only fits its own provider
        if m.default_mode is not None:
            changes["default_mode"] = m.default_mode
        if m.auto_actions is not None:
            changes["auto_actions"] = list(dict.fromkeys(m.auto_actions))
        if m.monthly_budget_usd is not None:
            limit = m.monthly_budget_usd
            changes["monthly_budget_usd"] = round(limit, 2) if limit > 0 else None
        if changes:
            self.settings = self.settings.model_copy(update=changes)
            await self._run(self.store.save_settings, self.settings)
        if m.api_key is not None:
            try:
                await self._run(self.store.set_api_key, m.api_key)
            except RuntimeError as e:
                conn.send(ErrorMessage(request_id=m.request_id, code="internal", message=str(e)))
                return
        self.broadcast(SettingsChanged(request_id=m.request_id,
                                       settings=await self._run(self.settings_view)))
        if "monthly_budget_usd" in changes:
            budget = await self._run(self.budget)
            if budget is not None:
                self.broadcast(budget)

    async def _on_SettingsTest(self, conn: Connection, m: SettingsTest) -> None:
        # A model call can take seconds: answer in the background, so the client's other
        # messages aren't held up behind it.
        task = asyncio.create_task(self._settings_test(conn, m))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _settings_test(self, conn: Connection, m: SettingsTest) -> None:
        result = await self._run(self._test_provider)
        conn.send(SettingsChanged(request_id=m.request_id,
                                  settings=await self._run(self.settings_view),
                                  test_result=result))

    async def _on_UsageGet(self, conn: Connection, m: UsageGet) -> None:
        conn.send(await self._run(self._usage_report, m))

    # Do mode actions & voice

    def _find_action_turn(self, chat: Chat, action_ids: list[str]) -> tuple[AssistantTurn, list[int]] | None:
        """Locate the turn holding all `action_ids`, preserving the requested order."""
        for turn in reversed(chat.turns):
            if not isinstance(turn, AssistantTurn) or not turn.actions:
                continue
            by_id = {a.id: i for i, a in enumerate(turn.actions)}
            if all(aid in by_id for aid in action_ids):
                return turn, [by_id[aid] for aid in action_ids]
        return None

    def _save_chat(self, chat: Chat) -> None:
        with self._save_lock:
            self.store.save_chat(chat)

    async def _mutate_actions(self, conn: Connection, m: ActionConfirm | ActionSkip | ActionUndo,
                              op: str) -> None:
        async with self._chat_lock(m.chat_id):
            chat = self._chat(conn, m.chat_id, m.request_id)
            if chat is None:
                return
            found = self._find_action_turn(chat, m.action_ids)
            if found is None:
                conn.send(ErrorMessage(request_id=m.request_id, code="not_found",
                                       message="Couldn't find those actions in this chat."))
                return
            turn, indices = found

            def run():
                live = self._live_view()
                for idx in indices:
                    act = turn.actions[idx]
                    if op == "confirm":
                        turn.actions[idx] = apply_action(act, live)
                    elif op == "skip":
                        turn.actions[idx] = skip_action(act)
                    elif op == "undo":
                        turn.actions[idx] = undo_action(act, live)
                self._save_chat(chat)

            await self._run(run)
            self.broadcast(ChatActions(
                chat_id=chat.id, turn_id=turn.id,
                actions=[a.as_protocol() for a in turn.actions],
            ))

    async def _on_ActionConfirm(self, conn: Connection, m: ActionConfirm) -> None:
        await self._mutate_actions(conn, m, "confirm")

    async def _on_ActionSkip(self, conn: Connection, m: ActionSkip) -> None:
        await self._mutate_actions(conn, m, "skip")

    async def _on_ActionUndo(self, conn: Connection, m: ActionUndo) -> None:
        await self._mutate_actions(conn, m, "undo")

    async def _on_StepApply(self, conn: Connection, m: StepApply) -> None:
        async with self._chat_lock(m.chat_id):
            chat = self._chat(conn, m.chat_id, m.request_id)
            if chat is None:
                return
            turn = next(
                (t for t in chat.turns if isinstance(t, AssistantTurn) and t.id == m.turn_id), None
            )
            if turn is None or not 0 <= m.step_index < len(turn.steps):
                conn.send(ErrorMessage(request_id=m.request_id, code="not_found",
                                       message=f"No step {m.step_index} on turn {m.turn_id}."))
                return
            step = turn.steps[m.step_index]
            if turn.write_context is None:
                conn.send(ErrorMessage(request_id=m.request_id, code="live",
                                       message="This step has no Live Set identity. Ask for an updated step."))
                return
            if any(a.step_index == m.step_index and a.status in ("applied", "unconfirmed")
                   for a in turn.actions):
                conn.send(ChatActions(request_id=m.request_id, chat_id=chat.id, turn_id=turn.id,
                                      actions=[a.as_protocol() for a in turn.actions]))
                return
            live = self._live_view()
            if live is None:
                conn.send(ErrorMessage(request_id=m.request_id, code="live",
                                       message="Live isn't connected."))
                return

            def run():
                summary = as_summary(live.session_summary())
                snaps = list(turn.snapshots.values())
                default_track = snaps[0] if len(snaps) == 1 else None
                proposed = action_from_step(step, live, summary, snaps, default_track,
                                            context=turn.write_context)
                proposed.step_index = m.step_index
                applied = apply_action(proposed, live) if proposed.status == "proposed" else proposed
                turn.actions.append(applied)
                self._save_chat(chat)

            try:
                await self._run(run)
            except ValueError as e:
                conn.send(ErrorMessage(request_id=m.request_id, code="bad_request", message=str(e)))
                return
            except Exception as e:  # noqa: BLE001
                conn.send(ErrorMessage(request_id=m.request_id, code="live", message=str(e)))
                return
            update = ChatActions(chat_id=chat.id, turn_id=turn.id,
                                 actions=[a.as_protocol() for a in turn.actions])
            conn.send(update.model_copy(update={"request_id": m.request_id}))
            self.broadcast(update, exclude=conn)

    async def _on_VoiceTranscribe(self, conn: Connection, m: VoiceTranscribe) -> None:
        task = asyncio.create_task(self._transcribe(conn, m))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _transcribe(self, conn: Connection, m: VoiceTranscribe) -> None:
        sem = self._voice_sem
        if sem is None:
            sem = self._voice_sem = asyncio.Semaphore(1)
        async with sem:
            try:
                text = await self._run(self.transcriber.transcribe, m.audio, m.mime)
            except VoiceError as e:
                conn.send(VoiceTranscript(request_id=m.request_id, error=str(e)))
                return
            except Exception as e:  # noqa: BLE001
                log.exception("Voice transcription failed")
                conn.send(VoiceTranscript(request_id=m.request_id, error=f"Transcription failed: {e}"))
                return
            conn.send(VoiceTranscript(request_id=m.request_id, text=text))

    def _usage_report(self, m: UsageGet):
        titles = {c.id: c.title for c in self.store.load_closed_chats()}
        titles.update({c.id: c.title for c in self.chats.values()})
        with self._usage_lock:
            records = list(self.usage_records)
        out = report(records, m.range, titles, set(self.chats))
        out.request_id = m.request_id
        return out

    def _chat(self, conn: Connection, chat_id: str, request_id: str | None) -> Chat | None:
        chat = self.chats.get(chat_id)
        if chat is None:
            conn.send(ErrorMessage(request_id=request_id, code="not_found",
                                   message=f"No open chat {chat_id}."))
        return chat

    # Settings and the model

    def settings_view(self) -> Settings:
        return Settings(provider=self.settings.provider, model=panel_model(self.settings),
                        api_key_set=bool(self.store.api_key()),
                        monthly_budget_usd=self.settings.monthly_budget_usd,
                        default_mode=self.settings.default_mode,
                        auto_actions=self.settings.auto_actions)

    def budget(self) -> UsageBudget | None:
        """This month's spend against the limit, or None when no limit is set. A warning
        only: nothing stops a turn past it.

        Reads the ledger file, not just this hub's records, so `vibe2knob eval` and `ask`
        runs since the hub started count too. Blocks on disk: call it off the loop.
        """
        limit = self.settings.monthly_budget_usd
        if limit is None:
            return None
        try:
            records = self.store.usage.read()
        except OSError:
            with self._usage_lock:
                records = list(self.usage_records)
        spent = month_cost(records)
        return UsageBudget(month_cost_usd=spent, limit_usd=limit, over=spent > limit)

    def _provider(self) -> Provider:
        return self.make_provider(self.settings, self.store.api_key())

    def _test_provider(self) -> str:
        try:
            reply = self._provider().generate_text(
                "Reply with the single word OK.", "Are you there?"
            )
        except ProviderError as e:
            return f"Failed: {e}"
        except Exception as e:  # noqa: BLE001 - report anything the backend raised
            return f"Failed: {e}"
        return f"Connected: the model replied {reply.strip()[:40]!r}."

    # Turns (run on a worker thread)

    def _turn(self, chat: Chat, text: str, provider: Provider) -> None:
        engine = ChatEngine(provider, self.terms)
        turn_id = None
        try:
            for event in engine.send(chat, text, self._live_view(),
                                     auto_actions=self.settings.auto_actions,
                                     can_write=self.live_status.can_write):
                if isinstance(event, TurnStatus):
                    turn_id = event.turn_id
                    self.publish(ChatStatus(chat_id=chat.id, turn_id=event.turn_id,
                                            phase=event.phase, detail=event.detail))
                elif isinstance(event, TurnLooked):
                    self.publish(ChatLooked(chat_id=chat.id, turn_id=event.turn_id,
                                            tracks=event.tracks))
                elif isinstance(event, TurnText):
                    turn_id = event.turn_id
                    self.publish(ChatDelta(chat_id=chat.id, turn_id=event.turn_id,
                                           text=event.text))
                elif isinstance(event, TurnSteps):
                    self.publish(ChatSteps(
                        chat_id=chat.id, turn_id=event.turn_id, steps=event.steps,
                        listen_for=event.listen_for, caution=event.caution,
                        warnings=event.warnings,
                    ))
                elif isinstance(event, TurnActions):
                    self.publish(ChatActions(
                        chat_id=chat.id, turn_id=event.turn_id,
                        actions=[a.as_protocol() for a in event.actions],
                    ))
                elif isinstance(event, TurnError):
                    self.publish(ErrorMessage(code="provider", message=event.message,
                                              chat_id=chat.id, turn_id=event.turn_id))
                elif isinstance(event, TurnDone):
                    turn_id = event.turn_id
                    self._record_usage(event.record)
                    self._learn_window(provider, event.record)
                    self._save_chat(chat)
                    self.publish(ChatDone(chat_id=chat.id, turn_id=event.turn_id,
                                          usage=event.record.as_usage() if event.record else None))
                    self.publish(ChatChanged(chat=self.summary(chat)))
                    budget = self.budget()
                    if budget is not None:
                        self.publish(budget)
                elif isinstance(event, ChatTitled):
                    self._record_usage(event.record)
                    self._save_chat(chat)
                    self.publish(ChatChanged(chat=self.summary(chat)))
                else:  # TurnStarted: its first status carries the turn id
                    turn_id = event.turn_id
        except Exception as e:  # noqa: BLE001 - a crashed turn must still end for the client
            log.exception("Turn failed in chat %s", chat.id)
            self.publish(ErrorMessage(code="internal", message=f"The answer failed: {e}",
                                      chat_id=chat.id, turn_id=turn_id))
            if turn_id is not None:
                self.publish(ChatDone(chat_id=chat.id, turn_id=turn_id))
        finally:
            self.loop.call_soon_threadsafe(self.busy.discard, chat.id)

    def _learn_window(self, provider: Provider, record: UsageRecord | None) -> None:
        if record is None or not record.model or record.model in self.windows:
            return
        ask = getattr(provider, "context_window", None)
        try:
            window = ask() if ask is not None else None
        except Exception:  # noqa: BLE001 - the bundled table stands in
            window = None
        if window:
            self.windows[record.model] = window

    # Live

    def _live_view(self):
        """The link to read: the example track if one is in use, else Live if it's there.

        None tells the engine Live isn't connected.
        """
        if self.example_live is not None:
            return self.example_live
        if self.live is None or self.live.status != CONNECTED:
            return None
        return self.live

    def _read_tracks(self) -> list[TrackRef]:
        if self._live_view() is None:
            return []
        return [_track_ref(t) for t in self._live_view().session_summary()["tracks"]]

    def _read_live_status(self) -> LiveStatus:
        """`connected` is about Live itself; with an example in use, the example is selected."""
        connected = self.live is not None and self.live.status == CONNECTED
        if self.live is None:
            detail = "No Live link."
        else:
            detail = None if connected else self.live.detail
        link = self._live_view()
        selected = None
        index = link.selected if link is not None else None
        if index is not None:
            try:
                tracks = link.session_summary()["tracks"]
                selected = next((_track_ref(t) for t in tracks if t["index"] == index), None)
            except Exception:  # noqa: BLE001 - leave the chip empty rather than fail
                selected = None
        can_write = False
        if link is None:
            self._can_write_cache = None
        elif hasattr(link, "check_writes"):
            # Probe check_writes() once per connected link rather than writing to Live on
            # every track selection change.
            if self._can_write_cache is not None and self._can_write_cache[0] == id(link):
                can_write = self._can_write_cache[1]
            else:
                try:
                    can_write = bool(link.check_writes())
                except Exception:  # noqa: BLE001 - leave can_write false if check fails
                    can_write = False
                self._can_write_cache = (id(link), can_write)
        return LiveStatus(connected=connected, selected_track=selected, detail=detail,
                          example=self.example, can_write=can_write)

    async def refresh_live_status(self) -> None:
        status = await self._run(self._read_live_status)
        if status != self.live_status:
            self.live_status = status
            self.broadcast(LiveStatusChanged(live=status))

    def _live_changed(self) -> None:
        # Called on the link's watcher thread.
        if self.loop is not None:
            asyncio.run_coroutine_threadsafe(self.refresh_live_status(), self.loop)


def _track_ref(t: dict, devices: list | None = None) -> TrackRef:
    """From a session-summary track (device names), or a full track with `devices` given."""
    names = [d["name"] for d in devices] if devices is not None else t.get("devices", [])
    return TrackRef(index=t["index"], name=t["name"], type=t["type"], color=t.get("color"),
                    devices=names)


def _chat_turn(turn, default_model: str | None = None) -> ChatTurn:
    if isinstance(turn, AssistantTurn):
        usage = turn.usage_record(model=default_model).as_usage() if turn.usage else None
        return ChatTurn(id=turn.id, role="assistant", text=turn.text, created_at=turn.created_at,
                        steps=turn.steps or None, listen_for=turn.listen_for,
                        caution=turn.caution, warnings=turn.warnings, error=turn.error,
                        usage=usage, looked_at=[t.ref() for t in turn.looked_at],
                        actions=[a.as_protocol() for a in turn.actions])
    return ChatTurn(id=turn.id, role="user", text=turn.text, created_at=turn.created_at)


def _short_validation(e: ValidationError) -> str:
    first = e.errors()[0]
    where = ".".join(str(p) for p in first["loc"])
    return f"Bad message: {where}: {first['msg']}" if where else f"Bad message: {first['msg']}"
