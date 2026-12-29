"""Tries hummingbot-us-guard.nft.template in a small house made of network namespaces, inside one container without a network.

    docker run --rm --network none --cap-add NET_ADMIN --cap-add SYS_ADMIN -v <this folder>:/t:ro <image with python, nft and ip> python /t/try_us_guard.py

nas = the NAS (network cards up0 and up1), gate = the gate (bridge br-hbus-out), bots = what is behind br-hbus-in, pc = the owner's PC,
dev = another device at home, second = a device on up1, out = an address outside, other = another project on the NAS.
The last line says "RESULT all right".
"""
import subprocess
import sys
import time

GUARD = open("/t/hummingbot-us-guard.nft.template", encoding="utf-8").read()


def sh(command, text=None):
    done = subprocess.run(command, shell=True, input=text, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if done.returncode:
        sys.exit(f"{command}\n{done.stdout}")
    return done.stdout


def at(place, command, text=None):
    return sh(f"ip netns exec {place} {command}", text)


def link(one, card, other, port, address=None):
    sh(f"ip link add {card} netns {one} type veth peer name {port} netns {other}")
    at(one, f"ip link set {card} up")
    at(other, f"ip link set {port} up")
    if address:
        at(one, f"ip addr add {address} dev {card}")


for place in ("nas", "gate", "bots", "pc", "dev", "out", "other", "switch", "second"):
    sh("ip netns add " + place)
    at(place, "ip link set lo up")
at("switch", "ip link add lan type bridge")
at("switch", "ip link set lan up")
for place, card, address in (("nas", "up0", "192.168.77.2/24"), ("pc", "eth0", "192.168.77.20/24"), ("dev", "eth0", "192.168.77.30/24"), ("out", "eth0", "192.168.77.1/24")):
    link(place, card, "switch", "p-" + place, address)
    at("switch", f"ip link set p-{place} master lan")
at("out", "ip addr add 104.16.1.1/32 dev lo")
link("nas", "up1", "second", "eth0", "192.0.2.1/24")
at("second", "ip addr add 192.0.2.10/24 dev eth0")
at("nas", "ip -6 addr add 2001:db8:1::1/64 dev up1 nodad")
at("second", "ip -6 addr add 2001:db8:1::10/64 dev eth0 nodad")
# A second destination on up1 goes to br-other so it exercises the forward rule, without going through chain ingress.
at("nas", "ip addr add 192.0.2.2/24 dev up1")
for bridge, network, guest in (("br-hbus-out", "10.254.20", "gate"), ("br-hbus-in", "10.254.21", "bots"), ("br-other", "172.30.0", "other")):
    at("nas", f"ip link add {bridge} type bridge")
    at("nas", f"ip addr add {network}.1/24 dev {bridge}")
    at("nas", f"ip link set {bridge} up")
    link(guest, "eth0", "nas", "v-" + guest, f"{network}.10/24")
    at("nas", f"ip link set v-{guest} master {bridge}")
    at(guest, f"ip route add default via {network}.1")
for place in ("pc", "dev", "nas"):
    at(place, "ip route add default via 192.168.77.1")
if at("nas", "cat /proc/sys/net/ipv4/ip_forward").strip() != "1":
    sys.exit("no forwarding on the NAS")
at("nas", "nft -f -", """table ip nat {
 chain pre {
  type nat hook prerouting priority -100;
  ip daddr 192.168.77.2 tcp dport { 8502, 8504 } dnat to 10.254.20.10
  ip daddr 192.0.2.2 tcp dport { 8502, 8504, 7777 } dnat to 172.30.0.10
 }
 chain post {
  type nat hook postrouting priority 100;
  oifname "up0" masquerade
 }
}
""")
open("/tmp/server.py", "w").write("""
import socket, sys, threading
def tcp(port, address="0.0.0.0"):
    s = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET)
    s.setsockopt(1, 2, 1); s.bind((address, port)); s.listen(9)
    while True: c, _ = s.accept(); c.sendall(b"tcp"); c.close()
def udp(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind((sys.argv[1], port))
    while True: _, a = s.recvfrom(99); s.sendto(b"udp", a)
for port in (443, 80, 5432, 7777, 8502, 8504): threading.Thread(target=tcp, args=(port,)).start()
if len(sys.argv) > 2:
    for port in (7777, 8502, 8504): threading.Thread(target=tcp, args=(port, sys.argv[2])).start()
for port in (53, 443): threading.Thread(target=udp, args=(port,)).start()
""")
for place in ("nas", "gate", "bots", "dev", "out", "other"):
    addresses = ["104.16.1.1" if place == "out" else "0.0.0.0"]
    if place == "nas":
        addresses.append("2001:db8:1::1")
    subprocess.Popen(["ip", "netns", "exec", place, "python", "/tmp/server.py", *addresses], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.5)


def reach(place, address, port, udp=False):
    family = "socket.AF_INET6" if ":" in address else "socket.AF_INET"
    code = (f"import socket\ns=socket.socket({family}, {2 if udp else 1}); s.settimeout(1)\ntry:\n s.connect(('{address}',{port})); s.send(b'x') if {udp} else None\n"
            " print('open' if s.recv(9) in (b'tcp',b'udp') else 'odd')\nexcept OSError: print('no')")
    return subprocess.run(["ip", "netns", "exec", place, "python", "-c", code], stdout=subprocess.PIPE, text=True).stdout.strip()


CASES = (  # what, whether it stays open with the guard, from where, to where
    ("the PC to the dashboard", True, "pc", "192.168.77.2", 8502), ("the PC to the purse panel", True, "pc", "192.168.77.2", 8504),
    ("another device to the dashboard", False, "dev", "192.168.77.2", 8502), ("another device straight to the gate", False, "dev", "10.254.20.10", 8502),
    ("the PC to another port of the gate", False, "pc", "10.254.20.10", 7777), ("another project on the NAS to the gate", False, "other", "10.254.20.10", 8502),
    ("the gate to an exchange, 443", True, "gate", "104.16.1.1", 443), ("the gate to the outside, 80", False, "gate", "104.16.1.1", 80),
    ("the gate to the outside, UDP 443", False, "gate", "104.16.1.1", 443, True), ("the gate asks for a name, UDP 53", False, "gate", "104.16.1.1", 53, True),
    ("the gate to a device in the house, 443", False, "gate", "192.168.77.30", 443), ("the gate to the router, 443", False, "gate", "192.168.77.1", 443),
    ("the gate to the NAS", False, "gate", "192.168.77.2", 7777), ("the gate to the NAS by its bridge", False, "gate", "10.254.20.1", 7777),
    ("the gate to another project", False, "gate", "172.30.0.10", 443), ("the bots to an exchange", False, "bots", "104.16.1.1", 443),
    ("the bots to the NAS", False, "bots", "10.254.21.1", 7777), ("the bots to the house", False, "bots", "192.168.77.30", 443),
    ("the PC to the bots", False, "pc", "10.254.21.10", 7777), ("another device to another service of the NAS", True, "dev", "192.168.77.2", 7777),
    ("another project to the outside", True, "other", "104.16.1.1", 80), ("the NAS itself to the outside", True, "nas", "104.16.1.1", 80),
    ("the NAS itself to the gate", True, "nas", "10.254.20.10", 8502),
) + tuple((f"second card, {path}, port {port}", port == 7777, "second", address, port)
          for path, address in (("local IPv4", "192.0.2.1"), ("local IPv6", "2001:db8:1::1"), ("forwarded IPv4", "192.0.2.2"))
          for port in (8502, 8504, 7777))
for place in ("pc", "dev"):
    at(place, "ip route add 10.254.20.0/23 via 192.168.77.2")
mac = at("pc", "cat /sys/class/net/eth0/address").strip()
guard = GUARD.replace("@UPLINK@", "up0").replace("@PC_MAC@", mac).replace("@PC_IP@", "192.168.77.20")
wrong = 0
for title, text in (("without the guard", None), ("with the guard", guard), ("loaded a second time", guard)):
    print("==", title)
    if text:
        at("nas", "nft -f -", text)
    for what, stays, *way in CASES:
        want, got = "open" if stays or not text else "no", reach(*way)
        wrong += got != want
        print(f"{'ok ' if got == want else 'BAD'} {what}: {got}")
print("RESULT", "all right" if not wrong else f"{wrong} wrong")
if wrong:
    sys.exit(1)
