"""«Моя волна» (MIXES.md 7): an endless stream for the user's taste, handed out in batches and picked again
after every action.

- A session (`WaveSession`) keeps a pool of candidates made by the generators of «Микс дня» (`app.mixes.build`:
  the same sources, filters and score), the tracks handed out and not started yet, the last 50 played, and the
  session's own skips and likes. Started from a track or an artist («Волна по треку») the pool comes from that
  seed's radios and the seed plays first; without one — from the taste profile, as a mix. A wave by a Navidrome
  artist (the app's «Радиостанции») adds the artist's library songs to its Deezer radios; its artist plays once in 3.
- A wave by a chart or genre (`app.charts`, seed `{"chart": id}`): the chart's tracks join the pool (the higher the
  place, the better the score) with the YouTube Music and Yandex radios of its first 3 tracks; a refill takes the
  radios of its next ones. The session's learning and the filters are the same.
- Every `next` brings the events since the previous one and picks again: an early skip (< 30 s) or «Не нравится»
  lowers the artist and what sounds like the track (the embedder's vectors); a ♥ or a finish outside artist radio adds
  its YouTube Music radio to the pool (`session_radio`) and raises what sounds like it. An artist plays at most once
  in 8 tracks; the mode keeps the familiar share of a mix.
- The tracks the client still has ahead (`queued`) are picked again with the rest: the answer replaces them.
- Sources answer at their own pace: a request waits for them `wave_wait_s`, what comes later joins the pool in the
  background (one lock per session). A pool running low is refilled from the radios of the next seeds.
- Tracks play as a stream from the Hub (their files are prefetched); one played to its end is downloaded quietly,
  as an economy import downloads a track once listened to (a ♥ downloads it anyway: the clients' ♥).
- Every track handed out goes to `wave_items` (INSIGHTS.md 6.2–6.4). Together with play events it identifies tracks
  for the per-user daily repeat limit. A session not asked for `KEEP` has its heavy state cleared to a summary.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import charts
from app.catalog.models import PREVIEW_DURATION_S, CatalogTrack, split_ref
from app.config import get_settings
from app.db import session_scope
from app.jobs.queue import enqueue, notify
from app.library.owned import ACTIVE_STATUSES
from app.matching.normalize import fingerprint
from app.mixes import build, embedder, sources
from app.mixes.resolve import catalog_track, library_track
from app.mixes.taste import EARLY_SKIP_S, Profile, TasteTrack, artist_key, build_profile, skip_weight
from app.mixes.taste_math import V2Profile, saturation
from app.mixes.taste_snapshot import TasteEvent
from app.models import DownloadBatch, DownloadItem, PlayEvent, Track, User, WaveItem, WaveSession, utcnow
from app.services import svc
from app.traffic import internal_client, player_events

log = logging.getLogger(__name__)

PLAY_KINDS = ("start", "skip", "finish")

BATCH = 5
HISTORY_MAX = 50
ARTIST_GAP = 8  # an artist at most once in this many tracks
SEED_ARTIST_GAP = 3  # ... the artist a wave started from: at most once in this many
POOL_LOW = 25  # fewer candidates left: the pool is refilled in the background
SIGNALS_MAX = 10  # the session's latest likes / skips its sound centers are made of
SKIP_ARTIST_PENALTY = 0.6  # per early skip of the artist in this session
SOUND_WEIGHT = 1.0  # × (closeness to the session's likes − to its skips)
QUEUED_BONUS = 0.3  # a track the client has queued already is not swapped for a hair better one
SESSION_RADIO = "session_radio"  # legacy sessions
FINISH_RADIO = "finish_radio"
LIKE_RADIO = "like_radio"
REPEAT_RADIO = "repeat_radio"
REFILL_RADIO = "refill_radio"
RADIOS = {SESSION_RADIO, FINISH_RADIO, LIKE_RADIO, REPEAT_RADIO, REFILL_RADIO}
PROVIDERS = {**dict.fromkeys(RADIOS | {"ytm_radio"}, "youtube"),
             **dict.fromkeys({"deezer_radio", "similar_artists", "new_releases"}, "deezer"),
             "yandex_similar": "yandex", "yandex_wave": "yandex", "lastfm_similar": "lastfm"}
ARTIST_SONGS = "artist_songs"
ARTIST_SONGS_MAX = 60  # the seed artist's library songs put in the pool
ARTIST_ALBUMS_MAX = 30  # ... read from this many of their albums
CHART = "chart"  # a wave by a chart or genre (`app.charts`): its tracks, the higher the place the better
CHART_SEEDS = 3  # chart tracks whose radios join the pool at the start (and as many more at every refill)
SESSION_WEIGHTS = {"seed": 10.0, SESSION_RADIO: .7, LIKE_RADIO: 1.0, REPEAT_RADIO: .65,
                   FINISH_RADIO: .4, REFILL_RADIO: .55, ARTIST_SONGS: 1.2, CHART: 2.0}
TITLES = {"seed": "С чего началась волна", SESSION_RADIO: "YouTube Music · радио сессии",
          FINISH_RADIO: "YouTube Music · после дослушивания",
          LIKE_RADIO: "YouTube Music · после лайка", REPEAT_RADIO: "YouTube Music · повторное прослушивание",
          REFILL_RADIO: "YouTube Music · пополнение очереди",
          ARTIST_SONGS: "Песни исполнителя", CHART: "Из чарта"}
IDLE = timedelta(hours=24)  # a session not asked for this long is over
KEEP = timedelta(days=7)  # ... and this long: its state is cleared to a summary (`CLEARED_KEYS`), the row stays
CLEARED_KEYS = ("version", "taste_model", "gens", "started", "started_familiar", "started_liked", "skips",
                "seeds_used", "downloads", "radio_from")
EMBED_NEW = 60  # new candidates without a vector whose previews go to the embedder per refill
VECTORS_TOP = 80  # best candidates whose vectors are asked for the session's sound centers
ASK_AGAIN_S = 60  # a vector the embedder did not have is asked again after this
REFILL_SEEDS = 3
MAX_DAILY_STARTS = 2
MAX_EMPTY_REFILLS = 3


class WaveError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# --- state --------------------------------------------------------------------------------------------------------


def cand_json(c: build.Cand) -> dict[str, Any]:
    return {"track": c.track.model_dump(mode="json"), "gens": c.gens, "familiar": c.familiar, "liked": c.liked,
            "liked_last_heard": c.liked_last_heard.isoformat() if c.liked_last_heard else None,
            "nd_song_id": c.nd_song_id, "library_track_id": c.library_track_id, "sim": c.sim}


def cand_of(d: dict[str, Any]) -> build.Cand:
    raw = d.get("liked_last_heard")
    heard = datetime.fromisoformat(raw) if raw else None
    return build.Cand(track=CatalogTrack.model_validate(d["track"]), gens=dict(d.get("gens") or {}),
                      familiar=bool(d.get("familiar")), liked=bool(d.get("liked")), liked_last_heard=heard,
                      nd_song_id=d.get("nd_song_id"), library_track_id=d.get("library_track_id"), sim=d.get("sim"))


def fp_of(c: build.Cand) -> str:
    return fingerprint(c.track.artist, c.track.title)


def _playback_keys(ref: str | None, song_id: str | None, fp: str | None, isrc: str | None) -> set[str]:
    return {key for key in (ref, f"nd:{song_id}" if song_id else None,
                            f"song:{fp}" if fp else None, f"isrc:{isrc.upper()}" if isrc else None) if key}


async def _daily_repeat_limit(s: AsyncSession, user_id: int) -> set[str]:
    """Track identities already started twice in waves today, across the user's sessions."""
    from app.insights.analytics import bounds, local

    now = utcnow()
    tz = get_settings().timezone
    today = local(now, tz).date()
    begin, stop = bounds(today, today, tz)
    rows = (await s.execute(
        select(PlayEvent.ref, PlayEvent.nd_song_id, PlayEvent.track_metadata, WaveItem.artist, WaveItem.title)
        .outerjoin(WaveItem, and_(WaveItem.session_id == func.substr(PlayEvent.context, len("wave:") + 1),
                                  PlayEvent.ref == WaveItem.ref, PlayEvent.user_id == WaveItem.user_id))
        .where(PlayEvent.user_id == user_id, PlayEvent.context.like("wave:%"), PlayEvent.kind == "start",
               player_events(),
               PlayEvent.target_type == "track", PlayEvent.ts >= begin, PlayEvent.ts < stop, PlayEvent.ts <= now)
    ))
    counts: Counter[str] = Counter()
    for ref, song_id, metadata, artist, title in rows:
        metadata = metadata or {}
        artist = artist or metadata.get("artist_credit")
        title = title or metadata.get("title")
        fp = fingerprint(artist, title) if artist and title else None
        counts.update(_playback_keys(ref, song_id, fp, metadata.get("isrc")))
    return {key for key, count in counts.items() if count >= MAX_DAILY_STARTS}


@dataclass
class Played:
    """A track of the session that started playing (the latest `HISTORY_MAX`)."""

    ref: str
    nd_song_id: str | None
    key: str  # the vector key
    artist: str  # artist key
    familiar: bool
    kind: str = "start"  # start/skip/finish (how it ended), like on top
    position_s: float | None = None
    track: dict[str, Any] | None = None  # the catalog track (the radio of a liked one, the download)


