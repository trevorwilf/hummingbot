"""The scripts of the owner: building the image of the bot, the engine package, and copying the controllers.

Every test runs a whole script. Only `docker` and `git` are stand-ins, see stand_ins.py; everything else, such as tar,
sha256sum and cmp, is real.
"""

import re
import subprocess
import tarfile
import unittest

from test.stack_files.stand_ins import (
    BASE_DIGEST,
    BASH,
    BOT_BUILD_SCRIPT,
    COMMIT,
    COMMON_SCRIPT,
    ENGINE_SCRIPT,
    IMAGE,
    IMAGE_ID,
    OTHER_COMMIT,
    RETIRED_API_SCRIPT,
    RETIRED_BUILD_SCRIPT,
    SETUP_VERSION,
    SYNC_SCRIPT,
    WHEEL,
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

SCRIPTS = (BOT_BUILD_SCRIPT, SYNC_SCRIPT, ENGINE_SCRIPT, COMMON_SCRIPT, RETIRED_API_SCRIPT, RETIRED_BUILD_SCRIPT)
MANIFEST_NAME = "controllers.manifest.sha256"

# The only commands that a RUN with a network may consist of. An allow-list: a step that does anything else, such as
# running setup.py, importing the bot or installing it from its folder, has to be without a network.
INSTALL_COMMAND = re.compile(
    r"(apt-get (update|upgrade|install)|conda env create|conda clean|rm"
    r"|(python3? -m |/\S+/)?pip install(?!.* \.(/|\s|$)))(\s[^;|]*)?$"
    r"|python -c \"import tomllib; print\([^&]*\)\" > \S+$"
)


def run_instructions(dockerfile):
    """Every RUN of a Dockerfile, with its continued lines joined."""
    lines = dockerfile.replace("\\\n", " ").splitlines()
    return [" ".join(line.split()) for line in lines if line.strip().upper().startswith("RUN ")]


def steps_with_a_forbidden_network(dockerfile):
    faults = []
    for instruction in run_instructions(dockerfile):
        body = instruction[len("RUN "):]
        if body.startswith("--network=none "):
            continue
        if not all(INSTALL_COMMAND.match(command.strip()) for command in body.split("&&")):
            faults.append(instruction)
    return faults


def runs_with_a_network(calls):
    return [call for call in calls if call[1] == "run" and "--network none" not in " ".join(call)]


def fail_when(words, message="no space left on device"):
    """Shell code for the stand-in: the Docker command whose arguments match `words` fails."""
    return f'case "$*" in {words}) echo "{message}" >&2; exit 1 ;; esac'


@unittest.skipIf(BASH is None, "no working bash available")
class TestShellFiles(unittest.TestCase):
    def test_every_script_passes_the_syntax_check(self):
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                result = subprocess.run([BASH, "-n", script.as_posix()], capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stderr)

    def test_every_script_has_unix_line_ends(self):
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                self.assertNotIn(b"\r", script.read_bytes())

    def test_a_retired_script_does_nothing_and_names_what_replaced_it(self):
        for script, names in (
            (RETIRED_BUILD_SCRIPT, ("build_hummingbot_nonkyc.sh", "sync_controllers.sh", "build_engine_package.sh")),
            (RETIRED_API_SCRIPT, ("build_engine_package.sh", "scripts/build_image.sh")),
        ):
            with self.subTest(script=script.name):
                stand_ins = StandIns(self)
                result = stand_ins.run(script, "--no-cache")
                self.assertNotEqual(0, result.returncode)
                for name in names:
                    self.assertIn(name, result.stderr)
                self.assertEqual([], stand_ins.calls())


@unittest.skipIf(BASH is None, "no working bash available")
class TestBuildArguments(unittest.TestCase):
    def test_every_required_argument_is_demanded(self):
        for name in ("--archive", "--commit", "--archive-sha256", "--base-digest"):
            with self.subTest(argument=name):
                stand_ins = StandIns(self)
                result = build_image(stand_ins, changes={name: None})
                self.assertNotEqual(0, result.returncode)
                self.assertRegex(result.stderr, rf"{name} \w+ is required")
                self.assertEqual([], stand_ins.calls())

    def test_a_malformed_value_is_refused(self):
        for name, value in (
            ("--commit", COMMIT[:12]),
            ("--commit", COMMIT.upper()),
            ("--archive-sha256", "abc"),
            ("--base-digest", "latest"),
            ("--python", "3"),
            ("--package-list", "no such file"),
            ("--save", "no such folder/bot.tar"),
        ):
            with self.subTest(argument=name, value=value):
                stand_ins = StandIns(self)
                result = build_image(stand_ins, changes={name: value})
                self.assertNotEqual(0, result.returncode)
                self.assertIn(value.split("/")[0], result.stderr)
                self.assertEqual([], stand_ins.calls())

    def test_an_option_without_its_value_is_refused(self):
        for arguments in (("--archive",), ("--archive", "--commit", COMMIT), ("--archive=",)):
            with self.subTest(arguments=arguments):
                stand_ins = StandIns(self)
                result = stand_ins.run(BOT_BUILD_SCRIPT, *arguments)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("--archive needs a value", result.stderr)

    def test_an_old_option_names_what_replaced_it(self):
        for option, answer in (
            ("--purge", "never stops or removes a container"),
            ("--no-purge", "never stops or removes a container"),
            ("--tag", "first 12 digits of --commit"),
            ("--tag=v2", "first 12 digits of --commit"),
            ("--controllers-dest", "sync_controllers.sh"),
            ("--no-controllers-sync", "sync_controllers.sh"),
        ):
            with self.subTest(option=option):
                stand_ins = StandIns(self)
                result = build_image(stand_ins, option)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(answer, result.stderr)
                self.assertEqual([], stand_ins.calls())

    def test_an_unknown_option_is_refused(self):
        stand_ins = StandIns(self)
        result = build_image(stand_ins, "--branch")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Unknown option: --branch", result.stderr)
        self.assertEqual([], stand_ins.calls())


@unittest.skipIf(BASH is None, "no working bash available")
class TestBuildRefusals(unittest.TestCase):
    """What the script refuses before it builds. Each refusal costs a re-run and nothing else."""

    def test_a_wrong_checksum(self):
        stand_ins = StandIns(self)
        result = build_image(stand_ins, changes={"--archive-sha256": "0" * 64})
        self.assertNotEqual(0, result.returncode)
        self.assertIn("another checksum", result.stderr)
        self.assertEqual([], stand_ins.calls())

    def test_a_wrong_commit(self):
        stand_ins = StandIns(self)
        result = build_image(stand_ins, archive=stand_ins.archive(commit=OTHER_COMMIT))
        self.assertNotEqual(0, result.returncode)
        self.assertIn(f"made from commit {OTHER_COMMIT}, not from {COMMIT}", result.stderr)
        self.assertEqual([], stand_ins.docker_commands())

    def test_an_archive_that_names_no_commit(self):
        stand_ins = StandIns(self)
        result = build_image(stand_ins, archive=stand_ins.archive(commit=None))
        self.assertNotEqual(0, result.returncode)
        self.assertIn("names no commit", result.stderr)
        self.assertEqual([], stand_ins.docker_commands())

    def test_a_name_that_exists(self):
        stand_ins = StandIns(self, docker='if [ "$1 $2" = "image ls" ]; then echo 0123456789ab; exit 0; fi')
        result = build_image(stand_ins)
        self.assertNotEqual(0, result.returncode)
        self.assertIn(f"{IMAGE} exists already", result.stderr)
        self.assertEqual([["docker", "image", "ls", "--quiet", IMAGE]], stand_ins.calls("docker"))
        self.assertFalse((stand_ins.folder / "build").exists())

    def test_docker_that_does_not_answer(self):
        # "No such image" and "no connection" are different answers. The second must not start a build.
        stand_ins = StandIns(self, docker=fail_when("*", "cannot connect"))
        result = build_image(stand_ins)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Docker does not answer", result.stderr)
        self.assertEqual(["image ls"], stand_ins.docker_commands())

    def test_a_build_folder_that_is_in_use(self):
        stand_ins = StandIns(self)
        write_tree(stand_ins.folder / "build", {"notes.txt": b"mine"})
        result = build_image(stand_ins)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("new or an empty folder", result.stderr)
        self.assertEqual({"notes.txt": b"mine"}, read_tree(stand_ins.folder / "build"))
        self.assertNotIn("build", stand_ins.docker_commands())

    def test_a_source_that_cannot_give_a_right_image(self):
        start = "bin/hummingbot_quickstart.py"
        dockerfile = source_tree()["Dockerfile"]
        compile_step = b"RUN python3 setup.py build_ext"
        self.assertIn(compile_step, dockerfile)
        connector = "hummingbot/connector/exchange/nonkyc/"
        no_connector = {name: None for name in source_tree() if name.startswith(connector)}
        mixed_step = b"RUN pip install wheel && python3 setup.py build_ext"
        for reason, changes, message in (
            ("Windows line ends", {start: source_tree()[start].replace(b"\n", b"\r\n")}, "Windows line ends"),
            ("a prefix", {start: None}, "--prefix"),
            ("no connector", no_connector, "Connector directory"),
            ("half a connector", {connector + "nonkyc_utils.py": None}, "connector seems incomplete"),
            ("another base image", {"Dockerfile": b"FROM debian:12 AS other\n" + dockerfile}, "debian:12"),
            (
                "one step that installs packages and runs the bot",
                {"Dockerfile": dockerfile.replace(compile_step, mixed_step)},
                "cannot be cut off from the network",
            ),
            ("no Python version", {"setup/environment.yml": b"dependencies:\n  - pip\n"}, "does not name Python"),
        ):
            with self.subTest(reason=reason):
                files = {**source_tree(), **changes}
                files = {name: data for name, data in files.items() if data is not None}
                stand_ins = StandIns(self)
                result = build_image(stand_ins, archive=stand_ins.archive(files))
                self.assertNotEqual(0, result.returncode)
                self.assertIn(message, result.stderr)
                self.assertNotIn("build", stand_ins.docker_commands())


@unittest.skipIf(BASH is None, "no working bash available")
class TestBuild(unittest.TestCase):
    def test_the_commands_of_a_whole_build(self):
        stand_ins = StandIns(self)
        saved = stand_ins.folder / "for the nas.tar"
        result = build_image(stand_ins, f"--save={saved.as_posix()}")
        self.assertEqual(0, result.returncode, result.stderr)

        self.assertEqual([["git", "get-tar-commit-id"]], stand_ins.calls("git"))
        self.assertEqual(["image ls", "build"] + ["run"] * 6 + ["tag", "save"], stand_ins.docker_commands())
        self.assertEqual([], stand_ins.forbidden_commands())

        # One name, given at the end to the image that was checked.
        build, tag, save = (
            next(call for call in stand_ins.calls("docker") if call[1] == name) for name in ("build", "tag", "save")
        )
        self.assertFalse({"--tag", "-t"} & set(build))
        self.assertEqual(["docker", "tag", IMAGE_ID, IMAGE], tag)
        self.assertEqual(["docker", "save", IMAGE], save)
        for call in stand_ins.calls("docker"):
            for argument in call:
                self.assertNotIn("latest", argument)
                self.assertFalse(argument.startswith("hummingbot/"), argument)
        for call in stand_ins.calls("docker"):
            if call[1] == "run":
                self.assertIn(IMAGE_ID, call)

        # The file for the NAS and its checksum, in the form that `sha256sum -c` reads.
        self.assertEqual(b"the image as a file\n", saved.read_bytes())
        self.assertEqual(
            f"{sha256(saved.read_bytes())}  for the nas.tar\n",
            (stand_ins.folder / "for the nas.tar.sha256").read_text(encoding="utf-8"),
        )

    def test_no_code_of_the_bot_runs_with_a_network(self):
        # The owner's rule: whatever contacts an exchange goes through the VPN, also during a test.
        stand_ins = StandIns(self)
        self.assertEqual(0, build_image(stand_ins).returncode)
        used = (stand_ins.folder / "Dockerfile.used").read_text(encoding="utf-8")
        original = source_tree()["Dockerfile"].decode("utf-8")

        self.assertEqual([], steps_with_a_forbidden_network(used))
        self.assertEqual([], runs_with_a_network(stand_ins.calls("docker")))
        self.assertIn("RUN --network=none python3 setup.py build_ext", used)
        # Nothing was lost, and the check above can fail: the original has such steps.
        self.assertEqual(len(run_instructions(original)) + 5, len(run_instructions(used)))
        self.assertTrue(any("setup.py" in step for step in steps_with_a_forbidden_network(original)))
        for step in ("pip install wheel; python3 setup.py build_ext", "pip install -e .", "rm -rf build && bin/hbot"):
            self.assertEqual([f"RUN {step}"], steps_with_a_forbidden_network(f"RUN {step}\n"))
        self.assertTrue(runs_with_a_network([["docker", "run", "--rm", IMAGE_ID]]))

    def test_the_base_image_is_taken_by_its_digest(self):
        stand_ins = StandIns(self)
        self.assertEqual(0, build_image(stand_ins).returncode)
        used = (stand_ins.folder / "Dockerfile.used").read_text(encoding="utf-8")
        pinned = f"continuumio/miniconda3@{BASE_DIGEST}"
        self.assertEqual(
            [f"FROM {pinned} AS builder", f"FROM {pinned} AS release", "FROM release AS nonkyc"],
            re.findall(r"^FROM .*$", used, re.M),
        )
        for stage in ("builder", "release"):
            self.assertIn(f"FROM {pinned} AS {stage}\nENV CONDA_PLUGINS_USE_SHARDED_REPODATA=0\n", used)

    def test_the_image_keeps_the_driver_and_the_dependency_checks(self):
        stand_ins = StandIns(self)
        self.assertEqual(0, build_image(stand_ins).returncode)
        used = (stand_ins.folder / "Dockerfile.used").read_text(encoding="utf-8")
        last_stage = used.split("FROM release AS nonkyc")[1]
        in_image = "\n".join(" ".join(call) for call in stand_ins.calls("docker") if call[1] == "run")
        self.assertIn("/opt/conda/envs/hummingbot/bin/pip install --no-cache-dir psycopg2-binary", last_stage)
        for text in (last_stage, in_image):
            for needed in ("import psycopg2", "import aiomqtt", "commlib-py", "import nonkyc_utils"):
                self.assertIn(needed, text)
        self.assertIn("'nonkyc' in connectors", in_image)
        # The base conda also has a Python. The one that is checked has to be the one of the bot.
        self.assertIn("--entrypoint /opt/conda/envs/hummingbot/bin/python", in_image)
        self.assertNotIn("--entrypoint python", in_image)

    def test_the_python_version_is_fixed_and_checked(self):
        for wanted, found, accepted in (("3.13", "3.13", True), ("3.12", "3.12", True), ("3.13", "3.12", False)):
            with self.subTest(wanted=wanted, found=found):
                stand_ins = StandIns(self, docker=f'case "$*" in *version_info*) echo {found}; exit 0 ;; esac')
                changes = {} if wanted == "3.13" else {"--python": wanted}
                result = build_image(stand_ins, changes=changes)
                environment = (stand_ins.folder / "environment.used").read_text(encoding="utf-8")
                self.assertEqual([f"python={wanted}"], re.findall(r"^\s*- (python(?![\w-]).*)$", environment, re.M))
                self.assertEqual(accepted, result.returncode == 0, result.stderr)
                self.assertEqual(accepted, "tag" in stand_ins.docker_commands())
                if not accepted:
                    self.assertIn(f"has Python {found}, not {wanted}", result.stderr)

    def test_the_package_list_and_the_manifest_are_written(self):
        stand_ins = StandIns(self)
        self.assertEqual(0, build_image(stand_ins).returncode)
        packages = stand_ins.folder / "build" / "hummingbot-nonkyc-a1b2c3d4e5f6.packages.txt"
        manifest = stand_ins.folder / "build" / "hummingbot-nonkyc-a1b2c3d4e5f6.manifest.txt"
        self.assertEqual(
            "aiohttp==3.13.5\npsycopg2-binary==2.9.11\npython==3.13.9\n", packages.read_text(encoding="utf-8")
        )
        lines = manifest.read_text(encoding="utf-8").splitlines()
        controllers = sha256(manifest_of(controllers_of(source_tree())).encode("utf-8"))
        for line in (
            f"image={IMAGE}", f"image_id={IMAGE_ID}", f"commit={COMMIT}", "python=3.13",
            f"base_image=continuumio/miniconda3@{BASE_DIGEST}", f"controllers_manifest_sha256={controllers}",
            f"packages_sha256={sha256(packages.read_bytes())}",
        ):
            self.assertIn(line, lines)

    def test_an_image_with_other_packages_is_refused(self):
        same = "aiohttp==3.13.5\npsycopg2-binary==2.9.11\npython==3.13.9\n"
        for reason, text, accepted in (
            ("the same", same, True),
            ("the same, written on Windows", same.replace("\n", "\r\n"), True),
            ("another version", same.replace("3.13.5", "3.14.4"), False),
            ("one package less", same.replace("psycopg2-binary==2.9.11\n", ""), False),
            ("one package more", same + "zlib==1.3.1\n", False),
            ("damaged", "????\n", False),
        ):
            with self.subTest(reason=reason):
                stand_ins = StandIns(self)
                expected = stand_ins.folder / "earlier build.txt"
                expected.write_bytes(text.encode("utf-8"))
                result = build_image(stand_ins, changes={"--package-list": expected.as_posix()})
                self.assertEqual(accepted, result.returncode == 0, result.stderr)
                self.assertEqual(accepted, "tag" in stand_ins.docker_commands())
                if not accepted:
                    self.assertIn("The packages differ", result.stderr)

    def test_a_build_that_fails_half_way_leaves_everything_as_it_was(self):
        for reason, docker in (
            ("the build", fail_when("build*")),
            ("the connector check", fail_when("run*nonkyc_utils*")),
            ("the check for aiomqtt", fail_when("run*aiomqtt*")),
            ("the package list", fail_when("run*--export*")),
            ("an empty package list", 'case "$*" in run*--export*) exit 0 ;; esac'),
        ):
            with self.subTest(reason=reason):
                stand_ins = StandIns(self, docker=docker)
                saved = stand_ins.folder / "bot image.tar"
                result = build_image(stand_ins, "--save", saved.as_posix())
                self.assertNotEqual(0, result.returncode)
                self.assertRegex(result.stderr, r"(No image got a name|It got no name|The image got no name)")
                self.assertFalse({"tag", "save"} & set(stand_ins.docker_commands()))
                self.assertEqual([], stand_ins.forbidden_commands())
                self.assertFalse(saved.exists())

    def test_a_file_that_cannot_be_written_leaves_the_checked_image(self):
        stand_ins = StandIns(self, docker='if [ "$1" = save ]; then echo "a part"; exit 1; fi')
        saved = stand_ins.folder / "bot image.tar"
        result = build_image(stand_ins, "--save", saved.as_posix())
        self.assertNotEqual(0, result.returncode)
        self.assertIn(f"The image {IMAGE} is built and checked", result.stderr)
        self.assertEqual([], list(stand_ins.folder.glob("bot image.tar*")))
        self.assertEqual([], stand_ins.forbidden_commands())

    def test_a_file_that_exists_is_not_overwritten(self):
        for name in ("bot image.tar", "bot image.tar.sha256"):
            with self.subTest(name=name):
                stand_ins = StandIns(self)
                (stand_ins.folder / name).write_bytes(b"an older image")
                result = build_image(stand_ins, "--save", (stand_ins.folder / "bot image.tar").as_posix())
                self.assertNotEqual(0, result.returncode)
                self.assertIn("not overwritten", result.stderr)
                self.assertEqual(b"an older image", (stand_ins.folder / name).read_bytes())
                self.assertEqual([], stand_ins.calls())


@unittest.skipIf(BASH is None, "no working bash available")
class TestEnginePackage(unittest.TestCase):
    def _out(self, stand_ins):
        out = stand_ins.folder / "out"
        return read_tree(out) if out.exists() else {}

    def test_the_package_its_checksum_and_its_commit(self):
        stand_ins = StandIns(self)
        stand_ins.wheel()
        archive = stand_ins.archive()
        before = archive.read_bytes()
        result = build_engine_package(stand_ins, archive=archive)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(
            {
                WHEEL: b"a wheel",
                f"{WHEEL}.sha256": f"{sha256(b'a wheel')}  {WHEEL}\n".encode(),
                f"{WHEEL}.commit": f"{COMMIT}\n".encode(),
            },
            self._out(stand_ins),
        )
        # The version is set in the unpacked copy only, and that copy is gone.
        with tarfile.open(stand_ins.folder / "stdin.tar") as sent:
            setup = sent.extractfile("./setup.py").read().decode("utf-8")
        self.assertIn(f'    version = "{SETUP_VERSION}+nonkyc.{COMMIT[:9]}"\n', setup)
        self.assertEqual(
            source_tree()["setup.py"].decode("utf-8"), setup.replace(f"+nonkyc.{COMMIT[:9]}", ""),
        )
        self.assertEqual(before, archive.read_bytes())
        self.assertEqual({}, read_tree(stand_ins.folder / "tmp"))

    def test_the_wheel_is_built_in_its_container_without_a_network(self):
        stand_ins = StandIns(self)
        stand_ins.wheel()
        self.assertEqual(0, build_engine_package(stand_ins).returncode)
        self.assertEqual(["build", "run"], stand_ins.docker_commands())
        self.assertEqual([], runs_with_a_network(stand_ins.calls("docker")))
        container = stand_ins.calls("docker")[1]
        self.assertEqual("hbx-wheel", container[container.index("--name") + 1])
        self.assertIn("--rm", container)
        self.assertFalse({"-v", "--volume", "--mount"} & set(container))
        self.assertRegex(container[-1], r"(?m)^pip wheel --no-deps --no-build-isolation ")
        # The step with a network installs the build tools and sees no code of the bot.
        tools = (stand_ins.folder / "Dockerfile.used").read_text(encoding="utf-8")
        self.assertEqual([f"FROM python@{BASE_DIGEST}"], re.findall(r"^FROM .*$", tools, re.M))
        self.assertEqual(["COPY pyproject.toml /tmp/pyproject.toml"], re.findall(r"^(?:COPY|ADD) .*$", tools, re.M))
        self.assertEqual([], steps_with_a_forbidden_network(tools))
        self.assertEqual(2, len(run_instructions(tools)))

    def test_a_commit_that_starts_with_digits_only(self):
        # Python writes +nonkyc.012345678 as +nonkyc.12345678 into the name of the file.
        commit = "012345678" + "a" * 31
        name = f"hummingbot-{SETUP_VERSION}+nonkyc.12345678-cp312-cp312-linux_x86_64.whl"
        stand_ins = StandIns(self)
        stand_ins.wheel(name)
        result = build_engine_package(stand_ins, archive=stand_ins.archive(commit=commit), changes={"--commit": commit})
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn(name, self._out(stand_ins))

    def test_an_existing_package_is_not_overwritten(self):
        stand_ins = StandIns(self)
        stand_ins.wheel()
        write_tree(stand_ins.folder / "out", {WHEEL: b"an older wheel"})
        result = build_engine_package(stand_ins)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("not overwritten", result.stderr)
        self.assertEqual({WHEEL: b"an older wheel"}, self._out(stand_ins))
        self.assertEqual([], stand_ins.docker_commands())

    def test_a_failure_leaves_no_package(self):
        other = WHEEL.replace("a1b2c3d4e", "fffffffff")
        for reason, docker, wheel in (
            ("the build tools", fail_when("build*"), WHEEL),
            ("the wheel", fail_when("run*"), WHEEL),
            ("a wheel of another commit", "", other),
            ("a wheel for another Python", "", WHEEL.replace("cp312", "cp313")),
            ("no wheel", 'if [ "$1" = run ]; then cat > /dev/null; exit 0; fi', WHEEL),
        ):
            with self.subTest(reason=reason):
                stand_ins = StandIns(self, docker=docker)
                stand_ins.wheel(wheel)
                result = build_engine_package(stand_ins)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("No package was written", result.stderr)
                self.assertEqual({}, self._out(stand_ins))
                self.assertEqual([], stand_ins.forbidden_commands())

    def test_arguments_and_the_archive_are_checked_first(self):
        for name in ("--archive", "--commit", "--archive-sha256", "--base-digest", "--out"):
            with self.subTest(missing=name):
                stand_ins = StandIns(self)
                result = build_engine_package(stand_ins, changes={name: None})
                self.assertNotEqual(0, result.returncode)
                self.assertRegex(result.stderr, rf"{name} \w+ is required")
                self.assertEqual([], stand_ins.calls())
        for reason, commit, changes, message in (
            ("a wrong checksum", COMMIT, {"--archive-sha256": "0" * 64}, "another checksum"),
            ("a wrong commit", OTHER_COMMIT, {}, f"made from commit {OTHER_COMMIT}"),
            ("a tag instead of a digest", COMMIT, {"--base-digest": "3.12-slim-bookworm"}, "--base-digest needs"),
        ):
            with self.subTest(reason=reason):
                stand_ins = StandIns(self)
                result = build_engine_package(stand_ins, archive=stand_ins.archive(commit=commit), changes=changes)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(message, result.stderr)
                self.assertEqual([], stand_ins.docker_commands())


@unittest.skipIf(BASH is None, "no working bash available")
class TestCopyingControllers(unittest.TestCase):
    SOURCE = {
        "__init__.py": b"",
        "aaa.py": b"a = 2\n",
        "market_making/ladder.py": b"b = 2\n",
        "market_making/new.py": b"c = 1\n",
        "market_making/same.py": b"d = 1\n",
    }
    DEST = {
        "aaa.py": b"a = 1\n",
        "market_making/ladder.py": b"b = 1\n",
        "market_making/same.py": b"d = 1\n",
        "market_making/own strategy.py": b"mine = 1\n",
    }
    # Stand-ins for mv. The last argument is the name that the file gets.
    LADDER_FAILS = (
        '#!/bin/bash\nfor last; do :; done\n'
        'case "$last" in *ladder.py) echo "no space left on device" >&2; exit 1 ;; esac\nexec /bin/mv "$@"\n'
    )
    LADDER_CHANGES = (
        '#!/bin/bash\nfor last; do :; done\n/bin/mv "$@" || exit 1\n'
        'case "$last" in *ladder.py) echo "# changed" >> "$last" ;; esac\n'
    )

    def _folders(self, stand_ins):
        return (
            write_tree(stand_ins.folder / "src" / "controllers", self.SOURCE),
            write_tree(stand_ins.folder / "api bots" / "controllers", self.DEST),
        )

    def _without_backups(self, dest):
        return {name: data for name, data in read_tree(dest).items() if not name.startswith(".backup-")}

    def _backups(self, dest):
        return {name.split("/", 1)[1]: data for name, data in read_tree(dest).items() if name.startswith(".backup-")}

    @staticmethod
    def _running(name, folder):
        """Shell code for the stand-in: one container runs and has `folder` mounted."""
        return (
            'case "$1 $2" in\n'
            '  "ps --quiet") echo 1111aaaa2222; exit 0 ;;\n'
            f'  "inspect --format") printf \'/%s\\t%s\\n\\n\' "{name}" "{folder}"; exit 0 ;;\n'
            'esac'
        )

    def test_a_copy(self):
        stand_ins = StandIns(self)
        source, dest = self._folders(stand_ins)
        result = copy_controllers(stand_ins, source, dest)
        self.assertEqual(0, result.returncode, result.stderr)

        # Every controller is new, the owner's own file is still there and is named, and nothing else is left.
        self.assertEqual(
            {
                **self.SOURCE,
                "market_making/own strategy.py": b"mine = 1\n",
                MANIFEST_NAME: manifest_of(self.SOURCE).encode("utf-8"),
            },
            self._without_backups(dest),
        )
        self.assertRegex(result.stdout, r"extra: +market_making/own strategy\.py")
        self.assertEqual(1, result.stdout.count("extra: "))
        # What was replaced was saved, and only that.
        self.assertEqual({name: self.DEST[name] for name in ("aaa.py", "market_making/ladder.py")}, self._backups(dest))
        self.assertEqual(["image ls", "ps"], stand_ins.docker_commands())

    def test_a_running_bot_blocks_the_copy_and_is_named(self):
        for reason, place in (
            ("the destination itself", ""),
            ("a folder above it, like the API", "/.."),
            ("one inside it", "/market_making"),
        ):
            with self.subTest(mounts=reason):
                stand_ins = StandIns(self)
                source, dest = self._folders(stand_ins)
                stand_ins = StandIns(self, docker=self._running("ladder-bot-1", dest.as_posix() + place))
                result = copy_controllers(stand_ins, source, dest)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("ladder-bot-1", result.stderr)
                self.assertEqual(self.DEST, read_tree(dest))
                self.assertEqual("1111aaaa2222", stand_ins.calls("docker")[-1][-1])
                self.assertEqual([], stand_ins.forbidden_commands())

    def test_a_container_that_does_not_see_the_destination_is_no_obstacle(self):
        first = StandIns(self)
        source, dest = self._folders(first)
        # A sibling whose name starts the same way is another folder.
        write_tree(dest.parent / "controllers_old", {"x.py": b""})
        stand_ins = StandIns(self, docker=self._running("database", dest.as_posix() + "_old"))
        result = copy_controllers(stand_ins, source, dest)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_docker_that_does_not_answer_blocks_the_copy(self):
        for command in ("image*", "ps*", "inspect*"):
            with self.subTest(command=command):
                first = StandIns(self)
                source, dest = self._folders(first)
                docker = fail_when(command, "cannot connect") + "\n" + self._running("bot", "/somewhere")
                result = copy_controllers(StandIns(self, docker=docker), source, dest)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("Nothing was changed", result.stderr)
                self.assertEqual(self.DEST, read_tree(dest))

    def test_a_file_that_changed_after_the_copy_is_found(self):
        stand_ins = StandIns(self)
        source, dest = self._folders(stand_ins)
        stand_ins.tool("mv", self.LADDER_CHANGES)
        result = copy_controllers(stand_ins, source, dest)
        self.assertNotEqual(0, result.returncode)
        self.assertRegex(result.stdout, r"different: market_making/ladder\.py")
        self.assertNotRegex(result.stdout, r"different: aaa\.py")
        self.assertIn("Nothing was put back", result.stderr)

    def test_a_copy_that_stops_half_way_puts_nothing_back_and_says_so(self):
        stand_ins = StandIns(self)
        source, dest = self._folders(stand_ins)
        stand_ins.tool("mv", self.LADDER_FAILS)
        result = copy_controllers(stand_ins, source, dest)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("stopped at market_making/ladder.py", result.stderr)
        self.assertIn("Nothing was put back", result.stderr)
        self.assertIn(".backup-", result.stderr)
        # The file is whole and old, no temporary file is left, and every original was saved before the first copy.
        left = self._without_backups(dest)
        self.assertEqual(self.DEST["market_making/ladder.py"], left["market_making/ladder.py"])
        self.assertLessEqual(set(left), set(self.SOURCE) | set(self.DEST))
        self.assertEqual({name: self.DEST[name] for name in ("aaa.py", "market_making/ladder.py")}, self._backups(dest))
        # Running it again finishes the copy.
        stand_ins.tool("mv", '#!/bin/bash\nexec /bin/mv "$@"\n')
        result = copy_controllers(stand_ins, source, dest)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(self.SOURCE["market_making/ladder.py"], (dest / "market_making/ladder.py").read_bytes())

    def test_originals_that_cannot_be_saved_block_the_copy(self):
        stand_ins = StandIns(self)
        source, dest = self._folders(stand_ins)
        stand_ins.tool("cp", '#!/bin/bash\necho "no space left on device" >&2\nexit 1\n')
        result = copy_controllers(stand_ins, source, dest)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("No controller was changed", result.stderr)
        self.assertEqual(self.DEST, self._without_backups(dest))

    def test_check_compares_and_changes_nothing(self):
        stand_ins = StandIns(self)
        source, dest = self._folders(stand_ins)
        self.assertEqual(0, copy_controllers(stand_ins, source, dest).returncode)
        for reason, change, named in (
            ("equal", None, None),
            ("a changed file", ("aaa.py", b"a = 3\n"), "different: aaa.py"),
            ("a missing file", ("market_making/new.py", None), "missing:   market_making/new.py"),
            ("a changed manifest", (MANIFEST_NAME, b"old\n"), f"different or missing: {MANIFEST_NAME}"),
        ):
            with self.subTest(reason=reason):
                target = dest / change[0] if change else None
                original = target.read_bytes() if change else None
                if change and change[1] is None:
                    target.unlink()
                elif change:
                    target.write_bytes(change[1])
                before = read_tree(dest)
                # A running bot is no obstacle, because nothing is written.
                checking = StandIns(self, docker=self._running("ladder-bot-1", dest.as_posix()))
                result = copy_controllers(checking, source, dest, "--check")
                self.assertEqual(change is None, result.returncode == 0, result.stderr)
                if named:
                    self.assertIn(named, result.stdout)
                self.assertEqual(before, read_tree(dest))
                self.assertEqual(["image ls"], checking.docker_commands())
                if change:
                    target.write_bytes(original)

    def test_the_image_of_the_commit_tells_whether_the_source_is_right(self):
        right = sha256(manifest_of(self.SOURCE).encode("utf-8"))
        for label, accepted in ((right, True), ("0" * 64, False)):
            with self.subTest(accepted=accepted):
                stand_ins = StandIns(self, docker=(
                    f'case "$1 $2" in "image ls") echo 1234; exit 0 ;; "image inspect") echo {label}; exit 0 ;; esac'
                ))
                source, dest = self._folders(stand_ins)
                result = copy_controllers(stand_ins, source, dest)
                self.assertEqual(accepted, result.returncode == 0, result.stderr)
                self.assertEqual(IMAGE, stand_ins.calls("docker")[1][-1])
                if not accepted:
                    self.assertIn(f"does not have the controllers of {IMAGE}", result.stderr)
                    self.assertEqual(self.DEST, read_tree(dest))

    def test_the_other_arguments(self):
        for changes, message in (
            ({"--source": None}, "--source DIR is required"),
            ({"--commit": None}, "--commit ID is required"),
            ({"--commit": COMMIT[:12]}, "--commit needs the full id"),
        ):
            with self.subTest(changes=changes):
                stand_ins = StandIns(self)
                source, dest = self._folders(stand_ins)
                result = copy_controllers(stand_ins, source, dest, changes=changes)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.DEST, read_tree(dest))
                self.assertEqual([], stand_ins.calls())

    def test_the_top_of_the_repository_is_no_source(self):
        # Every Python file of the repository would land in the folder of the bots.
        stand_ins = StandIns(self)
        source, dest = self._folders(stand_ins)
        result = copy_controllers(stand_ins, source.parent, dest)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("not a controllers folder", result.stderr)
        self.assertEqual(self.DEST, read_tree(dest))


if __name__ == "__main__":
    unittest.main()
