"""Find and store artwork for liked tracks outside the request path."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from app.api.schemas import NdSongOut
from app.auth import user_navidrome
from app.catalog.cache import cache_set
from app.catalog.deezer import DeezerError
from app.config import get_settings
from app.db import session_scope
from app.events import bus
from app.library.navidrome import NavidromeClient
from app.library.tagger import prepare_cover
from app.models import CatalogCache, User, utcnow
from app.net import Priority, make_client, priority_context
from app.providers.base import TrackQuery
from app.services import svc

log = logging.getLogger(__name__)
THUMBNAIL = 256
FULL_SIZE = 800
MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024
NIGHTLY_LIMIT = 100
RETRY_MISSING_S = 7 * 86400
ND_COVER_PREFIX = "/api/nd/cover/"
MISSING_PREFIX = "liked-cover:missing:"


def artwork_key(song: NdSongOut) -> str:
    if song.nd_album_id:
        identity = f"nd-album:{song.nd_album_id}"
    elif song.album_ref:
        identity = f"catalog-album:{song.album_ref}"
    else:
        identity = f"track:{song.ref}"
    return sha256(identity.encode()).hexdigest()


def artwork_path(user_id: int, key: str, size: int) -> Path:
    return get_settings().data_dir / "liked-covers" / str(user_id) / key[:2] / f"{key}-{size}.jpg"


def _saved_keys(user_id: int, keys: set[str]) -> set[str]:
    return {key for key in keys if artwork_path(user_id, key, THUMBNAIL).is_file()}


async def apply_saved_artwork(user_id: int, songs: list[NdSongOut]) -> None:
    if not songs:
        return
    keys = [artwork_key(song) for song in songs]
    saved = await asyncio.to_thread(_saved_keys, user_id, set(keys))
    for song, key in zip(songs, keys, strict=True):
        if key in saved:
            song.cover_url = f"/api/nd/liked-cover/{key}/{FULL_SIZE}"
            song.cover_small_url = f"/api/nd/liked-cover/{key}/{THUMBNAIL}"


async def _image(client: httpx.AsyncClient, url: str, **kwargs) -> bytes | None:
    async with client.stream("GET", url, follow_redirects=False, **kwargs) as response:
        if response.status_code != 200 or not response.headers.get("content-type", "").startswith("image/"):
            return None
        image = bytearray()
        async for part in response.aiter_bytes(64 * 1024):
            if len(image) + len(part) > MAX_DOWNLOAD_BYTES:
                return None
            image.extend(part)
    try:
        return await asyncio.to_thread(prepare_cover, bytes(image), FULL_SIZE)
    except ValueError:
        return None


async def _catalog_image(client: httpx.AsyncClient, url: str | None) -> bytes | None:
    if not url:
        return None
    # Favorite metadata can come from imports or clients. Only download from known artwork CDNs.
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL:
        return None
    if (target.scheme != "https" or target.port not in (None, 443) or target.userinfo
            or not (target.host.endswith(".dzcdn.net") or target.host in {
                "avatars.yandex.net", "avatars.mds.yandex.net", "i.scdn.co",
            })):
        return None
    if target.path.startswith("/images/") and "/00000000000000000000000000000000/" in target.path:
        return None
    return await _image(client, url)


async def _navidrome_image(nd: NavidromeClient, cover_id: str) -> bytes | None:
    url, params = nd.cover_art_url_params(cover_id, FULL_SIZE)
    return await _image(nd.http, url, params=params)


def _save_artwork(user_id: int, key: str, image: bytes) -> None:
    for size, data in ((FULL_SIZE, image), (THUMBNAIL, prepare_cover(image, THUMBNAIL))):
        path = artwork_path(user_id, key, size)
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                tmp.write(data)
                tmp.flush()
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)


async def _find_image(
    song: NdSongOut,
    client: httpx.AsyncClient,
    navidrome_cover: Callable[[str], Awaitable[bytes | None]],
) -> bytes | None:
    nd_ids: set[str] = set()
    for url in dict.fromkeys((song.cover_url, song.cover_small_url)):
        if url and song.nd_song_id and url.startswith(ND_COVER_PREFIX):
            cover_id = unquote(urlsplit(url).path.removeprefix(ND_COVER_PREFIX))
            if cover_id not in nd_ids:
                nd_ids.add(cover_id)
                if image := await navidrome_cover(cover_id):
                    return image
        elif image := await _catalog_image(client, url):
            return image

    from app.jobs.downloads import resolve_catalog_track

    if svc.deezer is not None and song.ref.startswith("dz:"):
        try:
            track = await svc.deezer.get_track(song.ref[3:])
            if image := await _catalog_image(client, track.cover_url or track.cover_small_url):
                return image
        except (DeezerError, ValueError, httpx.HTTPError):
            pass

    if not song.artist or not song.title or song.title == song.ref:
        return None
    match = await resolve_catalog_track(TrackQuery(
        artist=song.artist, title=song.title, album=song.album_title, duration_s=song.duration_s, isrc=song.isrc,
    ))
    return await _catalog_image(client, match.cover_url or match.cover_small_url) if match else None


async def _recently_missing(user_id: int, keys: list[str]) -> set[str]:
    if not keys:
        return set()
    prefix = f"{MISSING_PREFIX}{user_id}:"
    threshold = utcnow() - timedelta(seconds=RETRY_MISSING_S)
    missed = set()
    async with session_scope() as s:
        for start in range(0, len(keys), 500):
            batch = [prefix + key for key in keys[start:start + 500]]
            query = select(CatalogCache.key).where(CatalogCache.key.in_(batch), CatalogCache.fetched_at >= threshold)
            missed.update(key.removeprefix(prefix) for key in await s.scalars(query))
    return missed


async def _warm_user(user: User, client: httpx.AsyncClient, limit: int) -> int:
    from app.api.medialib import load_liked

    async with session_scope() as s:
        songs = (await load_liked(user, s)).songs
    candidates: dict[str, NdSongOut] = {}
    for song in songs:
        candidates.setdefault(artwork_key(song), song)
    saved = await asyncio.to_thread(_saved_keys, user.id, set(candidates))
    pending = [key for key in candidates if key not in saved]
    recently_missing = await _recently_missing(user.id, pending)
    tried = found = 0
    async with user_navidrome(user) as nd:
        placeholder: bytes | None = None
        checked_placeholder = False

        async def navidrome_cover(cover_id: str) -> bytes | None:
            nonlocal placeholder, checked_placeholder
            if not checked_placeholder:
                placeholder = await _navidrome_image(nd, "")
                checked_placeholder = True
            image = await _navidrome_image(nd, cover_id)
            return image if image != placeholder else None

        for key in pending:
            if tried >= limit:
                break
            if key in recently_missing:
                continue
            song = candidates[key]
            tried += 1
            try:
                async with asyncio.timeout(25):
                    image = await _find_image(song, client, navidrome_cover)
                    if image is not None:
                        await asyncio.to_thread(_save_artwork, user.id, key, image)
                        found += 1
                    else:
                        await cache_set(f"{MISSING_PREFIX}{user.id}:{key}", True, RETRY_MISSING_S)
            except (TimeoutError, httpx.HTTPError, ValueError, OSError):
                log.info("Could not cache liked artwork for %s", song.ref, exc_info=True)
    if found:
        bus.publish(user.id, "library", {"kind": "liked-artwork"})
    return tried


async def warm_liked_artwork() -> None:
    async with session_scope() as s:
        users = list(await s.scalars(select(User).order_by(User.last_seen_at.desc(), User.id)))
    remaining = NIGHTLY_LIMIT
    async with make_client(timeout=10) as client:
        for user in users:
            if remaining <= 0:
                break
            try:
                remaining -= await _warm_user(user, client, remaining)
            except Exception:
                log.info("Could not scan liked artwork for user %s", user.id, exc_info=True)


async def liked_artwork_loop() -> None:
    zone = ZoneInfo(get_settings().timezone)
    while True:
        now = datetime.now(zone)
        next_run = now.replace(hour=5, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        await asyncio.sleep(next_run.timestamp() - now.timestamp())
        try:
            async with asyncio.timeout(20 * 60):
                await asyncio.create_task(warm_liked_artwork(), context=priority_context(Priority(background=True)))
        except Exception:
            log.exception("Nightly liked artwork refresh failed")
