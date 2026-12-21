"""Imports through the HTTP API: preview → matching → ♥ and playlists in the service's order → downloads below the
user's work. The service is a ready snapshot (its parsing: test_import_yandex.py), the catalog is FakeDeezer,
Navidrome a mock that keeps playlists and the order of stars. Downloads are not run (no ffmpeg needed): the tests
look at what is queued and play its end by hand.
"""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
import respx
from sqlalchemy import select

from tests.support import FakeDeezer, FakeProvider, app_client, cand


def track(artist: str, title: str, duration_s: int | None = 200, **extra) -> dict:
    return {"artist": artist, "artists": [artist], "title": title, "duration_s": duration_s, **extra}


OSEN = track("ДДТ", "Осень", 260)  # in the library (ndB)
KROVI = track("Кино", "Группа крови", 245)  # in the catalog (dz:100)
GOROD = track("Аквариум", "Город золотой", 190)  # in the library (ndA)
NONE = track("Неизвестный", "Нет такого", 180)  # nowhere


def snapshot():
    from app.imports.sources.base import SnapCollection, SnapItem, Snapshot

    return Snapshot(account="ivan", collections=[
        # newest like first, as Yandex lists them: Город золотой is the oldest
        SnapCollection("likes", "likes", "Мне нравится", [
            SnapItem("2", OSEN), SnapItem("1", KROVI), SnapItem("3", GOROD)]),
        SnapCollection("playlist", "77:1001", "Дорога", [
            SnapItem("1", KROVI), SnapItem("3", GOROD), SnapItem("9", NONE), SnapItem("2", OSEN)]),
        SnapCollection("albums", "albums", "Альбомы", [SnapItem("500", {"artist": "Кино", "title": "Группа крови"})]),
        SnapCollection("artists", "artists", "Исполнители", [SnapItem("600", {"name": "Кино"})]),
        SnapCollection("dislikes", "dislikes", "Не нравится", [SnapItem("8", track("Кто-то", "Что-то"))]),
    ])


