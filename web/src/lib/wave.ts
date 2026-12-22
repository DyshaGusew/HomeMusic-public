import { useSyncExternalStore } from 'react';
import { ApiError, api, errorMessage } from '../api/client';
import type { PlayEventIn, WaveOrigin, WaveOut, WaveSeedIn, WaveTrackOut } from '../api/types';
import { EMBEDDED } from './embedded';
import { getListenState, listenAll, replaceUpcoming, subscribeListen, type ListenTrack } from './listen';
import { canPlayAll, canPlayWave, playWave } from './player';
import { onPlayEvent } from './plays';
import { toastError } from './ui';

/** «Моя волна» (MIXES.md 7): an endless stream the Hub picks for the user, up to 5 at startup, 10 on browser refills
 * (`POST /api/wave/start`, then `POST /api/wave/{id}/next`).
 *
 * In a browser (and app versions whose player doesn't play catalog tracks) the page's own mini player plays it
 * (`lib/listen.ts`, context `wave:<id>`): each time a wave track starts, and after a ♥ of one, the events since the
 * last call go to the Hub with the refs still ahead, and the answer replaces them (`replaceUpcoming`) — so the
 * stream is picked again after every action. The same events go to /api/plays/events as always (the Hub stores an
 * event_id once).
 *
 * Inside the app (1.2.0+) one player plays, the native one: the wave is handed to it whole through the bridge
 * `playWave(waveJson)` (app 1.6.0+, `lib/player.ts`): the answer of /start; the app plays it and asks `next`
 * itself (`HubWave.kt`), with the same events. An app with `playQueue` but without `playWave` gets no wave
 * buttons (5 tracks without a continuation would be worse). Another list started in the page player ends the wave. */

/** The wave can play here: the page's own player, or the app's player that knows waves. */
export function canWave(): boolean {
  return !canPlayAll() || canPlayWave();
}

const RETRY_MS = 4000;

interface Session {
  id: string;
  title: string;
  context: string;
  refs: Set<string>;
  songs: Set<string>;
  visited: Set<string>;
  unreported: Set<string>;
  /** events of the wave's tracks not yet handed to the Hub */
  pending: PlayEventIn[];
  inFlight: PlayEventIn[];
  busy: boolean;
  again: boolean;
  retry?: ReturnType<typeof setTimeout>;
  emptyReplies?: number;
}

let session: Session | null = null;
let sessionAccount: number | null = null;
const SESSION_KEY = 'hm-wave-session:';
let starting: string | null = null; // the seed being started ('' — the user's own wave)
const subscribers = new Set<() => void>();
let snapshot: { title: string | null; starting: string | null } = { title: null, starting: null };

function emit() {
  persistWave();
  snapshot = { title: session?.title ?? null, starting };
  for (const fn of subscribers) fn();
}

function persistWave() {
  if (sessionAccount === null) return;
  try {
    const key = SESSION_KEY + sessionAccount;
    if (!session) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify({ id: session.id, title: session.title,
      refs: [...session.refs], songs: [...session.songs], pending: [...session.inFlight, ...session.pending],
      visited: [...session.visited], unreported: [...session.unreported] }));
  } catch { /* The current wave can still play without storage. */ }
}

/** Continue the same server session, including events that were still awaiting acknowledgement. */
export function restoreWave(account: number | null) {
  if (sessionAccount === account) return;
  session = null;
  sessionAccount = account;
  const st = getListenState();
  if (account !== null && !canPlayAll() && st.track && st.context.startsWith('wave:')) {
    const id = st.context.slice('wave:'.length);
    let saved: { id?: string; title?: string; refs?: string[]; songs?: string[]; pending?: PlayEventIn[];
      visited?: string[]; unreported?: string[] } | null = null;
    try { saved = JSON.parse(localStorage.getItem(SESSION_KEY + account) ?? 'null'); } catch { /* rebuild from the queue */ }
    if (saved?.id !== id) saved = null;
    session = { id, title: typeof saved?.title === 'string' ? saved.title : 'Моя волна', context: st.context,
      refs: new Set([...(Array.isArray(saved?.refs) ? saved.refs.filter((r) => typeof r === 'string') : []), ...st.queue.map((t) => t.ref)]),
      songs: new Set(Array.isArray(saved?.songs) ? saved.songs.filter((r) => typeof r === 'string') : []),
      visited: new Set(Array.isArray(saved?.visited) ? saved.visited : []),
      unreported: new Set(Array.isArray(saved?.unreported) ? saved.unreported : []),
      pending: Array.isArray(saved?.pending) ? saved.pending.filter((e) => e && typeof e.event_id === 'string') : [],
      inFlight: [], busy: false, again: false };
    for (const track of st.queue.slice(0, st.index + 1)) visit(session, track);
    const upcoming = st.queue.slice(st.index + 1);
    const fresh = newTracks(session, upcoming);
    if (fresh.length < upcoming.length) replaceUpcoming(fresh);
    queueMicrotask(() => { if (session?.id === id) void ask(); });
  }
  emit();
}

