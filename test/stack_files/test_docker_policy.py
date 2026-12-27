"""The policy between the API and Docker on the NAS (scripts/owner/docker_policy). It runs on Linux as root; here its
rules are tested without Docker, without a mount and on every system."""
import contextlib
import ctypes
import importlib.util
import http.client
import json
import os
import socketserver
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import MagicMock, patch

FILE = Path(__file__).resolve().parents[2] / "scripts" / "owner" / "docker_policy" / "hummingbot-docker-proxy.py"
VPN, API, BOT = "a" * 64, "b" * 64, "c" * 64
IMAGE_ID = "sha256:" + "d" * 64
IMAGE = "hummingbot-nonkyc:0123456789ab"
NAME = "LADDER-20261224-201530-123456-a1b2c3"
BOTS = "/nas/bots"
PROJECT = "a_stack"
LEASE = "9" * 32
TARGETS = ("conf", "conf/connectors", "conf/scripts", "conf/controllers", "data", "logs")


def load_policy():
    spec = importlib.util.spec_from_file_location("hummingbot_docker_policy", FILE)
    module = importlib.util.module_from_spec(spec)
    with patch.object(ctypes, "CDLL", MagicMock()), \
            patch.multiple(os, create=True, O_PATH=0, O_DIRECTORY=0, O_NOFOLLOW=0), \
            patch.object(socketserver, "UnixStreamServer", socketserver.TCPServer, create=True):
        spec.loader.exec_module(module)
    return module


policy_module = load_policy()


def labels(name, **others):
    return {"com.docker.compose.project": PROJECT, "com.docker.compose.service": "hummingbot-bot-" + name, **others}


CONTAINERS = {
    VPN: {
        "Id": VPN, "Name": "/vpn", "Mounts": [], "HostConfig": {"NetworkMode": "a_stack_default"},
        "State": {"Status": "running", "Running": True, "Health": {"Status": "healthy", "Log": ["203.0.113.7"]}},
        "Config": {"Env": ["WIREGUARD_PRIVATE_KEY=made-up"], "Healthcheck": {"Test": ["CMD-SHELL", "a command"]},
                   "Labels": {"com.docker.compose.project": PROJECT, "com.docker.compose.service": "gluetun"}},
    },
    API: {
        "Id": API, "Name": "/api", "HostConfig": {"NetworkMode": "container:" + VPN, "Binds": ["private"]},
        "Mounts": [{"Destination": "/hummingbot-api/bots", "Source": BOTS}, {"Destination": "/x", "Source": "/private"}],
        "State": {"Status": "running", "Running": True},
        "Config": {"Env": ["PASSWORD=made-up"], "Labels": {"com.docker.compose.project": PROJECT}},
    },
    "e" * 64: {
        "Id": "e" * 64, "Name": "/wallet", "Mounts": [], "HostConfig": {"NetworkMode": "none"},
        "State": {"Status": "running", "Running": True}, "Config": {"Env": ["KEY=made-up"], "Labels": {}},
    },
}


def create_request(**changes):
    """What the docker package sends for the new API. Fields that it leaves out are None or False."""
    folder = f"{BOTS}/instances/{NAME}"
    binds = [f"{folder}/{target}:/home/hummingbot/{target}:rw" for target in TARGETS]
    binds += [f"{BOTS}/{target}:/home/hummingbot/{target}:rw" for target in ("scripts", "controllers")]
    request = {
        "Hostname": None, "Domainname": None, "ExposedPorts": None, "User": None, "Tty": True, "OpenStdin": True,
        "StdinOnce": False, "AttachStdin": False, "AttachStdout": False, "AttachStderr": False, "Cmd": None, "Image": IMAGE,
        "Env": ["CONFIG_PASSWORD=made-up", f"SCRIPT_CONFIG={NAME}.yml", "RESUMED_FROM_SCRIPT_CONFIG=OLD-1.yml"],
        "Volumes": {bind.split(":")[1]: {} for bind in binds}, "NetworkDisabled": False, "Entrypoint": None,
        "WorkingDir": None, "NetworkingConfig": None, "MacAddress": None, "Labels": labels(NAME, autoheal="true"),
        "StopSignal": None, "Healthcheck": None, "StopTimeout": 60, "Runtime": None,
        "HostConfig": {"NetworkMode": "container:" + VPN, "Binds": binds, "SecurityOpt": ["no-new-privileges"],
                       "LogConfig": {"Type": "json-file", "Config": {}}},
    }
    host = changes.pop("host", {})
    request.update(changes)
    request["HostConfig"].update(host)
    return request


