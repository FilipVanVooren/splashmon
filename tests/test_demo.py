"""The demo feed produces valid, evolving snapshots."""

import asyncio
import time

from splashmon.demo import DemoSource, _DemoSession
from splashmon.types import ACTIVE_PHASES


async def test_demo_snapshots_are_wellformed():
    source = DemoSource(count=2, seed=7)
    first = await source.poll()
    assert len(first) == 2
    for snap in first:
        assert snap.online
        assert snap.engine.ready
        assert snap.model
        assert snap.engine.decode_tokens_total >= 0
        for session in snap.sessions:
            assert session.phase in ACTIVE_PHASES
            assert session.prompt_tokens > 0
            assert session.generated_tokens <= (session.max_new_tokens or float("inf"))
    await source.aclose()


async def test_demo_totals_never_decrease():
    source = DemoSource(count=1, seed=3)
    previous = None
    for _ in range(6):
        (snap,) = await source.poll()
        await asyncio.sleep(0.05)
        if previous is not None:
            assert snap.engine.decode_tokens_total >= previous
        previous = snap.engine.decode_tokens_total
    await source.aclose()


async def test_demo_session_completes_deterministically():
    """A session one token from its limit must finish on the next poll."""
    source = DemoSource(count=1, seed=5)
    server = source.servers[0]
    session = _DemoSession(time.time(), server.rng)
    session.phase = "decode"
    session.prompt_processed = session.prompt_tokens
    session.generated_tokens = session.max_new_tokens - 1
    server.sessions.append(session)

    before = server.completed
    (snap,) = await source.poll()
    assert snap.totals.completed == before + 1
    assert all(s.id != session.id for s in snap.sessions)
    await source.aclose()


async def test_demo_sessions_reach_prefill_and_decode():
    source = DemoSource(count=1, seed=11)
    seen_phases = set()
    for _ in range(30):
        (snap,) = await source.poll()
        seen_phases.update(s.phase for s in snap.sessions)
        await asyncio.sleep(0.02)
    assert seen_phases & {"prefill", "decode"}
    await source.aclose()