@dataclass
class State:
    version: int = 2
    taste_model: str = "v1"  # Old JSON without a version always stays v1, regardless of current config.
    seen: set[str] = field(default_factory=set)
    signals: dict[str, dict[str, Any]] = field(default_factory=dict)
    positive_weights: dict[str, float] = field(default_factory=dict)
    space: dict[str, Any] | None = None
    pool: dict[str, build.Cand] = field(default_factory=dict)  # by ref: not handed out
    out: dict[str, build.Cand] = field(default_factory=dict)  # handed out, not started (the client's queue)
    offered: dict[str, str] = field(default_factory=dict)  # ref -> fingerprint, including superseded queues
    played: list[Played] = field(default_factory=list)
    heard: set[str] = field(default_factory=set)  # fingerprints already visited by the playhead
    skips: dict[str, int] = field(default_factory=dict)  # artist key -> early skips in the session
    pos: list[str] = field(default_factory=list)  # vector keys of the session's likes and finished tracks
    neg: list[str] = field(default_factory=list)  # ... of its early skips and dislikes
    radio_from: dict[str, list[str]] = field(default_factory=dict)  # refs at handout, for history
    origins: dict[str, list[str]] = field(default_factory=dict)  # fingerprint -> radio seed refs
    radios: list[str] = field(default_factory=list)  # refs whose session radio was asked
    seeds_used: list[str] = field(default_factory=list)  # taste keys the refill took radios of
    continuation_seeds: set[str] = field(default_factory=set)  # offered tracks used to extend a depleted pool
    started: int = 0
    started_familiar: int = 0
    started_liked: int = 0
    downloads: list[str] = field(default_factory=list)  # refs downloaded for the session
    gens: dict[str, Any] = field(default_factory=dict)  # generator -> {tracks, seconds, error?, off?}
    seed_key: str | None = None
    seed_artist: str | None = None  # artist key of a wave by an artist: it plays more often (`SEED_ARTIST_GAP`)
    chart: str | None = None  # a wave by a chart: its id (the refill takes the radios of its next tracks)

    def dump(self) -> dict[str, Any]:
        return {"version": self.version, "taste_model": self.taste_model, "seen": sorted(self.seen),
                "signals": self.signals, "positive_weights": self.positive_weights, "space": self.space,
                "pool": [cand_json(c) for c in self.pool.values()], "out": [cand_json(c) for c in self.out.values()],
                "played": [p.__dict__ for p in self.played], "heard": sorted(self.heard), "offered": self.offered,
                "skips": self.skips,
                "pos": self.pos, "neg": self.neg, "radios": self.radios, "origins": self.origins,
                "radio_from": self.radio_from, "seeds_used": self.seeds_used,
                "continuation_seeds": sorted(self.continuation_seeds),
                "started": self.started, "started_familiar": self.started_familiar,
                "started_liked": self.started_liked, "downloads": self.downloads,
                "gens": self.gens, "seed_key": self.seed_key, "seed_artist": self.seed_artist, "chart": self.chart}

    @classmethod
    def load(cls, d: dict[str, Any]) -> State:
        st = cls(version=int(d.get("version") or 1), taste_model="v2" if d.get("version") and
                 d.get("taste_model") == "v2" else "v1", seen=set(d.get("seen") or []),
                 signals=dict(d.get("signals") or {}), positive_weights=dict(d.get("positive_weights") or {}),
                 space=d.get("space"), skips=dict(d.get("skips") or {}),
                 pos=list(d.get("pos") or []), neg=list(d.get("neg") or []),
                 origins=dict(d.get("origins") or {}), radio_from=dict(d.get("radio_from") or {}),
                 radios=list(d.get("radios") or []), seeds_used=list(d.get("seeds_used") or []),
                 continuation_seeds=set(d.get("continuation_seeds") or []),
                 started=int(d.get("started") or 0), started_familiar=int(d.get("started_familiar") or 0),
                 started_liked=int(d.get("started_liked") or 0),
                 downloads=list(d.get("downloads") or []), gens=dict(d.get("gens") or {}),
                 heard=set(d.get("heard") or []), offered=dict(d.get("offered") or {}),
                 seed_key=d.get("seed_key"), seed_artist=d.get("seed_artist"), chart=d.get("chart"))
        st.pool = {c.track.ref: c for c in map(cand_of, d.get("pool") or [])}
        st.out = {c.track.ref: c for c in map(cand_of, d.get("out") or [])}
        st.played = [Played(**p) for p in d.get("played") or []]
        return st

    def known_fps(self) -> set[str]:
        return self.heard | {fp_of(c) for c in [*self.pool.values(), *self.out.values()]}

    def pool_size(self) -> int:
        return sum(fp_of(c) not in self.heard for c in self.pool.values())


@dataclass
class Runtime:
    """What a session keeps in memory besides its row: the profile, the vectors asked, the lock, its tasks."""

    user_id: int
    mode: str
    state: State
    profile: Profile | None = None
    vectors: dict[str, list[float]] = field(default_factory=dict)
    asked: dict[str, float] = field(default_factory=dict)  # key -> when it was asked (monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tasks: set[asyncio.Task] = field(default_factory=set)
    refilling: bool = False
    empty_refills: int = 0
    retry_after: float = 0
    origin_seed: dict[str, Any] | None = None
    last_event_id: int = 0
    browser: bool = False
    embedding: asyncio.Task | None = None
    # a session of another kind (the smart shuffle, app.mixes.smart) keeps its state in its own row, and a track
    # played to its end is not downloaded for it
    save: Callable[[str, Runtime], Awaitable[None]] | None = None
    download_finished: bool = True
    blocked: Callable[[build.Cand], bool] | None = None  # candidates the session never takes (its own songs...)


    def pending_sources(self) -> set[asyncio.Task]:
        """Audio analysis cannot add tracks to an empty queue."""
        return {task for task in self.tasks if task is not self.embedding}


_rt: dict[str, Runtime] = {}


def forget_sessions(ids: list[str]) -> None:
    for sid in ids:
        if (rt := _rt.pop(sid, None)) is not None:
            for task in rt.tasks:
                task.cancel()


async def _save(sid: str, rt: Runtime) -> None:
    async with session_scope() as s:
        row = await s.get(WaveSession, sid)
        if row is not None:
            row.state_json, row.updated_at = rt.state.dump(), utcnow()


async def _runtime(sid: str, user: User) -> Runtime:
    rt = _rt.get(sid)
    if rt is None:
        async with session_scope() as s:
            row = await s.get(WaveSession, sid)
            if row is None or row.user_id != user.id or row.updated_at < utcnow() - IDLE:
                raise WaveError(404, "Волна закончилась: запустите новую")
            rt = Runtime(user_id=user.id, mode=row.mode, state=State.load(row.state_json or {}),
                         browser=row.client == "pwa", origin_seed=row.seed_json)
            if "offered" not in (row.state_json or {}):
                rows = (await s.execute(
                    select(WaveItem.ref, WaveItem.artist, WaveItem.title).where(WaveItem.session_id == sid)
                ))
                rt.state.offered.update((ref, fingerprint(artist, title)) for ref, artist, title in rows)
                rt.state.offered.update((ref, fp_of(c)) for ref, c in rt.state.out.items())
            if "seen" not in (row.state_json or {}):
                # Legacy state has no event ledger. Preserve its already-saved learning
                # rather than applying the old journal again when an offline client retries.
                rt.state.seen.update((await s.execute(select(PlayEvent.event_id).where(
                    PlayEvent.user_id == user.id, PlayEvent.context == f"wave:{sid}",
                    PlayEvent.received_at <= row.updated_at))).scalars())
        rt = _rt.setdefault(sid, rt)
    elif rt.user_id != user.id:
        raise WaveError(404, "Волна закончилась: запустите новую")
    return rt


async def _profile(rt: Runtime, user: User) -> Profile:
    async with session_scope() as s:
        rt.profile = await build_profile(s, user, model=rt.state.taste_model)
    if isinstance(rt.profile, V2Profile):
        from app.mixes.taste_select import prepare
        await prepare(rt.profile)
    return rt.profile


# --- generators ---------------------------------------------------------------------------------------------------


def taste_of(t: CatalogTrack) -> TasteTrack:
    return TasteTrack(key=t.ref, ref=t.ref, artist=t.artist, title=t.title, duration_s=t.duration_s, track=t)


async def artist_radio(artist_ref: str) -> list[CatalogTrack]:
    if svc.deezer is None:
        raise build.Off("Deezer")
    return await svc.deezer.get_artist_radio(split_ref(artist_ref)[1])


async def radio_of(t: CatalogTrack) -> list[CatalogTrack]:
    """YouTube Music's radio of a track the user liked or played to its end in this session."""
    return await build._by_seeds([taste_of(t)], lambda x: sources.ytm_radio(x.artist, x.title), "ytm")


def chart_generators(p: Profile, chart_tracks: list[CatalogTrack], seeds: list[CatalogTrack]) -> dict[str, build.Gen]:
    """A wave by a chart: the chart itself (its order is the generator's position) and the radios of `seeds`."""
    gens = build.generators(p, [taste_of(t) for t in seeds])

    async def chart() -> list[CatalogTrack]:
        return list(chart_tracks)

    return {CHART: chart, **{k: gens[k] for k in ("ytm_radio", "yandex_similar")}}


def generators(p: Profile, seed: CatalogTrack | None, seed_artist: dict[str, Any] | None,
               seeds: list[TasteTrack]) -> dict[str, build.Gen]:
    """The sources of a new session's pool: the seed's radios, or the mix's generators for the profile."""
    if seed is not None:
        gens = build.generators(p, [taste_of(seed)])
        out = {k: gens[k] for k in ("ytm_radio", "lastfm_similar", "yandex_similar")}
        if seed.artist_ref and seed.artist_ref.startswith("dz:"):
            out["deezer_radio"] = lambda: artist_radio(seed.artist_ref or "")
        return out
    if seed_artist is not None:
        ref = seed_artist.get("ref")
        songs: list[CatalogTrack] = list(seed_artist.get("songs") or [])

        async def top() -> list[CatalogTrack]:
            if svc.deezer is None:
                raise build.Off("Deezer")
            return await svc.deezer.get_artist_top(split_ref(ref)[1], limit=10)

        async def own() -> list[CatalogTrack]:
            return random.sample(songs, len(songs))

        async def radios() -> list[CatalogTrack]:
            tracks = (await top())[:2] if ref else random.sample(songs, min(2, len(songs)))
            return await build._by_seeds([taste_of(t) for t in tracks],
                                         lambda x: sources.ytm_radio(x.artist, x.title), "ytm")

        out = {"deezer_radio": lambda: artist_radio(ref), "favorites": top} if ref else {}
        if songs:
            out[ARTIST_SONGS] = own
        return {**out, "ytm_radio": radios}
    return build.generators(p, seeds)


