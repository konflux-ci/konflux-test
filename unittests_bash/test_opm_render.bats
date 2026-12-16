#!/usr/bin/env bats

setup() {
    source test/utils.sh
    export OPM_RENDER_CACHE="$BATS_TEST_TMPDIR/cache"
    export DOCKER_CONFIG="$BATS_TEST_TMPDIR/docker"
    export OPM_RENDER_AUTH_REGISTRY=quay.io
    unset REGISTRY_AUTH_FILE
    RETRY_COUNT=0
    mkdir "$DOCKER_CONFIG"
    echo '{"auths":{"quay.io/tenant/fragment":{"auth":"fragment"},"quay.io/index/current":{"auth":"index"}}}' > "$DOCKER_CONFIG/config.json"

    select-oci-auth() {
        # Use exact repository fixtures here. The selector owns namespace matching.
        local repo=${1%@*}
        repo=${repo%:*}
        jq -c --arg repo "$repo" '
            .auths[$repo] | if . then {auths: {"quay.io": .}} else {auths: {}} end
        ' "$AUTHFILE"
    }

    opm() {
        [[ "$1" == render ]] || return 1
        if [[ "$DOCKER_CONFIG" == "$BATS_TEST_TMPDIR/docker" ]]; then
            echo original
            return
        fi
        [[ "$HOME/.docker" == "$DOCKER_CONFIG" && "$REGISTRY_AUTH_FILE" == "$DOCKER_CONFIG/config.json" ]] || return 1
        [[ "$(stat -c %a "$REGISTRY_AUTH_FILE")" == 600 ]] || return 1
        echo "$HOME" >> "$BATS_TEST_TMPDIR/homes"
        if [[ -f "$BATS_TEST_TMPDIR/fail-once" ]]; then
            rm "$BATS_TEST_TMPDIR/fail-once"
            echo partial
            return 1
        fi
        jq -er 'if .auths == {} then "anonymous" else
            select((.auths | keys) == ["quay.io"]) | .auths["quay.io"].auth end' "$REGISTRY_AUTH_FILE"
    }
    export -f select-oci-auth opm
}

@test "legacy opm selects auth separately for the fragment and index" {
    run render_opm -t quay.io/tenant/fragment:build@sha256:1234
    [[ "$status" == 0 && "$output" == fragment ]]
    run render_opm -t quay.io/index/current:latest
    [[ "$status" == 0 && "$output" == index ]]
    while read -r home; do [[ ! -e "$home" ]]; done < "$BATS_TEST_TMPDIR/homes"
    [[ "$(jq '.auths | length' "$DOCKER_CONFIG/config.json")" == 2 ]]
}

@test "REGISTRY_AUTH_FILE takes precedence when only it contains the repository credential" {
    export REGISTRY_AUTH_FILE="$BATS_TEST_TMPDIR/registry-auth.json"
    echo '{"auths":{"quay.io/other":{"auth":"other"}}}' > "$DOCKER_CONFIG/config.json"
    echo '{"auths":{"quay.io/tenant/fragment":{"auth":"explicit"}}}' > "$REGISTRY_AUTH_FILE"
    run render_opm -t quay.io/tenant/fragment:build
    [[ "$status" == 0 && "$output" == explicit ]]
    [[ "$(jq -r '.auths["quay.io/tenant/fragment"].auth' "$REGISTRY_AUTH_FILE")" == explicit ]]
}

@test "an explicitly missing auth file fails the scoped render before opm runs" {
    export REGISTRY_AUTH_FILE="$BATS_TEST_TMPDIR/missing"
    run render_opm -t quay.io/tenant/fragment:build
    [[ "$status" == 1 && "$output" == *"cannot read registry auth file"* ]]
    [[ ! -e "$BATS_TEST_TMPDIR/homes" ]]
}

@test "legacy opm uses anonymous auth for an unmatched repository and cleans up failed renders" {
    touch "$BATS_TEST_TMPDIR/fail-once"
    run render_opm -t quay.io/public/image:latest
    [[ "$status" == 1 ]]
    [[ ! -e "$(cat "$BATS_TEST_TMPDIR/homes")" ]]
    run render_opm -t quay.io/public/image:latest
    [[ "$status" == 0 && "$output" == anonymous ]]
}

@test "only the successful opm retry is cached" {
    RETRY_COUNT=1
    RETRY_INTERVAL=0
    touch "$BATS_TEST_TMPDIR/fail-once"
    run render_opm -t quay.io/tenant/fragment:tag --file
    [[ "$status" == 0 ]]
    [[ "$(cat "$OPM_RENDER_CACHE/quay.io/tenant/fragment/tag/catalog")" == fragment ]]
}

@test "other registries, local directories and opt-out renders keep the original config" {
    run render_opm -t registry.redhat.io/redhat/index:v4.12
    [[ "$status" == 0 && "$output" == original ]]
    run render_opm -t ./configs
    [[ "$status" == 0 && "$output" == original ]]
    unset OPM_RENDER_AUTH_REGISTRY
    run render_opm -t quay.io/tenant/catalog:tag
    [[ "$status" == 0 && "$output" == original ]]
}

@test "make_opm_render_cache reports missing or empty arguments even with nounset" {
    set -u
    local usage="Usage: make_opm_render_cache <target> <cache file>"
    run make_opm_render_cache
    [[ "$status" == 2 && "$output" == "$usage" ]]
    run make_opm_render_cache image
    [[ "$status" == 2 && "$output" == "$usage" ]]
    run make_opm_render_cache "" "$BATS_TEST_TMPDIR/catalog"
    [[ "$status" == 2 && "$output" == "$usage" ]]
    run make_opm_render_cache image ""
    [[ "$status" == 2 && "$output" == "$usage" ]]
}
