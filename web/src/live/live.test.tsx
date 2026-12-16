// Live mode (issue #301): the WebSocket client, the reducer that keeps the chart document current, the inject
// form and the modify action, against the schema of the live server (#300).

import { renderToString } from "react-dom/server";
import { describe, expect, it } from "vitest";
import raw from "../../public/data/2025-08-20.json?raw";
import { LiveStatus } from "../ops/CardPanel";
import type { ChartData } from "../types";
import { LiveClient, RETRY_MS, type SocketLike } from "./client";
import { LiveModify, modifyAction } from "./LiveModify";
import { LivePanel, injectAction } from "./LivePanel";
import { type Hello, type LiveCard, type Tick, defaultLiveUrl, liveUrl, parse } from "./protocol";
import { EMPTY_PREVIEW, INITIAL, type LiveState, followWindow, openCards, reduce, shownCard } from "./reducer";

const day = JSON.parse(raw) as ChartData;
const NOW = 8 * 3600;
const [t1, t2] = day.trains;

function hello(): Hello {
  const doc: ChartData = {
    ...day,
    trains: day.trains.map((t) => ({ ...t, actual: t.actual.filter((p) => p[0] <= NOW) })),
    preview: EMPTY_PREVIEW,
  };
  return {
    type: "hello",
    schema: 1,
    session: {
      day: "2025-08-20",
      from_s: NOW,
      to_s: NOW + 4 * 3600,
      tick_s: 60,
      now_s: NOW,
      speed: 60,
      paused: false,
      ended: false,
      planner: "greedy",
      reject_reasons: ["UNSAFE_LOCAL", "CREW_LOCO", "PRIORITY_INSTRUCTION", "DATA_WRONG", "OTHER"],
      inject: {
        kinds: ["signal_failure", "point_failure", "tsr", "late_train"],
        defaults: { duration_min: 45, speed_kmh: 30, delay_min: 20 },
        blocks: [{ id: "KTV-KPL", from: "KTV", to: "KPL", direction: "DN", lines: ["DN", "UP"] }],
        stations: [{ code: "VZM", lines: [1, 2, 3] }],
        trains: [
          { id: t1.id, name: t1.name, entry_s: NOW - 600 },
          { id: t2.id, name: t2.name, entry_s: NOW + 3600 },
        ],
      },
    },
    doc,
  };
}

function card(id: string, status: string, rec: string, optStatus = "PRESENTED"): LiveCard {
  const option = { ...day.preview.options[0], id: rec };
  return {
    id,
    demo: false,
    context: `Conflict: ${t1.id} / ${t2.id} at KTV~KPL`,
    valid_until_s: NOW + 900,
    options: [
      {
        ...option,
        live: {
          rec_id: rec,
          status: optStatus,
          authored_by: "greedy",
          valid_until_s: NOW + 900,
          warn: [],
          fail: [],
          kpi_delta: {},
          orders: optStatus === "PRESENTED" ? [] : [{ order_id: "ORD-00001", text: `SM/KPL: hold ${t1.id} until 08:20`, status: "ACKNOWLEDGED", reason_code: null }],
          follow_up: null,
          holds: [{ run_id: t1.id, station: "KPL", until_s: NOW + 1200 }],
        },
      },
    ],
    live: { status, created_s: NOW, cycle: 1, kind: "decision", trains: [t1.id, t2.id], resource: "KTV~KPL", conflict: { priority: "P2", p_conflict: 0.8 } },
  };
}

function tick(seq: number, extra: Partial<Tick> = {}): Tick {
  return {
    type: "tick",
    seq,
    now_s: NOW + seq * 60,
    speed: 60,
    paused: false,
    ended: false,
    points: {},
    replace: {},
    positions: {},
    alerts: [],
    cards: [],
    kpis: { trains_running: 3 },
    disruptions: [],
    events: [],
    cycle: null,
    ...extra,
  };
}

const started = (): LiveState => reduce(INITIAL, hello());
const text = (html: string) => html.replaceAll("<!-- -->", ""); // React's markers between text nodes

