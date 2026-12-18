#!/usr/bin/env python3
"""
Determine the "latest" digest for a container image repository without
relying on a `latest` tag.

Trust chain (highest confidence first):
  1. OCI/Docker image config `created` timestamp, per the requested platform.
     Manifest lists/OCI indexes are resolved to the matching platform's child
     manifest before reading `created`. Sentinel/zeroed timestamps written by
     reproducible-build pipelines (1970-01-01, 0001-01-01) are treated as
     "unknown", not as real dates.
  2. Highest semver-parsed tag, used when (1) is unavailable, and reported
     alongside (1) so disagreements between the two are surfaced rather than
     silently resolved.

Usage:
    python stale_image_check.py quay.io/org/repo
    python stale_image_check.py registry.redhat.io/rhceph/rhceph-7-rhel9 --platform linux/arm64
    python stale_image_check.py quay.io/org/repo --json
    python stale_image_check.py quay.io/org/repo --limit 50
    python stale_image_check.py registry.redhat.io/rhel9/redis-7 --workers 16

Bundle mode assesses every image an operator bundle's CSV declares, in one
run, which is the shape the real gate takes:

    python stale_image_check.py --bundle registry.redhat.io/ns/foo-bundle:1.2.3
    python stale_image_check.py --bundle quay.io/org/foo-bundle@sha256:... --json

The bundle image is pulled through the same RegistryClient as everything else -
same credential resolution, same retry policy, same run-wide request budget -
and its layers are unpacked in memory, never written to disk. Pullspecs are
then read off the ClusterServiceVersion under manifests/ from the five
locations operator-manifest treats as declared images:

    spec.relatedImages[].image
    metadata.annotations.containerImage, at any depth
    ...deployments[].spec.template.spec.containers[].image
    ...deployments[].spec.template.spec.initContainers[].image
    RELATED_IMAGE_* env vars on either kind of container

See csv_pullspecs() for why operator-manifest's sixth location, its free-text
annotation heuristic, is left out. Each distinct pullspec is assessed
exactly as a single `repo --pin-to` invocation would be: the digest or tag in
the pullspec *is* the pin. An image named in several places is assessed once,
and every place that named it is reported.

Progress (tag/digest resolution counts) is logged to stderr as it goes,
since repos with many tags (common for RHEL app-stream images, which get a
new tag per z-stream build) can take a while: tag->digest resolution and
per-digest timestamp lookups run concurrently across a thread pool
(--workers, default 8) rather than one request at a time.

Auth: resolves credentials the way podman/skopeo do, per
containers-auth.json(5), and stays compatible with `docker login`. Files are
read in this order until a credential matches:

    --authfile / $REGISTRY_AUTH_FILE      (explicit override)
    $XDG_RUNTIME_DIR/containers/auth.json (primary read/write file on Linux)
    $XDG_CONFIG_HOME/containers/auth.json (usually ~/.config/containers)
    $DOCKER_CONFIG/config.json, else ~/.docker/config.json
    ~/.dockercfg                          (legacy, unwrapped format)

Within a file, keys are matched from most-specific to least-specific, so
`quay.io/org/repo` wins over `quay.io/org`, which wins over `quay.io`.
`auth`, `username`/`password`, `identitytoken`, `credHelpers` and `credsStore`
are all honoured. Falls back to anonymous pull tokens for public repos.
"""
import argparse
import base64
import concurrent.futures
import gzip
import hashlib
import io
import json
import os
import random
import re
import subprocess
import sys
import tarfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import requests
import yaml

MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.v1+json",
])

MANIFEST_LIST_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}

SENTINEL_TIMESTAMPS = {
    "1970-01-01T00:00:00Z",
    "0001-01-01T00:00:00Z",
}

SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")

# cosign/sigstore attach artifacts, e.g. sha256-<digest>.sig / .att / .sbom / .src
# These are metadata objects bolted onto a real image digest, not alternate
# image versions, and must not be compared as "candidates" for latest.
COSIGN_ARTIFACT_TAG_RE = re.compile(r"^sha256-[0-9a-f]{64}\.(sig|att|sbom|src)$")

# Many registries/catalogs (registry.redhat.io, Quay, ...) auto-create a
# "digest as tag" self-reference for every pushed digest, e.g.
# "sha256-<the digest's own hex>", to support tag-based pulls of a specific
# digest. It carries no version information; a candidate whose only tags are
# this plus filtered artifact tags has no real human-assigned tag at all and
# should be dropped, not surfaced as a "latest" contender.
SELF_DIGEST_TAG_RE = re.compile(r"^sha256-[0-9a-f]{64}$")

# Some registries publish the digest hex with no `sha256-` prefix at all.
# SELF_DIGEST_TAG_RE misses those, so they survive into the candidate pool,
# and because a bare hex string can begin with digits the semver parser would
# read e.g. "4f2a1c..." as version 4 and let it win the semver cross-check.
# Same class of tag as SELF_DIGEST_TAG_RE, same treatment.
BARE_HEX_TAG_RE = re.compile(r"^[0-9a-f]{64}$")

# Coarse "release stream" key (major.minor) parsed from a version-ish tag,
# e.g. "v4.13.2" -> "4.13", "9.8-1787723507" -> "9.8". Component images that
# ship per-platform-release (OCP operator/component images, RHEL app-stream
# images, ...) commonly have *multiple concurrently-maintained streams* in the
# same repo. The globally newest tag is very often a different stream than
# the one currently in use, not a same-stream patch bump - e.g. `v4.16.5`
# vs. a currently-pinned `v4.13.2` is a different OCP release line entirely,
# not "2 patches ahead". Treating that as "the latest" would suggest an
# incompatible jump instead of a safe update.
STREAM_RE = re.compile(r"^v?(\d+)\.(\d+)")


def stream_key(tag: str) -> Optional[str]:
    m = STREAM_RE.match(tag)
    if not m:
        return None
    return f"{m.group(1)}.{m.group(2)}"


def candidate_streams(cand: "ImageCandidate") -> set:
    """All distinct major.minor streams found among a candidate's surviving tags."""
    return {s for t in cand.tags if (s := stream_key(t)) is not None}


def group_by_stream(candidates):
    """Returns ({stream_key: [candidates]}, [candidates with no parseable stream])."""
    groups: dict = {}
    unclassified = []
    for c in candidates:
        streams = candidate_streams(c)
        if not streams:
            unclassified.append(c)
            continue
        for s in streams:
            groups.setdefault(s, []).append(c)
    return groups, unclassified


CATALOG_API_BASE = "https://catalog.redhat.com/api/containers/v1"

# The Container Catalog indexes repositories only under
# registry.access.redhat.com. Querying the same repository under
# registry.redhat.io returns HTTP 200 with zero results, so the caller's actual
# registry host must not be passed through. `deprecated-image-check` performs
# the same substitution with sed.
CATALOG_REGISTRY = "registry.access.redhat.com"

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class BudgetExhausted(RuntimeError):
    """Raised when the outbound-request cap is hit.

    Deliberately an error rather than a silent stop: a truncated scan would
    otherwise be indistinguishable from "nothing newer exists", which is the
    one wrong answer this tool must never give.
    """


class RequestBudget:
    """
    A bundle's relatedImages list is PR-controlled input, so an over-long list
    would otherwise drive unbounded fan-out at Pyxis and the registry from
    inside a build pipeline. Shared across threads, so the cap is per run and
    not per worker.
    """

    def __init__(self, limit: Optional[int] = None):
        self.limit = limit
        self.used = 0
        self._lock = threading.Lock()

    def spend(self, n: int = 1):
        with self._lock:
            if self.limit is not None and self.used + n > self.limit:
                raise BudgetExhausted(
                    f"request budget exhausted ({self.used}/{self.limit}); "
                    f"raise --max-requests or narrow the query"
                )
            self.used += n


def request_with_retry(session, method, url, *, budget=None, retries=4,
                       base_delay=1.0, max_delay=30.0, **kwargs):
    """
    Retries 429 and 5xx with exponential backoff plus jitter, honouring
    Retry-After when the server sends it. Jitter matters because this runs
    concurrently across a worker pool; without it the workers would retry in
    lockstep and re-trigger the same limit. Connection-level failures are
    retried too, since a reset mid-scan is as transient as a 503.

    The final attempt's response is returned even when it is still an error,
    so the caller decides how to classify it.
    """
    last_exc = None
    for attempt in range(retries + 1):
        if budget is not None:
            budget.spend()
        resp = None
        try:
            resp = session.request(method, url, **kwargs)
        except requests.RequestException as e:
            last_exc = e
        if resp is not None and resp.status_code not in RETRYABLE_STATUS:
            return resp
        if attempt == retries:
            if resp is not None:
                return resp
            raise last_exc
        delay = min(base_delay * (2 ** attempt), max_delay)
        if resp is not None:
            retry_after = resp.headers.get("Retry-After")
            if retry_after:
                try:
                    delay = min(float(retry_after), max_delay)
                except ValueError:
                    pass  # HTTP-date form; fall back to the computed backoff
        time.sleep(delay + random.uniform(0, delay * 0.25))
    raise last_exc  # unreachable; keeps static analysis quiet


