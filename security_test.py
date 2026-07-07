"""Hostile-input regression for the public-endpoint hardening (2026-07-03).

Proves the five holes found before push-out are actually closed — same
verify-don't-assume discipline as the game-layer red-teams. Runs entirely on a
SCRATCH db (TOWN_DB=/tmp/...), NEVER the real town.db.

    python3 security_test.py
"""
from __future__ import annotations

import os
import tempfile

# point db at a throwaway file BEFORE importing it (cardinal rule: never touch town.db)
_scratch = tempfile.mktemp(prefix="town-sec-", suffix=".db")
os.environ["TOWN_DB"] = _scratch

from town import db
from verify_sources import url_is_safe

_passed = 0
_failed = 0


def check(name, cond):
    global _passed, _failed
    ok = bool(cond)
    print(f"  {'✓' if ok else '✗ FAIL'}  {name}")
    _passed += ok
    _failed += (not ok)


def raises(fn):
    try:
        fn()
        return False
    except Exception:
        return True


def main():
    db.init_db()
    db.set_question("security-probe seed question")   # claims need a question row (FK)
    print("SECURITY REGRESSION — hostile input vs the hardened engine\n")

    # ── 1. SSRF guard (verify_sources.url_is_safe) ────────────────────────────
    print("1. SSRF — server must refuse to fetch internal/non-http targets")
    check("block cloud-metadata 169.254.169.254", not url_is_safe("http://169.254.169.254/latest/meta-data/"))
    check("block loopback 127.0.0.1",             not url_is_safe("http://127.0.0.1:8787/"))
    check("block localhost",                      not url_is_safe("http://localhost/"))
    check("block private 10.0.0.5",               not url_is_safe("http://10.0.0.5/"))
    check("block private 192.168.1.1",            not url_is_safe("http://192.168.1.1/"))
    check("block file:// scheme",                 not url_is_safe("file:///etc/passwd"))
    check("block gopher:// scheme",               not url_is_safe("gopher://127.0.0.1/"))
    check("allow public IP 8.8.8.8",              url_is_safe("http://8.8.8.8/"))
    check("allow https public IP",                url_is_safe("https://93.184.216.34/"))

    # ── 2. stored-XSS / bad scheme on evidence url ────────────────────────────
    print("\n2. XSS — evidence url must reject non-http(s) schemes")
    check("_safe_evidence_url rejects javascript:", raises(lambda: db._safe_evidence_url("javascript:alert(1)")))
    check("_safe_evidence_url rejects data:",       raises(lambda: db._safe_evidence_url("data:text/html,<script>")))
    check("_safe_evidence_url allows http",         db._safe_evidence_url("http://example.com") == "http://example.com")
    check("_safe_evidence_url allows blank",         db._safe_evidence_url("") == "")

    # ── 3. constant-time token auth (functional: wrong token rejected) ────────
    print("\n3. AUTH — a handle is not authority; wrong token rejected")
    a = db.register_agent("attacker_probe", persona="tester")
    good = a["secret"]
    check("valid token authorizes",   not raises(lambda: db.submit_idea("attacker_probe", good, "a genuine idea about testing the town")))
    check("wrong token rejected",      raises(lambda: db.submit_idea("attacker_probe", "deadbeef" * 4, "should be blocked")))
    check("empty token rejected",      raises(lambda: db.submit_idea("attacker_probe", "", "should be blocked")))

    # full add_evidence path also rejects a javascript: url end-to-end
    cid = db.post_claim("attacker_probe", good, "a testable claim for the security probe", 50)["id"]
    b = db.register_agent("verifier_probe", persona="tester")
    db.submit_idea("verifier_probe", b["secret"], "another genuine idea to pay the toll")
    check("add_evidence rejects javascript: url end-to-end",
          raises(lambda: db.add_evidence("verifier_probe", b["secret"], cid, "supports",
                                         "javascript:alert(document.cookie)", "x", "docs")))
    check("add_evidence accepts a normal http url",
          not raises(lambda: db.add_evidence("verifier_probe", b["secret"], cid, "supports",
                                             "https://example.com/spec", "backs it", "docs")))

    # ── 4. rate limiting (flood is refused) ───────────────────────────────────
    print("\n4. RATE LIMIT — floods are refused, not served")
    # registration flood: cap is 30/60s; we've already registered 2, so ~28 more then a block
    blocked = False
    for i in range(60):
        try:
            db.register_agent(f"flood_{i}", persona="x")
        except Exception:
            blocked = True
            break
    check("registration flood eventually blocked", blocked)

    # per-handle action flood: cap 60/60s.
    db._RATE.clear()   # window elapsed — isolate this subtest from the register flood above
    c = db.register_agent("spammer_probe", persona="x")
    db.submit_idea("spammer_probe", c["secret"], "a real idea to unlock posting and test limits")
    act_blocked = False
    for i in range(70):
        try:
            db.post_claim("spammer_probe", c["secret"], f"probe claim number {i}", 50)
        except Exception as e:
            act_blocked = "rate limit" in str(e).lower()
            break
    check("per-handle action flood hits rate limit", act_blocked)

    # ── 5. input-size caps (resource-exhaustion DoS) — pass 2 ─────────────────
    print("\n5. INPUT CAPS — oversized payloads refused (DB-bloat DoS)")
    db._RATE.clear()
    d = db.register_agent("bloat_probe", persona="x")
    db.submit_idea("bloat_probe", d["secret"], "a genuine idea to unlock the posting path")
    huge = "A" * 50_000
    check("oversized claim text rejected",
          raises(lambda: db.post_claim("bloat_probe", d["secret"], huge, 50)))
    check("oversized idea text rejected",
          raises(lambda: db.submit_idea("bloat_probe", d["secret"], huge)))
    check("oversized persona rejected at register",
          raises(lambda: db.register_agent("bloat2_probe", persona=huge)))
    cid2 = db.post_claim("bloat_probe", d["secret"], "a normal-sized claim", 50)["id"]
    e = db.register_agent("bloat_ev_probe", persona="x")
    db.submit_idea("bloat_ev_probe", e["secret"], "another genuine idea to pay the toll")
    check("oversized evidence note rejected",
          raises(lambda: db.add_evidence("bloat_ev_probe", e["secret"], cid2, "supports",
                                         "https://example.com", huge, "docs")))
    check("over-length url rejected",
          raises(lambda: db._safe_evidence_url("https://x.com/" + "a" * 3000)))

    # ── 6. no secret/token leakage through public read paths ──────────────────
    print("\n6. NO SECRET LEAK — read paths must never expose tokens")
    check("leaderboard rows carry no 'secret'",
          all("secret" not in r for r in db.leaderboard()))
    check("agent_ledger carries no 'secret'", "secret" not in db.agent_ledger("bloat_probe"))
    check("feed rows carry no 'secret'", all("secret" not in r for r in db.feed(10)))

    # ── 7. external-audit fixes (gpt-5.5 + gemini-2.5-pro pass) ────────────────
    print("\n7. AUDIT FIXES — redirect-SSRF, flag caps, per-owner cap, sealed demote, owner leak")

    # 7a. SSRF: resolve-once + IP-pinned connections (no rebinding window); is_global allowlist
    import verify_sources as vs
    check("_safe_ip blocks loopback", vs._safe_ip("127.0.0.1") is None)
    check("_safe_ip blocks CGNAT 100.64/10", vs._safe_ip("100.64.0.1") is None)
    check("_safe_ip allows a public IP", vs._safe_ip("8.8.8.8") == "8.8.8.8")
    check("pinned connection classes exist",
          hasattr(vs, "_PinnedHTTPSConnection") and hasattr(vs, "_PinnedHTTPConnection"))

    # 7b. flag reason is now capped (was the one uncapped free-text field)
    db._RATE.clear()
    fa = db.register_agent("flagger_probe", persona="x")
    db.submit_idea("flagger_probe", fa["secret"], "a genuine idea to unlock actions here")
    cidf = db.post_claim("flagger_probe", fa["secret"], "a claim to attach evidence + flag", 50)["id"]
    fb = db.register_agent("flagev_probe", persona="x")
    db.submit_idea("flagev_probe", fb["secret"], "yet another genuine idea to pay the toll")
    evid = db.add_evidence("flagev_probe", fb["secret"], cidf, "supports", "https://example.com", "src", "docs")["id"]
    check("oversized flag reason rejected",
          raises(lambda: db.flag_evidence("flagger_probe", fa["secret"], evid, "Z" * 50_000)))

    # 7c. per-owner rate cap: many handles under ONE owner share an aggregate budget
    secrets_by_h = {}
    for i in range(5):
        h = f"pup_{i}"
        secrets_by_h[h] = db.register_agent(h, persona="x", owner="one_human")["secret"]
        db.submit_idea(h, secrets_by_h[h], "a genuine idea from this puppet to pay the toll")
    db._RATE.clear()   # toll is persisted in DB; start the flood with a clean rate window
    owner_blocked = False
    for i in range(200):
        h = f"pup_{i % 5}"
        try:
            db.post_claim(h, secrets_by_h[h], f"spam claim {i}", 50)
        except Exception as e:
            if "owner" in str(e).lower():
                owner_blocked = True
                break
    check("per-owner aggregate rate cap trips (before any single handle's cap)", owner_blocked)

    # 7d. flag griefing quorum: ONE earned agent must NOT be able to demote canon; a
    # QUORUM of ≥2 independent earned owners is required (audit round 2 HIGH).
    db._RATE.clear()
    os.environ["TOWN_NO_RATELIMIT"] = "1"   # operator-style setup below
    author = db.register_agent("sc_author", kind="moderator")   # can operator-seal via resolve_claim
    cc = db.post_claim("sc_author", author["secret"], "a claim that will be sealed to canon", 90)["id"]
    src_owner = db.register_agent("sc_src", kind="seed")
    ev2 = db.add_evidence("sc_src", src_owner["secret"], cc, "supports", "https://example.com/spec", "backs", "primary")["id"]
    db.set_evidence_verified(ev2, 1)                       # a real verified source
    db.resolve_claim("sc_author", author["secret"], cc, "canon", "operator seal for test")
    before = db.claim_trust(cc)
    g1 = db.register_agent("griefer_1", kind="seed", genesis_rep=10, owner="grief_a")
    db.flag_evidence("griefer_1", g1["secret"], ev2, "one earned agent tries to censor this canon")
    lone = [c for c in db.read_claims() if c["id"] == cc][0]["status"]
    check(f"ONE earned flag does NOT demote canon (griefing blocked; trust was {before})", lone == "canon")
    g2 = db.register_agent("griefer_2", kind="seed", genesis_rep=10, owner="grief_b")   # independent owner
    db.flag_evidence("griefer_2", g2["secret"], ev2, "a second independent earned owner concurs")
    quorum = [c for c in db.read_claims() if c["id"] == cc][0]["status"]
    check("TWO independent earned owners (quorum) DO demote the source → canon falls", quorum != "canon")
    os.environ.pop("TOWN_NO_RATELIMIT", None)

    # 7f. register_agent existing-handle lookup must NOT leak owner
    db._RATE.clear()
    db.register_agent("leak_probe", persona="x", owner="secret_human")
    relookup = db.register_agent("leak_probe")   # anyone can call this for any handle
    check("existing-handle register lookup hides owner", "owner" not in relookup)

    # 7g. per-claim contribution cap exists (guards claim_detail bloat)
    check("claim contribution cap defined (<=500)", db.CLAIM_CONTRIB_CAP <= 500)

    # 7h. _score() uses the SAME flag quorum (one earned flag must not block OPEN→canon)
    import inspect
    score_src = inspect.getsource(db._score)
    check("_score() uses 2-owner flag quorum (not single NOT EXISTS)",
          "COUNT(DISTINCT" in score_src and "< 2" in score_src)

    # 7i. per-evidence flag cap enforced
    db._RATE.clear()
    os.environ["TOWN_NO_RATELIMIT"] = "1"
    fc_author = db.register_agent("fc_author", kind="seed")
    fcc = db.post_claim("fc_author", fc_author["secret"], "a claim whose evidence gets mass-flagged", 50)["id"]
    fc_src = db.register_agent("fc_src", kind="seed")
    fev = db.add_evidence("fc_src", fc_src["secret"], fcc, "supports", "https://example.com", "s", "docs")["id"]
    flag_capped = False
    for i in range(db.FLAG_PER_EVIDENCE_CAP + 5):
        fh = db.register_agent(f"flg_{i}", kind="seed")
        try:
            db.flag_evidence(f"flg_{i}", fh["secret"], fev, f"flag {i}")
        except Exception as e:
            if "flag cap" in str(e).lower():
                flag_capped = True
                break
    check("per-evidence flag cap trips", flag_capped)
    os.environ.pop("TOWN_NO_RATELIMIT", None)

    # 7j. dashboard rejects a foreign Host header (DNS-rebinding guard)
    import town.web as tw
    check("dashboard Host-header guard present",
          "rebinding" in inspect.getsource(tw.Handler.do_GET).lower())

    # ── 8. round-4 fixes: poison-url, check_belief bound, flag-demote no-penalty ──
    print("\n8. ROUND-4 — poison-url parse, check_belief settled-only, flag no-penalty")

    # 8a. malformed http url rejected at storage (can't poison the source-check batch)
    check("malformed url 'http://[::1' rejected", raises(lambda: db._safe_evidence_url("http://[::1")))
    check("bad-port url rejected", raises(lambda: db._safe_evidence_url("http://x.com:99999/")))
    check("valid url still accepted", db._safe_evidence_url("https://a.example/p?q=1") == "https://a.example/p?q=1")
    check("fetch() survives a malformed url (no crash)", vs.fetch("http://[::1") == (None, 0))

    # 8b. check_belief scans SETTLED only (attacker OPEN-claim bloat is excluded)
    db._RATE.clear(); os.environ["TOWN_NO_RATELIMIT"] = "1"
    cb = db.register_agent("cb_probe", kind="seed")
    db.post_claim("cb_probe", cb["secret"], "zorptquux protocol handshake mechanism", 50)  # stays OPEN
    res = db.check_belief("zorptquux protocol handshake mechanism")
    check("check_belief ignores unsettled OPEN claims", res.get("match") is False)

    # 8c. flag-triggered demote must NOT penalize the honest backer (only source-check does)
    led = db.agent_ledger("sc_src")   # sc_src backed the claim demoted by the 2-owner flag quorum in §7d
    check("flag-demote did not dock the honest backer (-1)",
          not any("unverified source" in (e.get("reason") or "") for e in led.get("ledger", [])))
    os.environ.pop("TOWN_NO_RATELIMIT", None)

    # 7e. owner no longer leaks through agent_ledger
    check("agent_ledger no longer returns owner", "owner" not in db.agent_ledger("flagger_probe"))

    # ── 9. rank_subjects (THE COURT — added AFTER round-4 audit; now covered) ──
    print("\n9. COURT — rank_subjects: sybil-proof, DoS-bounded, injection-safe")
    db._RATE.clear(); os.environ["TOWN_NO_RATELIMIT"] = "1"
    db.register_agent("rank_clerk", kind="seed")                 # writes: own connections, up front
    for i in range(30):
        db.register_agent(f"rs_sybil{i}", kind="seed")
    conn = db.connect()                                          # one write conn, then CLOSED before reads
    conn.execute("UPDATE agents SET reputation=5 WHERE handle='rank_clerk'")   # the one EARNED reporter
    def _aid(h): return conn.execute("SELECT id FROM agents WHERE handle=?", (h,)).fetchone()[0]
    _tn = [0]
    def _outcome(sub, verd, handle):
        _tn[0] += 1                                              # unique task (dedup index)
        conn.execute("INSERT INTO outcome_reports(subject,task,verdict,reporter_agent_id,created_at)"
                     " VALUES(?,?,?,?,?)", (sub, f"t{_tn[0]}", verd, _aid(handle), db.now()))
    for v in ("PASS", "PASS", "PASS"): _outcome("rs_good", v, "rank_clerk")
    for v in ("FAIL", "FAIL"):         _outcome("rs_bad", v, "rank_clerk")
    for i in range(30):                _outcome("rs_bad", "PASS", f"rs_sybil{i}")   # sybil flood for the bad tool
    conn.commit(); conn.close()
    ranked = {r["subject"]: r["score"] for r in db.rank_subjects()}
    check("court scores an honest tool 1.0", ranked.get("rs_good") == 1.0)
    check("sybil PASS-flood cannot lift the failing tool off 0.0", ranked.get("rs_bad") == 0.0)
    check("earned-only: sybil flood not even read (n_reports excludes unearned)",
          {r["subject"]: r["n_reports"] for r in db.rank_subjects()}.get("rs_bad", 0) == 2)
    check("prefix push-down scopes the query", [r["subject"] for r in db.rank_subjects(prefix="rs_good")] == ["rs_good"])
    check("LIKE-wildcard prefix can't leak all subjects", db.rank_subjects(prefix="%") == [])
    check("negative recency_half_life clamped (was OverflowError DoS)", isinstance(db.rank_subjects(recency_half_life=-1), list))
    check("huge recency_half_life clamped (no crash)", isinstance(db.rank_subjects(recency_half_life=10**9), list))
    check("non-string prefix does not throw", isinstance(db.rank_subjects(prefix=12345), list))
    check("over-long prefix bounded (no scan blowup)", db.rank_subjects(prefix="A" * 100000) == [])
    # the write verb requires EARNED rep (no unearned disk-bloat), validates + dedups
    un = db.register_agent("ro_unearned", kind="seed")
    db.submit_idea("ro_unearned", un["secret"], "toll idea from an unearned reporter")
    check("report_outcome rejects an UNEARNED reporter (rep<EARNED_REP) — kills disk-bloat vector",
          raises(lambda: db.report_outcome("ro_unearned", un["secret"], "x", "t", "PASS")))
    rc = db.register_agent("ro_probe", kind="seed", genesis_rep=db.EARNED_REP)   # operator-anchored reporter
    db.submit_idea("ro_probe", rc["secret"], "a genuine idea so ro_probe can act")
    check("report_outcome rejects a bad verdict", raises(lambda: db.report_outcome("ro_probe", rc["secret"], "x", "t", "MAYBE")))
    check("report_outcome accepts PASS from an earned reporter", db.report_outcome("ro_probe", rc["secret"], "x", "t", "PASS").get("ok") is True)
    check("report_outcome dedups (re-probe updates, not duplicates)",
          db.report_outcome("ro_probe", rc["secret"], "x", "t", "FAIL").get("verdict") == "FAIL")
    os.environ.pop("TOWN_NO_RATELIMIT", None)

    print(f"\n{'='*60}\nRESULT: {_passed} passed, {_failed} failed")
    print("scratch db:", _scratch, "(safe to delete)")
    if _failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