describe("live reducer", () => {
  it("takes the hello's chart document, session and clock", () => {
    const s = started();
    expect(s.connected).toBe(true);
    expect(s.session?.planner).toBe("greedy");
    expect(s.now).toBe(NOW);
    expect(s.data?.trains.length).toBe(day.trains.length);
    expect(s.data?.preview.options).toEqual([]);
  });

  it("appends the new points to the trains' actual lines, and replaces a line the world changed", () => {
    const s0 = started();
    const before = s0.data!.trains.find((t) => t.id === t1.id)!.actual.length;
    const s1 = reduce(s0, tick(1, { points: { [t1.id]: [[NOW + 60, 12.5]] }, replace: { [t2.id]: [[NOW, 3]] } }));
    const a = s1.data!.trains.find((t) => t.id === t1.id)!;
    expect(a.actual.length).toBe(before + 1);
    expect(a.actual[a.actual.length - 1]).toEqual([NOW + 60, 12.5]);
    expect(s1.data!.trains.find((t) => t.id === t2.id)!.actual).toEqual([[NOW, 3]]);
    const untouched = s0.data!.trains[2];
    expect(s1.data!.trains[2]).toBe(untouched); // no copy of a train that did not move
    expect(s1.now).toBe(NOW + 60);
    expect(s1.kpis.trains_running).toBe(3);
  });

  it("shows the newest open card, a selected one while it is listed, and ignores a repeated tick", () => {
    const cards = [card("CARD-0002", "open", "REC-0002"), card("CARD-0001", "executing", "REC-0001", "EXECUTING")];
    const s1 = reduce(started(), tick(1, { cards }));
    expect(s1.data!.preview.id).toBe("CARD-0002");
    expect(openCards(s1.cards).map((c) => c.id)).toEqual(["CARD-0002"]);
    const s2 = reduce(s1, { type: "select", card: "CARD-0001" });
    expect(s2.data!.preview.id).toBe("CARD-0001");
    expect(shownCard(cards, "CARD-9999")?.id).toBe("CARD-0002");
    expect(reduce(s2, tick(1, { cards: [] }))).toBe(s2);
    const s3 = reduce(s2, tick(2, { cards: [] }));
    expect(s3.data!.preview.id).toBe(EMPTY_PREVIEW.id);
  });

  it("logs events newest first and the results of actions", () => {
    const s1 = reduce(started(), tick(1, { events: [{ time_s: NOW, kind: "card", text: "first" }, { time_s: NOW, kind: "order", text: "second" }] }));
    expect(s1.log.map((e) => e.text)).toEqual(["second", "first"]);
    const s2 = reduce(s1, { type: "result", action: "accept", ok: true, detail: "REC-0002 ORDER_ISSUED" });
    expect(s2.last?.ok).toBe(true);
    expect(s2.log[0].text).toBe("accept: REC-0002 ORDER_ISSUED");
    expect(reduce(s2, { type: "closed", reason: "gone" })).toMatchObject({ connected: false, error: "gone" });
  });
});

class FakeSocket implements SocketLike {
  readyState = 0;
  onopen: SocketLike["onopen"] = null;
  onclose: SocketLike["onclose"] = null;
  onerror: SocketLike["onerror"] = null;
  onmessage: SocketLike["onmessage"] = null;
  sent: string[] = [];
  closed = false;
  send(data: string) {
    this.sent.push(data);
  }
  close() {
    this.closed = true;
  }
  open() {
    this.readyState = 1;
    this.onopen?.({});
  }
}

describe("live client", () => {
  it("parses the server's messages, queues actions until open and reconnects with backoff", () => {
    const sockets: FakeSocket[] = [];
    const got: string[] = [];
    const timers: number[] = [];
    let fire: (() => void) | null = null;
    const client = new LiveClient(
      "ws://x/ws",
      (m) => got.push(m.type),
      () => {
        const s = new FakeSocket();
        sockets.push(s);
        return s;
      },
      (fn, ms) => {
        timers.push(ms);
        fire = fn;
        return 0 as unknown as ReturnType<typeof setTimeout>;
      },
    );
    client.connect();
    client.send({ action: "pause" });
    expect(sockets[0].sent).toEqual([]);
    sockets[0].open();
    expect(sockets[0].sent).toEqual([JSON.stringify({ action: "pause" })]);
    sockets[0].onmessage?.({ data: JSON.stringify(tick(1)) });
    sockets[0].onmessage?.({ data: "not json" });
    sockets[0].onmessage?.({ data: JSON.stringify({ type: "other" }) });
    client.send({ action: "accept", rec_id: "REC-0001" });
    expect(JSON.parse(sockets[0].sent[1])).toEqual({ action: "accept", rec_id: "REC-0001" });
    sockets[0].onclose?.({ reason: "" });
    expect(got).toEqual(["open", "tick", "closed"]);
    expect(timers).toEqual([RETRY_MS[0]]);
    fire!();
    expect(sockets.length).toBe(2);
    sockets[1].onclose?.({});
    expect(timers).toEqual([RETRY_MS[0], RETRY_MS[1]]);
    client.close();
    fire!();
    expect(sockets.length).toBe(2); // closed: no more reconnects
  });

  it("parses only known messages", () => {
    expect(parse(JSON.stringify(hello()))?.type).toBe("hello");
    expect(parse('{"type":"result","ok":false}')?.type).toBe("result");
    expect(parse("[]")).toBeNull();
    expect(parse("{")).toBeNull();
  });

  it("finds the server from ?live= or the page", () => {
    const loc = { protocol: "http:", host: "localhost:8765" };
    expect(liveUrl("", loc)).toBeNull();
    expect(liveUrl("?live=ws://10.0.0.1:9000/ws", loc)).toBe("ws://10.0.0.1:9000/ws");
    expect(liveUrl("?live", loc)).toBe("ws://localhost:8765/ws");
    expect(defaultLiveUrl({ protocol: "https:", host: "demo.example" })).toBe("wss://demo.example/ws");
  });
});