class PyxisClient:
    """Thin client for the Red Hat Container Catalog (Pyxis).
    """

    def __init__(self, budget: Optional[RequestBudget] = None, timeout: int = 20, retries: int = 4):
        self.session = requests.Session()
        self.budget = budget
        self.timeout = timeout
        self.retries = retries

    def get(self, path: str, params: dict = None):
        url = path if path.startswith("http") else f"{CATALOG_API_BASE}{path}"
        return request_with_retry(
            self.session, "GET", url,
            budget=self.budget, retries=self.retries,
            params=params, timeout=self.timeout,
        )


def _pick_catalog_repo_entry(repositories: list) -> dict:
    """
    `repositories[0]` assumes a single-entry list. Every image observed so far
    carries exactly one entry, with registry == registry.access.redhat.com, so
    it held in practice -- but if the catalog ever adds a second registry entry
    the digest and advisory would be read from an arbitrary one. Select by
    registry, fall back to the first entry only when nothing matches.
    """
    if not repositories:
        return {}
    for r in repositories:
        if r.get("registry") == CATALOG_REGISTRY:
            return r
    return repositories[0]


def current_freshness_grade(freshness_grades: list, now: Optional[datetime] = None):
    """Return (grade_in_force_now, iso_date_it_next_changes).

    `freshness_grades` is a forward-dated *schedule*,
    not a single current value. Each entry carries grade/start_date/end_date,
    so Pyxis states today the date on which an image's grade will degrade --
    for example B until 2026-12-30, then C until 2027-02-28. The final entry
    typically has no end_date, meaning that grade persists indefinitely.
    """
    if not freshness_grades:
        return None, None
    now = now or datetime.now(timezone.utc)
    for entry in freshness_grades:
        start, _ = parse_created(entry.get("start_date"))
        end, _ = parse_created(entry.get("end_date"))
        if start and start <= now and (end is None or now < end):
            return entry.get("grade"), (end.isoformat() if end else None)
    return None, None


def catalog_image_by_digest(pyx: PyxisClient, digest: str):
    """Resolve one published image by digest. Returns (record_or_None, status).

    Use a filter query to get cpe label, creation_date, advisory and health
    grades in one response.

    status is "found" or "absent". **"absent" means the image is not
    released**, and that could be the normal case for a relatedImages entry seen
    from the *build* pipeline: nudging means a dependency build can complete,
    nudge a new bundle build, and leave the bundle referencing an image that
    has not shipped. Pyxis holds released images only. Callers must report
    this as an explicit unknown -- never as stale, never as current.
    """
    # Two shapes of digest reach us: a manifest-list digest for multi-arch
    # images and a schema2 digest for single-arch ones. Pyxis stores them in
    # separate fields and the filter grammar's OR support is unverified, so
    # query the likelier one first and fall back. Worst case is two requests,
    # both counted against the budget.
    for field_name in ("manifest_list_digest", "manifest_schema2_digest"):
        resp = pyx.get("/images", params={
            "filter": f'repositories.{field_name}=="{digest}"',
            "page_size": 1,
        })
        if resp.status_code == 404:
            continue
        if not resp.ok:
            return None, "error"
        data = resp.json().get("data") or []
        if data:
            return data[0], "found"
    return None, "absent"


def catalog_latest_by_cpe(pyx: PyxisClient, component: str, cpe: str, architecture: str = "amd64", max_pages: int = 20):
    """Query the Red Hat Container Catalog for the freshest published image under
    `component` that carries the same `cpe` label as a reference image - i.e. the
    same product/version/variant compatibility stream, independent of tag naming
    convention. This is the authoritative version of the "release stream" concept
    for Red Hat-built images: the CPE is assigned by the build pipeline itself,
    not inferred by pattern-matching tag strings, so it works consistently across
    every operator/component without per-repo heuristics.

    Returns a dict that always carries a "status" key:

      "match"            - a published image in this exact CPE stream; the
                           dict also has digest/tags/creation_date/advisory/
                           image_id/grade/grade_expires.
      "no_cpe_match"     - the repository is indexed, but no image in it
                           carries this CPE.
      "repo_not_indexed" - the repository itself is absent from Pyxis under
                           registry.access.redhat.com.
      "error"            - the lookup failed; the answer is unknown.
    """
    url = (f"{CATALOG_API_BASE}/repositories/registry/{CATALOG_REGISTRY}"
           f"/repository/{component}/images")
    base_params = {
        "filter": f'architecture=="{architecture}";parsed_data.labels.name=="cpe"',
        "sort_by": "creation_date[desc]",
        "page_size": 100,
    }

    saw_any_rows = False
    page = 0
    while page < max_pages:
        params = dict(base_params, page=page)
        try:
            resp = pyx.get(url, params=params)
        except BudgetExhausted:
            raise
        except requests.RequestException:
            return {"status": "error"}
        if resp.status_code == 404:
            return {"status": "repo_not_indexed"}
        if not resp.ok:
            return {"status": "error"}

        body = resp.json()
        items = body.get("data") or []
        if page == 0 and not items and not body.get("total"):
            # The repository returns no rows at all under
            # registry.access.redhat.com -- it is not indexed here, which is a
            # different fact from "indexed, but nothing matches this CPE".
            return {"status": "repo_not_indexed"}
        if items:
            saw_any_rows = True

        for item in items:
            labels = (item.get("parsed_data") or {}).get("labels") or []
            if not any(lbl.get("name") == "cpe" and lbl.get("value") == cpe for lbl in labels):
                continue
            # Sorted newest-first, so the first match is the answer.
            repo_entry = _pick_catalog_repo_entry(item.get("repositories") or [])
            tags = sorted({
                t.get("name")
                for r in (item.get("repositories") or [])
                for t in (r.get("tags") or [])
                if t.get("name")
            })
            grade, grade_expires = current_freshness_grade(item.get("freshness_grades") or [])
            return {
                "status": "match",
                "digest": repo_entry.get("manifest_list_digest") or repo_entry.get("manifest_schema2_digest"),
                "tags": tags,
                "creation_date": item.get("creation_date"),
                "advisory": repo_entry.get("image_advisory_id"),
                "image_id": item.get("image_id"),
                # Reported, not acted on -- see current_freshness_grade().
                "grade": grade,
                "grade_expires": grade_expires,
                "container_grade_status": (item.get("container_grades") or {}).get("status_message"),
            }

        if len(items) < base_params["page_size"]:
            break
        page += 1

    return {"status": "no_cpe_match" if saw_any_rows else "repo_not_indexed"}


def is_non_runtime_tag(tag: str) -> bool:
    """Cosign artifact tags, self-referencing digest tags, and Red Hat "source
    container" tags aren't runtime image versions - they're metadata/sibling
    artifacts built on their own schedule and will contaminate created-timestamp
    comparisons if treated as ordinary candidates."""
    if COSIGN_ARTIFACT_TAG_RE.match(tag):
        return True
    if SELF_DIGEST_TAG_RE.match(tag):
        return True
    if BARE_HEX_TAG_RE.match(tag):  # see BARE_HEX_TAG_RE
        return True
    if tag == "source" or tag.endswith("-source"):
        return True
    return False


# Credential resolution follows containers-auth.json(5)
# (podman/skopeo) while remaining docker-compatible.
# Docker Hub's credential is conventionally stored under this legacy key
# rather than under any of the hostnames the API is actually reached at.
DOCKERHUB_LEGACY_KEY = "https://index.docker.io/v1/"
DOCKERHUB_HOSTS = {"docker.io", "index.docker.io", "registry-1.docker.io"}


@dataclass
class RegistryCredential:
    """Resolved credential for one registry/repository.

    `basic` feeds HTTP Basic auth on the token endpoint. `identity_token` is
    the OAuth2 refresh token podman/docker store after a login that returned
    one; when present it supersedes the password, and the token exchange has
    to use grant_type=refresh_token rather than Basic.
    """
    basic: Optional[tuple] = None
    identity_token: Optional[str] = None
    source: Optional[str] = None


def auth_file_search_path(override: Optional[str] = None):
    """Ordered (path, format) pairs, per containers-auth.json(5).

    The man page specifies: the primary read/write file or an explicit
    override first, then ${XDG_CONFIG_HOME}/containers/auth.json, then
    $HOME/.docker/config.json, then $HOME/.dockercfg -- read in sequence
    until a valid credential is found.
    """
    paths = []
    explicit = override or os.environ.get("REGISTRY_AUTH_FILE")
    if explicit:
        paths.append((explicit, "containers"))

    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        paths.append((os.path.join(xdg_runtime, "containers", "auth.json"), "containers"))

    xdg_config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    paths.append((os.path.join(xdg_config, "containers", "auth.json"), "containers"))

    # DOCKER_CONFIG is a *directory* in docker's own definition. The previous
    # code treated it as a file path, which silently found nothing whenever it
    # was set the documented way. Accept both spellings.
    docker_config = os.environ.get("DOCKER_CONFIG")
    if docker_config:
        if os.path.isdir(docker_config):
            paths.append((os.path.join(docker_config, "config.json"), "docker"))
        else:
            paths.append((docker_config, "docker"))
    paths.append((os.path.expanduser("~/.docker/config.json"), "docker"))

    # Legacy pre-1.7 docker file: a bare {registry: {...}} map with no
    # "auths" wrapper.
    paths.append((os.path.expanduser("~/.dockercfg"), "dockercfg"))
    return paths


