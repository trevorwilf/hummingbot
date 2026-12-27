
"""The only way from the Hummingbot API to Docker on the NAS. It runs there as root, outside every container.

    python3 -I -B hummingbot-docker-proxy.py settings.json

It lets the API see, create, start, stop and remove its own bots, and nothing else. A new bot gets only what is written
here, whatever the API asks for: an image whose id is in `local_images`, the network of the VPN container, its own folders, no
new privileges, and a log with a limit. Everything else is refused.

The stack without a VPN has one of its own. There, `vpn_name` and `network_service` name the container whose network leads nowhere
but to the gate, and `fixed_env` says which exchanges its bots know at all.
"""

import contextlib
import ctypes
import http.client
import http.server
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import socketserver
import sys
import tempfile
import threading
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit
import uuid

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
MANAGED_LABEL = "io.hummingbot.socket-policy.lease"
FULL_ID = re.compile(r"[0-9a-f]{64}")
NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}"  # the API adds 30 characters to the name that a bot is deployed under
BOT_NAME = re.compile(NAME)
IMAGE_REF = re.compile(r"(?:docker\.io/)?hummingbot/hummingbot(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}|@sha256:[0-9a-f]{64})?")
# The name that build_hummingbot_nonkyc.sh gives an image. A name alone allows nothing: the id has to be in `local_images`.
BUILT_IMAGE = re.compile(r"hummingbot-nonkyc:[0-9a-f]{12}")
TARGETS = {
    "/home/hummingbot/conf": ("instances", "{name}", "conf"),
    "/home/hummingbot/conf/connectors": ("instances", "{name}", "conf", "connectors"),
    "/home/hummingbot/conf/scripts": ("instances", "{name}", "conf", "scripts"),
    "/home/hummingbot/conf/controllers": ("instances", "{name}", "conf", "controllers"),
    "/home/hummingbot/data": ("instances", "{name}", "data"),
    "/home/hummingbot/logs": ("instances", "{name}", "logs"),
    "/home/hummingbot/scripts": ("scripts",),
    "/home/hummingbot/controllers": ("controllers",),
    "/home/hummingbot/certs": ("gateway-files", "certs"),
}
OWN_FOLDERS = {"/home/hummingbot/conf", "/home/hummingbot/data", "/home/hummingbot/logs"}  # no bot without these
CREATE_FIELDS = {
    "Hostname", "Domainname", "ExposedPorts", "User", "Tty", "OpenStdin", "StdinOnce",
    "AttachStdin", "AttachStdout", "AttachStderr", "Env", "Cmd", "Image", "Volumes",
    "NetworkDisabled", "Entrypoint", "WorkingDir", "HostConfig", "NetworkingConfig",
    "MacAddress", "Labels", "StopSignal", "Healthcheck", "StopTimeout", "Runtime",
}
CONTROL_FIELDS = {"Image", "Env", "Labels", "Volumes", "HostConfig", "Tty", "OpenStdin", "StopTimeout"}
ALLOWED_ENV = {"CONFIG_PASSWORD", "HEADLESS_MODE", "SCRIPT_CONFIG", "RESUMED_FROM_SCRIPT_CONFIG"}
# A single name, and all that the API allows. A script can be named without its ending.
CONFIG_FILE = {
    "SCRIPT_CONFIG": re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,254}"),
    "RESUMED_FROM_SCRIPT_CONFIG": re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,250}\.yml"),
}
NO_NEW_PRIVILEGES = (["no-new-privileges"], ["no-new-privileges:true"])
LONGEST_STOP = 60  # seconds; Engine waits 75 for an answer
LOCK = threading.RLock()
KERNEL = ctypes.CDLL(None, use_errno=True)
KERNEL.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_void_p]
KERNEL.umount2.argtypes = [ctypes.c_char_p, ctypes.c_int]
DIR_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
MS_BIND = 4096

class Refused(Exception):
    pass

def require(condition):
    if not condition:
        raise Refused()

def strict_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj

def atomic_json(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        temporary = Path(f.name)
        json.dump(value, f)
        f.flush()
        os.fsync(f.fileno())
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)

@contextlib.contextmanager
def directory_fd(path):
    require(path.is_absolute())
    fd = os.open("/", DIR_FLAGS)
    try:
        for piece in path.parts[1:]:
            require(piece not in (".", ".."))
            child = os.open(piece, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)

