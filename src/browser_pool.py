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

from func_timeout import FunctionTimedOut, func_timeout
from selenium.webdriver.chrome.webdriver import WebDriver

import utils

CHECK_TIMEOUT_SECONDS = 5


class NeedsNewBrowser(Exception):
    """A site showed its anti-bot check to a browser that had loaded pages
    before. On our server such a browser stayed stuck on the check while a new
    one got the page, so the request starts over in a new one."""


@dataclass
class PooledBrowser:
    driver: WebDriver
    uses: int = 0
    opened_at: float = field(default_factory=time.monotonic)


class BrowserPool:

    def __init__(self, size: int, max_uses: int, max_age_seconds: float):
        self.size = size
        self.max_uses = max_uses
        self.max_age_seconds = max_age_seconds
        self._idle: list[PooledBrowser] = []
        self._lent = 0
        self._lock = threading.Lock()

    def take(self, new: bool = False) -> Optional[PooledBrowser]:
        """Lends a browser to the caller, who must call give_back or discard.
        Returns None when every browser is in use or the pool is turned off."""
        with self._lock:
            if self._lent + (len(self._idle) if new else 0) >= self.size:
                return None
            self._lent += 1
            browser = self._idle.pop() if self._idle and not new else None
        try:
            if browser is not None and not self._usable(browser):
                _quit(browser)
                browser = None
            if browser is None:
                browser = PooledBrowser(utils.get_webdriver(page_load_strategy='eager'))
                logging.info("Opened a browser for the pool")
            browser.uses += 1
            return browser
        except BaseException:
            with self._lock:
                self._lent -= 1
            raise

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

    def discard(self, browser: PooledBrowser) -> None:
        try:
            _quit(browser)
        finally:
            with self._lock:
                self._lent -= 1

    def open_count(self) -> int:
        with self._lock:
            return self._lent + len(self._idle)

    def _usable(self, browser: PooledBrowser) -> bool:
        return (browser.uses < self.max_uses
                and time.monotonic() - browser.opened_at < self.max_age_seconds
                and _open_blank_page(browser))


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


BROWSER_POOL = BrowserPool(
    size=int(os.environ.get('BROWSER_POOL_SIZE', 0)),
    max_uses=int(os.environ.get('BROWSER_POOL_MAX_USES', 100)),
    max_age_seconds=float(os.environ.get('BROWSER_POOL_MAX_AGE_MINUTES', 60)) * 60,
)