@pytest.mark.parametrize("suffix", ["", " (из фильма «Город»)", " (prod. by Producer)"],
                         ids=["latin-only", "soundtrack", "producer"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_import_matches_hitmoz_after_deezer_miss(monkeypatch, suffix, enabled):
    from app.config import get_settings
    from app.imports.resolve import catalog_track
    from app.services import svc

    def search(q):
        if q.title == "Midnight":
            candidate = cand("7", "https://audio.test/7", title="Midnight")
            return [candidate.model_copy(update={"artist": "Example", "duration_s": 200})]
        return []

    deezer = FakeDeezer()
    hitmoz = FakeProvider(cands=search)
    monkeypatch.setattr(svc, "deezer", deezer)
    monkeypatch.setattr(svc, "providers", {"hitmoz": hitmoz})
    sources = get_settings().cfg.sources
    monkeypatch.setattr(sources, "ru", ["hitmos_fm"])
    monkeypatch.setattr(sources, "default", ["hitmoz"] if enabled else ["hitmos_fm"])

    result = await catalog_track(track("Example", f"Midnight{suffix}"))

    assert deezer.searched == (2 if suffix else 1)
    assert hitmoz.searched == int(enabled)
    assert (result.match, result.ref) == (("probable", "hm:7") if enabled else ("not_found", None))


@pytest.fixture
async def env(hub_env, monkeypatch):
    from app.imports.sources import yandex
    from app.main import create_app
    from app.services import svc

    state: dict = {"playlists": {}, "stars": [], "star_log": [], "fetches": []}

    def nd_handler(request: httpx.Request) -> httpx.Response:
        ep = request.url.path.rsplit("/", 1)[-1]
        p = request.url.params
        ok = {"status": "ok", "version": "1.16.1"}

        def reply(**body) -> httpx.Response:
            return httpx.Response(200, json={"subsonic-response": {**ok, **body}})

        if ep == "getUser":
            return reply(user={"adminRole": True})
        if ep == "createPlaylist":
            pid = p.get("playlistId") or f"pl{len(state['playlists']) + 1}"
            name = p.get("name") or state["playlists"].get(pid, {}).get("name")
            state["playlists"][pid] = {"name": name, "songs": p.get_list("songId")}  # with an id: replaces
            return reply(playlist={"id": pid, "name": name})
        if ep == "updatePlaylist":
            state["playlists"][p["playlistId"]]["songs"] += p.get_list("songIdToAdd")
            return reply()
        if ep in ("star", "unstar"):
            ids = p.get_list("id")
            state["star_log"].append((ep, ids))
            state["stars"] = [x for x in state["stars"] if x not in ids] + (ids if ep == "star" else [])
            return reply()
        if ep == "getStarred2":
            return reply(starred2={"song": [{"id": i} for i in state["stars"]]})
        return reply()

    def fake_fetch(token, login):
        state["fetches"].append((token, login))
        return state.get("snapshot") or snapshot()

    monkeypatch.setattr(yandex, "fetch", fake_fetch)
    app = create_app()
    async with app.router.lifespan_context(app):
        svc.providers = {"hitmoz": FakeProvider("hitmoz", [])}
        svc.deezer = FakeDeezer()
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="navidrome.test").mock(side_effect=nd_handler)
            async with app_client(app) as client:
                await add_library_track(GOROD, "ndA")
                await add_library_track(OSEN, "ndB")
                yield {"client": client, "state": state, "mock": mock}


async def add_library_track(raw: dict, nd_song_id: str) -> int:
    from app.db import session_scope
    from app.matching.normalize import fingerprint
    from app.models import Track

    async with session_scope() as s:
        t = Track(uid=str(uuid.uuid4()), path=f"{raw['artist']}/{raw['title']}.mp3", nd_song_id=nd_song_id,
                  artist=raw["artist"], title=raw["title"], duration_s=raw["duration_s"],
                  fingerprint=fingerprint(raw["artist"], raw["title"]))
        s.add(t)
        await s.flush()
        return t.id


async def run_imports(max_jobs: int = 50) -> None:
    """Runs the queued import jobs (not downloads), delays ignored; a job put back to wait (`RetryLater`) stops it."""
    from app.db import session_scope
    from app.jobs.queue import run_job
    from app.models import Job

    seen: set[int] = set()
    for _ in range(max_jobs):
        async with session_scope() as s:
            job = (await s.execute(select(Job).where(Job.status == "queued", Job.kind.like("import_%"))
                                   .order_by(Job.id).limit(1))).scalar_one_or_none()
            if job is None or job.id in seen:
                return
            seen.add(job.id)
            job.status, job.attempts = "running", job.attempts + 1
        await run_job(job)


async def jobs(kind: str) -> list:
    from app.db import session_scope
    from app.models import Job

    async with session_scope() as s:
        return list((await s.execute(select(Job).where(Job.kind == kind, Job.status == "queued"))).scalars())


async def prepared(c: httpx.AsyncClient) -> dict:
    r = await c.post("/api/imports", json={"source": "yandex", "method": "token", "token": "secret-token"})
    assert r.status_code == 200, r.text
    await run_imports()
    r = await c.get(f"/api/imports/{r.json()['id']}")
    assert r.json()["status"] == "preview", r.json()
    return r.json()


async def test_concurrent_import_matches_share_the_source_mapping(env, monkeypatch):
    from app.db import session_scope
    from app.imports.resolve import resolve_track
    from app.models import SourceMap
    from app.services import svc

    # Both collections miss the cache before the catalog answers; no timing sleeps.
    both_searching = asyncio.Event()
    calls = 0
    search = svc.deezer.search_tracks

    async def together(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            both_searching.set()
        await both_searching.wait()
        return await search(*args, **kwargs)

    monkeypatch.setattr(svc.deezer, "search_tracks", together)

    async def match():
        async with session_scope() as s:
            return await resolve_track(s, "yandex", "same-track", KROVI)

    results = await asyncio.wait_for(asyncio.gather(match(), match()), timeout=1)
    assert [(r.match, r.ref) for r in results] == [("exact", "dz:100"), ("exact", "dz:100")]
    async with session_scope() as s:
        rows = list((await s.execute(select(SourceMap))).scalars())
        assert [(r.source, r.kind, r.external_id, r.ref) for r in rows] == [
            ("yandex", "track", "same-track", "dz:100")
        ]


async def items(c: httpx.AsyncClient, imp: dict, **params) -> list[dict]:
    r = await c.get(f"/api/imports/{imp['id']}/items", params=params)
    assert r.status_code == 200, r.text
    return r.json()["items"]


async def test_spotify_export_preview_and_economy_import_preserve_playlist_order(env):
    def track(raw, key):
        return {"track": {"artistName": raw["artist"], "trackName": raw["title"],
                          "trackUri": f"spotify:track:{key}"}}

    import json

    playlists = {"playlists": [{"name": "Spotify mix", "items": [
        track(OSEN, "AB1"), {"episode": {"episodeName": "Podcast"}}, track(GOROD, "AB2"), track(OSEN, "AB1"),
    ]}]}
    library = {"tracks": [{"artist": GOROD["artist"], "track": GOROD["title"], "uri": "spotify:track:AB2"}]}
    client = env["client"]
    response = await client.post("/api/imports/spotify", files=[
        ("files", ("Playlist1.json", json.dumps(playlists), "application/json")),
        ("files", ("YourLibrary.json", json.dumps(library), "application/json")),
    ])
    assert response.status_code == 200, response.text
    imp = response.json()
    assert (imp["source"], imp["method"], imp["status"]) == ("spotify", "file", "preview")
    assert imp["stats"]["tracks"] == imp["stats"]["owned"] == 2
    response = await client.post(f"/api/imports/{imp['id']}/start", json={
        "mode": "economy", "collection_ids": [c["id"] for c in imp["collections"]],
    })
    assert response.status_code == 200, response.text
    await run_imports()
    assert any(p["name"] == "Spotify mix" and p["songs"] == ["ndB", "ndA"]
               for p in env["state"]["playlists"].values())
    assert "ndA" in env["state"]["stars"]
    assert (await client.post(f"/api/imports/{imp['id']}/sync")).status_code == 409


@pytest.mark.parametrize(("aac", "bytes_per_second"), [(False, 40_000), (True, 20_000)])
async def test_preview_counts_what_the_library_has(env, monkeypatch, aac, bytes_per_second):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "download_as_aac", aac)
    c = env["client"]
    imp = await prepared(c)
    assert "secret-token" not in str(imp) and imp["has_token"] and imp["account"] == "ivan"
    assert env["state"]["fetches"] == [("secret-token", None)]
    assert [(x["kind"], x["title"], x["count"], x["owned"]) for x in imp["collections"]] == [
        ("likes", "Мне нравится", 3, 2), ("playlist", "Дорога", 4, 2), ("albums", "Альбомы", 1, 0),
        ("artists", "Исполнители", 1, 0), ("dislikes", "Не нравится", 1, 0)]
    st = imp["stats"]
    # distinct tracks of likes and playlists: Осень and Город золотой are owned, the other two would be downloaded
    assert (st["tracks"], st["owned"], st["to_download"]) == (4, 2, 2)
    assert st["est_bytes"] == (245 + 180) * bytes_per_second and st["free_bytes"] > 0
    from app.services import svc

    assert svc.deezer.searched == 0  # nothing is matched against the catalog before the user starts


async def test_economy_import_likes_and_playlists_in_order(env):
    from app.db import session_scope
    from app.jobs.downloads import imports_done
    from app.models import DownloadItem, Import

    c, state = env["client"], env["state"]
    imp = await prepared(c)
    r = await c.post(f"/api/imports/{imp['id']}/start",
                     json={"collection_ids": [x["id"] for x in imp["collections"]], "mode": "economy"})
    assert r.status_code == 200, r.text
    await run_imports()
    imp = (await c.get(f"/api/imports/{imp['id']}")).json()
    assert imp["status"] == "done" and not imp["has_token"]  # nothing to download: done; the sign-in is gone

    rows = {(x["collection_id"], x["title"]): x for x in await items(c, imp)}
    likes, playlist = imp["collections"][0]["id"], imp["collections"][1]["id"]
    assert (rows[likes, "Группа крови"]["status"], rows[likes, "Группа крови"]["match"]) == ("waiting", "exact")
    assert rows[likes, "Группа крови"]["ref"] == "dz:100"
    assert (rows[playlist, "Нет такого"]["status"], rows[playlist, "Нет такого"]["match"]) == ("not_found", "not_found")
    assert rows[playlist, "Город золотой"]["nd_song_id"] == "ndA"
    assert rows[imp["collections"][4]["id"], "Что-то"]["status"] == "skipped"  # a dislike is only kept

    # the playlist holds what the library has, in Yandex's order; ♥ — again one by one from the oldest like
    assert state["playlists"] == {"pl1": {"name": "Дорога", "songs": ["ndA", "ndB"]}}
    assert state["star_log"][-2:] == [("star", ["ndA"]), ("star", ["ndB"])]
    assert state["stars"] == ["ndA", "ndB"]
    # the liked track the library lacks shows ♥ by its catalog ref
    stars = (await c.get("/api/starred")).json()
    assert {k: stars[k] for k in ("song_ids", "album_ids", "artist_ids", "refs")} == {
        "song_ids": ["ndA", "ndB"], "album_ids": [], "artist_ids": [], "refs": ["dz:100"]}
    assert len(stars["subjects"]) == 3 and all(x["provenance"] == "import" for x in stars["subjects"])
    assert await jobs("download_item") == []

    # listened to: downloaded now (the user's own work), quietly, ♥ by the download. The app's `start` of it
    # counts (it may play the file from its precache, which asked the stream as `X-HomeMusic-Prefetch`)
    r = await c.post("/api/plays/events", json={"events": [{
        "event_id": "s1", "ts": "2026-10-23T10:00:00Z", "kind": "start", "ref": "dz:100", "client": "app/1.6.0"}]})
    assert r.json()["accepted"] == 1
    [job] = await jobs("download_item")
    assert job.priority == 0
    [dl] = (await c.get("/api/downloads")).json()
    assert (dl["star"], dl["import_id"], dl["track_ref"]) == (True, imp["id"], "dz:100")
    assert {x["status"] for x in await items(c, imp) if x["title"] == "Группа крови" and x["kind"] == "track"} == {"queued"}

    # the download is over: the playlist is rewritten in order with it
    track_id = await add_library_track(KROVI, "ndC")
    async with session_scope() as s:
        item = await s.get(DownloadItem, dl["id"])
        item.status, item.track_id = "done", track_id
        await imports_done(s, [item])
    await run_imports()
    assert state["playlists"]["pl1"]["songs"] == ["ndC", "ndA", "ndB"]
    assert {x["status"] for x in await items(c, imp) if x["title"] == "Группа крови" and x["kind"] == "track"} == {"done"}
    # ♥ in Yandex's order: Группа крови was liked after Город золотой and before Осень, so Осень is starred again after it
    assert state["star_log"][-3:] == [("unstar", ["ndC", "ndB"]), ("star", ["ndC"]), ("star", ["ndB"])]
    assert state["stars"] == ["ndA", "ndC", "ndB"]

    # the user takes the ♥ off Город золотой in the app: the import leaves it alone from then on
    from app.imports.apply import sync_likes

    state["stars"].remove("ndA")
    async with session_scope() as s:
        await sync_likes(s, await s.get(Import, imp["id"]))
    assert state["stars"] == ["ndC", "ndB"]
    assert {x["status"] for x in await items(c, imp, collection_id=likes) if x["title"] == "Город золотой"} == {"skipped"}


async def test_likes_are_downloaded_from_the_oldest(env):
    from app.catalog.models import CatalogTrack
    from app.imports.sources.base import SnapCollection, SnapItem, Snapshot
    from app.services import svc

    svc.deezer.more = [CatalogTrack(ref="dz:300", source="dz", id="300", title="Звезда по имени Солнце",
                                    artist="Кино", duration_s=225)]
    env["state"]["snapshot"] = Snapshot(account="ivan", collections=[SnapCollection("likes", "likes", "Мне нравится", [
        SnapItem("5", track("Кино", "Звезда по имени Солнце", 225)), SnapItem("1", KROVI)])])
    c = env["client"]
    imp = await prepared(c)
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [imp["collections"][0]["id"]], "mode": "full"})
    await run_imports()
    # a downloaded like lands on top of «Понравившиеся»: so the oldest goes first
    assert [d["title"] for d in reversed((await c.get("/api/downloads")).json())] == ["Группа крови", "Звезда по имени Солнце"]