def refill_generators(p: Profile, st: State) -> dict[str, build.Gen]:
    """More of the pool: the radios of the next profile seeds the session has not used (round and round)."""
    cfg = get_settings().cfg.mixes
    pool = [t for t in p.seeds(cfg.seeds * 4) if t.key not in st.seeds_used]
    if not pool:
        st.seeds_used.clear()
        pool = p.seeds(cfg.seeds * 4)
    seeds = pool[:REFILL_SEEDS]
    st.seeds_used += [t.key for t in seeds]
    if not seeds:
        return {}
    gens = build.generators(p, seeds)
    return {k: gens[k] for k in ("ytm_radio", "lastfm_similar")}


# --- the pool -----------------------------------------------------------------------------------------------------


def weights() -> dict[str, float]:
    return {**get_settings().cfg.mixes.weights, **SESSION_WEIGHTS}


async def absorb(rt: Runtime, results: list[build.GenResult]) -> int:
    """New candidates into the pool: one per song (a song already there adds the generator), library songs marked,
    the mix's filters, its score with the closeness to the taste by sound. Returns how many were added."""
    p = rt.profile
    assert p is not None
    st = rt.state
    for r in results:
        # Keep the originating seed through asynchronous and late generator replies.
        name, _, ref = r.name.partition("|")
        if ref and name in RADIOS:
            r.name = name
            for track in r.tracks:
                refs = st.origins.setdefault(fingerprint(track.artist, track.title), [])
                if ref not in refs:
                    refs.append(ref)
        g = st.gens.setdefault(r.name, {"tracks": 0, "seconds": 0.0})
        g["tracks"] += len(r.tracks)
        g["seconds"] = round(g["seconds"] + r.seconds, 2)
        if r.error:
            g["error"], g["off"] = r.error, r.off
    merged = build.merge(results)
    by_fp = {fp_of(c): c for c in [*st.pool.values(), *st.out.values()]}
    known = st.known_fps()
    fresh: dict[str, build.Cand] = {}
    for c in merged.values():
        fp = fp_of(c)
        if (have := by_fp.get(fp)) is not None:
            for g, pos in c.gens.items():
                have.gens[g] = min(have.gens.get(g, pos), pos)
            have.score = build.score(have, weights(), p)
        elif fp not in known:
            fresh[c.track.ref] = c
    if not fresh:
        return 0
    await build.link_library(fresh)
    cfg = get_settings().cfg.mixes
    kept = [c for c in fresh.values() if not (rt.blocked and rt.blocked(c)) and build.keep(c, p, cfg)]
    if not isinstance(p, V2Profile):
        await _sound(p, kept)
    for c in kept:
        c.score = build.score(c, weights(), p)
        st.pool[c.track.ref] = c
    return len(kept)


async def _sound(p: Profile, cands: list[build.Cand]) -> None:
    """`sim` of new candidates (the embedder); the previews of the best ones without a vector are embedded for the
    picks to come (nothing waits for them). The service down — no audio term."""
    if not cands or not embedder.configured():
        return
    try:
        async with embedder.EmbedderClient() as e:
            sim = await e.similarity([c.key for c in cands], p.vector_profile())
            for c in cands:
                c.sim = sim.scores.get(c.key)
            todo = sorted((c for c in cands if c.key in sim.missing and c.needs_preview_source),
                          key=lambda c: -build.score(c, weights(), p))[:EMBED_NEW]
            urls = await asyncio.gather(*(build._preview(c.track) for c in todo))
            items = [{"key": c.key, "url": u} for c, u in zip(todo, urls, strict=True) if u]
            if items:
                await e.embed(items)
    except embedder.EmbedderDown as e:
        log.info("wave: embedder unavailable: %s", e)


async def _gather(sid: str, rt: Runtime, gens: list[tuple[str, build.Gen]], enough: Callable[[], bool]) -> None:
    """Runs the generators (a name may repeat: the session's radios); waits for them `wave_wait_s` (or until
    `enough`), absorbing each as it answers. Those still running then join the pool in the background. The caller
    holds the session's lock."""
    if not gens:
        return
    tasks = {asyncio.create_task(build.run_generators({n: f})) for n, f in gens}
    deadline = time.monotonic() + get_settings().wave_wait_s
    pending = tasks
    while pending:
        done, pending = await asyncio.wait(pending, timeout=max(0.0, deadline - time.monotonic()),
                                           return_when=asyncio.FIRST_COMPLETED)
        if not done:
            break
        await absorb(rt, [r for t in done for r in t.result()])
        if enough():
            break
    for t in pending:
        late = asyncio.create_task(_late(sid, rt, t))
        rt.tasks.add(late)
        late.add_done_callback(rt.tasks.discard)


async def _late(sid: str, rt: Runtime, task: asyncio.Task) -> None:
    try:
        results = await task
        async with rt.lock:
            added = await absorb(rt, results)
            await (rt.save or _save)(sid, rt)
        log.info("wave %s: %s joined later (+%s)", sid, [r.name for r in results], added)
    except asyncio.CancelledError:
        task.cancel()
        raise
    except Exception:
        log.exception("wave %s: a late source failed", sid)


def _refill(sid: str, rt: Runtime, *, depleted: bool = False) -> None:
    """The pool runs low: the radios of the next seeds, in the background."""
    if rt.refilling or rt.profile is None:
        return
    if rt.empty_refills >= MAX_EMPTY_REFILLS:
        if not rt.retry_after:
            rt.retry_after = time.monotonic() + 30
        if time.monotonic() < rt.retry_after:
            return
        rt.empty_refills = 0
        rt.retry_after = 0
        rt.state.continuation_seeds.clear()
    if rt.state.chart:
        return _refill_chart(sid, rt, rt.state.chart)
    v2 = isinstance(rt.profile, V2Profile)
    profile = rt.profile
    chosen = []
    focused = bool(rt.state.seed_key or rt.state.seed_artist or rt.origin_seed)
    if v2 and not focused:
        pool = [t for t in profile.seeds(get_settings().cfg.mixes.seeds * 4) if t.key not in rt.state.seeds_used]
        if not pool:
            rt.state.seeds_used.clear()
            pool = profile.seeds(get_settings().cfg.mixes.seeds * 4)
        chosen = pool[:REFILL_SEEDS]
        rt.state.seeds_used.extend(t.key for t in chosen)
    gens = {} if v2 or focused else refill_generators(rt.profile, rt.state)
    continuation: list[CatalogTrack] = []
    if depleted or focused:
        # A track wave can start with no taste seeds. Explore the radios of other
        # tracks it has offered, even if a quick skip never produced a start event.
        st = rt.state
        candidates = [c for c in [*st.out.values(), *st.pool.values()] if c.track.ref in st.offered
                      and not _disliked(c, profile) and not st.skips.get(c.artist)]
        candidates.sort(key=lambda c: (c.artist != st.seed_artist, bool(RADIOS.intersection(c.gens)), -c.score))
        offered = [c.track for c in candidates]
        offered.extend(CatalogTrack.model_validate(p.track) for p in reversed(st.played)
                       if p.track and p.kind != "skip" and not st.skips.get(p.artist)
                       and (not st.seed_artist or p.artist == st.seed_artist))
        if st.seed_artist:
            own = [t for t in offered if artist_key(t.artist) == st.seed_artist]
            used_own = st.continuation_seeds | set(st.radios)
            if any(t.ref not in used_own for t in own):
                offered = own
        used = st.continuation_seeds | set(st.radios)
        for track in offered:
            if track.ref in used:
                continue
            used.add(track.ref)
            continuation.append(track)
            if len(continuation) == REFILL_SEEDS:
                break
    if not gens and not chosen and not continuation:
        if not depleted or not rt.origin_seed:
            return
        origin = rt.origin_seed
        if origin.get("ref"):
            original = CatalogTrack(ref=origin["ref"], source=split_ref(origin["ref"])[0],
                                    id=split_ref(origin["ref"])[1], artist=origin["artist"], title=origin["title"])
            gens = generators(profile, original, None, [])
        elif origin.get("artist_ref"):
            gens = generators(profile, None, {"ref": origin["artist_ref"]}, [])
        else:
            return
    rt.refilling = True

    async def run() -> None:
        try:
            current = gens
            if chosen:
                from app.mixes.taste_select import enrich_selected
                enriched = await enrich_selected(profile, chosen)
                all_gens = build.generators(profile, enriched) if enriched else {}
                current = {k: all_gens[k] for k in ("ytm_radio", "lastfm_similar") if k in all_gens}
            results, radios = await asyncio.gather(
                build.run_generators(current),
                asyncio.gather(*(build.run_generators({f"{REFILL_RADIO}|{t.ref}": lambda t=t: radio_of(t)})
                                  for t in continuation)),
            )
            async with rt.lock:
                added = await absorb(rt, results + [r for result in radios for r in result])
                rt.state.continuation_seeds.update(t.ref for t in continuation)
                rt.empty_refills = 0 if added else rt.empty_refills + 1
                await (rt.save or _save)(sid, rt)
        except Exception:
            rt.empty_refills += 1
            log.exception("wave %s: refill failed", sid)
        finally:
            rt.refilling = False

    t = asyncio.create_task(run())
    rt.tasks.add(t)
    t.add_done_callback(rt.tasks.discard)


