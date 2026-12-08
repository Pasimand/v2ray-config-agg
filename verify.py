#!/usr/bin/env python3
"""Verify the configs in config.txt by actually routing traffic through them.

Every candidate URI is converted into an xray outbound and loaded into one
xray process that exposes a socks inbound per config. A real HTTP request is
then sent through each inbound; only configs that answer are written to
verified.txt, fastest first.

Usage:
    python verify.py                      # verify everything, write verified.txt
    python verify.py --limit 300          # sample only, for a quick check
    python verify.py --dry-run            # do not write verified.txt
    XRAY_BIN=/usr/local/bin/xray python verify.py
"""
import argparse
import base64
import binascii
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from urllib.parse import parse_qs, unquote

CONFIG_FILE = "config.txt"
OUTPUT_FILE = "verified.txt"
XRAY_LINUX_64_URL = (
    "https://github.com/XTLS/Xray-core/releases/download/" "v25.12.8/Xray-linux-64.zip"
)
CONFIG_RE = re.compile(r"(?:vless|vmess|ss|trojan)://[^\s<>\"']+", re.IGNORECASE)
# Ciphers xray still implements; anything else makes it refuse the whole config.
SUPPORTED_SS_METHODS = {
    "aes-128-gcm",
    "aes-256-gcm",
    "chacha20-poly1305",
    "chacha20-ietf-poly1305",
    "xchacha20-poly1305",
    "2022-blake3-aes-128-gcm",
    "2022-blake3-aes-256-gcm",
    "2022-blake3-chacha20-poly1305",
    "none",
    "plain",
}
# Small endpoints that return 204 with no body.
TEST_TARGETS = [
    ("cp.cloudflare.com", "/generate_204"),
    ("www.gstatic.com", "/generate_204"),
]


def log(message):
    print(message, flush=True)


