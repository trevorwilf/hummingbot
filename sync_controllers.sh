#!/bin/bash
set -euo pipefail

# =============================================================================
# sync_controllers.sh
#
# Copies the controllers of one commit into the folder that hummingbot-api mounts
# into the bot containers. A bot never reads the controllers of its image, because
# the mount hides them. So a new image needs this copy as well.
#
#   - It refuses while a container runs that has the destination mounted, and also if
#     a folder at the destination is a link to another place.
#   - The destination has no default (CDX-010). The trees of the two stacks are
#     siblings on one share, and a default once wrote into the wrong one.
#   - It never deletes a file at the destination. Files that are not in the source
#     are listed and left alone.
#   - Every file it replaces is saved first, in a new .backup-... folder at the
#     destination.
#   - Each file is written next to its place and then renamed, so no controller is
#     ever half written.
#   - Afterwards every file is read back and compared.
#
# If it stops half way, it puts nothing back by itself. It says where the originals
# are, and running it again finishes the copy.
#
# build_hummingbot_nonkyc.sh reads this file for the functions that make the
# manifest. Reading it copies nothing.
# =============================================================================

SYNC_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$SYNC_SCRIPT_DIR/scripts/owner/common.sh"
LOG_NAME="sync"

CONTROLLERS_SOURCE=""
CONTROLLERS_DEST=""
CONTROLLERS_COMMIT=""

# The two known controller trees, named in the error so that the operator can see
# that picking one is a decision. They are the shares of the two stack files, each
# with the CTRL_DST of its hummingbot-api-init service.
KNOWN_CONTROLLERS_TREE_VPN="/mnt/sharedrive/apps/hummingbot/api/data/bots/controllers"
KNOWN_CONTROLLERS_TREE_NO_VPN="/mnt/sharedrive/apps/hummingbot_us/api/data/bots/controllers"

# Provenance: the manifest of the copied set, and its hash. The image has the same
# hash as a label, so a running container can be traced to its controllers.
CONTROLLERS_MANIFEST_NAME="controllers.manifest.sha256"
CONTROLLERS_MANIFEST_SHA256="unknown"
CONTROLLERS_MANIFEST_BODY=""

usage() {
  cat <<EOF
Usage: bash sync_controllers.sh --source DIR --dest DIR --commit ID [--check]

  --source DIR  required: the controllers folder of the unpacked archive
  --dest DIR    required: the folder that hummingbot-api mounts into the bots
                  vpn:    $KNOWN_CONTROLLERS_TREE_VPN
                  no-vpn: $KNOWN_CONTROLLERS_TREE_NO_VPN
  --commit ID   required: the full id of the commit the controllers come from
  --check       only compare the two folders and change nothing
EOF
}

# CDX-010: the controllers destination must be EXPLICIT.
#
# The old default pointed at the VPN tree. Because the no-VPN tree is its
# sibling on the same share, an operator who forgot the flag did not get an
# error -- the default existed, so the copy SUCCEEDED into the other stack's
# live controllers. Explicit-or-fail removes the class.
validate_controllers_dest() {
  if [ -z "${CONTROLLERS_DEST:-}" ]; then
    echo "" >&2
    echo "  No controllers destination set. It has no default: the two known trees are" >&2
    echo "  siblings, and picking the wrong one silently rewrites the other stack's" >&2
    echo "  strategies:" >&2
    echo "" >&2
    echo "    vpn stack:     --dest $KNOWN_CONTROLLERS_TREE_VPN" >&2
    echo "    no-vpn stack:  --dest $KNOWN_CONTROLLERS_TREE_NO_VPN" >&2
    echo "" >&2
    die "Refusing to copy: pass --dest DIR."
  fi
  if [ ! -d "$CONTROLLERS_DEST" ]; then
    echo "" >&2
    echo "  Controllers destination is not an existing directory:" >&2
    echo "    $CONTROLLERS_DEST" >&2
    echo "" >&2
    echo "  Refusing to create it: a typo'd path would be created happily and the" >&2
    echo "  copy would land where no stack ever reads it. Known trees:" >&2
    echo "    vpn stack:     $KNOWN_CONTROLLERS_TREE_VPN" >&2
    echo "    no-vpn stack:  $KNOWN_CONTROLLERS_TREE_NO_VPN" >&2
    echo "" >&2
    die "Refusing to copy: --dest must name an existing directory."
  fi
  ok "Controllers destination: $CONTROLLERS_DEST"
}

