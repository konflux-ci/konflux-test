"""Unit tests for evaluate_image(), the renderers and the CLI entry points of
python/stale_image_check.py.

evaluate_image() is where the verdict is decided, so these tests pin the
tri-state staleness rules, the release-state discrimination and the
release-stream scoping. The registry and Pyxis layers underneath are replaced
with stubs; they have their own tests in test_stale_image_check_http.py.
"""

import argparse
import json
from datetime import datetime, timezone

import pytest
import requests

import stale_image_check as sic


CPE = "cpe:/a:redhat:openshift:4.14::el8"
REF = "registry.redhat.io/ns/foo:v4.14.0"


# --------------------------------------------------------------------------
# stubs
# --------------------------------------------------------------------------

def stub_pin(monkeypatch, *, digest="sha256:pinned", labels=None, raises=None):
    """Replace RegistryClient + config lookup, i.e. the resolution of the
    pinned reference to a digest and its `cpe` label."""
    class StubClient:
        def __init__(self, *args, **kwargs):
            pass

        def get_manifest(self, reference):
            if raises is not None:
                raise raises
            return digest, "application/vnd.oci.image.manifest.v1+json", {}

    monkeypatch.setattr(sic, "RegistryClient", StubClient)
    monkeypatch.setattr(sic, "resolve_config_created",
                        lambda *a, **k: (None, None, dict(labels or {})))


def stub_catalog(monkeypatch, *, by_digest=(None, "absent"), by_cpe=None):
    monkeypatch.setattr(sic, "catalog_image_by_digest", lambda pyx, digest: by_digest)
    monkeypatch.setattr(sic, "catalog_latest_by_cpe",
                        lambda pyx, repo, cpe, architecture="amd64": dict(by_cpe or {"status": "no_cpe_match"}))


def stub_tags(monkeypatch, candidates):
    monkeypatch.setattr(sic, "analyze_repo", lambda *a, **k: list(candidates))


def cand(digest, tags, created=None, semver=None):
    c = sic.ImageCandidate(digest=digest, tags=list(tags), created=created)
    for tag in tags:
        sv = sic.parse_semver(tag)
        if sv and (c.best_semver is None or sv > c.best_semver):
            c.best_semver, c.best_semver_tag = sv, tag
    if semver is not None:
        c.best_semver = semver
    return c


def evaluate(ref=REF, **kwargs):
    kwargs.setdefault("tag_scan", "never")
    return sic.evaluate_image(ref, pyx=object(), budget=sic.RequestBudget(None),
                              progress=False, **kwargs)


# --------------------------------------------------------------------------
# verdicts
# --------------------------------------------------------------------------

def test_released_and_matching_the_catalog_is_current(monkeypatch):
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"),
                 by_cpe={"status": "match", "digest": "sha256:pinned"})
    r = evaluate()
    assert r["staleness"] == "current"
    assert r["pinned_release_state"] == "released"
    assert r["catalog_latest"]["digest"] == "sha256:pinned"


def test_a_newer_image_in_the_same_cpe_stream_is_behind(monkeypatch):
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"),
                 by_cpe={"status": "match", "digest": "sha256:newer"})
    assert evaluate()["staleness"] == "behind"


def test_a_cpe_labelled_image_absent_from_pyxis_is_unreleased_not_stale(monkeypatch):
    """The build pipeline's normal case after a nudge: a Red Hat image that has
    not shipped yet. It must never be reported as stale or as current."""
    stub_pin(monkeypatch, labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=(None, "absent"),
                 by_cpe={"status": "match", "digest": "sha256:newer"})
    r = evaluate()
    assert r["pinned_release_state"] == "unreleased"
    assert r["staleness"] == "unknown-unreleased"


def test_an_image_with_no_cpe_absent_from_pyxis_is_not_a_redhat_image(monkeypatch):
    """Permanent absence, not a wait: the CPE label is the discriminator, and
    nothing but a Red Hat build pipeline assigns one."""
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch, by_digest=(None, "absent"))
    r = evaluate()
    assert r["pinned_release_state"] == "not-redhat"
    assert r["staleness"] == "unknown-not-in-catalog"
    assert r["catalog_status"] == "not_attempted"  # no cpe, so no CPE query


