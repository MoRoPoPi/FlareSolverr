"""A second way out, for sites that refuse this server's own address.

FALLBACK_PROXY_URL holds the provider's login, with {session} where the name of
an address goes: http://USER-country-us-session-{session}:PASSWORD@HOST:PORT.
Each request that asks for the proxy gets one address and keeps it, because a
solved Cloudflare check only counts for the address that solved it.

Chrome takes no proxy login on its command line and refuses some proxy ports,
so it talks to a small relay on localhost that adds the login. The login never
appears in a request or a log.
"""
import base64
import logging
import os
import secrets
import socket
import socketserver
import threading
import time
from contextlib import contextmanager
from urllib.parse import unquote, urlsplit

CONNECT_TIMEOUT_SECONDS = 6
FIND_ADDRESS_SECONDS = 15


@contextmanager
def fallback_proxy(target_url: str):
    """Yields the `proxy` for one browser."""
    template = os.environ.get('FALLBACK_PROXY_URL', '').strip()
    if not template:
        raise Exception('The fallback proxy is not configured.')
    target = urlsplit(target_url)
    if target.scheme != 'https':
        raise Exception('The fallback proxy only opens https pages.')
    upstream, login = _live_address(template, f'{target.hostname}:{target.port or 443}')

    server = _Relay(('127.0.0.1', 0), _RelayHandler)
    server.upstream, server.login = upstream, login
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield {'url': 'http://127.0.0.1:%d' % server.server_address[1]}
    finally:
        server.shutdown()
        server.server_close()


def _live_address(template: str, target: str):
    """Many addresses are dead, and a name stays with its dead address, so each
    try needs a new name."""
    deadline = time.monotonic() + FIND_ADDRESS_SECONDS
    tries = 0
    while time.monotonic() < deadline:
        tries += 1
        proxy = urlsplit(template.replace('{session}', secrets.token_hex(5)))
        login = base64.b64encode(
            f"{unquote(proxy.username or '')}:{unquote(proxy.password or '')}".encode())
        upstream = (proxy.hostname, proxy.port)
        try:
            with socket.create_connection(upstream, CONNECT_TIMEOUT_SECONDS) as s:
                s.sendall(b'CONNECT %b HTTP/1.1\r\nHost: %b\r\nProxy-Authorization: Basic %b\r\n\r\n'
                          % (target.encode(), target.encode(), login))
                status = (s.recv(4096).split() + [b'', b''])[1]
        except OSError:
            continue
        if status == b'200':
            logging.info('Fallback proxy: found an address after %d tries', tries)
            return upstream, login
        if status == b'407':
            raise Exception('The fallback proxy refused the login.')
    raise Exception('The fallback proxy has no address that reaches this site.')


class _Relay(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False


class _RelayHandler(socketserver.StreamRequestHandler):

    def handle(self):
        try:
            first = self.rfile.readline(8192)
            if not first.startswith(b'CONNECT '):
                self.wfile.write(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n')
                return
            while self.rfile.readline(8192) not in (b'\r\n', b''):
                pass
            with socket.create_connection(self.server.upstream, CONNECT_TIMEOUT_SECONDS) as up:
                up.settimeout(None)
                up.sendall(first + b'Host: ' + first.split()[1]
                           + b'\r\nProxy-Authorization: Basic ' + self.server.login + b'\r\n\r\n')
                back = threading.Thread(target=_pipe, args=(up, self.connection), daemon=True)
                back.start()
                _pipe(self.connection, up)
                back.join()
        except OSError:
            pass


def _pipe(source: socket.socket, target: socket.socket):
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    finally:
        # Closing one direction ends the other pipe too.
        for s in (source, target):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
