"""The poll loop, driven one tick at a time against a clock the test owns."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.mast import watcher as watcher_module
from custom_components.mast.api import MastError, MastRateLimited
from custom_components.mast.const import POLL_BUDGET_PER_MIN
from custom_components.mast.watcher import MastWatcher


class Clock:
    """Stands in for time.monotonic."""

    def __init__(self) -> None:
        """Start well past zero, as a real monotonic clock does."""
        self.now = 1000.0

    def __call__(self) -> float:
        """Return the current fake time."""
        return self.now


class Client:
    """Answers status calls with whatever the test queued, else "delivered"."""

    def __init__(self) -> None:
        """Start with no calls and no failure."""
        self.calls: list[str] = []
        self.fail: Exception | None = None

    async def status(self, message_id: str) -> dict[str, str]:
        """Record the call, then raise or answer."""
        self.calls.append(message_id)
        if self.fail is not None:
            raise self.fail
        return {"state": "delivered"}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Replace the watcher's clock, and leave the event loop's alone."""
    fake = Clock()
    monkeypatch.setattr(watcher_module, "time", SimpleNamespace(monotonic=fake))
    return fake


@pytest.fixture
def client() -> Client:
    """Return a client that records its calls."""
    return Client()


@pytest.fixture
def watcher(clock: Clock, client: Client, monkeypatch: pytest.MonkeyPatch):
    """Return a watcher whose loop never starts; tests call _tick themselves."""
    hass = SimpleNamespace(bus=SimpleNamespace(async_fire=lambda *a, **k: None))
    made = MastWatcher(hass, client, "ops")
    monkeypatch.setattr(made, "start", lambda: None)
    return made


async def test_no_minute_holds_more_polls_than_the_budget(watcher, clock, client):
    """Many pages opened at once stay inside the budget in every 60 seconds."""
    for n in range(40):
        watcher.track(f"msg_{n}", "t", "")
    polled_at: list[float] = []
    for _ in range(300):
        clock.now += 1.0
        before = len(client.calls)
        await watcher._tick()
        polled_at += [clock.now] * (len(client.calls) - before)

    assert len(polled_at) > POLL_BUDGET_PER_MIN
    for start in polled_at:
        in_window = [t for t in polled_at if start <= t < start + 60.0]
        assert len(in_window) <= POLL_BUDGET_PER_MIN


async def test_rate_limit_stops_the_rest_of_the_tick(watcher, clock, client):
    """After a 429 no other page is polled until the pause is over."""
    for n in range(5):
        watcher.track(f"msg_{n}", "t", "")
    client.fail = MastRateLimited(20)
    clock.now += 5.0
    await watcher._tick()
    assert len(client.calls) == 1

    clock.now += 19.0
    await watcher._tick()
    assert len(client.calls) == 1

    clock.now += 2.0
    client.fail = None
    await watcher._tick()
    assert len(client.calls) == 6


async def test_old_page_expires_while_polls_fail(watcher, clock, client):
    """A page past the watch cap is dropped even if no poll ever succeeds."""
    page = watcher.track("msg_a", "t", "")
    client.fail = MastError("unreachable")
    clock.now += 60.0
    await watcher._tick()
    assert watcher.has_open_page

    waiter = asyncio.ensure_future(watcher.wait_for(page, 3600))
    await asyncio.sleep(0)
    clock.now += watcher_module._MAX_WATCH_SECS
    await watcher._tick()
    assert not watcher.has_open_page
    assert (await waiter)["timed_out"] is True


async def test_old_page_expires_while_paused(watcher, clock, client):
    """A rate-limit pause does not keep an expired page open."""
    watcher.track("msg_a", "t", "")
    clock.now += watcher_module._MAX_WATCH_SECS + 1
    watcher._paused_until = clock.now + 30
    await watcher._tick()
    assert not watcher.has_open_page
    assert client.calls == []


async def test_timed_out_wait_leaves_nothing_on_the_page(watcher):
    """A caller that gave up is not kept on the page."""
    page = watcher.track("msg_a", "t", "")
    for _ in range(3):
        result = await watcher.wait_for(page, 0.01)
        assert result["timed_out"] is True
    assert page.waiters == []


async def test_cancelled_wait_leaves_nothing_on_the_page(watcher):
    """A cancelled script is not kept on the page either."""
    page = watcher.track("msg_a", "t", "")
    task = asyncio.ensure_future(watcher.wait_for(page, 3600))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert page.waiters == []
