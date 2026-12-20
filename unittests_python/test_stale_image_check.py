"""Unit tests for python/stale_image_check.py.

Only the pure, offline parts of the script are covered here: tag
classification, release-stream grouping, timestamp and semver parsing,
pullspec parsing, credential-file interpretation, CSV pullspec extraction and
layer decompression. Everything that reaches the registry or Pyxis goes
through RegistryClient/PyxisClient and is left to the integration tests.
"""

import base64
import gzip
import io
import json
import tarfile
from datetime import datetime, timezone

import pytest

import stale_image_check as sic


# --------------------------------------------------------------------------
# tag classification
# --------------------------------------------------------------------------

DIGEST_HEX = "a" * 64


@pytest.mark.parametrize("tag", [
    f"sha256-{DIGEST_HEX}.sig",
    f"sha256-{DIGEST_HEX}.att",
    f"sha256-{DIGEST_HEX}.sbom",
    f"sha256-{DIGEST_HEX}.src",
    f"sha256-{DIGEST_HEX}",
    DIGEST_HEX,
    "source",
    "v4.14.0-source",
])
def test_is_non_runtime_tag_rejects_artifact_tags(tag):
    assert sic.is_non_runtime_tag(tag) is True


@pytest.mark.parametrize("tag", ["v4.14.0", "latest", "9.8-1787723507", "1.2.3"])
def test_is_non_runtime_tag_keeps_real_tags(tag):
    assert sic.is_non_runtime_tag(tag) is False


def test_bare_hex_tag_is_not_read_as_semver():
    """A bare digest tag can start with digits; without the filter the semver
    cross-check would read it as a version and let it win."""
    tag = "4f2a1c" + "0" * 58
    assert sic.parse_semver(tag) is not None  # the parser alone is fooled
    assert sic.is_non_runtime_tag(tag) is True  # the filter is what stops it


# --------------------------------------------------------------------------
# release streams
# --------------------------------------------------------------------------

@pytest.mark.parametrize("tag,expected", [
    ("v4.13.2", "4.13"),
    ("4.16.5", "4.16"),
    ("9.8-1787723507", "9.8"),
    ("v1.0", "1.0"),
    ("latest", None),
    ("", None),
])
def test_stream_key(tag, expected):
    assert sic.stream_key(tag) == expected


def test_group_by_stream_splits_streams_and_collects_unclassified():
    a = sic.ImageCandidate(digest="sha256:a", tags=["v4.13.2"])
    b = sic.ImageCandidate(digest="sha256:b", tags=["v4.16.5", "v4.16"])
    c = sic.ImageCandidate(digest="sha256:c", tags=["latest"])

    groups, unclassified = sic.group_by_stream([a, b, c])

    assert sorted(groups) == ["4.13", "4.16"]
    assert groups["4.13"] == [a]
    assert groups["4.16"] == [b]
    assert unclassified == [c]


def test_candidate_in_two_streams_is_listed_under_both():
    cand = sic.ImageCandidate(digest="sha256:a", tags=["v4.13.2", "v4.14.0"])
    groups, unclassified = sic.group_by_stream([cand])
    assert groups["4.13"] == [cand]
    assert groups["4.14"] == [cand]
    assert unclassified == []


# --------------------------------------------------------------------------
# timestamps and semver
# --------------------------------------------------------------------------

def test_parse_created_reads_rfc3339():
    dt, sentinel = sic.parse_created("2026-12-04T10:20:30Z")
    assert dt == datetime(2026, 12, 4, 10, 20, 30, tzinfo=timezone.utc)
    assert sentinel is False


@pytest.mark.parametrize("value", ["1970-01-01T00:00:00Z", "0001-01-01T00:00:00Z"])
def test_parse_created_flags_reproducible_build_sentinels(value):
    """Sentinels are 'unknown', never a real date -- otherwise every
    reproducible build looks like the oldest image in the repo."""
    dt, sentinel = sic.parse_created(value)
    assert dt is None
    assert sentinel is True


