#!/bin/bash
set -euo pipefail

# =============================================================================
# scripts/owner/build_engine_package.sh
#
# Builds the engine package: the code of the bot as one wheel for Python 3.12 on
# Linux. The API repository builds its own image from it, with its
# scripts/build_image.sh, so that image needs no copy of this repository.
#
# Two steps:
#   1. an image without a name with the compiler and the build tools that
#      pyproject.toml asks for. Only this step has a network.
#   2. `pip wheel --no-deps` in the container hbx-wheel, without a network, because
#      it runs code of this repository. The source goes in and the wheel comes out
#      through a pipe, so the container sees no folder of this computer, and it
#      removes itself when it ends.
#
# The version is the one of setup.py, then "+nonkyc." and the first 9 digits of the
# commit. It is set in the unpacked copy only.
# =============================================================================

ENGINE_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$ENGINE_SCRIPT_DIR/common.sh"
LOG_NAME="engine"

ARCHIVE=""
COMMIT=""
ARCHIVE_SHA256=""
BASE_DIGEST=""
OUT_DIR=""

usage() {
  cat <<EOF
Usage: bash scripts/owner/build_engine_package.sh --archive FILE --commit ID
            --archive-sha256 HASH --base-digest DIGEST --out DIR

  --archive FILE         required: made by 'git archive --format=tar' from the commit
  --commit ID            required: the full id of the commit, 40 digits
  --archive-sha256 HASH  required: the SHA-256 of the archive
  --base-digest DIGEST   required: the digest of python:3.12-slim-bookworm, sha256:...
  --out DIR              required: where the wheel, its .sha256 and its .commit go
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --*=*) set -- "${1%%=*}" "${1#*=}" "${@:2}" ;;
  esac
  case "$1" in
    --archive)        need_value "$@"; ARCHIVE="$2"; shift 2 ;;
    --commit)         need_value "$@"; COMMIT="$2"; shift 2 ;;
    --archive-sha256) need_value "$@"; ARCHIVE_SHA256="$2"; shift 2 ;;
    --base-digest)    need_value "$@"; BASE_DIGEST="$2"; shift 2 ;;
    --out)            need_value "$@"; OUT_DIR="$2"; shift 2 ;;
    --help|-h)        usage; exit 0 ;;
    *)                die "Unknown option: $1 (see --help)." ;;
  esac
done

[ -n "$ARCHIVE" ] || die "--archive FILE is required (see --help)."
[ -n "$COMMIT" ] || die "--commit ID is required (see --help)."
[ -n "$ARCHIVE_SHA256" ] || die "--archive-sha256 HASH is required (see --help)."
[ -n "$BASE_DIGEST" ] || die "--base-digest DIGEST is required (see --help)."
[ -n "$OUT_DIR" ] || die "--out DIR is required (see --help)."
check_commit_id "$COMMIT"
check_base_digest "$BASE_DIGEST"
need_commands git docker awk sed tar sha256sum

check_archive "$ARCHIVE" "$ARCHIVE_SHA256" "$COMMIT"

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/hbx-wheel.XXXXXX")" || die "Cannot create a temporary folder."
trap 'rm -rf "$WORK_DIR"' EXIT
unpack_archive "$ARCHIVE" "$WORK_DIR/src"

# -- The version --------------------------------------------------------------

SETUP_FILE="$WORK_DIR/src/setup.py"
SETUP_VERSION="$(sed -nE 's/^    version = "([0-9][0-9A-Za-z.]*)".*$/\1/p' "$SETUP_FILE")"
[[ "$SETUP_VERSION" =~ ^[0-9][0-9A-Za-z.]*$ ]] || die "Cannot find the one version in setup.py."
VERSION="$SETUP_VERSION+nonkyc.${COMMIT:0:9}"
{ sed -E "s/^(    version = \")$SETUP_VERSION\"/\1$VERSION\"/" "$SETUP_FILE" > "$SETUP_FILE.new" \
    && mv "$SETUP_FILE.new" "$SETUP_FILE"; } || die "Cannot set the version in the unpacked setup.py."

# Python writes a part that has only digits as a number, so in a file name it loses its leading zeros.
LOCAL_PART="${COMMIT:0:9}"
if [[ "$LOCAL_PART" =~ ^[0-9]+$ ]]; then
  LOCAL_PART="$((10#$LOCAL_PART))"
