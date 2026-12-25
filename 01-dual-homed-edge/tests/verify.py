#!/usr/bin/env python3
"""Checks the running lab: control plane, routing policy, reachability and failover."""
import json
import os
import re
import subprocess
import sys
import time

ENV = {**os.environ, "DOCKER_HOST": "unix:///var/run/docker.sock"}
SERVER = "203.0.113.10"
failures = 0


def run(node, *cmd):
    return subprocess.run(["docker", "exec", f"clab-edge-{node}", *cmd],
                          capture_output=True, text=True, env=ENV).stdout


def show(node, command):
    try:
        return json.loads(run(node, "vtysh", "-c", f"show {command} json"))
    except json.JSONDecodeError:
        return {}


def check(name, test, timeout=60):
    """Poll until test() is true, so convergence delays don't cause false failures."""
    global failures
    start = time.time()
    while True:
        try:
            ok = test()
        except (KeyError, IndexError, TypeError):
            ok = False
        if ok or time.time() - start > timeout:
            break
        time.sleep(1)
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}")


def ospf_full(node):
    nbrs = show(node, "ip ospf neighbor")["neighbors"]
    states = [e.get("nbrState", e.get("state", "")) for v in nbrs.values() for e in v]
    return sum(s.startswith("Full") for s in states)


def bgp_up(node):
    peers = show(node, "bgp ipv4 unicast summary")["peers"]
    return len(peers) == 2 and all(p["state"] == "Established" for p in peers.values())


def advertised(node, peer):
    out = show(node, f"bgp ipv4 unicast neighbors {peer} advertised-routes")
    return set(out["advertisedRoutes"])


def inet_first_as():
    paths = show("inet", "bgp ipv4 unicast 203.0.113.0/24")["paths"]
    best = next(p for p in paths if p.get("bestpath", {}).get("overall"))
    return best["aspath"]["segments"][0]["list"][0]


def core_next_hops():
    route = show("core", "ip route 0.0.0.0/0")["0.0.0.0/0"][0]
    return {h["ip"] for h in route["nexthops"] if h.get("fib")}


def ping_ok():
    return " 0% packet loss" in run("client", "ping", "-c", "3", "-i", "0.2", "-W", "1", SERVER)


def outage_during(break_cmd, fix_cmd, limit, node="isp1"):
    """Ping every 100 ms through a failure and report how long traffic was lost."""
    global failures
    ping = subprocess.Popen(["docker", "exec", "clab-edge-client", "ping", "-i", "0.1", "-c", "150",
                             "-W", "1", SERVER], stdout=subprocess.PIPE, text=True, env=ENV)
    time.sleep(3)
    run(node, *break_cmd)
    out = ping.communicate()[0]
    seqs = [int(s) for s in re.findall(r"icmp_seq=(\d+)", out)]
    gaps = [b - a - 1 for a, b in zip([0] + seqs, seqs + [151])]
    seconds = max(gaps) * 0.1
    ok = seconds <= limit
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  outage about {seconds:.1f}s (limit {limit}s)")
    check("traffic now enters via ISP2", lambda: inet_first_as() == 65002, 10)
    run(node, *fix_cmd)
    check("recovers to ISP1 after repair", lambda: inet_first_as() == 65001 and ping_ok(), 180)


print("-- control plane")
for n in ("core", "edge1", "edge2"):
    check(f"{n}: 2 OSPF neighbours Full", lambda n=n: ospf_full(n) == 2, 90)
for n in ("edge1", "edge2"):
    check(f"{n}: eBGP and iBGP established", lambda n=n: bgp_up(n), 90)

print("-- policy")
check("edge1 sends ISP1 only our prefix (no transit)", lambda: advertised("edge1", "100.64.1.0") == {"203.0.113.0/24"})
check("edge2 sends ISP2 only our prefix (no transit)", lambda: advertised("edge2", "100.64.2.0") == {"203.0.113.0/24"})
check("inbound traffic prefers ISP1", lambda: inet_first_as() == 65001)
check("outbound traffic prefers edge1", lambda: core_next_hops() == {"10.0.1.0"})
check("client reaches server", ping_ok)

print("-- failover: ISP1 link goes down")
outage_during(["ip", "link", "set", "eth1", "down"], ["ip", "link", "set", "eth1", "up"], 5)

print("-- failover: ISP1 stops delivering packets, link stays up (BFD has to catch it)")
outage_during(["tc", "qdisc", "add", "dev", "eth1", "root", "netem", "loss", "100%"],
              ["tc", "qdisc", "del", "dev", "eth1", "root"], 5)

print("-- failover: edge1 loses all its links")
links = "for i in eth1 eth2 eth3; do ip link set $i {}; done"
outage_during(["sh", "-c", links.format("down")], ["sh", "-c", links.format("up")], 5, node="edge1")

print(f"\n{failures} failure(s)")
sys.exit(1 if failures else 0)
