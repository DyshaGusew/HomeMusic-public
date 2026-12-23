"""Listening to catalog tracks before downloading them (see app/listen.py)."""

from __future__ import annotations

import asyncio
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from app import listen, lyrics
from app.api.schemas import ListenOut, ListenPrefetchIn, ListenPrefetchOut, LyricsOut
from app.auth import current_user
from app.models import User

router = APIRouter(prefix="/api/listen", tags=["listen"])


@router.get("/lyrics", response_model=LyricsOut | None)
async def lyrics_for_track(title: str = Query(min_length=1, max_length=512),
                           artist: str = Query(max_length=512), album: str | None = Query(None, max_length=512),
                           ref: str | None = Query(None, max_length=512),
                           nd_song_id: str | None = Query(None, max_length=64),
                           duration: float | None = Query(None, gt=0, le=86400),
                           user: User = Depends(current_user)):
    try:
        return await lyrics.lookup(ref, nd_song_id, artist, title, album, duration)
    except lyrics.LyricsUnavailable as e:
        raise HTTPException(503, str(e)) from e


async def _choose(ref: str, *, background: bool = False, full: bool = False, fastest: bool = False) -> listen.Choice:
    try:
        return await listen.choose(ref, background=background, probe=False, full_only=full, fastest=fastest and not background)
    except listen.ListenError as e:
        raise HTTPException(e.status, str(e)) from e


@router.get("", response_model=ListenOut)
async def resolve(ref: str, ahead: bool = False, wait: bool = False, full: bool = False, q: str | None = None,
                  fastest: bool = False, user: User = Depends(current_user)):
    """Picks the file (may take a while: providers are searched), then the client plays `stream_url`. `ahead`: the
    client plays it next — the Hub also downloads the file to its disk. `wait` holds the response until that copy
    settles, allowing the client to load the queue in order."""
    c = await _choose(ref, background=ahead, full=full, fastest=fastest)
    if ahead:
        task = listen.load_light_ahead(c, q) if q in (listen.MOBILE, listen.MOBILE_AAC) else listen.load_ahead(c)
        if wait and task is not None:
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)
    cand = c.candidate
    return ListenOut(
        ref=c.ref,
        kind=c.kind,
        artist=c.artist,
        title=c.title,
        duration_s=c.duration_s,
        provider=cand.provider if cand else None,
        bitrate_kbps=cand.bitrate_kbps if cand else None,
        page_url=cand.page_url if cand else None,
        nd_song_id=c.nd_song_id,
        stream_url=f"/api/listen/stream?ref={quote(c.ref, safe='')}" + ("&full=1" if full else "")
                   + ("&fastest=1" if fastest and not ahead else ""),
    )


@router.post("/prefetch", response_model=ListenPrefetchOut)
async def prefetch(body: ListenPrefetchIn, user: User = Depends(current_user)):
    """The tracks on the user's screen, top first: the Hub picks their files in the background (replaces the
    previous list)."""
    return ListenPrefetchOut(queued=listen.prefetch(user.id, body.refs))


@router.get("/stream")
async def stream(ref: str, request: Request, q: str | None = None, full: bool = False, fastest: bool = False, user: User = Depends(current_user)):
    """Audio of the chosen file (Range → 206): the library file, the server copy of the picked file (read while
    it downloads), the copy of a file of a source without plain HTTP audio, or a preview proxied from its source.
    `q=mobile`: the light variant for a metered network (Opus copy of a heavy file, `app.light`); the answer says
    which variant it is in `X-HomeMusic-Variant`."""
    rng = request.headers.get("range") or ""
    # the app loads the next tracks of its queue ahead (`X-HomeMusic-Prefetch`): that is no listen yet, its
    # `start` event is (app/api/plays.py), and its server copy waits for those of played tracks
    ahead = request.headers.get("x-homemusic-prefetch") == "1"
    try:
        m = await listen.open_media(ref, rng or None, ahead=ahead, quality=q, full_only=full, fastest=fastest and not ahead)
    except listen.ListenError as e:
        raise HTTPException(e.status, str(e)) from e
    if m.choice.kind == "full" and not ahead and (not rng or rng.startswith("bytes=0-")):
        from app.imports.core import listened

        await listened(user.id, ref)  # a track of an economy import is downloaded once listened to
    variant = {"X-HomeMusic-Listen-Kind": m.choice.kind}
    if m.variant:
        variant["X-HomeMusic-Variant"] = m.variant
    if m.path is not None:
        return FileResponse(m.path, media_type=m.media_type, headers={"Cache-Control": "no-store", **variant})
    headers = {**m.headers, "accept-ranges": "bytes", "cache-control": "no-store", **variant}
    if m.body is None:
        return Response(status_code=m.status, headers=headers)
    return StreamingResponse(m.body, status_code=m.status, headers=headers, media_type=m.media_type,
                             background=BackgroundTask(m.close) if m.close else None)
