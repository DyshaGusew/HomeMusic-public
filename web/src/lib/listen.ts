import { useSyncExternalStore } from 'react';
import { api, errorMessage, isAbort, listenStreamUrl } from '../api/client';
import type { LaunchOrigin, ListenOut } from '../api/types';
import { startDownload } from './actions';
import { STANDALONE } from './embedded';
import { hubEvents } from './events';
import { setMediaAction, setMediaPlaybackState, setNowPlaying, syncMediaPosition, usePlaybackAudioSession } from './mediaSession';
import { NATIVE_PLAYING_EVENT, canPlayAll, pauseNative, webPlayerShown } from './player';
import { listeningAccount, newEventId, newLaunch, playEvent, routeContext, type Launch } from './plays';

/** Listening to catalog tracks before downloading them, in the page itself (one `<audio>`): the Hub picks the
 * file a download would take and streams it (GET /api/listen). Works in a plain browser too. Inside the Android
 * app only one player plays: starting here pauses the app's player, and its start pauses this one.
 *
 * A tap in a list (album, search results) plays that list from the tapped track on: when a track ends the next
 * one starts, and while one plays the Hub already picks the file for the next and downloads it to its disk
 * (`prefetchNext`: picking and opening the source is what takes seconds), so the switch streams from there at once.
 * The tracks on screen are named to the Hub as they appear (`watchOnScreen`): it picks their files in the
 * background and remembers them, so most taps start at once.
 *
 * `<audio src>` is set and `play()` is called within the tap itself: the app's WebView (and Safari) allow sound
 * only from a user gesture, and the Hub picking the file may take seconds. The stream request waits for the
 * same pick that `api.listen` reports on.
 *
 * What plays here is reported to the Hub for mixes (`lib/plays.ts`, MIXES.md 3.2): `start` once sound plays, then
 * `finish` (played to its end, or left after ≥ 90 %) or `skip` (left earlier: another track, the player closed),
 * with the screen the list was started from. A Deezer preview is no listen of the track and is not reported. */

export interface ListenTrack {
  ref: string;
  /** the library song, when the track is one: the Hub knows a playlist's song by this id (`idOf`) */
  nd_song_id?: string | null;
  /** a recommendation of the smart shuffle (`lib/smartShuffle.ts`): ✨ in the player and the queue; `label` — «Рекомендация
   * на основе …», `session` — the Hub's session (its events carry the context `smart:<session>`) */
  rec?: { label: string; session: string } | null;
  title: string;
  artist: string;
  cover_url?: string | null;
  /** the small cover for the mini player (the system notification keeps the big one) */
  cover_small_url?: string | null;
  album_ref?: string | null;
  artist_ref?: string | null;
  artists?: { name: string; ref?: string }[];
  album?: string;
  isrc?: string;
  year?: number;
  duration_s?: number | null;
  waveFingerprint?: string | null;
}

/** off; all: the queue starts over after its end; one: the track plays again. */
export type RepeatMode = 'off' | 'all' | 'one';

/** resolving: the Hub is picking/opening the file; loading: buffering after a seek or a stall. */
export type ListenPhase = 'resolving' | 'loading' | 'playing' | 'paused' | 'ended' | 'error';

export interface ListenState {
  track: ListenTrack | null;
  /** the list the track was started from (album, search results); `index` is the track's place in it */
  queue: readonly ListenTrack[];
  index: number;
  /** where the list was started from (`routeContext()`, `wave:<id>`) */
  context: string;
  phase: ListenPhase;
  info: ListenOut | null;
  error: string | null;
  position: number;
  duration: number;
  volume: number;
  /** Catalog tracks downloaded from the player or a track row this session: rows show «качается», then «есть». */
  downloads: ReadonlyMap<string, 'queued' | 'done'>;
  /** The queue after the current track is in random order (not for «Моя волна»: the Hub picks its order). */
  shuffle: boolean;
  /** ... and the Hub puts recommendations between the playlist's songs (the smart shuffle, `lib/smartShuffle.ts`):
   * for the list that plays now; `shuffle` is on too */
  smart: boolean;
  repeat: RepeatMode;
}

/** The id the Hub knows a track of a playlist by: its Navidrome song, else the catalog ref. */
export const idOf = (t: Pick<ListenTrack, 'ref' | 'nd_song_id'>) => t.nd_song_id || t.ref;

const VOLUME_KEY = 'hm-listen-volume';
const savedVolume = (() => {
  try {
    const value = localStorage.getItem(VOLUME_KEY);
    const volume = value === null ? 1 : Number(value);
    return Number.isFinite(volume) && volume >= 0 && volume <= 1 ? volume : 1;
  } catch { return 1; }
})();

const MODES_KEY = 'hm-listen-modes';
const savedModes = ((): { shuffle: boolean; smart: boolean; repeat: RepeatMode } => {
  try {
    const m = JSON.parse(localStorage.getItem(MODES_KEY) ?? 'null') as { shuffle?: unknown; smart?: unknown; repeat?: unknown } | null;
    return { shuffle: m?.shuffle === true, smart: m?.shuffle === true && m?.smart === true,
      repeat: m?.repeat === 'all' || m?.repeat === 'one' ? m.repeat : 'off' };
  } catch {
    return { shuffle: false, smart: false, repeat: 'off' };
  }
})();
/** The shuffle button's choice (off, on, smart) lives on past lists that cannot be smart: an album plays in the plain
 * shuffle, the next playlist in the smart one again. `state.smart` is whether the playing list has the smart one. */
let smartChosen = savedModes.smart;

let state: ListenState = {
  track: null,
  queue: [],
  index: 0,
  context: 'other',
  phase: 'paused',
  info: null,
  error: null,
  position: 0,
  duration: 0,
  volume: savedVolume,
  downloads: new Map(),
  shuffle: savedModes.shuffle,
  smart: false,
  repeat: savedModes.repeat,
};
const subscribers = new Set<() => void>();

function set(patch: Partial<ListenState>) {
  const shown = !!state.track;
  const phase = state.phase;
  state = { ...state, ...patch };
  if (state.track && (patch.queue || patch.index !== undefined || patch.repeat || patch.context)) {
    updateMediaNext();
  }
  if (phase !== state.phase) {
    setMediaPlaybackState(state.phase === 'playing' ? 'playing' : 'paused');
  }
  // Time updates are frequent; queue edits and controls must survive an immediate reload.
  persistListening(Object.keys(patch).some((key) => key !== 'position' && key !== 'duration'));
  if (!!state.track !== shown) webPlayerShown(!!state.track);
  for (const fn of subscribers) fn();
}

