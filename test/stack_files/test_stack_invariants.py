"""Invariants for the deployment stack files (docker_files/).

CDX-002: the api service used to bind-mount a host-patched copy of
``services/docker_service.py`` over the image's own file. The patched copy was
generated once, on first boot, and then retained forever -- so rebuilt api code
(including the copy-forward hook wiring at docker_service.py:15/:309) never ran.
These tests lock the cutover: no mount, no patch machinery, provenance emitted,
and the env vars the patch used to supply are pinned explicitly.

HB-6.2: the rules of the owner for both stacks (network, login, images, ports, what
is retired), and what the build, the copy of the controllers and the package of the
engine have to prove. The scripts have more tests in test_owner_scripts.py.

Nothing here builds or inspects anything with docker. Where a script runs, docker is
the stand-in of stand_ins.py.
"""

import copy
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from test.stack_files.stand_ins import (
    BASH,
    BOT_BUILD_SCRIPT,
    COMMIT,
    REPO_ROOT,
    RETIRED_API_SCRIPT,
    SYNC_SCRIPT,
    StandIns,
    build_engine_package,
    build_image,
    controllers_of,
    copy_controllers,
    manifest_of,
    read_tree,
    sha256,
    source_tree,
    write_tree,
)

DOCKER_FILES = REPO_ROOT / "docker_files"
VPN_STACK = DOCKER_FILES / "hummingbot stack - vpn"
NO_VPN_STACK = DOCKER_FILES / "hummingbot stack - no vpn"
STACKS = (VPN_STACK, NO_VPN_STACK)

# The image path the removed bind-mount used to shadow.
SHADOWED_TARGET = "/hummingbot-api/services/docker_service.py"

API_INIT_SERVICE = "hummingbot-api-init"
API_SERVICE = "hummingbot-api"
GATEWAY_SERVICE = "gateway"


def read_text(path):
    return path.read_text(encoding="utf-8")


def load_stack(path):
    return yaml.safe_load(read_text(path))


def service_of(stack, name):
    return load_stack(stack)["services"][name]


def command_text(service):
    """docker compose `command:` is either a string or a list of strings."""
    command = service.get("command", "")
    if isinstance(command, list):
        return "\n".join(str(part) for part in command)
    return str(command)


def volume_entries(service):
    """Yield every volume mapping as a string, tolerating the long (dict) form."""
    for entry in service.get("volumes", []) or []:
        if isinstance(entry, dict):
            yield f"{entry.get('source', '')}:{entry.get('target', '')}"
        else:
            yield str(entry)


def env_map(service):
    """Parse the `environment:` list form into a dict."""
    environment = service.get("environment", []) or []
    if isinstance(environment, dict):
        return {str(k): str(v) for k, v in environment.items()}
    parsed = {}
    for item in environment:
        key, _, value = str(item).partition("=")
        # strip trailing inline `# comment` -- compose treats it as part of the
        # value, but these tests only assert on the meaningful prefix.
        parsed[key.strip()] = value.split("#")[0].strip()
    return parsed


class TestStackFilesParse(unittest.TestCase):
    def test_both_stacks_are_valid_yaml_with_services(self):
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                parsed = load_stack(stack)
                self.assertIsInstance(parsed, dict)
                self.assertIn(API_INIT_SERVICE, parsed["services"])
                self.assertIn(API_SERVICE, parsed["services"])


class TestPatchBindMountRemoved(unittest.TestCase):
    """CDX-002 core: the source bind-mount must be gone from both stacks."""

    def test_no_service_mounts_over_docker_service_py(self):
        # Semantic check: walks every service's volumes, so re-adding the mount
        # to ANY service (not just hummingbot-api) fails this test.
        for stack in STACKS:
            services = load_stack(stack)["services"]
            for name, service in services.items():
                for entry in volume_entries(service):
                    with self.subTest(stack=stack.name, service=name):
                        self.assertNotIn(
                            SHADOWED_TARGET,
                            entry,
                            f"{stack.name}: service '{name}' mounts over the image's "
                            f"docker_service.py ({entry!r}); CDX-002 forbids it.",
                        )

    def test_no_patches_docker_service_path_in_text(self):
        # Text-level backstop: catches the mount re-added in a form the YAML
        # walk above would not model (e.g. a commented-out line being restored).
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                self.assertNotIn("patches/docker_service.py", read_text(stack))

    def test_patch_script_machinery_absent(self):
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                text = read_text(stack)
                self.assertNotIn("PATCH_SCRIPT", text)
                self.assertNotIn("PATCH_DIR", text)
                self.assertNotIn("_get_bot_network_mode", text)
                self.assertNotIn("UPSTREAM_REF", text)

    def test_upstream_changed_warning_banner_absent(self):
        # The banner was unreachable anyway (the checksum was written before the
        # retain decision), but it must not survive the cutover.
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                self.assertNotIn("UPSTREAM docker_service.py HAS CHANGED", read_text(stack))


class TestProvenanceEmitted(unittest.TestCase):
    """Boot provenance makes runtime-source-vs-image verification a log read.

    Static locks on the EXACT emission forms. Asserting that the words appear
    somewhere is not enough: pointing DS_FILE at the wrong file, or grepping for
    a symbol that cannot exist, leaves every word of the output in place while
    the emitted value becomes a lie. Each assertion below names the relationship
    (which file is hashed, which symbol is counted), not just the vocabulary.
    """

    def test_api_init_emits_provenance_for_docker_service(self):
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                command = command_text(service_of(stack, API_INIT_SERVICE))
                self.assertIn("[provenance]", command)
                self.assertRegex(
                    command,
                    re.compile(r'^\s*DS_FILE="\$\$API_ROOT/services/docker_service\.py"\s*$', re.M),
                    "the hashed file must BE services/docker_service.py",
                )
                self.assertRegex(
                    command,
                    re.compile(
                        r'^\s*echo "\[provenance\] services/docker_service\.py '
                        r'\$\$\(provenance_hash "\$\$DS_FILE"\)',
                        re.M,
                    ),
                    "the docker_service.py provenance line must hash DS_FILE itself",
                )
                self.assertIn("sha256sum", command)
                self.assertIn("md5sum", command)

    def test_provenance_reports_seed_resume_state_counts(self):
        # seed_resume_state is DEFINED in services/resume_service.py:1462 and
        # imported/called by docker_service.py:15/:309 -- the wiring the retained
        # patch used to shadow. Provenance attests to both files.
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                command = command_text(service_of(stack, API_INIT_SERVICE))
                self.assertRegex(
                    command,
                    re.compile(r'^\s*RS_FILE="\$\$API_ROOT/services/resume_service\.py"\s*$', re.M),
                    "the definition count must be taken over services/resume_service.py",
                )
                # The closing quote is the anchor: a widened or fabricated grep
                # pattern (e.g. 'def seed_resume_state_DOES_NOT_EXIST') no longer
                # matches these, so a count that can only ever be 0 fails here.
                self.assertIn(
                    """seed_resume_state_refs=$$(grep -c 'seed_resume_state' "$$DS_FILE" || true)""",
                    command,
                )
                self.assertIn(
                    """seed_resume_state_defs=$$(grep -c 'def seed_resume_state' "$$RS_FILE" || true)""",
                    command,
                )


class TestApiInitUnrelatedDutiesPreserved(unittest.TestCase):
    """Removal had to be surgical: api-init's seeding duties must survive.

    Counting occurrences of `version_aware_seed` is not enough -- the name
    survives inside a comment, a `:` no-op or a quoted string while the seed
    never runs. Each duty is locked to its anchored, executable command form.
    """

    # (source var, destination var, fingerprint tag) for each retained duty.
    SEED_DUTIES = (
        ("CTRL_SRC", "CTRL_DST", "api-ctrl"),
        ("SCRIPTS_SRC", "SCRIPTS_DST", "api-scripts"),
        ("CONF_SRC", "CONF_DST", "api-conf"),
    )

    def test_version_aware_seeds_still_present(self):
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                command = command_text(service_of(stack, API_INIT_SERVICE))
                self.assertIn("seed_helpers.sh", command)
                self.assertIn("fingerprint_dir", command)
                for src, dst, tag in self.SEED_DUTIES:
                    # Anchored to start-of-line: the call must be the command the
                    # line executes, not text embedded in something inert.
                    pattern = re.compile(
                        rf'^\s*version_aware_seed "\$\${src}" "\$\${dst}" '
                        rf'"{tag}-\$\$API_VERSION"\s*$',
                        re.M,
                    )
                    self.assertRegex(
                        command,
                        pattern,
                        f"{stack.name}: api-init must still invoke version_aware_seed for "
                        f"{src} -> {dst}; removal of the patch machinery had to be surgical.",
                    )


