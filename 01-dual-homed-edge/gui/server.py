#!/usr/bin/env python3
"""Web view of the running lab. Serves on localhost only."""
import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("PORT", 8080))
ENV = {**os.environ, "DOCKER_HOST": "unix:///var/run/docker.sock"}
PAGE = Path(__file__).with_name("index.html")
CLIENT_IP, SERVER_IP = "198.51.100.10", "203.0.113.10"
ROUTERS = ["inet", "isp1", "isp2", "edge1", "edge2", "core"]
NODES = ROUTERS + ["client", "server"]

# same order as topology.clab.yml
LINKS = [
    ("edge1", "eth1", "core", "eth1"),
    ("edge2", "eth1", "core", "eth2"),
    ("edge1", "eth2", "edge2", "eth2"),
    ("edge1", "eth3", "isp1", "eth1"),
    ("edge2", "eth3", "isp2", "eth1"),
    ("isp1", "eth2", "inet", "eth1"),
    ("isp2", "eth2", "inet", "eth2"),
    ("inet", "eth3", "client", "eth1"),
    ("core", "eth3", "server", "eth1"),
]
# Host links are left out: taking one down also drops the host's static route.
BREAKABLE = range(7)

probes = deque(maxlen=300)
state = {}


def run(node, script):
    try:
        return subprocess.run(["docker", "exec", f"clab-edge-{node}", "sh", "-c", script],
                              capture_output=True, text=True, env=ENV, timeout=10).stdout
    except subprocess.TimeoutExpired:
        return ""


def parse(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}


