"""Exercise the DNS and HTTP server libraries for real, without internet or SDR hardware."""
import asyncio
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import dns.asyncresolver
import dns.message
import dns.rdatatype
import dns.rrset
import httpx
import pytest

from spi_client import SPIClient

ROOT = Path(__file__).resolve().parents[1]


class FakeRadioDNS(asyncio.DatagramProtocol):
    ZONE = {
        ("0.c222.ce15.ce1.dab.radiodns.org.", "CNAME"): ["station.example."],
        ("_radiospi._tcp.station.example.", "SRV"): [
            "20 10 8443 backup.example.",
            "10 10 443 spi.example.",
        ],
        ("spi.example.", "A"): ["8.8.8.8"],
        ("private.example.", "A"): ["192.168.1.1"],
    }

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        query = dns.message.from_wire(data)
        question = query.question[0]
        kind = dns.rdatatype.to_text(question.rdtype)
        response = dns.message.make_response(query)
        records = self.ZONE.get((question.name.to_text().lower(), kind))
        if records:
            response.answer.append(dns.rrset.from_text(question.name, 60, "IN", kind, *records))
        self.transport.sendto(response.to_wire(), addr)


def test_radiodns_discovery_uses_real_dns_messages(tmp_path):
    async def exercise():
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(FakeRadioDNS, local_addr=("127.0.0.1", 0))
        try:
            client = SPIClient(tmp_path / "spi.json")
            client.resolver = dns.asyncresolver.Resolver(configure=False)
            client.resolver.nameservers = ["127.0.0.1"]
            client.resolver.port = transport.get_extra_info("sockname")[1]
            client.resolver.lifetime = 10
            base = await client._discover("ce1", "ce15", "c222", "0")
            assert base == "https://spi.example:443/radiodns/spi/3.1/"
            await client._public_host("spi.example")
            with pytest.raises(ValueError):
                await client._public_host("private.example")
        finally:
            transport.close()

    asyncio.run(exercise())


def test_uvicorn_serves_the_application(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {**os.environ, "DAB_DATA_DIR": str(tmp_path), "DAB_MANAGE_RECEIVER": "0"}
    log = tmp_path / "uvicorn.log"
    with log.open("w") as output:
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
            cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT,
        )
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 45
            while True:
                try:
                    health = httpx.get(f"{base}/api/health", timeout=5)
                    break
                except httpx.TransportError:
                    assert server.poll() is None and time.monotonic() < deadline, log.read_text()
                    time.sleep(0.2)
            assert health.status_code in (200, 503)
            assert health.json()["status"]
            assert httpx.get(f"{base}/api/state", timeout=5).status_code == 200
            assert "DAB Radio" in httpx.get(f"{base}/", timeout=5).text
            assert httpx.get(f"{base}/app.js", timeout=5).status_code == 200
        finally:
            server.terminate()
            server.wait(timeout=20)
