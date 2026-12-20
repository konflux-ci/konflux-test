## AGENTS.md

This is the Konflux-test repository for building the image of the same name. The main purpose of this image is to store resources used in Konflux CI Tekton tasks and pipelines such as tools, `conftest` policies and bash utility functions.

## Technology Stack

- **Language**: Rego, bash
- **Pipeline engine**: Tekton PipelineRuns
- **Testing**: Tekton integration pipelines and GitHub actions
- **Build**: Dockerfile, Tekton build pipelines

## Repository Structure

```
policies/              # OPA/conftest policies written in Rego that are used in Konflux Tekton tasks for validating formatted outputs
test/                  # Bash utility functions which are used in Tekton steps along with associated test files
parsers/               # JQ parsers for transforming JSON outputs
python/                # Standalone Python utilities which are copied onto $PATH in the image
unittests/             # OPA Rego unit tests for policies contained in the policies/ directory
unittests_bash/        # Bats-powered unit tests for bash utility functions contained in the test/ directory
unittests_python/      # Pytest unit tests for the scripts contained in the python/ directory
.tekton/               # Tekton build PipelineRuns which create Tekton bundle images
integration-tests/     # Tekton integration test PipelineRuns for validating the image's functionality
rpms.*                 # Contain packages that are built hermetically with their corresponding location
hack/                  # Various scripts that are used during the CI runs
```

## Architecture

### Conftest Policies
The most important part of this repository is the collection of OPA Rego policies in the `policies/` directory which are meant to be executed by the `conftest` utility. These policies are meant to validate structured outputs from different checks which are executed as part of the Tekton tasks mainly located in the [konflux-test-tasks](https://github.com/konflux-ci/konflux-test-tasks/),  [konflux-operator-tasks](https://github.com/konflux-ci/konflux-operator-tasks) and [konflux-sast-tasks](https://github.com/konflux-ci/konflux-sast-tasks) repositories.

### Bash utility functions
The Bash utility functions in the `test/` directory are meant to be used in the Tekton task steps in order to support the Konflux CI Tekton task logic. These functions are meant to reduce the size and complexity of the scripts embedded within the Task steps, while being more directly testable by the Bats unit tests in the `unittests_bash/` directory.

### Parser invocation paths
Parser files in `parsers/` are referenced two ways:
- **Relative paths** (`parsers/<name>.jq`) in `test/utils.sh` functions — these run from the repo root in BATS tests, CI, and Tekton workspaces
- **Absolute paths** (`/<name>.jq`) in Tekton task step scripts — the Dockerfile copies parsers to the container root for this purpose

Both paths are intentional. New parser functions in `test/utils.sh` should use the relative `parsers/` prefix, matching the existing `parse_acs_output` convention.

### Python utilities
Scripts in `python/` are standalone executables, not an installed package. The Dockerfile copies each one to `/usr/local/bin/`, so Tekton task steps invoke them by bare name. Their third-party imports must be satisfied by RPMs declared in `rpms.in.yaml`, since the hermetic build cannot `pip install` from the network. The tests in `unittests_python/` import them through `unittests_python/conftest.py`, which puts `python/` on `sys.path`.

### Image-hosted utilities
The `konflux-test` image also contains additional utilities (binaries, scripts, etc.) which are required by the Konflux CI Tekton tasks. See the `Dockerfile` for more details on them.

## Build Constraints

This image is built hermetically via Tekton pipelines using Cachi2 for dependency prefetch. **No network access is available during `docker build`.** All dependencies must be declared and prefetched before the build starts.

### RPM packages
All RPM packages must be declared in `rpms.in.yaml` with their repository source listed under `contentOrigin.repofiles`. Cachi2 prefetches them before the build; `dnf install` in the Dockerfile runs offline against the prefetched content. To add a new RPM package, add it to the `packages` list in `rpms.in.yaml` and ensure its source repository is listed. Do not add repositories or packages that are not declared in this file.

### Binary artifacts
External binaries, tools, and archives must be declared in `artifacts.lock.yaml` with a `download_url`, a `checksum` (SHA-256), and a `filename`. Cachi2 prefetches these artifacts and makes them available at `/cachi2/output/deps/generic/` during the build. Multi-architecture images require separate entries for each architecture (e.g., `amd64` and `arm64` variants).

### Dockerfile rules
- **No network access**: Do not use `curl`, `wget`, `git clone`, or any command that fetches resources from the network in `RUN` instructions. All external resources must be prefetched via `artifacts.lock.yaml` or `rpms.in.yaml`.
- **No `--nogpgcheck`**: Do not add `--nogpgcheck` to `dnf` commands. GPG keys must come from the base image or be prefetched via `artifacts.lock.yaml`.
- **Prefetched artifacts path**: Reference prefetched binaries and archives using the `${PATH_TO_ART}` build arg (set to `/cachi2/output/deps/generic`).
- **Multi-arch support**: Use the `TARGETARCH` build arg to select architecture-specific binaries. Provide both `amd64` and `arm64` variants in `artifacts.lock.yaml`.

## Development Guidelines

- See `CONTRIBUTING.md` for overall guidelines for making contributions to this repository.
- **Git**: conventional commits with Jira ticket as scope — `type(issue-id): description` (e.g. `feat(STONEINTG-1519): create PR group snapshots from ComponentGroups`)
    - The `main` branch is read only, never push there directly, a new feature branch must be created instead
    - Pull requests are used to propose changes to the `main` branch
- Don't change whitespaces or newlines in the existing unrelated code and never add whitespaces or tabs to empty lines
- Don't remove unrelated code and don't change files when/where modifications are not needed
- Don't add trailing newlines at the end of file, last newline character is at the end of code
- Make sure that the OPA Rego policies are covered by unit tests in the `unittests` directory
- Make sure that the bash functions are covered by unit tests in the `unittests_bash` directory
- Make sure that the Python scripts are covered by unit tests in the `unittests_python` directory
- Make sure that the Dockerfile is well-formatted and does not include unnecessary layers
