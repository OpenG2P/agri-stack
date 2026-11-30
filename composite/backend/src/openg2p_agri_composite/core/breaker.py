"""Circuit breaker per registry, per worker process.

When a registry stops answering (network errors, timeouts, HTTP 5xx, 408 or 429),
every query would otherwise wait for the full timeout and retries of each call to
it, and under load the pods fill up with waiting requests. After ``failures``
such calls in a row to one registry the circuit **opens**: for ``open_seconds``
its sources are answered ``unavailable`` at once, without a call. Then one call is
let through (**half-open**): an answer closes the circuit, another failure opens
it again for ``open_seconds``. Any answer from the registry, even a refusal or an
error it reports, counts as "it answers" and closes the circuit.

The state is per worker process (no shared store): each worker finds out on its
own, within ``failures`` calls. ``failures`` 0 turns it off.
"""

import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional


@dataclass
class _State:
    failures: int = 0
    opened_at: Optional[float] = None
    probe_since: Optional[float] = None  # half-open: the one call let through, and when


class CircuitBreaker:
    def __init__(self, failures: int = 5, open_seconds: float = 30.0, clock: Callable[[], float] = time.monotonic):
        self.threshold = max(0, int(failures))
        self.open_seconds = max(0.0, float(open_seconds))
        self._clock = clock
        self._states: Dict[str, _State] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.threshold > 0

    def before_call(self, key: str) -> Optional[int]:
        """None: call the registry. Otherwise the circuit is open: seconds until the next try."""
        if not self.enabled:
            return None
        with self._lock:
            st = self._states.get(key)
            if st is None or st.opened_at is None:
                return None
            now = self._clock()
            waited = now - st.opened_at
            if waited < self.open_seconds:
                return max(1, int(round(self.open_seconds - waited)))
            # Half-open: one call at a time. A probe that never reported back (its request
            # was cancelled) is given up after open_seconds, so the circuit cannot stay stuck.
            if st.probe_since is not None and now - st.probe_since < self.open_seconds:
                return max(1, int(round(self.open_seconds - (now - st.probe_since))))
            st.probe_since = now
            return None

    def record(self, key: str, answered: bool) -> None:
        """After a call: ``answered`` False for a network error, timeout, 5xx, 408 or 429."""
        if not self.enabled:
            return
        with self._lock:
            st = self._states.setdefault(key, _State())
            if answered:
                st.failures, st.opened_at, st.probe_since = 0, None, None
                return
            st.failures += 1
            st.probe_since = None
            if st.failures >= self.threshold:
                st.opened_at = self._clock()  # (re)open: the wait starts again

    def state(self, key: str) -> str:
        """closed | open | half-open (the console and tests)."""
        with self._lock:
            st = self._states.get(key)
            if st is None or st.opened_at is None:
                return "closed"
            return "open" if self._clock() - st.opened_at < self.open_seconds else "half-open"
