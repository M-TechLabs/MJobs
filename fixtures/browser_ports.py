"""Bound high loopback ports for browser fixtures without changing host policy."""
import asyncio
import errno
import secrets
import socket

OWNED_BROWSER_GRACEFUL_SHUTDOWN_SECONDS = 3


def create_browser_server(factory, **kwargs):
    """Keep the bound server/socket; never release a probe and race its caller."""
    for _ in range(32):
        try:
            return factory(port=49152+secrets.randbelow(16384), **kwargs)
        except OSError as error:
            if error.errno not in {errno.EADDRINUSE, errno.EACCES}:
                raise
    raise OSError('No available high loopback port for browser acceptance')


def bound_browser_socket():
    def bind(port):
        sock = socket.socket()
        try:
            sock.bind(('127.0.0.1', port))
            return sock
        except OSError:
            sock.close()
            raise
    return create_browser_server(bind)

def run_owned_browser_server(server, *, sockets):
    """Run the owned test server without stranding canceled Windows transports."""
    if server.config.timeout_graceful_shutdown is None:
        server.config.timeout_graceful_shutdown = OWNED_BROWSER_GRACEFUL_SHUTDOWN_SECONDS
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(server.serve(sockets=sockets))
