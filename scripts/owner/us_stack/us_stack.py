"""Sets up, starts, checks and stops the Hummingbot stack without a VPN on the NAS. Runs there as root:

    python3 -I -B us_stack.py prepare --from FOLDER --bot IMAGE --api IMAGE     folders, passwords, firewall, filter; starts nothing
    python3 -I -B us_stack.py start | check | stop
    python3 -I -B us_stack.py at-boot                                           firewall and filter also after a restart of the NAS

FOLDER is a copy of this repository's docker_files and scripts/owner. `prepare` can be repeated, for example for new images. It
keeps the passwords, the owner's list and everything of the bots. It never shows a password, and never the address of the PC.
Which exchange is allowed is none of its business: see us_gate.py.
"""
import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from us_gate import EXCHANGES, NEVER, BadList, is_never, read_list, write_list  # noqa: E402

OWN = Path("/mnt/sharedrive/.hummingbot-us")
APP = Path("/mnt/sharedrive/apps/hummingbot_us2")
OTHER_GUARD = Path("/mnt/sharedrive/.hummingbot-hardening/hummingbot-lan-guard.nft")
OTHER_PURSE_PANEL = Path("/mnt/sharedrive/apps/hummingbot/purse_panel/purse_panel.py")
PROJECT, NET, API = "hummingbot-us", "hummingbot-us-net", "hummingbot-us-api"
UNIT = "hummingbot-us-docker-policy.service"
POLICY = OWN / "api-socket-policy"
GUARD = OWN / "hummingbot-us-guard.nft"
COMPOSE = ["docker", "compose", "-p", PROJECT, "--env-file", str(OWN / "stack.env"), "-f", str(OWN / "stack.yml")]
GATE = "hummingbot-us-gate"
NOT_CLOSED = 2
AT_BOOT = (
    ("PREINIT", f"/usr/sbin/nft -f {GUARD}", "hummingbot-us firewall (only the PC in, only the gate out)"),
    # In the background: Docker can take longer than TrueNAS waits for a command
    ("POSTINIT", f"/usr/bin/systemd-run --quiet --collect --unit=hummingbot-us-boot.service /usr/bin/python3 -I -B {OWN}/us_stack.py boot", "hummingbot-us firewall, then its gate"),
)
FILES = {  # in the repository: here
    "docker_files/hummingbot stack - no vpn": "stack.yml",
    "scripts/owner/us_stack/us_gate.py": "us_gate.py",
    "scripts/owner/us_stack/us_seed.sh": "us_seed.sh",
    "scripts/owner/us_stack/us_stack.py": "us_stack.py",
    "scripts/owner/dashboard_login.py": "dashboard_login.py",
    "scripts/owner/docker_policy/autoheal-docker-proxy.py": "socket-policy/autoheal-docker-proxy.py",
    "scripts/owner/docker_policy/hummingbot-docker-proxy.py": "api-socket-policy/hummingbot-docker-proxy.py",
    "scripts/owner/us_stack/seed_helpers.sh": "seed_helpers.sh",
}


def run(*command, check=True, text=None, timeout=300):
    done = subprocess.run([str(word) for word in command], input=text, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode:
        sys.exit(f"FAILED: {' '.join(map(str, command[:4]))} ...\n{(done.stderr or done.stdout)[-1500:]}")
    return done.stdout.strip()


def write(path, text, mode):
    """Never readable for others, also not for a moment, and never half a file."""
    beside = path.with_name(path.name + ".new")
    beside.unlink(missing_ok=True)
    with open(os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    beside.chmod(mode)
    beside.replace(path)


def folder(path, mode):
    if path.is_symlink() or path.exists() and path.stat().st_uid != 0:
        sys.exit(f"{path} is there already and does not belong to root. Look at it first.")
    path.mkdir(parents=True, exist_ok=True)
    os.chown(path, 0, 0)
    path.chmod(mode)


def bots():
    """The bots of this stack that run."""
    names = run("docker", "ps", "--filter", f"label=com.docker.compose.project={PROJECT}", "--format", '{{.Names}} {{.Label "com.docker.compose.service"}}')
    return [line.split()[0] for line in names.splitlines() if line.split()[1:] and line.split()[1].startswith("hummingbot-us-bot-")]


def of_this_stack(only_running):
    """The names of its containers and the folders that they use."""
    ids = run("docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}", *([] if only_running else ["-a"])).split()
    found = json.loads(run("docker", "inspect", *ids)) if ids else []
    return {container["Name"].lstrip("/"): [mount.get("Source") or "" for mount in container["Mounts"]] for container in found}


def image_id(reference):
    found = run("docker", "image", "inspect", reference, "--format", "{{.Id}}", check=False)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", found):
        sys.exit(f"The image {reference} is not on this computer.")
    return found


def settings():
    path = OWN / "stack.env"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))


