"""Task breakdown of a job: the planning step, the DAG, and per-subtask target/effort/rationale/timeline/cost/outputs."""
from __future__ import annotations

import json

from .store import CommonsError, Store


def _j(x, d):
    try:
        return json.loads(x) if x else d
    except (TypeError, ValueError):
        return d


_PLAIN = (
    (r"^policy (\w+): (\w+) effort, (\w+) tier$", r"\1 work starts at \2 effort on the \3 tier of models."),
    (r"^difficulty (\w+) \((.+)\) -> (\w+)$", r"This step looks \1 (\2), so the effort was set to \3."),
    (r"^card: (\w+) criticality x (\w+) difficulty \((.+)\) -> (\w+) tier, (\w+) effort$",
     r"It is marked \1 criticality and looks \2 (\3), so it goes to the \4 tier at \5 effort."),
    (r"^retry ladder: attempt (\d+) after (.+) -> (\w+) effort$", r"Attempt \1, after the last one ended in \2: the effort was raised to \3."),
    (r"^retry ladder: effort already (\w+) -> stronger model$", r"The effort was already at \1, so a stronger model was chosen."),
    (r"^budget: (.+) left -> cost-first$", r"Only \1 of the budget is left, so cost came first."),
    (r"^mode ([\w-]+): (.+?) / (.+) \(quality ([\d.]+), \$([\d.]+)/M, (.+)\)$",
     r"Best fit in \1 mode: \2 on \3, with a quality score of \4 out of 1, at $\5 per million tokens; it is \6."),
    (r"^(.+): (\d+)% of its usage would expire unused$", r"\1 has \2% of its usage about to reset unused, so it was preferred."),
    (r"^(.+): all its slots are busy$", r"Every worker that fits was busy, so this waits in line for \1."),
    (r"^(.+): its usage window is used up$", r"\1 is out of usage for this model, and nobody else could take it."),
    (r"^review by a different model family than the author \((.+)\)$", r"The check goes to a different model family than the author (\1)."),
    (r"^(model|effort) (.+), chosen by the sender$", r"The sender chose the \1: \2."),
)


def plain(reason: str) -> str:
    """One routing reason as a sentence a person can read; an unknown one is shown as it was written."""
    import re
    for pat, rep in _PLAIN:
        if re.match(pat, reason):
            out = re.sub(pat, rep, reason)
            return out[:1].upper() + out[1:]
    return reason


