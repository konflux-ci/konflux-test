"""Unit tests for the parts of python/stale_image_check.py that talk to a
registry or to Pyxis.

Nothing here opens a socket. Every test drives the real code against a fake
`requests` session, a fake PyxisClient or a fake RegistryClient, so the retry
policy, the credential search path, the catalog query shapes and the bundle
layer unpacking are all exercised offline. The companion file
test_stale_image_check.py covers the pure helpers, and
test_stale_image_check_cli.py covers evaluate_image() and the CLI.
"""

import gzip
import io
import json
import os
import tarfile
import types

import pytest
import requests

import stale_image_check as sic


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status_code=200, json_data=None, headers=None,
                 content=b"", chunks=None):
        self.status_code = status_code
        self._json = json_data
        self.headers = headers or {}
        self.content = content
        self._chunks = chunks or []
        self.closed = False

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def iter_content(self, chunk_size=65536):
        return iter(self._chunks)

    def close(self):
        self.closed = True


class FakeSession:
    """Returns whatever `handler(method, url, **kwargs)` gives; an Exception
    instance is raised rather than returned, so transport failures can be
    scripted in the same queue as responses."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        result = self.handler(method, url, **kwargs)
        if isinstance(result, Exception):
            raise result
        return result


def queued(*results):
    items = list(results)

    def handler(method, url, **kwargs):
        return items.pop(0)
    return handler


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Backoff is real time; the tests assert on the delays, not spend them."""
    slept = []
    monkeypatch.setattr(sic.time, "sleep", slept.append)
    monkeypatch.setattr(sic.random, "uniform", lambda a, b: 0.0)
    return slept


# --------------------------------------------------------------------------
# request_with_retry
# --------------------------------------------------------------------------

def test_request_with_retry_returns_a_non_retryable_response_immediately(no_sleep):
    session = FakeSession(queued(FakeResponse(404)))
    resp = sic.request_with_retry(session, "GET", "https://example.test/x")
    assert resp.status_code == 404
    assert len(session.calls) == 1
    assert no_sleep == []


def test_request_with_retry_retries_5xx_then_succeeds(no_sleep):
    session = FakeSession(queued(FakeResponse(503), FakeResponse(502), FakeResponse(200)))
    resp = sic.request_with_retry(session, "GET", "https://example.test/x")
    assert resp.status_code == 200
    assert no_sleep == [1.0, 2.0]  # exponential, jitter zeroed by the fixture


def test_request_with_retry_gives_the_caller_the_last_error_response():
    """The final attempt's response is returned, not raised, so the caller
    decides whether a persistent 503 is fatal."""
    session = FakeSession(queued(*[FakeResponse(503) for _ in range(3)]))
    resp = sic.request_with_retry(session, "GET", "https://example.test/x", retries=2)
    assert resp.status_code == 503
    assert len(session.calls) == 3


def test_request_with_retry_honours_a_numeric_retry_after(no_sleep):
    session = FakeSession(queued(
        FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(200)))
    sic.request_with_retry(session, "GET", "https://example.test/x")
    assert no_sleep == [7.0]


def test_request_with_retry_caps_retry_after_at_max_delay(no_sleep):
    session = FakeSession(queued(
        FakeResponse(429, headers={"Retry-After": "9999"}), FakeResponse(200)))
    sic.request_with_retry(session, "GET", "https://example.test/x", max_delay=30.0)
    assert no_sleep == [30.0]


