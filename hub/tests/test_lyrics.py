import httpx
import respx

from app import db, lyrics
from app.auth import current_user
from app.catalog.cache import cache_set
from app.catalog.models import CatalogTrack
from app.lyrics_search import index_library
from app.models import Track, User


def test_lrc_sort_offsets_and_repeat_timestamps():
    lines = lyrics.parse_lrc("[ar:Artist]\n[offset:+200]\n[00:02.30][00:14.500] One\n[00:01.50] Two\n[00:15.00]")
    assert [(round(line.at_s, 2), line.text) for line in lines] == [
        (1.3, "Two"), (2.1, "One"), (14.3, "One"), (14.8, ""),
    ]


def test_timing_from_a_different_duration_becomes_plain_text():
    row = {"trackName": "Song", "artistName": "Artist", "duration": 230,
           "syncedLyrics": "[00:04.25]Example line"}
    result = lyrics._select([row], "Artist", "Song", None, 270)
    assert result and result.text == "Example line" and result.lines == []
    assert lyrics._select([row], "Artist", "Song (Live)", None, 230) is None


async def test_lyrics_endpoint_uses_library_then_cached_remote(hub_env):
    from app.main import create_app

    app = create_app()
    app.dependency_overrides[current_user] = lambda: User(id=1, nd_username="tester")
    library = hub_env / "library"
    library.mkdir(parents=True)
    (library / "song.lrc").write_text("[00:05.20]Example line\n[00:08.00]Ёлка горит", encoding="utf-8")
    db.init_engine()
    try:
        async with db.session_scope() as s:
            s.add(Track(uid="test-song", path="song.mp3", nd_song_id="local", title="Song", artist="Artist",
                        fingerprint="artist|song"))
        await index_library()
        with respx.mock(assert_all_called=False) as mock:
            remote = mock.get("https://lrclib.net/api/search").respond(json=[
                {"trackName": "Song", "artistName": "Wrong artist", "duration": 230,
                 "plainLyrics": "Wrong words"},
                {"trackName": "Song", "artistName": "Artist", "albumName": "Album", "duration": 230,
                 "syncedLyrics": "[00:08.20]Another line"},
            ])
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub.test") as c:
                body = {"artist": "Artist", "title": "Song", "album": "Album", "duration": 230}
                indexed = await c.get("/api/search/lyrics", params={"q": "елка, горит"})
                assert [t["ref"] for t in indexed.json()["tracks"]] == ["nd:local"]
                reversed_phrase = await c.get("/api/search/lyrics", params={"q": "горит елка"})
                assert reversed_phrase.json()["tracks"] == []
                local = await c.get("/api/listen/lyrics", params={**body, "ref": "nd:local"})
                assert local.status_code == 200 and local.json()["source"] == "lrc"
                assert local.json()["lines"][0] == {"at_s": 5.2, "text": "Example line"}
                assert not remote.called
                known = CatalogTrack(ref="dz:123", id="123", source="dz", artist="Artist", title="Song")
                await cache_set("dz:track:123", known.model_dump(mode="json"), 600)
                online = await c.get("/api/listen/lyrics", params={**body, "ref": "dz:123"})
                assert online.status_code == 200 and online.json()["source"] == "lrclib"
                assert online.json()["lines"] == [{"at_s": 8.2, "text": "Another line"}]
                assert (await c.get("/api/listen/lyrics", params=body)).json() == online.json()
                assert remote.call_count == 1
                indexed = await c.get("/api/search/lyrics", params={"q": "another line"})
                assert [t["ref"] for t in indexed.json()["tracks"]] == ["dz:123"]
                assert remote.call_count == 1
                (library / "song.lrc").unlink()
                await index_library()
                indexed = await c.get("/api/search/lyrics", params={"q": "елка горит"})
                assert indexed.json()["tracks"] == []
    finally:
        await db.dispose()
