import { useEffect, useMemo, useReducer, useRef } from "react";
import { HubClient, TOKEN_REJECTED } from "../hub/client";
import { hubTarget } from "../hub/connect";
import { FakeHub } from "../hub/fake";
import type { ClientEnvelope, ContextSet, HubEnvelope } from "../protocol/types";
import { initialState, reducer, type ChatMode, type PanelState, type SettingsChange, type UsageRange, type View } from "./store";

export interface HubActions {
  newChat(context?: ContextSet): void;
  selectChat(chatId: string): void;
  closeChat(chatId: string): void;
  setContext(chatId: string, context: ContextSet): void;
  setMode(chatId: string | null, mode: ChatMode): void;
  /** Sends a message in the active chat, creating a chat first if there is none. */
  send(text: string): void;
  confirmActions(chatId: string, actionIds: [string, ...string[]]): void;
  skipActions(chatId: string, actionIds: [string, ...string[]]): void;
  undoActions(chatId: string, actionIds: [string, ...string[]]): void;
  applyStep(chatId: string, turnId: string, stepIndex: number): void;
  transcribeVoice(audio: string, mime: string): void;
  consumeTranscript(): void;
  notify(message: string): void;
  listTracks(): void;
  updateSettings(change: SettingsChange): void;
  testSettings(): void;
  useExample(name: string | null): void;
  show(view: View): void;
  dismissNotice(): void;
  /** Asks the hub for the usage report (Settings › Usage), for a new range or afresh. */
  loadUsage(range?: UsageRange): void;
}

const RETRY_MS = [500, 1000, 2000, 4000];

declare global {
  interface Window {
    __fakeHub?: FakeHub;
  }
}