def _refill_chart(sid: str, rt: Runtime, chart_id: str) -> None:
    """A wave by a chart runs low: the radios of the chart's next tracks (round and round)."""
    profile = rt.profile
    assert profile is not None
    rt.refilling = True

    async def run() -> None:
        try:
            chart_tracks = (await charts.tracks(chart_id)).tracks
            left = [t for t in chart_tracks if t.ref not in rt.state.seeds_used]
            if not left:
                rt.state.seeds_used.clear()
                left = chart_tracks
            chosen = left[:REFILL_SEEDS]
            rt.state.seeds_used.extend(t.ref for t in chosen)
            gens = chart_generators(profile, [], chosen)
            gens.pop(CHART)  # the chart itself is in the pool already
            results = await build.run_generators(gens)
            async with rt.lock:
                added = await absorb(rt, results)
                rt.empty_refills = 0 if added else rt.empty_refills + 1
                await (rt.save or _save)(sid, rt)
        except Exception:
            rt.empty_refills += 1
            log.exception("wave %s: refill of chart %s failed", sid, chart_id)
        finally:
            rt.refilling = False

    t = asyncio.create_task(run())
    rt.tasks.add(t)
    t.add_done_callback(rt.tasks.discard)


# --- picking --------------------------------------------------------------------------------------------------------


def _center(keys: list[str], vectors: dict[str, list[float]]) -> list[float] | None:
    vs = [vectors[k] for k in keys if vectors.get(k)]
    if not vs:
        return None
    c = [sum(x) / len(vs) for x in zip(*vs, strict=False)]
    n = math.sqrt(sum(x * x for x in c)) or 1.0
    return [x / n for x in c]


def _weighted_center(weights: dict[str, float], vectors: dict[str, list[float]]) -> list[float] | None:
    rows = [(vectors[k], weight) for k, weight in weights.items() if k in vectors and weight > 0]
    if not rows:
        return None
    center = [sum(v[i] * weight for v, weight in rows) for i in range(len(rows[0][0]))]
    norm = math.sqrt(sum(x * x for x in center))
    return [x / norm for x in center] if norm > 1e-12 else None


def _session_weights(st: State, profile: V2Profile) -> None:
    from app.favorites import fold
    from app.mixes.taste_snapshot import Subject

    events, by_id, positives, negative, skips = [], {}, {}, [], {}
    for eid, data in sorted(st.signals.items(), key=lambda x: (x[1]["ts"], x[0])):
        values = {k: data[k] for k in TasteEvent.__dataclass_fields__ if k in data}
        values["ts"] = datetime.fromisoformat(values["ts"])
        values["received_at"] = datetime.fromisoformat(values["received_at"])
        e = TasteEvent(**values)
        t = profile.find(ref=e.ref, nd_song_id=e.nd_song_id)
        key = t.key if t else data["key"]
        events.append(e)
        by_id[eid] = key, data["artist"]
        if e.reverts_event_id:
            continue
        if e.kind == "finish" and not st.seed_artist:
            positives[key] = positives.get(key, 0) + 2
        elif e.kind == "skip" and e.position_s is not None:
            if e.position_s < EARLY_SKIP_S:
                negative.append(key)
                skips[data["artist"]] = skips.get(data["artist"], 0) + 1
            else:
                positives[key] = positives.get(key, 0) + skip_weight(e.position_s, e.duration_s or data.get("length"))
    subjects = [Subject(x.target_type, tuple(x.aliases), x.ref, x.nd_id, x.data or {})
                for x in profile.favorite_states.values()]
    for state in fold(events, subjects).values():
        if not state.liked:
            continue
        key, _ = by_id[state.event.event_id]
        current = profile.find(ref=state.ref, nd_song_id=state.nd_id)
        # A fresh global unlike removes only the session like, never finish/late-skip evidence.
        journalled = any(x.target_type == "track" and
                         ((state.ref and x.ref == state.ref) or (state.nd_id and x.nd_id == state.nd_id))
                         for x in profile.favorite_states.values())
        if not journalled or (current and current.liked):
            positives[key] = positives.get(key, 0) + 1
    explicit = {}
    for e in events:
        if e.kind in ("dislike", "undislike"):
            explicit[by_id[e.event_id][0]] = e
    for key, e in explicit.items():
        if e.kind == "dislike":
            negative.append(key)
            artist = by_id[e.event_id][1]
            skips[artist] = skips.get(artist, 0) + 1
    st.positive_weights = {key: saturation(value) for key, value in positives.items() if value > 0}
    st.pos = list(st.positive_weights)[-SIGNALS_MAX:]
    st.positive_weights = {key: st.positive_weights[key] for key in st.pos}
    st.neg = list(dict.fromkeys(reversed(negative)))[:SIGNALS_MAX]
    st.skips = skips


def _radio_reason(rt: Runtime, x: Played, kind: str) -> str | None:
    if kind == "like":
        return LIKE_RADIO
    if rt.state.seed_artist:
        return None
    known = rt.profile.find(ref=x.ref, nd_song_id=x.nd_song_id) if rt.profile else None
    # The refreshed profile already includes the current finish.
    return REPEAT_RADIO if known and known.finishes >= 2 else FINISH_RADIO


async def _learn_v2(sid: str, rt: Runtime, events: list[PlayEvent]) -> None:
    st, liked = rt.state, []
    assert isinstance(rt.profile, V2Profile)
    for e in events:
        if e.user_id != rt.user_id or not e.event_id or e.event_id in st.seen:
            continue
        # Future/delayed events remain unconsumed until their occurrence time arrives.
        if e.ts > utcnow() or (e.client or "").lower().endswith("-debug"):
            continue
        st.seen.add(e.event_id)
        if (e.target_type or "track") != "track":
            continue
        matched = _match(st, e.ref, e.nd_song_id)
        if matched is None:
            old = next((d for d in reversed(list(st.signals.values())) if
                        (e.ref and d.get("ref") == e.ref) or
                        (e.nd_song_id and d.get("nd_song_id") == e.nd_song_id)), None)
            if old is None:
                continue
            matched = "signal", Played(old["ref"], old.get("nd_song_id"), old["key"], old["artist"],
                                        bool(old.get("familiar")), track=old.get("track"))
        x = matched[1]
        if isinstance(x, build.Cand):
            x = _start(st, x) if e.kind in PLAY_KINDS else _as_played(x)
        if e.kind in ("skip", "finish"):
            x.kind, x.position_s = e.kind, e.position_s
        values = {k: getattr(e, k) for k in TasteEvent.__dataclass_fields__}
        values["ts"], values["received_at"] = e.ts.isoformat(), e.received_at.isoformat()
        st.signals[e.event_id] = {**values, "key": x.key, "artist": x.artist,
                                  "length": (x.track or {}).get("duration_s"), "track": x.track,
                                  "familiar": x.familiar}
        if e.kind in ("finish", "like") and not e.reverts_event_id:
            if reason := _radio_reason(rt, x, e.kind):
                liked.append((x, reason))
            if e.kind == "finish":
                await _download(sid, rt, x)
    _session_weights(st, rt.profile)
    radios = []
    for x, reason in sorted(liked, key=lambda pair: pair[1] != LIKE_RADIO):
        if x.ref not in st.radios and x.track:
            st.radios.append(x.ref)
            track = CatalogTrack.model_validate(x.track)
            radios.append((f"{reason}|{x.ref}", lambda track=track: radio_of(track)))
    await _gather(sid, rt, radios, lambda: False)


def value(c: build.Cand, st: State, vectors: dict[str, list[float]], pos: list[float] | None,
          neg: list[float] | None, queued: bool = False) -> float:
    """The mix's score, minus the session's early skips of the artist, plus closeness by sound to what the session
    liked minus to what it skipped."""
    v = c.score - SKIP_ARTIST_PENALTY * st.skips.get(c.artist, 0) + (QUEUED_BONUS if queued else 0.0)
    if st.seed_artist and c.artist == st.seed_artist:
        v += 0.6
    vec = vectors.get(c.key)
    if vec is not None:
        if st.seed_key:
            v += 0.8 * build._cos(vec, vectors.get(st.seed_key))
        if st.taste_model == "v2":
            nearest = max((max(0.0, build._cos(vec, vectors.get(key))) for key in st.neg), default=0.0)
            v += SOUND_WEIGHT * (build._cos(vec, pos) - .5 * nearest)
        else:
            v += SOUND_WEIGHT * (build._cos(vec, pos) - build._cos(vec, neg))
    return v


# Only explicit credits. A title containing "AI" or an unfamiliar artist alone is insufficient.
_GENERATED = re.compile(
    r"(?<!\w)(?:ai[- ](?:generated|cover|music|remix|version|vocals?)|generated (?:by|with) (?:ai|suno|udio)"
    r"|suno ai|нейро(?:кавер|песня|музыка)|(?:ии|нейро)[ -](?:кавер|музыка|версия)"
    r"|(?:создан[ао]?|сгенерирован[ао]?) нейросетью)(?!\w)", re.I,
)


def _generated(c: build.Cand) -> bool:
    t = c.track
    return any(_GENERATED.search(field) for field in (t.title, t.artist, t.album_title or ""))


def _evidence(c: build.Cand, source_weights: dict[str, float]) -> float:
    """Count independent services, even when several generators use one catalog."""
    providers = {PROVIDERS[g] for g in c.gens if g in PROVIDERS}
    bonus = .35 * max(0, len(providers) - 1)
    # build.score already added every generator. Keep only the best vote per service.
    for provider in providers:
        votes = [source_weights.get(g, .5) / math.log2(rank + 2)
                 for g, rank in c.gens.items() if PROVIDERS.get(g) == provider]
        bonus -= sum(votes) - max(votes)
    if "yandex_wave" in c.gens:
        bonus += .3
    if c.sim is not None:
        bonus += .6 * c.sim
    if not c.familiar and not c.liked and len(providers) == 1:
        if c.sim is None:
            bonus -= .15
        if providers == {"youtube"} or providers == {"deezer"}:
            bonus -= .18
    return bonus


def _radio_origins(st: State, c: build.Cand) -> set[str]:
    if not RADIOS.intersection(c.gens) or c.liked or c.familiar:
        return set()
    if any(PROVIDERS.get(g) not in (None, "youtube") for g in c.gens):
        return set()
    return set(st.origins.get(fp_of(c), ["legacy"]))


