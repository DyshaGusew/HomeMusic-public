"""Download pipeline (PLAN 8.3, 8.4): catalog meta → dedupe → providers → fetch → postcheck → tag → import.

Job kinds:
- `expand_batch`  — album/artist/track refs → download items
- `download_item` — one track end to end, ends in `importing` (or `done` if already owned)
- `nd_scan`       — coalesced Navidrome scan, links nd_song_id, completes items, fills playlists
"""

from __future__ import annotations

import asyncio
import logging
import unicodedata
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import DownloadItemOut
from app.catalog.deezer import CatalogNotFound
from app.catalog.models import CatalogAlbum, CatalogTrack, split_ref
from app.catalog.yandex import russian_original
from app.config import DOWNLOAD_AAC_KBPS, get_settings
from app.db import session_scope
from app.events import bus
from app.jobs.queue import PermanentError, enqueue, handler, notify, on_final_failure
from app.library import probe
from app.library.importer import ImportSpec, cleanup_dir, import_file, library_lock, replace_audio, staging_dir_for
from app.library.navidrome import admin_client
from app.library.owned import find_existing, quiet, star_only
from app.matching.select import (
    classify,
    match_catalog,
    needs_uncensored,
    rank_candidates,
    trusted_original,
    uploaded_in_time,
)
from app.models import DownloadBatch, DownloadItem, Job, PendingPlaylistAdd, Track, User
from app.net import make_client
from app.providers.base import Candidate, ProviderError, TrackQuery, file_ref
from app.services import svc

log = logging.getLogger(__name__)

TERMINAL = ("done", "failed", "cancelled", "needs_review")
FAILED = ("failed", "needs_review")
USER_FLAGS = ("star", "requested", "star_event_id", "star_cancelled", "star_failed", "favorite_client", "favorite_context")
MAX_TRIES_PER_PROVIDER = 3
MAX_SHOWN = 15  # candidates kept on the item for the user to pick from
MAX_REPLACEMENT_CHOICES = 10
MAX_SHOWN_REUPLOADS = 5
SCAN_PASSES = 3  # more Navidrome scans after one that left tracks unlinked
MAYBE_CENSORED = "Возможна цензура: копий без цензуры не нашлось"


# --- item state + events ------------------------------------------------------------------


async def item_links(s: AsyncSession, items: list[DownloadItem]) -> dict[int, tuple[str | None, str | None]]:
    """item id -> (Navidrome song id, batch target playlist id) for `item_out`."""
    track_ids = {i.track_id for i in items if i.track_id}
    batch_ids = {i.batch_id for i in items}
    songs = dict((await s.execute(select(Track.id, Track.nd_song_id).where(Track.id.in_(track_ids)))).all())         if track_ids else {}
    playlists = dict((await s.execute(
        select(DownloadBatch.id, DownloadBatch.target_playlist_id).where(DownloadBatch.id.in_(batch_ids)))).all())         if batch_ids else {}
    return {i.id: (songs.get(i.track_id) or ((i.query_json or {}).get("replace_song_id") if i.status == "done" else None),
                   playlists.get(i.batch_id)) for i in items}