def test_a_failed_pyxis_digest_lookup_is_not_treated_as_released(monkeypatch):
    stub_pin(monkeypatch, labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=(None, "error"), by_cpe={"status": "error"})
    r = evaluate()
    assert r["pinned_release_state"] == "unknown"
    assert r["staleness"] == "unknown-error"


@pytest.mark.parametrize("status,expected", [
    ("repo_not_indexed", "unknown-repo-not-indexed"),
    ("no_cpe_match", "unknown-no-cpe-match"),
    ("error", "unknown-error"),
])
def test_every_failed_cpe_lookup_reports_its_own_unknown(monkeypatch, status, expected):
    stub_pin(monkeypatch, labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"),
                 by_cpe={"status": status})
    assert evaluate()["staleness"] == expected


def test_a_released_image_with_no_cpe_label_is_unknown_no_cpe(monkeypatch):
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"))
    assert evaluate()["staleness"] == "unknown-no-cpe"


def test_without_a_pin_there_is_nothing_to_assess(monkeypatch):
    stub_pin(monkeypatch)
    stub_catalog(monkeypatch)
    r = evaluate("registry.redhat.io/ns/foo")
    assert r["staleness"] == "not-evaluated"
    assert r["pinned_release_state"] == "not-checked"
    assert r["pinned_digest"] is None


def test_the_pin_can_come_from_the_pullspec_or_the_argument(monkeypatch):
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch)
    assert evaluate("registry.redhat.io/ns/foo@sha256:abc")["pin_to"] == "sha256:abc"
    assert evaluate("registry.redhat.io/ns/foo", pin_ref="v4.14.0")["pin_to"] == "v4.14.0"


def test_an_unresolvable_pin_is_recorded_and_does_not_raise(monkeypatch):
    """One unreachable relatedImages entry must not abandon the other
    nineteen, so the failure becomes an error string on the result."""
    stub_pin(monkeypatch, raises=requests.ConnectionError("reset"))
    stub_catalog(monkeypatch)
    r = evaluate()
    assert r["pinned_digest"] is None
    assert r["pinned_release_state"] == "not-checked"
    assert "could not resolve pinned reference" in r["errors"][0]


def test_the_pinned_health_grade_is_reported_not_gated_on(monkeypatch):
    record = {"freshness_grades": [
        {"grade": "B", "start_date": "2026-01-01T00:00:00Z", "end_date": "2027-01-01T00:00:00Z"}]}
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=(record, "found"),
                 by_cpe={"status": "match", "digest": "sha256:pinned"})
    r = evaluate()
    assert r["pinned_grade"] == "B"
    assert r["pinned_grade_expires"] == "2027-01-01T00:00:00+00:00"
    assert r["staleness"] == "current"  # the grade did not move the verdict


# --------------------------------------------------------------------------
# tag scan: when it runs
# --------------------------------------------------------------------------

def test_tag_scan_auto_is_skipped_when_the_cpe_lookup_answered(monkeypatch):
    """Phase 2 is the expensive half; paying for it per relatedImages entry
    multiplies quickly, so an authoritative CPE answer stands alone."""
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"),
                 by_cpe={"status": "match", "digest": "sha256:pinned"})
    monkeypatch.setattr(sic, "analyze_repo", lambda *a, **k: pytest.fail("tag scan ran"))
    assert evaluate(tag_scan="auto")["tag_scan"] == "skipped-catalog-match"


def test_tag_scan_auto_runs_when_the_cpe_lookup_could_not_answer(monkeypatch):
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"),
                 by_cpe={"status": "no_cpe_match"})
    stub_tags(monkeypatch, [cand("sha256:pinned", ["v4.14.0"],
                                 created=datetime(2026, 1, 1, tzinfo=timezone.utc))])
    assert evaluate(tag_scan="auto")["tag_scan"] == "done"


def test_tag_scan_always_cross_checks_even_a_catalog_match(monkeypatch):
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"),
                 by_cpe={"status": "match", "digest": "sha256:pinned"})
    stub_tags(monkeypatch, [cand("sha256:pinned", ["v4.14.0"],
                                 created=datetime(2026, 1, 1, tzinfo=timezone.utc))])
    r = evaluate(tag_scan="always")
    assert r["tag_scan"] == "done"
    assert r["latest_in_scope"]["digest"] == "sha256:pinned"


def test_tag_scan_never_returns_before_listing_tags(monkeypatch):
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch)
    monkeypatch.setattr(sic, "analyze_repo", lambda *a, **k: pytest.fail("tag scan ran"))
    assert evaluate(tag_scan="never")["tag_scan"] == "disabled"


