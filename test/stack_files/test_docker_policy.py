"""The policy between the API and Docker on the NAS (scripts/owner/docker_policy). It runs on Linux as root; here its
rules are tested without Docker, without a mount and on every system."""
import contextlib
import ctypes
import importlib.util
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
        self.sent = []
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
            return 200, {}, json.dumps({"Id": image_id, "RepoDigests": []}).encode()
        wanted = path.split("/")[2]
        for container in CONTAINERS.values():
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
        self.assertEqual({"NetworkMode", "Binds", "SecurityOpt", "LogConfig", "RestartPolicy"}, set(host))
        self.assertEqual("container:" + VPN, host["NetworkMode"])
        self.assertEqual(["no-new-privileges:true"], host["SecurityOpt"])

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
