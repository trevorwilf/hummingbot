"""The only way out of the Hummingbot stack without a VPN, and the list of exchanges that the owner allows there.

    python3 -I -B us_gate.py list
    python3 -I -B us_gate.py allow kraken
    python3 -I -B us_gate.py remove kraken
    python3 -I -B us_gate.py serve --inside ADDRESS [--relay PORT:HOST:PORT ...]     (in the container `gate`)

The bots, the API, the database and the pages are in a network of Docker that leads nowhere. All that they reach is this program:
- It answers their question for the address of a name only if the name belongs to an allowed exchange, with its own address.
- It takes the connection, reads for which name it is (TLS sends that name in the open), and passes it on if that name is
  allowed. It cannot read what is inside: the bot and the exchange encrypt it, and the bot checks the certificate as always.
  A connection that hides a second name (Encrypted ClientHello) is refused.
Everything else is refused. The log groups repeated refusals and limits how many names it prints. The list starts empty.
NonKYC and MEXC can never be on it.

`allow` is the owner's approval. Whoever runs it for the owner gives the owner's own words with --owner-said. No program of the
stack can write the file.
"""
import argparse
import asyncio
import collections
import contextlib
import datetime
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import struct
import sys
import tempfile
import time

try:
    import fcntl
except ImportError:  # not on Linux: only for the tests
    fcntl = None

LIST = "/mnt/sharedrive/.hummingbot-us/whitelist/exchanges.json"
# Everything that the connector of an exchange asks. The name on the left is the one of the connector.
EXCHANGES = {
    "bitstamp": ("www.bitstamp.net", "ws.bitstamp.net"),
    "coinbase_advanced_trade": ("api.coinbase.com", "advanced-trade-ws.coinbase.com", "advanced-trade-ws-user.coinbase.com"),
    "crypto_com": ("api.crypto.com",),
    "gemini": ("api.gemini.com", "ws.gemini.com"),
    "kraken": ("api.kraken.com", "ws.kraken.com", "ws-auth.kraken.com"),
    "robinhood": ("trading.robinhood.com",),
    "webull": ("api.webull.com",),
}
# The owner: "never allowed to be used in this stack". This list wins over every other one.
NEVER = {"nonkyc": ("nonkyc.io",), "mexc": ("mexc.com", "mexc.co", "mexc.io", "mexc.sg", "mexc.fm")}
RESOLVERS = ("1.1.1.1", "8.8.8.8", "1.0.0.1")  # asked over HTTPS, by address
HEALTH_NAME = "health.gate"
GATE_STARTED = "the gate is open for the exchanges on the list, on"
MOST_CONNECTIONS = 512
STALE = 3600  # seconds that an address may be used after its time, if no resolver answers
LAST_WORDS = 30  # seconds for the other side, after one side has ended the connection
FIRST_WORDS = 20  # seconds for a new connection to say for which name it is
CHUNK = 65536
REFUSALS_PER_MINUTE = 30


def is_never(name):
    """Whether this is the name of an exchange, or the address of a computer of one, that is never allowed."""
    name = name.lower().rstrip(".")
    return any(exchange in re.split(r"[^a-z0-9]+", name) or any(name == domain or name.endswith("." + domain) for domain in domains)
               for exchange, domains in NEVER.items())


class BadList(Exception):
    pass


def read_list(path):
    """The allowed exchanges with their approval. A list with anything unexpected in it allows nothing at all."""
    try:
        with open(path, encoding="utf-8") as file:
            document = json.load(file)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise BadList(f"cannot be read ({type(error).__name__})") from None
    if not isinstance(document, dict) or set(document) != {"allowed"} or not isinstance(document["allowed"], dict):
        raise BadList("has another form than expected")
    for name, approval in document["allowed"].items():
        if is_never(name):
            raise BadList(f"names {name}, which is never allowed in this stack")
        if name not in EXCHANGES:
            raise BadList(f"names {name}, which this program does not know")
        if not isinstance(approval, dict) or not approval.get("when") or not approval.get("how"):
            raise BadList(f"has no approval for {name}")
    return document["allowed"]


def hosts_of(allowed):
    return {host for name in allowed for host in EXCHANGES[name] if not is_never(host)}


# ---------------------------------------------------------------------------------------------------- the owner's command