window.addEventListener('pagehide', persistWave);

function subscribe(fn: () => void) {
  subscribers.add(fn);
  return () => {
    subscribers.delete(fn);
  };
}

/** The playing wave's title (null — none) and the seed being started. */
export function useWave() {
  return useSyncExternalStore(subscribe, () => snapshot);
}

export const seedKey = (seed?: WaveSeedIn | null) =>
  seed?.chart ? `chart:${seed.chart}` : (seed?.by_artist ? 'artist:' : '') + (seed?.ref ?? seed?.nd_song_id ?? seed?.artist_ref ?? seed?.nd_artist_id ?? '');

type SeedTrack = { ref?: string | null; nd_song_id?: string | null; artist_ref?: string | null };
export function trackSeed(t: SeedTrack): WaveSeedIn | null {
  const ref = t.ref?.trim();
  if (ref && /^(dz|nd):.+/.test(ref)) return { ref };
  const id = t.nd_song_id?.trim();
  if (id) return { nd_song_id: id };
  return ref && /^file:[^:]+:.+/.test(ref) ? { ref } : null;
}
export function artistSeed(t: SeedTrack): WaveSeedIn | null {
  const ref = t.artist_ref?.trim();
  if (ref && /^dz:.+/.test(ref)) return { artist_ref: ref };
  const track = trackSeed(t);
  return track && !track.ref?.startsWith('file:') ? { ...track, by_artist: true } : null;
}

const listenTrack = (t: WaveTrackOut): ListenTrack => ({
  ref: t.ref,
  nd_song_id: t.nd_song_id,
  title: t.title,
  artist: t.artists?.length ? t.artists.join(', ') : t.artist,
  cover_url: t.cover_url,
  cover_small_url: t.cover_small_url,
  album_ref: t.album_ref,
  artist_ref: t.artist_ref,
  artists: (t.artists?.length ? t.artists : [t.artist]).map((name) =>
    ({ name, ...(t.artists?.length && name === t.artist && t.artist_ref ? { ref: t.artist_ref } : {}) })),
  album: t.album_title ?? undefined, isrc: t.isrc ?? undefined,
  year: t.release_date ? Number(t.release_date.slice(0, 4)) || undefined : undefined,
  duration_s: t.duration_s,
  waveFingerprint: t.fingerprint,
});

function remember(s: Session, w: WaveOut) {
  for (const t of w.tracks) {
    s.refs.add(t.ref);
    if (t.nd_song_id) s.songs.add(t.nd_song_id);
  }
}

function trackKeys(t: ListenTrack): string[] {
  return [t.ref, ...(t.nd_song_id ? [`nd:${t.nd_song_id}`] : []), ...(t.isrc ? [`isrc:${t.isrc.toUpperCase()}`] : []),
    ...(t.waveFingerprint ? [`song:${t.waveFingerprint}`] : [])];
}

function visit(s: Session, t: ListenTrack) {
  if (s.visited.has(t.ref)) return false;
  if (s.refs.has(t.ref)) s.unreported.add(t.ref);
  for (const key of trackKeys(t)) s.visited.add(key);
  return true;
}

function newTracks(s: Session, list: readonly ListenTrack[]) {
  const latest = getListenState();
  const used = new Set(s.visited);
  for (const track of latest.queue.slice(0, latest.index + 1)) {
    for (const key of trackKeys(track)) used.add(key);
  }
  return list.filter((t) => {
    const keys = trackKeys(t);
    if (keys.some((key) => used.has(key))) return false;
    for (const key of keys) used.add(key);
    return true;
  });
}

// The playhead can move again before the audio starts or a refill arrives.
subscribeListen(() => {
  const s = session;
  const st = getListenState();
  if (!s) return;
  if (st.context !== s.context || !st.track) return end();
  const moved = visit(s, st.track);
  if (moved) persistWave();
  if (moved || (st.phase === 'ended' && !s.busy && !s.retry)) {
    queueMicrotask(() => { if (session === s) void ask(); });
  }
});

/** Starts the user's own wave, or one from a track or an artist («Волна по треку»). `origin` — where it was started
 * (INSIGHTS.md 6.3: analytics only, the Hub keeps it with the session). */