def test_request_with_retry_falls_back_when_retry_after_is_an_http_date(no_sleep):
    """The HTTP-date form is legal and unparseable as a float; it must not
    abort the retry."""
    session = FakeSession(queued(
        FakeResponse(503, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
        FakeResponse(200)))
    sic.request_with_retry(session, "GET", "https://example.test/x")
    assert no_sleep == [1.0]


def test_request_with_retry_retries_connection_errors(no_sleep):
    session = FakeSession(queued(requests.ConnectionError("reset"), FakeResponse(200)))
    assert sic.request_with_retry(session, "GET", "https://example.test/x").status_code == 200


def test_request_with_retry_raises_the_last_exception_when_every_attempt_fails():
    session = FakeSession(queued(*[requests.ConnectionError("reset") for _ in range(3)]))
    with pytest.raises(requests.ConnectionError):
        sic.request_with_retry(session, "GET", "https://example.test/x", retries=2)


def test_request_with_retry_charges_the_budget_per_attempt():
    """Retries are real outbound requests; counting only the first would let a
    retry storm slip past the cap."""
    budget = sic.RequestBudget(limit=10)
    session = FakeSession(queued(FakeResponse(503), FakeResponse(200)))
    sic.request_with_retry(session, "GET", "https://example.test/x", budget=budget)
    assert budget.used == 2


def test_request_with_retry_stops_when_the_budget_runs_out():
    budget = sic.RequestBudget(limit=1)
    session = FakeSession(queued(FakeResponse(503), FakeResponse(200)))
    with pytest.raises(sic.BudgetExhausted):
        sic.request_with_retry(session, "GET", "https://example.test/x", budget=budget)


# --------------------------------------------------------------------------
# PyxisClient
# --------------------------------------------------------------------------

def test_pyxis_client_prefixes_a_relative_path_with_the_catalog_base():
    pyx = sic.PyxisClient()
    pyx.session = FakeSession(queued(FakeResponse(200, json_data={})))
    pyx.get("/images", params={"page_size": 1})
    method, url, kwargs = pyx.session.calls[0]
    assert (method, url) == ("GET", f"{sic.CATALOG_API_BASE}/images")
    assert kwargs["params"] == {"page_size": 1}


def test_pyxis_client_passes_an_absolute_url_through():
    pyx = sic.PyxisClient()
    pyx.session = FakeSession(queued(FakeResponse(200, json_data={})))
    pyx.get("https://example.test/v1/images")
    assert pyx.session.calls[0][1] == "https://example.test/v1/images"


# --------------------------------------------------------------------------
# catalog_image_by_digest
# --------------------------------------------------------------------------

class FakePyxis:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def get(self, path, params=None):
        self.calls.append((path, params))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def test_catalog_image_by_digest_finds_a_manifest_list_digest():
    pyx = FakePyxis(FakeResponse(200, json_data={"data": [{"image_id": "i1"}]}))
    record, status = sic.catalog_image_by_digest(pyx, "sha256:abc")
    assert (record["image_id"], status) == ("i1", "found")
    assert pyx.calls[0][1]["filter"] == 'repositories.manifest_list_digest=="sha256:abc"'


def test_catalog_image_by_digest_falls_back_to_the_schema2_field():
    """Single-arch images are stored under manifest_schema2_digest, so an
    empty manifest_list_digest answer is not yet 'absent'."""
    pyx = FakePyxis(
        FakeResponse(200, json_data={"data": []}),
        FakeResponse(200, json_data={"data": [{"image_id": "i2"}]}),
    )
    record, status = sic.catalog_image_by_digest(pyx, "sha256:abc")
    assert (record["image_id"], status) == ("i2", "found")
    assert pyx.calls[1][1]["filter"] == 'repositories.manifest_schema2_digest=="sha256:abc"'


def test_catalog_image_by_digest_reports_absent_when_neither_field_matches():
    """Absent means unreleased, which the caller must surface as an explicit
    unknown rather than as 'current'."""
    pyx = FakePyxis(
        FakeResponse(200, json_data={"data": []}),
        FakeResponse(200, json_data={"data": []}),
    )
    assert sic.catalog_image_by_digest(pyx, "sha256:abc") == (None, "absent")


def test_catalog_image_by_digest_skips_a_404_and_keeps_looking():
    pyx = FakePyxis(FakeResponse(404), FakeResponse(200, json_data={"data": [{"image_id": "i"}]}))
    assert sic.catalog_image_by_digest(pyx, "sha256:abc")[1] == "found"


def test_catalog_image_by_digest_distinguishes_a_failed_lookup_from_absence():
    pyx = FakePyxis(FakeResponse(500))
    assert sic.catalog_image_by_digest(pyx, "sha256:abc") == (None, "error")


# --------------------------------------------------------------------------
# catalog_latest_by_cpe
# --------------------------------------------------------------------------

CPE = "cpe:/a:redhat:openshift:4.14::el8"


def _catalog_item(cpe=CPE, digest="sha256:new", tags=("v4.14.1", "latest"),
                  created="2026-12-01T00:00:00+00:00", advisory="RHBA-2026:1234"):
    return {
        "image_id": "img-1",
        "creation_date": created,
        "parsed_data": {"labels": [{"name": "cpe", "value": cpe}]},
        "repositories": [{
            "registry": sic.CATALOG_REGISTRY,
            "repository": "ns/foo",
            "manifest_list_digest": digest,
            "image_advisory_id": advisory,
            "tags": [{"name": t} for t in tags],
        }],
        "freshness_grades": [
            {"grade": "A", "start_date": "2026-01-01T00:00:00Z", "end_date": None},
        ],
        "container_grades": {"status_message": "ok"},
    }


def test_catalog_latest_by_cpe_returns_the_first_matching_row():
    """Rows arrive sorted creation_date[desc], so the first CPE match is the
    newest image in the stream."""
    pyx = FakePyxis(FakeResponse(200, json_data={"total": 2, "data": [
        _catalog_item(cpe="cpe:/a:redhat:openshift:4.13::el8", digest="sha256:other"),
        _catalog_item(),
    ]}))
    out = sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE)
    assert out["status"] == "match"
    assert out["digest"] == "sha256:new"
    assert out["tags"] == ["latest", "v4.14.1"]
    assert out["advisory"] == "RHBA-2026:1234"
    assert out["grade"] == "A"
    assert out["grade_expires"] is None
    assert out["container_grade_status"] == "ok"


def test_catalog_latest_by_cpe_queries_registry_access_and_the_requested_arch():
    pyx = FakePyxis(FakeResponse(200, json_data={"total": 1, "data": [_catalog_item()]}))
    sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE, architecture="arm64")
    url, params = pyx.calls[0]
    assert url == (f"{sic.CATALOG_API_BASE}/repositories/registry/{sic.CATALOG_REGISTRY}"
                   "/repository/ns/foo/images")
    assert params["filter"].startswith('architecture=="arm64"')
    assert params["sort_by"] == "creation_date[desc]"


def test_catalog_latest_by_cpe_falls_back_to_the_schema2_digest():
    item = _catalog_item()
    del item["repositories"][0]["manifest_list_digest"]
    item["repositories"][0]["manifest_schema2_digest"] = "sha256:single-arch"
    pyx = FakePyxis(FakeResponse(200, json_data={"total": 1, "data": [item]}))
    assert sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE)["digest"] == "sha256:single-arch"


def test_catalog_latest_by_cpe_reports_repo_not_indexed_on_404():
    pyx = FakePyxis(FakeResponse(404))
    assert sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE) == {"status": "repo_not_indexed"}


