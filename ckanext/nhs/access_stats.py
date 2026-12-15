"""Per-day request counters per identity, behind /api/extract-access (ODP #257).

The identity-tagged access log only goes to the pods' stderr, so the ODP team
cannot read it. This keeps a small, durable summary instead: for each UTC day,
how many requests (and how many errors) each *named* identity made, and in
which way they connected (website session or API token).

Design limits, on purpose:

* Only identities in ``ckanext.nhs.access_tracked_identities`` are stored by
  name (the team's own accounts). Every other signed-in user is counted in one
  shared bucket, so the table holds no per-person history for the public and
  its size cannot be driven up by choosing usernames or URLs.
* No path, query string, IP address or User-Agent is stored.
* Counting happens in memory and is written to Postgres in batches (at most
  once a minute per process), so there is no database write per request and a
  database problem can never fail a request.
"""
import atexit
import datetime
import logging
import re
import threading
import time

from sqlalchemy import text

import ckan.model as model
from ckan.common import config

log = logging.getLogger(__name__)

TABLE = "nhs_access_daily"

ANONYMOUS = "(anonymous)"
OTHER_SIGNED_IN = "(other signed-in users)"
UNRECOGNISED_TOKEN = "(unrecognised token)"
BUCKETS = (ANONYMOUS, OTHER_SIGNED_IN, UNRECOGNISED_TOKEN)

SESSION = "session"
TOKEN = "token"
ANONYMOUS_METHOD = "anonymous"

CONFIG_KEY = "ckanext.nhs.access_tracked_identities"
DEFAULT_TRACKED = "opendata dataservicessupport nhs-dashboard-service"

FLUSH_EVERY_SECONDS = 60
FLUSH_AFTER_EVENTS = 2000

# CKAN user names are lower case letters, digits, '-' and '_' (SSO names may
# also hold '.'). Anything else in the config is ignored rather than stored.
_VALID_IDENTITY = re.compile(r"^[a-z0-9][a-z0-9_.\-]{1,99}$")

_CREATE_SQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    day         date    NOT NULL,
    identity    text    NOT NULL,
    auth_method text    NOT NULL,
    requests    bigint  NOT NULL DEFAULT 0,
    errors      bigint  NOT NULL DEFAULT 0,
    PRIMARY KEY (day, identity, auth_method)
)
"""

_UPSERT_SQL = f"""
INSERT INTO {TABLE} (day, identity, auth_method, requests, errors)
VALUES (:day, :identity, :auth_method, :requests, :errors)
ON CONFLICT (day, identity, auth_method) DO UPDATE
SET requests = {TABLE}.requests + EXCLUDED.requests,
    errors   = {TABLE}.errors   + EXCLUDED.errors
"""

_SELECT_SQL = f"""
SELECT day, identity, auth_method, requests, errors
FROM {TABLE}
WHERE day >= :since AND day <= :until
ORDER BY day, identity, auth_method
"""


_parsed = ("", frozenset())  # (raw config value, parsed names), refreshed when the value changes


def tracked_identities():
    """The named accounts we keep per-identity counts for (lower case).

    Called on every request, so the parsed list is cached until the config
    value changes (and invalid names are warned about once, not every time).
    """
    global _parsed
    raw = config.get(CONFIG_KEY) or DEFAULT_TRACKED
    if raw != _parsed[0]:
        names = {n.strip().lower() for n in re.split(r"[\s,]+", raw) if n.strip()}
        valid = {n for n in names if _VALID_IDENTITY.match(n)}
        if valid != names:
            log.warning("Ignoring invalid names in %s: %s", CONFIG_KEY, sorted(names - valid))
        _parsed = (raw, frozenset(valid))
    return _parsed[1]


def classify(user, has_auth_header):
    """(identity label, auth method) to count a request under.

    ``user`` is the user name CKAN resolved for the request (falsy when not
    signed in); ``has_auth_header`` says an Authorization header was sent, which
    is how API tokens arrive. The label is a tracked user name or one of the
    fixed BUCKETS, never free text from the request.
    """
    tracked = tracked_identities()
    if has_auth_header:
        if not user:
            return UNRECOGNISED_TOKEN, TOKEN
        return (user if user in tracked else OTHER_SIGNED_IN), TOKEN
    if user:
        return (user if user in tracked else OTHER_SIGNED_IN), SESSION
    return ANONYMOUS, ANONYMOUS_METHOD


class AccessCounter(object):
    """In-memory counters, merged into Postgres in small batches."""

    def __init__(self, flush_every=FLUSH_EVERY_SECONDS, flush_after=FLUSH_AFTER_EVENTS):
        self._lock = threading.Lock()
        self._counts = {}  # (day, identity, auth_method) -> [requests, errors]
        self._events = 0
        self._last_flush = time.monotonic()
        self._flush_every = flush_every
        self._flush_after = flush_after
        self._table_ready = False

    def add(self, identity, auth_method, status, day=None):
        day = day or datetime.datetime.utcnow().date()
        with self._lock:
            cell = self._counts.setdefault((day, identity, auth_method), [0, 0])
            cell[0] += 1
            if status >= 400:
                cell[1] += 1
            self._events += 1

    def due(self):
        with self._lock:
            if not self._counts:
                return False
            return (self._events >= self._flush_after
                    or time.monotonic() - self._last_flush >= self._flush_every)

    def _take(self):
        with self._lock:
            taken, self._counts = self._counts, {}
            self._events = 0
            self._last_flush = time.monotonic()
        return taken

    def _put_back(self, taken):
        """After a failed write keep the counts (the key set is bounded)."""
        with self._lock:
            for key, (requests, errors) in taken.items():
                cell = self._counts.setdefault(key, [0, 0])
                cell[0] += requests
                cell[1] += errors
                self._events += requests

    def ensure_table(self):
        if self._table_ready:
            return
        with model.meta.engine.begin() as conn:
            conn.execute(text(_CREATE_SQL))
        self._table_ready = True

    def flush(self):
        """Write the buffered counts. Never raises: returns rows written."""
        taken = self._take()
        if not taken:
            return 0
        try:
            self.ensure_table()
            params = [
                {"day": day, "identity": identity, "auth_method": method,
                 "requests": counts[0], "errors": counts[1]}
                for (day, identity, method), counts in taken.items()
            ]
            with model.meta.engine.begin() as conn:
                conn.execute(text(_UPSERT_SQL), params)
            return len(params)
        except Exception:
            log.exception("Could not save access counts; will retry")
            self._put_back(taken)
            return 0

    def rows(self, since, until):
        """Saved rows with since <= day <= until (dates, inclusive)."""
        self.ensure_table()
        with model.meta.engine.connect() as conn:
            result = conn.execute(text(_SELECT_SQL), {"since": since, "until": until})
            return [dict(r._mapping) for r in result]


counter = AccessCounter()
atexit.register(counter.flush)


def record(user, has_auth_header, status):
    """Count one request. Called from the after-request hook; never raises."""
    try:
        identity, method = classify(user, has_auth_header)
        counter.add(identity, method, status)
        if counter.due():
            counter.flush()
    except Exception:
        log.exception("Failed to count request for the access summary")


def is_internal(identity):
    """True for the named team accounts (not the shared buckets)."""
    return identity not in BUCKETS and identity in tracked_identities()
