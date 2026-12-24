"""Throttle failed logins per client and slow them per account (#597).

Without a limit, POST /login lets anyone guess passwords as fast as the
server answers (CWE-307). Two rules, both over a sliding window:

* A client (the address uvicorn reports, see docs/SETUP.MD on proxies) with
  ``max_failures`` attempts in the window is refused with 429 until the
  oldest one expires. A refused attempt records nothing, so retrying early
  never extends the block.
* An account with ``account_threshold(max_failures)`` failures is never
  refused, only slowed: each further attempt waits 1, 2, 4, 8, then 10
  seconds at most. Nobody can lock the admin out by failing on purpose.

Every attempt is counted when it starts, before the password is checked, so
a burst of parallel requests cannot all slip in under the limit. A success
then forgives that account's attempts, from that client and on the account,
but not the client's failures against other accounts: logging in as a viewer
must not reset a brute force against the admin.

Unknown usernames go through exactly the same steps, so neither the 429 nor
the delay reveals whether an account exists. Usernames are kept only as
fixed-size digests, and both maps are capped. When a map is full, expired
entries go first, then the stalest entry that is neither blocked nor delayed;
a blocked client or a delayed account is never evicted.

State lives in this process's memory: one uvicorn worker, cleared on restart.
"""
import hashlib
import math
import time
from collections import deque
from dataclasses import dataclass

# Failures beyond the threshold double the delay up to this cap.
MAX_ACCOUNT_DELAY = 10
# 2 ** 4 = 16 already exceeds the cap, so older failures add nothing.
_DELAY_STEPS = 4


def account_key(username: str) -> str:
    """A fixed-size digest of the username, so no raw input is kept."""
    return hashlib.blake2b(username.encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


def account_threshold(max_failures: int) -> int:
    """Failures on one account before attempts on it are slowed."""
    return max(1, max_failures // 2)


@dataclass(frozen=True)
class Decision:
    """What to do with a login attempt: refuse it, or wait before checking it."""
    retry_after: int = 0
    delay: float = 0


class LoginThrottle:
    def __init__(self, clock=time.monotonic, max_keys: int = 10_000):
        self._clock = clock
        self._max_keys = max_keys
        # client -> deque of (timestamp, account key), oldest first
        self._clients: dict[str, deque] = {}
        # account key -> deque of timestamps, oldest first, capped in length
        self._accounts: dict[str, deque] = {}

    def reset(self) -> None:
        self._clients.clear()
        self._accounts.clear()

    def tracked_keys(self) -> int:
        return len(self._clients) + len(self._accounts)

    def begin(self, client: str, username: str, max_failures: int, window: float) -> Decision:
        """Check and count one login attempt."""
        now = self._clock()
        cutoff = now - window
        key = account_key(username)
        threshold = account_threshold(max_failures)

        attempts = self._clients.get(client)
        if attempts is not None:
            _expire(attempts, cutoff, lambda entry: entry[0])
            if len(attempts) >= max_failures:
                return Decision(retry_after=max(1, math.ceil(attempts[0][0] + window - now)))

        failures = self._accounts.get(key)
        if failures is not None:
            _expire(failures, cutoff, lambda stamp: stamp)
        prior = len(failures) if failures is not None else 0
        delay = 0 if prior < threshold else min(MAX_ACCOUNT_DELAY, 1 << min(prior - threshold, _DELAY_STEPS))

        self._record(self._clients, client, (now, key), None, cutoff,
                     lambda entries: len(entries) >= max_failures, lambda entry: entry[0])
        self._record(self._accounts, key, now, threshold + _DELAY_STEPS + 1, cutoff,
                     lambda entries: len(entries) >= threshold, lambda stamp: stamp)
        return Decision(delay=delay)

    def succeed(self, client: str, username: str) -> None:
        """Forgive this account's attempts; keep the client's other failures."""
        key = account_key(username)
        self._accounts.pop(key, None)
        attempts = self._clients.get(client)
        if attempts is None:
            return
        kept = deque(entry for entry in attempts if entry[1] != key)
        if kept:
            self._clients[client] = kept
        else:
            del self._clients[client]

    def _record(self, table, name, entry, maxlen, cutoff, is_protected, stamp_of) -> None:
        entries = table.get(name)
        if entries is None:
            if len(table) >= self._max_keys and not self._make_room(table, cutoff, is_protected, stamp_of):
                return
            entries = deque(maxlen=maxlen)
            table[name] = entries
        entries.append(entry)

    def _make_room(self, table, cutoff, is_protected, stamp_of) -> bool:
        """Free one slot: expired entries first, then the stalest unprotected one."""
        for entries in table.values():
            _expire(entries, cutoff, stamp_of)
        for name in [n for n, entries in table.items() if not entries]:
            del table[name]
        if len(table) < self._max_keys:
            return True
        candidates = [(stamp_of(entries[-1]), name) for name, entries in table.items() if not is_protected(entries)]
        if not candidates:
            return False
        del table[min(candidates)[1]]
        return True


def _expire(entries: deque, cutoff: float, stamp_of) -> None:
    while entries and stamp_of(entries[0]) < cutoff:
        entries.popleft()