def write_list(path, allowed):
    folder = os.path.dirname(os.path.abspath(path))
    with tempfile.NamedTemporaryFile("w", dir=folder, delete=False, encoding="utf-8") as file:
        json.dump({"allowed": allowed}, file, indent=1, sort_keys=True)
        file.flush()
        os.fsync(file.fileno())
    os.chmod(file.name, 0o644)  # the program in the container reads it as another user
    os.replace(file.name, path)


@contextlib.contextmanager
def one_at_a_time(path):
    with open(os.path.join(os.path.dirname(os.path.abspath(path)), ".lock"), "a", encoding="utf-8") as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def command(options, ask=input):
    if options.action != "list" and hasattr(os, "geteuid") and os.geteuid() != 0:
        return "Only root can change the list."
    try:
        allowed = read_list(options.list)
    except BadList as error:
        if options.action != "list":
            return f"The list {error}. Nothing is allowed now, and nothing was changed."
        print(f"The list {error}. NOTHING is allowed.")
        return None
    if options.action == "list":
        for name in EXCHANGES:
            print(f"{name:25} {'ALLOWED since ' + allowed[name]['when'] + ', ' + allowed[name]['how'] if name in allowed else 'not allowed'}")
        print(f"{', '.join(NEVER):25} never allowed in this stack")
        return None
    name = options.exchange.lower()
    if is_never(name):
        return f"{name} is never allowed in this stack. Nothing was changed."
    if name not in EXCHANGES:
        return f"{name} is not known here. Known: {', '.join(EXCHANGES)}. Nothing was changed."
    if options.action == "remove":
        with one_at_a_time(options.list):
            allowed = read_list(options.list)
            if allowed.pop(name, None) is None:
                return f"{name} was not allowed. Nothing was changed."
            write_list(options.list, allowed)
            time.sleep(options.wait)  # still locked: the gate has to see this list before there can be another one
        print(f"{name} is not allowed any more. The gate ends its connections at once.")
        return None
    if name in allowed:
        return f"{name} is allowed already. Nothing was changed."
    if options.owner_said is not None:
        said = " ".join(options.owner_said.split())
        # Require the whole name in the words kept with the approval. Crypto.com and crypto_com both count.
        letters = re.sub(r"[ ._-]", "", name)
        spelling = r"[ ._-]*".join(letters)
        match = re.search(rf"(?<![a-z0-9]){spelling}(?![a-z0-9])", said.lower())
        if not match or match.end() > 300:
            return f"Include the name {name} in the first 300 characters of the owner's own words. Nothing was changed."
        how = f'the owner said: "{said[:300]}"'
    else:
        print(f"This lets the bots of this stack trade on {name}, from your own internet address and without a VPN:\n   " + "\n   ".join(EXCHANGES[name]))
        if ask(f"Type {name} to allow it: ").strip().lower() != name:
            return "Not confirmed. Nothing was changed."
        how = "typed by the owner"
    with one_at_a_time(options.list):  # it can have changed while the owner typed
        allowed = read_list(options.list)
        allowed[name] = {"when": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "how": how}
        write_list(options.list, allowed)
        time.sleep(options.wait)
    print(f"{name} is allowed now.")
    return None


# ------------------------------------------------------------------------------------------------ names and addresses

def read_name(data, at):
    """A name in a message of DNS, and where the next field begins."""
    labels, end, jumps = [], None, 0
    while True:
        length = data[at]
        if length & 0xC0 == 0xC0:
            end = at + 2 if end is None else end
            at = struct.unpack_from("!H", data, at)[0] & 0x3FFF
            jumps += 1
            if jumps > 20:
                raise ValueError("a name that never ends")
        elif length & 0xC0:
            raise ValueError("an unknown kind of label")
        elif length == 0:
            return ".".join(labels).lower(), at + 1 if end is None else end
        else:
            label = data[at + 1:at + 1 + length]
            if len(label) != length:
                raise ValueError("cut off")
            labels.append(label.decode("ascii"))
            at += 1 + length


def dns_answer(query, address_of):
    """The answer to a question of the stack: (answer, name, whether it was refused). None if it is no question at all."""
    try:
        number, flags, questions = struct.unpack_from("!HHH", query)
        name, end = read_name(query, 12)
        kind, _ = struct.unpack_from("!HH", query, end)
    except (struct.error, IndexError, ValueError):
        return None, "", False
    if flags & 0x8000 or questions != 1:
        return None, "", False
    address = address_of(name)
    if address is None:  # no such name
        return struct.pack("!HHHHHH", number, 0x8183 | flags & 0x0100, 1, 0, 0, 0) + query[12:end + 4], name, True
    record = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + socket.inet_aton(address) if kind == 1 else b""  # else: there is no such record
    return struct.pack("!HHHHHH", number, 0x8180 | flags & 0x0100, 1, bool(record), 0, 0) + query[12:end + 4] + record, name, False