async def test_full_import_downloads_in_the_background(env):
    c = env["client"]
    imp = await prepared(c)
    r = await c.post(f"/api/imports/{imp['id']}/start", json={
        "collection_ids": [x["id"] for x in imp["collections"]], "mode": "full", "keep_token": True})
    assert r.status_code == 200, r.text
    await run_imports()
    imp = (await c.get(f"/api/imports/{imp['id']}")).json()
    assert imp["status"] == "running" and imp["has_token"]  # waits for the download; the sign-in is kept

    # Группа крови is in likes and in the playlist: one download, below the user's work, not shown as a download
    downloads = await jobs("download_item")
    assert len(downloads) == 2 and all(job.priority < 0 for job in downloads)
    [dl] = [row for row in (await c.get("/api/downloads")).json() if row["title"] == "Группа крови"]
    assert dl["star"] and dl["import_id"] == imp["id"]
    assert {x["download_item_id"] for x in await items(c, imp) if x["title"] == "Группа крови" and x["kind"] == "track"} == {dl["id"]}
    assert imp["stats"]["downloading"] == 2 and imp["stats"]["not_found"] == 0
    # the liked album is only matched (download_albums is off), the playlist exists already
    [album] = await items(c, imp, collection_id=imp["collections"][2]["id"])
    assert (album["status"], album["ref"]) == ("waiting", "dz:10")

    # the user asks for the same track: no second download, it goes first in the queue and shows as a download
    r = await c.post("/api/downloads", json={"track_refs": ["dz:100"]})
    assert r.status_code == 200, r.text
    [job] = [job for job in await jobs("download_item") if job.payload_json["item_id"] == dl["id"]]
    assert job.priority == 0
    [dl] = [row for row in (await c.get("/api/downloads")).json() if row["title"] == "Группа крови"]
    assert not dl["star"]