def test_catalog_latest_by_cpe_reports_repo_not_indexed_on_an_empty_first_page():
    """HTTP 200 with zero rows is how the catalog answers for a repository it
    does not index under registry.access.redhat.com."""
    pyx = FakePyxis(FakeResponse(200, json_data={"total": 0, "data": []}))
    assert sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE) == {"status": "repo_not_indexed"}


def test_catalog_latest_by_cpe_distinguishes_indexed_but_unmatched():
    """'Indexed, nothing carries this CPE' is a different fact from 'never
    looked', and the two must not collapse into one status."""
    pyx = FakePyxis(FakeResponse(200, json_data={
        "total": 1, "data": [_catalog_item(cpe="cpe:/a:redhat:openshift:4.13::el8")]}))
    assert sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE) == {"status": "no_cpe_match"}


def test_catalog_latest_by_cpe_pages_until_it_finds_a_match():
    full_page = [_catalog_item(cpe="cpe:/other") for _ in range(100)]
    pyx = FakePyxis(
        FakeResponse(200, json_data={"total": 101, "data": full_page}),
        FakeResponse(200, json_data={"total": 101, "data": [_catalog_item()]}),
    )
    assert sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE)["status"] == "match"
    assert [c[1]["page"] for c in pyx.calls] == [0, 1]


def test_catalog_latest_by_cpe_stops_at_max_pages():
    full_page = [_catalog_item(cpe="cpe:/other") for _ in range(100)]
    pyx = FakePyxis(FakeResponse(200, json_data={"total": 500, "data": full_page}))
    assert sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE, max_pages=1) == {"status": "no_cpe_match"}
    assert len(pyx.calls) == 1


def test_catalog_latest_by_cpe_reports_error_on_a_transport_failure():
    pyx = FakePyxis(requests.ConnectionError("boom"))
    assert sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE) == {"status": "error"}


def test_catalog_latest_by_cpe_lets_budget_exhaustion_end_the_run():
    """Every other failure degrades to a status; a spent budget must not, or a
    truncated scan would read as 'nothing newer exists'."""
    pyx = FakePyxis(sic.BudgetExhausted("spent"))
    with pytest.raises(sic.BudgetExhausted):
        sic.catalog_latest_by_cpe(pyx, "ns/foo", CPE)


# --------------------------------------------------------------------------
# credential search path
# --------------------------------------------------------------------------

@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for var in ("REGISTRY_AUTH_FILE", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "DOCKER_CONFIG"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def test_auth_file_search_path_order(clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/cfg")
    paths = [p for p, _ in sic.auth_file_search_path("/explicit/auth.json")]
    assert paths == [
        "/explicit/auth.json",
        "/run/user/1000/containers/auth.json",
        "/cfg/containers/auth.json",
        os.path.join(str(clean_env), ".docker/config.json"),
        os.path.join(str(clean_env), ".dockercfg"),
    ]


def test_auth_file_search_path_uses_registry_auth_file_when_no_override(clean_env, monkeypatch):
    monkeypatch.setenv("REGISTRY_AUTH_FILE", "/env/auth.json")
    assert sic.auth_file_search_path()[0] == ("/env/auth.json", "containers")


def test_auth_file_search_path_treats_docker_config_as_a_directory(clean_env, monkeypatch, tmp_path):
    """DOCKER_CONFIG is a directory in docker's own definition; reading it as a
    file finds nothing whenever it is set the documented way."""
    docker_dir = tmp_path / "dockerdir"
    docker_dir.mkdir()
    monkeypatch.setenv("DOCKER_CONFIG", str(docker_dir))
    paths = [p for p, _ in sic.auth_file_search_path()]
    assert str(docker_dir / "config.json") in paths


def test_auth_file_search_path_accepts_docker_config_as_a_file(clean_env, monkeypatch, tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}")
    monkeypatch.setenv("DOCKER_CONFIG", str(cfg))
    assert (str(cfg), "docker") in sic.auth_file_search_path()


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def test_resolve_registry_credential_prefers_the_most_specific_key(clean_env, tmp_path):
    authfile = _write(tmp_path / "auth.json", {"auths": {
        "quay.io": {"username": "broad", "password": "p"},
        "quay.io/org/repo": {"username": "narrow", "password": "p"},
    }})
    cred = sic.resolve_registry_credential("quay.io", "org/repo", str(authfile))
    assert cred.basic == ("narrow", "p")


def test_resolve_registry_credential_returns_none_when_nothing_matches(clean_env, tmp_path):
    authfile = _write(tmp_path / "auth.json", {"auths": {"other.io": {"username": "u", "password": "p"}}})
    assert sic.resolve_registry_credential("quay.io", "org/repo", str(authfile)) is None


def test_resolve_registry_credential_skips_a_malformed_file(clean_env, monkeypatch, tmp_path, capsys):
    """A broken file earlier in the search path must not mask a good
    credential later in it."""
    broken = tmp_path / "broken.json"
    broken.write_text("{ not json")
    runtime = tmp_path / "run"
    _write(runtime / "containers" / "auth.json", {"auths": {"quay.io": {"username": "u", "password": "p"}}})
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))

    cred = sic.resolve_registry_credential("quay.io", None, str(broken))
    assert cred.basic == ("u", "p")
    assert "ignoring unreadable auth file" in capsys.readouterr().err


def test_resolve_registry_credential_reads_the_unwrapped_dockercfg(clean_env, tmp_path):
    """~/.dockercfg is a bare {registry: {...}} map with no "auths" wrapper."""
    _write(clean_env / ".dockercfg", {"quay.io": {"username": "u", "password": "p"}})
    cred = sic.resolve_registry_credential("quay.io", None)
    assert cred.basic == ("u", "p")


