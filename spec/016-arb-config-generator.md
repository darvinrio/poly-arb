# spec: 016 — arb config generator — what we doing

## Overall task

`script.arb_exec` consumes a hand-written TOML: Polymarket asset ids, one
`[[polymarket.markets]]` metadata block per asset, Hyperliquid outcome coins and
a `[[pairs]]` declaration per instrument combination. Today the operator finds
those ids by hand (Gamma page, `script.info.polymarket`, hyphen probing in the
Hyperliquid outcome list) and cross-checks the pairing visually. That is the
slowest and most error-prone part of a live run.

This task adds a standalone, interactive CLI — `uv run arb-config` — that turns
an upcoming Polymarket soccer fixture into a validated `script.arb_exec` TOML:

1. **Discover.** Fetch the live upcoming `soccer`-tagged Gamma events and keep
   three-way moneyline fixtures (`home win`, `draw`, `away win`), reading both
   YES and NO `clobTokenIds` from each submart.
2. **Pair.** Match each Polymarket fixture to the Hyperliquid three-way contest
   whose two participants and draw are expressed as consecutive outcome ids.
3. **Review.** Show the human one fixture at a time with all six tokens labelled
   (`HOME WIN YES`, `HOME WIN NO`, `DRAW YES`, `DRAW NO`, `AWAY WIN YES`,
   `AWAY WIN NO`), their Polymarket token ids, the metadata API URL that shows
   each token's `tick_size`/`neg_risk`, and the matching Hyperliquid coins.
   The human accepts, edits or skips the fixture.
4. **Card.** Write one reviewed match card JSON per fixture under
   `script/arb_config/matches/`; the card is the durable, reviewable artifact
   and the input to the offline builder.
5. **Build.** Read match cards, generate every supported combination
   (same-venue YES+NO and cross-venue YES+NO for each of the three outcomes),
   render a complete `arb_exec` TOML and validate it with the real
   `script.arb_exec.config` loader before declaring success.

The CLI is a generator, not an executor: it never starts a feed, never reads a
private key and never places an order. It only reads public Gamma, CLOB book and
Hyperliquid info endpoints.

## Adjacent tasks (out of scope)

- **Executing, arming or observing.** The generated TOML is handed to
  `script.arb_exec` unchanged; no execution code changes.
- **Other sports, tags or market types.** Only `tag_slug=soccer` and
  `sportsMarketType=moneyline` three-way fixtures. Corners, exact score, first
  scorer and other soccer markets are ignored.
- **Neg-risk multi-NO combinations.** All moneyline markets are neg-risk
  (confirmed by the operator), but this generator only emits the two-leg
  YES/NO patterns already proven in `script/arb/eng_v_esp.toml`. Multi-leg
  neg-risk combos are a later task.
- **Hyperliquid venue discovery beyond `outcomeMeta`.** No per-market date,
  liquidity or order-book probing; matching is participant-name based.
- **Automatic pairing without review.** The human is always in the loop.
- **Live `tick_size`/`neg_risk` refresh at build time.** Metadata is fetched
  once during discovery and frozen into the card; a card is re-discovered when
  the book may have moved tick.
- **Rewriting or migrating existing configs.** The generator writes new files;
  it does not edit hand-maintained ones.

## Design decisions

- **Two stages, one artifact.** `discover` is networked and interactive;
  `build` is offline and deterministic over match cards. The match card is the
  single source of truth between them, so a reviewed card can be rebuilt into
  TOML without hitting the network.
- **Match card contents.** One JSON per fixture with the fixture identity
  (slug, title, kickoff, home, away), the twelve Polymarket tokens grouped as
  `home_win`/`draw`/`away_win` × `yes`/`no`, the same six Hyperliquid coins
  (when matched) and the frozen `tick_size`/`neg_risk` for every Polymarket
  token. The operator's six-token model is exactly this map, so pairing is
  data-driven, not string parsing at build time.

```json
{
  "slug": "ucl-fen-liv-2026-11-04",
  "title": "Fenerbahçe SK vs. Liverpool FC",
  "kickoff": "2026-11-04T17:45:00Z",
  "home": "Fenerbahçe SK",
  "away": "Liverpool FC",
  "outcomes": {
    "home_win": {
      "polymarket": {"yes": "2461…", "no": "9762…"},
      "hyperliquid": {"yes": "#222400", "no": "#222401"}
    },
    "draw": {
      "polymarket": {"yes": "9873…", "no": "4102…"},
      "hyperliquid": {"yes": "#222410", "no": "#222411"}
    },
    "away_win": {
      "polymarket": {"yes": "7110…", "no": "5714…"},
      "hyperliquid": {"yes": "#222420", "no": "#222421"}
    }
  },
  "polymarket_markets": {
    "2461…": {"tick_size": "0.01", "neg_risk": true}
  }
}
```