def item_out(item: DownloadItem, *, detail: bool = False,
             links: tuple[str | None, str | None] = (None, None)) -> DownloadItemOut:
    qj = item.query_json or {}
    q = qj.get("query", {})
    meta = qj.get("meta") or {}
    replacement = qj.get("replacement") or {}
    return DownloadItemOut(
        id=item.id,
        batch_id=item.batch_id,
        status=item.status,
        progress=item.progress or 0,
        artist=q.get("artist", ""),
        title=q.get("title", ""),
        album=meta.get("album") or q.get("album"),
        provider=item.provider,
        error=item.error,
        warnings=item.warnings or [],
        track_id=item.track_id,
        nd_song_id=links[0],
        playlist_id=links[1],
        track_ref=item_ref(item),
        star=quiet(item.query_json),
        liked=bool((item.query_json or {}).get("star")) and not bool((item.query_json or {}).get("star_failed")),
        import_id=((item.query_json or {}).get("import") or {}).get("id"),
        replacement=bool(replacement),
        replacement_ref=replacement.get("ref") if not (qj.get("replace_track_id") or qj.get("replace_library_path")) else None,
        candidates=[Candidate(**c) for c in item.candidates_json or []] if detail else None,
        chosen=Candidate(**item.chosen_candidate_json) if item.chosen_candidate_json else None,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def item_ref(item: DownloadItem) -> str | None:
    """The catalog track the item was made from, or the provider's file it downloads (a `file_ref`)."""
    if ref := ((item.query_json or {}).get("meta") or {}).get("track_ref"):
        return ref
    c = item.chosen_candidate_json
    return file_ref(c["provider"], c["provider_id"]) if c else None


async def update_item(item_id: int, *, expected_status: str | None = None, **fields: Any) -> DownloadItem | None:
    async with session_scope() as s:
        if expected_status is None:
            item = await s.get(DownloadItem, item_id)
        else:
            item = await s.scalar(update(DownloadItem)
                .where(DownloadItem.id == item_id, DownloadItem.status == expected_status)
                .values(status=expected_status).returning(DownloadItem))
        if item is None:
            return None
        if "query_json" in fields:
            # ♥ / an explicit download may have joined this item meanwhile (`api.downloads.join_active`): the job's
            # copy of query_json predates it
            cur = item.query_json or {}
            fields["query_json"] = {**fields["query_json"], **{k: cur[k] for k in USER_FLAGS if k in cur}}
        for k, v in fields.items():
            setattr(item, k, v)
        if item.status in FAILED and star_only(item.query_json):
            # a download queued only for ♥ that failed is shown to the user as a download from now on (Downloads,
            # notifications): the ♥ doesn't just vanish. It still stars the song once a file is picked.
            item.query_json = {**item.query_json, "requested": True}
        if item.status in (*FAILED, "cancelled"):
            from app.favorites import download_failed
            await download_failed(s, item)
        await s.flush()
        await s.refresh(item)
        if "status" in fields and item.status in TERMINAL:
            await mixes_done(s, [item])
        links = (await item_links(s, [item]))[item.id]
    bus.publish(item.user_id, "download", item_out(item, links=links).model_dump(mode="json"))
    return item


# --- catalog meta ----------------------------------------------------------------------------


def meta_from_catalog(t: CatalogTrack, album: CatalogAlbum | None = None) -> dict[str, Any]:
    m: dict[str, Any] = {
        "track_ref": t.ref,
        "artists": t.artists or [t.artist],
        "album": t.album_title,
        "album_artist": t.album_artist,
        "track_no": t.track_no,
        "disc_no": t.disc_no,
        "isrc": t.isrc,
        "explicit": t.explicit,
        "release_date": t.release_date.isoformat() if t.release_date else None,
        "cover_url": t.cover_url,
        "duration_s": t.duration_s,
    }
    if t.source == "dz":
        m["deezer_track_id"] = t.id
        if t.album_ref:
            m["deezer_album_id"] = split_ref(t.album_ref)[1]
    if album is not None:
        m.update(
            album=album.title,
            album_artist=album.artist,
            record_type=album.record_type,
            release_date=album.release_date.isoformat() if album.release_date else m.get("release_date"),
            year=album.year,
            cover_url=album.cover_url or m.get("cover_url"),
            genre=album.genre,
            upc=album.upc,
            track_total=album.nb_tracks or (len(album.tracks) if album.tracks else None),
        )
        if album.source == "dz":
            m["deezer_album_id"] = album.id
    return {k: v for k, v in m.items() if v is not None}


async def complete_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """Fill album details (track number, cover, release type...) for a Deezer track known only by id."""
    if not meta.get("deezer_track_id") or (meta.get("track_no") and meta.get("record_type")) or svc.deezer is None:
        return meta
    try:
        t = await svc.deezer.get_track(meta["deezer_track_id"])
        album = await svc.deezer.get_album(split_ref(t.album_ref)[1]) if t.album_ref else None
    except Exception as e:
        log.warning("deezer meta for %s failed: %r", meta.get("deezer_track_id"), e)
        return meta
    if album and album.tracks:
        hit = next((x for x in album.tracks if x.id == t.id), None)
        if hit:
            t = t.model_copy(update={"track_no": hit.track_no or t.track_no, "disc_no": hit.disc_no or t.disc_no})
    merged = meta_from_catalog(t, album)
    merged.update({k: v for k, v in meta.items() if v is not None and k not in ("track_no", "disc_no")})
    for k in ("track_no", "disc_no"):
        merged[k] = merged.get(k) or meta.get(k)
    return merged


async def resolve_catalog_meta(q: TrackQuery) -> dict[str, Any] | None:
    """Find the track in Deezer; only a confident match is used (download needs a catalog record, PLAN 8.5.3)."""
    t = await resolve_catalog_track(q)
    return meta_from_catalog(t) if t else None


async def resolve_catalog_track(q: TrackQuery) -> CatalogTrack | None:
    if svc.deezer is None:
        return None
    try:
        found = await svc.deezer.search_tracks(q.artist, q.title, limit=10)
    except Exception as e:
        log.warning("deezer search failed: %r", e)
        return None
    if not found:
        return None
    scored = match_catalog(q.artist, q.title, found, album=q.album, duration=q.duration_s, version=q.version)
    cfg = get_settings().cfg.matching
    from app.matching.select import classify_scores

    if classify_scores([sc.total for _, sc in scored], cfg) != "auto":
        return None
    return scored[0][0]


# --- candidates ------------------------------------------------------------------------------


async def fetch_cover(url: str | None) -> bytes | None:
    if not url:
        return None
    try:
        async with make_client(timeout=30) as c:
            r = await c.get(url)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                return r.content
    except httpx.HTTPError as e:
        log.warning("cover download failed %s: %r", url, e)
    return None


def _parse_date(v: Any) -> date | None:
    if not v:
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


# --- handlers ----------------------------------------------------------------------------------


@handler("download_item")
async def handle_download_item(job: Job) -> None:
    item_id = int(job.payload_json["item_id"])
    async with session_scope() as s:
        item = await s.get(DownloadItem, item_id)
        if item is None or item.status in ("done", "cancelled", "importing"):
            return
        qj = dict(item.query_json or {})
        chosen = item.chosen_candidate_json
        force = item.force or bool(qj.get("replace_track_id") or qj.get("replace_library_path"))
        user_id = item.user_id
    accept_anyway = bool(qj.get("accept_anyway"))
    search_sources = bool((qj.get("import") or {}).get("search_sources"))
    replacement = qj.get("replacement")
    q = TrackQuery(**qj["query"])
    meta: dict[str, Any] = dict(qj.get("meta") or {})

    await update_item(item_id, status="searching", progress=0, error=None)

    # 1. catalog record (needed for tags; without it only a user-picked candidate may be downloaded). A picked
    # re-upload is looked up too: names from its title ("Трек – Исполнитель (без цензуры)") make poor tags.
    if not meta and not chosen and not search_sources:
        meta = await resolve_catalog_meta(q) or {}
    elif not meta and chosen and (chosen.get("extra") or {}).get("reupload"):
        if t := await resolve_catalog_track(q):
            q, meta = query_from_track(t), meta_from_catalog(t)
            qj["query"] = q.model_dump()
    meta = await complete_meta(meta) if meta else meta
    if meta:
        q = q.model_copy(update={
            "duration_s": q.duration_s or meta.get("duration_s"),
            "isrc": q.isrc or meta.get("isrc"),
            "explicit": q.explicit if q.explicit is not None else meta.get("explicit"),
        })
        qj["meta"] = meta
        qj["query"] = q.model_dump()
        await update_item(item_id, query_json=qj)

    # 2. already in the library?
    if not force:
        async with session_scope() as s:
            existing = await find_existing(
                s, artist=q.artist, title=q.title, duration_s=q.duration_s, isrc=q.isrc,
                deezer_track_id=meta.get("deezer_track_id"),
            )
            existing_id = existing.id if existing else None
            linked = bool(existing and existing.nd_song_id)
            other_file = bool(existing and chosen and existing.source_url != chosen.get("page_url"))
        if other_file:
            # the user picked another file of a song the library has (an uncensored re-upload of a censored copy):
            # it goes next to the old one as a new version (PLAN 8.6), and ♥ moves over to it
            force = True
            qj["replaces"] = existing_id
            await update_item(item_id, query_json=qj)
        elif existing_id:
            item = await update_item(item_id, status="done" if linked else "importing", progress=1,
                                     track_id=existing_id, warnings=["Уже есть в библиотеке"])
            if linked and item is not None:
                async with session_scope() as s:
                    mirrors = await star_liked(s, [item])
                    await imports_done(s, [item])
                await push_star_mirrors(mirrors)
            await after_import(user_id, linked)
            return

    # 3. Russian tracks listed in Latin (Deezer translit): Cyrillic originals for the search, Russian source order
    pq = q
    if not chosen:
        q, pq = await russian_original(q, meta.get("upc"))
        if pq is not q:
            qj["query"], qj["provider_query"] = q.model_dump(), pq.model_dump()
            await update_item(item_id, query_json=qj)

    if replacement and not chosen:
        await search_replacements(item_id, pq, replacement)
        return

    # 4. providers in order: search → rank → try the best files; the next provider is asked only if needed.
    # An explicit Russian track takes only copies known to be uncensored first (from the sources, then re-uploads
    # by small channels); a possibly censored copy is the last resort.
    stage = staging_dir_for("dl", item_id)
    errors: list[str] = []
    all_cands: list[Candidate] = []
    last_reason = ""
    providers = svc.provider_order(pq, for_download=True)
    mcfg = get_settings().cfg.matching
    guard = bool(meta) and not chosen and needs_uncensored(pq)
    held: list[Candidate] = []
    try:
        if chosen:
            ok, last_reason = await try_candidates(
                item_id, user_id, q, meta, [Candidate(**chosen)], stage, force,
                accept_anyway=accept_anyway or bool(replacement))
            if ok:
                return
        else:
            # Soulseek first: it has lossless files the regular sources lack (`soulseek.format`, FLAC by default)
            if meta and (cands := await soulseek_candidates(pq, item_id)):
                all_cands.extend(cands)
                tries = [c for c in cands if not guard or trusted_original(c, mcfg)][:MAX_TRIES_PER_PROVIDER]
                if tries:
                    ok, last_reason = await try_candidates(item_id, user_id, q, meta, tries, stage, force)
                    if ok:
                        return
            from app.listen import listened_candidate

            # the file the user has just listened to (GET /api/listen) goes first: they get what they heard
            heard = await listened_candidate(meta.get("track_ref"))
            if heard and meta and (not guard or trusted_original(heard, mcfg)):
                ok, last_reason = await try_candidates(item_id, user_id, q, meta, [heard], stage, force)
                if ok:
                    return
            for p in providers:
                cands, err = await search_provider(p, pq, item_id)
                if err:
                    errors.append(err)
                    continue
                all_cands.extend(cands)
                await update_item(item_id, candidates_json=[c.model_dump(mode="json") for c in all_cands[:MAX_SHOWN]])
                if not cands or (not meta and not search_sources):
                    continue
                if search_sources:
                    if classify(cands, mcfg) != "auto":
                        continue
                    cands = [c for c in cands if c.score >= mcfg.auto_threshold]
                tries = cands[:MAX_TRIES_PER_PROVIDER]
                if guard:
                    held += [c for c in tries if not trusted_original(c, mcfg)]
                    tries = [c for c in tries if trusted_original(c, mcfg)]
                    if not tries:
                        continue
                ok, reason = await try_candidates(item_id, user_id, q, meta, tries, stage, force)
                if ok:
                    return
                last_reason = reason or last_reason
            if guard:
                if reups := await search_reuploads(pq, item_id, searched=providers):
                    shown = all_cands[:MAX_SHOWN - min(MAX_SHOWN_REUPLOADS, len(reups))] + reups[:MAX_SHOWN_REUPLOADS]
                    all_cands.extend(reups)
                    await update_item(item_id, candidates_json=[c.model_dump(mode="json") for c in shown])
                    ok, reason = await try_candidates(item_id, user_id, q, meta, reups[:MAX_TRIES_PER_PROVIDER],
                                                      stage, force)
                    if ok:
                        return
                    last_reason = reason or last_reason
                if held:
                    ok, reason = await try_candidates(item_id, user_id, q, meta, held, stage, force,
                                                      warning=MAYBE_CENSORED)
                    if ok:
                        return
                    last_reason = reason or last_reason
    finally:
        cleanup_dir(stage)

    if chosen:
        await update_item(item_id, status="needs_review", error=f"Файл не подошёл ({last_reason})")
    elif not all_cands:
        if errors and len(errors) >= len(providers):
            raise RuntimeError("все источники недоступны: " + "; ".join(errors))
        if search_sources and errors:
            raise RuntimeError("поиск не завершён: " + "; ".join(errors))
        await update_item(item_id, status="needs_review", error="Не найдено ни в одном источнике")
    elif search_sources and not last_reason:
        await update_item(item_id, status="needs_review", error="Нет уверенного совпадения — выберите файл")
    elif not meta and not search_sources:
        sure = classify(all_cands, get_settings().cfg.matching) == "auto"
        await update_item(item_id, status="needs_review",
                          error="Нет записи в каталоге — " + ("подтвердите файл" if sure else "выберите файл"))
    else:
        await update_item(item_id, status="needs_review", error=f"Ни один кандидат не подошёл ({last_reason})")


async def search_replacements(item_id: int, q: TrackQuery, original: dict[str, Any]) -> None:
    """Offer one result per enabled source first, then fill open slots with more versions."""
    names = get_settings().cfg.sources.configured_providers
    providers = [svc.providers[name] for name in names if name in svc.providers and name != "soulseek"]
    results = await asyncio.gather(*(search_provider(p, q, item_id, manual=True) for p in providers),
                                   soulseek_candidates(q, item_id, manual=True))
    *regular, soulseek = results
    groups = [candidates for candidates, _ in regular] + [soulseek]
    shown: list[Candidate] = []
    original_ref = original.get("ref") or ""
    seen_refs = {original_ref.replace("file:yt_reupload:", "file:ytdlp:", 1)} if original_ref else set()
    seen_urls = {original["url"]} if original.get("url") else set()
    while groups and len(shown) < MAX_REPLACEMENT_CHOICES:
        for group in groups:
            while group:
                c = group.pop(0)
                provider = "ytdlp" if c.provider == "yt_reupload" else c.provider
                ref = file_ref(provider, c.provider_id)
                if ref in seen_refs or (c.page_url and c.page_url in seen_urls):
                    continue
                seen_refs.add(ref)
                if c.page_url:
                    seen_urls.add(c.page_url)
                shown.append(c)
                break
            if len(shown) == MAX_REPLACEMENT_CHOICES:
                break
        groups = [group for group in groups if group]
    errors = [error for _, error in regular if error]
    error = None
    if not shown:
        error = "Часть источников недоступна или не вернула файлы" if errors else "Источники не вернули варианты"
    await update_item(item_id, expected_status="searching", status="needs_review", error=error,
                      candidates_json=[c.model_dump(mode="json") for c in shown])


async def soulseek_candidates(q: TrackQuery, item_id: int, *, manual: bool = False) -> list[Candidate]:
    """Soulseek files of the track when that source is on and logged in; otherwise none, and the download goes on
    with the regular sources at once (Soulseek is never waited for)."""
    p = svc.providers.get("soulseek")
    if p is None:
        return []
    if (state := await p.health()) != "ready":
        log.info("download %s: soulseek skipped (%s)", item_id, state)
        return []
    cands, err = await search_provider(p, q, item_id, manual=manual)
    if err:
        log.info("download %s: %s", item_id, err)
    return cands


async def search_provider(p, q: TrackQuery, item_id: int, *, limit: int = 15,
                          enrich_top_n: int | None = None, manual: bool = False) -> tuple[list[Candidate], str | None]:
    """Search one provider, rank its results and enrich the top ones (hitmoz: Explicit, real bitrate).
    Listening asks for fewer results and enrichments (`limit`, `enrich_top_n`): it has to start fast.
    Files uploaded after the source's cutoff (`sources.uploaded_before`) are dropped."""
    cfg = get_settings().cfg.matching
    cutoffs = {} if manual else get_settings().cfg.sources.uploaded_before
    n_enrich = cfg.enrich_top_n if enrich_top_n is None else enrich_top_n
    try:
        query = q.model_copy(update={"duration_s": None}) if manual else q
        raw = await p.search(query, limit=limit)
    except ProviderError as e:
        return [], f"{p.name}: {e}"
    except Exception as e:
        log.warning("provider %s search failed: %r", p.name, e, extra={"item_id": item_id})
        return [], f"{p.name}: {e!r}"
    ranked = rank_candidates(q, [c for c in raw if uploaded_in_time(c, cutoffs)], cfg, manual=manual)
    if ranked and n_enrich:
        top = ranked[:n_enrich]
        enriched = await asyncio.gather(*(p.enrich(c) for c in top), return_exceptions=True)
        top = [e if isinstance(e, Candidate) else c for c, e in zip(top, enriched, strict=True)]
        # the track page may tell the upload date the search didn't
        ranked = rank_candidates(q, [c for c in top if uploaded_in_time(c, cutoffs)] + ranked[n_enrich:], cfg, manual=manual)
    return ranked, None


async def search_reuploads(q: TrackQuery, item_id: int, *, searched: list | None = None) -> list[Candidate]:
    """Re-uploads by small channels known to be uncensored (titled so, or uploaded before the law), best first.
    Sources in `searched` (the regular order already had them) are not asked again."""
    cfg = get_settings().cfg.matching
    providers = [p for p in svc.reupload_providers() if p not in (searched or [])]
    found = await asyncio.gather(*(search_provider(p, q, item_id) for p in providers))
    for _, err in found:
        if err:
            log.info("re-uploads: %s", err, extra={"item_id": item_id})
    return rank_candidates(q, [c for cands, _ in found for c in cands if trusted_original(c, cfg)], cfg)


async def try_candidates(item_id: int, user_id: int, q: TrackQuery, meta: dict[str, Any], cands: list[Candidate],
                         stage: Path, force: bool, *, warning: str | None = None,
                         accept_anyway: bool = False) -> tuple[bool, str]:
    """Download candidates one by one until one passes the post-download check and is imported. `warning` goes
    to the imported track's warnings. `accept_anyway` keeps a duration mismatch as a warning (user confirmed)."""
    pcfg = get_settings().cfg
    last_reason = ""
    for cand in cands:
        provider = svc.providers.get(cand.provider)
        if provider is None:
            continue
        await update_item(item_id, status="downloading", provider=cand.provider,
                          chosen_candidate_json=cand.model_dump(mode="json"), progress=0)
        last_pub = [0.0]
        loop = asyncio.get_running_loop()

        def on_progress(frac: float, _last=last_pub, _loop=loop) -> None:
            # may be called from a worker thread (yt-dlp)
            if frac - _last[0] >= 0.05 or frac >= 1:
                _last[0] = frac
                _loop.call_soon_threadsafe(
                    lambda f=round(frac, 3): _loop.create_task(update_item(item_id, progress=f))
                )

        try:
            path = await provider.fetch(cand, stage, on_progress=on_progress)  # type: ignore[call-arg]
        except Exception as e:
            last_reason = f"{cand.provider}: {e}"
            log.warning("fetch failed %s: %r", cand.page_url, e, extra={"item_id": item_id})
            continue
        check = await probe.postcheck(path, q.duration_s or cand.duration_s, pcfg.matching.duration_tolerance_s,
                                      pcfg.postcheck.silence_warn_s)
        if not check.ok:
            if accept_anyway and check.reason and check.reason.startswith("Длительность"):
                check = check.model_copy(update={
                    "ok": True,
                    "warnings": [check.reason, *check.warnings],
                    "reason": None,
                })
            else:
                last_reason = f"{cand.provider}: {check.reason}"
                path.unlink(missing_ok=True)
                continue
        await import_downloaded(item_id, user_id, q, meta, cand, path, check, force, warning=warning)
        if accept_anyway:
            async with session_scope() as s:
                item = await s.get(DownloadItem, item_id)
                if item is not None and (item.query_json or {}).get("accept_anyway"):
                    item.query_json = {k: v for k, v in (item.query_json or {}).items() if k != "accept_anyway"}
        return True, ""
    return False, last_reason


async def import_downloaded(item_id: int, user_id: int, q: TrackQuery, meta: dict[str, Any], cand: Candidate,
                            path: Path, check: probe.PostcheckResult, force: bool, *, warning: str | None = None) -> None:
    await update_item(item_id, status="tagging", progress=1)
    info = check.info
    async with session_scope() as s:
        item = await s.get(DownloadItem, item_id)
        replace_query = (item.query_json or {}) if item else {}
    replace_id = replace_query.get("replace_track_id")
    replace_path = replace_query.get("replace_library_path")
    if replace_id or replace_path:
        async with library_lock, session_scope() as s:
            track = await s.get(Track, replace_id) if replace_id else Track(
                path=replace_path, title=q.title, artist=q.artist, nd_song_id=replace_query.get("replace_song_id"))
            item = await s.get(DownloadItem, item_id)
            if item is None or item.status == "cancelled":
                return
            if track is None:
                raise PermanentError("Трек для замены отсутствует")
            warnings = list(check.warnings) + ([warning] if warning else [])
            if not await replace_audio(s, item, track, path, info or await probe.probe(path), source=cand.provider,
                                       source_url=cand.page_url, source_date=cand.upload_date, warnings=warnings):
                return
            song_id = track.nd_song_id
            catalog_id = track.deezer_track_id
        from app.listen import forget

        refs = {r for r in (meta.get("track_ref"), f"dz:{catalog_id}" if catalog_id else None,
                            f"nd:{song_id}" if song_id else None) if r}
        for ref in refs:
            await forget(ref)
        bus.publish_library_change({"kind": "changed", "track_id": replace_id, "replaced_refs": list(refs)})
        if not replace_id:
            bus.publish(user_id, "download", item_out(item, links=(song_id, None)).model_dump(mode="json"))
        await after_import(user_id, linked=False)
        return
    if get_settings().download_as_aac:
        path, info = await probe.compact_aac(path, info or await probe.probe(path), DOWNLOAD_AAC_KBPS)
    cover = await fetch_cover(meta.get("cover_url") or cand.cover_url)
    release_date = _parse_date(meta.get("release_date"))
    single = not meta.get("album")
    spec = ImportSpec(
        artist=q.artist,
        title=q.title,
        artists=meta.get("artists") or [],
        album=meta.get("album") or q.title,
        album_artist=meta.get("album_artist") or q.artist,
        year=meta.get("year") or (release_date.year if release_date else cand.year),
        release_date=release_date,
        release_type={"compile": "compilation"}.get(meta.get("record_type", ""), meta.get("record_type"))
        or ("single" if single else "album"),
        track_no=meta.get("track_no") or (1 if single else None),
        track_total=meta.get("track_total"),
        disc_no=meta.get("disc_no") or 1,
        genre=meta.get("genre"),
        isrc=meta.get("isrc") or q.isrc,
        explicit=meta.get("explicit") if meta.get("explicit") is not None else cand.explicit,
        deezer_track_id=meta.get("deezer_track_id"),
        deezer_album_id=meta.get("deezer_album_id"),
        upc=meta.get("upc"),
        cover=cover,
        source=cand.provider,
        source_url=cand.page_url,
        source_upload_date=cand.upload_date,
        duration_s=round(info.duration_s) if info and info.duration_s else q.duration_s,
        bitrate_kbps=info.bitrate_kbps if info else cand.bitrate_kbps,
        codec=info.codec if info else None,
        warnings=list(check.warnings or []) + ([warning] if warning else []),
        added_by=user_id,
        force=force,
    )
    await update_item(item_id, status="importing")
    async with session_scope() as s:
        track = await import_file(s, path, spec)
        track_id = track.id
    await update_item(item_id, track_id=track_id, warnings=spec.warnings, error=None)
    bus.publish(user_id, "library", {"kind": "imported", "track_id": track_id})
    if meta.get("track_ref"):
        from app.listen import forget

        await forget(meta["track_ref"])  # from now on listening plays the library file
    await after_import(user_id, linked=False)


async def after_import(user_id: int, linked: bool) -> None:
    if linked:
        await process_playlist_adds()
    else:
        async with session_scope() as s:
            await enqueue_scan(s)
    notify()


@on_final_failure("download_item")
async def _download_failed(job: Job, exc: Exception) -> None:
    await update_item(int(job.payload_json["item_id"]), status="failed", error=f"{exc}"[:500])
    await process_playlist_adds()


# --- scan + link + playlists ---------------------------------------------------------------------


async def enqueue_scan(s: AsyncSession) -> None:
    pending = (
        await s.execute(select(Job.id).where(Job.kind == "nd_scan", Job.status == "queued").limit(1))
    ).scalar_one_or_none()
    if pending is None:
        await enqueue(s, "nd_scan", {}, delay_s=1)


_scan_lock = asyncio.Lock()
_playlist_adds_lock = asyncio.Lock()


@handler("nd_scan")
async def handle_scan(job: Job) -> None:
    passes = int((job.payload_json or {}).get("pass") or 0)
    async with _scan_lock:
        nd = admin_client()
        try:
            await nd.scan_and_wait(poll_s=get_settings().nd_scan_poll_s)
            linked = await link_unlinked(nd)
        finally:
            await nd.aclose()
    log.info("navidrome scan done, linked %s tracks", linked)
    mirrors: list[StarMirror] = []
    async with session_scope() as s:
        # items whose track is now visible in Navidrome are done
        rows = (
            await s.execute(
                select(DownloadItem, Track.nd_song_id, Track.path)
                .join(Track, Track.id == DownloadItem.track_id)
                .where(DownloadItem.status == "importing")
            )
        ).all()
        done_items = []
        waiting_items = []
        for item, nd_id, path in rows:
            if nd_id:
                item.status = "done"
                item.error = None
                done_items.append(item)
            elif passes >= SCAN_PASSES:
                exists = (get_settings().library_dir / path).is_file()
                item.error = (
                    "Файл сохранён, но Navidrome не добавил его в библиотеку"
                    if exists else "Файл отсутствует в папке библиотеки"
                )
                waiting_items.append(item)
        await s.flush()
        changed_items = [*done_items, *waiting_items]
        links = await item_links(s, changed_items)
        for item in changed_items:
            bus.publish(item.user_id, "download", item_out(item, links=links[item.id]).model_dump(mode="json"))
        mirrors = await star_liked(s, done_items)
        await imports_done(s, changed_items)
        await mixes_done(s, done_items)
        still = (
            await s.execute(select(func.count()).select_from(Track).where(Track.nd_song_id.is_(None)))
        ).scalar_one()
    await push_star_mirrors(mirrors)
    await process_playlist_adds()
    if not still:
        return
    # Navidrome may need another pass (file just landed while the scan was running) — a few, not forever: each pass is
    # a new job (its `attempts` start at 0), so the passes are counted in the payload. A file landing later enqueues
    # a scan of its own.
    if passes < SCAN_PASSES:
        async with session_scope() as s:
            await enqueue(s, "nd_scan", {"pass": passes + 1}, delay_s=10)
        notify()
    else:
        log.warning("navidrome scan: %s tracks still not found in Navidrome", still)


def _same_path(nd_path: str | None, rel: str) -> bool:
    """Navidrome reports the real path with its music folder prefix (e.g. `/music/Artist/...`)."""
    if not nd_path:
        return False
    nd_path, rel = _nfc(nd_path), _nfc(rel)
    return nd_path == rel or nd_path.endswith("/" + rel)


async def link_unlinked(nd) -> int:
    """Find Navidrome song ids for tracks that don't have one yet (search3 by title, match by real path).

    HTTP runs outside a DB transaction so cancel/download writers are not blocked for minutes.
    """
    async with session_scope() as s:
        rows = list(
            (await s.execute(select(Track).where(Track.nd_song_id.is_(None)).limit(500))).scalars()
        )
        snaps = [(t.id, t.title, t.album, t.artist, t.path, t.duration_s) for t in rows]

    claimed: set[str] = set()
    updates: list[tuple[int, str]] = []
    for tid, title, album, artist, path, duration_s in snaps:
        hit = None
        # NFC: Navidrome finds nothing by a decomposed title («и» + U+0306 for «й»); its album and artist are
        # asked next for a title it still can't find
        for i, q in enumerate(dict.fromkeys(_nfc(x) for x in (title, album, artist) if x and x.strip())):
            try:
                res = await nd.search3(q, song_count=100)
            except Exception as e:
                log.warning("search3 failed for track %s: %r", tid, e)
                continue
            songs = res.get("song", [])
            hit = next((x for x in songs if _same_path(x.get("path"), path)), None)
            if hit is None and i == 0:
                hit = next(
                    (
                        x for x in songs
                        if _nfc(x.get("title")) == _nfc(title) and _nfc(x.get("album")) == _nfc(album)
                        and (duration_s is None or abs((x.get("duration") or 0) - duration_s) <= 2)
                        and x["id"] not in claimed
                    ),
                    None,
                )
            if hit:
                break
        if hit:
            updates.append((tid, hit["id"]))
            claimed.add(hit["id"])

    if not updates:
        return 0
    async with session_scope() as s:
        n = 0
        for tid, nd_id in updates:
            t = await s.get(Track, tid)
            if t is None or t.nd_song_id:
                continue
            t.nd_song_id = nd_id
            n += 1
        return n


def _nfc(text: str | None) -> str:
    return unicodedata.normalize("NFC", text or "")


async def imports_done(s: AsyncSession, items: list[DownloadItem]) -> None:
    if any((i.query_json or {}).get("import") for i in items):
        from app.imports.core import downloads_done

        await downloads_done(s, items)


async def mixes_done(s: AsyncSession, items: list[DownloadItem]) -> None:
    if any((i.query_json or {}).get("mix") for i in items):
        from app.mixes.core import downloads_changed

        await downloads_changed(s, items)


@dataclass(frozen=True)
class StarMirror:
    """Navidrome ♥ sync claimed in the DB transaction; pushed after that transaction commits."""

    user_id: int
    song_ids: tuple[str, ...]
    unstar_ids: tuple[str, ...] = ()


async def star_liked(s: AsyncSession, items: list[DownloadItem]) -> list[StarMirror]:
    """Record ♥ ledger updates for finished downloads. Returns Navidrome mirrors to push after commit."""
    liked = [i for i in items if i.track_id]
    if not liked:
        return []
    old = {i.id: i.query_json["replaces"] for i in liked if i.query_json.get("replaces")}
    songs = dict((await s.execute(select(Track.id, Track.nd_song_id).where(
        Track.id.in_({i.track_id for i in liked} | set(old.values()))))).all())
    by_user: dict[int, list[str]] = {}
    off_by_user: dict[int, list[str]] = {}
    for i in liked:
        if nd_id := songs.get(i.track_id):
            from app.favorites import record, remember, snapshot
            from app.api.schemas import FavoriteTarget
            from app.models import PlayEvent

            i = await s.get(DownloadItem, i.id, populate_existing=True)
            if i is None:
                continue
            if not i.query_json.get("star") or i.query_json.get("star_cancelled"):
                continue
            ref = item_ref(i)
            target = FavoriteTarget(ref=ref, nd_song_id=nd_id, target_data=i.query_json.get("query"))
            extra = [f"nd:{songs[old[i.id]]}"] if i.id in old and songs.get(old[i.id]) else []
            original = (await s.execute(select(PlayEvent).where(PlayEvent.user_id == i.user_id,
                PlayEvent.event_id == i.query_json.get("star_event_id")))).scalar_one_or_none()
            if original and original.ref:
                extra.append(f"ref:{original.ref}")  # a picked provider file may acquire a catalog ref later
            await remember(s, target, extra_aliases=extra)
            states = await snapshot(s, i.user_id)
            state = next((x for x in states.values() if x.target_type == "track" and
                          (x.nd_id == nd_id or ref and x.ref == ref)), None)
            if state and not state.liked:
                # A terminal failure rolls back the promise, but a successful manual retry may restore it.
                if original is None or state.event.event_id != original.event_id:
                    continue
                event = await record(s, i.user_id, target, True, operation=f"retry:{original.event_id}",
                                     client="hub", context="download:retry", mirror_pending=True)
                i.query_json = {**i.query_json, "star_event_id": event.event_id}
            i.query_json = {**i.query_json, "star_failed": False}
            by_user.setdefault(i.user_id, []).append(nd_id)
            if (off := songs.get(old.get(i.id))) and off != nd_id:
                off_by_user.setdefault(i.user_id, []).append(off)
    return [
        StarMirror(user_id=uid, song_ids=tuple(songs_), unstar_ids=tuple(off_by_user.get(uid) or ()))
        for uid, songs_ in by_user.items()
    ]


async def push_star_mirrors(mirrors: list[StarMirror]) -> None:
    """Apply claimed ♥ mirrors to Navidrome after the ledger transaction has committed."""
    if not mirrors:
        return
    from app.auth import user_navidrome
    from app.favorites import snapshot

    for m in mirrors:
        async with session_scope() as s:
            user = await s.get(User, m.user_id)
            if user is None:
                continue
            nd = user_navidrome(user)
        try:
            await nd.star(song_ids=list(m.song_ids))
            async with session_scope() as s:
                for state in (await snapshot(s, m.user_id)).values():
                    if state.target_type == "track" and state.nd_id in m.song_ids:
                        state.event.mirror_pending = False
            bus.publish(m.user_id, "library", {"kind": "starred", "song_ids": list(m.song_ids)})
            if m.unstar_ids:
                await nd.unstar(song_ids=list(m.unstar_ids))
                bus.publish(m.user_id, "library", {"kind": "unstarred", "song_ids": list(m.unstar_ids)})
        except Exception as e:
            log.warning("star after download failed for user %s: %r", m.user_id, e)
        finally:
            await nd.aclose()


def insert_playlist_songs(current: list[str], entries: list[tuple[str | None, str]]) -> list[str]:
    """Insert newly ready songs before their next persisted anchor, preserving unrelated playlist entries."""
    songs = list(current)
    cursor = len(songs)
    for applied, song in reversed(entries):
        if applied:
            # Search backwards: the playlist may already have contained another copy of this song.
            cursor = next((i for i in range(cursor - 1, -1, -1) if songs[i] == applied), cursor)
        else:
            songs.insert(cursor, song)
    return songs


@dataclass(frozen=True)
class _PlaylistAddRow:
    add_id: int
    item_status: str
    applied_song_id: str | None
    nd_song_id: str | None


@dataclass(frozen=True)
class _PlaylistGroupPlan:
    user_id: int
    playlist_id: str
    entries: tuple[_PlaylistAddRow, ...]


async def playlist_adds_loop() -> None:
    """Recover pending additions on startup and retry Navidrome failures without another download or scan."""
    while True:
        try:
            await process_playlist_adds()
        except Exception:
            log.exception("pending playlist additions failed")
        await asyncio.sleep(30)


async def process_playlist_adds() -> None:
    """Wait for active downloads, pass manual review, and insert a reviewed song back into its requested place.

    Claim/outbox: read a plan, call Navidrome with no open DB transaction, then write results in short sessions.
    """
    async with _playlist_adds_lock:
        plans = await _load_playlist_plans()
        for plan in plans:
            await _apply_playlist_plan(plan)


async def _load_playlist_plans() -> list[_PlaylistGroupPlan]:
    async with session_scope() as s:
        rows = (
            await s.execute(
                select(PendingPlaylistAdd, DownloadItem, Track)
                .join(DownloadItem, DownloadItem.id == PendingPlaylistAdd.download_item_id)
                .outerjoin(Track, Track.id == DownloadItem.track_id)
                .order_by(PendingPlaylistAdd.playlist_id, DownloadItem.batch_id,
                          PendingPlaylistAdd.position, PendingPlaylistAdd.id)
            )
        ).all()
        groups: dict[tuple[int, str], list[_PlaylistAddRow]] = {}
        for add, item, track in rows:
            groups.setdefault((add.user_id, add.playlist_id), []).append(
                _PlaylistAddRow(
                    add_id=add.id,
                    item_status=item.status,
                    applied_song_id=add.applied_song_id,
                    nd_song_id=track.nd_song_id if track is not None else None,
                )
            )
        return [
            _PlaylistGroupPlan(user_id=uid, playlist_id=pid, entries=tuple(entries))
            for (uid, pid), entries in groups.items()
        ]


async def _apply_playlist_plan(plan: _PlaylistGroupPlan) -> None:
    from app.auth import user_navidrome

    ready: list[tuple[int, str, str | None]] = []  # add_id, song, previous applied anchor
    for row in plan.entries:
        if row.applied_song_id:
            ready.append((row.add_id, row.applied_song_id, row.applied_song_id))
            continue
        if row.item_status in ("failed", "cancelled", "needs_review"):
            continue
        if row.nd_song_id:
            ready.append((row.add_id, row.nd_song_id, None))
            continue
        break  # active downloads still finish in order
    new = [(add_id, song) for add_id, song, applied in ready if applied is None]
    if new:
        async with session_scope() as s:
            user = await s.get(User, plan.user_id)
            if user is None:
                return
            nd = user_navidrome(user)
        try:
            if any(applied for _, _, applied in ready):
                current = [e["id"] for e in (await nd.get_playlist(plan.playlist_id)).get("entry", [])]
                songs = insert_playlist_songs(current, [(applied, song) for _, song, applied in ready])
                await nd.replace_playlist_songs(plan.playlist_id, songs)
                await _mark_playlist_applied(new)
            else:
                for k in range(0, len(new), 300):
                    chunk = new[k:k + 300]
                    await nd.update_playlist(plan.playlist_id, add=[song for _, song in chunk])
                    # Persist each successful chunk so a later failure cannot duplicate it on retry.
                    await _mark_playlist_applied(chunk)
        except Exception as e:
            log.warning("playlist %s add failed: %r", plan.playlist_id, e)
            return
        finally:
            await nd.aclose()
    await _cleanup_playlist_group(plan.user_id, plan.playlist_id)


async def _mark_playlist_applied(chunk: list[tuple[int, str]]) -> None:
    async with session_scope() as s:
        for add_id, song in chunk:
            add = await s.get(PendingPlaylistAdd, add_id)
            if add is not None:
                add.applied_song_id = song


async def _cleanup_playlist_group(user_id: int, playlist_id: str) -> None:
    async with session_scope() as s:
        rows = (
            await s.execute(
                select(PendingPlaylistAdd, DownloadItem)
                .join(DownloadItem, DownloadItem.id == PendingPlaylistAdd.download_item_id)
                .where(PendingPlaylistAdd.user_id == user_id, PendingPlaylistAdd.playlist_id == playlist_id)
                .order_by(DownloadItem.batch_id, PendingPlaylistAdd.position, PendingPlaylistAdd.id)
            )
        ).all()
        blocked = False
        for add, item in rows:
            if item.status in ("failed", "cancelled") or (add.applied_song_id and not blocked):
                await s.delete(add)
            elif not add.applied_song_id:
                blocked = True


# --- batch expansion ------------------------------------------------------------------------------


async def create_items(
    s: AsyncSession,
    batch: DownloadBatch,
    entries: list[tuple[TrackQuery, dict[str, Any], Candidate | None]],
    *,
    force: bool = False,
    star: bool = False,
    start_position: int = 0,
    favorite_events: dict[str, str] | None = None,
) -> int:
    for i, (q, meta, cand) in enumerate(entries):
        query_json: dict[str, Any] = {"query": q.model_dump(), "meta": meta}
        if star:
            query_json["star"] = True  # ♥: star the song once it is in Navidrome (`star_liked`)
            if batch.origin == "assistant":
                query_json.update(favorite_client="assistant", favorite_context="assistant:bulk" if len(entries) > 1 else "assistant")
        item = DownloadItem(
            batch_id=batch.id,
            user_id=batch.user_id,
            query_json=query_json,
            chosen_candidate_json=cand.model_dump(mode="json") if cand else None,
            force=force,
        )
        s.add(item)
        await s.flush()
        if star:
            from app.favorites import download_requested, snapshot
            ref = item_ref(item)
            if favorite_events and ref in favorite_events:
                current = await snapshot(s, batch.user_id)
                state = next((x for x in current.values() if x.ref == ref and x.target_type == "track"), None)
                item.query_json = {**item.query_json, "star_event_id": favorite_events[ref],
                                   "star": bool(state and state.liked), "star_cancelled": not bool(state and state.liked)}
                if state is None or not state.liked:
                    # This quiet download was cancelled before expansion finished.
                    item.status = "cancelled"
            else:
                await download_requested(s, item)
        if batch.target_playlist_id:
            s.add(PendingPlaylistAdd(playlist_id=batch.target_playlist_id, user_id=batch.user_id,
                                     download_item_id=item.id, position=start_position + i))
        if item.status != "cancelled":
            await enqueue(s, "download_item", {"item_id": item.id})
    return len(entries)


def query_from_track(t: CatalogTrack) -> TrackQuery:
    return TrackQuery(artist=t.artist, title=t.title, album=t.album_title, duration_s=t.duration_s, isrc=t.isrc,
                      explicit=t.explicit)


async def get_catalog_album(ref: str) -> CatalogAlbum:
    src, id_ = split_ref(ref)
    if src == "dz" and svc.deezer:
        return await svc.deezer.get_album(id_)
    if src == "hm" and svc.hitmoz_catalog:
        return await svc.hitmoz_catalog.get_album(id_)
    raise PermanentError(f"unknown album ref {ref}")


@handler("expand_batch")
async def handle_expand_batch(job: Job) -> None:
    p = job.payload_json
    album_refs: list[str] = list(p.get("album_refs") or [])
    if p.get("artist_ref"):
        src, id_ = split_ref(p["artist_ref"])
        types = set(p.get("record_types") or ["album", "single", "ep"])
        page = await (svc.deezer.get_artist_page(id_) if src == "dz" else svc.hitmoz_catalog.get_artist(id_))
        # oldest first, so singles that are later included in an album don't win the album slot
        album_refs += [a.ref for a in sorted(page.albums, key=lambda a: a.release_date or date.min)
                       if a.record_type in types]
    entries: list[tuple[TrackQuery, dict[str, Any], Candidate | None]] = []
    seen: set[str] = set()
    for ref in album_refs:
        try:
            album = await get_catalog_album(ref)
        except (CatalogNotFound, PermanentError) as e:  # one dead ref must not sink the whole batch
            log.warning("expand_batch %s: skip album %s: %r", p["batch_id"], ref, e)
            continue
        for t in album.tracks or []:
            key = t.isrc or f"{t.artist}|{t.title}".casefold()
            if key in seen:
                continue
            seen.add(key)
            entries.append((query_from_track(t), meta_from_catalog(t, album), None))
    for ref in p.get("track_refs") or []:
        src, id_ = split_ref(ref)
        if src != "dz" or svc.deezer is None:
            continue
        try:
            t = await svc.deezer.get_track(id_)
        except CatalogNotFound as e:
            log.warning("expand_batch %s: skip track %s: %r", p["batch_id"], ref, e)
            continue
        entries.append((query_from_track(t), meta_from_catalog(t), None))
    async with session_scope() as s:
        batch = await s.get(DownloadBatch, int(p["batch_id"]))
        if batch is None:
            return
        await create_items(s, batch, entries, force=bool(p.get("force")), star=bool(p.get("star")),
                           start_position=int(p.get("position", 0)), favorite_events=p.get("favorite_events"))
    notify()
    bus.publish(batch.user_id, "batch", {"batch_id": batch.id, "queued": len(entries)})
