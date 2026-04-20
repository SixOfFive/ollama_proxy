#!/usr/bin/env python3
"""Multi-protocol LLM proxy with optional API key authentication.

Supports Ollama, llama.cpp, and ComfyUI backends. Adds API key gating
where the backend doesn't provide its own. For ComfyUI, WebSocket
connections are proxied transparently via raw TCP relay.

No external dependencies — uses only the Python standard library.
"""

import argparse
import asyncio
import http.client
import os
import sys
from datetime import datetime, timezone


# ---------------------------------------------------------------------------
# Logging — Apache2 Combined Log Format with backend and protocol fields
# ---------------------------------------------------------------------------

LOG_FILE = "ollama_proxy.log"
log_file_handle = None


def init_logging():
    global log_file_handle
    log_file_handle = open(LOG_FILE, "a", buffering=1)


def apache_timestamp():
    now = datetime.now(timezone.utc).astimezone()
    return now.strftime("[%d/%b/%Y:%H:%M:%S %z]")


def log_request(client_ip, method, path, http_ver, status, size,
                referer, user_agent, backend, proxy_protocol):
    line = (
        f'{client_ip} - - {apache_timestamp()} '
        f'"{method} {path} {http_ver}" {status} {size if size else "-"} '
        f'"{referer}" "{user_agent}" '
        f'{backend} {proxy_protocol}\n'
    )
    sys.stderr.write(line)
    if log_file_handle:
        log_file_handle.write(line)


def log_websocket(client_ip, event, path, backend, proxy_protocol):
    line = (
        f'{client_ip} - - {apache_timestamp()} '
        f'"WEBSOCKET {path} {event}" 101 - '
        f'"-" "-" '
        f'{backend} {proxy_protocol}\n'
    )
    sys.stderr.write(line)
    if log_file_handle:
        log_file_handle.write(line)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

class Config:
    protocol = "ollama"
    backend_host = ""
    backend_port = 0
    api_key = None
    listen_port = 0

    PUBLIC_PATHS = {
        "ollama":   {"/", "/api/version"},
        "llamacpp": {"/health"},
        "comfyui":  {"/"},
    }

    @classmethod
    def backend(cls):
        return f"{cls.backend_host}:{cls.backend_port}"

    @classmethod
    def is_public(cls, path):
        return path in cls.PUBLIC_PATHS.get(cls.protocol, set())

    @classmethod
    def should_strip_auth(cls):
        return cls.protocol == "ollama"


# ---------------------------------------------------------------------------
# HTTP header parsing helpers
# ---------------------------------------------------------------------------

async def read_request_line(reader):
    """Read and parse the HTTP request line. Returns (method, path, version)."""
    line = await asyncio.wait_for(reader.readline(), timeout=30)
    if not line:
        return None, None, None
    parts = line.decode("latin-1").strip().split(" ", 2)
    if len(parts) != 3:
        return None, None, None
    return parts[0], parts[1], parts[2]


async def read_headers(reader):
    """Read HTTP headers until blank line. Returns dict and raw bytes."""
    headers = {}
    raw = b""
    while True:
        line = await asyncio.wait_for(reader.readline(), timeout=30)
        raw += line
        if line in (b"\r\n", b"\n", b""):
            break
        decoded = line.decode("latin-1").strip()
        if ":" in decoded:
            key, value = decoded.split(":", 1)
            headers[key.strip()] = value.strip()
    return headers, raw


def get_header(headers, name, default=""):
    """Case-insensitive header lookup."""
    name_lower = name.lower()
    for k, v in headers.items():
        if k.lower() == name_lower:
            return v
    return default


# ---------------------------------------------------------------------------
# Auth check
# ---------------------------------------------------------------------------

def check_auth(path, headers):
    """Returns True if request is authorized, False if denied."""
    if Config.api_key is None:
        return True
    if Config.is_public(path):
        return True
    auth = get_header(headers, "Authorization")
    return auth == f"Bearer {Config.api_key}"


async def send_response(writer, status, status_text, resp_headers, body):
    """Write a full HTTP response."""
    writer.write(f"HTTP/1.1 {status} {status_text}\r\n".encode())
    for key, value in resp_headers:
        writer.write(f"{key}: {value}\r\n".encode())
    writer.write(b"\r\n")
    if body:
        writer.write(body)
    await writer.drain()


async def send_401(writer):
    body = b'{"error":"unauthorized"}'
    await send_response(writer, 401, "Unauthorized",
                        [("Content-Type", "application/json"),
                         ("Content-Length", str(len(body)))],
                        body)