export function subscribeListen(fn: () => void) {
  subscribers.add(fn);
  return () => {
    subscribers.delete(fn);
  };
}

/** The page's own player is playing or about to (a reload would cut the sound). */
export const listenBusy = () => !!state.track && (state.phase === 'playing' || state.phase === 'resolving' || state.phase === 'loading');

export const getListenState = (): ListenState => state;

/** A slice of the listening state; `select` must return a primitive or a stored object (not a new one). */
export function useListen<T>(select: (s: ListenState) => T): T {
  return useSyncExternalStore(subscribeListen, () => select(state));
}

let audio: HTMLAudioElement | null = null;

/** The page player's `<audio>` (null until the first track): `lib/waveAudio.ts` reads its loudness. */
export const listenAudio = (): HTMLAudioElement | null => audio;
let pendingSeek = 0;
let resolving: AbortController | null = null;
let prefetching: { key: string; controller: AbortController } | null = null;
let prefetchRequest = Promise.resolve();
const PREFETCH_TRACKS = 12;
const LOCAL_TRACKS = 5; // keep the browser's audio budget unchanged
const HUB_PARALLEL = 3;
const LOCAL_PREFETCH_MAX = 8 * 1024 ** 2;
const IOS_BROWSER = STANDALONE && (/iPhone|iPad|iPod/.test(navigator.userAgent)
  || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1));
let iosPrefetch: { ref: string; quality: 'mobile-aac' | undefined; controller: AbortController } | null = null;
const SAVE_DATA_KEY = 'hm-web-save-data';
const localPrefetched = new Map<string, Blob>();
let playingObjectUrl: string | null = null;
let sourceStartPosition = 0;
let sourceHasPlayed = false;
let skipFailedSource = false;
let sourceError: string | null = null;
let saveData = STANDALONE;
try { saveData = STANDALONE && localStorage.getItem(SAVE_DATA_KEY) !== 'off'; } catch { /* storage is optional */ }

export function savesData() {
  return saveData;
}

export function setSaveData(enabled: boolean) {
  saveData = enabled;
  try { localStorage.setItem(SAVE_DATA_KEY, enabled ? 'on' : 'off'); } catch { /* storage is optional */ }
  stopPrefetch();
  stopIosPrefetch();
  localPrefetched.clear();
  prefetchNext();
}
/** Seconds into a track after which ⏮ restarts it instead of going to the previous one. */
const RESTART_AFTER_S = 3;
/** Left after this share of a track: it counts as played to the end (`finish`), earlier — `skip`. */
const FINISH_SHARE = 0.9;

/** The track being played, as reported to the Hub: `started` once its `start` was sent. */
type OpenPlay = { ref: string; context: string; launch: Launch; started: boolean; playbackId: string; listenedMs: number; anchor: number | null; account: number | null; ndSongId?: string | null };
let played: OpenPlay | null = null;
let OPEN_PLAY_KEY = (() => {
  try {
    let tabId = sessionStorage.getItem('hm-listening-tab');
    if (!tabId) { tabId = newEventId(); sessionStorage.setItem('hm-listening-tab', tabId); }
    return `hm-open-play:${tabId}`;
  } catch { return `hm-open-play:${newEventId()}`; }
})();
const DEVICE_KEY = 'hm-listening-device';
const deviceId = (() => {
  try {
    const existing = localStorage.getItem(DEVICE_KEY);
    if (existing) return existing;
    const id = newEventId();
    localStorage.setItem(DEVICE_KEY, id);
    return id;
  } catch { return newEventId(); }
})();

function accrue(p: OpenPlay) {
  if (p.anchor !== null) {
    const now = performance.now();
    p.listenedMs += Math.max(0, now - p.anchor);
    p.anchor = now;
  }
}

function checkpoint() {
  const p = played;
  if (!p?.started) return;
  accrue(p);
  const snapshot = { ref: p.ref, context: p.context, playback_id: p.playbackId, device_id: deviceId,
    listened_ms: Math.round(p.listenedMs), nd_song_id: p.ndSongId, track_metadata: metadata(), account: p.account, updated_ms: Date.now(),
    launch_id: p.launch.id, launch_origin: p.launch.origin };
  try { localStorage.setItem(OPEN_PLAY_KEY, JSON.stringify(snapshot)); } catch (e) { console.error('Could not persist listening checkpoint', e); }
  playEvent('progress', { ref: p.ref, nd_song_id: p.ndSongId }, snapshot);
}

type SavedPlay = { ref: string; context: string; playback_id: string; device_id: string; listened_ms: number;
  nd_song_id?: string | null; account?: number | null; updated_ms?: number; launch_id?: string | null; launch_origin?: LaunchOrigin | null };

function recover(key: string) {
  try {
    const old = JSON.parse(localStorage.getItem(key) ?? 'null') as SavedPlay | null;
    if (old?.ref && old.playback_id && old.device_id && old.account != null && Number.isFinite(old.listened_ms)) {
      if (playEvent('interrupted', { ref: old.ref, nd_song_id: old.nd_song_id }, old)) localStorage.removeItem(key);
    }
  } catch (e) { console.error('Could not recover listening checkpoint', e); }
}

let releaseTabLock: (() => void) | null = null;
function scanAbandoned() {
  try {
    const keys = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i))
      .filter((key): key is string => !!key && key.startsWith('hm-open-play:') && key !== OPEN_PLAY_KEY);
    for (const key of keys) {
      if (navigator.locks) {
        void navigator.locks.request(key, { ifAvailable: true }, (lock) => { if (lock) recover(key); });
      } else {
        const old = JSON.parse(localStorage.getItem(key) ?? 'null') as SavedPlay | null;
        if (old?.updated_ms && Date.now() - old.updated_ms > 300_000) recover(key);
      }
    }
  } catch (e) { console.error('Could not inspect listening checkpoints', e); }
}

