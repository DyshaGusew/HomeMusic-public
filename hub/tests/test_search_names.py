from __future__ import annotations

import asyncio
from contextlib import aclosing

import httpx

from app import db, lyrics_search
from app.api.schemas import TrackOut
from app.auth import current_user
from app.catalog.models import CatalogArtist, CatalogTrack, SearchResults
from app.mixes.sources import Hit
from app.models import Track, User
from app.services import svc


async def test_search_combines_names_across_scripts_and_recovers_typos(hub_env, monkeypatch):
    from app.main import create_app

    noize = CatalogArtist(ref="dz:1", id="1", source="dz", name="Noize MC")
    kalinka = CatalogTrack(ref="dz:5", id="5", source="dz", title="Kalinka", artist=noize.name)
    queen = CatalogTrack(ref="dz:6", id="6", source="dz", title="Bohemian Rhapsody", artist="Queen")
    other = CatalogTrack(ref="dz:7", id="7", source="dz", title="Kalinka", artist="Other artist")
    phrase_title = CatalogTrack(ref="dz:8", id="8", source="dz", title="Пожелай мне удачи в бою, пожелай мне",
                               artist="Другой исполнитель")

    class Catalog:
        async def search(self, query, kinds, limit):
            if query.casefold() == "noize mc":
                return SearchResults(artists=[noize])
            if query == "bohem":
                return SearchResults(tracks=[queen])
            return SearchResults()

        async def search_track_page(self, query, offset, limit):
            if query.casefold() == "kalinka noize mc":
                return [other, kalinka], 25
            if query == "пожелай мне удачи в бою":
                return [phrase_title], None
            return [], None

    app = create_app()
    app.dependency_overrides[current_user] = lambda: User(id=1, nd_username="tester")
    monkeypatch.setattr(svc, "deezer", Catalog())
    monkeypatch.setattr(svc, "hitmoz_catalog", None)
    monkeypatch.setattr(svc, "providers", {})
    db.init_engine()
    try:
        async with db.session_scope() as s:
            s.add(Track(uid="kalinka", path="kalinka.mp3", nd_song_id="123", artist="Noize MC", title="Kalinka",
                        fingerprint="noize mc|kalinka"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub.test") as c:
            response = await c.get("/api/search", params={"q": "калинка нойз мс"})
            assert response.status_code == 200, response.text
            assert response.json()["tracks"][0]["ref"] == "dz:5"
            assert response.json()["library"][0]["title"] == "Kalinka"
            assert response.json()["tracks_next"] == 25
            assert response.json()["lyrics_fallback"] is False
            assert (await c.get("/api/search/tracks", params={"q": "калинка нойз мс", "offset": 25})).status_code == 200

            artist = (await c.get("/api/search", params={"q": "нойз мс"})).json()
            assert [a["name"] for a in artist["artists"]] == ["Noize MC"]
            typo = (await c.get("/api/search", params={"q": "bohemain rapsody queen"})).json()
            assert [t["ref"] for t in typo["tracks"]] == ["dz:6"]
            phrase = (await c.get("/api/search", params={"q": "пожелай мне удачи в бою"})).json()
            assert [t["ref"] for t in phrase["tracks"]] == ["dz:8"]
            assert phrase["lyrics_fallback"] is True

            async def lyric_events(q, user_id):
                assert q == "пожелай мне удачи в бою" and user_id == 1
                yield "result", {"id": "test", "title": "Группа крови", "artist": "Кино", "track": None}
                yield "done", {"unavailable": False}

            monkeypatch.setattr(lyrics_search, "search", lyric_events)
            stream = await c.get("/api/search/lyrics", params={"q": "пожелай мне удачи в бою"})
            assert stream.headers["content-type"].startswith("text/event-stream")
            assert "event: result" in stream.text and "Группа крови" in stream.text
            assert stream.text.index("event: result") < stream.text.index("event: done")
    finally:
        await db.dispose()


async def test_lyrics_search_streams_the_first_match_before_the_second_provider(monkeypatch):
    song = Hit(artist="Кино", title="Группа крови")
    release_second = asyncio.Event()

    async def yandex(phrase):
        assert phrase == "пожелай мне удачи в бою"
        return [song]

    async def genius(phrase):
        await release_second.wait()
        return [song, Hit(artist="Другой исполнитель", title="Другая песня")]

    async def catalog(source, hit, user_id):
        if hit == song:
            return TrackOut(ref="nd:1", id="1", source="nd", title=hit.title, artist=hit.artist, nd_song_id="1")
        return None

    monkeypatch.setattr(lyrics_search, "_yandex", yandex)
    monkeypatch.setattr(lyrics_search, "_genius", genius)
    monkeypatch.setattr(lyrics_search, "_catalog", catalog)
    async with aclosing(lyrics_search.search("пожелай мне удачи в бою", 1)) as results:
        event, first = await asyncio.wait_for(anext(results), 1)
        assert event == "result" and first["track"]["ref"] == "nd:1"
        release_second.set()
        rest = [item async for item in results]
    assert [event for event, _ in rest] == ["result", "done"]
    assert rest[0][1]["title"] == "Другая песня" and rest[0][1]["track"] is None


async def test_slow_artist_does_not_hide_albums_or_tracks(hub_env, monkeypatch):
    from app.api import search
    from app.catalog.models import CatalogAlbum

    class Catalog:
        async def search(self, q, kinds, limit):
            if "artist" in kinds:
                await asyncio.Event().wait()
            return SearchResults(albums=[CatalogAlbum(ref="dz:7", id="7", source="dz", title="Hello", artist="Adele")])

        async def search_track_page(self, query, offset, limit):
            return [CatalogTrack(ref="dz:1", id="1", source="dz", artist="Adele", title="Hello")], None

    monkeypatch.setattr(svc, "deezer", Catalog())
    monkeypatch.setattr(search, "SEARCH_TIMEOUT_S", 0.1)
    db.init_engine()
    try:
        async with db.session_scope() as s:
            result = await asyncio.wait_for(search.search("Hello", User(id=1), s), 1)
        assert result.albums[0].ref == "dz:7" and result.tracks[0].ref == "dz:1"
        assert result.errors == ["Загрузилась только часть каталога Deezer"]
    finally:
        await db.dispose()
