"""One fixed backlog. The worker resumes its configured hours after completion or expiry."""
import json
import sqlite3
import sys
import time

from app.config import Settings


def start(db, data, now):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM catchup")
        for item in data["files"]:
            db.execute("""
                INSERT INTO items(key,kind,source,status,created_at,updated_at)
                VALUES(?,'path',?,'queued',?,?)
                ON CONFLICT(key) DO UPDATE SET kind='path',source=excluded.source,status='queued',
                    attempts=0,error=NULL,not_before=0,updated_at=excluded.updated_at
                WHERE items.status!='running' AND (items.kind!='path' OR items.source!=excluded.source)
            """, (item["key"], item["path"], now, now))
        retries = db.execute("""
            UPDATE items SET status='queued',attempts=0,error=NULL,not_before=0,updated_at=?
            WHERE kind='url' AND key LIKE 'dz:%' AND status='error' AND error='HTTP 403'
        """, (now,)).rowcount
        db.execute("""INSERT INTO catchup(key,expires)
                      SELECT key,? FROM items WHERE status IN ('queued','running')""", (now + 72 * 3600,))
        db.executemany("UPDATE catchup SET liked=1 WHERE key=?", [(k,) for k in data["liked"]])
        db.executemany("UPDATE catchup SET plays=? WHERE key=?", [(v, k) for k, v in data["plays"].items()])
    return retries


def main():
    db = sqlite3.connect(Settings().db_path, timeout=30)
    action = sys.argv[1]
    if action == "start":
        print("Повторно поставлено превью:", start(db, json.load(sys.stdin), time.time()))
    elif action == "stop":
        with db:
            db.execute("DELETE FROM catchup")
    elif action != "status":
        raise SystemExit("start | status | stop")
    print(db.execute("SELECT count(*) FROM catchup WHERE expires>?", (time.time(),)).fetchone()[0])


if __name__ == "__main__":
    main()