def test_resolve_registry_credential_prefers_a_cred_helper_over_a_stored_entry(clean_env, monkeypatch, tmp_path):
    """credHelpers means the auths entry is deliberately not authoritative."""
    authfile = _write(tmp_path / "auth.json", {
        "auths": {"quay.io": {"username": "stored", "password": "p"}},
        "credHelpers": {"quay.io": "pass"},
    })
    monkeypatch.setattr(sic, "_credential_from_helper",
                        lambda helper, registry: sic.RegistryCredential(basic=("helper", "s"), source=helper))
    assert sic.resolve_registry_credential("quay.io", None, str(authfile)).basic == ("helper", "s")


def test_resolve_registry_credential_falls_back_when_the_helper_has_nothing(clean_env, monkeypatch, tmp_path):
    authfile = _write(tmp_path / "auth.json", {
        "auths": {"quay.io": {"username": "stored", "password": "p"}},
        "credHelpers": {"quay.io": "pass"},
    })
    monkeypatch.setattr(sic, "_credential_from_helper", lambda helper, registry: None)
    assert sic.resolve_registry_credential("quay.io", None, str(authfile)).basic == ("stored", "p")


def test_resolve_registry_credential_uses_credsstore_only_for_a_known_key(clean_env, monkeypatch, tmp_path):
    """With credsStore the auths entry is an empty marker, so the key's
    presence is the only signal that this store holds the registry."""
    calls = []
    monkeypatch.setattr(sic, "_credential_from_helper",
                        lambda helper, registry: calls.append((helper, registry)) or
                        sic.RegistryCredential(basic=("store", "s"), source=helper))

    hit = _write(tmp_path / "hit.json", {"auths": {"quay.io": {}}, "credsStore": "desktop"})
    assert sic.resolve_registry_credential("quay.io", None, str(hit)).basic == ("store", "s")

    calls.clear()
    miss = _write(tmp_path / "miss.json", {"auths": {"other.io": {}}, "credsStore": "desktop"})
    assert sic.resolve_registry_credential("quay.io", None, str(miss)) is None
    assert calls == []