- **Gamma window and ordering.** Use `closed=false`, `end_date_min=now`,
  `end_date_max=now+days`, `order=endDate`, `ascending=true`, `limit=100` with
  `offset` pagination until a page is empty. Filter on `gameStartTime` within
  the window as well, because `event.startDate` is the market's creation time,
  not kickoff (the live `ucl-fen-liv-2026-11-04` event was created on
  2026-10-21 for a 2026-11-04 game, so a `start_date_min` filter would drop it).
- **Fixture slot classification.** Split `event.title` on `" vs. "` into home
  and away. For each `moneyline` market, `groupItemTitle` starting with `Draw`
  is the draw slot; otherwise normalise the title (case-fold, strip diacritics,
  punctuation and common club suffixes such as `FC`, `CF`, `AFC`, `SC`, `SK`,
  `Club`) and compare with the two team names. A fixture is eligible only when
  exactly one market fills each slot and each market has exactly two tokens
  named `Yes`/`No`. Tokens are mapped by the `outcomes` names, never by array
  position.
- **Accepting state.** A market must be `active`, not `closed`/`archived` and
  `acceptingOrders`; an ineligible fixture is reported with its reason instead
  of silently dropped.
- **Hyperliquid three-way contests are consecutive id triplets.** Verified live
  against `POST https://api.hyperliquid.xyz/info {"type":"outcomeMeta"}`: a
  soccer contest is `Participant2(home)`, `sportsContestDraw2`,
  `Participant2(away)` at ids `n`, `n+1`, `n+2` (e.g. `24997 Valencia CF`,
  `24998 draw`, `24999 Real Madrid`). Hyperliquid lists the pair in
  home-then-away order, the same direction as the Gamma title. Standalone
  `template fallback`/`other` outcomes are interleaved *between* contests
  (e.g. `22238 Real Madrid`, `22239 other`, `22240 Fenerbahce`) and are never a
  contest's draw, so only a `sportsContestDraw2` middle forms a triplet.
  Outcome coins are `10 * outcome + side`, side `0` = YES, `1` = NO, so the six
  coins are derivable without a second lookup.
- **Team matching is a one-way key.** Match the pair on normalised
  `(home, away)` exactly; since Hyperliquid never reverses the pair, a triplet
  that would only match when swapped is treated as no match. A match on zero
  teams leaves the fixture with its Hyperliquid side marked unmatched, and the
  human may choose a triplet manually or accept a Polymarket-only card.
  Hyperliquid metadata carries no kickoff time, so the date always comes from
  Gamma; name uniqueness within the reviewed window is what makes the match
  safe, and the human confirms it.
- **Metadata is fetched only for accepted fixtures.** `tick_size` and
  `neg_risk` come from the public
  `GET https://clob.polymarket.com/book?token_id=<id>` via the existing
  `parse_market_metadata`/`BOOK_PATH` helpers. The `--list` view shows the URL
  without calling it, so listing 150 tokens stays cheap. `neg_risk` is also
  read from Gamma and must be `true` for every moneyline market; the CLOB answer
  is authoritative for the card.
- **Combinations are the proven `eng_v_esp` set.** For each outcome
  (`home_win`, `draw`, `away_win`) the builder emits, when both venues exist:
  `PM YES + HL NO`, `HL YES + PM NO`, `PM YES + PM NO`, `HL YES + HL NO`.
  Twelve pairs per complete fixture, three for a Polymarket-only card. Pair ids
  are assigned sequentially in card order and outcome order
  (`home_win`, `draw`, `away_win`), so rebuilding the same card is
  deterministic.
- **Full runnable TOML, validated for real.** The builder writes `[arb]`,
  `[execution]`, `[polymarket]`, every `[[polymarket.markets]]`, optional
  `[hyperliquid]` and every `[[pairs]]`, then runs
  `script.arb_exec.config.load_config` + `resolve` on the written file. A
  generated file that does not resolve is a generator bug, exits non-zero and
  says which check failed.
- **Comments make the TOML reviewable.** Each Polymarket asset line carries its
  `OUTCOME SIDE` label and both metadata URLs; each coin line carries its
  outcome/side; each pair carries a one-line description of its two legs. The
  file header names the fixture, kickoff and source slug.
- **Typer for the command surface, questionary for the arrow-key review.**
  Typer owns `discover`/`build` subcommands, flags and help; questionary owns
  the checkbox fixture selector and per-fixture actions. A non-TTY run must fail
  with an actionable message rather than hang, unless `--list`/`--yes` is used.