function lockTab() {
  if (!navigator.locks) { recover(OPEN_PLAY_KEY); scanAbandoned(); return; }
  void navigator.locks.request(OPEN_PLAY_KEY, { ifAvailable: true }, async (lock) => {
    if (!lock) {
      OPEN_PLAY_KEY = `hm-open-play:${newEventId()}`;
      try { sessionStorage.setItem('hm-listening-tab', OPEN_PLAY_KEY.slice('hm-open-play:'.length)); } catch {}
      lockTab();
      return;
    }
    recover(OPEN_PLAY_KEY);
    scanAbandoned();
    await new Promise<void>((resolve) => { releaseTabLock = resolve; });
  });
}
lockTab();
setInterval(() => { checkpoint(); scanAbandoned(); }, 15_000);
window.addEventListener('pagehide', () => {
  persistListening(true);
  checkpoint();
  reportEnd(false, false, true);
  releaseTabLock?.();
  releaseTabLock = null;
});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden') persistListening(true);
  if (IOS_BROWSER && audio && !audio.paused && state.phase === 'playing' && state.track) {
    setNowPlaying(state.track);
    setMediaPlaybackState('playing');
    syncMediaPosition(audio);
  }
});
window.addEventListener('pageshow', (event) => {
  if (!event.persisted) return;
  lockTab();
  const t = state.track;
  if (t) {
    played = { ref: t.ref, context: state.context, launch: listLaunch, started: false, playbackId: newEventId(), listenedMs: 0, anchor: null, account: listeningAccount() };
    reportStart();
  }
});

/** The screen the playing list was started from. */
let listContext = 'other';
/** The launch of the playing list: its tracks' events carry it (INSIGHTS.md 6.5). */
let listLaunch: Launch = newLaunch(listContext);

function metadata() {
  const t = state.track;
  return t ? { title: t.title, artist_credit: t.artist, duration_s: t.duration_s, album: t.album,
    isrc: t.isrc, year: t.year, ...(t.artists?.length ? { artists: t.artists } : {}) } : undefined;
}

/** Sends `start` once the track sounds and the Hub has said what plays (not a preview). */
function reportStart() {
  const p = played;
  if (!p || p.started || state.track?.ref !== p.ref || !state.info || state.info.kind === 'preview') return;
  if (state.phase !== 'playing') return;
  p.started = true;
  p.ndSongId = state.info.nd_song_id;
  p.anchor = performance.now();
  playEvent('start', { ref: p.ref, nd_song_id: p.ndSongId }, { context: p.context, playback_id: p.playbackId, device_id: deviceId, listened_ms: 0, track_metadata: metadata(), account: p.account, launch_id: p.launch.id, launch_origin: p.launch.origin });
  checkpoint();
}

/** The current track is left (`ended`: it played to its end): `finish` or `skip` by where the player was. */
function reportEnd(ended = false, failed = false, interrupted = false) {
  const p = played;
  if (p?.started) accrue(p);
  played = null;
  if (!p?.started || state.track?.ref !== p.ref) return;
  const duration = state.duration || state.track.duration_s || 0;
  const position = ended ? duration : state.position;
  const kind = interrupted ? 'interrupted' : failed ? 'error' : ended || (duration > 0 && position >= duration * FINISH_SHARE) ? 'finish' : 'skip';
  const persisted = playEvent(kind, { ref: p.ref, nd_song_id: p.ndSongId }, { position_s: position, duration_s: duration || null, context: p.context, playback_id: p.playbackId, device_id: deviceId, listened_ms: Math.round(p.listenedMs), track_metadata: metadata(), account: p.account, launch_id: p.launch.id, launch_origin: p.launch.origin });
  if (persisted) try { localStorage.removeItem(OPEN_PLAY_KEY); } catch (e) { console.error('Could not close listening checkpoint', e); }
}

function el(): HTMLAudioElement {
  if (audio) return audio;
  const a = new Audio();
  a.preload = 'auto';
  a.volume = state.volume;
  const sync = () =>
    set({ position: pendingSeek || a.currentTime, duration: Number.isFinite(a.duration) && a.duration > 0 ? a.duration : state.duration });
  // Some providers advertise a full song but return a 30-second clip.
  const rejectClip = () => {
    if (!STANDALONE || !state.track || a.readyState < 1 || Math.round(a.duration) !== 30) return false;
    const advance = skipFailedSource && state.phase !== 'paused';
    a.pause();
    stopPrefetch();
    stopIosPrefetch();
    resolving?.abort();
    reportEnd(false, true);
    if (advance && hasNext(state)) start(state.queue, state.index + 1, true);
    else set({ phase: advance && onWave() ? 'ended' : 'error', error: 'Доступно только превью' });
    return true;
  };
  a.addEventListener('loadedmetadata', () => {
    if (rejectClip()) return;
    if (pendingSeek > 0) {
      a.currentTime = Number.isFinite(a.duration) ? Math.min(pendingSeek, Math.max(0, a.duration - 0.1)) : pendingSeek;
      pendingSeek = 0;
    }
    sync();
    syncMediaPosition(a);
  });
  a.addEventListener('timeupdate', sync);
  a.addEventListener('durationchange', () => {
    sync();
    syncMediaPosition(a);
  });
  a.addEventListener('ratechange', () => syncMediaPosition(a));
  a.addEventListener('play', pauseNative);
  a.addEventListener('playing', () => {
    if (a.paused || a.ended || !state.track || rejectClip()) return;
    sourceHasPlayed = true;
    setNowPlaying(state.track);
    set({ phase: 'playing', error: null });
    syncMediaPosition(a);
    refreshInfo();
    reportStart();
    prefetchNext();
    if (played?.started && played.anchor === null) played.anchor = performance.now();
  });
  const suspendClock = () => { if (played?.started) { accrue(played); played.anchor = null; checkpoint(); } };
  a.addEventListener('seeking', suspendClock);
  a.addEventListener('seeked', () => {
    syncMediaPosition(a);
    if (played?.started && !a.paused && a.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA) played.anchor = performance.now();
  });
  a.addEventListener('waiting', () => {
    suspendClock();
    stopPrefetch();
    if (state.phase === 'playing') set({ phase: 'loading' });
  });
  // Pauses from outside (audio focus, lock screen); switching tracks also fires one, during 'resolving'.
  a.addEventListener('pause', () => {
    if (!a.paused || a.ended) return;
    suspendClock();
    stopPrefetch();
    if (state.phase === 'playing' || state.phase === 'loading') set({ phase: 'paused' });
    if (state.phase === 'paused') syncMediaPosition(a);
  });
  // the same element plays on: it was unlocked by the first tap, so the next track may start without one
  a.addEventListener('ended', () => {
    if (!a.ended || !state.track) return;
    stopPrefetch();
    reportEnd(true);
    if (state.repeat === 'one' && !onWave()) start(state.queue, state.index, true);
    else if (hasNext(state)) start(state.queue, state.index + 1, true);
    else if (state.repeat === 'all' && !onWave()) start(state.queue, 0, true);
    else set({ phase: 'ended' });
  });
  a.addEventListener('error', () => {
    if (!a.error || !a.getAttribute('src')) return;
    stopPrefetch();
    if (playingObjectUrl && a.src === playingObjectUrl && state.track) {
      const objectUrl = playingObjectUrl;
      playingObjectUrl = null;
      const autoplay = state.phase !== 'paused';
      suspendClock();
      // A file that failed to start can still have moved the media clock.
      // Retry from the requested position until this source has begun playing.
      pendingSeek = sourceHasPlayed ? a.currentTime : sourceStartPosition;
      if (autoplay) set({ phase: 'resolving' });
      a.src = listenStreamUrl(state.track.ref, saveData ? 'mobile-aac' : undefined);
      URL.revokeObjectURL(objectUrl);
      if (autoplay) play(a);
      else a.load();
      return;
    }
    reportEnd(false, true);
    if (skipFailedSource && hasNext(state) && state.phase !== 'paused') return start(state.queue, state.index + 1, true);
    set({ phase: skipFailedSource && onWave() && state.phase !== 'paused' ? 'ended' : 'error',
      error: sourceError ?? 'Не удалось воспроизвести' });
  });
  // the app's player started: one player on screen, so this one closes (the app shows its own again)
  window.addEventListener(NATIVE_PLAYING_EVENT, stopListening);
  audio = a;
  return a;
}

