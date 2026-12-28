# scope.md review log

One row per week: what the team's reactions showed and what changed in `scope.md`
because of it. Posts and up/down counts come from the bot's Monday recap in Slack.
The policy these edits follow is in [scope-review.md](scope-review.md).

| Date | Posts | Up/Down | What changed |
|---|---|---|---|
| 2026-09-17 | n/a | n/a | scope.md written; content guidelines drafted and revised |
| 2026-09-18 | n/a | n/a | Refined posting guidelines |
| 2026-09-21 | n/a | n/a | Tightened the stablecoin-distribution skip rule; calibrated from a backfill review (RWA plumbing, ECB macro, analyst takes, exec hires) |
| 2026-09-22 | n/a | n/a | Tightened around that day's downvotes, then an outage: a bug stored the file's own base64 encoding as its content, pushing scope.md past Groq's 7-8K TPM limit -- every filter call failed with HTTP 413. Fixed same day, cut 11,045 -> 5,844 chars |
| 2026-09-25 | 2 | 0 up / 2 down | The Block's and The Defiant's Fed stablecoin-capital stories both posted and got thumbs down -- a duplicate the title-overlap check missed (0.29 vs the 0.42 cutoff). Fixed 2026-10-02 with a same-day + shared-entity check |
| 2026-09-26 | n/a | n/a | Tightened "named-official statements" wording to close a real gap |
| 2026-09-27 | n/a | n/a | Closed the "analyst commentary about named companies" gap |
| 2026-09-29 | n/a | n/a | Closed the Chainlink infra-vs-security gap, trimmed back to flat size |
| 2026-10-02 | n/a | n/a | Added the weekly Slack recap (Mondays 13:05 UTC) so reactions have a visible effect; fixed the 9/25 duplicate; added this log |
| 2026-10-05 | 34 | 9 up / 9 down | Added "a proposal" to the procedural-steps Skip rule -- "Fed/ESMA proposes a rule" and "administration weighs a plan" kept posting as finalized actions (4 down-votes, 9/24-9/30); paid for it by cutting "When in doubt, skip." from the intro |
| 2026-10-06 | n/a | n/a | Serious tightening on regulation and commentary, which kept getting through and downvoted despite two prior wording fixes (9/26, 9/27): moved Regulation from Tier 1 (always post) to Tier 2 (must be substantive) and required a *finalized* rule/enforcement action, not a proposal/statement/lawsuit/lobbying position; rewrote the executive-talk Skip rule around a concrete test ("delete the speaker and the quote -- if no fact is left, skip"); also added a code-level backstop in newsbot.py (`looks_like_commentary_or_chatter`) that downgrades "X says"/"proposes"/"weighs a plan" headlines to priority 3 regardless of what the model decides, since prompt wording alone hadn't held for this pattern |
| 2026-10-12 | 29 | 8 up / 5 down | Generalized the routine-pilot Skip rule to name the actual signal ("a stated intent to explore, study or pilot a not-yet-live offering") instead of enumerating cases -- "Tether tapped...to explore" and "LiquidAcre Selects Uphold...Future...Offerings" both posted and got downvoted; the old wording's specific examples (bank consortium, central bank pilot) didn't cover "explore" or "future" framing. Net -8 chars |
| 2026-10-19 | 31 | 3 up / 2 down | No edit -- only 3 down-votes all week, no pattern repeated twice. Two to watch: "Kraken Plans UAE Launch..." (bare "Plans" without "to" slips past the commentary regex -- 1 so far) and "Dutch central bank grants Qivalis e-money license..." (a finalized but immaterial grant to an unlisted issuer -- 1 so far) |
| 2026-10-26 | 32 | 3 up / 0 down | No edit -- zero down-votes all week. Both watch items from 10/19 stayed at 1 occurrence each, no third pattern emerged |
| 2026-11-02 | 31 | 1 up / 1 down | No edit -- only 1 down-vote ("X100 Exploiter Sends 420.8 ETH to Tornado Cash", a post-exploit fund-tracking story, not a lending exploit itself -- single occurrence, not a repeat) |
| 2026-11-09 | 33 | 4 up / 0 down | No edit -- zero down-votes all week. Both open watch items (bare "Plans", minor-issuer license grants) still at 1 occurrence each |
| 2026-11-16 | 29 | 4 up / 0 down | No edit -- zero down-votes again. Both watch items unchanged at 1 occurrence each; six weeks of a stable or improving down-vote rate since the regulation/commentary tightening (10/06) |
| 2026-11-23 | 31 | 3 up / 0 down | No edit -- zero down-votes again, seventh clean week. Watch items still at 1 occurrence each |
| 2026-11-30 | 24 | 1 up / 0 down | No edit -- zero down-votes, eighth clean week. Watch items unchanged |
| 2026-12-07 | n/a | 2 up / 0 down | No edit -- zero down-votes, ninth clean week. Watch items unchanged |
| 2026-12-14 | 31 | 4 up / 1 down | No edit -- one down-vote ("Wealthsimple Picks Tempo for Canadian-Dollar Stablecoin", a fintech choosing a stablecoin rail; watch item, 1 so far). Earlier watch items unchanged at 1 each. Monday recap posted hours late (GitHub's scheduler), so numbers came from the state file |
| 2026-12-21 | 37 | 3 up / 0 down | No edit -- zero down-votes. Watch items unchanged at 1 each (bare "Plans", minor-issuer license grants, fintech picking a stablecoin rail) |
| 2026-12-28 | 22 | 0 up / 0 down | No edit -- no reactions at all (holiday week). Watch items unchanged at 1 each |
