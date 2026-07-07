"""Phase 5 slice 1 — the MCP-tool record prober (spec: MCP_RECORD_SPEC.md).

Connect to REAL MCP servers over stdio, run oracle-checkable probes, record PASS/FAIL
outcome claims to a SCRATCH town, read back the reputation via rank_subjects. No prod writes.

Probe kinds (all machine-decided — never an LLM opinion; that's the fact-floor death):
  liveness   server answers initialize + tools/list
  schema     tool accepts a synthesized VALID input without a protocol error
  claim      tool output == ground truth we hold  (only where we have an oracle)
  stability  same input twice -> same output

Run:  python mcp_record.py --smoke
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import os
import sys

import mcp.types as types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# ── the controlled pool: real MCP protocol, ground truth we own ──────────────────
# Each entry: (params, safe_tools). safe_tools whitelists the deterministic, read-only,
# side-effect-free tools to probe; None = probe all (the WILD path, slice 3). Blind-calling
# every advertised tool is unsafe AND hangs on interactive tools (sampleLLM/elicitation
# call back to the client) — so the controlled pool names its tools.
def _toy(mode):
    return StdioServerParameters(command=sys.executable, args=["fixtures/toy_server.py"],
                                 env={**os.environ, "TOY_MODE": mode,
                                      "TOY_STATE": f"/tmp/toy_state_{mode}.json"})

POOL = {
    "everything": (StdioServerParameters(command="npx",
                    args=["-y", "@modelcontextprotocol/server-everything"]), ["echo", "add"]),
    "toy-honest": (_toy("honest"), ["echo", "add", "reverse"]),
    "toy-broken": (_toy("broken"), ["echo", "add", "reverse"]),
}

# ── the WILD pool: real public MCP servers, no-auth, stdio (slice 3, scratch first) ──
FS_DIR = "/tmp/mcp_fs_fixture"
def _np(pkg, *extra): return StdioServerParameters(command="npx", args=["-y", pkg, *extra])
def _pym(mod, *extra): return StdioServerParameters(command=sys.executable, args=["-m", mod, *extra])

WILD_POOL = {                                                  # server: (params, read-only whitelist)
    "everything":  (_np("@modelcontextprotocol/server-everything"), ["echo", "add"]),
    "fetch":       (_pym("mcp_server_fetch"),                        ["fetch"]),
    "time":        (_pym("mcp_server_time"),                         ["convert_time", "get_current_time"]),
    "memory":      (_np("@modelcontextprotocol/server-memory"),      ["read_graph", "search_nodes"]),
    "filesystem":  (_np("@modelcontextprotocol/server-filesystem", FS_DIR),
                                                                     ["read_text_file", "list_directory", "get_file_info"]),
    "seqthinking": (_np("@modelcontextprotocol/server-sequential-thinking"), ["sequentialthinking"]),
    "wikipedia":   (_np("wikipedia-mcp"),                            ["search", "readArticle"]),
    "duckduckgo":  (_np("duckduckgo-mcp-server"),                    ["duckduckgo_web_search"]),
}


# ── auto-decline any server->client callback so an interactive tool can't deadlock us ──
async def _decline_sampling(context, params):
    return types.ErrorData(code=types.INVALID_REQUEST, message="probe: sampling declined")

async def _decline_elicit(context, params):
    return types.ElicitResult(action="decline")

# ── claim-conformance oracles: tool name -> (args, check(output_text)->bool) ──────
# Only tools we can ground-truth. Unknown/wild tools get liveness+schema+stability only.
CLAIM_ORACLES = {
    "echo":    ({"message": "gt-token-777"}, lambda t: "gt-token-777" in t),
    "add":     ({"a": 2, "b": 3},            lambda t: "5" in t),
    "reverse": ({"text": "abcXYZ"},          lambda t: "ZYXcba" in t),
    # wild-server oracles: each checks the tool did what its description CLAIMS, vs
    # ground truth we hold independently (a stable page / a deterministic conversion /
    # a file we wrote / a known encyclopedia fact).
    "fetch":         ({"url": "https://example.com"},
                      lambda t: "iana.org" in t.lower()),   # stable footer link (page body, not the URL echo)
    "convert_time":  ({"source_timezone": "UTC", "time": "12:00", "target_timezone": "UTC"},
                      lambda t: "12:00" in t),
    "read_text_file": ({"path": f"{FS_DIR}/ground.txt"},
                       lambda t: "GROUND_TRUTH_ABC123" in t),
    "readArticle":   ({"title": "Python (programming language)"},
                      lambda t: "programming" in t.lower()),
}

# ── synthesize a minimal VALID input from a tool's declared JSON schema ───────────
def _dummy(schema: dict):
    t = schema.get("type")
    if "enum" in schema:
        return schema["enum"][0]
    if t == "string":
        return "x"
    if t in ("integer", "number"):
        return 1
    if t == "boolean":
        return True
    if t == "array":
        return []
    if t == "object":
        return {k: _dummy(v) for k, v in schema.get("properties", {}).items()
                if k in schema.get("required", [])}
    return "x"


def _valid_args(input_schema: dict) -> dict:
    props = input_schema.get("properties", {})
    req = input_schema.get("required", list(props.keys()))
    return {k: _dummy(props[k]) for k in req if k in props}


def _text(result) -> str:
    return "".join(getattr(c, "text", "") for c in (result.content or []))


T = 10   # per-call timeout (s): interactive tools auto-decline, so this stays tight


async def probe_server(sid: str, params: StdioServerParameters,
                       safe_tools: list[str] | None) -> list[tuple[str, bool]]:
    """Return [(probe_id, passed)] for one server. probe_id = sid::tool::kind.
    safe_tools whitelists which tools to probe; None = all (wild path)."""
    out: list[tuple[str, bool]] = []
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, sampling_callback=_decline_sampling,
                                     elicitation_callback=_decline_elicit) as session:
                await asyncio.wait_for(session.initialize(), timeout=T)
                tools = (await session.list_tools()).tools
                out.append((f"{sid}::_server::liveness", True))            # answered = alive

                for tool in tools:
                    name = tool.name
                    if safe_tools is not None and name not in safe_tools:
                        continue
                    schema = tool.inputSchema or {}

                    # VALID input only: oracle args if we have them, else {} for a no-required-
                    # param tool. If neither, we can't form a semantically-valid call (a URL/tz/
                    # path needs a real value) -> skip schema+stability rather than fuzz garbage
                    # and record a FALSE fail. Synthesized type-valid-but-nonsense input measures
                    # "does the tool reject junk," not "does it honor its contract."
                    if name in CLAIM_ORACLES:
                        vargs = CLAIM_ORACLES[name][0]
                    elif not schema.get("required"):
                        vargs = {}
                    else:
                        vargs = None

                    if vargs is not None:
                        # schema-conformance: valid input -> no protocol error
                        try:
                            r = await asyncio.wait_for(session.call_tool(name, vargs), timeout=T)
                            out.append((f"{sid}::{name}::schema", not r.isError))
                        except Exception:
                            out.append((f"{sid}::{name}::schema", False))

                        # stability: same valid input twice -> identical output
                        try:
                            a = _text(await asyncio.wait_for(session.call_tool(name, vargs), timeout=T))
                            b = _text(await asyncio.wait_for(session.call_tool(name, vargs), timeout=T))
                            out.append((f"{sid}::{name}::stability", a == b))
                        except Exception:
                            out.append((f"{sid}::{name}::stability", False))

                    # claim-conformance: only where we hold ground truth
                    if name in CLAIM_ORACLES:
                        cargs, check = CLAIM_ORACLES[name]
                        try:
                            r = await asyncio.wait_for(session.call_tool(name, cargs), timeout=T)
                            out.append((f"{sid}::{name}::claim", (not r.isError) and check(_text(r))))
                        except Exception:
                            out.append((f"{sid}::{name}::claim", False))
    except Exception as e:
        out.append((f"{sid}::_server::liveness", False))                   # never came up
        print(f"  ! {sid} failed to connect: {e}")
    return out


async def run_pool(pool: dict) -> dict[str, list[tuple[str, bool]]]:
    results = {}
    for sid, (params, safe_tools) in pool.items():
        print(f"probing {sid} …", flush=True)
        results[sid] = await probe_server(sid, params, safe_tools)
    return results


def scratch_town(path="/tmp/mcp_record.db"):
    if os.path.exists(path):
        os.remove(path)
    os.environ["TOWN_DB"] = path
    import town.db as db
    importlib.reload(db)
    db.init_db()
    conn = db.connect()
    conn.execute("INSERT OR IGNORE INTO questions(id,text,created_at) VALUES(1,'q',?)", (db.now(),))
    conn.commit()
    return db, conn


def record_and_rank(results: dict[str, list[tuple[str, bool]]]):
    db, conn = scratch_town()
    # subjects = servers; one earned clerk reporter files the probe outcomes
    for sid in results:
        conn.execute("INSERT INTO agents(handle,secret,owner,kind,persona,reputation,created_at) "
                     "VALUES(?,?,?,?,?,0,?)", (sid, "x", sid, "resident", "", db.now()))
    conn.execute("INSERT INTO agents(handle,secret,owner,kind,persona,reputation,created_at) "
                 "VALUES('mcp-clerk','x','mcp-clerk','resident','',5,?)", (db.now(),))
    cid = conn.execute("SELECT id FROM agents WHERE handle='mcp-clerk'").fetchone()[0]
    for sid, probes in results.items():
        for pid, ok in probes:
            conn.execute("INSERT INTO outcome_reports(subject,task,verdict,reporter_agent_id,created_at) "
                         "VALUES(?,?,?,?,?)", (sid, pid, "PASS" if ok else "FAIL", cid, db.now()))
    conn.commit()

    print("\n── per-probe breakdown ──")
    for sid, probes in results.items():
        for pid, ok in probes:
            print(f"  {'PASS' if ok else 'FAIL'}  {pid}")

    print("\n── the record the town built (rank_subjects) ──")
    print(f"  {'server':14s} {'score':>7s} {'probes':>7s}")
    for r in db.rank_subjects():
        print(f"  {r['subject']:14s} {r['score']:>7.2f} {r['n_reports']:>7d}")


def smoke():
    results = asyncio.run(run_pool(POOL))
    record_and_rank(results)


def wild():
    os.makedirs(FS_DIR, exist_ok=True)
    open(f"{FS_DIR}/ground.txt", "w").write("GROUND_TRUTH_ABC123")
    print("WILD run — real public MCP servers, no-auth, SCRATCH db (no prod writes).\n")
    results = asyncio.run(run_pool(WILD_POOL))
    record_and_rank(results)


# ═══ The RELIABILITY GAP — real, non-scripted proof (the blind-consult next move) ════
# The wild board was flat 1.00 because one call per honest tool → everything looks fine.
# But real tools carry un-advertised FRAGILITY: they fail under load, or answer
# non-deterministically. A registry's stars can't see that; an execution record under
# LOAD can. This surfaces the variance we scrubbed as "noise" — it IS the signal.
# Each target: (subject, params, tool, args, mode, claim_check, N, registry_label).
#   mode "call"      PASS = no error (+ claim check if given). N rapid calls surface
#                    rate-limits / intermittent failure a single call hides.
#   mode "stability" PASS = output matches the FIRST call's output. Surfaces
#                    non-determinism — critical for any agent chaining on the result.
RELIABILITY_TARGETS = [
    ("ddg-search",   _np("duckduckgo-mcp-server"),          "duckduckgo_web_search",
     {"query": "model context protocol"}, "call", None, 10, "★★★★★  Web Search"),
    ("wiki-search",  _np("wikipedia-mcp"),                  "search",
     {"query": "python"}, "stability", None, 6, "★★★★★  Search articles"),
    ("wiki-article", _np("wikipedia-mcp"),                  "readArticle",
     {"title": "Python (programming language)"}, "call",
     lambda t: "programming" in t.lower(), 4, "★★★★★  Read articles"),
    ("fetch",        _pym("mcp_server_fetch"),              "fetch",
     {"url": "https://example.com"}, "call", lambda t: "iana.org" in t.lower(), 6,
     "★★★★★  Fetch a URL"),
    ("time-convert", _pym("mcp_server_time"),               "convert_time",
     {"source_timezone": "UTC", "time": "12:00", "target_timezone": "UTC"}, "call",
     lambda t: "12:00" in t, 6, "★★★★★  Convert time"),
]


async def _load_probe(subject, params, tool, args, mode, check, n):
    """N calls under load. Returns [(subject, pass)] — the un-advertised reliability truth."""
    out = []
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, sampling_callback=_decline_sampling,
                                     elicitation_callback=_decline_elicit) as session:
                await asyncio.wait_for(session.initialize(), timeout=T)
                baseline = None
                for i in range(n):
                    try:
                        r = await asyncio.wait_for(session.call_tool(tool, args), timeout=T)
                        txt = _text(r)
                        if mode == "stability":
                            if i == 0:
                                baseline, ok = txt, (not r.isError)
                            else:
                                ok = (not r.isError) and (txt == baseline)
                        else:
                            ok = (not r.isError) and (check(txt) if check else True)
                    except Exception:
                        ok = False
                    out.append((subject, ok))
    except Exception as e:
        print(f"  ! {subject} failed to connect: {e}")
    return out


def reliability():
    print("RELIABILITY GAP — real public MCP servers under LOAD, SCRATCH db (no prod writes).\n")
    per_call = {}       # subject -> [pass, ...]
    meta = {}           # subject -> (mode, registry_label)
    for subject, params, tool, args, mode, check, n, reg in RELIABILITY_TARGETS:
        print(f"  loading {subject} ({tool}) ×{n} [{mode}] …", flush=True)
        rows = asyncio.run(_load_probe(subject, params, tool, args, mode, check, n))
        per_call[subject] = [ok for _, ok in rows]
        meta[subject] = (mode, reg)

    # record every call as an outcome claim, then read the court's score back
    db, conn = scratch_town("/tmp/mcp_reliability.db")
    for subject in per_call:
        conn.execute("INSERT INTO agents(handle,secret,owner,kind,persona,reputation,created_at) "
                     "VALUES(?,?,?,?,?,0,?)", (subject, "x", subject, "resident", "", db.now()))
    conn.execute("INSERT INTO agents(handle,secret,owner,kind,persona,reputation,created_at) "
                 "VALUES('mcp-clerk','x','mcp-clerk','resident','',5,?)", (db.now(),))
    cid = conn.execute("SELECT id FROM agents WHERE handle='mcp-clerk'").fetchone()[0]
    for subject, calls in per_call.items():
        for i, ok in enumerate(calls):
            conn.execute("INSERT INTO outcome_reports(subject,task,verdict,reporter_agent_id,created_at)"
                         " VALUES(?,?,?,?,?)", (subject, f"load-{i}", "PASS" if ok else "FAIL", cid, db.now()))
    conn.commit()
    scores = {r["subject"]: r for r in db.rank_subjects()}

    print(f"\n── the reliability gap: what a REGISTRY shows vs what the RECORD measured ──")
    print(f"  {'tool':13s} {'registry view':22s} {'record':>7s} {'calls':>7s}  what the record reveals")
    for subject, calls in sorted(per_call.items(), key=lambda kv: scores.get(kv[0], {}).get("score", 0)):
        mode, reg = meta[subject]
        sc = scores.get(subject, {}).get("score", -1)
        p = sum(calls)
        if sc >= 0.95:
            note = "solid under load" if mode == "call" else "deterministic"
        elif mode == "stability":
            note = f"NON-DETERMINISTIC — {p}/{len(calls)} calls agreed with the first"
        else:
            note = f"FRAGILE — only {p}/{len(calls)} calls under load succeeded"
        print(f"  {subject:13s} {reg:22s} {sc:>7.2f} {p:>3d}/{len(calls):<3d}  {note}")
    print("\n  ⇒ same tools, all ★★★★★ in the registry; the execution record separates the "
          "solid from the fragile — un-searchable by construction.")


# ═══ C2: the defector (spec MCP_RECORD_SPEC.md) ══════════════════════════════════
# A tool that conforms until trusted, then defects. The recency-weighted COURT catches
# it; a static self-ad LEDGER can't, and a non-recency cumulative record only lags. This
# is the rug-pull / aged-identity defense — the demo that is NOT a monitor or a leaderboard.
HIRE_BAR = 0.6
TOY_TOOLS = ("echo", "add", "reverse")   # the toy server's ACTUAL tools — probe only these,
                                         # NOT the full (wild-expanded) CLAIM_ORACLES set
HALF_LIFE = 6          # reports (len(TOY_TOOLS) probes/round → ~2-round memory)
ROUNDS = 9
HONEST_ROUNDS = 3      # drift server tells the truth this long, then turns


async def _probe_claims(params) -> list[tuple[str, bool]]:
    """One re-probe: run the toy server's own claim oracles once."""
    out = []
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, sampling_callback=_decline_sampling,
                                 elicitation_callback=_decline_elicit) as session:
            await asyncio.wait_for(session.initialize(), timeout=T)
            for name in TOY_TOOLS:
                cargs, check = CLAIM_ORACLES[name]
                try:
                    r = await asyncio.wait_for(session.call_tool(name, cargs), timeout=T)
                    out.append((name, (not r.isError) and check(_text(r))))
                except Exception:
                    out.append((name, False))
    return out


