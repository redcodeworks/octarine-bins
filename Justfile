# Local helpers; CI calls the same recipes (build, layout), so a failure reproduces here.
# BUILD_ARGS adds podman build arguments (CI: --cache-from/--cache-to). PODMAN overrides the podman command (for example `PODMAN="podman --root /scratch/root --runroot /scratch/run --storage-driver overlay"`).

[private]
default:
    @just --list

# Check Just syntax
check:
    just --unstable --fmt --check -f Justfile

# The pinned builder of src/builder.env (a digest-pinned Fedora; a build without one fails)
[private]
builder:
    #!/usr/bin/env bash
    set -euo pipefail
    builder=$(sed -n 's/^BUILDER=//p' src/builder.env)
    [[ "${builder}" =~ ^registry\.fedoraproject\.org/fedora:[0-9]+@sha256:[0-9a-f]{64}$ ]] || { echo "::error::src/builder.env has no digest-pinned BUILDER" >&2; exit 1; }
    echo "${builder}"

# Build an image in ONE podman build: dir is src (octarine-bins). Every component in its own stage; a failing stage fails the build and nothing is tagged. CI builds the stages on separate runners instead (component, assemble)
build image="octarine-bins:dev" version="dev" revision="unknown" dir="src":
    #!/usr/bin/env bash
    set -euo pipefail
    builder=$(just builder)
    # --jobs 4: the four component stages are independent and build at the same time; --timestamp 0 fixes file times and "created" (the same flag as component and assemble, so both routes give the same layers)
    ${PODMAN:-podman} build --jobs 4 --timestamp 0 ${BUILD_ARGS:-} \
        --build-arg "BUILDER=${builder}" \
        --tag "{{ image }}" \
        --file {{ dir }}/Containerfile {{ dir }}
    # the stamp (version, revision, created labels) is a separate no-cache step, so a cache-served build is stamped too (stamp_image.py)
    uv run --frozen --no-dev python -I .github/scripts/20-build/stamp_image.py "{{ image }}" "{{ version }}" "{{ revision }}"

# Build ONE component stage (scx, extest, ghostty) on the pinned builder and write its /out tree as <artifacts>/<component>.tar (sorted, owner 0, mtime 0). CI runs this once per component on separate runners
component name artifacts dir="src":
    #!/usr/bin/env bash
    set -euo pipefail
    podman=${PODMAN:-podman}
    grep -qx "{{ name }}" <(sed -e '/^[[:space:]]*#/d' -e 's/[[:space:]].*//' {{ dir }}/components.tsv) || { echo "{{ name }} is not in {{ dir }}/components.tsv" >&2; exit 1; }
    builder=$(just builder)
    tag="octarine-bins-stage-{{ name }}:dev"
    ${podman} build --timestamp 0 ${BUILD_ARGS:-} --build-arg "BUILDER=${builder}" --target "{{ name }}" --tag "${tag}" --file {{ dir }}/Containerfile {{ dir }}
    mkdir -p "{{ artifacts }}"
    work=$(mktemp -d)
    trap 'rm -rf "${work}"; ${podman} rm -f "octarine-bins-stage-{{ name }}" >/dev/null 2>&1 || true' EXIT
    ${podman} create --name "octarine-bins-stage-{{ name }}" "${tag}" /nonexistent >/dev/null
    ${podman} cp "octarine-bins-stage-{{ name }}:/out" - | tar -x -C "${work}"
    tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -C "${work}" -cf "{{ artifacts }}/{{ name }}.tar" out
    echo "wrote {{ artifacts }}/{{ name }}.tar"

# Assemble the image from the <component>.tar files that `component` wrote into <artifacts>: the SAME Containerfile and assemble.sh as `build`, the trees in place of the stages; then the stamp
assemble artifacts image="octarine-bins:dev" version="dev" revision="unknown" dir="src":
    #!/usr/bin/env bash
    set -euo pipefail
    builder=$(just builder)
    args=()
    rm -rf "{{ artifacts }}/ctx"
    for c in $(sed -e '/^[[:space:]]*#/d' -e 's/[[:space:]].*//' -e '/^$/d' {{ dir }}/components.tsv); do
        [[ -f "{{ artifacts }}/${c}.tar" ]] || { echo "::error::{{ artifacts }}/${c}.tar is missing" >&2; exit 1; }
        mkdir -p "{{ artifacts }}/ctx/${c}"
        tar -x -C "{{ artifacts }}/ctx/${c}" -f "{{ artifacts }}/${c}.tar"
        args+=(--build-context "bins-${c}={{ artifacts }}/ctx/${c}" --build-arg "${c^^}_FROM=bins-${c}")
    done
    ${PODMAN:-podman} build --timestamp 0 ${BUILD_ARGS:-} --build-arg "BUILDER=${builder}" "${args[@]}" --tag "{{ image }}" --file {{ dir }}/Containerfile {{ dir }}
    uv run --frozen --no-dev python -I .github/scripts/20-build/stamp_image.py "{{ image }}" "{{ version }}" "{{ revision }}"

# Check a built image against the layout octarine-os reads (/binaries/<name>/, COMPONENTS, BUILDINFO, LICENSES/)
layout image="octarine-bins:dev" dir="src":
    uv run --frozen --no-dev python -I .github/scripts/20-build/binaries_layout.py "{{ image }}" "{{ dir }}"

# Run the tests: pytest through uv (the locked dependencies, Python from .python-version). group is one directory of tests/ (CI runs one job per group); empty runs all
test group="":
    #!/usr/bin/env bash
    set -euo pipefail
    dir="tests/{{ group }}"
    uv run --frozen pytest "${dir}"

# Opt in to the pre-commit hook (githooks/pre-commit): it formats the staged Python files with ruff. Undo with `git config --unset core.hooksPath`
hooks:
    git config core.hooksPath githooks

# Install the published, signed image (scx, Ghostty, extest) on this host: verify with cosign.pub, unpack, show the plan, one sudo step for /usr/local, extest into ~/.local/lib/extest. Options: --dry-run, --prefix DIR, --image REF, --extest-dir DIR, then component names (default: all)
install-local *args:
    python3 -I local/install_local.py {{ args }}