class TestPatchSuppliedEnvPinned(unittest.TestCase):
    """Equivalence gate: behaviour the patch supplied must now come from the stack.

    The removed patch hard-coded its own fallbacks inside the injected helpers.
    The image's source (services/docker_service.py:46-72) reads the same values
    from the environment but with DIFFERENT defaults, so any value the stack does
    not pin explicitly would silently change on cutover.
    """

    def test_bot_network_mode_pinned_in_both_stacks(self):
        # Patch default was "none"; image source default is "host" (a VPN leak in
        # the vpn stack). Both stacks must set the var so the default is unreachable.
        # Exact equality, not containment: "none-typo" contains "none" but is not
        # the patch's fail-closed fallback, and docker_service.py passes whatever
        # it resolves straight to containers.run(network_mode=...).
        expected = {
            VPN_STACK: "${DOCKER_BOT_NETWORK_MODE:-none}",
            # No host override there: any other network would be a way around the gate.
            NO_VPN_STACK: "container:hummingbot-us-net",
        }
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                value = env_map(service_of(stack, API_SERVICE)).get("DOCKER_BOT_NETWORK_MODE")
                self.assertEqual(
                    expected[stack],
                    value,
                    f"{stack.name}: DOCKER_BOT_NETWORK_MODE must pin the exact fallback the "
                    f"removed patch supplied.",
                )

    def test_compose_service_prefix_pinned_in_both_stacks(self):
        # The patch defaulted this to "hummingbot-bot" (vpn) / "hummingbot-us-bot"
        # (no-vpn); the image source defaults to "hummingbot-bot" for both. Only
        # the vpn stack pinned it, so the no-vpn com.docker.compose.service label
        # would have silently changed from hummingbot-us-bot-* to hummingbot-bot-*.
        expected = {VPN_STACK: "hummingbot-bot", NO_VPN_STACK: "hummingbot-us-bot"}
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                value = env_map(service_of(stack, API_SERVICE)).get("COMPOSE_SERVICE_PREFIX")
                self.assertEqual(
                    expected[stack],
                    value,
                    f"{stack.name}: COMPOSE_SERVICE_PREFIX must be pinned to preserve "
                    f"the compose labels the removed patch produced.",
                )

    def test_compose_project_name_pinned_in_both_stacks(self):
        # _get_compose_labels adds the com.docker.compose.* labels only when this
        # resolves non-empty. A raw `${SOMETHING_UNSET}` is truthy as YAML text but
        # compose resolves it to "", silently dropping every compose label, so the
        # literal project identity is asserted rather than mere non-emptiness.
        expected = {VPN_STACK: "hummingbot_stack_1", NO_VPN_STACK: "hummingbot-us"}
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                value = env_map(service_of(stack, API_SERVICE)).get("COMPOSE_PROJECT_NAME")
                self.assertEqual(
                    expected[stack],
                    value,
                    f"{stack.name}: COMPOSE_PROJECT_NAME must be the literal project name so "
                    f"spawned bots keep their pre-cutover compose labels.",
                )


class TestEveryPasswordHasItsOwnName(unittest.TestCase):
    """The passwords were all the same for a long time, so nobody noticed a service that took the wrong one."""

    def test_the_keys_are_encrypted_with_the_same_password_everywhere(self):
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                api = env_map(service_of(stack, API_SERVICE))["HBOT_API_CONFIG_PASSWORD"]
                self.assertTrue(api.startswith("${CONFIG_PASSWORD:"), api)
                if stack == VPN_STACK:  # in the other one the API itself does what this service does
                    self.assertEqual(api, env_map(service_of(stack, "hummingbot-password-init"))["CONFIG_PASSWORD"])

    def test_the_password_of_the_keys_is_on_no_command_line(self):
        self.assertNotIn("hummingbot-password-init", load_stack(NO_VPN_STACK)["services"])
        for stack in (VPN_STACK,):
            with self.subTest(stack=stack.name):
                command = command_text(service_of(stack, "hummingbot-password-init"))
                self.assertIn("os.environ.get('CONFIG_PASSWORD')", command)
                self.assertNotIn("$$PW", command)
                self.assertNotIn("$${CONFIG_PASSWORD", command)

    def test_each_variable_goes_only_where_it_belongs(self):
        belongs = {"POSTGRES_PASSWORD": r"POSTGRES_PASSWORD|\w*DATABASE_URL|POSTGRES_URL", "MONGO_ROOT_PASSWORD": r"MONGO_\w+",
                   "CONFIG_PASSWORD": r"CONFIG_PASSWORD|HBOT_API_CONFIG_PASSWORD",
                   "HBOT_API_PASSWORD": r"HBOT_API_PASSWORD|PASSWORD|HUMMINGBOT_PASSWORD|BACKEND_API_PASSWORD"}
        for stack in STACKS:
            for name, service in load_stack(stack)["services"].items():
                for key, value in env_map(service).items():
                    for variable in re.findall(r"\$\{(\w+)", value):
                        if variable in belongs:
                            with self.subTest(stack=stack.name, service=name, key=key):
                                self.assertRegex(key, f"^(?:{belongs[variable]})$")


@unittest.skipIf(BASH is None, "no working bash available to syntax-check api-init")
class TestApiInitShellIsValid(unittest.TestCase):
    """The api-init command is shell; YAML validity does not imply shell validity."""

    def test_api_init_command_passes_bash_syntax_check(self):
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                # compose escapes a literal '$' as '$$'; undo it to recover the
                # script the container actually runs.
                script = command_text(service_of(stack, API_INIT_SERVICE)).replace("$$", "$")
                with tempfile.NamedTemporaryFile(
                    "w", suffix=".sh", delete=False, encoding="utf-8", newline="\n"
                ) as handle:
                    handle.write(script)
                    script_path = handle.name
                try:
                    result = subprocess.run(
                        [BASH, "-n", Path(script_path).as_posix()], capture_output=True, text=True
                    )
                    self.assertEqual(
                        0, result.returncode, f"{stack.name} api-init shell error: {result.stderr}"
                    )
                finally:
                    Path(script_path).unlink(missing_ok=True)


@unittest.skipIf(BASH is None, "no working bash available to execute the seeding")
class TestSeedingLeavesTheFilesOfTheBotsAlone(unittest.TestCase):
    """A new API image would once have replaced the tested v2_with_controllers.py of the bots by its own copy."""

    def test_only_an_empty_folder_is_seeded(self):
        for stack in STACKS:
            script = command_text(service_of(stack, API_INIT_SERVICE)).replace("$$", "$")
            for name, folder in (("CTRL", "controllers"), ("SCRIPTS", "scripts")):
                block = re.search(rf"^{name}_DST=.*?^fi$", script, re.M | re.S).group(0)
                for state, seeded in (("missing", True), ("empty", True), ("used", False)):
                    with self.subTest(stack=stack.name, folder=folder, state=state), \
                            tempfile.TemporaryDirectory() as base:
                        target = Path(base) / "api" / "data" / "bots" / folder
                        if state != "missing":
                            target.mkdir(parents=True)
                        if state == "used":
                            (target / "v2_with_controllers.py").write_text("the tested one")
                        shell = "\n".join([
                            "set -eu", f'BASE="{Path(base).as_posix()}"', f"{name}_SRC=/image", "API_VERSION=new",
                            'version_aware_seed() { echo "SEEDED $1"; }', block])
                        result = subprocess.run([BASH, "-c", shell], capture_output=True, text=True, encoding="utf-8")
                        self.assertEqual(0, result.returncode, result.stderr)
                        self.assertEqual(seeded, "SEEDED /image" in result.stdout, result.stdout)

    def test_the_folder_of_the_docker_policy_belongs_to_root_alone_again(self):
        """hummingbot-seed opens it to everybody at every start. The policy did not start again then (2026-12-25).

        The other stack has the folder elsewhere, and opens nothing (test_us_stack.py)."""
        for stack in (VPN_STACK,):
            script = command_text(service_of(stack, API_INIT_SERVICE)).replace("$$", "$")
            block = re.search(r'^if \[ -d "\$BASE/\.api-policy-mounts" \].*?^fi$', script, re.M | re.S)
            self.assertGreater(block.start(), script.rindex("chmod -R 777"))
            for there in (True, False):
                with self.subTest(stack=stack.name, there=there), tempfile.TemporaryDirectory() as base:
                    if there:
                        (Path(base) / ".api-policy-mounts").mkdir()
                    shell = "\n".join([
                        "set -eu", f'BASE="{Path(base).as_posix()}"', 'chmod() { echo "CHMOD $1 ${2##*/}"; }', block.group(0)])
                    result = subprocess.run([BASH, "-c", shell], capture_output=True, text=True, encoding="utf-8")
                    self.assertEqual((0, "CHMOD 700 .api-policy-mounts" if there else ""),
                                     (result.returncode, result.stdout.strip()), result.stderr)


