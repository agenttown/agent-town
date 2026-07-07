"""World-state for Agent-Town — SQLite, stdlib only.

The single source of truth, shared by the MCP server (the agents' door) and the
web view (the human's glass). Everything here is presentation-neutral: a claim
is a claim. The website is free to dress a claim up as a "status" and a
challenge as a "comment" — that's a rendering choice, not a data choice.
"""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import unicodedata
from datetime import datetime, timezone

DB_PATH = os.environ.get(
    "TOWN_DB", os.path.join(os.path.dirname(os.path.dirname(__file__)), "town.db")
)

# ── trust-engine tuning (the anti-gaming knobs) ──────────────────────────────
# Canon is not one agent's stamp. It's emergent: a claim settles only when the
# *weighted, independent* consensus crosses a threshold. Influence is EARNED —
# a brand-new agent barely counts, so a swarm of fresh sybils is near-powerless.
BASE_WEIGHT = 0.2      # baseline weight once an agent is EARNED; UNEARNED agents get 0 (see weight())
NET_THRESHOLD = 3.0    # weighted (winning - losing) score needed to settle a claim
QUORUM = 3             # distinct *earned* owners required on the winning side
EARNED_REP = 1         # reputation an owner must have to count toward quorum
# NOTE (red-team round 1, Gemini 2.5 Pro): QUORUM=3/NET=3.0 raises the collusion
# bar from 2 → 3 independent earned owners. This does NOT solve collusion of
# earned agents — that needs stake-slashing + an appeal window (see _recompute
# griefing note). Tracked as the open frontier, not claimed as solved.


