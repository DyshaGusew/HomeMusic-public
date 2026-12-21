"""Identify songs from a lyric fragment using remote indexes, without fetching their lyrics."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable

from app.api.schemas import TrackOut
from app.catalog.models import PREVIEW_DURATION_S
from app.db import session_scope
from app.library.owned import annotate_tracks
from app.matching.normalize import fingerprint, has_cyrillic
from app.mixes.resolve import resolve_hit
from app.mixes.sources import Hit
from app.net import make_client

log = logging.getLogger(__name__)
SOURCE_LIMIT = 6
SEARCH_TIMEOUT = 7


async def _yandex(phrase: str) -> list[Hit]:
    async with make_client(timeout=SEARCH_TIMEOUT) as client:
        response = await client.get("https://api.music.yandex.net/search", params={
            "text": phrase, "type": "track", "page": 0, "nocorrect": "true",
        })
        response.raise_for_status()
    tracks = (response.json()["result"].get("tracks") or {}).get("results") or []
    return [
        Hit(artist=t["artists"][0]["name"], title=t["title"],
            duration_s=round(t["durationMs"] / 1000) if t.get("durationMs") else None, source_id=str(t["id"]))
        for t in tracks[:SOURCE_LIMIT] if t.get("title") and t.get("artists") and t["artists"][0].get("name")
    ]


def _genius_name(value: str) -> str:
    # Genius appends Latin transliterations to Cyrillic catalog names.
    return re.sub(r"\s+\([A-Za-z][A-Za-z .’'\-]*\)$", "", value).strip() if has_cyrillic(value) else value.strip()


async def _genius(phrase: str) -> list[Hit]:
    async with make_client(headers={"Accept": "application/json", "User-Agent": "HomeMusic lyrics search"},
                           timeout=SEARCH_TIMEOUT, http2=False) as client:
        response = await client.get("https://genius.com/api/search/lyric", params={"q": phrase, "per_page": SOURCE_LIMIT})
        response.raise_for_status()
    sections = response.json()["response"]["sections"]
    songs = [entry["result"] for section in sections if section["type"] == "lyric" for entry in section["hits"]]
    return [
        Hit(artist=_genius_name(s["primary_artist"]["name"]), title=_genius_name(s["title"]), source_id=str(s["id"]))
        for s in songs[:SOURCE_LIMIT] if s.get("title") and (s.get("primary_artist") or {}).get("name")
    ]


async def _catalog(source: str, hit: Hit, user_id: int) -> TrackOut | None:
    try:
        async with asyncio.timeout(SEARCH_TIMEOUT):
            track = await resolve_hit(source, hit)
            if track is not None:
                async with session_scope() as s:
                    return (await annotate_tracks(s, [track], user_id))[0]
    except Exception as exc:
        log.info("Lyrics search catalog lookup (%s): %s", source, type(exc).__name__)
    return None


async def search(phrase: str, user_id: int) -> AsyncIterator[tuple[str, dict]]:
    """Resolve hits concurrently and emit them as soon as each lookup completes."""
    events: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
    seen: set[str] = set()
    refs: set[str] = set()
    limit = asyncio.Semaphore(6)

    async def handle(source: str, hit: Hit) -> None:
        key = fingerprint(hit.artist, hit.title)
        if not hit.artist or not hit.title or key in seen:
            return
        seen.add(key)
        async with limit:
            track = await _catalog(source, hit, user_id)
        if track and (track.duration_s == PREVIEW_DURATION_S or track.ref in refs):
            return
        if track:
            refs.add(track.ref)
        events.put_nowait(("result", {"id": key, "artist": hit.artist, "title": hit.title,
                                     "track": track.model_dump(mode="json") if track else None}))

    async def provider(source: str, lookup: Callable[[str], Awaitable[list[Hit]]]) -> None:
        failed = False
        try:
            async with asyncio.timeout(SEARCH_TIMEOUT):
                hits = await lookup(phrase)
            async with asyncio.TaskGroup() as group:
                for hit in hits:
                    group.create_task(handle(source, hit))
        except Exception as exc:
            failed = True
            log.info("Lyrics search provider %s: %s", source, type(exc).__name__)
        finally:
            events.put_nowait(("provider", {"failed": failed}))

    workers = [asyncio.create_task(provider(source, lookup)) for source, lookup in (
        ("yandex", _yandex), ("genius", _genius),
    )]
    try:
        remaining, failures = len(workers), 0
        while remaining:
            event, data = await events.get()
            if event == "provider":
                remaining -= 1
                failures += data["failed"]
            else:
                yield event, data
        yield "done", {"unavailable": failures == len(workers)}
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
