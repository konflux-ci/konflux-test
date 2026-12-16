#!/usr/bin/env bash

# SPDX-License-Identifier: Apache-2.0

OPM_RENDER_CACHE=/tmp/konflux-test-opm-cache
DEFAULT_INDEX_IMAGE="registry.redhat.io/redhat/redhat-operator-index"

# returns TEST_OUTPUT json with predefined default. Function accepts optional args to modify result
# see make_result_json_usage for usage
make_result_json() {
  local RESULT=""
  local SUCCESSES=0
  local FAILURES=0
  local WARNINGS=0
  local NOTE="For details, check Tekton task log."
  local NAMESPACE="default"
  local OUTPUT

  make_result_json_usage()
  {
    echo "
  make_result_json  -r RESULT
                    [ -s SUCCESSES ]
                    [ -f FAILURES ]
                    [ -w WARNINGS ]
                    [ -t NOTE ]
                    [ -n NAMESPACE ]
  " >&2
    exit 2
  }

  local OPTIND opt
  while getopts ":r:s:f:w:t:n:" opt; do
      case "${opt}" in
          r)
              RESULT="${OPTARG}" ;;
          s)
              SUCCESSES="${OPTARG}" ;;
          f)
              FAILURES="${OPTARG}" ;;
          w)
              WARNINGS="${OPTARG}" ;;
          t)
              NOTE="${OPTARG}" ;;
          n)
              NAMESPACE="${OPTARG}" ;;
          *)
              make_result_json_usage
              ;;
      esac
  done
  shift $((OPTIND-1))

  if [ -z "${RESULT}" ]; then
    echo "Missing parameter: -r RESULT" >&2
    exit 2
  fi

  case "${RESULT}" in
    SUCCESS|FAILURE|ERROR|WARNING|SKIPPED) ;;  # ok
    *)
        echo "Invalid value for RESULT: ${RESULT}" >&2
        exit 2
        ;;
  esac

  # Generate mandatory fields
  OUTPUT=$(jq -rce \
    --arg date "$(date -u --iso-8601=seconds)" \
    --arg result "${RESULT}" \
    --arg note "${NOTE}" \
    --arg namespace "${NAMESPACE}" \
    --arg successes "${SUCCESSES}" \
    --arg failures "${FAILURES}" \
    --arg warnings "${WARNINGS}" \
    --null-input \
    '{  result: $result,
        timestamp: $date,
        note: $note,
        namespace: $namespace,
        successes: $successes|tonumber,
        failures: $failures|tonumber,
        warnings: $warnings|tonumber
    }')

  echo "${OUTPUT}"
}

# Print usage string and exit 2
print_usage_and_exit() {
  local usage=$1
  echo "${usage}" >&2
  exit 2
}

# Parse test result and genarate TEST_OUTPUT
parse_test_output() {
  # The name of test
  TEST_NAME=$1
  # The format of json file, can be conftest or sarif
  TEST_RESULT_FORMAT=$2
  # The json file to parse
  TEST_RESULT_FILE=$3

  if [ -z "$TEST_NAME" ]; then
    echo "Missing parameter TEST_NAME" >&2
    exit 2
  fi
  if [ -z "$TEST_RESULT_FORMAT" ]; then
    echo "Missing parameter TEST_RESULT_FORMAT" >&2
    exit 2
  fi
  if [ -z "$TEST_RESULT_FILE" ]; then
    echo "Missing parameter TEST_RESULT_FILE" >&2
    exit 2
  fi

  if [ ! -f "$TEST_RESULT_FILE" ]; then
    echo "File ${TEST_RESULT_FILE} doesn't exist" >&2
    exit 2
  fi

  # Handle the test result with format of sarif
  if [ "$TEST_RESULT_FORMAT" = "sarif" ]; then
    TEST_OUTPUT=$(make_result_json \
      -r "$(jq -rce '(if (.runs[].results | length > 0) then "FAILURE" else "SUCCESS" end)' "${TEST_RESULT_FILE}" || echo 'ERROR')" \
      -f "$(jq -rce '(.runs[].results | length)' "${TEST_RESULT_FILE}")" \
    )

    # Log out the failing runs
    if [ "$(echo "$TEST_OUTPUT" | jq '.failures')" -gt 0 ]
    then
      echo "Task $TEST_NAME failed because of the following issues:"
      jq '.runs[].results // []|map(.message.text) | unique' "$TEST_RESULT_FILE"
    fi
  # Handle the test result with format of conftest
  elif [ "$TEST_RESULT_FORMAT" = "conftest" ]; then

    # current workflow assumes only one result per test, fail early if this is not fullfilled
    local RES_LEN
    RES_LEN=$(jq '. | length' "${TEST_RESULT_FILE}")
    if [ "${RES_LEN}" -ne 1 ]; then
      echo "Cannot create test output, unexpected number of results in file: ${RES_LEN}" >&2
      exit 1
    fi

    TEST_OUTPUT=$(make_result_json \
      -r "$(jq -rce '.[] | (if (.failures | length > 0) then "FAILURE" else "SUCCESS" end)' "${TEST_RESULT_FILE}" || echo 'ERROR')" \
      -n "$(jq -rce '.[] | .namespace' "${TEST_RESULT_FILE}")" \
      -s "$(jq -rce '.[] | .successes' "${TEST_RESULT_FILE}")" \
      -f "$(jq -rce '.[] | (.failures | length)' "${TEST_RESULT_FILE}")" \
    )

    # Log out the failing runs
    if [ "$(echo "$TEST_OUTPUT" | jq '.failures')" -gt 0 ]
    then
      echo "Task $TEST_NAME failed because of the following issues:"
      jq '.[].failures // []|map(.metadata.details.name) | unique' "$TEST_RESULT_FILE"
    fi    
  else
    echo "Unsupported TEST_RESULT_FORMAT $TEST_RESULT_FORMAT"
    exit 1
  fi
}

# The function will be used by the tekton tasks of build-definitions
# It need tekton result path as parameter when generating TEST_OUTPUT task result is needed
handle_error()
{
  exit_code=$?
  if [ "${exit_code}" -ne 0 ]; then
    if [ $# == 0 ]; then
      echo "Unexpected error: Script errored at command: ${BASH_COMMAND}."
      exit 0
    fi

    # The tekton task result path
    TEST_OUTPUT_PATH=$1
    note="Unexpected error: Script errored at command: ${BASH_COMMAND}."
    ERROR_OUTPUT=$(make_result_json -r ERROR -t "$note")
    echo "${ERROR_OUTPUT}" | tee "$TEST_OUTPUT_PATH"
    exit 0
  else
    exit 0
  fi
}

# The function can be used to parse an image url. It will return a json
# object with keys:
#
# `registry_repository` - The repository of the image including an the registry and its optional port
# `tag` - The tag of the image reference
# `digest` - The digest of the image reference
#
# If an image tag or digest is not found then the values will be empty.
parse_image_url() {
  local image_url=$1

  if [ -z "$image_url" ]; then
    echo "parse_image_url: Missing positional parameter \$1 (image url)" >&2
    exit 2
  fi

  digest=""
  tag=""
  registry_repository="$(echo -n "$image_url" | cut -d@ -f1)"

  # Digest will be the last portion after an "@"
  at_number=$(echo -n "$image_url" | tr -cd "@" | wc -c | tr -d '[:space:]')
  colon_number=$(echo -n "$registry_repository" | tr -cd ":" | wc -c | tr -d '[:space:]')
  if [[ $at_number == 1 ]]; then
    digest="$(echo -n "${image_url}" | cut -d@ -f2)"
  elif [[ $at_number != 0 ]]; then
    # The only other supported format is registry/repository
    echo "parse_image_url: $image_url does not match the format registry(:port)/repository(:tag)(@digest)"
    exit 3
  fi

  # Isolate to find the tag and name
  # Trim off digest
  registry_repository="$(echo -n "$image_url" | cut -d@ -f1)"
  if [[ $colon_number == 2 ]]; then
    # format is now registry:port/repository:tag
    # trim off everything after the last colon
    tag=${registry_repository##*:}
    registry_repository=${registry_repository%:*}
  elif [[ $colon_number == 1 ]]; then
    # we have either a port or a tag so inspect the content after
    # the colon to determine if it is a valid tag.
    # https://github.com/opencontainers/distribution-spec/blob/main/spec.md
    # [a-zA-Z0-9_][a-zA-Z0-9._-]{0,127} is the regex for a valid tag
    # If not a valid tag, leave the colon alone.
    if [[ "$(echo -n "$registry_repository" | cut -d: -f2 | tr -d '[:space:]')" =~ ^([a-zA-Z0-9_][a-zA-Z0-9._-]{0,127})$ ]]; then
      # We match a tag so trim it off
      tag=$(echo -n "$registry_repository" | cut -d: -f2)
      registry_repository=$(echo -n "$registry_repository" | cut -d: -f1)
    fi
  elif [[ $colon_number != 0 ]]; then
    # The only other supported format is registry/repository
    echo "parse_image_url: $image_url does not match the format registry(:port)/repository(:tag)(@digest)"
    exit 3
  fi

  echo -n "{\"registry_repository\": \"$registry_repository\", \"tag\": \"$tag\", \"digest\": \"$digest\"}"
}

# Helper function to just get the pullspec in repository format
get_image_registry_and_repository() {
  local image_url=$1

  parse_image_url "$image_url" | jq -jr '.registry_repository'
}

# Helper function to just get the pullspec in repository:tag format
get_image_registry_repository_tag() {
  local image_url=$1

  parse_image_url "$image_url" | jq -jr '.registry_repository + if .tag != "" then ":" + .tag else "" end'
}

# Helper function to just get the pullspec in repository:tag@digest format
get_image_registry_repository_tag_digest() {
  local image_url=$1

 parse_image_url "$image_url" | jq -jr '.registry_repository + if .tag != "" then ":" + .tag else "" end + if .digest != "" then "@" + .digest else "" end'
}

# Helper function to just get the pullspec in repository@digest format
get_image_registry_repository_digest() {
  local image_url=$1

  parse_image_url "$image_url" | jq -jr '.registry_repository + if .digest != "" then "@" + .digest else "" end'
}

# The function will be used by the tekton tasks of build-definitions
# It returns a map of {arch:digest} for the given image_url
#
# The architecture and digest for an image manifest are not part of the
# spec: https://github.com/opencontainers/image-spec/blob/main/manifest.md
# Instead, architecture and digest are properties that buildah sets by default.
get_image_manifests() {
  local image_url=""

  #Usage information
  get_image_manifests_usage()
  {
    echo "
  get_image_manifests  -i IMAGE_URL
  " >&2
    exit 2
  }

  local OPTIND opt
  while getopts "i:" opt; do
      case "${opt}" in
          i)
              image_url="${OPTARG}" ;;
          *)
              get_image_manifests_usage ;;
      esac
  done
  shift $((OPTIND-1))

  if [ -z "${image_url}" ]; then
    echo "get_image_manifests: Missing keyword parameter (-i IMAGE_URL)" >&2
    exit 2
  fi

  # Ensure that we don't have a tag and digest for skopeo
  image_url=$(get_image_registry_repository_digest "$image_url")
  if ! raw_inspect_output=$(retry skopeo inspect --no-tags --raw docker://"${image_url}"); then
    echo "get_image_manifests: The raw image inspect command failed" >&2
    exit 1
  fi

  image_manifests=''
  if [ "$(echo "${raw_inspect_output}" | jq 'has("manifests")')" = "true" ]; then
    # We have an OCI image index, so return each of the included manifests
    image_manifests=$(echo "${raw_inspect_output}" | jq -rce ' .manifests | map ( {(.platform.architecture|tostring|ascii_downcase):  .digest} ) | add' )
  else
    if ! image_manifest_command_output=$(retry skopeo inspect --no-tags docker://"${image_url}"); then
      echo "get_image_manifests: The image manifest could not be inspected" >&2
      exit 1
    fi
    if [[ "$(echo "${image_manifest_command_output}" | jq 'has("Architecture")')" = "true" && "$(echo "${image_manifest_command_output}" | jq 'has("Digest")')" = "true" ]]; then
      image_manifests=$(echo "${image_manifest_command_output}" | jq -rce '{(.Architecture|tostring|ascii_downcase) : .Digest}')
    else
      echo "get_image_manifests: The image manifest does not have an architecture and digest" >&2
      exit 1
    fi
  fi

  echo "${image_manifests}"
}

# Get the repository:tag@digest for the base image as reported in the annotations
get_base_image() {
  local image="$1"

  if [ -z "$image" ]; then
    echo "get_base_image: Missing positional parameter \$1 (IMAGE)" >&2
    exit 2
  fi

  # Ensure that we have a digest-pinned image manifest. For image manifests of archs other than amd64,
  # grab the first value in the map.
  local image_manifests
  image_manifests=$(get_image_manifests -i "$image")
  image_manifest_digest=$(echo "$image_manifests" | jq -er ".amd64 // (to_entries | .[0].value)" || echo "")
  if [ -z "$image_manifest_digest" ]; then
    echo "get_base_image: manifest digest not found" >&2
    exit 1
  fi
  image_manifest=$(parse_image_url "$image" | jq -ej ".registry_repository + \"@$image_manifest_digest\"")

  # Get target ocp version from the fragment
  local ocp_version annotations
  annotations=$(get_image_annotations "$image_manifest")
  base_image=$(echo "$annotations" | grep 'org.opencontainers.image.base.name=' | cut -d= -f2 || true)
  base_image_digest=$(echo "$annotations" | grep 'org.opencontainers.image.base.digest=' | cut -d= -f2 || true)
  # It is okay if the digest doesn't exist
  if [ -z "$base_image" ]; then
    echo "get_base_image: base image annotation not found" >&2
    exit 1
  fi
  if [ -n "$base_image_digest" ]; then
    # While the digests should match, we want to ensure that we use the digest reported
    base_image="$(get_image_registry_repository_tag "$base_image")@$base_image_digest"
  fi
  echo -n "$base_image"
}

validate_ocp_version() {
  # OCP version e.g. v4.12 or v5.0
  local OCP_VERSION="${1#v}"

  if [ -z "$OCP_VERSION" ]; then
    echo "Missing OCP_VERSION PARAMETER" >&2
    exit 2
  fi

  if ! [[ "$OCP_VERSION" =~ ^[45]\.[0-9]+$ ]]; then
    echo "Invalid OCP version $1 (expected format v4.x/v5.x or 4.x/5.x)." >&2
    exit 2
  fi
}

ocp_to_opm_version_mapping() {
  # OCP version e.g. v4.12
  local OCP_VERSION="${1#v}"

  validate_ocp_version "$1"

  case "$OCP_VERSION" in
      # === BEGIN PINNED MAP ===
      4.11) echo "opm-v1.26.4" ;;
      4.12) echo "opm-v1.26.4" ;;
      4.13) echo "opm-v1.26.4" ;;
      4.14) echo "opm-v1.26.4" ;;
      4.15) echo "opm-v1.26.4" ;;
      4.16) echo "opm-v1.26.4" ;;
      4.17) echo "opm-v1.40.0" ;;
      4.18) echo "opm-v1.44.0" ;;
      4.19) echo "opm-v1.48.0" ;;
      4.20) echo "opm-v1.50.0" ;;
      4.21) echo "opm-v1.50.0" ;;
      # === END PINNED MAP ===
      *)
        # Default OPM version for higher minor versions
        # This way we don't have to update the mapping with every OCP release
        echo "opm-v1.50.0"
        ;;
    esac
}