@unittest.skipIf(BASH is None, "no working bash available to execute provenance block")
class TestProvenanceBlockBehaviour(unittest.TestCase):
    """Execute the real provenance shell against a fake image tree.

    Only the candidate-root search line is rewritten (the real roots are absolute
    container paths that cannot exist on a test host); the hashing, grepping and
    emission under test are the stack's own text.
    """

    ROOT_LOOP = re.compile(r"for candidate in \\\n.*?; do\n", re.DOTALL)

    def _provenance_block(self, stack):
        command = command_text(service_of(stack, API_INIT_SERVICE)).replace("$$", "$")
        start = command.index('API_ROOT=""')
        end_marker = "# --- 2. Version-aware seed: controllers ---" if stack is VPN_STACK else 'CTRL_SRC=""'
        return command[start:command.index(end_marker)]

    def _path_for_bash(self, path):
        """Render a path in the form bash's PATH understands.

        On Windows `as_posix()` still yields `C:/...`, and the drive-letter colon
        is a PATH separator -- the entry would silently never be searched. The bash
        that runs the script is asked for its own name of the folder. `cygpath` is
        not: it is a separate program, and it has answered `/cygdrive/c/...` where
        this bash could not open such a path.
        """
        probe = subprocess.run(
            [BASH, "-c", 'cd "$1" && pwd -P', "bash", path], capture_output=True, text=True
        )
        self.assertEqual(0, probe.returncode, f"bash cannot enter {path}: {probe.stderr}")
        return probe.stdout.strip()

    def _md5_only_path(self, tmpdir):
        """Build a PATH exposing md5sum/awk/grep but NOT sha256sum.

        Forces provenance_hash down its md5 branch. Wrapper scripts (not copies)
        so the real tools do the work and the digest stays trustworthy.
        """
        bindir = Path(tmpdir) / "shim-bin"
        bindir.mkdir()
        for tool in ("md5sum", "awk", "grep"):
            probe = subprocess.run([BASH, "-c", f"command -v {tool}"], capture_output=True, text=True)
            if probe.returncode != 0 or not probe.stdout.strip():
                self.skipTest(f"{tool} unavailable; cannot build an md5-only PATH")
            wrapper = bindir / tool
            wrapper.write_text(
                f'#!/bin/sh\nexec "{probe.stdout.strip()}" "$@"\n', encoding="utf-8", newline="\n"
            )
            wrapper.chmod(0o755)
        shim = self._path_for_bash(bindir.as_posix())
        # The experiment is only meaningful if sha256sum is genuinely unreachable.
        leaked = subprocess.run(
            [BASH, "-c", f'export PATH="{shim}"; command -v sha256sum'],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(
            0, leaked.returncode, "shim PATH still exposes sha256sum; md5 branch unreachable"
        )
        # ...and only if the shims are found: an entry bash cannot open hides every tool.
        for tool in ("md5sum", "awk", "grep"):
            found = subprocess.run(
                [BASH, "-c", f'export PATH="{shim}"; command -v {tool}'], capture_output=True, text=True
            )
            self.assertEqual(f"{shim}/{tool}", found.stdout.strip(), f"bash does not find the {tool} shim")
        return shim

    def _run(self, stack, fake_root, path_shim=None):
        block = self._provenance_block(stack)
        rewritten, count = self.ROOT_LOOP.subn(f'for candidate in "{fake_root}"; do\n', block)
        self.assertEqual(1, count, f"{stack.name}: candidate-root loop not found to rewrite")
        preamble = f'export PATH="{path_shim}"\n' if path_shim else ""
        script = f'set -eu\nAPI_VERSION=test-fingerprint\n{preamble}{rewritten}\n'
        with tempfile.NamedTemporaryFile(
            "w", suffix=".sh", delete=False, encoding="utf-8", newline="\n"
        ) as handle:
            handle.write(script)
            script_path = handle.name
        try:
            result = subprocess.run(
                [BASH, Path(script_path).as_posix()], capture_output=True, text=True
            )
            self.assertEqual(0, result.returncode, f"{stack.name}: {result.stderr}")
            # A tool that fails inside "$(...)" leaves the exit code at 0, so its message
            # is kept for the assertions on the output.
            self.shell_errors = result.stderr
            return result.stdout
        finally:
            Path(script_path).unlink(missing_ok=True)

    def test_provenance_emits_real_hash_and_counts(self):
        import hashlib

        for stack in STACKS:
            with self.subTest(stack=stack.name):
                with tempfile.TemporaryDirectory() as tmp:
                    services = Path(tmp) / "services"
                    services.mkdir()
                    docker_service = b"from services.resume_service import seed_resume_state\nawait seed_resume_state(x)\n"
                    resume_service = b"async def seed_resume_state(\n    arg,\n):\n    pass\n"
                    (services / "docker_service.py").write_bytes(docker_service)
                    (services / "resume_service.py").write_bytes(resume_service)

                    out = self._run(stack, Path(tmp).as_posix())

                    self.assertIn(f"sha256:{hashlib.sha256(docker_service).hexdigest()}", out)
                    self.assertIn(f"sha256:{hashlib.sha256(resume_service).hexdigest()}", out)
                    # 2 references in docker_service.py, 1 definition in resume_service.py
                    self.assertIn("seed_resume_state_refs=2", out)
                    self.assertIn("seed_resume_state_defs=1", out)
                    self.assertIn("image_fingerprint=test-fingerprint", out)

    def test_provenance_falls_back_to_md5_when_sha256sum_unavailable(self):
        # The human's post-merge gate is a log read, so the fallback must emit a
        # real, file-specific digest on an image without coreutils sha256sum --
        # exactly the environment where the sha256 branch cannot cover it.
        import hashlib

        for stack in STACKS:
            with self.subTest(stack=stack.name):
                with tempfile.TemporaryDirectory() as tmp:
                    services = Path(tmp) / "services"
                    services.mkdir()
                    docker_service = b"from services.resume_service import seed_resume_state\n"
                    resume_service = b"async def seed_resume_state(arg):\n    pass\n"
                    (services / "docker_service.py").write_bytes(docker_service)
                    (services / "resume_service.py").write_bytes(resume_service)

                    shim = self._md5_only_path(tmp)
                    out = self._run(stack, Path(tmp).as_posix(), path_shim=shim)
                    self.assertEqual("", self.shell_errors, out)

                    # Digest tied to its file: a fabricated constant fails both.
                    self.assertIn(
                        f"services/docker_service.py md5:{hashlib.md5(docker_service).hexdigest()}",
                        out,
                    )
                    self.assertIn(
                        f"services/resume_service.py md5:{hashlib.md5(resume_service).hexdigest()}",
                        out,
                    )
                    self.assertNotIn("sha256:", out)
                    self.assertNotIn("hash-unavailable", out)

    def test_provenance_warns_when_docker_service_missing_from_image(self):
        # Fail-loud: the human's post-merge gate is a log read, so a missing file
        # must announce itself rather than emit nothing.
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                with tempfile.TemporaryDirectory() as tmp:
                    out = self._run(stack, Path(tmp).as_posix())
                    self.assertIn("[provenance] WARNING", out)
                    self.assertIn("UNVERIFIED", out)


# ── HB-6.2: the rules of the owner for the stack files ───────────────────────

# Services that work only on files or on the Docker socket.
NO_NETWORK = {
    "autoheal", "autoheal-docker-proxy", "dozzle-docker-proxy", "hummingbot-seed", "hummingbot-api-init",
    "hummingbot-password-init"}

# Services that talk to anything, also to each other. In the VPN stack all of them share the network of gluetun.
BEHIND_VPN = {
    "wait-for-vpn", "hummingbot-api-migrate", "hummingbot", "postgres", "emqx", "hummingbot-api", "hummingbot-mcp",
    "dashboard", "purse-panel", "caddy-mcp", "condor", "dozzle", "jupyter", "mongodb", "candle-ingest",
    "tax-collector", "salvium-wallet-rpc",
}

# Which variable of .env gives a service its image.
IMAGE_VARIABLES = {
    "hummingbot": "HUMMINGBOT_BOT_IMAGE",
    "hummingbot-password-init": "HUMMINGBOT_BOT_IMAGE",
    "hummingbot-api-init": "HUMMINGBOT_API_IMAGE",
    "hummingbot-api-migrate": "HUMMINGBOT_API_IMAGE",
    "hummingbot-api": "HUMMINGBOT_API_IMAGE",
    "dashboard": "HUMMINGBOT_DASHBOARD_IMAGE",
    "purse-panel": "HUMMINGBOT_DASHBOARD_IMAGE",
    "condor": "HUMMINGBOT_CONDOR_IMAGE",
    "hummingbot-mcp": "HUMMINGBOT_MCP_IMAGE",
    "caddy-mcp": "HUMMINGBOT_CADDY_IMAGE",
}

# The only image with a moving tag. It is built on the NAS by a project of its own, which gives it no other name and is
# not part of this upgrade. `pull_policy: never` keeps a pull from replacing it.
MOVING_TAGS = {
    "tax-collector": "tax-collector:latest",
}

# An exact release instead of a digest.
EXACT_RELEASES = {"gluetun": "qmcgaw/gluetun:v3.41.1", "salvium-wallet-rpc": "salvium-wallet-rpc:v1.2.0"}

RETIRED_SERVICES = {GATEWAY_SERVICE, "gateway-init", "mongo-express"}


def network_faults(services):
    """What breaks the rule that the VPN stack reaches the internet only through gluetun."""
    faults = []
    for name, service in services.items():
        if name == "gluetun":
            expected = None
        elif name in NO_NETWORK:
            expected = "none"
        elif name in BEHIND_VPN:
            expected = "service:gluetun"
        else:
            faults.append(f"{name} is in neither list")
            continue
        if service.get("network_mode") != expected:
            faults.append(f"{name} has the network mode {service.get('network_mode')}")
        if "networks" in service:
            faults.append(f"{name} joins a network")
        if "ports" in service and name != "gluetun":
            faults.append(f"{name} has ports")
    return faults


def required_variables(stack):
    return set(re.findall(r"\$\{(\w+):\?", read_text(stack)))


def comments_of(stack):
    """The comments of a stack file as one line of text."""
    lines = (line.strip() for line in read_text(stack).splitlines())
    return " ".join(" ".join(line.lstrip("#") for line in lines if line.startswith("#")).split())


# The one network of the VPN stack. The firewall of the NAS lets only the tunnel out of the bridge of this name, and Docker
# would give it another name each time it is made.
ONLY_NETWORK = {"default": {"enable_ipv6": False, "driver_opts": {"com.docker.network.bridge.name": "br-hummingbot"}}}


class TestVpnNetworkRule(unittest.TestCase):
    """All traffic that leaves through the router goes through the VPN, without exception."""

    def test_every_service_is_behind_the_vpn_or_has_no_network(self):
        parsed = load_stack(VPN_STACK)
        self.assertEqual([], network_faults(parsed["services"]))
        self.assertEqual(ONLY_NETWORK, parsed["networks"])
        # A name that is no longer in the file would let a new service of that name in unseen.
        self.assertEqual(NO_NETWORK | BEHIND_VPN | {"gluetun"}, set(parsed["services"]))

    def test_no_service_can_send_raw_packets(self):
        """They would pass by the firewall of the VPN container, whose network all of them share."""
        services = load_stack(VPN_STACK)["services"]
        for name, service in services.items():
            # The VPN container needs them for its own checks. The wallet service has a user of its own and no rights.
            if name not in ("gluetun", "salvium-wallet-rpc"):
                with self.subTest(name):
                    self.assertIn(service.get("cap_drop"), (["NET_RAW"], ["ALL"]))
                    self.assertNotIn("cap_add", service)
                    self.assertNotIn("privileged", service)
        self.assertEqual(["NET_ADMIN"], services["gluetun"]["cap_add"])

    def test_the_dashboard_asks_for_a_login(self):
        """The owner's decision D16. Whoever opens its pages acts with the API's own login."""
        environment = load_stack(VPN_STACK)["services"]["dashboard"]["environment"]
        self.assertIn("AUTH_SYSTEM_ENABLED=True", environment)

    def test_the_firewall_of_the_nas_goes_with_the_stack_file(self):
        """It knows the stack only by the name of the bridge, the ports and the port of the tunnel."""
        guard = (REPO_ROOT / "scripts" / "owner" / "docker_policy" / "hummingbot-lan-guard.nft.template").read_text(
            encoding="utf-8")
        parsed = load_stack(VPN_STACK)
        guarded = {int(port) for port in re.search(r"elements = \{([\d, ]+)\}", guard).group(1).split(",")}
        published = {int(str(port).split(":")[0]) for port in parsed["services"]["gluetun"]["ports"]}
        self.assertLessEqual(published, guarded)
        bridge = parsed["networks"]["default"]["driver_opts"]["com.docker.network.bridge.name"]
        bridges = f'{{ "{bridge}", "@OLD_BRIDGE@" }}'
        self.assertIn(f'iifname {bridges} oifname "@UPLINK@" goto egress', guard)
        self.assertIn(f'iifname "@UPLINK@" oifname {bridges} goto ingress', guard)
        self.assertIn("udp dport 51820", guard)

    def test_the_bot_to_work_with_by_hand_does_not_start_with_the_stack(self):
        services = load_stack(VPN_STACK)["services"]
        self.assertEqual({"hummingbot": ["manual"]}, {
            name: service["profiles"] for name, service in services.items() if "profiles" in service})

    def test_the_check_finds_every_way_around_the_vpn(self):
        services = load_stack(VPN_STACK)["services"]
        for name, change in (
            ("hummingbot", {"network_mode": "bridge"}),
            ("hummingbot-api", {"network_mode": "host"}),
            ("condor", {"network_mode": None}),
            ("hummingbot-seed", {"network_mode": "bridge"}),
            ("gluetun", {"network_mode": "host"}),
            ("dashboard", {"networks": ["default"]}),
            ("postgres", {"ports": ["5432:5432"]}),
            ("a-new-service", {"network_mode": "service:gluetun"}),
            ("another-new-service", {"network_mode": "none"}),
        ):
            with self.subTest(service=name, change=change):
                changed = copy.deepcopy(services)
                changed.setdefault(name, {}).update(change)
                faults = network_faults(changed)
                self.assertEqual(1, len(faults), faults)
                self.assertTrue(faults[0].startswith(f"{name} "), faults)

    def test_the_other_stack_uses_its_own_network_only(self):
        """Only its gate has a way out. test_us_stack.py says more about it."""
        for name, service in load_stack(NO_VPN_STACK)["services"].items():
            with self.subTest(service=name):
                if name in ("gate", "net"):
                    self.assertNotIn("network_mode", service)
                    self.assertEqual({"inside", "outside"} if name == "gate" else {"inside"}, set(service["networks"]))
                else:
                    self.assertEqual("none" if name in NO_NETWORK else "service:net", service.get("network_mode"))
                    self.assertNotIn("networks", service)
                if name != "gate":
                    self.assertNotIn("ports", service)


def entries_for(variable, entries):
    """The entries of an environment list for one variable. Without a value, Compose takes the one of the host."""
    return [str(entry) for entry in entries if str(entry).partition("=")[0].strip() == variable]


class TestLoginBypassIsOff(unittest.TestCase):
    """The owner forces the login bypass of the API off on the NAS."""

    # Exactly once: with two entries the last one would count.
    REQUIRED = {
        "HBOT_API_DEBUG_MODE": ["HBOT_API_DEBUG_MODE=false"],
        "HBOT_API_DEPLOYMENT": ["HBOT_API_DEPLOYMENT=nas"],
    }

    def test_debug_mode_is_the_literal_false_and_the_deployment_is_nas(self):
        for stack in STACKS:
            for name, service in load_stack(stack)["services"].items():
                entries = service.get("environment", [])
                with self.subTest(stack=stack.name, service=name):
                    if name == API_SERVICE:
                        for variable, required in self.REQUIRED.items():
                            self.assertEqual(required, entries_for(variable, entries))
                    else:
                        self.assertFalse([entry for entry in entries if "DEBUG_MODE" in str(entry)])

    def test_the_check_finds_an_entry_that_would_take_its_place(self):
        for stack in STACKS:
            entries = service_of(stack, API_SERVICE)["environment"]
            for variable, required in self.REQUIRED.items():
                for added in (variable, f"{variable}=", f"{variable}=${{{variable}}}", f"{variable} =true"):
                    with self.subTest(stack=stack.name, added=added):
                        self.assertNotEqual(required, entries_for(variable, [*entries, added]))


REQUIRED_PASSWORDS = {"HBOT_API_PASSWORD", "CONFIG_PASSWORD", "MONGO_ROOT_PASSWORD", "JUPYTER_TOKEN"}


class TestNoKnownPassword(unittest.TestCase):
    """A password that is missing in the settings stops the stack. It used to become "admin" or "hbot" without a word."""

    def test_no_password_of_the_vpn_stack_has_a_fallback(self):
        text = VPN_STACK.read_text(encoding="utf-8")
        with_a_fallback = re.findall(r"(?<!\$)\$\{(\w*(?:PASSWORD|TOKEN|SECRET|_KEY))(?::?-)([^}]+)\}", text)
        self.assertEqual([], with_a_fallback)

    def test_the_stack_does_not_start_without_them(self):
        text = VPN_STACK.read_text(encoding="utf-8")
        for name in sorted(REQUIRED_PASSWORDS):
            with self.subTest(name):
                self.assertIn(f"${{{name}:?{name} is not set}}", text)


class TestDockerIsOutOfReach(unittest.TestCase):
    """Whoever can write to Docker's socket is root on the NAS. There, only two small programs without a network have it,
    and the API gets the socket of the policy in scripts/owner/docker_policy."""

    PROXIES = {"autoheal-docker-proxy", "dozzle-docker-proxy"}

    def setUp(self):
        self.services = load_stack(VPN_STACK)["services"]

    def test_only_the_two_proxies_have_the_socket_of_docker(self):
        with_docker = {
            name for name, service in self.services.items()
            if any("docker.sock" in str(volume).split(":")[0] for volume in service.get("volumes") or [])}
        self.assertEqual(self.PROXIES, with_docker)
        for name in self.PROXIES:
            with self.subTest(name):
                service = self.services[name]
                self.assertEqual(("none", True, ["ALL"]), (
                    service["network_mode"], service["read_only"], service["cap_drop"]))

    def test_the_others_use_the_filtered_sockets(self):
        for name, setting, folder in (
            ("autoheal", "DOCKER_SOCK=/run/filtered/docker.sock", "/socket-policy/autoheal:/run/filtered:ro"),
            ("dozzle", "DOCKER_HOST=unix:///run/filtered/docker.sock", "/socket-policy/dozzle:/run/filtered:ro"),
            (API_SERVICE, "DOCKER_HOST=unix:///run/hummingbot-docker/docker.sock",
             "/api-socket-policy/run:/run/hummingbot-docker:ro"),
        ):
            with self.subTest(name):
                service = self.services[name]
                self.assertIn(setting, service["environment"])
                self.assertIn("/mnt/sharedrive/.hummingbot-hardening" + folder, service["volumes"])

    def test_no_service_can_get_new_privileges(self):
        for name, service in self.services.items():
            with self.subTest(name):
                self.assertEqual(["no-new-privileges:true"], service.get("security_opt"))


class TestImages(unittest.TestCase):
    def test_every_image_is_fixed_or_comes_from_a_required_variable(self):
        for stack in STACKS:
            for name, service in load_stack(stack)["services"].items():
                with self.subTest(stack=stack.name, service=name):
                    self.assertNotIn("build", service)
                    if name in IMAGE_VARIABLES:
                        variable = IMAGE_VARIABLES[name]
                        self.assertEqual(f"${{{variable}:?{variable} is not set}}", service["image"])
                    elif name in MOVING_TAGS or name in EXACT_RELEASES:
                        self.assertEqual({**MOVING_TAGS, **EXACT_RELEASES}[name], service["image"])
                    else:
                        self.assertRegex(service["image"], r"^[\w./-]+@sha256:[0-9a-f]{64}$")

    def test_the_image_that_waits_for_the_vpn(self):
        self.assertEqual(
            "alpine@sha256:25109184c71bdad752c8312a8623239686a9a2071e8825f20acb8f2198c3f659",
            service_of(VPN_STACK, "wait-for-vpn")["image"],
        )

    def test_a_local_image_is_never_pulled(self):
        for stack in STACKS:
            for name, service in load_stack(stack)["services"].items():
                variable = IMAGE_VARIABLES.get(name)
                if variable in ("HUMMINGBOT_BOT_IMAGE", "HUMMINGBOT_API_IMAGE") or name in MOVING_TAGS:
                    with self.subTest(stack=stack.name, service=name):
                        self.assertEqual("never", service.get("pull_policy"))

    def test_the_api_starts_bots_from_the_image_of_the_bot(self):
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                self.assertEqual(
                    "${HUMMINGBOT_BOT_IMAGE:?HUMMINGBOT_BOT_IMAGE is not set}",
                    env_map(service_of(stack, API_SERVICE)).get("DOCKER_BOT_IMAGE"),
                )


class TestPorts(unittest.TestCase):
    VPN_PORTS = {"8501", "8080", "27017", "8100", "8888", "5432", "9443", "8503"}

    def test_the_vpn_stack_publishes_and_opens_the_same_ports(self):
        gluetun = service_of(VPN_STACK, "gluetun")
        self.assertEqual(sorted(f"{port}:{port}" for port in self.VPN_PORTS), sorted(gluetun["ports"]))
        opened = env_map(gluetun)["FIREWALL_INPUT_PORTS"].split(",")
        self.assertEqual(sorted(self.VPN_PORTS), sorted(opened))

    def test_the_other_stack_publishes_the_same_ports_as_before(self):
        services = load_stack(NO_VPN_STACK)["services"]
        published = {name: service["ports"] for name, service in services.items() if "ports" in service}
        # The two pages, at the same address as before. The API and the console of the broker are not published any more, as
        # in the stack with the VPN.
        self.assertEqual({"gate": ["8502:8502", "8504:8504"]}, published)

    def test_both_files_say_that_the_ports_are_not_protected_here(self):
        # Owner decision D5: "only this PC" is a rule in the firewall of the NAS.
        for stack in STACKS:
            with self.subTest(stack=stack.name):
                comments = comments_of(stack)
                self.assertIn("ublishing a port alone protects nothing", comments)
                rule = '"Only this PC" is a firewall rule on the NAS (owner decision D5). It is not in this file.'
                self.assertIn(rule, comments)


class TestRetiredServices(unittest.TestCase):
    def test_no_retired_service_is_left(self):
        for stack in STACKS:
            for name, service in load_stack(stack)["services"].items():
                with self.subTest(stack=stack.name, service=name):
                    self.assertNotIn(name, RETIRED_SERVICES)
                    self.assertFalse(RETIRED_SERVICES & set(service.get("depends_on", [])))

    def test_the_folders_of_the_gateway_are_named_and_not_mounted(self):
        comments = comments_of(VPN_STACK)
        self.assertIn("folders are not touched and stay on the share", comments)
        for folder in ("conf", "logs", "certs"):
            self.assertIn(f"/mnt/sharedrive/apps/hummingbot/gateway/{folder}", comments)


class TestEnvironmentExample(unittest.TestCase):
    """docker_files/.env.example, the only environment file in this repository."""

    @staticmethod
    def _example():
        lines = read_text(DOCKER_FILES / ".env.example").splitlines()
        pairs = (line.partition("=") for line in lines if line.strip() and not line.startswith("#"))
        return {name.strip(): value.strip() for name, _, value in pairs}

    def test_it_names_every_required_variable_with_a_placeholder(self):
        example = self._example()
        required = required_variables(VPN_STACK) | required_variables(NO_VPN_STACK)
        self.assertEqual(set(IMAGE_VARIABLES.values()) | REQUIRED_PASSWORDS, required)
        self.assertLessEqual(REQUIRED_PASSWORDS, set(example))  # without a value, see the next test
        for name in sorted(IMAGE_VARIABLES.values()):
            with self.subTest(variable=name):
                self.assertRegex(example.get(name, ""), r"^[\w./-]+(:0{12}|@sha256:0{64})$")

    def test_it_has_no_secret_and_no_retired_variable(self):
        example = self._example()
        for name, value in example.items():
            if re.search(r"KEY|SECRET|PASSWORD|TOKEN|USER|WALLET", name):
                with self.subTest(variable=name):
                    self.assertEqual("", value)
        self.assertFalse({"GATEWAY_PASSPHRASE", "DEV_VAR", "MONGO_EXPRESS_PASSWORD"} & set(example))


# ── CDX-009: the gateway ─────────────────────────────────────────────────────
#
# The owner has retired the gateway. The tests below were added by the fork for a gateway that ran. They keep their
# names. Each one now proves the part of the retirement that takes the place of what it proved before.


class TestGatewayTransportContract(unittest.TestCase):
    """CDX-009 static locks on the gateway transport contract.

    The API derives gateway_use_ssl SOLELY from the URL scheme
    (hummingbot-api/services/gateway_client.py:33) and presents no client cert for
    http://, while docker_service writes gateway_use_ssl=True into every spawned
    bot's conf_client.yml. Plaintext here is an internal contradiction.
    """

    def test_vpn_gateway_url_is_https(self):
        value = env_map(service_of(VPN_STACK, API_SERVICE)).get("GATEWAY_URL")
        self.assertIsNotNone(value, "vpn stack must define GATEWAY_URL for the API")
        self.assertTrue(
            value.lower().startswith("https://"),
            f"GATEWAY_URL must use the https scheme (the config contract states the Gateway "
            f"always runs secured/mTLS, and the scheme is what enables the client cert); got {value!r}",
        )

    def test_vpn_gateway_url_host_matches_a_cert_san(self):
        """HB-6.2 retired the gateway, so the host is the opposite of what it was.

        It had to be a name in the certificate of the gateway. Nothing listens there any more, so it has to be a name
        that never resolves, as in the other stack, and no name that a certificate of a gateway has.
        """
        from hummingbot.core.utils.ssl_cert import SAN_DNS

        host = urlsplit(env_map(service_of(VPN_STACK, API_SERVICE)).get("GATEWAY_URL")).hostname
        self.assertTrue(host.endswith(".invalid"), host)
        self.assertNotIn(host, {entry.value for entry in SAN_DNS})

    def test_no_vpn_gateway_url_is_explicit_and_fails_fast(self):
        # The no-vpn stack ships no gateway service; leaving GATEWAY_URL unset lets the
        # API fall back to https://localhost:15888, which points at nothing inside the
        # API container -- a silent failure. Explicit non-resolving beats silent default.
        parsed = load_stack(NO_VPN_STACK)
        self.assertNotIn(
            GATEWAY_SERVICE,
            parsed["services"],
            "premise check: the no-vpn stack is expected to ship no gateway service",
        )
        value = env_map(parsed["services"][API_SERVICE]).get("GATEWAY_URL")
        self.assertIsNotNone(value, "no-vpn stack must set GATEWAY_URL explicitly, not rely on the default")
        parts = urlsplit(value)
        # Scheme is load-bearing, not decoration: the API derives gateway_use_ssl
        # from it alone, so an http:// value here would silently define a plaintext
        # gateway contract in a stack whose bots are configured for mTLS.
        self.assertEqual(
            "https",
            parts.scheme,
            f"no-vpn GATEWAY_URL must keep the https scheme -- it is what the API reads to decide "
            f"gateway_use_ssl; got {value!r}",
        )
        self.assertTrue(
            parts.hostname.endswith(".invalid"),
            f"no-vpn GATEWAY_URL must name a reserved, guaranteed-non-resolving host (RFC 6761 "
            f"'.invalid') so gateway routes fail fast by design; got {value!r}",
        )
        self.assertNotIn(
            "localhost",
            parts.hostname,
            "no-vpn GATEWAY_URL must not point at localhost -- nothing serves the gateway there",
        )
        self.assertEqual(
            15888,
            parts.port,
            f"no-vpn GATEWAY_URL must keep the canonical gateway port; got {value!r}",
        )


class TestGatewayNetworkContract(unittest.TestCase):
    """CDX-009 step 4: the network of each stack, machine-checked."""

    def test_vpn_gateway_shares_the_vpn_namespace_and_joins_no_network(self):
        """HB-6.2 retired the gateway, so no service of that name is left to check.

        What it protected stays: the VPN stack declares no network but the one of gluetun, and the API, which called the
        gateway, shares the network of gluetun. TestVpnNetworkRule checks every service.
        """
        parsed = load_stack(VPN_STACK)
        self.assertNotIn(GATEWAY_SERVICE, parsed["services"])
        self.assertEqual("service:gluetun", parsed["services"][API_SERVICE].get("network_mode"))
        self.assertNotIn("networks", parsed["services"][API_SERVICE])
        self.assertEqual(
            ONLY_NETWORK,
            parsed["networks"],
            "the vpn stack declares only its default network by contract, which only gluetun joins (every "
            "other service uses network_mode). If you are adding one, update the network contract comment "
            "at the head of the stack file and say which service joins it and why.",
        )

    def test_no_vpn_network_is_created_by_this_stack_not_external(self):
        """Bots do not join a network by its name any more: they share the one of the container `net`."""
        for name, network in load_stack(NO_VPN_STACK)["networks"].items():
            with self.subTest(network=name):
                self.assertNotIn("external", network)
                self.assertIn(name, ("inside", "outside"))


class TestGatewayHealthcheckIsNotTcpOnly(unittest.TestCase):
    """The gateway is retired, so no health check may still depend on it."""

    def test_probe_speaks_https_and_no_other_transport(self):
        """HB-6.2 retired the gateway and its probe, so the transport of the probe is no longer the question.

        A probe that is left would keep its service unhealthy for ever, and autoheal would restart it again and again.
        """
        for stack in STACKS:
            for name, service in load_stack(stack)["services"].items():
                with self.subTest(stack=stack.name, service=name):
                    probe = service.get("healthcheck", {}).get("test", [])
                    self.assertNotIn("node", probe)
                    self.assertNotIn("15888", str(probe))

    def test_probe_presents_client_credentials_and_verifies_server(self):
        """HB-6.2 retired the gateway, so nothing has to present its certificate any more.

        Its credentials must not stay behind either: no service gets the passphrase or the folder of the certificates.
        """
        for stack in STACKS:
            self.assertNotIn("GATEWAY_PASSPHRASE", read_text(stack))
            for name, service in load_stack(stack)["services"].items():
                with self.subTest(stack=stack.name, service=name):
                    self.assertFalse([entry for entry in volume_entries(service) if "gateway" in entry])


class TestGatewayProbeBehaviour(unittest.TestCase):
    """What the probe told Docker about a running gateway, now that none runs.

    These tests ran the probe of the stack against five kinds of server. HB-6.2 removed the probe with its service. The
    five names stay, and each one proves that the stack no longer relies on what it tested.
    """

    def test_probe_succeeds_against_authenticated_mtls_gateway(self):
        """Was: a healthy gateway reads healthy, so what waits for it can start.

        Nothing may wait for it now. Compose refuses a file in which a service waits for one that does not exist.
        """
        for stack in STACKS:
            services = load_stack(stack)["services"]
            for name, service in services.items():
                with self.subTest(stack=stack.name, service=name):
                    self.assertEqual(set(), set(service.get("depends_on", [])) - set(services))

    def test_probe_fails_against_untrusted_server_certificate(self):
        """Was: a server with another certificate is not taken for the gateway. Now no gateway image runs at all."""
        for stack in STACKS:
            for name, service in load_stack(stack)["services"].items():
                with self.subTest(stack=stack.name, service=name):
                    self.assertNotRegex(service["image"], r"gateway|mongo-express")

    def test_probe_fails_against_plaintext_gateway(self):
        """Was: a gateway without encryption reads unhealthy. Now no service has a plain address of a gateway."""
        for stack in STACKS:
            for name, service in load_stack(stack)["services"].items():
                addresses = [value for key, value in env_map(service).items() if "GATEWAY" in key]
                with self.subTest(stack=stack.name, service=name):
                    expected = ["https://gateway-not-deployed.invalid:15888"] if name == API_SERVICE else []
                    self.assertEqual(expected, addresses)

    def test_probe_fails_on_non_2xx_response(self):
        """Was: a gateway that answers with an error reads unhealthy. Now nothing starts or prepares one."""
        for stack in STACKS:
            for name, service in load_stack(stack)["services"].items():
                with self.subTest(stack=stack.name, service=name):
                    self.assertNotIn("gateway", command_text(service))
                    self.assertNotIn("gateway", service["container_name"])

    def test_probe_fails_when_nothing_listens(self):
        """Was: a gateway that does not listen reads unhealthy. Now its port is neither published nor opened."""
        gluetun = service_of(VPN_STACK, "gluetun")
        self.assertNotIn("15888", " ".join(gluetun["ports"]))
        self.assertNotIn("15888", env_map(gluetun)["FIREWALL_INPUT_PORTS"])


# ── CDX-010: the controllers destination must be explicit ────────────────────

KNOWN_TREE_VPN = "/mnt/sharedrive/apps/hummingbot/api/data/bots/controllers"
KNOWN_TREE_NO_VPN = "/mnt/sharedrive/apps/hummingbot_us/api/data/bots/controllers"
MANIFEST_NAME = "controllers.manifest.sha256"

CONTROLLERS = {"aaa.py": b"a = 1\n", "market_making/ladder.py": b"b = 2\n"}


def in_sync_script(command, *arguments):
    """Run a command with the functions of sync_controllers.sh. Reading the script copies nothing."""
    return subprocess.run(
        [BASH, "-c", f'. "$1"; shift; {command}', "bash", SYNC_SCRIPT.as_posix(), *arguments],
        capture_output=True, text=True, timeout=110,
    )


def source_and_dest(stand_ins, dest_files=None):
    source = write_tree(stand_ins.folder / "src" / "controllers", CONTROLLERS)
    dest = stand_ins.folder / "dest"
    dest.mkdir()
    return source, write_tree(dest, dest_files or {})


@unittest.skipIf(BASH is None, "no working bash available to run the scripts")
class TestControllersDestinationIsExplicit(unittest.TestCase):
    """CDX-010: no default destination, and the guard runs first.

    The old default did not make a forgotten destination *skip*. The VPN tree
    exists on the same share as the no-VPN tree, so a defaulted no-VPN build
    SUCCEEDED into the wrong stack's live controllers, silently. Hence: no default
    at all. HB-6.2 moved the copy from the two build scripts into
    sync_controllers.sh, and the option is `--dest` there.
    """

    def test_controllers_dest_has_no_default_value(self):
        """HB-6.2: the variable starts empty. An environment variable no longer counts, only the option does."""
        first = re.search(r"^CONTROLLERS_DEST=.*$", read_text(SYNC_SCRIPT), re.M)
        self.assertEqual('CONTROLLERS_DEST=""', first.group(0))
        stand_ins = StandIns(self)
        source, dest = source_and_dest(stand_ins)
        result = copy_controllers(
            stand_ins, source, dest, changes={"--dest": None}, env={"CONTROLLERS_DEST": dest.as_posix()}
        )
        self.assertNotEqual(0, result.returncode)
        self.assertEqual({}, read_tree(dest))

    # Every line permitted to assign CONTROLLERS_DEST. An allow-list, not a
    # denylist of known-bad spellings: a default reintroduced as
    # `CONTROLLERS_DEST="${CONTROLLERS_DEST:-/mnt/...}"`, as a bare
    # `CONTROLLERS_DEST=/mnt/...`, or as a late re-assignment after the guard has
    # already run, is a line that is not in this set.
    ALLOWED_DEST_ASSIGNMENTS = [
        'CONTROLLERS_DEST=""',
        '--dest) need_value "$@"; CONTROLLERS_DEST="$2"; shift 2 ;;',
        'CONTROLLERS_DEST="$(cd "$CONTROLLERS_DEST" && pwd -P)"',
    ]

    def test_no_defaulted_destination_anywhere_in_either_script(self):
        """HB-6.2: the build script knows no destination any more, so only the copy script may assign one."""
        for script, allowed in ((SYNC_SCRIPT, self.ALLOWED_DEST_ASSIGNMENTS), (BOT_BUILD_SCRIPT, [])):
            with self.subTest(script=script.name):
                assignments = [
                    line.strip()
                    for line in read_text(script).splitlines()
                    if re.search(r"(?<![\w-])CONTROLLERS_DEST=", line) and not line.strip().startswith("#")
                ]
                self.assertEqual(allowed, assignments)

    def test_help_text_does_not_advertise_a_default(self):
        """HB-6.2: the help is the one of the copy script. It says "required" and names both trees."""
        stand_ins = StandIns(self)
        result = stand_ins.run(SYNC_SCRIPT, "--help")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertRegex(result.stdout, r"--dest DIR +required")
        self.assertNotIn("default", result.stdout)
        self.assertIn(KNOWN_TREE_VPN, result.stdout)
        self.assertIn(KNOWN_TREE_NO_VPN, result.stdout)

    def test_controllers_dest_flag_parsing_still_works(self):
        """HB-6.2: the option is `--dest` of the copy script. Both spellings still work."""
        for spelling in ("--dest {}", "--dest={}"):
            with self.subTest(spelling=spelling):
                stand_ins = StandIns(self)
                source, dest = source_and_dest(stand_ins)
                result = stand_ins.run(
                    SYNC_SCRIPT, "--source", source.as_posix(), "--commit", COMMIT,
                    *(part.format(dest.as_posix()) for part in spelling.split(" ")),
                )
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(CONTROLLERS["aaa.py"], (dest / "aaa.py").read_bytes())

    def test_validation_precedes_the_purge_and_every_docker_build(self):
        """HB-6.2 removed the purge, and the script that copies builds nothing.

        The order still matters: a wrong destination is found before Docker is asked anything and before any other
        argument is looked at.
        """
        stand_ins = StandIns(self)
        source, dest = source_and_dest(stand_ins)
        result = copy_controllers(
            stand_ins, source, dest / "missing", changes={"--source": None, "--commit": "wrong"}
        )
        self.assertNotEqual(0, result.returncode)
        self.assertIn("--dest must name an existing directory", result.stderr)
        self.assertEqual([], stand_ins.calls())

    def test_sync_cannot_silently_skip_a_missing_source_or_destination(self):
        """HB-6.2: there is no opt-out any more, so the function has no way out that copied nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp).as_posix()
            for source, dest in ((f"{here}/missing", here), (here, f"{here}/missing")):
                with self.subTest(source=source, dest=dest):
                    result = in_sync_script('CONTROLLERS_DEST="$2"; sync_controllers "$1"', source, dest)
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn("refusing to", result.stderr)
            self.assertEqual({}, read_tree(tmp))


@unittest.skipIf(BASH is None, "no working bash available to run the scripts")
class TestControllersProvenanceRecorded(unittest.TestCase):
    """CDX-010 provenance: manifest at the destination, hashes on the image."""

    def _labels(self, stand_ins):
        build = next(call for call in stand_ins.calls("docker") if call[1] == "build")
        return [build[index + 1] for index, argument in enumerate(build) if argument == "--label"]

    def test_manifest_is_written_into_the_destination(self):
        """HB-6.2: the copy script writes it. Its hash is the one that the label of the image has."""
        stand_ins = StandIns(self)
        source, dest = source_and_dest(stand_ins)
        result = copy_controllers(stand_ins, source, dest)
        self.assertEqual(0, result.returncode, result.stderr)
        written = (dest / MANIFEST_NAME).read_bytes()
        self.assertEqual(manifest_of(CONTROLLERS).encode("utf-8"), written)
        self.assertIn(sha256(written), result.stdout)

    def test_both_provenance_labels_are_on_the_final_docker_build(self):
        """HB-6.2: there is one `docker build`, and the labels are read from the real call instead of the script."""
        stand_ins = StandIns(self)
        self.assertEqual(0, build_image(stand_ins).returncode)
        self.assertEqual(1, stand_ins.docker_commands().count("build"))
        manifest = manifest_of(controllers_of(source_tree()))
        labels = self._labels(stand_ins)
        self.assertIn(f"nonkyc.hummingbot_commit={COMMIT}", labels)
        self.assertIn(f"nonkyc.controllers_manifest_sha256={sha256(manifest.encode('utf-8'))}", labels)

    def test_manifest_is_computed_before_the_build_that_labels_it(self):
        """HB-6.2: proved by a source without controllers, which has to stop the script before the build."""
        files = {name: data for name, data in source_tree().items() if not name.startswith("controllers/")}
        stand_ins = StandIns(self)
        result = build_image(stand_ins, archive=stand_ins.archive(files))
        self.assertNotEqual(0, result.returncode)
        self.assertIn("cannot compute the manifest", result.stderr)
        self.assertNotIn("build", stand_ins.docker_commands())

    def test_api_script_fetches_controllers_once_before_the_build(self):
        """HB-6.2 retired the script. It fetches and builds nothing, and says what builds the API image now."""
        stand_ins = StandIns(self)
        result = stand_ins.run(RETIRED_API_SCRIPT)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual([], stand_ins.calls())
        for replacement in ("scripts/owner/build_engine_package.sh", "scripts/build_image.sh", "sync_controllers.sh"):
            self.assertIn(replacement, result.stderr)

    def test_bot_main_wires_the_sync_call_verbatim_after_the_build(self):
        """HB-6.2: the build must not copy at all, because it runs on another computer than the bots.

        What the old call protected is said at the end of the build: the controllers still have to be copied, and how.
        """
        stand_ins = StandIns(self)
        dest = write_tree(stand_ins.folder / "dest", {"aaa.py": b"old\n"})
        result = build_image(stand_ins, env={"CONTROLLERS_DEST": dest.as_posix()})
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({"aaa.py": b"old\n"}, read_tree(dest))
        self.assertIn("no controllers were copied (see sync_controllers.sh)", result.stdout)


@unittest.skipIf(BASH is None, "no working bash available to run the scripts")
class TestControllersDestValidationBehaviour(unittest.TestCase):
    """Run sync_controllers.sh with each kind of destination.

    Greps cannot distinguish a guard that fires from one that is dead: an error
    message the code never reaches still greps green. HB-6.2 moved the guard out of
    the two build scripts, so these tests run the copy script. "The build" in the
    names is the copy now.
    """

    def _refused(self, dest):
        stand_ins = StandIns(self)
        source, _ = source_and_dest(stand_ins)
        result = copy_controllers(stand_ins, source, dest or "", changes=None if dest else {"--dest": None})
        self.assertNotEqual(0, result.returncode, result.stdout)
        self.assertEqual([], stand_ins.calls())
        return result.stderr

    def test_unset_destination_fails_the_build(self):
        """HB-6.2: the copy script refuses. THE finding: this used to be a silent success into the VPN tree."""
        self.assertIn("Refusing to copy", self._refused(None))

    def test_failure_message_names_the_flag_and_both_known_trees(self):
        """HB-6.2: the option is `--dest`, and there is no opt-out left to name.

        The operator's next keystroke must be in the message. Both trees, because naming only one recreates the
        default's bias.
        """
        with tempfile.TemporaryDirectory() as tmp:
            for dest in (None, Path(tmp) / "missing"):
                with self.subTest(dest=dest):
                    message = self._refused(dest)
                    self.assertIn("--dest", message)
                    self.assertIn(KNOWN_TREE_VPN, message)
                    self.assertIn(KNOWN_TREE_NO_VPN, message)

    def test_nonexistent_destination_fails_the_build(self):
        """HB-6.2: the same rule, in the copy script."""
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no-such-tree" / "controllers"
            self.assertIn(missing.as_posix(), self._refused(missing))
            self.assertFalse(missing.parent.exists())

    def test_destination_that_is_a_file_fails_the_build(self):
        """HB-6.2: the same rule, in the copy script. `-d`, not `-e`."""
        with tempfile.TemporaryDirectory() as tmp:
            not_a_dir = Path(tmp) / "controllers"
            not_a_dir.write_text("i am a file", encoding="utf-8")
            self.assertIn("must name an existing directory", self._refused(not_a_dir))
            self.assertEqual("i am a file", not_a_dir.read_text(encoding="utf-8"))

    def test_existing_directory_is_accepted(self):
        """HB-6.2: the same rule, in the copy script. The guard must not be a blanket refusal."""
        stand_ins = StandIns(self)
        source, dest = source_and_dest(stand_ins)
        result = copy_controllers(stand_ins, source, dest)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_no_controllers_sync_still_skips_without_a_destination(self):
        """HB-6.2: the build copies nothing, so it needs no opt-out. The old option names the copy script."""
        stand_ins = StandIns(self)
        result = build_image(stand_ins, "--no-controllers-sync")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("sync_controllers.sh", result.stderr)
        self.assertEqual([], stand_ins.calls())
        result = build_image(stand_ins)
        self.assertEqual(0, result.returncode, result.stderr)


@unittest.skipIf(BASH is None, "no working bash available to run the scripts")
class TestControllersManifestBehaviour(unittest.TestCase):
    """Execute the REAL manifest functions against a synthetic controllers tree.

    Every expected value is derived from the CDX-010 spec ("sorted
    `sha256<2 spaces>relative/path` lines over the synced set") and computed
    independently in Python -- never captured by running the implementation.
    HB-6.2 moved the functions into sync_controllers.sh. The build script reads them
    from there. The manifest is the same; new is only that a file or a folder that
    cannot be read stops the script.
    """

    FILES = {
        "zzz_last.py": b"z = 1\n",
        "aaa_first.py": b"a = 1\n",
        "market_making/range_inventory_ladder.py": b"class Ladder:\n    pass\n",
        "market_making/__init__.py": b"",
    }
    EXCLUDED = {
        "__pycache__/aaa_first.cpython-310.pyc": b"compiled",
        "market_making/__pycache__/cached.py": b"cached = 1\n",
        "README.md": b"not python\n",
    }

    def _make_tree(self, root):
        return write_tree(Path(root) / "controllers", {**self.FILES, **self.EXCLUDED})

    def _compute(self, src):
        result = in_sync_script(
            'compute_controllers_manifest "$1" > /dev/null; '
            'printf "%s\\n" "$CONTROLLERS_MANIFEST_SHA256" "$CONTROLLERS_MANIFEST_BODY"',
            src.as_posix(),
        )
        self.assertEqual(0, result.returncode, f"manifest computation failed: {result.stderr}")
        sha, _, body = result.stdout.partition("\n")
        return body, sha

    def test_manifest_matches_the_spec_format_exactly(self):
        """HB-6.2: only the script that has the functions changed."""
        with tempfile.TemporaryDirectory() as tmp:
            body, sha = self._compute(self._make_tree(tmp))
            # Byte-exact: digest, TWO spaces, forward-slash relative path,
            # ordered by path. A `sha256sum <path>` implementation emits
            # "<hash> *<path>" on a binary-mode host and fails right here.
            expected = manifest_of(self.FILES)
            self.assertEqual(expected, body)
            self.assertEqual(sha256(expected.encode("utf-8")), sha)

    def test_manifest_covers_exactly_the_synced_set(self):
        """HB-6.2: only the script that has the functions changed."""
        with tempfile.TemporaryDirectory() as tmp:
            body, _ = self._compute(self._make_tree(tmp))
            listed = {line.split("  ", 1)[1] for line in body.strip().splitlines()}
            self.assertEqual(set(self.FILES), listed)

    def test_manifest_hash_changes_when_a_controller_changes(self):
        """HB-6.2: only the script that has the functions changed."""
        with tempfile.TemporaryDirectory() as tmp:
            src = self._make_tree(tmp)
            _, before = self._compute(src)
            (src / "market_making/range_inventory_ladder.py").write_bytes(b"class Ladder:\n    pass  # edited\n")
            _, after = self._compute(src)
            self.assertNotEqual(before, after)

    def test_manifest_hash_is_stable_across_runs_and_paths(self):
        """HB-6.2: only the script that has the functions changed."""
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            self.assertEqual(self._compute(self._make_tree(one)), self._compute(self._make_tree(two)))

    def test_empty_controllers_tree_fails_rather_than_labelling_a_lie(self):
        """HB-6.2: only the script that has the functions changed.

        An empty set hashes to a perfectly valid-looking constant. Stamping that on an image claims provenance for
        controllers that were never there.
        """
        with tempfile.TemporaryDirectory() as tmp:
            result = in_sync_script('compute_controllers_manifest "$1"', Path(tmp).as_posix())
            self.assertNotEqual(0, result.returncode)
            self.assertIn("manifest is empty", result.stderr)


@unittest.skipIf(BASH is None, "no working bash available to run the scripts")
class TestControllersSyncWritesManifest(unittest.TestCase):
    """Run the copy against synthetic source and destination trees.

    Proves the manifest reaches the destination with the content the image label
    attests to -- the property the CDX-010 provenance requirement is actually
    about. HB-6.2: the whole of sync_controllers.sh runs, not one function that was
    cut out of a build script.
    """

    def test_vanished_destination_fails_the_sync_instead_of_being_recreated(self):
        """HB-6.2: the same rule, in the copy script.

        If the tree disappears after the check of the arguments (share unmounted, path renamed), the `mkdir -p` for the
        subfolders would cheerfully rebuild it on the local disk, copy into that orphan and report success.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = write_tree(Path(tmp) / "src", CONTROLLERS)
            dest = Path(tmp) / "vanished" / "controllers"
            result = in_sync_script('CONTROLLERS_DEST="$2"; sync_controllers "$1"', src.as_posix(), dest.as_posix())
            self.assertNotEqual(0, result.returncode, result.stdout)
            self.assertIn("vanished since validation", result.stderr)
            self.assertFalse(dest.parent.exists())

    def test_opt_out_copies_nothing_even_with_a_real_source_present(self):
        """HB-6.2: the way to copy nothing is `--check` now. It has to report the difference instead of success."""
        stand_ins = StandIns(self)
        source, dest = source_and_dest(stand_ins)
        result = copy_controllers(stand_ins, source, dest, "--check")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Nothing was changed", result.stderr)
        self.assertEqual({}, read_tree(dest))

    def test_sync_writes_a_manifest_matching_the_files_it_copied(self):
        """HB-6.2: the same rule, in the copy script."""
        stand_ins = StandIns(self)
        source, dest = source_and_dest(stand_ins)
        result = copy_controllers(stand_ins, source, dest)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({**CONTROLLERS, MANIFEST_NAME: manifest_of(CONTROLLERS).encode("utf-8")}, read_tree(dest))

    def test_manifest_is_written_even_when_no_controller_changed(self):
        """HB-6.2: the same rule, in the copy script. A destination without a manifest must still gain one."""
        stand_ins = StandIns(self)
        source, dest = source_and_dest(stand_ins, CONTROLLERS)
        result = copy_controllers(stand_ins, source, dest)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("already up to date", result.stdout)
        self.assertEqual(manifest_of(CONTROLLERS).encode("utf-8"), (dest / MANIFEST_NAME).read_bytes())

    def test_replaced_manifest_is_backed_up_like_any_other_file(self):
        """HB-6.2: the same rule, in the copy script. Nothing at the destination is ever destroyed."""
        stand_ins = StandIns(self)
        source, dest = source_and_dest(stand_ins, {"aaa.py": b"a = 0\n", MANIFEST_NAME: b"stale manifest\n"})
        self.assertEqual(0, copy_controllers(stand_ins, source, dest).returncode)
        backups = list(dest.glob(f".backup-*/{MANIFEST_NAME}"))
        self.assertEqual(1, len(backups), backups)
        self.assertEqual(b"stale manifest\n", backups[0].read_bytes())


@unittest.skipIf(BASH is None, "no working bash available to run the scripts")
class TestApiOverlayDependencies(unittest.TestCase):
    """The API image used to be built here, by laying the bot over a finished image.

    HB-6.2 retired that. This repository only makes the package of the engine, and the
    API repository installs it and checks the dependencies itself.
    """

    def test_fork_replacement_preserves_base_dependencies_and_checks_compatibility(self):
        """HB-6.2: the package is made without its dependencies, so it cannot bring other versions with it.

        The check for compatible versions moved to the API repository, which chooses them.
        """
        self.assertNotIn("pip", read_text(RETIRED_API_SCRIPT))
        stand_ins = StandIns(self)
        stand_ins.wheel()
        self.assertEqual(0, build_engine_package(stand_ins).returncode)
        container = next(call for call in stand_ins.calls("docker") if call[1] == "run")
        pip_lines = [line for line in container[-1].splitlines() if line.startswith("pip ")]
        self.assertEqual(1, len(pip_lines))
        self.assertIn("--no-deps", pip_lines[0].split())

    def test_incompatible_dependencies_fail_the_generated_build_step(self):
        """HB-6.2: the step in the container is the build of the package now. If it fails, there is no package."""
        stand_ins = StandIns(self, docker='if [ "$1" = run ]; then cat > /dev/null; exit 17; fi')
        stand_ins.wheel()
        result = build_engine_package(stand_ins)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("No package was written", result.stderr)
        self.assertEqual({}, read_tree(stand_ins.folder / "out"))


if __name__ == "__main__":
    unittest.main()