async def test_import_uses_the_new_version_after_it_has_been_scanned(env):
    from app.db import session_scope
    from app.imports import core
    from app.models import DownloadItem

    source = snapshot()
    source.collections[1].items = [item for item in source.collections[1].items if item.external_id != "9"]
    env["state"]["snapshot"] = source
    c = env["client"]
    imp = await prepared(c)
    playlist = imp["collections"][1]["id"]
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [playlist], "mode": "full"})
    await run_imports()
    [row] = [x for x in await items(c, imp, collection_id=playlist) if x["title"] == KROVI["title"]]
    download_id = row["download_item_id"]
    first = await add_library_track(KROVI, "ndFirst")
    alternative = cand("55", "https://audio.test/alternative")
    async with session_scope() as s:
        dl = await s.get(DownloadItem, download_id)
        dl.track_id, dl.status = first, "done"
        dl.candidates_json = [alternative.model_dump(mode="json")]
        await core.downloads_done(s, [dl])
    await run_imports()

    r = await c.post(f"/api/downloads/items/{download_id}/retry", json={"candidate_index": 0})
    assert r.status_code == 200 and r.json()["track_id"] is None
    [current] = [x for x in await items(c, imp, collection_id=playlist) if x["id"] == row["id"]]
    assert current["nd_song_id"] == "ndFirst"

    second = await add_library_track({**KROVI, "title": "Группа крови (другая версия)"}, "ndSecond")
    async with session_scope() as s:
        dl = await s.get(DownloadItem, download_id)
        dl.track_id, dl.status = second, "done"
        await core.downloads_done(s, [dl])
    await run_imports()
    [current] = [x for x in await items(c, imp, collection_id=playlist) if x["id"] == row["id"]]
    assert (current["status"], current["nd_song_id"]) == ("done", "ndSecond")
    assert env["state"]["playlists"]["pl1"]["songs"][0] == "ndSecond"