# Build the controller manifest for $1 (the controllers source tree).
#
# Format (one line per file, ordered by path):  <sha256><2 spaces><relative/path>
# Sorted by PATH, not by line: a path ordering is stable across content changes,
# so a manifest diff reads as "these files changed", not as a full reshuffle.
#
# The set is exactly what sync_controllers copies -- it takes the names from here --
# so the manifest cannot claim files the copy did not place.
#
# Each digest is taken from STDIN (`sha256sum < "$rel"`) rather than by passing
# the path: sha256sum prints "<hash> *<path>" for a path argument on hosts where
# it defaults to binary mode, which is NOT the format above. Reading stdin and
# formatting the line here makes the output host-independent.
#
# Each command is checked by itself. A list that ended early, or a file without its
# digest, would give a manifest that looks right and is not.
controllers_manifest_body() {
  local src="$1" names rel digest
  ( cd "$src" || exit 1
    names="$(find . -type f -name '*.py' -not -path '*/__pycache__/*' -printf '%P\n' \
             | LC_ALL=C sort)" || exit 1
    [ -n "$names" ] || exit 0
    while IFS= read -r rel; do
      digest="$(sha256_of "$rel")" || exit 1
      printf '%s  %s\n' "$digest" "$rel"
    done <<< "$names"
  )
}

# Compute the manifest + its hash into CONTROLLERS_MANIFEST_BODY / _SHA256.
compute_controllers_manifest() {
  local src="$1"
  [ -d "$src" ] || die "Controllers source not found: $src - cannot compute the manifest."
  CONTROLLERS_MANIFEST_BODY="$(controllers_manifest_body "$src")" \
    || die "Cannot read every controller in $src, so there is no manifest."
  [ -n "$CONTROLLERS_MANIFEST_BODY" ] || die "Controllers manifest is empty for $src - refusing to vouch for controllers that are not there."
  CONTROLLERS_MANIFEST_SHA256="$(printf '%s\n' "$CONTROLLERS_MANIFEST_BODY" | sha256sum | awk '{print $1}')" \
    || die "Cannot compute the checksum of the manifest of $src."
  ok "Controllers manifest: $(printf '%s\n' "$CONTROLLERS_MANIFEST_BODY" | wc -l | tr -d ' ') files, sha256 $CONTROLLERS_MANIFEST_SHA256"
}

# A wrong --source or --commit would put controllers next to an image they were not
# made for. The image of the commit has the full commit and the hash of its controllers
# as labels. Its name has only the first 12 digits of the commit.
check_against_image() {
  local image="hummingbot-nonkyc:${CONTROLLERS_COMMIT:0:12}" found labels
  found="$(docker image ls --quiet "$image")" || die "Docker does not answer. Nothing was changed."
  if [ -z "$found" ]; then
    warn "There is no image $image here, so nothing proves that the source belongs to commit $CONTROLLERS_COMMIT."
    return 0
  fi
  labels="$(docker image inspect --format '{{index .Config.Labels "nonkyc.hummingbot_commit"}} {{index .Config.Labels "nonkyc.controllers_manifest_sha256"}}' "$image")" \
    || die "Docker cannot describe the image $image. Nothing was changed."
  [ "${labels%% *}" = "$CONTROLLERS_COMMIT" ] \
    || die "The image $image was made from commit ${labels%% *}, not from $CONTROLLERS_COMMIT. Nothing was changed."
  [ "${labels#* }" = "$CONTROLLERS_MANIFEST_SHA256" ] \
    || die "The source does not have the controllers of $image (their manifest is ${labels#* }). Nothing was changed."
  ok "The source has the controllers of $image."
}