def auth_key_candidates(registry: str, repo: Optional[str]):
    """Keys to try, most-specific first, per the hierarchy in the man page.

    For my-registry.local/namespace/user/image the documented lookup order is
    that full path, then .../namespace/user, then .../namespace, then the bare
    host. This is what allows one registry to hold several credentials
    distinguished by path -- real in this environment, where quay.io,
    quay.io/nmars and quay.io/cvpops/sanity-tests are separate entries.
    """
    keys = []
    if repo:
        parts = f"{registry}/{repo}".split("/")
        while len(parts) > 1:
            keys.append("/".join(parts))
            parts.pop()
    keys.append(registry)
    # Docker-compatible spellings of the host-only key.
    keys.extend([f"https://{registry}", f"https://{registry}/v1/", f"{registry}/v1/"])
    if registry in DOCKERHUB_HOSTS:
        keys.extend([DOCKERHUB_LEGACY_KEY, "docker.io", "index.docker.io"])
    seen = set()
    return [k for k in keys if not (k in seen or seen.add(k))]


def _credential_from_entry(entry: dict, source: str) -> Optional[RegistryCredential]:
    if not isinstance(entry, dict):
        return None
    identity_token = entry.get("identitytoken") or None
    user = entry.get("username")
    password = entry.get("password")
    if (user is None or password is None) and entry.get("auth"):
        try:
            decoded = base64.b64decode(entry["auth"]).decode()
            user, _, password = decoded.partition(":")
        except Exception:
            user, password = None, None
    basic = (user, password) if user is not None and password is not None else None
    # A login that produced an identity token stores the literal "<token>" as
    # the username; that is a marker, not a usable credential.
    if basic and basic[0] == "<token>":
        identity_token = identity_token or basic[1]
        basic = None
    if not basic and not identity_token:
        return None
    return RegistryCredential(basic=basic, identity_token=identity_token, source=source)


def _credential_from_helper(helper: str, registry: str) -> Optional[RegistryCredential]:
    """Invoke a docker-credential-<helper> binary, as docker and podman do."""
    exe = f"docker-credential-{helper}"
    try:
        proc = subprocess.run(
            [exe, "get"], input=registry, capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    user, secret = data.get("Username"), data.get("Secret")
    if not secret:
        return None
    if user == "<token>":
        return RegistryCredential(identity_token=secret, source=exe)
    if user is None:
        return None
    return RegistryCredential(basic=(user, secret), source=exe)


def resolve_registry_credential(registry: str, repo: Optional[str] = None,
                                authfile: Optional[str] = None) -> Optional[RegistryCredential]:
    """First matching credential across the documented search path, or None."""
    candidates = auth_key_candidates(registry, repo)
    for path, fmt in auth_file_search_path(authfile):
        if not os.path.exists(path):
            continue
        try:
            with open(path) as f:
                cfg = json.load(f)
        except (OSError, json.JSONDecodeError):
            # A malformed file must not mask a good credential later in the
            # search path, so skip it rather than aborting the whole lookup.
            print(f"warning: ignoring unreadable auth file {path}", file=sys.stderr)
            continue

        # ~/.dockercfg has no "auths" wrapper.
        auths = cfg if fmt == "dockercfg" else (cfg.get("auths") or {})

        # Helpers win over stored base64 for the same registry, matching
        # docker: credsStore means the auths entry is deliberately empty.
        helper = (cfg.get("credHelpers") or {}).get(registry)
        if helper:
            cred = _credential_from_helper(helper, registry)
            if cred:
                return cred
        store = cfg.get("credsStore")
        if store and any(k in auths for k in candidates):
            cred = _credential_from_helper(store, registry)
            if cred:
                return cred

        for key in candidates:
            if key in auths:
                cred = _credential_from_entry(auths[key], f"{path} [{key}]")
                if cred:
                    return cred
    return None


def parse_repo_ref(ref: str):
    """Split 'registry/namespace/repo' into (registry, repo). Strips an accidental tag."""
    segments = ref.split("/")
    first = segments[0]
    if "." in first or ":" in first or first == "localhost":
        registry = first
        repo_parts = segments[1:]
    else:
        registry = "docker.io"
        repo_parts = segments
    repo = "/".join(repo_parts)
    if ":" in repo.split("/")[-1]:
        base, _, tag = repo.rpartition(":")
        print(f"warning: ignoring tag '{tag}' in input; analyzing whole repo '{base}'", file=sys.stderr)
        repo = base
    if registry == "docker.io":
        registry = "registry-1.docker.io"
        if "/" not in repo:
            repo = f"library/{repo}"
    return registry, repo


def split_image_ref(ref: str):
    """Split a full pullspec into (registry, repo, pin_reference_or_None).

    Unlike parse_repo_ref this *keeps* the tag or digest rather than warning
    and discarding it, because for a relatedImages entry that reference is the
    whole point: it is the currently-pinned image whose staleness is in
    question. `@sha256:...` and `:tag` are both returned as pin references;
    get_manifest() accepts either form.

    The port in `host:5000/repo` is not a tag, so only a colon in the final
    path segment is considered.
    """
    base, sep, digest = ref.partition("@")
    pin = None
    if sep:
        pin = digest or None
    elif ":" in base.rsplit("/", 1)[-1]:
        base, _, tag = base.rpartition(":")
        pin = tag or None
    registry, repo = parse_repo_ref(base)
    return registry, repo, pin


class RegistryClient:
    # This client shares the retry helper and
    # the run-wide request budget rather than calling requests directly.
    def __init__(self, registry: str, repo: str, timeout: int = 20,
                 budget: Optional[RequestBudget] = None, retries: int = 4,
                 authfile: Optional[str] = None):
        self.registry = registry
        self.repo = repo
        self.timeout = timeout
        self.budget = budget
        self.retries = retries
        self.session = requests.Session()
        self.base = f"https://{registry}"
        # Resolve against the full containers-auth.json
        # search path, and pass the repo so path-scoped keys can match.
        self.credential = resolve_registry_credential(registry, repo, authfile)
        self.basic_auth = self.credential.basic if self.credential else None
        self.identity_token = self.credential.identity_token if self.credential else None
        self._token = None
        self._token_lock = threading.Lock()

    def _authenticate(self, www_authenticate: str):
        if not www_authenticate or not www_authenticate.lower().startswith("bearer"):
            return None
        params = dict(re.findall(r'(\w+)="([^"]*)"', www_authenticate))
        realm = params.get("realm")
        if not realm:
            return None
        query = {k: v for k, v in params.items() if k != "realm"}
        if self.identity_token:
            # An identitytoken is an OAuth2 refresh
            # token, not a password. The Basic GET below would send it as one
            # and be rejected, so the documented refresh_token grant is used
            # instead. Untested here: no entry in the auth files available in
            # this environment stores an identitytoken.
            resp = request_with_retry(
                self.session, "POST", realm,
                budget=self.budget, retries=self.retries,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": self.identity_token,
                    "service": query.get("service", ""),
                    "scope": query.get("scope", ""),
                    "client_id": "find-latest-image",
                },
                timeout=self.timeout,
            )
        else:
            resp = request_with_retry(
                self.session, "GET", realm,
                budget=self.budget, retries=self.retries,
                params=query, auth=self.basic_auth, timeout=self.timeout,
            )
        resp.raise_for_status()
        data = resp.json()
        return data.get("token") or data.get("access_token")

    def _request(self, method: str, path: str, headers: dict = None, stream: bool = False):
        """Thread-safe request with lazy bearer-token acquisition/refresh on 401."""
        url = path if path.startswith("http") else f"{self.base}{path}"
        headers = dict(headers or {})
        token = self._token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        # Retries happen inside request_with_retry; a 401 is not retryable
        # there, so token refresh stays here and re-enters with a new token.
        resp = request_with_retry(
            self.session, method, url,
            budget=self.budget, retries=self.retries,
            headers=headers, timeout=self.timeout, stream=stream,
        )
        if resp.status_code == 401:
            www_auth = resp.headers.get("WWW-Authenticate", "")
            with self._token_lock:
                if self._token == token:  # nobody else refreshed it already
                    self._token = self._authenticate(www_auth)
                new_token = self._token
            if new_token:
                headers["Authorization"] = f"Bearer {new_token}"
                resp = request_with_retry(
                    self.session, method, url,
                    budget=self.budget, retries=self.retries,
                    headers=headers, timeout=self.timeout, stream=stream,
                )
        resp.raise_for_status()
        return resp

    def _get(self, path: str, headers: dict = None, stream: bool = False):
        return self._request("GET", path, headers, stream=stream)

    def head_manifest(self, reference: str):
        """Cheap digest lookup (no body transfer). Falls back to None on failure."""
        resp = self._request("HEAD", f"/v2/{self.repo}/manifests/{reference}", headers={"Accept": MANIFEST_ACCEPT})
        digest = resp.headers.get("Docker-Content-Digest")
        return digest

    def list_tags(self, max_pages: int = 50):
        tags = []
        path = f"/v2/{self.repo}/tags/list?n=100"
        pages = 0
        while path and pages < max_pages:
            resp = self._get(path)
            data = resp.json()
            tags.extend(data.get("tags") or [])
            pages += 1
            link = resp.headers.get("Link")
            path = None
            if link:
                m = re.search(r'<([^>]+)>;\s*rel="next"', link)
                if m:
                    nxt = m.group(1)
                    path = nxt if nxt.startswith("/") or nxt.startswith("http") else f"/{nxt}"
        return tags

    def get_manifest(self, reference: str):
        resp = self._get(f"/v2/{self.repo}/manifests/{reference}", headers={"Accept": MANIFEST_ACCEPT})
        digest = resp.headers.get("Docker-Content-Digest")
        body = resp.json()
        media_type = body.get("mediaType") or resp.headers.get("Content-Type", "").split(";")[0]
        if not digest:
            digest = "sha256:" + hashlib.sha256(resp.content).hexdigest()
        return digest, media_type, body

    def get_blob_json(self, digest: str):
        resp = self._get(f"/v2/{self.repo}/blobs/{digest}")
        return resp.json()

    def get_blob_bytes(self, digest: str, max_bytes: Optional[int] = None) -> bytes:
        """Download a blob with a hard size ceiling.

        Streamed and counted as it arrives rather than buffered by requests,
        so an oversized layer is abandoned mid-transfer instead of after the
        whole thing is already in memory. A bundle image is PR-controlled
        input, so its layer sizes are an attacker-chosen number.
        """
        resp = self._get(f"/v2/{self.repo}/blobs/{digest}", stream=True)
        try:
            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise RuntimeError(
                        f"blob {digest} exceeds the {max_bytes}-byte ceiling; refusing to read further"
                    )
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            resp.close()