function play(a: HTMLAudioElement) {
  usePlaybackAudioSession();
  const source = resolving;
  // NotAllowedError (no user gesture): wait for the play button; AbortError: a newer track or a pause won.
  a.play().catch((e: unknown) => {
    if ((e as Error)?.name === 'NotAllowedError' && resolving === source) set({ phase: 'paused' });
  });
}

/** `auto`: reached by the previous track ending; a track that can't be played is then skipped. */
function start(queue: readonly ListenTrack[], index: number, auto = false, position = 0, autoplay = true, selected = false) {
  const track = queue[index];
  const a = el();
  reportEnd();
  // a recommendation of the smart shuffle reports under its session, the playlist's own songs under their list
  played = { ref: track.ref, context: track.rec ? `smart:${track.rec.session}` : listContext, launch: listLaunch, started: false, playbackId: newEventId(), listenedMs: 0, anchor: null, account: listeningAccount() };
  resolving?.abort();
  const ctl = new AbortController();
  resolving = ctl;
  pendingSeek = position;
  sourceStartPosition = position;
  sourceHasPlayed = false;
  skipFailedSource = auto || listContext.startsWith('wave:');
  sourceError = null;
  set({ track, queue, index, context: listContext, phase: autoplay ? 'resolving' : 'paused', info: null, error: null, position, duration: track.duration_s ?? 0 });
  stopPrefetch();
  const quality = saveData ? 'mobile-aac' : undefined;
  const cached = localPrefetched.get(track.ref);
  localPrefetched.delete(track.ref);
  const previousUrl = playingObjectUrl;
  playingObjectUrl = cached ? URL.createObjectURL(cached) : null;
  a.preload = saveData ? 'metadata' : 'auto';
  const fastest = selected && track.ref.startsWith('dz:') && !track.rec && !/^(wave|mix|smart):/.test(listContext);
  a.src = playingObjectUrl ?? listenStreamUrl(track.ref, quality, fastest);
  if (previousUrl) URL.revokeObjectURL(previousUrl);
  if (autoplay) play(a);
  else a.load();
  setNowPlaying(track);
  syncMediaPosition();
  setMediaAction('play', resume);
  setMediaAction('pause', pause);
  setMediaAction('seekto', (details) => {
    if (details.seekTime !== undefined) seek(details.seekTime);
  });
  setMediaAction('previoustrack', prev);
  prefetchNext();
  api.listen(track.ref, ctl.signal, false, quality, fastest).then(
    (info) => {
      if (resolving !== ctl) return;
      set({ info, duration: info.kind === 'preview' ? (info.duration_s ?? 30) : state.duration });
      reportStart();
      prefetchNext();
    },
    (e: unknown) => {
      if (isAbort(e) || resolving !== ctl) return;
      sourceError = errorMessage(e);
      if (state.phase === 'error') set({ error: sourceError });
    },
  );
}

/** The Hub opens the picked file only when the stream asks for it, and moves on to the next file if it doesn't
 * open: once sound plays, the source shown is asked for again (the Hub has it in memory). */
let refreshed: string | null = null;
function refreshInfo() {
  const ref = state.track?.ref;
  if (!ref || refreshed === ref || state.info?.kind !== 'full') return;
  refreshed = ref;
  api.listen(ref).then(
    (info) => state.track?.ref === ref && set({ info }),
    () => {},
  );
}

/** Warm upcoming files in parallel while playback can continue. */
function prefetchNext() {
  prefetchIosNext();
  if ((state.phase !== 'playing' && !(IOS_BROWSER && listenBusy())) || (state.repeat === 'one' && !onWave())) {
    stopPrefetch();
    return;
  }
  const quality = saveData ? 'mobile-aac' : undefined;
  const upcoming = state.queue.slice(state.index + 1, state.index + 1 + PREFETCH_TRACKS);
  if (state.repeat === 'all' && !onWave() && upcoming.length < PREFETCH_TRACKS) {
    upcoming.push(...state.queue.slice(0, Math.min(state.index, PREFETCH_TRACKS - upcoming.length)));
  }
  const refs = [...new Set(upcoming.map((track) => track.ref))]
    .filter((ref) => ref !== state.track?.ref && (STANDALONE || !ref.startsWith('nd:')));
  const libraryRefs = new Set(upcoming.filter((track) => STANDALONE
    && (track.ref.startsWith('nd:') || (quality && track.nd_song_id))).map((track) => track.ref));
  const local = refs.filter((ref) => libraryRefs.has(ref)).slice(0, LOCAL_TRACKS);
  const remote = refs.filter((ref) => !libraryRefs.has(ref));
  const key = JSON.stringify([quality, local, remote]);
  if (prefetching?.key === key) return;
  stopPrefetch();
  for (const ref of localPrefetched.keys()) {
    if (!local.includes(ref) && ref !== iosPrefetch?.ref) localPrefetched.delete(ref);
  }
  if (!refs.length) return;
  const plan = { key, controller: new AbortController() };
  const { signal } = plan.controller;
  prefetching = plan;
  const warm = async (queue: string[], library: boolean) => {
    // Each worker claims the next distinct ref before yielding to the network.
    for (let ref = queue.shift(); ref !== undefined; ref = queue.shift()) {
      if (signal.aborted) return;
      try {
        if (library) {
          if (!IOS_BROWSER && !localPrefetched.has(ref)) await prefetchLocal(ref, quality, signal);
        } else await api.listen(ref, signal, true, quality);
      } catch {
        // A background failure is retried by the player if it reaches this track.
      }
    }
  };
  // A slow catalog source must not block downloading the next library track.
  prefetchRequest = prefetchRequest.then(async () => {
    if (signal.aborted) return;
    await Promise.all([
      warm(local, true),
      ...Array.from({ length: Math.min(HUB_PARALLEL, remote.length) }, () => warm(remote, false)),
    ]);
  });
}

