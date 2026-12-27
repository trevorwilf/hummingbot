
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import stat
import threading
from urllib.parse import parse_qsl, urlencode, urlsplit

ROLE = os.environ["HB_PROXY_ROLE"]
PROJECT = os.environ.get("HB_PROXY_PROJECT", "hummingbot_stack_1")
AUTOHEAL_LABEL = os.environ.get("HB_PROXY_AUTOHEAL_LABEL", "autoheal")
if ROLE not in ("dozzle", "autoheal"):
    raise ValueError("Unknown socket profile")
if not re.fullmatch(r"[\w.-]{1,100}", PROJECT) or not re.fullmatch(r"[\w.-]{1,100}", AUTOHEAL_LABEL):
    raise ValueError("Invalid container scope")
if ROLE == "autoheal" and AUTOHEAL_LABEL == "all":
    raise ValueError("Autoheal profile requires a specific label")

PROJECT_LABEL = "com.docker.compose.project"
UPSTREAM = "/run/engine.sock"
LISTENER = Path("/run/filtered/docker.sock")
METADATA_LIMIT = 8 * 1024 * 1024
ROUTE = re.compile(r"(/v1\.\d{1,3})?(/(?:[A-Za-z0-9_.-]+/?)+)")
CONTAINER = re.compile(r"/containers/([A-Za-z0-9][A-Za-z0-9_.-]{0,199})/([a-z]+)")
FULL_ID = re.compile(r"[0-9a-f]{64}")

