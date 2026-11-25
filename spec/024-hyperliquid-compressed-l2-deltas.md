# spec: 024 — decode compressed HIP-4 l2 deltas (Hyperliquid book integrity) — what we doing

Base branch: `hot-fixes` (the branch the live bot is running from)

## Overall task

Make the Hyperliquid HIP-4 book state current again, so a fired HL leg is priced
against a level the venue still has. The venue has started sending `l2` channel
deltas as a **base64 + raw-DEFLATE compressed blob** under `data.c`:

```json
{"channel":"l2","data":{"c":"Vc0xDsIwDAXQu3xWq7KTOE5ylcoTKwMCtip3xyBK1cn6erb/hisGLiVVNQbhhSHWVZW7tV6EcMNY1w33WOOFreUEwjOStMiYTn+VWrX9NH+R9kOxsoMsjHlA1xO4Ex6fykRCHM85ZiZ1n28="}}
```

decoding (`base64.standard_b64decode` → `zlib.decompress(raw, -15)`) to a normal
delta. That literal blob is the fixture: it is one captured production message
for `#426570` (DRAW YES, live in `script/arb_exec/ars_mnc_ucl.toml`) and decodes
to:

```json
{"c":"#426570","t":1795550978941,"l":[[{"p":"0.07832","s":"180.0"}],[{"p":"0.16658","s":"30.0"},{"p":"0.174","s":"31.0"},{"p":"0.195","s":"31.0"}]],"r":[[2,1,0],[0,1,3,5]]}
```

i.e. one bid upsert, three ask upserts and removals `[[2,1,0],[0,1,3,5]]`. A
draft of this spec paired the same blob with an unrelated `#426620` delta that
carried `r:[[],[]]`; the real decode above is authoritative and is what the doc
note and the tests must use.

`src/venues/hyperliquid/models.py:89` (`L2Data`) has only `s` (snapshot) and `u`
(delta), so msgspec decodes such a message to `L2Data(s=None, u=None)`;
`feed.py:364` counts it `_malformed_messages` and **drops it**. Every compressed
delta is therefore lost. The book keeps being repaired only by the periodic
`l2Book` full snapshot, so the top of book our signals price from is hundreds of
milliseconds to seconds old, and an `Ioc` buy at a stale top almost never
crosses. That is the whole "we never fill a Hyperliquid leg" symptom.

## Evidence (read-only, from `/root/polyarb` on 185.18.222.245)

| Fact | Measurement |
|---|---|
| Compressed `l2` payloads dropped, 7-day window | **6 248** (1 638 on 11-17, 1 268 on 11-22, 3 902 on 11-24) |
| First occurrence | 2026-11-13 20:34:02Z (`logs/arb_exec/2026-11-13_20-33-30.log`) |
| Log level of the drop | `DEBUG` (`feed.py:364`); `_malformed_messages` (`feed.py:142`) is **never reported anywhere** |
| HL book lag `received_ts − book_ts` | p50 **288 ms**, p90 591 ms, p99 2 555 ms (Polymarket: p50 146 ms) |
| HL book drift vs venue snapshot | **3 950** `book drift for …` lines |
| Out-of-range removal indices | **176** (level kept, only warned — `book.py:272`) |
| Crossed books cleared | **156** `crossed book for …` |
| Bot HL legs rejected by venue | **94 / 94** `iocCancelRejected` since 2026-11-14 17:31 |
| Last bot HL fill | 2026-11-14 17:31:31 `#312611` 6 @ 0.6511 |

The rejection is confirmed at the venue, not inferred: `orderStatus` by cloid
returns the order we sent (`oid 615561235502`, `coin #426560`, `B 0.7 × 10`,
`tif Ioc`) with `status: iocCancelRejected`. Signing, asset id, wire shape and
transport are correct — the price simply has no counterparty, because the `0.7`
level we priced from no longer exists (the venue's ask was `0.809`, and 0.5 s
after the signal our own maintained state was internally crossed:
`best_bid=0.74484 best_ask=0.7`).