@pytest.mark.parametrize("found", [True, False])
async def test_download_all_searches_sources_for_existing_yandex_catalog_miss(env, monkeypatch, found):
    from app.jobs import downloads
    from app.providers.base import Candidate
    from app.services import svc

    c = env["client"]
    imp = await prepared(c)
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [imp["collections"][1]["id"]]})
    await run_imports()
    [row] = await items(c, imp, match="not_found")

    candidate = Candidate(provider_id="9", page_url="https://audio.test/9", artist=NONE["artist"],
                          title=NONE["title"], duration_s=NONE["duration_s"], provider="hitmos_fm")
    svc.providers["hitmos_fm"] = FakeProvider("hitmos_fm", [candidate] if found else [])
    attempted = []

    async def finish(item_id, user_id, query, meta, candidates, stage, force):
        attempted.extend(c.provider_id for c in candidates)
        await downloads.update_item(item_id, status="done")
        return True, ""

    monkeypatch.setattr(downloads, "try_candidates", finish)
    r = await c.post(f"/api/imports/{imp['id']}/download_all")
    assert r.status_code == 200 and r.json()["stats"]["not_found"] == 0
    [queued] = [x for x in await items(c, imp) if x["id"] == row["id"]]
    [job] = [job for job in await jobs("download_item") if job.payload_json["item_id"] == queued["download_item_id"]]
    await downloads.handle_download_item(job)
    await run_imports()
    [result] = [x for x in await items(c, imp) if x["id"] == row["id"]]
    assert attempted == (["9"] if found else [])
    assert (result["status"], result["match"]) == (("done", "exact") if found else ("not_found", "not_found"))


async def test_replacement_search_waits_for_file_selection(env, monkeypatch):
    from datetime import date

    from app.jobs import downloads
    from app.services import svc

    await add_library_track(KROVI, "ndOriginal")
    original = cand("9", "https://audio.test/9", provider="hitmos_fm").model_copy(update={"duration_s": 245})
    alternate = cand("10", "https://audio.test/10", provider="hitmos_fm").model_copy(update={"duration_s": 245})
    extra = [cand(str(n), f"https://audio.test/{n}", provider="hitmos_fm") for n in range(11, 24)]
    svc.providers["hitmos_fm"] = FakeProvider("hitmos_fm", [original, alternate, *extra])
    weak = cand("20", "https://audio.test/20", provider="soundcloud", title="Другой трек (караоке)").model_copy(
        update={"artist": "Другой артист", "duration_s": 400, "upload_date": date(2026, 6, 1)})
    svc.providers["soundcloud"] = FakeProvider("soundcloud", [weak])
    attempted = []

    async def download(item_id, user_id, query, meta, candidates, stage, force, **kwargs):
        assert force
        assert kwargs["accept_anyway"]
        attempted.extend(c.provider_id for c in candidates)
        await downloads.update_item(item_id, status="done")
        return True, ""

    monkeypatch.setattr(downloads, "try_candidates", download)
    c = env["client"]
    response = await c.post("/api/downloads/replacement", json={
        "title": KROVI["title"], "artist": KROVI["artist"], "nd_song_id": "ndOriginal",
        "ref": "file:hitmos_fm:9",
    })
    assert response.status_code == 200, response.text
    item_id = response.json()["id"]
    [job] = await jobs("download_item")
    await downloads.handle_download_item(job)
    item = (await c.get(f"/api/downloads/{item_id}")).json()
    assert item["replacement"] and item["status"] == "needs_review"
    assert [candidate["provider_id"] for candidate in item["candidates"]] == ["10", "20", *map(str, range(11, 19))]
    assert attempted == []

    response = await c.post(f"/api/downloads/items/{item_id}/retry", json={"candidate_index": 1})
    assert response.status_code == 200, response.text
    await downloads.handle_download_item(job)
    assert attempted == ["20"]


async def test_second_import_reuses_the_matches(env):  # two whole imports: ~2x a scenario
    from app.services import svc

    c = env["client"]
    searched = []
    for _ in range(2):
        imp = await prepared(c)
        await c.post(f"/api/imports/{imp['id']}/start",
                     json={"collection_ids": [x["id"] for x in imp["collections"]]})
        await run_imports()
        searched.append(svc.deezer.searched)
    assert searched[0] > 0 and searched[1] == searched[0]  # the next import of the same songs does not search again
    assert len((await c.get("/api/imports")).json()) == 2


