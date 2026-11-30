"""Senders not seen recently (core.senders) and the circuit breaker per registry (core.breaker)."""

import httpx
import pytest
from conftest import CSR_URL, FR_URL, PM_URL, Key
from openg2p_agri_composite.core.breaker import CircuitBreaker
from openg2p_agri_composite.core.crypto import build_composite_crypto
from openg2p_agri_composite.core.senders import SenderGuard
from test_engine import Harness


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# ── SenderGuard ──────────────────────────────────────────────────────────────

def test_sender_format_follows_partner_management():
    assert SenderGuard.valid_format("bank-a") and SenderGuard.valid_format("Bank_A.1")
    for bad in ("", "a b", "a/b", "a?b", "a#b", "a%b", "x" * 256):
        assert not SenderGuard.valid_format(bad), bad
    assert SenderGuard.valid_format("x" * 255)


def test_known_senders_are_bounded():
    g = SenderGuard(max_known=2)
    for s in ("a", "b", "c"):
        g.remember(s)
    assert not g.is_known("a") and g.is_known("b") and g.is_known("c")


def test_cold_lookups_are_a_token_bucket():
    clock = Clock()
    g = SenderGuard(lookups_per_second=1, burst=2, clock=clock)
    assert g.take_cold_lookup() and g.take_cold_lookup() and not g.take_cold_lookup()
    clock.now += 1.0
    assert g.take_cold_lookup() and not g.take_cold_lookup()
    assert all(SenderGuard(lookups_per_second=0).take_cold_lookup() for _ in range(100))  # 0: no limit


# ── CircuitBreaker ───────────────────────────────────────────────────────────

def test_breaker_opens_after_failures_in_a_row_and_closes_on_an_answer():
    clock = Clock()
    b = CircuitBreaker(failures=3, open_seconds=30, clock=clock)
    for _ in range(2):
        assert b.before_call("r") is None
        b.record("r", answered=False)
    b.record("r", answered=True)  # an answer resets the count
    for _ in range(3):
        assert b.before_call("r") is None
        b.record("r", answered=False)
    assert b.state("r") == "open" and b.before_call("r") == 30
    clock.now += 10
    assert b.before_call("r") == 20
    assert b.before_call("other") is None  # per registry
    clock.now += 20
    assert b.state("r") == "half-open"
    assert b.before_call("r") is None  # the one probe
    assert b.before_call("r") is not None  # others wait for it
    b.record("r", answered=True)
    assert b.state("r") == "closed" and b.before_call("r") is None


def test_breaker_reopens_when_the_probe_fails_and_gives_up_a_lost_probe():
    clock = Clock()
    b = CircuitBreaker(failures=1, open_seconds=30, clock=clock)
    b.record("r", answered=False)
    clock.now += 30
    assert b.before_call("r") is None  # probe
    b.record("r", answered=False)
    assert b.state("r") == "open" and b.before_call("r") == 30
    clock.now += 30
    assert b.before_call("r") is None  # probe, never reported back (cancelled)
    clock.now += 30
    assert b.before_call("r") is None  # given up: another probe


def test_breaker_off():
    b = CircuitBreaker(failures=0)
    for _ in range(10):
        b.record("r", answered=False)
    assert b.before_call("r") is None and b.state("r") == "closed"


# ── in the engine ────────────────────────────────────────────────────────────

@pytest.fixture
def h(use_cases_dir, composite_p12, pm_transport, registries, partner_key):
    return Harness(use_cases_dir, composite_p12, pm_transport, registries, partner_key)


async def test_open_circuit_answers_unavailable_without_calling(h):
    clock = Clock()
    h.engine.breaker = CircuitBreaker(failures=2, open_seconds=30, clock=clock)
    h.registries.handlers[(CSR_URL, None)] = lambda body: httpx.Response(503)  # the whole registry down

    # Its two sources fail in the first query: the circuit for the crop-sown-registry opens.
    status, body = await h.query(h.envelope())
    assert status == 200, body
    assert h.engine.breaker.state("crop-sown-registry") == "open"
    calls = len(h.registries.calls_to(CSR_URL))
    status, body = await h.query(h.envelope())
    assert status == 200, body  # optional sources: a partial answer, as before
    src = body["message"]["sources"]["crop_seasons"]
    assert src["status"] == "unavailable" and "not called" in src["detail"]
    assert len(h.registries.calls_to(CSR_URL)) == calls  # nothing sent to the registry
    assert body["message"]["sources"]["farmer"]["status"] == "ok"  # other registries unaffected

    # After the open time one call goes through; the registry answers again → closed.
    h.registries.handlers.pop((CSR_URL, None))
    clock.now += 30
    status, body = await h.query(h.envelope())
    assert status == 200, body
    assert h.engine.breaker.state("crop-sown-registry") == "closed"
    status, body = await h.query(h.envelope())
    assert {s["status"] for k, s in body["message"]["sources"].items()} == {"ok"}


