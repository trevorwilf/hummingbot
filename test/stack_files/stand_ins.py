"""Stand-ins for Docker and Git, for the tests of the owner's scripts.

No test builds an image, starts a container or contacts anything. A stand-in is a small shell program in a folder that
comes first on the search path. It writes down how it was called and answers as the real program would, so the scripts
under test run whole and unchanged.
"""

import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BOT_BUILD_SCRIPT = REPO_ROOT / "build_hummingbot_nonkyc.sh"
SYNC_SCRIPT = REPO_ROOT / "sync_controllers.sh"
ENGINE_SCRIPT = REPO_ROOT / "scripts" / "owner" / "build_engine_package.sh"
COMMON_SCRIPT = REPO_ROOT / "scripts" / "owner" / "common.sh"
RETIRED_API_SCRIPT = REPO_ROOT / "Build_hummingbot_api_nonkyc.sh"
RETIRED_BUILD_SCRIPT = REPO_ROOT / "build_hummingbot.sh"

COMMIT = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
OTHER_COMMIT = "f" * 40
IMAGE = "hummingbot-nonkyc:a1b2c3d4e5f6"
IMAGE_ID = "sha256:" + "c" * 64
BASE_DIGEST = "sha256:" + "b" * 64

SETUP_FILE = REPO_ROOT / "setup.py"
SETUP_VERSION = re.search(r'^    version = "([^"]+)"', SETUP_FILE.read_text(encoding="utf-8"), re.M).group(1)
WHEEL = f"hummingbot-{SETUP_VERSION}+nonkyc.a1b2c3d4e-cp312-cp312-linux_x86_64.whl"

# What no script may ask of Docker, as a command of its own or as "docker image ...", "docker container ...".
FORBIDDEN = {"stop", "restart", "kill", "rm", "rmi", "remove", "prune", "push", "pull"}


def resolve_bash():
    """Return an absolute path to a working bash, or None.

    Bare "bash" is not usable via subprocess on Windows: CreateProcess searches
    System32 (where the WSL relay stub lives) before PATH, so the stub wins and
    fails with `execvpe(/bin/bash)`. Resolve to an absolute path and probe it.
    """
    candidates = [shutil.which("bash"), r"C:\Program Files\Git\bin\bash.exe", "/bin/bash"]
    for candidate in candidates:
        if not candidate or not Path(candidate).exists():
            continue
        try:
            probe = subprocess.run(
                [candidate, "-c", "echo hbok"], capture_output=True, text=True, timeout=60
            )
        except OSError:
            continue
        if probe.returncode == 0 and "hbok" in probe.stdout:
            return candidate
    return None


BASH = resolve_bash()

_RECORD = r'''#!/bin/bash
shopt -s nullglob
seen=("@FOLDER@"/calls/*)
shopt -u nullglob
printf '%s\0' "@TOOL@" "$@" > "@FOLDER@/calls/$(printf '%04d' "${#seen[@]}")"
'''

# "docker image ls" and "docker ps" print nothing: there is no such image, and no container runs.
_DOCKER = _RECORD + r'''
@SPECIAL@
case "$1" in
  build)
    docker_file="Dockerfile"
    while [ $# -gt 0 ]; do
      case "$1" in
        --iidfile) id_file="$2"; shift ;;
        --file) docker_file="$2"; shift ;;
      esac
      shift
    done
    cp "$docker_file" "@FOLDER@/Dockerfile.used"
    if [ -f setup/environment.yml ]; then cp setup/environment.yml "@FOLDER@/environment.used"; fi
    printf '%s' "@IMAGE_ID@" > "$id_file"
    ;;
  run)
    case "$*" in
      *version_info*) echo "3.13" ;;
      *--export*)
        printf '%s\n' "# platform: linux-64" "python=3.13.9=h1" "aiohttp=3.13.5=py313" "psycopg2-binary=2.9.11=pypi_0" ;;
      *hbx-wheel*) cat > "@FOLDER@/stdin.tar"; cat "@FOLDER@/wheel.tar" ;;
    esac
    ;;
  save) echo "the image as a file" ;;
esac
exit 0
'''

# The real Git reads the archive if there is one on this computer. Anything but the one harmless command is an error.
_GIT = _RECORD + r'''
if [ "$*" != "get-tar-commit-id" ]; then
  echo "the stand-in for git was asked for: $*" >&2
  exit 99
fi
if [ -n "@REAL_GIT@" ]; then exec "@REAL_GIT@" get-tar-commit-id; fi
head -c 1024 | tail -c +513 | tr -d '\0' | sed -n 's/^52 comment=\([0-9a-f]\{40\}\)$/\1/p' | grep .
'''


