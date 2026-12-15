import datetime
from contextlib import contextmanager

import pytest

import ckan.model as model
from ckan.common import config

from ckanext.nhs import access_stats
from ckanext.nhs.access_stats import (
    ANONYMOUS, BUCKETS, OTHER_SIGNED_IN, UNRECOGNISED_TOKEN, AccessCounter,
    classify, is_internal, tracked_identities,
)
from ckanext.nhs.plugin import RejectControlCharsInPath, _log_safe


@pytest.fixture(autouse=True)
def tracked(monkeypatch):
    monkeypatch.setitem(config, access_stats.CONFIG_KEY, "opendata dataservicessupport")


class FakeConn(object):
    def __init__(self, log, fail):
        self.log, self.fail = log, fail

    def execute(self, statement, params=None):
        if self.fail:
            raise RuntimeError("database is down")
        self.log.append((str(statement), params))


class FakeEngine(object):
    def __init__(self, fail=False):
        self.log, self.fail = [], fail

    @contextmanager
    def begin(self):
        yield FakeConn(self.log, self.fail)


class TestClassify(object):
    def test_tracked_session_and_token(self):
        assert classify("opendata", False) == ("opendata", "session")
        assert classify("opendata", True) == ("opendata", "token")

    def test_other_signed_in_users_share_one_bucket(self):
        assert classify("someone-else", False) == (OTHER_SIGNED_IN, "session")
        assert classify("someone-else", True) == (OTHER_SIGNED_IN, "token")

    def test_anonymous_and_bad_tokens(self):
        assert classify(None, False) == (ANONYMOUS, "anonymous")
        assert classify("", True) == (UNRECOGNISED_TOKEN, "token")

    def test_a_user_called_like_a_bucket_cannot_pose_as_one(self):
        # Labels with brackets can never be valid user names or config entries.
        assert classify("(anonymous)", False) == (OTHER_SIGNED_IN, "session")

    def test_config_ignores_invalid_names(self, monkeypatch):
        monkeypatch.setitem(
            config, access_stats.CONFIG_KEY,
            "opendata, name; (anonymous) UPPER-ok x 'or'1",
        )
        assert tracked_identities() == frozenset({"opendata", "upper-ok"})

    def test_parsed_list_is_cached_and_follows_config_changes(self, monkeypatch):
        first = tracked_identities()
        assert tracked_identities() is first  # same object: not re-parsed per request
        monkeypatch.setitem(config, access_stats.CONFIG_KEY, "someone-new")
        assert tracked_identities() == frozenset({"someone-new"})

    def test_invalid_names_are_warned_about_once(self, monkeypatch, caplog):
        monkeypatch.setitem(config, access_stats.CONFIG_KEY, "good-name bad;name")
        with caplog.at_level("WARNING", logger="ckanext.nhs.access_stats"):
            for _ in range(5):
                tracked_identities()
        assert len([r for r in caplog.records if "Ignoring invalid names" in r.message]) <= 1

    def test_is_internal(self):
        assert is_internal("opendata")
        assert not is_internal("someone-else")
        assert not any(is_internal(b) for b in BUCKETS)