/** iOS can switch the same media element to a complete file without opening a new network stream at track end. */
function prefetchIosNext() {
  if (!IOS_BROWSER) return;
  const ref = (state.repeat === 'one' && !onWave() ? undefined : state.queue[state.index + 1]?.ref)
    ?? (state.repeat === 'all' && !onWave() ? state.queue[0]?.ref : undefined);
  const quality: 'mobile-aac' | undefined = saveData ? 'mobile-aac' : undefined;
  if (iosPrefetch && ref === iosPrefetch.ref && quality === iosPrefetch.quality) return;
  stopIosPrefetch();
  if (!ref || !listenBusy() || localPrefetched.has(ref)) return;
  const controller = new AbortController();
  const request = { ref, quality, controller };
  iosPrefetch = request;
  void prefetchLocal(ref, quality, controller.signal).catch(() => {
    if (iosPrefetch === request) iosPrefetch = null;
  });
}

function stopIosPrefetch() {
  iosPrefetch?.controller.abort();
  iosPrefetch = null;
}

function stopPrefetch() {
  prefetching?.controller.abort();
  prefetching = null;
}

/** Keep only complete, size-bounded library files so the next track can play them directly. */
async function prefetchLocal(ref: string, quality: 'mobile-aac' | undefined, signal: AbortSignal) {
  const limit = LOCAL_PREFETCH_MAX;
  const response = await fetch(listenStreamUrl(ref, quality), {
    credentials: 'same-origin', signal,
    headers: { Range: `bytes=0-${limit - 1}`, 'X-HomeMusic-Prefetch': '1' },
  });
  const range = /^bytes 0-(\d+)\/(\d+)$/.exec(response.headers.get('Content-Range') ?? '');
  const size = Number(response.headers.get('Content-Length'));
  const complete = response.status === 200
    || (response.status === 206 && range && Number(range[1]) + 1 === size && Number(range[2]) === size);
  const type = response.headers.get('Content-Type')?.toLowerCase();
  if (!complete || !Number.isSafeInteger(size) || size <= 0 || size > limit || !type?.startsWith('audio/')
    || response.headers.get('X-HomeMusic-Variant') === 'original-pending') {
    await response.body?.cancel();
    return;
  }
  const file = await response.blob();
  if (!signal.aborted && file.size === size) localPrefetched.set(ref, file);
}

// --- tracks on screen -------------------------------------------------------------------------------------

/** Rows of catalog tracks currently on (or just below) the screen. */
const onScreen = new Map<Element, string>();
let screenObserver: IntersectionObserver | null = null;
let sendTimer: ReturnType<typeof setTimeout> | undefined;
let lastSent = '';
let firstRef: string | null = null;
const SEND_DELAY_MS = 180;

function observer(): IntersectionObserver | null {
  if (screenObserver || typeof IntersectionObserver === 'undefined') return screenObserver;
  screenObserver = new IntersectionObserver(
    (entries) => {
      for (const e of entries) {
        const ref = (e.target as HTMLElement).dataset.listenRef;
        if (e.isIntersecting && ref) onScreen.set(e.target, ref);
        else onScreen.delete(e.target);
      }
      scheduleSend();
    },
    { rootMargin: '0px 0px 100% 0px' }, // a little ahead of scrolling down
  );
  return screenObserver;
}

function scheduleSend(now = false) {
  clearTimeout(sendTimer);
  sendTimer = setTimeout(sendOnScreen, now ? 0 : SEND_DELAY_MS);
}

/** Tells the Hub which tracks are on screen, top first (a touched one first of all); it drops the rest. */
function sendOnScreen() {
  const rows = [...onScreen].map(([el, ref]) => ({ ref, top: el.getBoundingClientRect().top }));
  rows.sort((a, b) => a.top - b.top);
  const refs = [...new Set([...(firstRef && rows.some((r) => r.ref === firstRef) ? [firstRef] : []), ...rows.map((r) => r.ref)])];
  const key = refs.join('|');
  if (key === lastSent) return;
  lastSent = key;
  api.listenPrefetch(refs).catch(() => {
    lastSent = ''; // try again with the next change
  });
}

/** Watches a catalog track's row: while it is on screen, the Hub picks its file in the background. Returns the
 * cleanup for an effect. */
export function watchOnScreen(el: HTMLElement, ref: string): () => void {
  const o = observer();
  if (!o) return () => {};
  el.dataset.listenRef = ref;
  o.observe(el);
  return () => {
    o.unobserve(el);
    if (onScreen.delete(el)) scheduleSend();
  };
}

/** A finger is down on this track: it goes first in the Hub's background picks (the tap itself comes ~0.1–0.3 s
 * later). Not a pick of its own: a touch that turns into a scroll costs nothing extra. */
export function touchTrack(ref: string) {
  if (firstRef === ref) return;
  firstRef = ref;
  scheduleSend(true);
}

/** Tap on a catalog track: starts it (with `queue`, the list it belongs to, playing on after it), or
 * pauses/resumes it if it is the current one. `origin` — where the list was launched (by default by `context`). */
export function listen(track: ListenTrack, queue?: readonly ListenTrack[], context?: string, origin?: LaunchOrigin,
                       opts?: { shuffle?: boolean }) {
  if (state.track?.ref === track.ref && state.phase !== 'error') return toggle();
  if (opts?.shuffle !== undefined) setModes({ shuffle: opts.shuffle });
  startList(track, queue, context, origin, true, true);
}

function startList(track: ListenTrack, queue?: readonly ListenTrack[], context?: string, origin?: LaunchOrigin, allowSmart = true, selected = false) {
  listContext = context ?? routeContext();
  listLaunch = newLaunch(listContext, origin);
  const list = queue?.some((t) => t.ref === track.ref) ? queue : [track];
  const at = list.findIndex((t) => t.ref === track.ref);
  smartHooks?.listStarted(listContext); // the previous list's smart session is over; this list may have its own
  // shuffle stays on for the next list: the tapped track first, the rest in random order
  if (state.shuffle && !listContext.startsWith('wave:') && list.length > 1) {
    unshuffled = list;
    set({ smart: false });
    start([list[at], ...shuffled(list.filter((_, i) => i !== at))], 0, false, 0, true, selected);
    // the smart shuffle chosen and this list is a playlist / «Понравившиеся»: the Hub orders it and puts recommendations
    // in, a moment after the tapped track has started (the plain shuffle plays until then)
    if (allowSmart && smartChosen && smartHooks?.canStart()) {
      set({ smart: true });
      smartHooks.begin(list, list[at]);
    }
  } else {
    unshuffled = null;
    set({ smart: false });
    start(list, at, false, 0, true, selected);
  }
}

