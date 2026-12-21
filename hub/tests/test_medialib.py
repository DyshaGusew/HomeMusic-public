"""The Navidrome library for the PWA in a browser (app/api/medialib.py, playlist pages): artists, albums,
«Понравившиеся», «Главная», covers.

Navidrome is a mock: artists «Кино» (♥, 2 albums) and «Кто-то» (1 album); album "alK" holds «Группа крови» (song
"ndK", known to the Hub as Deezer dz:100) and «Звезда» ("ndZ", only Navidrome knows it). Playlist "pl1" holds both.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
import respx

from tests.support import app_client

OK = {"status": "ok", "version": "1.16.1"}
SONGS = [
    {"id": "ndK", "title": "Группа крови", "artist": "Кино", "artistId": "arK", "album": "Группа крови",
     "albumId": "alK", "coverArt": "al-alK", "duration": 245, "track": 1, "starred": "2026-10-01T10:00:00Z"},
    {"id": "ndZ", "title": "Звезда", "artist": "Кино", "artistId": "arK", "album": "Группа крови",
     "albumId": "alK", "coverArt": "al-alK", "duration": 220, "track": 2, "starred": "2026-10-20T10:00:00Z"},
]
ALBUMS = [
    {"id": "alK", "name": "Группа крови", "artist": "Кино", "artistId": "arK", "year": 1988, "songCount": 2,
     "duration": 465, "coverArt": "al-alK", "starred": "2026-10-02T00:00:00Z"},
    {"id": "alK2", "name": "Звезда по имени Солнце", "artist": "Кино", "artistId": "arK", "year": 1989, "songCount": 10},
]
ARTISTS = [
    {"id": "arX", "name": "Кто-то", "albumCount": 1},
    {"id": "arK", "name": "Кино", "albumCount": 2, "coverArt": "ar-arK", "starred": "2026-10-01T00:00:00Z"},
]


@pytest.fixture
async def env(hub_env):
    from app.main import create_app

    # a test sets state["down"] to make Navidrome unreachable, state["fail"][<method>] = <Subsonic error code>
    state: dict = {"calls": [], "fail": {}, "down": False}

    def nd(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        p = request.url.params
        state["calls"].append((name, dict(p)))
        if state["down"]:
            raise httpx.ConnectError("connection refused", request=request)
        if name in state["fail"]:
            error = {"code": state["fail"][name], "message": "failed"}
            return httpx.Response(200, json={"subsonic-response": {"status": "failed", "error": error}})
        body: dict = {}
        if name == "getUser":
            body = {"user": {"adminRole": True}}
        elif name == "getArtists":
            body = {"artists": {"index": [{"name": "К", "artist": ARTISTS}]}}
        elif name == "getAlbumList2":
            body = {"albumList2": {"album": ALBUMS[:1] if p["type"] == "starred" else ALBUMS}}
        elif name == "getAlbum":
            if p["id"] != "alK":
                return httpx.Response(200, json={"subsonic-response": {"status": "failed", "error": {"code": 70, "message": "not found"}}})
            body = {"album": {**ALBUMS[0], "song": SONGS}}
        elif name == "getArtist":
            body = {"artist": {**ARTISTS[1], "album": state.get("artist_albums", ALBUMS)}}
        elif name == "getStarred2":
            body = {"starred2": {"song": SONGS, "album": ALBUMS[:1], "artist": ARTISTS[1:]}}
        elif name == "getPlaylist":
            body = {"playlist": {"id": "pl1", "name": "Дорога", "songCount": 2, "duration": 465, "entry": SONGS}}
        elif name == "getSong":
            body = {"song": next((song for song in SONGS if song["id"] == p["id"]), {})}
        elif name == "getCoverArt":
            if p["id"] in state.get("cover_responses", {}):
                return state["cover_responses"][p["id"]]()
            return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"})
        return httpx.Response(200, json={"subsonic-response": {**OK, **body}})

    app = create_app()
    async with app.router.lifespan_context(app):
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="navidrome.test").mock(side_effect=nd)
            async with app_client(app) as client:
                await add_track("Кино", "Группа крови", "ndK", deezer_track_id="100")
                yield {"client": client, "state": state, "mock": mock}


async def add_track(artist: str, title: str, nd_song_id: str, **kw) -> int:
    from app.db import session_scope
    from app.matching.normalize import fingerprint
    from app.models import Track

    async with session_scope() as s:
        t = Track(uid=str(uuid.uuid4()), path=f"{artist}/{title}.mp3", nd_song_id=nd_song_id, artist=artist,
                  title=title, duration_s=245, fingerprint=fingerprint(artist, title), **kw)
        s.add(t)
        await s.flush()
        return t.id


async def test_album_songs_are_owned_tracks_with_the_hubs_refs(env):
    r = await env["client"].get("/api/nd/albums/alK")
    assert r.status_code == 200, r.text
    a = r.json()
    assert (a["title"], a["year"], a["cover_url"]) == ("Группа крови", 1988, "/api/nd/cover/al-alK?size=300")
    k, z = a["tracks"]
    # the Hub's record gives the Deezer ref; a song only Navidrome knows plays by nd:<song>
    assert (k["ref"], k["nd_song_id"], k["owned"], k["library_track_id"] is not None) == ("dz:100", "ndK", True, True)
    assert (z["ref"], z["source"], z["nd_song_id"], z["library_track_id"]) == ("nd:ndZ", "nd", "ndZ", None)
    assert (z["nd_album_id"], z["nd_artist_id"], z["cover_url"]) == ("alK", "arK", "/api/nd/cover/al-alK?size=1000")

    assert (await env["client"].get("/api/nd/albums/nope")).status_code == 404


async def test_liked_lists_the_newest_like_first(env):
    r = await env["client"].get("/api/nd/liked")
    assert r.status_code == 200, r.text
    d = r.json()
    assert [t["nd_song_id"] for t in d["songs"]] == ["ndZ", "ndK"]
    assert [a["id"] for a in d["albums"]] == ["alK"] and [a["name"] for a in d["artists"]] == ["Кино"]


@pytest.mark.parametrize("params", [{"artist_name": "Kino"}, {"nd_artist_id": "arK"}, {"artist_name": "Кин"}])
async def test_artist_likes_filter_library_tracks(env, params):
    r = await env["client"].get("/api/nd/liked", params=params)
    assert r.status_code == 200, r.text
    expected = [] if params.get("artist_name") == "Кин" else ["ndZ", "ndK"]
    assert [t["nd_song_id"] for t in r.json()["songs"]] == expected


async def test_catalog_like_is_listed_before_download_and_unlike_removes_it(env):
    from sqlalchemy import select

    from app.db import session_scope
    from app.events import bus
    from app.models import DownloadItem, User

    c = env["client"]
    async with session_scope() as s:
        uid = (await s.execute(select(User.id).where(User.nd_username == "admin"))).scalar_one()
    queue = bus.subscribe(uid)
    try:
        target = {"ref": "dz:999", "target_data": {"title": "WHAT TO DO?", "artist": "Jackboys",
                  "duration_s": 250, "cover_url": "/cover.jpg"}}
        r = await c.post("/api/star", json={"targets": [target], "event_id": "catalog-like"})
        assert r.status_code == 200, r.text
        assert '"event": "library"' in queue.get_nowait()
        liked = (await c.get("/api/nd/liked")).json()["songs"]
        assert liked[0]["ref"] == "dz:999"
        assert (liked[0]["title"], liked[0]["artist"], liked[0]["cover_url"]) == ("WHAT TO DO?", "Jackboys", "/cover.jpg")
        assert not liked[0]["owned"] and liked[0]["nd_song_id"] is None
        async with session_scope() as s:
            assert not (await s.execute(select(DownloadItem))).first()
        r = await c.post("/api/star", json={"targets": [target], "unstar": True, "event_id": "catalog-unlike"})
        assert r.status_code == 200, r.text
        assert "dz:999" not in [t["ref"] for t in (await c.get("/api/nd/liked")).json()["songs"]]
    finally:
        bus.unsubscribe(uid, queue)


@pytest.mark.parametrize("cache_key", ["listen:dz:999", "mix:track:dz:999", "dz:track:999", None])
async def test_old_catalog_like_uses_stored_metadata_without_network(env, cache_key):
    from app.catalog.cache import cache_set
    if cache_key:
        await cache_set(cache_key, {"title": "WHAT TO DO?", "artist": "Jackboys", "duration_s": 250}, 3600)
    c = env["client"]
    assert (await c.post("/api/star", json={"targets": [{"ref": "dz:999"}]})).status_code == 200
    song = (await c.get("/api/nd/liked")).json()["songs"][0]
    assert song["ref"] == "dz:999"
    assert (song["title"], song["artist"]) == (("WHAT TO DO?", "Jackboys") if cache_key else ("dz:999", ""))


async def test_own_likes_deduplicate_library_aliases_and_override_stale_nd_unlikes(env):
    c = env["client"]
    target = {"ref": "dz:100"}
    assert (await c.post("/api/star", json={"targets": [target]})).status_code == 200
    songs = (await c.get("/api/nd/liked")).json()["songs"]
    assert [t["ref"] for t in songs] == ["dz:100", "nd:ndZ"]
    assert (await c.post("/api/star", json={"targets": [target], "unstar": True})).status_code == 200
    # This fake ND still returns ndK: the explicit decision must win immediately.
    assert [t["ref"] for t in (await c.get("/api/nd/liked")).json()["songs"]] == ["nd:ndZ"]


async def test_pending_import_likes_are_visible_only_to_their_user_and_own_unlike_wins(env):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Import, ImportCollection, ImportItem, User

    async with session_scope() as s:
        uid = (await s.execute(select(User.id).where(User.nd_username == "admin"))).scalar_one()
        other = User(nd_username="other", nd_password_enc="unused")
        s.add(other)
        await s.flush()
        for user_id, ref in ((uid, "dz:998"), (other.id, "dz:997")):
            imp = Import(user_id=user_id, source="yandex", method="profile", status="done")
            s.add(imp)
            await s.flush()
            coll = ImportCollection(import_id=imp.id, kind="likes", external_id="likes", title="Likes")
            s.add(coll)
            await s.flush()
            s.add(ImportItem(import_id=imp.id, collection_id=coll.id, external_id=ref, ref=ref, status="waiting",
                             raw_json={"title": "Imported song", "artist": "Guest feat. Artist"}))
    c = env["client"]
    songs = (await c.get("/api/nd/liked")).json()["songs"]
    assert "dz:998" in [t["ref"] for t in songs] and "dz:997" not in [t["ref"] for t in songs]
    params = {"artist_name": "Artist", "artist_ref": "dz:artist"}
    assert [t["ref"] for t in (await c.get("/api/nd/liked", params=params)).json()["songs"]] == ["dz:998"]
    assert (await c.post("/api/star", json={"targets": [{"ref": "dz:998"}], "unstar": True})).status_code == 200
    assert "dz:998" not in [t["ref"] for t in (await c.get("/api/nd/liked")).json()["songs"]]
    assert not (await c.get("/api/nd/liked", params=params)).json()["songs"]


async def test_home_rows_and_radio_with_liked_artists_first(env):
    r = await env["client"].get("/api/nd/home")
    assert r.status_code == 200, r.text
    d = r.json()
    assert [a["id"] for a in d["recent"]] == ["alK", "alK2"] and [a["id"] for a in d["starred"]] == ["alK"]
    assert [(a["name"], a["starred"]) for a in d["radio"]] == [("Кино", True), ("Кто-то", False)]
    types = sorted(p["type"] for name, p in env["state"]["calls"] if name == "getAlbumList2")
    assert types == ["frequent", "newest", "recent", "starred"]


async def test_artists_artist_page_and_album_lists(env):
    c = env["client"]
    assert [a["id"] for a in (await c.get("/api/nd/artists")).json()] == ["arX", "arK"]
    page = (await c.get("/api/nd/artists/arK")).json()
    assert page["artist"]["name"] == "Кино" and [a["year"] for a in page["albums"]] == [1989, 1988]
    r = await c.get("/api/nd/albums", params={"type": "newest", "offset": 50, "size": 25})
    assert r.status_code == 200 and len(r.json()) == 2
    assert ("getAlbumList2", {"type": "newest", "size": "25", "offset": "50"}) in [
        (n, {k: p[k] for k in ("type", "size", "offset")}) for n, p in env["state"]["calls"] if n == "getAlbumList2"]
    assert (await c.get("/api/nd/albums", params={"type": "bogus"})).status_code == 422


async def test_artist_albums_newest_year_first_then_without_a_year(env):
    env["state"]["artist_albums"] = [
        {"id": "a1", "name": "Без года"}, {"id": "a2", "name": "Б", "year": 1988}, {"id": "a3", "name": "а", "year": 1988},
        {"id": "a4", "name": "Новый", "year": 1990}, {"id": "a5", "name": "Ещё без года", "year": 0},
    ]
    page = (await env["client"].get("/api/nd/artists/arK")).json()
    assert [a["id"] for a in page["albums"]] == ["a4", "a3", "a2", "a1", "a5"]


async def test_playlist_page_remove_and_delete(env):
    c = env["client"]
    r = await c.get("/api/playlists/pl1")
    assert r.status_code == 200, r.text
    p = r.json()
    assert (p["name"], p["song_count"]) == ("Дорога", 2) and [t["ref"] for t in p["tracks"]] == ["dz:100", "nd:ndZ"]

    assert (await c.post("/api/playlists/pl1/remove", json={"indexes": [1, 1]})).json() == {"ok": True}
    upd = [p for n, p in env["state"]["calls"] if n == "updatePlaylist"]
    assert upd[-1]["playlistId"] == "pl1" and upd[-1]["songIndexToRemove"] == "1"
    assert (await c.post("/api/playlists/pl1/remove", json={"indexes": []})).status_code == 422

    assert (await c.delete("/api/playlists/pl1")).json() == {"ok": True}
    assert ("deletePlaylist", "pl1") in [(n, p.get("id")) for n, p in env["state"]["calls"]]


async def test_playlist_errors_map_navidromes_codes(env):
    c, fail = env["client"], env["state"]["fail"]
    fail["getPlaylist"] = 70
    assert (await c.get("/api/playlists/gone")).status_code == 404
    fail["updatePlaylist"] = 50  # not the owner
    assert (await c.post("/api/playlists/pl1/remove", json={"indexes": [0]})).status_code == 403
    fail["deletePlaylist"] = 0  # anything else Navidrome says
    r = await c.delete("/api/playlists/pl1")
    assert r.status_code == 502 and r.json()["detail"].startswith("Navidrome")


async def test_navidrome_unreachable_is_502(env):
    env["state"]["down"] = True
    c = env["client"]
    assert (await c.get("/api/nd/home")).status_code == 502
    assert (await c.get("/api/nd/cover/al-alK")).status_code == 502
    assert (await c.get("/api/playlists/pl1")).status_code == 502


async def test_missing_library_artwork_resolves_the_navidrome_song_cover(env):
    from app.api.schemas import TrackOut

    for ref in ("nd:ndK", "file:test:1"):
        source, ident = ref.split(":", 1)
        track = TrackOut(source=source, ref=ref, id=ident, nd_song_id="ndK", artist="Кино", title="Группа крови")
        r = await env["client"].get(track.cover_small_url, follow_redirects=True)
        assert r.status_code == 200 and r.content == b"\xff\xd8jpeg"
        assert r.url.params["size"] == "300" and r.url.path.endswith("/al-alK")


async def test_cover_is_proxied_as_the_user(env):
    r = await env["client"].get("/api/nd/cover/al-alK", params={"size": 300})
    assert r.status_code == 200 and r.content == b"\xff\xd8jpeg" and r.headers["content-type"] == "image/jpeg"
    p = [p for n, p in env["state"]["calls"] if n == "getCoverArt"][-1]
    assert (p["id"], p["size"], p["u"]) == ("al-alK", "300", "admin")


async def test_library_needs_a_session(hub_env):
    from app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        async with app_client(app, login=None) as client:
            assert (await client.get("/api/nd/home")).status_code == 401


async def test_nightly_liked_artwork_replaces_placeholder_and_serves_saved_sizes(env, monkeypatch):
    from io import BytesIO

    from PIL import Image

    from app.catalog.models import CatalogTrack
    from app.liked_artwork import warm_liked_artwork

    def png(color: str, size: int) -> bytes:
        stream = BytesIO()
        Image.new("RGB", (size, size), color).save(stream, format="PNG")
        return stream.getvalue()

    placeholder = png("gray", 24)

    def default_art():
        return httpx.Response(200, content=placeholder, headers={"content-type": "image/png"})

    env["state"]["cover_responses"] = {"": default_art, "al-alK": default_art}
    cover_url = "https://cdn-images.dzcdn.net/test-cover.png"
    cdn = env["mock"].get(cover_url).mock(
        return_value=httpx.Response(200, content=png("red", 900), headers={"content-type": "image/png"}),
    )
    searched = []

    async def find(query):
        searched.append(query.title)
        if query.title == "Без обложки":
            return None
        return CatalogTrack(ref="dz:123", id="123", source="dz", artist=query.artist, title=query.title,
                            cover_url=cover_url)

    monkeypatch.setattr("app.jobs.downloads.resolve_catalog_track", find)
    client = env["client"]
    r = await client.post("/api/star", json={
        "targets": [{"ref": "hm:999", "target_data": {"title": "Без обложки", "artist": "Исполнитель"}}],
        "event_id": "missing-artwork",
    })
    assert r.status_code == 200
    before = (await client.get("/api/nd/liked")).json()["songs"]
    assert {song["cover_small_url"] for song in before if song["owned"]} == {"/api/nd/cover/al-alK?size=300"}
    assert not cdn.called

    await warm_liked_artwork()
    assert sorted(searched) == ["Без обложки", "Звезда"]
    assert cdn.call_count == 1

    songs = (await client.get("/api/nd/liked")).json()["songs"]
    assert next(song for song in songs if song["ref"] == "hm:999")["cover_url"] is None
    own = [song for song in songs if song["owned"]]
    assert len({song["cover_url"] for song in own}) == 1
    for field, size in (("cover_small_url", 256), ("cover_url", 800)):
        reply = await client.get(own[0][field])
        assert reply.status_code == 200
        assert reply.headers["content-type"] == "image/jpeg"
        assert "private" in reply.headers["cache-control"]
        with Image.open(BytesIO(reply.content)) as image:
            assert image.size == (size, size)

    await warm_liked_artwork()
    assert cdn.call_count == 1
    assert len(searched) == 2

    client.cookies.clear()
    assert (await client.get(own[0]["cover_url"])).status_code == 401
    assert (await client.post("/api/auth/login", json={"username": "other", "password": "otherpw"})).status_code == 200
    assert (await client.get(own[0]["cover_url"])).status_code == 404
