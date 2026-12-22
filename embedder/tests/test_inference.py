"""Run the production process boundary with small, deterministic weights."""
import asyncio
import os
from dataclasses import replace

import httpx
import pytest

from app.main import create_app

from .support import drain


async def test_model_exits_and_vectors_survive(settings, library):
    app = create_app(settings)
    engine = None
    async with app.router.lifespan_context(app):
        engine = app.state.engine
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            c.app = app
            await c.post("/embed", json={"items": [{"key": "a", "path": "Artist/Album/a440.wav"}]})
            await drain(c)
            pid = engine.model.process.pid
            assert pid != os.getpid()
            await engine.unload()
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            response = await c.post("/vectors", json={"keys": ["a"]})
            assert len(response.json()["vectors"]["a"]) == 32
            assert not (await c.get("/healthz")).json()["loaded"]
            result = await c.post("/text", json={"text": "piano"})
            assert result.json()["results"][0]["key"] == "a"
            pid = engine.model.process.pid
            engine.model.process.kill()
            await asyncio.to_thread(engine.model.process.join, 5)
            assert (await c.post("/text", json={"text": "piano"})).status_code == 200
            pid = engine.model.process.pid
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_model_process_idle_timeout(settings, library):
    app = create_app(replace(settings, disable_worker=False, idle_unload_s=.2))
    async with app.router.lifespan_context(app):
        engine = app.state.engine
        await engine.ensure()
        pid = engine.model.process.pid
        async with asyncio.timeout(10):
            while engine.model:  # noqa: ASYNC110
                await asyncio.sleep(.02)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