# ---------------------------------------------------------------------------
# HTTP proxy
# ---------------------------------------------------------------------------

def proxy_http_sync(method, path, headers, body):
    """Synchronous HTTP proxy to backend. Returns (status, status_text, headers, body)."""
    conn = http.client.HTTPConnection(Config.backend_host, Config.backend_port,
                                      timeout=300)
    try:
        fwd_headers = {}
        for name, value in headers.items():
            low = name.lower()
            if low in ("host", "transfer-encoding", "connection"):
                continue
            if low == "authorization" and Config.should_strip_auth():
                continue
            fwd_headers[name] = value

        conn.request(method, path, body=body or None, headers=fwd_headers)
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = resp.getheaders()
        return resp.status, resp.reason, resp_headers, resp_body
    except Exception as e:
        error_body = f'{{"error":"backend error: {e}"}}'.encode()
        return 502, "Bad Gateway", [("Content-Type", "application/json")], error_body
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# WebSocket relay (raw TCP bidirectional pipe)
# ---------------------------------------------------------------------------

async def relay(src, dst):
    """Copy data from src reader to dst writer until EOF."""
    try:
        while True:
            data = await src.read(65536)
            if not data:
                break
            dst.write(data)
            await dst.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
        pass
    finally:
        try:
            dst.close()
        except Exception:
            pass


async def handle_websocket_upgrade(client_reader, client_writer, method, path,
                                   http_version, headers, client_ip):
    """Proxy a WebSocket upgrade by connecting to backend and relaying raw TCP."""
    if Config.protocol != "comfyui":
        body = b'{"error":"websocket not supported for this protocol"}'
        await send_response(client_writer, 404, "Not Found",
                            [("Content-Type", "application/json"),
                             ("Content-Length", str(len(body)))],
                            body)
        log_request(client_ip, method, path, http_version, 404, len(body),
                    "-", get_header(headers, "User-Agent", "-"),
                    Config.backend(), Config.protocol)
        return

    # Connect to backend
    try:
        backend_reader, backend_writer = await asyncio.wait_for(
            asyncio.open_connection(Config.backend_host, Config.backend_port),
            timeout=30,
        )
    except Exception as e:
        body = f'{{"error":"backend connection failed: {e}"}}'.encode()
        await send_response(client_writer, 502, "Bad Gateway",
                            [("Content-Type", "application/json"),
                             ("Content-Length", str(len(body)))],
                            body)
        log_request(client_ip, method, path, http_version, 502, len(body),
                    "-", get_header(headers, "User-Agent", "-"),
                    Config.backend(), Config.protocol)
        return

    # Build and forward the original HTTP upgrade request to backend
    request_line = f"{method} {path} {http_version}\r\n"
    backend_writer.write(request_line.encode("latin-1"))
    for name, value in headers.items():
        low = name.lower()
        if low == "host":
            backend_writer.write(
                f"Host: {Config.backend_host}:{Config.backend_port}\r\n".encode()
            )
        elif low == "authorization" and Config.should_strip_auth():
            continue
        else:
            backend_writer.write(f"{name}: {value}\r\n".encode("latin-1"))
    backend_writer.write(b"\r\n")
    await backend_writer.drain()

    # Read backend's upgrade response and forward to client
    upgrade_response = b""
    while True:
        line = await asyncio.wait_for(backend_reader.readline(), timeout=30)
        upgrade_response += line
        if line in (b"\r\n", b"\n", b""):
            break

    client_writer.write(upgrade_response)
    await client_writer.drain()

    log_websocket(client_ip, "CONNECT", path, Config.backend(), Config.protocol)

    # Bidirectional relay
    task1 = asyncio.create_task(relay(client_reader, backend_writer))
    task2 = asyncio.create_task(relay(backend_reader, client_writer))

    done, pending = await asyncio.wait(
        [task1, task2], return_when=asyncio.FIRST_COMPLETED
    )
    for task in pending:
        task.cancel()

    log_websocket(client_ip, "DISCONNECT", path, Config.backend(), Config.protocol)

    for w in (backend_writer, client_writer):
        try:
            w.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Connection handler
# ---------------------------------------------------------------------------

