from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import db, listen, new_releases
from app.auth import current_user
from app.catalog.models import CatalogAlbum, CatalogArtist, CatalogTrack
from app.config import get_settings
from app.models import Import, ImportCollection, ImportItem, Track, User, utcnow
from app.services import svc


@pytest.mark.parametrize("editorial", [True, False])
async def test_new_releases_uses_top_twenty_and_omits_old_and_future(hub_env, monkeypatch, editorial):
    from app.main import create_app

    today = datetime.now(ZoneInfo(get_settings().timezone)).date()
    looked_up = []

    def album(id_, day, artist_id=None):
        return CatalogAlbum(ref=f"dz:{id_}", id=str(id_), source="dz", title=f"Release {id_}", artist="Artist",
                            artist_ref=f"dz:{artist_id or id_}", release_date=day)

    class Catalog:
        async def get_artist(self, id_):
            return CatalogArtist(ref=f"dz:{id_}", id=id_, source="dz", name=f"Artist {id_}")

        async def recent_artist_releases(self, id_, *, fresh=False):
            looked_up.append((id_, fresh))
            return [album(id_, today), album("old", today - timedelta(days=30)), album("future", today + timedelta(days=1))]

        async def editorial_releases(self, *, fresh=False):
            return [album("999", None)] if editorial else []

        async def chart_tracks(self, *, limit, fresh=False):
            assert limit == 25
            return [CatalogTrack(ref="dz:1234", id="1234", source="dz", artist="Artist",
                                 title="New track", album_ref="dz:999")]

        async def get_album(self, id_):
            track = CatalogTrack(ref="dz:1234", id="1234", source="dz", artist="Artist", title="New track")
            return album(id_, today).model_copy(update={"tracks": [track]})

    async def favorites(*_):
        artists = {i: SimpleNamespace(liked=True, target_type="artist", ref=f"dz:{i}", since=datetime(2026, 1, i),
                                      data={"name": f"Artist {i}"}) for i in range(1, 23)}
        tracks = {
            100 + i: SimpleNamespace(
                liked=True, target_type="track", ref=None, nd_id=None, since=datetime(2026, 2, i + 1), data=data
            )
            for i, data in enumerate([
                {"artist": "Artist 23", "artist_ref": "dz:23"},
                {"artist": "Artist 23"},
                {"artist": "Artist 2"},
                {"artist": "Artist 24", "artist_ref": "dz:24"},
            ])
        }
        return {**artists, **tracks}

    monkeypatch.setattr(svc, "deezer", Catalog())
    monkeypatch.setattr(new_releases, "snapshot", favorites)
    db.init_engine()
    app = create_app()
    app.dependency_overrides[current_user] = lambda: User(id=42, nd_username="tester")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub.test") as c:
            response = await c.get("/api/catalog/new-releases")
            assert response.status_code == 200, response.text
            data = response.json()
            expected = [str(i) for i in (23, 2, 24, *range(22, 5, -1))]
            assert [a["id"] for a in data["favorite_artists"]] == expected
            assert data["favorite_track_counts"]["dz:23"] == 2
            assert data["favorite_track_counts"]["dz:2"] == 1
            assert {a["id"] for a in data["favorite_releases"]} == set(expected)
            assert [t["ref"] for t in data["new_tracks"]] == ["dz:1234"]
            assert (await c.get("/api/catalog/new-releases")).json() == data
            assert len(looked_up) == 20
            refreshed = await c.post("/api/catalog/new-releases/refresh")
            assert refreshed.status_code == 200
            assert refreshed.json()["checked_at"] >= data["checked_at"]
            assert sum(fresh for _, fresh in looked_up) == 20
            assert (await c.post("/api/catalog/new-releases/refresh")).json() == refreshed.json()
            assert len(looked_up) == 40
    finally:
        await db.dispose()


async def test_artist_ranking_includes_imported_navidrome_likes_without_catalog_match(hub_env, monkeypatch):
    from app.api import medialib

    async def navidrome(*_):
        return {"song": [
            {"id": "song-a", "title": "Песня A", "artist": "Местная группа", "artistId": "local-band"},
            {"id": "song-b", "artist": "Другой артист", "artistId": "other-band"},
            {"id": "song-c", "artist": "Местная группа", "artistId": "local-band"},
        ]}

    monkeypatch.setattr(medialib, "nd_call", navidrome)
    monkeypatch.setattr(svc, "deezer", None)
    db.init_engine()
    try:
        async with db.session_scope() as s:
            user = User(nd_username="imported", nd_password_enc="unused")
            s.add(user)
            await s.flush()
            user_id = user.id
            imported = Import(user_id=user_id, source="yandex", method="token", status="done", started_at=utcnow())
            s.add(imported)
            await s.flush()
            collection = ImportCollection(import_id=imported.id, kind="likes", external_id="likes", title="Мне нравится")
            s.add(collection)
            await s.flush()
            for i in range(3):
                s.add(ImportItem(import_id=imported.id, collection_id=collection.id, external_id=str(i),
                                 status="not_found", raw_json={"artist": "Любимые из Яндекса", "title": f"Трек {i}"}))
            s.add(ImportItem(import_id=imported.id, collection_id=collection.id, external_id="duplicate",
                             status="done", raw_json={"artist": "Местная группа", "title": "Песня A"}))
            s.add(ImportItem(import_id=imported.id, collection_id=collection.id, external_id="skipped",
                             status="skipped", raw_json={"artist": "Скрытый артист", "title": "Пропущено"}))
            s.add(Track(uid="fixture-local-track", path="local.mp3", artist="Добавленный артист",
                        title="Локальный трек", fingerprint="local", added_by=user_id))
        artists, albums, counts, _ = await new_releases.personal_releases(user_id)
        assert [a.name for a in artists] == [
            "Любимые из Яндекса", "Местная группа", "Другой артист", "Добавленный артист",
        ]
        assert [a.ref for a in artists[1:3]] == ["nd:local-band", "nd:other-band"]
        assert [counts[a.ref] for a in artists] == [3, 2, 1, 0]
        assert albums == []
    finally:
        await db.dispose()


async def test_nightly_warms_across_accounts_with_shared_budget(hub_env, monkeypatch):
    def track(i):
        return CatalogTrack(ref=f"dz:{i}", id=str(i), source="dz", title=f"Track {i}", artist="Artist")

    async def personal(user_id):
        return [], [user_id], {}, utcnow()

    async def tracks(ids, limit):
        return [track(ids[0] * 100 + i) for i in range(limit)]

    async def editorial():
        return [track(i) for i in range(1, 9)]

    warmed = []

    async def choose(ref, *, background):
        assert background
        return ref

    async def warm(ref, quality):
        assert quality == listen.MOBILE_AAC
        warmed.append(ref)

    monkeypatch.setattr(new_releases, "personal_releases", personal)
    monkeypatch.setattr(new_releases, "_tracks", tracks)
    monkeypatch.setattr(new_releases, "editorial_tracks", editorial)
    monkeypatch.setattr(listen, "choose", choose)
    monkeypatch.setattr(listen, "load_light_ahead", warm)
    db.init_engine()
    try:
        async with db.session_scope() as s:
            s.add_all(User(nd_username=f"user{i}", nd_password_enc="unused") for i in range(10))
        await new_releases.warm_nightly()
        assert len(warmed) == len(set(warmed)) == 24
        assert warmed[-3:] == ["dz:1", "dz:2", "dz:3"]
    finally:
        await db.dispose()
