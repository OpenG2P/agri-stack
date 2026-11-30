"""What an unauthenticated caller can make the Composite do before its signature is checked.

The partner's key is looked up in Partner Management (PM) by ``header.sender_id``
before the signature can be verified, so every sender ID the Composite has not seen
costs one PM call and an entry in the key cache. Without a bound, a flood of
made-up sender IDs would load PM and grow the cache without limit. This guard:

* rejects a sender ID PM would never accept (PM's own identifier rule, at most
  255 characters), before any lookup;
* remembers senders whose signature verified recently ("known", a bounded LRU);
* lets lookups for other senders ("cold") through a token bucket per worker
  process; beyond it the request is refused with 429 and PM is not called.

The engine also drops a cold sender's key-cache entry when its signature does
not verify, so failed lookups never accumulate. Known partners are never
throttled; a new partner's first calls pass while the bucket has tokens, which it
always has outside a flood.
"""

import re
import threading
import time
from collections import OrderedDict
from typing import Callable

# Partner Management's rule for a partner ID (and kid): no whitespace, '/', '?', '#' or '%'.
SENDER_ID_PATTERN = re.compile(r"^[^\s/?#%]{1,255}$")


class SenderGuard:
    def __init__(
        self,
        lookups_per_second: float = 5.0,
        burst: int = 20,
        max_known: int = 10000,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._rate = float(lookups_per_second)
        self._capacity = float(max(1, burst))
        self._tokens = self._capacity
        self._last = clock()
        self._clock = clock
        self._max_known = max(1, max_known)
        self._known: "OrderedDict[str, None]" = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def valid_format(sender_id: str) -> bool:
        return bool(SENDER_ID_PATTERN.match(sender_id or ""))

    def is_known(self, sender_id: str) -> bool:
        with self._lock:
            if sender_id in self._known:
                self._known.move_to_end(sender_id)
                return True
            return False

    def remember(self, sender_id: str) -> None:
        with self._lock:
            self._known[sender_id] = None
            self._known.move_to_end(sender_id)
            while len(self._known) > self._max_known:
                self._known.popitem(last=False)

    def take_cold_lookup(self) -> bool:
        """One lookup for a sender not known yet; False when the bucket is empty. A rate of 0: no limit."""
        if self._rate <= 0:
            return True
        with self._lock:
            now = self._clock()
            self._tokens = min(self._capacity, self._tokens + (now - self._last) * self._rate)
            self._last = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False