def guard_text(template, other):
    """The firewall of this stack, with the network card and the PC of the owner out of the one that is in use."""
    found = {re.search(pattern, other).group(1) if re.search(pattern, other) else None: name for name, pattern in (
        ("@UPLINK@", r'iifname "([\w.-]+)" ether saddr'), ("@PC_MAC@", r"ether saddr ([0-9a-fA-F:]{17})\b"), ("@PC_IP@", r"ether saddr \S+ ip saddr (\d+(?:\.\d+){3})\b"))}
    if None in found or len(found) != 3:
        sys.exit("The firewall of the other stack does not name the network card and the PC in the expected way.")
    for value, name in found.items():
        template = template.replace(name, value)
    if re.search(r"@[A-Z_]+@", template):
        sys.exit("The template of the firewall has a place that this program does not know.")
    return template


def out_of_the_image(image, source, target):
    """Copies a folder of the image of the bots into the one that they all use. What was there is kept beside it."""
    if target.parent.resolve() != target.parent or target.is_symlink():
        sys.exit(f"{target} leads to another folder. Look at it first.")
    name = f"hummingbot-us-copy-{os.getpid()}"
    fresh = target.with_name(target.name + ".new")
    if fresh.exists():
        shutil.rmtree(fresh)
    run("docker", "create", "--name", name, "--network", "none", image)
    try:
        run("docker", "cp", f"{name}:{source}", fresh)
    finally:
        run("docker", "rm", name, check=False)
    for path in (fresh, *fresh.rglob("*")):
        os.chown(path, 0, 0, follow_symlinks=False)
    if target.exists():
        if any(target.iterdir()):
            target.rename(target.with_name(f"{target.name}.before-{time.strftime('%Y%m%d-%H%M%S')}"))
        else:
            target.rmdir()
    fresh.rename(target)


def prepare(options):
    if of_this_stack(only_running=True):
        sys.exit("This stack runs. Stop it first, and before that its bots: a program that runs would go on with its old file.")
    source = Path(options.source)
    missing = [name for name in FILES if not (source / name).is_file()]
    if missing:
        sys.exit(f"Missing in {source}: {', '.join(missing)}")
    dashboard = options.dashboard or run("docker", "inspect", "hummingbot-dashboard", "--format", "{{.Config.Image}}")
    images = {"HUMMINGBOT_BOT_IMAGE": options.bot, "HUMMINGBOT_API_IMAGE": options.api, "HUMMINGBOT_DASHBOARD_IMAGE": dashboard}
    ids = {name: image_id(image) for name, image in images.items()}
    guard = guard_text((source / "scripts/owner/us_stack/hummingbot-us-guard.nft.template").read_text(encoding="utf-8"), OTHER_GUARD.read_text(encoding="utf-8"))
    for path, mode in ((OWN, 0o700), (OWN / "whitelist", 0o755), (OWN / "socket-policy", 0o700), (OWN / "socket-policy/autoheal", 0o700),
                       (POLICY, 0o700), (POLICY / "run", 0o700), (POLICY / "leases", 0o700), (POLICY / "mounts", 0o700), (APP, 0o750), (APP / "purse_panel", 0o750)):
        folder(path, mode)
    for name, here in FILES.items():
        write(OWN / here, (source / name).read_text(encoding="utf-8"), 0o644)  # the folder itself is closed; the containers read them as another user
    write(GUARD, guard, 0o600)
    owners_list = OWN / "whitelist/exchanges.json"
    if owners_list.is_symlink() or owners_list.exists() and (owners_list.stat().st_uid != 0 or owners_list.stat().st_mode & 0o022):
        sys.exit("Others than root could have written the owner's list. Look at it first.")
    if not owners_list.exists():
        write_list(str(owners_list), {})
    have = settings()
    have["HBOT_API_USERNAME"] = have.get("HBOT_API_USERNAME") or "hbus"
    for name in ("POSTGRES_PASSWORD", "CONFIG_PASSWORD", "HBOT_API_PASSWORD"):
        have[name] = have.get(name) or secrets.token_urlsafe(24).replace("-", "x").replace("_", "y")
    write(OWN / "stack.env", "".join(f"{key}={value}\n" for key, value in sorted({**have, **images}.items())), 0o600)
    write(POLICY / "settings.json", json.dumps({
        "project": PROJECT, "api_name": API, "vpn_name": NET, "network_service": "net", "bot_service": "hummingbot-us-bot-",
        "fixed_env": {"HUMMINGBOT_ONLY_EXCHANGES": " ".join(EXCHANGES)}, "local_images": [ids["HUMMINGBOT_BOT_IMAGE"]],
        "socket": str(POLICY / "run/docker.sock"), "bots": str(APP / "api/data/bots"), "aliases": str(POLICY / "mounts"), "state": str(POLICY / "leases")}, indent=1), 0o600)
    if not (APP / "purse_panel/purse_panel.py").exists():
        write(APP / "purse_panel/purse_panel.py", OTHER_PURSE_PANEL.read_text(encoding="utf-8"), 0o644)
    common = APP / "api/data/bots"
    common.mkdir(parents=True, exist_ok=True)
    for name in ("controllers", "scripts"):
        out_of_the_image(options.bot, f"/home/hummingbot/{name}", common / name)
    run("/usr/sbin/nft", "-c", "-f", GUARD)
    run(*COMPOSE, "config", "--quiet")
    if run("systemctl", "is-active", UNIT, check=False) == "active":
        run("systemctl", "stop", UNIT)  # it reads its settings when it starts
    print("Prepared. Nothing was started. Allowed exchanges:", ", ".join(read_list(str(OWN / "whitelist/exchanges.json"))) or "none")