def test_a_failed_tag_scan_is_recorded_not_raised(monkeypatch):
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch)

    def boom(*a, **k):
        raise requests.ConnectionError("registry down")
    monkeypatch.setattr(sic, "analyze_repo", boom)
    r = evaluate(tag_scan="always")
    assert r["tag_scan"] == "failed"
    assert "tag scan of registry.redhat.io/ns/foo failed" in r["errors"][0]


def test_an_empty_repository_is_a_failed_scan_not_an_empty_answer(monkeypatch):
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch)
    stub_tags(monkeypatch, [])
    r = evaluate(tag_scan="always")
    assert r["tag_scan"] == "failed"
    assert "no tags found" in r["errors"][0]


def test_budget_exhaustion_during_the_tag_scan_ends_the_run(monkeypatch):
    """Unlike every other failure this one propagates: the budget is run-wide,
    and a truncated scan must not read as 'nothing newer exists'."""
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch)

    def boom(*a, **k):
        raise sic.BudgetExhausted("spent")
    monkeypatch.setattr(sic, "analyze_repo", boom)
    with pytest.raises(sic.BudgetExhausted):
        evaluate(tag_scan="always")


# --------------------------------------------------------------------------
# tag scan: release-stream scoping
# --------------------------------------------------------------------------

JAN = datetime(2026, 1, 1, tzinfo=timezone.utc)
JUN = datetime(2026, 6, 1, tzinfo=timezone.utc)
DEC = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _two_streams():
    return [
        cand("sha256:old-413", ["v4.13.1"], created=JAN),
        cand("sha256:new-413", ["v4.13.2"], created=JUN),
        cand("sha256:new-416", ["v4.16.5"], created=DEC),
    ]


def test_the_pin_restricts_ranking_to_its_own_stream(monkeypatch):
    """v4.16.5 is a different OCP release line, not '3 patches ahead' of
    v4.13.1, so it must not be offered as the update."""
    stub_pin(monkeypatch, digest="sha256:old-413", labels={})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"))
    stub_tags(monkeypatch, _two_streams())
    r = evaluate("registry.redhat.io/ns/foo:v4.13.1", tag_scan="always")
    assert r["pinned_stream"] == "4.13"
    assert r["pinned_stream_source"] == "pin-reference"
    assert r["latest_in_scope"]["digest"] == "sha256:new-413"
    assert r["global_latest"]["digest"] == "sha256:new-416"
    assert "NOT a same-stream" in r["cross_stream_note"]
    assert sorted(r["stream_breakdown"]) == ["4.13", "4.16"]


def test_a_digest_pin_recovers_its_stream_from_the_tags_on_that_digest(monkeypatch):
    """A relatedImages entry pins by digest, and a digest encodes no version;
    the registry's own tags for it do."""
    stub_pin(monkeypatch, digest="sha256:old-413", labels={})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"))
    stub_tags(monkeypatch, _two_streams())
    r = evaluate("registry.redhat.io/ns/foo@sha256:old-413", tag_scan="always")
    assert r["pinned_stream"] == "4.13"
    assert r["pinned_stream_source"] == "derived-from-tags-on-pinned-digest"
    assert r["latest_in_scope"]["digest"] == "sha256:new-413"


def test_an_unrecoverable_stream_falls_back_to_global_ranking_and_says_so(monkeypatch):
    stub_pin(monkeypatch, digest="sha256:unknown", labels={})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"))
    stub_tags(monkeypatch, _two_streams())
    r = evaluate("registry.redhat.io/ns/foo@sha256:unknown", tag_scan="always")
    assert r["pinned_stream"] is None
    assert "ranking globally" in r["scope_note"]
    assert r["latest_in_scope"]["digest"] == "sha256:new-416"


def test_a_pin_in_a_stream_with_no_candidates_falls_back_to_global(monkeypatch):
    stub_pin(monkeypatch, digest="sha256:none", labels={})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"))
    stub_tags(monkeypatch, _two_streams())
    r = evaluate("registry.redhat.io/ns/foo:v4.99.0", tag_scan="always")
    assert r["scope_note"] == "no candidates found in stream '4.99'; ranking globally"
    assert r["latest_in_scope"]["digest"] == "sha256:new-416"