/** «Слушать» of a whole list: from its first track (with shuffle on, a random one). `shuffle` sets the mode. */
export function listenAll(list: readonly ListenTrack[], opts: { shuffle?: boolean; context?: string; origin?: LaunchOrigin; allowSmart?: boolean } = {}) {
  if (!list.length) return;
  if (opts.shuffle !== undefined) setModes({ shuffle: opts.shuffle });
  // starts over even when the first track is the one playing (listen() would pause it)
  startList(state.shuffle ? list[Math.floor(Math.random() * list.length)] : list[0], list, opts.context, opts.origin, opts.allowSmart);
}

// --- the queue: shuffle, repeat, «Играть следующим», «В очередь» -----------------------------------------

/** The queue in its own order while shuffle is on (tracks added since go after it when shuffle is turned off). */
let unshuffled: readonly ListenTrack[] | null = null;

const SESSION_KEY = 'hm-listen-session:';
const PLAYING_SESSION_KEY = 'hm-listen-playing:';
let sessionAccount: number | null = null;
let lastSaved = 0;

interface SavedSession {
  version: 1;
  queue: ListenTrack[];
  index: number;
  context: string;
  /** the list's launch: a reload goes on with the same one */
  launch?: Launch;
  position: number;
  shuffle: boolean;
  repeat: RepeatMode;
  /** Indices retain object identity, including duplicate tracks, after JSON serialization. */
  originalOrder: number[] | null;
  smart?: boolean;
}

function persistListening(force = false) {
  if (sessionAccount === null || (!force && Date.now() - lastSaved < 1000)) return;
  const playingKey = PLAYING_SESSION_KEY + sessionAccount;
  const playing = sourceHasPlayed && audio && !audio.paused && !audio.ended
    && (state.phase === 'playing' || state.phase === 'loading');
  if (!playing) {
    try { sessionStorage.removeItem(playingKey); } catch { /* storage is optional */ }
  }
  try {
    const key = SESSION_KEY + sessionAccount;
    if (!state.track) localStorage.removeItem(key);
    else {
      const saved: SavedSession = {
        version: 1, queue: [...state.queue], index: state.index, context: state.context, launch: listLaunch,
        position: state.position, shuffle: state.shuffle, smart: state.smart, repeat: state.repeat,
        originalOrder: unshuffled?.map((t) => state.queue.indexOf(t)).filter((i) => i >= 0) ?? null,
      };
      const snapshot = JSON.stringify(saved);
      // Only a tab with active playback can resume automatically after reloading.
      if (playing) {
        try { sessionStorage.setItem(playingKey, snapshot); } catch { /* storage is optional */ }
      }
      localStorage.setItem(key, snapshot);
    }
    lastSaved = Date.now();
  } catch { /* Playback remains available when storage is full or disabled. */ }
}

/** Restore only after /me confirms the account. Native Android playback owns its own session. */
export function restoreListening(account: number | null) {
  if (sessionAccount === account) return;
  if (sessionAccount !== null) stopListening();
  sessionAccount = account;
  if (account === null || canPlayAll()) return;
  let playing: SavedSession | null = null;
  try { playing = JSON.parse(sessionStorage.getItem(PLAYING_SESSION_KEY + account) ?? 'null'); } catch { /* use the saved queue */ }
  try {
    const saved = playing ?? JSON.parse(localStorage.getItem(SESSION_KEY + account) ?? 'null') as SavedSession | null;
    const validTrack = (t: ListenTrack) => t && typeof t.ref === 'string' && !!t.ref && typeof t.title === 'string' && typeof t.artist === 'string';
    if (!saved || saved.version !== 1 || !Array.isArray(saved.queue) || !saved.queue.length || !saved.queue.every(validTrack)
      || !Number.isInteger(saved.index) || saved.index < 0 || saved.index >= saved.queue.length
      || typeof saved.context !== 'string' || !Number.isFinite(saved.position) || saved.position < 0) return;
    unshuffled = Array.isArray(saved.originalOrder) && saved.originalOrder.every((i) => Number.isInteger(i) && i >= 0 && i < saved.queue.length)
      ? saved.originalOrder.map((i) => saved.queue[i]) : null;
    listContext = saved.context;
    listLaunch = saved.launch && typeof saved.launch.id === 'string' && saved.launch.id
      ? { id: saved.launch.id, origin: typeof saved.launch.origin === 'string' ? saved.launch.origin : null }
      : newLaunch(saved.context);
    set({ shuffle: saved.shuffle === true, smart: saved.smart === true, repeat: saved.repeat === 'all' || saved.repeat === 'one' ? saved.repeat : 'off' });
    start(saved.queue, saved.index, false, saved.position, playing !== null);
    smartHooks?.restored();
  } catch { /* Ignore an incomplete or obsolete snapshot. */ }
}

const onWave = () => state.context.startsWith('wave:');

export function shuffled<T>(list: readonly T[]): T[] {
  const out = [...list];
  for (let i = out.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [out[i], out[j]] = [out[j], out[i]];
  }
  return out;
}

function setModes(patch: Partial<Pick<ListenState, 'shuffle' | 'repeat'>>) {
  set(patch);
  if (!state.shuffle) smartChosen = false;
  try {
    localStorage.setItem(MODES_KEY, JSON.stringify({ shuffle: state.shuffle, smart: smartChosen, repeat: state.repeat }));
  } catch {
    /* the modes are just not remembered */
  }
}

/** On: the tracks after the current one go in random order; off: back to the list's own order (a smart shuffle ends:
 * its recommendations leave the queue). */
