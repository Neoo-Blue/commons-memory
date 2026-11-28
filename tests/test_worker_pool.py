"""The worker pool: every agent's every model is a seat with its own number of slots, and usage that would expire
unused is spent first."""
import time
from collections import Counter

import pytest

from commons_memory import quota as Q
from commons_memory import settings
from commons_memory.orchestrator import Orchestrator
from commons_memory.providers import ProviderLayer
from commons_memory.routing import Router, slot_caps
from commons_memory.store import CommonsError


def _agent(s, o, name, models, **prof):
    a = s.ensure_agent(name)
    ProviderLayer(s).sync_agent_models(a, [{"id": m, "name": m} for m in models])
    o.profiles.set(a, expertise={"general": 0.8}, **prof)
    return a


def _parts(o, n):
    dag = [{"key": f"p{i}", "type": "general", "title": f"part {i}", "body": f"part {i}", "deps": []} for i in range(n)]
    return o.submit("a job in parts", dag=dag, pattern="parallel")["job_id"]


def _seats(s, job):
    rt = Router(s)
    return Counter((r["assigned_agent"], rt.current(r["id"])["model"].split("/", 1)[-1])
                   for r in s.q("SELECT id, assigned_agent FROM subtasks WHERE job_id=?", (job,)))


def test_slots_name_models_by_part_of_the_id_and_sum_to_the_total(store):
    o = Orchestrator(store)
    a = _agent(store, o, "claude", ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"],
               slots={"Sonnet": 3, "opus": 1, "*": 1})
    row = store.get_agent(a)
    assert slot_caps(row, "claude/claude-sonnet-5-5") == (3, 5)
    assert slot_caps(row, "claude/claude-opus-5-5") == (1, 5)
    assert slot_caps(row, "claude/claude-haiku-5-5") == (1, 5)  # "*" covers the rest
    assert slot_caps(store.get_agent(_agent(store, o, "plain", ["m"])), "plain/m") == (None, 2)
    with pytest.raises(CommonsError, match="whole numbers"):
        o.profiles.set(a, slots={"sonnet": -1})


def test_parallel_parts_fill_each_models_slots_then_move_to_the_next_worker(store):
    o = Orchestrator(store)
    c = _agent(store, o, "claude", ["claude-sonnet-5-5", "claude-opus-5-5"], slots={"sonnet": 2, "opus": 1})
    g = _agent(store, o, "grok-build", ["grok-4.6"], slots={"*": 2})
    seats = _seats(store, _parts(o, 5))
    assert sum(seats.values()) == 5
    assert seats[(c, "claude-sonnet-5-5")] == 2 and seats[(c, "claude-opus-5-5")] == 1 and seats[(g, "grok-4.6")] == 2
    # a second job arrives while those five still hold their slots: it queues, and no seat is skipped as "free"
    held = o._inflight()  # rebuilt from the database, model by model, for whatever job is allocated next
    assert held == {(c, "claude/claude-sonnet-5-5"): 2, (c, "claude/claude-opus-5-5"): 1, (g, "grok-build/grok-4.6"): 2}
    assert Q.covers("grok:product:grokbuild", "grok-build/grok-4.6")  # an agent-wide window covers every model


def test_a_step_waiting_on_other_work_holds_no_slot(store):
    o = Orchestrator(store)
    _agent(store, o, "solo", ["m-1"], slots={"*": 1})
    dag = [{"key": "a", "type": "general", "title": "a", "body": "a", "deps": []},
           {"key": "b", "type": "general", "title": "b", "body": "b", "deps": ["a"]}]
    o.submit("two steps in a row", dag=dag, pattern="pipeline")
    assert sum(o._inflight().values()) == 1


def test_a_scoped_window_limits_only_its_own_models(store):
    assert Q.covers("antigravity:claude_and_gpt_models:weekly", "antigravity/claude-opus-5-5-medium")
    assert Q.covers("antigravity:claude_and_gpt_models:weekly", "gpt-6")
    assert not Q.covers("antigravity:claude_and_gpt_models:weekly", "antigravity/gemini-4-neon")
    assert Q.covers("claude:weekly_scoped:fable", "claude-fable-5-2") and not Q.covers("claude:weekly_scoped:fable", "claude-opus-5-5")
    assert Q.covers("claude:seven_day", "anything")


def test_room_ahead_of_pace_is_what_would_expire_unused(store):
    settings.put(store, "reserve_pct", 0)
    a = store.ensure_agent("agy")
    day = 86400
    Q.report(store, a, [{"window": "antigravity:claude_and_gpt_models:weekly", "used_pct": 40, "resets_at": time.time() + 0.7 * day},
                        {"window": "antigravity:gemini_models:weekly", "used_pct": 100, "resets_at": time.time() + 3 * day}])
    room, ahead = Q.model_room(store, a, "agy/claude-opus-5-5-medium")
    assert room == pytest.approx(0.6) and ahead == pytest.approx(0.5, abs=0.01)  # 60% left, a tenth of the week to go
    assert Q.model_room(store, a, "agy/gemini-4-neon") == (0.0, 0.0)
    assert Q.model_room(store, store.ensure_agent("silent"), "x") == (None, 0.0)


def test_usage_about_to_expire_is_spent_first_and_a_used_up_group_is_skipped(store):
    settings.put(store, "reserve_pct", 0)
    settings.put(store, "quota_routing", True)
    o = Orchestrator(store)
    a = _agent(store, o, "antigravity", ["gemini-4-neon", "claude-sonnet-5-5-medium"], max_concurrent=4)
    b = _agent(store, o, "grok-build", ["grok-4.6"], max_concurrent=4)
    day = 86400
    Q.report(store, a, [{"window": "antigravity:gemini_models:weekly", "used_pct": 100, "resets_at": time.time() + 3 * day},
                        {"window": "antigravity:claude_and_gpt_models:weekly", "used_pct": 10, "resets_at": time.time() + 0.5 * day}])
    Q.report(store, b, [{"window": "grok:weekly_all", "used_pct": 10, "resets_at": time.time() + 6.5 * day}])
    job = _parts(o, 1)
    assert _seats(store, job) == Counter({(a, "claude-sonnet-5-5-medium"): 1})
    assert "would expire unused" in store.q("SELECT rationale FROM routing_decisions WHERE job_id=?", (job,))[0]["rationale"]


def test_the_breakdown_says_why_each_step_got_its_model_and_who_else_was_weighed(store):
    from commons_memory.breakdown import breakdown
    from commons_memory.dashboard import PAGE
    o = Orchestrator(store)
    _agent(store, o, "claude", ["claude-sonnet-5-5"], slots={"sonnet": 1})
    _agent(store, o, "grok-build", ["grok-4.6"], slots={"*": 1})
    nodes = breakdown(store, _parts(o, 2))["nodes"]
    assert all(n["why"] and n["considered"] for n in nodes)
    assert {n["agent"] for n in nodes} == {"claude", "grok-build"}
    busy = [c for n in nodes for c in n["considered"] if "all its slots are busy" in c["notes"]]
    assert busy and busy[0]["agent"] in ("claude", "grok-build")  # the second part shows why the first worker was passed over
    assert "Why these models" in PAGE and "Also considered" in PAGE
    why = " ".join(nodes[0]["why"])
    assert "work starts at" in why and "Best fit in" in why and "per million tokens" in why and "->" not in why