Not proven: Hyperliquid keeps no historical L2, so the venue's book at
`20:09:40` cannot be replayed. The causal chain above is the consistent
explanation, and task 4 is the check that closes it.

## Design decisions

### D1 — Decode at the envelope, in the feed only

`L2Data` gains one optional field, `c: str | None = None`. When `c` is present
and `s`/`u` are not, `_unwrap` decodes it:

1. `base64.standard_b64decode` (the venue uses the standard alphabet and
   padding, as sampled above);
2. `zlib.decompress(raw, wbits=-15)` — raw DEFLATE, RFC 1951, no zlib or gzip
   wrapper (the same codec family the docs already describe for
   `fastAssetCtxs`, `docs/hyperliquid/websockets/subscriptions.md:86-92`);
3. `msgspec.json.decode(..., type=L2Delta)`.

Both `base64` and `zlib` are stdlib: no new dependency, no new lock entry. The
decoded object is an ordinary `L2Delta`, so `L2Update` and every downstream
consumer are unchanged. If the decoded JSON carries `s` instead, it is routed as
a snapshot, because the venue has not promised which variant it compresses.

### D2 — A dropped message must never be silent again

The counter exists and is thrown away. Add `_undecodable_messages` (decode
failure) alongside `_malformed_messages` (unrecognised shape) and emit one
`WARNING` per connection per `HEALTH_LOG_INTERVAL_MS` (60 000 ms, the interval
the book service already uses) whenever either counter advanced. Debug-level is
what let this run for eleven days.

### D3 — Surface the counters

A single `feed_health` INFO line per connection per 60 s:
`venue=hyperliquid coins=N compressed=X undecodable=Y malformed=Z reconnects=R`.
It costs one line a minute and makes "is the feed actually applying deltas?"
answerable from the log without a debug flag.

### D4 — A removal that cannot be placed invalidates the book

`book.py:272` currently logs `out-of-range removal index` and continues, leaving
a level the venue has already deleted in place — a phantom that sits at the top
of the ask side and manufactures cheap entries. With D1 the index space stops
drifting, but the guard must still fail closed: an index outside the side
becomes `_clear_levels` + unprime (the path a strict cross already takes), so
the coin stops pricing until a fresh snapshot primes it.

### D5 — No other behaviour change

No new config key, no change to the detector, the planner, the preflight gates,
the balance ledger, the repair ladder or any report. `stale_assets`
(`book.py:127`) staying unused by downstream services is **out of scope** here:
clearing a book stops a publish, and `execution.max_signal_age_ms` already
refuses an aged one.

## Key constants and config

| Name | Value | Where |
|---|---|---|
| DEFLATE window bits | `-15` (raw, RFC 1951) | new decode helper |
| Health/report interval | `60_000` ms | reuse `HEALTH_LOG_INTERVAL_MS` |
| Compressed wire key | `data.c` | `models.py:89` `L2Data` |
| Signal age limit | `max_signal_age_ms = "1000"` | `script/arb_exec/ars_mnc_ucl.toml:18` |
| Venue info endpoint (verification only) | `https://api.hyperliquid.xyz/info` | `execution.py:52` |

No new constants or config values are introduced.

## Files expected to change

| Path | State | Task | Note |
|---|---|---|---|
| `src/venues/hyperliquid/models.py` | exists | 1 | `L2Data.c` optional field |
| `src/venues/hyperliquid/feed.py` | exists | 1, 2 | decode helper, counters, `feed_health` |
| `src/venues/hyperliquid/book.py` | exists | 3 | fail-closed removal index |
| `docs/notes/hyperliquid_l2.md` | exists | 1 | the compressed variant, with a captured sample |
| `tests/test_arb_exec.py` | exists | 1, 2, 3 | new cases only; no new test file |

## Zero code

No code in this spec. The three behaviour changes are described in D1–D4; the
review gate is task 0.

## TODO

