"""The stack without a VPN: only its gate has a way out, NonKYC and MEXC exist nowhere in it, and it is as strict as the stack with the VPN."""
import contextlib
import importlib.util
import io
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from test.stack_files.test_stack_invariants import BASH, NO_VPN_STACK, REPO_ROOT, VPN_STACK, env_map, load_stack, read_text
from test.stack_files.test_us_gate import question, us_gate
from unittest.mock import MagicMock, patch

import yaml

US = REPO_ROOT / "scripts" / "owner" / "us_stack"
OWN = "/mnt/sharedrive/.hummingbot-us"
# What is another program or another setting here, and why, is said in the stack file
OWN_SERVICES = {"gate", "net", "hummingbot-seed"}
NOT_HERE = {"gluetun", "wait-for-vpn", "hummingbot", "hummingbot-password-init", "hummingbot-mcp", "caddy-mcp", "condor", "dozzle", "dozzle-docker-proxy", "jupyter", "mongodb",
            "candle-ingest", "tax-collector", "salvium-wallet-rpc"}


class TestTheOnlyWayOut(unittest.TestCase):
    def setUp(self):
        self.stack = load_stack(NO_VPN_STACK)
        self.services = self.stack["services"]

    def test_the_network_of_the_bots_leads_nowhere(self):
        inside = self.stack["networks"]["inside"]
        self.assertIs(True, inside["internal"])
        self.assertIs(False, inside["enable_ipv6"])
        self.assertEqual("isolated", inside["driver_opts"]["com.docker.network.bridge.gateway_mode_ipv4"])
        self.assertEqual({"inside"}, set(self.services["net"]["networks"]))
        self.assertEqual(["10.254.20.2"], self.services["net"]["dns"])

    def test_the_gate_and_the_rest_name_the_same_addresses(self):
        gate, net = self.services["gate"], self.services["net"]
        address, inner = (service["networks"]["inside"]["ipv4_address"] for service in (gate, net))
        options = gate["command"][0].split()
        self.assertEqual([address], gate["dns"])
        self.assertEqual(address, options[options.index("--inside") + 1])
        self.assertEqual([f"8502:{inner}:8501", f"8504:{inner}:8503"], [options[at + 1] for at, word in enumerate(options) if word == "--relay"])
        self.assertIn(address, net["healthcheck"]["test"][1])
        self.assertIn(us_gate.HEALTH_NAME, net["healthcheck"]["test"][1])

    def test_nobody_in_the_stack_can_write_the_list_of_the_owner(self):
        with_it = [(name, volume) for name, service in self.services.items() for volume in service.get("volumes") or [] if "whitelist" in volume or volume.startswith(OWN + ":")]
        self.assertEqual([("gate", OWN + "/whitelist:/whitelist:ro")], with_it)
        self.assertEqual(OWN + "/whitelist/exchanges.json", us_gate.LIST)
        gate = self.services["gate"]
        self.assertEqual("no", gate["restart"])  # not before the firewall: us_stack.py starts it after a restart of the NAS
        self.assertEqual((["ALL"], True, "65534:65534"), (gate["cap_drop"], gate["read_only"], gate["user"]))

    def test_only_known_exchanges_exist_for_the_api_and_the_bots(self):
        known = set(us_gate.EXCHANGES)
        self.assertEqual(known, set(env_map(self.services["hummingbot-api"])["HUMMINGBOT_ONLY_EXCHANGES"].split()))
        self.assertIn('"HUMMINGBOT_ONLY_EXCHANGES": " ".join(EXCHANGES)', read_text(US / "us_stack.py"))
        settings = "\n".join(line for line in read_text(NO_VPN_STACK).splitlines() if not line.strip().startswith("#")) + read_text(US / "us_seed.sh")
        for name in us_gate.NEVER:
            self.assertNotIn(name, settings.lower())

    def test_the_firewall_of_the_nas_goes_with_the_stack_file(self):
        guard = "\n".join(line for line in read_text(US / "hummingbot-us-guard.nft.template").splitlines() if not line.startswith("#"))
        bridges = {name: network["driver_opts"]["com.docker.network.bridge.name"] for name, network in self.stack["networks"].items()}
        self.assertEqual({"inside": "br-hbus-in", "outside": "br-hbus-out"}, bridges)
        self.assertEqual(set(bridges.values()), set(re.findall(r"br-[\w-]+", guard)))
        guarded = {int(port) for port in re.search(r"elements = \{([\d, ]+)\}", guard).group(1).split(",")}
        self.assertEqual({int(port.split(":")[0]) for port in self.services["gate"]["ports"]}, guarded)
        self.assertEqual(1, guard.count("tcp dport 443"))