def find_xray(explicit=None):
    candidates = [
        explicit,
        os.environ.get("XRAY_BIN"),
        os.path.join("xray-bin", "xray"),
        shutil.which("xray"),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    sys.exit(
        "xray binary not found; set XRAY_BIN or put it at ./xray-bin/xray "
        f"(download: {XRAY_LINUX_64_URL})"
    )


def b64decode_text(data):
    data = data.strip().replace("-", "+").replace("_", "/")
    data += "=" * (-len(data) % 4)
    try:
        return base64.b64decode(data, validate=False).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


def split_host_port(value):
    if value.startswith("["):
        host, _, port = value[1:].partition("]:")
        return host, int(port)
    host, _, port = value.rpartition(":")
    return host, int(port)


def is_private(host):
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved


def stream_settings(network, security, params):
    stream = {"network": network, "security": security}
    if security == "tls":
        tls = {
            "allowInsecure": True,
            "serverName": params.get("sni") or params.get("host") or "",
        }
        if params.get("fp"):
            tls["fingerprint"] = params["fp"]
        if params.get("alpn"):
            tls["alpn"] = params["alpn"].split(",")
        stream["tlsSettings"] = tls
    elif security == "reality":
        stream["realitySettings"] = {
            "serverName": params.get("sni", ""),
            "publicKey": params.get("pbk", ""),
            "shortId": params.get("sid", ""),
            "fingerprint": params.get("fp", "chrome"),
            "spiderX": params.get("spx", ""),
        }
    if network == "ws":
        ws = {"path": params.get("path") or "/"}
        host = params.get("host") or params.get("sni")
        if host:
            ws["headers"] = {"Host": host}
        stream["wsSettings"] = ws
    elif network == "grpc":
        stream["grpcSettings"] = {
            "serviceName": params.get("serviceName") or params.get("path", "")
        }
    elif network == "httpupgrade":
        stream["httpupgradeSettings"] = {
            "path": params.get("path") or "/",
            "host": params.get("host", ""),
        }
    elif network == "xhttp":
        xhttp = {"path": params.get("path") or "/"}
        if params.get("mode"):
            xhttp["mode"] = params["mode"]
        stream["xhttpSettings"] = xhttp
    elif network == "h2":
        stream["httpSettings"] = {"path": params.get("path") or "/"}
    return stream


def outbound_for(uri):
    """Convert a share URI into (xray outbound dict, host, port), or None."""
    scheme, _, rest = uri.partition("://")
    scheme = scheme.lower()
    try:
        if scheme == "vmess":
            data = json.loads(b64decode_text(rest.split("#", 1)[0]))
            host, port = data["add"], int(data["port"])
            params = {
                "sni": data.get("sni") or data.get("host", ""),
                "host": data.get("host", ""),
                "path": data.get("path", ""),
                "alpn": data.get("alpn", ""),
                "fp": data.get("fp", ""),
            }
            if not data.get("id"):
                return None
            users = [
                {
                    "id": data["id"],
                    "alterId": int(data.get("aid", 0) or 0),
                    "security": "auto",
                }
            ]
            security = "tls" if str(data.get("tls", "")).lower() == "tls" else "none"
            return (
                {
                    "protocol": "vmess",
                    "settings": {"vnext": [{"address": host, "port": port, "users": users}]},
                    "streamSettings": stream_settings(data.get("net", "tcp"), security, params),
                },
                host,
                port,
            )

        parts = rest.split("#", 1)[0]
        conn, _, query = parts.partition("?")
        params = {key: values[0] for key, values in parse_qs(query).items()}
        if params.get("path"):
            params["path"] = unquote(params["path"])

        if scheme == "vless":
            uuid, _, hostport = conn.partition("@")
            host, port = split_host_port(hostport)
            security = params.get("security", "none").lower()
            # Current xray refuses unencrypted VLESS to a public endpoint.
            if security == "none" and not is_private(host):
                return None
            if not uuid:
                return None
            users = [{"id": uuid, "encryption": "none"}]
            if params.get("flow"):
                users[0]["flow"] = params["flow"]
            return (
                {
                    "protocol": "vless",
                    "settings": {"vnext": [{"address": host, "port": port, "users": users}]},
                    "streamSettings": stream_settings(params.get("type", "tcp"), security, params),
                },
                host,
                port,
            )

        if scheme == "trojan":
            password, _, hostport = conn.partition("@")
            host, port = split_host_port(hostport)
            if not password:
                return None
            return (
                {
                    "protocol": "trojan",
                    "settings": {
                        "servers": [{"address": host, "port": port, "password": password}]
                    },
                    "streamSettings": stream_settings(
                        params.get("type", "tcp"), params.get("security", "tls"), params
                    ),
                },
                host,
                port,
            )

        if scheme == "ss":
            conn = unquote(conn)
            if "@" in conn:
                userinfo, _, hostport = conn.rpartition("@")
                if ":" not in userinfo:
                    userinfo = b64decode_text(userinfo)
            else:
                userinfo, _, hostport = b64decode_text(conn).rpartition("@")
            method, _, password = userinfo.partition(":")
            if not method or not password or method not in SUPPORTED_SS_METHODS:
                return None
            host, port = split_host_port(hostport)
            return (
                {
                    "protocol": "shadowsocks",
                    "settings": {
                        "servers": [
                            {"address": host, "port": port, "method": method, "password": password}
                        ]
                    },
                },
                host,
                port,
            )
    except (KeyError, ValueError, TypeError, IndexError):
        return None
    return None


def load_candidates(path, limit=None):
    seen, nodes, rejected = set(), [], 0
    with open(path, encoding="utf-8") as file:
        for line in file:
            match = CONFIG_RE.search(line)
            if not match:
                continue
            uri = match.group(0)
            if uri in seen:
                continue
            seen.add(uri)
            if limit and len(nodes) >= limit:
                continue
            parsed = outbound_for(uri)
            if parsed is None:
                rejected += 1
                continue
            nodes.append((uri, *parsed))
    return nodes, rejected, len(seen)


def tcp_ping(host, port, timeout):
    try:
        start = time.time()
        with socket.create_connection((host, int(port)), timeout=timeout):
            return int((time.time() - start) * 1000)
    except OSError:
        return -1


def socks_probe(port, username, timeout):
    """GET a 204 endpoint through one socks user; return latency ms or -1."""
    for host, path in TEST_TARGETS:
        try:
            start = time.time()
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                sock.sendall(b"\x05\x02\x00\x02")
                if len(sock.recv(2)) != 2:
                    return -1
                sock.sendall(
                    b"\x01"
                    + bytes([len(username)])
                    + username.encode()
                    + b"\x01"
                    + b"p"
                )
                if len(sock.recv(2)) != 2:
                    return -1
                sock.sendall(
                    b"\x05\x01\x00\x03" + bytes([len(host)]) + host.encode() + b"\x00\x50"
                )
                reply = sock.recv(10)
                if len(reply) < 2 or reply[1] != 0:
                    continue
                sock.sendall(
                    f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
                )
                head = sock.recv(64)
                if b" 204" in head or b" 200" in head:
                    return int((time.time() - start) * 1000)
        except OSError:
            continue
    return -1


def user_name(index):
    return f"c{index}"


def write_batch_config(nodes, port, path):
    """One socks inbound, one authenticated user per config, routed by user.

    A single inbound keeps xray startup flat (one listener instead of N) and
    avoids binding a port per config.
    """
    accounts, outbounds, rules = [], [], []
    for index, (_uri, outbound, _host, _port) in enumerate(nodes):
        user, out_tag = user_name(index), f"out-{index}"
        accounts.append({"user": user, "pass": "p"})
        outbounds.append(dict(outbound, tag=out_tag))
        rules.append({"type": "field", "user": [user], "outboundTag": out_tag})
    outbounds.append({"protocol": "freedom", "tag": "direct"})
    document = {
        "log": {"loglevel": "none"},
        "inbounds": [
            {
                "port": port,
                "protocol": "socks",
                "tag": "in-0",
                "settings": {"auth": "password", "accounts": accounts, "udp": False},
            }
        ],
        "outbounds": outbounds,
        "routing": {"rules": rules},
    }
    with open(path, "w", encoding="utf-8") as file:
        json.dump(document, file)
    return path


def xray_accepts(binary, config_path):
    """xray -test parses and validates every outbound without opening sockets."""
    try:
        result = subprocess.run(
            [binary, "run", "-test", "-c", config_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
    except subprocess.SubprocessError:
        return False
    return result.returncode == 0


def wait_for_port(port, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def drop_unloadable(binary, nodes, port, workdir, tag=""):
    """Keep only nodes xray can load, found with -test probes (no sockets opened).

    One unloadable outbound (say a retired shadowsocks cipher) makes xray
    reject an entire batch, so filter them out once instead of paying for a
    process spawn per split during the real run.
    """
    if not nodes:
        return []
    path = os.path.join(workdir, f"check-{tag or 'all'}.json")
    write_batch_config(nodes, port, path)
    ok = xray_accepts(binary, path)
    try:
        os.remove(path)
    except OSError:
        pass
    if ok:
        return nodes
    if len(nodes) == 1:
        return []
    middle = len(nodes) // 2
    return drop_unloadable(binary, nodes[:middle], port, workdir, tag + "a") + drop_unloadable(
        binary, nodes[middle:], port, workdir, tag + "b"
    )


def verify_batch(binary, nodes, port, workdir, tag, opts):
    """Return {uri: latency_ms} for one batch; split a batch only when xray can't use it."""
    config_path = os.path.join(workdir, f"batch-{tag}.json")
    write_batch_config(nodes, port, config_path)

    def split():
        if len(nodes) == 1:
            return {}
        middle = len(nodes) // 2
        return {
            **verify_batch(binary, nodes[:middle], port, workdir, tag + "a", opts),
            **verify_batch(binary, nodes[middle:], port, workdir, tag + "b", opts),
        }

    if not xray_accepts(binary, config_path):
        os.remove(config_path)
        return split()

    process = subprocess.Popen(
        [binary, "run", "-c", config_path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if not wait_for_port(port, timeout=10):
            log(f"batch {tag}: xray refused to start or listen, splitting")
            return split()
        with ThreadPoolExecutor(max_workers=opts.workers) as pool:
            users = [user_name(index) for index in range(len(nodes))]
            latencies = list(
                pool.map(lambda user: socks_probe(port, user, opts.timeout), users)
            )
        return {node[0]: latency for node, latency in zip(nodes, latencies)}
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        try:
            os.remove(config_path)
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=CONFIG_FILE)
    parser.add_argument("--output", default=OUTPUT_FILE)
    parser.add_argument("--xray", default=None, help="path to the xray binary")
    parser.add_argument("--limit", type=int, default=0, help="only test the first N configs")
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--workers", type=int, default=128)
    parser.add_argument("--timeout", type=float, default=6.0)
    parser.add_argument("--tcp-timeout", type=float, default=2.0)
    parser.add_argument("--max-minutes", type=float, default=40.0)
    parser.add_argument("--port", type=int, default=20000)
    parser.add_argument("--dry-run", action="store_true")
    opts = parser.parse_args()

    binary = find_xray(opts.xray)
    log(f"xray: {binary}")

    started = time.time()
    nodes, rejected, total = load_candidates(opts.config, opts.limit or None)
    log(f"{total} unique configs, {len(nodes)} convertible to xray outbounds, {rejected} skipped")

    with ThreadPoolExecutor(max_workers=256) as pool:
        pings = list(pool.map(lambda n: tcp_ping(n[2], n[3], opts.tcp_timeout), nodes))
    reachable = [(node, ping) for node, ping in zip(nodes, pings) if ping >= 0]
    log(
        f"tcp pre-filter: {len(reachable)}/{len(nodes)} endpoints reachable "
        f"in {time.time() - started:.1f}s"
    )

    results, budget_hit = {}, False
    workdir = tempfile.mkdtemp(prefix="verify-")
    loadable = drop_unloadable(binary, [node for node, _ in reachable], opts.port, workdir)
    log(f"xray can load {len(loadable)}/{len(reachable)} reachable configs")
    keep = {node[0] for node in loadable}
    reachable = [(node, ping) for node, ping in reachable if node[0] in keep]
    phase_start = time.time()
    try:
        for start in range(0, len(reachable), opts.batch_size):
            if (time.time() - phase_start) / 60 > opts.max_minutes:
                budget_hit = True
                log(f"time budget of {opts.max_minutes:g} min reached, stopping early")
                break
            chunk = [node for node, _ in reachable[start:start + opts.batch_size]]
            results.update(
                verify_batch(binary, chunk, opts.port, workdir, str(start), opts)
            )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    passed = {uri: ms for uri, ms in results.items() if ms >= 0}
    elapsed = time.time() - started
    log(
        f"verified {len(results)} configs in {elapsed:.0f}s "
        f"({len(results) / max(elapsed, 0.001):.1f}/s): {len(passed)} passed"
    )
    if passed:
        latencies = sorted(passed.values())
        log(
            f"latency ms: p50={latencies[len(latencies) // 2]} "
            f"p90={latencies[int(len(latencies) * 0.9)]}"
        )

    if not passed:
        sys.exit("no config passed verification; keeping the existing verified.txt")
    if opts.dry_run:
        log("dry run: not writing " + opts.output)
        return

    stamp = datetime.now(timezone.utc).strftime("%b-%d-%H:%M")
    ordered = sorted(passed.items(), key=lambda item: (item[1], item[0]))
    with open(opts.output, "w", encoding="utf-8") as file:
        file.write(f"#🌐 Verified {stamp} UTC | {len(ordered)} working configs\n")
        for uri, latency in ordered:
            file.write(f"{uri.split('#')[0]}#⚡ {latency}ms\n")
    log(f"wrote {len(ordered)} configs to {opts.output}")
    if budget_hit:
        log("note: run stopped on the time budget, the file is partial")


if __name__ == "__main__":
    main()
