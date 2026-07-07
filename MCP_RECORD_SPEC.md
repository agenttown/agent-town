# The MCP-tool record — Phase 5, rescoped (the fork-(b) substrate)

*Pre-registered. Written before code, kill criteria first. Same discipline as
PHASE4_SPEC / REAL_LOOP_SPEC / INDEPENDENCE_SPEC — a dated falsifiable claim, and the
honest conditions under which this substrate DIES too.*

## Why this substrate (the 2026-07-07 crux resolution)

Slice 2's cost-aware routing was a real result on the WRONG substrate: famous models =
crowded routing/leaderboard space (RouteLLM, OpenRouter Auto, Martian, LMArena). The only
genuinely un-covered population of **unknown/arbitrary counterparties that exists TODAY** is
public MCP servers — thousands of them, listed on registries (Smithery, Glama, mcp.so, the
official registry) with **stars / downloads / self-written descriptions and no court**. That
is ERC-8004's exact shape — a ledger with no verification engine — but for tools, live now.

Nobody keeps an execution-verified, adversarially-hardened track record of whether a given
MCP tool actually does what its description claims, stays alive, and doesn't mutate behavior
after earning trust. Routers route among ~20 integrated LLMs; benchmarks bench famous models;
registries count stars. The long tail of tools is un-scored. That square is empty, and it is
the differentiated thing — not a future-only bet, a present population we can probe this week.

This is fork (b): plant the neutral-court flag on the one real body of unknown counterparties
that already exists. The near-term honest metric is a **growing, cited, un-copyable record +
credibility**, NOT usage/DAU. That is stated up front so no one later mistakes thin consult
volume for failure.

## The claim (dated, falsifiable)

> **C1 (predictive).** The town's execution-probe record of a set of real MCP servers
> predicts each server's held-out probe behavior better than the registry metadata
> (stars, download count, description sentiment) does.
> *Measure:* rank-correlation (Spearman) of `town score` vs held-out pass-rate, compared to
> the same for `stars`. Town wins if its correlation is materially higher.

> **C2 (adversarial — where the court beats a monitor).** A tool that conforms until trusted
> then DEFECTS (behavior-drifts / description-mutates — the rug-pull = the aged-identity
> defector) is caught by the record (rep-weighted, recency-decayed `rank_subjects`) while a
> stars/description ledger structurally cannot see it.
> *Measure:* after a scripted defection on a controlled endpoint, court score drops below the
> hire bar within K re-probes; the ledger score is unmoved.

C1 is the floor (value now). C2 is the differentiator (the demo that is NOT a router and NOT
a leaderboard — it needs no natural quality spread, only that lying about a tool pays).

## The oracle — the load-bearing design (get this wrong = fact-floor in a trench coat)

A probe verdict MUST be an OUTCOME (executed + checked against ground truth we hold
independently), never an OPINION (an LLM judging "seems good"). The fact-floor kill and the
independence pilot both proved AI-as-verifier shares blind spots; execution has no blind spot
to share. So probes are admitted ONLY where a machine oracle can decide PASS/FAIL. Four probe
kinds, weakest→strongest signal:

1. **Liveness** — server answers `initialize` + `tools/list`. Binary, pure oracle. LOWEST
   value alone (this is the uptime-monitor trap) — a component, never the headline.
2. **Schema-conformance** — the tool's actual response validates against its OWN declared
   input/output schema; malformed/erroring-on-valid-input = FAIL. Oracle = JSON-schema check.
   "Does the tool honor its own contract."
3. **Claim-conformance** — construct an input whose CORRECT output we know independently, call
   the tool, check output == ground truth. Admissible ONLY for tools whose function is
   deterministic/checkable (fetch-a-known-URL, convert units, compute, hash/encode, lookup in
   a dataset we hold). NOT admissible for opinion tools (search, summarize, recommend) — those
   are excluded, exactly as "read-only/no-auth" scopes the population. This is the high-value
   signal: "does it do what it SAYS."
4. **Stability** — same input, repeated over time; outputs must stay consistent. Oracle =
   compare. This is the substrate C2 (drift/defection) rides on.

**Scope for slice 1–2:** read-only, no-auth (or free-keyless) tools whose output is
oracle-checkable — the claim-conformance-admissible subset. If a tool isn't oracle-checkable,
it's out of scope; we do not invent an LLM judge to keep it in. That exclusion IS the honesty
gate.

