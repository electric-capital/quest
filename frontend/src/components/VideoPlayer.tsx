/**
 * The file viewer's video view: native controls over a URL the browser
 * streams itself with Range requests (iOS Safari plays nothing else), so
 * the file is never buffered in JS. Never autoplays.
 *
 * The effect, not JSX, owns `src`: dropping it on unmount or URL change is
 * what stops both playback and the download (a detached <video> may keep
 * fetching), and StrictMode's second mount must get it back.
 */

import { useEffect, useRef, useState } from 'react';
import type { VideoInfo } from '../utils/videoInfo';

interface VideoPlayerProps {
  /** Same-origin URL of a route that answers Range requests. */
  url: string;
  fileName: string;
  /** Called as the browser learns the dimensions and the duration. */
  onInfo: (info: VideoInfo) => void;
  /** Called with a user-facing message when the video cannot be (further) played. */
  onError: (message: string) => void;
}

function playbackErrorMessage(error: MediaError | null): string {
  // 2 is MediaError.MEDIA_ERR_NETWORK: the transfer broke after it had begun.
  if (error?.code === 2) {
    return 'The connection was lost while loading this video. Reopen it to try again, or download the file.';
  }
  // A failed request and an unsupported codec are the same error to the page.
  return "This video can't be played here. It may be damaged, no longer available, or in a format this browser doesn't support. Download the file to play it in another app.";
}

export function VideoPlayer({ url, fileName, onInfo, onError }: VideoPlayerProps) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    setLoading(true);
    video.src = url;
    return () => {
      video.pause();
      video.removeAttribute('src');
      video.load();
    };
  }, [url]);

  const stopLoading = () => setLoading(false);

  const reportInfo = (e: React.SyntheticEvent<HTMLVideoElement>) => {
    const { videoWidth: width, videoHeight: height, duration } = e.currentTarget;
    setLoading(false);
    onInfo({
      dimensions: width && height ? { width, height } : null,
      // Infinity for a WebM written without a duration (e.g. a recording).
      duration: Number.isFinite(duration) ? duration : null,
    });
  };

  return (
    <div className="file-viewer-video-container">
      {/* The player stays usable under the label: a browser saving data may
          load nothing (`suspend`) until the user presses play. */}
      {loading && <div className="file-viewer-video-loading" role="status">Loading...</div>}
      <video
        ref={videoRef}
        className="file-viewer-video"
        aria-label={fileName}
        controls
        playsInline
        preload="metadata"
        onLoadedMetadata={reportInfo}
        onDurationChange={reportInfo}
        onSuspend={stopLoading}
        onError={(e) => onError(playbackErrorMessage(e.currentTarget.error))}
      />
    </div>
  );
}
