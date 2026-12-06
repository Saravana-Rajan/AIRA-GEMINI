// frontend/app/test/translator.test.tsx — translator mode on the phone: channel-tagged audio is played, the chip
// shows "Translator: Tamil ⇄ Hindi", the screen reader hears a sentence, translated captions say who they are for.
import { describe, it, expect, afterEach, beforeEach, vi } from "vitest";
import { render } from "preact";
import { act } from "preact/test-utils";
import { isServerMsg, type ServerMsg } from "@aira/contracts";
import { createDispatcher } from "../src/core/dispatch";
import { ConfirmState } from "../src/core/confirm";
import { initialScreen, reduceScreen, type ScreenInput, type ScreenState } from "../src/ui/screenState";
import { localizeStatus } from "../src/ui/AppShell";
import { CaptionArea } from "../src/ui/CaptionArea";
import { channelLabel, languageName, translatorAnnouncement, translatorChip, TRANSLATOR } from "../src/ui/translator";

const run = (...inputs: ScreenInput[]): ScreenState => inputs.reduce(reduceScreen, initialScreen);
const ready: ServerMsg = { t: "ready", sessionId: "s1", resume: "s1", mock: false };
const on: ServerMsg = { t: "translate", on: true, owner: "ta", customer: "hi" };
const off: ServerMsg = { t: "translate", on: false, owner: "ta", customer: "hi" };

function deps() {
  return {
    playback: { enqueue: vi.fn(), flush: vi.fn(), resume: vi.fn() },
    thinking: { disarm: vi.fn() },
    earcon: vi.fn(), haptic: vi.fn(), speak: vi.fn(),
    confirm: new ConfirmState(),
    ctx: () => ({ mock: false, msSinceLiveAudio: 5000, screenReaderMode: false }),
    onTranslate: vi.fn(),
    ui: vi.fn(),
  };
}

describe("translator mode: the wire", () => {
  it("accepts channel-tagged audio and captions and the translate state, and rejects an unknown channel", () => {
    expect(isServerMsg({ t: "audio", pcm24: "AAAA", channel: "customer" })).toBe(true);
    expect(isServerMsg({ t: "audio", pcm24: "AAAA", channel: "owner" })).toBe(true);
    expect(isServerMsg({ t: "audio", pcm24: "AAAA" })).toBe(true);
    expect(isServerMsg({ t: "audio", pcm24: "AAAA", channel: "vendor" })).toBe(false);
    expect(isServerMsg({ t: "transcript", role: "aira", text: "दो दही", final: true, lang: "hi", channel: "customer" })).toBe(true);
    expect(isServerMsg({ t: "transcript", role: "aira", text: "x", final: true, channel: 1 })).toBe(false);
    expect(isServerMsg(on)).toBe(true);
    expect(isServerMsg({ t: "translate", on: "yes", owner: "ta", customer: "hi" })).toBe(false);
    expect(isServerMsg({ t: "translate", on: true, owner: "ta" })).toBe(false);
  });
});

describe("translator mode: playback", () => {
  it("plays both channels through the one output, like AIRA's own voice", () => {
    const d = deps(); const dispatch = createDispatcher(d as any);
    dispatch({ t: "audio", pcm24: "QUFB", channel: "customer" });
    dispatch({ t: "audio", pcm24: "QkJC", channel: "owner" });
    dispatch({ t: "audio", pcm24: "Q0ND" });
    expect(d.playback.enqueue.mock.calls.map((c) => c[0])).toEqual(["QUFB", "QkJC", "Q0ND"]);
  });

  it("the mode starting lifts a barge-in hold and tells the screen reader; nothing is spoken by the phone", () => {
    const d = deps(); const dispatch = createDispatcher(d as any);
    dispatch({ t: "cue", cue: "interrupted" });
    dispatch(on);
    expect(d.playback.resume).toHaveBeenCalledTimes(1);
    expect(d.onTranslate).toHaveBeenCalledWith(on);
    expect(d.speak).not.toHaveBeenCalled();
    expect(d.ui).toHaveBeenLastCalledWith(on);
    dispatch(off);
    expect(d.onTranslate).toHaveBeenLastCalledWith(off);
  });
});