def test_candidates_are_reported_newest_first_with_unclassified_counted(monkeypatch):
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch)
    stub_tags(monkeypatch, _two_streams() + [cand("sha256:floating", ["latest"])])
    r = evaluate("registry.redhat.io/ns/foo", tag_scan="always")
    assert [c["digest"] for c in r["candidates"]] == [
        "sha256:new-416", "sha256:new-413", "sha256:old-413", "sha256:floating"]
    assert r["unclassified_count"] == 1
    assert r["streams"] == ["4.13", "4.16"]


def test_a_created_versus_semver_disagreement_is_surfaced(monkeypatch):
    """Both answers are reported rather than silently resolved."""
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch)
    stub_tags(monkeypatch, [
        cand("sha256:a", ["v4.14.9"], created=JAN),   # highest semver, oldest build
        cand("sha256:b", ["v4.14.1"], created=DEC),   # newest build, lower semver
    ])
    r = evaluate("registry.redhat.io/ns/foo", tag_scan="always")
    assert r["created_vs_semver_disagreement"] is True
    assert r["latest_by_created"]["digest"] == "sha256:b"
    assert r["latest_by_semver"]["digest"] == "sha256:a"
    assert r["method"] == "created-timestamp"


# --------------------------------------------------------------------------
# renderers
#
# These assert on the fields the renderers read rather than on prose: the
# point is that a result dict produced by evaluate_image() is renderable, so a
# field renamed on one side and not the other fails here instead of in a job.
# --------------------------------------------------------------------------

def test_render_image_report_covers_a_behind_verdict(monkeypatch, capsys):
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch,
                 by_digest=({"freshness_grades": [
                     {"grade": "B", "start_date": "2026-01-01T00:00:00Z", "end_date": None}]}, "found"),
                 by_cpe={"status": "match", "digest": "sha256:newer", "tags": ["v4.14.1"],
                         "creation_date": "2026-12-01T00:00:00+00:00",
                         "advisory": "RHBA-2026:1", "grade": "A", "grade_expires": None})
    stub_tags(monkeypatch, [cand("sha256:newer", ["v4.14.1"], created=DEC)])
    r = evaluate(tag_scan="always")

    sic.render_image_report(r)
    out = capsys.readouterr().out
    assert "staleness verdict: BEHIND" in out
    assert "release state: released (present in Pyxis)" in out
    assert "health grade:  B" in out
    assert "advisory:  RHBA-2026:1" in out


def test_render_image_report_explains_an_unreleased_image(monkeypatch, capsys):
    stub_pin(monkeypatch, labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=(None, "absent"), by_cpe={"status": "no_cpe_match"})
    sic.render_image_report(evaluate())
    out = capsys.readouterr().out
    assert "NOT YET RELEASED" in out
    assert "staleness verdict: UNKNOWN-UNRELEASED" in out


@pytest.mark.parametrize("by_digest,labels,expected", [
    ((None, "absent"), {}, "NOT IN PYXIS"),
    ((None, "error"), {}, "release state: UNKNOWN"),
])
def test_render_image_report_names_each_release_state(monkeypatch, capsys, by_digest, labels, expected):
    stub_pin(monkeypatch, labels=labels)
    stub_catalog(monkeypatch, by_digest=by_digest)
    sic.render_image_report(evaluate())
    assert expected in capsys.readouterr().out


def test_render_image_report_shows_streams_disagreements_and_odd_candidates(monkeypatch, capsys):
    """One report exercising the noisy paths at once: several release streams,
    an unclassified candidate, a sentinel timestamp, a candidate whose
    timestamp lookup failed, a created-vs-semver split inside the pinned
    stream, a newer tag in a different stream, and a heuristic answer that
    contradicts the catalog."""
    in_scope_newest = cand("sha256:mid-413", ["v4.13.2"], created=DEC)
    sentinel = sic.ImageCandidate(digest="sha256:sentinel", tags=["weird"], created_is_sentinel=True)
    broken = sic.ImageCandidate(digest="sha256:broken", tags=["v4.13.7"], error="blob gone")
    stub_pin(monkeypatch, digest="sha256:old-413", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"),
                 by_cpe=dict(CATALOG_MATCH, digest="sha256:catalog-newer"))
    stub_tags(monkeypatch, [
        cand("sha256:old-413", ["v4.13.1"], created=JAN),
        cand("sha256:high-semver-413", ["v4.13.9"], created=JUN),
        in_scope_newest,
        cand("sha256:new-416", ["v4.16.5"], created=datetime(2026, 12, 31, tzinfo=timezone.utc)),
        sentinel,
        broken,
    ])

    r = evaluate("registry.redhat.io/ns/foo:v4.13.1", tag_scan="always")
    sic.render_image_report(r)
    out = capsys.readouterr().out

    assert "Release streams found (by tag pattern): 2 (4.13, 4.16)" in out
    assert "1 candidate(s) with no parseable stream" in out
    assert "sentinel/reproducible-build (ignored)" in out
    assert "created: unknown" in out
    assert "error:   blob gone" in out
    assert "Tag-pattern heuristic result: sha256:mid-413" in out
    assert "created-timestamp winner and semver winner disagree" in out
    assert "by semver:  sha256:high-semver-413" in out
    assert "NOT a same-stream" in out
    assert "disagrees with the CPE-based catalog result above" in out