# The real name of a folder, or $1 itself if it is not a folder here.
real_folder() { ( cd "$1" 2>/dev/null && pwd -P ) || printf '%s\n' "$1"; }

# Python reads a controller when the bot starts, and the API reads them all. So the
# copy waits until no running container can see the destination: neither through a
# mount of that folder, nor of one above it, nor of one inside it.
refuse_while_mounted() {
  local dest ids mounts name folder users=""
  local -a id_list
  dest="$(real_folder "$CONTROLLERS_DEST")"
  ids="$(docker ps --quiet)" \
    || die "Docker does not answer, so nothing tells whether a bot is running. Nothing was changed."
  if [ -z "$ids" ]; then
    ok "No container is running."
    return 0
  fi
  mapfile -t id_list <<< "$ids"
  mounts="$(docker inspect --format '{{range .Mounts}}{{$.Name}}{{"\t"}}{{.Source}}{{"\n"}}{{end}}' "${id_list[@]}")" \
    || die "Docker cannot describe the running containers. Nothing was changed; try again."
  while IFS=$'\t' read -r name folder; do
    [ -n "$folder" ] || continue
    name="${name#/}"
    folder="$(real_folder "$folder")"
    folder="${folder%/}"
    if [[ "$dest/" == "$folder"/* || "$folder/" == "$dest"/* ]]; then
      [[ "$users " == *" $name "* ]] || users="$users $name"
    fi
  done <<< "$mounts" || die "Cannot go through the mounts of the running containers. Nothing was changed."
  [ -z "$users" ] \
    || die "Running containers have the destination mounted:$users. Stop them first. Nothing was changed."
  ok "No running container has the destination mounted."
}

# $1 is the name of a controller below the destination. If a folder in it is a link, the
# copy would write into another place, for example into the tree of the other stack, and
# refuse_while_mounted has only looked at the destination.
refuse_linked_folder() {
  local folder="$1"
  while [[ "$folder" == */* ]]; do
    folder="${folder%/*}"
    [ ! -L "$CONTROLLERS_DEST/$folder" ] \
      || die "The folder $folder at the destination is a link, so the copy would write into another place. No controller was changed."
  done
}

# Writes standard input to the file $1, with the owner $2. It goes through a temporary
# file and a rename, so $1 is the old file or the new one and never a part of it.
place_file() {
  local target="$1" owner="$2" temporary="$1.tmp-$$"
  if ! { mkdir -p "$(dirname "$target")" && cat > "$temporary"; }; then
    rm -f "$temporary"
    return 1
  fi
  chmod 644 "$temporary" 2>/dev/null || true
  if [ -n "$owner" ]; then
    chown "$owner" "$temporary" 2>/dev/null || true
  fi
  if ! mv -f "$temporary" "$target"; then
    rm -f "$temporary"
    return 1
  fi
}