describe("translator mode: the screen", () => {
  it("the chip shows the two languages while the mode is on, in the owner's label language", () => {
    const s = run(ready, on);
    expect(s.translator).toEqual({ owner: "ta", customer: "hi" });
    expect(localizeStatus(s, "en", null).status.label).toBe("Ready · Translator: Tamil ⇄ Hindi");
    expect(localizeStatus(s, "ta", null).status.label).toBe("தயார் · மொழிபெயர்ப்பு: தமிழ் ⇄ ஹிந்தி");
    expect(localizeStatus(s, "hi", null).status.label).toBe("तैयार · अनुवादक: तमिल ⇄ हिंदी");
    expect(translatorChip({ owner: "ta", customer: "xx" }, "en")).toBe("Translator: Tamil ⇄ xx"); // an unknown code is shown as it is
  });

  it("off, a new session and nothing else clear it", () => {
    expect(run(ready, on, off).translator).toBeUndefined();
    expect(localizeStatus(run(ready, on, off), "en", null).status.label).toBe("Ready");
    expect(run(ready, on, ready).translator).toBeUndefined();
    expect(run(ready, on, { t: "cue", cue: "done" }).translator).toEqual({ owner: "ta", customer: "hi" });
    expect(run(ready, on, { t: "local", event: "talk" }).translator).toEqual({ owner: "ta", customer: "hi" });
  });

  it("a translated caption remembers who it is for; AIRA's own line and a new turn forget it", () => {
    const heard: ServerMsg = { t: "transcript", role: "user", text: "ரெண்டு தயிர் இருக்கு", final: true };
    const said: ServerMsg = { t: "transcript", role: "aira", text: "दो दही हैं", final: true, lang: "hi", channel: "customer" };
    const s = run(ready, on, heard, said);
    expect([s.userText, s.airaText, s.captionFor]).toEqual(["ரெண்டு தயிர் இருக்கு", "दो दही हैं", "customer"]);
    expect(s.status.kind).toBe("ready");
    expect(run(ready, on, heard, said, heard).captionFor).toBeUndefined();
    expect(run(ready, on, said, { t: "transcript", role: "aira", text: "Translator off.", final: true }).captionFor).toBeUndefined();
    expect(run(ready, on, said, off).captionFor).toBeUndefined();
  });

  it("the screen reader hears a sentence with both language names and how to stop, never the arrow", () => {
    expect(translatorAnnouncement({ on: true, owner: "ta", customer: "hi" }, "en"))
      .toBe("Translator mode on: Tamil and Hindi. Say stop translation, or long-press, to end it.");
    expect(translatorAnnouncement({ on: true, owner: "ta", customer: "hi" }, "ta")).toContain("தமிழ், ஹிந்தி");
    expect(translatorAnnouncement({ on: false, owner: "ta", customer: "hi" }, "hi")).toBe(TRANSLATOR.off.hi);
    for (const lang of ["en", "ta", "hi"] as const) {
      expect(translatorAnnouncement({ on: true, owner: "ta", customer: "hi" }, lang)).not.toMatch(/[⇄{}]/);
    }
    for (const row of Object.values(TRANSLATOR)) expect(Object.keys(row).sort()).toEqual(["en", "hi", "ta"]);
    expect(languageName("hi-IN", "en")).toBe("Hindi");
  });
});

describe("translator mode: captions", () => {
  let root: HTMLDivElement;
  beforeEach(() => { root = document.createElement("div"); document.body.appendChild(root); });
  afterEach(() => { act(() => render(null, root)); root.remove(); });

  it("a translated caption is labelled with its listener instead of AIRA", () => {
    act(() => render(<CaptionArea userText="ரெண்டு தயிர்" airaText="दो दही" lang="en" captionFor="customer" />, root));
    expect(root.querySelector(".caption--aira .caption__who")?.textContent).toBe(channelLabel("customer", "en"));
    expect(root.textContent).toContain("For the customer");
    act(() => render(<CaptionArea userText="दो दही" airaText="ரெண்டு தயிர்" lang="ta" captionFor="owner" />, root));
    expect(root.querySelector(".caption--aira .caption__who")?.textContent).toBe("உங்களுக்கு");
    act(() => render(<CaptionArea userText="hi" airaText="Hello" lang="en" />, root));
    expect(root.querySelector(".caption--aira .caption__who")?.textContent).toBe("AIRA");
  });
});
