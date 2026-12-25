"""Tries hummingbot-lan-guard.nft.template in a small house made of network namespaces, inside one container without a network.

    docker run --rm --network none --cap-add NET_ADMIN --cap-add SYS_ADMIN -v <this folder>:/t:ro <image with python, nft and ip> python /t/try_lan_guard.py [br-old]

nas = the NAS (bridge br-hummingbot, network card up0), vpn = the VPN container, pc = the owner's PC, dev = another device at home,
router = the router of the house, out = an address outside, other = another project on the NAS. The last line says "RESULT all right".
"""
# flake8: noqa
import re, subprocess, sys, textwrap, time
T = open('/t/hummingbot-lan-guard.nft.template', encoding='utf-8').read()
BR = sys.argv[1] if len(sys.argv) > 1 else 'br-hummingbot'  # the bridge of the stack, or br-old for the one before
def sh(c, inp=None, ok=True):
    r = subprocess.run(c, shell=True, input=inp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if ok and r.returncode: sys.exit('%s\n%s' % (c, r.stdout))
    return r.stdout
N = lambda n, c, **k: sh('ip netns exec %s %s' % (n, c), **k)
for n in ('nas', 'vpn', 'pc', 'dev', 'router', 'out', 'sw', 'other'): sh('ip netns add ' + n); N(n, 'ip link set lo up')
N('sw', 'ip link add lan type bridge'); N('sw', 'ip link set lan up')
def lan(n, dev, ip):
    sh('ip link add %s netns %s type veth peer name p-%s netns sw' % (dev, n, n)); N('sw', 'ip link set p-%s master lan up' % n); N(n, 'ip addr add %s/24 dev %s' % (ip, dev)); N(n, 'ip link set %s up' % dev)
for n, dev, ip in (('nas', 'up0', '192.168.77.2'), ('pc', 'eth0', '192.168.77.20'), ('dev', 'eth0', '192.168.77.30'), ('router', 'eth0', '192.168.77.1')): lan(n, dev, ip)
sh('ip link add eth1 netns router type veth peer name eth0 netns out'); N('router', 'ip addr add 203.0.113.1/24 dev eth1'); N('router', 'ip link set eth1 up'); N('out', 'ip addr add 203.0.113.50/24 dev eth0'); N('out', 'ip link set eth0 up')
def bridge(name, net, guest):
    N('nas', 'ip link add %s type bridge' % name); N('nas', 'ip addr add %s.1/16 dev %s' % (net, name)); N('nas', 'ip link set %s up' % name)
    sh('ip link add v-%s netns nas type veth peer name eth0 netns %s' % (guest, guest)); N('nas', 'ip link set v-%s master %s up' % (guest, name)); N(guest, 'ip addr add %s.10/16 dev eth0' % net); N(guest, 'ip link set eth0 up'); N(guest, 'ip route add default via %s.1' % net)
bridge(BR, '172.31.0', 'vpn'); bridge('br-other', '172.30.0', 'other')
for n in ('pc', 'dev', 'nas'): N(n, 'ip route add default via 192.168.77.1')
for n in ('nas', 'router'):
    if N(n, 'cat /proc/sys/net/ipv4/ip_forward').strip() != '1': sys.exit('no forwarding in ' + n)
nat = lambda n, pre, out: N(n, 'nft -f -', inp='table ip nat {\n chain pre {\n type nat hook prerouting priority -100;\n %s\n }\n chain post {\n type nat hook postrouting priority 100;\n oifname "%s" masquerade\n }\n}\n' % (pre, out))
nat('nas', 'ip daddr 192.168.77.2 tcp dport { 5432, 8501, 8080 } dnat to 172.31.0.10\n ip daddr 192.168.77.2 tcp dport 5999 dnat to 172.30.0.10:5432', 'up0'); nat('router', '', 'eth1')
srv = textwrap.dedent('''
import socket, threading
def t(p):
    s = socket.socket(); s.setsockopt(1, 2, 1); s.bind(("0.0.0.0", p)); s.listen(9)
    while True: c, a = s.accept(); c.sendall(b"tcp"); c.close()
def u(p):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("0.0.0.0", p))
    while True: d, a = s.recvfrom(99); s.sendto(b"udp", a)
def echo(c):
    while True:
        d = c.recv(9)
        if not d: return
        c.sendall(d)
def e(p):
    s = socket.socket(); s.setsockopt(1, 2, 1); s.bind(("0.0.0.0", p)); s.listen(9)
    while True: threading.Thread(target=echo, args=(s.accept()[0],)).start()
threading.Thread(target=e, args=(8080,)).start()
for p in (5432, 8501, 443, 80, 7777, 8888): threading.Thread(target=t, args=(p,)).start()
for p in (51820, 53, 9999): threading.Thread(target=u, args=(p,)).start()
'''); open('/tmp/srv.py', 'w').write(srv)
for n in ('vpn', 'dev', 'nas', 'out', 'other', 'router'): subprocess.Popen('ip netns exec %s python /tmp/srv.py' % n, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.5)
def reach(n, ip, port, udp=False):
    c = ('import socket\ns=socket.socket(socket.AF_INET, socket.SOCK_DGRAM if %r else socket.SOCK_STREAM); s.settimeout(1.2)\ntry:\n s.connect(("%s",%d)); s.send(b"x") if %r else None; print("open" if s.recv(9) in (b"tcp",b"udp") else "odd")\nexcept Exception: print("no")' % (udp, ip, port, udp))
    return subprocess.run(['ip', 'netns', 'exec', n, 'python', '-c', c], stdout=subprocess.PIPE, text=True).stdout.strip()
def check(guard):
    no = 'no' if guard else 'open'; bad = 0
    for text, want, a in (
        ('PC to the database', 'open', ('pc', '192.168.77.2', 5432)), ('PC to the Dashboard', 'open', ('pc', '192.168.77.2', 8501)), ('another device to the database', no, ('dev', '192.168.77.2', 5432)),
        ('another device to the Dashboard', no, ('dev', '192.168.77.2', 8501)), ('another device to a port that Docker\'s proxy serves', no, ('dev', '192.168.77.2', 8888)), ('PC to that port', 'open', ('pc', '192.168.77.2', 8888)),
        ('another device to another service of the NAS', 'open', ('dev', '192.168.77.2', 7777)), ('another device to a database of another project (port 5999)', 'open', ('dev', '192.168.77.2', 5999)),
        ('another project on the NAS to the database', 'open', ('other', '172.31.0.10', 5432)), ('another project to the outside', 'open', ('other', '203.0.113.50', 443)), ('the NAS itself to the outside', 'open', ('nas', '203.0.113.50', 443)),
        ('stack to the outside, TCP 443', no, ('vpn', '203.0.113.50', 443)), ('stack to the outside, UDP 9999', no, ('vpn', '203.0.113.50', 9999, True)), ('stack to the outside, DNS', no, ('vpn', '203.0.113.50', 53, True)),
        ('stack asks the router of the house, DNS', no, ('vpn', '192.168.77.1', 53, True)), ('stack to a device in the house', 'open', ('vpn', '192.168.77.30', 80)), ('the tunnel, UDP 51820', 'open', ('vpn', '203.0.113.50', 51820, True))):
        r = reach(*a); bad += r != want; print('%-4s %s: %s%s' % ('ok' if r == want else 'BAD', text, r, '' if r == want else ', expected ' + want))
    return bad
print('== without the guard'); bad = check(False)
# A connection that is open before the guard is loaded: it says something before and after
hold = 'import socket,time,os\ns=socket.create_connection(("192.168.77.2",8080),2); s.settimeout(3); s.send(b"a"); assert s.recv(9)==b"a"; print("up",flush=True)\nwhile not os.path.exists("/tmp/go"): time.sleep(.1)\ntry:\n s.send(b"b"); print("open" if s.recv(9)==b"b" else "no")\nexcept Exception: print("no")'
held = {n: subprocess.Popen(['ip', 'netns', 'exec', n, 'python', '-c', hold], stdout=subprocess.PIPE, text=True) for n in ('pc', 'dev')}
for n, h in held.items(): assert h.stdout.readline().strip() == 'up', n
mac = N('pc', 'cat /sys/class/net/eth0/address').strip(); full = T.replace('@UPLINK@', 'up0').replace('@PC_MAC@', mac).replace('@PC_IP@', '192.168.77.20').replace('@OLD_BRIDGE@', 'br-old')
N('nas', 'nft -f -', inp=full); print('== with the guard'); open('/tmp/go', 'w').close()
for n, want in (('pc', 'open'), ('dev', 'no')):
    r = held[n].stdout.readline().strip(); bad += r != want; print('%-4s a connection that was open before, %s: %s' % ('ok' if r == want else 'BAD', {'pc': 'of the PC', 'dev': 'of another device'}[n], r))
bad += check(True)
raw = 'import socket\ns=socket.socket(socket.AF_PACKET, socket.SOCK_RAW); s.bind(("eth0",0))\nimport struct\ng=open("/sys/class/net/eth0/address").read()\n'
# A raw packet: written by hand onto the network card, past every firewall inside the container
gw = N('nas', 'cat /sys/class/net/%s/address' % BR).strip(); own = N('vpn', 'cat /sys/class/net/eth0/address').strip()
code = '''import socket,struct
def ck(b):
    b+=b"\\0"*(len(b)%2); s=sum(struct.unpack("!"+"H"*(len(b)//2),b)); s=(s>>16)+(s&65535); s+=s>>16; return ~s&65535
u=struct.pack("!4H",40000,9999,9,0)+b"x"; ip=lambda c: struct.pack("!BBHHHBBH4s4s",69,0,20+len(u),1,0,64,17,c,socket.inet_aton("172.31.0.10"),socket.inet_aton("203.0.113.50"))
f=bytes.fromhex("GW")+bytes.fromhex("OWN")+b"\\x08\\0"+ip(ck(ip(0)))+u; s=socket.socket(socket.AF_PACKET,socket.SOCK_RAW); s.bind(("eth0",0)); [s.send(f) for _ in range(5)]'''.replace('GW', gw.replace(':', '')).replace('OWN', own.replace(':', ''))
N('vpn', 'nft -f -', inp='table ip own {\n chain o {\n type filter hook output priority 0; policy drop;\n }\n}\n'); drops = lambda: int(re.search(r'packets (\d+) bytes \d+ drop comment "would have', N('nas', 'nft list table inet hummingbot_lan_guard')).group(1))
b = drops(); subprocess.run(['ip', 'netns', 'exec', 'vpn', 'python', '-c', code]); time.sleep(.3); d = drops() - b; print('%-4s raw packets past the firewall of the container, dropped by the guard: %d of 5' % ('ok' if d == 5 else 'BAD', d)); bad += d != 5
N('vpn', 'nft delete table ip own'); N('nas', 'nft -f -', inp=full); print('== loaded a second time'); bad += check(True)
print('RESULT', 'all right' if not bad else '%d wrong' % bad)