def collect(node):
    script = [
        "echo @@links; for i in /sys/class/net/eth*; do echo ${i##*/} $(cat $i/operstate); done",
        "echo @@qdisc; tc qdisc show",
        f"echo @@to_server; ip -j route get {SERVER_IP}",
        f"echo @@to_client; ip -j route get {CLIENT_IP}",
    ]
    if node in ROUTERS:
        script.append("echo @@bgp; vtysh -c 'show bgp ipv4 unicast summary json'")
        script.append("echo @@ospf; vtysh -c 'show ip ospf neighbor json'")
    parts = re.split(r"^@@(\w+)\n", run(node, "; ".join(script)), flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def walk(data, start, goal, key):
    """Follow each node's routing table from start to goal."""
    path, node = [], start
    while node != goal and len(path) < len(NODES):
        route = parse(data[node].get(key, ""))
        dev = route[0].get("dev") if route else None
        for i, (a, a_if, b, b_if) in enumerate(LINKS):
            if (node, dev) in ((a, a_if), (b, b_if)):
                path.append({"link": i, "from": node})
                node = b if node == a else a
                break
        else:
            break
    return {"hops": path, "complete": node == goal}


def snapshot():
    with ThreadPoolExecutor(len(NODES)) as pool:
        data = dict(zip(NODES, pool.map(collect, NODES)))

    up = {n: dict(line.split() for line in d.get("links", "").splitlines()) for n, d in data.items()}
    lossy = {n: set(re.findall(r"netem \S+ dev (\w+)", d.get("qdisc", ""))) for n, d in data.items()}
    links = []
    for i, (a, a_if, b, b_if) in enumerate(LINKS):
        if up[a].get(a_if) != "up" or up[b].get(b_if) != "up":
            status = "down"
        elif a_if in lossy[a] or b_if in lossy[b]:
            status = "loss"
        else:
            status = "up"
        links.append({"a": a, "a_if": a_if, "b": b, "b_if": b_if,
                      "status": status, "breakable": i in BREAKABLE})

    bgp = {n: parse(data[n].get("bgp", "")).get("peers", {}) for n in ROUTERS}
    ospf = {}
    for n in ROUTERS:
        for entries in parse(data[n].get("ospf", "")).get("neighbors", {}).values():
            for e in entries:
                ifname = e.get("ifaceName", "").split(":")[0]
                ospf[f"{n}:{ifname}"] = e.get("nbrState", "").split("/")[0]

    return {
        "links": links,
        "bgp": {
            "edge1-isp1": bgp["edge1"].get("100.64.1.0", {}).get("state"),
            "edge2-isp2": bgp["edge2"].get("100.64.2.0", {}).get("state"),
            "isp1-inet": bgp["isp1"].get("100.64.10.1", {}).get("state"),
            "isp2-inet": bgp["isp2"].get("100.64.20.1", {}).get("state"),
            "edge1-edge2": bgp["edge1"].get("10.0.0.2", {}).get("state"),
        },
        "ospf": ospf,
        "forward": walk(data, "client", "server", "to_server"),
        "back": walk(data, "server", "client", "to_client"),
        "running": all(d.get("links") for d in data.values()),
    }


def poll():
    global state
    while True:
        try:
            state = snapshot()
        except Exception as error:
            state = {"running": False, "error": str(error)}
        time.sleep(1)


def ping():
    """Ping the server from the client five times a second and keep the last minute."""
    while True:
        # -c makes the ping inside the container exit by itself if this server is stopped
        proc = subprocess.Popen(["docker", "exec", "clab-edge-client", "ping", "-n", "-O", "-i", "0.2",
                                 "-c", "300", SERVER_IP],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=ENV)
        seen = set()
        for line in proc.stdout:
            match = re.search(r"icmp_seq=(\d+)", line)
            if match and match[1] not in seen:
                seen.add(match[1])
                probes.append((time.time(), " ttl=" in line))
        proc.wait()
        time.sleep(0.5)


def break_link(i, kind):
    a, a_if, b, b_if = LINKS[i]
    if kind == "down":
        run(a, f"ip link set {a_if} down")
    elif kind == "loss":
        run(a, f"tc qdisc replace dev {a_if} root netem loss 100%")
        run(b, f"tc qdisc replace dev {b_if} root netem loss 100%")
    elif kind == "restore":
        for node, dev in ((a, a_if), (b, b_if)):
            run(node, f"ip link set {dev} up; tc qdisc del dev {dev} root 2>/dev/null")


def scenario(name):
    if name == "isp1-down":
        run("isp1", "ip link set eth1 down")
    elif name == "isp1-silent":
        run("isp1", "tc qdisc replace dev eth1 root netem loss 100%")
    elif name == "edge1-down":
        run("edge1", "for i in eth1 eth2 eth3; do ip link set $i down; done")
    elif name == "restore":
        for i in BREAKABLE:
            break_link(i, "restore")


def router_tables(name):
    commands = ["show ip route"]
    if name != "core":
        commands += ["show bgp ipv4 unicast summary", "show bgp ipv4 unicast"]
    if name in ("core", "edge1", "edge2"):
        commands += ["show ip ospf neighbor"]
    return "\n".join(f"{name}# {c}\n" + run(name, f"vtysh -c '{c}'") for c in commands)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, kind="application/json", code=200):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def local(self):
        # stops other web pages from reaching this server through your browser
        hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (
            origin is None or origin.removeprefix("http://") in hosts)

    def do_GET(self):
        if not self.local():
            return self.reply("forbidden", "text/plain", 403)
        if self.path == "/":
            self.reply(PAGE.read_text(), "text/html")
        elif self.path == "/api/state":
            now = time.time()
            recent = [(round(now - t, 1), ok) for t, ok in list(probes) if now - t <= 60]
            self.reply(json.dumps({**state, "probes": recent}))
        elif self.path.startswith("/api/router/") and self.path.rsplit("/", 1)[1] in ROUTERS:
            self.reply(router_tables(self.path.rsplit("/", 1)[1]), "text/plain")
        else:
            self.reply("not found", "text/plain", 404)

    def do_POST(self):
        if not self.local() or self.headers.get("Content-Type") != "application/json":
            return self.reply("forbidden", "text/plain", 403)
        body = parse(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        if self.path == "/api/link" and body.get("link") in BREAKABLE:
            break_link(body["link"], body.get("action"))
        elif self.path == "/api/scenario":
            scenario(body.get("name"))
        else:
            return self.reply("bad request", "text/plain", 400)
        self.reply("{}")


if __name__ == "__main__":
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as error:
        raise SystemExit(f"Cannot listen on port {PORT}: {error.strerror}. "
                         f"Try PORT={PORT + 1} ./lab gui 01-dual-homed-edge")
    threading.Thread(target=poll, daemon=True).start()
    threading.Thread(target=ping, daemon=True).start()
    print(f"http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