export function useHub(): [PanelState, HubActions] {
  const [state, dispatch] = useReducer(reducer, initialState);
  const stateRef = useRef(state);
  stateRef.current = state;
  const clientRef = useRef<HubClient | null>(null);
  // Text or mode queued before there was a chat, keyed by the chat.create request.
  const pendingCreateRef = useRef<string | null>(null);
  const queued = useRef(new Map<string, string>());
  const queuedMode = useRef(new Map<string, ChatMode>());

  useEffect(() => {
    const target = hubTarget();
    let makeSocket: ConstructorParameters<typeof HubClient>[1];
    if (target.fake) {
      const fake = new FakeHub({ scenario: target.fake });
      window.__fakeHub = fake;
      makeSocket = () => fake.socket();
    }
    const client = new HubClient(target.url, makeSocket);
    clientRef.current = client;
    let attempts = 0;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;

    const offHandlers: Array<() => void> = [];
    const route = (m: HubEnvelope) => {
      dispatch({ type: "hub", message: m });
      if (m.type === "chat.changed" && m.request_id && m.request_id === pendingCreateRef.current) {
        pendingCreateRef.current = null;
      }
      if (m.type === "error" && m.request_id && m.request_id === pendingCreateRef.current) {
        pendingCreateRef.current = null;
        queuedMode.current.delete(m.request_id);
        queued.current.delete(m.request_id);
      }
      if (m.type === "chat.changed" && m.request_id && queuedMode.current.has(m.request_id)) {
        const mode = queuedMode.current.get(m.request_id)!;
        queuedMode.current.delete(m.request_id);
        trySend(client, { type: "chat.set_mode", chat_id: m.chat.id, mode });
      }
      if (m.type === "chat.changed" && m.request_id && queued.current.has(m.request_id)) {
        const text = queued.current.get(m.request_id)!;
        queued.current.delete(m.request_id);
        const id = trySend(client, { type: "chat.send", chat_id: m.chat.id, text });
        if (id) dispatch({ type: "user-sent", chatId: m.chat.id, requestId: id, text, at: new Date().toISOString() });
      }
    };
    const types: HubEnvelope["type"][] = [
      "welcome", "live.status", "tracks", "chat.changed", "chat.closed", "chat.history",
      "chat.status", "chat.looked", "chat.delta", "chat.steps", "chat.actions", "chat.done",
      "voice.transcript", "settings", "usage.report", "usage.budget", "error",
    ];
    for (const t of types) offHandlers.push(client.on(t, route));
    offHandlers.push(
      client.onOpen(() => {
        attempts = 0;
        dispatch({ type: "connection", connection: "open" });
        client.send({ type: "hello", client: "browser" });
        client.send({ type: "tracks.list" });
      }),
      client.onClose((code) => {
        if (stopped) return;
        if (code === TOKEN_REJECTED) {
          dispatch({ type: "connection", connection: "rejected" });
          return;
        }
        dispatch({ type: "connection", connection: attempts === 0 ? "connecting" : "offline" });
        retry = setTimeout(connect, RETRY_MS[Math.min(attempts++, RETRY_MS.length - 1)]);
      }),
    );
    const connect = () => {
      try {
        client.connect();
      } catch {
        dispatch({ type: "connection", connection: "offline" });
        retry = setTimeout(connect, RETRY_MS[Math.min(attempts++, RETRY_MS.length - 1)]);
      }
    };
    connect();
    return () => {
      stopped = true;
      clearTimeout(retry);
      offHandlers.forEach((off) => off());
      client.close();
    };
  }, []);

  // Load the history of whichever chat is shown, once per connection.
  const active = state.activeChatId;
  const loaded = active !== null && state.turns[active] !== undefined;
  useEffect(() => {
    if (state.ready && active && !loaded) trySend(clientRef.current, { type: "chat.open", chat_id: active });
  }, [state.ready, active, loaded]);

  // Ask for the track list again whenever Live (or the example in use) changes.
  const liveKey = `${state.live.connected}|${state.live.example}`;
  useEffect(() => {
    if (state.ready) trySend(clientRef.current, { type: "tracks.list" });
  }, [state.ready, liveKey]);

  const actions = useMemo<HubActions>(() => {
    const client = () => clientRef.current;
    return {
      newChat(context = { follow_selection: true, pinned: [] }) {
        const id = trySend(client(), { type: "chat.create", context });
        if (id) dispatch({ type: "creating-chat", requestId: id });
      },
      selectChat(chatId) {
        dispatch({ type: "select-chat", chatId });
      },
      closeChat(chatId) {
        trySend(client(), { type: "chat.close", chat_id: chatId });
      },
      setContext(chatId, context) {
        trySend(client(), { type: "chat.update", chat_id: chatId, context });
      },
      setMode(chatId, mode) {
        const c = client();
        if (!c) return;
        if (chatId) {
          trySend(c, { type: "chat.set_mode", chat_id: chatId, mode });
          return;
        }
        const pending = pendingCreateRef.current;
        if (pending) {
          queuedMode.current.set(pending, mode);
          return;
        }
        const id = trySend(c, { type: "chat.create", context: { follow_selection: true, pinned: [] } });
        if (id) {
          pendingCreateRef.current = id;
          queuedMode.current.set(id, mode);
          dispatch({ type: "creating-chat", requestId: id });
        }
      },
      send(text) {
        const c = client();
        const chatId = stateRef.current.activeChatId;
        if (!c) return;
        if (chatId) {
          const id = trySend(c, { type: "chat.send", chat_id: chatId, text });
          if (id) dispatch({ type: "user-sent", chatId, requestId: id, text, at: new Date().toISOString() });
          return;
        }
        const pending = pendingCreateRef.current;
        if (pending) {
          queued.current.set(pending, text);
          return;
        }
        const id = trySend(c, { type: "chat.create", context: { follow_selection: true, pinned: [] } });
        if (id) {
          pendingCreateRef.current = id;
          queued.current.set(id, text);
          dispatch({ type: "creating-chat", requestId: id });
        }
      },
      confirmActions(chatId, actionIds) {
        trySend(client(), { type: "action.confirm", chat_id: chatId, action_ids: actionIds });
      },
      skipActions(chatId, actionIds) {
        trySend(client(), { type: "action.skip", chat_id: chatId, action_ids: actionIds });
      },
      undoActions(chatId, actionIds) {
        trySend(client(), { type: "action.undo", chat_id: chatId, action_ids: actionIds });
      },
      applyStep(chatId, turnId, stepIndex) {
        const requestId = trySend(client(), { type: "step.apply", chat_id: chatId, turn_id: turnId, step_index: stepIndex });
        if (requestId) dispatch({ type: "step-applying", requestId, turnId, stepIndex });
        else dispatch({ type: "notice", message: "The hub is offline. Reconnect to apply this step." });
      },
      transcribeVoice(audio, mime) {
        const c = client();
        if (!c?.connected) {
          dispatch({ type: "notice", message: "The hub isn't connected, so speech couldn't be transcribed." });
          return;
        }
        const request_id = `voice-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
        const sent = trySend(c, { type: "voice.transcribe", request_id, audio, mime });
        if (sent) dispatch({ type: "voice-started", requestId: request_id });
      },
      consumeTranscript() {
        dispatch({ type: "voice-consumed" });
      },
      notify(message) {
        dispatch({ type: "notice", message });
      },
      listTracks() {
        trySend(client(), { type: "tracks.list" });
      },
      updateSettings(change) {
        trySend(client(), { type: "settings.update", ...change });
      },
      testSettings() {
        trySend(client(), { type: "settings.test" });
      },
      useExample(name) {
        trySend(client(), { type: "live.use_example", name });
      },
      show(view) {
        dispatch({ type: "show", view });
      },
      dismissNotice() {
        dispatch({ type: "dismiss-notice" });
      },
      loadUsage(range) {
        const next = range ?? stateRef.current.usageRange;
        dispatch({ type: "usage-range", range: next });
        trySend(client(), { type: "usage.get", range: next });
      },
    };
  }, []);

  return [state, actions];
}

function trySend(client: HubClient | null, message: ClientEnvelope): string | null {
  if (!client?.connected) return null;
  try {
    return client.send(message);
  } catch {
    return null;
  }
}