def test_parse_created_flags_year_zero_in_other_spellings():
    dt, sentinel = sic.parse_created("0001-01-01T00:00:00+00:00")
    assert dt is None
    assert sentinel is True


def test_parse_created_assumes_utc_when_offset_absent():
    dt, _ = sic.parse_created("2026-12-04T10:20:30")
    assert dt.tzinfo == timezone.utc


@pytest.mark.parametrize("value", [None, "", "not-a-date"])
def test_parse_created_rejects_garbage_without_calling_it_a_sentinel(value):
    assert sic.parse_created(value) == (None, False)


@pytest.mark.parametrize("tag,expected", [
    ("v4.14.0", (4, 14, 0)),
    ("4.14", (4, 14, 0)),
    ("7", (7, 0, 0)),
    ("v1.2.3-rc1", (1, 2, 3)),
    ("latest", None),
])
def test_parse_semver(tag, expected):
    assert sic.parse_semver(tag) == expected


# --------------------------------------------------------------------------
# pullspec parsing
# --------------------------------------------------------------------------

@pytest.mark.parametrize("ref,registry,repo,pin", [
    ("registry.redhat.io/ns/foo@sha256:" + DIGEST_HEX,
     "registry.redhat.io", "ns/foo", "sha256:" + DIGEST_HEX),
    ("registry.redhat.io/ns/foo:1.2.3", "registry.redhat.io", "ns/foo", "1.2.3"),
    ("registry.redhat.io/ns/foo", "registry.redhat.io", "ns/foo", None),
    ("localhost:5000/ns/foo", "localhost:5000", "ns/foo", None),
    ("localhost:5000/ns/foo:1.2.3", "localhost:5000", "ns/foo", "1.2.3"),
    ("redis", "registry-1.docker.io", "library/redis", None),
])
def test_split_image_ref(ref, registry, repo, pin):
    assert sic.split_image_ref(ref) == (registry, repo, pin)


def test_parse_repo_ref_discards_a_tag_and_warns(capsys):
    assert sic.parse_repo_ref("registry.redhat.io/ns/foo:1.2.3") == ("registry.redhat.io", "ns/foo")
    assert "ignoring tag '1.2.3'" in capsys.readouterr().err


def test_parse_repo_ref_does_not_mistake_a_port_for_a_tag():
    assert sic.parse_repo_ref("localhost:5000/ns/foo") == ("localhost:5000", "ns/foo")


# --------------------------------------------------------------------------
# credentials
# --------------------------------------------------------------------------

def test_auth_key_candidates_are_most_specific_first():
    keys = sic.auth_key_candidates("quay.io", "cvpops/sanity-tests")
    assert keys[:3] == ["quay.io/cvpops/sanity-tests", "quay.io/cvpops", "quay.io"]
    assert "https://quay.io" in keys
    assert len(keys) == len(set(keys))


def test_auth_key_candidates_include_dockerhub_legacy_key():
    keys = sic.auth_key_candidates("docker.io", None)
    assert sic.DOCKERHUB_LEGACY_KEY in keys


def test_credential_from_entry_decodes_base64_auth():
    entry = {"auth": base64.b64encode(b"user:pass").decode()}
    cred = sic._credential_from_entry(entry, "docker")
    assert cred.basic == ("user", "pass")
    assert cred.identity_token is None
    assert cred.source == "docker"


def test_credential_from_entry_treats_token_username_as_a_marker():
    """`<token>` is not a username; the password field holds an identity token."""
    entry = {"username": "<token>", "password": "abc123"}
    cred = sic._credential_from_entry(entry, "containers")
    assert cred.basic is None
    assert cred.identity_token == "abc123"


def test_credential_from_entry_returns_none_when_empty():
    assert sic._credential_from_entry({}, "docker") is None
    assert sic._credential_from_entry("not-a-dict", "docker") is None


# --------------------------------------------------------------------------
# Pyxis record interpretation
# --------------------------------------------------------------------------