class StandIns:
    """A folder of its own for one run of a script, with recording stand-ins for `docker` and `git`.

    `docker` is shell code that runs before the normal answers, for example to let one command fail. The name of the
    folder has a space in it, like the names on the owner's computers.
    """

    def __init__(self, test, docker=""):
        holder = tempfile.TemporaryDirectory(prefix="hb owner ")
        test.addCleanup(holder.cleanup)
        self.folder = Path(holder.name).resolve()
        for name in ("bin", "calls", "tmp"):
            (self.folder / name).mkdir()
        # Windows names have a colon, which separates the entries of a search path. So bash is asked for its own name.
        probe = subprocess.run(
            [BASH, "-c", 'cd "$1" && pwd -P', "bash", self.folder.as_posix()], capture_output=True, text=True
        )
        test.assertEqual(0, probe.returncode, probe.stderr)
        self.shell_folder = probe.stdout.strip()
        self.tool("docker", _DOCKER.replace("@SPECIAL@", docker))
        self.tool("git", _GIT)

    def tool(self, name, program):
        """Put a program on the search path, in front of the real one."""
        real_git = shutil.which("git")
        for mark, value in (
            ("@FOLDER@", self.shell_folder),
            ("@TOOL@", name),
            ("@IMAGE_ID@", IMAGE_ID),
            ("@REAL_GIT@", Path(real_git).as_posix() if real_git else ""),
        ):
            program = program.replace(mark, value)
        path = self.folder / "bin" / name
        path.write_text(program, encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def run(self, script, *arguments, env=None):
        """Run a script with the stand-ins in front of the real tools."""
        return subprocess.run(
            [
                BASH, "-c", 'export PATH="$1:$PATH" TMPDIR="$2"; shift 2; exec "$BASH" "$@"', "run",
                f"{self.shell_folder}/bin", f"{self.shell_folder}/tmp",
                Path(script).as_posix(), *(str(argument) for argument in arguments),
            ],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=self.folder, env={**os.environ, **(env or {})}, timeout=110,
        )

    def calls(self, tool=None):
        """Every call of the stand-ins in order, each as the list of the tool and its arguments."""
        recorded = []
        for path in sorted((self.folder / "calls").iterdir()):
            call = path.read_bytes().decode("utf-8").split("\0")[:-1]
            if tool in (None, call[0]):
                recorded.append(call)
        return recorded

    def docker_commands(self):
        """The names of the Docker commands in order, for example ["image ls", "build", "run", "tag"]."""
        return [
            " ".join(call[1:3]) if call[1] in ("image", "container", "system") else call[1]
            for call in self.calls("docker")
        ]

    def forbidden_commands(self):
        return [name for name in self.docker_commands() if FORBIDDEN & set(name.split())]

    def archive(self, files=None, commit=COMMIT):
        """An archive as `git archive` makes it: the commit is the comment of the global header."""
        path = self.folder / "the bot.tar"
        headers = {"comment": commit} if commit else {}
        with tarfile.open(path, "w", format=tarfile.PAX_FORMAT, pax_headers=headers) as tar:
            for name, data in (source_tree() if files is None else files).items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))
        return path

    def wheel(self, name=WHEEL, data=b"a wheel"):
        """What the container hbx-wheel will return: a tar file with one wheel."""
        with tarfile.open(self.folder / "wheel.tar", "w") as tar:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


def source_tree():
    """A small copy of this repository: its real build files, and a few files for the code."""
    real = (
        "Dockerfile", "setup.py", "pyproject.toml", "setup/environment.yml", "setup/pip_packages.txt",
        "bin/hummingbot_quickstart.py",
    )
    # Reading as text turns the line ends of a Windows checkout into those of the repository.
    files = {name: (REPO_ROOT / name).read_text(encoding="utf-8").encode("utf-8") for name in real}
    files.update({
        "hummingbot/connector/exchange/nonkyc/__init__.py": b"",
        "hummingbot/connector/exchange/nonkyc/nonkyc_exchange.py": b"",
        "hummingbot/connector/exchange/nonkyc/nonkyc_utils.py": b"KEYS = None\n",
        "controllers/__init__.py": b"",
        "controllers/market_making/range_inventory_ladder.py": b"class Ladder:\n    pass\n",
        "controllers/README.md": b"not a controller\n",
    })
    return files


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def manifest_of(files):
    """The manifest the SPEC requires, computed here, not observed: `sha256<2 spaces>relative/path`, by path."""
    return "".join(
        f"{sha256(data)}  {name}\n"
        for name, data in sorted(files.items(), key=lambda item: item[0].encode("utf-8"))
        if name.endswith(".py") and "__pycache__" not in name
    )


def controllers_of(files):
    """The controllers in a source tree, with the names they have below controllers/."""
    return {name[len("controllers/"):]: data for name, data in files.items() if name.startswith("controllers/")}


def write_tree(folder, files):
    for name, data in files.items():
        path = Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return Path(folder)


def read_tree(folder):
    folder = Path(folder)
    return {
        path.relative_to(folder).as_posix(): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()
    }


def _arguments(given, changes, extra):
    """`changes` replaces the value of an argument, or leaves the argument out if the value is None."""
    given.update(changes or {})
    return [part for name, value in given.items() if value is not None for part in (name, value)] + list(extra)


def build_image(stand_ins, *extra, archive=None, changes=None, env=None):
    archive = archive or stand_ins.archive()
    given = {
        "--archive": archive.as_posix(),
        "--commit": COMMIT,
        "--archive-sha256": sha256(archive.read_bytes()),
        "--base-digest": BASE_DIGEST,
        "--build-dir": (stand_ins.folder / "build").as_posix(),
    }
    return stand_ins.run(BOT_BUILD_SCRIPT, *_arguments(given, changes, extra), env=env)


def build_engine_package(stand_ins, *extra, archive=None, changes=None):
    archive = archive or stand_ins.archive()
    given = {
        "--archive": archive.as_posix(),
        "--commit": COMMIT,
        "--archive-sha256": sha256(archive.read_bytes()),
        "--base-digest": BASE_DIGEST,
        "--out": (stand_ins.folder / "out").as_posix(),
    }
    return stand_ins.run(ENGINE_SCRIPT, *_arguments(given, changes, extra))


def copy_controllers(stand_ins, source, dest, *extra, changes=None, env=None):
    given = {"--source": Path(source).as_posix(), "--dest": Path(dest).as_posix(), "--commit": COMMIT}
    return stand_ins.run(SYNC_SCRIPT, *_arguments(given, changes, extra), env=env)