class DockerPolicyTest(unittest.TestCase):
    def setUp(self):
        self.sent, self.bots = [], []
        self.policy = object.__new__(policy_module.Policy)
        self.policy.bots, self.policy.aliases = PurePosixPath(BOTS), PurePosixPath("/nas/aliases")
        self.policy.state, self.policy.project = MagicMock(), PROJECT
        self.policy.vpn_name, self.policy.api_name, self.policy.legacy_container = "vpn", "api", None
        self.policy.local_images = {IMAGE_ID}
        self.policy.mounts = self.policy.discard = lambda *_: None
        for name, stand_in in (("daemon", self.daemon), ("atomic_json", MagicMock()),
                               ("directory_fd", lambda _: contextlib.nullcontext())):
            each = patch.object(policy_module, name, stand_in)
            each.start()
            self.addCleanup(each.stop)

    def daemon(self, method, path, parameters=None, body=None):
        self.sent.append((method, path, body))
        if method == "POST":
            return 201, {}, json.dumps({"Id": BOT}).encode()
        if path.startswith("/images/"):
            image_id = IMAGE_ID if path in (f"/images/{IMAGE}/json", f"/images/{IMAGE_ID}/json") else "sha256:" + "f" * 64
            return 200, {}, json.dumps({"Id": image_id, "RepoDigests": ["hummingbot/hummingbot@" + image_id]}).encode()
        wanted = path.split("/")[2]
        if wanted == "unclear":
            return 500, {}, b"{}"
        for container in [*CONTAINERS.values(), *self.bots]:
            if wanted in (container["Id"], container["Name"][1:]):
                return 200, {}, json.dumps(container).encode()
        return 404, {}, b""

    def ask(self, method, path, body=None, **parameters):
        return self.policy.route(method, "", path, parameters, body)

    def created(self, request):
        self.assertEqual(201, self.ask("POST", "/containers/create", request, name=NAME)[0])
        return self.sent[-1][2]

    def test_a_bot_of_the_new_api_gets_exactly_what_the_policy_allows(self):
        sent = self.created(create_request())
        self.assertEqual({"Image", "Env", "Labels", "Tty", "OpenStdin", "HostConfig", "StopTimeout"}, set(sent))
        self.assertEqual((IMAGE_ID, 60), (sent["Image"], sent["StopTimeout"]))
        host = sent["HostConfig"]
        self.assertEqual({"NetworkMode", "Binds", "SecurityOpt", "CapDrop", "LogConfig", "RestartPolicy"}, set(host))
        self.assertEqual(["NET_RAW"], host["CapDrop"])
        self.assertEqual("container:" + VPN, host["NetworkMode"])
        self.assertEqual(["no-new-privileges:true"], host["SecurityOpt"])

    def test_the_stack_without_a_vpn_has_other_names_and_says_which_exchanges_exist(self):
        self.policy.network_service, self.policy.bot_service = "net", "hummingbot-us-bot-"
        self.policy.fixed_env = {"HUMMINGBOT_ONLY_EXCHANGES": "kraken gemini"}
        request = create_request(Labels={"com.docker.compose.project": PROJECT, "com.docker.compose.service": "hummingbot-us-bot-" + NAME})
        with self.assertRaises(policy_module.Refused):
            self.created(request)  # the network of the other stack
        with patch.dict(CONTAINERS[VPN]["Config"]["Labels"], {"com.docker.compose.service": "net"}):
            sent = self.created(request)
            self.assertEqual("hummingbot-us-bot-" + NAME, sent["Labels"]["com.docker.compose.service"])
            self.assertEqual("HUMMINGBOT_ONLY_EXCHANGES=kraken gemini", sent["Env"][-1])
            with self.assertRaises(policy_module.Refused):  # the API cannot choose them itself
                self.created(create_request(Env=["HUMMINGBOT_ONLY_EXCHANGES=nonkyc"], Labels=request["Labels"]))

    def test_a_bot_of_the_api_before_the_upgrade_is_still_allowed(self):
        request = create_request(host={"NetworkMode": "container:vpn"}, Env=["CONFIG_PASSWORD=x", "SCRIPT_CONFIG=a.yml"])
        del request["StopTimeout"], request["HostConfig"]["SecurityOpt"]
        sent = self.created(request)
        self.assertNotIn("StopTimeout", sent)
        self.assertEqual(["no-new-privileges:true"], sent["HostConfig"]["SecurityOpt"])

    def test_everything_else_is_refused(self):
        env = create_request()["Env"][:2]
        for case, request in {
            "an image that is not named": create_request(Image="hummingbot-nonkyc:ffffffffffff"),
            "another repository": create_request(Image="alpine:latest"),
            "an image of the publisher that is not named": create_request(Image="hummingbot/hummingbot:latest"),
            "the network of the host": create_request(host={"NetworkMode": "host"}),
            "a network of its own": create_request(host={"NetworkMode": "bridge"}),
            "the network of another container": create_request(host={"NetworkMode": "container:" + API}),
            "another security option": create_request(host={"SecurityOpt": ["apparmor=unconfined"]}),
            "one more security option": create_request(host={"SecurityOpt": ["no-new-privileges", "seccomp=unconfined"]}),
            "privileges": create_request(host={"Privileged": True}),
            "a restart policy": create_request(host={"RestartPolicy": {"Name": "always"}}),
            "a folder of the NAS": create_request(host={"Binds": ["/:/home/hummingbot/conf:rw"]}),
            "another variable": create_request(Env=[*env, "LD_PRELOAD=/x.so"]),
            "a predecessor with a path": create_request(Env=[*env, "RESUMED_FROM_SCRIPT_CONFIG=../x.yml"]),
            "a predecessor that is no file": create_request(Env=[*env, "RESUMED_FROM_SCRIPT_CONFIG="]),
            "a predecessor in the folder above": create_request(Env=[*env, "RESUMED_FROM_SCRIPT_CONFIG=..yml"]),
            "a script with a path": create_request(Env=["CONFIG_PASSWORD=x", "SCRIPT_CONFIG=../../x.yml"]),
            "a script that is no file": create_request(Env=["CONFIG_PASSWORD=x", "SCRIPT_CONFIG="]),
            "no time to stop": create_request(StopTimeout=0),
            "too much time to stop": create_request(StopTimeout=61),
            "a time that is no number": create_request(StopTimeout="60"),
            "a time that is a truth value": create_request(StopTimeout=True),
            "another user": create_request(User="0:0"),
            "a command": create_request(Cmd=["sh"]),
        }.items():
            with self.subTest(case):
                with self.assertRaises(policy_module.Refused):
                    self.ask("POST", "/containers/create", request, name=NAME)
                self.assertFalse([path for method, path, _ in self.sent if method == "POST"])

    def test_a_bot_whose_books_would_stay_in_the_container_is_refused(self):
        for folder in ("conf", "data", "logs"):
            request = create_request()
            target = "/home/hummingbot/" + folder
            request["HostConfig"]["Binds"] = [b for b in request["HostConfig"]["Binds"] if b.split(":")[1] != target]
            del request["Volumes"][target]
            with self.subTest(folder), self.assertRaises(policy_module.Refused):
                self.ask("POST", "/containers/create", request, name=NAME)

    def test_only_an_image_that_is_allowed_now_can_be_started(self):
        """The id can have been taken from the list since the container was made. It can still be stopped and removed."""
        self._bot_with_pinned_folders()
        bot = self.bots[0]
        bot["HostConfig"]["SecurityOpt"] = ["no-new-privileges:true"]
        self.policy.is_same_folder = lambda source, mounted: True
        for image, code in ((IMAGE_ID, 201), ("sha256:" + "f" * 64, None)):
            bot["Image"] = image
            with self.subTest(image=image):
                if code is None:
                    with self.assertRaises(policy_module.Refused):
                        self.ask("POST", f"/containers/{NAME}/start")
                else:
                    self.assertEqual(code, self.ask("POST", f"/containers/{NAME}/start")[0])
        self.assertEqual(201, self.ask("POST", f"/containers/{NAME}/stop")[0])

    def test_a_bot_does_not_start_on_folders_that_were_replaced(self):
        self._bot_with_pinned_folders()
        self.bots[0].update(Image=IMAGE_ID)
        self.bots[0]["HostConfig"]["SecurityOpt"] = ["no-new-privileges:true"]
        self.policy.is_same_folder = lambda source, mounted: not source.endswith("/data")
        with self.assertRaises(policy_module.Refused):
            self.ask("POST", f"/containers/{NAME}/start")
        self.assertFalse([sent for sent in self.sent if sent[0] == "POST"])

    def test_a_folder_that_is_gone_does_not_keep_the_policy_from_starting(self):
        records = []
        for name in ("first", "second"):
            record = MagicMock(stem=LEASE)
            record.name = LEASE + ".json"
            record.read_bytes.return_value = json.dumps({"name": NAME, "binds": [name]}).encode()
            records.append(record)
        self._bot_with_pinned_folders()
        self.policy.state.glob.return_value = records
        mounted = []

        def mounts(lease, binds):
            if binds == ["first"]:
                raise FileNotFoundError
            mounted.append(binds)

        self.policy.mounts = mounts
        with patch("sys.stderr"):
            self.policy.restore()
        self.assertEqual([["second"]], mounted)

    def test_every_name_of_a_file_that_the_api_allows_is_allowed(self):
        for predecessor in ("_ladder.yml", "-ladder.yml", "a.yml", NAME + ".yml", "a" * 200 + ".yml"):
            with self.subTest(predecessor):
                variable = "RESUMED_FROM_SCRIPT_CONFIG=" + predecessor
                self.assertIn(variable, self.created(create_request(Env=["CONFIG_PASSWORD=x", variable]))["Env"])

    def test_a_long_name_of_a_bot_can_be_used_everywhere(self):
        name = "L" * 150 + "-20261224-201530-123456-a1b2c3"
        self.assertTrue(policy_module.BOT_NAME.fullmatch(name))
        self.assertEqual(404, self.ask("GET", f"/containers/{name}/json")[0])

    def test_docker_without_an_answer_is_not_an_absent_container(self):
        """The API would go on from the data of a bot that still runs."""
        for method, path in (("GET", "/containers/unclear/json"), ("DELETE", "/containers/unclear")):
            with self.subTest(method), self.assertRaises(http.client.HTTPException):
                self.ask(method, path)
        self.assertEqual(404, self.ask("GET", "/containers/nobody/json")[0])

    def test_the_folders_of_a_bot_are_kept_if_docker_does_not_answer_at_the_start(self):
        given_up = []
        self.policy.discard = lambda lease, binds: given_up.append(lease)
        record = MagicMock(stem=LEASE)
        record.name = LEASE + ".json"
        self.policy.state.glob.return_value = [record]
        for name, expected in (("unclear", []), ("nobody", [LEASE])):
            record.read_bytes.return_value = json.dumps({"name": name, "binds": []}).encode()
            with self.subTest(name):
                with contextlib.suppress(http.client.HTTPException):
                    self.policy.restore()
                self.assertEqual(expected, given_up)

    def _bot_with_pinned_folders(self, record_name=NAME):
        """A bot as Docker shows it: its folders are the mounts that the policy has made for them."""
        binds = [bind.split(":") for bind in create_request()["HostConfig"]["Binds"]]
        self.bots.append({
            "Id": BOT, "Name": "/" + NAME, "HostConfig": {"NetworkMode": "container:" + VPN},
            "State": {"Status": "running", "Running": True},
            "Config": {"Labels": labels(NAME, **{policy_module.MANAGED_LABEL: LEASE})},
            "Mounts": [{"Source": f"/nas/aliases/{LEASE}/{n}", "Destination": bind[1]} for n, bind in enumerate(binds)]})
        self.policy.state.__truediv__.return_value.read_bytes.return_value = json.dumps(
            {"name": record_name, "binds": binds}).encode()
        return [bind[0] for bind in binds]

    def _folders_that_the_api_sees(self):
        return [mount["Source"] for mount in json.loads(self.ask("GET", f"/containers/{NAME}/json")[2])["Mounts"]]

    def test_the_api_sees_a_bot_on_its_own_folders(self):
        """It compares them before it stops and archives a bot. With the mounts of the policy it would refuse."""
        folders = self._bot_with_pinned_folders()
        self.policy.is_same_folder = lambda source, mounted: True
        self.assertEqual(folders, self._folders_that_the_api_sees())
        self.assertIn(f"{BOTS}/instances/{NAME}/conf", folders)

    def test_a_folder_that_was_replaced_is_not_shown_as_the_one_of_the_bot(self):
        """One is enough: the API would archive the folder that is there now, and not the one with the books."""
        self._bot_with_pinned_folders()
        for replaced in ("/conf", "/data", "/scripts"):
            self.policy.is_same_folder = lambda source, mounted: not source.endswith(replaced)
            with self.subTest(replaced):
                self.assertTrue(all(folder.startswith("/nas/aliases/") for folder in self._folders_that_the_api_sees()))

    def test_a_record_that_is_gone_or_of_another_bot_changes_nothing(self):
        self._bot_with_pinned_folders(record_name="ANOTHER")
        self.policy.is_same_folder = lambda source, mounted: True
        self.assertTrue(all(folder.startswith("/nas/aliases/") for folder in self._folders_that_the_api_sees()))
        self.policy.state.__truediv__.return_value.read_bytes.side_effect = FileNotFoundError
        self.assertTrue(all(folder.startswith("/nas/aliases/") for folder in self._folders_that_the_api_sees()))

    def test_an_image_can_be_asked_for_by_its_id_if_it_is_named(self):
        for reference in (IMAGE, IMAGE_ID, IMAGE_ID.partition(":")[2]):
            with self.subTest(reference):
                self.assertEqual(IMAGE_ID, json.loads(self.ask("GET", f"/images/{reference}/json")[2])["Id"])
        for reference in ("f" * 64, "sha256:" + "f" * 64, "alpine", "hummingbot-nonkyc:latest"):
            with self.subTest(reference), self.assertRaises(policy_module.Refused):
                self.ask("GET", f"/images/{reference}/json")

    def test_the_api_sees_the_state_of_the_vpn_and_not_its_settings(self):
        for name in ("vpn", VPN):
            code, _, answer = self.ask("GET", f"/containers/{name}/json")
            self.assertEqual(200, code)
            self.assertEqual({
                "Id": VPN, "Name": "/vpn", "State": {"Status": "running", "Running": True, "Health": {"Status": "healthy"}},
                "Config": {"Healthcheck": {"Test": ["CMD-SHELL"]}}}, json.loads(answer))

    def test_the_api_sees_its_own_network_and_not_its_settings(self):
        answer = json.loads(self.ask("GET", "/containers/api/json")[2])
        self.assertEqual({"Id": API, "Name": "/api", "HostConfig": {"NetworkMode": "container:" + VPN},
                          "Mounts": [{"Destination": "/hummingbot-api/bots", "Source": BOTS}]}, answer)

    def test_no_other_container_can_be_seen_or_touched(self):
        for method, path in (
            ("GET", "/containers/wallet/json"), ("DELETE", "/containers/wallet"), ("POST", "/containers/wallet/stop"),
            ("POST", "/containers/vpn/stop"), ("DELETE", "/containers/vpn"), ("POST", "/containers/api/stop"),
            ("POST", "/containers/wallet/exec"), ("GET", "/containers/vpn/logs"), ("POST", "/images/create"),
        ):
            with self.subTest(method=method, path=path):
                with self.assertRaises(policy_module.Refused):
                    self.ask(method, path)
                self.assertFalse([sent for sent in self.sent if sent[0] != "GET"])


if __name__ == "__main__":
    unittest.main()