# Copy the controllers in $1 into CONTROLLERS_DEST.
#   - update/add ONLY: nothing at the destination is ever deleted
#   - content comparison (cmp), not mtimes: a fresh archive doesn't force copies
#   - everything that will be replaced is saved BEFORE the first file is written, in
#     $CONTROLLERS_DEST/.backup-<timestamp>-<process id>/<same relative path>
#   - new files inherit the destination directory's owner (containers must
#     be able to read them) and 644 permissions
#   - a controllers.manifest.sha256 recording the copied set is written into
#     the destination; the same hash is stamped on the image as a label
# CDX-010: FATAL, not skippable. A missing source or destination is an error.
sync_controllers() {
  local src="$1"
  local dest="$CONTROLLERS_DEST"

  if [ ! -d "$src" ]; then
    die "Controllers source not found: $src - refusing to report a copy that copied nothing."
  fi
  if [ ! -d "$dest" ]; then
    die "Controllers destination vanished since validation: $dest - refusing to skip silently."
  fi
  [ -n "$CONTROLLERS_MANIFEST_BODY" ] || compute_controllers_manifest "$src"

  log "Copying controllers: $src -> $dest"
  local stamp backup_dir dest_owner
  stamp="$(date +%Y%m%d_%H%M%S)"
  backup_dir="$dest/.backup-$stamp-$$"
  dest_owner="$(stat -c '%u:%g' "$dest" 2>/dev/null || echo "")"

  local line rel dstf
  local -a to_copy=() replaced=()
  # The names come from the manifest, so every file that is copied is also compared.
  while IFS= read -r line; do
    rel="${line#*  }"
    dstf="$dest/$rel"
    refuse_linked_folder "$rel"
    if [ -f "$dstf" ] && cmp -s "$src/$rel" "$dstf"; then
      continue                                    # unchanged -- leave untouched
    fi
    to_copy+=("$rel")
    if [ -e "$dstf" ] || [ -L "$dstf" ]; then
      replaced+=("$rel")
      log "    update: $rel"
    else
      log "    add:    $rel"
    fi
  done <<< "$CONTROLLERS_MANIFEST_BODY"

  local manifest_path="$dest/$CONTROLLERS_MANIFEST_NAME" new_manifest=0
  if ! printf '%s\n' "$CONTROLLERS_MANIFEST_BODY" | cmp -s - "$manifest_path"; then
    new_manifest=1
    if [ -e "$manifest_path" ] || [ -L "$manifest_path" ]; then
      replaced+=("$CONTROLLERS_MANIFEST_NAME")
    fi
  fi

  local originals="No file was replaced."
  if [ "${#replaced[@]}" -gt 0 ]; then
    mkdir "$backup_dir" || die "Cannot create $backup_dir. No controller was changed."
    for rel in "${replaced[@]}"; do
      { mkdir -p "$backup_dir/$(dirname "$rel")" \
          && cp -p "$dest/$rel" "$backup_dir/$rel" \
          && cmp -s "$dest/$rel" "$backup_dir/$rel"; } \
        || die "Cannot save $rel in $backup_dir. No controller was changed."
    done
    originals="The originals of the files it replaces are in $backup_dir."
    ok "Saved ${#replaced[@]} file(s) in $backup_dir"
  fi

  local copied=0
  for rel in ${to_copy[@]+"${to_copy[@]}"}; do
    place_file "$dest/$rel" "$dest_owner" < "$src/$rel" \
      || die "The copy stopped at $rel, after $copied of ${#to_copy[@]} file(s). Nothing was put back. $originals Start no bot before this script has ended without an error."
    copied=$((copied + 1))
  done

  # Written also when no file changed, so that a destination without a manifest, or
  # one that was changed by hand, gets a true one. A true one is left untouched.
  if [ "$new_manifest" -eq 1 ]; then
    printf '%s\n' "$CONTROLLERS_MANIFEST_BODY" | place_file "$manifest_path" "$dest_owner" \
      || die "The controllers were copied, but $manifest_path could not be written. $originals Start no bot before this script has ended without an error."
  fi

  compare_controllers \
    || die "The destination does not have what was copied, see above. Nothing was put back. $originals Start no bot before this script has ended without an error."

  if [ "${#to_copy[@]}" -eq 0 ]; then
    ok "Controllers already up to date: $dest"
  else
    ok "Copied ${#to_copy[@]} file(s) to $dest, read them back and compared them. $originals"
  fi
}

