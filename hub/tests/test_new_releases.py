from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import db, listen, new_releases
from app.auth import current_user
from app.catalog.models import CatalogAlbum, CatalogArtist, CatalogTrack
from app.config import get_settings
from app.models import User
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

        async def recent_artist_releases(self, id_):
            looked_up.append(id_)
            return [album(id_, today), album("old", today - timedelta(days=30)), album("future", today + timedelta(days=1))]

        async def editorial_releases(self):
            return [album("999", None)] if editorial else []

        async def chart_tracks(self, *, limit):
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
            assert {a["id"] for a in data["favorite_releases"]} == set(expected)
            assert [t["ref"] for t in data["new_tracks"]] == ["dz:1234"]
            assert (await c.get("/api/catalog/new-releases")).json() == data
            assert len(looked_up) == 20
    finally:
        await db.dispose()


async def test_nightly_warms_across_accounts_with_shared_budget(hub_env, monkeypatch):
    def track(i):
        return CatalogTrack(ref=f"dz:{i}", id=str(i), source="dz", title=f"Track {i}", artist="Artist")

    async def personal(user_id):
        return [], [user_id]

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
