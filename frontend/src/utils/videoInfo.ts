/** What the browser reports about a video; null while (or if never) known. */
export interface VideoInfo {
  dimensions: { width: number; height: number } | null;
  /** Seconds. */
  duration: number | null;
}

/** Seconds as a player clock: `0:07`, `12:34`, `1:02:03`. */
export function formatVideoDuration(seconds: number): string {
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, '0');
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`;
}

/** The viewer's metadata line, e.g. `1920 × 1080 · 0:12`; '' when nothing is known. */
export function formatVideoInfo({ dimensions, duration }: VideoInfo): string {
  return [
    dimensions && `${dimensions.width} \u00d7 ${dimensions.height}`,
    duration !== null && formatVideoDuration(duration),
  ].filter(Boolean).join(' \u00b7 ');
}