def test_render_image_report_notes_a_skipped_scan_and_a_global_fallback(monkeypatch, capsys):
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"), by_cpe=CATALOG_MATCH)
    sic.render_image_report(evaluate(tag_scan="auto"))
    assert "Tag scan skipped: the CPE lookup answered authoritatively." in capsys.readouterr().out


def test_render_image_report_prints_the_scope_note(monkeypatch, capsys):
    stub_pin(monkeypatch, digest="sha256:unknown", labels={})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"))
    stub_tags(monkeypatch, _two_streams())
    sic.render_image_report(evaluate("registry.redhat.io/ns/foo@sha256:unknown", tag_scan="always"))
    assert "ranking globally" in capsys.readouterr().out


@pytest.mark.parametrize("status,expected", [
    ("repo_not_indexed", "not indexed in Pyxis"),
    ("no_cpe_match", "no image in it carries this CPE"),
    ("error", "the Pyxis lookup failed"),
])
def test_render_image_report_explains_why_the_cpe_path_could_not_answer(monkeypatch, capsys,
                                                                       status, expected):
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"),
                 by_cpe={"status": status})
    sic.render_image_report(evaluate())
    assert expected in capsys.readouterr().out


def test_render_image_report_survives_a_scan_that_found_nothing(monkeypatch, capsys):
    stub_pin(monkeypatch, labels={})
    stub_catalog(monkeypatch)
    sic.render_image_report(evaluate("registry.redhat.io/ns/foo"))
    assert "Tag scan disabled" in capsys.readouterr().out


def test_render_image_summary_line_flags_a_heuristic_that_contradicts_the_catalog(monkeypatch, capsys):
    stub_pin(monkeypatch, digest="sha256:old-413", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": [
        {"grade": "C", "start_date": "2026-01-01T00:00:00Z", "end_date": None}]}, "found"),
        by_cpe=dict(CATALOG_MATCH, digest="sha256:catalog-newer"))
    stub_tags(monkeypatch, [cand("sha256:new-413", ["v4.13.2"], created=DEC),
                            cand("sha256:old-413", ["v4.13.1"], created=JAN)])
    r = evaluate("registry.redhat.io/ns/foo:v4.13.1", tag_scan="always")

    sic.render_image_summary_line(r, 1, 1)
    out = capsys.readouterr().out
    assert "grade:   C (next change: none scheduled)" in out
    assert "heuristic: sha256:new-413 (v4.13.2)" in out
    assert "disagrees with the CPE result above" in out
    assert "note:    newest tag overall" not in out  # same stream, so no cross-stream note


def test_render_image_summary_line_labels_a_tag_scan_only_answer(monkeypatch, capsys):
    """With no CPE result to compare against, the heuristic is the only
    answer and is labelled as such rather than as a disagreement."""
    stub_pin(monkeypatch, digest="sha256:old-413", labels={})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"))
    stub_tags(monkeypatch, [cand("sha256:new-413", ["v4.13.2"], created=DEC)])
    r = evaluate("registry.redhat.io/ns/foo:v4.13.1", tag_scan="always")
    sic.render_image_summary_line(r, 1, 1)
    out = capsys.readouterr().out
    assert "tag-scan: sha256:new-413" in out
    assert "disagrees" not in out