def _proc(returncode=0, stdout=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def test_credential_from_helper_reads_username_and_secret(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"], seen["input"] = cmd, kwargs.get("input")
        return _proc(stdout=json.dumps({"Username": "u", "Secret": "s"}))

    monkeypatch.setattr(sic.subprocess, "run", fake_run)
    cred = sic._credential_from_helper("pass", "quay.io")
    assert cred.basic == ("u", "s")
    assert cred.source == "docker-credential-pass"
    assert seen["cmd"] == ["docker-credential-pass", "get"]
    assert seen["input"] == "quay.io"


def test_credential_from_helper_treats_token_username_as_an_identity_token(monkeypatch):
    monkeypatch.setattr(sic.subprocess, "run",
                        lambda *a, **k: _proc(stdout=json.dumps({"Username": "<token>", "Secret": "tok"})))
    cred = sic._credential_from_helper("pass", "quay.io")
    assert (cred.basic, cred.identity_token) == (None, "tok")


@pytest.mark.parametrize("proc", [
    _proc(returncode=1, stdout=""),
    _proc(stdout="   "),
    _proc(stdout="not json"),
    _proc(stdout=json.dumps({"Username": "u"})),            # no secret
    _proc(stdout=json.dumps({"Secret": "s"})),              # no username
])
def test_credential_from_helper_returns_none_on_unusable_output(monkeypatch, proc):
    monkeypatch.setattr(sic.subprocess, "run", lambda *a, **k: proc)
    assert sic._credential_from_helper("pass", "quay.io") is None


def test_credential_from_helper_survives_a_missing_binary(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("docker-credential-nope")
    monkeypatch.setattr(sic.subprocess, "run", boom)
    assert sic._credential_from_helper("nope", "quay.io") is None


# --------------------------------------------------------------------------
# RegistryClient
# --------------------------------------------------------------------------

def _client(monkeypatch, handler, credential=None, registry="registry.test", repo="ns/foo"):
    monkeypatch.setattr(sic, "resolve_registry_credential", lambda *a, **k: credential)
    client = sic.RegistryClient(registry, repo)
    client.session = FakeSession(handler)
    return client


BEARER = 'Bearer realm="https://auth.test/token",service="registry.test",scope="repository:ns/foo:pull"'


def test_registry_client_exchanges_basic_auth_for_a_bearer_token(monkeypatch):
    responses = [
        FakeResponse(401, headers={"WWW-Authenticate": BEARER}),
        FakeResponse(200, json_data={"token": "tok-1"}),
        FakeResponse(200, json_data={"tags": ["v1"]}),
    ]
    client = _client(monkeypatch, queued(*responses),
                     credential=sic.RegistryCredential(basic=("u", "p"), source="test"))
    assert client.list_tags() == ["v1"]

    _, token_url, token_kwargs = client.session.calls[1]
    assert token_url == "https://auth.test/token"
    assert token_kwargs["auth"] == ("u", "p")
    assert token_kwargs["params"] == {"service": "registry.test",
                                      "scope": "repository:ns/foo:pull"}
    assert client.session.calls[2][2]["headers"]["Authorization"] == "Bearer tok-1"


def test_registry_client_uses_the_refresh_token_grant_for_an_identity_token(monkeypatch):
    """An identitytoken is an OAuth2 refresh token, not a password: sending it
    as Basic auth would be rejected."""
    client = _client(monkeypatch, queued(
        FakeResponse(401, headers={"WWW-Authenticate": BEARER}),
        FakeResponse(200, json_data={"access_token": "tok-2"}),
        FakeResponse(200, json_data={"tags": []}),
    ), credential=sic.RegistryCredential(identity_token="refresh-me", source="test"))
    client.list_tags()

    method, url, kwargs = client.session.calls[1]
    assert (method, url) == ("POST", "https://auth.test/token")
    assert kwargs["data"]["grant_type"] == "refresh_token"
    assert kwargs["data"]["refresh_token"] == "refresh-me"
    assert "auth" not in kwargs


def test_registry_client_reuses_a_token_across_requests(monkeypatch):
    client = _client(monkeypatch, queued(
        FakeResponse(401, headers={"WWW-Authenticate": BEARER}),
        FakeResponse(200, json_data={"token": "tok"}),
        FakeResponse(200, json_data={"tags": ["a"]}),
        FakeResponse(200, json_data={"tags": ["b"]}),
    ))
    client.list_tags()
    client.list_tags()
    assert client.session.calls[3][2]["headers"]["Authorization"] == "Bearer tok"
    assert len(client.session.calls) == 4  # no second token exchange


def test_registry_client_raises_when_a_401_cannot_be_refreshed(monkeypatch):
    """No WWW-Authenticate means no realm to ask, so the 401 stands."""
    client = _client(monkeypatch, queued(FakeResponse(401)))
    with pytest.raises(requests.HTTPError):
        client.list_tags()


def test_list_tags_follows_the_link_header(monkeypatch):
    client = _client(monkeypatch, queued(
        FakeResponse(200, json_data={"tags": ["a"]},
                     headers={"Link": '</v2/ns/foo/tags/list?n=100&last=a>; rel="next"'}),
        FakeResponse(200, json_data={"tags": ["b"]}),
    ))
    assert client.list_tags() == ["a", "b"]
    assert client.session.calls[1][1].endswith("/v2/ns/foo/tags/list?n=100&last=a")


def test_list_tags_stops_at_max_pages(monkeypatch):
    """A registry that always advertises a next page would otherwise page
    forever on the run's budget."""
    def always_next(method, url, **kwargs):
        return FakeResponse(200, json_data={"tags": ["t"]},
                            headers={"Link": '<next-page>; rel="next"'})
    client = _client(monkeypatch, always_next)
    assert client.list_tags(max_pages=3) == ["t", "t", "t"]


def test_get_manifest_prefers_the_registry_supplied_digest(monkeypatch):
    client = _client(monkeypatch, queued(FakeResponse(
        200, json_data={"mediaType": "application/vnd.oci.image.manifest.v1+json"},
        headers={"Docker-Content-Digest": "sha256:from-header"}, content=b"{}")))
    digest, media_type, _ = client.get_manifest("v1")
    assert digest == "sha256:from-header"
    assert media_type == "application/vnd.oci.image.manifest.v1+json"


def test_get_manifest_computes_the_digest_when_the_header_is_absent(monkeypatch):
    body = b'{"schemaVersion":2}'
    client = _client(monkeypatch, queued(FakeResponse(
        200, json_data={"schemaVersion": 2},
        headers={"Content-Type": "application/vnd.docker.distribution.manifest.v2+json; charset=utf-8"},
        content=body)))
    digest, media_type, _ = client.get_manifest("v1")
    import hashlib
    assert digest == "sha256:" + hashlib.sha256(body).hexdigest()
    assert media_type == "application/vnd.docker.distribution.manifest.v2+json"


def test_head_manifest_returns_the_digest_without_a_body(monkeypatch):
    client = _client(monkeypatch, queued(
        FakeResponse(200, headers={"Docker-Content-Digest": "sha256:d"})))
    assert client.head_manifest("v1") == "sha256:d"
    assert client.session.calls[0][0] == "HEAD"


def test_get_blob_bytes_streams_and_joins_chunks(monkeypatch):
    resp = FakeResponse(200, chunks=[b"ab", b"cd"])
    client = _client(monkeypatch, queued(resp))
    assert client.get_blob_bytes("sha256:b") == b"abcd"
    assert resp.closed is True


def test_get_blob_bytes_abandons_an_oversized_blob_mid_transfer(monkeypatch):
    """The ceiling is enforced as the bytes arrive; buffering first and
    checking after would already have spent the memory."""
    resp = FakeResponse(200, chunks=[b"x" * 100, b"x" * 100])
    client = _client(monkeypatch, queued(resp))
    with pytest.raises(RuntimeError, match="exceeds the 150-byte ceiling"):
        client.get_blob_bytes("sha256:b", max_bytes=150)
    assert resp.closed is True


# --------------------------------------------------------------------------
# manifest-list resolution
# --------------------------------------------------------------------------

class FakeManifestClient:
    """Serves get_manifest()/get_blob_json() from dicts keyed by reference."""

    credential = None

    def __init__(self, manifests, blobs=None):
        self.manifests = manifests
        self.blobs = blobs or {}
        self.fetched = []

    def get_manifest(self, reference):
        self.fetched.append(reference)
        media_type, body = self.manifests[reference]
        return reference, media_type, body

    def get_blob_json(self, digest):
        return self.blobs[digest]


OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def _index(*children):
    return {"manifests": [{"digest": d, "platform": {"os": o, "architecture": a}}
                          for d, o, a in children]}


def test_platform_manifest_returns_a_single_manifest_untouched():
    body = {"config": {"digest": "sha256:cfg"}}
    client = FakeManifestClient({})
    assert sic._platform_manifest(client, OCI_MANIFEST, body, "linux/amd64") == (OCI_MANIFEST, body)
    assert client.fetched == []


def test_platform_manifest_picks_the_requested_platform():
    child = {"config": {"digest": "sha256:arm-cfg"}}
    client = FakeManifestClient({"sha256:arm": (OCI_MANIFEST, child)})
    media_type, body = sic._platform_manifest(
        client, OCI_INDEX,
        _index(("sha256:amd", "linux", "amd64"), ("sha256:arm", "linux", "arm64")),
        "linux/arm64")
    assert (media_type, body) == (OCI_MANIFEST, child)


def test_platform_manifest_falls_back_to_the_first_child():
    child = {"config": {"digest": "sha256:cfg"}}
    client = FakeManifestClient({"sha256:ppc": (OCI_MANIFEST, child)})
    _, body = sic._platform_manifest(client, OCI_INDEX,
                                     _index(("sha256:ppc", "linux", "ppc64le")), "linux/amd64")
    assert body is child


def test_platform_manifest_recurses_through_a_nested_index():
    inner = {"config": {"digest": "sha256:cfg"}}
    client = FakeManifestClient({
        "sha256:inner-index": (OCI_INDEX, _index(("sha256:leaf", "linux", "amd64"))),
        "sha256:leaf": (OCI_MANIFEST, inner),
    })
    _, body = sic._platform_manifest(client, OCI_INDEX,
                                     _index(("sha256:inner-index", "linux", "amd64")),
                                     "linux/amd64")
    assert body is inner


def test_platform_manifest_rejects_an_empty_index():
    with pytest.raises(sic.BundleError, match="no manifests"):
        sic._platform_manifest(FakeManifestClient({}), OCI_INDEX, {"manifests": []}, "linux/amd64")


def test_resolve_config_created_reads_created_and_labels():
    client = FakeManifestClient({}, blobs={"sha256:cfg": {
        "created": "2026-12-01T00:00:00Z",
        "config": {"Labels": {"cpe": CPE}},
    }})
    created, config_digest, labels = sic.resolve_config_created(
        client, OCI_MANIFEST, {"config": {"digest": "sha256:cfg"}}, "linux/amd64")
    assert (created, config_digest) == ("2026-12-01T00:00:00Z", "sha256:cfg")
    assert labels["cpe"] == CPE


def test_resolve_config_created_descends_a_manifest_list():
    client = FakeManifestClient(
        {"sha256:amd": (OCI_MANIFEST, {"config": {"digest": "sha256:cfg"}})},
        blobs={"sha256:cfg": {"created": "2026-11-01T00:00:00Z", "config": {}}})
    created, _, labels = sic.resolve_config_created(
        client, OCI_INDEX, _index(("sha256:amd", "linux", "amd64")), "linux/amd64")
    assert created == "2026-11-01T00:00:00Z"
    assert labels == {}


def test_resolve_config_created_handles_a_manifest_with_no_config():
    assert sic.resolve_config_created(FakeManifestClient({}), OCI_MANIFEST, {}, "linux/amd64") \
        == (None, None, {})


def test_resolve_config_created_handles_an_empty_index():
    assert sic.resolve_config_created(FakeManifestClient({}), OCI_INDEX,
                                      {"manifests": []}, "linux/amd64") == (None, None, {})


# --------------------------------------------------------------------------
# bundle fetch and layer application
# --------------------------------------------------------------------------

def _layer(files, compress=True):
    """A tar layer, gzipped unless told otherwise. `files` maps member name ->
    bytes, each written as a regular file."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    raw = buf.getvalue()
    if not compress:
        return raw
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb") as gz:
        gz.write(raw)
    return out.getvalue()


class FakeBundleClient(FakeManifestClient):
    def __init__(self, manifests, layers):
        super().__init__(manifests)
        self.layers = layers

    def get_blob_bytes(self, digest, max_bytes=None):
        return self.layers[digest]


def _bundle(monkeypatch, layers, *, manifest=None):
    """Install a RegistryClient that serves one single-platform manifest whose
    layers are `layers` ({digest: raw_layer_bytes}, applied in order)."""
    body = manifest or {"layers": [{"digest": d} for d in layers]}
    client = FakeBundleClient({"latest": (OCI_MANIFEST, body)}, layers)
    monkeypatch.setattr(sic, "RegistryClient", lambda *a, **k: client)
    return client


def test_fetch_bundle_manifest_files_reads_only_manifests(monkeypatch):
    _bundle(monkeypatch, {"sha256:l1": _layer({
        "manifests/csv.yaml": b"a",
        "metadata/annotations.yaml": b"b",
        "root/other.yaml": b"c",
    })})
    files = sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)
    assert list(files) == ["manifests/csv.yaml"]


def test_fetch_bundle_manifest_files_strips_a_leading_dot_slash(monkeypatch):
    _bundle(monkeypatch, {"sha256:l1": _layer({"./manifests/csv.yaml": b"a"})})
    files = sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)
    assert list(files) == ["manifests/csv.yaml"]


def test_fetch_bundle_manifest_files_lets_a_later_layer_win(monkeypatch):
    _bundle(monkeypatch, {
        "sha256:l1": _layer({"manifests/csv.yaml": b"old"}),
        "sha256:l2": _layer({"manifests/csv.yaml": b"new"}),
    })
    files = sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)
    assert files["manifests/csv.yaml"] == b"new"


def test_fetch_bundle_manifest_files_applies_whiteouts(monkeypatch):
    _bundle(monkeypatch, {
        "sha256:l1": _layer({"manifests/a.yaml": b"a", "manifests/b.yaml": b"b"}),
        "sha256:l2": _layer({"manifests/.wh.a.yaml": b""}),
    })
    files = sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)
    assert list(files) == ["manifests/b.yaml"]


def test_fetch_bundle_manifest_files_applies_an_opaque_directory_marker(monkeypatch):
    _bundle(monkeypatch, {
        "sha256:l1": _layer({"manifests/a.yaml": b"a", "manifests/b.yaml": b"b"}),
        "sha256:l2": _layer({"manifests/.wh..wh..opq": b"", "manifests/c.yaml": b"c"}),
    })
    files = sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)
    assert list(files) == ["manifests/c.yaml"]


def test_fetch_bundle_manifest_files_accepts_an_uncompressed_layer(monkeypatch):
    _bundle(monkeypatch, {"sha256:l1": _layer({"manifests/csv.yaml": b"a"}, compress=False)})
    assert sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False) \
        == {"manifests/csv.yaml": b"a"}


def test_fetch_bundle_manifest_files_resolves_a_manifest_list(monkeypatch):
    layers = {"sha256:l1": _layer({"manifests/csv.yaml": b"a"})}
    client = FakeBundleClient({
        "latest": (OCI_INDEX, _index(("sha256:amd", "linux", "amd64"))),
        "sha256:amd": (OCI_MANIFEST, {"layers": [{"digest": "sha256:l1"}]}),
    }, layers)
    monkeypatch.setattr(sic, "RegistryClient", lambda *a, **k: client)
    assert list(sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)) \
        == ["manifests/csv.yaml"]


def test_fetch_bundle_manifest_files_uses_the_pin_from_the_pullspec(monkeypatch):
    layers = {"sha256:l1": _layer({"manifests/csv.yaml": b"a"})}
    client = FakeBundleClient({"1.2.3": (OCI_MANIFEST, {"layers": [{"digest": "sha256:l1"}]})}, layers)
    monkeypatch.setattr(sic, "RegistryClient", lambda *a, **k: client)
    sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle:1.2.3", progress=False)
    assert client.fetched == ["1.2.3"]


def test_fetch_bundle_manifest_files_rejects_a_bundle_with_no_layers(monkeypatch):
    _bundle(monkeypatch, {}, manifest={"layers": []})
    with pytest.raises(sic.BundleError, match="no layers"):
        sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)


def test_fetch_bundle_manifest_files_rejects_a_bundle_with_no_manifests_dir(monkeypatch):
    _bundle(monkeypatch, {"sha256:l1": _layer({"metadata/annotations.yaml": b"a"})})
    with pytest.raises(sic.BundleError, match="no manifests/ directory"):
        sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)


def test_fetch_bundle_manifest_files_rejects_a_non_tar_layer(monkeypatch):
    _bundle(monkeypatch, {"sha256:l1": b"this is not a tar archive"})
    with pytest.raises(sic.BundleError, match="not a tar archive"):
        sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)


def test_fetch_bundle_manifest_files_rejects_an_oversized_member(monkeypatch):
    """A bundle image is PR-controlled input, so the member size is an
    attacker-chosen number and is checked before the read."""
    monkeypatch.setattr(sic, "MAX_MANIFEST_FILE_BYTES", 16)
    _bundle(monkeypatch, {"sha256:l1": _layer({"manifests/csv.yaml": b"x" * 32})})
    with pytest.raises(sic.BundleError, match="over the 16-byte ceiling"):
        sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)


def test_fetch_bundle_manifest_files_rejects_an_oversized_total(monkeypatch):
    """Each file is under the per-file ceiling; together they are not. The
    layer is uncompressed here so the gzip ceiling cannot fire first and mask
    the running total."""
    monkeypatch.setattr(sic, "MAX_MANIFEST_FILE_BYTES", 64)
    monkeypatch.setattr(sic, "MAX_UNPACKED_BYTES", 80)
    _bundle(monkeypatch, {"sha256:l1": _layer(
        {"manifests/a.yaml": b"x" * 50, "manifests/b.yaml": b"x" * 50}, compress=False)})
    with pytest.raises(sic.BundleError, match="exceeds the unpack ceiling"):
        sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)


def test_fetch_bundle_manifest_files_wraps_a_transport_failure(monkeypatch):
    class Boom(FakeBundleClient):
        def get_manifest(self, reference):
            raise requests.ConnectionError("reset")
    monkeypatch.setattr(sic, "RegistryClient", lambda *a, **k: Boom({}, {}))
    with pytest.raises(sic.BundleError, match="could not fetch bundle manifest"):
        sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)


def test_fetch_bundle_manifest_files_wraps_a_layer_fetch_failure(monkeypatch):
    class Boom(FakeBundleClient):
        def get_blob_bytes(self, digest, max_bytes=None):
            raise requests.ConnectionError("reset")
    client = Boom({"latest": (OCI_MANIFEST, {"layers": [{"digest": "sha256:l1"}]})}, {})
    monkeypatch.setattr(sic, "RegistryClient", lambda *a, **k: client)
    with pytest.raises(sic.BundleError, match="could not fetch bundle layer"):
        sic.fetch_bundle_manifest_files("registry.test/ns/foo-bundle", progress=False)


# --------------------------------------------------------------------------
# analyze_repo
# --------------------------------------------------------------------------

class FakeRepoClient:
    credential = None

    def __init__(self, tag_digests, configs, *, head_fails=(), manifest_fails=()):
        self.tag_digests = tag_digests
        self.configs = configs
        self.head_fails = set(head_fails)
        self.manifest_fails = set(manifest_fails)
        self.heads = []

    def list_tags(self, max_pages=50):
        return list(self.tag_digests)

    def head_manifest(self, reference):
        self.heads.append(reference)
        if reference in self.head_fails:
            raise requests.ConnectionError("no HEAD here")
        return self.tag_digests[reference]

    def get_manifest(self, reference):
        if reference in self.manifest_fails:
            raise requests.ConnectionError("gone")
        digest = self.tag_digests[reference]
        return digest, OCI_MANIFEST, {"config": {"digest": f"cfg-{digest}"}}

    def get_blob_json(self, digest):
        return self.configs[digest]


def _analyze(monkeypatch, client, **kwargs):
    monkeypatch.setattr(sic, "RegistryClient", lambda *a, **k: client)
    return sic.analyze_repo("registry.test", "ns/foo", progress=False, workers=2, **kwargs)


def test_analyze_repo_groups_tags_by_digest_and_keeps_the_highest_semver(monkeypatch):
    client = FakeRepoClient(
        {"v4.14.0": "sha256:a", "v4.14": "sha256:a", "v4.13.2": "sha256:b"},
        {"cfg-sha256:a": {"created": "2026-12-01T00:00:00Z",
                          "config": {"Labels": {"cpe": CPE}}},
         "cfg-sha256:b": {"created": "2026-06-01T00:00:00Z", "config": {}}},
    )
    candidates = {c.digest: c for c in _analyze(monkeypatch, client)}
    assert sorted(candidates) == ["sha256:a", "sha256:b"]
    assert sorted(candidates["sha256:a"].tags) == ["v4.14", "v4.14.0"]
    assert candidates["sha256:a"].best_semver == (4, 14, 0)
    assert candidates["sha256:a"].best_semver_tag == "v4.14.0"
    assert candidates["sha256:a"].cpe == CPE
    assert candidates["sha256:b"].created.year == 2026


def test_analyze_repo_drops_non_runtime_tags_by_default(monkeypatch):
    digest_tag = "sha256-" + "a" * 64
    client = FakeRepoClient({"v1.0.0": "sha256:a", digest_tag: "sha256:a", "v1.0.0-source": "sha256:s"},
                            {"cfg-sha256:a": {"created": "2026-01-01T00:00:00Z", "config": {}},
                             "cfg-sha256:s": {"created": "2026-01-01T00:00:00Z", "config": {}}})
    tags = [t for c in _analyze(monkeypatch, client) for t in c.tags]
    assert tags == ["v1.0.0"]


def test_analyze_repo_can_be_told_to_keep_non_runtime_tags(monkeypatch):
    digest_tag = "sha256-" + "a" * 64
    client = FakeRepoClient({"v1.0.0": "sha256:a", digest_tag: "sha256:a"},
                            {"cfg-sha256:a": {"created": "2026-01-01T00:00:00Z", "config": {}}})
    tags = {t for c in _analyze(monkeypatch, client, include_non_runtime_tags=True) for t in c.tags}
    assert tags == {"v1.0.0", digest_tag}


def test_analyze_repo_honours_the_tag_limit(monkeypatch):
    client = FakeRepoClient({f"v1.0.{i}": f"sha256:{i}" for i in range(5)},
                            {f"cfg-sha256:{i}": {"created": "2026-01-01T00:00:00Z", "config": {}}
                             for i in range(5)})
    assert len(_analyze(monkeypatch, client, tag_limit=2)) == 2


def test_analyze_repo_falls_back_to_get_when_head_is_unsupported(monkeypatch):
    client = FakeRepoClient({"v1.0.0": "sha256:a"},
                            {"cfg-sha256:a": {"created": "2026-01-01T00:00:00Z", "config": {}}},
                            head_fails=["v1.0.0"])
    assert [c.digest for c in _analyze(monkeypatch, client)] == ["sha256:a"]


def test_analyze_repo_skips_a_tag_it_cannot_resolve(monkeypatch, capsys):
    """One dead tag must not cost the whole repository."""
    client = FakeRepoClient({"v1.0.0": "sha256:a", "broken": "sha256:x"},
                            {"cfg-sha256:a": {"created": "2026-01-01T00:00:00Z", "config": {}}},
                            head_fails=["broken"], manifest_fails=["broken"])
    assert [c.digest for c in _analyze(monkeypatch, client)] == ["sha256:a"]
    assert "failed to resolve tag 'broken'" in capsys.readouterr().err


def test_analyze_repo_records_a_timestamp_failure_on_the_candidate(monkeypatch):
    """The digest is still a candidate; only its timestamp is unknown, and the
    error says so rather than the candidate silently looking undated."""
    class HalfBroken(FakeRepoClient):
        def get_manifest(self, reference):
            if self.heads:  # the second pass, after tag resolution
                raise requests.ConnectionError("blob gone")
            return super().get_manifest(reference)

    client = HalfBroken({"v1.0.0": "sha256:a"}, {})
    cand = _analyze(monkeypatch, client)[0]
    assert cand.created is None
    assert "blob gone" in cand.error


def test_analyze_repo_flags_a_sentinel_timestamp(monkeypatch):
    client = FakeRepoClient({"v1.0.0": "sha256:a"},
                            {"cfg-sha256:a": {"created": "1970-01-01T00:00:00Z", "config": {}}})
    cand = _analyze(monkeypatch, client)[0]
    assert (cand.created, cand.created_is_sentinel) == (None, True)