# This function will be used by tekton tasks in build-definitions
# It returns the ocp_version targeted by the FBC fragment
get_ocp_version_from_fbc_fragment() {
  local FBC_FRAGMENT="$1"
  local ocp_version_list
  local ocp_version_list_raw

  if [ -z "$FBC_FRAGMENT" ]; then
    echo "get_ocp_version_from_fbc_fragment: Missing positional parameter \$1 (FBC_FRAGMENT)" >&2
    exit 2
  fi

  # Attempt to retrieve the ocp version list from the fbc-fragment labels
  ocp_version_list_raw=$(
    get_image_labels "$FBC_FRAGMENT" \
      | grep -m1 '^com.redhat.fbc.openshift.version='
  )

  # Check if the label is present within labels (If yes, check content, if not use the base image ocp version)
  if [[ -n "$ocp_version_list_raw" ]]; then
    ocp_version_list="${ocp_version_list_raw#*=}"

    # Fail if the label content is not an array or an empty array
    if ! jq -e 'type=="array" and length>0' >/dev/null 2>&1 <<<"$ocp_version_list"; then
      echo "get_ocp_version_from_fbc_fragment: Label \"com.redhat.fbc.openshift.version\" must contain a non-empty JSON array, got: $ocp_version_list" >&2
      exit 2
    fi

    # Normalize the array
    ocp_version_list=$(jq -c '.' <<<"$ocp_version_list")

    # Check the labels one by one
    while read -r ocp_version; do
      validate_ocp_version "$ocp_version"
    done < <(printf '%s\n' "$ocp_version_list" | jq -r '.[]')
    echo -n "$ocp_version_list"

  # Use the base image to determine the ocp version, if the label is not present
  else
    local base_image
    base_image=$(get_image_registry_repository_tag "$(get_base_image "$FBC_FRAGMENT")")
    ocp_version=$(parse_image_url "$base_image" | jq -ej '.tag')
    if [ -z "${ocp_version}" ]; then
      echo "get_ocp_version_from_fbc_fragment: No ocp version found; base image tag is empty." >&2
      exit 2
    fi
    echo -n "$ocp_version"
  fi
}

# This function will be used by tekton tasks in build-definitions
# Returns the previous OCP catalog version for a given OCP version.
# Handles the cross-major version boundary (e.g., v5.0 -> v4.22).
# Usage: get_prev_ocp_version OCP_VERSION
#   OCP_VERSION: target OCP version (e.g., v5.0 or 5.0)
get_prev_ocp_version() {
  if [ -z "${1:-}" ]; then
    echo "get_prev_ocp_version: Missing positional parameter \$1 (OCP_VERSION)" >&2
    exit 2
  fi

  local OCP_VERSION="${1#v}"
  local major minor
  major=$(echo "$OCP_VERSION" | awk -F'.' '{print $1}')
  minor=$(echo "$OCP_VERSION" | awk -F'.' '{print $2}')

  if [ -z "$major" ] || [ -z "$minor" ] || ! [[ "$major" =~ ^[0-9]+$ ]] || ! [[ "$minor" =~ ^[0-9]+$ ]]; then
    echo "get_prev_ocp_version: Invalid OCP version format '$1' (expected vX.Y or X.Y)" >&2
    exit 2
  fi

  if [[ "${minor}" -eq 0 ]]; then
    # Cross-major boundary: decrementing minor yields an invalid version (e.g. v5.-1).
    # Map the previous major to its last known minor release.
    # To support a future major boundary, add an entry: [prev_major]=last_minor
    declare -A last_minor_of_prev_major=([4]=22)
    local prev_major=$(( major - 1 ))
    local prev_minor=${last_minor_of_prev_major[${prev_major}]:-}
    if [[ -z "${prev_minor}" ]]; then
      echo "get_prev_ocp_version: No cross-major version mapping for '${1}' (previous major: ${prev_major})" >&2
      exit 1
    fi
    echo "v${prev_major}.${prev_minor}"
  else
    echo "v${major}.$(( minor - 1 ))"
  fi
}

# Given output of `opm render` command and package name, this function returns
# all unique bundles for the given package in the catalog
extract_unique_bundles_from_catalog() {
  local RENDER_OUT="$1"
  local PACKAGE_NAME="$2"
  local render_out_is_file=false
  local usage='Usage: extract_unique_bundles_from_catalog: OPM_RENDER_OUTPUT PACKAGE_NAME [-f|--file (OPM_RENDER_OUTPUT is a file)]'

  if [ -z "$RENDER_OUT" ]; then
    echo "extract_unique_bundles_from_catalog: missing positional parameter \$1 (opm render output)" >&2
    print_usage_and_exit "${usage}"
  fi

  if [ -z "$PACKAGE_NAME" ]; then
    echo "extract_unique_bundles_from_catalog: missing positional parameter \$2 (package name)" >&2
    print_usage_and_exit "${usage}"
  fi

  shift 2
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -f|--file)
        render_out_is_file=true
        shift 1
        ;;
      *)
        echo "extract_unique_bundles_from_catalog: Unknown option $1" >&2
        print_usage_and_exit "${usage}"
        ;;
    esac
  done

  # Jq query to extract unique bundles from `opm render` command output
  local jq_unique_bundles='select( .package == "'$PACKAGE_NAME'" ) | select(.schema == "olm.bundle") | select( [.properties[]|select(.type == "olm.deprecated")] == []) | "\(.image)"'
  if [[ "${render_out_is_file}" == true ]]; then
    tr -d '\000-\031' < "$RENDER_OUT" | jq -r "$jq_unique_bundles" | jq -Rc 'split("\n")'
  else
    echo "$RENDER_OUT" | tr -d '\000-\031' | jq -r "$jq_unique_bundles" | jq -Rc 'split("\n")'
  fi
}

# Given output of `opm render` command and package name, this function returns
# all related images for the given package in the catalog
extract_related_images_from_catalog() {
  local RENDER_OUT="$1"
  local PACKAGE_NAME="$2"
  local render_out_is_file=false
  local usage='Usage: extract_related_images_from_catalog: OPM_RENDER_OUTPUT PACKAGE_NAME [-f|--file (OPM_RENDER_OUTPUT is a file)]'

  if [ -z "$RENDER_OUT" ]; then
    echo "extract_related_images_from_catalog: missing positional parameter \$1 (opm render output)" >&2
    exit 2
  fi

  if [ -z "$PACKAGE_NAME" ]; then
    echo "extract_related_images_from_catalog: missing positional parameter \$2 (package name)" >&2
    exit 2
  fi

  shift 2
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -f|--file)
        render_out_is_file=true
        shift 1
        ;;
      *)
        echo "extract_related_images_from_catalog: Unknown option $1" >&2
        print_usage_and_exit "${usage}"
        ;;
    esac
  done

  # Jq query to extract related images from `opm render` command output
  local jq_related_images='select( .package == "'$PACKAGE_NAME'" ) | select(.schema == "olm.bundle") | select( [.properties[]|select(.type == "olm.deprecated")] == []) | ["\(.relatedImages[]? | .image)"]'

  # flatten the lists into one and determine the unique values
  if [[ "${render_out_is_file}" == true ]]; then
    tr -d '\000-\031' < "$RENDER_OUT" | jq "$jq_related_images" | jq -s "flatten(1) | unique"
  else
    echo "$RENDER_OUT" | tr -d '\000-\031' | jq "$jq_related_images" | jq -s "flatten(1) | unique"
  fi
}

