/** Ask browsers that support Audio Session for the music playback category. */
export function usePlaybackAudioSession() {
  const session = (navigator as Navigator & { audioSession?: { type: string } }).audioSession;
  try { if (session && session.type !== 'playback') session.type = 'playback'; } catch { /* browser-dependent */ }
}

/** Connect the web player to system playback controls and headset buttons. */
export function setNowPlaying(track: {
  title: string;
  artist: string;
  album?: string;
  cover_url?: string | null;
  cover_small_url?: string | null;
} | null) {
  const session = navigator.mediaSession;
  if (!session || typeof MediaMetadata === 'undefined') return;
  if (!track) {
    session.metadata = null;
    return;
  }
  const cover = [track.cover_url, track.cover_small_url].flatMap((src) => {
    if (!src) return [];
    try {
      const url = new URL(src, window.location.href);
      return url.protocol === 'https:' || url.protocol === 'http:' ? [url.href] : [];
    } catch { return []; }
  })[0];
  session.metadata = new MediaMetadata({
    title: track.title,
    artist: track.artist || 'HomeMusic',
    album: track.album,
    artwork: cover ? [{ src: cover }] : [
      { src: new URL('/icons/icon-192.png', window.location.href).href, sizes: '192x192', type: 'image/png' },
      { src: new URL('/icons/icon-512.png', window.location.href).href, sizes: '512x512', type: 'image/png' },
    ],
  });
}

export function setMediaAction(action: MediaSessionAction, handler: MediaSessionActionHandler | null) {
  try { navigator.mediaSession?.setActionHandler(action, handler); } catch { /* browser-dependent action */ }
}

export function setMediaPlaybackState(phase: MediaSessionPlaybackState) {
  if (navigator.mediaSession) navigator.mediaSession.playbackState = phase;
}

export function syncMediaPosition(audio?: HTMLAudioElement) {
  const session = navigator.mediaSession;
  if (!session?.setPositionState) return;
  try {
    if (!audio || !Number.isFinite(audio.duration) || audio.duration <= 0 ||
        !Number.isFinite(audio.currentTime) || !Number.isFinite(audio.playbackRate) || audio.playbackRate <= 0) {
      session.setPositionState();
      return;
    }
    session.setPositionState({
      duration: audio.duration,
      position: Math.max(0, Math.min(audio.currentTime, audio.duration)),
      playbackRate: audio.playbackRate,
    });
  } catch {
    // The browser may reject position updates during its media session transitions.
  }
}
