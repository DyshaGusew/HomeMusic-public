"""The model on demand (loaded lazily, unloaded when idle) and the queue worker: download/decode the next batch
while the current one is on the GPU."""

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
import numpy as np

from . import audio
from .config import Settings
from .db import Item, Store
from .inference import ModelProcess
from .models import GpuBusy, Model

log = logging.getLogger("embedder.worker")


class Engine:
    """One model at a time. `state`: idle (not loaded) | loading | ready | error."""

    def __init__(self, settings: Settings, factory: Callable[[Settings], Model] | None, *, name: str):
        self.settings = settings
        self.factory = factory
        # vectors are stored and compared under this name; it does not depend on the device
        self.name = name
        self.model: Model | None = None
        self.state = "idle"
        self.error: str | None = None
        self.last_used = time.monotonic()
        # serializes model calls: the worker's batches and /text share one model
        self.busy = asyncio.Lock()

    async def ensure(self) -> Model:
        async with self.busy:
            return await self._ensure()

    async def _ensure(self) -> Model:
        self.last_used = time.monotonic()
        if self.model:
            if not isinstance(self.model, ModelProcess) or self.model.process.is_alive():
                return self.model
            await self._close()
        self.state, self.error = "loading", None
        t = time.monotonic()
        child = None
        try:
            if self.factory is None:
                child = ModelProcess(self.settings)
                await asyncio.to_thread(child.ready)
                self.model = child
            else:
                # Explicit factories let tests inject an in-memory model.
                self.model = await asyncio.to_thread(self.factory, self.settings)
        except (Exception, asyncio.CancelledError) as exc:
            if child is not None:
                await asyncio.to_thread(child.close, abort=True)
            self.state, self.error = "error", f"{type(exc).__name__}: {exc}"
            if isinstance(exc, GpuBusy):
                log.warning("model not loaded: %s", exc)
            elif not isinstance(exc, asyncio.CancelledError):
                log.exception("model load failed")
            raise
        self.last_used = time.monotonic()
        self.state = "ready"
        log.info("model %s loaded on %s in %.1f s", self.name, self.model.device, time.monotonic() - t)
        return self.model

    async def _close(self, *, abort: bool = False) -> None:
        model = self.model
        if model is not None:
            kwargs = {"abort": abort} if isinstance(model, ModelProcess) else {}
            closing = asyncio.create_task(asyncio.to_thread(model.close, **kwargs))
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                # Shutdown must not race a second close against the same pipe.
                await closing
                raise
            finally:
                self.model = None
                self.state = "idle"
            log.info("model unloaded")

    async def unload(self) -> None:
        async with self.busy:
            await self._close()

    async def run(self, fn: Callable, *args):
        async with self.busy:
            model = await self._ensure()
            try:
                return await asyncio.to_thread(fn, model, *args)
            except (Exception, asyncio.CancelledError) as exc:
                # A cancelled pipe exchange cannot be reused for a different request.
                if isinstance(model, ModelProcess):
                    await self._close(abort=True)
                    self.state, self.error = "error", f"{type(exc).__name__}: {exc}"
                raise
            finally:
                self.last_used = time.monotonic()


@dataclass
class Prepared:
    items: list[Item]
    wavs: list[np.ndarray]
    seconds_fetch: float


@dataclass
class Stats:
    songs: int = 0
    seconds_gpu: float = 0.0
    last_rate: float | None = None  # songs per second of model time, last batch