class TestAsStrictAsTheOther(unittest.TestCase):
    def setUp(self):
        self.vpn, self.us = (load_stack(stack)["services"] for stack in (VPN_STACK, NO_VPN_STACK))

    def test_every_service_of_the_other_stack_is_here_or_left_out_on_purpose(self):
        self.assertEqual(set(self.vpn) - NOT_HERE, set(self.us) - {"gate", "net"})

    def test_the_same_images_rights_and_checks(self):
        for name in sorted(set(self.us) - OWN_SERVICES):
            for part in ("image", "pull_policy", "security_opt", "cap_drop", "cap_add", "privileged", "read_only", "user", "healthcheck", "restart", "entrypoint",
                         "labels", "mem_limit", "pids_limit", "logging"):
                with self.subTest(service=name, part=part):
                    self.assertEqual(self.vpn[name].get(part), self.us[name].get(part))

    def test_the_same_settings_but_for_names(self):
        def plain(service):
            said = {key: str(value) for key, value in env_map(service).items() if key != "TZ"}
            return {key: value.replace("hummingbot-us", "hummingbot").replace("hummingbot_us2", "hummingbot") for key, value in said.items()}
        expected = {
            "autoheal-docker-proxy": {"HB_PROXY_PROJECT"}, "purse-panel": {"PURSE_ENV_LABEL"},
            "hummingbot-api": {"COMPOSE_PROJECT_NAME", "DOCKER_BOT_NETWORK_MODE", "HUMMINGBOT_ONLY_EXCHANGES"},
        }
        for name in sorted(set(self.us) - OWN_SERVICES):
            with self.subTest(service=name):
                there, here = plain(self.vpn[name]), plain(self.us[name])
                self.assertEqual(expected.get(name, set()), {key for key in {*there, *here} if there.get(key) != here.get(key)})

    def test_no_service_has_more_rights(self):
        for name, service in self.us.items():
            with self.subTest(service=name):
                self.assertEqual(["no-new-privileges:true"], service.get("security_opt"))
                self.assertIn(service.get("cap_drop"), (["NET_RAW"], ["ALL"]))
                self.assertFalse({"cap_add", "privileged", "devices", "pid", "ipc"} & set(service))
                self.assertEqual(name == "autoheal-docker-proxy", any(str(volume).startswith("/var/run/docker.sock") for volume in service.get("volumes") or []))

    def test_no_folder_of_the_other_stack_is_used(self):
        for name, service in self.us.items():
            for volume in service.get("volumes") or []:
                with self.subTest(service=name, volume=volume):
                    self.assertRegex(volume, r"^(/mnt/sharedrive/apps/hummingbot_us2[:/]|/mnt/sharedrive/\.hummingbot-us/|/var/run/docker\.sock:)")

    def test_no_password_has_a_fallback(self):
        text = read_text(NO_VPN_STACK)
        self.assertEqual([], re.findall(r"(?<!\$)\$\{(\w*(?:PASSWORD|TOKEN|SECRET|_KEY))(?::?-)([^}]+)\}", text))
        self.assertIn("AUTH_SYSTEM_ENABLED=True", self.us["dashboard"]["environment"])
        self.assertNotIn("777", text + read_text(US / "us_seed.sh"))