# ---------------------------------------------------------------------------
# Operator bundle input
#
# The real gate is handed a bundle, not a repository: it has to read the
# bundle's relatedImages list and assess every entry. This section turns a
# bundle pullspec into that list.
#
# The bundle is fetched through RegistryClient rather than by shelling out to
# `skopeo copy` + `umoci unpack` (the approach fips_static_check.py uses).
# Same result, but it reuses the credential resolution, the retry policy and
# the run-wide request budget that already exist here, needs no external
# binaries, and never writes the untrusted image to disk.
# ---------------------------------------------------------------------------

# A bundle image is a scratch image holding manifests/ and metadata/ - a few
# tens of KiB. These ceilings are three orders of magnitude above anything
# legitimate, and exist so a hostile or mistaken image cannot exhaust memory.
MAX_LAYER_BYTES = 64 * 1024 * 1024
MAX_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_FILE_BYTES = 4 * 1024 * 1024

GZIP_MAGIC = b"\x1f\x8b"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

CSV_KIND = "ClusterServiceVersion"


class BundleError(RuntimeError):
    """The bundle could not be fetched or read. Distinct from 'the bundle is
    fine but one of its relatedImages could not be assessed', which is a
    per-image unknown rather than a run-ending failure."""


def _platform_manifest(client: RegistryClient, media_type: str, body: dict, platform: str):
    """Resolve an index/manifest-list down to the platform's child manifest."""
    if media_type not in MANIFEST_LIST_TYPES:
        return media_type, body
    os_name, _, arch = platform.partition("/")
    manifests = body.get("manifests") or []
    chosen = None
    for m in manifests:
        p = m.get("platform") or {}
        if p.get("os") == os_name and p.get("architecture") == arch:
            chosen = m
            break
    if not chosen and manifests:
        chosen = manifests[0]
    if not chosen:
        raise BundleError("bundle manifest list contains no manifests")
    _digest, child_media_type, child_body = client.get_manifest(chosen["digest"])
    return _platform_manifest(client, child_media_type, child_body, platform)


def _decompress_layer(raw: bytes) -> bytes:
    """Gunzip if needed, with a ceiling on the *expanded* size.

    Checking the compressed size alone is not a guard: gzip's ratio means a
    small blob can expand without bound. Reading one byte past the limit and
    refusing is what actually bounds it.
    """
    if raw[:2] == GZIP_MAGIC:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            out = gz.read(MAX_UNPACKED_BYTES + 1)
        if len(out) > MAX_UNPACKED_BYTES:
            raise BundleError(
                f"bundle layer expands past {MAX_UNPACKED_BYTES} bytes; refusing to unpack"
            )
        return out
    if raw[:4] == ZSTD_MAGIC:
        raise BundleError("zstd-compressed layers are not supported")
    return raw


def fetch_bundle_manifest_files(
    bundle_ref: str,
    *,
    platform: str = "linux/amd64",
    budget: Optional[RequestBudget] = None,
    retries: int = 4,
    authfile: Optional[str] = None,
    progress: bool = True,
):
    """Return {path: bytes} for every regular file under manifests/ in a bundle.

    Layers are applied in order, so a file replaced by a later layer wins, and
    whiteouts (.wh.*) delete as they do in a real overlay. Nothing is written
    to disk and no member is extracted by its own path, so a tar entry naming
    `../../etc/passwd` can at worst occupy a key in this dict.
    """
    def log(msg):
        if progress:
            print(msg, file=sys.stderr)

    registry, repo, pin = split_image_ref(bundle_ref)
    client = RegistryClient(registry, repo, budget=budget, retries=retries, authfile=authfile)
    if client.credential and progress:
        log(f"Using registry credential from {client.credential.source}")

    log(f"Fetching bundle {registry}/{repo} ({pin or 'latest'})...")
    try:
        _digest, media_type, body = client.get_manifest(pin or "latest")
        media_type, body = _platform_manifest(client, media_type, body, platform)
    except requests.RequestException as e:
        raise BundleError(f"could not fetch bundle manifest: {e}") from e

    layers = [lyr.get("digest") for lyr in (body.get("layers") or []) if lyr.get("digest")]
    if not layers:
        raise BundleError("bundle image has no layers")

    files: dict = {}
    unpacked_total = 0
    for layer_digest in layers:
        try:
            raw = client.get_blob_bytes(layer_digest, max_bytes=MAX_LAYER_BYTES)
        except requests.RequestException as e:
            raise BundleError(f"could not fetch bundle layer {layer_digest}: {e}") from e
        blob = _decompress_layer(raw)
        try:
            tar = tarfile.open(fileobj=io.BytesIO(blob), mode="r:")
        except tarfile.TarError as e:
            raise BundleError(f"bundle layer {layer_digest} is not a tar archive: {e}") from e
        with tar:
            for member in tar:
                name = member.name
                if name.startswith("./"):
                    name = name[2:]
                directory, base = os.path.split(name)
                if base == ".wh..wh..opq":
                    # Opaque directory marker: this layer hides everything the
                    # lower layers put in `directory`.
                    prefix = f"{directory}/" if directory else ""
                    for key in [k for k in files if k.startswith(prefix)]:
                        del files[key]
                    continue
                if base.startswith(".wh."):
                    files.pop(os.path.join(directory, base[4:]), None)
                    continue
                if not member.isfile() or not name.startswith("manifests/"):
                    continue
                if member.size > MAX_MANIFEST_FILE_BYTES:
                    raise BundleError(
                        f"manifest file {name} is {member.size} bytes, over the "
                        f"{MAX_MANIFEST_FILE_BYTES}-byte ceiling"
                    )
                unpacked_total += member.size
                if unpacked_total > MAX_UNPACKED_BYTES:
                    raise BundleError("bundle manifests/ exceeds the unpack ceiling")
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                files[name] = handle.read()

    if not files:
        raise BundleError("bundle contains no manifests/ directory")
    log(f"Read {len(files)} file(s) from manifests/.")
    return files


RELATED_IMAGE_ENV_PREFIX = "RELATED_IMAGE_"

# operator-manifest's OperatorCSV._known_annotation_keys: annotation keys whose
# value is a pullspec by definition, rather than free text that might contain
# one. Only this key is read; see csv_pullspecs().
KNOWN_ANNOTATION_KEYS = ("containerImage",)


def chain_get(data, path, default=None):
    """Walk a tuple path through nested dicts, returning default on any miss."""
    for key in path:
        if not isinstance(data, dict) or key not in data:
            return default
        data = data[key]
    return data if data is not None else default


