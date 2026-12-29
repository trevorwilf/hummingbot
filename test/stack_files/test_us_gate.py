"""The only way out of the stack without a VPN: what it lets through, and who can change that. With real connections of TLS on this computer."""
import argparse
import asyncio
import contextlib
import datetime
import importlib.util
import io
import json
import ssl
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

REPO_ROOT = Path(__file__).resolve().parents[2]
PROGRAM = REPO_ROOT / "scripts" / "owner" / "us_stack" / "us_gate.py"
spec = importlib.util.spec_from_file_location("us_gate", PROGRAM)
us_gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(us_gate)

APPROVED = {"when": "2026-12-26T12:00:00-07:00", "how": "typed by the owner"}


def question(name, kind=1, number=7):
    labels = b"".join(bytes([len(label)]) + label.encode() for label in name.split("."))
    return struct.pack("!HHHHHH", number, 0x0100, 1, 0, 0, 0) + labels + b"\0" + struct.pack("!HH", kind, 1)


class WithAList(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / "exchanges.json")

    def allow(self, *names):
        us_gate.write_list(self.path, {name: APPROVED for name in names})

    def write(self, text):
        Path(self.path).write_text(text, encoding="utf-8")


class TestTheList(WithAList):
    def test_without_a_list_nothing_is_allowed(self):
        self.assertEqual({}, us_gate.read_list(self.path))

    def test_nonkyc_and_mexc_are_in_no_part_of_the_program(self):
        for exchange, hosts in us_gate.EXCHANGES.items():
            for name in (exchange, *hosts):
                self.assertFalse(us_gate.is_never(name), name)
        for name in ("nonkyc", "NonKYC", "mexc", "api.nonkyc.io", "ws.nonkyc.io.", "wbs-api.mexc.com", "API.MEXC.CO", "mexc_perpetual", "www.mexc.anything"):
            self.assertTrue(us_gate.is_never(name), name)

    def test_the_addresses_are_the_ones_of_the_connectors(self):
        """A connector that asks another computer after an update would be refused by the gate. Better to see it here."""
        for exchange, hosts in us_gate.EXCHANGES.items():
            text = (REPO_ROOT / "hummingbot" / "connector" / "exchange" / exchange / f"{exchange}_constants.py").read_text(encoding="utf-8")
            code = "\n".join(line.split(" #")[0] for line in text.splitlines() if not line.strip().startswith("#")).replace("{domain}", "com")
            found = {part.split("/")[0].split('"')[0] for scheme in ('"https://', '"wss://') for part in code.split(scheme)[1:]}
            found = {host for host in found if not host.startswith("docs.")}  # a page to read, named in a text for the user
            self.assertEqual(set(hosts), found, exchange)

    def test_a_list_with_anything_unexpected_allows_nothing(self):
        good = {"kraken": APPROVED}
        for wrong in ('{"allowed": {"kraken"', "[]", '{"allowed": []}', json.dumps({"allowed": good, "more": 1}),
                      json.dumps({"allowed": {**good, "nonkyc": APPROVED}}), json.dumps({"allowed": {**good, "mexc": APPROVED}}),
                      json.dumps({"allowed": {**good, "binance": APPROVED}}), json.dumps({"allowed": {"kraken": {}}}), json.dumps({"allowed": {"kraken": True}})):
            self.write(wrong)
            with self.subTest(wrong=wrong[:60]), self.assertRaises(us_gate.BadList):
                us_gate.read_list(self.path)
            gate = us_gate.Gate("127.0.0.1", self.path)
            gate.log = lambda *_: None
            gate.look_at_the_list()
            self.assertEqual(frozenset(), gate.hosts)