# Given output of `opm render` command and package name, this function returns
# unique package names in the catalog
extract_unique_package_names_from_catalog() {

  local usage='Usage: extract_unique_package_names_from_catalog: OPM_RENDER_OUTPUT [-f|--file (OPM_RENDER_OUTPUT is a file)]'
  local render_out_is_file=false

  print_usage() {
    echo "${usage}" >&2
    exit 2
  }

  if [[ $# -eq 0 ]]; then
    echo "extract_unique_package_names_from_catalog: missing positional parameter \$1 (opm render output)" >&2
    print_usage
  fi

  local RENDER_OUT="$1"
  shift 1

  while [[ $# -gt 0 ]]; do
    case "$1" in
      -f|--file)
        render_out_is_file=true
        shift 1
        ;;
      *)
        echo "extract_unique_package_names_from_catalog: Unknown option $1" >&2
        print_usage
        ;;
    esac
  done

  if [[ "$render_out_is_file" == true ]]; then
    tr -d '\000-\031' < "$RENDER_OUT" | jq -r 'select(.schema == "olm.package") | .name'
  else
    echo "$RENDER_OUT" | tr -d '\000-\031' | jq -r 'select(.schema == "olm.package") | .name'
  fi
}

# This function can be used to get the target catalog image for a FBC fragment.
# context: https://konflux-ci.dev/architecture/ADR/0026-specifying-ocp-targets-for-fbc.html
get_target_fbc_catalog_image() {
  local FBC_FRAGMENT=""
  local INDEX_IMAGE="$DEFAULT_INDEX_IMAGE"

  get_target_fbc_catalog_image_usage()
  {
    echo "
  get_target_fbc_catalog_image -i FBC_FRAGMENT -b INDEX_IMAGE
  " >&2
    exit 2
  }

  local OPTIND opt
  while getopts "i:b:" opt; do
      case "${opt}" in
          i)
              FBC_FRAGMENT="${OPTARG}" ;;
          b)
              INDEX_IMAGE="${OPTARG}" ;;
          *)
              get_target_fbc_catalog_image_usage ;;
      esac
  done

  if [ -z "$FBC_FRAGMENT" ]; then
    echo "get_target_fbc_catalog_image: missing keyword parameter (-i FBC_FRAGMENT)" >&2
    exit 2
  fi

  if [ -z "$INDEX_IMAGE" ]; then
    echo "get_target_fbc_catalog_image: missing keyword parameter (-b INDEX_IMAGE)" >&2
    exit 2
  fi

  # If the index image is provided and has a tag, remove it.
  # The target ocp version is determined from the fragment
  INDEX_IMAGE=$(parse_image_url "$INDEX_IMAGE" | jq -jr '.registry_repository')

  #Get target ocp version from the fragment
  local ocp_version
  if ! ocp_version=$(get_ocp_version_from_fbc_fragment "$FBC_FRAGMENT"); then
    echo "get_target_fbc_catalog_image: could not get ocp version for the fragment" >&2
    exit 1
  fi
  
  echo "$INDEX_IMAGE:$ocp_version"
}

# Stage each render privately so retries cannot publish a partial catalog.
make_opm_render_cache() (
  if [[ $# != 2 || -z "${1:-}" || -z "${2:-}" ]]; then
    echo "Usage: make_opm_render_cache <target> <cache file>" >&2
    return 2
  fi
  local target=$1 cache_file=$2 staging
  staging=$(mktemp -d "$(dirname -- "$cache_file")/.render.XXXXXXXX") || return 1
  trap 'rm -rf -- "$staging"' EXIT

  # Older opm resolves credentials by host. Give only this render a Docker
  # config with the matching repository credential stored under its hostname.
  local config=${REGISTRY_AUTH_FILE:-${DOCKER_CONFIG:-$HOME/.docker}/config.json}
  if [[ -n "${OPM_RENDER_AUTH_REGISTRY:-}" && "$target" == "$OPM_RENDER_AUTH_REGISTRY/"* &&
        ( -n "${REGISTRY_AUTH_FILE:-}" || -f "$config" ) ]]; then
    if [[ ! -f "$config" || ! -r "$config" ]]; then
      echo "make_opm_render_cache: cannot read registry auth file: $config" >&2
      return 1
    fi
    mkdir "$staging/.docker" || return 1
    (umask 077; AUTHFILE="$config" select-oci-auth "$target" > "$staging/.docker/config.json") || return 1
    export HOME="$staging" DOCKER_CONFIG="$staging/.docker" REGISTRY_AUTH_FILE="$staging/.docker/config.json"
  fi

  # Use bash -c so each attempt truncates the file before running opm.
  # Redirecting retry itself would open the file only once and append the
  # next attempt's output to any partial render left by a failed attempt.
  retry bash -c "opm render \"\$1\" > \"\$2\"" _ "$target" "$staging/catalog" || return 1
  mv -- "$staging/catalog" "$cache_file"
)

# This function can be used to render catalogs using a dedicated cache directory.
# It will make it easier to share processing of the catalogs within functions and
# outside of them.
# The OPM_RENDER_CACHE environment variable determines where to store the cache and
# rendered catalogs will be stored in a directory matching the index's digest.
render_opm() {
  local RENDER_TARGET=""
  local RETURN_PATH=false
  local usage="Usage: render_opm -t/--target <TARGET> [-f/--file]"

  # Show usage if no arguments provided
  if [[ $# -eq 0 ]]; then
    print_usage_and_exit "${usage}"
  fi

  while [[ $# -gt 0 ]]; do
    case "$1" in
      -t|--target)
        if [[ $# -ge 2 && "$2" != -* ]]; then
          RENDER_TARGET="$2"
          shift 2
        else
          echo "render_opm: \$1 requires a target argument" >&2
          print_usage_and_exit "${usage}"
        fi
        ;;
      -f|--file)
        RETURN_PATH=true
        shift 1
        ;;
      *)
        echo "render_opm: Unknown option '$1'" >&2
        print_usage_and_exit "${usage}"
        ;;
    esac
  done

  # Validation
  if [[ -z "$RENDER_TARGET" ]]; then
    echo "render_opm: missing mandatory parameter (-t/--target)" >&2
    exit 2
  fi

  local CACHE_DIR="${OPM_RENDER_CACHE%/}"
  mkdir -p "$CACHE_DIR"
  local CACHE_SUBDIR
  CACHE_SUBDIR=$(parse_image_url "$RENDER_TARGET" | jq -jr '.registry_repository + if .tag != "" then "/" + .tag else "" end + if .digest != "" then "/" + .digest else "" end')
  local FINAL_DIR="$CACHE_DIR/$CACHE_SUBDIR"
  local CATALOG_FILE="$FINAL_DIR/catalog"

  if [[ ! -f "$CATALOG_FILE" ]]; then
    mkdir -p "$FINAL_DIR" || exit 1
    if ! make_opm_render_cache "$RENDER_TARGET" "$CATALOG_FILE"; then
      echo "render_opm: could not render catalog $RENDER_TARGET" >&2
      exit 1
    fi
  fi

  # Return path or stream content
  if [[ "$RETURN_PATH" == true ]]; then
    echo "$CATALOG_FILE"
  else
    cat "$CATALOG_FILE"
  fi
}

# This helper function can be used to render and extract information from a FBC
# fragment and its matching index image (i.e according to the tag for the fragment's
# base image). If the index image is provided with a tag or digest it will use that
# instead of deriving the matching index image.
# It will identify all packages in the FBC fragment and then apply a function on each
# of those packages in both the FBC fragment as well as the reference index.
# This function will return a list of content that is present in the FBC fragment but not
# in the target index according to the extraction operation provided.
# `-e unique_bundles` invokes extract_unique_bundles_from_catalog()
# `-e related_images` invokes extract_related_images_from_catalog()
# 
# Additional extract operations added should return the results as JSON arrays so that
# we can have a common post-processing behavior.
extract_differential_fbc_metadata() {
  local EXTRACT_OPERATION=""
  local FBC_FRAGMENT=""
  local INDEX_IMAGE="$DEFAULT_INDEX_IMAGE"

  extract_differential_fbc_metadata_usage()
  {
    echo "
  extract_differential_fbc_metadata -i FBC_FRAGMENT -b INDEX_IMAGE -e EXTRACT_OPERATION
  " >&2
    exit 2
  }

  local OPTIND opt
  while getopts "i:b:e:" opt; do
      case "${opt}" in
          i)
              FBC_FRAGMENT="${OPTARG}" ;;
          b)
              INDEX_IMAGE="${OPTARG}" ;;
          e)
              EXTRACT_OPERATION="${OPTARG}" ;;
          *)
              extract_differential_fbc_metadata_usage ;;
      esac
  done

  if [ -z "$FBC_FRAGMENT" ]; then
    echo "extract_differential_fbc_metadata: missing keyword parameter (-i FBC_FRAGMENT)" >&2
    exit 2
  fi

  if [ -z "$EXTRACT_OPERATION" ]; then
    echo "extract_differential_fbc_metadata: missing keyword parameter (-e EXTRACT_OPERATION)" >&2
    exit 2
  fi

  if [ -z "$INDEX_IMAGE" ]; then
    echo "extract_differential_fbc_metadata: missing keyword parameter (-b INDEX_IMAGE)" >&2
    exit 2
  fi

  # Run opm render on the FBC fragment to extract package names
  local render_out_fbc package_names
  if ! render_out_fbc=$(render_opm -t "$FBC_FRAGMENT" --file); then
    echo "extract_differential_fbc_metadata: could not render FBC fragment $FBC_FRAGMENT" >&2
    exit 1
  fi
  package_names=$(extract_unique_package_names_from_catalog "$render_out_fbc" --file)

  # Run opm render on the matching index image
  local render_out_index index_url

  # Check if INDEX_IMAGE has a digest or tag using parse_image_url
  local parsed_index
  if ! parsed_index=$(parse_image_url "$INDEX_IMAGE"); then
    echo "extract_differential_fbc_metadata: could not parse INDEX_IMAGE" >&2
    exit 1
  fi

  local index_digest index_tag
  index_digest=$(echo "$parsed_index" | jq -jr '.digest')
  index_tag=$(echo "$parsed_index" | jq -jr '.tag')

  if [[ -n "$index_digest" || -n "$index_tag" ]]; then
    # Use INDEX_IMAGE if a tag or digest was provided
    index_url="$INDEX_IMAGE"
  else
    # If INDEX_IMAGE doesn't have a digest or tag call get_target_fbc_catalog_image
    if ! index_url=$(get_target_fbc_catalog_image -i "$FBC_FRAGMENT" -b "$INDEX_IMAGE"); then
      echo "extract_differential_fbc_metadata: could not get a matching catalog image" >&2
      exit 1
    fi
  fi
  if ! render_out_index=$(render_opm -t "$index_url" --file); then
    echo "extract_differential_fbc_metadata: could not render index image $index_url" >&2
    exit 1
  fi

  # Get unique bundles for each package from the fragment and the index
  if [[ "$EXTRACT_OPERATION" == "unique_bundles" ]]; then
    for package_name in $package_names; do
      extract_unique_bundles_from_catalog "$render_out_fbc" "$package_name" --file >> /tmp/unique_fbc.json
      extract_unique_bundles_from_catalog "$render_out_index" "$package_name" --file >> /tmp/unique_index.json
    done
  elif [[ "$EXTRACT_OPERATION" == "related_images" ]]; then
    for package_name in $package_names; do
      extract_related_images_from_catalog "$render_out_fbc" "$package_name" --file >> /tmp/unique_fbc.json
      extract_related_images_from_catalog "$render_out_index" "$package_name" --file >> /tmp/unique_index.json
    done
  else
    echo "extract_differential_fbc_metadata: extract operation $EXTRACT_OPERATION not supported: [unique_bundles, related_images]" >&2
    exit 1
  fi

  # The output of the unique fbc and index files will be a set of arrays. We need to
  # post-process them so that we can use bash commands instead of jq commands. This
  # includes removing all commas, braces, and whitespace; sorting the lists; and ensuring values
  # are unique.
  sed -i 's/,//;s/\[//;s/\]//;s/[[:space:]]*//' /tmp/unique_fbc.json /tmp/unique_index.json
  sort -u -o /tmp/unique_fbc.json /tmp/unique_fbc.json
  sort -u -o /tmp/unique_index.json /tmp/unique_index.json

  # Get the images that are only in the fbc fragment. We previously used jq to slurp
  # in these files and subtract the lists. That was consuming too much memory. Instead,
  # we will just keep the lists as files. Use `comm` to compare the sorted files. This
  # will end up creating an invalid array, so we need to massage the contents back to
  # return it to be a valid array
  comm -13 /tmp/unique_index.json /tmp/unique_fbc.json > /tmp/unreleased_result

  # Now that we have a list of unique results, let's convert it back to a json array by
  # adding a comma to the end of every line but the last and surrounding it with braces
  # as we return it
  sed -i '$!s/$/,/' /tmp/unreleased_result
  echo "[$(cat /tmp/unreleased_result)]"

  # Cleanup temporary files
  rm -f /tmp/unique_index.json /tmp/unique_fbc.json /tmp/unreleased_result
}

# This function will be used by tekton tasks in build-definitions
# It returns a newline-delimited list of unreleased bundles in the FBC fragment by
# comparing it with the corresponding production index image
get_unreleased_bundles() {
  # Parse input here to return usage message if needed
  local FBC_FRAGMENT=""
  local INDEX_IMAGE="$DEFAULT_INDEX_IMAGE"
  get_unreleased_bundles_usage()
  {
    echo "
  get_unreleased_bundles -i FBC_FRAGMENT [-b INDEX_IMAGE]
  " >&2
    exit 2
  }

  local OPTIND opt
  while getopts "i:b:" opt; do
      case "${opt}" in
          i)
              FBC_FRAGMENT="${OPTARG}" ;;
          b)
              INDEX_IMAGE="${OPTARG}" ;;
          *)
              get_unreleased_bundles_usage ;;
      esac
  done

  if [ -z "$FBC_FRAGMENT" ]; then
    echo "get_unreleased_bundles: missing keyword parameter (-i FBC_FRAGMENT)" >&2
    exit 2
  fi

  result=$(extract_differential_fbc_metadata -i "$FBC_FRAGMENT" -b "$INDEX_IMAGE" -e "unique_bundles")
  result_exit=$?

  if [[ "$result_exit" != "0" ]]; then
    exit $result_exit
  fi

  # Convert output from a json array to a newline delimited list
  echo "${result}" | jq -r '.[]'
}
# Maintaining backwards compatibility, this function just passes through to the other.
# get_unreleased_bundles was renamed for consistency
get_unreleased_bundle() {
  get_unreleased_bundles "$@"
}