def find_all_annotations(obj):
    """Yield every `metadata.annotations` mapping anywhere in the document.

    Mirrors operator-manifest's OperatorCSV._find_all_annotations, including
    its one subtlety: after yielding an object's own annotations the walk
    recurses into every key *except* `metadata`, so a nested
    metadata.*.metadata.annotations is not visited twice. Annotations are not
    only at the top level - a CSV's deployment templates carry their own, and
    the containerImage annotation has been seen on them.
    """
    if isinstance(obj, dict):
        metadata = obj.get("metadata")
        if isinstance(metadata, dict) and isinstance(metadata.get("annotations"), dict):
            yield metadata["annotations"]
        for key, value in obj.items():
            if key != "metadata":
                yield from find_all_annotations(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from find_all_annotations(item)


def csv_pullspecs(csv_doc: dict):
    """Every image pullspec declared in a CSV, as (image, source) pairs.

    The locations and their order mirror operator-manifest's
    OperatorCSV._named_pullspecs(), which is the implementation OSBS and CVP
    used, so that this agrees with the pinning tooling the bundle already went
    through rather than inventing a second definition of "the bundle's
    images":

      spec.relatedImages[]
      metadata.annotations.containerImage (at any depth)
      spec.install.spec.deployments[].spec.template.spec.containers[]
      spec.install.spec.deployments[].spec.template.spec.initContainers[]
      RELATED_IMAGE_* env vars on either kind of container
    """
    pairs = []

    for entry in chain_get(csv_doc, ("spec", "relatedImages"), []) or []:
        if isinstance(entry, dict) and entry.get("image"):
            pairs.append((entry["image"], f"relatedImage {entry.get('name') or '?'}"))

    for annotations in find_all_annotations(csv_doc):
        for key in KNOWN_ANNOTATION_KEYS:
            value = annotations.get(key)
            if isinstance(value, str) and value.strip():
                pairs.append((value.strip(), f"{key} annotation"))

    deployments = chain_get(csv_doc, ("spec", "install", "spec", "deployments"), []) or []

    def containers_of(kind):
        for deployment in deployments:
            if not isinstance(deployment, dict):
                continue
            found = chain_get(deployment, ("spec", "template", "spec", kind), []) or []
            for container in found:
                if isinstance(container, dict):
                    yield container

    for kind, label in (("containers", "container"), ("initContainers", "initContainer")):
        for container in containers_of(kind):
            if container.get("image"):
                pairs.append((container["image"], f"{label} {container.get('name') or '?'}"))

    # Env vars come last, matching operator-manifest, so that when the same
    # image appears both in relatedImages and in the RELATED_IMAGE_* var that
    # feeds it - the normal arrangement - the relatedImages entry is the
    # source reported first.
    for kind in ("containers", "initContainers"):
        for container in containers_of(kind):
            for env in container.get("env") or []:
                if not isinstance(env, dict):
                    continue
                name = env.get("name") or ""
                if not name.startswith(RELATED_IMAGE_ENV_PREFIX):
                    continue
                if "valueFrom" in env:
                    # operator-manifest raises here. A read-only check must
                    # not: the value lives in a ConfigMap or Secret resolved
                    # at install time, so it is genuinely unavailable, and
                    # one of them must not abort the other entries.
                    print(f"warning: {name} uses valueFrom; its image cannot be resolved "
                          f"from the bundle and is not assessed", file=sys.stderr)
                    continue
                if env.get("value"):
                    pairs.append((env["value"], f"{name} var"))

    return pairs


def bundle_images_from_manifest_files(files: dict):
    """Return (entries, csv_path, csv_name).

    Each entry is {"image": pullspec, "sources": [where it was declared]}.
    Entries are unique by pullspec, in first-seen order, but keep every
    source that named them: an image usually appears both in relatedImages
    and in the RELATED_IMAGE_* env var that consumes it, and that is one
    image to assess, not two.
    """
    csv_path = None
    csv_doc = None
    # Try the conventionally-named CSV first. The kind check below is still
    # what decides, but this ordering means a bundle's multi-megabyte CRDs are
    # usually never parsed at all - and some of them use YAML features
    # safe_load rejects, producing warnings for files that were never relevant.
    def csv_first(path):
        return (0 if "clusterserviceversion" in os.path.basename(path).lower() else 1, path)

    for path in sorted(files, key=csv_first):
        if not path.endswith((".yaml", ".yml", ".json")):
            continue
        try:
            docs = list(yaml.safe_load_all(files[path].decode("utf-8")))
        except (UnicodeDecodeError, yaml.YAMLError) as e:
            print(f"warning: skipping unparseable bundle manifest {path}: {e}", file=sys.stderr)
            continue
        for doc in docs:
            if isinstance(doc, dict) and doc.get("kind") == CSV_KIND:
                csv_path, csv_doc = path, doc
                break
        if csv_doc is not None:
            break

    if csv_doc is None:
        raise BundleError(f"no {CSV_KIND} found under manifests/")

    csv_name = ((csv_doc.get("metadata") or {}).get("name")) or csv_path

    by_image: dict = {}
    for image, source in csv_pullspecs(csv_doc):
        if not isinstance(image, str) or not image.strip():
            continue
        entry = by_image.setdefault(image, {"image": image, "sources": []})
        if source not in entry["sources"]:
            entry["sources"].append(source)
    return list(by_image.values()), csv_path, csv_name


@dataclass
class ImageCandidate:
    digest: str
    tags: list = field(default_factory=list)
    created: Optional[datetime] = None
    created_is_sentinel: bool = False
    config_digest: Optional[str] = None
    best_semver: Optional[tuple] = None
    best_semver_tag: Optional[str] = None
    labels: dict = field(default_factory=dict)
    error: Optional[str] = None

    @property
    def cpe(self) -> Optional[str]:
        return self.labels.get("cpe")


def parse_created(value: Optional[str]):
    """Returns (datetime_or_None, is_sentinel)."""
    if not value:
        return None, False
    if value in SENTINEL_TIMESTAMPS:
        return None, True
    try:
        v = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt.year <= 1:
            return None, True
        return dt, False
    except ValueError:
        return None, False


def parse_semver(tag: str):
    m = SEMVER_RE.match(tag)
    if not m:
        return None
    return tuple(int(g) if g else 0 for g in m.groups())


def resolve_config_created(client: RegistryClient, media_type: str, manifest_body: dict, platform: str):
    """Returns (created_raw_str_or_None, config_digest_or_None, labels_dict).

    `labels` comes from the image config's `config.Labels` - the same data
    `skopeo inspect` / `docker inspect` surface. For Red Hat-built images this
    includes a `cpe` label (e.g. `cpe:/a:redhat:openshift:4.14::el8`) that
    identifies the exact product/version/variant the image was built for -
    a far more reliable "release stream" signal than parsing tag strings,
    when it's present.
    """
    os_name, _, arch = platform.partition("/")
    if media_type in MANIFEST_LIST_TYPES:
        manifests = manifest_body.get("manifests", [])
        chosen = None
        for m in manifests:
            p = m.get("platform", {})
            if p.get("os") == os_name and p.get("architecture") == arch:
                chosen = m
                break
        if not chosen and manifests:
            chosen = manifests[0]
        if not chosen:
            return None, None, {}
        _, child_media_type, child_body = client.get_manifest(chosen["digest"])
        return resolve_config_created(client, child_media_type, child_body, platform)

    config_digest = (manifest_body.get("config") or {}).get("digest")
    if not config_digest:
        return None, None, {}
    config = client.get_blob_json(config_digest)
    labels = (config.get("config") or {}).get("Labels") or {}
    return config.get("created"), config_digest, labels


def analyze_repo(
    registry: str,
    repo: str,
    platform: str = "linux/amd64",
    tag_limit: Optional[int] = None,
    workers: int = 8,
    progress: bool = True,
    include_non_runtime_tags: bool = False,
    budget: Optional[RequestBudget] = None,
    retries: int = 4,
    authfile: Optional[str] = None,
):
    def log(msg):
        if progress:
            print(msg, file=sys.stderr)

    client = RegistryClient(registry, repo, budget=budget, retries=retries, authfile=authfile)
    if client.credential and progress:
        log(f"Using registry credential from {client.credential.source}")

    log(f"Fetching tag list for {registry}/{repo}...")
    all_tags = client.list_tags()

    if include_non_runtime_tags:
        tags = all_tags
    else:
        tags = [t for t in all_tags if not is_non_runtime_tag(t)]
        excluded = len(all_tags) - len(tags)
        if excluded:
            log(
                f"Excluding {excluded} non-runtime tag(s) (cosign .sig/.att/.sbom/.src "
                f"artifacts and *-source containers). Use --include-non-runtime-tags to "
                f"include them."
            )

    if tag_limit:
        tags = tags[:tag_limit]
    total = len(tags)
    log(f"Found {total} tag(s). Resolving digests ({workers} workers)...")

    def resolve_tag(tag: str):
        """Cheap HEAD first (no body); fall back to full GET if HEAD is unsupported/unhelpful."""
        try:
            digest = client.head_manifest(tag)
            if digest:
                return tag, digest, None
        except requests.RequestException:
            pass
        try:
            digest, _media_type, _body = client.get_manifest(tag)
            return tag, digest, None
        except requests.RequestException as e:
            return tag, None, str(e)

    tag_to_digest = {}
    lock = threading.Lock()
    resolved_count = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for tag, digest, err in pool.map(resolve_tag, tags):
            with lock:
                resolved_count += 1
                if progress and (resolved_count % 20 == 0 or resolved_count == total):
                    log(f"  ...resolved {resolved_count}/{total} tags")
            if err:
                print(f"warning: failed to resolve tag '{tag}': {err}", file=sys.stderr)
                continue
            tag_to_digest[tag] = digest

    by_digest: dict[str, ImageCandidate] = {}
    for tag, digest in tag_to_digest.items():
        cand = by_digest.setdefault(digest, ImageCandidate(digest=digest))
        cand.tags.append(tag)

    log(f"Resolved {len(by_digest)} unique digest(s) (from {total} tags). Fetching build timestamps...")

    def resolve_created(digest: str):
        rep_tag = by_digest[digest].tags[0]
        try:
            _, media_type, body = client.get_manifest(rep_tag)
            created_raw, config_digest, labels = resolve_config_created(client, media_type, body, platform)
            return digest, created_raw, config_digest, labels, None
        except requests.RequestException as e:
            return digest, None, None, {}, str(e)

    processed = 0
    total_digests = len(by_digest)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for digest, created_raw, config_digest, labels, err in pool.map(resolve_created, list(by_digest)):
            cand = by_digest[digest]
            if err:
                cand.error = err
            else:
                cand.config_digest = config_digest
                cand.labels = labels
                cand.created, cand.created_is_sentinel = parse_created(created_raw)
            processed += 1
            if progress and (processed % 10 == 0 or processed == total_digests):
                log(f"  ...processed {processed}/{total_digests} digests")

    for cand in by_digest.values():
        for tag in cand.tags:
            sv = parse_semver(tag)
            if sv and (cand.best_semver is None or sv > cand.best_semver):
                cand.best_semver = sv
                cand.best_semver_tag = tag

    return list(by_digest.values())


def pick_latest(candidates):
    with_created = [c for c in candidates if c.created is not None]
    with_semver = [c for c in candidates if c.best_semver is not None]

    winner_by_created = max(with_created, key=lambda c: c.created) if with_created else None
    winner_by_semver = max(with_semver, key=lambda c: c.best_semver) if with_semver else None

    if winner_by_created:
        winner, method = winner_by_created, "created-timestamp"
    elif winner_by_semver:
        winner, method = winner_by_semver, "semver-tag"
    else:
        winner, method = None, None

    disagreement = bool(
        winner_by_created and winner_by_semver and winner_by_created.digest != winner_by_semver.digest
    )
    return winner, method, disagreement, winner_by_created, winner_by_semver


def cand_sort_key(c: ImageCandidate):
    return c.created or datetime.min.replace(tzinfo=timezone.utc)


def cand_to_dict(c: ImageCandidate):
    return {
        "digest": c.digest,
        "tags": sorted(c.tags),
        "streams": sorted(candidate_streams(c)),
        "created": c.created.isoformat() if c.created else None,
        "created_is_sentinel": c.created_is_sentinel,
        "best_semver_tag": c.best_semver_tag,
        "error": c.error,
    }


def evaluate_image(
    ref: str,
    *,
    pyx: PyxisClient,
    budget: RequestBudget,
    platform: str = "linux/amd64",
    pin_ref: Optional[str] = None,
    retries: int = 4,
    authfile: Optional[str] = None,
    workers: int = 8,
    tag_limit: Optional[int] = None,
    include_non_runtime_tags: bool = False,
    tag_scan: str = "always",
    progress: bool = True,
):
    """Assess one image reference and return the result as a plain dict.

    This is the whole two-phase assessment, lifted out of main() so that a
    bundle's relatedImages entries and a bare `repo --pin-to TAG` invocation
    go through identical logic rather than two drifting copies. A
    relatedImages entry is simply a reference that carries its own pin.

    Per-image failures are recorded in result["errors"] and never raised: one
    unreachable entry in a relatedImages list must not abandon the other
    nineteen. BudgetExhausted is the deliberate exception - the budget is
    run-wide, so exhausting it ends the run rather than this image.
    """
    registry, repo, embedded_pin = split_image_ref(ref)
    pin_ref = pin_ref or embedded_pin
    errors: list = []

    def log(msg):
        if progress:
            print(msg, file=sys.stderr)

    # Prefer the authoritative signal first: if the pinned image has a `cpe`
    # label (Red Hat-built images), Pyxis can name the newest image sharing
    # that exact compatibility stream directly - no tag-pattern guessing, and
    # consistent across every operator/component regardless of its own tag
    # naming convention.
    pinned_digest = None
    pinned_cpe = None
    if pin_ref:
        try:
            pin_client = RegistryClient(registry, repo, budget=budget, retries=retries,
                                        authfile=authfile)
            pinned_digest, media_type, body = pin_client.get_manifest(pin_ref)
            _created_raw, _config_digest, pin_labels = resolve_config_created(
                pin_client, media_type, body, platform)
            # The cpe label is read from the *registry*, not from Pyxis, on
            # purpose: an unreleased image has no Pyxis record but still
            # carries its labels, so this works in the build pipeline too.
            pinned_cpe = pin_labels.get("cpe")
        except requests.RequestException as e:
            msg = f"could not resolve pinned reference '{pin_ref}' to look up its CPE label: {e}"
            errors.append(msg)
            print(f"warning: {msg}", file=sys.stderr)

    # Establish whether the pinned image is released
    # before interpreting anything else about it. Pyxis holds released images
    # only. An absent record means unreleased, which is the normal case for a
    # relatedImages entry seen from the build pipeline after a nudge -- and it
    # means no advisory and no health grade are available for it. That is an
    # explicit unknown, not evidence of being current.
    pinned_record = None
    pinned_release_state = "not-checked"
    pinned_grade = None
    pinned_grade_expires = None
    if pinned_digest:
        pinned_record, status = catalog_image_by_digest(pyx, pinned_digest)
        if status == "found":
            pinned_release_state = "released"
        elif status == "absent":
            # Absence from Pyxis has two distinct
            # causes and they must not be reported as one. The `cpe` label is
            # the discriminator, since Red Hat build pipelines assign it and
            # nothing else does:
            #   cpe present, no Pyxis record -> a Red Hat build that has not
            #     shipped yet. Transient; it will appear on release.
            #   no cpe at all -> not a Red Hat image. Permanent; it will never
            #     appear, so waiting for it is pointless and the tag-scan
            #     fallback is the only path it will ever have.
            pinned_release_state = "unreleased" if pinned_cpe else "not-redhat"
        else:
            pinned_release_state = "unknown"
        if pinned_record:
            pinned_grade, pinned_grade_expires = current_freshness_grade(
                pinned_record.get("freshness_grades") or [])

    catalog_result = {"status": "not_attempted"}
    if pinned_cpe:
        _os_name, _, arch = platform.partition("/")
        catalog_result = catalog_latest_by_cpe(pyx, repo, pinned_cpe, architecture=arch or "amd64")

    # A single tri-state verdict, so "we could not
    # determine this" can never be rendered as "current".
    # Note what is deliberately absent: no pass/warn/block, and no use of the
    # grade in reaching the verdict. Grades are reported, never gated on.
    if pinned_release_state == "unreleased":
        staleness = "unknown-unreleased"
    elif pinned_release_state == "not-redhat":
        # Phase 2 may still produce an advisory-free "something newer exists"
        # answer for these, but the CPE guarantee never applies, so the
        # catalog-backed verdict stays unknown rather than borrowing phase 2's.
        staleness = "unknown-not-in-catalog"
    elif catalog_result.get("status") == "match":
        staleness = "behind" if (pinned_digest and catalog_result.get("digest") != pinned_digest) else "current"
    elif catalog_result.get("status") in ("repo_not_indexed", "no_cpe_match", "error"):
        staleness = f"unknown-{catalog_result['status'].replace('_', '-')}"
    else:
        staleness = "unknown-no-cpe" if pin_ref else "not-evaluated"

    result = {
        "ref": ref,
        "repo": f"{registry}/{repo}",
        "platform": platform,
        "pin_to": pin_ref,
        "pinned_digest": pinned_digest,
        "pinned_cpe": pinned_cpe,
        # Release state is reported as its own field. A
        # consumer must be able to tell "not released, so not assessable"
        # apart from "assessed and fine".
        "pinned_release_state": pinned_release_state,
        "pinned_grade": pinned_grade,
        "pinned_grade_expires": pinned_grade_expires,
        "catalog_status": catalog_result.get("status"),
        "catalog_latest": catalog_result if catalog_result.get("status") == "match" else None,
        "staleness": staleness,
        "tag_scan": "disabled",
        "candidates": [],
        "stream_breakdown": {},
        "streams": [],
        "unclassified_count": 0,
        "pinned_stream": None,
        "pinned_stream_source": None,
        "scope_note": None,
        "latest_in_scope": None,
        "method": None,
        "created_vs_semver_disagreement": False,
        "latest_by_created": None,
        "latest_by_semver": None,
        "global_latest": None,
        "cross_stream_note": None,
        "errors": errors,
    }

    # Phase 2, the tag-pattern heuristic, is the expensive half: it lists
    # every tag in the repository and reads a config blob per distinct digest.
    # When the CPE path already produced an authoritative answer it is only a
    # cross-check, which is worth its cost for a single repository and not
    # worth it multiplied across a whole relatedImages list. Hence "auto".
    if tag_scan == "never":
        do_scan = False
    elif tag_scan == "auto":
        do_scan = catalog_result.get("status") != "match"
    else:
        do_scan = True

    if not do_scan:
        result["tag_scan"] = "skipped-catalog-match" if tag_scan == "auto" else "disabled"
        return result

    try:
        candidates = analyze_repo(
            registry, repo,
            platform=platform,
            tag_limit=tag_limit,
            workers=workers,
            progress=progress,
            include_non_runtime_tags=include_non_runtime_tags,
            budget=budget,
            retries=retries,
            authfile=authfile,
        )
    except requests.RequestException as e:
        result["tag_scan"] = "failed"
        errors.append(f"tag scan of {registry}/{repo} failed: {e}")
        return result

    if not candidates:
        result["tag_scan"] = "failed"
        errors.append("no tags found (empty repo, unreachable registry, or all manifest fetches failed)")
        return result

    result["tag_scan"] = "done"
    global_winner, _global_method, _gd, _gwc, _gws = pick_latest(candidates)
    ordered = sorted(candidates, key=cand_sort_key, reverse=True)

    stream_groups, unclassified = group_by_stream(candidates)
    stream_summary = {s: pick_latest(members)[0] for s, members in stream_groups.items()}

    pinned_stream = None
    stream_source = None
    scoped_candidates = candidates
    scope_note = None
    if pin_ref:
        pinned_stream = stream_key(pin_ref)
        stream_source = "pin-reference" if pinned_stream else None
        if pinned_stream is None and pinned_digest:
            # A relatedImages entry pins by digest, and a digest encodes no
            # version. The tags the registry itself maps onto that digest do,
            # so the stream is recovered from them rather than giving up and
            # ranking globally across incompatible release lines.
            pin_cand = next((c for c in candidates if c.digest == pinned_digest), None)
            if pin_cand:
                digest_streams = sorted(candidate_streams(pin_cand))
                if digest_streams:
                    pinned_stream = digest_streams[-1]
                    stream_source = "derived-from-tags-on-pinned-digest"
        if pinned_stream is None:
            scope_note = (f"could not parse a major.minor stream from '{pin_ref}' "
                          f"or from any tag on its digest; ranking globally")
        elif pinned_stream not in stream_groups:
            scope_note = f"no candidates found in stream '{pinned_stream}'; ranking globally"
        else:
            scoped_candidates = stream_groups[pinned_stream]

    winner, method, disagreement, wc, ws = pick_latest(scoped_candidates)
    cross_stream_note = None
    if pinned_stream and winner and global_winner and winner.digest != global_winner.digest:
        cross_stream_note = (
            f"newest tag overall is in a different stream: {sorted(global_winner.tags)} "
            f"(stream(s): {sorted(candidate_streams(global_winner))}) - NOT a same-stream "
            f"upgrade candidate for stream '{pinned_stream}'"
        )

    result.update({
        "candidates": [cand_to_dict(c) for c in ordered],
        "stream_breakdown": {s: cand_to_dict(w) for s, w in stream_summary.items() if w},
        "streams": sorted(stream_groups),
        "unclassified_count": len(unclassified),
        "pinned_stream": pinned_stream,
        "pinned_stream_source": stream_source,
        "scope_note": scope_note,
        "latest_in_scope": cand_to_dict(winner) if winner else None,
        "method": method,
        "created_vs_semver_disagreement": disagreement,
        "latest_by_created": cand_to_dict(wc) if disagreement and wc else None,
        "latest_by_semver": cand_to_dict(ws) if disagreement and ws else None,
        "global_latest": cand_to_dict(global_winner) if global_winner else None,
        "cross_stream_note": cross_stream_note,
    })
    return result


def render_image_report(r: dict):
    """The full human-readable report for one image."""
    print(f"Repository: {r['repo']}  (platform: {r['platform']})")
    if r.get("sources"):
        print(f"Declared in: {'; '.join(r['sources'])}")
    candidates = r["candidates"]
    if candidates:
        print(f"Discovered {len(candidates)} unique digest(s) across "
              f"{sum(len(c['tags']) for c in candidates)} tag(s).\n")
    elif r["tag_scan"] == "skipped-catalog-match":
        print("Tag scan skipped: the CPE lookup answered authoritatively.\n")
    elif r["tag_scan"] == "disabled":
        print("Tag scan disabled (--tag-scan never).\n")
    else:
        print("Tag scan produced no candidates.\n")

    winner = r["latest_in_scope"]
    for c in candidates:
        if c["created"]:
            created_str = c["created"]
        elif c["created_is_sentinel"]:
            created_str = "sentinel/reproducible-build (ignored)"
        else:
            created_str = "unknown"
        marker = "  <-- LATEST IN SCOPE" if winner and c["digest"] == winner["digest"] else ""
        print(f"  {c['digest']}{marker}")
        print(f"    tags:    {', '.join(c['tags'])}")
        if c["streams"]:
            print(f"    stream:  {', '.join(c['streams'])}")
        print(f"    created: {created_str}")
        if c["best_semver_tag"]:
            print(f"    semver:  {c['best_semver_tag']}")
        if c["error"]:
            print(f"    error:   {c['error']}")
        print()

    catalog_result = r["catalog_latest"] or {}
    if r["pin_to"]:
        print(f"pinned to {r['pin_to']}  (digest: {r['pinned_digest'] or 'unresolved'})")

        # Release state is printed before anything else
        # about the pinned image, because it determines whether the rest of
        # the assessment is even possible.
        state = r["pinned_release_state"]
        if state == "released":
            print("  release state: released (present in Pyxis)")
            if r["pinned_grade"]:
                expiry = r["pinned_grade_expires"] or "no scheduled change"
                # Reported only. Nothing below branches on the grade.
                print(f"  health grade:  {r['pinned_grade']}  (next change: {expiry})")
        elif state == "unreleased":
            print("  release state: NOT YET RELEASED - carries a cpe label, but has no Pyxis")
            print("                 record. Expected in the build pipeline: a nudged bundle build")
            print("                 can reference a Red Hat image that has not shipped yet. No")
            print("                 advisory and no health grade exist for it until it does, so")
            print("                 staleness cannot be determined from the catalog.")
        elif state == "not-redhat":
            print("  release state: NOT IN PYXIS - no cpe label, so this is not a Red Hat-built")
            print("                 image. Unlike an unreleased build it will never gain a Pyxis")
            print("                 record, so no advisory or health grade will ever be available.")
        elif state == "unknown":
            print("  release state: UNKNOWN - the Pyxis lookup failed. Not treated as released.")

        if r["pinned_cpe"]:
            print(f"  cpe label: {r['pinned_cpe']}")
            status = r["catalog_status"]
            if status == "match":
                behind = r["pinned_digest"] and catalog_result["digest"] != r["pinned_digest"]
                print(f"\n==> Latest in same compatibility stream (Pyxis, CPE match): {catalog_result['digest']}")
                print(f"    tags:      {', '.join(catalog_result['tags'])}")
                print(f"    created:   {catalog_result['creation_date']}")
                if catalog_result.get("advisory"):
                    print(f"    advisory:  {catalog_result['advisory']}")
                if catalog_result.get("grade"):
                    print(f"    grade:     {catalog_result['grade']}"
                          f" (next change: {catalog_result.get('grade_expires') or 'none scheduled'})")
                print(f"    status:    {'BEHIND - a newer build exists in this exact stream' if behind else 'up to date'}")
            elif status == "repo_not_indexed":
                # Kept distinct from no_cpe_match on purpose: this one means
                # we never had a chance to look, not that we looked and found
                # nothing newer.
                print("  note: this repository is not indexed in Pyxis under "
                      f"{CATALOG_REGISTRY} - the CPE path cannot answer for it. Falling back "
                      "to the tag-pattern heuristic below, whose result is advisory only.")
            elif status == "no_cpe_match":
                print("  note: the repository is indexed, but no image in it carries this CPE. "
                      "Falling back to the tag-pattern heuristic below.")
            elif status == "error":
                print("  note: the Pyxis lookup failed. Staleness is UNKNOWN; do not read the "
                      "heuristic result below as a clean bill of health.")
        else:
            print("  note: no `cpe` label found on this image (likely not a Red Hat-built image) - "
                  "falling back to the tag-pattern heuristic below, which only works when tags encode "
                  "a major.minor version.")

        print(f"\n  staleness verdict: {r['staleness'].upper()}")
        print()

    if len(r["streams"]) > 1 or r["unclassified_count"]:
        print(f"Release streams found (by tag pattern): {len(r['streams'])} "
              f"({', '.join(sorted(r['streams'], key=lambda s: tuple(map(int, s.split('.')))))})"
              + (f" + {r['unclassified_count']} candidate(s) with no parseable stream"
                 if r["unclassified_count"] else ""))
        print("Ranking across ALL of these as one flat pool (nothing pinned, or CPE lookup unavailable) "
              "can recommend jumping to a different release line, not a same-stream update.\n")

    if r["scope_note"]:
        print(f"note: {r['scope_note']}\n")

    catalog_matched = r["catalog_status"] == "match"
    if winner:
        heuristic_label = "Tag-pattern heuristic result" if (r["pinned_cpe"] and catalog_matched) else (
            f"Latest (stream '{r['pinned_stream']}')" if r["pinned_stream"] and not r["scope_note"] else "Latest"
        )
        print(f"==> {heuristic_label}: {winner['digest']}")
        print(f"    tags:           {', '.join(winner['tags'])}")
        print(f"    determined via: {r['method']}")
        if r["created_vs_semver_disagreement"]:
            wc, ws = r["latest_by_created"], r["latest_by_semver"]
            print("    WARNING: created-timestamp winner and semver winner disagree:")
            print(f"      by created: {wc['digest']} ({', '.join(wc['tags'])})")
            print(f"      by semver:  {ws['digest']} ({', '.join(ws['tags'])})")
        if r["cross_stream_note"]:
            print(f"    NOTE: {r['cross_stream_note']}")
        if r["pinned_cpe"] and catalog_matched and winner["digest"] != catalog_result["digest"]:
            print("    NOTE: disagrees with the CPE-based catalog result above - trust the catalog result.")
    elif r["tag_scan"] == "done":
        print("Could not determine latest image: no usable created timestamps or semver-parseable tags.")

    for err in r["errors"]:
        print(f"    error: {err}")


def render_image_summary_line(r: dict, index: int, total: int):
    """One compact block per declared image, for bundle mode."""
    print(f"[{index}/{total}] {r['ref']}")
    if r.get("sources"):
        print(f"        declared in: {'; '.join(r['sources'])}")
    print(f"        verdict: {r['staleness'].upper()}   (release state: {r['pinned_release_state']})")
    if r["pinned_grade"]:
        print(f"        grade:   {r['pinned_grade']}"
              f" (next change: {r['pinned_grade_expires'] or 'none scheduled'})")
    latest = r["catalog_latest"]
    if latest:
        print(f"        latest:  {latest['digest']}")
        print(f"                 tags {', '.join(latest['tags']) or '-'}; created {latest['creation_date']}"
              + (f"; advisory {latest['advisory']}" if latest.get("advisory") else ""))
    heuristic = r["latest_in_scope"]
    if heuristic and (not latest or heuristic["digest"] != latest["digest"]):
        label = "heuristic" if latest else "tag-scan"
        print(f"        {label}: {heuristic['digest']} ({', '.join(heuristic['tags'])})"
              f" via {r['method']}")
        if latest:
            print("                 NOTE: disagrees with the CPE result above - trust the CPE result.")
    if r["cross_stream_note"]:
        print(f"        note:    {r['cross_stream_note']}")
    for err in r["errors"]:
        print(f"        error:   {err}")
    print()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repo", nargs="?",
                        help="Image repository, e.g. quay.io/org/repo. A :tag or @sha256: "
                             "suffix is used as the pin, exactly as --pin-to would be.")
    parser.add_argument("--bundle", metavar="IMAGE",
                        help="Operator bundle image. Reads every image its ClusterServiceVersion "
                             "declares - spec.relatedImages, the containerImage annotation, "
                             "deployment containers and initContainers, and RELATED_IMAGE_* env "
                             "vars - and assesses each distinct pullspec, pinned by the digest or "
                             "tag it carries. Mutually exclusive with the positional repo "
                             "argument.")
    parser.add_argument("--platform", default="linux/amd64", help="Platform for manifest-list resolution (default linux/amd64)")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of tags inspected (repos with many tags)")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent HTTP requests to the registry (default 8)")
    parser.add_argument("--quiet", action="store_true", help="Suppress progress logging on stderr")
    parser.add_argument(
        "--include-non-runtime-tags",
        action="store_true",
        help="Include cosign .sig/.att/.sbom/.src artifacts and *-source container tags "
             "as candidates (excluded by default; they aren't alternate runtime versions)",
    )
    parser.add_argument(
        "--pin-to",
        metavar="TAG",
        help="Currently-referenced tag (e.g. v4.13.2). Restricts the 'latest' answer to "
             "candidates sharing the same major.minor release stream, instead of ranking "
             "globally across every stream ever published in the repo. Without this, the "
             "global winner may belong to a different, incompatible release line.",
    )
    parser.add_argument(
        "--tag-scan", choices=("always", "auto", "never"), default=None,
        help="When to run the phase-2 tag-pattern scan, the expensive half. 'always' (the "
             "default for a single repository) keeps it as a cross-check on the CPE result. "
             "'auto' (the default in --bundle mode) runs it only when the CPE lookup could not "
             "answer, since paying for it per relatedImages entry multiplies quickly. 'never' "
             "restricts the run to the authoritative Pyxis path.",
    )
    parser.add_argument("--verbose", action="store_true",
                        help="In --bundle mode, print the full per-image report instead of a "
                             "compact block per entry")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    parser.add_argument("--max-requests", type=int, default=2000,
                        help="Hard cap on outbound HTTP requests for this run (default 2000, 0 = unlimited)")
    parser.add_argument("--retries", type=int, default=4,
                        help="Retries per request on 429/5xx, with exponential backoff (default 4)")
    parser.add_argument("--authfile", metavar="PATH",
                        help="Registry auth file to consult first (default $REGISTRY_AUTH_FILE, "
                             "then the containers-auth.json search path, then docker's config.json)")
    args = parser.parse_args()

    if bool(args.repo) == bool(args.bundle):
        parser.error("give exactly one of: a repository argument, or --bundle IMAGE")
    if args.bundle and args.pin_to:
        parser.error("--pin-to does not apply to --bundle: each relatedImages entry carries "
                     "its own pin")

    budget = RequestBudget(args.max_requests or None)
    pyx = PyxisClient(budget=budget, retries=args.retries)
    tag_scan = args.tag_scan or ("auto" if args.bundle else "always")

    common = dict(
        pyx=pyx,
        budget=budget,
        platform=args.platform,
        retries=args.retries,
        authfile=args.authfile,
        workers=args.workers,
        tag_limit=args.limit,
        include_non_runtime_tags=args.include_non_runtime_tags,
        tag_scan=tag_scan,
        progress=not args.quiet,
    )

    if args.bundle:
        exit_code = run_bundle(args, common, budget)
    else:
        exit_code = run_single(args, common, budget)

    if not args.quiet:
        print(f"\n[{budget.used} HTTP request(s) used"
              + (f" of {budget.limit} allowed]" if budget.limit else ", no cap]"), file=sys.stderr)
    sys.exit(exit_code)