class TestCounter(object):
    def test_key_set_stays_bounded_whatever_the_traffic(self):
        counter = AccessCounter()
        for i in range(5000):
            identity, method = classify("user%d" % i, i % 2 == 0)
            counter.add(identity, method, 200)
        for i in range(1000):
            counter.add(*classify(None, False), status=404)
            counter.add(*classify(None, True), status=401)
        labels = {key[1] for key in counter._counts}
        assert labels <= set(BUCKETS)
        assert len(counter._counts) <= 4

    def test_counts_requests_and_errors(self):
        counter = AccessCounter()
        day = datetime.date(2026, 12, 15)
        for status in (200, 200, 404, 500, 302):
            counter.add("opendata", "token", status, day=day)
        assert counter._counts[(day, "opendata", "token")] == [5, 2]

    def test_flush_upserts_additively_and_empties_buffer(self, monkeypatch):
        engine = FakeEngine()
        monkeypatch.setattr(model.meta, "engine", engine, raising=False)
        counter = AccessCounter()
        counter.add("opendata", "session", 200)
        counter.add("opendata", "session", 500)
        assert counter.flush() == 1
        statements = [sql for sql, _ in engine.log]
        assert any("CREATE TABLE IF NOT EXISTS nhs_access_daily" in s for s in statements)
        upsert = [(sql, p) for sql, p in engine.log if "ON CONFLICT" in sql][0]
        assert "requests = nhs_access_daily.requests + EXCLUDED.requests" in upsert[0]
        assert upsert[1][0]["requests"] == 2 and upsert[1][0]["errors"] == 1
        assert counter._counts == {}
        assert counter.flush() == 0

    def test_values_are_bound_parameters_not_sql_text(self, monkeypatch):
        engine = FakeEngine()
        monkeypatch.setattr(model.meta, "engine", engine, raising=False)
        counter = AccessCounter()
        counter.add("opendata'; DROP TABLE x;--", "session", 200)
        counter.flush()
        upsert_sql = [sql for sql, _ in engine.log if "ON CONFLICT" in sql][0]
        assert "DROP TABLE x" not in upsert_sql

    def test_database_failure_keeps_counts_and_never_raises(self, monkeypatch):
        monkeypatch.setattr(model.meta, "engine", FakeEngine(fail=True), raising=False)
        counter = AccessCounter()
        counter.add("opendata", "session", 200)
        assert counter.flush() == 0
        assert sum(c[0] for c in counter._counts.values()) == 1
        # Recovers once the database is back.
        engine = FakeEngine()
        monkeypatch.setattr(model.meta, "engine", engine, raising=False)
        assert counter.flush() == 1

    def test_due_after_interval_or_event_count(self):
        counter = AccessCounter(flush_every=3600, flush_after=3)
        assert not counter.due()
        counter.add("opendata", "session", 200)
        assert not counter.due()
        counter.add("opendata", "session", 200)
        counter.add("opendata", "session", 200)
        assert counter.due()
        old = AccessCounter(flush_every=0, flush_after=10 ** 6)
        old.add("opendata", "session", 200)
        assert old.due()


class TestLogSafe(object):
    def test_normal_paths_are_unchanged(self):
        path = "/api/3/action/package_search"
        assert _log_safe(path) == path

    def test_newlines_and_spaces_cannot_forge_log_lines(self):
        forged = "/x\nidentity=admin auth_method=session method=GET path=/ status=200"
        safe = _log_safe(forged)
        assert "\n" not in safe and " " not in safe
        assert "%0A" in safe

    def test_control_and_non_ascii_characters_are_encoded(self):
        safe = _log_safe("/a\r\t\x00‮/bé")
        assert safe.isascii() and safe.isprintable()


class TestRejectControlCharsInPath(object):
    def _call(self, path):
        calls = []

        def inner(environ, start_response):
            calls.append(environ["PATH_INFO"])
            start_response("200 OK", [])
            return [b"ok"]

        sent = {}
        app = RejectControlCharsInPath(inner)
        body = app({"PATH_INFO": path}, lambda status, headers: sent.update(status=status))
        return sent["status"], body, calls

    @pytest.mark.parametrize("path", ["/x\nidentity=admin", "/x\r", "/a\tb", "/a\x00b", "/a\x7fb"])
    def test_control_characters_get_400_and_never_reach_the_app(self, path):
        status, body, calls = self._call(path)
        assert status.startswith("400") and calls == []

    @pytest.mark.parametrize("path", ["/", "/dataset/foi-04309", "/api/3/action/package_list", "/a%20b", "/caf\u00e9"])
    def test_normal_paths_pass_through(self, path):
        status, body, calls = self._call(path)
        assert status.startswith("200") and calls == [path]
