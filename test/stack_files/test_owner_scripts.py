"""The scripts of the owner: building the image of the bot, the engine package, and copying the controllers.

Every test runs a whole script. Only `docker` and `git` are stand-ins, see stand_ins.py; everything else, such as tar,
sha256sum and cmp, is real.
"""

import os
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
    labelled_image,
    manifest_of,
    read_tree,
    running_containers,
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


def run_options(call):
    """Split a `docker run` into its options, and the image with what follows it: the arguments of the program."""
    options, rest = [], call[2:]
    while rest and rest[0].startswith("-"):
        size = 2 if rest[0] in ("--network", "--entrypoint", "--name") else 1
        options.append(rest[:size])
        rest = rest[size:]
    return options, rest


def runs_with_a_network(calls):
    """Every `docker run` that is not cut off by exactly one `--network none` in front of the image that was built."""
    faults = []
    for call in calls:
        if call[1] == "run":
            options, rest = run_options(call)
            networks = [option for option in options if option[0].startswith("--net")]
            if networks != [["--network", "none"]] or rest[:1] != [IMAGE_ID]:
                faults.append(call)
    return faults


def names_given_by_a_build(calls):
    """Every argument of a `docker build` that gives a name. Only `docker tag` may do that, after the checks."""
    return [
        argument for call in calls if call[1] == "build" for argument in call[2:]
        if re.match(r"--(tag|output)(=|$)|-(?!-)\w*[to]", argument) or IMAGE in argument
    ]


def fail_when(words, message="no space left on device"):
    """Shell code for the stand-in: the Docker command whose arguments match `words` fails."""
    return f'case "$*" in {words}) echo "{message}" >&2; exit 1 ;; esac'


def checksum_fails_for(start):
    """A stand-in for sha256sum: it cannot read the file that starts with these characters."""
    return (
        '#!/bin/bash\ncat > "@FOLDER@/input"\n'
        f'if [ "$(head -c {len(start)} "@FOLDER@/input")" = "{start}" ]; then\n'
        '  echo "input/output error" >&2\n  exit 1\nfi\n'
        'exec /usr/bin/sha256sum < "@FOLDER@/input"\n'
    )


def listing_fails_in(folder):
    """A stand-in for find: in the folder with this name it ends with an error, after it has already named files."""
    return (
        '#!/bin/bash\n/usr/bin/find "$@" || exit 1\n'
        f'case "$PWD" in *"{folder}") echo "input/output error" >&2; exit 1 ;; esac\n'
    )