def bind_pinned(source, target):
    with directory_fd(source) as fd:
        source_fd = os.fsencode(f"/proc/self/fd/{fd}")
        if KERNEL.mount(source_fd, os.fsencode(target), None, MS_BIND, None):
            raise OSError(ctypes.get_errno(), "bind the verified bot directory")

def is_mount(path):
    # Broker-owned mountpoint names contain no whitespace or backslashes.
    with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
        return any(line.split()[4] == str(path) for line in mounts)

class Engine(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("docker", timeout=75)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/var/run/docker.sock")

def daemon(method, path, parameters=None, body=None):
    conn = Engine()
    try:
        if parameters:
            path += "?" + urlencode(parameters)
        fields = {"Connection": "close"}
        if body is not None:
            fields["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        conn.request(method, path, body=body, headers=fields)
        response = conn.getresponse()
        data = response.read(8 * 1024 * 1024 + 1)
        require(len(data) <= 8 * 1024 * 1024)
        return response.status, dict(response.headers), data
    finally:
        conn.close()

def obj(response):
    return json.loads(response[2]) if response[2] else {}

def json_response(code, value):
    return code, {"Content-Type": "application/json"}, json.dumps(value).encode()

class Policy:
    network_service, bot_service, fixed_env = "gluetun", "hummingbot-bot-", {}  # the stack with the VPN

    def __init__(self, cfg):
        self.bots = Path(cfg["bots"])
        self.aliases = Path(cfg["aliases"])
        self.state = Path(cfg["state"])
        self.project = cfg["project"]
        self.vpn_name = cfg["vpn_name"]
        self.api_name = cfg["api_name"]
        self.local_images = set(cfg["local_images"])
        self.legacy_container = cfg.get("legacy_container")
        self.network_service = cfg.get("network_service", self.network_service)
        self.bot_service = cfg.get("bot_service", self.bot_service)
        self.fixed_env = cfg.get("fixed_env", self.fixed_env)
        require(type(self.fixed_env) is dict and not set(self.fixed_env) & ALLOWED_ENV)
        self.socket = Path(cfg["socket"])
        for target in (self.aliases, self.state, self.socket.parent):
            with directory_fd(target) as handle:
                info = os.fstat(handle)
                require(info.st_uid == 0 and info.st_mode & 0o777 == 0o700)
        with directory_fd(self.bots):
            pass

    def inspect(self, prefix, name):
        require(BOT_NAME.fullmatch(name))
        result = daemon("GET", prefix + "/containers/" + name + "/json")
        if result[0] == 404:
            return None
        if result[0] != 200:
            # Not the same as no container: the API would go on from the data of a bot that still runs, and restore()
            # would give up the folders of one that has stopped.
            raise http.client.HTTPException("Docker did not say whether there is such a container")
        document = obj(result)
        require(FULL_ID.fullmatch(document.get("Id", "")))
        return document

    def image_ok(self, image):
        return image.get("Id") in self.local_images

    def image(self, prefix, reference):
        if isinstance(reference, str) and FULL_ID.fullmatch(reference):
            reference = "sha256:" + reference  # the docker package asks for the image of a container without the prefix
        require(isinstance(reference, str) and (
            IMAGE_REF.fullmatch(reference) or BUILT_IMAGE.fullmatch(reference) or reference in self.local_images))
        response = daemon("GET", prefix + "/images/" + quote(reference, safe="/:@") + "/json")
        require(response[0] == 200)
        image = obj(response)
        require(self.image_ok(image))
        require(re.fullmatch(r"sha256:[0-9a-f]{64}", image.get("Id", "")))
        return image

    def vpn(self, prefix):
        vpn = self.inspect(prefix, self.vpn_name)
        require(vpn and vpn["State"]["Running"] and vpn["State"].get("Health", {}).get("Status") == "healthy")
        labels = vpn["Config"].get("Labels") or {}
        require(labels.get(PROJECT_LABEL) == self.project and labels.get(SERVICE_LABEL) == self.network_service)
        return vpn["Id"]

    def scoped(self, c):
        labels = c.get("Config", {}).get("Labels") or c.get("Labels") or {}
        name = c.get("Name", "").removeprefix("/")
        if not name:
            names = c.get("Names") or []
            name = names[0].removeprefix("/") if len(names) == 1 else ""
        return bool(BOT_NAME.fullmatch(name) and labels.get(PROJECT_LABEL) == self.project
                    and labels.get(SERVICE_LABEL) == self.bot_service + name
                    and (c.get("Id") == self.legacy_container
                         or re.fullmatch(r"[0-9a-f]{32}", labels.get(MANAGED_LABEL, ""))))

    def mount_dir(self, lease, idx):
        require(re.fullmatch(r"[0-9a-f]{32}", lease))
        return self.aliases / lease / str(idx)

    def mounts(self, lease, bindings):
        target = self.aliases / lease
        target.mkdir(mode=0o700, exist_ok=True)
        for idx,(source,destination,mode) in enumerate(bindings):
            mount_point = self.mount_dir(lease, idx)
            mount_point.mkdir(mode=0o700, exist_ok=True)
            if not is_mount(mount_point):
                bind_pinned(Path(source), mount_point)

    def is_same_folder(self, source, mounted):
        with directory_fd(Path(source)) as own, directory_fd(Path(mounted)) as pinned:
            return os.path.samestat(os.fstat(own), os.fstat(pinned))

    def with_own_folders(self, c):
        """Docker names the mounts of this policy as the folders of a bot. The API knows the folders themselves, and only
        stops and archives a bot that runs on its own. Where that cannot be shown for all of them, because the record is
        gone or one folder was replaced, the answer stays as Docker gave it, and the API refuses. It would archive the
        folder that is there now, and not the one with the books of the bot."""
        lease = (c["Config"].get("Labels") or {}).get(MANAGED_LABEL)
        if not lease:
            return c
        try:
            entry = json.loads((self.state/(lease+".json")).read_bytes())
            if entry["name"] != c["Name"].removeprefix("/"):
                return c
            own = {str(self.mount_dir(lease, idx)): bind for idx, bind in enumerate(entry["binds"])}
            mounts = [mount for mount in c.get("Mounts") or [] if mount.get("Source") in own]
            if {mount["Source"] for mount in mounts} != set(own) or any(
                    mount.get("Destination") != own[mount["Source"]][1]
                    or not self.is_same_folder(own[mount["Source"]][0], mount["Source"]) for mount in mounts):
                return c
            for mount in mounts:
                mount["Source"] = own[mount["Source"]][0]
        except (OSError, ValueError, KeyError, TypeError, Refused):
            pass
        return c

    def discard(self, lease, bindings):
        for idx in reversed(range(len(bindings))):
            mount_point = self.mount_dir(lease, idx)
            if is_mount(mount_point) and KERNEL.umount2(os.fsencode(mount_point), 0):
                raise OSError(ctypes.get_errno(), "remove bot mount")
            if mount_point.exists():
                mount_point.rmdir()
        target = self.aliases / lease
        if target.exists():
            target.rmdir()
        (self.state / (lease+".json")).unlink(missing_ok=True)

    def restore(self):
        for f in self.state.glob("*.json"):
            if not re.fullmatch(r"[0-9a-f]{32}\.json",f.name):
                continue
            lease = f.stem
            entry = json.loads(f.read_bytes())
            c = self.inspect("", entry["name"])
            if not c or (c["Config"].get("Labels") or {}).get(MANAGED_LABEL) != lease:
                self.discard(lease, entry["binds"])
                continue
            try:
                self.mounts(lease, entry["binds"])
            except (OSError, Refused):
                # Its folder is gone. That must not take Docker away from all other bots. A start tries it again.
                print("The folders of a stopped bot could not be mounted:", entry["name"], file=sys.stderr, flush=True)

    def validate(self, prefix, parameters, spec):
        require(type(spec) is dict and not set(spec) - CREATE_FIELDS)
        require(set(parameters) == {"name"})
        name = parameters["name"]
        require(BOT_NAME.fullmatch(name) and name not in (self.api_name, self.vpn_name))
        for key in set(spec)-CONTROL_FIELDS:
            require(spec[key] is None or spec[key] is False)
        require(spec.get("Tty") is True and spec.get("OpenStdin") is True)
        user_labels = spec.get("Labels") or {}
        require(type(user_labels) is dict and set(user_labels) <= {PROJECT_LABEL,SERVICE_LABEL,"com.docker.compose.container-number","com.docker.compose.oneoff","autoheal"})
        require(user_labels.get(PROJECT_LABEL,self.project) == self.project)
        require(user_labels.get(SERVICE_LABEL,self.bot_service+name) == self.bot_service+name)
        host = spec["HostConfig"]
        require(type(host) is dict and set(host) <= {"NetworkMode", "Binds", "LogConfig", "SecurityOpt"})
        require(host.get("SecurityOpt") is None or host["SecurityOpt"] in NO_NEW_PRIVILEGES)
        vpn = self.vpn(prefix)
        require(host["NetworkMode"] in ("container:" + self.vpn_name, "container:" + vpn))
        stop_timeout = spec.get("StopTimeout")
        require(stop_timeout is None or (type(stop_timeout) is int and 1 <= stop_timeout <= LONGEST_STOP))
        image = self.image(prefix,spec["Image"])
        env = spec.get("Env",[])
        require(type(env) is list and all(type(v) is str and len(v)<=4096 and "=" in v for v in env))
        keys = [v.partition("=")[0] for v in env]
        require(len(set(keys))==len(keys) and set(keys)<=ALLOWED_ENV)
        for key, value in (v.split("=",1) for v in env):
            require(key not in CONFIG_FILE or CONFIG_FILE[key].fullmatch(value))
        bindings = []
        parsed = host.get("Binds")
        require(type(parsed) is list and 0 < len(parsed) <= len(TARGETS))
        for bind in parsed:
            require(type(bind) is str and len(bind)<=1024)
            fields=bind.split(":")
            require(len(fields)==3)
            source,destination,mode=fields
            path=TARGETS.get(destination)
            require(path is not None)
            calculated=self.bots.joinpath(*(x.replace("{name}",name) for x in path))
            require(source == str(calculated))
            require(mode == ("ro" if destination.endswith("/certs") else "rw"))
            require(all(b[1]!=destination for b in bindings))
            with directory_fd(calculated):
                pass
            bindings.append((source,destination,mode))
        require(OWN_FOLDERS <= {b[1] for b in bindings})
        volumes=spec.get("Volumes") or {}
        require(type(volumes) is dict and set(volumes)=={b[1] for b in bindings})
        require(all(v in ({},None) for v in volumes.values()))
        return name, image["Id"], vpn, env, bindings, stop_timeout

    def create(self,prefix,parameters,spec):
        name,img,vpn,env,bindings,stop_timeout=self.validate(prefix,parameters,spec)
        lease=uuid.uuid4().hex
        record=self.state/(lease+".json")
        atomic_json(record,{"name":name,"binds":bindings})
        try:
            self.mounts(lease,bindings)
            labels={PROJECT_LABEL:self.project,SERVICE_LABEL:self.bot_service+name,
                    "com.docker.compose.container-number":"1","com.docker.compose.oneoff":"false",
                    "autoheal":"true",MANAGED_LABEL:lease}
            controlled={
                "Image":img,"Env":env+[key+"="+value for key,value in self.fixed_env.items()],"Labels":labels,"Tty":True,"OpenStdin":True,
                "HostConfig":{
                    "NetworkMode":"container:"+vpn,
                    "Binds":[str(self.mount_dir(lease,i))+":"+b[1]+":"+b[2] for i,b in enumerate(bindings)],
                    "SecurityOpt":["no-new-privileges:true"],
                    "CapDrop":["NET_RAW"],  # raw packets would pass by the firewall of the VPN container
                    "LogConfig":{"Type":"json-file","Config":{"max-size":"10m","max-file":"5"}},
                    "RestartPolicy":{"Name":"no"},
                },
            }
            if stop_timeout is not None:
                controlled["StopTimeout"]=stop_timeout
            outcome=daemon("POST",prefix+"/containers/create",{"name":name},controlled)
        except (OSError,http.client.HTTPException):
            # A lost response can occur after Docker accepted the request.
            created=self.inspect(prefix,name)
            if not created or (created["Config"].get("Labels") or {}).get(MANAGED_LABEL)!=lease:
                self.discard(lease,bindings)
            raise
        if outcome[0]!=201:
            self.discard(lease,bindings)
        return outcome

    def route(self,method,prefix,path,parameters,body):
        if method in ("GET","HEAD") and path in ("/_ping","/version") and not parameters:
            return daemon(method,prefix+path)
        if method=="GET" and path=="/images/json":
            require(set(parameters)<={"all","filters","digests","only_ids"})
            require(parameters.get("only_ids","0") in ("0","false","False"))
            images=obj(daemon("GET",prefix+path,{"digests":"1"}))
            require(isinstance(images,list))
            return json_response(200,[im for im in images if self.image_ok(im)])
        if method=="GET" and path.startswith("/images/") and path.endswith("/json") and not parameters:
            return json_response(200,self.image(prefix,path[len("/images/"):-len("/json")]))
        if method=="GET" and path=="/containers/json":
            require(set(parameters)<={"all","filters","limit","size","trunc_cmd","latest"})
            require(parameters.get("size","0") in ("0","false","False"))
            filters=json.loads(parameters.get("filters","{}"))
            require(type(filters) is dict and set(filters)<={"name","label","status"})
            # Supplied labels cannot widen the trusted scope.
            filters["label"]=[PROJECT_LABEL+"="+self.project]
            values={k:parameters[k] for k in ("all","limit") if k in parameters}
            values["filters"]=json.dumps(filters)
            items=obj(daemon("GET",prefix+path,values))
            require(isinstance(items,list))
            return json_response(200,[c for c in items if self.scoped(c)])
        if method=="POST" and path=="/containers/create":
            with LOCK:
                return self.create(prefix,parameters,body)
        m=re.fullmatch(r"/containers/("+NAME+r")(?:/(json|start|stop))?",path)
        require(m)
        name,action=m.groups()
        require((method=="GET" and action=="json") or (method=="POST" and action in ("start","stop")) or (method=="DELETE" and action is None))
        c=self.inspect(prefix,name)
        if not c:
            return json_response(404,{"message":"Container unavailable"})
        container_id=c["Id"]
        if method=="GET" and action=="json" and c["Name"]=="/"+self.api_name:
            require(not parameters and c["Name"]=="/"+self.api_name)
            require((c["Config"].get("Labels") or {}).get(PROJECT_LABEL)==self.project)
            binds=[m for m in c["Mounts"] if m["Destination"]=="/hummingbot-api/bots" and m["Source"]==str(self.bots)]
            return json_response(200,{"Id":container_id,"Name":c["Name"],"Mounts":binds,
                                      "HostConfig":{"NetworkMode":c["HostConfig"]["NetworkMode"]}})
        if method=="GET" and action=="json" and c["Name"]=="/"+self.vpn_name:
            # The API looks whether the VPN runs and is healthy. It must not see the settings, which have the VPN's key.
            require(not parameters)
            state=c["State"]
            health=state.get("Health")
            return json_response(200,{
                "Id":container_id,"Name":c["Name"],
                "State":{"Status":state["Status"],"Running":state["Running"],
                         "Health":None if health is None else {"Status":health["Status"]}},
                "Config":{"Healthcheck":{"Test":((c["Config"].get("Healthcheck") or {}).get("Test") or ["NONE"])[:1]}}})
        require(self.scoped(c))
        if method=="GET" and action=="json":
            require(not parameters or set(parameters)=={"size"})
            return json_response(200,self.with_own_folders(c))
        if method=="POST" and action in ("start","stop"):
            require(body is None)
            with LOCK:
                if action=="start":
                    require(not parameters)
                    # Legacy bots must be recreated with a pinned mount before being started again.
                    require(c["Id"]!=self.legacy_container)
                    require(c.get("Image") in self.local_images)  # also an image that was allowed when it was created
                    vpn=self.vpn(prefix)
                    require(c["HostConfig"]["NetworkMode"]=="container:"+vpn)
                    require("no-new-privileges:true" in (c["HostConfig"].get("SecurityOpt") or []))
                    label=c["Config"]["Labels"][MANAGED_LABEL]
                    entry=json.loads((self.state/(label+".json")).read_bytes())
                    require(entry["name"]==c["Name"].removeprefix("/"))
                    self.mounts(label,entry["binds"])
                    # On other folders than its own now, the bot would go on with books that the API cannot archive.
                    require(all(self.is_same_folder(bind[0],self.mount_dir(label,idx)) for idx,bind in enumerate(entry["binds"])))
                else:
                    require(set(parameters)<={"t"})
                    require("t" not in parameters or bool(re.fullmatch(r"[0-9]{1,2}",parameters["t"])))
                return daemon(method,prefix+"/containers/"+container_id+"/"+action,parameters)
        if method=="DELETE" and action is None:
            require(set(parameters)<={"force","v","link"})
            require(parameters.get("v","0") in ("0","false","False") and parameters.get("link","0") in ("0","false","False"))
            require(parameters.get("force","0") in ("0","1","false","true","False","True"))
            with LOCK:
                response=daemon(method,prefix+"/containers/"+container_id,{"force":parameters.get("force","0")})
                lease=(c["Config"].get("Labels") or {}).get(MANAGED_LABEL)
                if response[0]==204 and lease:
                    entry=json.loads((self.state/(lease+".json")).read_bytes())
                    self.discard(lease,entry["binds"])
                return response
        raise Refused()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _format, *_values):
        return

    def send_result(self, result):
        code, headers, data = result
        self.send_response(code)
        self.send_header("Connection","close")
        for header,value in headers.items():
            if header.lower() in {"content-type","api-version","docker-experimental","ostype"}:
                self.send_header(header,value)
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        if self.command!="HEAD":
            self.wfile.write(data)

    def request_body(self):
        require(not self.headers.get("Transfer-Encoding") and not self.headers.get("Upgrade"))
        lengths=self.headers.get_all("Content-Length",[])
        require(len(lengths)<=1)
        value=lengths[0] if lengths else "0"
        require(re.fullmatch(r"[0-9]{1,6}",value))
        count=int(value)
        require(count<=256*1024)
        if not count:
            return None
        require(self.command=="POST")
        require(self.headers.get("Content-Type","").split(";",1)[0].strip().lower()=="application/json")
        data=self.rfile.read(count)
        require(len(data)==count)
        return json.loads(data,object_pairs_hook=strict_object)

    def execute(self):
        self.close_connection=True
        try:
            require(len(self.path)<=10000 and self.path.startswith("/") and not self.path.startswith("//"))
            url=urlsplit(self.path)
            require(not url.scheme and not url.netloc and not url.fragment)
            path=unquote(url.path,errors="strict")
            match=re.fullmatch(r"(/v1\.[0-9]{1,3})?(/[A-Za-z0-9_./:@-]{1,300})",path)
            require(match and not any(x in ("",".","..") for x in path.lstrip("/").split("/")))
            prefix,route=match.groups()
            parameters=parse_qsl(url.query,max_num_fields=12,strict_parsing=True)
            values=dict(parameters)
            require(len(values)==len(parameters) and all(len(value)<=8000 for value in values.values()))
            payload=self.request_body()
            require(payload is None or (self.command=="POST" and route=="/containers/create"))
            result=self.server.policy.route(self.command,prefix or "",route,values,payload)
        except Refused:
            result=json_response(403,{"message":"This Docker operation is outside the Hummingbot bot policy."})
        except (OSError,ValueError,KeyError,TypeError,http.client.HTTPException):
            result=json_response(502,{"message":"The Docker policy could not complete this request."})
        try:
            self.send_result(result)
        except (BrokenPipeError,ConnectionResetError):
            return

    do_GET=execute
    do_HEAD=execute
    do_POST=execute
    do_DELETE=execute
    do_PATCH=execute
    do_PUT=execute

class Server(socketserver.ThreadingMixIn,socketserver.UnixStreamServer):
    daemon_threads=True
    request_queue_size=32
    slots=threading.BoundedSemaphore(32)

    def __init__(self,policy):
        self.policy=policy
        super().__init__(str(policy.socket),Handler)

    def process_request(self,request,address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        request.settimeout(75)
        try:
            super().process_request(request,address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self,*args):
        try:
            super().process_request_thread(*args)
        finally:
            self.slots.release()

def main():
    os.umask(0o077)
    if len(sys.argv)!=2:
        raise RuntimeError("The root-owned Docker policy configuration is required.")
    cfg=Path(sys.argv[1])
    meta=cfg.stat()
    require(meta.st_uid==0 and meta.st_mode & 0o777==0o600)
    policy=Policy(json.loads(cfg.read_bytes()))
    policy.restore()
    if policy.socket.exists():
        import stat
        require(stat.S_ISSOCK(policy.socket.lstat().st_mode))
        policy.socket.unlink()
    with Server(policy) as server:
        policy.socket.chmod(0o600)
        server.serve_forever()

if __name__=="__main__":
    main()
