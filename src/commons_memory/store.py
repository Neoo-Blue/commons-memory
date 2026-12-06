"""SQLite system of record: memories, entities, relations, sessions, agents, inbox, decisions.

Every record has a stable prefixed id (mem_, ent_, rel_, ses_, agt_, prj_, tsk_, ...).
Relations can link any two ids, so memories, code entities, sessions and agents share one graph.
"""
from __future__ import annotations

import hashlib
import contextlib
import json
import os
import re
import secrets as pysecrets
import sqlite3
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .embed import Embedder, cosine, get_embedder, pack, unpack
from .ids import estimate_tokens, iso, new_id, now
from .redact import redact

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA journal_size_limit=67108864;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS agents(
  id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, vendor TEXT, model TEXT,
  description TEXT, capabilities TEXT, key_hash TEXT, a2a_url TEXT, created_at REAL, last_seen REAL);
CREATE TABLE IF NOT EXISTS projects(
  id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, root TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS items(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, project_id TEXT, agent_id TEXT, session_id TEXT,
  title TEXT, summary TEXT, content TEXT, tags TEXT, meta TEXT,
  subject TEXT, predicate TEXT, value TEXT,
  conflict INTEGER DEFAULT 0, superseded_by TEXT, authenticated INTEGER DEFAULT 0,
  created_at REAL, updated_at REAL);
CREATE INDEX IF NOT EXISTS items_kind ON items(kind, created_at);
CREATE INDEX IF NOT EXISTS items_created ON items(created_at);
CREATE INDEX IF NOT EXISTS items_proj ON items(project_id, created_at);
CREATE INDEX IF NOT EXISTS items_fact ON items(subject, predicate);
CREATE INDEX IF NOT EXISTS items_sess ON items(session_id, created_at);
CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(item_id UNINDEXED, title, summary, content, tags,
  tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS embeddings(item_id TEXT PRIMARY KEY, model TEXT, vec BLOB);
CREATE TABLE IF NOT EXISTS entities(
  id TEXT PRIMARY KEY, type TEXT NOT NULL, name TEXT NOT NULL, project_id TEXT, path TEXT,
  line INTEGER, meta TEXT, created_at REAL,
  UNIQUE(type, name, project_id, path));
CREATE INDEX IF NOT EXISTS entities_name ON entities(name);
CREATE TABLE IF NOT EXISTS relations(
  id TEXT PRIMARY KEY, src TEXT NOT NULL, dst TEXT NOT NULL, type TEXT NOT NULL, meta TEXT,
  agent_id TEXT, created_at REAL, UNIQUE(src, dst, type));
CREATE INDEX IF NOT EXISTS rel_src ON relations(src);
CREATE INDEX IF NOT EXISTS rel_dst ON relations(dst);
CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY, agent_id TEXT, project_id TEXT, goal TEXT, status TEXT, state TEXT,
  created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS inbox(
  id TEXT PRIMARY KEY, kind TEXT, from_agent TEXT, to_agent TEXT, project_id TEXT, body TEXT,
  context_ids TEXT, status TEXT, result TEXT, claimed_by TEXT, created_at REAL, updated_at REAL);
CREATE INDEX IF NOT EXISTS inbox_to ON inbox(to_agent, status);
CREATE TABLE IF NOT EXISTS conflicts(
  id TEXT PRIMARY KEY, a TEXT, b TEXT, subject TEXT, predicate TEXT, status TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS secret_refs(
  ref TEXT PRIMARY KEY, description TEXT, project_id TEXT, allowed_agents TEXT, max_ttl INTEGER,
  created_by TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS leases(
  id TEXT PRIMARY KEY, ref TEXT, agent_id TEXT, scope TEXT, purpose TEXT, expires_at REAL,
  revoked INTEGER DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent_id TEXT, action TEXT, target TEXT, detail TEXT,
  prev TEXT, hash TEXT);
"""


PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,63}")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")  # control characters and Unicode line separators
# One fixed bigint: pg_advisory_xact_lock(integer) does not exist, and every hub process must share this key.
_AUDIT_CHAIN_LOCK = "SELECT pg_advisory_xact_lock(748213651::bigint)"


class CommonsError(Exception):
    pass


def default_db_path() -> str:
    return os.environ.get("COMMONS_DB") or str(Path.home() / ".commons" / "commons.db")


def _j(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _agent_name(name) -> None:
    """An agent name is one line: Canon's change lines, and every list of who did what, print it as written."""
    if CONTROL.search(str(name or "")):
        raise CommonsError(f"an agent name is one line of text with no control characters, not {name!r}")


class Store:
    _sqlite_vec: bool = False

    def __init__(self, path: str | None = None, embedder: Embedder | None | str = "auto"):
        from .pgcompat import PgDB, is_pg
        self.path = path or default_db_path()
        self.dialect = "postgres" if is_pg(self.path) else "sqlite"
        if self.dialect == "postgres":
            self.db = PgDB(self.path)
        else:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self.db = _sqlite_connect(self.path)
        self._sqlite_vec = bool(self.dialect == "sqlite" and _has_sqlite_vec(self.db))
        self.lock = threading.RLock()
        self._tl = threading.local()  # per-thread flags: one agent's bulk import must not change another's writes
        key = self.path if is_pg(self.path) or self.path == ":memory:" else os.path.realpath(self.path)
        self._reindexing = _REINDEX_LOCKS.setdefault(key, threading.Lock())  # shared by every Store on this database
        self._readers = self.dialect == "sqlite" and self.path != ":memory:" and \
            os.environ.get("COMMONS_SQLITE_READERS", "0") == "1"
        self.db.executescript(SCHEMA)
        from .schema_v2 import migrate
        migrate(self.db)
        from .facts import add_columns
        from .projects import COLUMNS as PROJECT_COLUMNS
        add_columns(self.db, [("audit", "prev", "TEXT"), ("audit", "hash", "TEXT")] + PROJECT_COLUMNS)
        self._backfill_audit_chain()
        from .canon import migrate as canon_migrate
        canon_migrate(self)  # once: Canon facts move onto their one global timeline
        self.embedder = get_embedder() if embedder == "auto" else (
            get_embedder(embedder) if isinstance(embedder, str) else embedder)
        self._pgvec = False
        if self.dialect == "postgres" and self.embedder:
            dim = self.embedder.dim
            have = self.q("SELECT value FROM meta WHERE key='pgvector_dim'")
            if not have:
                self.db.execute(f"ALTER TABLE embeddings ADD COLUMN IF NOT EXISTS v vector({int(dim)})")
                self.db.execute("CREATE INDEX IF NOT EXISTS emb_hnsw ON embeddings USING hnsw (v vector_cosine_ops)")
                self.x("INSERT OR REPLACE INTO meta VALUES('pgvector_dim', ?)", (str(dim),))
                have = [{"value": str(dim)}]
            self._pgvec = have[0]["value"] == str(dim)  # different-dim embedder -> fall back to python cosine

    def sync_vectors(self) -> int:
        """Postgres: fill the pgvector column from stored embeddings (after a migration)."""
        if not self._pgvec:
            return 0
        n = 0
        for r in self.q("SELECT item_id, vec FROM embeddings WHERE v IS NULL AND model=?", (self.embedder.name,)):
            self.x("UPDATE embeddings SET v=?::vector WHERE item_id=?", (_vecstr(unpack(r["vec"])), r["item_id"]))
            n += 1
        return n

    @property
    def defer_embed(self) -> bool:
        """Bulk writers (imports, sweeps) skip per-item embedding and reindex() once; per thread, so a concurrent
        remember() from another agent still embeds immediately."""
        return getattr(self._tl, "defer_embed", False)

    @defer_embed.setter
    def defer_embed(self, v: bool) -> None:
        self._tl.defer_embed = v

    # ------------------------------------------------------------------ helpers
    def q(self, sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
        """Reads go to a per-thread connection so agents read in parallel (WAL: readers never wait for each other or
        the writer). Inside a transaction or while this thread holds the lock, read on the writer connection so a
        read-check-write sequence sees its own uncommitted rows."""
        if self._readers and not self.db.in_transaction and not self.lock._is_owned():
            c = getattr(self._tl, "rdb", None)
            if c is None:
                c = self._tl.rdb = _sqlite_connect(self.path)
                c.execute("PRAGMA query_only=1")
            return c.execute(sql, tuple(args)).fetchall()
        with self.lock:
            return self.db.execute(sql, tuple(args)).fetchall()

    def x(self, sql: str, args: Iterable = ()) -> None:
        with self.lock:
            self.db.execute(sql, tuple(args))

    @contextlib.contextmanager
    def tx(self):
        """One atomic write: everything inside commits together or not at all. Re-entrant, and it joins a transaction
        that is already open (the caller then owns the commit)."""
        with self.lock:
            if getattr(self.db, "in_transaction", False):
                yield
                return
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def _lock_audit_chain(self) -> None:
        """Serialize chain writers until the surrounding transaction ends. SQLite already does this with BEGIN IMMEDIATE."""
        if self.dialect == "postgres":
            self.q(_AUDIT_CHAIN_LOCK)

    def _audit_prev(self) -> str:
        """The hash the next row must point at: the latest row, or the prune anchor when the table is empty."""
        rows = self.q("SELECT hash FROM audit ORDER BY id DESC LIMIT 1")
        if rows:
            return rows[0]["hash"] or ""
        anc = self.q("SELECT value FROM meta WHERE key='audit_anchor'")
        return (anc[0]["value"] or "") if anc else ""

    def _backfill_audit_chain(self) -> None:
        """A hub upgraded from before the chain links its existing rows once, in id order. Only a log with no chained
        row at all qualifies: re-signing a hash blanked later would launder an edit."""
        if not self.q("SELECT 1 FROM audit LIMIT 1") or self.q("SELECT 1 FROM audit WHERE hash IS NOT NULL LIMIT 1"):
            return
        from .auditexport import chain_hash
        with self.tx():
            self._lock_audit_chain()
            prev, last_id = "", 0
            while rows := self.q("SELECT id, ts, agent_id, action, target, detail FROM audit WHERE id>? ORDER BY id "
                                 "LIMIT 2000", (last_id,)):
                for r in rows:
                    last_id, digest = r["id"], chain_hash(prev, r["ts"], r["agent_id"], r["action"], r["target"], r["detail"])
                    self.x("UPDATE audit SET prev=?, hash=? WHERE id=?", (prev, digest, r["id"]))
                    prev = digest

    def audit(self, agent_id: str | None, action: str, target: str = "", detail: Any = None) -> None:
        """Append one row linked to the previous hash. One tip read, in the same write transaction as the insert."""
        from .auditexport import chain_hash
        detail_s = _j(detail) if detail is not None else None
        ts = now()
        with self.tx():
            self._lock_audit_chain()
            prev = self._audit_prev()
            digest = chain_hash(prev, ts, agent_id, action, target, detail_s)
            self.x("INSERT INTO audit(ts,agent_id,action,target,detail,prev,hash) VALUES(?,?,?,?,?,?,?)",
                   (ts, agent_id, action, target, detail_s, prev, digest))

    # ------------------------------------------------------------------ agents
    def register_agent(self, name: str, vendor: str = "", model: str = "", description: str = "",
                       capabilities: list[str] | None = None, a2a_url: str = "",
                       issue_key: bool = True, issued_by: str = "") -> dict:
        _agent_name(name)
        existing = self.get_agent(name)
        key = f"cmk_{pysecrets.token_urlsafe(24)}" if issue_key else None
        if existing:
            self.x("UPDATE agents SET vendor=COALESCE(NULLIF(?,''),vendor), model=COALESCE(NULLIF(?,''),model),"
                   " description=COALESCE(NULLIF(?,''),description), capabilities=?, a2a_url=COALESCE(NULLIF(?,''),a2a_url),"
                   " key_hash=COALESCE(?,key_hash) WHERE id=?",
                   (vendor, model, description, _j(capabilities or json.loads(existing.get("capabilities") or "[]")),
                    a2a_url, _hash_key(key) if key else None, existing["id"]))
            aid = existing["id"]
        else:
            k = name.strip().casefold()
            if any(k == str(r["name"]).strip().casefold() for r in self.q("SELECT name FROM agents")):
                raise CommonsError(f"{name!r} is another agent's name in other letters (names ignore case): pick "
                                   "another")
            if any(k == str(r["display"]).casefold() for r in self.q("SELECT display FROM agents WHERE display IS NOT NULL")):
                raise CommonsError(f"{name!r} is another agent's display name: pick another name")
            aid = new_id("agt")
            self.x("INSERT INTO agents(id,name,vendor,model,description,capabilities,key_hash,a2a_url,created_at,last_seen)"
                   " VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (aid, name, vendor, model, description, _j(capabilities or []),
                    _hash_key(key) if key else None, a2a_url, now(), now()))
        self.audit(aid, "agent.register", aid, {"key": bool(key), "by": issued_by} if key else None)
        out = {"id": aid, "name": name}
        if key:
            out["api_key"] = key
            out["note"] = "Store this key; it is shown once and only its hash is kept."
        return out

    def get_agent(self, name_or_id: str) -> dict | None:
        r = self.q("SELECT * FROM agents WHERE id=? OR name=?", (name_or_id, name_or_id))
        return dict(r[0]) if r else None

    def ensure_agent(self, name: str) -> str:
        _agent_name(name)
        a = self.get_agent(name)
        if a:
            self.x("UPDATE agents SET last_seen=? WHERE id=?", (now(), a["id"]))
            return a["id"]
        try:
            return self.register_agent(name, issue_key=False)["id"]
        except Exception as e:  # noqa: BLE001 - another process/thread registered it first (fresh DB race)
            a = self.get_agent(name)
            if a:  # the loser may hit the look-alike-name guard, not the unique index: either way the row is its own
                return a["id"]
            raise

    def authenticate(self, api_key: str) -> dict | None:
        r = self.q("SELECT * FROM agents WHERE key_hash=?", (_hash_key(api_key),))
        return dict(r[0]) if r else None

    def list_agents(self) -> list[dict]:
        return [{k: r[k] for k in ("id", "name", "vendor", "model", "description", "a2a_url")}
                | {"capabilities": json.loads(r["capabilities"] or "[]"), "last_seen": iso(r["last_seen"])}
                for r in self.q("SELECT * FROM agents ORDER BY last_seen DESC")]

    # ------------------------------------------------------------------ projects
    def project_id(self, name: str | None, root: str | None = None) -> str | None:
        if not name:
            return None
        name = name.strip()
        r = self.q("SELECT id FROM projects WHERE name=? OR id=?", (name, name))
        if r:
            return r[0]["id"]
        if not PROJECT_NAME.fullmatch(name):
            raise CommonsError(f"invalid project name {name!r}: use 1-64 letters, digits, '.', '_', '-' or spaces, "
                               "starting with a letter or digit (e.g. 'commons-live')")
        pid = new_id("prj")
        self.x("INSERT INTO projects(id,name,root,created_at) VALUES(?,?,?,?)", (pid, name, root, now()))
        self.x("INSERT OR IGNORE INTO entities(id,type,name,project_id,path,line,meta,created_at) VALUES(?,?,?,?,?,?,?,?)",
               (pid, "project", name, pid, root, None, "{}", now()))
        return pid

    def project_name(self, pid: str | None) -> str | None:
        if not pid:
            return None
        r = self.q("SELECT name FROM projects WHERE id=?", (pid,))
        return r[0]["name"] if r else None

    # ------------------------------------------------------------------ items (memories, facts, decisions, ...)
    def add_item(self, kind: str, content: str, *, title: str = "", summary: str = "", project: str | None = None,
                 agent_id: str | None = None, session_id: str | None = None, tags: list[str] | None = None,
                 meta: dict | None = None, entities: list[str] | None = None, related_ids: list[str] | None = None,
                 subject: str | None = None, predicate: str | None = None, value: str | None = None,
                 authenticated: bool = False, created_at: float | None = None,
                 check_conflicts: bool = True) -> dict:
        if not (content or "").strip() and not (value or "").strip():
            raise CommonsError("empty memory: `content` has no text")  # every writer routes here; never store a blank row
        content, f1 = redact(content or "")
        title, f2 = redact(title or "")
        summary, f3 = redact(summary or "")
        value, f4 = redact(value) if value else (value, [])
        meta_s, f5 = redact(_j(meta or {}))
        found = sorted(set(f1 + f2 + f3 + f4 + f5))
        if not summary:
            body = " ".join(content.split())
            first = (title + ": " if title and not body.lower().startswith(title.lower()) else "") + body
            summary = first[:160] + ("…" if len(first) > 160 else "")
        if not title:
            title = " ".join(content.split())[:80]
        pid = self.project_id(project)
        self.check_project(pid, "write")
        iid = new_id({"decision": "dec", "handoff": "hof", "checkpoint": "chk", "fact": "fct"}.get(kind, "mem"))
        ts = float(created_at) if created_at is not None else now()  # explicit timestamp for imports/backfills
        tags = [t.strip().lower() for t in (tags or []) if t.strip()]
        vec = self.embedder.embed([f"{title}\n{summary}\n{content}"[:4000]])[0] \
            if self.embedder and not self.defer_embed else None  # bulk import: reindex() batches
        with self.tx():  # a crash can't leave a memory without its search index, vector or graph links
            self._write_item(iid, kind, pid, agent_id, session_id, title, summary, content, tags, meta_s, subject,
                             predicate, value, authenticated, ts, vec, entities, related_ids)
        out = {"id": iid, "kind": kind, "summary": summary}
        if found:
            out["redacted"] = found
            self.audit(agent_id, "redact", iid, found)
        if subject and predicate and check_conflicts:
            conflicts = self._check_conflict(iid, subject, predicate, value)
            if conflicts:
                out["conflicts_with"] = conflicts
        return out

    def _write_item(self, iid, kind, pid, agent_id, session_id, title, summary, content, tags, meta_s, subject,
                    predicate, value, authenticated, ts, vec, entities, related_ids) -> None:
        self.x("INSERT INTO items(id,kind,project_id,agent_id,session_id,title,summary,content,tags,meta,subject,"
               "predicate,value,authenticated,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (iid, kind, pid, agent_id, session_id, title, summary, content, _j(tags), meta_s,
                subject, predicate, value, int(authenticated), ts, ts))
        self.x("INSERT INTO items_fts(item_id,title,summary,content,tags) VALUES(?,?,?,?,?)",
               (iid, title, summary, content, " ".join(tags)))
        if vec is not None:
            self.x("INSERT OR REPLACE INTO embeddings(item_id,model,vec) VALUES(?,?,?)", (iid, self.embedder.name, pack(vec)))
            if self._pgvec:
                self.x("UPDATE embeddings SET v=?::vector WHERE item_id=?", (_vecstr(vec), iid))
        # graph links
        if pid:
            self.relate(iid, pid, "in_project", agent_id=agent_id)
        if agent_id:
            self.relate(iid, agent_id, "authored_by", agent_id=agent_id)
        if session_id:
            self.relate(iid, session_id, "in_session", agent_id=agent_id)
        for e in entities or []:
            typ, _, nm = e.partition(":") if e.split(":", 1)[0] in ("person", "org", "place", "tool", "concept") else ("", "", e)
            eid = e if self._exists(e) else self.upsert_entity(typ or "concept", nm.strip() or e,
                                                                project_id=None if typ == "person" else pid)
            self.relate(iid, eid, "mentions", agent_id=agent_id)
        for rid in related_ids or []:
            if self._exists(rid):
                self.relate(iid, rid, "related_to", agent_id=agent_id)
        if kind == "decision":
            from .graphlinks import link_item
            link_item(self, iid)
        self.kb_dirty(pid)

    def sync_fts(self, iid: str, reembed: bool = False) -> None:
        """Rewrite an item's keyword-index row (and optionally its vector) from the items table. Every UPDATE of
        title/summary/content/tags must call this, or keyword search keeps matching the old text."""
        r = self.q("SELECT title, summary, content, tags FROM items WHERE id=?", (iid,))
        self.x("DELETE FROM items_fts WHERE item_id=?", (iid,))
        if not r:
            self.x("DELETE FROM embeddings WHERE item_id=?", (iid,))
            return
        r = r[0]
        self.x("INSERT INTO items_fts(item_id,title,summary,content,tags) VALUES(?,?,?,?,?)",
               (iid, r["title"], r["summary"], r["content"], " ".join(json.loads(r["tags"] or "[]"))))
        if reembed and self.embedder:
            vec = self.embedder.embed([f"{r['title']}\n{r['summary']}\n{r['content']}"[:4000]])[0]
            self.x("INSERT OR REPLACE INTO embeddings(item_id,model,vec) VALUES(?,?,?)", (iid, self.embedder.name, pack(vec)))
            if self._pgvec:
                self.x("UPDATE embeddings SET v=?::vector WHERE item_id=?", (_vecstr(vec), iid))

    def update_item(self, iid: str, *, content: str | None = None, title: str | None = None,
                    tags: list[str] | None = None, project: str | None = None, agent_id: str | None = None) -> dict:
        """Edit a memory in place (dashboard inline edit, librarian). Redacted, ACL-checked on the old and the new
        project, keyword index and vector refreshed."""
        self._row_write(iid)
        r = self.q("SELECT * FROM items WHERE id=?", (iid,))
        if not r:
            raise CommonsError(f"unknown id {iid}")
        r = r[0]
        self.check_project(r["project_id"], "write")
        from .canon import check_delete, pinned
        if content is not None or title is not None:
            check_delete(r)  # a Canon fact, or the decision that set one, is never rewritten in place; tags may change
        if project and pinned(r):
            raise CommonsError(f"{iid} is a Canon fact, or the decision that set one: every agent reads Canon, and "
                               "why() explains it by that decision, so neither is filed in a project")
        sets, args, found = [], [], []
        if content is not None and title is None and (r["title"] or "") == " ".join((r["content"] or "").split())[:80]:
            title = " ".join(content.split())[:80]  # an auto-derived title follows the edited content
        if content is not None:
            content, f = redact(content)
            found += f
            summary = " ".join(content.split())  # the summary follows the new content
            sets += ["content=?", "summary=?"]
            args += [content, summary[:160] + ("…" if len(summary) > 160 else "")]
        if title is not None:
            title, f = redact(title)
            found += f
            sets.append("title=?"); args.append(title)
        if tags is not None:
            sets.append("tags=?"); args.append(_j([t.strip().lower() for t in tags if t.strip()]))
        if project is not None:
            pid = self.project_id(project) if project else None
            self.check_project(pid, "write")
            sets.append("project_id=?"); args.append(pid)
            self.x("DELETE FROM relations WHERE src=? AND type='in_project'", (iid,))
            if pid:
                self.relate(iid, pid, "in_project", agent_id=agent_id)
        if not sets:
            return {"id": iid, "changed": False}
        self.x(f"UPDATE items SET {', '.join(sets)}, updated_at=? WHERE id=?", args + [now(), iid])
        self.sync_fts(iid, reembed=content is not None or title is not None)
        self.kb_dirty(r["project_id"])
        self.audit(agent_id, "item.update", iid, {"fields": [x.split("=")[0] for x in sets]})
        return {"id": iid, "changed": True} | ({"redacted": sorted(set(found))} if found else {})

    def delete_item(self, iid: str, agent_id: str | None = None) -> dict:
        """Hard-delete a memory with its keyword row, vector and graph edges (ACL: write on its project)."""
        self._row_write(iid)
        r = self.q("SELECT project_id, kind, subject, meta FROM items WHERE id=?", (iid,))
        if not r:
            raise CommonsError(f"unknown id {iid}")
        from .canon import check_delete
        check_delete(r[0])
        self.check_project(r[0]["project_id"], "write")
        self.x("DELETE FROM items WHERE id=?", (iid,))
        self.sync_fts(iid)
        self.x("DELETE FROM embeddings WHERE item_id=?", (iid,))  # else vector search keeps scoring a ghost
        self.x("DELETE FROM relations WHERE src=? OR dst=?", (iid, iid))
        from .canon import _close  # a conflict with a deleted side is over: no ghost row, no flag left on the other
        _close(self, self.q("SELECT id, a, b FROM conflicts WHERE status='open' AND (a=? OR b=?)", (iid, iid)), "resolved")
        self.kb_dirty(r[0]["project_id"])
        self.audit(agent_id, "item.delete", iid, {"kind": r[0]["kind"]})
        return {"id": iid, "deleted": True}

    def kb_dirty(self, project_id: str | None) -> None:
        """Mark a knowledge-base bucket stale (rebuilt lazily / by scheduler, debounced)."""
        key = self.project_name(project_id) if project_id else "misc"
        self.x("INSERT INTO kb_state(bucket, dirty, dirtied_at, built_at) VALUES(?,1,?,0) "
               "ON CONFLICT(bucket) DO UPDATE SET dirty=1, dirtied_at=excluded.dirtied_at", (key, now()))

    def _check_conflict(self, iid: str, subject: str, predicate: str, value: str | None) -> list[str]:
        rows = self.q("SELECT id, value FROM items WHERE kind='fact' AND subject=? AND predicate=? AND id<>? "
                      "AND superseded_by IS NULL", (subject, predicate, iid))
        hits = []
        for r in rows:
            if (r["value"] or "").strip().lower() != (value or "").strip().lower():
                hits.append(r["id"])
                self.x("INSERT INTO conflicts VALUES(?,?,?,?,?,?,?)",
                       (new_id("cfl"), r["id"], iid, subject, predicate, "open", now()))
                self.x("UPDATE items SET conflict=1 WHERE id IN (?,?)", (r["id"], iid))
                self.relate(iid, r["id"], "contradicts")
        return hits

    def list_conflicts(self, status: str = "open") -> list[dict]:
        rows = self.q("SELECT * FROM conflicts WHERE status=? ORDER BY created_at DESC", (status,))
        hid = self.hidden_ids([x for r in rows for x in (r["a"], r["b"])])
        return [dict(r) | {"created_at": iso(r["created_at"])} for r in rows if r["a"] not in hid and r["b"] not in hid]

    def resolve_conflict(self, conflict_id: str, keep_id: str, agent_id: str | None = None) -> dict:
        r = self.q("SELECT * FROM conflicts WHERE id=?", (conflict_id,))
        if not r:
            raise CommonsError(f"unknown conflict {conflict_id}")
        c = r[0]
        if keep_id not in (c["a"], c["b"]):
            raise CommonsError("keep_id must be one of the conflicting items")
        if self.hidden_ids([c["a"], c["b"]], "write"):
            raise CommonsError("access denied: one of those records is not yours to change")
        from .canon import check_resolve
        check_resolve(self, conflict_id, keep_id)  # owner-only ones wait for the owner; Canon is corrected, not retired
        loser = c["b"] if keep_id == c["a"] else c["a"]
        self.x("UPDATE items SET superseded_by=? WHERE id=?", (keep_id, loser))
        self.x("UPDATE conflicts SET status='resolved' WHERE id=?", (conflict_id,))
        if not self.q("SELECT 1 FROM conflicts WHERE status='open' AND (a=? OR b=?)", (keep_id, keep_id)):
            self.x("UPDATE items SET conflict=0 WHERE id=?", (keep_id,))
        self.audit(agent_id, "conflict.resolve", conflict_id, {"keep": keep_id, "superseded": loser})
        return {"resolved": conflict_id, "kept": keep_id, "superseded": loser}

    def _exists(self, any_id: str) -> bool:
        for t in ("items", "entities", "sessions", "agents", "inbox", "jobs", "subtasks", "leftovers", "recurring",
                  "preferences", "leases"):
            if self.q(f"SELECT 1 FROM {t} WHERE id=?", (any_id,)):
                return True
        return False

    def get_item(self, iid: str) -> dict | None:
        r = self.q("SELECT * FROM items WHERE id=?", (iid,))
        if not r:
            return None
        d = dict(r[0])
        d["tags"] = json.loads(d["tags"] or "[]")
        d["meta"] = json.loads(d["meta"] or "{}")
        d["project"] = self.project_name(d.pop("project_id"))
        a = self.get_agent(d["agent_id"]) if d["agent_id"] else None
        d["agent"] = a["name"] if a else None
        d["created_at"] = iso(d["created_at"])
        d["updated_at"] = iso(d["updated_at"])
        return d

    # ------------------------------------------------------------------ search
    def search(self, query: str = "", *, mode: str = "hybrid", project: str | None = None, agent: str | None = None,
               tags: list[str] | None = None, kinds: list[str] | None = None, since: str | None = None,
               until: str | None = None, entity: str | None = None, limit: int = 20,
               max_tokens: int = 800, include_superseded: bool = False, as_of: str | float | None = None,
               explain: bool = False, rerank: bool | str | None = None, conflict: bool | None = None,
               context: int = 0, touch: bool = True) -> dict:
        ranked, total, why = self.rank(query, mode=mode, project=project, agent=agent, tags=tags, kinds=kinds,
                                       since=since, until=until, entity=entity,
                                       limit=max(limit, int(os.environ.get("COMMONS_RERANK_TOP", "30"))) if rerank else limit,
                                       include_superseded=include_superseded, as_of=as_of, conflict=conflict)
        if ranked is None:
            return why
        from .rerank import mode as rr_mode
        from .rerank import rerank_ids
        how = rr_mode() if rerank in (None, False, "") else ("cross-encoder" if rerank is True else str(rerank))
        if query and rerank is not False and how not in ("off", "none"):
            ranked = rerank_ids(self, query, ranked, top=int(os.environ.get("COMMONS_RERANK_TOP", "30")), how=how)
        ranked = ranked[:limit]
        out = self._budgeted(ranked, max_tokens, total=total, touch=touch)
        if context > 0 and out["results"]:
            self._with_context(out, min(int(context), 5), max_tokens // 2)
        if explain:
            out["explain"] = {k: why[k] for k in ranked if k in why}
        return out

    def _with_context(self, out: dict, n: int, budget: int) -> None:
        """Attach the n notes before and after each short hit from the same session: a hit like "yes, last week" is only
        useful with the turn it answers (LoCoMo QA +9 points over hits alone, no model at write time), while a long
        hit stands alone and extra turns would bury it (ranking.needs_context)."""
        from .ranking import needs_context
        from .temporal import annotate
        seen = {r["id"] for r in out["results"]}
        extra, used = [], 0
        for r in out["results"]:
            me = self.q("SELECT session_id, created_at, content FROM items WHERE id=?", (r["id"],))
            if not me or not me[0]["session_id"] or not needs_context(me[0]["content"]):
                continue
            sid, ts, iid = me[0]["session_id"], me[0]["created_at"], r["id"]
            # ids start with a millisecond timestamp, so (created_at, id) is insertion order on SQLite and Postgres alike
            before = self.q("SELECT id, summary, created_at FROM items WHERE session_id=? AND superseded_by IS NULL AND "
                            "(created_at < ? OR (created_at = ? AND id < ?)) ORDER BY created_at DESC, id DESC LIMIT ?",
                            (sid, ts, ts, iid, n))
            after = self.q("SELECT id, summary, created_at FROM items WHERE session_id=? AND superseded_by IS NULL AND "
                           "(created_at > ? OR (created_at = ? AND id > ?)) ORDER BY created_at, id LIMIT ?",
                           (sid, ts, ts, iid, n))
            near = list(before) + list(after)
            hidden = self.hidden_ids([x["id"] for x in near])
            ctx = [{"id": x["id"], "summary": x["summary"], "created_at": iso(x["created_at"])}
                   for x in sorted(near, key=lambda x: (x["created_at"], x["id"])) if x["id"] not in seen | hidden]
            x_ts = {x["id"]: x["created_at"] for x in near}
            for c in ctx:
                t = estimate_tokens(c["summary"] or "") + 4
                if used + t > budget:
                    break
                used += t
                seen.add(c["id"])
                r.setdefault("context", []).append(c)
                extra.append(f"  ↳ {c['id']} {c['created_at'][:10]}: {annotate(c['summary'], x_ts.get(c['id']))}")
        if extra:
            out["text"] += "\ncontext (same session, around the hits):\n" + "\n".join(extra)
            out["tokens"] += used

    def rank(self, query: str = "", *, mode: str = "hybrid", project: str | None = None, agent: str | None = None,
             tags: list[str] | None = None, kinds: list[str] | None = None, since: str | None = None,
             until: str | None = None, entity: str | None = None, limit: int = 20,
             include_superseded: bool = False, as_of: str | float | None = None, conflict: bool | None = None):
        """Ranked item ids (no token budget) -> (ids, total_candidates, per-id signal breakdown)."""
        from . import ranking as R
        where, args = ["1=1"], []
        if conflict:
            where.append("COALESCE(i.conflict,0)=1")
        if project:
            pid = self.q("SELECT id FROM projects WHERE name=? OR id=?", (project, project))
            if not pid:
                return None, 0, {"results": [], "text": "(no such project)", "total": 0}
            where.append("i.project_id=?"); args.append(pid[0]["id"])
        if agent:
            a = self.get_agent(agent)
            where.append("i.agent_id=?"); args.append(a["id"] if a else "__none__")
        if kinds:
            where.append(f"i.kind IN ({','.join('?' * len(kinds))})"); args += kinds
        for t in tags or []:
            where.append("i.tags LIKE ?"); args.append(f'%"{t.lower()}"%')
        if since:
            where.append("i.created_at>=?"); args.append(_parse_time(since))
        if until:
            where.append("i.created_at<=?"); args.append(_parse_time(until))
        if entity:
            ents = [entity] if self._exists(entity) else [r["id"] for r in self.q(
                "SELECT id FROM entities WHERE name=? OR name LIKE ?", (entity, f"%.{entity}"))]
            if not ents:
                return None, 0, {"results": [], "text": "(no such entity)", "total": 0}
            where.append(f"i.id IN (SELECT src FROM relations WHERE dst IN ({','.join('?' * len(ents))}) "
                         f"UNION SELECT dst FROM relations WHERE src IN ({','.join('?' * len(ents))}))")
            args += ents + ents
        if not include_superseded:
            where.append("i.superseded_by IS NULL")
        if as_of not in (None, ""):  # time travel: nothing written after the reference time exists yet
            where.append("i.created_at<=?"); args.append(_parse_time(str(as_of)))
        denied = self.denied_projects("read")
        if denied:
            where.append(f"(i.project_id IS NULL OR i.project_id NOT IN ({','.join('?' * len(denied))}))")
            args += denied
        wsql = " AND ".join(where)
        scores: dict[str, float] = {}
        why: dict[str, dict] = {}
        query = (query or "").strip()
        wk, wv = R.w("keyword", 1.0), R.w("semantic", 1.0 if (self.embedder and self.embedder.name != "hash") else 0.7)
        lex: dict[str, float] = {}  # id -> lexical score (higher is better)
        sem: dict[str, float] = {}  # id -> cosine similarity
        floor = 0.0
        if query and mode in ("hybrid", "keyword"):
            fts = R.fts_query(query)
            if fts and self.dialect == "postgres":
                tsq = " | ".join(t.strip('"') for t in fts.split(" OR "))
                rows = self.q(f"SELECT f.item_id AS id, ts_rank(f.tsv, to_tsquery('english', ?)) AS b FROM items_fts f "
                              f"JOIN items i ON i.id=f.item_id WHERE f.tsv @@ to_tsquery('english', ?) AND {wsql} "
                              f"ORDER BY b DESC LIMIT 200", [tsq, tsq] + args)
            elif fts and not (project or agent or kinds or tags or since or until or entity or as_of):
                # rank inside FTS first, then apply the cheap filters to the top 500: joining before ranking makes
                # SQLite score every match through the join (30k items: 106 ms -> 26 ms)
                top = self.q("SELECT item_id AS id, -bm25(items_fts) AS b FROM items_fts WHERE items_fts MATCH ? "
                             "ORDER BY bm25(items_fts) LIMIT 500", [fts])
                ok = set()
                for b in range(0, len(top), 500):
                    ch = [r["id"] for r in top[b:b + 500]]
                    ok |= {r["id"] for r in self.q(f"SELECT i.id FROM items i WHERE i.id IN ({','.join('?' * len(ch))}) "
                                                   f"AND {wsql}", ch + args)}
                rows = [r for r in top if r["id"] in ok][:200]
            elif fts:
                rows = self.q(f"SELECT f.item_id AS id, -bm25(items_fts) AS b FROM items_fts f JOIN items i ON i.id=f.item_id "
                              f"WHERE items_fts MATCH ? AND {wsql} ORDER BY bm25(items_fts) LIMIT 200", [fts] + args)
            else:
                rows = []
            for rank, r in enumerate(rows):
                lex[r["id"]] = float(r["b"] or 0)
                why.setdefault(r["id"], {})["bm25_rank"] = rank + 1
        if query and mode in ("hybrid", "semantic") and self.embedder:
            qv = self.embedder.embed_query(query)
            if self._pgvec:  # ANN in the database (HNSW)
                rows = self.q(f"SELECT e.item_id AS id, 1-(e.v <=> ?::vector) AS sim FROM embeddings e JOIN items i "
                              f"ON i.id=e.item_id WHERE e.model=? AND e.v IS NOT NULL AND {wsql} "
                              f"ORDER BY e.v <=> ?::vector LIMIT 200", [_vecstr(qv), self.embedder.name] + args + [_vecstr(qv)])
                sims = [(float(r["sim"]), r["id"]) for r in rows]
            else:
                restrictive = bool(project or agent or kinds or tags or since or until or entity or as_of)
                sims = self._vec_search(qv, wsql, args, restrictive)
                if sims is None:  # no numpy: pure-python scan (fine for small stores)
                    rows = self.q(f"SELECT e.item_id AS id, e.vec FROM embeddings e JOIN items i ON i.id=e.item_id "
                                  f"WHERE e.model=? AND {wsql}", [self.embedder.name] + args)
                    sims = sorted(((cosine(qv, unpack(r["vec"])), r["id"]) for r in rows), reverse=True)[:200]
            floor = 0.12 if self.embedder.name == "hash" else float(os.environ.get("COMMONS_RANK_SIM_FLOOR", "0.3"))
            for rank, (sim, iid) in enumerate(sims):
                if sim < floor:
                    break
                sem[iid] = sim
                why.setdefault(iid, {}).update(vec_rank=rank + 1, sim=round(sim, 4))
        scores = R.fuse(lex, sem, wk, wv, sem_floor=floor if sem else 0.0)
        if not query:
            rows = self.q(f"SELECT i.id FROM items i WHERE {wsql} ORDER BY i.created_at DESC LIMIT ?", args + [limit])
            ranked = [r["id"] for r in rows]
            total = self.q(f"SELECT COUNT(*) n FROM items i WHERE {wsql}", args)[0]["n"] if len(ranked) >= limit else len(ranked)
            return ranked, total, why
        if scores:
            ids = list(scores)
            meta = {}
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                for r in self.q(f"SELECT id, agent_id, created_at, tier FROM items WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                    meta[r["id"]] = r
            ref = _parse_time(str(as_of)) if as_of not in (None, "") else now()
            win = R.time_window(query, ref)
            focus = R.time_focus(query, ref) if win else None
            # an exact time ("10 days ago") counts for more than a loose one ("recently"), and most at its middle
            w_time_exact, t_peak = R.w("time_exact", 1.5), R.w("time_peak", 0.5)
            ents = self._query_entity_items(query)
            w_ent, w_time, w_rec = R.w("entity", 0.3), R.w("time", 0.6), R.w("recency", 0.1)
            w_hot, w_cold = R.w("hot", 0.1), R.w("cold", 0.25)  # memory tiers: in use now vs. stale
            half = R.w("half_life_days", 30)
            trust = None
            if os.environ.get("COMMONS_TRUST_WEIGHTING", "1") == "1":  # provenance-weighted ranking
                from .trust import Trust
                trust = Trust(self)
            for k in ids:
                m = meta.get(k)
                if not m:
                    continue
                f, d = 1.0, why.setdefault(k, {})
                d["rrf"] = round(scores[k], 6)
                if k in ents and w_ent:
                    f *= 1 + w_ent; d["entity"] = 1
                if win and w_time:
                    t = R.time_score(m["created_at"], win, focus, t_peak)
                    f *= 1 + (w_time_exact if focus is not None else w_time) * t; d["time"] = round(t, 3)
                if w_rec:
                    r_ = R.recency(m["created_at"], ref, half)
                    f *= 1 + w_rec * r_; d["recency"] = round(r_, 3)
                if m["tier"] == "hot" and w_hot:
                    f *= 1 + w_hot; d["tier"] = "hot"
                elif m["tier"] == "cold" and w_cold:
                    f *= 1 - w_cold; d["tier"] = "cold"
                if trust is not None:
                    t = trust.score(m["agent_id"])
                    f *= 0.5 + t; d["trust"] = round(t, 3)
                scores[k] *= f
                d["score"] = round(scores[k], 6)
        ranked = [k for k, _ in sorted(scores.items(), key=lambda kv: -kv[1])][:limit]
        return ranked, len(scores), why

    def _vec_matrix(self):
        """(ids, row index, unit-normalised float32 matrix) for the active embedder, cached until the embeddings
        table changes (row count + max rowid catch inserts, replacements and deletes, even from another process)."""
        import numpy as np
        name = self.embedder.name
        fp = tuple(self.q("SELECT COUNT(*) n, MAX(rowid) m FROM embeddings")[0])  # no WHERE: an unindexed filter scans
        c = getattr(self, "_vm", None)
        if c and c[0] == fp:
            return c[1], c[2], c[3]

        def unit(rows):
            m = np.frombuffer(b"".join(r["vec"] for r in rows), dtype=np.float32).reshape(len(rows), -1) if rows \
                else np.zeros((0, self.embedder.dim), dtype=np.float32)
            norms = np.linalg.norm(m, axis=1, keepdims=True)
            return m / np.where(norms == 0, 1, norms)

        # The usual change is a new memory: read the rows added since, not every vector again. Reading all 55,000
        # after each insert cost 163 ms a search on a live hub, and each worker thread that did it kept its own freed
        # heap (glibc arenas): 4.4 GB resident after 14 hours. A replacement or a delete still reloads.
        if c and c[0][1] is not None and fp[0] > c[0][0] and fp[1] > c[0][1] and c[3].shape[0]:
            new = self.q("SELECT item_id, vec FROM embeddings WHERE rowid>? AND model=? ORDER BY rowid", (c[0][1], name))
            if len(new) == fp[0] - c[0][0] and not any(r["item_id"] in c[2] for r in new):
                ids = c[1] + [r["item_id"] for r in new]
                index = c[2] | {r["item_id"]: len(c[1]) + n for n, r in enumerate(new)}
                mat = np.vstack([c[3], unit(new)])  # ponytail: one copy of the matrix per insert; grow in blocks if 100k+ vectors make it show
                self._vm = (fp, ids, index, mat)
                return ids, index, mat
        rows = self.q("SELECT item_id, vec FROM embeddings WHERE model=?", (name,))
        ids = [r["item_id"] for r in rows]
        mat = unit(rows)
        self._vm = (fp, ids, {i: n for n, i in enumerate(ids)}, mat)
        return ids, self._vm[2], mat

    def _vec_search(self, qv, wsql: str, args: list, restrictive: bool, k: int = 200):
        """Top-k (sim, id) by one matrix multiply instead of a python loop over every vector (30k items: 1.4 s ->
        tens of ms). Filtered queries mask to the allowed ids; unfiltered ones take the global top 2000 and apply the
        cheap filters (superseded, ACL) in SQL. None when numpy is missing (callers fall back to the python scan)."""
        if self.dialect != "sqlite":
            return None
        if self._sqlite_vec:  # COMMONS_SQLITE_VEC=1: no resident matrix (-74% RSS at 50k), ~20x slower vector scan
            import sqlite_vec
            qb = sqlite_vec.serialize_float32(qv)
            w = f" AND ({wsql})" if wsql else ""
            if restrictive:  # few allowed rows: filter first, then score only those
                sql = (f"SELECT e.item_id, vec_distance_cosine(e.vec, ?) d FROM embeddings e JOIN items i ON i.id = e.item_id "
                       f"WHERE e.model = ?{w} AND d IS NOT NULL ORDER BY d LIMIT ?")
            else:  # score every vector once, then apply the cheap filters to the best 2000 (as the numpy path does)
                sql = (f"SELECT c.item_id, c.d FROM (SELECT item_id, vec_distance_cosine(vec, ?) d FROM embeddings "
                       f"WHERE model = ? ORDER BY d LIMIT 2000) c JOIN items i ON i.id = c.item_id "
                       f"WHERE c.d IS NOT NULL{w} ORDER BY c.d LIMIT ?")
            return [(1.0 - r["d"], r["item_id"]) for r in self.q(sql, [qb, self.embedder.name] + list(args) + [k])]
        try:
            import numpy as np
        except ImportError:
            return None
        ids, index, mat = self._vec_matrix()
        if not ids:
            return []
        q = np.asarray(qv, dtype=np.float32)
        q /= (np.linalg.norm(q) or 1.0)
        sims = mat @ q
        if restrictive:
            allowed = [index[r["id"]] for r in self.q(f"SELECT i.id FROM items i WHERE {wsql}", args) if r["id"] in index]
            if not allowed:
                return []
            sub = np.asarray(allowed)
            order = sub[np.argsort(-sims[sub])[:k]]
            return [(float(sims[j]), ids[j]) for j in order]
        m = min(len(ids), 2000)
        top = np.argpartition(-sims, m - 1)[:m] if m < len(ids) else np.arange(len(ids))
        top = top[np.argsort(-sims[top])]
        out = []
        for b in range(0, len(top), 500):
            chunk = [ids[j] for j in top[b:b + 500]]
            ok = {r["id"] for r in self.q(f"SELECT i.id FROM items i WHERE i.id IN ({','.join('?' * len(chunk))}) AND {wsql}",
                                          chunk + args)}
            out += [(float(sims[j]), ids[j]) for j in top[b:b + 500] if ids[j] in ok]
            if len(out) >= k:
                break
        return out[:k]

    def _query_entity_items(self, query: str) -> set[str]:
        """Items linked to entities whose name appears in the query (graph-aware boost)."""
        from . import ranking as R
        toks = [t for t in R.terms(query) if len(t) >= 3]
        cands = {t.lower() for t in toks} | {f"{a} {b}".lower() for a, b in zip(toks, toks[1:])}
        if not cands:
            return set()
        ph = ",".join("?" * len(cands))
        ents = [r["id"] for r in self.q(f"SELECT id FROM entities WHERE lower(name) IN ({ph}) LIMIT 50", list(cands))]
        if not ents:
            return set()
        ph = ",".join("?" * len(ents))
        rows = self.q(f"SELECT src AS id FROM relations WHERE dst IN ({ph}) UNION SELECT dst FROM relations WHERE src IN ({ph})",
                      ents + ents)
        return {r["id"] for r in rows}



    def reindex(self, limit: int | None = None, batch: int = 8, force: bool = False) -> dict:
        """(Re)compute vectors for items that have none for the active embedder (after switching models). Small batches:
        ONNX keeps its peak activation arena, and 64 long notes at once held ~340 MB more than 8 at the same speed."""
        if not self.embedder:
            return {"embedder": "none", "done": 0, "remaining": 0}
        if not self._reindexing.acquire(blocking=False):  # another thread is embedding these same rows right now
            return {"embedder": self.embedder.name, "done": 0, "remaining": None, "busy": True}
        try:
            return self._reindex(limit, batch, force)
        finally:
            self._reindexing.release()

    def embed_ids(self, ids: list[str], batch: int = 8) -> int:
        """Vectors for exactly these items (a bulk write's own rows), leaving any older backlog to reindex()."""
        if not self.embedder or not ids:
            return 0
        name, done = self.embedder.name, 0
        for k in range(0, len(ids), batch):
            ch = ids[k:k + batch]
            rows = self.q(f"SELECT i.id, i.title, i.summary, i.content FROM items i LEFT JOIN embeddings e ON e.item_id=i.id "
                          f"AND e.model=? WHERE i.id IN ({','.join('?' * len(ch))}) AND e.item_id IS NULL", [name] + ch)
            if not rows:
                continue
            vecs = self.embedder.embed([f"{r['title'] or ''}\n{r['summary'] or ''}\n{r['content'] or ''}"[:4000] for r in rows])
            for r, v in zip(rows, vecs):
                self.x("INSERT OR REPLACE INTO embeddings(item_id,model,vec) VALUES(?,?,?)", (r["id"], name, pack(v)))
                if self._pgvec:
                    self.x("UPDATE embeddings SET v=?::vector WHERE item_id=?", (_vecstr(v), r["id"]))
            done += len(rows)
        return done

    def _reindex(self, limit: int | None, batch: int, force: bool) -> dict:
        name = self.embedder.name
        cond = "" if force else "WHERE e.item_id IS NULL OR e.model<>?"
        args = () if force else (name,)
        total = self.q(f"SELECT COUNT(*) n FROM items i LEFT JOIN embeddings e ON e.item_id=i.id {cond}", args)[0]["n"]
        done = 0
        while limit is None or done < limit:
            n = batch if limit is None else min(batch, limit - done)
            rows = self.q(f"SELECT i.id, i.title, i.summary, i.content FROM items i LEFT JOIN embeddings e ON e.item_id=i.id "
                          f"{cond} ORDER BY i.created_at DESC LIMIT ? OFFSET ?", (*args, n, done if force else 0))
            if not rows:
                break
            vecs = self.embedder.embed([f"{r['title'] or ''}\n{r['summary'] or ''}\n{r['content'] or ''}"[:4000] for r in rows])
            for r, v in zip(rows, vecs):
                self.x("INSERT OR REPLACE INTO embeddings(item_id,model,vec) VALUES(?,?,?)", (r["id"], name, pack(v)))
                if self._pgvec:
                    self.x("UPDATE embeddings SET v=?::vector WHERE item_id=?", (_vecstr(v), r["id"]))
            done += len(rows)
        return {"embedder": name, "done": done, "remaining": max(0, total - done)}

    def _budgeted(self, ids: list[str], max_tokens: int, total: int, touch: bool = True) -> dict:
        from .temporal import annotate
        from .trust import Trust
        lines, results, used, trust = [], [], 0, Trust(self)
        hidden = self.hidden_ids(ids)
        want = [i for i in ids if i not in hidden][:500]  # one query instead of one per hit
        rows = {r["id"]: r for r in self.q(
            "SELECT i.*, a.name AS agent_name, p.name AS project_name FROM items i LEFT JOIN agents a ON a.id=i.agent_id "
            f"LEFT JOIN projects p ON p.id=i.project_id WHERE i.id IN ({','.join('?' * len(want))})", want)} if want else {}
        for iid in want:
            r = rows.get(iid)
            if r is None:
                continue
            flag = " ⚠conflict" if r["conflict"] else ""
            if r["agent_id"] and trust.score(r["agent_id"]) < 0.3:
                flag += " ⚠low-trust"
            line = (f"{r['id']} [{r['kind']}] {iso(r['created_at'])[:10]} "
                    f"{r['project_name'] or '-'}/{r['agent_name'] or '-'}{flag}: {annotate(r['summary'], r['created_at'])}")
            t = estimate_tokens(line)
            if used + t > max_tokens and results:
                break
            if t > max_tokens:  # a single hit bigger than the whole budget: trim it rather than blow the budget
                line = line[: max(40, max_tokens * 4)] + "…"
                t = estimate_tokens(line)
            used += t
            lines.append(line)
            results.append({"id": r["id"], "kind": r["kind"], "title": r["title"], "summary": r["summary"], "project": r["project_name"],
                            "agent": r["agent_name"], "created_at": iso(r["created_at"]), "conflict": bool(r["conflict"]),
                            "tier": r["tier"] or "warm",
                            "authenticated": bool(r["authenticated"])})
        if results and touch:  # the dashboard only looks: listing the archive must not warm it back up
            from .tiers import touch as _touch
            _touch(self, [x["id"] for x in results])
        more = max(0, total - len(results))
        text = "\n".join(lines) or "(no results)"
        if more:
            text += f"\n… {more} more (raise max_tokens/limit or refine filters)"
        return {"results": results, "text": text, "total": total, "tokens": used,
                "hint": "use expand(id) for full content"}

    def denied_projects(self, need: str = "read") -> list[str]:
        from .auth import ACL, PRINCIPAL
        return ACL(self).denied_projects(PRINCIPAL.get(), need)

    def check_project(self, project_id: str | None, need: str = "read") -> None:
        from .auth import ACL, PRINCIPAL
        ACL(self).check(PRINCIPAL.get(), project_id, need)

    def find_project(self, name: str | None) -> str | None:
        """Project id by name or id, or None. Reads use this: project_id() creates missing projects."""
        if not name:
            return None
        r = self.q("SELECT id FROM projects WHERE name=? OR id=?", (name.strip(), name.strip()))
        return r[0]["id"] if r else None

    _PROJ_TABLES = ("items", "entities", "sessions", "inbox", "jobs", "leftovers", "recurring", "preferences",
                    "context_packs")

    def hidden_ids(self, ids, need: str = "read") -> set[str]:
        """The given ids that belong to a project the caller may not read: the one ACL filter for graph reads,
        expand and budgeted listings (batched, so it is cheap on big graph exports)."""
        from .auth import PRINCIPAL
        from .rowacl import hidden as row_hidden
        denied = self.denied_projects(need)
        ids = [i for i in ids if isinstance(i, str)]
        rows = row_hidden(self, PRINCIPAL.get(), ids, need) if ids else set()  # records restricted to other agents
        if not denied or not ids:
            return rows
        out = rows | {i for i in ids if i in set(denied)}
        dph = ",".join("?" * len(denied))
        for i in range(0, len(ids), 400):
            ch = ids[i:i + 400]
            ph = ",".join("?" * len(ch))
            for t in self._PROJ_TABLES:
                out |= {r["id"] for r in self.q(f"SELECT id FROM {t} WHERE id IN ({ph}) AND project_id IN ({dph})",
                                                ch + denied)}
            out |= {r["id"] for r in self.q(f"SELECT s.id FROM subtasks s JOIN jobs j ON j.id=s.job_id WHERE s.id IN "
                                            f"({ph}) AND j.project_id IN ({dph})", ch + denied)}
        return out

    def _row_write(self, iid: str) -> None:
        from .auth import PRINCIPAL
        from .rowacl import check
        check(self, PRINCIPAL.get(), iid, "write")  # restricted records: only listed writers, the author, admins

    def check_ids(self, *ids: str) -> None:
        if self.hidden_ids(list(ids)):
            raise CommonsError("access denied: that record belongs to a project you can't read")

    def expand(self, any_id: str, depth: int = 0, max_tokens: int = 2000, touch: bool = True) -> dict:
        self.check_ids(any_id)
        d = self.get_item(any_id)
        if d is not None and touch:
            from .tiers import touch as _touch
            _touch(self, [any_id])
        if d is None:
            r = self.q("SELECT * FROM entities WHERE id=?", (any_id,))
            if r:
                d = dict(r[0]) | {"meta": json.loads(r[0]["meta"] or "{}"), "created_at": iso(r[0]["created_at"])}
            else:
                for t in ("sessions", "inbox", "jobs", "subtasks", "leftovers", "preferences", "recurring"):
                    r = self.q(f"SELECT * FROM {t} WHERE id=?", (any_id,))
                    if r:
                        d = dict(r[0])
                        for k in ("state", "context_ids", "result", "deps", "gates", "budget", "used", "evidence"):
                            if k in d and d[k] and d[k][:1] in "[{":
                                d[k] = json.loads(d[k])
                        break
        if d is None:
            a = self.get_agent(any_id)
            if a:
                a.pop("key_hash", None)
                d = a
        if d is None:
            raise CommonsError(f"unknown id {any_id}")
        content = d.get("content")
        if isinstance(content, str) and estimate_tokens(content) > max_tokens:
            d["content"] = content[: max_tokens * 4] + "\n…[truncated; raise max_tokens]"
        if depth > 0:
            d["neighbors"] = self.neighbors(any_id, depth=depth, limit=50)["edges"]
        return d

    def timeline(self, project: str | None = None, entity: str | None = None, agent: str | None = None,
                 since: str | None = None, until: str | None = None, kinds: list[str] | None = None,
                 limit: int = 50, max_tokens: int = 800) -> dict:
        res = self.search("", project=project, entity=entity, agent=agent, since=since, until=until, kinds=kinds,
                          limit=limit, max_tokens=max_tokens, include_superseded=True)
        # chronological order (oldest first) reads better for timelines
        if res["results"]:
            lines = res["text"].split("\n")
            footer = [ln for ln in lines if ln.startswith("… ")]
            body = [ln for ln in lines if not ln.startswith("… ")]
            res["results"].reverse()
            res["text"] = "\n".join(list(reversed(body)) + footer)
        return res

    # ------------------------------------------------------------------ graph
    def upsert_entity(self, type_: str, name: str, project_id: str | None = None, path: str | None = None,
                      line: int | None = None, meta: dict | None = None) -> str:
        r = self.q("SELECT id FROM entities WHERE type=? AND name=? AND project_id IS ? AND path IS ?",
                   (type_, name, project_id, path))
        if r:
            if line is not None or meta:
                self.x("UPDATE entities SET line=COALESCE(?,line), meta=COALESCE(?,meta) WHERE id=?",
                       (line, _j(meta) if meta else None, r[0]["id"]))
            return r[0]["id"]
        eid = new_id("ent")
        self.x("INSERT INTO entities VALUES(?,?,?,?,?,?,?,?)",
               (eid, type_, name, project_id, path, line, _j(meta or {}), now()))
        return eid

    def relate(self, src: str, dst: str, type_: str, meta: dict | None = None, agent_id: str | None = None) -> str:
        rid = new_id("rel")
        self.x("INSERT OR IGNORE INTO relations(id,src,dst,type,meta,agent_id,created_at) VALUES(?,?,?,?,?,?,?)", (rid, src, dst, type_, _j(meta or {}), agent_id, now()))
        return rid

    def label(self, any_id: str) -> tuple[str, str]:
        """(type, display name) for any id."""
        if not any_id:
            return "", ""
        r = self.q("SELECT type, name FROM entities WHERE id=?", (any_id,))
        if r:
            return r[0]["type"], r[0]["name"]
        r = self.q("SELECT kind, title FROM items WHERE id=?", (any_id,))
        if r:
            return r[0]["kind"], (r[0]["title"] or "")[:60]
        r = self.q("SELECT name FROM agents WHERE id=?", (any_id,))
        if r:
            return "agent", r[0]["name"]
        r = self.q("SELECT goal FROM sessions WHERE id=?", (any_id,))
        if r:
            return "session", (r[0]["goal"] or "")[:60]
        r = self.q("SELECT body FROM inbox WHERE id=?", (any_id,))
        if r:
            return "task", (r[0]["body"] or "")[:60]
        if "://" in any_id:
            return "secret_ref", any_id
        if any_id.startswith("usg_") and any_id[4:].isdigit():
            r = self.q("SELECT cost, tokens_in, tokens_out, model FROM usage WHERE id=?", (int(any_id[4:]),))
            if r:
                return "usage", f"${r[0]['cost']:.4f} {r[0]['model'] or ''} ({(r[0]['tokens_in'] or 0) + (r[0]['tokens_out'] or 0)} tok)"
        if any_id.startswith("msg:") and any_id[4:].isdigit():
            try:
                r = self.q("SELECT COALESCE(a1.name, m.sender) AS s, COALESCE(a2.name, m.recipient) AS r, m.subject, m.body "
                           "FROM messages m LEFT JOIN agents a1 ON a1.id=m.sender LEFT JOIN agents a2 ON a2.id=m.recipient "
                           "WHERE m.id=?", (int(any_id[4:]),))
                if r:
                    txt = (r[0]["subject"] or r[0]["body"] or "").replace("\n", " ")[:40]
                    return "message", f"{r[0]['s']} -> {r[0]['r']}: {txt}"[:60]
            except Exception:  # noqa: BLE001
                pass
        for t, col, typ in (("projects", "name", "project"), ("jobs", "title", "job"), ("subtasks", "title", "subtask"),
                            ("leftovers", "text", "leftover"), ("recurring", "name", "schedule"),
                            ("preferences", "statement", "preference"), ("leases", "ref", "lease"),
                            ("skills", "name", "skill")):
            r = self.q(f"SELECT {col} AS v FROM {t} WHERE id=?", (any_id,))
            if r:
                return typ, (r[0]["v"] or "")[:60]
        for t, col, typ in (("board", "text", "board"), ("drive_files", "path", "drive_file")):
            try:
                r = self.q(f"SELECT {col} AS v FROM {t} WHERE id=?", (any_id,))
                if r:
                    return typ, (r[0]["v"] or "")[:60]
            except Exception:  # noqa: BLE001
                pass
        return "unknown", any_id

    def labels(self, ids: Iterable[str]) -> dict[str, tuple[str, str]]:
        """Batch (type, display name) lookup for many ids without N+1 queries."""
        out: dict[str, tuple[str, str]] = {}
        rem = {i for i in ids if i}
        for i in list(rem):
            if "://" in i:
                out[i] = ("secret_ref", i)
                rem.discard(i)
        usg_ids = [int(i[4:]) for i in rem if i.startswith("usg_") and i[4:].isdigit()]
        for b in range(0, len(usg_ids), 500):
            ch = usg_ids[b:b + 500]
            for r in self.q(f"SELECT id, cost, tokens_in, tokens_out, model FROM usage WHERE id IN ({','.join('?' * len(ch))})", ch):
                k = f"usg_{r['id']}"
                out[k] = ("usage", f"${r['cost']:.4f} {r['model'] or ''} ({(r['tokens_in'] or 0) + (r['tokens_out'] or 0)} tok)")
                rem.discard(k)
        msg_ids = [int(i[4:]) for i in rem if i.startswith("msg:") and i[4:].isdigit()]
        if msg_ids:
            try:
                for b in range(0, len(msg_ids), 500):
                    ch = msg_ids[b:b + 500]
                    for r in self.q(
                            "SELECT m.id, COALESCE(a1.name, m.sender) AS s, COALESCE(a2.name, m.recipient) AS r, m.subject, m.body "
                            "FROM messages m LEFT JOIN agents a1 ON a1.id=m.sender LEFT JOIN agents a2 ON a2.id=m.recipient "
                            f"WHERE m.id IN ({','.join('?' * len(ch))})", ch):
                        k = f"msg:{r['id']}"
                        txt = (r["subject"] or r["body"] or "").replace("\n", " ")[:40]
                        out[k] = ("message", f"{r['s']} -> {r['r']}: {txt}"[:60])
                        rem.discard(k)
            except Exception:  # noqa: BLE001
                pass

        def _batch(sql_tmpl: str, mapper, optional: bool = False) -> None:
            if not rem:
                return
            idl = list(rem)
            for b in range(0, len(idl), 500):
                ch = idl[b:b + 500]
                try:
                    rows = self.q(sql_tmpl.format(ph=",".join("?" * len(ch))), ch)
                except Exception:  # noqa: BLE001
                    if optional:
                        return
                    raise
                for r in rows:
                    k = r["id"]
                    out[k] = mapper(r)
                    rem.discard(k)

        _batch("SELECT id, type, name FROM entities WHERE id IN ({ph})", lambda r: (r["type"], r["name"]))
        _batch("SELECT id, kind, title FROM items WHERE id IN ({ph})", lambda r: (r["kind"], (r["title"] or "")[:60]))
        _batch("SELECT id, name FROM agents WHERE id IN ({ph})", lambda r: ("agent", r["name"]))
        _batch("SELECT id, goal FROM sessions WHERE id IN ({ph})", lambda r: ("session", (r["goal"] or "")[:60]))
        _batch("SELECT id, body FROM inbox WHERE id IN ({ph})", lambda r: ("task", (r["body"] or "")[:60]))
        for t, col, typ in (("projects", "name", "project"), ("jobs", "title", "job"), ("subtasks", "title", "subtask"),
                            ("leftovers", "text", "leftover"), ("recurring", "name", "schedule"),
                            ("preferences", "statement", "preference"), ("leases", "ref", "lease"),
                            ("skills", "name", "skill")):
            _batch(f"SELECT id, {col} AS v FROM {t} WHERE id IN ({{ph}})", lambda r, _t=typ: (_t, (r["v"] or "")[:60]))
        for t, col, typ in (("board", "text", "board"), ("drive_files", "path", "drive_file")):
            _batch(f"SELECT id, {col} AS v FROM {t} WHERE id IN ({{ph}})", lambda r, _t=typ: (_t, (r["v"] or "")[:60]), optional=True)
        for i in rem:
            out[i] = ("unknown", i)
        return out

    def neighbors(self, any_id: str, depth: int = 1, rel_types: list[str] | None = None,
                  direction: str = "both", limit: int = 100, since: float | None = None) -> dict:
        seen, frontier, edges = {any_id}, [any_id], []
        new = " AND created_at>=?" if since is not None else ""
        for _ in range(max(1, depth)):
            nxt = []
            for node in frontier:
                qs = []
                if direction in ("both", "out"):
                    qs.append(("SELECT src, dst, type FROM relations WHERE src=?" + new, "dst"))
                if direction in ("both", "in"):
                    qs.append(("SELECT src, dst, type FROM relations WHERE dst=?" + new, "src"))
                for sql, other in qs:
                    for r in self.q(sql, (node,) if since is None else (node, since)):
                        if rel_types and r["type"] not in rel_types:
                            continue
                        edges.append({"src": r["src"], "type": r["type"], "dst": r["dst"]})
                        o = r[other]
                        if o not in seen:
                            seen.add(o)
                            nxt.append(o)
                        if len(edges) >= limit:
                            break
            frontier = nxt
            if len(edges) >= limit:
                break
        hidden = self.hidden_ids(list(seen))
        if any_id in hidden:
            raise CommonsError("access denied: that record belongs to a project you can't read")
        edges = [e for e in edges if e["src"] not in hidden and e["dst"] not in hidden]
        nodes = {n: dict(zip(("type", "name"), self.label(n))) for n in seen - hidden}
        text = "\n".join(f"{nodes[e['src']]['name']} -{e['type']}-> {nodes[e['dst']]['name']}  ({e['src']}→{e['dst']})"
                         for e in edges[:limit])
        return {"root": any_id, "nodes": nodes, "edges": edges[:limit], "text": text or "(no neighbors)"}

    def graph_query(self, name: str | None = None, type_: str | None = None, project: str | None = None,
                    rel_type: str | None = None, depth: int = 1, limit: int = 100) -> dict:
        """Pattern query: find entities matching (name LIKE, type, project), then expand along rel_type."""
        where, args = ["1=1"], []
        if name:
            where.append("name LIKE ?"); args.append(f"%{name}%")
        if type_:
            where.append("type=?"); args.append(type_)
        if project:
            pid = self.find_project(project)
            self.check_project(pid)
            where.append("project_id=?"); args.append(pid or "__none__")
        roots = self.q(f"SELECT id,type,name,path,line FROM entities WHERE {' AND '.join(where)} LIMIT ?",
                       args + [min(limit, 50)])
        hidden = self.hidden_ids([r["id"] for r in roots])
        roots = [r for r in roots if r["id"] not in hidden]
        nodes, edges = {}, []
        for r in roots:
            nodes[r["id"]] = {"type": r["type"], "name": r["name"]}
            if depth > 0:
                nb = self.neighbors(r["id"], depth=depth, rel_types=[rel_type] if rel_type else None, limit=limit)
                nodes.update(nb["nodes"])
                edges += [e for e in nb["edges"] if e not in edges]
        return {"matches": [dict(r) for r in roots], "nodes": nodes, "edges": edges[:limit]}

    def export_graph(self, project: str | None = None, include_items: bool = True, limit: int = 5000,
                     exclude_usage: bool = False, since: str | None = None) -> dict:
        since_ts = _parse_time(since) if since else None
        total_edges: int | None = None
        if project:
            pid = self.find_project(project)
            if not pid:
                return {"nodes": {}, "edges": []}
            self.check_project(pid)
            ids = {r["id"] for r in self.q("SELECT id FROM entities WHERE project_id=? ORDER BY created_at DESC LIMIT ?", (pid, limit))}
            if include_items:
                if since_ts is not None:
                    ids |= {r["id"] for r in self.q(
                        "SELECT id FROM items WHERE project_id=? AND created_at>=? ORDER BY created_at DESC LIMIT ?",
                        (pid, since_ts, limit))}
                else:
                    ids |= {r["id"] for r in self.q("SELECT id FROM items WHERE project_id=? ORDER BY created_at DESC LIMIT ?", (pid, limit))}
            rels, idl = [], list(ids)
            extra_sql = (" AND src NOT LIKE 'usg_%' AND dst NOT LIKE 'usg_%'" if exclude_usage else "") + \
                        (" AND created_at>=?" if since_ts is not None else "")
            extra_args = [since_ts] if since_ts is not None else []
            for i in range(0, len(idl), 400):
                ch = idl[i:i + 400]
                rels += [dict(r) for r in self.q(
                    f"SELECT src,dst,type FROM relations WHERE src IN ({','.join('?' * len(ch))}){extra_sql}",
                    ch + extra_args) if r["dst"] in ids]
        else:
            where, args = [], []
            if exclude_usage:
                where.append("src NOT LIKE 'usg_%' AND dst NOT LIKE 'usg_%'")
            if since_ts is not None:
                where.append("created_at>=?"); args.append(since_ts)
            wsql = (" WHERE " + " AND ".join(where)) if where else ""
            total_edges = self.q(f"SELECT COUNT(*) c FROM relations{wsql}", args)[0]["c"]
            rels = [dict(r) for r in self.q(
                f"SELECT src,dst,type FROM relations{wsql} ORDER BY created_at DESC LIMIT ?", args + [limit])]
            ids = {r["src"] for r in rels} | {r["dst"] for r in rels}
            if not include_items and ids:
                idl = list(ids)
                for b in range(0, len(idl), 500):
                    ch = idl[b:b + 500]
                    ids -= {r["id"] for r in self.q(f"SELECT id FROM items WHERE id IN ({','.join('?' * len(ch))})", ch)}
        ids -= self.hidden_ids(list(ids))
        rels = [r for r in rels if r["src"] in ids and r["dst"] in ids]
        lbls = self.labels(ids)
        nodes = {i: {"type": lbls[i][0], "name": lbls[i][1]} for i in ids}
        idl = list(ids)
        for b in range(0, len(idl), 500):  # source badges for code entities: path and line
            ch = idl[b:b + 500]
            for r in self.q(f"SELECT id, path, line FROM entities WHERE id IN ({','.join('?' * len(ch))}) AND path IS NOT NULL", ch):
                nodes[r["id"]].update(path=r["path"], **({"line": r["line"]} if r["line"] else {}))
        out = {"nodes": nodes, "edges": rels}
        if total_edges is not None:
            out["total_edges"] = total_edges
            if total_edges > limit:
                out["truncated"] = True
        if project:
            c = self.q("SELECT value FROM meta WHERE key=?", (f"codecommit:{self.find_project(project)}",))
            if c:
                out["commit"] = c[0]["value"]
        return out

    # ------------------------------------------------------------------ sessions & handoff
    def session_start(self, goal: str, agent_id: str | None, project: str | None = None, state: dict | None = None) -> dict:
        goal, _ = redact(goal)
        sid = new_id("ses")
        pid = self.project_id(project)
        st, _ = redact(_j(state or {}))
        self.x("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?)", (sid, agent_id, pid, goal, "active", st, now(), now()))
        if pid:
            self.relate(sid, pid, "in_project", agent_id=agent_id)
        if agent_id:
            self.relate(sid, agent_id, "run_by", agent_id=agent_id)
        return {"session_id": sid, "goal": goal, "project": project}

    def session_for(self, agent_id: str | None, project: str | None, goal: str) -> str:
        """The caller's latest active session (in `project` when given), or a new one: handoff without session_start."""
        where, args = ["status='active'"], []
        if agent_id:
            where.append("agent_id=?"); args.append(agent_id)
        if project:
            where.append("project_id=?"); args.append(self.project_id(project))
        r = self.q(f"SELECT id FROM sessions WHERE {' AND '.join(where)} ORDER BY updated_at DESC LIMIT 1", args) \
            if agent_id else []
        return r[0]["id"] if r else self.session_start(" ".join(goal.split())[:120], agent_id, project)["session_id"]

    def _session(self, sid: str) -> sqlite3.Row:
        r = self.q("SELECT * FROM sessions WHERE id=?", (sid,))
        if not r:
            raise CommonsError(f"unknown session {sid}")
        return r[0]

    def checkpoint(self, sid: str, note: str, state: dict | None = None, agent_id: str | None = None,
                   related_ids: list[str] | None = None) -> dict:
        s = self._session(sid)
        merged = json.loads(s["state"] or "{}") | (state or {})
        st, _ = redact(_j(merged))
        self.x("UPDATE sessions SET state=?, updated_at=? WHERE id=?", (st, now(), sid))
        return self.add_item("checkpoint", note + ("\n\nstate: " + _j(state) if state else ""), title=f"checkpoint: {note[:60]}",
                             project=s["project_id"], agent_id=agent_id or s["agent_id"], session_id=sid,
                             related_ids=related_ids, tags=["checkpoint"])

    def handoff(self, sid: str, *, summary: str, state: str = "", decisions: list[str] | None = None,
                next_steps: list[str] | None = None, open_questions: list[str] | None = None,
                relevant_ids: list[str] | None = None, to_agent: str | None = None, agent_id: str | None = None,
                goal: str | None = None) -> dict:
        s = self._session(sid)
        packet = {"session_id": sid, "goal": goal or s["goal"], "summary": summary, "state": state,
                  "decisions": decisions or [], "next_steps": next_steps or [], "open_questions": open_questions or [],
                  "relevant_ids": relevant_ids or [], "from_agent": self.label(agent_id or s["agent_id"])[1] if (agent_id or s["agent_id"]) else None,
                  "to_agent": to_agent, "project": self.project_name(s["project_id"]),
                  "secrets_note": "Handoffs carry secret references (vault://, env://, op://) only, never values."}
        body = _render_packet(packet)
        res = self.add_item("handoff", body, title=f"handoff: {packet['goal'][:60]}", summary=f"HANDOFF {summary[:140]}",
                            project=s["project_id"], agent_id=agent_id or s["agent_id"], session_id=sid,
                            related_ids=relevant_ids, tags=["handoff"], meta={"packet": packet})
        self.x("UPDATE sessions SET status='handed_off', updated_at=? WHERE id=?", (now(), sid))
        # unfinished work becomes leftovers so any agent can pick it up later
        for text, typ, prio in [(x, "general", 2) for x in next_steps or []] + \
                [(x, "research", 1) for x in open_questions or []]:
            lid = new_id("lft")
            self.x("INSERT INTO leftovers VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (lid, redact(text)[0], typ, prio, s["project_id"], sid, None, "open", None,
                    agent_id or s["agent_id"], now(), now()))
            self.relate(lid, sid, "left_over_from")
            self.relate(lid, s["project_id"], "in_project") if s["project_id"] else None
        self.kb_dirty(s["project_id"])
        if to_agent:
            t = self.post_task(agent_id or s["agent_id"], to_agent, f"Resume session {sid}: {summary}", kind="handoff",
                               context_ids=[res["id"], sid] + (relevant_ids or []), project=s["project_id"])
            res["task_id"] = t["task_id"]
        res["packet"] = self.get_item(res["id"])["meta"]["packet"]
        res["session_id"] = sid  # what the next agent passes to resume()
        return res

    def resume(self, sid: str | None = None, project: str | None = None, agent_id: str | None = None,
               max_tokens: int = 1200) -> dict:
        if not sid:
            where, args = "1=1", []
            if project:  # look up only: a read must not create a project from a typo
                p = self.q("SELECT id FROM projects WHERE name=? OR id=?", (project.strip(), project.strip()))
                where, args = "project_id=?", [p[0]["id"] if p else "__none__"]
            r = self.q(f"SELECT id FROM sessions WHERE {where} ORDER BY updated_at DESC LIMIT 1", args)
            if not r:
                return {"session_id": None, "handoff": None,
                        "note": "no sessions yet" + (f" in project {project!r}" if project else "") +
                                ": nothing to resume, start fresh (handoff() before you stop)."}
            sid = r[0]["id"]
        s = self._session(sid)
        self.check_project(s["project_id"])
        h = self.q("SELECT id FROM items WHERE session_id=? AND kind='handoff' ORDER BY created_at DESC LIMIT 1", (sid,))
        if h:
            self.check_ids(h[0]["id"])
        packet = self.get_item(h[0]["id"])["meta"].get("packet") if h else None
        recent = self.search("", kinds=["checkpoint", "decision", "memory", "fact"], limit=15,
                             max_tokens=max_tokens // 2, **({"project": s["project_id"]} if s["project_id"] else {}))
        in_session = [dict(r) for r in self.q("SELECT id, kind, summary FROM items WHERE session_id=? ORDER BY created_at",
                                             (sid,))]
        hid = self.hidden_ids([r["id"] for r in in_session])
        in_session = [r for r in in_session if r["id"] not in hid]
        if agent_id and s["status"] == "handed_off":
            self.x("UPDATE sessions SET status='active', agent_id=?, updated_at=? WHERE id=?", (agent_id, now(), sid))
            self.relate(sid, agent_id, "resumed_by", agent_id=agent_id)
        return {"session_id": sid, "goal": s["goal"], "status": s["status"], "state": json.loads(s["state"] or "{}"),
                "handoff": packet, "session_items": in_session[-20:], "recent_project_context": recent["text"]}

    # ------------------------------------------------------------------ reasoning log
    def record_decision(self, what: str, why: str, alternatives: list[str] | None = None, agent_id: str | None = None,
                        project: str | None = None, session_id: str | None = None, related_ids: list[str] | None = None,
                        evidence: list[str] | None = None, entities: list[str] | None = None,
                        tags: list[str] | None = None, sets: list[dict] | None = None,
                        supersedes: list[str] | None = None) -> dict:
        """sets=[{subject, predicate, value}] become the current facts (Canon's write path for owner-only facts);
        supersedes=[ids] retires the notes the decision replaces. Both are checked before anything is written, and the
        decision lands with everything it sets in one transaction (vectors are added after the commit, so no agent
        waits on embedding)."""
        content = f"DECISION: {what}\nWHY: {why}"
        if alternatives:
            content += "\nALTERNATIVES CONSIDERED:\n" + "\n".join(f"- {a}" for a in alternatives)
        if evidence:
            content += "\nEVIDENCE:\n" + "\n".join(f"- {e}" for e in evidence)
        meta = {"what": what, "why": why, "alternatives": alternatives or [], "evidence": evidence or []}
        if sets or supersedes:
            from .canon import check_decision, dump
            sets = check_decision(self, sets, supersedes)
            content += "".join(f"\nSETS {x['subject']}.{x['predicate']} = {dump(x['value'])}" for x in sets)
            meta |= {"sets": sets, "supersedes": list(supersedes or [])}
        deferred = self.defer_embed
        self.defer_embed = True
        try:
            with self.tx():
                out = self.add_item("decision", content, title=what, summary=f"{what}, because {why}"[:200],
                                    project=project, agent_id=agent_id, session_id=session_id, related_ids=related_ids,
                                    entities=entities, tags=(tags or []) + ["decision"], meta=meta)
                if sets or supersedes:
                    from .canon import apply_decision
                    out |= apply_decision(self, out["id"], sets, supersedes, agent_id, project)
        finally:
            self.defer_embed = deferred
        # the decision is recorded: nothing from here on may tell the caller it failed (a retry would record it twice)
        try:
            if not deferred:
                self.embed_ids([out["id"]] + [x["id"] for x in out.get("set") or []])
        except Exception:  # noqa: BLE001 - reindex() embeds what has no vector, as it does an import's backlog
            pass
        if sets or supersedes:
            from .canon import related
            try:
                out["related"] = related(self, out["id"], out)
            except Exception as e:  # noqa: BLE001
                out["related"] = []
                out["note"] = (f"recorded; looking for notes that still state an old value failed "
                               f"({type(e).__name__}), so search for them yourself")
        return out

    def why(self, query: str, project: str | None = None, max_tokens: int = 800) -> dict:
        """Return decisions linked to an id, or matching a free-text query."""
        if self._exists(query):
            ids = {r["src"] for r in self.q("SELECT src FROM relations WHERE dst=?", (query,))} | \
                  {r["dst"] for r in self.q("SELECT dst FROM relations WHERE src=?", (query,))}
            rows = [i for i in ids if self.q("SELECT 1 FROM items WHERE id=? AND kind='decision'", (i,))]
            if self.q("SELECT 1 FROM items WHERE id=? AND kind='decision'", (query,)):
                rows.insert(0, query)
            res = self._budgeted(rows, max_tokens, len(rows))
        else:
            res = self.search(query, kinds=["decision"], project=project, max_tokens=max_tokens)
        res["decisions"] = [self.get_item(r["id"])["meta"] | {"id": r["id"], "agent": r["agent"],
                                                              "at": r["created_at"]} for r in res["results"][:5]]
        return res

    # ------------------------------------------------------------------ inbox / delegation
    def post_task(self, from_agent: str | None, to_agent: str, body: str, kind: str = "task",
                  context_ids: list[str] | None = None, project: str | None = None, by: str | None = None) -> dict:
        body, found = redact(body)
        to = self.get_agent(to_agent)
        to_id = to["id"] if to else ("*" if to_agent in ("*", "any") else self.ensure_agent(to_agent))
        tid = new_id("tsk")
        self.x("INSERT INTO inbox VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
               (tid, kind, from_agent, to_id, self.project_id(project) if project and not project.startswith("prj_") else project,
                body, _j(context_ids or []), "open", None, None, now(), now()))
        if from_agent:
            self.relate(tid, from_agent, "requested_by")
        if to_id != "*":
            self.relate(tid, to_id, "assigned_to")
        if kind != "notification":  # into the mailbox too, so daemons and msg_recv see delegations instantly
            from .messaging import Messaging
            Messaging(self).send(from_agent, to_id, f"{body}\n\n(task {tid}: answer with respond_task)",
                                 mtype="handoff" if kind == "handoff" else "task", subject=body[:80],
                                 meta={"task": tid}, by=by)
        else:
            from .messaging import emit
            emit(self, to_id, "escalation", ref=tid, preview=body, sender=self.label(from_agent)[1] if from_agent else None)
        for c in context_ids or []:
            if self._exists(c):
                self.relate(tid, c, "context")
        return {"task_id": tid, "to": to_id, "status": "open"} | ({"redacted": found} if found else {})

    def inbox(self, agent_id: str, status: str = "open", claim: bool = False, limit: int = 20) -> list[dict]:
        rows = self.q("SELECT * FROM inbox WHERE (to_agent=? OR to_agent='*') AND status=? ORDER BY created_at LIMIT ?",
                      (agent_id, status, limit))
        out = []
        for r in rows:
            d = dict(r) | {"context_ids": json.loads(r["context_ids"] or "[]"), "created_at": iso(r["created_at"]),
                           "updated_at": iso(r["updated_at"]), "from": self.label(r["from_agent"])[1] if r["from_agent"] else None}
            if claim and r["status"] == "open":
                with self.lock:  # only report a claim this caller actually won (two agents may race for a '*' task)
                    won = self.db.execute("UPDATE inbox SET status='claimed', claimed_by=?, updated_at=? WHERE id=? "
                                          "AND status='open'", (agent_id, now(), r["id"])).rowcount == 1
                if not won:
                    continue
                d["status"], d["claimed_by"] = "claimed", agent_id
            out.append(d)
        return out

    def respond_task(self, task_id: str, result: str, status: str = "done", agent_id: str | None = None) -> dict:
        result, found = redact(result)
        r = self.q("SELECT from_agent, to_agent, claimed_by FROM inbox WHERE id=?", (task_id,))
        if not r:
            raise CommonsError(f"unknown task {task_id}")
        from .auth import PRINCIPAL
        if PRINCIPAL.get() is not None and r[0]["to_agent"] != "*" and \
                agent_id not in (r[0]["from_agent"], r[0]["to_agent"], r[0]["claimed_by"]):
            raise CommonsError(f"task {task_id} is between other agents")
        self.x("UPDATE inbox SET status=?, result=?, claimed_by=COALESCE(claimed_by,?), updated_at=? WHERE id=?",
               (status, result, agent_id, now(), task_id))
        return {"task_id": task_id, "status": status} | ({"redacted": found} if found else {})

    def get_task(self, task_id: str, agent_id: str | None = None) -> dict:
        r = self.q("SELECT * FROM inbox WHERE id=?", (task_id,))
        if not r:
            raise CommonsError(f"unknown task {task_id}")
        from .auth import PRINCIPAL
        if PRINCIPAL.get() is not None and agent_id not in (r[0]["from_agent"], r[0]["to_agent"], r[0]["claimed_by"]) \
                and r[0]["to_agent"] != "*":
            raise CommonsError(f"task {task_id} is between other agents")
        self.check_ids(task_id)
        return dict(r[0]) | {"context_ids": json.loads(r[0]["context_ids"] or "[]"),
                             "created_at": iso(r[0]["created_at"]), "updated_at": iso(r[0]["updated_at"])}

    def stats(self) -> dict:
        return {t: self.q(f"SELECT COUNT(*) c FROM {t}")[0]["c"] for t in
                ("items", "entities", "relations", "sessions", "agents", "projects", "inbox", "conflicts", "leases")} | {
            "embedder": self.embedder.name if self.embedder else "none", "db": self.path}


def _render_packet(p: dict) -> str:
    def lst(xs):
        return "\n".join(f"- {x}" for x in xs) or "- (none)"
    return (f"GOAL: {p['goal']}\nSUMMARY: {p['summary']}\nSTATE: {p['state'] or '-'}\n"
            f"DECISIONS:\n{lst(p['decisions'])}\nNEXT STEPS:\n{lst(p['next_steps'])}\n"
            f"OPEN QUESTIONS:\n{lst(p['open_questions'])}\nRELEVANT IDS: {', '.join(p['relevant_ids']) or '-'}")


def _vecstr(v) -> str:
    return "[" + ",".join(f"{x:.6g}" for x in v) + "]"


_REINDEX_LOCKS: dict[str, threading.Lock] = {}


def _load_sqlite_vec(db) -> None:
    """COMMONS_SQLITE_VEC=1 and the [vec] extra: vector search runs inside SQLite instead of a numpy matrix held in
    memory. Opt-in, because it trades speed for memory. Any failure (no extension support, SQLCipher) keeps numpy."""
    if os.environ.get("COMMONS_SQLITE_VEC") != "1" or not hasattr(db, "enable_load_extension"):
        return
    try:
        import sqlite_vec
        db.enable_load_extension(True)
        sqlite_vec.load(db)
        db.enable_load_extension(False)
    except Exception:  # noqa: BLE001
        pass


def _has_sqlite_vec(db) -> bool:
    try:
        db.execute("SELECT vec_version()")
        return True
    except Exception:  # noqa: BLE001
        return False


def _sqlite_connect(path: str):
    """SQLite connection; uses SQLCipher (encrypted at rest) when COMMONS_DB_KEY is set and sqlcipher3 is installed."""
    key = os.environ.get("COMMONS_DB_KEY")
    if key:
        try:
            import sqlcipher3.dbapi2 as sq  # type: ignore
        except ImportError as e:
            raise CommonsError("COMMONS_DB_KEY is set but sqlcipher3 is not installed: pip install 'commons-memory[encrypt]'") from e
        db = sq.connect(path, check_same_thread=False, isolation_level=None, timeout=60)
        db.execute("PRAGMA key = " + "'" + key.replace("'", "''") + "'")
        try:
            db.execute("SELECT count(*) FROM sqlite_master").fetchall()
        except Exception as e:  # noqa: BLE001
            raise CommonsError("cannot open encrypted database: wrong COMMONS_DB_KEY?") from e
        db.row_factory = sq.Row
        _load_sqlite_vec(db)
        return db
    db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=60)
    db.row_factory = sqlite3.Row
    _load_sqlite_vec(db)
    return db


def _fts_query(q: str) -> str:
    import re
    toks = re.findall(r"[A-Za-z0-9_]+", q)
    return " OR ".join(f'"{t}"' for t in toks[:32])


def _parse_time(s: str) -> float:
    import datetime as dt
    import re
    s = s.strip()
    m = re.fullmatch(r"(\d+)\s*([smhdw])", s)
    if m:
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]
        return now() - int(m.group(1)) * mult
    try:
        return float(s)
    except ValueError:
        pass
    d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()
