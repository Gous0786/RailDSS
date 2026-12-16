// WebSocket client of the live demo server (issue #301): parses frames, sends actions, reconnects.

import { type Action, type ServerMessage, parse } from "./protocol";

export const RETRY_MS = [500, 1000, 2000, 5000]; // reconnect backoff, the last repeated

/** What the client needs of a WebSocket (the browser's, or a fake in tests). */
export interface SocketLike {
  readyState: number;
  onopen: ((ev: unknown) => void) | null;
  onclose: ((ev: { reason?: string; code?: number }) => void) | null;
  onerror: ((ev: unknown) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  send(data: string): void;
  close(): void;
}

export type SocketFactory = (url: string) => SocketLike;
export type Listener = (msg: ServerMessage | { type: "open" } | { type: "closed"; reason: string }) => void;

const OPEN = 1; // WebSocket.OPEN

export class LiveClient {
  private socket: SocketLike | null = null;
  private retries = 0;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private stopped = false;
  private queue: string[] = []; // actions sent while (re)connecting

  constructor(
    readonly url: string,
    private readonly listener: Listener,
    private readonly factory: SocketFactory = (u) => new WebSocket(u) as unknown as SocketLike,
    private readonly schedule: (fn: () => void, ms: number) => ReturnType<typeof setTimeout> = (fn, ms) => setTimeout(fn, ms),
  ) {}

  connect(): void {
    this.stopped = false;
    const s = this.factory(this.url);
    this.socket = s;
    s.onopen = () => {
      this.retries = 0;
      this.listener({ type: "open" });
      for (const q of this.queue.splice(0)) s.send(q);
    };
    s.onmessage = (ev) => {
      const msg = typeof ev.data === "string" ? parse(ev.data) : null;
      if (msg) this.listener(msg);
    };
    s.onerror = () => undefined; // onclose follows and reconnects
    s.onclose = (ev) => {
      if (this.socket !== s) return;
      this.socket = null;
      this.listener({ type: "closed", reason: ev.reason || `disconnected from ${this.url}` });
      if (!this.stopped) this.retry();
    };
  }

  private retry(): void {
    const ms = RETRY_MS[Math.min(this.retries, RETRY_MS.length - 1)];
    this.retries += 1;
    this.timer = this.schedule(() => {
      this.timer = null;
      if (!this.stopped) this.connect();
    }, ms);
  }

  /** Send an action now, or once the connection is open. */
  send(action: Action): void {
    const text = JSON.stringify(action);
    if (this.socket && this.socket.readyState === OPEN) this.socket.send(text);
    else this.queue.push(text);
  }

  close(): void {
    this.stopped = true;
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    const s = this.socket;
    this.socket = null;
    s?.close();
  }
}
