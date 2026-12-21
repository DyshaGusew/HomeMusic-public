"""Client identifiers reserved for synthetic traffic and internal jobs."""
from sqlalchemy import and_, func

from app.models import PlayEvent

_INTERNAL = ("qa", "test", "bench", "import", "web-user-agent", "homemusic-hub")
_PREFIXES = ("qa-", "web-qa", "bench-")


def internal_client(client: str | None) -> bool:
    c = (client or "").lower()
    return c in _INTERNAL or c.startswith(_PREFIXES) or c.endswith("-debug")


def player_events():
    c = func.lower(PlayEvent.client)
    return and_(c.not_in(_INTERNAL), ~c.endswith("-debug"), *(~c.startswith(p) for p in _PREFIXES))