async def test_one_failing_search_does_not_open_the_circuit_while_the_registry_answers(h):
    # Failures must be in a row: the season summaries' answers keep resetting the count.
    h.engine.breaker = CircuitBreaker(failures=3, open_seconds=30)
    h.registries.handlers[(CSR_URL, "spdci-extensions-agri:CropSeason")] = lambda body: httpx.Response(503)
    for _ in range(3):
        await h.query(h.envelope())
    # the season summaries keep answering: the registry is up, each query calls it
    assert h.engine.breaker.state("crop-sown-registry") == "closed"


async def test_open_circuit_on_a_mandatory_source_is_503_at_once(h):
    h.engine.breaker = CircuitBreaker(failures=1, open_seconds=30)

    def down(body):
        raise httpx.ConnectError("refused")

    h.registries.handlers[(FR_URL, None)] = down
    status, body = await h.query(h.envelope())
    assert status == 503 and body["message"]["sources"]["farmer"]["detail"] == "registry unreachable"
    calls = len(h.registries.calls_to(FR_URL))
    status, body = await h.query(h.envelope())
    assert status == 503 and body["message"]["error"]["code"] == "source_unavailable"
    assert "not called" in body["message"]["sources"]["farmer"]["detail"]
    assert len(h.registries.calls_to(FR_URL)) == calls


async def test_a_registry_refusal_does_not_open_the_circuit(h):
    h.engine.breaker = CircuitBreaker(failures=1, open_seconds=30)
    h.registries.handlers[(CSR_URL, "spdci-extensions-agri:CropSeason")] = lambda body: httpx.Response(403)
    await h.query(h.envelope())
    assert h.engine.breaker.state("crop-sown-registry") == "closed"


async def test_sender_id_pm_would_not_accept_is_rejected(h):
    status, body = await h.query(h.envelope(sender="bank a"))
    assert status == 400 and body["message"]["error"]["code"] == "invalid_envelope"


async def test_unknown_senders_are_throttled_and_not_cached(h, composite_p12, pm_keys):
    fetches = []

    def pm(request: httpx.Request):
        ref = request.url.path.rsplit("/", 1)[-1]
        fetches.append(ref)
        if ref in pm_keys:
            return httpx.Response(200, json={"keys": pm_keys[ref]})
        return httpx.Response(404, json={"detail": "not found"})

    h.engine.crypto = build_composite_crypto(
        partner_mgmt_api_url=PM_URL, signing_p12_path=composite_p12["path"],
        signing_p12_password=composite_p12["password"], signing_kid="composite-test",
        signing_algorithm="auto", allowed_algorithms="EdDSA,ES256,RS256", pm_transport=httpx.MockTransport(pm),
    )
    h.engine.senders = SenderGuard(lookups_per_second=0.001, burst=2)
    stranger = Key("x")

    # A made-up sender: one PM lookup, refused, and its "no keys" entry dropped.
    status, _ = await h.query(h.envelope(sender="bank-z", key=stranger, consent=None))
    assert status == 401 and fetches.count("PARTNER_BANK_Z") == 1
    assert h.engine.crypto.key_store._cache.get("PARTNER_BANK_Z") is None

    # The real partner: one more cold lookup (the bucket's last token), then known.
    status, _ = await h.query(h.envelope())
    assert status == 200
    # The bucket is empty: another made-up sender is refused without a PM call...
    before = len(fetches)
    status, body = await h.query(h.envelope(sender="bank-y", key=stranger, consent=None))
    assert status == 429 and body["message"]["error"]["code"] == "sender_lookup_throttled"
    assert len(fetches) == before
    # ...but the known partner is never throttled.
    for _ in range(3):
        status, _ = await h.query(h.envelope())
        assert status == 200