describe("live controls", () => {
  const blank = { block: "", line: "", station: "", lineNo: "", train: "", duration: "", speed: "", delay: "" };

  it("builds the inject actions, and says what is missing", () => {
    expect(injectAction("signal_failure", blank)).toBe("choose a block section");
    expect(injectAction("tsr", { ...blank, block: "KTV-KPL", line: "DN", speed: "20", duration: "30" })).toEqual({
      action: "inject",
      kind: "tsr",
      block_id: "KTV-KPL",
      line_id: "DN",
      duration_min: 30,
      speed_kmh: 20,
    });
    expect(injectAction("point_failure", { ...blank, station: "VZM" })).toBe("choose a station line");
    expect(injectAction("point_failure", { ...blank, station: "VZM", lineNo: "3" })).toMatchObject({ station: "VZM", line_no: 3 });
    expect(injectAction("late_train", { ...blank, train: t2.id, delay: "25" })).toEqual({ action: "inject", kind: "late_train", run_id: t2.id, delay_min: 25 });
  });

  it("modifies a hold of an open option, never to before now", () => {
    const opt = card("CARD-0001", "open", "REC-0001").options[0];
    const hold = opt.live.holds[0];
    expect(modifyAction(opt, hold, 10, NOW)).toEqual({ action: "modify", rec_id: "REC-0001", run_id: t1.id, station: "KPL", until_s: hold.until_s + 600 });
    expect(modifyAction(opt, hold, -60, NOW)).toBeNull();
    const html = renderToString(<LiveModify option={opt} now={NOW} send={() => undefined} onClose={() => undefined} />);
    expect(html).toContain("Propose");
    const done = card("CARD-0001", "executing", "REC-0001", "EXECUTING").options[0];
    expect(renderToString(<LiveModify option={done} now={NOW} send={() => undefined} onClose={() => undefined} />)).toContain("Only an open");
  });

  it("renders the panel with the clock, the cards and the inject menu", () => {
    const s = reduce(started(), tick(1, { cards: [card("CARD-0001", "open", "REC-0001")], kpis: { trains_running: 7, orders_issued: 2 } }));
    const html = text(renderToString(<LivePanel state={s} url="ws://x/ws" send={() => undefined} onCard={() => undefined} />));
    expect(html).toContain("connected");
    expect(html).toContain("CARD-0001");
    expect(html).toContain("Inject disruption");
    expect(html).toContain("7 trains running");
  });

  it("shows an option's lifecycle outcome on the card", () => {
    const opt = card("CARD-0001", "executing", "REC-0001", "EXECUTING").options[0];
    const html = text(renderToString(<LiveStatus option={opt} />));
    expect(html).toContain("REC-0001");
    expect(html).toContain("executing");
    expect(html).toContain("ORD-00001 acknowledged");
    expect(renderToString(<LiveStatus option={day.preview.options[0]} />)).toBe("");
  });
});

describe("live chart window", () => {
  it("follows the clock: still while now is in the first three quarters, then slid on with the same span", () => {
    const w = { start: NOW - 3600, end: NOW + 3600 };
    expect(followWindow(w, NOW)).toBe(w);
    const moved = followWindow(w, NOW + 3000);
    expect(moved.end - moved.start).toBe(7200);
    expect(moved.start).toBeLessThan(NOW + 3000);
    expect(NOW + 3000 - moved.start).toBeCloseTo(0.35 * 7200);
    expect(followWindow({ start: 12 * 3600, end: 14 * 3600 }, NOW).start).toBeLessThan(NOW); // a window ahead comes back
  });

  it("keeps the card the clock paused for", () => {
    const s = reduce(started(), tick(1, { paused: true, paused_for: "CARD-0001", cards: [card("CARD-0001", "open", "REC-0001")] }));
    expect(s.pausedFor).toBe("CARD-0001");
    const two = [card("CARD-0002", "open", "REC-0002"), card("CARD-0001", "open", "REC-0001")];
    expect(reduce(started(), tick(1, { paused: true, paused_for: "CARD-0001", cards: two })).data!.preview.id).toBe("CARD-0001");
    expect(text(renderToString(<LivePanel state={s} url="ws://x/ws" send={() => undefined} onCard={() => undefined} />))).toContain("The clock waits for you");
  });
});
