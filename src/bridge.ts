// Our music-bridge (JioSaavn + YouTube Music via yt-dlp), a LAN service next to Ether. The bridge picks a verified
// album and track and returns a stable stream URL that it proxies, so this source only asks it one question per track.
import type { HostEnv, KindItem, PlayableSource } from "./types.ts";

export const DEFAULT_BRIDGE_URL = "http://192.168.1.151:8765"; // CT106, next to Ether

interface BridgeAnswer {
  source?: string;
  label?: string;
  mime?: string;
  url?: string;
  durationSec?: number | null;
}

function text(value: unknown): string {
  return value === undefined || value === null ? "" : String(value);
}

export class BridgeSource {
  constructor(private env: HostEnv, private base: string) {}

  /** The bridge's answer for one track, or undefined when it has no verified match or does not answer in time. */
  resolve(item: KindItem, timeoutMs: number): PlayableSource | undefined {
    const base = this.base.replace(/\/+$/, "");
    if (!base || timeoutMs < 500) return undefined;
    const hints = (item.hints || {}) as Record<string, unknown>;
    const fields = (item.fields || {}) as Record<string, unknown>;
    const params: Record<string, string> = {
      artist: text(hints.artistName || fields.artistName || hints.trackArtistName),
      album: text(hints.albumTitle || fields.albumTitle),
      title: text(item.title),
      number: text(hints.trackNumber || fields.trackNumber || ""),
      duration: text(Math.round(Number(hints.durationSec || fields.duration || 0)) || ""),
      year: text(fields.year || hints.year || ""),
    };
    if (!params.album || !params.title) return undefined;
    const query = Object.entries(params).filter(([, v]) => v !== "").map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join("&");
    let response: { status: number; body: string };
    try {
      response = this.env.http.fetch({ url: `${base}/resolve?${query}`, timeoutMs });
    } catch (error) {
      this.env.log("debug", "music-bridge did not answer.", item.id);
      return undefined;
    }
    if (response.status !== 200) return undefined;
    let answer: BridgeAnswer;
    try {
      answer = JSON.parse(response.body) as BridgeAnswer;
    } catch {
      return undefined;
    }
    if (!answer.url || !answer.url.startsWith(base + "/stream/")) return undefined;
    return {
      id: `bridge:${answer.source || "music"}`,
      label: answer.label || "music-bridge",
      pattern: "direct",
      mime: answer.mime || "audio/mp4",
      url: answer.url,
      durationSec: answer.durationSec || undefined,
      // The bridge URL is stable; the bridge refreshes the upstream link itself.
      expiresAt: Math.floor(this.env.now() / 1000) + 6 * 3600,
    };
  }
}