def protect(_=None):
    """The firewall and the filter in front of Docker. Both have to be there before the first container."""
    run("/usr/sbin/nft", "-f", GUARD)
    if run("systemctl", "is-active", UNIT, check=False) not in ("active", "activating"):
        run("systemctl", "reset-failed", UNIT, check=False)
        run("/usr/bin/systemd-run", "--quiet", "--unit=" + UNIT, "--property=Restart=on-failure", "--property=RestartSec=2", "--property=NoNewPrivileges=yes",
            "--property=RestrictAddressFamilies=AF_UNIX", "--property=CapabilityBoundingSet=CAP_SYS_ADMIN CAP_DAC_OVERRIDE CAP_DAC_READ_SEARCH",
            "/usr/bin/python3", "-I", "-B", POLICY / "hummingbot-docker-proxy.py", POLICY / "settings.json")
        time.sleep(2)
    if run("systemctl", "is-active", UNIT, check=False) != "active":
        sys.exit("The filter between the API and Docker does not run. Nothing was started.")


def boot(_):
    """After a restart of the NAS. Docker has started everything but the gate, which waits for the firewall."""
    protect()
    for _attempt in range(120):
        if run("docker", "inspect", NET, "--format", "{{.State.Running}}", check=False) == "true":  # else the owner has stopped the stack
            run("docker", "start", GATE)
            return
        time.sleep(5)


def start(_):
    old = [name for name, folders in of_this_stack(only_running=False).items() if any(f"{path}/".startswith("/mnt/sharedrive/apps/hummingbot_us/") for path in folders)]
    if old:
        sys.exit(f"The containers of the stack before this one are still there: {', '.join(sorted(old))}. Compose would replace them. Ask the owner first.")
    protect()
    at_boot(_)
    print("Starting. The database, the API and the pages take a few minutes.", flush=True)
    done = subprocess.run([*COMPOSE, "up", "-d", "--quiet-pull"], capture_output=True, text=True, timeout=1500)
    if done.returncode:
        run("docker", "stop", GATE, check=False)
        sys.exit("FAILED to start, the gate is closed:\n" + done.stderr[-1500:])
    result = check(_)
    if result == NOT_CLOSED:
        run("docker", "stop", GATE, check=False)
        print("The gate was stopped: nothing gets out or in until this is right.")
    return result


INSIDE = """
import json, socket, ssl, sys
def name(host):
    try: return sorted({a[4][0] for a in socket.getaddrinfo(host, 443, socket.AF_INET)})
    except OSError: return []
def tls(address, host):
    try:
        with socket.create_connection((address, 443), 6) as link, ssl.create_default_context().wrap_socket(link, server_hostname=host): return "reached"
    except ssl.SSLCertVerificationError: return "another computer answered"
    except OSError: return "no"
gate, hosts, never = json.loads(sys.argv[1])
print(json.dumps({"names": {h: name(h) for h in hosts + never}, "through": {h: tls(gate, h) for h in hosts + never}, "direct": {a: tls(a, "one.one.one.one") for a in ("1.1.1.1", "192.168.1.1", "172.16.1.1")}}))
"""