class TestTheCommandOfTheOwner(WithAList):
    def run_it(self, action, exchange=None, owner_said=None, typed=""):
        options = argparse.Namespace(action=action, exchange=exchange, owner_said=owner_said, list=self.path, wait=0)
        with patch.object(us_gate.os, "geteuid", lambda: 0, create=True), contextlib.redirect_stdout(io.StringIO()) as shown:
            problem = us_gate.command(options, ask=lambda _: typed() if callable(typed) else typed)
        return problem, shown.getvalue()

    def names(self):
        return sorted(us_gate.read_list(self.path))

    def test_the_owner_types_the_name(self):
        self.assertIn("Not confirmed", self.run_it("allow", "kraken", typed="yes")[0])
        self.assertEqual([], self.names())
        self.assertIsNone(self.run_it("allow", "kraken", typed="Kraken ")[0])
        self.assertEqual("typed by the owner", us_gate.read_list(self.path)["kraken"]["how"])
        self.assertIn("already", self.run_it("allow", "kraken", typed="kraken")[0])

    def test_another_one_gives_the_words_of_the_owner(self):
        self.assertIn("own words", self.run_it("allow", "kraken", owner_said=" ")[0])
        self.assertEqual([], self.names())
        self.assertIsNone(self.run_it("allow", "kraken", owner_said="yes, allow  kraken")[0])
        self.assertIn('"yes, allow kraken"', us_gate.read_list(self.path)["kraken"]["how"])
        self.assertIn("ALLOWED since", self.run_it("list")[1])

    def test_the_words_must_name_this_exchange_before_any_change(self):
        self.allow("kraken")
        before = Path(self.path).read_bytes()
        for words in ("yes", "Allow Webull", "Crypto Company", "Allow Crypto/com", "a " * 150 + "Crypto.com"):
            with self.subTest(words=words):
                problem, _ = self.run_it("allow", "crypto_com", owner_said=words)
                self.assertIn("crypto_com", problem)
                self.assertIn("Nothing was changed", problem)
                self.assertEqual(before, Path(self.path).read_bytes())
        for spelling in ("Crypto.com", "crypto_com", "CRYPTO-Com", "Crypto Com", "cRyPtOcOm"):
            with self.subTest(spelling=spelling):
                words = f"Please allow {spelling}."
                self.assertIsNone(self.run_it("allow", "crypto_com", owner_said=words)[0])
                self.assertEqual(f'the owner said: "{words}"', us_gate.read_list(self.path)["crypto_com"]["how"])
                self.assertIsNone(self.run_it("remove", "crypto_com")[0])

    def test_nonkyc_and_mexc_are_refused_whoever_asks(self):
        for name in ("nonkyc", "mexc", "MEXC", "mexc_perpetual"):
            for how in ({"typed": name}, {"owner_said": "yes, allow it"}):
                self.assertIn("never allowed", self.run_it("allow", name, **how)[0])
        self.assertIn("not known", self.run_it("allow", "binance", typed="binance")[0])
        self.assertEqual([], self.names())

    def test_remove(self):
        self.allow("kraken", "gemini")
        self.assertIsNone(self.run_it("remove", "kraken")[0])
        self.assertEqual(["gemini"], self.names())
        self.assertIn("was not allowed", self.run_it("remove", "kraken")[0])

    def test_a_change_while_the_owner_types_is_kept(self):
        """An older copy of the list would bring back an exchange that was removed in the meantime."""
        self.allow("gemini")

        def typed():
            self.assertIsNone(self.run_it("remove", "gemini")[0])
            return "kraken"
        self.assertIsNone(self.run_it("allow", "kraken", typed=typed)[0])
        self.assertEqual(["kraken"], self.names())

    def test_a_broken_list_is_not_written_over(self):
        self.write("{")
        self.assertIn("nothing was changed", self.run_it("allow", "kraken", typed="kraken")[0])
        self.assertEqual("{", Path(self.path).read_text())
        self.assertIn("NOTHING is allowed", self.run_it("list")[1])

    def test_only_root_changes_it(self):
        with patch.object(us_gate.os, "geteuid", lambda: 1000, create=True):
            self.assertIn("Only root", us_gate.command(argparse.Namespace(action="allow", exchange="kraken", owner_said="yes", list=self.path)))
        self.assertEqual([], self.names())