export function setShuffle(on: boolean) {
  const wasSmart = state.smart;
  if (!on) smartChosen = false;
  setModes({ shuffle: on });
  if (wasSmart && !on) {
    smartHooks?.end();
    set({ smart: false });
  }
  if (!state.track || onWave()) return;
  const current = state.queue[state.index];
  if (on) {
    if (wasSmart) return;
    unshuffled = state.queue;
    set({ queue: [current, ...shuffled(state.queue.filter((_, i) => i !== state.index))], index: 0 });
  } else {
    const base = unshuffled ?? state.queue;
    const own = state.queue.filter((t) => !t.rec);
    let queue: readonly ListenTrack[];
    if (current.rec) {
      // a recommendation plays now: what is left of the list goes on after it, in the list's own order
      const left = new Set(state.queue.slice(state.index + 1).filter((t) => !t.rec));
      queue = [current, ...base.filter((t) => left.has(t)), ...[...left].filter((t) => !base.includes(t))];
    } else {
      queue = [...base.filter((t) => own.includes(t)), ...own.filter((t) => !base.includes(t))];
    }
    unshuffled = null;
    set({ queue, index: Math.max(0, queue.indexOf(current)) });
  }
  prefetchNext();
}

/** The shuffle button: off → shuffle → smart shuffle (only where the playing list can have one: a playlist or
 * «Понравившиеся», and the setting on) → off. */
export function cycleShuffle() {
  if (onWave()) return;
  if (!state.shuffle) return setShuffle(true);
  if (state.smart) return setShuffle(false);
  if (state.track && smartHooks?.canStart()) {
    smartChosen = true;
    setModes({});
    set({ smart: true });
    smartHooks.begin((unshuffled ?? state.queue).filter((t) => !t.rec), state.queue[state.index]);
    return;
  }
  setShuffle(false);
}

/** The smart shuffle's own calls (`lib/smartShuffle.ts` registers them). */
export interface SmartHooks {
  /** a new list was started: its screen's smart context (a playlist, «Понравившиеся») is noted, an old session ends */
  listStarted(context: string): void;
  /** the playing list can have a smart shuffle (and the setting is on) */
  canStart(): boolean;
  /** asks the Hub for the order and the recommendations of `list` (its own order) with `current` playing */
  begin(list: readonly ListenTrack[], current: ListenTrack): void;
  /** the smart shuffle is over: the session is dropped (the caller deals with the queue) */
  end(): void;
  /** the page restored its queue: a session of its recommendations goes on */
  restored(): void;
}
let smartHooks: SmartHooks | null = null;
export function registerSmart(hooks: SmartHooks) {
  smartHooks = hooks;
}

/** The smart shuffle chosen (the last choice of the button); `smart` of the state is whether the playing list has it. */
export function useSmartChosen(): boolean {
  return useSyncExternalStore(subscribeListen, () => smartChosen);
}

/** The Hub did not answer or the session is over: the plain shuffle goes on. */
export function endSmart() {
  if (state.smart) set({ smart: false });
}

/** Recommendations into the queue, each right after the own song it names (not behind the player). */
export function insertAfterOwn(items: ReadonlyArray<{ after: string; track: ListenTrack }>) {
  if (!state.track || !items.length) return;
  const queue = [...state.queue];
  let added = 0;
  for (const { after, track } of items) {
    if (queue.some((t) => t.ref === track.ref)) continue;
    const i = queue.findIndex((t) => !t.rec && idOf(t) === after);
    if (i < 0 || i < state.index) continue;
    queue.splice(i + 1, 0, track);
    added++;
  }
  if (!added) return;
  set({ queue });
  if (state.phase === 'ended' && hasNext(state)) start(state.queue, state.index + 1, true);
  else if (state.phase !== 'error') prefetchNext();
}

/** «+»: the recommendation became the list's own song (no ✨ any more). */
export function markOwn(ref: string) {
  if (!state.queue.some((t) => t.ref === ref && t.rec)) return;
  const queue = state.queue.map((t) => (t.ref === ref && t.rec ? { ...t, rec: null } : t));
  set({ queue, track: queue[state.index] ?? state.track });
}

/** off → all → one → off. */
export function cycleRepeat() {
  if (onWave()) return;
  setModes({ repeat: state.repeat === 'off' ? 'all' : state.repeat === 'all' ? 'one' : 'off' });
  prefetchNext();
}

/** «Играть следующим»: right after the current track (when nothing plays, they start now). */
export function playNext(tracks: readonly ListenTrack[]) {
  if (!tracks.length) return;
  if (!state.track) return listen(tracks[0], tracks);
  const added = tracks.map((t) => ({ ...t })); // own objects: the same track may be in the queue twice
  set({ queue: [...state.queue.slice(0, state.index + 1), ...added, ...state.queue.slice(state.index + 1)] });
  prefetchNext();
}

/** «Добавить в очередь»: after the last track (when nothing plays, they start now). */
export function addToQueue(tracks: readonly ListenTrack[]) {
  if (!tracks.length) return;
  if (!state.track) return listen(tracks[0], tracks);
  const ended = state.phase === 'ended';
  set({ queue: [...state.queue, ...tracks.map((t) => ({ ...t }))] });
  if (ended) start(state.queue, state.index + 1, true);
  else prefetchNext();
}

/** Takes a track that is not the current one out of the queue. */
export function removeFromQueue(index: number) {
  if (index === state.index || index < 0 || index >= state.queue.length) return;
  set({ queue: state.queue.filter((_, i) => i !== index), index: index < state.index ? state.index - 1 : state.index });
  prefetchNext();
}

/** Moves a track of the queue to another place (the current one too). */
export function moveInQueue(from: number, to: number) {
  const q = [...state.queue];
  if (from === to || from < 0 || to < 0 || from >= q.length || to >= q.length) return;
  const current = q[state.index];
  const [t] = q.splice(from, 1);
  q.splice(to, 0, t);
  set({ queue: q, index: q.indexOf(current) });
  prefetchNext();
}

/** A tap on a track of the queue: it plays now, the queue stays as it is. */
export function playQueueAt(index: number) {
  if (index === state.index) return toggle();
  if (index >= 0 && index < state.queue.length) start(state.queue, index, false, 0, true, true);
}

/** More tracks of a list were loaded (search results): if it is the list playing, it plays on through them too. */
export function extendQueue(list: readonly ListenTrack[]) {
  const q = state.queue;
  // the playing queue is the list as it was: the same refs in the same order
  if (!state.track || list.length <= q.length || q.some((t, i) => t.ref !== list[i].ref)) return;
  set({ queue: [...q, ...list.slice(q.length)] });
  if (state.phase !== 'error' && state.phase !== 'ended') prefetchNext();
}

/** The tracks after the current one are replaced (the Hub picked «Моя волна» anew, `lib/wave.ts`). A queue that ran
 * out meanwhile plays on. */
