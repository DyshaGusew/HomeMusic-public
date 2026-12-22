"""Export library paths and aggregate priorities to the local analysis job."""
import asyncio
import json
from collections import Counter

from sqlalchemy import select

from app import db
from app.config import get_settings
from app.mixes.build import library_items
from app.mixes.taste_math import Trace, calculate_profile
from app.mixes.taste_snapshot import load_snapshot
from app.models import User, utcnow


async def export():
    now = utcnow()
    liked = set()
    plays = Counter()
    async with db.session_scope() as session:
        for uid in (await session.scalars(select(User.id))).all():
            trace = Trace()
            profile = calculate_profile(await load_snapshot(session, uid, now=now), now=now,
                                        timezone=get_settings().timezone, trace=trace)
            for track in profile.tracks.values():
                keys = {track.key, track.ref}
                if track.nd_song_id:
                    keys.add("nd:" + track.nd_song_id)
                count = sum(c.kind == "finish" for c in trace.tracks.get(track.key, []))
                for key in keys - {None}:
                    if track.liked:
                        liked.add(key)
                    if count:
                        plays[key] += count
    return {"files": await library_items(), "liked": sorted(liked), "plays": dict(plays)}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(export())))
