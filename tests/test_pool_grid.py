"""The Orchestration page's worker grid: each agent's seats, what runs in them, and the owner changing slots."""
import pytest

from commons_memory.orchestrator import Orchestrator
from commons_memory.providers import ProviderLayer
from commons_memory.routing import pool, set_slots
from commons_memory.store import CommonsError


def _agent(s, o, name, models, **prof):
    a = s.ensure_agent(name)
    ProviderLayer(s).sync_agent_models(a, [{"id": m, "name": m} for m in models])
    o.profiles.set(a, expertise={"general": 0.8}, **prof)
    return a


def test_the_pool_lists_each_seat_with_what_it_holds(store):
    o = Orchestrator(store)
    _agent(store, o, "claude", ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"], slots={"sonnet": 2, "opus": 1})
    dag = [{"key": f"p{i}", "type": "general", "title": f"part {i}", "body": "x", "deps": []} for i in range(3)]
    dag.append({"key": "after", "type": "general", "title": "after", "body": "x", "deps": ["p0"]})
    o.submit("a job", dag=dag, pattern="parallel")
    (w,) = pool(store)
    seats = {s["key"]: s for s in w["seats"]}
    assert w["agent"] == "claude" and w["total"] == 3 and w["busy"] == 3      # "after" waits on p0: it holds no slot
    assert seats["sonnet"]["cap"] == 2 and len(seats["sonnet"]["steps"]) == 2 and seats["sonnet"]["models"] == ["claude-sonnet-5-5"]
    assert len(seats["opus"]["steps"]) == 1 and seats["*"]["models"] == ["claude-haiku-5-5"] and seats["*"]["cap"] is None


def test_the_owner_sets_and_removes_a_models_slots(store):
    o = Orchestrator(store)
    _agent(store, o, "grok-build", ["grok-4.6", "grok-4.6-fast"])
    assert set_slots(store, "grok-build", "grok-4.6-fast", 3) == {"ok": True, "slots": {"grok-4.6-fast": 3, "*": 1}, "total": 4}
    assert o.profiles.get("grok-build")["profile"]["max_concurrent"] == 4
    assert set_slots(store, "grok-build", "grok-4.6-fast", None)["slots"] == {"*": 1}
    for bad in ((" ", 1), ("x", 0), ("x", 9)):
        with pytest.raises(CommonsError):
            set_slots(store, "grok-build", *bad)
    with pytest.raises(CommonsError, match="unknown agent"):
        set_slots(store, "nobody", "x", 1)


def test_the_page_and_api_carry_the_grid(store):
    from commons_memory.dashboard import OWNER_ONLY, PAGE
    assert "orWorker" in PAGE and "would reset unused" in PAGE and ".or-pips" in PAGE
    assert any("/api/pool/slots".startswith(p) for p in OWNER_ONLY)           # an agent on the LAN can't raise its own slots
