"""Recent releases for the browser's Home page and bounded nightly audio warming."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.catalog.cache import cache_get, cache_set
from app.catalog.models import CatalogAlbum, CatalogArtist, CatalogTrack
from app.config import get_settings
from app.db import session_scope
from app.favorites import snapshot
from app.matching.normalize import fingerprint
from app.mixes.taste import artist_key
from app.models import Dislike, Import, ImportCollection, ImportItem, Track, User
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


async def _artists(user_id: int) -> list[tuple[CatalogArtist, int]]:
    from app.api.medialib import load_liked

    async with session_scope() as s:
        user = await s.get(User, user_id)
        library_likes = None
        if user:
            try:
                library_likes = await load_liked(user, s)
            except Exception:
                log.info("new releases: using saved favorites for %s", user_id, exc_info=True)
        favorites = list((await snapshot(s, user_id)).values())
        liked_tracks = [f for f in favorites if f.liked and f.target_type == "track"]
        songs = {f.nd_id for f in liked_tracks if f.nd_id}
        refs = {f.ref[3:] for f in liked_tracks if f.ref and f.ref.startswith("dz:")}
        rows = (await s.execute(select(Track.nd_song_id, Track.deezer_track_id, Track.artist).where(
            Track.nd_song_id.in_(songs) | Track.deezer_track_id.in_(refs)).order_by(Track.id))).all()
        dislikes = list(await s.scalars(select(Dislike).where(
            Dislike.user_id == user_id, Dislike.artist_ref.is_not(None)
        )))
        imported = (await s.execute(
            select(ImportItem, Track.nd_song_id)
            .join(Import, Import.id == ImportItem.import_id)
            .join(ImportCollection, ImportCollection.id == ImportItem.collection_id)
            .outerjoin(Track, Track.id == ImportItem.track_id)
            .where(Import.user_id == user_id, Import.source == "yandex", Import.started_at.is_not(None),
                   ImportCollection.kind == "likes", ImportCollection.selected.is_(True),
                   ImportItem.status != "skipped")
            .order_by(Import.id.desc(), ImportItem.position)
        )).all()
        added = list(await s.scalars(select(Track.artist).where(Track.added_by == user_id)))
    song_names = {song: name for song, _, name in rows if song}
    ref_names = {f"dz:{ref}": name for _, ref, name in rows if ref}
    disliked_refs = {d.artist_ref for d in dislikes}
    disliked_names = {artist_key(d.artist) for d in dislikes if d.artist}
    signals: list[tuple[str, str | None, str | None, str]] = []
    refs_by_name: dict[str, set[str]] = {}
    library_artists: dict[str, str] = {}

    def signal(name: str | None, ref: str | None, kind: str, nd_id: str | None = None) -> None:
        key = artist_key(name)
        if key in disliked_names or (ref and ref in disliked_refs) or (nd_id and f"nd:{nd_id}" in disliked_refs):
            return
        ref = ref if ref and ref.startswith("dz:") else None
        if key and ref:
            refs_by_name.setdefault(key, set()).add(ref)
        if key and nd_id:
            library_artists.setdefault(key, nd_id)
        if ref or key:
            signals.append((key, name, ref, kind))

    counted_refs: set[str] = set()
    counted_songs: set[str] = set()
    counted_names: set[str] = set()
    unliked_refs = {f.ref for f in favorites if not f.liked and f.target_type == "track" and f.ref}
    unliked_songs = {f.nd_id for f in favorites if not f.liked and f.target_type == "track" and f.nd_id}

    for favorite in sorted(favorites, key=lambda favorite: favorite.since or datetime.min, reverse=True):
        if not favorite.liked:
            continue
        data = favorite.data or {}
        if favorite.target_type == "artist":
            signal(data.get("name"), favorite.ref, "artist", getattr(favorite, "nd_id", None))
        elif favorite.target_type == "track" and library_likes is None:
            name = data.get("artist") or song_names.get(favorite.nd_id) or ref_names.get(favorite.ref)
            signal(name, data.get("artist_ref"), "liked")
            if favorite.ref:
                counted_refs.add(favorite.ref)
            if favorite.nd_id:
                counted_songs.add(favorite.nd_id)
            if name and data.get("title"):
                counted_names.add(fingerprint(name, data["title"]))
    if library_likes is not None:
        for song in library_likes.songs:
            signal(song.artist, song.artist_ref, "liked", song.nd_artist_id)
            if song.artist:
                counted_refs.add(song.ref)
                if song.nd_song_id:
                    counted_songs.add(song.nd_song_id)
                if song.title:
                    counted_names.add(fingerprint(song.artist, song.title))
        for artist in library_likes.artists:
            signal(artist.name, None, "artist", artist.id)
    import_ids: set[str] = set()
    for item, nd_id in imported:
        raw = item.raw_json or {}
        name, title = raw.get("artist"), raw.get("title")
        key = fingerprint(name, title) if name and title else None
        if (item.external_id in import_ids or item.ref in unliked_refs or nd_id in unliked_songs
                or item.ref in counted_refs or nd_id in counted_songs or key in counted_names):
            continue
        import_ids.add(item.external_id)
        if key:
            counted_names.add(key)
        signal(name, raw.get("artist_ref"), "liked")
    for artist in added:
        signal(artist, None, "added")

    names: dict[str, str] = {}
    counts: Counter[str] = Counter()
    additions: Counter[str] = Counter()
    liked_artists: set[str] = set()
    for key, name, ref, kind in signals:
        known = refs_by_name.get(key, set())
        identity = ref or (next(iter(known)) if len(known) == 1 else key)
        counts[identity] += int(kind == "liked")
        if kind == "added":
            additions[identity] += 1
        elif kind == "artist":
            liked_artists.add(identity)
        if name:
            names.setdefault(identity, name)
    ranked = sorted(counts, key=lambda key: (counts[key], key in liked_artists, additions[key]), reverse=True)

    result: list[tuple[CatalogArtist, int]] = []
    seen_refs: set[str] = set()
    for key in ranked[:ARTIST_LIMIT * 2]:
        ref = key if key.startswith("dz:") else None
        if ref is None and svc.deezer and key in names:
            try:
                found = await svc.deezer.search(names[key], kinds=("artist",), limit=5)
                ref = next((a.ref for a in found.artists if artist_key(a.name) == key), None)
            except Exception:
                log.info("new releases: artist lookup failed for %s", names[key], exc_info=True)
        if ref in disliked_refs or ref in seen_refs:
            continue
        name = names.get(key, "")
        if ref:
            artist = CatalogArtist(ref=ref, source="dz", id=ref[3:], name=name)
        elif name:
            nd_id = library_artists.get(key)
            artist = CatalogArtist(ref=f"nd:{nd_id}" if nd_id else f"name:{key}", source="nd",
                                   id=nd_id or key, name=name)
        else:
            continue
        if artist.ref not in seen_refs:
            seen_refs.add(artist.ref)
            result.append((artist, counts[key]))
        if len(result) == ARTIST_LIMIT:
            break
    return result


async def _personal(user_id: int, fresh: bool) -> dict:
    slots = asyncio.Semaphore(3)

    async def artist_albums(artist: CatalogArtist) -> tuple[CatalogArtist | None, list[CatalogAlbum]]:
        if artist.source != "dz" or svc.deezer is None:
            return artist, []
        async with slots:
            try:
                artist = await svc.deezer.get_artist(artist.id)
                return artist, await svc.deezer.recent_artist_releases(artist.id, fresh=fresh)
            except Exception:
                log.info("new releases: discography unavailable for %s", artist.ref, exc_info=True)
                return artist if artist.name else None, []

    ranked = await _artists(user_id)
    batches = await asyncio.gather(*(artist_albums(artist) for artist, _ in ranked))
    artists = [artist.model_dump(mode="json") for artist, _ in batches if artist]
    counts = {artist.ref: count for (artist, _), (_, count) in zip(batches, ranked, strict=True) if artist}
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
    return {"artists": artists, "counts": counts, "albums": [a.model_dump(mode="json") for a in releases]}


async def _feed(key: str, refresh: bool, produce: Callable[[bool], Awaitable[dict | None]]) -> dict | None:
    data = await cache_get(key)
    now = datetime.now(UTC)
    manual = datetime.fromisoformat(data["manual_at"]) if data and data.get("manual_at") else None
    if data is not None and (not refresh or (manual and now - manual < timedelta(minutes=1))):
        return data
    updated = await produce(refresh)
    if updated is None:
        return data
    checked_at = datetime.now(UTC).isoformat()
    updated.update(checked_at=checked_at, manual_at=checked_at if refresh else None)
    await cache_set(key, updated, CACHE_TTL)
    return updated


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


async def editorial_tracks(*, refresh: bool = False) -> list[CatalogTrack]:
    if svc.deezer is None:
        return []
    async def produce(fresh: bool) -> dict | None:
        try:
            albums = await svc.deezer.editorial_releases(fresh=fresh)
        except Exception:
            log.info("new releases: editorial unavailable", exc_info=True)
            albums = []
        albums = [a for a in albums if not a.release_date or recent_releases([a])]
        tracks = await _tracks(albums, TRACK_LIMIT)
        if not tracks:
            try:
                # The editorial feed can be empty in some regions. Use dated records from the public chart.
                chart = await svc.deezer.chart_tracks(limit=25, fresh=fresh)
                albums = {t.album_ref: CatalogAlbum(ref=t.album_ref, id=t.album_ref[3:], source="dz",
                                                  title=t.album_title or t.title, artist=t.artist)
                          for t in chart if t.album_ref and t.album_ref.startswith("dz:")}
                tracks = await _tracks(list(albums.values()), TRACK_LIMIT)
            except Exception:
                log.info("new releases: chart fallback unavailable", exc_info=True)
                return None
        return {"tracks": [t.model_dump(mode="json") for t in tracks]}

    async with _editorial_lock:
        data = await _feed("releases:editorial:v2", refresh, produce)
    return [CatalogTrack.model_validate(t) for t in (data or {}).get("tracks", [])]


async def personal_releases(user_id: int, *, refresh: bool = False) -> tuple[
    list[CatalogArtist], list[CatalogAlbum], dict[str, int], datetime
]:
    async with _personal_locks.setdefault(user_id, asyncio.Lock()):
        data = await _feed(f"releases:personal:v5:{user_id}", refresh, lambda fresh: _personal(user_id, fresh))
    assert data is not None
    artists = [CatalogArtist.model_validate(a) for a in data["artists"]]
    albums = [CatalogAlbum.model_validate(a) for a in data["albums"]]
    recent = {a.ref for a in recent_releases(albums)}
    return artists, [a for a in albums if a.ref in recent], data["counts"], datetime.fromisoformat(data["checked_at"])


async def warm_nightly() -> None:
    from app import listen

    async with session_scope() as s:
        user_ids = list(await s.scalars(select(User.id).order_by(User.last_seen_at.desc(), User.id)))
    refs: dict[str, None] = {}
    for user_id in user_ids:
        if len(refs) >= NIGHTLY_TRACK_LIMIT - 3:
            break
        _, albums, _, _ = await personal_releases(user_id)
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