class TestNames(unittest.TestCase):
    @staticmethod
    def address_of(name):
        return "10.0.0.2" if name == "api.kraken.com" else None

    def test_an_allowed_name_is_the_gate(self):
        answer, _, refused = us_gate.dns_answer(question("API.kraken.com"), self.address_of)
        self.assertFalse(refused)
        self.assertEqual((["10.0.0.2"], 30), us_gate.addresses_in(answer, 7))

    def test_it_has_no_other_records(self):
        for kind in (28, 65, 16, 15):
            answer, _, refused = us_gate.dns_answer(question("api.kraken.com", kind), self.address_of)
            self.assertFalse(refused)
            self.assertEqual([], us_gate.addresses_in(answer, 7)[0])

    def test_another_name_does_not_exist(self):
        for name in ("api.nonkyc.io", "pypi.org", "api.kraken.com.evil.org", "kraken.com"):
            answer, asked, refused = us_gate.dns_answer(question(name), self.address_of)
            self.assertTrue(refused)
            self.assertEqual(name, asked)
            self.assertEqual(3, struct.unpack_from("!H", answer, 2)[0] & 0xF)

    def test_rubbish_gets_no_answer(self):
        for rubbish in (b"", b"\0" * 11, b"\xff" * 40, question("a.b")[:15], struct.pack("!HHHHHH", 7, 0x0100, 1, 0, 0, 0) + b"\xc0\x0c\0\1\0\1"):
            self.assertIsNone(us_gate.dns_answer(rubbish, self.address_of)[0], rubbish)

    def test_only_an_answer_to_the_question_counts(self):
        answer = us_gate.dns_answer(question("api.kraken.com"), self.address_of)[0]
        for wrong in ((answer, 8), (question("api.kraken.com"), 7), (us_gate.dns_answer(question("x.y"), self.address_of)[0], 7)):
            with self.assertRaises(ValueError):
                us_gate.addresses_in(*wrong)

    def test_addresses_at_home_are_not_public(self):
        for address in ("192.168.1.5", "10.1.1.1", "127.0.0.1", "169.254.169.254", "172.16.1.2", "100.64.0.1", "0.0.0.0", "224.0.0.1"):
            self.assertFalse(us_gate.is_public(address), address)
        self.assertTrue(us_gate.is_public("104.16.1.1"))