def check(_):
    """What a look at the stack from outside and from inside says. Ends with an error if anything is not as it has to be."""
    problems, leaks = [], []

    def expect(good, what, leak=False):
        print("ok " if good else "BAD", what)
        if not good:
            (leaks if leak else problems).append(what)
    expect("hummingbot_us_guard" in run("/usr/sbin/nft", "list", "tables"), "the firewall is loaded", leak=True)
    tasks = {task["command"] for task in json.loads(run("midclt", "call", "initshutdownscript.query")) if task.get("enabled") and task.get("command")}
    expect({command for _when, command, _comment in AT_BOOT} <= tasks, "the firewall is loaded at every start of the NAS")
    expect(run("systemctl", "is-active", UNIT, check=False) == "active", "the filter between the API and Docker runs")
    wanted = json.loads(run(*COMPOSE, "config", "--format", "json"))["services"]
    for _attempt in range(40):
        states = {}
        for line in run("docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={PROJECT}", "--format", "{{.Names}}|{{.Status}}").splitlines():
            states[line.split("|")[0]] = line.split("|")[1]
        waiting = [service["container_name"] for service in wanted.values() if "starting" in states.get(service["container_name"], "") or service["container_name"] not in states]
        if not waiting:
            break
        time.sleep(10)
    for name, service in wanted.items():
        status = states.get(service["container_name"], "not there")
        once = service.get("restart") == "no" and "healthcheck" not in service
        expect("(healthy)" in status or (once and "Exited (0)" in status) or (name == "autoheal" and status.startswith("Up")), f"{service['container_name']}: {status}")
    try:
        allowed = read_list(str(OWN / "whitelist/exchanges.json"))
    except BadList as error:
        allowed = {}
        expect(False, f"the owner's list {error}")
    print("    allowed by the owner:", ", ".join(allowed) or "none")
    hosts = {host: name for name, found in EXCHANGES.items() for host in found}
    never = ["api.nonkyc.io", "ws.nonkyc.io", "api.mexc.com", "wbs-api.mexc.com"]
    seen = json.loads(run("docker", "exec", API, "python", "-I", "-c", INSIDE, json.dumps(["10.254.20.2", list(hosts), never]), timeout=200))
    for host in never:
        expect(seen["names"][host] == [] and seen["through"][host] == "no", f"{host} cannot be reached (never allowed)", leak=True)
    for name in EXCHANGES:
        own = [host for host in hosts if hosts[host] == name]
        if name in allowed:
            expect(all(seen["names"][host] == ["10.254.20.2"] and seen["through"][host] == "reached" for host in own), f"{name} is reached, with its own certificate")
        else:
            expect(all(seen["names"][host] == [] and seen["through"][host] == "no" for host in own), f"{name} cannot be reached (not allowed)", leak=True)
    expect(set(seen["direct"].values()) == {"no"}, "there is no way past the gate", leak=True)
    known = run("docker", "exec", API, "printenv", "HUMMINGBOT_ONLY_EXCHANGES", check=False).split()
    expect(set(known) == set(EXCHANGES) and not any(map(is_never, known)), "the API knows only " + ", ".join(known))
    keys = [path.stem for path in (APP / "api/data/bots").glob("**/connectors/*.yml")]
    expect(not [name for name in keys if name not in EXCHANGES], f"keys of other exchanges: {', '.join(name for name in set(keys) if name not in EXCHANGES) or 'none'}")
    print("RESULT", "all right" if not problems + leaks else f"{len(problems + leaks)} wrong")
    return NOT_CLOSED if leaks else 1 if problems else 0


def stop(_):
    run("systemctl", "stop", UNIT, check=False)  # from here on the API can start no bot
    running = bots()
    if running:
        protect()
        sys.exit(f"{len(running)} bot(s) of this stack run. Stop and archive them first, so that their orders are cancelled and their books are kept.")
    run(*COMPOSE, "stop", "-t", "60", timeout=900)
    print("Stopped. The firewall stays loaded.")


def at_boot(_):
    """TrueNAS runs these at every start: the firewall before Docker and again after it, and then the filter for the API."""
    have = {task.get("command"): task for task in json.loads(run("midclt", "call", "initshutdownscript.query"))}
    for when, command, comment in AT_BOOT:
        if command in have:
            print("there already:" if have[command].get("enabled") and have[command].get("when") == when else "THERE, BUT SWITCHED OFF OR AT ANOTHER TIME:", when, comment)
            continue
        run("midclt", "call", "initshutdownscript.create", json.dumps({"type": "COMMAND", "command": command, "when": when, "enabled": True, "timeout": 30, "comment": comment}))
        print("added:", when, comment)


def main():
    parser = argparse.ArgumentParser(description="The Hummingbot stack without a VPN. Never allowed in it: " + ", ".join(NEVER))
    steps = parser.add_subparsers(dest="step", required=True)
    first = steps.add_parser("prepare")
    first.add_argument("--from", dest="source", required=True)
    first.add_argument("--bot", required=True)
    first.add_argument("--api", required=True)
    first.add_argument("--dashboard", help="as in the other stack, if it is not given")
    for name in ("start", "check", "stop", "protect", "at-boot", "boot"):
        steps.add_parser(name)
    options = parser.parse_args()
    if os.geteuid() != 0:
        return "This runs on the NAS as root."
    os.umask(0o077)
    return {"prepare": prepare, "start": start, "check": check, "stop": stop, "protect": protect, "at-boot": at_boot, "boot": boot}[options.step](options)


if __name__ == "__main__":
    sys.exit(main())
