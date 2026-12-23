"""Unified search: library + catalog (Deezer, fallback hitmoz), and raw provider search."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from app import listen, lyrics_search
from app.api.library import track_out
from app.api.schemas import (
    ProviderSearchOut,
    SearchHistoryIn,
    SearchHistoryOut,
    SearchOut,
    SearchTracksOut,
)
from app.auth import current_user
from app.catalog.hitmoz_catalog import track_from_candidate
from app.catalog.models import PREVIEW_DURATION_S, CatalogTrack, SearchResults
from app.config import get_settings
from app.db import get_session
from app.events import bus
from app.library.owned import annotate_albums, annotate_tracks
from app.matching.normalize import has_cyrillic
from app.matching.select import rank_candidates
from app.models import SearchHistory, Track, User, utcnow
from app.providers.base import TrackQuery
from app.search_names import alternatives, exact_name, name_score, primary_query, words
from app.services import svc

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/search", tags=["search"])

ROW_LIMIT = 12  # artists and albums: one horizontal row each
TRACK_PAGE = 25  # tracks: the first page, then more as the list is scrolled (GET /api/search/tracks)
HISTORY_LIMIT = 30
SEARCH_TIMEOUT_S = 6.0


def _recent_queries(user_id: int):
    return select(SearchHistory).where(SearchHistory.user_id == user_id).order_by(
        SearchHistory.searched_at.desc(), SearchHistory.query_key
    ).limit(HISTORY_LIMIT)


@router.get("/history", response_model=SearchHistoryOut)
async def search_history(response: Response, user: User = Depends(current_user),
                         s: AsyncSession = Depends(get_session, scope="function")):
    response.headers["Cache-Control"] = "no-store"
    rows = (await s.execute(_recent_queries(user.id))).scalars()
    return SearchHistoryOut(queries=[row.query for row in rows])


@router.post("/history", response_model=dict[str, bool])
async def remember_search(body: SearchHistoryIn, user: User = Depends(current_user),
                          s: AsyncSession = Depends(get_session, scope="function")):
    # Start with a write: concurrent devices serialize their upsert and pruning in SQLite.
    stmt = insert(SearchHistory).values(
        user_id=user.id, query_key=body.query.casefold(), query=body.query, searched_at=utcnow()
    )
    await s.execute(stmt.on_conflict_do_update(
        index_elements=[SearchHistory.user_id, SearchHistory.query_key],
        set_={"query": stmt.excluded.query, "searched_at": stmt.excluded.searched_at},
    ))
    keep = _recent_queries(user.id).with_only_columns(SearchHistory.query_key)
    await s.execute(delete(SearchHistory).where(
        SearchHistory.user_id == user.id, SearchHistory.query_key.not_in(keep)
    ))
    await s.commit()
    bus.publish(user.id, "search_history", {})
    return {"ok": True}


@router.delete("/history", response_model=dict[str, bool])
async def clear_search_history(user: User = Depends(current_user),
                               s: AsyncSession = Depends(get_session, scope="function")):
    await s.execute(delete(SearchHistory).where(SearchHistory.user_id == user.id))
    await s.commit()
    bus.publish(user.id, "search_history", {})
    return {"ok": True}


async def search_library(s: AsyncSession, q: str, limit: int = 20) -> list[Track]:
    if not q:
        return []
    eligible = or_(Track.duration_s.is_(None), Track.duration_s != PREVIEW_DURATION_S)
    rows = (
        await s.execute(
            select(Track).where(eligible)
            .where(or_(*(field.icontains(q, autoescape=True) for field in (Track.title, Track.artist, Track.album))))
            .limit(limit)
        )
    ).scalars().all()
    query = words(q)
    if rows:
        return sorted(rows, key=lambda t: -name_score(query, t.title, t.artist, t.album or ""))
    if not query:
        return []
    fields = select(Track.id, Track.title, Track.artist, Track.album).where(eligible)
    metadata = (await s.execute(fields)).all()

    def rank() -> list[int]:
        scores = [(score, track_id) for track_id, title, artist, album in metadata
                  if (score := name_score(query, title, artist, album or "")) >= 0.72]
        return [track_id for _, track_id in sorted(scores, key=lambda row: (-row[0], row[1]))[:limit]]

    ids = await asyncio.to_thread(rank)
    if not ids:
        return []
    found = {track.id: track for track in (await s.scalars(select(Track).where(Track.id.in_(ids))))}
    return [found[track_id] for track_id in ids if track_id in found]


async def _rank_catalog(q: str, primary: str, res: SearchResults) -> None:
    query = words(q)

    def track_score(track: CatalogTrack) -> float:
        return name_score(query, track.title, track.artist, *track.artists)

    if query and not (
        any(track_score(t) >= 0.9 for t in res.tracks) or any(name_score(query, a.name) >= 0.9 for a in res.artists)
        or any(exact_name(query, a.title, a.artist) for a in res.albums)
    ):
        variants = [v for v in alternatives(q) if v.casefold() != primary.casefold()]
        # A short artist name can hide a valid title in the catalog. Rank against the full query below.
        tokens = q.split()
        if len(tokens) >= 3 and len(tokens[0]) <= 3:
            variants.insert(0, " ".join(tokens[1:]))
        variants = list(dict.fromkeys(variants))[:2]

        async def suggest(variant: str) -> SearchResults:
            if svc.deezer is None:
                return SearchResults()
            try:
                async with asyncio.timeout(2):
                    return await svc.deezer.search(variant, kinds=("artist", "track"), limit=ROW_LIMIT)
            except Exception:
                return SearchResults()

        async def hitmoz() -> SearchResults:
            if not has_cyrillic(q) or "hitmoz" not in get_settings().cfg.sources.ru:
                return SearchResults()
            provider = svc.providers.get("hitmoz")
            catalog = svc.hitmoz_catalog
            try:
                async with asyncio.timeout(2):
                    artists, tracks = await asyncio.gather(
                        catalog.search_artists(primary) if catalog else asyncio.sleep(0, result=[]),
                        provider.search(TrackQuery(artist=primary, title=""), limit=ROW_LIMIT)
                        if provider else asyncio.sleep(0, result=[]),
                        return_exceptions=True,
                    )
                return SearchResults(artists=[] if isinstance(artists, BaseException) else artists,
                                     tracks=[] if isinstance(tracks, BaseException) else
                                     [track_from_candidate(c) for c in tracks])
            except TimeoutError:
                return SearchResults()

        for result in await asyncio.gather(*(suggest(v) for v in variants), hitmoz()):
            res.artists.extend(a for a in result.artists if name_score(query, a.name) >= 0.72)
            res.tracks.extend(t for t in result.tracks if track_score(t) >= 0.72)
    res.artists = sorted({a.ref: a for a in res.artists}.values(),
                         key=lambda a: -name_score(query, a.name))[:ROW_LIMIT]
    res.tracks = sorted(_unique(res.tracks), key=lambda t: -track_score(t))


@router.get("", response_model=SearchOut)
async def search(q: str = Query(min_length=1, max_length=512), user: User = Depends(current_user),
                 s: AsyncSession = Depends(get_session, scope="function")):
    q = q.strip()
    out = SearchOut()
    if not q:
        return out
    primary = primary_query(q)
    res: SearchResults | None = None
    if svc.deezer is not None:
        # Keep successful sections when another endpoint stalls or fails.
        library, sections = await asyncio.gather(
            search_library(s, q),
            asyncio.gather(
                asyncio.wait_for(svc.deezer.search(primary, kinds=("artist",), limit=ROW_LIMIT), SEARCH_TIMEOUT_S),
                asyncio.wait_for(svc.deezer.search(primary, kinds=("album",), limit=ROW_LIMIT), SEARCH_TIMEOUT_S),
                asyncio.wait_for(svc.deezer.search_track_page(primary, 0, TRACK_PAGE), SEARCH_TIMEOUT_S),
                return_exceptions=True,
            ),
        )
        artists, albums, page = sections
        if any(isinstance(section, asyncio.CancelledError) for section in sections):
            raise asyncio.CancelledError
        errors = [section for section in sections if isinstance(section, BaseException)]
        if errors:
            log.warning("deezer search incomplete: %r", errors)
            out.errors.append("Каталог Deezer недоступен" if len(errors) == 3 else "Загрузилась только часть каталога Deezer")
        res = SearchResults()
        if not isinstance(artists, BaseException):
            res.artists = artists.artists
        if not isinstance(albums, BaseException):
            res.albums = albums.albums
        if not isinstance(page, BaseException):
            res.tracks, out.tracks_next = page
    else:
        library = await search_library(s, q)
    out.library = [track_out(t) for t in library]
    res = res or SearchResults()
    res.tracks = [t for t in res.tracks if t.duration_s != PREVIEW_DURATION_S]
    await _rank_catalog(q, primary, res)
    out.artists = res.artists
    out.albums = await annotate_albums(s, res.albums, user.id)
    out.tracks = await annotate_tracks(s, res.tracks, user.id)
    query = words(q)
    out.lyrics_fallback = len(q) <= 240 and len(query) >= 2 and not (
        any(exact_name(query, t.title, t.artist) for t in library)
        or any(exact_name(query, t.title, t.artist, *t.artists) for t in res.tracks)
        or any(exact_name(query, a.title, a.artist) for a in res.albums)
        or any(exact_name(query, a.name) for a in res.artists)
    )
    return out


@router.get("/lyrics")
async def search_lyrics(q: str = Query(min_length=3, max_length=240), user: User = Depends(current_user)):
    """Stream playable catalog matches and artist/title pairs found by lyric fragment."""
    async def stream():
        if len(words(q)) < 2:
            yield {"event": "done", "data": "{}"}
            return
        async for event, data in lyrics_search.search(q.strip(), user.id):
            yield {"event": event, "data": json.dumps(data, ensure_ascii=False)}

    return EventSourceResponse(stream(), headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _unique(tracks: list[CatalogTrack]) -> list[CatalogTrack]:
    """Deezer may list a track twice; the PWA keys rows by ref."""
    seen: set[str] = set()
    return [t for t in tracks if t.duration_s != PREVIEW_DURATION_S and not (t.ref in seen or seen.add(t.ref))]


@router.get("/tracks", response_model=SearchTracksOut)
async def search_tracks(q: str = Query(min_length=1, max_length=512), offset: int = Query(0, ge=0),
                        limit: int = Query(TRACK_PAGE, ge=1, le=100), user: User = Depends(current_user),
                        s: AsyncSession = Depends(get_session, scope="function")):
    """More catalog tracks for `/api/search` (Deezer only: the hitmoz fallback has no pages)."""
    if svc.deezer is None:
        return SearchTracksOut()
    try:
        async with asyncio.timeout(SEARCH_TIMEOUT_S):
            tracks, nxt = await svc.deezer.search_track_page(primary_query(q), offset, limit)
    except Exception as e:
        log.warning("deezer search page failed: %r", e)
        raise HTTPException(502, "Каталог Deezer недоступен") from e
    return SearchTracksOut(tracks=await annotate_tracks(s, _unique(tracks), user.id), next_offset=nxt)


@router.get("/providers", response_model=ProviderSearchOut)
async def search_providers(q: str = Query(min_length=1), provider: str | None = None,
                           group: Literal["sources", "reuploads", "sites", "youtube"] | None = None,
                           user: User = Depends(current_user)):
    """Raw downloadable files. "Artist - Title" is split for ranking; otherwise results keep provider order.
    `group`: only the regular sources, or only re-uploads by small channels (slower: SoundCloud takes seconds).
    Each file can then be listened to and downloaded by its ref "file:<provider>:<provider_id>" (`app.listen`)."""
    artist, _, title = q.partition(" - ")
    tq = TrackQuery(artist=artist.strip() if title else q.strip(), title=title.strip() if title else "")
    reuploads = {p.name for p in svc.reupload_providers()}
    configured = get_settings().cfg.sources.configured_providers
    # Soulseek only when asked by name: a search there takes seconds, its files are for downloads
    names = [provider] if provider else [
        n for n in configured
        if n != "soulseek" and (group is None or (n in reuploads) == (group == "reuploads"))
    ]
    # Split the regular group for progressive rendering. Never re-enable a disabled provider.
    if not provider and group in ("sites", "youtube"):
        names = [name for name in names if (name == "ytdlp") == (group == "youtube")]
    out = ProviderSearchOut()

    async def one(name: str):
        p = svc.providers.get(name)
        if p is None:
            return []
        try:
            raw = await p.search(TrackQuery(artist=tq.artist, title=tq.title or ""), limit=15)
        except Exception as e:
            out.errors.append(f"{name}: {e}")
            return []
        raw = [c for c in raw if c.duration_s != PREVIEW_DURATION_S]
        if title:
            ranked = rank_candidates(tq, raw, get_settings().cfg.matching)
            return ranked or raw
        return raw

    for lst in await asyncio.gather(*(one(n) for n in names)):
        out.candidates.extend(lst)
    await listen.remember_files(out.candidates)
    return out