def _recent_radios(st: State) -> tuple[list[set[str]], set[str]]:
    recent = []
    skipped = Counter()
    for x in st.played[-8:]:
        origins = set(st.radio_from.get(x.ref, []))
        recent.append(origins)
        if x.kind == "skip" and x.position_s is not None and x.position_s < EARLY_SKIP_S:
            skipped.update(origins)
    return recent, {key for key, n in skipped.items() if n >= 2}


def pick(st: State, p: Profile, mode: str, vectors: dict[str, list[float]], n: int = BATCH,
         queued: set[str] = frozenset(), first: build.Cand | None = None,
         values: dict[str, float] | None = None, repeat_limit: set[str] = frozenset()) -> list[build.Cand]:
    """The next `n`: the best by `value` keeping the mode's familiar share (and ~`LIKED_SHARE` ♥ outside discover),
    an artist at most once in `ARTIST_GAP` tracks (counting the played ones; the artist of a wave by an artist —
    once in `SEED_ARTIST_GAP`); with nothing else left, the gap gives way (never the same artist twice in a
    row). «Не нравится» set since the candidate came in drops it. `queued` — refs the client has ahead already.
    `values` gets the `value` of every candidate ranked, by ref (the analytics of `wave_items`)."""
    pos = _weighted_center(st.positive_weights, vectors) if st.taste_model == "v2" else _center(st.pos, vectors)
    personal = not (st.seed_key or st.seed_artist or st.chart)
    if personal and pos and st.pos and st.played:
        # Keep the history weights intact. A single finish should only nudge this queue,
        # even though normalizing a one-track center would give it unit length.
        influence = {}
        for key in st.pos:
            if key not in vectors:
                continue
            t = p.tracks.get(key)
            influence[key] = 1.0 if t and t.liked else .75 if t and t.finishes >= 2 else .3
        center = _weighted_center(influence, vectors)
        if center:
            pos = [v * min(1., sum(influence.values())) for v in center]
    neg = None if st.taste_model == "v2" else _center(st.neg, vectors)
    blocked = set(repeat_limit)
    for x in st.played:
        blocked.update(_playback_keys(x.ref, x.nd_song_id, None, (x.track or {}).get("isrc")))

    def eligible(c: build.Cand) -> bool:
        fp = fp_of(c)
        return (c.track.duration_s != PREVIEW_DURATION_S and fp not in st.heard and not _disliked(c, p)
                and not (blocked and _playback_keys(c.track.ref, c.nd_song_id, fp, c.track.isrc) & blocked))

    if first is not None and not eligible(first):
        first = None
    candidates = [*st.out.values(), *st.pool.values()]
    # Suppress unlabelled siblings only when several distinct tracks carry explicit credits.
    marked = {(c.artist, fp_of(c)) for c in candidates if _generated(c)}
    counts = Counter(artist for artist, _ in marked if artist)
    pool = [c for c in candidates if c is not first and eligible(c)
            and (c.liked or c.familiar or (counts[c.artist] < 3 and (c.artist, fp_of(c)) not in marked))]
    vals = {id(c): value(c, st, vectors, pos, neg, c.track.ref in queued) for c in pool}
    recent_radios, muted = _recent_radios(st)
    origins = {id(c): _radio_origins(st, c) for c in pool}
    if personal:
        source_weights = weights() if any(len(c.gens) > 1 for c in pool) else {}
        for c in pool:
            vals[id(c)] += _evidence(c, source_weights)
            if origins[id(c)] & muted:
                vals[id(c)] -= 1.5
        fast_skips = Counter(x.artist for x in st.played[-4:]
                             if x.kind == "skip" and x.position_s is not None and x.position_s < 5)
        for c in pool:
            vals[id(c)] -= .4 * fast_skips[c.artist]
    if values is not None:
        values.update((c.track.ref, vals[id(c)]) for c in pool)
    ranked = sorted(pool, key=lambda c: -vals[id(c)])
    share = build.MODES.get(mode, build.MODES["normal"])
    liked_share = build.LIKED_SHARE if mode != "discover" else 0.0
    out: list[build.Cand] = [first] if first is not None else []
    recent = [x.artist for x in st.played]
    while len(out) < n and ranked:
        seq = recent + [c.artist for c in out]
        gap = set(seq[-(ARTIST_GAP - 1):])
        seed_gap = set(seq[-(SEED_ARTIST_GAP - 1):])
        total = st.started + len(out)
        fam = st.started_familiar + sum(c.familiar for c in out)
        liked_n = st.started_liked + sum(c.liked for c in out)
        want_fam = fam + 1 <= share * (total + 1) + 0.5
        want_liked = bool(liked_share) and liked_n + 1 <= liked_share * (total + 1) + 0.5
        ok = [c for c in ranked if c.artist not in (seed_gap if c.artist == st.seed_artist else gap)]
        if personal:
            # One unconfirmed suggestion per radio in five slots, relaxing only if necessary.
            avoid = muted.union(*recent_radios[-4:])
            ok = [c for c in ok if not origins[id(c)] & avoid] or ok
        best = None
        if want_liked:
            liked_ok = [c for c in ok if c.liked and c.familiar == want_fam] or [c for c in ok if c.liked]
            if liked_ok:
                # Least recently heard first, then higher session value (same rank as the mix liked quota).
                best = min(liked_ok, key=lambda c: (*build.liked_rank(c)[:2], -vals[id(c)]))
        if best is None and liked_share:
            # Keep ♥ near LIKED_SHARE: prefer non-liked once the quota is met.
            best = next((c for c in ok if not c.liked and c.familiar == want_fam), None) or next(
                (c for c in ok if not c.liked), None)
        if best is None:
            best = (next((c for c in ok if c.familiar == want_fam), None) or (ok[0] if ok else None)
                    or next((c for c in ranked if not seq or c.artist != seq[-1]), None))
        if best is None:
            break
        ranked.remove(best)
        recent_radios.append(origins[id(best)])
        out.append(best)
        fp = fp_of(best)
        ranked = [c for c in ranked if fp_of(c) != fp]
    return out


def _disliked(c: build.Cand, p: Profile) -> bool:
    t = c.track
    return p.disliked(ref=t.ref if t.source in ("dz", "file") else None, nd_song_id=c.nd_song_id, artist=t.artist,
                      artist_ref=t.artist_ref)


async def _embed_missing(todo: list[build.Cand]) -> None:
    """Only later batches can use these vectors. Keep the network wait out of the queue request."""
    try:
        urls = await asyncio.gather(*(build._preview(c.track) for c in todo))
        items = [{"key": c.key, "url": url} for c, url in zip(todo, urls, strict=True) if url]
        if items:
            async with embedder.EmbedderClient() as client:
                await client.embed(items)
    except Exception:
        log.exception("wave: could not prepare missing vectors")


async def _vectors(rt: Runtime) -> dict[str, list[float]]:
    """Vectors of the best candidates and of the session's likes and skips (asked once, missing ones again a minute
    later)."""
    st = rt.state
    anchors = [st.seed_key] if st.seed_key else []
    if st.taste_model == "v2":
        from app.mixes.taste_select import geometry_scores
        p = rt.profile
        assert isinstance(p, V2Profile)
        candidates = [*st.out.values(), *st.pool.values()]
        rt.vectors = await geometry_scores(p, candidates, [*anchors, *st.pos, *st.neg])
        st.space = {"model": p.geometry.model, "space_id": p.geometry.space_id,
                    "dim": p.geometry.dim} if p.geometry else None
        for c in candidates:
            c.score = build.score(c, weights(), p)
        if p.geometry and (rt.embedding is None or rt.embedding.done()):
            now = time.monotonic()
            todo = sorted((c for c in candidates if c.sim is None and c.needs_preview_source
                           and now - rt.asked.get(c.key, -ASK_AGAIN_S) >= ASK_AGAIN_S),
                          key=lambda c: -c.score)[:EMBED_NEW]
            if todo:
                rt.asked.update((c.key, now) for c in todo)
                rt.embedding = asyncio.create_task(_embed_missing(todo))
                rt.tasks.add(rt.embedding)
                rt.embedding.add_done_callback(rt.tasks.discard)
        return rt.vectors
    if not embedder.configured() or not (anchors or st.pos or st.neg):
        return rt.vectors
    best = sorted([*st.out.values(), *st.pool.values()], key=lambda c: -c.score)[:VECTORS_TOP]
    now = time.monotonic()
    keys = [k for k in dict.fromkeys([*anchors, *st.pos, *st.neg, *(c.key for c in best)])
            if k not in rt.vectors and rt.asked.get(k, 0) < now - ASK_AGAIN_S]
    if keys:
        try:
            async with embedder.EmbedderClient() as e:
                rt.vectors.update(await e.vectors(keys))
        except embedder.EmbedderDown as e:
            log.info("wave: no vectors: %s", e)
        for k in keys:
            rt.asked[k] = now
    return rt.vectors


# --- the session's events ----------------------------------------------------------------------------------------


def _match(st: State, ref: str | None, nd: str | None) -> tuple[str, build.Cand | Played] | None:
    """The handed out track an event names (by its ref or Navidrome song; `nd:<song>` refs too)."""
    if ref and ref.startswith("nd:"):
        ref, nd = None, nd or ref[3:]
    for c in st.out.values():
        if (ref and c.track.ref == ref) or (nd and c.nd_song_id == nd):
            return "out", c
    for x in reversed(st.played):
        if (ref and x.ref == ref) or (nd and x.nd_song_id == nd):
            return "played", x
    for candidate_ref, c in st.pool.items():
        if candidate_ref in st.offered and ((ref and candidate_ref == ref) or (nd and c.nd_song_id == nd)):
            return "pool", c
    return None


def _start(st: State, c: build.Cand) -> Played:
    st.out.pop(c.track.ref, None)
    st.pool.pop(c.track.ref, None)
    x = _as_played(c)
    st.played = [*st.played, x][-HISTORY_MAX:]
    st.heard.add(fp_of(c))
    st.started += 1
    st.started_familiar += c.familiar
    st.started_liked += c.liked
    return x