def test_pick_catalog_repo_entry_selects_by_registry():
    entries = [
        {"registry": "registry.redhat.io", "repository": "ns/foo"},
        {"registry": sic.CATALOG_REGISTRY, "repository": "ns/foo"},
    ]
    assert sic._pick_catalog_repo_entry(entries)["registry"] == sic.CATALOG_REGISTRY


def test_pick_catalog_repo_entry_falls_back_to_first():
    entries = [{"registry": "example.com", "repository": "ns/foo"}]
    assert sic._pick_catalog_repo_entry(entries) == entries[0]
    assert sic._pick_catalog_repo_entry([]) == {}


def test_current_freshness_grade_reads_the_schedule_not_the_first_entry():
    """freshness_grades is forward-dated: the grade in force today is the one
    whose window contains now, and its end_date is when it degrades."""
    grades = [
        {"grade": "A", "start_date": "2026-01-01T00:00:00Z", "end_date": "2026-11-01T00:00:00Z"},
        {"grade": "B", "start_date": "2026-11-01T00:00:00Z", "end_date": "2026-12-30T00:00:00Z"},
        {"grade": "C", "start_date": "2026-12-30T00:00:00Z", "end_date": None},
    ]
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    grade, expires = sic.current_freshness_grade(grades, now=now)
    assert grade == "B"
    assert expires == "2026-12-30T00:00:00+00:00"


def test_current_freshness_grade_final_entry_has_no_expiry():
    grades = [{"grade": "C", "start_date": "2026-12-30T00:00:00Z", "end_date": None}]
    grade, expires = sic.current_freshness_grade(grades, now=datetime(2027, 6, 1, tzinfo=timezone.utc))
    assert (grade, expires) == ("C", None)


def test_current_freshness_grade_empty_schedule():
    assert sic.current_freshness_grade([]) == (None, None)
    assert sic.current_freshness_grade(None) == (None, None)


def test_current_freshness_grade_before_any_window():
    grades = [{"grade": "A", "start_date": "2026-11-01T00:00:00Z", "end_date": None}]
    assert sic.current_freshness_grade(grades, now=datetime(2026, 1, 1, tzinfo=timezone.utc)) == (None, None)


# --------------------------------------------------------------------------
# CSV pullspec extraction
# --------------------------------------------------------------------------

def test_chain_get_returns_default_on_any_miss():
    doc = {"spec": {"install": None}}
    assert sic.chain_get(doc, ("spec", "install", "spec"), []) == []
    assert sic.chain_get(doc, ("spec", "missing"), "d") == "d"
    assert sic.chain_get(doc, ("spec",)) == {"install": None}


def test_find_all_annotations_visits_nested_metadata_once():
    doc = {
        "metadata": {"annotations": {"containerImage": "top"}},
        "spec": {"template": {"metadata": {"annotations": {"containerImage": "nested"}}}},
    }
    found = [a["containerImage"] for a in sic.find_all_annotations(doc)]
    assert found == ["top", "nested"]


def test_find_all_annotations_does_not_recurse_into_metadata_twice():
    doc = {"metadata": {"annotations": {"containerImage": "x"},
                        "inner": {"metadata": {"annotations": {"containerImage": "y"}}}}}
    found = [a["containerImage"] for a in sic.find_all_annotations(doc)]
    assert found == ["x"]


def _csv(**overrides):
    doc = {
        "kind": sic.CSV_KIND,
        "metadata": {"name": "foo.v1.2.3", "annotations": {"containerImage": "quay.io/org/foo@sha256:1"}},
        "spec": {
            "relatedImages": [{"name": "operand", "image": "quay.io/org/operand@sha256:2"}],
            "install": {"spec": {"deployments": [{"spec": {"template": {"spec": {
                "containers": [{
                    "name": "manager",
                    "image": "quay.io/org/foo@sha256:1",
                    "env": [{"name": "RELATED_IMAGE_OPERAND", "value": "quay.io/org/operand@sha256:2"}],
                }],
                "initContainers": [{"name": "init", "image": "quay.io/org/init@sha256:3"}],
            }}}}]}},
        },
    }
    doc.update(overrides)
    return doc


