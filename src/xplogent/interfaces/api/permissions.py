"""What a staff login may do.

Staff run the phone agent: calls, reports, campaigns, contacts, call training, knowledge
and the guide. Everything else is for admins, and a new route is admin-only until it is
listed here. The chat assistant is admin-only because it can run commands on the server,
which would make every other limit pointless.
"""

from __future__ import annotations

import re

# (methods, path) a staff login may use, before the exceptions below.
_READ = frozenset({"GET", "HEAD"})
_ANY = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})
_STAFF: list[tuple[frozenset[str], re.Pattern[str]]] = [
    (_ANY, re.compile(r"/auth/(?:me|logout|password)")),
    (_ANY, re.compile(r"/voip/.+")),
    (_ANY, re.compile(r"/docs(?:/.*)?")),                     # the knowledge base
    (_READ, re.compile(r"/guide(?:/.*)?")),
    (_READ, re.compile(r"/(?:status|config|config/full|models)")),
    (frozenset({"POST"}), re.compile(r"/ui/tour")),
]
# Phone-agent settings: phone lines, the CRM link, legal calling hours, spending and
# compliance sign-offs, sample data, and which numbers test calls may ring.
_ADMIN = [
    (_ANY - _READ, re.compile(r"/voip/sip(?:/.*)?")),
    (_ANY - _READ, re.compile(r"/voip/(?:hours|hours/refresh|demo|test-numbers|alerts/test|crm/test|telnyx/test)")),
    (_ANY - _READ, re.compile(r"/voip/campaigns/[^/]+/cold-signoff")),
]
_STAFF_SOCKETS = ("/ws/voip/test", "/ws/voip/ping")


def staff_may(method: str, path: str) -> bool:
    path = path.rstrip("/") or "/"
    if any(method in m and p.fullmatch(path) for m, p in _ADMIN):
        return False
    return any(method in m and p.fullmatch(path) for m, p in _STAFF)


def staff_may_open(path: str) -> bool:
    """WebSockets."""
    return path in _STAFF_SOCKETS
