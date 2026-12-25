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
import concurrent.futures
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
# Up to half of the addresses are dead, so several are tried at once.
ADDRESSES_AT_ONCE = 3
# Send every page through the proxy, not only those that ask for it.
ALWAYS_PROXY = os.environ.get('ALWAYS_PROXY') == '1'


class ProxyAddress:
    """One address of the provider, kept until close(). `proxy` is what a
    browser takes."""

    def __init__(self, target_url: str):
        template = os.environ.get('FALLBACK_PROXY_URL', '').strip()
        if not template:
            raise Exception('The fallback proxy is not configured.')
        target = urlsplit(target_url)
        upstream, login = _live_address(template, f'{target.hostname}:{target.port or 443}')
        self._server = _Relay(('127.0.0.1', 0), _RelayHandler)
        self._server.upstream, self._server.login = upstream, login
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.proxy = {'url': 'http://127.0.0.1:%d' % self._server.server_address[1]}

    def close(self):
        self._server.shutdown()
        self._server.server_close()


@contextmanager
def fallback_proxy(target_url: str):
    """Yields the `proxy` for one browser."""
    if urlsplit(target_url).scheme != 'https':
        raise Exception('The fallback proxy only opens https pages.')
    address = ProxyAddress(target_url)
    try:
        yield address.proxy
    finally:
        address.close()


def _live_address(template: str, target: str):
    """Many addresses are dead, and a name stays with its dead address, so each
    try needs a new name."""
    deadline = time.monotonic() + FIND_ADDRESS_SECONDS
    tries = 0
    pool = concurrent.futures.ThreadPoolExecutor(ADDRESSES_AT_ONCE)
    try:
        pending = set()
        while time.monotonic() < deadline:
            while len(pending) < ADDRESSES_AT_ONCE:
                tries += 1
                pending.add(pool.submit(_try_address, template, target))
            done, pending = concurrent.futures.wait(
                pending, timeout=max(0, deadline - time.monotonic()),
                return_when=concurrent.futures.FIRST_COMPLETED)
            answers = [f.result() for f in done]
            for status, upstream, login in answers:
                if status == b'200':
                    logging.info('Proxy: found an address after %d tries', tries)
                    return upstream, login
            if any(status == b'407' for status, _, _ in answers):
                raise Exception('The fallback proxy refused the login.')
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    raise Exception('The fallback proxy has no address that reaches this site.')


def _try_address(template: str, target: str):
    proxy = urlsplit(template.replace('{session}', secrets.token_hex(5)))
    login = base64.b64encode(
        f"{unquote(proxy.username or '')}:{unquote(proxy.password or '')}".encode())
    upstream = (proxy.hostname, proxy.port)
    try:
        with socket.create_connection(upstream, CONNECT_TIMEOUT_SECONDS) as s:
            s.sendall(b'CONNECT %b HTTP/1.1\r\nHost: %b\r\nProxy-Authorization: Basic %b\r\n\r\n'
                      % (target.encode(), target.encode(), login))
            return (s.recv(4096).split() + [b'', b''])[1], upstream, login
    except OSError:
        return b'', upstream, login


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
