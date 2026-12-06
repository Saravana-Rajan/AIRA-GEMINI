// Visible response latency on the Live page: the always-there badge in the conversation's head ("Response
// 0.42 s", plus "tool 1.2 s" when a tool ran), each AIRA reply's own figure, and the colour thresholds
// (green < 1 s, amber 1-2 s, red > 2 s).
import { afterEach, describe, expect, it } from "vitest";
import type { MonitorMsg } from "@aira/contracts";
import { cleanup, mount, text } from "./helpers/render";
import { LivePage } from "../src/pages/LivePage";
import { latencyText, latencyTone, msOf, toolText } from "../src/lib/latency";
import { follow, initialState, reduce, type LiveState } from "../src/lib/monitor";

afterEach(cleanup);

type MonInput = MonitorMsg extends infer M ? (M extends MonitorMsg ? Omit<M, "t" | "session" | "ts"> & { ts?: number; session?: string } : never) : never;
const T0 = 1760000000000;
const mon = (m: MonInput): MonitorMsg => ({ t: "mon", session: "s1", ts: T0 + 1000, ...m }) as MonitorMsg;
const stateOf = (msgs: MonitorMsg[]): LiveState => msgs.reduce(reduce, initialState());
const page = (state: LiveState) => mount(<LivePage state={state} conn="live" now={() => T0 + 2000} />);

const started = mon({ kind: "session", state: "start", lang: "en", uid: "u1", ts: T0 });
const latencyEvent = (latency_ms: number | null, tool_ms: number | null = null, final = false, session = "s1") =>
  mon({ kind: "event", name: "latency", detail: { latency_ms, tool_ms, final }, session });
const aira = (textOf: string, extra: { latencyMs?: number; toolMs?: number; final?: boolean } = {}) =>
  mon({ kind: "transcript", role: "aira", text: textOf, lang: "en", final: true, ...extra });
const owner = (textOf: string) => mon({ kind: "transcript", role: "owner", text: textOf, lang: "en", final: true });

describe("latency helpers", () => {
  it("colours by speed: green under 1 s, amber from 1 s to 2 s, red above", () => {
    expect([0, 420, 999].map(latencyTone)).toEqual(["ok", "ok", "ok"]);
    expect([1000, 1500, 2000].map(latencyTone)).toEqual(["warn", "warn", "warn"]);
    expect([2001, 5000].map(latencyTone)).toEqual(["slow", "slow"]);
  });

  it("writes seconds: two decimals for the response, one for the tool", () => {
    expect(latencyText(420)).toBe("0.42 s");
    expect(latencyText(1250)).toBe("1.25 s");
    expect(toolText(1200)).toBe("1.2 s");
    expect(msOf(420)).toBe(420);
    expect([msOf(null), msOf(undefined), msOf("420"), msOf(-1), msOf(Number.NaN)]).toEqual([null, null, null, null, null]);
  });
});

describe("reducer: latency", () => {
  it("keeps the last reply's latency from the feed's latency event, and logs no activity row for it", () => {
    const s = stateOf([started, latencyEvent(420)]);
    expect(s.latency).toEqual({ latencyMs: 420, toolMs: null, ts: T0 + 1000 });
    expect(s.activity.map((a) => a.name)).toEqual(["session_start"]);
    expect(stateOf([started, latencyEvent(420), latencyEvent(1800, 1200, true)]).latency).toMatchObject({ latencyMs: 1800, toolMs: 1200 });
    expect(stateOf([started, latencyEvent(420), latencyEvent(null, 900, true)]).latency).toMatchObject({ latencyMs: 420, toolMs: null }); // nothing measured: kept
  });

  it("puts the figures on AIRA's line, keeps them when a partial is replaced, and never on the person's", () => {
    const s = stateOf([started, owner("How much curd?"), aira("Two", { latencyMs: 420, final: false }), aira("Two packs.")]);
    expect(s.transcript.map((l) => [l.role, l.text, l.latencyMs, l.toolMs])).toEqual([
      ["owner", "How much curd?", undefined, undefined], ["aira", "Two packs.", 420, undefined]]);
    expect(s.latency).toMatchObject({ latencyMs: 420, toolMs: null });
  });

  it("completes the reply's tool time at turn end, only on the line of that same reply", () => {
    const turn = [started, aira("Two packs.", { latencyMs: 420 }), latencyEvent(420, 1200, true)];
    expect(stateOf(turn).transcript[0]).toMatchObject({ latencyMs: 420, toolMs: 1200 });
    const other = stateOf([started, aira("Two packs.", { latencyMs: 420 }), latencyEvent(650, 1200, true)]);
    expect(other.transcript[0].toolMs).toBeUndefined();
  });

  it("belongs to the followed session: another session's is ignored, and following another clears it", () => {
    const second = mon({ kind: "session", state: "start", lang: "en", uid: "u2", session: "s2", ts: T0 + 1 });
    const s = stateOf([started, second, latencyEvent(420), latencyEvent(2600, null, false, "s2")]);
    expect(s.latency).toMatchObject({ latencyMs: 420 });
    expect(follow(s, "s2").latency).toBeNull();
  });
});

describe("LivePage: latency badge", () => {
  it("is not there before a session is followed", () => {
    expect(page(initialState()).querySelector(".lat")).toBeNull();
  });

  it("is always there for the followed session: a dash before the first reply", () => {
    const badge = page(stateOf([started])).querySelector(".chat__head .lat")!;
    expect(badge.className).toBe("lat lat--none");
    expect(text(badge)).toBe("Response–");
  });

  it("reads Response 0.42 s in green, and adds the tool time when a tool ran", () => {
    const fast = page(stateOf([started, latencyEvent(420)])).querySelector(".lat")!;
    expect(text(fast.querySelector(".lat__label"))).toBe("Response");
    expect(text(fast.querySelector(".lat__value"))).toBe("0.42 s");
    expect(fast.getAttribute("data-tone")).toBe("ok");
    expect(fast.className).toBe("lat lat--ok");
    expect(fast.querySelector(".lat__tool")).toBeNull();
    const withTool = page(stateOf([started, latencyEvent(1500, 1200)])).querySelector(".lat")!;
    expect(text(withTool.querySelector(".lat__tool"))).toBe("tool 1.2 s");
  });

  it.each([[999, "ok"], [1000, "warn"], [2000, "warn"], [2001, "slow"]])("colours %i ms as %s", (ms, tone) => {
    const badge = page(stateOf([started, latencyEvent(ms)])).querySelector(".lat")!;
    expect(badge.getAttribute("data-tone")).toBe(tone);
    expect(badge.classList.contains(`lat--${tone}`)).toBe(true);
  });

  it("shows each AIRA reply's latency beside her name, coloured the same way, and none on the person's line", () => {
    const el = page(stateOf([
      started, owner("How much curd?"), aira("Two packs.", { latencyMs: 420, toolMs: 1200 }),
      owner("And milk?"), aira("Let me look.", { latencyMs: 2400 }), aira("Anything else?"),
    ]));
    const lats = [...el.querySelectorAll(".msg--aira")].map((li) => li.querySelector(".msg__lat"));
    expect(lats.map((n) => (n ? text(n) : null))).toEqual(["0.42 s · tool 1.2 s", "2.40 s", null]);
    expect(lats.slice(0, 2).map((n) => n!.getAttribute("data-tone"))).toEqual(["ok", "slow"]);
    expect(el.querySelector(".msg--owner .msg__lat")).toBeNull();
    expect(text(el.querySelector(".chat__head .lat__value"))).toBe("2.40 s"); // the badge: the last measured reply
  });
});