class Worker:
    def __init__(self, settings: Settings, store: Store, engine: Engine, client: httpx.AsyncClient, sr: int):
        self.s = settings
        self.store = store
        self.engine = engine
        self.client = client
        self.sr = sr
        self.wake = asyncio.Event()
        self.stats = Stats()
        self._sem = asyncio.Semaphore(settings.downloads)

    async def _load_audio(self, it: Item) -> np.ndarray:
        async def load(source: str) -> np.ndarray:
            return await audio.load(
                self.client, it.kind, source, music_root=self.s.music_root, sr=self.sr,
                clip_s=self.s.clip_s, max_bytes=self.s.max_download_mb * 2**20,
            )

        try:
            return await load(it.source)
        except audio.AudioError as exc:
            # Signed Deezer previews often expire before the overnight CPU job starts.
            if (it.kind != "url" or str(exc) != "HTTP 403" or not re.fullmatch(r"dz:[0-9]+", it.key)
                    or not httpx.URL(it.source).host.endswith(".dzcdn.net")):
                raise
            try:
                response = await self.client.get(f"https://api.deezer.com/track/{it.key[3:]}")
                response.raise_for_status()
                preview = response.json().get("preview")
            except httpx.HTTPError as error:
                raise audio.AudioError("preview refresh failed", retry=True) from error
            if not preview or preview == it.source:
                raise
            url = httpx.URL(preview)
            if url.scheme != "https" or not url.host.endswith(".dzcdn.net"):
                raise
            return await load(preview)

    async def _prepare_one(self, it: Item) -> np.ndarray | None:
        async with self._sem:
            try:
                return await self._load_audio(it)
            except audio.AudioError as e:
                self._fail(it.key, str(e), retry=e.retry)
            except Exception as e:  # a bad file must not stop the queue
                log.exception("prepare %s", it.key)
                self._fail(it.key, f"{type(e).__name__}: {e}", retry=False)
            return None

    def _fail(self, key: str, error: str, *, retry: bool) -> None:
        log.info("item %s failed: %s", key, error)
        self.store.fail(key, error, retry=retry, max_attempts=self.s.max_attempts, retry_s=self.s.retry_s)

    async def prepare(self, items: list[Item]) -> Prepared:
        t = time.monotonic()
        wavs = await asyncio.gather(*(self._prepare_one(it) for it in items))
        ok = [(it, w) for it, w in zip(items, wavs, strict=True) if w is not None]
        return Prepared([it for it, _ in ok], [w for _, w in ok], time.monotonic() - t)

    async def embed(self, p: Prepared) -> None:
        if not p.items:
            return
        t = time.monotonic()
        try:
            vecs = await self.engine.run(lambda m, w: m.embed_audio(w), p.wavs)
        except Exception as e:
            # out of GPU memory and the like: the batch is retried later; the queue goes on
            log.exception("embedding a batch of %d failed", len(p.items))
            for it in p.items:
                self._fail(it.key, f"model: {type(e).__name__}: {e}", retry=True)
            return
        dt = time.monotonic() - t
        for it, w, v in zip(p.items, p.wavs, vecs, strict=True):
            self.store.finish(it.key, v, self.engine.name, len(w) / self.sr)
        self.stats.songs += len(p.items)
        self.stats.seconds_gpu += dt
        self.stats.last_rate = len(p.items) / dt if dt > 0 else None
        log.info(
            "embedded %d in %.2f s on %s (%.1f songs/s; fetch+decode %.2f s)",
            len(p.items), dt, getattr(self.engine.model, "device", "?"), self.stats.last_rate or 0, p.seconds_fetch,
        )

    async def step(self) -> int:
        """One batch, sequentially (tests drive the queue with this). Returns the number of items taken."""
        items = self.store.claim(self.s.batch)
        if items:
            await self.embed(await self.prepare(items))
        return len(items)

    async def _load_or_wait(self) -> bool:
        try:
            await self.engine.ensure()
            return True
        except Exception:
            await asyncio.sleep(self.s.retry_s)
            return False

    async def run(self) -> None:
        """Forever: download batch N+1 while batch N is on the model."""
        pending: asyncio.Task | None = None
        while True:
            try:
                if pending is None:
                    if not self.s.analysis_allowed() and not self.store.catchup_due():
                        if self.engine.model:
                            await self.engine.unload()
                        await asyncio.sleep(self.s.poll_s)
                        continue
                    if not self.store.pending():
                        await self._idle()
                        continue
                    if not await self._load_or_wait():
                        continue
                    items = self.store.claim(self.s.batch, scheduled=self.s.analysis_allowed())
                    if not items:
                        continue
                    pending = asyncio.create_task(self.prepare(items))
                prepared = await pending
                nxt = self.store.claim(self.s.batch, scheduled=self.s.analysis_allowed())
                pending = asyncio.create_task(self.prepare(nxt)) if nxt else None
                await self.embed(prepared)
            except asyncio.CancelledError:
                if pending:
                    pending.cancel()
                raise
            except Exception:
                log.exception("worker loop")
                pending = None
                await asyncio.sleep(self.s.retry_s)

    async def _idle(self) -> None:
        idle = self.s.idle_unload_s
        if idle and self.engine.model and time.monotonic() - self.engine.last_used >= idle and not self.engine.busy.locked():
            await self.engine.unload()
        self.wake.clear()
        if self.store.pending():  # queued between the check and clear()
            return
        try:
            await asyncio.wait_for(self.wake.wait(), self.s.poll_s)
        except TimeoutError:
            pass