def _signal(keys: list[str], key: str) -> None:
    if key in keys:
        keys.remove(key)
    keys.append(key)
    del keys[:-SIGNALS_MAX]


def _as_played(c: build.Cand) -> Played:
    return Played(ref=c.track.ref, nd_song_id=c.nd_song_id, key=c.key, artist=c.artist, familiar=c.familiar,
                  track=c.track.model_dump(mode="json"))


async def learn(sid: str, rt: Runtime, events: list[PlayEvent]) -> None:
    """What the session's events say: starts, early skips, likes, tracks played to the end."""
    events = [e for e in events if not internal_client(e.client)
              and e.kind not in ("progress", "interrupted", "error")]
    if rt.state.taste_model == "v2":
        await _learn_v2(sid, rt, events)
        return
    st = rt.state
    liked: list[tuple[Played, str]] = []
    for e in events:
        if e.event_id and e.event_id in st.seen:
            continue
        if e.event_id:
            st.seen.add(e.event_id)
        if (e.target_type or "track") != "track" or e.reverts_event_id:
            continue  # Typed subjects and causal rollbacks are journal data, not a track playback signal.
        m = _match(st, e.ref, e.nd_song_id)
        if m is None:
            continue
        x = m[1]
        if isinstance(x, build.Cand):  # handed out: it starts now (a ♥ of a track ahead doesn't start it)
            x = _start(st, x) if e.kind in PLAY_KINDS else _as_played(x)
        if e.kind in ("skip", "finish"):
            x.kind, x.position_s = e.kind, e.position_s
        if (e.kind == "skip" and (e.position_s or 0) < EARLY_SKIP_S) or e.kind == "dislike":
            st.skips[x.artist] = st.skips.get(x.artist, 0) + 1
            _signal(st.neg, x.key)
            if x.key in st.pos:
                st.pos.remove(x.key)
        elif e.kind in ("finish", "like"):
            if e.kind == "like" or not st.seed_artist:
                _signal(st.pos, x.key)
                if x.key in st.neg:
                    st.neg.remove(x.key)
            if reason := _radio_reason(rt, x, e.kind):
                liked.append((x, reason))
            if e.kind == "finish":
                await _download(sid, rt, x)
    radios: list[tuple[str, build.Gen]] = []
    for x, reason in sorted(liked, key=lambda pair: pair[1] != LIKE_RADIO):
        if x.ref in st.radios or not x.track:
            continue
        st.radios.append(x.ref)
        t = CatalogTrack.model_validate(x.track)
        radios.append((f"{reason}|{x.ref}", lambda t=t: radio_of(t)))
    await _gather(sid, rt, radios, lambda: False)


async def _download(sid: str, rt: Runtime, x: Played) -> None:
    """A track played to its end that the library lacks: a quiet download (`query_json.wave`), unless one is under
    way already (the ♥ one, another session's)."""
    from app.jobs.downloads import query_from_track

    st = rt.state
    if not rt.download_finished or x.nd_song_id or not x.track or x.ref in st.downloads or not x.ref.startswith("dz:"):
        return
    st.downloads.append(x.ref)
    t = CatalogTrack.model_validate(x.track)
    async with session_scope() as s:
        active = (await s.execute(select(DownloadItem.id).where(
            DownloadItem.status.in_(ACTIVE_STATUSES),
            func.json_extract(DownloadItem.query_json, "$.meta.track_ref") == x.ref).limit(1))).scalar_one_or_none()
        if active is not None:
            return
        from app.library.owned import find_existing

        if await find_existing(s, artist=t.artist, title=t.title, duration_s=t.duration_s, isrc=t.isrc,
                               deezer_track_id=t.id) is not None:
            return
        row = await s.get(WaveSession, sid)
        if row is None:
            return
        if row.batch_id is None:
            batch = DownloadBatch(user_id=rt.user_id, origin="wave", title="Моя волна")
            s.add(batch)
            await s.flush()
            row.batch_id = batch.id
        item = DownloadItem(batch_id=row.batch_id, user_id=rt.user_id, query_json={
            "query": query_from_track(t).model_dump(),
            "meta": {"track_ref": x.ref, "deezer_track_id": t.id, "artists": t.artists or [t.artist]},
            "wave": {"session": sid}})
        s.add(item)
        await s.flush()
        await enqueue(s, "download_item", {"item_id": item.id})
    notify()
    log.info("wave %s: played to the end, downloading %s — %s", sid, t.artist, t.title)


async def record(s: AsyncSession, sid: str, user_id: int, raw: list[Any]):
    """The session's events into the listening history (`play_events`, context `wave:<id>`); one the client stored
    already through `/api/plays/events` (the same `event_id`) gets that context. Returns the stored events too."""
    from app.plays import record_events

    context = f"wave:{sid}"
    events = [{**x, "context": context} if isinstance(x, dict) else x for x in raw]
    out = await record_events(s, user_id, events)
    ids = [x["event_id"] for x in events if isinstance(x, dict) and isinstance(x.get("event_id"), str)]
    rows: list[PlayEvent] = []
    if ids:
        await s.execute(update(PlayEvent).where(PlayEvent.user_id == user_id, PlayEvent.event_id.in_(ids),
                        or_(PlayEvent.context.is_(None), ~PlayEvent.context.like("wave:%"), PlayEvent.context == context))
                        .values(context=context))
        rows = list((await s.execute(select(PlayEvent).where(PlayEvent.user_id == user_id,
                                                             PlayEvent.event_id.in_(ids), PlayEvent.context == context)
                                     .order_by(PlayEvent.ts, PlayEvent.id))).scalars())
    return out, rows


# --- the API's two calls --------------------------------------------------------------------------------------------


def title_of(seed: dict[str, Any] | None) -> str:
    if not seed:
        return "Моя волна"
    if seed.get("chart"):
        return f"Волна: {seed.get('name')}"
    return f"Волна по треку «{seed.get('title')}»" if seed.get("ref") else f"Волна: {seed.get('artist')}"


async def _chart_seed(chart_id: str) -> tuple[charts.Chart, list[CatalogTrack]]:
    """The chart a wave starts from, with its tracks."""
    c = charts.get(chart_id)
    if c is None:
        raise WaveError(404, "Чарт не найден")
    try:
        built = await charts.tracks(chart_id)
    except charts.ChartError as e:
        raise WaveError(502, f"Чарт недоступен: {e}") from e
    if not built.tracks:
        raise WaveError(404, "В чарте нет треков, которые можно послушать")
    return c, built.tracks


@dataclass
class Batch:
    session_id: str
    title: str
    mode: str
    seed: dict[str, Any] | None
    tracks: list[build.Cand]
    pending: bool  # sources still answering in the background
    recorded: Any = None


async def _artist_songs(nd, artist_id: str, name: str) -> list[CatalogTrack]:
    """The Navidrome artist's songs, as catalog-like tracks (their Deezer record when the Hub has one)."""
    artist = await nd.get_artist(artist_id)
    albums = [a["id"] for a in artist.get("album") or [] if a.get("id")][:ARTIST_ALBUMS_MAX]
    found = await asyncio.gather(*(nd.get_album(a) for a in albums), return_exceptions=True)
    key = artist_key(name)
    songs: dict[str, dict[str, Any]] = {}
    for album in found:
        if isinstance(album, BaseException):
            continue
        for x in album.get("song") or []:
            ids = {x.get("artistId"), *(a.get("id") for a in x.get("artists") or [])}
            if x.get("id") and (artist_id in ids or artist_key(x.get("artist")) == key):
                songs.setdefault(x["id"], x)
    picked = random.sample(list(songs), min(ARTIST_SONGS_MAX, len(songs)))
    async with session_scope() as s:
        rows = {t.nd_song_id: t for t in (await s.execute(select(Track).where(Track.nd_song_id.in_(picked)))).scalars()}
    out = []
    for sid in picked:
        if (t := rows.get(sid)) is not None:
            out.append(library_track(t))
        else:
            x = songs[sid]
            out.append(CatalogTrack(ref=f"nd:{sid}", source="nd", id=sid, title=x.get("title") or "",
                                    artist=x.get("artist") or name, artists=[x.get("artist") or name],
                                    album_title=x.get("album"), duration_s=x.get("duration")))
    return out


async def _catalog_artist(name: str, songs: list[CatalogTrack]) -> str | None:
    """The Deezer artist of a library artist: from a song's catalog record, else the search by the exact name."""
    if svc.deezer is None:
        return None
    key = artist_key(name)
    for t in songs:
        if t.source == "dz" and (full := await catalog_track(t.ref)) is not None and full.artist_ref                 and artist_key(full.artist) == key:
            return full.artist_ref
    try:
        found = await svc.deezer.search(name, kinds=("artist",), limit=5)
    except Exception as e:  # The wave goes on with the library songs.
        log.warning("wave: Deezer artist search %r failed: %s", name, e)
        return None
    return next((a.ref for a in found.artists if artist_key(a.name) == key), None)


