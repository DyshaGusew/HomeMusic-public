"""Keep a local full-text index of lyrics without reading music files in search requests."""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import LyricsOut
from app.catalog.models import CatalogTrack
from app.config import get_settings
from app.db import session_scope
from app.models import Track

log = logging.getLogger(__name__)
BATCH = 32


def _words(value: str) -> list[str]:
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold().replace("ё", "е"))


async def _store(
    s: AsyncSession, row_id: int, result: LyricsOut | None, catalog: CatalogTrack | None = None,
) -> None:
    body = " ".join(_words(result.text)) if result else ""
    if not result or not body:
        await s.execute(text("DELETE FROM lyric_search WHERE rowid = :id AND source != 'lrclib'"), {"id": row_id})
        return
    await s.execute(text(
        "INSERT OR REPLACE INTO lyric_search(rowid, body, source, catalog) "
        "SELECT :id, :body, :source, :catalog WHERE NOT EXISTS ("
        "SELECT 1 FROM lyric_search WHERE rowid = :id AND "
        "((body = :body AND source = :source AND catalog IS :catalog) "
        "OR (source != 'lrclib' AND :source = 'lrclib')))"
    ), {"id": row_id, "body": body, "source": result.source, "catalog": catalog.model_dump_json() if catalog else None})


async def remember(result: LyricsOut, *, track_id: int | None = None, catalog: CatalogTrack | None = None) -> None:
    try:
        # Positive rowids belong to library tracks; negative ones belong to Deezer track IDs.
        row_id = track_id if track_id is not None else -int(catalog.id) if catalog else 0
        if row_id == 0:
            return
        async with session_scope() as s:
            if track_id is None or await s.get(Track, track_id) is not None:
                await _store(s, row_id, result, catalog)
    except Exception:
        log.info("Could not index lyrics for track %s", track_id or (catalog and catalog.ref), exc_info=True)


async def find(s: AsyncSession, query: str, limit: int = 30) -> list[Track | CatalogTrack]:
    words = _words(query)
    if not words or len(words) > 40:
        return []
    phrase = '"' + " ".join(words) + '"'
    matches = (await s.execute(text(
        "SELECT rowid, catalog FROM lyric_search WHERE lyric_search MATCH :phrase "
        "ORDER BY bm25(lyric_search), rowid DESC LIMIT :limit"
    ), {"phrase": phrase, "limit": limit})).all()
    ids = [row.rowid for row in matches if row.rowid > 0]
    library = {t.id: t for t in (await s.scalars(select(Track).where(Track.id.in_(ids))))} if ids else {}
    return [found for row_id, catalog in matches
            if (found := library.get(row_id) if row_id > 0 else CatalogTrack.model_validate_json(catalog)) is not None]


async def index_library() -> None:
    from app.lyrics import local_lyrics

    def read_batch(tracks, root: Path) -> list[tuple[int, str, LyricsOut | None]]:
        return [(track_id, path, local_lyrics(path, root)) for track_id, path in tracks]

    root = get_settings().library_dir.resolve()
    cursor = 0
    while True:
        async with session_scope() as s:
            tracks = (await s.execute(
                select(Track.id, Track.path).where(Track.id > cursor).order_by(Track.id).limit(BATCH)
            )).all()
        if not tracks:
            return
        cursor = tracks[-1].id
        results = await asyncio.to_thread(read_batch, tracks, root)
        async with session_scope() as s:
            current = dict((await s.execute(
                select(Track.id, Track.path).where(Track.id.in_([track_id for track_id, _, _ in results]))
            )).all())
            indexed = set((await s.execute(
                text("SELECT rowid FROM lyric_search WHERE rowid BETWEEN :first AND :last"),
                {"first": tracks[0].id, "last": cursor},
            )).scalars())
            for track_id, path, result in results:
                if current.get(track_id) == path and (result or track_id in indexed):
                    await _store(s, track_id, result)
        await asyncio.sleep(0.25)


async def index_loop() -> None:
    await asyncio.sleep(3)
    while True:
        try:
            await index_library()
        except Exception:
            log.exception("Library lyrics indexing failed")
        await asyncio.sleep(6 * 3600)