def addresses_in(answer, number):
    """The IPv4 addresses in the answer of a resolver, and for how many seconds they hold."""
    got, flags, questions, answers = struct.unpack_from("!HHHH", answer)
    if got != number or not flags & 0x8000 or flags & 0x000F:
        raise ValueError("no usable answer")
    at, found, seconds = 12, [], 300
    for _ in range(questions):
        at = read_name(answer, at)[1] + 4
    for _ in range(answers):
        at = read_name(answer, at)[1]
        kind, _, lifetime, length = struct.unpack_from("!HHIH", answer, at)
        at += 10
        if kind == 1 and length == 4:
            found.append(socket.inet_ntoa(answer[at:at + 4]))
            seconds = min(seconds, lifetime)
        at += length
    return found, max(seconds, 30)


def ask_resolver(resolver, name):
    number = secrets.randbelow(65536)
    question = struct.pack("!HHHHHH", number, 0x0100, 1, 0, 0, 0)
    question += b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.split(".")) + b"\0" + struct.pack("!HH", 1, 1)
    connection = http.client.HTTPSConnection(resolver, timeout=5, context=ssl.create_default_context())
    try:
        connection.request("POST", "/dns-query", question, {"Content-Type": "application/dns-message", "Accept": "application/dns-message"})
        response = connection.getresponse()
        body = response.read(CHUNK)
        if response.status != 200:
            raise OSError(f"status {response.status}")
        return addresses_in(body, number)
    finally:
        connection.close()


def is_public(address):
    address = ipaddress.ip_address(address)
    return address.is_global and not address.is_multicast


# ----------------------------------------------------------------------------------------------- which name TLS asks for

class NotTls(Exception):
    pass


def name_in_hello(handshake):
    """The server name in the first message of TLS (ClientHello). None if it has none."""
    try:
        at = 4 + 2 + 32
        at += 1 + handshake[at]
        at += 2 + struct.unpack_from("!H", handshake, at)[0]
        at += 1 + handshake[at]
        end = at + 2 + struct.unpack_from("!H", handshake, at)[0]
        at += 2
        names = []
        while at + 4 <= end:
            kind, length = struct.unpack_from("!HH", handshake, at)
            if kind in (0xFE0D, 0xFFCE):  # Encrypted ClientHello or the older encrypted server name
                raise NotTls
            if kind == 0:
                value = handshake[at + 4:at + 4 + length]
                if len(value) < 5 or value[2] != 0 or struct.unpack_from("!H", value, 3)[0] != len(value) - 5:
                    raise NotTls
                names.append(value[5:].decode("ascii").lower())
            at += 4 + length
    except (struct.error, IndexError, UnicodeDecodeError):
        raise NotTls from None
    if len(names) > 1:
        raise NotTls
    return names[0] if names else None


async def read_hello(reader):
    """Everything up to the end of the first message of TLS, and the name in it."""
    raw, handshake = b"", b""
    while len(handshake) < 4 or len(handshake) < 4 + int.from_bytes(handshake[1:4], "big"):
        header = await reader.readexactly(5)
        length = int.from_bytes(header[3:5], "big")
        if header[0] != 22 or header[1] != 3 or not 0 < length <= 16384:
            raise NotTls
        part = await reader.readexactly(length)
        raw, handshake = raw + header + part, handshake + part
        if handshake[0] != 1 or len(handshake) > CHUNK:
            raise NotTls
    return raw, name_in_hello(handshake)


# ------------------------------------------------------------------------------------------------------------ the gate