def run_single(args, common, budget):
    try:
        result = evaluate_image(args.repo, pin_ref=args.pin_to, **common)
    except BudgetExhausted as e:
        print(f"error: {e}", file=sys.stderr)
        return 3

    if args.json:
        print(json.dumps(dict(result, requests_used=budget.used), indent=2))
    else:
        render_image_report(result)

    # The tag scan failing while the CPE path answered is not a run failure:
    # the authoritative half succeeded. Both failing means nothing was
    # determined, which must not look like success.
    if result["tag_scan"] == "failed" and result["catalog_status"] != "match":
        for err in result["errors"]:
            print(f"error: {err}", file=sys.stderr)
        return 1
    return 0


def run_bundle(args, common, budget):
    """Assess every image the bundle's CSV declares, from all four locations."""
    try:
        files = fetch_bundle_manifest_files(
            args.bundle,
            platform=args.platform,
            budget=budget,
            retries=args.retries,
            authfile=args.authfile,
            progress=not args.quiet,
        )
        entries, csv_path, csv_name = bundle_images_from_manifest_files(files)
    except BudgetExhausted as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    except RuntimeError as e:          # BundleError and the size ceilings
        print(f"error: {e}", file=sys.stderr)
        return 2

    if not entries:
        print(f"error: {csv_name} declares no images in relatedImages, the containerImage "
              f"annotation, containers, initContainers or RELATED_IMAGE_* env vars",
              file=sys.stderr)
        return 1

    by_source: dict = {}
    for entry in entries:
        for source in entry["sources"]:
            if source.endswith(" var"):
                kind = "RELATED_IMAGE_*"
            elif source.endswith(" annotation"):
                kind = source                      # already "containerImage annotation"
            else:
                kind = source.split()[0]
            by_source[kind] = by_source.get(kind, 0) + 1

    if not args.quiet:
        print(f"CSV {csv_name} ({csv_path}) declares {len(entries)} unique image(s) "
              f"across " + ", ".join(f"{n} {k}" for k, n in sorted(by_source.items())),
              file=sys.stderr)

    results = []
    truncated = False
    for i, entry in enumerate(entries, 1):
        if not args.quiet:
            print(f"\n[{i}/{len(entries)}] {entry['image']}", file=sys.stderr)
        try:
            result = evaluate_image(entry["image"], **common)
        except BudgetExhausted as e:
            # Deliberately not a partial "all clear": the run stops, says so,
            # and exits non-zero, because a truncated scan is indistinguishable
            # from "nothing newer exists" to anything reading only the verdicts.
            print(f"error: {e}", file=sys.stderr)
            truncated = True
            break
        result["sources"] = entry["sources"]
        results.append(result)

    summary: dict = {}
    for r in results:
        summary[r["staleness"]] = summary.get(r["staleness"], 0) + 1

    if args.json:
        print(json.dumps({
            "bundle": args.bundle,
            "csv": csv_name,
            "csv_path": csv_path,
            "platform": args.platform,
            "declared_images": len(entries),
            "declared_by_source": by_source,
            "assessed": len(results),
            "truncated": truncated,
            "summary": summary,
            "images": results,
            "requests_used": budget.used,
        }, indent=2))
        return 3 if truncated else 0

    print(f"\nBundle: {args.bundle}")
    print(f"CSV:    {csv_name}")
    print(f"Images: {len(entries)} unique, {len(results)} assessed "
          f"({', '.join(f'{n} {k}' for k, n in sorted(by_source.items()))})\n")

    for i, r in enumerate(results, 1):
        if args.verbose:
            print(f"----- [{i}/{len(results)}] {r['ref']} " + "-" * 20)
            render_image_report(r)
            print()
        else:
            render_image_summary_line(r, i, len(results))

    print("Summary by verdict:")
    for verdict in sorted(summary, key=lambda v: (-summary[v], v)):
        print(f"  {summary[verdict]:>4}  {verdict}")
    # No pass/fail is emitted on purpose; this reports staleness only.
    print("\nNo gate verdict is produced: this reports staleness only.")
    if truncated:
        print("\nWARNING: the request budget ran out before every entry was assessed. "
              "The entries above are not the whole list.")
    return 3 if truncated else 0


if __name__ == "__main__":
    main()