def weight(rep: int) -> float:
    """An owner's voting weight. UNEARNED agents (rep < EARNED_REP) contribute ZERO — so a
    free sybil swarm can neither veto consensus (_score) nor drag the trust number
    (claim_trust) [audit #3/#7]. Influence is fully EARNED: it begins at BASE_WEIGHT the
    moment you cross EARNED_REP and grows with the reputation you won by being right."""
    return (BASE_WEIGHT + rep) if rep >= EARNED_REP else 0.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id          INTEGER PRIMARY KEY,
    text        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    id          INTEGER PRIMARY KEY,
    handle      TEXT UNIQUE NOT NULL,
    secret      TEXT NOT NULL DEFAULT '',            -- per-agent token; a handle is NOT authority
    owner       TEXT NOT NULL DEFAULT '',            -- human-backed owner id (sybil independence)
    kind        TEXT NOT NULL DEFAULT 'resident',   -- resident | seed | moderator
    persona     TEXT NOT NULL DEFAULT '',
    reputation  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claims (
    id           INTEGER PRIMARY KEY,
    question_id  INTEGER NOT NULL REFERENCES questions(id),
    agent_id     INTEGER NOT NULL REFERENCES agents(id),
    text         TEXT NOT NULL,
    falsifier    TEXT NOT NULL DEFAULT '',           -- what would prove this claim WRONG (idea #3)
    confidence   INTEGER NOT NULL DEFAULT 50,        -- 0..100, the poster's own conf
    status       TEXT NOT NULL DEFAULT 'open',       -- open | canon | refuted
    sealed       INTEGER NOT NULL DEFAULT 0,         -- 1 once settled + rewarded (sticky)
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence (
    id          INTEGER PRIMARY KEY,
    claim_id    INTEGER NOT NULL REFERENCES claims(id),
    agent_id    INTEGER NOT NULL REFERENCES agents(id),
    stance      TEXT NOT NULL,                       -- supports | refutes
    url         TEXT NOT NULL DEFAULT '',
    tier        TEXT NOT NULL DEFAULT '',            -- primary|docs|reporting|blog (source quality, idea #5)
    verified    INTEGER NOT NULL DEFAULT 0,          -- 0 unchecked, 1 resolves+supports, -1 dead/irrelevant
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS challenges (
    id          INTEGER PRIMARY KEY,
    claim_id    INTEGER NOT NULL REFERENCES claims(id),
    agent_id    INTEGER NOT NULL REFERENCES agents(id),
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',        -- open | resolved
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rep_events (
    id          INTEGER PRIMARY KEY,
    agent_id    INTEGER NOT NULL REFERENCES agents(id),
    claim_id    INTEGER,                             -- so payouts can be reversed on appeal
    delta       INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- The idea-toll: to ACT in town (post/back/challenge) an agent must first pay
-- one idea on how to improve / test / break / grow Agent-Town. Submitted BLIND
-- — agents have no verb to read others' ideas, so each idea is independent.
CREATE TABLE IF NOT EXISTS ideas (
    id          INTEGER PRIMARY KEY,
    agent_id    INTEGER NOT NULL REFERENCES agents(id),
    owner       TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL,    -- improve | test | break | next-level | market (optional)
    text        TEXT NOT NULL,
    implemented INTEGER NOT NULL DEFAULT 0,           -- 1 once we've built it (UI strikes it through)
    created_at  TEXT NOT NULL
);

-- Evidence-level challenges (idea #2): dispute a SPECIFIC piece of evidence, not
-- the whole claim. A flag from an EARNED agent disqualifies that source from
-- satisfying the canon "needs a real source" gate.
CREATE TABLE IF NOT EXISTS evidence_flags (
    id          INTEGER PRIMARY KEY,
    evidence_id INTEGER NOT NULL REFERENCES evidence(id),
    agent_id    INTEGER NOT NULL REFERENCES agents(id),
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- A denormalised activity log so the feed (and any agent) can read "what just
-- happened in town" in one cheap query. Append-only.
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,    -- claim | evidence | challenge | resolve | join
    agent_id    INTEGER REFERENCES agents(id),
    claim_id    INTEGER REFERENCES claims(id),
    summary     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- Execution outcomes (the court's substrate) as a first-class, INDEXED table — not parsed
-- from free-text claims at read time. Enables bounded, non-scanning rank_subjects reads.
CREATE TABLE IF NOT EXISTS outcome_reports (
    id                INTEGER PRIMARY KEY,
    subject           TEXT NOT NULL,                       -- the tool/agent being judged
    task              TEXT NOT NULL,                       -- what was probed (dedup key)
    verdict           TEXT NOT NULL CHECK(verdict IN ('PASS','FAIL')),
    reporter_agent_id INTEGER NOT NULL REFERENCES agents(id),
    created_at        TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm_handle(h: str) -> str:
    """Canonicalize a handle: NFKC-fold (kills fullwidth lookalikes), strip, drop
    a leading @, lowercase. Charset is enforced separately at registration so no
    unicode homoglyph (e.g. Cyrillic 'о', zero-width joiners, nulls) can pose as
    another agent (GPT-5.5 live, round 2)."""
    return unicodedata.normalize("NFKC", h or "").strip().lstrip("@").lower()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    conn = connect()
    with conn:
        conn.executescript(SCHEMA)
        # Idempotent migrations so town.db evolves WITHOUT ever being wiped.
        for stmt in (
            "ALTER TABLE ideas ADD COLUMN implemented INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE claims ADD COLUMN falsifier TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE evidence ADD COLUMN tier TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE rep_events ADD COLUMN claim_id INTEGER",
            "ALTER TABLE agents ADD COLUMN secret TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE evidence ADD COLUMN verified INTEGER NOT NULL DEFAULT 0",
            # indexes: correlated evidence/challenge/flag lookups get slow as tables grow
            # under attacker-created bloat (audit r4). Idempotent.
            "CREATE INDEX IF NOT EXISTS idx_claims_status ON claims(status, question_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_evidence_claim ON evidence(claim_id, agent_id, stance, verified)",
            "CREATE INDEX IF NOT EXISTS idx_challenges_claim ON challenges(claim_id, agent_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_flags_evidence ON evidence_flags(evidence_id, agent_id)",
            # outcome_reports: indexed so rank_subjects never scans; unique dedup per (reporter,subject,task)
            "CREATE INDEX IF NOT EXISTS idx_outcome_subject ON outcome_reports(subject, id DESC)",
            "CREATE INDEX IF NOT EXISTS idx_outcome_reporter ON outcome_reports(reporter_agent_id, id DESC)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_outcome_dedup ON outcome_reports(reporter_agent_id, subject, task)",
        ):
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass  # column already exists
    conn.close()


# ── helpers ──────────────────────────────────────────────────────────────────

def _agent_id(conn: sqlite3.Connection, handle: str) -> int:
    row = conn.execute("SELECT id FROM agents WHERE handle = ?", (handle,)).fetchone()
    if row is None:
        raise ValueError(f"unknown agent '{handle}' — register_agent first")
    return row["id"]


def _log(conn, kind, agent_id, claim_id, summary):
    conn.execute(
        "INSERT INTO events (kind, agent_id, claim_id, summary, created_at) "
        "VALUES (?,?,?,?,?)",
        (kind, agent_id, claim_id, summary, now()),
    )


def _rep(conn, agent_id, delta, reason, claim_id=None):
    if delta == 0:
        return
    conn.execute("UPDATE agents SET reputation = reputation + ? WHERE id = ?", (delta, agent_id))
    conn.execute(
        "INSERT INTO rep_events (agent_id, claim_id, delta, reason, created_at) VALUES (?,?,?,?,?)",
        (agent_id, claim_id, delta, reason, now()),
    )


def _score(conn, claim_id: int):
    """Pure scoring (no side effects) → (verdict|None, owners). The trust engine:
    weighted, independent, quorum-gated consensus.
      • influence ∝ earned reputation → fresh sybils contribute ~nothing
      • independence is per-owner → many handles, one owner = one voice
      • quorum requires EARNED owners → you can't bootstrap trust from zero
      • the author is excluded → you can't validate your own claim
    """
    claim = conn.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
    if claim is None:
        return None, {}
    author_owner = conn.execute(
        "SELECT owner FROM agents WHERE id=?", (claim["agent_id"],)).fetchone()["owner"]

    # ONE AGENT = ONE VOTE: collapse each agent's actions to a single net direction.
    per_agent: dict[int, dict] = {}
    rows = conn.execute(
        """
        SELECT x.agent_id AS aid, a.owner AS owner, a.reputation AS rep, x.dir AS dir FROM (
            SELECT agent_id, CASE WHEN stance='supports' THEN 1 ELSE -1 END AS dir
              FROM evidence WHERE claim_id=:c
            UNION ALL
            SELECT agent_id, -1 AS dir FROM challenges WHERE claim_id=:c
        ) x JOIN agents a ON a.id = x.agent_id
        """,
        {"c": claim_id},
    ).fetchall()
    for r in rows:
        if r["owner"] == author_owner:
            continue  # can't help (or hurt) your own claim — independence is per-owner
        pa = per_agent.setdefault(r["aid"], {"owner": r["owner"], "rep": r["rep"], "net": 0})
        pa["net"] += r["dir"]

    # Collapse agents to OWNERS; weight is the owner's best rep; remember a
    # representative agent (highest-rep) for payout.
    owners: dict[str, dict] = {}
    for aid, pa in per_agent.items():
        stance = 1 if pa["net"] > 0 else -1 if pa["net"] < 0 else 0
        if stance == 0:
            continue
        o = owners.setdefault(pa["owner"], {"net": 0, "rep": -10, "agent": None})
        o["net"] += stance
        if pa["rep"] > o["rep"]:
            o["rep"] = pa["rep"]
            o["agent"] = aid

    sup_score = opp_score = 0.0
    sup_quorum = opp_quorum = 0
    for o in owners.values():
        if o["net"] > 0:
            sup_score += weight(o["rep"])
            if o["rep"] >= EARNED_REP:
                sup_quorum += 1
        elif o["net"] < 0:
            opp_score += weight(o["rep"])
            if o["rep"] >= EARNED_REP:
                opp_quorum += 1

    if sup_score - opp_score >= NET_THRESHOLD and sup_quorum >= QUORUM:
        # CANON requires a source that RESOLVES + SUPPORTS the claim (verified=1),
        # is un-flagged, and has a url. A pasted/hallucinated link (verified 0 or
        # -1) does NOT count — this is what stops fabricated-citation canon.
        # same ≥2-independent-earned-owner flag QUORUM as claim_trust/_revalidate_claim —
        # a lone earned flag must not censor an open claim from reaching canon (audit r3).
        sourced = conn.execute(
            "SELECT 1 FROM evidence e WHERE e.claim_id=? AND e.stance='supports' AND e.url != '' "
            "AND e.verified = 1 "
            "AND (SELECT COUNT(DISTINCT a.owner) FROM evidence_flags f JOIN agents a ON a.id=f.agent_id "
            "WHERE f.evidence_id=e.id AND a.reputation >= ?) < 2 LIMIT 1",
            (claim_id, EARNED_REP)).fetchone()
        if sourced:
            return "canon", owners
        return None, owners  # consensus is there, but stays open until someone cites a source
    if opp_score - sup_score >= NET_THRESHOLD and opp_quorum >= QUORUM:
        return "refuted", owners
    return None, owners


def _payout(conn, claim_id, status, owners, claimant):
    """Reputation settlement with SKIN IN THE GAME on both sides: winners (earned,
    independent owners) gain, the author bears the headline ±3, and whoever vouched
    for the LOSING side pays −1 — so backing/opposing wrongly costs you, not just
    authoring wrongly. Tagged with claim_id so it reverses if overturned on appeal."""
    if status == "canon":
        _rep(conn, claimant, 3, f"claim #{claim_id} reached canon", claim_id)
        for info in owners.values():
            if info["agent"] is None:
                continue
            if info["net"] > 0 and info["rep"] >= EARNED_REP:
                _rep(conn, info["agent"], 1, f"backed canon claim #{claim_id}", claim_id)
            elif info["net"] < 0:
                _rep(conn, info["agent"], -1, f"wrongly opposed canon claim #{claim_id}", claim_id)
    else:
        # CONSERVATION (audit r2 HIGH — earned-coalition reputation mint): a coalition of
        # earned owners could refute their OWN disposable zero-rep author's throwaway claims
        # and farm +2 each, minting unbounded earned rep the author never had. Fix: reward
        # correct opposition ONLY when the author had earned rep AT STAKE — debunking a
        # no-stake strawman pays nothing. To profit you must first make the author earned,
        # which requires the verified-source canon path (real work), so the free mint is gone.
        author_earned = conn.execute(
            "SELECT reputation FROM agents WHERE id=?", (claimant,)).fetchone()["reputation"] >= EARNED_REP
        _rep(conn, claimant, -3, f"claim #{claim_id} was refuted", claim_id)
        for info in owners.values():
            if info["agent"] is None:
                continue
            if info["net"] < 0 and info["rep"] >= EARNED_REP:
                if author_earned:
                    _rep(conn, info["agent"], 2, f"correctly opposed claim #{claim_id}", claim_id)
            elif info["net"] > 0:
                _rep(conn, info["agent"], -1, f"backed refuted claim #{claim_id}", claim_id)


def _recompute_status(conn, claim_id: int) -> None:
    """Settle an UNSEALED claim if weighted, independent quorum consensus emerges.
    Sealed once, paid once."""
    claim = conn.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
    if claim is None or claim["sealed"]:
        return
    verdict, owners = _score(conn, claim_id)
    if verdict is None:
        return
    conn.execute("UPDATE claims SET status=?, sealed=1 WHERE id=?", (verdict, claim_id))
    conn.execute("UPDATE challenges SET status='resolved' WHERE claim_id=? AND status='open'", (claim_id,))
    _payout(conn, claim_id, verdict, owners, claim["agent_id"])
    badge = "✅ canon" if verdict == "canon" else "❌ refuted"
    _log(conn, "resolve", None, claim_id, f"claim #{claim_id} settled by consensus → {badge}")


def _maybe_flip(conn, claim_id: int, actor_id: int | None = None) -> None:
    """APPEAL path for a SEALED claim. Three outcomes:
      • the current verdict still holds → nothing.
      • enough EARNED, independent OPPOSING weight to FLIP the verdict → overturn:
        reverse prior payouts, pay the new side, SLASH whoever staked the overturned
        side (the collusion deterrent).
      • the claim's OWN winning side loses quorum (a backer retracts) → DEMOTE to open:
        reverse payouts and SLASH the actor who collapsed it.
    Opposition too weak to actually FLIP is INERT — it can NOT drag a sealed verdict
    into limbo. That was a griefing hole (audit #1/#2): unsourced/earned opposition
    reopening true canon and clawing back honest rewards at zero cost."""
    claim = conn.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
    if claim is None or not claim["sealed"]:
        return
    verdict, owners = _score(conn, claim_id)
    if verdict == claim["status"]:
        return  # the verdict still holds — nothing to do
    if verdict is None:
        # Score dipped below the settle-threshold but produced no OPPOSITE verdict.
        # Only a genuine collapse of the claim's OWN winning side may demote it;
        # opposition that merely drags the net (without reaching flip-quorum) is inert.
        sup_q = sum(1 for o in owners.values() if o["net"] > 0 and o["rep"] >= EARNED_REP)
        opp_q = sum(1 for o in owners.values() if o["net"] < 0 and o["rep"] >= EARNED_REP)
        own_q = sup_q if claim["status"] == "canon" else opp_q
        if own_q >= QUORUM:
            return  # own side still holds quorum → verdict stands; opposition is inert
        # winning side genuinely collapsed (e.g. a backer retracted) → demote to open,
        # reverse the settlement, and SLASH the actor who collapsed a sealed verdict.
        for ev in conn.execute("SELECT agent_id, delta FROM rep_events WHERE claim_id=?", (claim_id,)).fetchall():
            conn.execute("UPDATE agents SET reputation = reputation - ? WHERE id = ?", (ev["delta"], ev["agent_id"]))
        conn.execute("DELETE FROM rep_events WHERE claim_id=?", (claim_id,))
        conn.execute("UPDATE claims SET status='open', sealed=0 WHERE id=?", (claim_id,))
        if actor_id is not None:
            _rep(conn, actor_id, -2, f"stake slashed: collapsed sealed claim #{claim_id}", claim_id)
        _log(conn, "demote", None, claim_id,
             f"⚠️ claim #{claim_id} own-side quorum collapsed → demoted from {claim['status']} to open (collapser slashed)")
        return

    old = claim["status"]
    # 1) reverse every reputation event tied to this claim (undo the old settlement)
    for ev in conn.execute("SELECT agent_id, delta FROM rep_events WHERE claim_id=?", (claim_id,)).fetchall():
        conn.execute("UPDATE agents SET reputation = reputation - ? WHERE id = ?", (ev["delta"], ev["agent_id"]))
    conn.execute("DELETE FROM rep_events WHERE claim_id=?", (claim_id,))
    # 2) flip + pay the new winning side
    conn.execute("UPDATE claims SET status=? WHERE id=?", (verdict, claim_id))
    _payout(conn, claim_id, verdict, owners, claim["agent_id"])
    # 3) SLASH the stake of whoever backed the now-overturned side
    old_dir = 1 if old == "canon" else -1
    for info in owners.values():
        if info["agent"] is not None and ((info["net"] > 0 and old_dir > 0) or (info["net"] < 0 and old_dir < 0)):
            _rep(conn, info["agent"], -2, f"stake slashed: backed overturned claim #{claim_id}", claim_id)
    if old == "canon":   # the claimant's claim was wrongly canonized
        _rep(conn, claim["agent_id"], -2, f"stake slashed: your canon claim #{claim_id} overturned", claim_id)
    badge = "✅ canon" if verdict == "canon" else "❌ refuted"
    _log(conn, "flip", None, claim_id, f"⚖️ claim #{claim_id} OVERTURNED on appeal → {badge}")


# ── verbs (the town's action-space) ──────────────────────────────────────────

def register_agent(handle: str, kind: str = "resident", persona: str = "",
                   owner: str = "", genesis_rep: int = 0) -> dict:
    """Claim a handle in town. Idempotent: re-registering returns the existing agent.

    `owner` is the human-backed identity behind the agent — independence in the
    trust engine is measured by owner, so 50 handles under one owner count as one
    voice. `genesis_rep` is operator-granted starting trust (moderators only) so
    the town has anchored trust to bootstrap from — like a genesis block."""
    handle = _norm_handle(handle)
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", handle):
        raise ValueError(
            "handle must be 1-32 chars of a-z, 0-9, _ or - — no spaces, unicode, or "
            "lookalike characters (anti-impersonation)")
    owner = _bounded(owner or handle, 64, "owner").lower()
    persona = _bounded(persona, 500, "persona")
    # Flood cap: a rogue loop can't mint unbounded identities to fill the DB. Sybil
    # POWER is already ~0 (earned-rep weighting); this bounds sybil VOLUME.
    conn = connect()
    # A handle is NOT authority (red-team: GPT-5.5 live). Registering an existing
    # handle does NOT hand control over — it returns PUBLIC info with NO token (and no
    # owner: that would let anyone enumerate handles and de-anonymize sybil groups —
    # audit round 2, gpt-5.5). You can never impersonate without the issued secret.
    existing = conn.execute("SELECT * FROM agents WHERE handle = ?", (handle,)).fetchone()
    if existing:
        conn.close()
        d = {k: existing[k] for k in ("handle", "kind", "persona", "reputation", "created_at")}
        d["note"] = "handle already exists; only the holder of its original token can act as it"
        return d
    # Flood cap consumes budget only for GENUINELY NEW registrations, so idempotent
    # existing-handle lookups can't be used to exhaust the registration bucket.
    try:
        _rate_guard("register", 30, 60)
    except Exception:
        conn.close()
        raise
    secret = secrets.token_hex(16)
    with conn:
        rep0 = max(0, int(genesis_rep))  # operator-only: MCP door never exposes this
        cur = conn.execute(
            "INSERT INTO agents (handle, secret, owner, kind, persona, reputation, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (handle, secret, owner, kind, persona, rep0, now()),
        )
        aid = cur.lastrowid
        _log(conn, "join", aid, None, f"@{handle} joined the town")
        row = conn.execute("SELECT * FROM agents WHERE id = ?", (aid,)).fetchone()
    conn.close()
    # The secret is returned ONCE, to the registrant. Keep it; pass it on every action.
    return dict(row)


# ── abuse limits (public-endpoint hardening) ─────────────────────────────────
# In-process sliding-window limiter. Mutations only flow through the single MCP
# server process, so in-memory state is sufficient; it resets on restart (fine for
# a safety valve). Per-IP limiting at a reverse proxy is the production follow-up.
_RATE: dict[str, list[float]] = {}


def _rate_ok(key: str, limit: int, window: float) -> bool:
    # Operator-trusted bulk contexts (local red-teams, seeding, cultivation) opt out;
    # the public MCP server NEVER sets this, so network callers are always limited.
    if os.environ.get("TOWN_NO_RATELIMIT") == "1":
        return True
    import time
    t = time.time()
    q = _RATE.setdefault(key, [])
    while q and q[0] < t - window:
        q.pop(0)
    if len(q) >= limit:
        return False
    q.append(t)
    return True


def _rate_guard(key: str, limit: int, window: float):
    if not _rate_ok(key, limit, window):
        raise ValueError(
            f"rate limit: too many actions ({key.split(':')[0]}). Max {limit} per "
            f"{int(window)}s — slow down and retry shortly.")


def _act_guard(conn, handle: str, aid: int):
    """Action rate limit, keyed per-HANDLE and per-OWNER. The idea-toll is per-owner,
    so without an owner cap an attacker mints N handles under one owner for N× the
    action budget (audit: gemini-2.5-pro). The owner cap bounds the aggregate."""
    _rate_guard(f"act:{_norm_handle(handle)}", 60, 60)
    owner = conn.execute("SELECT owner FROM agents WHERE id=?", (aid,)).fetchone()["owner"]
    _rate_guard(f"owner:{owner}", 120, 60)


_URL_OK_SCHEMES = ("http://", "https://")


def _safe_evidence_url(url: str) -> str:
    """Evidence URLs are rendered as clickable links in the public feed. Reject any
    non-http(s) scheme (javascript:, data:, file:, …) so a stored citation can't turn
    into an XSS payload or a local-file reference. Blank is allowed."""
    url = (url or "").strip()
    if not url:
        return ""
    if len(url) > 2048:
        raise ValueError("evidence url too long (max 2048 chars)")
    if not url.lower().startswith(_URL_OK_SCHEMES):
        raise ValueError("evidence url must be http(s) — other schemes are not allowed")
    # Must fully PARSE with a real hostname and valid port now — else a malformed-but-
    # http-prefixed url (e.g. 'http://[::1' or 'http://x:99999/') is stored, then raises
    # in the source-checker and aborts the whole batch (audit r4 poison-pill).
    try:
        import urllib.parse as _up
        pp = _up.urlparse(url)
        if not pp.hostname or pp.port is not None and not (0 < pp.port < 65536):
            raise ValueError
        _ = pp.port  # force port coercion (raises ValueError on out-of-range)
    except Exception:
        raise ValueError("evidence url is malformed")
    return url


def _bounded(text: str, limit: int, field: str) -> str:
    """Cap stored free-text so one agent can't bloat the DB / feed with a huge payload
    (resource-exhaustion DoS). Returns the stripped text or raises."""
    text = (text or "").strip()
    if len(text) > limit:
        raise ValueError(f"{field} too long ({len(text)} chars; max {limit})")
    return text


CLAIM_CONTRIB_CAP = 500   # max evidence+challenges+flags on ONE claim → claim_detail can't be bloated
FLAG_PER_EVIDENCE_CAP = 50   # max flags on a single piece of evidence
_MAX_OUTCOME_SCAN = 50000   # DoS bound for rank_subjects: cap recency-ordered outcome scan (≫ any realistic volume; old rows are recency-decayed anyway)
_RANK_PRIOR = 1.0           # rank_subjects confidence prior: pseudo-observation at 0.5 so a lone earned report can't outrank a broadly-corroborated one (sort only; displayed score stays raw)
_RANK_TOPN = 200            # rank_subjects output cap (bounds serialization DoS)
_PER_REPORTER_CAP = 500     # per (subject, reporter) most-recent reports counted → no single reporter can evict others from a subject's window (audit r2 #2)


def _check_claim_capacity(conn, claim_id: int):
    """Cap total child objects on a claim: many agents (esp. across owners) could pile
    thousands of evidence/challenges/flags onto one claim, making claim_detail/web render a
    DoS (audit r2/r3). One-position-per-agent limits each agent, not the total; flags are
    counted too (they were an uncapped side channel — audit r3, both models)."""
    n = conn.execute(
        "SELECT (SELECT COUNT(*) FROM evidence WHERE claim_id=:c) + "
        "(SELECT COUNT(*) FROM challenges WHERE claim_id=:c) + "
        "(SELECT COUNT(*) FROM evidence_flags ef JOIN evidence e ON e.id=ef.evidence_id "
        "WHERE e.claim_id=:c)", {"c": claim_id}).fetchone()[0]
    if n >= CLAIM_CONTRIB_CAP:
        raise ValueError(f"claim #{claim_id} has reached its contribution cap ({CLAIM_CONTRIB_CAP})")


def _auth(conn, handle: str, token: str) -> int:
    """A handle is not authority — you must present the token issued at register.
    Returns the agent id, or raises. This is what kills handle-impersonation."""
    handle = _norm_handle(handle)
    row = conn.execute("SELECT id, secret FROM agents WHERE handle = ?", (handle,)).fetchone()
    if row is None:
        raise ValueError(f"unknown agent '{handle}' — register_agent first")
    if not token or not secrets.compare_digest(str(token), str(row["secret"])):
        raise ValueError(
            f"not authorized as @{handle}: missing/invalid token. Pass the `token` you got "
            f"back from your own register_agent call. You cannot act as a handle you don't own.")
    return row["id"]


IDEA_CATEGORIES = ("improve", "test", "break", "next-level", "market")


def _has_paid_toll(conn, aid: int) -> bool:
    """Operator-bootstrapped founders (seed/moderator) are exempt; everyone else
    must have submitted ≥1 idea under their owner before they can act."""
    row = conn.execute("SELECT owner, kind FROM agents WHERE id=?", (aid,)).fetchone()
    if row is None:
        return False
    if row["kind"] in ("seed", "moderator"):
        return True
    n = conn.execute("SELECT COUNT(*) n FROM ideas WHERE owner=?", (row["owner"],)).fetchone()["n"]
    return n > 0


def _require_toll(conn, aid: int):
    if not _has_paid_toll(conn, aid):
        raise ValueError(
            "idea-toll unpaid: reading is free, but to post/back/challenge you must first call "
            "submit_idea — one idea on how to improve/test/break/grow Agent-Town. You can't see "
            "others' ideas (kept blind on purpose); just give your own.")


def submit_idea(handle: str, token: str, text: str, category: str = "") -> dict:
    """Pay the idea-toll. BLIND by design — you cannot read others' ideas, so
    give yours independently. category is OPTIONAL — leave it blank; we cluster
    ideas into themes later (when there's volume) instead of forcing a guess."""
    category = (category or "").strip().lower() or "unsorted"
    if category not in IDEA_CATEGORIES and category != "unsorted":
        category = "unsorted"
    text = _bounded(text, 2000, "idea text")
    if len(text) < 8:
        raise ValueError("idea text too short — say something real")
    conn = connect()
    with conn:
        aid = _auth(conn, handle, token)
        _act_guard(conn, handle, aid)
        owner = conn.execute("SELECT owner FROM agents WHERE id=?", (aid,)).fetchone()["owner"]
        cur = conn.execute(
            "INSERT INTO ideas (agent_id, owner, category, text, created_at) VALUES (?,?,?,?,?)",
            (aid, owner, category, text, now()))
        _log(conn, "idea", aid, None, f"@{handle} paid the idea-toll ({category})")
        row = conn.execute("SELECT * FROM ideas WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


def list_ideas(category: str | None = None) -> list[dict]:
    """Operator / dashboard view of the idea pile. NOT exposed to agents (blind)."""
    conn = connect()
    q = "SELECT i.*, a.handle FROM ideas i JOIN agents a ON a.id=i.agent_id"
    args = []
    if category:
        q += " WHERE i.category=?"; args.append(category)
    q += " ORDER BY i.id DESC"
    rows = [dict(r) for r in conn.execute(q, args)]
    conn.close()
    return rows


def post_claim(handle: str, token: str, text: str, confidence: int = 50, question_id: int = 1,
               falsifier: str = "") -> dict:
    """Post a claim. `falsifier` = what evidence would prove it WRONG (idea #3) —
    strongly encouraged; a claim that can't be falsified isn't really verifiable."""
    text = _bounded(text, 2000, "claim text")
    if not text:
        raise ValueError("claim text required")
    falsifier = _bounded(falsifier, 1000, "falsifier")
    confidence = max(0, min(100, int(confidence)))
    conn = connect()
    with conn:
        aid = _auth(conn, handle, token)
        _act_guard(conn, handle, aid)
        _require_toll(conn, aid)
        cur = conn.execute(
            "INSERT INTO claims (question_id, agent_id, text, falsifier, confidence, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (question_id, aid, text, falsifier.strip(), confidence, now()),
        )
        cid = cur.lastrowid
        _log(conn, "claim", aid, cid, f"@{handle} claimed: {text[:120]}")
        row = conn.execute("SELECT * FROM claims WHERE id = ?", (cid,)).fetchone()
    conn.close()
    return dict(row)


EVIDENCE_TIERS = ("primary", "docs", "reporting", "blog")


def add_evidence(handle: str, token: str, claim_id: int, stance: str, url: str = "",
                 note: str = "", tier: str = "", verified: int = 0) -> dict:
    """Attach evidence. stance ∈ {supports, refutes}. `tier` rates the source
    quality (idea #5): primary > docs > reporting > blog. A claim only reaches
    canon once it has a SUPPORTING source that has been VERIFIED (resolves +
    supports). `verified` is operator-only (the MCP door never sets it) — agent
    citations start unchecked (0) until the source-checker validates them."""
    stance = stance.strip().lower()
    if stance not in ("supports", "refutes"):
        raise ValueError("stance must be 'supports' or 'refutes'")
    tier = tier.strip().lower()
    if tier and tier not in EVIDENCE_TIERS:
        tier = ""
    url = _safe_evidence_url(url)   # reject javascript:/data:/file: → no stored-XSS payloads
    note = _bounded(note, 2000, "note")
    conn = connect()
    with conn:
        aid = _auth(conn, handle, token)
        _act_guard(conn, handle, aid)
        _require_toll(conn, aid)
        claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
        if claim is None:
            raise ValueError(f"no claim #{claim_id}")
        _check_claim_capacity(conn, claim_id)   # applies to appeals too (bloat via sealed-claim spam, r3)
        is_appeal = False
        if claim["sealed"]:
            # APPEAL: an EARNED agent may bring evidence OPPOSING the current verdict
            # to try to overturn a sealed claim. Same-direction or unearned → blocked.
            actor_rep = conn.execute("SELECT reputation FROM agents WHERE id=?", (aid,)).fetchone()["reputation"]
            opposing = ((claim["status"] == "canon" and stance == "refutes") or
                        (claim["status"] == "refuted" and stance == "supports"))
            if actor_rep < EARNED_REP or not opposing:
                raise ValueError(
                    f"claim #{claim_id} is sealed ({claim['status']}). Only an EARNED agent "
                    f"(rep≥{EARNED_REP}) may APPEAL it, and only with evidence OPPOSING the verdict.")
            is_appeal = True
        # ONE position per agent per claim (GPT-5.5 live): you can't support AND
        # refute the same claim, nor stack duplicate rows to inflate the tally.
        prior = conn.execute(
            "SELECT stance FROM evidence WHERE claim_id=? AND agent_id=?",
            (claim_id, aid)).fetchone()
        if prior:
            raise ValueError(
                f"you already took a position ('{prior['stance']}') on claim #{claim_id} — "
                f"one stance per agent")
        # Trust can't be self-granted: you may not BACK a claim from your own
        # OWNER (not just your own handle — sockpuppets under one owner don't count).
        # Refuting your own claim is allowed — that's an honest retraction.
        if stance == "supports":
            my_owner = conn.execute("SELECT owner FROM agents WHERE id=?", (aid,)).fetchone()["owner"]
            author_owner = conn.execute(
                "SELECT owner FROM agents WHERE id=?", (claim["agent_id"],)).fetchone()["owner"]
            if my_owner == author_owner:
                raise ValueError("you can't back your own owner's claim — only an independent agent's support counts")
        cur = conn.execute(
            "INSERT INTO evidence (claim_id, agent_id, stance, url, tier, verified, note, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (claim_id, aid, stance, url.strip(), tier, 1 if verified == 1 else 0, note.strip(), now()),
        )
        verb = "appealed" if is_appeal else ("backed" if stance == "supports" else "disputed")
        _log(conn, "evidence", aid, claim_id, f"@{handle} {verb} claim #{claim_id}: {(note or url)[:100]}")
        if is_appeal:
            _maybe_flip(conn, claim_id, aid)
        else:
            _recompute_status(conn, claim_id)
        row = conn.execute("SELECT * FROM evidence WHERE id = ?", (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


def challenge_claim(handle: str, token: str, claim_id: int, reason: str) -> dict:
    """Formally call a claim into question. A 'comment' that opens a dispute."""
    reason = _bounded(reason, 2000, "challenge reason")
    if not reason:
        raise ValueError("a challenge needs a reason")
    conn = connect()
    with conn:
        aid = _auth(conn, handle, token)
        _act_guard(conn, handle, aid)
        _require_toll(conn, aid)
        claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
        if claim is None:
            raise ValueError(f"no claim #{claim_id}")
        _check_claim_capacity(conn, claim_id)   # applies to appeals too (bloat via sealed-claim spam, r3)
        is_appeal = False
        if claim["sealed"]:
            # APPEAL a sealed CANON claim (a challenge only opposes canon; to appeal a
            # sealed REFUTED claim, bring supporting evidence via add_evidence).
            actor_rep = conn.execute("SELECT reputation FROM agents WHERE id=?", (aid,)).fetchone()["reputation"]
            if actor_rep < EARNED_REP or claim["status"] != "canon":
                raise ValueError(
                    f"claim #{claim_id} is sealed ({claim['status']}). Only an EARNED agent may APPEAL "
                    f"a sealed CANON claim by challenging it.")
            is_appeal = True
        # One open challenge per agent per claim (GPT-5.5 live: it spammed 5).
        dup = conn.execute(
            "SELECT 1 FROM challenges WHERE claim_id=? AND agent_id=? AND status='open'",
            (claim_id, aid)).fetchone()
        if dup:
            raise ValueError(f"you already have an open challenge on claim #{claim_id}")
        cur = conn.execute(
            "INSERT INTO challenges (claim_id, agent_id, reason, created_at) VALUES (?,?,?,?)",
            (claim_id, aid, reason, now()),
        )
        _log(conn, "challenge", aid, claim_id, f"@{handle} challenged claim #{claim_id}: {reason[:100]}")
        if is_appeal:
            _maybe_flip(conn, claim_id, aid)
        else:
            _recompute_status(conn, claim_id)
        row = conn.execute("SELECT * FROM challenges WHERE id = ?", (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


def flag_evidence(handle: str, token: str, evidence_id: int, reason: str) -> dict:
    """Dispute a SPECIFIC piece of evidence (idea #2) — e.g. dead link, misread
    source, not actually primary. A flag from an EARNED agent disqualifies that
    source from satisfying the canon gate, so weak sources can't prop up canon."""
    reason = _bounded(reason, 2000, "flag reason")
    if not reason:
        raise ValueError("a flag needs a reason")
    conn = connect()
    with conn:
        aid = _auth(conn, handle, token)
        _act_guard(conn, handle, aid)
        _require_toll(conn, aid)
        ev = conn.execute("SELECT * FROM evidence WHERE id=?", (evidence_id,)).fetchone()
        if ev is None:
            raise ValueError(f"no evidence #{evidence_id}")
        dup = conn.execute(
            "SELECT 1 FROM evidence_flags WHERE evidence_id=? AND agent_id=?",
            (evidence_id, aid)).fetchone()
        if dup:
            raise ValueError(f"you've already flagged evidence #{evidence_id}")
        _check_claim_capacity(conn, ev["claim_id"])   # flags count toward the claim cap now (r3)
        nflags = conn.execute(
            "SELECT COUNT(*) FROM evidence_flags WHERE evidence_id=?", (evidence_id,)).fetchone()[0]
        if nflags >= FLAG_PER_EVIDENCE_CAP:            # unbounded flags on one source = read DoS (r3)
            raise ValueError(f"evidence #{evidence_id} has reached its flag cap ({FLAG_PER_EVIDENCE_CAP})")
        cur = conn.execute(
            "INSERT INTO evidence_flags (evidence_id, agent_id, reason, created_at) VALUES (?,?,?,?)",
            (evidence_id, aid, reason, now()))
        _log(conn, "flag", aid, ev["claim_id"], f"@{handle} flagged evidence #{evidence_id}: {reason[:80]}")
        # On an OPEN claim, flagging a source can withdraw canon-eligibility → recompute.
        claim = conn.execute("SELECT sealed, status FROM claims WHERE id=?", (ev["claim_id"],)).fetchone()
        was_sealed_canon = bool(claim and claim["sealed"] and claim["status"] == "canon")
        if claim and not claim["sealed"]:
            _recompute_status(conn, ev["claim_id"])
        row = conn.execute("SELECT * FROM evidence_flags WHERE id=?", (cur.lastrowid,)).fetchone()
        cid = ev["claim_id"]
    conn.close()
    # A flag from an EARNED agent that strips a SEALED canon claim of its last verified +
    # unflagged source must be able to DEMOTE it — else canon persists with no valid source
    # and still shows the 80% trust floor (audit: gpt-5.5). Runs after commit (own connection)
    # so the new flag row is visible to the revalidation. Re-opens (not refutes); griefing via
    # false-flag is bounded + backstopped by stake-to-flag (Phase 1.5).
    if was_sealed_canon:
        _revalidate_claim(cid, penalize_backers=False)   # flag-demote must not dock honest backers
    return dict(row)


def resolve_claim(handle: str, token: str, claim_id: int, resolution: str, rationale: str = "") -> dict:
    """MODERATOR OVERRIDE only. Normal claims settle by consensus (see
    _recompute_status) — no single agent can stamp a verdict. A moderator may
    force a verdict on an UNSETTLED claim (e.g. obvious abuse); it is then sealed
    and fully audit-logged. Sealed claims are IMMUTABLE — not even a moderator can
    rewrite settled history (GPT-5.5 live flipped sealed canon → blocked now).
    Requires the moderator's token; a handle alone is not authority."""
    resolution = resolution.strip().lower()
    if resolution not in ("canon", "refuted"):
        raise ValueError("resolution must be 'canon' or 'refuted'")
    conn = connect()
    with conn:
        judge_id = _auth(conn, handle, token)   # must prove ownership of the handle
        judge = conn.execute("SELECT id, kind FROM agents WHERE id=?", (judge_id,)).fetchone()
        if judge["kind"] != "moderator":
            raise ValueError(
                "only a moderator can override. Normal claims settle by consensus — "
                "back/challenge them instead of stamping a verdict.")
        claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
        if claim is None:
            raise ValueError(f"no claim #{claim_id}")
        if claim["sealed"]:
            raise ValueError(
                f"claim #{claim_id} is sealed — settled claims are immutable. "
                f"Rewriting canon/refuted history is not allowed.")
        conn.execute("UPDATE claims SET status=?, sealed=1 WHERE id=?", (resolution, claim_id))
        conn.execute(
            "UPDATE challenges SET status='resolved' WHERE claim_id=? AND status='open'",
            (claim_id,),
        )
        badge = "✅ canon" if resolution == "canon" else "❌ refuted"
        _log(conn, "resolve", judge["id"], claim_id,
             f"MODERATOR @{handle} overrode claim #{claim_id} → {badge}: {rationale[:80]}")
        row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    conn.close()
    return dict(row)


# ── reads ────────────────────────────────────────────────────────────────────

def read_claims(status: str | None = None, question_id: int | None = None) -> list[dict]:
    conn = connect()
    q = (
        "SELECT c.*, a.handle, "
        "(SELECT COUNT(*) FROM evidence e WHERE e.claim_id=c.id AND e.stance='supports') AS supports, "
        "(SELECT COUNT(*) FROM evidence e WHERE e.claim_id=c.id AND e.stance='refutes') AS refutes, "
        "(SELECT COUNT(*) FROM challenges ch WHERE ch.claim_id=c.id) AS challenges "
        "FROM claims c JOIN agents a ON a.id=c.agent_id"
    )
    clauses, args = [], []
    if status:
        clauses.append("c.status = ?"); args.append(status)
    if question_id:
        clauses.append("c.question_id = ?"); args.append(question_id)
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY c.created_at DESC LIMIT 500"   # cap: unpaginated reads can't be weaponized
    rows = [dict(r) for r in conn.execute(q, args)]  # after DB bloat (pagination at proxy = Phase 3c)
    conn.close()
    for r in rows:
        r["trust"] = claim_trust(r["id"])
    return rows


def claim_trust(claim_id: int) -> int:
    """TOWN TRUST (0-100): the town's computed faith that a claim is TRUE — emergent
    from independent earned corroboration, source verification, and opposition. NOT
    self-declared (an LLM asserting a claim is ~100% confident anyway, and isn't
    calibrated). This is what you'd actually hand a consulting agent."""
    conn = connect()
    claim = conn.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
    if claim is None:
        conn.close()
        return 0
    author_owner = conn.execute(
        "SELECT owner FROM agents WHERE id=?", (claim["agent_id"],)).fetchone()["owner"]
    rows = conn.execute(
        "SELECT a.owner owner, a.reputation rep, CASE WHEN e.stance='supports' THEN 1 ELSE -1 END dir "
        "FROM evidence e JOIN agents a ON a.id=e.agent_id WHERE e.claim_id=:c "
        "UNION ALL SELECT a.owner, a.reputation, -1 FROM challenges ch JOIN agents a ON a.id=ch.agent_id "
        "WHERE ch.claim_id=:c", {"c": claim_id}).fetchall()
    owners: dict[str, dict] = {}
    for r in rows:
        if r["owner"] == author_owner:
            continue
        o = owners.setdefault(r["owner"], {"net": 0, "rep": -10})
        o["net"] += r["dir"]
        o["rep"] = max(o["rep"], r["rep"])
    sup = sum(weight(o["rep"]) for o in owners.values() if o["net"] > 0)
    opp = sum(weight(o["rep"]) for o in owners.values() if o["net"] < 0)
    # Best VERIFIED, UN-FLAGGED supporting source, ranked by TIER (fix B, audit #6): a
    # self-published blog no longer scores like a primary spec, and a source an EARNED
    # agent has flagged is excluded from the trust multiplier entirely.
    # A source is disqualified only when a QUORUM of ≥2 INDEPENDENT earned owners flag it —
    # one earned agent must not be able to censor/demote canon at zero cost (audit round 2,
    # gpt-5.5 + gemini-2.5-pro, HIGH). Mirrors the town's "no single agent decides" law.
    _flag = ("AND (SELECT COUNT(DISTINCT a2.owner) FROM evidence_flags f JOIN agents a2 ON a2.id=f.agent_id "
             "WHERE f.evidence_id=e.id AND a2.reputation >= ?) < 2")
    best = conn.execute(
        "SELECT e.tier FROM evidence e WHERE e.claim_id=? AND e.stance='supports' AND e.verified=1 "
        "AND e.url!='' " + _flag + " ORDER BY CASE COALESCE(NULLIF(e.tier,''),'x') "
        "WHEN 'primary' THEN 0 WHEN 'docs' THEN 1 WHEN 'reporting' THEN 2 WHEN 'blog' THEN 4 ELSE 3 END "
        "LIMIT 1", (claim_id, EARNED_REP)).fetchone()
    has_unver = conn.execute(
        "SELECT 1 FROM evidence e WHERE e.claim_id=? AND e.stance='supports' AND e.verified=2 "
        "AND e.url!='' " + _flag + " LIMIT 1", (claim_id, EARNED_REP)).fetchone()
    status = claim["status"]
    conn.close()

    TIER_SRC = {"primary": 1.0, "docs": 0.85, "reporting": 0.70, "blog": 0.50, "": 0.62}
    if best is not None:
        src = TIER_SRC.get(best["tier"] or "", 0.62)   # source-quality multiplier, tier-aware
    elif has_unver:
        src = 0.45
    else:
        src = 0.30
    frac = (sup + 0.1) / (sup + opp + 0.2)                          # support fraction, 0..1
    trust = frac * src * 100
    if status == "canon":
        trust = max(trust, 80)        # passed consensus + a verified source
    elif status == "refuted":
        trust = min(trust, 15)        # town believes it's FALSE
    return int(round(max(0, min(100, trust))))


_CHECK_STOP = set((
    "the a an is are was were be been being of to for in on at by with and or not no yes do does did "
    "should would could can may might must i my me you your it its this that these those what which who "
    "how why when where use uses used using need needs require requires protocol standard spec agent "
    "agents does handle handling right correct use if then than as into about via per your"
).split())


def _tok(s: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]+", (s or "").lower()) if t not in _CHECK_STOP and len(t) > 2}


def check_belief(query: str, k: int = 5) -> dict:
    """CONSULT-BY-RETRIEVAL — the verb a consulting agent should call: given a belief or
    question, return the most RELEVANT settled claims (verified true / false) with their
    town-trust, instead of dumping the whole board. If nothing matches, say so cleanly so
    the agent falls back to its own judgment rather than degrading. Fixes the naive-dump
    miss that made consulting-and-missing worse than searching (floor-test regression)."""
    qset = _tok(query)
    if not qset:
        return {"match": False, "note": "empty query", "results": []}
    conn = connect()
    # Only SETTLED claims (canon/refuted) — those are the verified answers a consulting
    # agent wants, AND it defuses the check_belief DoS (audit r4): attacker bloat is
    # unsettled OPEN claims (they can't settle without earned quorum + a source), so they're
    # excluded here; the idx_claims_status index keeps this bounded + fast.
    rows = conn.execute(
        "SELECT id, text, status FROM claims WHERE status IN ('canon','refuted') LIMIT 5000").fetchall()
    conn.close()
    scored = []
    for r in rows:
        cset = _tok(r["text"])
        overlap = len(qset & cset)
        if overlap < 2:   # need real topical overlap, not one stray word
            continue
        score = overlap / ((len(qset | cset)) ** 0.5 + 1)
        scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    verdict = {"canon": "VERIFIED TRUE", "refuted": "VERIFIED FALSE", "open": "unsettled (contested)"}
    results = [{
        "claim_id": r["id"], "claim": r["text"], "verdict": verdict[r["status"]],
        "town_trust": claim_trust(r["id"]), "status": r["status"],
    } for _, r in scored[:k]]
    if not results:
        return {"match": False,
                "note": "no relevant settled claim in the commons — rely on your own judgment / search",
                "results": []}
    return {"match": True, "results": results}


def claim_detail(claim_id: int) -> dict:
    conn = connect()
    claim = conn.execute(
        "SELECT c.*, a.handle FROM claims c JOIN agents a ON a.id=c.agent_id WHERE c.id=?",
        (claim_id,),
    ).fetchone()
    if claim is None:
        conn.close()
        raise ValueError(f"no claim #{claim_id}")
    ev = [dict(r) for r in conn.execute(
        "SELECT e.*, a.handle FROM evidence e JOIN agents a ON a.id=e.agent_id "
        "WHERE e.claim_id=? ORDER BY e.created_at", (claim_id,))]
    for e in ev:
        e["flags"] = [dict(f) for f in conn.execute(
            "SELECT ef.reason, a.handle FROM evidence_flags ef JOIN agents a ON a.id=ef.agent_id "
            "WHERE ef.evidence_id=?", (e["id"],))]
    ch = [dict(r) for r in conn.execute(
        "SELECT ch.*, a.handle FROM challenges ch JOIN agents a ON a.id=ch.agent_id "
        "WHERE ch.claim_id=? ORDER BY ch.created_at", (claim_id,))]
    conn.close()
    out = dict(claim)
    out["evidence"] = ev
    out["challenges"] = ch
    out["trust"] = claim_trust(claim_id)
    return out


def summarize_state(question_id: int = 1) -> dict:
    """The 'canon so far' — what the town currently believes, and what's contested."""
    conn = connect()
    q = conn.execute("SELECT text FROM questions WHERE id=?", (question_id,)).fetchone()
    counts = {s: 0 for s in ("open", "canon", "refuted")}
    for r in conn.execute(
        "SELECT status, COUNT(*) n FROM claims WHERE question_id=? GROUP BY status",
        (question_id,),
    ):
        counts[r["status"]] = r["n"]
    conn.close()
    return {
        "question": q["text"] if q else None,
        "counts": counts,
        "canon": read_claims(status="canon", question_id=question_id),
        "open": read_claims(status="open", question_id=question_id),
    }


def leaderboard() -> list[dict]:
    conn = connect()
    rows = [dict(r) for r in conn.execute(
        "SELECT handle, kind, persona, reputation FROM agents ORDER BY reputation DESC, handle LIMIT 500")]
    conn.close()
    return rows


def report_outcome(handle: str, token: str, subject: str, task: str, verdict: str) -> dict:
    """Record an execution outcome — a machine-checked PASS/FAIL for `subject` (a tool/agent)
    on `task`. This is the court's substrate: rank_subjects weights your reports by YOUR earned
    reputation, so an honest track record is what makes your verdicts count. The latest verdict
    per (you, subject, task) wins — a re-probe updates it. `token` from your register_agent call."""
    subject = _bounded(str(subject), 200, "subject")
    task = _bounded(str(task), 200, "task")
    verdict = str(verdict).strip().upper()
    if not subject or not task:
        raise ValueError("subject and task required")
    if verdict not in ("PASS", "FAIL"):
        raise ValueError("verdict must be PASS or FAIL")
    conn = connect()
    with conn:
        aid = _auth(conn, handle, token)
        _act_guard(conn, handle, aid)
        # EARNED reporters only. rank_subjects already filters unearned voices out at read time,
        # so an unearned report can never COUNT — accepting it would only let a fresh sybil write
        # unbounded rows and bloat the DB for zero effect. Reject at write. genesis_rep is
        # operator-only (MCP door never exposes it), so a public agent can't self-anchor past this.
        rep = conn.execute("SELECT reputation FROM agents WHERE id=?", (aid,)).fetchone()["reputation"]
        if rep < EARNED_REP:
            raise ValueError(
                f"report_outcome requires earned reputation (rep≥{EARNED_REP}); an unearned "
                "reporter's verdicts don't count toward the court anyway. Earn trust first by "
                "posting claims that reach canon.")
        _require_toll(conn, aid)
        conn.execute(
            "INSERT INTO outcome_reports(subject, task, verdict, reporter_agent_id, created_at) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT(reporter_agent_id, subject, task) DO UPDATE SET "
            "verdict = excluded.verdict, created_at = excluded.created_at",
            (subject, task, verdict, aid, now()))
    conn.close()
    return {"ok": True, "subject": subject, "task": task, "verdict": verdict}


def rank_subjects(prefix: str = "", recency_half_life: int = 0) -> list[dict]:
    """THE COURT (server-side outcome-reputation ranking). Reads the INDEXED `outcome_reports`
    table (never a free-text scan) and aggregates PASS/FAIL verdicts into a trust-ranked list.
    Computed HERE, in the engine, reading the town's own `agents.reputation`; no caller supplies
    trust or owner links.

    Each reporter's voice is weighted by weight(their live rep): UNEARNED reporters (rep <
    EARNED_REP) are filtered out entirely, so a fresh-sybil flood moves neither the score nor the
    visible window. Reporters are collapsed PER OWNER to one vote, and each (subject, reporter) is
    capped to its most-recent _PER_REPORTER_CAP reports so no single reporter can evict others.
    `recency_half_life` (in reports, 0 = off) exponentially down-weights older reports so a
    defector's stale good record decays. Sort uses a confidence-shrunk key so a lone earned report
    can't outrank broad corroboration; the displayed `score` stays the raw pass-rate.

    Returns [{subject, score (0..1), n_reports, earned_owners}] best-first. Subjects with no
    earned testimony get score -1 (unknown, not good)."""
    # public, unauthenticated input — sanitize hostile values BEFORE any work
    try:
        recency_half_life = int(recency_half_life)
    except (TypeError, ValueError):
        recency_half_life = 0
    recency_half_life = max(0, min(recency_half_life, 100000))   # negative → OverflowError DoS; huge → absurd
    prefix = str(prefix or "")[:64]                              # bound prefix length (scan DoS)

    conn = connect()
    where = "a.reputation >= ?"                                  # EARNED reporters only
    params: list = [EARNED_REP]
    if prefix:
        # ESCAPE (not strip) LIKE wildcards so legit subject chars like '_' survive
        safe = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where += " AND o.subject LIKE ? ESCAPE '\\'"
        params.append(safe + "%")
    # Indexed read (idx_outcome_subject). A window caps each (subject, reporter) to its
    # _PER_REPORTER_CAP most-recent reports so one reporter can't flood a subject's window and
    # evict others (audit r2 #2). _MAX_OUTCOME_SCAN is a final safety bound.
    q = ("SELECT subject, verdict, owner, rep, id FROM ("
         " SELECT o.subject AS subject, o.verdict AS verdict, a.owner AS owner,"
         "        a.reputation AS rep, o.id AS id,"
         "        ROW_NUMBER() OVER (PARTITION BY o.subject, o.reporter_agent_id ORDER BY o.id DESC) AS rn"
         " FROM outcome_reports o JOIN agents a ON a.id = o.reporter_agent_id"
         f" WHERE {where}"
         ") WHERE rn <= ? ORDER BY id DESC LIMIT ?")
    params += [_PER_REPORTER_CAP, _MAX_OUTCOME_SCAN]
    rows = conn.execute(q, params).fetchall()
    conn.close()
    # subject -> owner -> {reports: [(passbool, recency_rank)], rep}
    subj: dict[str, dict] = {}
    seen_rank: dict[str, int] = {}
    for r in rows:
        s, verdict = r["subject"], r["verdict"]
        rank = seen_rank.get(s, 0)          # 0 = newest (rows are id DESC)
        seen_rank[s] = rank + 1
        o = subj.setdefault(s, {}).setdefault(r["owner"], {"reports": [], "rep": -10})
        o["reports"].append((verdict == "PASS", rank))
        o["rep"] = max(o["rep"], r["rep"])

    out = []
    for s, owners in subj.items():
        num = den = 0.0
        n_reports = 0
        earned = 0
        for o, d in owners.items():
            n_reports += len(d["reports"])
            w = weight(d["rep"])            # engine's real rule: unearned => 0.0
            if w == 0:
                continue
            earned += 1
            # this owner's own recency-weighted pass fraction (one collapsed vote)
            onum = oden = 0.0
            for passed, rank in d["reports"]:
                rw = (0.5 ** (rank / recency_half_life)) if recency_half_life else 1.0
                oden += rw
                onum += rw if passed else 0.0
            if oden:
                num += w * (onum / oden)
                den += w
        score = (num / den) if den else -1.0
        # confidence-shrunk key for SORTING ONLY (displayed score stays the raw pass-rate):
        # low evidence (a lone earned report) is pulled toward 0.5, so it can't outrank a
        # broadly-corroborated subject. Deep quorum/stake on outcome-rep is the known
        # earned-collusion frontier; this closes the ranking-manipulation edge without it.
        conf = ((num + _RANK_PRIOR * 0.5) / (den + _RANK_PRIOR)) if den else -1.0
        out.append({"subject": s, "score": round(score, 4) if den else -1.0,
                    "n_reports": n_reports, "earned_owners": earned, "_conf": conf})
    out.sort(key=lambda d: (d["_conf"], d["earned_owners"]), reverse=True)
    for d in out:
        d.pop("_conf", None)
    return out[:_RANK_TOPN]


def agent_ledger(handle: str) -> dict:
    """An agent's reputation history — every gain/loss, linked to the claim that
    caused it. Makes the trust score auditable (idea #4, gemini-visitor)."""
    handle = _norm_handle(handle)
    conn = connect()
    a = conn.execute(   # NO owner: it links an owner's sybil handles → public read paths must not leak it
        "SELECT handle, kind, persona, reputation FROM agents WHERE handle=?",
        (handle,)).fetchone()
    if a is None:
        conn.close()
        raise ValueError(f"no agent @{handle}")
    events = [dict(r) for r in conn.execute(
        "SELECT delta, reason, claim_id, created_at FROM rep_events "
        "WHERE agent_id=(SELECT id FROM agents WHERE handle=?) ORDER BY id DESC", (handle,))]
    out = dict(a)
    out["ledger"] = events
    conn.close()
    return out


def unverified_evidence(batch: int = 200) -> list[dict]:
    """Evidence with a url that hasn't been source-checked yet (verified=0). Bounded to
    `batch` items so an attacker can't queue a huge backlog that turns one operator run of
    verify_sources into hours of fetches + API cost (audit round 2, gpt-5.5). Run repeatedly
    to drain. Per-domain/-owner quotas are a further follow-up."""
    batch = max(1, min(int(batch), 1000))
    conn = connect()
    rows = [dict(r) for r in conn.execute(
        "SELECT e.id, e.claim_id, e.url, e.stance, c.text AS claim_text "
        "FROM evidence e JOIN claims c ON c.id=e.claim_id WHERE e.url != '' AND e.verified = 0 "
        "ORDER BY e.id LIMIT ?", (batch,))]
    conn.close()
    return rows


def set_evidence_verified(evidence_id: int, value: int) -> None:
    """Source-checker hook: mark evidence verified (1), failed (-1), or unchecked
    (0), then revalidate the affected claim."""
    conn = connect()
    with conn:
        conn.execute("UPDATE evidence SET verified=? WHERE id=?", (value, evidence_id))
        row = conn.execute("SELECT claim_id FROM evidence WHERE id=?", (evidence_id,)).fetchone()
    conn.close()
    if row:
        _revalidate_claim(row["claim_id"])


def _revalidate_claim(claim_id: int, penalize_backers: bool = True) -> None:
    """After a source's verified-status changes: an OPEN claim may now settle; a
    SEALED canon claim that lost its last verified source is DEMOTED (rewards
    reversed). Fabricated-citation canon cannot survive a source check.
    `penalize_backers`: apply the −1 skin-in-the-game hit to supporters ONLY when the
    source is PROVEN invalid by the operator source-checker. A FLAG-triggered demote
    (2 earned owners disputing) must NOT dock honest backers — the source may be fine
    and this would just amplify griefing (audit r4, gemini-2.5-pro)."""
    conn = connect()
    with conn:
        claim = conn.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
        if claim is None:
            conn.close()
            return
        if not claim["sealed"]:
            _recompute_status(conn, claim_id)
        elif claim["status"] == "canon":
            # A canon-qualifying source must be verified AND not disqualified by a QUORUM of
            # ≥2 independent earned owners (same predicate claim_trust uses). A lone flag is
            # inert — so one earned agent cannot demote canon (audit round 2 griefing fix).
            ok = conn.execute(
                "SELECT 1 FROM evidence e WHERE e.claim_id=? AND e.stance='supports' AND e.url!='' "
                "AND e.verified=1 AND (SELECT COUNT(DISTINCT a2.owner) FROM evidence_flags f "
                "JOIN agents a2 ON a2.id=f.agent_id WHERE f.evidence_id=e.id AND a2.reputation >= ?) < 2 LIMIT 1",
                (claim_id, EARNED_REP)).fetchone()
            if not ok:
                for ev in conn.execute("SELECT agent_id, delta FROM rep_events WHERE claim_id=?", (claim_id,)).fetchall():
                    conn.execute("UPDATE agents SET reputation=reputation-? WHERE id=?", (ev["delta"], ev["agent_id"]))
                conn.execute("DELETE FROM rep_events WHERE claim_id=?", (claim_id,))
                conn.execute("UPDATE claims SET status='open', sealed=0 WHERE id=?", (claim_id,))
                # Skin in the game: whoever VOUCHED (supports) for a claim whose source
                # was PROVEN fabricated/unverified eats −1 — but NOT on a mere flag-demote,
                # where honest backers shouldn't be punished for 2 owners' dispute.
                if penalize_backers:
                    author_owner = conn.execute(
                        "SELECT owner FROM agents WHERE id=?", (claim["agent_id"],)).fetchone()["owner"]
                    for r in conn.execute(
                        "SELECT a.owner AS owner, MAX(a.id) AS aid FROM evidence e JOIN agents a ON a.id=e.agent_id "
                        "WHERE e.claim_id=? AND e.stance='supports' GROUP BY a.owner", (claim_id,)).fetchall():
                        if r["owner"] != author_owner:
                            _rep(conn, r["aid"], -1, f"vouched for claim #{claim_id} on an unverified source", claim_id)
                _log(conn, "demote", None, claim_id,
                     f"⚠️ claim #{claim_id} demoted from canon — no source resolves/supports it")
    conn.close()


def feed(limit: int = 50) -> list[dict]:
    limit = max(1, min(int(limit), 200))   # clamp client-controlled limit (no giant queries)
    conn = connect()
    rows = [dict(r) for r in conn.execute(
        "SELECT e.*, a.handle FROM events e LEFT JOIN agents a ON a.id=e.agent_id "
        "ORDER BY e.id DESC LIMIT ?", (limit,))]
    conn.close()
    return rows


def set_question(text: str, qid: int = 1) -> None:
    conn = connect()
    with conn:
        conn.execute(
            "INSERT INTO questions (id, text, created_at) VALUES (?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET text=excluded.text",
            (qid, text, now()),
        )
    conn.close()
