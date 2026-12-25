#!/bin/bash
set -euo pipefail

# =============================================================================
# build_hummingbot_nonkyc.sh
#
# Builds the image of the bot from a local archive of one accepted commit, on the
# operator's PC. The image is tested there and carried to the NAS as a file.
#
#   - The source is a file made by `git archive`. Its checksum and its commit are
#     compared with the arguments. The script never contacts the repository.
#   - The image gets one name, hummingbot-nonkyc:<first 12 digits of the commit>,
#     and only after every check has passed. A name that exists is never reused.
#   - It never stops, restarts or removes a container and never deletes an image.
#     A build that fails leaves everything as it was, apart from its own folder and
#     layers that have no name.
#   - Only the steps that install packages have a network. Every step that runs or
#     imports code of the bot has none, because whatever contacts an exchange has to
#     go through the VPN, also during a test.
#   - It copies no controllers. That is done by sync_controllers.sh.
#
# IMPORTANT: psycopg2-binary is installed into the CONDA ENVIRONMENT
# (/opt/conda/envs/hummingbot), not the base conda python. Hummingbot runs
# inside `conda activate hummingbot`, so packages must be installed there.
#
# ---------------------------------------------------------------------------
# CONDA SHARDED-REPODATA FIX (the "database is locked" build failure)
# ---------------------------------------------------------------------------
# conda-libmamba-solver 26.4.0 enables CEP-16 "sharded repodata" by default,
# caching metadata in a SQLite DB (repodata_shards.db) that a reader thread and a
# network writer thread hit concurrently. On that version (and on filesystems like
# ZFS/NFS where SQLite WAL locking is unreliable) this races and dies with:
#     sqlite3.OperationalError: database is locked
# It is fixed in 26.4.2, but a base image can still have the older one. So the
# script sets CONDA_PLUGINS_USE_SHARDED_REPODATA=0 after every FROM in its copy of
# the Dockerfile. That forces the solver back to monolithic repodata.json
# (slightly slower metadata fetch, completely reliable).
# =============================================================================

BUILD_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Reading sync_controllers.sh copies nothing. It has the functions for the hash of the controllers, and it
# reads scripts/owner/common.sh.
. "$BUILD_SCRIPT_DIR/sync_controllers.sh"
LOG_NAME="build"

# -- Configuration ------------------------------------------------------------

IMAGE_REPO="hummingbot-nonkyc"
BASE_IMAGE="continuumio/miniconda3"

# Connector path inside the hummingbot source tree (we verify it exists)
CONNECTOR_REL_PATH="hummingbot/connector/exchange/nonkyc"

# Postgres driver to bake in (permanently fixes "no psycopg2/psycopg/asyncpg")
PG_DRIVER_PIP_PACKAGE="psycopg2-binary"

# Conda environment where hummingbot actually runs
# The bot entrypoint does `conda activate hummingbot` before launching,
# so ALL pip packages must go here - NOT the base conda env.
CONDA="/opt/conda/bin/conda"
CONDA_ENV="hummingbot"
CONDA_PYTHON="/opt/conda/envs/${CONDA_ENV}/bin/python"
CONDA_PIP="/opt/conda/envs/${CONDA_ENV}/bin/pip"

# Name of the patched Dockerfile we generate inside the build context.
PATCHED_DOCKERFILE="Dockerfile.nonkyc"

ARCHIVE=""
COMMIT=""
ARCHIVE_SHA256=""
BASE_DIGEST=""
BUILD_DIR=""
# The version that every package accepts (see setup/environment.yml) and that the API image has too.
PYTHON_VERSION="3.12"
PACKAGE_LIST=""
SAVE_FILE=""
CACHE_OPTION=()

