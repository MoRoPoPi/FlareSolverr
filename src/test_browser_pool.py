"""Pool rules, without a browser: python -m unittest test_browser_pool"""
import threading
import time
import unittest
from unittest import mock

import browser_pool
from browser_pool import BrowserPool, PooledBrowser


class ProxiedPool(unittest.TestCase):

    def setUp(self):
        for target, value in (('ALWAYS_PROXY', True), ('_open', lambda url: PooledBrowser(mock.Mock())),
                              ('_open_blank_page', lambda b: True)):
            patch = mock.patch.object(browser_pool, target, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.pool = BrowserPool(2, 50, 3600)

    def test_prefers_the_browser_that_knows_the_site(self):
        a, b = self.pool.take(url='https://a.com/1'), self.pool.take(url='https://b.com/1')
        a.hosts.add('a.com')
        self.pool.give_back(a)
        self.pool.give_back(b)
        self.assertIs(self.pool.take(url='https://a.com/2'), a)

    def test_waits_for_a_browser_and_then_gives_up(self):
        a = self.pool.take()
        self.pool.take()
        self.assertIsNone(self.pool.take(wait_seconds=0.05))
        threading.Timer(0.05, self.pool.give_back, (a,)).start()
        self.assertIs(self.pool.take(wait_seconds=2), a)

    def test_a_new_one_replaces_an_idle_one_when_full(self):
        a = self.pool.take()
        self.pool.take()
        self.pool.give_back(a)
        self.assertIsNot(self.pool.take(new=True), a)
        self.assertEqual(self.pool.open_count(), 2)

    def test_a_stuck_browser_does_not_hold_its_slot(self):
        a = self.pool.take()
        a.driver.quit = lambda: time.sleep(1)
        start = time.monotonic()
        self.pool.discard(a)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(self.pool.open_count(), 0)


if __name__ == '__main__':
    unittest.main()
