"""Keeps a few browsers open between requests, so that a page does not have to
wait for Chrome to start.

A browser that is lent out belongs to one request until it is given back. Two
requests in one browser would navigate away from each other's page and return
the wrong one.
"""
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

from func_timeout import FunctionTimedOut, func_timeout
from selenium.webdriver.chrome.webdriver import WebDriver

import utils
from fallback_proxy import ALWAYS_PROXY, ProxyAddress

CHECK_TIMEOUT_SECONDS = 5


class NeedsNewBrowser(Exception):
    """This browser will not get the page, but a new one might, so the request
    starts over. Either a site showed its anti-bot check to a browser that had
    loaded pages before (on our server it stayed stuck while a new one got the
    page), or, behind a proxy, the address is refused, stuck or dead."""


@dataclass
class PooledBrowser:
    driver: WebDriver
    uses: int = 0
    opened_at: float = field(default_factory=time.monotonic)
    address: Optional[ProxyAddress] = None
    # Sites that gave this browser a page. A solved check counts for the next one.
    hosts: set = field(default_factory=set)


class BrowserPool:

    def __init__(self, size: int, max_uses: int, max_age_seconds: float):
        self.size = size
        self.max_uses = max_uses
        self.max_age_seconds = max_age_seconds
        self._idle: list[PooledBrowser] = []
        self._lent = 0
        self._lock = threading.Lock()
        self._freed = threading.Condition(self._lock)

    def take(self, new: bool = False, url: str = '', wait_seconds: float = 0) -> Optional[PooledBrowser]:
        """Lends a browser to the caller, who must call give_back or discard.
        Returns None when every browser is in use or the pool is turned off."""
        with self._lock:
            # A caller that gave up is replaced before its request has ended here.
            if ALWAYS_PROXY:
                if not self._freed.wait_for(lambda: self._lent < self.size, wait_seconds):
                    return None
                if new and self._idle and self._lent + len(self._idle) >= self.size:
                    replaced = self._idle.pop(0)
                    threading.Thread(target=_quit, args=(replaced,), daemon=True).start()
            elif self._lent + (len(self._idle) if new else 0) >= self.size:
                return None
            self._lent += 1
            browser = self._pick(urlsplit(url).hostname) if self._idle and not new else None
        try:
            if browser is not None and not self._usable(browser):
                _quit(browser)
                browser = None
            if browser is None:
                browser = _open(url)
                logging.info("Opened a browser for the pool")
            browser.uses += 1
            return browser
        except BaseException:
            with self._lock:
                self._lent -= 1
                self._freed.notify()
            raise

    def _pick(self, host: Optional[str]) -> PooledBrowser:
        known = next((b for b in self._idle if host in b.hosts), self._idle[-1])
        self._idle.remove(known)
        return known

    def give_back(self, browser: PooledBrowser) -> None:
        """Only for a browser whose request succeeded. After an error or a
        timeout its state is unknown: use discard."""
        # Leave the page. Otherwise a next address that does not replace it (a
        # download, or the same page with another #anchor) returns this one.
        if not _open_blank_page(browser):
            self.discard(browser)
            return
        with self._lock:
            self._lent -= 1
            self._idle.append(browser)
            self._freed.notify()

    def discard(self, browser: PooledBrowser) -> None:
        if ALWAYS_PROXY:
            # A stuck browser took up to 25 s to close, which the next try needs.
            threading.Thread(target=_quit, args=(browser,), daemon=True).start()
            with self._lock:
                self._lent -= 1
                self._freed.notify()
            return
        try:
            _quit(browser)
        finally:
            with self._lock:
                self._lent -= 1
                self._freed.notify()

    def open_count(self) -> int:
        with self._lock:
            return self._lent + len(self._idle)

    def _usable(self, browser: PooledBrowser) -> bool:
        return (browser.uses < self.max_uses
                and time.monotonic() - browser.opened_at < self.max_age_seconds
                and _open_blank_page(browser))


def _open(url: str) -> PooledBrowser:
    address = ProxyAddress(url) if ALWAYS_PROXY else None
    try:
        return PooledBrowser(
            utils.get_webdriver(address and address.proxy, 'eager'), address=address)
    except BaseException:
        if address is not None:
            address.close()
        raise


def _open_blank_page(browser: PooledBrowser) -> bool:
    try:
        func_timeout(CHECK_TIMEOUT_SECONDS, browser.driver.get, ('about:blank',))
        return True
    except (Exception, FunctionTimedOut) as e:
        logging.warning("A pooled browser stopped answering: %s", type(e).__name__)
        return False


def _quit(browser: PooledBrowser) -> None:
    try:
        browser.driver.quit()
    except Exception as e:
        logging.warning("A pooled browser did not close cleanly: %s", type(e).__name__)
    finally:
        if browser.address is not None:
            browser.address.close()


BROWSER_POOL = BrowserPool(
    size=int(os.environ.get('BROWSER_POOL_SIZE', 0)),
    max_uses=int(os.environ.get('BROWSER_POOL_MAX_USES', 100)),
    max_age_seconds=float(os.environ.get('BROWSER_POOL_MAX_AGE_MINUTES', 60)) * 60,
)