build_usage() {
  cat <<EOF
Usage: bash build_hummingbot_nonkyc.sh --archive FILE --commit ID --archive-sha256 HASH
                                       --base-digest DIGEST [options]

  --archive FILE         required: made by 'git archive --format=tar' from the commit
  --commit ID            required: the full id of the commit, 40 digits
  --archive-sha256 HASH  required: the SHA-256 of the archive
  --base-digest DIGEST   required: the digest of $BASE_IMAGE, sha256:...
  --build-dir DIR        a new or empty folder for the source, the package list and the
                         manifest of the image (without it: a new temporary folder)
  --python X.Y           the Python version of the bot (default: $PYTHON_VERSION)
  --package-list FILE    the package list of an earlier build; refuse an image that differs
  --save FILE            also write the image to FILE, outside of the build folder, and its
                         checksum to FILE.sha256
  --no-cache             build every layer again
EOF
}

# -- Functions ----------------------------------------------------------------

# Writes the Dockerfile of this build to $2, from the one in the archive, $1:
#   - the base image by its digest, whatever tag the file names;
#   - ENV CONDA_PLUGINS_USE_SHARDED_REPODATA=0 after EVERY FROM (see the header note);
#   - no network for any RUN that does not install packages.
patch_dockerfile() {
  local src="$1" dst="$2"
  [ -f "$src" ] || die "The archive has no Dockerfile."
  awk -v base="$BASE_IMAGE" -v digest="$BASE_DIGEST" '
    function fail(text) {
      print "[build] Dockerfile: " text > "/dev/stderr"
      failed = 1
      exit 1
    }
    function instruction(text,    word, i, at, kind, image, installs) {
      split(text, word, /[ \t\r\n]+/)
      i = (word[1] == "") ? 2 : 1
      kind = toupper(word[i])
      if (kind == "FROM") {
        i++
        while (word[i] ~ /^--/) i++
        image = word[i]
        if (image == base || index(image, base ":") == 1 || index(image, base "@") == 1) {
          at = index(text, image)
          text = substr(text, 1, at - 1) base "@" digest substr(text, at + length(image))
        } else if (!(image in stage)) {
          fail("the base image " image " is neither " base " nor a stage of the file")
        }
        if (toupper(word[i + 1]) == "AS") stage[word[i + 2]] = 1
        text = text "\nENV CONDA_PLUGINS_USE_SHARDED_REPODATA=0"
      }
      if (kind == "RUN") {
        installs = (text ~ /apt-get|conda env create|pip install/)
        if (installs && text ~ /setup\.py|hummingbot/) {
          fail("one RUN installs packages and also uses the bot, so it cannot be cut off from the network: " text)
        }
        if (!installs && text !~ /--network=none/) {
          at = index(text, word[i])
          text = substr(text, 1, at + 2) " --network=none" substr(text, at + 3)
        }
      }
      print text
    }
    !pending && (/^[ \t]*#/ || /^[ \t\r]*$/) { print; next }
    {
      text = pending ? text "\n" $0 : $0
      if ($0 ~ /\\[ \t\r]*$/ || (pending && $0 ~ /^[ \t]*#/)) { pending = 1; next }
      pending = 0
      instruction(text)
    }
    END {
      if (failed) exit 1
      if (pending) fail("it ends inside an instruction")
      if (!("release" in stage)) fail("it has no stage with the name release")
    }
  ' "$src" > "$dst" || die "The Dockerfile of the archive cannot be used, see above."
}

# setup/environment.yml allows every Python from 3.11 on, and the solver takes the newest one.
fix_python_version() {
  local file="$1" count
  count="$(grep -Ec '^[[:space:]]*-[[:space:]]+python([[:space:]<>=!~].*)?$' "$file" || true)"
  [ "$count" = "1" ] || die "setup/environment.yml does not name Python exactly once."
  { sed -E 's/^([[:space:]]*-[[:space:]]+)python([[:space:]<>=!~].*)?$/\1python='"$PYTHON_VERSION"'/' "$file" > "$file.new" \
      && mv "$file.new" "$file"; } \
    || die "Cannot write the Python version into $file."
}

# Appends the last stage: the release stage of the Dockerfile and the PostgreSQL driver. It keeps the user,
# the folder and the command of the release stage.
add_driver_stage() {
  cat >> "$1" <<EOF || die "Cannot write $1."

# Added by build_hummingbot_nonkyc.sh.
FROM release AS nonkyc

# Install psycopg2-binary into the CONDA ENVIRONMENT, not the base python.
# The bot entrypoint runs: conda activate hummingbot && ./bin/hummingbot_quickstart.py
# So the driver MUST be in /opt/conda/envs/hummingbot/lib/python3.x/site-packages/
RUN ${CONDA_PIP} install --no-cache-dir --upgrade pip \\
 && ${CONDA_PIP} install --no-cache-dir ${PG_DRIVER_PIP_PACKAGE}

# Verify psycopg2 imports from the conda env python (not base python)
RUN --network=none ${CONDA_PYTHON} -c "import psycopg2; print('psycopg2 OK in conda env: ${CONDA_ENV}')"

# Verify the MQTT bridge dependency swap: aiomqtt (paho-mqtt 2.x) must import and
# the retired commlib-py must be absent. aiomqtt and commlib-py are mutually
# exclusive (paho-mqtt 2.x vs <2), so a broken swap must fail the BUILD, not runtime.
RUN --network=none ${CONDA_PYTHON} -c "import aiomqtt; from paho.mqtt.enums import CallbackAPIVersion; print('aiomqtt + paho-mqtt v2 OK')"
RUN --network=none if ${CONDA_PIP} show commlib-py > /dev/null 2>&1; then \\
      echo 'ERROR: commlib-py is still installed'; exit 1; \\
    else echo 'commlib-py absent OK'; fi

# Verify NonKYC connector loads
RUN --network=none ${CONDA_PYTHON} -c "from hummingbot.connector.exchange.nonkyc import nonkyc_utils; print('NonKYC connector verified:', type(nonkyc_utils.KEYS).__name__)"
EOF
}

# Runs a program of the new image instead of its command, always without a network.
run_in_image() {
  docker run --rm --network none --entrypoint "$1" "$IMAGE_ID" "${@:2}"
}

# $1 says what is checked, the rest is a program of the image and its arguments.
check_in_image() {
  local what="$1"
  shift
  log "  Checking: $what"
  run_in_image "$@" || die "The finished image failed this check: $what. It got no name."
}

# One package per line as name==version, in a fixed order. Reads the output of 'conda list --export'
# (name=version=build) and also a list that this function wrote.
package_lines() {
  tr -d '\r' | awk -F= '!/^#/ && NF > 1 { print $1 "==" ($2 != "" ? $2 : $3) }' | LC_ALL=C sort
}

# -- Arguments ----------------------------------------------------------------

while [ $# -gt 0 ]; do
  case "$1" in
    --*=*) set -- "${1%%=*}" "${1#*=}" "${@:2}" ;;
  esac
  case "$1" in
    --archive)        need_value "$@"; ARCHIVE="$2"; shift 2 ;;
    --commit)         need_value "$@"; COMMIT="$2"; shift 2 ;;
    --archive-sha256) need_value "$@"; ARCHIVE_SHA256="$2"; shift 2 ;;
    --base-digest)    need_value "$@"; BASE_DIGEST="$2"; shift 2 ;;
    --build-dir)      need_value "$@"; BUILD_DIR="$2"; shift 2 ;;
    --python)         need_value "$@"; PYTHON_VERSION="$2"; shift 2 ;;
    --package-list)   need_value "$@"; PACKAGE_LIST="$2"; shift 2 ;;
    --save)           need_value "$@"; SAVE_FILE="$2"; shift 2 ;;
    --no-cache)       CACHE_OPTION=(--no-cache); shift ;;
    --purge|--no-purge)
      die "$1 is gone: this script never stops or removes a container and never deletes an older image. Remove old ones by hand when nothing needs them." ;;
    --tag)
      die "--tag is gone: the image is always named $IMAGE_REPO: and the first 12 digits of --commit." ;;
    --controllers-dest|--no-controllers-sync)
      die "$1 is gone: this script copies no controllers. Use sync_controllers.sh --source DIR --dest DIR --commit ID." ;;
    --help|-h)        build_usage; exit 0 ;;
    *)                die "Unknown option: $1 (see --help)." ;;
  esac