fi
WHEEL_START="hummingbot-$SETUP_VERSION+nonkyc.$LOCAL_PART-cp312-cp312-linux_"

mkdir -p "$OUT_DIR" || die "Cannot create the folder $OUT_DIR."
# Only to say it before the long build. In a folder that cannot be listed this finds nothing; put_in_place asks again.
for file in "$OUT_DIR/$WHEEL_START"*.whl; do
  [ ! -e "$file" ] || die "This package exists already and is not overwritten: $file"
done

# -- Step 1: the build tools, with a network ----------------------------------

log "Step 1/2: Preparing the compiler and the build tools (python@$BASE_DIGEST)"
mkdir "$WORK_DIR/tools"
cp "$WORK_DIR/src/pyproject.toml" "$WORK_DIR/tools/pyproject.toml" || die "The archive has no pyproject.toml."
cat > "$WORK_DIR/tools/Dockerfile" <<EOF
# python:3.12-slim-bookworm
FROM python@$BASE_DIGEST
RUN apt-get update && apt-get install -y --no-install-recommends g++ && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml /tmp/pyproject.toml
RUN python -c "import tomllib; print(*tomllib.load(open('/tmp/pyproject.toml', 'rb'))['build-system']['requires'], sep=chr(10))" > /tmp/requires.txt \\
 && pip install --no-cache-dir -r /tmp/requires.txt
EOF
( cd "$WORK_DIR/tools" && docker build --iidfile ../tools.id . ) \
  || die "The build tools could not be prepared. No package was written."
TOOLS_ID="$(cat "$WORK_DIR/tools.id")" || die "Docker did not say which image it built."

# -- Step 2: the wheel, without a network -------------------------------------

log "Step 2/2: Building the wheel, version $VERSION"
# Everything pip prints goes to the error output. The standard output is the wheel in a tar file.
BUILD_WHEEL='
set -e
mkdir /src /wheel
cd /src
tar -xf -
pip wheel --no-deps --no-build-isolation --disable-pip-version-check --wheel-dir /wheel . >&2
cd /wheel
tar -cf - *.whl
'
( cd "$WORK_DIR/src" && tar -cf - . ) \
  | docker run --rm --interactive --network none --name hbx-wheel "$TOOLS_ID" sh -c "$BUILD_WHEEL" \
  > "$WORK_DIR/wheel.tar" \
  || die "The wheel could not be built. No package was written."

mkdir "$WORK_DIR/wheel"
( cd "$WORK_DIR/wheel" && tar -xf - ) < "$WORK_DIR/wheel.tar" || die "The container returned no readable wheel. No package was written."
WHEEL="$(cd "$WORK_DIR/wheel" && ls)"
[[ "$WHEEL" == "$WHEEL_START"*.whl && "$WHEEL" != *$'\n'* ]] \
  || die "The container returned '$WHEEL' instead of ${WHEEL_START}<machine>.whl. No package was written."
[ -s "$WORK_DIR/wheel/$WHEEL" ] || die "The wheel is empty. No package was written."

# -- The result ---------------------------------------------------------------

# The three files are finished in a new folder beside their place. The wheel gets its place last, so a wheel that
# is there always has the other two files.
WHEEL_SHA256="$(sha256_of "$WORK_DIR/wheel/$WHEEL")"
NEW_DIR="$(mktemp -d "$OUT_DIR/.hbx-wheel.XXXXXX")" || die "The package could not be written to $OUT_DIR."
trap 'rm -rf "$WORK_DIR" "$NEW_DIR"' EXIT
if ! { cp "$WORK_DIR/wheel/$WHEEL" "$NEW_DIR/$WHEEL" \
         && [ "$(sha256_of "$NEW_DIR/$WHEEL")" = "$WHEEL_SHA256" ] \
         && printf '%s  %s\n' "$WHEEL_SHA256" "$WHEEL" > "$NEW_DIR/$WHEEL.sha256" \
         && printf '%s\n' "$COMMIT" > "$NEW_DIR/$WHEEL.commit" \
         && put_in_place "$NEW_DIR" "$OUT_DIR" "$WHEEL.sha256" "$WHEEL.commit" "$WHEEL"; }; then
  die "The package could not be written to $OUT_DIR."
fi

ok "Package:  $OUT_DIR/$WHEEL"
ok "SHA-256:  $WHEEL_SHA256"
ok "Commit:   $COMMIT"