def breakdown(s: Store, job_id: str, result_chars: int = 600) -> dict:
    j = s.q("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not j:
        raise CommonsError(f"no job {job_id}")
    j = dict(j[0])
    name = lambda a: s.label(a)[1] if a else None  # noqa: E731
    subs = [dict(r) for r in s.q("SELECT * FROM subtasks WHERE job_id=? ORDER BY created_at", (job_id,))]
    key_of = {x["id"]: x["key"] for x in subs}
    nodes, edges = [], []
    for st in subs:
        dec = [dict(r) for r in s.q("SELECT * FROM routing_decisions WHERE subtask_id=? ORDER BY created_at", (st["id"],))]
        use = s.q("SELECT COALESCE(SUM(tokens_in),0) ti, COALESCE(SUM(tokens_out),0) tou, COALESCE(SUM(cost),0) c "
                  "FROM usage WHERE subtask_id=?", (st["id"],))[0]
        tl = [{"at": r["ts"], "by": name(r["agent_id"]), "event": r["action"], "detail": (r["detail"] or "")[:200]}
              for r in s.q("SELECT * FROM audit WHERE target=? AND action<>'work.changes' ORDER BY ts", (st["id"],))]
        for ts, ev in ((st["created_at"], "created"), (st["started_at"], "started"),
                       (st["updated_at"] if st["status"] in ("done", "failed", "cancelled") else None, st["status"])):
            if ts:
                tl.append({"at": ts, "by": None, "event": ev, "detail": ""})
        tl.sort(key=lambda x: x["at"])
        try:
            from .drive import Drive
            arts = Drive(s, backend=object()).artifacts(st["id"])  # metadata only; no blob access needed
        except Exception:  # noqa: BLE001
            arts = []
        last = dec[-1] if dec else {}
        try:
            from .workspace import changes as ws_changes
            chg = ws_changes(s, st["id"], diff_chars=20000)
        except Exception:  # noqa: BLE001
            chg = None
        nodes.append({
            "id": st["id"], "key": st["key"], "type": st["type"], "title": st["title"], "status": st["status"],
            "priority": st["priority"], "agent": name(st["claimed_by"] or st["assigned_agent"] or last.get("agent_id")),
            "model": last.get("model"), "effort": last.get("level"), "difficulty": last.get("difficulty"),
            "rationale": last.get("rationale"),
            # why this agent and model: each reason on its own line, then who else was weighed and what counted against them
            "why": [plain(x) for x in (last.get("rationale") or "").split("; ") if x],
            "considered": [{"agent": name(a.get("agent")) or a.get("agent"), "model": a.get("model"),
                            "score": a.get("util"), "presence": a.get("presence"), "notes": a.get("notes") or []}
                           for a in _j(last.get("alternatives"), [])],
            "attempts": st["attempts"], "max_attempts": st["max_attempts"],
            "escalations": [{"attempt": d["attempt"], "model": d["model"], "effort": d["level"], "outcome": d["outcome"],
                             "agent": name(d["agent_id"])} for d in dec],
            "gate_of": key_of.get(st["gate_of"]) if st["gate_of"] else None, "verdict": _j(st["verdict"], st["verdict"]),
            "tokens": {"in": use["ti"], "out": use["tou"]}, "cost": round(float(use["c"] or 0), 5),
            "result": (st["result"] or "")[:result_chars], "result_truncated": len(st["result"] or "") > result_chars,
            "timeline": tl, "artifacts": arts, "changes": chg,
            "excluded_agents": [name(a) for a in _j(st["excluded_agents"], [])]})
        for d in _j(st["deps"], []):
            edges.append({"from": key_of.get(d, d), "to": st["key"], "kind": "dep"})
        if st["gate_of"]:
            edges.append({"from": key_of.get(st["gate_of"]), "to": st["key"], "kind": "review"})
    plan = [{"at": r["ts"], "by": name(r["agent_id"]), "event": r["action"], "detail": (r["detail"] or "")[:2000]}
            for r in s.q("SELECT * FROM audit WHERE target=? ORDER BY ts", (job_id,))]
    counts: dict[str, int] = {}
    for n in nodes:
        counts[n["status"]] = counts.get(n["status"], 0) + 1
    # one job-wide timeline: every part's events, who did them, and the code changes recorded with them
    timeline = sorted([{"at": e["at"], "part": n["key"], "by": e["by"] or n["agent"], "event": e["event"], "detail": e["detail"]}
                       for n in nodes for e in n["timeline"]]
                      + [{"at": n["changes"].get("ts") or 0, "part": n["key"], "by": n["changes"].get("by"), "event": "changed code",
                          "detail": f"{len(n['changes'].get('files') or [])} file(s)"
                                    + (f", commit {n['changes']['commit'][:10]} ({n['changes'].get('verified')})"
                                       if n["changes"].get("commit") else "")}
                         for n in nodes if n["changes"]], key=lambda e: float(e["at"] or 0))
    ids = [job_id] + [n["id"] for n in nodes]
    ph = ",".join("?" * len(ids))
    decisions = [{"id": r["id"], "summary": r["summary"], "by": name(r["agent_id"]), "at": r["created_at"]} for r in s.q(
        f"SELECT DISTINCT i.id, i.summary, i.agent_id, i.created_at FROM items i JOIN relations r ON (r.src=i.id OR r.dst=i.id) "
        f"WHERE i.kind='decision' AND (r.src IN ({ph}) OR r.dst IN ({ph})) ORDER BY i.created_at", ids + ids)]
    try:
        from .workspace import files as ws_files
        from .workspace import folder as ws_folder
        workspace = {"folder": ws_folder(job_id), "files": ws_files(s, job_id)}
    except Exception:  # noqa: BLE001
        workspace = {"folder": None, "files": []}
    return {"job": {"id": j["id"], "title": j["title"], "body": (j["body"] or "")[:2000], "pattern": j["pattern"],
                    "status": j["status"], "priority": j.get("priority"), "project": s.project_name(j["project_id"]) if j["project_id"] else None,
                    "budget": _j(j["budget"], {}), "used": _j(j["used"], {}), "after": _j(j.get("after_jobs"), []),
                    "submitted_by": name(j["submitted_by"]), "created_at": j["created_at"], "updated_at": j["updated_at"]},
            "planning": {"pattern": j["pattern"], "events": plan,
                         "summary": f"{len(nodes)} subtasks, {len(edges)} edges, pattern {j['pattern']}"},
            "nodes": nodes, "edges": edges, "counts": counts, "timeline": timeline, "decisions": decisions,
            "workspace": workspace, "agents": sorted({n["agent"] for n in nodes if n["agent"]}),
            "totals": {"cost": round(sum(n["cost"] for n in nodes), 5),
                       "tokens": sum(n["tokens"]["in"] + n["tokens"]["out"] for n in nodes)}}
