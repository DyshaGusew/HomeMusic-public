"""On-demand lyrics from a library file or LRCLIB."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path

import httpx
import mutagen
from mutagen.id3 import ID3
from sqlalchemy import select

from app.api.schemas import LyricsLine, LyricsOut
from app.catalog.cache import cache_get, cached
from app.catalog.models import CatalogTrack
from app.config import get_settings
from app.db import session_scope
from app.lyrics_search import remember
from app.matching.normalize import normalize_artist, normalize_title, version_kind
from app.models import Track
from app.net import WindowLimiter, make_client

MAX_TEXT = 128 * 1024
_STAMP = re.compile(r"\[(\d{1,3}):([0-5]\d)(?:[.:](\d{1,3}))?\]")
_OFFSET = re.compile(r"^\[offset:\s*([+-]?\d+)\]$", re.M | re.I)
_TAGS = re.compile(r"^\[[a-z]+:.*\]$", re.I)
_WORD_STAMP = re.compile(r"<\d{1,3}:[0-5]\d(?:[.:]\d{1,3})?>")
_limiter = WindowLimiter(1, 0.4)
_retry_after = 0.0


class LyricsUnavailable(Exception):
    """The source is temporarily unavailable."""


def parse_lrc(value: str) -> list[LyricsLine]:
    offset = _OFFSET.search(value)
    shift = int(offset[1]) / 1000 if offset and len(offset[1]) <= 8 else 0
    result = []
    for row in value.splitlines():
        row = row.strip()
        stamps = []
        while match := _STAMP.match(row):
            minutes, seconds, fraction = match.groups()
            stamps.append(int(minutes) * 60 + int(seconds) + int((fraction or "").ljust(3, "0")) / 1000)
            row = row[match.end():].lstrip()
        text = _WORD_STAMP.sub("", row)
        result.extend(LyricsLine(at_s=max(0, stamp - shift), text=text) for stamp in stamps)
    return sorted(result, key=lambda line: line.at_s) if any(line.text for line in result) else []


def _result(source: str, plain: str | None, synced: str | None, *, aligned: bool = True) -> LyricsOut | None:
    lines = parse_lrc((synced or "")[:MAX_TEXT])
    text = (plain or "").strip()[:MAX_TEXT]
    if not text and lines:
        text = "\n".join(line.text for line in lines).strip()
    if not text:
        return None
    return LyricsOut(source=source, text=text, lines=lines if aligned else [])


def _local(path: Path, root: Path) -> LyricsOut | None:
    sidecar = path.with_suffix(".lrc").resolve()
    if sidecar.is_relative_to(root) and sidecar.is_file():
        try:
            with sidecar.open("rb") as file:
                body = file.read(MAX_TEXT + 1)
            if len(body) <= MAX_TEXT:
                text = body.decode("utf-16" if body.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
                plain = "\n".join(row for row in text.splitlines() if not _TAGS.fullmatch(row.strip()))
                if result := _result("lrc", None, text) or _result("lrc", plain, None):
                    return result
        except (OSError, UnicodeError):
            pass
    try:
        media = mutagen.File(path)
        tags = media.tags if media else None
        if isinstance(tags, ID3):
            synced = next((f for f in tags.getall("SYLT") if f.format == 2 and f.type == 1), None)
            lyrics = next(iter(tags.getall("USLT")), None)
            if synced:
                lines = [LyricsLine(at_s=max(0, ms) / 1000, text=text) for text, ms in synced.text]
                text = lyrics.text if lyrics else "\n".join(line.text for line in lines)
                if text.strip():
                    return LyricsOut(source="tags", text=text[:MAX_TEXT], lines=sorted(lines, key=lambda line: line.at_s))
            return _result("tags", lyrics.text if lyrics else None, None)
        if tags:
            values = {key.lower(): val for key, val in tags.items()}
            synced = "\n".join(values.get("syncedlyrics") or [])
            plain = "\n".join(values.get("lyrics") or values.get("unsyncedlyrics") or values.get("©lyr") or [])
            return _result("tags", None, synced or plain) or _result("tags", plain, None)
    except (OSError, ValueError, mutagen.MutagenError):
        pass
    return None


def local_lyrics(relative_path: str, root: Path) -> LyricsOut | None:
    path = (root / relative_path).resolve()
    return _local(path, root) if path.is_relative_to(root) else None


async def _library(ref: str | None, song_id: str | None) -> Track | None:
    if not song_id and ref and ref.startswith("nd:"):
        song_id = ref[3:]
    if song_id:
        condition = Track.nd_song_id == song_id
    elif ref and ref.startswith("dz:"):
        condition = Track.deezer_track_id == ref[3:]
    else:
        return None
    async with session_scope() as s:
        return await s.scalar(select(Track).where(condition).order_by(Track.id.desc()).limit(1))


def _select(rows: list, artist: str, title: str, album: str | None, duration: float | None) -> LyricsOut | None:
    title_key = normalize_title(title)
    artist_key = normalize_artist(artist).latin
    matches = []
    for row in rows:
        if not isinstance(row, dict) or row.get("instrumental") or not isinstance(row.get("artistName"), str):
            continue
        name = row.get("trackName") or row.get("name")
        if not isinstance(name, str) or normalize_artist(row["artistName"]).latin != artist_key:
            continue
        key = normalize_title(name)
        if key.latin != title_key.latin or version_kind(key.version) != version_kind(title_key.version):
            continue
        length = row.get("duration")
        distance = abs(length - duration) if duration and isinstance(length, (int, float)) else float("inf")
        synced, plain = row.get("syncedLyrics"), row.get("plainLyrics")
        result = _result("lrclib", plain if isinstance(plain, str) else None,
                         synced if isinstance(synced, str) else None, aligned=distance <= 3)
        if result:
            album_match = album and isinstance(row.get("albumName"), str) and (
                normalize_title(album).latin == normalize_title(row["albumName"]).latin)
            matches.append(((bool(result.lines), bool(album_match), -distance), result))
    return max(matches, key=lambda match: match[0])[1] if matches else None


async def _remote(artist: str, title: str, album: str | None, duration: float | None) -> LyricsOut | None:
    global _retry_after
    key = hashlib.sha256(json.dumps([artist, title, album, duration], ensure_ascii=False).encode()).hexdigest()

    async def lookup() -> dict:
        global _retry_after
        try:
            async with asyncio.timeout(9):
                await _limiter.wait()
                if time.monotonic() < _retry_after:
                    raise LyricsUnavailable("Источник текста временно занят")
                async with make_client(timeout=7, headers={
                    "User-Agent": "HomeMusic/0.1 (https://github.com/justman-1/HomeMusic-public)",
                }) as client:
                    r = await client.get("https://lrclib.net/api/search", params={"track_name": title, "artist_name": artist})
                if r.status_code == 429:
                    retry = r.headers.get("Retry-After", "")
                    _retry_after = time.monotonic() + (int(retry) if retry.isdecimal() and len(retry) < 8 else 60)
                r.raise_for_status()
                rows = r.json()
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            raise LyricsUnavailable("Не удалось связаться с каталогом текстов") from exc
        if not isinstance(rows, list):
            raise LyricsUnavailable("Каталог текстов вернул неожиданный ответ")
        result = _select(rows, artist, title, album, duration)
        return {"lyrics": result.model_dump() if result else None}

    value = (await cached(f"lyrics:{key}", 86400, lookup))["lyrics"]
    return LyricsOut.model_validate(value) if value else None


async def lookup(ref: str | None, song_id: str | None, artist: str, title: str,
                 album: str | None, duration: float | None) -> LyricsOut | None:
    track = await _library(ref, song_id)
    if track:
        root = get_settings().library_dir.resolve()
        if local := await asyncio.to_thread(local_lyrics, track.path, root):
            await remember(local, track_id=track.id)
            return local
        artist, title, album, duration = track.artist, track.title, track.album, track.duration_s or duration
    if not artist.strip() or not title.strip():
        return None
    result = await _remote(artist.strip(), title.strip(), album, round(duration) if duration else None)
    if result and track:
        await remember(result, track_id=track.id)
    elif result and ref and ref.startswith("dz:"):
        # The request's artist/title are user input. Match them to a trusted catalog record before indexing.
        track_id = ref[3:]
        known = await cache_get(f"dz:track:{track_id}") or await cache_get(f"mix:track:{ref}")
        if known and known.get("ref") == ref and known.get("source") == "dz":
            t = CatalogTrack.model_validate(known)
            if (normalize_artist(t.artist).latin == normalize_artist(artist).latin
                    and normalize_title(t.title).latin == normalize_title(title).latin
                    and version_kind(normalize_title(t.title).version) == version_kind(normalize_title(title).version)):
                await remember(result, catalog=t)
    return result
