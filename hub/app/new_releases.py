"""Recent releases for the browser's Home page and bounded nightly audio warming."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.catalog.cache import cached
from app.catalog.models import CatalogAlbum, CatalogArtist, CatalogTrack
from app.config import get_settings
from app.db import session_scope
from app.favorites import snapshot
from app.matching.normalize import fingerprint
from app.mixes.taste import artist_key
from app.models import Dislike, Track, User
from app.services import svc

log = logging.getLogger(__name__)
RECENT_DAYS = 30
ARTIST_LIMIT = 20
RELEASE_LIMIT = 20
TRACK_LIMIT = 8
CACHE_TTL = 2 * 3600
NIGHTLY_TRACK_LIMIT = 24
_editorial_lock = asyncio.Lock()
_personal_locks: dict[int, asyncio.Lock] = {}


def recent_releases(albums: list[CatalogAlbum], today: date | None = None) -> list[CatalogAlbum]:
    today = today or datetime.now(ZoneInfo(get_settings().timezone)).date()
    start = today - timedelta(days=RECENT_DAYS - 1)
    return sorted(
        (a for a in albums if a.release_date and start <= a.release_date <= today and a.record_type != "compile"),
        key=lambda a: a.release_date,
        reverse=True,
    )


async def _artists(user_id: int) -> list[str]:
    if svc.deezer is None:
        return []
    async with session_scope() as s:
        favorites = list((await snapshot(s, user_id)).values())
        liked_tracks = [f for f in favorites if f.liked and f.target_type == "track"]
        songs = {f.nd_id for f in liked_tracks if f.nd_id}
        refs = {f.ref[3:] for f in liked_tracks if f.ref and f.ref.startswith("dz:")}
        rows = (await s.execute(select(Track.nd_song_id, Track.deezer_track_id, Track.artist).where(
            Track.nd_song_id.in_(songs) | Track.deezer_track_id.in_(refs)).order_by(Track.id))).all()
        dislikes = list(await s.scalars(select(Dislike).where(
            Dislike.user_id == user_id, Dislike.artist_ref.is_not(None)
        )))
    song_names = {song: name for song, _, name in rows if song}
    ref_names = {f"dz:{ref}": name for _, ref, name in rows if ref}
    disliked_refs = {d.artist_ref for d in dislikes}
    disliked_names = {artist_key(d.artist) for d in dislikes if d.artist}
    signals: list[tuple[str, str | None, str | None, bool]] = []
    refs_by_name: dict[str, set[str]] = {}
    for favorite in sorted(favorites, key=lambda favorite: favorite.since or datetime.min, reverse=True):
        if not favorite.liked:
            continue
        data = favorite.data or {}
        if favorite.target_type == "artist":
            name, ref = data.get("name"), favorite.ref
        elif favorite.target_type == "track":
            name = data.get("artist") or song_names.get(favorite.nd_id) or ref_names.get(favorite.ref)
            ref = data.get("artist_ref")
        else:
            continue
        key = artist_key(name)
        if key in disliked_names or (ref and ref in disliked_refs):
            continue
        ref = ref if ref and ref.startswith("dz:") else None
        if key and ref:
            refs_by_name.setdefault(key, set()).add(ref)
        if ref or key:
            signals.append((key, name, ref, favorite.target_type == "artist"))

    names: dict[str, str] = {}
    counts: Counter[str] = Counter()
    liked_artists: set[str] = set()
    for key, name, ref, artist_liked in signals:
        known = refs_by_name.get(key, set())
        identity = ref or (next(iter(known)) if len(known) == 1 else key)
        counts[identity] += int(not artist_liked)
        if artist_liked:
            liked_artists.add(identity)
        if name:
            names.setdefault(identity, name)
    ranked = sorted(counts, key=lambda key: (counts[key], key in liked_artists), reverse=True)

    result: list[str] = []
    for key in ranked[:ARTIST_LIMIT * 2]:
        ref = key if key.startswith("dz:") else None
        if ref is None and key in names:
            try:
                found = await svc.deezer.search(names[key], kinds=("artist",), limit=5)
                ref = next((a.ref for a in found.artists if artist_key(a.name) == key), None)
            except Exception:
                log.info("new releases: artist lookup failed for %s", names[key], exc_info=True)
        if ref and ref not in disliked_refs and ref not in result:
            result.append(ref)
            if len(result) == ARTIST_LIMIT:
                break
    return result


async def _personal(user_id: int) -> dict:
    if svc.deezer is None:
        return {"artists": [], "albums": []}
    slots = asyncio.Semaphore(3)

    async def artist_albums(ref: str) -> tuple[CatalogArtist | None, list[CatalogAlbum]]:
        async with slots:
            artist = None
            try:
                artist = await svc.deezer.get_artist(ref[3:])
                return artist, await svc.deezer.recent_artist_releases(ref[3:])
            except Exception:
                log.info("new releases: discography unavailable for %s", ref, exc_info=True)
                return artist, []

    batches = await asyncio.gather(*(artist_albums(ref) for ref in await _artists(user_id)))
    artists = [artist.model_dump(mode="json") for artist, _ in batches if artist]
    albums = {album.ref: album for _, batch in batches for album in batch}
    ordered = recent_releases(list(albums.values()))
    first_by_artist: dict[str, CatalogAlbum] = {}
    extra = []
    for album in ordered:
        key = album.artist_ref or artist_key(album.artist)
        if key in first_by_artist:
            extra.append(album)
        else:
            first_by_artist[key] = album
    releases = [*first_by_artist.values(), *extra][:RELEASE_LIMIT]
    return {"artists": artists, "albums": [a.model_dump(mode="json") for a in releases]}


async def _tracks(albums: list[CatalogAlbum], limit: int) -> list[CatalogTrack]:
    if svc.deezer is None:
        return []
    tracks = []
    seen = set()
    for summary in albums:
        try:
            album = await svc.deezer.get_album(summary.id)
        except Exception:
            log.info("new releases: album unavailable for %s", summary.ref, exc_info=True)
            continue
        if not recent_releases([album]):
            continue
        for track in album.tracks or []:
            key = fingerprint(track.artist, track.title)
            if key not in seen:
                seen.add(key)
                tracks.append(track.model_copy(update={"release_date": album.release_date}))
                break
        if len(tracks) >= limit:
            break
    return tracks


async def editorial_tracks() -> list[CatalogTrack]:
    if svc.deezer is None:
        return []
    async def produce() -> list[dict] | None:
        try:
            albums = await svc.deezer.editorial_releases()
        except Exception:
            log.info("new releases: editorial unavailable", exc_info=True)
            albums = []
        albums = [a for a in albums if not a.release_date or recent_releases([a])]
        tracks = await _tracks(albums, TRACK_LIMIT)
        if not tracks:
            try:
                # The editorial feed can be empty in some regions. Use dated records from the public chart.
                chart = await svc.deezer.chart_tracks(limit=25)
                albums = {t.album_ref: CatalogAlbum(ref=t.album_ref, id=t.album_ref[3:], source="dz",
                                                  title=t.album_title or t.title, artist=t.artist)
                          for t in chart if t.album_ref and t.album_ref.startswith("dz:")}
                tracks = await _tracks(list(albums.values()), TRACK_LIMIT)
            except Exception:
                log.info("new releases: chart fallback unavailable", exc_info=True)
                return None
        return [t.model_dump(mode="json") for t in tracks]

    async with _editorial_lock:
        data = await cached("releases:editorial", CACHE_TTL, produce)
    return [CatalogTrack.model_validate(t) for t in data or []]


async def personal_releases(user_id: int) -> tuple[list[CatalogArtist], list[CatalogAlbum]]:
    async with _personal_locks.setdefault(user_id, asyncio.Lock()):
        data = await cached(f"releases:personal:v2:{user_id}", CACHE_TTL, lambda: _personal(user_id))
    artists = [CatalogArtist.model_validate(a) for a in data["artists"]]
    albums = [CatalogAlbum.model_validate(a) for a in data["albums"]]
    recent = {a.ref for a in recent_releases(albums)}
    return artists, [a for a in albums if a.ref in recent]


async def warm_nightly() -> None:
    from app import listen

    async with session_scope() as s:
        user_ids = list(await s.scalars(select(User.id).order_by(User.last_seen_at.desc(), User.id)))
    refs: dict[str, None] = {}
    for user_id in user_ids:
        if len(refs) >= NIGHTLY_TRACK_LIMIT - 3:
            break
        _, albums = await personal_releases(user_id)
        tracks = await _tracks(albums, 5)
        refs.update(dict.fromkeys(t.ref for t in tracks))
    refs = dict.fromkeys(list(refs)[:NIGHTLY_TRACK_LIMIT - 3])
    refs.update(dict.fromkeys(t.ref for t in (await editorial_tracks())[:3]))
    for ref in refs:
        try:
            choice = await listen.choose(ref, background=True)
            await listen.load_light_ahead(choice, listen.MOBILE_AAC)
        except Exception:
            log.info("new releases: could not warm %s", ref, exc_info=True)


async def nightly_loop() -> None:
    zone = ZoneInfo(get_settings().timezone)
    while True:
        now = datetime.now(zone)
        next_run = now.replace(hour=4, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        await asyncio.sleep(next_run.timestamp() - now.timestamp())
        try:
            async with asyncio.timeout(20 * 60):
                await warm_nightly()
        except Exception:
            log.exception("nightly new releases refresh failed")