def test_csv_pullspecs_covers_all_five_locations_in_order():
    pairs = sic.csv_pullspecs(_csv())
    assert pairs == [
        ("quay.io/org/operand@sha256:2", "relatedImage operand"),
        ("quay.io/org/foo@sha256:1", "containerImage annotation"),
        ("quay.io/org/foo@sha256:1", "container manager"),
        ("quay.io/org/init@sha256:3", "initContainer init"),
        ("quay.io/org/operand@sha256:2", "RELATED_IMAGE_OPERAND var"),
    ]


def test_csv_pullspecs_skips_valuefrom_env_with_a_warning(capsys):
    doc = _csv()
    containers = doc["spec"]["install"]["spec"]["deployments"][0]["spec"]["template"]["spec"]["containers"]
    containers[0]["env"] = [{"name": "RELATED_IMAGE_SECRET",
                             "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}]
    pairs = sic.csv_pullspecs(doc)
    assert not any(src.startswith("RELATED_IMAGE_SECRET") for _, src in pairs)
    assert "RELATED_IMAGE_SECRET uses valueFrom" in capsys.readouterr().err


def test_csv_pullspecs_ignores_free_text_annotations():
    """operator-manifest's annotation-regex heuristic is deliberately not
    implemented: alm-examples holds sample CRs, not images the bundle ships."""
    doc = _csv()
    doc["metadata"]["annotations"]["alm-examples"] = json.dumps(
        [{"spec": {"image": "quay.io/thanos/thanos:v0.28.1"}}])
    images = [image for image, _ in sic.csv_pullspecs(doc)]
    assert "quay.io/thanos/thanos:v0.28.1" not in images


def test_bundle_images_dedupes_by_pullspec_and_keeps_every_source():
    files = {"manifests/foo.clusterserviceversion.yaml": json.dumps(_csv()).encode()}
    entries, csv_path, csv_name = sic.bundle_images_from_manifest_files(files)

    assert csv_path == "manifests/foo.clusterserviceversion.yaml"
    assert csv_name == "foo.v1.2.3"
    assert [e["image"] for e in entries] == [
        "quay.io/org/operand@sha256:2",
        "quay.io/org/foo@sha256:1",
        "quay.io/org/init@sha256:3",
    ]
    operand = entries[0]
    assert operand["sources"] == ["relatedImage operand", "RELATED_IMAGE_OPERAND var"]


def test_bundle_images_raises_when_no_csv_present():
    files = {"manifests/foo.crd.yaml": b"kind: CustomResourceDefinition\n"}
    with pytest.raises(sic.BundleError, match=sic.CSV_KIND):
        sic.bundle_images_from_manifest_files(files)


def test_bundle_images_skips_unparseable_manifests(capsys):
    """Neither file carries the conventional CSV name, so both are parsed in
    path order and the broken one must not abort the search."""
    files = {
        "manifests/broken.yaml": b"{ this: is: not: yaml",
        "manifests/csv.yaml": json.dumps(_csv()).encode(),
    }
    entries, csv_path, _ = sic.bundle_images_from_manifest_files(files)
    assert csv_path == "manifests/csv.yaml"
    assert len(entries) == 3
    assert "skipping unparseable bundle manifest" in capsys.readouterr().err


def test_bundle_images_never_parses_crds_when_the_csv_is_conventionally_named():
    """The CSV-first ordering is why a bundle's multi-megabyte CRDs, some of
    which use YAML features safe_load rejects, are usually never read."""
    files = {
        "manifests/aaa.crd.yaml": b"{ this: is: not: yaml",
        "manifests/foo.clusterserviceversion.yaml": json.dumps(_csv()).encode(),
    }
    entries, csv_path, _ = sic.bundle_images_from_manifest_files(files)
    assert csv_path == "manifests/foo.clusterserviceversion.yaml"
    assert len(entries) == 3


# --------------------------------------------------------------------------
# layer decompression
# --------------------------------------------------------------------------

def _gzip(payload: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(payload)
    return buf.getvalue()


def test_decompress_layer_gunzips():
    assert sic._decompress_layer(_gzip(b"hello")) == b"hello"


def test_decompress_layer_passes_through_uncompressed_tar():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w"):
        pass
    raw = buf.getvalue()
    assert sic._decompress_layer(raw) == raw


def test_decompress_layer_refuses_a_gzip_bomb(monkeypatch):
    """The ceiling is on the *expanded* size: a small blob can expand without
    bound, so the compressed size is not a guard."""
    monkeypatch.setattr(sic, "MAX_UNPACKED_BYTES", 1024)
    with pytest.raises(sic.BundleError, match="refusing to unpack"):
        sic._decompress_layer(_gzip(b"\0" * 2048))


def test_decompress_layer_rejects_zstd():
    with pytest.raises(sic.BundleError, match="zstd"):
        sic._decompress_layer(sic.ZSTD_MAGIC + b"rest")


# --------------------------------------------------------------------------
# picking the latest candidate
# --------------------------------------------------------------------------

def _cand(digest, created=None, semver=None, tags=None):
    return sic.ImageCandidate(
        digest=digest,
        tags=tags or [],
        created=created,
        best_semver=semver,
        best_semver_tag=".".join(str(p) for p in semver) if semver else None,
    )


def test_pick_latest_prefers_the_created_timestamp():
    old = _cand("sha256:old", created=datetime(2026, 1, 1, tzinfo=timezone.utc), semver=(9, 0, 0))
    new = _cand("sha256:new", created=datetime(2026, 12, 1, tzinfo=timezone.utc), semver=(1, 0, 0))
    winner, method, disagreement, by_created, by_semver = sic.pick_latest([old, new])
    assert winner is new
    assert method == "created-timestamp"
    assert disagreement is True
    assert (by_created, by_semver) == (new, old)


def test_pick_latest_falls_back_to_semver_when_no_timestamps():
    a = _cand("sha256:a", semver=(1, 0, 0))
    b = _cand("sha256:b", semver=(2, 0, 0))
    winner, method, disagreement, _, _ = sic.pick_latest([a, b])
    assert (winner, method, disagreement) == (b, "semver-tag", False)


def test_pick_latest_with_nothing_to_go_on():
    assert sic.pick_latest([_cand("sha256:a")]) == (None, None, False, None, None)


def test_pick_latest_reports_no_disagreement_when_both_agree():
    both = _cand("sha256:a", created=datetime(2026, 12, 1, tzinfo=timezone.utc), semver=(2, 0, 0))
    older = _cand("sha256:b", created=datetime(2026, 1, 1, tzinfo=timezone.utc), semver=(1, 0, 0))
    _, _, disagreement, _, _ = sic.pick_latest([both, older])
    assert disagreement is False


def test_cand_to_dict_is_json_serializable():
    cand = _cand("sha256:a", created=datetime(2026, 12, 1, tzinfo=timezone.utc),
                 semver=(4, 14, 0), tags=["v4.14.0", "latest"])
    out = sic.cand_to_dict(cand)
    assert out["digest"] == "sha256:a"
    assert out["tags"] == ["latest", "v4.14.0"]
    assert out["streams"] == ["4.14"]
    assert out["created"] == "2026-12-01T00:00:00+00:00"
    json.dumps(out)


def test_cand_sort_key_puts_unknown_timestamps_first():
    known = _cand("sha256:a", created=datetime(2026, 12, 1, tzinfo=timezone.utc))
    unknown = _cand("sha256:b")
    assert sorted([known, unknown], key=sic.cand_sort_key) == [unknown, known]


# --------------------------------------------------------------------------
# request budget
# --------------------------------------------------------------------------

def test_request_budget_raises_once_exhausted():
    budget = sic.RequestBudget(limit=2)
    budget.spend()
    budget.spend()
    with pytest.raises(sic.BudgetExhausted):
        budget.spend()


def test_request_budget_without_a_limit_never_raises():
    budget = sic.RequestBudget(limit=None)
    for _ in range(100):
        budget.spend()
