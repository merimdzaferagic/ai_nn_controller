"""One loopback HTTP CONNECT peer, terminating TLS as the dummy model."""

import asyncio
import json
import ssl
import subprocess

import pytest

from agentic_orchestrator.config import resolve
from agentic_orchestrator.reasoning.providers.router import ModelRouter, SCHEMAS
from agentic_orchestrator.reasoning.reasoner import NoReply


def stage(proxy, host="model.invalid", scheme="https", timeout=3):
    model = {"model": "dummy", "endpoint": f"{scheme}://{host}/v1/chat/completions",
             "proxy_env": "ROUTE", "api_key_env": "KEY", "timeout": timeout}
    settings = resolve.settings({"version": 1, "models": {"default": model}})
    env = {"KEY": "dummy-token"}
    if proxy is not None:
        env["ROUTE"] = proxy
    return ModelRouter(settings, env=env).stage("intent", "default")


@pytest.mark.parametrize("route", [None, "http://user:dummy@localhost", "https://localhost",
                                   "http://localhost:0", "http://localhost/path"])
def test_invalid_proxy_fails_closed(route):
    with pytest.raises(resolve.Invalid, match="models.default.proxy_env") as error:
        stage(route)
    assert "dummy" not in str(error.value) and "unknown setting" not in str(error.value)


def test_tunnel_requires_https_even_on_loopback():
    with pytest.raises(resolve.Invalid, match="models.default.endpoint"):
        stage("http://localhost", "localhost", "http")


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    directory = tmp_path_factory.mktemp("tls")
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=model.invalid", "-addext", "subjectAltName=DNS:model.invalid",
                    "-keyout", key, "-out", cert], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return cert, context


@pytest.mark.parametrize("case", ["ok", "denied", "wrong-host", "redirect", "oversize", "timeout", "cancel"])
def test_tunnel(certificate, monkeypatch, case):
    cert, context = certificate
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    connections, requests = [], []
    host = "other.invalid" if case == "wrong-host" else "model.invalid"

    async def check():
        ready, closed = asyncio.Event(), asyncio.Event()

        async def peer(reader, writer):
            try:
                connections.append(await reader.readuntil(b"\r\n\r\n"))
                ready.set()
                if case in ("timeout", "cancel"):
                    await reader.read()
                    return
                if case == "denied":
                    writer.write(b"HTTP/1.1 403 private\r\n\r\n")
                    return
                writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
                await writer.start_tls(context)
                requests.append(await reader.readuntil(b"\r\n\r\n"))
                size = requests[0].split(b"Content-Length: ")[1].splitlines()[0]
                await reader.readexactly(int(size))
                body = json.dumps({"usage": {"prompt_tokens": 2, "completion_tokens": 3},
                                   "choices": [{"finish_reason": "stop", "message": {
                                       "content": '{"word":"yes"}'}}]}).encode()
                status = b"302 Found\r\nLocation: /other" if case == "redirect" else b"200 OK"
                length = 2 ** 21 if case == "oversize" else len(body)
                writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: application/json\r\n"
                             + f"Content-Length: {length}\r\n\r\n".encode() + body)
                await writer.drain()
            except ConnectionError:
                pass
            finally:
                writer.close()
                closed.set()

        async with await asyncio.start_server(peer, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client = stage(f"http://127.0.0.1:{port}", host, timeout=0.3 if case == "timeout" else 3)
            task = asyncio.create_task(client.ask("Word?", {}, SCHEMAS["object"](word={"type": "string"})))
            if case == "cancel":
                await ready.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif case == "ok":
                assert await task == {"word": "yes"}
            else:
                reason = {"redirect": "redirect", "oversize": "invalid", "timeout": "timeout"}
                with pytest.raises(NoReply, match=f"^{reason.get(case, 'connection')}$"):
                    await task
            await closed.wait()
            connect, = connections
            assert connect.startswith(f"CONNECT {host}:443 HTTP/1.1\r\n".encode())
            assert b"Authorization" not in connect and b"dummy-token" not in connect
            if case in ("ok", "redirect", "oversize"):
                request, = requests
                assert b"Authorization: Bearer dummy-token\r\n" in request
            else:
                assert not requests

    asyncio.run(asyncio.wait_for(check(), 6))


def test_unavailable_proxy_never_resolves_the_model(monkeypatch):
    async def check():
        loop = asyncio.get_running_loop()
        lookup, names = loop.getaddrinfo, []

        async def record(host, *args, **kwargs):
            names.append(host)
            assert host == "127.0.0.1"
            return await lookup(host, *args, **kwargs)

        monkeypatch.setattr(loop, "getaddrinfo", record)
        server = await asyncio.start_server(None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        client = stage(f"http://127.0.0.1:{port}")
        with pytest.raises(NoReply, match="^connection$") as caught:
            await client.ask("Word?", {}, SCHEMAS["object"](word={"type": "string"}))
        assert not caught.value.sent and names == ["127.0.0.1"]

    asyncio.run(check())
