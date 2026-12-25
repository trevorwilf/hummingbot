# scripts/owner/common.sh
#
# What build_hummingbot_nonkyc.sh, sync_controllers.sh and build_engine_package.sh share. Those scripts
# read this file; it does nothing by itself. The script that reads it sets LOG_NAME.

# Git Bash on the operator's PC would turn an argument such as /opt/conda/bin/conda into a Windows path.
# For the same reason no script hands Docker a path of this computer, only names below the current folder.
export MSYS_NO_PATHCONV=1

# "RUN --network=none" exists only in BuildKit.
export DOCKER_BUILDKIT=1

log()  { echo "[$LOG_NAME] $*"; }
ok()   { echo "[$LOG_NAME] OK: $*"; }
warn() { echo "[$LOG_NAME] WARNING: $*" >&2; }
die()  { echo "[$LOG_NAME] ERROR: $*" >&2; exit 1; }

need_commands() {
  local cmd
  for cmd in "$@"; do
    command -v "$cmd" >/dev/null 2>&1 || die "'$cmd' is required but not found."
  done
}

# Called as: need_value "$@" while the arguments are read. $1 is the option, $2 has to be its value.
need_value() {
  if [ $# -lt 2 ] || [ -z "$2" ] || [ "${2#--}" != "$2" ]; then
    die "$1 needs a value (see --help)."
  fi
}

check_commit_id() {
  [[ "$1" =~ ^[0-9a-f]{40}$ ]] \
    || die "--commit needs the full id of 40 digits (0-9, a-f), not '$1'."
}

check_base_digest() {
  [[ "$1" =~ ^sha256:[0-9a-f]{64}$ ]] \
    || die "--base-digest needs 'sha256:' and 64 digits (0-9, a-f), not '$1'."
}

sha256_of() { sha256sum < "$1" | awk '{print $1}'; }

# Moves finished files from the folder $1, where only this run wrote, into the folder $2: the names $3 and
# so on, in this order. It never replaces anything. If a name is taken or a move fails, it takes back what
# it has moved and fails.
put_in_place() {
  local from="$1" to="$2" name placed=()
  shift 2
  for name in "$@"; do
    if [ -e "$to/$name" ] || [ -L "$to/$name" ]; then
      warn "This file exists already and is not overwritten: $to/$name"
    # With -n, mv says nothing about a file that it left where it was. With -T it does not move into a folder.
    elif mv -n -T "$from/$name" "$to/$name" && [ ! -e "$from/$name" ]; then
      placed+=("$to/$name")
      continue
    fi
    [ "${#placed[@]}" -eq 0 ] || rm -f "${placed[@]}"
    return 1
  done
}

# Is this file the archive that was accepted? $1 is the archive, $2 its SHA-256, $3 the commit.
check_archive() {
  local archive="$1" expected="${2,,}" commit="$3" actual stored
  [ -f "$archive" ] || die "Archive not found: $archive"
  [[ "$expected" =~ ^[0-9a-f]{64}$ ]] \
    || die "--archive-sha256 needs the 64 digits (0-9, a-f) of a SHA-256, not '$2'."
  actual="$(sha256_of "$archive")" || die "Cannot read the archive: $archive"
  [ "$actual" = "$expected" ] \
    || die "The archive has another checksum: expected $expected, found $actual."
  stored="$(git get-tar-commit-id < "$archive")" \
    || die "The archive names no commit. Make it with 'git archive --format=tar' from the commit itself."
  [ "$stored" = "$commit" ] \
    || die "The archive was made from commit $stored, not from $commit."
  ok "Archive: commit $commit, sha256 $actual"
}

# Unpacks the checked archive $1 into $2, a folder that must not exist yet.
unpack_archive() {
  local archive="$1" dir="$2" start="bin/hummingbot_quickstart.py"
  mkdir "$dir" || die "Cannot create the folder $dir."
  ( cd "$dir" && tar -xf - ) < "$archive" || die "Cannot unpack the archive into $dir."
  [ -f "$dir/$start" ] \
    || die "The archive has no $start at its top. Make it with 'git archive' and without --prefix."
  # Git for Windows can put Windows line ends into an archive. Linux cannot start such a bot, and its
  # controllers have another hash.
  [ "$(tr -dc '\r' < "$dir/$start" | wc -c)" -eq 0 ] \
    || die "The archive has Windows line ends. Make it with 'git -c core.autocrlf=false archive --format=tar'."
}