- **Home/away order is fixed, so there is no swap action.** Live review of the
  7-day window matched 12 fixtures to Hyperliquid triplets and every one listed
  home first, agreeing with the Gamma title. The review therefore exposes no
  swap control; a fixture whose only candidate is reversed is logged and shown
  unmatched, and the human can pick a triplet manually. This is a settled
  design, not an open question.

## Heuristics summary

| Step | Rule |
|---|---|
| Fixture window | `end_date_min = now`, `end_date_max = now + --days`, `closed=false` |
| Fixture eligibility | 3 moneyline markets, one per `home` / `draw` / `away` slot, each `active` and `acceptingOrders` |
| Home/away | `event.title` split on `" vs. "` |
| Draw slot | `groupItemTitle` starts with `Draw` |
| Team slot | normalised `groupItemTitle` equals normalised home or away |
| Token side | `outcomes[i]` name is `Yes`/`No`; `clobTokenIds[i]` follows the same index |
| Hyperliquid contest | consecutive outcome ids `n`, `n+1`, `n+2` = `Participant2(home)`, `sportsContestDraw2`, `Participant2(away)`; fallback/other middles are ignored |
| Hyperliquid coin | `#<10 * outcome + side>`, side `0` = YES, `1` = NO |
| Hyperliquid match | normalised `(home, away)` equals `(first, second)` exactly; no swap |

## Key constants / config

| Item | Value |
|---|---|
| Gamma events | `https://gamma-api.polymarket.com/events`; `tag_slug=soccer`, `closed=false`, `order=endDate`, `ascending=true`, `limit=100` |
| Gamma window | `end_date_min=now`, `end_date_max=now + days`; default `days=7` |
| CLOB metadata | `https://clob.polymarket.com/book?token_id=<id>`, reuse `BOOK_PATH`/`parse_market_metadata` |
| Hyperliquid metadata | `POST https://api.hyperliquid.xyz/info` `{"type":"outcomeMeta"}` |
| Card directory | `script/arb_config/matches/<event-slug>.json` |
| Pair defaults | `target="1.0"`, `min_size="10"`, `max_size="500"`, `edge="0.02"`, `cooldown_ms="5000"` (flags override) |
| `[arb]` defaults | `edge="0.01"`, `cooldown_ms="2000"` |
| `[execution]` defaults | `leg_notional_target="2"`, `max_signal_age_ms="1000"`, `balance_refresh_ms="60000"` |
| Combinations | per outcome: PM YES+HL NO, HL YES+PM NO, PM YES+PM NO, HL YES+HL NO |
| Pair ids | sequential, card order then `home_win`/`draw`/`away_win` |
| Weight | every leg `"1"` |
| Validation | `script.arb_exec.config.load_config` + `resolve`; non-zero exit on any failure |

## Matching example (live, for task 1/2 review)

The operator flagged `Fenerbahçe SK vs. Liverpool FC` on 2026-11-04 as the first
live review case:

- Gamma event `ucl-fen-liv-2026-11-04`, kickoff `2026-11-04T17:45:00Z`,
  `negRisk=true`, three moneyline markets:
  `Fenerbahçe SK`, `Draw (Fenerbahçe SK vs. Liverpool FC)`, `Liverpool FC`.
- Hyperliquid outcome ids `22240` (`participant:Fenerbahce`), `22241`
  (`sportsContestDraw2`) and `22242` (`participant:Liverpool`).
- Expected card coins: `#222400/#222401` (home), `#222410/#222411` (draw),
  `#222420/#222421` (away).

This fixture is the acceptance example for discovery, matching, review and
build.

## Files touched

| File | Change |
|---|---|
| `spec/016-arb-config-generator.md` | new — this design and staged TODO |
| `script/arb_config/__init__.py` | new — package |
| `script/arb_config/models.py` | new — msgspec structs for Gamma results, fixtures, match cards, token sides |
| `script/arb_config/gamma.py` | new — events fetch, window paging, three-way classification, metadata fetch |
| `script/arb_config/outcomes.py` | new — `outcomeMeta` fetch, triplet reconstruction, team matching |
| `script/arb_config/review.py` | new — questionary review flow, metadata fetch for accepted fixtures |
| `script/arb_config/render.py` | new — match-card read/write and TOML rendering, combination generation |
| `script/arb_config/__main__.py` | new — typer app: `discover`, `build` |
| `script/arb_config/matches/.gitkeep` | new — card output directory |
| `pyproject.toml` | add `typer`, `questionary`, `rich` and the `arb-config` script entry point |
| `tests/test_arb_config.py` | new — fixture classification, normalisation, triplet grouping, combination count/order, TOML resolves |
| `TODO.md` | add the generator stage |
| everything else | unchanged |