# This function will be used by tekton tasks in build-definitions
# It returns a json array of unreleased related images as indicated in a FBC fragment.
# It compares the provided FBC fragment against the corresponding production index image
get_unreleased_fbc_related_images() {
  # Parse input here to return usage message if needed
  local FBC_FRAGMENT=""
  local INDEX_IMAGE="$DEFAULT_INDEX_IMAGE"
  get_unreleased_fbc_related_images_usage()
  {
    echo "
  get_unreleased_fbc_related_images -i FBC_FRAGMENT [-b INDEX_IMAGE]
  " >&2
    exit 2
  }

  local OPTIND opt
  while getopts "i:b:" opt; do
      case "${opt}" in
          i)
              FBC_FRAGMENT="${OPTARG}" ;;
          b)
              INDEX_IMAGE="${OPTARG}" ;;
          *)
              get_unreleased_fbc_related_images_usage ;;
      esac
  done

  if [ -z "$FBC_FRAGMENT" ]; then
    echo "get_unreleased_fbc_related_images: missing keyword parameter (-i FBC_FRAGMENT)" >&2
    exit 2
  fi

  result=$(extract_differential_fbc_metadata -i "$FBC_FRAGMENT" -b "$INDEX_IMAGE" -e related_images)
  result_exit=$?

  if [[ "$result_exit" != "0" ]]; then
    exit $result_exit
  fi

  # result is already a json array, so just output it directly
  echo -n "${result}"
}