def link_folder(link, target):
    """A link to a folder. Windows makes a junction without special rights, and bash takes it for a link as well."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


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
            ("--python", "3.13"),  # bip-utils and injective-py exclude each other there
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

    def test_a_build_folder_that_cannot_be_read(self):
        # A list that failed is empty too, but the folder can have the manifest of an earlier image.
        stand_ins = StandIns(self)
        earlier = {"hummingbot-nonkyc-a1b2c3d4e5f6.manifest.txt": b"an earlier image\n"}
        write_tree(stand_ins.folder / "build", earlier)
        stand_ins.tool("ls", '#!/bin/bash\necho "input/output error" >&2\nexit 2\n')
        result = build_image(stand_ins)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Cannot read the folder", result.stderr)
        self.assertEqual(earlier, read_tree(stand_ins.folder / "build"))
        self.assertNotIn("build", stand_ins.docker_commands())

    def test_a_file_for_the_image_in_the_build_folder(self):
        for reason, name, build_dir in (
            ("the build folder itself", "build", "build"),
            ("a folder above it, which is made together with it", "images", "images/build"),
            ("a file that the build writes", "build/hummingbot-nonkyc-a1b2c3d4e5f6.manifest.txt", "build"),
            ("the folder of the source", "build/src", "build"),
        ):
            with self.subTest(reason=reason):
                stand_ins = StandIns(self)
                saved, build = stand_ins.folder / name, stand_ins.folder / build_dir
                if saved.parent == build:
                    build.mkdir()
                result = build_image(stand_ins, "--save", saved.as_posix(), changes={"--build-dir": build.as_posix()})
                self.assertNotEqual(0, result.returncode)
                self.assertIn("--save needs a file outside of --build-dir", result.stderr)
                self.assertEqual({}, read_tree(build))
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
        self.assertEqual([], names_given_by_a_build([build]))
        for words in (["--tag", IMAGE], [f"--tag={IMAGE}"], ["-t", "bot"], ["-tbot"], ["--output=type=image,name=bot"]):
            self.assertTrue(names_given_by_a_build([["docker", "build", *words, "."]]), words)
        self.assertEqual(["docker", "tag", IMAGE_ID, IMAGE], tag)
        self.assertEqual(["docker", "save", IMAGE], save)
        for call in stand_ins.calls("docker"):
            for argument in call:
                self.assertNotIn("latest", argument)
                self.assertFalse(argument.startswith("hummingbot/"), argument)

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
        for words in (
            [IMAGE_ID, "python"],
            [IMAGE_ID, "python", "--network", "none"],
            ["--entrypoint", "python", IMAGE_ID, "--network", "none"],
            ["--network", "bridge", IMAGE_ID],
            ["--network", "none", "--network", "bridge", IMAGE_ID],
            ["--network", "none", "another image", IMAGE_ID],
        ):
            self.assertTrue(runs_with_a_network([["docker", "run", "--rm", *words]]), words)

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

    def test_the_release_stage_installs_the_security_updates_first(self):
        release = source_tree()["Dockerfile"].decode("utf-8").split(" AS release\n")[1]
        commands = [command.strip() for command in run_instructions(release)[0][len("RUN "):].split("&&")]
        self.assertEqual(["apt-get update", "apt-get upgrade -y"], commands[:2])
        self.assertTrue(commands[2].startswith("apt-get install "), commands[2])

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
        for wanted, found, accepted in (("3.12", "3.12", True), ("3.11", "3.11", True), ("3.12", "3.13", False)):
            with self.subTest(wanted=wanted, found=found):
                stand_ins = StandIns(self, docker=f'case "$*" in *version_info*) echo {found}; exit 0 ;; esac')
                changes = {} if wanted == "3.12" else {"--python": wanted}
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
            f"image={IMAGE}", f"image_id={IMAGE_ID}", f"commit={COMMIT}", "python=3.12",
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
                self.assertEqual([], names_given_by_a_build(stand_ins.calls("docker")))
                self.assertEqual([], stand_ins.forbidden_commands())
                self.assertFalse(saved.exists())

    def test_a_checksum_that_cannot_be_computed_gives_no_name(self):
        # The image has the hash of the controllers, its manifest the one of the packages. Neither may be wrong.
        for reason, start, message in (
            ("a controller", "class Ladder:", "Cannot read every controller"),
            ("the package list", "aiohttp==", "packages.txt. The image got no name"),
        ):
            with self.subTest(reason=reason):
                stand_ins = StandIns(self)
                stand_ins.tool("sha256sum", checksum_fails_for(start))
                result = build_image(stand_ins)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(message, result.stderr)
                self.assertEqual(reason == "the package list", "build" in stand_ins.docker_commands())
                self.assertNotIn("tag", stand_ins.docker_commands())

    def test_controllers_that_cannot_all_be_listed_give_no_image(self):
        stand_ins = StandIns(self)
        stand_ins.tool("find", listing_fails_in("/src/controllers"))
        result = build_image(stand_ins)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Cannot read every controller", result.stderr)
        self.assertNotIn("build", stand_ins.docker_commands())

    def test_a_file_that_cannot_be_written_leaves_the_checked_image(self):
        stand_ins = StandIns(self, docker='if [ "$1" = save ]; then echo "a part"; exit 1; fi')
        saved = stand_ins.folder / "bot image.tar"
        result = build_image(stand_ins, "--save", saved.as_posix())
        self.assertNotEqual(0, result.returncode)
        self.assertIn(f"The image {IMAGE} is built and checked", result.stderr)
        self.assertEqual([], list(stand_ins.folder.glob("bot image.tar*")))
        self.assertEqual([], stand_ins.forbidden_commands())

    def test_a_folder_that_took_the_name_of_the_file_is_an_error(self):
        # A plain mv would put the image into the folder under its temporary name and report success.
        stand_ins = StandIns(self, docker='if [ "$1" = save ]; then mkdir "@FOLDER@/bot image.tar"; fi')
        saved = stand_ins.folder / "bot image.tar"
        result = build_image(stand_ins, "--save", saved.as_posix())
        self.assertNotEqual(0, result.returncode)
        self.assertIn(f"The image {IMAGE} is built and checked", result.stderr)
        self.assertEqual([saved], list(stand_ins.folder.glob("bot image.tar*")))
        self.assertEqual([], list(saved.iterdir()))

    def test_a_failure_removes_only_what_this_run_wrote(self):
        # A file with the name that the script once used for its unfinished image can be the owner's.
        for reason, docker in (
            ("the image cannot be written", 'if [ "$1" = save ]; then echo "a part"; exit 1; fi'),
            ("everything works", ""),
        ):
            with self.subTest(reason=reason):
                stand_ins = StandIns(self, docker=docker)
                (stand_ins.folder / "bot image.tar.part").write_bytes(b"mine")
                result = build_image(stand_ins, "--save", (stand_ins.folder / "bot image.tar").as_posix())
                self.assertEqual(not docker, result.returncode == 0, result.stderr)
                self.assertEqual(b"mine", (stand_ins.folder / "bot image.tar.part").read_bytes())
                self.assertEqual([], list(stand_ins.folder.glob(".hummingbot-nonkyc-save*")))

    def test_a_file_that_appears_during_the_build_is_not_overwritten(self):
        for name in ("bot image.tar", "bot image.tar.sha256"):
            with self.subTest(name=name):
                stand_ins = StandIns(self, docker=f'if [ "$1" = save ]; then printf mine > "@FOLDER@/{name}"; fi')
                result = build_image(stand_ins, "--save", (stand_ins.folder / "bot image.tar").as_posix())
                self.assertNotEqual(0, result.returncode)
                self.assertIn("not overwritten", result.stderr)
                self.assertIn(f"The image {IMAGE} is built and checked", result.stderr)
                self.assertEqual([name], [path.name for path in stand_ins.folder.glob("bot image.tar*")])
                self.assertEqual(b"mine", (stand_ins.folder / name).read_bytes())

    def test_the_name_in_the_checksum_file_needs_no_other_program(self):
        # The failure of a program inside the arguments of printf went unnoticed, and the line then had no name.
        stand_ins = StandIns(self)
        stand_ins.tool("basename", '#!/bin/bash\necho "cannot start" >&2\nexit 1\n')
        saved = stand_ins.folder / "bot image.tar"
        result = build_image(stand_ins, "--save", saved.as_posix())
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(
            f"{sha256(saved.read_bytes())}  bot image.tar\n",
            (stand_ins.folder / "bot image.tar.sha256").read_text(encoding="utf-8"),
        )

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
        # The source goes in through the standard input, which Docker only connects with --interactive. The container
        # runs the image with the build tools and sees no folder of this computer.
        options, program = run_options(stand_ins.calls("docker")[1])
        self.assertCountEqual([["--rm"], ["--interactive"], ["--network", "none"], ["--name", "hbx-wheel"]], options)
        self.assertEqual([IMAGE_ID, "sh", "-c"], program[:-1])
        self.assertRegex(program[-1], r"(?m)^pip wheel --no-deps --no-build-isolation ")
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

    def test_a_result_file_that_the_first_look_did_not_find_is_not_overwritten(self):
        # The first look uses a pattern. It finds nothing in a folder that cannot be listed, or that comes later.
        for name in (WHEEL, f"{WHEEL}.sha256", f"{WHEEL}.commit"):
            with self.subTest(name=name):
                stand_ins = StandIns(self, docker=f'if [ "$1" = run ]; then printf mine > "@FOLDER@/out/{name}"; fi')
                stand_ins.wheel()
                result = build_engine_package(stand_ins)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("not overwritten", result.stderr)
                self.assertEqual({name: b"mine"}, self._out(stand_ins))

    def test_a_failure_while_the_package_is_put_in_place_leaves_nothing(self):
        # The stand-in fails for the last of the three files. The two before it are taken back.
        stand_ins = StandIns(self)
        stand_ins.wheel()
        stand_ins.tool(
            "mv", '#!/bin/bash\nfor last; do :; done\n'
            'case "$last" in *.whl) echo "input/output error" >&2; exit 1 ;; esac\nexec /bin/mv "$@"\n'
        )
        write_tree(stand_ins.folder / "out", {f"{WHEEL}.part": b"mine"})
        result = build_engine_package(stand_ins)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("The package could not be written", result.stderr)
        self.assertEqual({f"{WHEEL}.part": b"mine"}, self._out(stand_ins))
        self.assertEqual([f"{WHEEL}.part"], [path.name for path in (stand_ins.folder / "out").iterdir()])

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
                first = StandIns(self)
                source, dest = self._folders(first)
                # Three containers run. Only the second one has the destination, and as its second mount.
                stand_ins = StandIns(self, docker=running_containers(
                    ("database", "/somewhere/data"),
                    ("ladder-bot-1", "/somewhere/logs", dest.as_posix() + place),
                    ("broker", "/somewhere/broker"),
                ))
                result = copy_controllers(stand_ins, source, dest)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("have the destination mounted: ladder-bot-1. Stop them first", result.stderr)
                self.assertEqual(self.DEST, read_tree(dest))
                self.assertEqual(["image ls", "ps", "inspect"], stand_ins.docker_commands())

    def test_a_container_that_does_not_see_the_destination_is_no_obstacle(self):
        first = StandIns(self)
        source, dest = self._folders(first)
        # A sibling whose name starts the same way is another folder.
        write_tree(dest.parent / "controllers_old", {"x.py": b""})
        stand_ins = StandIns(self, docker=running_containers(("database", dest.as_posix() + "_old")))
        result = copy_controllers(stand_ins, source, dest)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["image ls", "ps", "inspect"], stand_ins.docker_commands())

    def test_a_linked_folder_at_the_destination_blocks_the_copy(self):
        # The running bot has the other tree mounted, so the search for running containers rightly finds nothing.
        first = StandIns(self)
        source, dest = self._folders(first)
        other = write_tree(first.folder / "the other stack", {"market_making/ladder.py": b"b = 1\n"})
        dest = write_tree(first.folder / "linked" / "controllers", {"aaa.py": b"a = 1\n"})
        link_folder(dest / "market_making", other / "market_making")
        stand_ins = StandIns(self, docker=running_containers(("ladder-bot-1", other.as_posix())))
        result = copy_controllers(stand_ins, source, dest)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("The folder market_making at the destination is a link", result.stderr)
        self.assertEqual({"market_making/ladder.py": b"b = 1\n"}, read_tree(other))
        self.assertEqual(["aaa.py", "market_making"], sorted(path.name for path in dest.iterdir()))
        self.assertEqual(b"a = 1\n", (dest / "aaa.py").read_bytes())

    def test_a_folder_that_cannot_be_listed_is_an_error(self):
        for reason, folder, message in (
            ("the source", "/src/controllers", "Cannot read every controller"),
            ("the destination", "/api bots/controllers", "Cannot list every file"),
        ):
            with self.subTest(reason=reason):
                stand_ins = StandIns(self)
                source, dest = self._folders(stand_ins)
                stand_ins.tool("find", listing_fails_in(folder))
                result = copy_controllers(stand_ins, source, dest)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(message, result.stderr)
                if reason == "the source":
                    self.assertEqual(self.DEST, read_tree(dest))

    def test_docker_that_does_not_answer_blocks_the_copy(self):
        for command in ("image*", "ps*", "inspect*"):
            with self.subTest(command=command):
                first = StandIns(self)
                source, dest = self._folders(first)
                docker = fail_when(command, "cannot connect") + "\n" + running_containers(("bot", "/somewhere"))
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
        self.assertIn("stopped at market_making/ladder.py, after 2 of 4 file(s)", result.stderr)
        self.assertIn("Nothing was put back", result.stderr)
        self.assertIn(".backup-", result.stderr)
        # The two files before it are the new ones and stay. The file itself is whole and old, the one after it was not
        # reached, and no temporary file is left. Every original was saved before the first copy.
        copied = {name: self.SOURCE[name] for name in ("__init__.py", "aaa.py")}
        self.assertNotEqual(self.DEST["aaa.py"], copied["aaa.py"])
        self.assertEqual({**self.DEST, **copied}, self._without_backups(dest))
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

    def test_a_destination_that_is_up_to_date_is_left_untouched(self):
        stand_ins = StandIns(self)
        source, dest = self._folders(stand_ins)
        self.assertEqual(0, copy_controllers(stand_ins, source, dest).returncode)
        before = read_tree(dest)
        # A second run has nothing to replace, also not the manifest, which it would have to save first.
        stand_ins.tool("mv", '#!/bin/bash\necho "no space left on device" >&2\nexit 1\n')
        result = copy_controllers(stand_ins, source, dest)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("already up to date", result.stdout)
        self.assertEqual(before, read_tree(dest))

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
                checking = StandIns(self, docker=running_containers(("ladder-bot-1", dest.as_posix())))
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
        # The name of the image has only the first 12 digits of the commit, so this commit has the same one.
        neighbour = COMMIT[:12] + "0" * 28
        for reason, commit, manifest, message in (
            ("the right one", COMMIT, right, None),
            ("other controllers", COMMIT, "0" * 64, f"does not have the controllers of {IMAGE}"),
            ("another commit", neighbour, right, f"made from commit {neighbour}, not from {COMMIT}"),
            ("an image without the labels", "", "", "made from commit"),
        ):
            for option in ((), ("--check",)):
                with self.subTest(reason=reason, option=option):
                    stand_ins = StandIns(self, docker=labelled_image(commit, manifest))
                    source, dest = self._folders(stand_ins)
                    result = copy_controllers(stand_ins, source, dest, *option)
                    self.assertEqual(IMAGE, stand_ins.calls("docker")[1][-1])
                    if message:
                        self.assertNotEqual(0, result.returncode)
                        self.assertIn(message, result.stderr)
                    else:
                        # The check that follows finds the old controllers. The copy replaces them.
                        self.assertEqual(not option, result.returncode == 0, result.stderr)
                        self.assertIn(f"has the controllers of {IMAGE}", result.stdout)
                    if message or option:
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