## Zero Code

This task writes only the design spec. It does not add the CLI, dependencies or
tests. No implementation begins until the human reviews this spec and
authorizes task 1.

## TODO

| # | Task | Verifiable end state (human criterion) | Commit |
|---|---|---|---|
| 0 | Review and approve this spec: two-stage card flow, Gamma window rule, slot/token heuristics, Hyperliquid triplet rule, 12-pair combination set, and frozen metadata | Human confirms the card schema, the combination set (`eng_v_esp` patterns only, no neg-risk multi-NO), that metadata is frozen into the card, and that run diagnostics are report-only | — |
| 1 | Scaffold `script/arb_config` with msgspec models and the Gamma discovery module; add `uv run arb-config discover --list` that prints upcoming three-way fixtures with the six labelled Polymarket tokens and their metadata URLs; no Hyperliquid, review or file writing yet | `uv run arb-config discover --list --days 7` prints a table that includes `Fenerbahçe SK vs. Liverpool FC` with `HOME WIN / DRAW / AWAY WIN` × `YES / NO` rows and a `https://clob.polymarket.com/book?token_id=…` URL per token; ineligible soccer events are reported with a reason; `ruff format`, `ruff check` and `ty` pass | `fa3aabd` |
| 2 | Add `script/arb_config/outcomes.py`: fetch `outcomeMeta`, reconstruct consecutive `Participant2`/draw/`Participant2` triplets, normalise and match participants; extend `--list` with the PM+HL match state, the six coins and unmatched/ambiguous flags | The list shows `Fenerbahçe SK vs. Liverpool FC` matched to `#222400/#222401`, `#222410/#222411`, `#222420/#222421`; a deliberately renamed participant shows as unmatched instead of mismatched; `ruff`/`ty` pass | `f3bd5a6`, `0a262e5` |
| 3 | Add the questionary review flow and match-card writing: arrow-key fixture selection, per-fixture labelled token panel with metadata URLs and coins, accept / edit token / choose Hyperliquid triplet / skip; fetch `tick_size`/`neg_risk` for accepted fixtures only; write `script/arb_config/matches/<slug>.json` with `--force` guard; no home/away swap action (order is fixed, see design decisions) | Human completes one interactive review for the Fenerbahçe fixture and inspects the written JSON: six Polymarket tokens, six Hyperliquid coins, frozen metadata, no secrets; no swap control is present | `95f307f` |
| 4 | Add `script/arb_config/render.py` and `arb-config build`: deterministic combination generation (12 pairs with HL, 3 without), full TOML with comments, write + `load_config`/`resolve` validation; add `TODO.md` entry | `uv run arb-config build script/arb_config/matches/ucl-fen-liv-2026-11-04.json --out script/arb_exec/fen_v_liv.toml` then `uv run python -m script.arb_exec script/arb_exec/fen_v_liv.toml --validate` exits 0 and logs the 12 resolved pairs; rebuilding the same card is byte-identical; an invalid card exits non-zero naming the failing check | `ff94c12` |
| 5 | Tests and final verification: classification/normalisation/triplet/pairing unit tests, rendered TOML resolves, `TODO.md` and `COMMANDS.md` examples, retrospective and papercuts | `uv run python -m unittest discover -s tests`, `uv run ruff format .`, `uv run ruff check . --fix`, `uv run ruff check .`, `uv run ty check` all pass; human reviews the generated config and the retrospective | `a0c657c` |

Each row is a separate permission gate. The human reviews and commits each
completed task before the next row begins; commit hashes are back-filled only
after the human commits.

## Open questions to settle during review

- **Kickoff source.** Gamma `endDate`/`gameStartTime` is treated as kickoff;
  confirm that a fixture should be included up to its start (and excluded after),
  not until settlement.
- **Hyperliquid ambiguity.** If two triplets match the same home/away pair, the
  human picks; no automatic tie-break is defined.

## Extension (post-015): explicit `[risk]` block

Spec 015 adds a `[risk]` section to `script.arb_exec.config`
(`max_unmatched_usdc`, `exit_mode`, `max_exit_slippage`,
`exit_book_max_age_ms`). It is optional and defaulted, so every config generated
today keeps resolving unchanged. That compatibility is a hard condition, not a
nicety: `arb-config build` validates the written file through the real
`load_config`/`resolve` path, so a required `[risk]` field would break the
generator's acceptance criterion.

Once 015 lands, extend `script/arb_config/render.py` to emit an explicit,
commented `[risk]` block with the 015 defaults, and extend
`tests/test_arb_config.py` to assert a generated file resolves both with and
without the block. Generated files then document the exposure brake instead of
silently inheriting it. No other generator change.