class Engine(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("docker", timeout=40)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(UPSTREAM)

def engine_request(method, path, parameters=None):
    connection = Engine()
    try:
        if parameters:
            path += "?" + urlencode(parameters)
        connection.request(method, path, headers={"Connection": "close"})
        return connection, connection.getresponse()
    except BaseException:
        connection.close()
        raise

def read_json(path, parameters=None):
    connection, response = engine_request("GET", path, parameters)
    try:
        data = response.read(METADATA_LIMIT + 1)
        if len(data) > METADATA_LIMIT:
            raise ValueError("Oversized Docker response")
        return response.status, json.loads(data)
    finally:
        connection.close()

def choose(document, keys):
    return {key: document[key] for key in keys if key in document}

def metadata(container):
    result = choose(container, ("Id", "Name", "Created", "State", "Image", "RestartCount", "Platform", "NetworkSettings"))
    result["State"] = choose(container.get("State") or {}, ("Status", "Running", "Paused", "Restarting", "OOMKilled", "Dead", "Pid", "ExitCode", "StartedAt", "FinishedAt"))
    if "Health" in (container.get("State") or {}):
        result["State"]["Health"] = choose(container["State"]["Health"], ("Status", "FailingStreak"))
    result["Config"] = choose(container.get("Config") or {}, ("Image", "Hostname", "Tty", "Labels", "OpenStdin"))
    result["HostConfig"] = choose(container.get("HostConfig") or {}, ("NetworkMode", "Memory", "NanoCpus"))
    return result

class Proxy(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _format, *_args):
        return

    def answer(self, status, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def denied(self):
        self.answer(403, {"message": "Docker request is outside this service's policy"})

    def stream(self, method, path, params=None, reading_stream=False):
        connection, response = engine_request(method, path, params)
        try:
            self.send_response(response.status)
            self.send_header("Connection", "close")
            for header in ("Content-Type", "Api-Version", "Docker-Experimental", "Ostype", "Server"):
                value = response.getheader(header)
                if value:
                    self.send_header(header, value)
            length = response.getheader("Content-Length")
            if length:
                self.send_header("Content-Length", length)
            self.end_headers()
            if method != "HEAD":
                if reading_stream and connection.sock is not None:
                    connection.sock.settimeout(900)
                while block := response.read1(65536):
                    self.wfile.write(block)
        finally:
            response.close()
            connection.close()

    def do_GET(self):
        self.dispatch()

    do_HEAD = do_GET
    do_POST = do_GET
    do_PUT = do_GET
    do_PATCH = do_GET
    do_DELETE = do_GET

    def dispatch(self):
        self.close_connection = True
        try:
            if self.headers.get("Transfer-Encoding") or self.headers.get("Upgrade"):
                return self.denied()
            if self.headers.get_all("Content-Length", []) not in ([], ["0"]):
                return self.denied()
            target = urlsplit(self.path)
            parts = ROUTE.fullmatch(target.path)
            if not parts or target.scheme or target.netloc or target.fragment:
                return self.denied()
            prefix, path = parts.groups()
            prefix = prefix or ""
            query = parse_qsl(target.query, max_num_fields=16, strict_parsing=True)
            params = dict(query)
            if len(query) != len(params) or any(len(value) > 4096 for value in params.values()):
                return self.denied()
            self.route(prefix, path, params)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (OSError, ValueError, http.client.HTTPException):
            # A failure must not fall back to the unrestricted socket.
            try:
                self.answer(502, {"message": "Docker proxy could not complete the request"})
            except OSError:
                return

    def route(self, prefix, path, params):
        method = self.command
        labels = [f"{PROJECT_LABEL}={PROJECT}"]
        if ROLE == "autoheal":
            labels.append(f"{AUTOHEAL_LABEL}=true")

        if method in ("GET", "HEAD") and path == "/_ping" and not params:
            return self.stream(method, prefix + path)
        if ROLE == "dozzle" and method == "GET" and path == "/version" and not params:
            return self.stream(method, prefix + path)
        if ROLE == "dozzle" and method == "GET" and path == "/info" and not params:
            status, document = read_json(prefix + path)
            return self.answer(status, choose(document, ("ID", "Name", "ServerVersion", "OSType", "OperatingSystem", "Architecture", "NCPU", "MemTotal", "Containers", "ContainersRunning", "ContainersStopped", "ContainersPaused", "Images", "Swarm")))
        if method == "GET" and path == "/containers/json":
            if set(params) - {"all", "filters", "limit"}:
                return self.denied()
            filters = {"label": labels}
            if ROLE == "autoheal":
                filters.update({"health": ["unhealthy"], "status": ["running"]})
            upstream = {key: params[key] for key in ("all", "limit") if key in params}
            upstream["filters"] = json.dumps(filters)
            status, items = read_json(prefix + path, upstream)
            if status != 200 or not isinstance(items, list):
                return self.answer(502, {"message": "Could not list scoped containers"})
            visible = [c for c in items if self.in_scope(c.get("Labels") or {})]
            return self.answer(200, [choose(c, ("Id", "Names", "Image", "ImageID", "Created", "Ports", "Labels", "State", "Status", "HostConfig", "NetworkSettings")) for c in visible])
        if ROLE == "dozzle" and method == "GET" and path == "/events":
            if set(params) - {"filters", "since", "until"}:
                return self.denied()
            params["filters"] = json.dumps({"type": ["container"], "label": labels})
            return self.stream(method, prefix + path, params, reading_stream=True)

        parts = CONTAINER.fullmatch(path)
        if not parts:
            return self.denied()
        name, action = parts.groups()
        permitted = (ROLE == "dozzle" and method == "GET" and action in ("json", "logs", "stats"))
        permitted |= (ROLE == "autoheal" and method == "POST" and action == "restart")
        if not permitted:
            return self.denied()
        status, container = read_json(prefix + "/containers/" + name + "/json")
        if status != 200 or not self.in_scope((container.get("Config") or {}).get("Labels") or {}):
            return self.denied()
        container_id = container.get("Id", "")
        if not FULL_ID.fullmatch(container_id):
            return self.denied()
        if action == "json":
            if params:
                return self.denied()
            return self.answer(200, metadata(container))
        if action == "restart":
            if set(params) - {"t"} or not re.fullmatch(r"\d{1,3}", params.get("t", "10")):
                return self.denied()
            if int(params.get("t", "10")) > 120:
                return self.denied()
            state = container.get("State") or {}
            if not state.get("Running") or (state.get("Health") or {}).get("Status") != "unhealthy":
                return self.answer(409, {"message": "Container is no longer running unhealthy"})
        if action == "logs" and set(params) - {"follow", "stdout", "stderr", "since", "until", "timestamps", "tail"}:
            return self.denied()
        if action == "stats" and set(params) - {"stream", "one-shot"}:
            return self.denied()
        return self.stream(method, prefix + "/containers/" + container_id + "/" + action, params, reading_stream=action in ("logs", "stats"))

    def in_scope(self, labels):
        if labels.get(PROJECT_LABEL) != PROJECT:
            return False
        return ROLE != "autoheal" or labels.get(AUTOHEAL_LABEL) == "true"

class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 64
    slots = threading.BoundedSemaphore(128)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        request.settimeout(30)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, *args):
        try:
            super().process_request_thread(*args)
        finally:
            self.slots.release()

if __name__ == "__main__":
    if LISTENER.exists():
        if not stat.S_ISSOCK(LISTENER.lstat().st_mode):
            raise RuntimeError("Refusing to replace an unexpected file")
        LISTENER.unlink()
    os.umask(0o077)
    with Server(str(LISTENER), Proxy) as server:
        LISTENER.chmod(0o600)
        server.serve_forever()