export function replaceUpcoming(list: readonly ListenTrack[]) {
  if (!state.track) return;
  const ended = state.phase === 'ended';
  set({ queue: [...state.queue.slice(0, state.index + 1), ...list] });
  if (ended && hasNext(state)) start(state.queue, state.index + 1, true);
  else if (state.phase !== 'error') prefetchNext();
}

export const hasNext = (s: ListenState) => s.index + 1 < s.queue.length;
export const hasPrev = (s: ListenState) => s.index > 0;

/** Plays the next track of the queue; false at its end. */
export function next(): boolean {
  if (hasNext(state)) start(state.queue, state.index + 1);
  else if (state.repeat === 'all' && state.track && !onWave()) start(state.queue, 0);
  else return false;
  return true;
}

/** ⏮: back to the start of the track, or (near its start) the previous track. */
export function prev() {
  if (hasPrev(state) && (state.position < RESTART_AFTER_S || state.phase === 'error')) start(state.queue, state.index - 1);
  else if (state.track) {
    seek(0);
    if (state.phase === 'ended' || state.phase === 'paused') resume();
  }
}

export function toggle() {
  if (state.phase === 'playing' || state.phase === 'loading' || state.phase === 'resolving') pause();
  else resume();
}

function resume() {
  const a = audio;
  const track = state.track;
  if (!a || !track) return;
  if (state.phase === 'error') return start(state.queue, state.index);
  if (state.phase === 'ended') return start(state.queue, state.index);
  set({ phase: state.info || state.position ? 'loading' : 'resolving' });
  play(a);
}

export function pause() {
  if (!audio || !state.track || state.phase === 'error' || state.phase === 'ended') return;
  audio.pause();
  set({ phase: 'paused' });
}

export function setVolume(volume: number) {
  if (!Number.isFinite(volume)) return;
  const value = Math.max(0, Math.min(1, volume));
  if (audio) audio.volume = value;
  set({ volume: value });
  try { localStorage.setItem(VOLUME_KEY, String(value)); } catch { /* storage is optional */ }
}

export function seek(seconds: number) {
  if (!audio || !Number.isFinite(seconds)) return;
  if (!sourceHasPlayed) sourceStartPosition = Math.max(0, seconds);
  if (audio.readyState === HTMLMediaElement.HAVE_NOTHING) pendingSeek = Math.max(0, seconds);
  else { pendingSeek = 0; audio.currentTime = seconds; }
  set({ position: seconds });
  persistListening(true);
}

/** Stops and hides the player. */
export function stopListening() {
  reportEnd();
  resolving?.abort();
  resolving = null;
  stopPrefetch();
  stopIosPrefetch();
  localPrefetched.clear();
  pendingSeek = 0;
  if (audio) {
    audio.pause();
    audio.removeAttribute('src');
    audio.load();
  }
  if (playingObjectUrl) URL.revokeObjectURL(playingObjectUrl);
  playingObjectUrl = null;
  unshuffled = null;
  smartHooks?.end();
  set({ track: null, queue: [], index: 0, info: null, error: null, phase: 'paused', position: 0, duration: 0, smart: false });
  setNowPlaying(null);
  setMediaPlaybackState('none');
  syncMediaPosition();
  for (const action of ['play', 'pause', 'seekto', 'nexttrack', 'previoustrack'] as const) {
    setMediaAction(action, null);
  }
}

/** Queues one catalog track (the Hub downloads the file that was listened to, if any). */
export async function downloadRef(ref: string): Promise<boolean> {
  const r = await startDownload({ track_refs: [ref] });
  if (r) markQueued(ref);
  return !!r;
}

/** A download of this catalog track was queued elsewhere: rows show «качается». */
export function markQueued(ref: string) {
  set({ downloads: new Map(state.downloads).set(ref, 'queued') });
}

/** The app's player queued a download of a catalog track: «Скачать в библиотеку» — rows show «качается»; its ♥
 * (`star`) — only the ♥ shows it (`lib/stars.ts`). */
export const HUB_DOWNLOAD_EVENT = 'hm:hub-download';

window.addEventListener(HUB_DOWNLOAD_EVENT, (e) => {
  const d = (e as CustomEvent<{ ref?: string; star?: boolean }>).detail;
  if (d?.ref && !d.star) markQueued(d.ref);
});

hubEvents.on('library', (event) => {
  const refs = event.replaced_refs;
  if (!refs?.length) return;
  stopPrefetch();
  if (iosPrefetch && refs.includes(iosPrefetch.ref)) stopIosPrefetch();
  for (const ref of refs) localPrefetched.delete(ref);
  const currentSong = state.info?.nd_song_id ?? state.track?.nd_song_id;
  if (state.track && (refs.includes(state.track.ref) || (currentSong && refs.includes(`nd:${currentSong}`)))) {
    const autoplay = audio?.paused === false;
    reportEnd(false, false, true);
    start(state.queue, state.index, false, state.position, autoplay);
  } else {
    prefetchNext();
  }
});

hubEvents.on('download', (d) => {
  const oldRef = d.replacement_ref;
  const songId = d.nd_song_id;
  if (d.status === 'done' && oldRef && songId && state.queue.some((track) => track.ref === oldRef)) {
    const replacements = new Map<ListenTrack, ListenTrack>();
    const replaceTrack = (track: ListenTrack) => {
      if (track.ref !== oldRef) return track;
      const updated = replacements.get(track) ?? { ...track, ref: `nd:${songId}`, nd_song_id: songId };
      replacements.set(track, updated);
      return updated;
    };
    const queue = state.queue.map(replaceTrack);
    if (unshuffled) unshuffled = unshuffled.map(replaceTrack);
    if (state.track?.ref === oldRef) {
      const autoplay = audio?.paused === false;
      reportEnd(false, false, true);
      start(queue, state.index, false, state.position, autoplay);
    } else {
      set({ queue });
      prefetchNext();
    }
  }
  const ref = d.track_ref;
  // a download queued only for ♥ is never «качается», but once imported the track is in the library
  if (ref && d.star && d.status === 'done' && state.downloads.get(ref) !== 'done') {
    set({ downloads: new Map(state.downloads).set(ref, 'done') });
    return;
  }
  if (!ref || state.downloads.get(ref) !== 'queued') return;
  const next = new Map(state.downloads);
  if (d.status === 'done') next.set(ref, 'done');
  else if (d.status === 'failed' || d.status === 'cancelled' || d.status === 'needs_review') next.delete(ref);
  else return;
  set({ downloads: next });
});

function updateMediaNext() {
  setMediaAction('nexttrack', hasNext(state) || (state.repeat === 'all' && !onWave()) ? () => void next() : null);
}