def certificate(folder):
    """One for all names of these tests: (file with the certificate, file with the key)."""
    key = ec.generate_private_key(ec.SECP256R1())
    who = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "a test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    names = [x509.DNSName(name) for name in ("api.kraken.com", "api.nonkyc.io", "api.mexc.com", "api.gemini.com")]
    made = (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    files = Path(folder) / "certificate.pem", Path(folder) / "key.pem"
    files[0].write_bytes(made.public_bytes(serialization.Encoding.PEM))
    files[1].write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return files


class TestTheGate(WithAList, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.files = certificate(Path(self.path).parent)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*self.files)
        self.reached = 0

        async def exchange(reader, writer):
            self.reached += 1
            with contextlib.suppress(OSError):
                while line := await reader.readline():
                    writer.write(b"exchange: " + line)
                    await writer.drain()
            writer.close()
        self.exchange = await asyncio.start_server(exchange, "127.0.0.1", 0, ssl=context)
        self.log = []

    async def gate(self, *allowed):
        self.allow(*allowed)
        gate = us_gate.Gate("127.0.0.1", self.path)
        gate.log = lambda *words: self.log.append(" ".join(map(str, words)))
        port = self.exchange.sockets[0].getsockname()[1]

        async def connect(_name):
            return await asyncio.open_connection("127.0.0.1", port)
        gate.connect = AsyncMock(side_effect=connect)
        self.datagrams, self.servers = await gate.start(0, 0)
        self.port = self.servers[1].sockets[0].getsockname()[1]
        self.addAsyncCleanup(self.close)
        return gate

    async def close(self):
        self.datagrams.close()
        for server in (*self.servers, self.exchange):
            server.close()

    async def talk(self, name, address=None):
        context = ssl.create_default_context(cafile=str(self.files[0]))
        context.check_hostname = name is not None
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.port, ssl=context, server_hostname=name or ""), 5)
        writer.write(b"hello\n")
        return await asyncio.wait_for(reader.readline(), 5), reader, writer

    async def test_an_allowed_exchange_is_reached_and_its_certificate_is_checked_by_the_bot(self):
        gate = await self.gate("kraken")
        answer, _, writer = await self.talk("api.kraken.com")
        self.assertEqual(b"exchange: hello\n", answer)
        self.assertEqual(1, len(gate.open))
        writer.close()
        for _ in range(100):
            if not gate.open:
                break
            await asyncio.sleep(0.02)
        self.assertEqual({}, gate.open)

    async def test_no_other_name_gets_out(self):
        gate = await self.gate("kraken")
        for name in ("api.nonkyc.io", "api.mexc.com", "api.gemini.com"):
            with self.subTest(name=name), self.assertRaises((OSError, asyncio.IncompleteReadError)):
                await self.talk(name)
        with self.assertRaises((OSError, asyncio.IncompleteReadError)):
            await self.talk(None)
        self.assertEqual(0, self.reached)
        gate.connect.assert_not_awaited()
        self.assertEqual(4, sum("REFUSED connection" in line for line in self.log))
        self.assertEqual(2, sum("NEVER allowed here" in line for line in self.log))

    async def test_without_tls_nothing_gets_out(self):
        gate = await self.gate("kraken")
        for words in (b"GET / HTTP/1.1\r\nHost: api.kraken.com\r\n\r\n", b"\x16\x03\x01\x00\x05\x02\0\0\x01\0", b"\x16\x03\x01\xff\xff" + b"\1" * 40):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(words)
            with contextlib.suppress(OSError):
                self.assertEqual(b"", await asyncio.wait_for(reader.read(), 5))
            writer.close()
        gate.connect.assert_not_awaited()

    async def test_an_exchange_that_is_removed_is_cut_off_at_once(self):
        gate = await self.gate("kraken", "gemini")
        _, removed, writer = await self.talk("api.kraken.com")
        _, kept, kept_writer = await self.talk("api.gemini.com")
        self.allow("gemini")
        gate.look_at_the_list()
        with contextlib.suppress(OSError):
            self.assertEqual(b"", await asyncio.wait_for(removed.readline(), 5))
        with self.assertRaises((OSError, asyncio.IncompleteReadError)):
            await self.talk("api.kraken.com")
        kept_writer.write(b"still here\n")
        self.assertEqual(b"exchange: still here\n", await asyncio.wait_for(kept.readline(), 5))
        writer.close()
        kept_writer.close()

    async def test_an_exchange_that_is_added_works_without_a_restart(self):
        gate = await self.gate()
        self.assertIsNone(gate.address_of("api.kraken.com"))
        self.allow("kraken")
        gate.look_at_the_list()
        self.assertEqual("127.0.0.1", gate.address_of("api.kraken.com"))
        answer, _, writer = await self.talk("api.kraken.com")
        self.assertEqual(b"exchange: hello\n", answer)
        writer.close()

    async def test_a_removed_exchange_gets_no_new_connection_before_the_next_look_at_the_list(self):
        gate = await self.gate("kraken")
        self.allow()
        with self.assertRaises((OSError, asyncio.IncompleteReadError)):
            await self.talk("api.kraken.com")
        gate.connect.assert_not_awaited()

    async def test_a_connection_that_only_one_side_has_ended_does_not_stay(self):
        gate = await self.gate("kraken")
        with patch.object(us_gate, "LAST_WORDS", 0.2):
            async def silent(reader, _writer):
                await reader.read()
                await asyncio.sleep(9)
            deaf = await asyncio.start_server(silent, "127.0.0.1", 0)
            ends = [await asyncio.open_connection("127.0.0.1", deaf.sockets[0].getsockname()[1]) for _ in range(2)]
            for _, writer in ends:
                writer.transport.get_extra_info("socket")
            ends[0][0].feed_eof()
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(gate.both_ways(*ends), 5)
            for _, writer in ends:
                writer.transport.abort()
            deaf.close()

    async def test_no_more_connections_than_it_can_hold(self):
        await self.gate("kraken")
        with patch.object(us_gate, "MOST_CONNECTIONS", 1):
            silent = await asyncio.open_connection("127.0.0.1", self.port)  # it does not say for whom it is
            await asyncio.sleep(0.1)
            with self.assertRaises((OSError, asyncio.IncompleteReadError)):
                await self.talk("api.kraken.com")
            silent[1].close()

    async def test_an_old_address_is_not_used_for_ever(self):
        gate = await self.gate("kraken")
        now = us_gate.time.monotonic()
        with patch.object(us_gate, "ask_resolver", side_effect=OSError()):
            gate.cache["api.kraken.com"] = (["104.16.1.1"], now - 60)
            self.assertEqual(["104.16.1.1"], await gate.addresses("api.kraken.com"))
            gate.cache["api.kraken.com"] = (["104.16.1.1"], now - us_gate.STALE - 1)
            self.assertEqual([], await gate.addresses("api.kraken.com"))

    async def test_a_long_first_message_in_pieces(self):
        """New versions of TLS send more than one packet, and may cut the message into several records."""
        sent = ssl.MemoryBIO()
        with contextlib.suppress(ssl.SSLWantReadError):
            ssl.create_default_context().wrap_bio(ssl.MemoryBIO(), sent, server_hostname="api.kraken.com").do_handshake()
        message = sent.read()[5:]
        hidden = message[4:] + b"\xfe\x0d\0\x01x"  # the same with a second, encrypted name at the end
        at = 34 + 1 + hidden[34]
        at += 2 + int.from_bytes(hidden[at:at + 2], "big")
        at += 1 + hidden[at]
        hidden = message[:4] + hidden[:at] + (int.from_bytes(hidden[at:at + 2], "big") + 5).to_bytes(2, "big") + hidden[at + 2:]
        with self.assertRaises(us_gate.NotTls):
            us_gate.name_in_hello(hidden)
        pieces = b"".join(b"\x16\x03\x01" + len(part).to_bytes(2, "big") + part for part in (message[:3], message[3:90], message[90:]))
        reader = asyncio.StreamReader()
        reader.feed_data(pieces)
        self.assertEqual((pieces, "api.kraken.com"), await us_gate.read_hello(reader))

    async def test_an_encrypted_server_name_is_refused_even_with_an_allowed_plain_name(self):
        gate = await self.gate("kraken")
        host = b"api.kraken.com"
        name = struct.pack("!HBH", len(host) + 3, 0, len(host)) + host
        plain = struct.pack("!HH", 0, len(name)) + name
        for kind in (0xFFCE, 0xFE0D, 21):  # the last one just adds padding
            extensions = plain + struct.pack("!HHB", kind, 1, 0)
            hello = b"\x03\x03" + bytes(32) + b"\0\0\x02\x13\x01\x01\0" + struct.pack("!H", len(extensions)) + extensions
            message = b"\x01" + len(hello).to_bytes(3, "big") + hello
            if kind == 21:
                self.assertEqual("api.kraken.com", us_gate.name_in_hello(message))
                continue
            with self.subTest(kind=kind), self.assertRaises(us_gate.NotTls):
                us_gate.name_in_hello(message)
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(b"\x16\x03\x01" + struct.pack("!H", len(message)) + message)
            with contextlib.suppress(OSError):
                self.assertEqual(b"", await asyncio.wait_for(reader.read(), 5))
            writer.close()
        gate.connect.assert_not_awaited()

    async def test_an_address_at_home_is_never_called(self):
        gate = us_gate.Gate("127.0.0.1", self.path)
        gate.log = lambda *_: None
        with patch.object(us_gate, "ask_resolver", return_value=(["192.168.1.5", "127.0.0.1"], 60)), self.assertRaises(ConnectionError):
            await gate.connect("api.kraken.com")
        with patch.object(us_gate, "ask_resolver", side_effect=[OSError(), (["10.0.0.1", "104.16.1.1"], 60)]):
            self.assertEqual(["104.16.1.1"], await gate.addresses("api.kraken.com"))
        self.assertEqual(["104.16.1.1"], await gate.addresses("api.kraken.com"))  # from its memory

    async def test_a_page_of_the_stack_is_reached_from_outside(self):
        await self.gate()
        page = await asyncio.start_server(self.page, "127.0.0.1", 0)
        gate = us_gate.Gate("127.0.0.1", self.path, [(0, "127.0.0.1", page.sockets[0].getsockname()[1])])
        gate.log = lambda *_: None
        datagrams, servers = await gate.start(0, 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", servers[2].sockets[0].getsockname()[1])
        writer.write(b"GET /\n")
        self.assertEqual(b"page: GET /\n", await asyncio.wait_for(reader.read(), 5))
        writer.close()
        datagrams.close()
        for server in (page, *servers):
            server.close()

    @staticmethod
    async def page(reader, writer):
        writer.write(b"page: " + await reader.readline())
        writer.close()

    async def test_refusals_do_not_fill_the_log(self):
        gate = await self.gate()
        for _ in range(500):
            gate.answer(question("pypi.org"))
        self.assertEqual(1, sum("pypi.org" in line for line in self.log))

    async def test_a_name_skipped_at_the_limit_keeps_its_count_and_can_be_logged_next_minute(self):
        gate = await self.gate()
        self.log.clear()
        with patch.object(us_gate, "time") as clock:
            clock.monotonic.return_value = 0
            for number in range(30):
                gate.answer(question(f"host{number}.test"))
            clock.monotonic.return_value = 1
            gate.answer(question("collector.test"))
            gate.refuse("connection", "COLLECTOR.test")
            clock.monotonic.return_value = 59
            gate.answer(question("collector.test"))
            self.assertEqual(30, len(self.log))
            clock.monotonic.return_value = 60
            gate.answer(question("collector.test"))
            self.assertEqual("REFUSED name collector.test (not on the owner's list) 4x", self.log[-1])
            clock.monotonic.return_value = 61
            gate.refuse("connection", "collector.test")
            self.assertEqual(32, len(self.log))
            self.assertEqual("REFUSED 1 more name in the last minute", self.log[-1])

    async def test_different_names_share_one_limit_and_a_quiet_minute_still_gets_a_summary(self):
        gate = await self.gate()
        self.log.clear()
        with patch.object(us_gate, "time") as clock:
            clock.monotonic.return_value = 59
            for number in range(15):
                gate.answer(question(f"host{number}.test"))
            clock.monotonic.return_value = 61
            for number in range(15, 1040):  # more than the memory for individual names
                gate.refuse("connection", f"host{number}.test")
            self.assertEqual(30, len(self.log))
            self.assertIn("host29.test", self.log[-1])
            clock.monotonic.return_value = 119
            gate.answer(question("new.test"))
            self.assertIn("new.test", self.log[-1])
            clock.monotonic.return_value = 121
            with patch.object(asyncio, "sleep", side_effect=[None, asyncio.CancelledError]), self.assertRaises(asyncio.CancelledError):
                await gate.watch()
            self.assertEqual(32, len(self.log))
            self.assertEqual("REFUSED 1010 more names in the last minute", self.log[-1])
            for number in range(30):
                gate.answer(question(f"later{number}.test"))
            self.assertEqual(29, sum("later" in line for line in self.log))


if __name__ == "__main__":
    unittest.main()