class Gate:
    def __init__(self, inside, path, relays=()):
        self.inside, self.path, self.relays = inside, path, relays
        self.hosts, self.problem, self.seen = frozenset(), None, object()
        self.open = {}  # the task of each connection that is passed on: its name, and the two ends
        self.coming = 0
        self.cache = {}
        self.refused = collections.OrderedDict()  # most recent names, including those still waiting for a line
        self.refusal_times = collections.deque()
        self.unreported = 0
        self.report_at = 0

    @staticmethod
    def log(*words):
        print(datetime.datetime.now().astimezone().isoformat(timespec="seconds"), *words, flush=True)

    def report_refusals(self, now):
        if self.unreported and now >= self.report_at:
            word = "name" if self.unreported == 1 else "names"
            self.log("REFUSED", self.unreported, f"more {word} in the last minute")
            self.unreported = 0

    def refuse(self, what, name):
        """Group repeats over ten minutes and limit the whole gate to thirty detail lines in any minute."""
        name = re.sub(r"[^a-z0-9._-]", "?", name.lower())[:100]
        # A lookup and a connection for the same name share one line. Keep nameless failures apart.
        key = name or f"({what})"
        now = time.monotonic()
        self.report_refusals(now)
        last, count, skipped_in = self.refused.pop(key, (None, 0, None))
        count += 1
        if last is None or now - last > 600:
            while self.refusal_times and now - self.refusal_times[0] >= 60:
                self.refusal_times.popleft()
            if len(self.refusal_times) >= REFUSALS_PER_MINUTE:
                if not self.unreported:
                    self.report_at = now + 60
                if skipped_in != self.report_at:  # count this name once in the summary, keep all its attempts
                    self.unreported += 1
                    skipped_in = self.report_at
            else:
                self.refusal_times.append(now)
                self.log("REFUSED", what, name or "(no name)", "(NEVER allowed here)" if is_never(name) else "(not on the owner's list)", f"{count}x")
                last, count = now, 0
        self.refused[key] = last, count, skipped_in
        if len(self.refused) > 1000:
            self.refused.popitem(last=False)

    def look_at_the_list(self):
        """Takes over a new list, and ends what is not allowed any more."""
        try:
            about = os.stat(self.path)
            seen = (about.st_ino, about.st_mtime_ns, about.st_size)
        except OSError as error:
            seen = type(error).__name__
        if seen == self.seen:
            return
        self.seen = seen
        try:
            allowed, self.problem = read_list(self.path), None
        except BadList as error:
            allowed, self.problem = {}, str(error)
            self.log("THE LIST", error, "- nothing is allowed")
        self.hosts = frozenset(hosts_of(allowed))
        self.log("allowed exchanges:", ", ".join(sorted(allowed)) or "none")
        for task, (name, *ends) in list(self.open.items()):
            if name not in self.hosts:
                for end in ends:  # at once: what still waits to be sent is not sent any more
                    end.transport.abort()
                task.cancel()

    async def watch(self):
        while True:
            self.look_at_the_list()
            self.report_refusals(time.monotonic())
            await asyncio.sleep(0.5)

    def address_of(self, name):
        return self.inside if name == HEALTH_NAME or self.is_allowed(name) else None

    def is_allowed(self, name):
        return name in self.hosts and not is_never(name)

    def answer(self, query):
        answer, name, is_refused = dns_answer(query, self.address_of)
        if is_refused:
            self.refuse("name", name)
        return answer

    async def addresses(self, name):
        known = self.cache.get(name)
        if known and known[1] > time.monotonic():
            return known[0]
        for resolver in RESOLVERS:
            try:
                found, seconds = await asyncio.to_thread(ask_resolver, resolver, name)
            except (OSError, ValueError, IndexError, struct.error, http.client.HTTPException) as error:
                self.log("the resolver", resolver, "gave no answer for", name, type(error).__name__)
                continue
            found = [address for address in found if is_public(address)]
            if found:
                self.cache[name] = (found, time.monotonic() + seconds)
                return found
        return known[0] if known and known[1] + STALE > time.monotonic() else []  # the bot sees by the certificate whether it is still right

    async def connect(self, name):
        for address in (await self.addresses(name))[:4]:
            try:
                return await asyncio.wait_for(asyncio.open_connection(address, 443), 10)
            except (OSError, asyncio.TimeoutError):
                continue
        self.cache.pop(name, None)
        raise ConnectionError(f"no connection to {name}")

    async def out(self, reader, writer):
        """A connection from the stack to an exchange."""
        task = asyncio.current_task()
        upstream = None
        self.coming += 1
        try:
            if self.coming > MOST_CONNECTIONS:
                self.refuse("connection, too many are open,", "")
                return
            try:
                first, name = await asyncio.wait_for(read_hello(reader), FIRST_WORDS)
            except NotTls:
                self.refuse("connection without TLS or with a hidden name", "")
                return
            self.look_at_the_list()  # not the one of half a second ago
            if name is None or not self.is_allowed(name):
                self.refuse("connection", name or "")
                return
            self.open[task] = (name, writer)
            upstream = await self.connect(name)
            self.open[task] = (name, writer, upstream[1])
            self.look_at_the_list()  # it can have changed since
            if not self.is_allowed(name):
                return
            upstream[1].write(first)
            await self.both_ways((reader, writer), upstream)
        except (OSError, EOFError, asyncio.TimeoutError) as error:
            if task in self.open and upstream is None:
                self.log("not reached:", self.open[task][0], type(error).__name__)
        finally:
            try:
                await self.end(writer, upstream and upstream[1])
            finally:
                self.coming -= 1
                self.open.pop(task, None)

    @staticmethod
    async def both_ways(one, other):
        async def copy(reader, writer):
            while data := await reader.read(CHUNK):
                writer.write(data)
                await writer.drain()
            with contextlib.suppress(OSError, NotImplementedError):
                writer.write_eof()

        for _, writer in (one, other):
            link = writer.get_extra_info("socket")
            link.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for option, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 20), ("TCP_KEEPCNT", 4)):
                if hasattr(socket, option):
                    link.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)
        copies = [asyncio.ensure_future(copy(one[0], other[1])), asyncio.ensure_future(copy(other[0], one[1]))]
        try:
            ended, others = await asyncio.wait(copies, return_when=asyncio.FIRST_COMPLETED)
            for first in ended:
                first.result()
            if others:
                await asyncio.wait_for(asyncio.gather(*others), LAST_WORDS)
        finally:
            for running in copies:
                running.cancel()
            await asyncio.gather(*copies, return_exceptions=True)

    @staticmethod
    async def end(*writers):
        writers = [writer for writer in writers if writer]
        for writer in writers:
            writer.close()
        try:
            for writer in writers:
                with contextlib.suppress(OSError, asyncio.TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), 5)
        finally:
            for writer in writers:
                writer.transport.abort()  # nothing to do if it is closed

    def into(self, host, port):
        """A connection from the owner's PC to a page of the stack. The firewall of the NAS lets no other computer get here."""
        async def handle(reader, writer):
            inner = None
            try:
                inner = await asyncio.wait_for(asyncio.open_connection(host, port), 10)
                await self.both_ways((reader, writer), inner)
            except (OSError, asyncio.TimeoutError):
                pass
            finally:
                await self.end(writer, inner and inner[1])
        return handle

    async def dns_over_tcp(self, reader, writer):
        with contextlib.suppress(OSError, EOFError, asyncio.TimeoutError):
            query = await asyncio.wait_for(reader.readexactly(int.from_bytes(await asyncio.wait_for(reader.readexactly(2), 5), "big")), 5)
            answer = self.answer(query)
            if answer:
                writer.write(len(answer).to_bytes(2, "big") + answer)
                await writer.drain()
        await self.end(writer)

    async def start(self, dns_port=53, tls_port=443):
        gate = self

        class Dns(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, address):
                answer = gate.answer(data)
                if answer:
                    self.transport.sendto(answer, address)

        self.look_at_the_list()
        datagrams, _ = await asyncio.get_running_loop().create_datagram_endpoint(Dns, local_addr=(self.inside, dns_port))
        servers = [await asyncio.start_server(self.dns_over_tcp, self.inside, dns_port), await asyncio.start_server(self.out, self.inside, tls_port)]
        for port, host, inner_port in self.relays:
            servers.append(await asyncio.start_server(self.into(host, inner_port), "0.0.0.0", port))
        self.log(GATE_STARTED, self.inside)
        return datagrams, servers

    async def serve(self):
        await self.start()
        await self.watch()


def relay(text):
    port, host, inner_port = text.split(":")
    return int(port), host, int(inner_port)


def main(arguments=None):
    parser = argparse.ArgumentParser(description="Which exchanges the Hummingbot stack without a VPN may use.")
    parser.add_argument("--list", default=LIST, help=argparse.SUPPRESS)
    parser.add_argument("--wait", type=float, default=2, help=argparse.SUPPRESS)  # the gate looks at the list twice a second
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    allow = actions.add_parser("allow")
    allow.add_argument("exchange")
    allow.add_argument("--owner-said", help="the owner's own words, if another one runs this for the owner")
    actions.add_parser("remove").add_argument("exchange")
    serve = actions.add_parser("serve")
    serve.add_argument("--inside", required=True)
    serve.add_argument("--relay", action="append", type=relay, default=[])
    options = parser.parse_args(arguments)
    if options.action == "serve":
        asyncio.run(Gate(options.inside, options.list, options.relay).serve())
        return None
    return command(options)


if __name__ == "__main__":
    sys.exit(main())