done

[ -n "$ARCHIVE" ] || die "--archive FILE is required (see --help)."
[ -n "$COMMIT" ] || die "--commit ID is required (see --help)."
[ -n "$ARCHIVE_SHA256" ] || die "--archive-sha256 HASH is required (see --help)."
[ -n "$BASE_DIGEST" ] || die "--base-digest DIGEST is required (see --help)."
check_commit_id "$COMMIT"
check_base_digest "$BASE_DIGEST"
[[ "$PYTHON_VERSION" =~ ^3\.(11|12)$ ]] \
  || die "--python can be 3.11 or 3.12, not '$PYTHON_VERSION'. For 3.13 see setup/environment.yml."
[ -z "$PACKAGE_LIST" ] || [ -s "$PACKAGE_LIST" ] || die "The package list is missing or empty: $PACKAGE_LIST"
if [ -n "$SAVE_FILE" ]; then
  [ -d "$(dirname "$SAVE_FILE")" ] || die "The folder for --save does not exist: $(dirname "$SAVE_FILE")"
  for file in "$SAVE_FILE" "$SAVE_FILE.sha256"; do
    [ ! -e "$file" ] || die "This file exists already and is not overwritten: $file"
  done
fi
need_commands git docker awk tar sha256sum diff

IMAGE="$IMAGE_REPO:${COMMIT:0:12}"
IMAGE_FILE_NAME="$IMAGE_REPO-${COMMIT:0:12}"