async def _seed(seed: dict[str, Any], user: User | None = None) -> tuple[CatalogTrack | None, dict[str, Any] | None]:
    """The track or the artist a wave starts from."""
    if seed.get("by_artist"):
        nd_id = seed.get("nd_song_id")
        ref = seed.get("ref") or ""
        if ref.startswith("nd:"):
            nd_id = ref[3:]
        if nd_id and user is not None:
            from app.auth import user_navidrome

            nd = user_navidrome(user)
            try:
                artist_id = (await nd.get_song(nd_id)).get("artistId")
            except Exception as e:
                raise WaveError(404, "Исполнитель трека не найден") from e
            finally:
                await nd.aclose()
            if artist_id:
                return await _seed({"nd_artist_id": artist_id}, user)
        elif ref.startswith("dz:"):
            track = await catalog_track(ref)
            if track and track.artist_ref:
                return await _seed({"artist_ref": track.artist_ref}, user)
        raise WaveError(404, "Исполнитель трека не найден")
    if nd := seed.get("nd_song_id"):
        async with session_scope() as s:
            t = (await s.execute(select(Track).where(Track.nd_song_id == nd).limit(1))).scalar_one_or_none()
            lt = library_track(t) if t is not None else None
        if lt is None:
            raise WaveError(404, "Песни нет в библиотеке")
        if lt.source == "dz" and (full := await catalog_track(lt.ref)) is not None:
            lt = full  # the artist's ref for its radio
        return lt, None
    if ref := seed.get("ref"):
        if ref.startswith("nd:"):
            return await _seed({"nd_song_id": ref[3:]}, user)
        if ref.startswith("file:"):
            from app import listen

            c = await listen.file_candidate(ref)
            if c is None or not c.artist.strip() or not c.title.strip():
                raise WaveError(404, "Файл не найден: повторите поиск")
            return CatalogTrack(ref=ref, source="file", id=c.provider_id, title=c.title, artist=c.artist,
                                artists=[c.artist], album_title=c.album, duration_s=c.duration_s,
                                explicit=c.explicit, cover_url=c.cover_url, cover_small_url=c.cover_url), None
        if not ref.startswith("dz:") or (t := await catalog_track(ref)) is None:
            raise WaveError(404, "Трек не найден в каталоге")
        return t, None
    if (ref := seed.get("artist_ref")) and svc.deezer is not None:
        try:
            a = await svc.deezer.get_artist(split_ref(ref)[1])
        except Exception as e:
            raise WaveError(404, "Исполнитель не найден") from e
        return None, {"ref": a.ref, "name": a.name}
    if (nd_id := seed.get("nd_artist_id")) and user is not None:
        from app.auth import user_navidrome

        nd = user_navidrome(user)
        try:
            name = (await nd.get_artist(nd_id)).get("name")
            if not name:
                raise WaveError(404, "Исполнитель не найден")
            songs = await _artist_songs(nd, nd_id, name)
        except WaveError:
            raise
        except Exception as e:
            raise WaveError(404, "Исполнитель не найден") from e
        finally:
            await nd.aclose()
        return None, {"ref": await _catalog_artist(name, songs), "name": name, "nd_artist_id": nd_id, "songs": songs}
    raise WaveError(400, "Нужен ref, nd_song_id, artist_ref или nd_artist_id")


async def clear_old(s: AsyncSession, now: datetime | None = None) -> int:
    """Sessions not asked for `KEEP`: their state becomes a summary (`CLEARED_KEYS`; the pool, the queue and the
    played tracks are heavy and no longer needed), the row and its `wave_items` stay for the history. Over already
    (`IDLE`): such a session answers 404 as before. Returns how many were cleared."""
    now = now or utcnow()
    rows = list((await s.execute(select(WaveSession).where(WaveSession.updated_at < now - KEEP,
                                                           WaveSession.cleared_at.is_(None)))).scalars())
    for row in rows:
        old = row.state_json or {}
        row.state_json = {"cleared": True, **{k: old[k] for k in CLEARED_KEYS if k in old}}
        row.cleared_at = now
        if (rt := _rt.pop(row.id, None)) is not None:
            for t in rt.tasks:
                t.cancel()
    return len(rows)


async def start(user: User, seed: dict[str, Any] | None, mode: str | None, *, origin: str | None = None,
                client: str | None = None, restart_of: str | None = None,
                request: dict[str, Any] | None = None) -> Batch:
    """A new session. `origin`, `client`, `restart_of` and `request` (the start's body as it came) are kept for the
    analytics only."""
    from app.mixes.core import settings_of

    cfg = get_settings().cfg.mixes
    async with session_scope() as s:
        await clear_old(s)
        mode = mode or (await settings_of(s, user.id)).mode
    prepared = None
    if not seed and user.id in _prepared:
        version = await _version(user.id)
        draft = _prepared.pop(user.id, None)
        if draft and draft.valid(version) and draft.rt.mode == mode:
            prepared = draft
        elif draft:
            draft.discard()
    if prepared is None:
        prepared = await _build_start(user, seed, mode, client)
    sid, rt, tracks = prepared.sid, prepared.rt, prepared.tracks
    rt.browser = client == "pwa"
    seed_json = rt.origin_seed
    async with session_scope() as s:
        s.add(WaveSession(id=sid, user_id=user.id, mode=mode, seed_json=seed_json, state_json={}, origin=origin,
                          client=client, restart_of=restart_of, taste_model=cfg.taste_model, request_json=request))
    _rt[sid] = rt
    async with rt.lock:
        await _record_batch(sid, rt, tracks, prepared.values)
        if not tracks or (rt.browser and rt.state.pool_size() < POOL_LOW):
            _refill(sid, rt, depleted=len(tracks) < BATCH)
        pending = bool(rt.pending_sources())
    return Batch(sid, title_of(seed_json), mode, seed_json, tracks, pending)


@dataclass
class _Prepared:
    sid: str
    rt: Runtime
    tracks: list[build.Cand]
    values: dict[str, float]
    version: tuple | None = None
    created: float = field(default_factory=time.monotonic)

    def valid(self, version: tuple) -> bool:
        return self.version == version and time.monotonic() - self.created < 1800

    def discard(self) -> None:
        for task in self.rt.tasks:
            task.cancel()


_prepared: dict[int, _Prepared] = {}


async def _version(uid: int) -> tuple:
    from app.insights.analytics import local
    from app.models import Dislike, MixSettings

    async with session_scope() as s:
        row = (await s.execute(select(
            User.listening_reset_at,
            select(func.max(PlayEvent.id)).where(
                PlayEvent.user_id == uid, PlayEvent.kind.not_in(("progress", "interrupted", "error")),
            ).scalar_subquery(),
            select(func.max(Dislike.id)).where(Dislike.user_id == uid).scalar_subquery(),
            select(func.count(Dislike.id)).where(Dislike.user_id == uid).scalar_subquery(),
            select(MixSettings.updated_at).where(MixSettings.user_id == uid).scalar_subquery(),
            select(func.max(Track.id)).scalar_subquery(),
            select(func.count(Track.id)).scalar_subquery(),
        ).where(User.id == uid))).one()
    return (*row, local(utcnow(), get_settings().timezone).date())


async def _warm_user(user: User) -> None:
    from app.mixes.core import settings_of

    uid = user.id
    async with session_scope() as s:
        mode = (await settings_of(s, uid)).mode
    version = await _version(uid)
    current = _prepared.get(uid)
    if current and current.valid(version):
        return
    if current:
        _prepared.pop(uid).discard()
    draft = await _build_start(user, None, mode, None, warm=True)
    if draft.tracks and version == await _version(uid):
        draft.version = version
        _prepared[uid] = draft
        log.info("wave: prepared %d tracks for user %s", len(draft.tracks), uid)
    else:
        draft.discard()


async def warm_loop() -> None:
    """One user at a time. Never create sessions or record impressions before a real start."""
    from app.net import Priority, priority_context

    while True:
        try:
            async with session_scope() as s:
                users = list(await s.scalars(select(User).where(User.last_seen_at >= utcnow() - timedelta(days=7))
                                             .order_by(User.last_seen_at.desc())))
            for uid in _prepared.keys() - {user.id for user in users}:
                _prepared.pop(uid).discard()
            for user in users:
                try:
                    await asyncio.create_task(_warm_user(user), context=priority_context(Priority(True)))
                except WaveError:
                    pass
                except Exception:
                    log.exception("wave: preparation failed for user %s", user.id)
        except Exception:
            log.exception("wave: preparation cycle failed")
        await asyncio.sleep(30)


async def _build_start(user: User, seed: dict[str, Any] | None, mode: str, client: str | None,
                       *, warm: bool = False) -> _Prepared:
    cfg = get_settings().cfg.mixes

    async def load_seed():
        if seed and seed.get("chart"):
            chart, tracks = await _chart_seed(seed["chart"])
            return chart, tracks, None, None
        track, artist = await _seed(seed, user) if seed else (None, None)
        return None, [], track, artist

    async def load_profile():
        async with session_scope() as s:
            return await build_profile(s, user, model=cfg.taste_model)

    (chart, chart_tracks, seed_track, seed_artist), profile = await asyncio.gather(load_seed(), load_profile())
    if isinstance(profile, V2Profile):
        from app.mixes.taste_select import prepare
        await prepare(profile)
    seeds: list[TasteTrack] = []
    if seed_track is None and seed_artist is None and chart is None:
        if isinstance(profile, V2Profile):
            from app.mixes.taste_select import seeds as select_seeds
            seeds = await select_seeds(profile, cfg.seeds)
        else:
            seeds = profile.seeds(cfg.seeds) or await build.cold_seeds(profile, cfg.seeds)
        if profile.empty or not seeds:
            raise WaveError(409, "Волне не от чего оттолкнуться: послушайте что-нибудь или выберите исполнителей")
    sid = uuid.uuid4().hex[:16]
    rt = Runtime(user_id=user.id, mode=mode, state=State(taste_model=cfg.taste_model), profile=profile,
                 browser=client == "pwa")
    rt.state.seeds_used = [t.key for t in seeds]
    rt.state.seed_artist = artist_key(seed_artist["name"]) if seed_artist else None
    if chart is not None:
        rt.state.chart = chart.id
        rt.state.seeds_used = [t.ref for t in chart_tracks[:CHART_SEEDS]]
    seed_json = ({"chart": chart.id, "name": chart.name} if chart is not None
                 else {"ref": seed_track.ref, "artist": seed_track.artist, "title": seed_track.title} if seed_track
                 else {k: v for k, v in (("artist_ref", seed_artist.get("ref")), ("artist", seed_artist["name"]),
                                         ("nd_artist_id", seed_artist.get("nd_artist_id"))) if v}
                 if seed_artist else None)
    rt.origin_seed = seed_json
    async with rt.lock:
        first = None
        if seed_track is not None:
            first = build.Cand(track=seed_track, gens={"seed": 0})
            await build.link_library({seed_track.ref: first})
            rt.state.seed_key = first.key
            if seed_track.duration_s == PREVIEW_DURATION_S or _disliked(first, profile):
                first = None
            else:
                first.familiar = build.keep(first, profile, cfg) and first.familiar
                first.score = build.score(first, weights(), profile)
        if first is not None:
            rt.state.out[first.track.ref] = first  # exclude the radios' copies of the seed
        gens = (chart_generators(profile, chart_tracks, chart_tracks[:CHART_SEEDS]) if chart is not None
                else generators(profile, seed_track, seed_artist, seeds))
        await _gather(sid, rt, list(gens.items()), lambda: len(rt.state.pool) >= 2 * BATCH)
        values: dict[str, float] = {}
        tracks = await _hand_out(sid, rt, set(), first, early=client == "pwa", draft_values=values, warm=warm)
    return _Prepared(sid, rt, tracks, values)