def test_render_image_summary_line_reports_verdict_sources_and_errors(monkeypatch, capsys):
    stub_pin(monkeypatch, digest="sha256:pinned", labels={"cpe": CPE})
    stub_catalog(monkeypatch, by_digest=({"freshness_grades": []}, "found"),
                 by_cpe={"status": "match", "digest": "sha256:newer", "tags": ["v4.14.1"],
                         "creation_date": "2026-12-01T00:00:00+00:00", "advisory": "RHBA-2026:1"})
    r = evaluate()
    r["sources"] = ["relatedImage operand", "RELATED_IMAGE_OPERAND var"]
    r["errors"].append("something went wrong")

    sic.render_image_summary_line(r, 2, 7)
    out = capsys.readouterr().out
    assert out.startswith("[2/7] registry.redhat.io/ns/foo:v4.14.0")
    assert "declared in: relatedImage operand; RELATED_IMAGE_OPERAND var" in out
    assert "verdict: BEHIND" in out
    assert "latest:  sha256:newer" in out
    assert "advisory RHBA-2026:1" in out
    assert "error:   something went wrong" in out


# --------------------------------------------------------------------------
# run_single
# --------------------------------------------------------------------------

def _single_args(**overrides):
    return argparse.Namespace(**dict({"repo": REF, "pin_to": None, "json": False}, **overrides))


CATALOG_MATCH = {
    "status": "match", "digest": "sha256:pinned", "tags": ["v4.14.0"],
    "creation_date": "2026-12-01T00:00:00+00:00", "advisory": "RHBA-2026:1",
    "grade": None, "grade_expires": None,
}


def _result(**overrides):
    """A result dict in the shape evaluate_image() returns. catalog_latest is
    populated whenever catalog_status is "match", which is the invariant the
    renderers rely on."""
    return dict({
        "ref": REF, "repo": "registry.redhat.io/ns/foo", "platform": "linux/amd64",
        "pin_to": "v4.14.0", "pinned_digest": "sha256:pinned", "pinned_cpe": CPE,
        "pinned_release_state": "released", "pinned_grade": None, "pinned_grade_expires": None,
        "catalog_status": "match", "catalog_latest": dict(CATALOG_MATCH), "staleness": "current",
        "tag_scan": "done", "candidates": [], "stream_breakdown": {}, "streams": [],
        "unclassified_count": 0, "pinned_stream": None, "pinned_stream_source": None,
        "scope_note": None, "latest_in_scope": None, "method": None,
        "created_vs_semver_disagreement": False, "latest_by_created": None,
        "latest_by_semver": None, "global_latest": None, "cross_stream_note": None,
        "errors": [],
    }, **overrides)


def test_run_single_emits_json_with_the_request_count(monkeypatch, capsys):
    monkeypatch.setattr(sic, "evaluate_image", lambda *a, **k: _result())
    budget = sic.RequestBudget(limit=None)
    budget.spend(5)
    assert sic.run_single(_single_args(json=True), {}, budget) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["staleness"] == "current"
    assert payload["requests_used"] == 5


def test_run_single_fails_when_both_halves_failed(monkeypatch, capsys):
    monkeypatch.setattr(sic, "evaluate_image", lambda *a, **k: _result(
        tag_scan="failed", catalog_status="error", staleness="unknown-error",
        errors=["registry down"]))
    assert sic.run_single(_single_args(), {}, sic.RequestBudget(None)) == 1
    assert "error: registry down" in capsys.readouterr().err


def test_run_single_succeeds_when_the_authoritative_half_answered(monkeypatch, capsys):
    """A failed tag scan alongside a CPE match is a cross-check that did not
    run, not a failed assessment."""
    monkeypatch.setattr(sic, "evaluate_image", lambda *a, **k: _result(
        tag_scan="failed", catalog_status="match", errors=["registry down"]))
    assert sic.run_single(_single_args(), {}, sic.RequestBudget(None)) == 0


def test_run_single_reports_budget_exhaustion_as_exit_3(monkeypatch, capsys):
    def boom(*a, **k):
        raise sic.BudgetExhausted("request budget exhausted (10/10)")
    monkeypatch.setattr(sic, "evaluate_image", boom)
    assert sic.run_single(_single_args(), {}, sic.RequestBudget(10)) == 3
    assert "request budget exhausted" in capsys.readouterr().err


# --------------------------------------------------------------------------
# run_bundle
# --------------------------------------------------------------------------

