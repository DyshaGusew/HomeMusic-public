import sqlite3

from app.catchup import start
from app.db import Store


def test_catchup_snapshot(tmp_path):
    path = tmp_path / "queue.db"
    store = Store(path, now=lambda: 10)
    db = sqlite3.connect(path)
    store.enqueue([("dz:1", "url", "old"), ("dz:2", "url", "gone")], force=False, model="fake")
    store.claim(2)
    for key, code in [("dz:1", 403), ("dz:2", 404)]:
        store.fail(key, f"HTTP {code}", retry=False, max_attempts=1, retry_s=0)
    data = {"files": [{"key": "nd:1", "path": "a.mp3"}], "liked": ["nd:1"], "plays": {"dz:1": 5}}
    assert start(db, data, 10) == 1
    store.enqueue([("dz:3", "url", "new")], force=False, model="fake")
    assert store.catchup_due()
    assert [i.key for i in store.claim(5, scheduled=False)] == ["nd:1", "dz:1"]
    for key in ["nd:1", "dz:1"]:
        store.fail(key, "bad", retry=False, max_attempts=1, retry_s=0)
    assert db.execute("SELECT count(*) FROM catchup").fetchone()[0] == 0
    assert not store.catchup_due()
    assert store.claim(5, scheduled=False) == []
    assert [i.key for i in store.claim(5)] == ["dz:3"]
    db.close()
    store.close()
