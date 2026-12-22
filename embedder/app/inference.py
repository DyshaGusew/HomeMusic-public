"""The model and PyTorch live only in a disposable process, on CPU and CUDA alike."""
import multiprocessing
from multiprocessing.connection import Connection

import numpy as np

from .config import Settings
from .models import GpuBusy, load_model


def _serve(conn: Connection, settings: Settings) -> None:
    with conn:
        try:
            model = load_model(settings)
        except Exception as exc:
            conn.send(("busy" if isinstance(exc, GpuBusy) else "error", f"{type(exc).__name__}: {exc}"))
            return
        try:
            conn.send(("ok", (model.device, model.dim, model.sr)))
            while True:
                try:
                    request = conn.recv()
                except EOFError:
                    return
                if request is None:
                    return
                op, data = request
                try:
                    result = model.embed_audio(data) if op == "audio" else model.embed_text(data)
                except Exception as exc:
                    conn.send(("error", f"{type(exc).__name__}: {exc}"))
                    return
                finally:
                    del request, data
                conn.send(("ok", result))
        finally:
            model.close()


class ModelProcess:
    """One private pipe, one request at a time under Engine.busy. No server sockets or DB in the child."""

    def __init__(self, settings: Settings):
        ctx = multiprocessing.get_context("spawn")
        self.conn, child = ctx.Pipe()
        self.process = ctx.Process(target=_serve, args=(child, settings), name="audio-model")
        self.name = "fake" if settings.model == "fake" else settings.model_repo
        try:
            self.process.start()
        except BaseException:
            self.conn.close()
            raise
        finally:
            child.close()

    def _receive(self):
        try:
            status, value = self.conn.recv()
        except EOFError as exc:
            raise RuntimeError("model process exited before replying") from exc
        if status == "busy":
            raise GpuBusy(value)
        if status != "ok":
            raise RuntimeError(value)
        return value

    def ready(self) -> None:
        self.device, self.dim, self.sr = self._receive()

    def embed_audio(self, wavs: list[np.ndarray]) -> np.ndarray:
        self.conn.send(("audio", wavs))
        return self._receive()

    def embed_text(self, texts: list[str]) -> np.ndarray:
        self.conn.send(("text", texts))
        return self._receive()

    def close(self, *, abort: bool = False) -> None:
        if self.conn.closed:
            return
        try:
            if not abort:
                try:
                    self.conn.send(None)
                except OSError:
                    pass
                self.process.join(3)
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(2)
            if self.process.is_alive():
                self.process.kill()
            self.process.join()
        finally:
            self.conn.close()
            self.process.close()