| # | Task | Human reviewer criterion | Commit |
|---|---|---|---|
| 0 | Review and approve this spec: the compressed wire form and its codec, fail-closed decoding, the two counters, and the fail-closed removal guard | Human confirms the decoded sample in `docs/notes/hyperliquid_l2.md` matches the payload captured from production, that no config key or downstream contract changes, and that `stale_assets` gating is explicitly deferred | — |
| 1 | **Decode the compressed delta.** `L2Data.c`, the base64 + raw-DEFLATE + `msgspec.json` helper, route `c` → `L2Delta` → `L2Update`, keep `s` routing, document the wire form with a captured sample | Offline: `uv run python -m unittest tests.test_arb_exec.L2FeedTests` green (new class in the existing file; the full module is red on the stale `pair 3` config fixture, so scope the command), including a case that unwraps the literal captured payload into `L2Update(coin="#426570", time=1795550978941)` with one bid upsert, three ask upserts and `removals=([2,1,0],[0,1,3,5])`, a case whose compressed body carries `s` and is routed as a snapshot, and a truncated blob that returns `None` and publishes nothing | `c836b3f` |
| 2 | **Make drops loud.** `_undecodable_messages`, one `WARNING` per connection per 60 s, the `feed_health` INFO line with `compressed/undecodable/malformed/reconnects` | Offline: a case asserts a good payload leaves both counters at zero while a garbage `c` increments `undecodable` once and returns `None`; `uv run python -m script.arb_exec script/arb_exec/ars_mnc_ucl.toml --validate` still passes and logs no new wiring; grep of the diff shows no `DEBUG` on the drop path | `0fc95da` |
| 3 | **Fail closed on an unusable removal.** Out-of-range index clears and unprimes the coin instead of keeping the level | Offline: a case applies a delta whose removal index equals the side length and asserts the coin's book is empty, `stale_assets` contains it, and no `Book` is published until a fresh snapshot primes it again | `74835e0` |
| 4 | **Prove it at the venue.** Restart the armed bot for one session and watch the HL legs | Live (venue, read-only reads only): `feed_health` shows `compressed>0 undecodable=0`; `book_health` drift stops climbing; the next HL leg either fills or is rejected for a reason other than `iocCancelRejected`, confirmed with `orderStatus` by cloid. **Offline equivalent:** re-running task 1's cases plus `uv run python -m unittest tests.test_arb_exec`, which must show the captured payload applied rather than dropped | — |

Task 4 is the only task that needs the venue; every other criterion runs
offline. Each row is a separate permission gate — the human reviews and commits
each task before the next begins, and commit hashes are back-filled only after
the human commits.

## Risks

- **The venue may compress snapshots too.** Mitigated by routing a decoded `s`
  as a snapshot; if the shape is neither, the message is counted and dropped
  loudly (D2), so it cannot hide for days again.
- **Codec drift.** If the wrapper changes to zlib (`wbits=15`) or gzip, decode
  fails closed and the warning appears within a minute.
- **Throughput.** Base64 + inflate is microseconds of stdlib work per message on
  the existing event loop; if the feed shows lag, task 4's `feed_health` line
  will show it, and moving the decode off the loop is a follow-up, not this
  spec.
- **The fix will not by itself produce fills.** If HL legs are still rejected
  after task 4 with a current book, the remaining cause is taker latency
  (signal → submit was 573 ms at pair 14) and belongs in a separate spec.

## Out of scope

- Gating downstream pricing on `stale_assets` (dead code, noted in D5).
- Any change to the IOC/FAK choice, the repair ladder, sizing or the balance
  ledger.
- Back-filling history: the lost deltas of the past eleven days are not
  recoverable and no re-analysis of those signals is attempted.

## Amendment log

- 2026-11-24 — draft, from the read-only investigation of the live host.
- 2026-11-24 — the captured blob's real decode (`#426570`, `t=1795550978941`,
  1 bid / 3 ask upserts, `r:[[2,1,0],[0,1,3,5]]`) replaces the unrelated
  `#426620` example; task 1's criterion is scoped to a new `L2FeedTests` class
  because the full `tests.test_arb_exec` module is red on a stale config
  fixture.
