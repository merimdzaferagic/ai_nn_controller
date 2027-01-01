"""HTTP CONNECT for a configured HTTPS model only."""

import asyncio
import socket
import ssl

from ...observation.transport import MAX_HEADER, Refused, Transport, _STATUS


class Tunnel(Transport):
    """Connect to the proxy, then authenticate the model before sending the request."""

    def __init__(self, origin, token, proxy: tuple[str, int]):
        super().__init__(origin, token, chunked=True)
        if self._scheme != "https":
            raise ValueError("the model needs https")
        self._proxy = proxy

    async def _connect(self):
        loop = asyncio.get_running_loop()
        addresses = await loop.getaddrinfo(*self._proxy, type=socket.SOCK_STREAM)
        for family, kind, protocol, _, address in addresses:
            sock = socket.socket(family, kind, protocol)
            try:
                sock.setblocking(False)
                try:
                    await loop.sock_connect(sock, address)
                except OSError:
                    sock.close()
                    continue
                await self._tunnel(loop, sock)
                return await asyncio.open_connection(sock=sock, ssl=ssl.create_default_context(),
                                                     server_hostname=self._host, limit=MAX_HEADER)
            except BaseException:
                sock.close()
                raise
        raise Refused("connection", sent=False)

    async def _tunnel(self, loop, sock):
        authority = f"{self._host}:{self._port}"
        request = f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n"
        await loop.sock_sendall(sock, request.encode("ascii"))
        # Keep plaintext out of the model's response reader, including any surplus bytes.
        head = bytearray()
        while b"\r\n\r\n" not in head:
            part = await loop.sock_recv(sock, MAX_HEADER - len(head))
            if not part:
                raise Refused("connection", sent=False)
            head.extend(part)
        status = _STATUS.fullmatch(head.partition(b"\r\n")[0])
        if not status or status[1] != b"200" or head.index(b"\r\n\r\n") != len(head) - 4:
            raise Refused("connection", sent=False)