async def next_batch(user: User, sid: str, played: list[Any], queued: list[str], visited: Sequence[str] = ()) -> Batch:
    rt = await _runtime(sid, user)
    if not rt.state.pool_size() and (sources_pending := rt.pending_sources()):
        await asyncio.wait(sources_pending, timeout=get_settings().wave_wait_s)
    async with rt.lock:
        async with session_scope() as s:
            row = await s.scalar(update(WaveSession).where(WaveSession.id == sid, WaveSession.user_id == user.id)
                                 .values(next_calls=WaveSession.next_calls + 1).returning(WaveSession))
            if row is None:
                raise WaveError(404, "Волна закончилась: запустите новую")
            recorded, events = await record(s, sid, user.id, played)
            if rt.state.taste_model == "v2":
                # Include older rows assigned to this wave by record(). Never advance past a future event.
                incoming = [e.id for e in events]
                rows = list((await s.scalars(select(PlayEvent).where(
                    PlayEvent.user_id == user.id, PlayEvent.context == f"wave:{sid}",
                    or_(PlayEvent.id > rt.last_event_id, PlayEvent.id.in_(incoming)),
                    PlayEvent.kind.not_in(("progress", "interrupted", "error")), player_events(),
                ).order_by(PlayEvent.id))).all())
                now = utcnow()
                cursor = rt.last_event_id
                for event in rows:
                    if event.ts > now:
                        break
                    cursor = max(cursor, event.id)
                events = sorted((e for e in rows if e.ts <= now), key=lambda e: (e.ts, e.id))
            seed_json = row.seed_json
        await _profile(rt, user)  # Must follow the event transaction, including external state changes.
        await learn(sid, rt, events)
        if rt.state.taste_model == "v2":
            rt.last_event_id = cursor
        st = rt.state
        st.heard.update(st.offered[ref] for ref in visited if ref in st.offered)
        offered_before = len(st.offered)
        tracks = await _hand_out(sid, rt, {q for q in queued if q in st.out})
        if len(st.offered) > offered_before:
            rt.empty_refills = 0
            rt.retry_after = 0
        low = len(tracks) < (2 * BATCH if rt.browser else BATCH)
        if st.pool_size() < POOL_LOW or low:
            _refill(sid, rt, depleted=low)
        pending = bool(rt.pending_sources())
    return Batch(sid, title_of(seed_json), rt.mode, seed_json, tracks, pending, recorded)


async def _hand_out(sid: str, rt: Runtime, queued: set[str], first: build.Cand | None = None, *,
                    early: bool = False, draft_values: dict[str, float] | None = None,
                    warm: bool = False) -> list[build.Cand]:
    """Picks the next batch; it becomes the client's queue (the rest of the old one goes back to the pool). Their
    files are picked by the Hub now."""
    from app import listen

    assert rt.profile is not None
    st = rt.state
    if isinstance(rt.profile, V2Profile):
        cfg = get_settings().cfg.mixes
        for pool in (st.pool, st.out):
            for ref, c in list(pool.items()):
                if not build.keep(c, rt.profile, cfg):
                    del pool[ref]
        _session_weights(st, rt.profile)
    values: dict[str, float] = {}
    async with session_scope() as s:
        repeat_limit = await _daily_repeat_limit(s, rt.user_id)
    # Keep startup small. Subsequent browser refills need a reserve for rapid skipping.
    target = 2 if warm else (2 * BATCH if rt.browser and not early else BATCH)
    candidates = await asyncio.to_thread(pick, st, rt.profile, rt.mode, await _vectors(rt), n=target + (1 if warm else BATCH),
                                         queued=queued, first=first, values=values, repeat_limit=repeat_limit)
    # Probe substitutes concurrently, but give higher-ranked candidates time to finish.
    checks = {asyncio.create_task(listen.prepare_wave_file(c.track.ref)): c.track.ref for c in candidates}
    ready: set[str] = set()
    unavailable: set[str] = set()
    if checks:
        deadline = time.monotonic() + get_settings().wave_wait_s
        early_exit = False
        pending = set(checks)
        try:
            while pending:
                preferred = [c.track.ref for c in candidates if c.track.ref not in unavailable][:target]
                if all(ref in ready for ref in preferred):
                    break
                if len(ready) >= BATCH and not early_exit:
                    deadline = min(deadline, time.monotonic() + 1.5)
                    early_exit = True
                done, pending = await asyncio.wait(pending, timeout=max(0.0, deadline - time.monotonic()),
                                                   return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    # Slow responses are still eligible on the next refill.
                    break
                for task in done:
                    (ready if task.result() else unavailable).add(checks[task])
                if early and not early_exit and ready and (first is None or first.track.ref in ready):
                    # The browser can start the first song and refill while it plays.
                    deadline = min(deadline, time.monotonic() + 0.75)
                    early_exit = True
        finally:
            for task in checks:
                task.cancel()
            await asyncio.gather(*checks, return_exceptions=True)
    tracks = [c for c in candidates if c.track.ref in ready][:target]
    for ref in unavailable:
        st.out.pop(ref, None)
        st.pool.pop(ref, None)
    for ref in list(st.out):
        st.pool[ref] = st.out.pop(ref)
    for c in tracks:
        st.pool.pop(c.track.ref, None)
        st.out[c.track.ref] = c
        st.offered[c.track.ref] = fp_of(c)
        if RADIOS.intersection(c.gens) and (refs := st.origins.get(fp_of(c))):
            st.radio_from[c.track.ref] = sorted(set(refs) - {c.track.ref})
    if draft_values is not None:
        draft_values.update(values)
    else:
        await _record_batch(sid, rt, tracks, values)
    return tracks


async def _record_batch(sid: str, rt: Runtime, tracks: list[build.Cand], values: dict[str, float]) -> None:
    from app import listen

    await _save(sid, rt)
    try:  # its own transaction after the state's: a failure here never costs the wave its answer or its state
        async with session_scope() as s:
            await save_items(s, sid, rt.user_id, tracks, values)
    except Exception:
        log.exception("wave %s: handed out tracks not recorded", sid)
    # The browser prefetches AAC or the original according to its data saver setting.
    if not rt.browser:
        listen.warm_light([f"nd:{c.nd_song_id}" if c.nd_song_id else c.track.ref for c in tracks
                           if c.nd_song_id or c.track.source != "nd"])


async def save_items(s: AsyncSession, sid: str, user_id: int, tracks: list[build.Cand],
                     values: dict[str, float], now: datetime | None = None) -> None:
    """What the wave handed out into `wave_items` (INSIGHTS.md 6.4): a track new to the session gets the next
    position; one handed out again (it went back to the pool, or the client still has it queued) counts once more,
    with its latest score, closeness and value."""
    if not tracks:
        return
    now = now or utcnow()
    refs = [c.track.ref for c in tracks]
    have = set((await s.execute(select(WaveItem.ref).where(WaveItem.session_id == sid,
                                                          WaveItem.ref.in_(refs)))).scalars())
    nxt = (await s.execute(select(func.coalesce(func.max(WaveItem.position) + 1, 0))
                           .where(WaveItem.session_id == sid))).scalar_one()
    rows = []
    for c in tracks:
        ref = c.track.ref
        rows.append(dict(session_id=sid, user_id=user_id, first_handed_at=now, last_handed_at=now, handed_count=1,
                         position=-1 if ref in have else nxt, ref=ref, nd_song_id=c.nd_song_id, key=c.key,
                         artist=(c.track.artist or "")[:256], title=(c.track.title or "")[:256],
                         generator=top_generator(c)[:32], gens=dict(c.gens), familiar=c.familiar,
                         score=c.score, sim=c.sim, value=values.get(ref)))
        if ref not in have:
            have.add(ref)
            nxt += 1
    q = sqlite_insert(WaveItem).values(rows)
    await s.execute(q.on_conflict_do_update(index_elements=["session_id", "ref"], set_={
        "handed_count": WaveItem.handed_count + 1, "last_handed_at": q.excluded.last_handed_at,
        "score": q.excluded.score, "sim": q.excluded.sim, "value": q.excluded.value}))


async def settle(sid: str) -> None:
    """Waits for the session's background sources (tests)."""
    rt = _rt.get(sid)
    while rt is not None and rt.tasks:
        tasks = list(rt.tasks)
        await asyncio.gather(*tasks, return_exceptions=True)
        # gather() can finish synchronously for done tasks, before their discard callbacks run.
        # Remove this completed snapshot ourselves; tasks spawned while awaiting remain tracked.
        rt.tasks.difference_update(tasks)


async def reset() -> None:
    """Forget the sessions in memory and stop their tasks (shutdown, tests): they load from the database again."""
    for rt in _rt.values():
        for t in rt.tasks:
            t.cancel()
    _rt.clear()
    for draft in _prepared.values():
        draft.discard()
    _prepared.clear()


def generator_title(name: str) -> str:
    return TITLES.get(name) or build.GENERATOR_TITLES.get(name, name)


def top_generator(c: build.Cand) -> str:
    w = weights()
    return max(c.gens, key=lambda g: w.get(g, 0.5) / math.log2(c.gens[g] + 2)) if c.gens else "seed"


__all__ = ["BATCH", "Batch", "WaveError", "generator_title", "next_batch", "reset", "settle", "start"]
