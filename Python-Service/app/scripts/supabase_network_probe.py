"""
Run this on the network that fails, then on one that works, and compare:

    python scripts/supabase_network_probe.py

It tests, in order: DNS, TLS handshake, a small authenticated REST call, and a 2 MB Storage upload -- each over
HTTP/2 and HTTP/1.1 -- so you can see exactly which step the network breaks.
"""
import os
import socket
import ssl
import sys
import time
from urllib.parse import urlparse

import certifi
import httpx
from dotenv import load_dotenv

load_dotenv()
URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_KEY"]
BUCKET = os.getenv("PROBE_BUCKET", "migration_reports")
HOST = urlparse(URL).hostname


def step(name, fn):
    start = time.time()
    try:
        detail = fn()
        print(f"  OK    {name:<34} {time.time() - start:5.1f}s  {detail or ''}")
        return True
    except Exception as exc:
        print(f"  FAIL  {name:<34} {time.time() - start:5.1f}s  {type(exc).__name__}: {exc}")
        return False


def dns():
    return ", ".join(sorted({i[4][0] for i in socket.getaddrinfo(HOST, 443)}))


def tls():
    ctx = ssl.create_default_context(cafile=certifi.where())
    with socket.create_connection((HOST, 443), timeout=10) as raw, ctx.wrap_socket(raw, server_hostname=HOST) as tls_sock:
        issuer = dict(x[0] for x in tls_sock.getpeercert()["issuer"])
        return f"issuer={issuer.get('organizationName') or issuer.get('commonName')}  (not Let's Encrypt/Google/Cloudflare => SSL-inspecting proxy)"


def run(http2: bool):
    label = "HTTP/2" if http2 else "HTTP/1.1"
    print(f"\n[{label}]")
    try:
        client = httpx.Client(http2=http2, verify=certifi.where(), timeout=httpx.Timeout(60, connect=15))
    except ImportError:
        print("  (install `pip install httpx[http2]` to test HTTP/2)")
        return
    headers = {"apikey": KEY, "Authorization": f"Bearer {KEY}"}
    with client:
        step("REST GET (small)", lambda: f"status {client.get(f'{URL}/rest/v1/', headers=headers).status_code}")
        payload = os.urandom(2 * 1024 * 1024)
        path = f"_probe/{int(time.time())}_{'h2' if http2 else 'h1'}.bin"

        def upload():
            r = client.post(f"{URL}/storage/v1/object/{BUCKET}/{path}", content=payload,
                            headers={**headers, "content-type": "application/octet-stream", "x-upsert": "true"})
            client.delete(f"{URL}/storage/v1/object/{BUCKET}/{path}", headers=headers)
            return f"status {r.status_code}"

        step("Storage upload (2 MB)", upload)


if __name__ == "__main__":
    print(f"Probing {HOST}")
    if not (step("DNS", dns) and step("TLS handshake", tls)):
        sys.exit(1)
    run(True)
    run(False)