async def test_not_found_track_is_picked_by_hand(env):
    from app.db import session_scope
    from app.models import DownloadItem
    from app.services import svc

    c = env["client"]
    imp = await prepared(c)
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [imp["collections"][1]["id"]]})
    await run_imports()
    [row] = await items(c, imp, match="not_found")
    assert row["title"] == "Нет такого"
    r = await c.post(f"/api/imports/items/{row['id']}/pick")
    assert r.status_code == 200, r.text
    dl_id = r.json()["download_item_id"]
    dl = (await c.get(f"/api/downloads/{dl_id}")).json()
    assert (dl["title"], dl["star"], dl["import_id"]) == ("Нет такого", False, imp["id"])  # a visible download
    assert (await jobs("download_item"))[0].priority == 0
    # picked by hand: the row leaves «not found» (it would come back after a reload) and counts as sure
    assert await items(c, imp, match="not_found") == []
    assert [(x["id"], x["status"]) for x in await items(c, imp, match="manual")] == [(row["id"], "queued")]
    st = (await c.get(f"/api/imports/{imp['id']}")).json()["stats"]
    assert (st["not_found"], st["exact"]) == (0, 2)  # Группа крови and the picked one; the rest is owned

    first = cand("7", "https://audio.test/7", title="Нет такого")
    second = cand("8", "https://audio.test/8", title="Нет такого (другая версия)")
    peer = cand("9", "https://audio.test/9", provider="soulseek")
    disabled = cand("10", "https://audio.test/10", provider="soundcloud")
    svc.providers["soulseek"] = FakeProvider("soulseek", streams=False)
    async with session_scope() as s:
        dl = await s.get(DownloadItem, dl_id)
        dl.status = "needs_review"
        dl.candidates_json = [candidate.model_dump(mode="json") for candidate in (first, second, peer, disabled)]

    r = await c.get(f"/api/downloads/{dl_id}")

    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["chosen"] is None
    assert [candidate["provider_id"] for candidate in detail["candidates"]] == ["7", "8", "9", "10"]
    assert detail["preview_refs"] == ["file:hitmoz:7", "file:hitmoz:8"]
    for ref in detail["preview_refs"]:
        preview = await c.get("/api/listen", params={"ref": ref})
        assert preview.status_code == 200, preview.text
        assert preview.json()["page_url"] == f"https://hitmoz.test/song/{ref.rsplit(':', 1)[1]}"
    for ref in ("file:soulseek:9", "file:soundcloud:10"):
        assert (await c.get("/api/listen", params={"ref": ref})).status_code == 404
    assert (await c.get(f"/api/downloads/{dl_id}")).json()["chosen"] is None


async def test_picked_probable_track_stays_picked_when_the_library_has_it(env):  # justman-1/HomeMusic-public#5
    from app.catalog.models import CatalogTrack
    from app.db import session_scope
    from app.imports import apply
    from app.imports.sources.base import SnapItem
    from app.models import DownloadItem, Import
    from app.services import svc

    zvezda = track("Кино", "Звезда по имени Солнце", 255)  # 30 s longer than the catalog's: probable
    svc.deezer.more = [CatalogTrack(ref="dz:300", source="dz", id="300", title="Звезда по имени Солнце",
                                    artist="Кино", duration_s=225)]
    snap = snapshot()
    snap.collections[0].items.append(SnapItem("5", zvezda))
    snap.collections[1].items.append(SnapItem("5", zvezda))
    env["state"]["snapshot"] = snap
    c = env["client"]
    imp = await prepared(c)
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [x["id"] for x in imp["collections"][:2]]})
    await run_imports()
    liked, listed = await items(c, imp, match="probable")  # in likes and in the playlist
    assert (await c.get(f"/api/imports/{imp['id']}")).json()["stats"]["probable"] == 1  # one track

    r = await c.post(f"/api/imports/items/{liked['id']}/pick")
    assert r.status_code == 200, r.text
    dl_id = r.json()["download_item_id"]
    # the file the user picks turns out to be in the library: the download ends at once
    async with session_scope() as s:
        dl = await s.get(DownloadItem, dl_id)
        dl.status, dl.warnings = "done", ["Уже есть в библиотеке"]
        await apply.refresh_items(s, await s.get(Import, imp["id"]))

    # after a reload the track is no longer «probable» (no «Выбрать файл» again): both rows are picked, done
    assert await items(c, imp, match="probable") == []
    assert sorted((x["id"], x["status"], x["download_item_id"]) for x in await items(c, imp, match="manual")) ==         sorted((x["id"], "done", dl_id) for x in (liked, listed))
    st = (await c.get(f"/api/imports/{imp['id']}")).json()["stats"]
    assert st["probable"] == 0


async def test_unliking_a_waiting_track(env):
    c = env["client"]
    imp = await prepared(c)
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [imp["collections"][0]["id"]]})
    await run_imports()
    assert (await c.get("/api/starred")).json()["refs"] == ["dz:100"]
    r = await c.post("/api/star", json={"refs": ["dz:100"], "unstar": True})
    assert r.status_code == 200, r.text
    assert (await c.get("/api/starred")).json()["refs"] == []
    [row] = await items(c, imp, status="skipped", collection_id=imp["collections"][0]["id"])
    assert row["skipped_reason"] == "unliked"


async def test_sign_in_by_code(env):
    c, mock = env["client"], env["mock"]
    mock.post("https://oauth.yandex.ru/device/code").mock(return_value=httpx.Response(200, json={
        "device_code": "dc", "user_code": "abcd1234", "verification_url": "https://ya.ru/device", "interval": 5,
        "expires_in": 300}))
    token = mock.post("https://oauth.yandex.ru/token")
    token.mock(return_value=httpx.Response(400, json={"error": "authorization_pending"}))
    r = await c.post("/api/imports", json={"method": "device"})
    assert r.status_code == 200, r.text
    imp = r.json()
    assert imp["status"] == "auth" and imp["auth"]["user_code"] == "abcd1234"
    assert set(imp["auth"]) == {"user_code", "verification_url", "expires_at"}  # the device code stays in the Hub
    await run_imports()
    assert (await c.get(f"/api/imports/{imp['id']}")).json()["status"] == "auth"

    token.mock(return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 31536000}))
    await run_imports()
    imp = (await c.get(f"/api/imports/{imp['id']}")).json()
    assert imp["status"] == "preview" and imp["auth"] is None and imp["has_token"]
    assert env["state"]["fetches"] == [("tok", None)]