# This function will be used by tekton tasks in build-definitions
# It returns a list of labels on the image
get_image_labels() {
  local image=$1

  if [ -z "$image" ]; then
    echo "get_image_labels: missing positional parameter \$1 (image pull spec)" >&2
    exit 2
  fi

  # Ensure that we don't have a tag and digest for skopeo
  image=$(get_image_registry_repository_digest "$image")

  first_arch=$(get_first_arch "${image}")
  echo "get_image_labels: First architecture found: ${first_arch}"

  local image_labels
  if ! image_labels=$(retry skopeo inspect  --override-arch="${first_arch}" --no-tags docker://"${image}"); then
    echo "get_image_labels: failed to inspect the image" >&2
    exit 1
  fi

  echo "${image_labels}" | jq -jr '.Labels // {} | to_entries[] | "\(.key)=\(.value)\n"'
}

# This function will be used by tekton tasks in build-definitions
# It returns a list of annotations on the image
# If no annotations exist, it returns an empty string
get_image_annotations() {
  local image=$1

  if [ -z "$image" ]; then
    echo "get_image_annotations: missing positional parameter \$1 (image pull spec)" >&2
    exit 2
  fi

  # Ensure that we don't have a tag and digest for skopeo
  image=$(get_image_registry_repository_digest "$image")

  local image_annotations
  if ! image_annotations=$(retry skopeo inspect --no-tags --raw docker://"${image}"); then
    echo "get_image_annotations: failed to inspect the image" >&2
    exit 1
  fi
  echo "${image_annotations}" | jq -jr 'if .annotations != null then .annotations | to_entries[] | "\(.key)=\(.value)\n" else "" end'
}

# This function will be used by tekton tasks in build-definitions
# It returns a list of relatedImages in the CSV of an operator bundle image
extract_related_images_from_bundle(){
  local image=$1

  if [ -z "$image" ]; then
    echo "extract_related_images_from_bundle: missing positional parameter \$1 (image pull spec)" >&2
    exit 2
  fi

  local bundle_render_out jq_related_images related_images
  if ! bundle_render_out=$(render_opm -t "${image}"); then
    echo "extract_related_images_from_bundle: failed to render the image ${image}" >&2
    exit 1
  fi
  # opm render on a bundle will always add the bundle. We want to make sure that
  # we strip that out.
  jq_related_images='[.relatedImages[]?.image] - ["'${image}'"] | .[]'
  related_images=$(echo "${bundle_render_out}" | tr -d '\000-\031' | jq -r "$jq_related_images")

  echo "${related_images}" | tr ' ' '\n'
}

# This function will be used by tasks in build-definitions
# It returns a map of {source: [mirror1, mirror2]} for imageDigestMirrorSet yaml
# Source and mirror strings are validated before the map is built. jq encodes the
# map so repository text cannot insert additional JSON entries.
process_image_digest_mirror_set() {
  local yaml_input="$1"
  local registry_regex='^[A-Za-z0-9._/:-]+$'
  local mirrors_json=""
  local repository=""

  if ! echo "${yaml_input}" | yq '.' &>/dev/null; then
    echo "process_image_digest_mirror_set: Invalid YAML input" >&2
    exit 2
  fi

  mirrors_json=$(yq --output-format=json '.spec.imageDigestMirrors' <<<"${yaml_input}")

  while IFS= read -r -d '' repository; do
    if [[ ! "${repository}" =~ $registry_regex ]]; then
      echo "process_image_digest_mirror_set: ERROR: Invalid image repository in ImageDigestMirrorSet. source='${repository}'." >&2
      exit 2
    fi
  done < <(jq -j '(. // [])[] | (if (.source | type) == "string" then .source else "" end), "\u0000"' <<<"${mirrors_json}")

  while IFS= read -r -d '' repository; do
    if [[ ! "${repository}" =~ $registry_regex ]]; then
      echo "process_image_digest_mirror_set: ERROR: Invalid image repository in ImageDigestMirrorSet. mirror='${repository}'." >&2
      exit 2
    fi
  done < <(jq -j '(. // [])[] | (.mirrors // [])[] | (if type == "string" then . else "" end), "\u0000"' <<<"${mirrors_json}")

  jq -c 'reduce ((. // [])[]) as $entry ({}; .[$entry.source] = ($entry.mirrors // []))' <<<"${mirrors_json}"
}

# This function will be used by tasks in build-definitions
# It replaces the image pullspec with the mirror and returns the modified pullspec
# The image should be in `<image>:<tag>`, `<image>@<digest>` or `<image>:<tag>@<digest>` format
replace_image_pullspec() {
  local image="$1"
  local mirror="$2"

  if [[ -z "$image" || -z "$mirror" ]]; then
    echo "replace_image_pullspec: Usage: replace_image_pullspec <image> <mirror>" >&2
    exit 2
  fi

  local image_regex="^([^:@]+)(:[^@]+)?(@sha256:[a-f0-9]{64})?$"
  if [[ "$image" =~ $image_regex ]]; then
    local digest=""
    if [[ "$image" =~ (@sha256:[a-f0-9]{64}) ]]; then
      digest=$(echo "$image" | sed -E 's/^.*(@sha256:[a-f0-9]{64})$/\1/')
      image=${image%%@*}
    fi

    local tag=""
    if [[ "$image" =~ (:[^@]+) ]]; then
      tag=$(echo "$image" | sed -E 's/^.*(:[^@]+).*$/\1/')
    fi

    echo "${mirror}${tag}${digest}"
  else
    echo "replace_image_pullspec: invalid pullspec format: ${image}" >&2
    exit 2
  fi
}

# This function will be used by tasks in tekton-integration-catalog
# Given the output of 'opm render $fbc_fragment' command, this function returns a package name
# If there is only one 'olm.package', it returns it's name
# If there are multiple 'olm.package' entries, it returns the one with the highest bundle version in the package’s 'defaultChannel'
get_package_from_catalog() {
  local RENDER_OUT_FBC="$1"
  local package_count
  local package_name

  if [ -z "$RENDER_OUT_FBC" ]; then
    echo "get_package_from_catalog: Missing 'opm render' output for the image" >&2
    exit 2
  fi

  # Count 'olm.package' entries in the rendered FBC output
  package_count=$(echo "$RENDER_OUT_FBC" | tr -d '\000-\031' | jq -s '[.[] | select(.schema == "olm.package")] | length')

  if [[ "$package_count" -eq 1 ]]; then
    # Return the single package name
    package_name=$(echo "$RENDER_OUT_FBC" | tr -d '\000-\031' | jq -r 'select(.schema == "olm.package") | .name')
    echo "$package_name"
  else
    # Handle multiple packages
    # Find the highest bundle version for each package based on the entries in their respective defaulChannel
    package_name=$(echo "$RENDER_OUT_FBC" | tr -d '\000-\031' | jq -r '
    reduce inputs as $obj (
      {
        packages: [],
        channels: []
      };
      if $obj.schema == "olm.package" then
        .packages += [$obj]
      elif $obj.schema == "olm.channel" then
        .channels += [$obj]
      else . end
    ) | 
    .packages[] as $pkg |
    (.channels[] | select(.package == $pkg.name and .name == $pkg.defaultChannel)) as $channel |
    ($channel.entries | map({
        name: .name,
        version: (.name | split(".") | map(try tonumber // 0))
    }) | max_by(.version)) as $highest |
    if $highest.name then $pkg.name else empty end
  ')
    echo "$package_name"
  fi
}

# This function will be used by tasks in tekton-integration-catalog
# Given the output of 'opm render $fbc_fragment' command and a package name, this function returns the defaultChannel value specified in the olm.package entry
get_channel_from_catalog() {
  local RENDER_OUT_FBC="$1"
  local PACKAGE_NAME="$2"
  local default_channel

  if [[ -z "$RENDER_OUT_FBC" || -z "$PACKAGE_NAME" ]]; then
    echo "get_channel_from_catalog: Invalid input. Usage: get_channel_from_catalog <RENDER_OUT_FBC> <PACKAGE_NAME>" >&2
    exit 2
  fi

  # Extract the defaultChannel for a given package
  default_channel=$(echo "$RENDER_OUT_FBC" | tr -d '\000-\031' | jq -r --arg PACKAGE_NAME "$PACKAGE_NAME" '
    select(.schema == "olm.package" and .name == $PACKAGE_NAME) | .defaultChannel
  ')

  # Handle case when PACKAGE_NAME is not found in RENDER_OUT_FBC
  if [[ -z "$default_channel" || "$default_channel" == "null" ]]; then
    echo "get_channel_from_catalog: Package name $PACKAGE_NAME not found in the rendered FBC" >&2
    exit 1
  fi

  echo "$default_channel"
}

# This function will be used by tasks in tekton-integration-catalog
# Given the output of 'opm render $fbc_fragment' command, a package name, and a channel name this function returns the highest bundle version
get_highest_bundle_version() {
  local RENDER_OUT_FBC="$1"
  local PACKAGE_NAME="$2"
  local CHANNEL_NAME="$3"

  # Validate input parameters
  if [[ -z "$RENDER_OUT_FBC" || -z "$PACKAGE_NAME" || -z "$CHANNEL_NAME" ]]; then
    echo "get_highest_bundle_version: Invalid input. Usage: get_highest_bundle_version <RENDER_OUT_FBC> <PACKAGE_NAME> <CHANNEL_NAME>" >&2
    exit 2
  fi

  # Extract the highest bundle version
  local highest_bundle
  highest_bundle=$(echo "$RENDER_OUT_FBC" | jq -r --arg package "$PACKAGE_NAME" --arg channel "$CHANNEL_NAME" '
    select(.schema == "olm.channel" and .package == $package and .name == $channel) |
    .entries | map({
      name: .name,
      version: (.name | split(".") | map(try tonumber // 0))
    }) | max_by(.version) | .name
  ')

  # Check if a bundle version was found
  if [[ -z "$highest_bundle" || "$highest_bundle" == "null" ]]; then
    echo "get_highest_bundle_version: No valid bundle version found for package: $PACKAGE_NAME, channel: $CHANNEL_NAME" >&2
    exit 1
  fi

  # Find the corresponding image name for the highest bundle
  local bundle_image
  bundle_image=$(echo "$RENDER_OUT_FBC" | jq -r --arg bundle "$highest_bundle" '
    select(.schema == "olm.bundle" and .name == $bundle) | .image
  ')

  # Check if an image was found
  if [[ -z "$bundle_image" || "$bundle_image" == "null" ]]; then
    echo "get_highest_bundle_version: No image found for bundle: $highest_bundle" >&2
    exit 1
  fi

  echo "$bundle_image"
}

# This function will be used by tasks in tekton-integration-catalog
# Given the output of 'opm render $bundle_image' command, this function returns the supported architectures for the bundle.
# If the architecture labels are not defined in the bundle CSV, the function defaults to returning "amd64".
# Source: https://spaces.redhat.com/spaces/CFC/pages/124105424/Delivery#Delivery-BundleImages(OperatorMetadata)
get_bundle_arches() {
  local RENDER_OUT_BUNDLE="$1"
  local arches

  # Validate input parameters
  if [[ -z "$RENDER_OUT_BUNDLE" ]]; then
    echo "get_bundle_arches: Invalid input. Usage: get_bundle_arches <RENDER_OUT_BUNDLE>" >&2
    exit 2
  fi

  arches=$(echo "$RENDER_OUT_BUNDLE" | tr -d '\000-\031' | jq -r '
    .properties[]
    | select(.type == "olm.csv.metadata")
    | (.value.labels // {})
    | to_entries[]
    | select(.value == "supported").key
    | scan("^operatorframework.io/arch.\\K.*")
  ')

  # Default to amd64 if no architectures are found
  if [[ -z "$arches" ]]; then
    arches="amd64"
  fi

  echo "$arches"
}

# This function will be used by tasks in tekton-integration-catalog
# Given the output of 'opm render $fbc_fragment, and bundle images, this function groups bundle images by package
# It returns a map in the format {"package1":["bundleImage1","bundleImage2"],"package2":["bundleImage3"]}
group_bundle_images_by_package() {
  local RENDER_OUT_FBC="$1"
  local BUNDLE_IMAGES="$2"
  local package_image_map

  # Validate input parameters
  if [[ -z "$RENDER_OUT_FBC" || -z "$BUNDLE_IMAGES" ]]; then
    echo "group_bundle_images_by_package: Invalid input. Usage: group_bundle_images_by_package <RENDER_OUT_FBC> <BUNDLE_IMAGES>" >&2
    exit 2
  fi

  # Group bundle images by package
  package_image_map=$(echo "$RENDER_OUT_FBC" | tr -d '\000-\031' | jq -cs \
    --argjson bundles "$(printf '%s\n' "${BUNDLE_IMAGES[@]}" | jq -R . | jq -s .)" \
    '[.[] | select(.schema == "olm.bundle" and (.image as $img | $bundles | index($img) != null))] |
      group_by(.package) |
      map({(.[0].package): [.[].image]}) | add')

  # Check if package_image_map is empty or null
  if [[ -z "$package_image_map" || "$package_image_map" == "null" || "$package_image_map" == "{}" ]]; then
    echo "group_bundle_images_by_package: No matching packages found for the provided bundle images." >&2
    exit 1
  fi

  echo "$package_image_map"
}

# This function will be used by tasks in tekton-integration-catalog
# Given the output of 'opm render $fbc_fragment' command, a package name, a channel name, and a bundle images list this function returns the highest bundle version from the provided BUNDLE_IMAGES list
get_highest_version_from_bundles_list() {
  local RENDER_OUT_FBC="$1"
  local PACKAGE_NAME="$2"
  local CHANNEL_NAME="$3"
  local BUNDLE_IMAGES="$4"

  # Validate input parameters
  if [[ -z "$RENDER_OUT_FBC" || -z "$PACKAGE_NAME" || -z "$CHANNEL_NAME" || -z "$BUNDLE_IMAGES" ]]; then
    echo "get_highest_version_from_bundles_list: Invalid input. Usage: get_highest_version_from_bundles_list <RENDER_OUT_FBC> <PACKAGE_NAME> <CHANNEL_NAME> <BUNDLE_IMAGES>" >&2
    exit 2
  fi

  # Extract bundle names from `olm.channel`
  local bundle_names_from_channel
  bundle_names_from_channel=$(echo "$RENDER_OUT_FBC" | jq -nc --arg PACKAGE_NAME "$PACKAGE_NAME" --arg CHANNEL_NAME "$CHANNEL_NAME" '
    [inputs | select(.schema == "olm.channel" and .package == $PACKAGE_NAME and .name == $CHANNEL_NAME)
    | .entries[].name] | unique')

  # Extract bundles from `olm.bundle` matching given BUNDLE_IMAGES list
  local valid_bundles
  valid_bundles=$(echo "$RENDER_OUT_FBC" | jq -nc --argjson bundle_names "$bundle_names_from_channel" --argjson images "$(echo "$BUNDLE_IMAGES" | jq -R -s -c 'split("\n") | map(select(length > 0))')" '
    [inputs | select(.schema == "olm.bundle" and (.name | IN($bundle_names[])) and (.image | IN($images[])))
    | { version: (.name | capture("v(?<version>[0-9]+\\.[0-9]+\\.[0-9]+(-[0-9]+)?)$").version // "0"), image: .image }]')

  # Exit if no valid bundles found
  if [[ -z "$valid_bundles" || "$valid_bundles" == "[]" ]]; then
    echo "get_highest_version_from_bundles_list: No matching bundle versions found in the provided image list." >&2
    exit 1
  fi

  # Find the highest version and its corresponding image
  local highest_image
  highest_image=$(echo "$valid_bundles" | jq -r '
    max_by(.version | split("-") | map(split(".") | map(tonumber)) | flatten) | .image')

  echo "$highest_image"
}

# This function will be used by tasks in tekton-integration-catalog
# Given the output of 'opm render $bundle_image' command, this function returns the suggested namespace for the bundle
get_bundle_suggested_namespace() {
  local RENDER_OUT_BUNDLE="$1"

  # Validate input parameters
  if [[ -z "$RENDER_OUT_BUNDLE" ]]; then
    echo "get_bundle_suggested_namespace: Invalid input. Usage: get_bundle_suggested_namespace <RENDER_OUT_BUNDLE>" >&2
    exit 2
  fi

  # Check if 'olm.csv.metadata' exists in the bundle
  local metadata_exists
  metadata_exists=$(echo "$RENDER_OUT_BUNDLE" | tr -d '\000-\031' | jq -e '
    any(.properties[]?; .type == "olm.csv.metadata")' 2>/dev/null)

  if [[ "$metadata_exists" != "true" ]]; then
    echo "get_bundle_suggested_namespace: No 'olm.csv.metadata' entry found in bundle properties" >&2
    exit 1
  fi

  local namespace
  namespace=$(echo "$RENDER_OUT_BUNDLE" | tr -d '\000-\031' | jq -r '
    .properties[]? 
    | select(.type == "olm.csv.metadata" and (.value | type == "object"))
    | .value.annotations["operatorframework.io/suggested-namespace"]')

  echo "$namespace"
}

# This function will be used by tasks in tekton-integration-catalog
# Given the output of 'opm render $bundle_image' command, this function returns the supported install modes for the bundle
get_bundle_install_modes() {
  local RENDER_OUT_BUNDLE="$1"

  # Validate input parameters
  if [[ -z "$RENDER_OUT_BUNDLE" ]]; then
    echo "get_bundle_install_modes: Invalid input. Usage: get_bundle_install_modes <RENDER_OUT_BUNDLE>" >&2
    exit 2
  fi

  # Check if 'olm.csv.metadata' exists in the bundle
  local metadata_exists
  metadata_exists=$(echo "$RENDER_OUT_BUNDLE" | tr -d '\000-\031' | jq -e '
    any(.properties[]?; .type == "olm.csv.metadata")' 2>/dev/null)

  if [[ "$metadata_exists" != "true" ]]; then
    echo "get_bundle_install_modes: No 'olm.csv.metadata' entry found in bundle properties" >&2
    exit 1
  fi

  local install_modes
  install_modes=$(echo "$RENDER_OUT_BUNDLE" | tr -d '\000-\031' | jq -r '
    .properties[]? 
    | select(.type == "olm.csv.metadata") 
    | .value.installModes[]? 
    | select(.supported == true) 
    | .type')

  # Ensure install modes are not empty
  if [[ -z "$install_modes" ]]; then
    echo "get_bundle_install_modes: No supported install modes found in bundle" >&2
    exit 1
  fi

  echo "$install_modes"
}

# This function will be used by tasks in tekton-integration-catalog
# Given the output of 'opm render $bundle_image' command, this function returns the name of the bundle
get_bundle_name() {
  local RENDER_OUT_BUNDLE="$1"

  # Validate input parameters
  if [[ -z "$RENDER_OUT_BUNDLE" ]]; then
    echo "get_bundle_name: Invalid input. Usage: get_bundle_name <RENDER_OUT_BUNDLE>" >&2
    exit 2
  fi

  local bundle_name
  bundle_name=$(echo "$RENDER_OUT_BUNDLE" | tr -d '\000-\031' | jq -r '.name')

  # Ensure the bundle name is not empty
  if [[ -z "$bundle_name" || "$bundle_name" == "null" ]]; then
    echo "get_bundle_name: No bundle name found" >&2
    exit 1
  fi

  echo "$bundle_name"
}

# Retry a given command RETRY_COUNT times, defaults to 3.
# Retry stops once the expected exit status is encountered.
# Expected exit status is given in the first positional argument.
retry() {
  local status
  local retry=0
  local -r interval=${RETRY_INTERVAL:-5}
  local -r max_retries=${RETRY_COUNT:-3}
  local expected_status
  if grep -q "^[[:digit:]]\+$" <<<"$1"; then
      expected_status=$1
      shift
  fi
  while true; do
      "$@" && break
      status=$?
      if [[ -v expected_status ]] && [[ ${status} -eq ${expected_status} ]]; then
          return ${status}
      fi
      ((retry+=1))
      if [ "${retry}" -gt "${max_retries}" ]; then
          return "${status}"
      fi
      echo "info: Retrying again in ${interval} seconds..." 1>&2
      sleep "${interval}"
  done
}

# This function will be used by tasks in tekton-integration-catalog
# Update the image digest with the 0th manifest
resolve_to_0th_manifest_digest() {
  local image_url="$1"

  # Validate input parameters
  if [[ -z "$image_url" ]]; then
    echo "resolve_to_0th_manifest_digest: Invalid input. Usage: resolve_to_0th_manifest_digest <image_url>" >&2
    exit 2
  fi

  # Get image manifests as a map of {arch:digest}
  local manifests
  manifests=$(get_image_manifests -i "$image_url")

  # Extract 0th manifest's digest
  local new_digest
  new_digest=$(echo "$manifests" | jq -r 'to_entries[0].value')

  # Remove an existing digest from the original image
  local image_no_digest
  image_no_digest=$(get_image_registry_repository_tag "$image_url")

  echo -n "${image_no_digest}@${new_digest}"
}

# This function will be used by tasks in tekton-integration-catalog
# Given an image mirror set yaml, it transforms the YAML into a single-line string where each entry is separated by \n and indentation is preserved using spaces.
serialize_image_mirrors_yaml() {
  local yaml_input="$1"

  # Validate YAML input string
  if ! echo "${yaml_input}" | yq '.' &>/dev/null; then
    echo "serialize_image_mirrors_yaml: Invalid YAML input" >&2
    return 2
  fi

  # Extract and format as escaped string
  local serialized_mirrors
  serialized_mirrors=$(yq --output-format=json '.spec.imageDigestMirrors' <<<"${yaml_input}" |
    jq -r '.[] |
      "- mirrors:\n    - " + (.mirrors | join("\n    - ")) + "\n  source: " + .source' |
    paste -sd'\n' - |
    sed ':a;N;$!ba;s/\n/\\n/g')
  
  echo "${serialized_mirrors}"
}

# This function will be used by tasks in tekton-integration-catalog
# Given a plain text file of image pull event logs and a deployment start timestamp, this function returns the images that were pulled on or after the specified timestamp.
# The input file should contain lines similar to the output of `oc get events` or `kubectl get events`, such as: '2025-06-10T08:15:52Z,Pulling image "quay.io/example/image:tag"'
# The timestamp must be in ISO 8601 format (e.g., 2025-06-10T08:15:52Z).
parse_collected_image_pulls() {
  local image_pull_events_file="$1"
  local deployment_start_time="$2"

  # Validate input parameters
  if [[ -z "$image_pull_events_file" || -z "$deployment_start_time" ]]; then
    echo "parse_collected_image_pulls: Invalid input. Usage: parse_collected_image_pulls <image_pull_events_file> <deployment_start_time>" >&2
    exit 2
  fi

  awk -v start="$deployment_start_time" -F',' '
    {
      if ($1 >= start) {
        match($2, /image "[^"]+"/, arr)
        if (arr[0] != "") {
          gsub(/image "|"/, "", arr[0])
          images[arr[0]]
        }
      }
    }
    END {
      for (img in images) {
        print img
      }
    }
  ' "$image_pull_events_file" | sort
}

# This function will be used by tasks in tekton-integration-catalog
# Given a scorecard config yaml, this function extracts unique image references defined under .stages[].tests[].image.
# It returns a sorted list of these unique image references, one per line.
collect_scorecard_config_images() {
  local yaml_input="$1"
  local images=()

  if ! echo "${yaml_input}" | yq '.' &>/dev/null; then
    echo "collect_scorecard_config_images: Invalid YAML input" >&2
    return 2
  fi

  local stage_count
  stage_count=$(echo "$yaml_input" | yq -r '.stages | length' 2>/dev/null)

  # Return early if no stages key or empty
  if [[ -z "$stage_count" || "$stage_count" == "null" || "$stage_count" -eq 0 ]]; then
    return 0
  fi

  for (( i=0; i<stage_count; i++ )); do
    local test_count
    test_count=$(echo "$yaml_input" | yq -r ".stages[$i].tests | length" 2>/dev/null)

    if [[ -z "$test_count" || "$test_count" == "null" || "$test_count" -eq 0 ]]; then
      continue
    fi

    for (( j=0; j<test_count; j++ )); do
      local image
      image=$(echo "$yaml_input" | yq -r ".stages[$i].tests[$j].image")

      if [[ -n "$image" && "$image" != "null" ]]; then
        images+=("$image")
      fi
    done
  done

  if (( ${#images[@]} > 0 )); then
    printf "%s\n" "${images[@]}" | sort -u
  fi
}

# This function will be used by tasks in tekton-integration-catalog
# Given a Pyxis URL, HTTP method, GraphQL query and variables for Pyxis API, this function handles pagination.
# It repeatedly calls the Pyxis GraphQL endpoint, fetching all pages of results, aggregating them into a single list of JSON rows.
handle_pyxis_response_pages() {
  local pyxis_url="$1"      # e.g., "https://catalog.redhat.com/api/containers/graphql/"
  local http_method="$2"    # e.g., "POST"
  local query="$3"          # e.g., the raw GraphQL query string
  local variables_json="$4" # e.g., '{"repo":"rhel7/rsyslog","registry":"registry.access.redhat.com","page":0}'

  local PAGE=0
  local ALL_ROWS=()
  local results_size=0
  local total=0
  local page_size=500

  while :; do
    local request_payload
    request_payload=$(jq -n \
      --arg query "$query" \
      --argjson variables "$(echo "$variables_json" | jq --argjson page "$PAGE" '. + {page: $page}')" \
      '{ query: $query, variables: $variables }'
    )

    local RESPONSE
    RESPONSE=$(curl -s -X "$http_method" "$pyxis_url" \
      -H "Content-Type: application/json" \
      --data-raw "$request_payload")

    local ERRORS
    ERRORS=$(echo "$RESPONSE" | jq -r '.errors // empty')
    if [[ -n "$ERRORS" && "$ERRORS" != "null" ]]; then
      echo "{\"data\":[],\"errors\":$ERRORS}"
      return 1
    fi

    total=$(echo "$RESPONSE" | jq -r '.data.results.total // 0')
    page_size=$(echo "$RESPONSE" | jq -r '.data.results.page_size // 500')

    mapfile -t PAGE_ROWS < <(echo "$RESPONSE" | jq -c '.data.results.data[]?')

    ALL_ROWS+=("${PAGE_ROWS[@]}")

    results_size=$((results_size + ${#PAGE_ROWS[@]}))

    # Stop if we've collected all results, or if the current page returned fewer rows than page_size
    if [[ "$results_size" -ge "$total" || ${#PAGE_ROWS[@]} -lt $page_size ]]; then
      break
    fi

    ((PAGE++))
  done

  # Output all collected rows (one JSON object per line)
  printf '%s\n' "${ALL_ROWS[@]}"
}

# This function will be used by tasks in tekton-integration-catalog
# Given a registry, repository, image digest, and a list of uncompressed layer digests, it queries the Pyxis GraphQL API to determine if a container image is published and certified.
# It handles pagination, tries to match first by exact docker_image_digest, and falls back to matching by the uncompressed layer digests if needed.
# It outputs a JSON object: { "certified":"<true/false/Not found>", "published":"<true/false/Not found>" }
get_image_published_and_certified_status() {
  local registry="$1"
  local repo="$2"
  local digest="$3"
  shift 3
  local layerDigestList=("$@")

  if [[ -z "$registry" || -z "$repo" || -z "$digest" || ${#layerDigestList[@]} -eq 0 ]]; then
    echo "get_image_published_and_certified_status: Invalid input. Usage: get_image_published_and_certified_status <registry> <repo> <digest> <layerDigestList>" >&2
    exit 2
  fi

  local query_string="
  query ImagePublishedAndCertifiedStatus(
    \$repo: String!
    \$registry: String!
    \$page: Int!
  ) {
    results: find_images(
      page_size: 500
      page: \$page
      filter: {
        and: [
          { repositories: { repository: { eq: \$repo } } }
          { repositories: { registry: { eq: \$registry } } }
        ]
      }
    ) {
      page
      page_size
      error { status detail }
      total
      data {
        repositories { repository registry published }
        parsed_data { uncompressed_layer_sizes { layer_id } }
        docker_image_digest
        certified
      }
    }
  }"

  local variables_json
  variables_json=$(jq -nc \
  --arg repo "$repo" \
  --arg registry "$registry" \
  '{ repo: $repo, registry: $registry, page: 0 }')

  local url="https://catalog.redhat.com/api/containers/graphql/"
  local http_method="POST"

  mapfile -t RESULTS < <(handle_pyxis_response_pages "$url" "$http_method" "$query_string" "$variables_json")

  local CERTIFIED="Not found"
  local PUBLISHED="Not found"

  # Check for empty results and log
  if [ "${#RESULTS[@]}" -eq 0 ]; then
    jq -nc --arg certified "Not found" --arg published "Not found" \
      '{ certified: $certified, published: $published }'
    return 0
  fi

  # Check by digest match first
  for row in "${RESULTS[@]}"; do
    local rec_digest
    rec_digest=$(echo "$row" | jq -r '.docker_image_digest')
    if [ "$rec_digest" == "$digest" ]; then
      CERTIFIED=$(echo "$row" | jq -r '.certified')
      for repo_item in $(echo "$row" | jq -c '.repositories[]'); do
        local reg
        reg=$(echo "$repo_item" | jq -r '.registry')
        local rep
        rep=$(echo "$repo_item" | jq -r '.repository')
        if [ "$reg" == "$registry" ] && [ "$rep" == "$repo" ]; then
          PUBLISHED=$(echo "$repo_item" | jq -r '.published')
          break
        fi
      done
    fi
  done

  # Check by uncompressed layer IDs if not found yet
  if [ "$CERTIFIED" == "Not found" ] || [ "$PUBLISHED" == "Not found" ]; then
    for row in "${RESULTS[@]}"; do
      mapfile -t ulids < <(echo "$row" | jq -r '.parsed_data.uncompressed_layer_sizes[].layer_id')
      
      # Turn arrays into strings with sorted elements
      local ulids_sorted
      local layerDigestList_sorted
      ulids_sorted=$(printf "%s\n" "${ulids[@]}" | sort | tr '\n' ' ')
      layerDigestList_sorted=$(printf "%s\n" "${layerDigestList[@]}" | sort | tr '\n' ' ')

      if [ "$ulids_sorted" == "$layerDigestList_sorted" ]; then
        CERTIFIED=$(echo "$row" | jq -r '.certified')
        for repo_item in $(echo "$row" | jq -c '.repositories[]'); do
          local reg
          reg=$(echo "$repo_item" | jq -r '.registry')
          local rep
          rep=$(echo "$repo_item" | jq -r '.repository')
          if [ "$reg" == "$registry" ] && [ "$rep" == "$repo" ]; then
            PUBLISHED=$(echo "$repo_item" | jq -r '.published')
            break
          fi
        done
      fi
    done
  fi

  jq -nc --arg certified "$CERTIFIED" --arg published "$PUBLISHED" \
    '{ certified: $certified, published: $published }'
}

# This function will be used by tasks in tekton-integration-catalog
# Given container image, the function returns a list of uncompressed layer digests, one per line.
#
# 1. Use skopeo to copy the image to a local OCI layout.
# The structure looks something like this:
#
# $ tree image-under-test/
# image-under-test/
# ├── blobs
# │   └── sha256
# │       ├── dfda741a47851931ae3cade52f8cb5ecb77c00f5b5c95c02d59184d8364a4ef2
# │       ├── ae9d4215ca7ef264f30c90c30f8f2edecec11d8185ab054cbb0d00c96db57167
# │       ├── 43b36f43b4e054a7838cf4288fc9aa8abcbb8c70ba11deccfa47ae32ef098603
# ├── index.json
# └── oci-layout
#
# 2. Parse index.json to get the image index digest.
# 3. Read the image index blob to get the manifest digest.
# 4. Read the manifest blob to extract uncompressed layer digests.
get_uncompressed_layer_digests() {
  local pull_spec="$1"
  local tmp_dir oci_dir index_json image_index_digest image_index_file image_manifest_digest image_manifest_file

  if [[ -z "$pull_spec" ]]; then
    echo "get_uncompressed_layer_digests: Invalid input. Usage: get_uncompressed_layer_digests <pull_spec>" >&2
    exit 2
  fi

  tmp_dir="$(mktemp -d)"
  oci_dir="${tmp_dir}/image-under-test-$(uuidgen)"

  if ! retry skopeo copy "docker://${pull_spec}" "oci:${oci_dir}"; then
    echo "get_uncompressed_layer_digests: Error running skopeo copy" >&2
    rm -rf "${tmp_dir}"
    exit 1
  fi

  index_json="${oci_dir}/index.json"
  if [[ ! -f "${index_json}" ]]; then
    echo "get_uncompressed_layer_digests: index.json not found at ${index_json}" >&2
    rm -rf "${tmp_dir}"
    exit 1
  fi

  image_index_digest=$(jq -r '.manifests[0].digest' "${index_json}")
  if [[ -z "${image_index_digest}" || "${image_index_digest}" == "null" ]]; then
    echo "get_uncompressed_layer_digests: Failed to parse image index digest from ${index_json}" >&2
    rm -rf "${tmp_dir}"
    exit 1
  fi

  image_index_file="${oci_dir}/blobs/sha256/$(echo "${image_index_digest}" | cut -d':' -f2)"
  if [[ ! -f "${image_index_file}" ]]; then
    echo "get_uncompressed_layer_digests: Image index blob not found: ${image_index_file}" >&2
    rm -rf "${tmp_dir}"
    exit 1
  fi

  image_manifest_digest=$(jq -r '.config.digest' "${image_index_file}")
  if [[ -z "${image_manifest_digest}" || "${image_manifest_digest}" == "null" ]]; then
    echo "get_uncompressed_layer_digests: Failed to parse image manifest digest from ${image_index_file}" >&2
    rm -rf "${tmp_dir}"
    exit 1
  fi

  image_manifest_file="${oci_dir}/blobs/sha256/$(echo "${image_manifest_digest}" | cut -d':' -f2)"
  if [[ ! -f "${image_manifest_file}" ]]; then
    echo "get_uncompressed_layer_digests: Image manifest blob not found: ${image_manifest_file}" >&2
    rm -rf "${tmp_dir}"
    exit 1
  fi

  if ! jq -r '.rootfs.diff_ids[]' "${image_manifest_file}"; then
    echo "get_uncompressed_layer_digests: Failed to parse diff_ids from manifest ${image_manifest_file}" >&2
    rm -rf "${tmp_dir}"
    exit 1
  fi

  rm -rf "${tmp_dir}"
}


# This function will be used by tasks in build-definitions
# It replaces the image pullspec mirror found in catalog.json by source defined in imageDigestMirrorSet file
# It tries to find mirrors in catalog file and replace it by source in case of match
# It accepts two argument path to imageDigestMirrorSet YAML file and path to catalog.json file
replace_mirror_pullspec_with_source() {
  local idms_file="$1"
  local catalog_file="$2"

  # Validate input arguments
  if [[ $# -ne 2 ]]; then
      echo "replace_mirror_pullspec_with_source: Usage: replace_mirror_pullspec_with_source <path_to_idms_yaml_file> <path_to_catalog_json_file>" >&2
      exit 1
  fi

  # Check file existence
  if [[ ! -f "$catalog_file" ]]; then
      echo "replace_mirror_pullspec_with_source: Catalog file not found at: ${catalog_file}" >&2
      exit 1
  fi

  # Create temporary files
  idms_map_tmp_file="$(mktemp)"
  input_catalog_file="$(mktemp)"
  trap 'rm -f "$idms_map_tmp_file" "$input_catalog_file"' EXIT

  # Process mirror mapping
  if [[ -f "${idms_file}" ]]; then
    echo "replace_mirror_pullspec_with_source: Processing ImageDigestMirrorSet from ${idms_file}..."
    mirror_set_yaml=$(cat "${idms_file}")
    process_image_digest_mirror_set "${mirror_set_yaml}" > "$idms_map_tmp_file"

    if ! jq -e . "$idms_map_tmp_file" > /dev/null 2>&1; then
      echo "replace_mirror_pullspec_with_source: The 'process_image_digest_mirror_set' function did not generate valid JSON." >&2
      cat "$idms_map_tmp_file" >&2
      exit 1
    fi
    echo "replace_mirror_pullspec_with_source: ImageDigestMirrorSet was processed successfully."
  else
    echo "replace_mirror_pullspec_with_source: ImageDigestMirrorSet file not found at: ${idms_file}."
    echo "replace_mirror_pullspec_with_source: Skipping replacement."
    exit 0
  fi

  idms_mapping_json=$(cat "$idms_map_tmp_file")
  echo "replace_mirror_pullspec_with_source: Starting direct replacement process"

  # Create a working copy of the catalog
  cp "$catalog_file" "$input_catalog_file"

  # Original ImageDigestMirrorSet strings are validated before this map is built.
  # Reject any encoded value that is still outside the repository pattern, then
  # escape '.' in the mirror so the pattern matches the repository literally.
  local registry_regex='^[A-Za-z0-9._/:-]+$'
  local source_repository=""
  local mirror_repository=""
  local sed_mirror=""

  # Loop over sources and their mirrors from IDMS
  while IFS=$'\t' read -r source_repository mirror_repository; do
    # Skip empty lines that might result from jq processing
    if [[ -z "$source_repository" || -z "$mirror_repository" ]]; then
      continue
    fi

    if [[ ! "$source_repository" =~ $registry_regex || ! "$mirror_repository" =~ $registry_regex ]]; then
      echo "replace_mirror_pullspec_with_source: ERROR: Invalid image repository in ImageDigestMirrorSet. source='${source_repository}' mirror='${mirror_repository}'." >&2
      exit 2
    fi

    # '.' is special in the pattern. In the replacement it is already literal.
    sed_mirror="${mirror_repository//./\\.}"

    # Sed is run for each mirror-source pair on the entire file.
    #
    # Pattern explained:
    # s|...|...|g          - Substitute command with '|' as delimiter.
    # ${sed_mirror}        - Matches the literal mirror repository string.
    # ([/:@][^"', ]*)      - This is the capture group (\1):
    #   [/:@]              - Matches the separator: a colon ':' for a tag or an '@' for a digest,
    #                                               or a '/' for a namespace or registry separator.
    #   [^"', ]*           - Matches everything after the separator until a quote, comma, or space.
    # ${source_repository}\1 - The replacement: the source repository followed by the captured tag/digest.
    if ! sed -i -E "s|${sed_mirror}([/:@][^\"', ]*)|${source_repository}\1|g" "$input_catalog_file"; then
      echo "replace_mirror_pullspec_with_source: ERROR: Replacement failed for mirror '${mirror_repository}'." >&2
      exit 1
    fi
  done < <(echo "$idms_mapping_json" | jq -r 'to_entries[] | .key as $source | .value[] | "\($source)\t\(.)"')

  # Replace the original file with the file we actually modified.
  mv "$input_catalog_file" "$catalog_file"
  chmod +r "$catalog_file"

  echo "replace_mirror_pullspec_with_source: Replacement process completed. ${catalog_file} has been updated."
}

# This function is intended to be used by build-definitions tasks.
# The first arg accepts the output of get_image_registry_and_repository().
# The second arg accepts the output of process_image_digest_mirror_set().
# It returns a list of mirrors defined for REG_AND_REPO within the ImageDigestMirrorSet.
# It will match <registry/namespace/repository> or <registry/namespace> or just <registry>.
get_image_mirror_list() {
  local REG_AND_REPO="$1"
  local IMAGE_MIRROR_MAP="$2"

  # Validate input parameters
  if [[ -z "${REG_AND_REPO}" || -z "${IMAGE_MIRROR_MAP}" ]]; then
    echo "get_image_mirror_list: Invalid input. Usage: get_image_mirror_list <REG_AND_REPO> <IMAGE_MIRROR_MAP>" >&2
    exit 2
  fi

  # Parse registry, optional namespace(s), and repository
  local parts_list=()
  local namespace=""
  IFS='/' read -r -a parts_list <<< "${REG_AND_REPO}"
  local reg=${parts_list[0]}
  local repo=${parts_list[-1]}
  unset 'parts_list[0]'
  unset 'parts_list[-1]'
  parts_list=("${parts_list[@]}")
  namespace=$(IFS=/ ; echo "${parts_list[*]}")

  if [[ -z "${reg}" || -z "${repo}" ]]; then
    echo "get_image_mirror_list: Unable to parse registry or repository from ${REG_AND_REPO}"
    exit 1
  fi

  # Try matching entire REG_AND_REPO string
  local mirrors=()
  mapfile -t mirrors < <(echo "${IMAGE_MIRROR_MAP}" | jq -r --arg source "${REG_AND_REPO}" \
    'to_entries | .[] | select(.key == $source) | .value[]'
  )

  # Try matching reg/namespace, if there is a namespace
  if [[ ${#mirrors[@]} -eq 0 && -n "${namespace}" ]]; then
    local reg_ns_mirrors=()
    mapfile -t reg_ns_mirrors < <(echo "${IMAGE_MIRROR_MAP}" | jq -r --arg source "${reg}/${namespace}" \
      'to_entries | .[] | select(.key == $source) | .value[]'
    )
    if [[ ${#reg_ns_mirrors[@]} -gt 0 ]]; then
      for mirror in "${reg_ns_mirrors[@]}"; do
        mirrors+=("${mirror}/${repo}")
      done
    fi
  fi

  # If still no mirrors found, try matching just the registry
  if [[ ${#mirrors[@]} -eq 0 ]]; then
    local reg_mirrors=()
    mapfile -t reg_mirrors < <(echo "${IMAGE_MIRROR_MAP}" | jq -r --arg source "${reg}" \
      'to_entries | .[] | select(.key == $source) | .value[]'
    )
    if [[ ${#reg_mirrors[@]} -gt 0 ]]; then
      local nsrepo="${repo}"
      if [[ -n "${namespace}" ]]; then
        nsrepo="${namespace}/${repo}"
      fi
      for mirror in "${reg_mirrors[@]}"; do
        mirrors+=("${mirror}/${nsrepo}")
      done
    fi
  fi

  printf "%s\n" "${mirrors[@]}" | sort -u
}

# Fetch first architecture for the image
get_first_arch() {
  local image="$1"
  local first_arch=""
  local output=""
  local raw_output=""

  # Attempt to extract architecture from a Manifest List
  if raw_output=$(retry skopeo inspect --raw "docker://${image}" 2>/dev/null); then
    first_arch=$(echo "$raw_output" | jq -r '.manifests[0].platform.architecture // empty')
  fi

  if [[ -z "${first_arch}" || "${first_arch}" == "null" ]]; then

    # Fallback if the image is a Single-arch Manifest
    if output=$(retry skopeo inspect --no-tags "docker://${image}" 2>/dev/null); then
       first_arch=$(echo "$output" | jq -r '.Architecture // empty')
    else
       echo "get_first_arch: Error fetching manifest for ${image}" >&2
       exit 1
    fi
  fi

  if [[ -z "$first_arch" || "$first_arch" == "null" ]]; then
    echo "get_first_arch: No architecture found for ${image}" >&2
    exit 1
  fi

  echo "$first_arch"
}

# Fetch ACS output from image scan
parse_acs_output(){
  local output_data=$1
  data=$(jq '.' < "$output_data")
  if [[ -e "$output_data" && -n "$data" ]]; then
    # Create temporary file
    output_tmp_file="$(mktemp)"
    jq -s -f parsers/parse_to_cve_oriented_output.jq "$output_data" > "$output_tmp_file"
    cat "$output_tmp_file"
  else
    echo "output not found or empty" >&2
    exit 1
  fi
}

# Filter ACS output from image scan to get RHSAs
parse_acs_to_rhsa_output(){
  local output_data=$1
  data=$(jq '.' < "$output_data")
  if [[ -e "$output_data" && -n "$data" ]]; then
    # Create temporary file
    output_tmp_file="$(mktemp)"
    jq -f parsers/parse_acs_to_rhsa.jq "$output_data" > "$output_tmp_file"
    cat "$output_tmp_file"
  else
    echo "output not found or empty" >&2
    exit 1
  fi
}

# Convert raw picklescan stdout to a JSON string suitable for conftest/rego input.
# Usage: parse_picklescan_output "$PICKLESCAN_OUTPUT"
# Produces: {"infected_files": {...}, "summary": {"scanned_files": N, "infected_files": N, "dangerous_globals": N}}
parse_picklescan_output() {
  local scan_output="$1"
  local marker="----------- SCAN SUMMARY -----------"

  local hits_section summary_section
  hits_section=$(printf '%s\n' "$scan_output" | awk "/${marker}/{exit} 1")
  summary_section=$(printf '%s\n' "$scan_output" | awk "f; /${marker}/{f=1}")

  local infected_files_json
  infected_files_json=$(printf '%s\n' "$hits_section" | \
    { grep ' FOUND$' || [[ $? -eq 1 ]]; } | \
    jq -Rs '
      [ split("\n")[] | select(length > 0) |
        . as $line |
        ($line | index(": ")) as $i |
        { ($line[:$i]): ($line[$i+2:]) }
      ] | add // {}
    ')

  local summary_json
  summary_json=$(printf '%s\n' "$summary_section" | \
    { grep -E '^[[:space:]]*[A-Za-z ]+:[[:space:]]*[0-9]+[[:space:]]*$' || [[ $? -eq 1 ]]; } | \
    jq -Rs '
      [ split("\n")[] | select(length > 0) |
        split(": ") |
        { (.[0] | ltrimstr(" ") | rtrimstr(" ") | ascii_downcase | gsub(" "; "_")):
          (.[1] | ltrimstr(" ") | rtrimstr(" ") | tonumber) }
      ] | add // {}
    ')

  jq -cn \
    --argjson infected_files "$infected_files_json" \
    --argjson summary "$summary_json" \
    '{infected_files: $infected_files, summary: $summary}'
}

# Write a per-image JSON fragment for the FIPS scan report.
# Args: output_file, image, result (SUCCESS|FAILURE|WARNING|ERROR), [csv_file], [error_msg]
# csv_file is the check-payload CSV output; parsed for FAILURE/WARNING results, ignored otherwise.
# ERROR entries include an "error" field with the failure reason.
# FAILURE/WARNING entries include a "findings" array when the CSV contains findings.
#
# Example outputs:
#   {"image":"quay.io/...@sha256:abc","result":"FAILURE","findings":[{"rpm":"openssl-libs","binary":"/usr/lib64/libcrypto.so.3","message":"operating system is not FIPS certified"}]}
#   {"image":"quay.io/...@sha256:abc","result":"SUCCESS"}
#   {"image":"quay.io/...@sha256:abc","result":"ERROR","error":"Could not inspect image for labels"}
make_fips_per_image_result() {
  local output_file="${1}"
  local image="${2}"
  local result="${3}"
  local csv_file="${4:-}"
  local error_msg="${5:-}"

  if [ -z "${output_file}" ]; then
    echo "make_fips_per_image_result: Missing parameter: output_file" >&2
    return 2
  fi
  if [ -z "${image}" ]; then
    echo "make_fips_per_image_result: Missing parameter: image" >&2
    return 2
  fi
  case "${result}" in
    SUCCESS|FAILURE|WARNING|ERROR) ;;
    *)
      echo "make_fips_per_image_result: Invalid value for result: '${result}' (expected SUCCESS|FAILURE|WARNING|ERROR)" >&2
      return 2
      ;;
  esac

  # Python is used instead of jq because jq has no native CSV parser and
  # check-payload output uses RFC 4180 quoting with embedded commas in status strings.
  if ! python3 -I -c '
import csv, json, sys

output_file, image, result, csv_file, error_msg = sys.argv[1:6]

findings = []
if result in ("FAILURE", "WARNING") and csv_file:
    hdr = None
    with open(csv_file, newline="") as f:
        for rec in csv.reader(f):
            if not rec:
                continue
            if rec[0].lstrip().startswith("----"):
                hdr = None
                continue
            if all(not c.strip() for c in rec):
                continue
            if "Status" in (c.strip() for c in rec):
                hdr = [c.strip() for c in rec]
                continue
            if hdr is None:
                continue
            cells = dict(zip(hdr, (c.strip() for c in rec)))
            out = {}
            for key, col in (("rpm", "RPM Name"),
                             ("binary", "Executable Name"),
                             ("message", "Status")):
                if cells.get(col):
                    out[key] = cells[col]
            if out:
                findings.append(out)

obj = {"image": image, "result": result}
if result == "ERROR" and error_msg:
    obj["error"] = error_msg
elif result in ("FAILURE", "WARNING") and findings:
    obj["findings"] = findings

with open(output_file, "w") as f:
    json.dump(obj, f, separators=(",", ":"))
' "${output_file}" "${image}" "${result}" "${csv_file}" "${error_msg}"; then
    echo "make_fips_per_image_result: Failed to write FIPS result for ${image}" >&2
    return 1
  fi
}

# Assemble a complete FIPS scan report from per-image JSON fragments.
# Args: output_file, fragments_dir, total, successes, failures, warnings, errors
# fragments_dir contains fragment-*.json files written by make_fips_per_image_result.
# bundle_image_map_file is a JSON file mapping bundle CSV name to list of image pullspecs.
# Summary counters are caller-managed and not validated against the fragment files.
write_fips_report() {
  local output_file="${1}"
  local fragments_dir="${2}"
  local total="${3}"
  local successes="${4}"
  local failures="${5}"
  local warnings="${6}"
  local errors="${7}"
  local bundle_image_map_file="${8}"

  if [ -z "${output_file}" ]; then
    echo "write_fips_report: Missing parameter: output_file" >&2
    return 2
  fi
  if [ -z "${fragments_dir}" ]; then
    echo "write_fips_report: Missing parameter: fragments_dir" >&2
    return 2
  fi
  if [ -z "${bundle_image_map_file}" ]; then
    echo "write_fips_report: Missing parameter: bundle_image_map_file" >&2
    return 2
  fi

  # Python is used for consistency with make_fips_per_image_result and to handle
  # JSON assembly with timestamp generation.
  if ! python3 -I -c '
import glob, json, sys
from datetime import datetime, timezone

output_file, fragments_dir = sys.argv[1], sys.argv[2]
total, successes, failures, warnings, errors = (int(x) for x in sys.argv[3:8])
bundle_image_map_file = sys.argv[8]

image_results = {}
for f in sorted(glob.glob(fragments_dir + "/fragment-*.json")):
    with open(f) as fh:
        item = json.load(fh)
        image_results[item["image"]] = item

with open(bundle_image_map_file) as fh:
    bundle_map = json.load(fh)

report = {
    "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "summary": {
        "total": total,
        "successes": successes,
        "failures": failures,
        "warnings": warnings,
        "errors": errors,
    },
    "bundles": [
        {
            "bundle": name,
            "images": [image_results[img] for img in images if img in image_results],
        }
        for name, images in bundle_map.items()
    ],
}
with open(output_file, "w") as fh:
    json.dump(report, fh, separators=(",", ":"))
' "${output_file}" "${fragments_dir}" "${total}" "${successes}" "${failures}" "${warnings}" "${errors}" "${bundle_image_map_file}"; then
    echo "write_fips_report: Failed to write FIPS report to ${output_file}" >&2
    return 1
  fi
}