export async function startWave(seed: WaveSeedIn | null | undefined, origin: WaveOrigin): Promise<boolean> {
  if (starting !== null) return false;
  starting = seedKey(seed);
  emit();
  try {
    let w = await api.waveStart({ seed: seed ?? null, origin, client: EMBEDDED ? 'pwa-app' : 'pwa' });
    while (!w.tracks.length && w.pending) {
      await new Promise((resolve) => setTimeout(resolve, RETRY_MS));
      w = await api.waveNext(w.session_id, { played: [], queued: [], visited: [] });
    }
    if (!w.tracks.length) {
      toastError('Волна пока пустая: попробуйте чуть позже');
      return false;
    }
    if (canPlayWave()) {
      end(); // a wave the page's own player had is over: the app's player plays now
      playWave(w);
      return true;
    }
    const s: Session = { id: w.session_id, title: w.title, context: `wave:${w.session_id}`, refs: new Set(), songs: new Set(),
      visited: new Set(), unreported: new Set(), pending: [], inFlight: [], busy: false, again: false };
    remember(s, w);
    const tracks = w.tracks.map(listenTrack);
    // A wave is a new list even when its seed is already playing; listen() would only toggle pause.
    end();
    listenAll(tracks, { shuffle: false, context: s.context });
    session = s;
    visit(s, tracks[0]);
    void ask();
    return true;
  } catch (e) {
    toastError(errorMessage(e));
    return false;
  } finally {
    starting = null;
    emit();
  }
}

/** The events since the last call and the refs still ahead go to the Hub; its picks replace them. */
async function ask() {
  const s = session;
  if (!s || getListenState().context !== s.context) return;
  if (s.busy) {
    s.again = true;
    return;
  }
  clearTimeout(s.retry);
  s.retry = undefined;
  s.busy = true;
  const played = s.pending.splice(0, 500);
  s.inFlight = played;
  persistWave();
  const st = getListenState();
  const queued = st.queue.slice(st.index + 1).map((t) => t.ref).slice(0, 50);
  const visited = [...s.unreported].slice(0, 500);
  try {
    const w = await api.waveNext(s.id, { played, queued, visited });
    if (session !== s || getListenState().context !== s.context) return;
    for (const ref of visited) s.unreported.delete(ref);
    if (s.unreported.size || s.pending.length) s.again = true;
    remember(s, w);
    // A response for an earlier playhead must not replace the live queue.
    const live = getListenState();
    if (live.index !== st.index || live.track?.ref !== st.track?.ref) {
      // Preserve the live order, but salvage unseen tracks during a skip burst.
      const ahead = live.queue.slice(live.index + 1);
      const merged = newTracks(s, [...ahead, ...w.tracks.map(listenTrack)]).slice(0, 10);
      if (merged.length > ahead.length) replaceUpcoming(merged);
      s.again = true;
      return;
    }
    const next = newTracks(s, w.tracks.map(listenTrack));
    // Keep the prefetched track first if the Hub still recommends it.
    const current = getListenState();
    const first = next.findIndex((t) => t.ref === current.queue[current.index + 1]?.ref);
    if (first > 0) next.unshift(...next.splice(first, 1));
    if (next.length) replaceUpcoming(next);
    const remaining = next.length || current.queue.length - current.index - 1;
    s.emptyReplies = remaining < 4 ? (s.emptyReplies ?? 0) + 1 : 0;
    if (remaining < 4 && !s.again) retry(s, Math.min(30000, 1000 * 2 ** Math.min(5, s.emptyReplies - 1)));
  } catch (e) {
    if (session === s && e instanceof ApiError && e.status === 404) {
      end(); // the session is over (a day without it): the queue plays out
    } else {
      s.pending.unshift(...played);
      if (session === s && !s.again) retry(s);
    }
  } finally {
    s.inFlight = [];
    persistWave();
    s.busy = false;
    if (s.again && session === s) {
      s.again = false;
      void ask();
    }
  }
}

function retry(s: Session, delay = RETRY_MS) {
  s.retry = setTimeout(() => {
    s.retry = undefined;
    if (session === s) void ask();
  }, delay);
}

window.addEventListener('online', () => { if (session?.retry) void ask(); });

function end() {
  clearTimeout(session?.retry);
  session = null;
  emit();
}

onPlayEvent((e) => {
  if (e.kind === 'progress' || e.kind === 'interrupted' || e.kind === 'error') return;
  if ((e.target_type && e.target_type !== 'track') || e.reverts_event_id) return;
  const s = session;
  if (!s) return;
  if (getListenState().context !== s.context) return end(); // another list plays now
  if (!(e.ref && s.refs.has(e.ref)) && !(e.nd_song_id && s.songs.has(e.nd_song_id))) return;
  s.pending.push(e);
  persistWave();
  if (e.kind === 'start' || e.kind === 'like' || e.kind === 'dislike') void ask();
});