async def test_profile_link(env):
    c = env["client"]
    r = await c.post("/api/imports", json={"method": "profile", "url": "https://music.yandex.ru/album/1"})
    assert r.status_code == 400 and "профиль" in r.json()["detail"]
    r = await c.post("/api/imports", json={"method": "profile",
                                           "url": "https://music.yandex.ru/users/ivan/playlists/3"})
    assert r.status_code == 200, r.text
    await run_imports()
    assert env["state"]["fetches"] == [(None, "ivan")]


async def test_matching_verdicts(env, monkeypatch):
    from app.catalog.models import CatalogTrack
    from app.config import get_settings
    from app.db import session_scope
    from app.imports.resolve import CatalogDown, resolve_track
    from app.services import svc

    monkeypatch.setattr(get_settings().cfg.sources, "ru", ["hitmoz"])
    svc.deezer.more = [CatalogTrack(ref="dz:300", source="dz", id="300", title="Звезда по имени Солнце",
                                    artist="Кино", duration_s=225)]
    svc.providers["hitmoz"].cands = [cand("55", "https://cdn.test/x.mp3", title="Последний герой")]
    cases = {
        "exact": track("Кино", "Группа крови", 246),
        "probable": track("Кино", "Звезда по имени Солнце", 255),  # 30 s longer than the catalog's
        "owned": GOROD,
        "hitmoz": track("Кино", "Последний герой", 245),  # Cyrillic, Deezer lacks it
        "nothing": track("Кто-то", "Ничего общего", 100),
    }
    async with session_scope() as s:
        got = {k: await resolve_track(s, "yandex", k, raw) for k, raw in cases.items()}
    assert (got["exact"].match, got["exact"].ref) == ("exact", "dz:100")
    assert (got["probable"].match, got["probable"].ref) == ("probable", "dz:300")
    assert "30 с" in got["probable"].reason
    assert got["owned"].match == "owned" and got["owned"].track is not None
    assert (got["hitmoz"].match, got["hitmoz"].ref) == ("probable", "hm:55")
    assert got["nothing"].match == "not_found"

    svc.deezer.down = True
    async with session_scope() as s:
        assert (await resolve_track(s, "yandex", "exact", cases["exact"])).ref == "dz:100"  # remembered
        with pytest.raises(CatalogDown):
            await resolve_track(s, "yandex", "new", track("Кино", "Кукушка"))


async def test_review_reports_reason_and_moves_track_between_lists(env):
    from app.db import session_scope
    from app.models import ImportItem, SourceMap

    c = env["client"]
    imp = await prepared(c)
    async with session_scope() as s:
        row = await s.scalar(select(ImportItem).where(ImportItem.import_id == imp["id"],
                                                     ImportItem.external_id == "1").limit(1))
        row.match, row.ref, row.score = "probable", "dz:100", 0.85
        row_id = row.id
        s.add(SourceMap(source="yandex", kind="track", external_id="1", ref="dz:100",
                        match="probable", score=0.85, match_reason="Длительность отличается на 30 с"))
    [row] = await items(c, imp, match="probable")
    assert row["match_reason"] == "Длительность отличается на 30 с"
    response = await c.post(f"/api/imports/items/{row_id}/review")
    assert response.status_code == 200
    assert not await items(c, imp, match="probable")
    [row] = await items(c, imp, match="confirmed")
    assert row["id"] == row_id
    response = await c.post(f"/api/imports/items/{row_id}/review?confirmed=false")
    assert response.status_code == 200
    assert not await items(c, imp, match="confirmed")


@pytest.mark.parametrize(("starred", "want", "again"), [
    ([], ["a", "b"], ["a", "b"]),
    (["a", "b"], ["a", "b", "c"], ["c"]),
    (["a", "c"], ["a", "b", "c"], ["b", "c"]),
    (["a", "b"], ["a", "b"], []),
    (["b", "a"], ["a", "b"], ["a", "b"]),
], ids=["first", "newer-like", "older-like", "nothing-new", "reordered"])
def test_restar_plan(starred, want, again):
    from app.imports.apply import restar_plan

    assert restar_plan(starred, want) == again


def test_playlist_and_like_order():
    from app.imports.apply import like_order, playlist_order
    from app.models import ImportItem

    rows = [ImportItem(id=i, position=pos, status=st) for i, pos, st in
            [(1, 2, "done"), (2, 0, "done"), (3, 1, "waiting"), (4, 3, "done"), (5, 4, "skipped")]]
    songs = {1: "c", 2: "a", 4: "a", 5: "e"}  # 3 is not downloaded yet; 2 and 4 are the same song
    assert playlist_order(rows, songs) == ["a", "c", "a"]  # the service's order, a repeat kept, a removed row not
    assert like_order(rows, songs) == ["a", "c"]  # oldest like (the last position) first, each song once


