// Response latency as the Live page shows it: the time from the end of the person's speech to AIRA's first
// audio chunk leaving the server (the feed's `latencyMs`), and the tool time of that turn (`toolMs`) when a
// tool ran. Pure helpers: the colour thresholds and the text.

/** Under this the reply feels instant: green. */
export const LATENCY_OK_MS = 1000;
/** Up to this it is noticeable but fine: amber. Above: red. */
export const LATENCY_WARN_MS = 2000;

export type LatencyTone = "ok" | "warn" | "slow";

/** green < 1 s, amber 1-2 s, red > 2 s. */
export function latencyTone(ms: number): LatencyTone {
  if (ms < LATENCY_OK_MS) return "ok";
  return ms <= LATENCY_WARN_MS ? "warn" : "slow";
}

/** What a colour-blind viewer or a screen reader gets instead of the colour. */
export const TONE_TEXT: Record<LatencyTone, string> = { ok: "fast", warn: "fair", slow: "slow" };

/** 420 -> "0.42 s". */
export function latencyText(ms: number): string {
  return `${(Math.max(0, ms) / 1000).toFixed(2)} s`;
}

/** 1200 -> "1.2 s" (tool time: one decimal is enough). */
export function toolText(ms: number): string {
  return `${(Math.max(0, ms) / 1000).toFixed(1)} s`;
}

/** A usable millisecond count from a feed field (a finite number >= 0), else null. */
export function msOf(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null;
}