@unittest.skipIf(BASH is None, "no working bash available")
class TestTheFirstSettings(unittest.TestCase):
    def test_the_folders_are_made_and_nothing_is_written_over(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            shell = "chown() { :; }; chmod() { :; }; . " + (US / "us_seed.sh").as_posix()

            def run():
                return subprocess.run([BASH, "-c", shell, "us_seed.sh", base.as_posix()], capture_output=True, text=True, encoding="utf-8",
                                      env={**os.environ, "BASE": base.as_posix()})
            script = read_text(US / "us_seed.sh")
            copy = base / "seed.sh"
            copy.write_text(script.replace("BASE=${1:-/humming_dir}", f'BASE="{base.as_posix()}"'), encoding="utf-8", newline="\n")
            shell = f"chown() {{ :; }}; chmod() {{ :; }}; . '{copy.as_posix()}'"
            self.assertEqual(1, run().returncode)  # the page of the purses is missing
            (base / "purse_panel" / "purse_panel.py").write_text("# a page")
            done = run()
            self.assertEqual(0, done.returncode, done.stderr)
            client = base / "api" / "data" / "bots" / "credentials" / "master_account" / "conf_client.yml"
            settings = yaml.safe_load(client.read_text(encoding="utf-8"))
            self.assertLessEqual(({settings["rate_oracle_source"]["name"]} - {"us_local"}) | set(settings["paper_trade"]["paper_trade_exchanges"]), set(us_gate.EXCHANGES))
            login = yaml.safe_load((base / "dashboard" / "credentials.yml").read_text(encoding="utf-8"))
            self.assertEqual({}, login["credentials"]["usernames"])
            self.assertEqual(64, len(str(login["cookie"]["key"])))
            client.write_text("changed by the owner")
            self.assertEqual(0, run().returncode)
            self.assertEqual("changed by the owner", client.read_text())


class TestTheToolForTheNas(unittest.TestCase):
    """us_stack.py runs as root on the NAS. Here: what can be tested without it."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("us_stack_tool", US / "us_stack.py")
        cls.tool = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {} if os.name == "posix" else {"fcntl": MagicMock()}):
            spec.loader.exec_module(cls.tool)

    def test_the_firewall_takes_the_pc_out_of_the_one_in_use(self):
        template = read_text(US / "hummingbot-us-guard.nft.template")
        other = read_text(REPO_ROOT / "scripts" / "owner" / "docker_policy" / "hummingbot-lan-guard.nft.template")
        filled = other.replace("@UPLINK@", "eno1").replace("@PC_MAC@", "02:00:00:00:00:01").replace("@PC_IP@", "192.168.77.20").replace("@OLD_BRIDGE@", "br-old")
        made = self.tool.guard_text(template, filled)
        self.assertEqual(template.replace("@UPLINK@", "eno1").replace("@PC_MAC@", "02:00:00:00:00:01").replace("@PC_IP@", "192.168.77.20"), made)
        for wrong in (other, "", filled.replace("ip saddr", "ip")):
            with self.assertRaises(SystemExit) as stopped:
                self.tool.guard_text(template, wrong)
            self.assertNotIn("77.20", str(stopped.exception))

    def test_both_paths_to_the_pages_reject_on_every_other_card_for_both_ip_versions(self):
        template = read_text(US / "hummingbot-us-guard.nft.template")
        card = 'iifname "up0"'
        identity = "ether saddr 02:00:00:00:00:01 ip saddr 192.168.77.20"
        pc = f"{card} {identity}"
        guard = self.tool.guard_text(template, pc)
        self.assertIn("table inet hummingbot_us_guard {", guard)
        chains = dict(re.findall(r"chain (\w+) \{(.*?)\n\s*\}", guard, re.S))
        # In an inet table these two rejects have no address-family or uplink restriction.
        cards = 'iifname != { "lo", "br-hbus-in", "br-hbus-out" }'
        forwarded = "ct direction original ct status dnat meta l4proto tcp ct original proto-dst @stack_ports"
        for chain, trusted, refused in (
            ("input", f"{pc} tcp dport @stack_ports", f"{cards} fib daddr type local tcp dport @stack_ports"),
            ("forward", f"{card} {forwarded} {identity}", f"{cards} {forwarded}"),
        ):
            with self.subTest(chain=chain):
                rules = [line.strip().split(" comment ")[0] for line in chains[chain].splitlines() if "@stack_ports" in line]
                self.assertEqual([trusted + " counter return", refused + " counter reject with tcp reset"], rules)
        self.assertIn('oifname "br-hbus-out" iifname != "br-hbus-out" goto ingress', chains["forward"])
        self.assertIn(f"{pc} meta l4proto tcp ct original proto-dst @stack_ports counter return", chains["ingress"])
        self.assertTrue(chains["ingress"].strip().endswith("counter drop"))

    def test_every_file_that_it_installs_is_there_and_every_one_of_the_stack_is_installed(self):
        for name in self.tool.FILES:
            self.assertTrue((REPO_ROOT / name).is_file(), name)
        mounted = {volume.split(":")[0] for service in load_stack(NO_VPN_STACK)["services"].values() for volume in service.get("volumes") or [] if volume.startswith(OWN)}
        installed = {f"{OWN}/{name}" for name in self.tool.FILES.values()}
        self.assertEqual({f"{OWN}/whitelist", f"{OWN}/socket-policy/autoheal", f"{OWN}/api-socket-policy/run"}, mounted - installed)

    def start(self, up=0, check=0, stops="exited"):
        """Runs `start` with stand-ins for Docker and the firewall: (how it ended, whether the gate was closed, whether it comes back after a restart)."""
        with tempfile.TemporaryDirectory() as folder:
            wanted, closed = Path(folder) / "wanted", []
            wanted.write_text("before")

            def run(*command, **_):
                if command[:2] == ("docker", "stop"):
                    closed.append(command[-1])
                return ""
            nothing = {name: lambda: None for name in ("nobody_else_is_in_the_way", "the_gate_first")}
            with patch.multiple(self.tool, WANTED=wanted, run=run, state_of=lambda _: stops, **nothing, firewall=lambda: None, docker_filter=lambda: None, at_boot=lambda _: None,
                                check=check if callable(check) else lambda _: check, write=lambda path, text, _mode: path.write_text(text)), \
                    patch.object(self.tool.subprocess, "run", MagicMock(return_value=MagicMock(returncode=up, stderr=""))), \
                    contextlib.redirect_stdout(io.StringIO()) as said:
                try:
                    ended = self.tool.start(None)
                except (SystemExit, OSError) as error:
                    ended = type(error).__name__
            self.assertEqual(bool(closed), "THE GATE" in said.getvalue())
            self.assertEqual(stops != "exited", "DANGER" in said.getvalue())
            return ended, bool(closed), wanted.exists()

    def test_whatever_goes_wrong_at_the_start_closes_the_gate(self):
        def broken(_):
            raise OSError("docker is gone")
        self.assertEqual((0, False, True), self.start())
        self.assertEqual((1, False, True), self.start(check=1))  # for example a page that is not ready yet: nothing is open
        self.assertEqual((2, True, False), self.start(check=2))
        self.assertEqual(("SystemExit", True, False), self.start(up=1))
        self.assertEqual(("OSError", True, False), self.start(check=broken))
        with patch.object(self.tool.time, "sleep"):
            for state in ("running", "unknown"):  # also if Docker does not answer
                self.assertEqual((2, True, False), self.start(check=2, stops=state))

    def test_what_docker_says_about_a_container(self):
        for code, out, err, expected in ((0, "running\n", "", "running"), (1, "", "Error: No such container: x", "not there"),
                                         (1, "", "Cannot connect to the Docker daemon", "unknown")):
            with patch.object(self.tool.subprocess, "run", return_value=MagicMock(returncode=code, stdout=out, stderr=err)):
                self.assertEqual(expected, self.tool.state_of("x"))

    def inside(self, script, arguments, answer, closed_gate):
        """Run the very program sent to the API with no sockets or lookups outside this test."""
        gate, _, _ = json.loads(arguments)
        self.assertEqual("10.254.20.2", gate)
        probe = self.tool.NON_EXCHANGE_HOST

        def lookup(host, port, family):
            self.assertTrue(host.endswith("."))  # never try a search domain
            host = host[:-1]
            if closed_gate:
                self.assertEqual(3, closed_gate.answer(question(host))[3] & 15)
                return []
            if host == "api.crypto.com" or (host == probe and answer == "dns"):
                return [(family, 0, 0, "", (gate, port))]
            return []

        def connect(destination, timeout):
            if destination != (gate, 443):
                raise OSError
            return contextlib.nullcontext()

        def handshake(link, server_hostname):
            if closed_gate:
                self.assertFalse(closed_gate.is_allowed(server_hostname))
                closed_gate.refuse("connection", server_hostname)
                raise OSError
            if server_hostname == probe and answer == "wrong certificate":
                raise ssl.SSLCertVerificationError
            if server_hostname == "api.crypto.com" or (server_hostname == probe and answer == "tls"):
                return contextlib.nullcontext()
            raise OSError

        with patch.object(sys, "argv", ["-c", arguments]), patch("socket.getaddrinfo", side_effect=lookup), \
                patch("socket.create_connection", side_effect=connect), patch("ssl.create_default_context") as context, \
                contextlib.redirect_stdout(io.StringIO()) as printed:
            context.return_value.wrap_socket.side_effect = handshake
            exec(script, {})
        return printed.getvalue()

    def check(self, *, answer=None, extra_on=None, sharing=None, unreadable=None, log="", closed_gate=None):
        tool = self.tool
        services = load_stack(NO_VPN_STACK)["services"]
        config = {"services": {name: {"container_name": service["container_name"]} for name, service in services.items()},
                  "networks": {"inside": {"name": "inner"}, "outside": {"name": "outer"}}}
        started = "2026-12-01T12:00:00.000000000Z"
        other = "hummingbot-us-bot-impostor"
        allowed = {} if closed_gate else {"crypto_com": {}}
        modes = {service["container_name"]: service.get("network_mode", "inner").replace("service:net", "container:" + "a" * 64)
                 for service in services.values()}
        modes.update({"worker": "container:" + tool.NET, other: extra_on or "bridge", "visitor": "container:" + (sharing or other)})
        ids = {name: f"{i:064x}" for i, name in enumerate(modes)}
        ids.update({tool.NET: "a" * 64, tool.GATE: "b" * 64})

        def run(*command, **options):
            if command[0] == "/usr/sbin/nft":
                return "loaded"
            if command[0] == "midclt":
                return json.dumps([{"enabled": True, "when": when, "command": task} for when, task, _ in tool.AT_BOOT])
            if command[:2] == ("docker", "compose"):
                return json.dumps(config)
            if command[:2] == ("docker", "ps"):
                if command[2:] == ("--quiet", "--no-trunc"):
                    return "\n".join(ids.values())
                self.assertIn("label=com.docker.compose.project=hummingbot-us", command)
                if "-a" in command:
                    return "\n".join(f"{service['container_name']}|Up (healthy)" for service in services.values()) + f"\n{other}|Up"
                return f"worker hummingbot-us-bot-worker\n{other} unrelated"
            if command[:3] == ("docker", "container", "inspect"):
                self.assertEqual(("--format", "{{.Id}}|{{.Name}}|{{.HostConfig.NetworkMode}}"), command[3:5])
                self.assertEqual(set(ids.values()), set(command[5:]))
                return "\n".join(f"{ids[name]}|/{name}|{mode}" for name, mode in modes.items()
                                 if name != "visitor" or unreadable != "modes")
            if command[:3] == ("docker", "network", "inspect"):
                self.assertEqual(("--format", "{{json .Containers}}"), command[4:])
                if command[3] == unreadable:
                    return ""
                names = {"inner": [tool.GATE, tool.NET], "outer": [tool.GATE]}[command[3]]
                if command[3] == extra_on:
                    names.append(other)
                return json.dumps({ids[name]: {"Name": name} for name in names})
            if command[:3] == ("docker", "exec", tool.API):
                if command[3] == "printenv":
                    return " ".join(us_gate.EXCHANGES)
                return self.inside(command[-2], command[-1], answer, closed_gate)
            if command[:2] == ("docker", "logs"):
                self.assertEqual(("docker", "logs", "--since", started, tool.GATE), command)
                if log is None:
                    raise subprocess.TimeoutExpired(command, 30)
                return log
            self.fail(command)

        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()) as printed:
            root = Path(folder)
            (root / "firewall.loaded").write_text("loaded")
            with patch.multiple(tool, OWN=root, APP=root, run=run, answers=lambda: True, the_list=lambda: (allowed, None)), \
                    patch.object(tool, "state_of", return_value=started) as state:
                result = tool.check(None)
            state.assert_called_once_with(tool.GATE, "{{.State.StartedAt}}")
        return result, printed.getvalue()

    def test_check_requires_both_a_refused_lookup_and_a_refused_connection_to_a_non_exchange(self):
        self.assertEqual("example.com", self.tool.NON_EXCHANGE_HOST)
        with patch.object(self.tool, "NON_EXCHANGE_HOST", "another.test"):
            self.assertEqual(0, self.check()[0])
            for answer in ("dns", "tls", "wrong certificate"):
                with self.subTest(answer=answer):
                    result, output = self.check(answer=answer)
                    self.assertEqual(self.tool.NOT_CLOSED, result)
                    self.assertIn("BAD another.test", output)

    def test_check_names_an_outsider_on_either_network_but_accepts_services_and_our_bot(self):
        self.assertEqual(0, self.check()[0])
        for network in ("inner", "outer"):
            with self.subTest(network=network):
                result, output = self.check(extra_on=network)
                self.assertEqual(self.tool.NOT_CLOSED, result)
                self.assertIn(f"BAD other containers on {network}: hummingbot-us-bot-impostor", output)
        result, output = self.check(unreadable="outer")
        self.assertEqual(1, result)  # wrong, but no reason to close the gate: then no bot could cancel its orders
        self.assertIn("BAD cannot check the containers on outer", output)

    def test_a_container_sharing_a_network_has_no_endpoint_but_is_still_seen(self):
        for target in (self.tool.NET, "a" * 64, self.tool.API, "worker", self.tool.GATE, "b" * 64, "b" * 12):
            with self.subTest(target=target):
                result, output = self.check(sharing=target)
                self.assertEqual(self.tool.NOT_CLOSED, result)
                self.assertIn("BAD other containers on inner: visitor", output)
                if target in (self.tool.GATE, "b" * 64, "b" * 12):
                    self.assertIn("BAD other containers on outer: visitor", output)
                else:
                    self.assertIn("ok  other containers on outer: none", output)
        result, output = self.check(unreadable="modes")
        self.assertEqual(1, result)
        self.assertIn("BAD cannot check which containers share networks", output)
        self.assertNotIn("other containers on inner: none", output)

    def test_a_failed_question_for_the_bots_does_not_close_the_gate(self):
        for failing in (0, 1):
            calls = []

            def bots():
                calls.append(1)
                if len(calls) == failing + 1:
                    raise SystemExit("docker ps ended with 1")
                return ["worker"]
            with self.subTest(failing=failing), patch.object(self.tool, "bots", bots):
                result, output = self.check()
                self.assertEqual(1, result, output)
                self.assertIn("BAD cannot check which containers share networks", output)

    def test_a_bot_that_comes_up_between_the_two_questions_is_ours(self):
        answers = [["worker"], ["worker", "visitor"]]
        with patch.object(self.tool, "bots", lambda: answers.pop(0) if len(answers) > 1 else answers[0]):
            result, output = self.check(sharing=self.tool.NET)
        self.assertEqual(0, result, output)
        self.assertIn("ok  other containers on inner: none", output)

    def test_a_check_with_every_exchange_closed_leaves_room_for_other_names(self):
        gate = us_gate.Gate("127.0.0.1", "")
        log = io.StringIO()  # separate from the probe program's JSON output
        gate.log = lambda *words: print(*words, file=log)
        with patch.object(us_gate, "time") as clock:
            clock.monotonic.return_value = 0
            self.assertEqual(0, self.check(closed_gate=gate)[0])
            gate.answer(question("collector.test"))
        lines = log.getvalue().splitlines()
        probes = {host for hosts in us_gate.EXCHANGES.values() for host in hosts} | set(self.tool.NEVER_HOSTS) | {self.tool.NON_EXCHANGE_HOST}
        self.assertCountEqual(probes, [line.split()[2] for line in lines[:-1]])
        self.assertIn("REFUSED name collector.test ", lines[-1])
        result, output = self.check(log=log.getvalue())
        self.assertEqual(0, result)
        self.assertIn("collector.test 1x", output)
        self.assertIn("example.com 1x (this check asks for it)", output)

    def test_the_hint_hides_only_the_known_blocked_hosts_and_keeps_sanitized_names(self):
        gate = us_gate.Gate("127.0.0.1", "")
        with contextlib.redirect_stdout(io.StringIO()) as log:
            for host in ("api.nonkyc.io", "ws.nonkyc.io", "api.mexc.com", "wbs-api.mexc.com", "api.kraken.com",
                         "contract.mexc.com", "mexc.collector.example", "logs.nonkyc.io", "a!b.collector.example"):
                gate.answer(question(host))
        result, output = self.check(log=log.getvalue())
        self.assertEqual(0, result)
        names = output.split("Hint from the gate", 1)[1].split("RESULT")[0].splitlines()[1:]
        self.assertCountEqual(["contract.mexc.com 1x", "mexc.collector.example 1x", "logs.nonkyc.io 1x", "a?b.collector.example 1x"],
                              [line.strip() for line in names])

    def test_the_hint_explains_grouped_repeats_and_reports_omissions_even_without_a_name(self):
        gate = us_gate.Gate("127.0.0.1", "")
        with contextlib.redirect_stdout(io.StringIO()) as log, patch.object(us_gate, "time") as clock:
            clock.monotonic.return_value = 0
            for _ in range(500):
                gate.answer(question("collector.test"))
        result, output = self.check(log=log.getvalue())
        self.assertEqual(0, result)
        self.assertIn("collector.test 1x", output)
        self.assertIn("Counts are minimums", output)
        summary = "REFUSED 6 more names in the last minute\n"
        result, output = self.check(log=summary)
        self.assertEqual(0, result)
        self.assertIn("left names out", output)
        _, output = self.check(log=summary + us_gate.GATE_STARTED + "\n" + log.getvalue())
        self.assertNotIn("left names out", output)

    def test_logged_refusals_are_a_hint_since_the_last_start_and_do_not_change_the_result(self):
        gate = us_gate.Gate("127.0.0.1", "")
        with contextlib.redirect_stdout(io.StringIO()) as log, patch.object(us_gate, "time") as clock:
            clock.monotonic.return_value = 0
            gate.refuse("name", "before.test")
            gate.log("the gate is open for the exchanges on the list, on", gate.inside)
            for name in ("api.nonkyc.io", "api.mexc.com", "trading.robinhood.com", "api.crypto.com"):
                gate.refuse("name", name)
            for _ in range(4):
                gate.refuse("name", "Repeated.test")
            gate.refuse("connection", "repeated.test")
            for i in range(21):
                gate.refuse("name", f"host{i}.test")
            clock.monotonic.return_value = 601
            gate.refuse("name", "repeated.test")
            gate.refuse("connection without TLS or with a hidden name", "")
        result, output = self.check(log=log.getvalue())
        self.assertEqual(0, result)
        hint = output.split("Hint from the gate", 1)[1].split("RESULT")[0].splitlines()[1:]
        self.assertEqual(20, len(hint))
        self.assertEqual(["repeated.test 6x"], [line.strip() for line in hint if "repeated.test" in line])
        self.assertIn("api.crypto.com 1x", output)  # now allowed
        self.assertIn("api.crypto.com 1x (allowed now, earlier checks may have asked before approval)", output)
        for omitted in ("before.test", "nonkyc", "mexc", "trading.robinhood.com", "(no name)"):
            self.assertNotIn(omitted, "\n".join(hint))
        self.assertEqual(0, self.check(log=None)[0])

    def test_the_containers_of_the_stack_before_are_never_replaced_unasked(self):
        old, own = ["/mnt/sharedrive/apps/hummingbot_us/api"], ["/mnt/sharedrive/apps/hummingbot_us2/api"]
        there = [("hummingbot-us-api", "hummingbot-api", own), ("hummingbot-us-api-rollback", "hummingbot-api", old), ("A_BOT", "hummingbot-us-bot-A_BOT", old)]
        with patch.object(self.tool, "of_this_stack", return_value=there):
            self.assertEqual(["hummingbot-us-api-rollback"], self.tool.of_the_stack_before({"hummingbot-api": {}, "gate": {}}))
            with patch.object(self.tool, "run", return_value=json.dumps({"services": {"hummingbot-api": {}}})), self.assertRaises(SystemExit) as stopped:
                self.tool.nobody_else_is_in_the_way()
            self.assertIn("Ask the owner first", str(stopped.exception))

    def test_a_name_or_a_port_of_another_project_stops_the_start_before_any_change(self):
        config = json.dumps({"services": {"gate": {"container_name": "hummingbot-us-gate", "ports": [{"published": "0"}]}}})
        with patch.object(self.tool, "run", return_value=config), patch.object(self.tool, "of_this_stack", return_value=[]):
            for owner in ("another-project", "", "unknown"):
                with patch.object(self.tool, "state_of", return_value=owner), self.assertRaises(SystemExit):
                    self.tool.nobody_else_is_in_the_way()
            with patch.object(self.tool, "state_of", return_value="not there"):
                self.tool.nobody_else_is_in_the_way()
                with patch.object(self.tool.socket.socket, "bind", side_effect=OSError()), self.assertRaises(SystemExit) as stopped:
                    self.tool.nobody_else_is_in_the_way()
                self.assertIn("Another program uses the port", str(stopped.exception))

    def test_it_uses_the_names_of_the_stack(self):
        services = load_stack(NO_VPN_STACK)["services"]
        self.assertEqual((self.tool.NET, self.tool.API), (services["net"]["container_name"], services["hummingbot-api"]["container_name"]))
        self.assertEqual(self.tool.PROJECT, load_stack(NO_VPN_STACK)["name"])
        self.assertIn(f"BOTS_PATH={self.tool.APP}/api/data".replace("\\", "/"), services["hummingbot-api"]["environment"])


if __name__ == "__main__":
    unittest.main()
