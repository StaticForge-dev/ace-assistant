import { describe, expect, it } from "vitest";
import {
  MAX_QUEUED,
  PageOutbox,
  type PageEvent,
} from "../../../src/main/outbox";

const ev = (n: number): PageEvent => ({ kind: "toast", payload: n });

describe("PageOutbox", () => {
  it("holds events until the page subscribed, then replays state first and the queue in order", () => {
    const sent: PageEvent[] = [];
    const box = new PageOutbox((e) => sent.push(e));
    box.push(ev(1));
    box.push(ev(2));
    expect(sent).toEqual([]);
    box.markReady([{ kind: "bridge", payload: { connected: true } }]);
    expect(
      sent.map((e) => (e.kind === "bridge" ? "bridge" : e.payload)),
    ).toEqual(["bridge", 1, 2]);
    box.push(ev(3));
    expect(sent.at(-1)).toEqual(ev(3));
  });

  it("a reload starts over and a second ready replays nothing twice", () => {
    const sent: PageEvent[] = [];
    const box = new PageOutbox((e) => sent.push(e));
    box.markReady([]);
    box.markReady([ev(9)]);
    expect(sent).toEqual([]);
    box.reset();
    box.push(ev(4));
    expect(sent).toEqual([]);
    box.markReady([]);
    expect(sent).toEqual([ev(4)]);
  });

  it("the queue is bounded, newest kept", () => {
    const sent: PageEvent[] = [];
    const box = new PageOutbox((e) => sent.push(e));
    for (let i = 0; i < MAX_QUEUED + 10; i++) box.push(ev(i));
    box.markReady([]);
    expect(sent).toHaveLength(MAX_QUEUED);
    expect(sent.at(-1)).toEqual(ev(MAX_QUEUED + 9));
  });
});