async def handle_connection(reader, writer):
    """Handle one incoming TCP connection."""
    peername = writer.get_extra_info("peername")
    client_ip = peername[0] if peername else "-"

    try:
        method, path, http_version = await read_request_line(reader)
        if method is None:
            writer.close()
            return

        headers, _ = await read_headers(reader)

        # Check for WebSocket upgrade
        if get_header(headers, "Upgrade").lower() == "websocket":
            if not check_auth(path, headers):
                await send_401(writer)
                log_request(client_ip, method, path, http_version, 401, 24,
                            "-", get_header(headers, "User-Agent", "-"),
                            Config.backend(), Config.protocol)
                writer.close()
                return

            await handle_websocket_upgrade(
                reader, writer, method, path, http_version, headers, client_ip
            )
            return

        # Regular HTTP — read body
        content_length = int(get_header(headers, "Content-Length", "0"))
        body = None
        if content_length > 0:
            body = await asyncio.wait_for(
                reader.readexactly(content_length), timeout=30
            )

        # Auth check
        if not check_auth(path, headers):
            await send_401(writer)
            log_request(client_ip, method, path, http_version, 401, 24,
                        get_header(headers, "Referer", "-"),
                        get_header(headers, "User-Agent", "-"),
                        Config.backend(), Config.protocol)
            writer.close()
            return

        # Proxy HTTP to backend
        status, reason, resp_headers, resp_body = await asyncio.to_thread(
            proxy_http_sync, method, path, headers, body
        )

        # Send response
        writer.write(f"HTTP/1.1 {status} {reason}\r\n".encode())
        has_content_length = False
        for name, value in resp_headers:
            if name.lower() in ("transfer-encoding", "connection"):
                continue
            if name.lower() == "content-length":
                has_content_length = True
            writer.write(f"{name}: {value}\r\n".encode())
        if not has_content_length and resp_body:
            writer.write(f"Content-Length: {len(resp_body)}\r\n".encode())
        writer.write(b"\r\n")
        if resp_body:
            writer.write(resp_body)
        await writer.drain()

        resp_size = len(resp_body) if resp_body else 0
        log_request(client_ip, method, path, http_version, status, resp_size,
                    get_header(headers, "Referer", "-"),
                    get_header(headers, "User-Agent", "-"),
                    Config.backend(), Config.protocol)

    except (asyncio.TimeoutError, ConnectionResetError, BrokenPipeError):
        pass
    except Exception as e:
        sys.stderr.write(f"Error handling {client_ip}: {e}\n")
    finally:
        try:
            writer.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Multi-protocol LLM proxy with optional API key authentication"
    )

    proto = parser.add_mutually_exclusive_group(required=True)
    proto.add_argument("--ollama", action="store_const", const="ollama",
                       dest="protocol", help="Ollama backend (HTTP only)")
    proto.add_argument("--llamacpp", action="store_const", const="llamacpp",
                       dest="protocol", help="llama.cpp backend (HTTP only)")
    proto.add_argument("--comfyui", action="store_const", const="comfyui",
                       dest="protocol", help="ComfyUI backend (HTTP + WebSocket)")

    parser.add_argument("port", type=int, help="Port to listen on")
    parser.add_argument("backend", help="Backend address as ip:port")
    parser.add_argument("apikey", nargs="?", default=None,
                        help="API key (optional — omit for no auth)")

    args = parser.parse_args()

    host, _, port_str = args.backend.rpartition(":")
    if not host or not port_str:
        print(f"Error: backend must be ip:port format, got '{args.backend}'",
              file=sys.stderr)
        sys.exit(1)

    Config.protocol = args.protocol
    Config.backend_host = host
    Config.backend_port = int(port_str)
    Config.api_key = args.apikey
    Config.listen_port = args.port

    init_logging()

    auth_mode = "Bearer token required" if Config.api_key else "no auth (passthrough)"
    ws_mode = "HTTP + WebSocket" if Config.protocol == "comfyui" else "HTTP only"
    public = ", ".join(sorted(Config.PUBLIC_PATHS[Config.protocol])) or "none"

    print(f"LLM proxy listening on 0.0.0.0:{args.port}")
    print(f"Protocol:  {Config.protocol}")
    print(f"Backend:   {Config.backend()}")
    print(f"Mode:      {ws_mode}")
    print(f"Auth:      {auth_mode}")
    print(f"Public:    {public}")
    print(f"Log file:  {os.path.abspath(LOG_FILE)}")

    async def run():
        server = await asyncio.start_server(
            handle_connection, "0.0.0.0", args.port
        )
        async with server:
            await server.serve_forever()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        if log_file_handle:
            log_file_handle.close()


if __name__ == "__main__":
    main()