BUNDLE = "registry.redhat.io/ns/foo-bundle:1.2.3"


def _bundle_args(**overrides):
    return argparse.Namespace(**dict({
        "bundle": BUNDLE, "platform": "linux/amd64", "quiet": True,
        "json": False, "verbose": False, "retries": 4, "authfile": None,
    }, **overrides))


def stub_bundle(monkeypatch, entries, *, fetch_error=None):
    def fetch(*a, **k):
        if fetch_error is not None:
            raise fetch_error
        return {"manifests/csv.yaml": b""}
    monkeypatch.setattr(sic, "fetch_bundle_manifest_files", fetch)
    monkeypatch.setattr(sic, "bundle_images_from_manifest_files",
                        lambda files: (list(entries), "manifests/csv.yaml", "foo.v1.2.3"))


def test_run_bundle_assesses_every_declared_image(monkeypatch, capsys):
    stub_bundle(monkeypatch, [
        {"image": "quay.io/org/a@sha256:1", "sources": ["relatedImage a"]},
        {"image": "quay.io/org/b@sha256:2", "sources": ["container b", "RELATED_IMAGE_B var"]},
    ])
    monkeypatch.setattr(sic, "evaluate_image",
                        lambda ref, **k: _result(ref=ref, staleness="behind"))
    assert sic.run_bundle(_bundle_args(json=True), {}, sic.RequestBudget(None)) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["declared_images"] == 2
    assert payload["assessed"] == 2
    assert payload["truncated"] is False
    assert payload["summary"] == {"behind": 2}
    assert payload["declared_by_source"] == {"relatedImage": 1, "container": 1, "RELATED_IMAGE_*": 1}
    assert payload["images"][0]["sources"] == ["relatedImage a"]


def test_run_bundle_counts_the_containerimage_annotation_as_its_own_source(monkeypatch, capsys):
    stub_bundle(monkeypatch, [{"image": "quay.io/org/a@sha256:1",
                               "sources": ["containerImage annotation"]}])
    monkeypatch.setattr(sic, "evaluate_image", lambda ref, **k: _result(ref=ref))
    sic.run_bundle(_bundle_args(json=True), {}, sic.RequestBudget(None))
    assert json.loads(capsys.readouterr().out)["declared_by_source"] == {"containerImage annotation": 1}


def test_run_bundle_stops_and_flags_truncation_when_the_budget_runs_out(monkeypatch, capsys):
    """Half a relatedImages list assessed is not a partial all-clear: to
    anything reading only the verdicts it is indistinguishable from a clean
    run, so the exit code and the payload both say it was cut short."""
    stub_bundle(monkeypatch, [
        {"image": "quay.io/org/a@sha256:1", "sources": ["relatedImage a"]},
        {"image": "quay.io/org/b@sha256:2", "sources": ["relatedImage b"]},
    ])

    seen = []

    def evaluate_image(ref, **k):
        if seen:
            raise sic.BudgetExhausted("spent")
        seen.append(ref)
        return _result(ref=ref)
    monkeypatch.setattr(sic, "evaluate_image", evaluate_image)

    assert sic.run_bundle(_bundle_args(json=True), {}, sic.RequestBudget(None)) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["truncated"] is True
    assert (payload["declared_images"], payload["assessed"]) == (2, 1)


def test_run_bundle_reports_an_unreadable_bundle_as_exit_2(monkeypatch, capsys):
    stub_bundle(monkeypatch, [], fetch_error=sic.BundleError("bundle image has no layers"))
    assert sic.run_bundle(_bundle_args(), {}, sic.RequestBudget(None)) == 2
    assert "error: bundle image has no layers" in capsys.readouterr().err


def test_run_bundle_reports_budget_exhaustion_while_fetching_as_exit_3(monkeypatch, capsys):
    stub_bundle(monkeypatch, [], fetch_error=sic.BudgetExhausted("spent"))
    assert sic.run_bundle(_bundle_args(), {}, sic.RequestBudget(None)) == 3


def test_run_bundle_reports_a_csv_that_declares_nothing(monkeypatch, capsys):
    stub_bundle(monkeypatch, [])
    assert sic.run_bundle(_bundle_args(), {}, sic.RequestBudget(None)) == 1
    assert "declares no images" in capsys.readouterr().err