# -- Step 1: the archive and the name -----------------------------------------

log "Step 1/5: Checking the archive and the name of the image"
check_archive "$ARCHIVE" "$ARCHIVE_SHA256" "$COMMIT"

existing="$(docker image ls --quiet "$IMAGE")" || die "Docker does not answer. Nothing was built."
[ -z "$existing" ] \
  || die "The image $IMAGE exists already. A name is never given twice, so nothing was built."

if [ -z "$BUILD_DIR" ]; then
  BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/hummingbot-nonkyc-build.XXXXXX")" || die "Cannot create a temporary folder."
else
  mkdir -p "$BUILD_DIR" || die "Cannot create the folder $BUILD_DIR."
  build_dir_files="$(ls -A "$BUILD_DIR")" || die "Cannot read the folder $BUILD_DIR. Nothing was built."
  [ -z "$build_dir_files" ] || die "--build-dir has to be a new or an empty folder: $BUILD_DIR"
fi
# Making the build folder can have made a folder of the name in --save: that folder itself, or one above it.
# And in the build folder the image could take the name of a file that this script makes.
if [ -n "$SAVE_FILE" ]; then
  [[ ! -e "$SAVE_FILE" && ! "$(dirname "$SAVE_FILE")" -ef "$BUILD_DIR" ]] \
    || die "--save needs a file outside of --build-dir, and no folder above it: $SAVE_FILE"
fi
SRC_DIR="$BUILD_DIR/src"
PACKAGES_FILE="$BUILD_DIR/$IMAGE_FILE_NAME.packages.txt"
MANIFEST_FILE="$BUILD_DIR/$IMAGE_FILE_NAME.manifest.txt"

# -- Step 2: the source -------------------------------------------------------

log "Step 2/5: Unpacking the source into $SRC_DIR"
unpack_archive "$ARCHIVE" "$SRC_DIR"

