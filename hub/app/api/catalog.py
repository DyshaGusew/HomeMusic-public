"""Spotify-like artist and album pages with library ownership (FR-4)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import AlbumOut, ArtistPageOut, ArtistTracksOut, NewReleasesOut
from app.auth import current_user
from app.catalog.models import PREVIEW_DURATION_S, ArtistPage, CatalogAlbum, CatalogTrack, split_ref
from app.db import get_session
from app.library.owned import annotate_albums, annotate_tracks
from app.mixes.taste import artist_key
from app.models import User
from app.new_releases import editorial_tracks, personal_releases, recent_releases
from app.services import svc

router = APIRouter(prefix="/api/catalog", tags=["catalog"])


def _split(ref: str) -> tuple[str, str]:
    try:
        return split_ref(ref)
    except ValueError as e:
        raise HTTPException(400, "Неверная ссылка на каталог") from e


async def get_artist_page(ref: str) -> ArtistPage:
    src, id_ = _split(ref)
    try:
        if src == "dz" and svc.deezer:
            return await svc.deezer.get_artist_page(id_)
        if src == "hm" and svc.hitmoz_catalog:
            return await svc.hitmoz_catalog.get_artist(id_)
    except HTTPException:
        raise
    except Exception as e:
        if type(e).__name__ == "CatalogNotFound":
            raise HTTPException(404, "Исполнитель не найден") from e
        raise HTTPException(502, f"Каталог недоступен: {e}") from e
    raise HTTPException(404, "Исполнитель не найден")


async def get_album(ref: str) -> CatalogAlbum:
    src, id_ = _split(ref)
    try:
        if src == "dz" and svc.deezer:
            return await svc.deezer.get_album(id_)
        if src == "hm" and svc.hitmoz_catalog:
            return await svc.hitmoz_catalog.get_album(id_)
    except Exception as e:
        if type(e).__name__ == "CatalogNotFound":
            raise HTTPException(404, "Альбом не найден") from e
        raise HTTPException(502, f"Каталог недоступен: {e}") from e
    raise HTTPException(404, "Альбом не найден")


def _distinct(tracks: list[CatalogTrack]) -> list[CatalogTrack]:
    seen = set()
    result = []
    for track in tracks:
        if track.duration_s == PREVIEW_DURATION_S or track.ref in seen or (track.isrc and track.isrc in seen):
            continue
        seen.add(track.ref)
        if track.isrc:
            seen.add(track.isrc)
        result.append(track)
    return result


async def _more_tracks(page: ArtistPage, cursor: str) -> tuple[list[CatalogTrack], str | None]:
    kind, raw = cursor.split(":")
    offset = int(raw)
    artist = page.artist
    if kind == "hm" and artist.source == "hm" and svc.hitmoz_catalog:
        return await svc.hitmoz_catalog.more_artist_tracks(artist.id, offset)
    if artist.source != "dz" or not svc.deezer:
        raise HTTPException(400, "Неверная страница исполнителя")
    if kind == "rank":
        tracks, nxt = await svc.deezer.ranked_artist_tracks(artist, offset)
        return tracks, f"rank:{nxt}" if nxt is not None else ("album:0" if page.albums else None)
    if kind != "album":
        raise HTTPException(400, "Неверная страница исполнителя")
    albums = page.albums[offset:offset + 4]
    releases = await asyncio.gather(*(svc.deezer.get_album(a.id) for a in albums))
    tracks = [t for release in releases for t in release.tracks or []
              if t.artist_ref == artist.ref or (not t.artist_ref and t.artist.casefold() == artist.name.casefold())]
    tracks.sort(key=lambda t: t.rank or 0, reverse=True)
    nxt = offset + len(albums)
    return tracks, f"album:{nxt}" if nxt < len(page.albums) else None


@router.get("/artist/{ref}/tracks", response_model=ArtistTracksOut)
async def artist_tracks(ref: str, cursor: str = Query(pattern=r"^(rank|album|hm):[0-9]{1,9}$"),
                        user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope="function")):
    page = await get_artist_page(ref)
    try:
        async with asyncio.timeout(8):
            tracks, nxt = await _more_tracks(page, cursor)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, "Не удалось загрузить треки исполнителя") from exc
    return ArtistTracksOut(tracks=await annotate_tracks(s, _distinct(tracks), user.id), cursor=nxt)


@router.get("/artist/{ref}", response_model=ArtistPageOut)
async def artist(ref: str, user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope="function")):
    page = await get_artist_page(ref)
    albums = await annotate_albums(s, page.albums, user.id)
    albums.sort(key=lambda a: (a.release_date is not None, a.release_date), reverse=True)
    recent = {a.ref for a in recent_releases(page.albums)[:5]}
    top_tracks = _distinct(page.top_tracks)
    cursor = "rank:0" if page.artist.source == "dz" else page.tracks_cursor
    if cursor and len(top_tracks) < 10:
        try:
            async with asyncio.timeout(3):
                more, cursor = await _more_tracks(page, cursor)
                top_tracks = _distinct(top_tracks + more)
        except Exception:
            pass  # Keep the original top and allow a retry from the same cursor.
    return ArtistPageOut(
        artist=page.artist,
        top_tracks=await annotate_tracks(s, top_tracks, user.id), tracks_cursor=cursor,
        albums=[a for a in albums if a.record_type == "album"],
        singles=[a for a in albums if a.record_type in ("single", "ep")],
        compilations=[a for a in albums if a.record_type == "compile"],
        new_releases=[a for a in albums if a.ref in recent],
    )


@router.get("/new-releases", response_model=NewReleasesOut)
async def new_releases(user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope="function")):
    return await _new_releases(user, s, refresh=False)


@router.post("/new-releases/refresh", response_model=NewReleasesOut)
async def refresh_new_releases(user: User = Depends(current_user),
                               s: AsyncSession = Depends(get_session, scope="function")):
    return await _new_releases(user, s, refresh=True)


async def _new_releases(user: User, s: AsyncSession, *, refresh: bool) -> NewReleasesOut:
    (artists, albums, counts, checked_at), tracks = await asyncio.gather(
        personal_releases(user.id, refresh=refresh), editorial_tracks(refresh=refresh))
    new_tracks = [t for t in tracks if t.duration_s != PREVIEW_DURATION_S]
    return NewReleasesOut(favorite_artists=artists, favorite_track_counts=counts, checked_at=checked_at,
                          favorite_releases=await annotate_albums(s, albums, user.id),
                          new_tracks=await annotate_tracks(s, new_tracks, user.id))


@router.get("/new-releases/artist", response_model=list[AlbumOut])
async def artist_releases(name: str, user: User = Depends(current_user),
                          s: AsyncSession = Depends(get_session, scope="function")):
    if not name or svc.deezer is None:
        return []
    try:
        found = await svc.deezer.search(name, kinds=("artist",), limit=5)
        key = artist_key(name)
        artist = next((a for a in found.artists if key and artist_key(a.name) == key), None)
        if artist:
            albums = await svc.deezer.recent_artist_releases(artist.id)
            return await annotate_albums(s, recent_releases(albums)[:5], user.id)
    except Exception:
        raise HTTPException(502, "Не удалось загрузить новинки исполнителя") from None
    return []


@router.get("/album/{ref}", response_model=AlbumOut)
async def album(ref: str, user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope="function")):
    a = await get_album(ref)
    return (await annotate_albums(s, [a], user.id))[0]