async def test_dislikes_of_the_service_become_the_users_dislikes(env):
    from app.imports.sources.base import SnapCollection, SnapItem, Snapshot

    c, state = env["client"], env["state"]
    state["snapshot"] = Snapshot(account="ivan", collections=[SnapCollection("dislikes", "dislikes", "Не нравится", [
        SnapItem("1", KROVI), SnapItem("3", GOROD), SnapItem("9", NONE)])])
    imp = await prepared(c)
    r = await c.post(f"/api/imports/{imp['id']}/start",
                     json={"collection_ids": [x["id"] for x in imp["collections"]], "mode": "full"})
    assert r.status_code == 200, r.text
    await run_imports()
    # a catalog track by its ref, an owned one by its Navidrome song too; one not found is no dislike
    rows = {x["title"]: x for x in (await c.get("/api/dislikes")).json()}
    assert sorted(rows) == ["Город золотой", "Группа крови"]
    assert (rows["Группа крови"]["ref"], rows["Группа крови"]["source"]) == ("dz:100", "yandex_import")
    assert (rows["Город золотой"]["nd_song_id"], rows["Город золотой"]["source"]) == ("ndA", "yandex_import")
    statuses = {row["title"]: row["skipped_reason"] for row in await items(c, imp)}
    assert statuses == {"Группа крови": "dislike", "Город золотой": "dislike", "Нет такого": "dislike_not_found"}
    assert await jobs("download_item") == [] and state["stars"] == []  # still never downloaded nor ♥


async def test_found_files_of_a_picked_download_can_be_listened_to_before_choosing(env):
    from app import listen
    from app.db import session_scope
    from app.models import DownloadItem

    c = env["client"]
    imp = await prepared(c)
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [imp["collections"][1]["id"]]})
    await run_imports()
    [row] = await items(c, imp, match="not_found")
    dl_id = (await c.post(f"/api/imports/items/{row['id']}/pick")).json()["download_item_id"]
    found = cand("7", "https://audio.test/7", title="Нет такого")
    async with session_scope() as s:
        item = await s.get(DownloadItem, dl_id)
        item.candidates_json = [found.model_dump(mode="json")]
    ref = listen.file_ref(found.provider, found.provider_id)
    assert await listen.file_candidate(ref) is None  # nothing has shown the file yet

    r = await c.get(f"/api/downloads/{dl_id}")

    assert r.status_code == 200 and len(r.json()["candidates"]) == 1
    assert (await listen.file_candidate(ref)) is not None  # the page showed it: ▷ plays it, nothing is picked


async def test_a_row_that_meets_a_locked_database_is_tried_again_not_the_whole_batch(env, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.imports import core

    monkeypatch.setattr(core, "LOCK_RETRY_S", 0.0)
    real = core.resolve_track
    calls: dict[str, int] = {}

    async def flaky(s, source, external_id, raw):
        calls[external_id] = calls.get(external_id, 0) + 1
        if calls[external_id] <= 2:  # two writers collided: SQLite answers «locked» at once
            raise OperationalError("INSERT INTO source_map", {}, Exception("database is locked"))
        return await real(s, source, external_id, raw)

    monkeypatch.setattr(core, "resolve_track", flaky)
    c = env["client"]
    imp = await prepared(c)
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [imp["collections"][0]["id"]]})
    await run_imports()

    rows = await items(c, imp, collection_id=imp["collections"][0]["id"])
    assert rows and all(x["status"] != "pending" for x in rows)  # every row was matched in the end
    assert max(calls.values()) == 3  # twice «locked», then through
    assert [j.kind for j in await jobs("import_resolve")] == []  # the batch did not fail and re-queue itself


def _albums_snapshot(n: int):
    from app.imports.sources.base import SnapCollection, SnapItem, Snapshot

    return Snapshot(account="ivan", collections=[SnapCollection(
        "albums", "albums", "Альбомы", [SnapItem(str(i), {"artist": "Кино", "title": f"Альбом {i}"}) for i in range(n)])])


async def test_albums_are_matched_one_at_a_time(env, monkeypatch):
    from app.imports import core
    env["state"]["snapshot"] = _albums_snapshot(4)
    running = peak = 0
    real = core.resolve_album

    async def watched(*a, **kw):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.02)
            return await real(*a, **kw)
        finally:
            running -= 1

    monkeypatch.setattr(core, "resolve_album", watched)
    c = env["client"]
    imp = await prepared(c)
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [x["id"] for x in imp["collections"]]})
    await run_imports()

    assert peak == 1  # an album holds its write transaction across catalog calls: not two at once


async def test_an_album_does_not_hold_the_write_lock_while_its_tracks_are_fetched(env, monkeypatch):
    from app.db import session_scope
    from app.imports import apply
    from app.models import SourceMap

    env["state"]["snapshot"] = _albums_snapshot(1)
    seen: list[int] = []
    real = apply.decide

    async def watched(s, imp, it, kind, r):
        # what `resolve_album` wrote is committed already: another connection sees it while `decide` is at work
        async with session_scope() as other:
            seen.append(len((await other.execute(select(SourceMap).where(SourceMap.kind == "album"))).scalars().all()))
        return await real(s, imp, it, kind, r)

    monkeypatch.setattr(apply, "decide", watched)
    c = env["client"]
    imp = await prepared(c)
    await c.post(f"/api/imports/{imp['id']}/start", json={"collection_ids": [x["id"] for x in imp["collections"]]})
    await run_imports()

    assert seen and seen[0] == 1