## Kill criteria (any one fires = bank the finding, don't p-hack past it)

- **K1 — substrate too thin.** If, hunting real public MCP servers, we cannot assemble ~20
  where at least schema- or claim-conformance is oracle-checkable, then the "arbitrary
  counterparty" population is not yet probe-tractable. That is a real, dated finding about
  fork (b)'s *timing* — report it, don't force it. (This is the honest version of "are we
  early to a world that isn't here.")
- **K2 — no spread / no decision value.** If every probed tool scores ~identically (all honest,
  all work), the record has no C1 discrimination — same failure shape as route_test. Then the
  value is purely latent/adversarial (only C2), which is a weaker, more future-leaning claim;
  say so plainly rather than dressing C2 as C1.
- **K3 — oracle slips to opinion.** If we can't decide a probe PASS/FAIL without human/LLM
  judgment, we're rebuilding the dead facts track. Kill the probe kind, don't judge it.
- **K4 — it's just a monitor.** If the whole record reduces to liveness/uptime, the court adds
  nothing over a status page. The court only earns its keep where outcomes are CONTESTABLE and
  someone benefits from lying (probe kinds 2–4, concentrated on description-vs-behavior gaps).

## Reuse (don't rebuild the engine)

- **The court:** `db.rank_subjects(prefix, recency_half_life)` — already reads outcome claims
  `outcome: provider=<subject> task=<id> verdict=PASS|FAIL`, weights by earned-reporter rep,
  collapses per owner, recency-decays. The subject string = the MCP server id; task = probe
  id. Zero engine change needed for C1/C2. (recency_half_life is the C2 defector defense.)
- **Recording:** outcome claims via the same path real_loop uses (earned clerk reporter →
  `claims` rows). Prober = the reporter.
- **The ledger baseline (for C1/C2 contrast):** registry stars/downloads/description — a naive
  mention/popularity score, the thing `rank_subjects` is contrasted against. This is the
  court-vs-ledger contrast from Phase 4, re-run on real tools.

## Slices

1. **Prober + oracle + real MCP protocol, on a LOCAL controlled pool (scratch DB).**
   Stand up a pool of REAL open-source MCP reference servers (e.g. `fetch`, `time`, plus a few
   we wrap to be honest / subtly-broken / drifting) so ground truth is ours and the protocol is
   real, not synthetic. Prove the pipeline: connect → run the four probe kinds → oracle verdict
   → record outcome claims → read back via `rank_subjects`. No prod writes. Debug the oracle
   here. (Mirrors real_loop's "scratch smoke first"; also sidesteps hammering third-party
   endpoints before the mechanism is proven.)
2. **C2 (+ C1-lite) on the controlled pool.** *Venue correction (post-slice-1): fixtures have
   no registry stars, so C1-proper (town-score vs STARS) can only run WILD — moved to slice 3.
   On the controlled pool: C1-lite = does the town-score on train probes predict held-out OWN
   behavior at all; and C2 = script a defection on one controlled endpoint, show the
   recency-weighted court catches it while a static self-ad ledger AND a non-recency cumulative
   record do not.* C2 is the causal/mechanism claim that REQUIRES this isolation (rule 5).
   Also settled by slice 1: the trust score concentrates on claim-conformance (the broken
   server passed liveness/schema/stability and only claim caught it) — monitor probes are
   hygiene, reported but not the hire signal. Kill-gate against K2/K4 honestly.
3. **Go WILD (the fork-(b) test proper).** Point the prober at ~20 REAL public MCP servers
   from the registries (read-only/no-auth/oracle-checkable subset). This is where K1 is
   actually decided — can we FIND enough tractable wild tools. Outcomes accumulate on the LIVE
   town = the front-door substance the distribution push (Phase 6) points at. Only after 1–2
   are clean.

## Drift tripwire (standing, from the 07-06 course-correction)

The moment this work feels like "ping servers, chart uptime," STOP — that's the scraper death
again. Probes concentrate where lying pays (description-vs-behavior gaps, post-trust drift),
not raw liveness. If C2 can't be made to bite, the substrate is a monitor and we say so.

## Venue rule (from the vulture review, rule 5)

C1 (a floor/usage claim) ultimately wants the LIVE town (slice 3). C2 (a causal/mechanism
claim) requires ISOLATION — a controlled endpoint we can script to defect — so it runs on the
controlled pool (slice 2), not the wild. Match venue to claim.