[ -d "$SRC_DIR/$CONNECTOR_REL_PATH" ] || die "Connector directory not found: $CONNECTOR_REL_PATH"
PY_COUNT="$(find "$SRC_DIR/$CONNECTOR_REL_PATH" -type f -name '*.py' | wc -l | tr -d ' ')"
[ "${PY_COUNT:-0}" -ge 3 ] \
  || die "Only $PY_COUNT Python files found in $CONNECTOR_REL_PATH - connector seems incomplete."
ok "Connector present ($PY_COUNT Python files)"

# CDX-010: computed BEFORE the build, because the hash is stamped onto the image as a label.
compute_controllers_manifest "$SRC_DIR/controllers"

patch_dockerfile "$SRC_DIR/Dockerfile" "$SRC_DIR/$PATCHED_DOCKERFILE"
add_driver_stage "$SRC_DIR/$PATCHED_DOCKERFILE"
fix_python_version "$SRC_DIR/setup/environment.yml"

# -- Step 3: the build --------------------------------------------------------

# Without a name: the image gets it when every check has passed. The paths are relative, see common.sh.
log "Step 3/5: Building the image (Python $PYTHON_VERSION, $BASE_IMAGE@$BASE_DIGEST)"
( cd "$SRC_DIR" && docker build ${CACHE_OPTION[@]+"${CACHE_OPTION[@]}"} \
    --iidfile ../image.id \
    --file "$PATCHED_DOCKERFILE" \
    --label "org.opencontainers.image.description=hummingbot (nonkyc) + ${PG_DRIVER_PIP_PACKAGE}" \
    --label "hummingbot.pg.driver=${PG_DRIVER_PIP_PACKAGE}" \
    --label "hummingbot.pg.installed_to=conda:${CONDA_ENV}" \
    --label "hummingbot.build.date=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --label "nonkyc.hummingbot_commit=$COMMIT" \
    --label "nonkyc.controllers_manifest_sha256=$CONTROLLERS_MANIFEST_SHA256" \
    . ) || die "The build failed. No image got a name, and no container or older image was touched."
IMAGE_ID="$(cat "$BUILD_DIR/image.id")" || die "Docker did not say which image it built."
[[ "$IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || die "Docker did not say which image it built: '$IMAGE_ID'"
ok "Built, still without a name: $IMAGE_ID"

# -- Step 4: the checks -------------------------------------------------------

log "Step 4/5: Checking the finished image"

found_python="$(run_in_image "$CONDA_PYTHON" -c "import sys; print('%d.%d' % sys.version_info[:2])")" \
  || die "Conda env python not found at $CONDA_PYTHON - image layout may have changed. The image got no name."
[ "$found_python" = "$PYTHON_VERSION" ] \
  || die "The image has Python $found_python, not $PYTHON_VERSION. It got no name."
ok "Conda env: $CONDA_ENV ($CONDA_PYTHON, Python $found_python)"

check_in_image "the PostgreSQL driver is in the conda environment" "$CONDA_PYTHON" -c "
import psycopg2
print('psycopg2:', psycopg2.__file__)
assert '/envs/${CONDA_ENV}/' in psycopg2.__file__
"
check_in_image "the NonKYC connector can be imported" "$CONDA_PYTHON" -c "
from hummingbot.connector.exchange.nonkyc import nonkyc_utils
print('NonKYC connector:', nonkyc_utils.__file__, type(nonkyc_utils.KEYS).__name__)
"
check_in_image "NonKYC is in the list of exchanges" "$CONDA_PYTHON" -c "
import os, hummingbot.connector.exchange as ex
connectors = sorted([d for d in os.listdir(os.path.dirname(ex.__file__)) if not d.startswith('_')])
assert 'nonkyc' in connectors, f'nonkyc not in {connectors}'
print('Connectors:', ', '.join(connectors))
"
check_in_image "aiomqtt is there and commlib-py is not" "$CONDA_PYTHON" -c "
import aiomqtt
from importlib.metadata import distributions
from paho.mqtt.enums import CallbackAPIVersion
names = {(d.metadata['Name'] or '').lower().replace('_', '-') for d in distributions()}
assert 'commlib-py' not in names, 'commlib-py is still installed'
print('aiomqtt + paho-mqtt v2 OK, commlib-py absent')
"
ok "All checks passed"

# -- Step 5: the package list, the manifest and the name ----------------------

log "Step 5/5: Writing the package list and giving the image its name"
installed="$(run_in_image "$CONDA" list --name "$CONDA_ENV" --export)" \
  || die "Cannot read the installed packages. The image got no name."
printf '%s\n' "$installed" | package_lines > "$PACKAGES_FILE" || die "Cannot write $PACKAGES_FILE. The image got no name."
[ -s "$PACKAGES_FILE" ] || die "The list of installed packages is empty. The image got no name."

if [ -n "$PACKAGE_LIST" ]; then
  package_lines < "$PACKAGE_LIST" > "$BUILD_DIR/expected.packages.txt" || die "Cannot read $PACKAGE_LIST. The image got no name."
  diff "$BUILD_DIR/expected.packages.txt" "$PACKAGES_FILE" \
    || die "The packages differ from $PACKAGE_LIST (above: < expected, > in this image). The image got no name."
  ok "The packages are those of $PACKAGE_LIST"
fi

PACKAGES_SHA256="$(sha256_of "$PACKAGES_FILE")" || die "Cannot read $PACKAGES_FILE. The image got no name."
cat > "$MANIFEST_FILE" <<EOF || die "Cannot write $MANIFEST_FILE. The image got no name."
image=$IMAGE
image_id=$IMAGE_ID
commit=$COMMIT
archive_sha256=${ARCHIVE_SHA256,,}
base_image=$BASE_IMAGE@$BASE_DIGEST
python=$PYTHON_VERSION
controllers_manifest_sha256=$CONTROLLERS_MANIFEST_SHA256
packages_sha256=$PACKAGES_SHA256
EOF

docker tag "$IMAGE_ID" "$IMAGE" || die "Docker could not name the image $IMAGE_ID."
ok "Image: $IMAGE"

if [ -n "$SAVE_FILE" ]; then
  log "Writing the image to $SAVE_FILE"
  # Both files are finished in a new folder beside their place. Only that folder is removed after a failure.
  save_name="${SAVE_FILE##*/}"
  new_dir=""
  if ! { save_dir="$(dirname "$SAVE_FILE")" \
           && new_dir="$(mktemp -d "$save_dir/.hummingbot-nonkyc-save.XXXXXX")" \
           && docker save "$IMAGE" > "$new_dir/$save_name" \
           && saved_sha256="$(sha256_of "$new_dir/$save_name")" \
           && printf '%s  %s\n' "$saved_sha256" "$save_name" > "$new_dir/$save_name.sha256" \
           && put_in_place "$new_dir" "$save_dir" "$save_name.sha256" "$save_name"; }; then
    [ -z "$new_dir" ] || rm -rf "$new_dir" || true
    die "The image $IMAGE is built and checked, but it could not be written to $SAVE_FILE. Do not build again. Write it with 'docker save' and take the file's SHA-256."
  fi
  rmdir "$new_dir" || warn "This empty folder is left over: $new_dir"
  ok "File: $SAVE_FILE, sha256 $saved_sha256"
fi

echo ""
echo "  Image:       $IMAGE"
echo "  Commit:      $COMMIT"
echo "  Manifest:    $MANIFEST_FILE"
echo "  Packages:    $PACKAGES_FILE"
echo "  Controllers: $SRC_DIR/controllers (manifest sha256 $CONTROLLERS_MANIFEST_SHA256)"
echo ""
echo "  In the stack: HUMMINGBOT_BOT_IMAGE=$IMAGE"
echo "  No container was touched, and no controllers were copied (see sync_controllers.sh)."
