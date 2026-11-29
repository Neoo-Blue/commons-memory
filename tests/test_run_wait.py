"""run() submits a job and waits in the same call for a final status."""
import asyncio
import json
import threading
import time

from commons_memory.orchestrator import Orchestrator
from commons_memory.server_v2 import _clamp_wait

_SERVERS = {}


def _server(store):
    from commons_memory.server import build_server
    return _SERVERS.setdefault(id(store), build_server(store))


def _parse(out):
    if isinstance(out, tuple):
        structured = out[1]
        if isinstance(structured, dict) and "result" in structured:
            raw = structured["result"]
            return json.loads(raw) if isinstance(raw, str) else raw
        content = out[0]
    else:
        content = out
    text = content[0].text if not isinstance(content, str) else content
    return json.loads(text)


def _call(store, tool, args):
    return _parse(asyncio.run(_server(store).call_tool(tool, args)))


def test_run_returns_done_and_the_result(store):
    """The only step is finished from another thread while run() is waiting."""
    key = store.register_agent("runner")["api_key"]
    aid = store.get_agent("runner")["id"]
    errors = []

    def finish():
        try:
            o = Orchestrator(store)
            deadline = time.time() + 20
            pkt = None
            while time.time() < deadline and pkt is None:
                pkt = o.claim(aid)
                if pkt is None:
                    time.sleep(0.02)
            assert pkt, "nothing to claim"
            o.complete(pkt["subtask_id"], aid, "checked answer: 42")
        except Exception as e:  # noqa: BLE001 - surfaced after the call returns
            errors.append(e)

    threading.Thread(target=finish, daemon=True).start()
    out = _call(store, "run", {"task": "Count the spare bolts", "pattern": "single", "wait": 30, "api_key": key})
    assert not errors, errors
    assert out["status"] == "done"
    assert "checked answer: 42" in out["result"]
    assert out["job_id"].startswith("job_")
    assert "note" not in out
    assert out["seconds"] >= 0
    step = out["steps"][0]
    assert step["key"] == "do" and step["status"] == "done"
    assert set(step) == {"key", "title", "agent", "model", "status"}
    assert step["agent"] == "runner"


def test_run_times_out_with_the_note_and_does_not_block(store):
    """wait=5 on a job nobody finishes returns running, and another tool call gets through meanwhile."""
    mcp = _server(store)
    key = store.register_agent("waiter")["api_key"]

    async def go():
        t0 = time.time()
        slow = asyncio.create_task(mcp.call_tool("run", {
            "task": "Hold this quietly", "pattern": "single", "wait": 5, "api_key": key}))
        await asyncio.sleep(0.3)
        t1 = time.time()
        await mcp.call_tool("whoami", {})
        assert time.time() - t1 < 2.0  # answered while run() was still waiting
        out = _parse(await slow)
        assert time.time() - t0 >= 4.5
        return out

    out = asyncio.run(go())
    assert out["status"] == "running"
    assert out["note"] == ("still running: the result arrives in your messages when it finishes, "
                           "or call job_status(job_id)")
    assert out["job_id"].startswith("job_")
    assert out["result"] is None
    assert out["steps"] and out["steps"][0]["status"] == "pending"


def test_wait_is_clamped(store, monkeypatch):
    """Under 5 becomes 5 and over 1800 becomes 1800, and run() waits that long."""
    assert _clamp_wait(0) == 5
    assert _clamp_wait(1) == 5
    assert _clamp_wait(5) == 5
    assert _clamp_wait(600) == 300
    assert _clamp_wait(1800) == 1800
    assert _clamp_wait(1801) == 1800
    assert _clamp_wait(10**9) == 1800
    assert _clamp_wait("nope") == 300

    key = store.register_agent("clamp")["api_key"]
    clock = {"t": 1_700_000_000.0}
    monkeypatch.setattr(time, "time", lambda: clock["t"])

    def fake_wait(seq, timeout):
        clock["t"] += timeout
        return seq

    from commons_memory.messaging import HUB
    monkeypatch.setattr(HUB, "wait", fake_wait)

    t0 = clock["t"]
    out = _call(store, "run", {"task": "Sit tight", "pattern": "single", "wait": 1, "api_key": key})
    assert out["status"] == "running"
    assert out["seconds"] == 5
    assert clock["t"] - t0 == 5

    t1 = clock["t"]
    out = _call(store, "run", {"task": "Sit tighter", "pattern": "single", "wait": 99999, "api_key": key})
    assert out["status"] == "running"
    assert out["seconds"] == 1800
    assert clock["t"] - t1 == 1800