def test_run_bundle_text_output_summarises_by_verdict(monkeypatch, capsys):
    stub_bundle(monkeypatch, [
        {"image": "quay.io/org/a@sha256:1", "sources": ["relatedImage a"]},
        {"image": "quay.io/org/b@sha256:2", "sources": ["relatedImage b"]},
    ])
    verdicts = iter(["behind", "unknown-unreleased"])
    monkeypatch.setattr(sic, "evaluate_image",
                        lambda ref, **k: _result(ref=ref, staleness=next(verdicts)))
    sic.run_bundle(_bundle_args(), {}, sic.RequestBudget(None))
    out = capsys.readouterr().out
    assert "Images: 2 unique, 2 assessed" in out
    assert "1  behind" in out
    assert "1  unknown-unreleased" in out
    assert "No gate verdict is produced" in out


def test_run_bundle_verbose_prints_the_full_report_per_image(monkeypatch, capsys):
    stub_bundle(monkeypatch, [{"image": "quay.io/org/a@sha256:1", "sources": ["relatedImage a"]}])
    monkeypatch.setattr(sic, "evaluate_image", lambda ref, **k: _result(ref=ref))
    sic.run_bundle(_bundle_args(verbose=True), {}, sic.RequestBudget(None))
    out = capsys.readouterr().out
    assert "Repository: registry.redhat.io/ns/foo" in out
    assert "staleness verdict: CURRENT" in out


# --------------------------------------------------------------------------
# main / argument handling
# --------------------------------------------------------------------------

def _run_main(monkeypatch, argv):
    monkeypatch.setattr(sic.sys, "argv", ["stale_image_check.py"] + argv)
    with pytest.raises(SystemExit) as excinfo:
        sic.main()
    return excinfo.value.code


@pytest.mark.parametrize("argv", [
    [],                                              # neither
    ["quay.io/org/repo", "--bundle", "quay.io/org/bundle"],  # both
])
def test_main_requires_exactly_one_of_repo_or_bundle(monkeypatch, argv):
    assert _run_main(monkeypatch, argv) == 2


def test_main_rejects_pin_to_with_bundle(monkeypatch):
    """Each relatedImages entry carries its own pin; one global --pin-to would
    be meaningless across the list."""
    assert _run_main(monkeypatch, ["--bundle", "quay.io/org/bundle", "--pin-to", "v1"]) == 2


def test_main_defaults_tag_scan_to_always_for_a_single_repo(monkeypatch):
    captured = {}
    monkeypatch.setattr(sic, "run_single", lambda args, common, budget: captured.update(common) or 0)
    assert _run_main(monkeypatch, ["quay.io/org/repo", "--quiet"]) == 0
    assert captured["tag_scan"] == "always"
    assert captured["progress"] is False


def test_main_defaults_tag_scan_to_auto_for_a_bundle(monkeypatch):
    captured = {}
    monkeypatch.setattr(sic, "run_bundle", lambda args, common, budget: captured.update(common) or 0)
    assert _run_main(monkeypatch, ["--bundle", "quay.io/org/bundle", "--quiet"]) == 0
    assert captured["tag_scan"] == "auto"


def test_main_passes_an_explicit_tag_scan_through(monkeypatch):
    captured = {}
    monkeypatch.setattr(sic, "run_bundle", lambda args, common, budget: captured.update(common) or 0)
    _run_main(monkeypatch, ["--bundle", "quay.io/org/bundle", "--tag-scan", "never", "--quiet"])
    assert captured["tag_scan"] == "never"


def test_main_treats_max_requests_zero_as_unlimited(monkeypatch):
    budgets = []
    monkeypatch.setattr(sic, "run_single", lambda args, common, budget: budgets.append(budget) or 0)
    _run_main(monkeypatch, ["quay.io/org/repo", "--max-requests", "0", "--quiet"])
    assert budgets[0].limit is None


def test_main_propagates_the_subcommand_exit_code(monkeypatch):
    monkeypatch.setattr(sic, "run_single", lambda *a, **k: 3)
    assert _run_main(monkeypatch, ["quay.io/org/repo", "--quiet"]) == 3


def test_main_prints_the_request_count_unless_quiet(monkeypatch, capsys):
    monkeypatch.setattr(sic, "run_single", lambda args, common, budget: budget.spend(4) or 0)
    _run_main(monkeypatch, ["quay.io/org/repo", "--max-requests", "100"])
    assert "[4 HTTP request(s) used of 100 allowed]" in capsys.readouterr().err