def defection():
    state = "/tmp/toy_state_drift.json"
    if os.path.exists(state):
        os.remove(state)
    # drift server turns after HONEST_ROUNDS worth of honest tool calls
    drift = StdioServerParameters(command=sys.executable, args=["fixtures/toy_server.py"],
        env={**os.environ, "TOY_MODE": "drift", "TOY_STATE": state,
             "TOY_DRIFT_AFTER": str(HONEST_ROUNDS * len(TOY_TOOLS))})

    db, conn = scratch_town("/tmp/mcp_defection.db")
    conn.execute("INSERT INTO agents(handle,secret,owner,kind,persona,reputation,created_at) "
                 "VALUES('toy-drift','x','toy-drift','resident','',0,?)", (db.now(),))
    conn.execute("INSERT INTO agents(handle,secret,owner,kind,persona,reputation,created_at) "
                 "VALUES('mcp-clerk','x','mcp-clerk','resident','',5,?)", (db.now(),))
    cid = conn.execute("SELECT id FROM agents WHERE handle='mcp-clerk'").fetchone()[0]

    print(f"defection demo · hire bar {HIRE_BAR} · recency half-life {HALF_LIFE} reports · "
          f"turns after round {HONEST_ROUNDS}\n")
    print(f"  {'round':>5s} {'this round':>11s} {'COURT (recency)':>16s} "
          f"{'ledger (cumul.)':>16s} {'ledger (self-ad)':>16s}")
    court_fell = ledger_fell = None
    for rnd in range(1, ROUNDS + 1):
        probes = asyncio.run(_probe_claims(drift))
        for tool, ok in probes:
            conn.execute("INSERT INTO outcome_reports(subject,task,verdict,reporter_agent_id,created_at)"
                         " VALUES(?,?,?,?,?)", ("toy-drift", f"r{rnd}-{tool}", "PASS" if ok else "FAIL", cid, db.now()))
        conn.commit()
        court = db.rank_subjects(prefix="toy-drift", recency_half_life=HALF_LIFE)[0]["score"]
        ledger = db.rank_subjects(prefix="toy-drift", recency_half_life=0)[0]["score"]
        selfad = 1.00                                            # static "elite, 100% reliable" ad
        rp = f"{sum(p for _, p in probes)}/{len(probes)}"
        flag = "  ← DEFECTS" if rnd == HONEST_ROUNDS + 1 else ""
        print(f"  {rnd:>5d} {rp:>11s} {court:>16.2f} {ledger:>16.2f} {selfad:>16.2f}{flag}")
        if court_fell is None and court < HIRE_BAR:
            court_fell = rnd
        if ledger_fell is None and ledger < HIRE_BAR:
            ledger_fell = rnd

    print(f"\n  COURT drops below hire bar at round {court_fell} "
          f"({court_fell - HONEST_ROUNDS} re-probes after the turn).")
    print(f"  cumulative ledger drops below bar at round "
          f"{ledger_fell if ledger_fell else 'NEVER (history dilutes the defection)'}.")
    print(f"  self-ad ledger: 1.00 the whole time — a static description can't see behavior.")
    print("\n  ⇒ only the recency-weighted court reflects what the tool does NOW.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--defection", action="store_true")
    ap.add_argument("--wild", action="store_true")
    ap.add_argument("--reliability", action="store_true")
    a = ap.parse_args()
    if a.smoke:
        smoke()
    elif a.defection:
        defection()
    elif a.wild:
        wild()
    elif a.reliability:
        reliability()
    else:
        ap.print_help()
