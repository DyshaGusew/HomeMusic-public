from __future__ import annotations

import httpx

from app import db
from app.auth import current_user
from app.catalog.models import CatalogArtist, CatalogTrack, SearchResults
from app.models import Track, User
from app.services import svc


async def test_search_combines_names_across_scripts_and_recovers_typos(hub_env, monkeypatch):
    from app.main import create_app

    noize = CatalogArtist(ref="dz:1", id="1", source="dz", name="Noize MC")
    kalinka = CatalogTrack(ref="dz:5", id="5", source="dz", title="Kalinka", artist=noize.name)
    queen = CatalogTrack(ref="dz:6", id="6", source="dz", title="Bohemian Rhapsody", artist="Queen")
    other = CatalogTrack(ref="dz:7", id="7", source="dz", title="Kalinka", artist="Other artist")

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
            assert (await c.get("/api/search/tracks", params={"q": "калинка нойз мс", "offset": 25})).status_code == 200

            artist = (await c.get("/api/search", params={"q": "нойз мс"})).json()
            assert [a["name"] for a in artist["artists"]] == ["Noize MC"]
            typo = (await c.get("/api/search", params={"q": "bohemain rapsody queen"})).json()
            assert [t["ref"] for t in typo["tracks"]] == ["dz:6"]
    finally:
        await db.dispose()