# Compare the destination with the manifest of the source, file by file, and also the
# manifest that is stored there. Changes nothing. False if anything differs.
compare_controllers() {
  local line expected rel actual different=0
  while IFS= read -r line; do
    expected="${line%%  *}"
    rel="${line#*  }"
    if [ ! -f "$CONTROLLERS_DEST/$rel" ]; then
      log "    missing:   $rel"
      different=$((different + 1))
      continue
    fi
    actual="$(sha256_of "$CONTROLLERS_DEST/$rel")" || actual="unreadable"
    if [ "$actual" != "$expected" ]; then
      log "    different: $rel"
      different=$((different + 1))
    fi
  done <<< "$CONTROLLERS_MANIFEST_BODY" || return 1    # bash can need a temporary file for this
  if ! printf '%s\n' "$CONTROLLERS_MANIFEST_BODY" | cmp -s - "$CONTROLLERS_DEST/$CONTROLLERS_MANIFEST_NAME"; then
    log "    different or missing: $CONTROLLERS_MANIFEST_NAME"
    different=$((different + 1))
  fi
  [ "$different" -eq 0 ]
}

# Name the files at the destination that the source does not have.
list_extra_files() {
  local known found extra
  { known="$(printf '%s\n' "$CONTROLLERS_MANIFEST_BODY" | sed 's/^[0-9a-f]*  //')" \
      && found="$(cd "$CONTROLLERS_DEST" \
           && find . \( -name '.backup-*' -o -name '__pycache__' \) -prune \
                -o \( -type f -o -type l \) ! -name "$CONTROLLERS_MANIFEST_NAME" -printf '%P\n' \
           | LC_ALL=C sort)" \
      && extra="$(LC_ALL=C comm -13 <(printf '%s\n' "$known") <(printf '%s\n' "$found"))"; } \
    || die "Cannot list every file in $CONTROLLERS_DEST. It can have controllers that the source does not have, and a bot can load them."
  [ -n "$extra" ] || return 0
  log "At the destination but not in the source. These were left alone, and a bot can still load them:"
  printf '%s\n' "$extra" | sed 's/^/    extra:     /'
}

main() {
  local check_only=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --*=*) set -- "${1%%=*}" "${1#*=}" "${@:2}" ;;
    esac
    case "$1" in
      --source) need_value "$@"; CONTROLLERS_SOURCE="$2"; shift 2 ;;
      --dest) need_value "$@"; CONTROLLERS_DEST="$2"; shift 2 ;;
      --commit) need_value "$@"; CONTROLLERS_COMMIT="$2"; shift 2 ;;
      --check) check_only=1; shift ;;
      --help|-h) usage; return 0 ;;
      *) die "Unknown option: $1 (see --help)." ;;
    esac
  done

  # The destination is settled before anything else, so forgetting it costs a re-run.
  validate_controllers_dest
  [ -n "$CONTROLLERS_SOURCE" ] || die "--source DIR is required (see --help)."
  [ -d "$CONTROLLERS_SOURCE" ] || die "Controllers source not found: $CONTROLLERS_SOURCE"
  # The top of the repository would match too, and would copy every Python file in it.
  [ -d "$CONTROLLERS_SOURCE/market_making" ] \
    || die "--source is not a controllers folder, it has no market_making in it: $CONTROLLERS_SOURCE"
  [ -n "$CONTROLLERS_COMMIT" ] || die "--commit ID is required (see --help)."
  check_commit_id "$CONTROLLERS_COMMIT"
  need_commands docker awk sed find sort comm cmp sha256sum

  CONTROLLERS_SOURCE="$(cd "$CONTROLLERS_SOURCE" && pwd)"
  CONTROLLERS_DEST="$(cd "$CONTROLLERS_DEST" && pwd -P)"

  compute_controllers_manifest "$CONTROLLERS_SOURCE"
  check_against_image

  if [ "$check_only" -eq 1 ]; then
    list_extra_files
    compare_controllers || die "The destination differs from commit $CONTROLLERS_COMMIT, see above. Nothing was changed."
    ok "The destination has the controllers of commit $CONTROLLERS_COMMIT. Nothing was changed."
    return 0
  fi

  refuse_while_mounted
  sync_controllers "$CONTROLLERS_SOURCE"
  list_extra_files
  ok "Done: controllers of commit $CONTROLLERS_COMMIT."
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
