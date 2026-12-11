# PRIMEWATCH live evidence — 2026-12-11

Live run against the public Clarke RPC
(`https://rpc.testnet-chain.genlayer.com/`, chain 4221), read-only.
Full machine-readable snapshot: `data/snapshot-2026-12-11.json`;
rendered report: `data/report-2026-12-11.md`. Every value below can be
re-checked with `eth_call` / `eth_getLogs` at the recorded block height.

## Run parameters

- Block: **956316** (block timestamp 2026-12-11 05:42:50 UTC)
- Staking resolved via AddressManager `getAddress("Staking")` →
  `0x711d111510af2bb35c3929b709677a1e9f8ffce2`
- Validators: Gaucon
  `0xfd24f8a2374ee17c771ab5cbadbcf03776bd1f04` (operator status:
  offline — node not yet live), three selectable validators
  (`0x80f49656…`, `0x15bdd9ed…`, `0xed1fd29b…`), one banned validator
  (`0x0c1200de…`)
- Event scan: blocks 954317–956316 (2,000 blocks)
- Overall verdict: **ALARM** (driven by the banned validator; Gaucon
  itself is WATCH)

## Headline findings

1. **Epoch clock.** Current epoch 2, started at unix 1796907937
   (2026-12-10 20:05:37 +07). With the 86,400s minimum duration, epoch 3
   can open at unix 1796994337 (2026-12-11 20:05:37 +07) — 26,567s
   after the snapshot block. `canAdvance` was false at snapshot time.
2. **Gaucon (the priming-risk case).** vStake 1 GEN, pending deposit
   42,000 GEN, ePrimed 2, not selectable, not banned. A prime prices
   the deposit to 42,001 GEN. The prime window is **closed in epoch 2
   and opens in epoch 3** (epoch-3 prime → epoch-4 selection), while
   the SDK `needsPriming` flag reads false in both epochs — the exact
   blind spot PRIMEWATCH exists to close. Verdict: **WATCH** in epoch 2;
   the same state in epoch 3 with the node offline is **ALARM** by the
   encoded rules (covered by unit tests).
3. **Exposure math on Gaucon's projected 42,001 GEN.** 1 event →
   336.008 GEN self loss → 41,664.992 GEN (below minimum, re-entry
   335.008 GEN); 3 events → 1,008.024 GEN + ban [E, E+2) (re-entry
   1,007.024 GEN); bucket cap → 3,360.080 GEN. Buffer to survive
   1 event: 42,338.710 GEN; a 3-strike epoch: 43,032.787 GEN.
4. **Selectable validators sit exactly on the minimum.** All three
   sampled selectable validators hold vStake = 42,000.000 GEN with zero
   buffer: a single idleness event (336.000 GEN) drops them below the
   minimum at enactment. Verdict: **WATCH** (thin buffer; node status
   unknown to the monitor). The network has 48 selectable of 107 joined
   validators.
5. **Two real banned validators, slash still pending.**
   `0x0c1200dedb4b2663a9ff082effc7183ba652d261` and
   `0x74ba5d8a0dc03c48bc2dd102c716816d400adf7f` appear in both the
   banned and quarantined lists with `untilEpochBanned = 4`,
   non-permanent. The sampled one holds vStake 42,050 GEN
   **un-deducted** — its epoch-2 slash enacts at prime epoch 4,
   matching the E+2 enactment rule in `docs/RISK-MODEL.md`. Verdict:
   **ALARM**.
6. **Event scan (2,000 blocks).** 4 staking events decoded:
   - `ValidatorPrime` at block 954836 with validator = address(0) —
     a join-flow system prime inside the `validatorJoin` transaction
     `0x10daa8d9…fcf3a5` that also emitted a 50,000 GEN
     `ValidatorDeposit` for the new validator
     `0x63626704535f85300876db236f428d41ee5fa769`. PRIMEWATCH flags
     zero-validator primes as `system_prime` instead of attributing
     them to a validator.
   - `ValidatorDeposit` 42,000 GEN at block 955643 and 500 GEN at
     block 955646, both for
     `0xe4e644f82a63d0691cddc94ce72c53d567cdff86`.
   - No `ValidatorSlash`, `ValidatorBannedIdleness`, or
     `ValidatorQuarantined` events in the window; no prime or slash
     events for Gaucon.

## Reproduce

```bash
python primewatch.py snapshot \
  --validators 0xfd24f8a2374ee17c771ab5cbadbcf03776bd1f04,0x80f49656ba8640f213c803a307e6924b60f64c32,0x15bdd9ed404e8cf50f47f6352b71edbcde76c5e2,0xed1fd29b658c9421bcd2fdcd2d10fa00889d52c3,0x0c1200dedb4b2663a9ff082effc7183ba652d261 \
  --scan-blocks 2000 \
  --node-status 0xfd24f8a2374ee17c771ab5cbadbcf03776bd1f04=offline \
  --out data/snapshot.json --report-out data/report.md
```

Numbers will have moved with the chain; the snapshot JSON pins the
block height for exact re-checks. The public endpoint is rate-limited;
the transport batches (≤5 calls), paces, and backs off — the run above
completed after an initial rate-limit response, which is also why
alerting deployments should keep the default pacing.

## What this evidence does not show

- No slash has enacted yet on Clarke in the sampled window; the
  enactment path is evidenced by the two banned validators' pending
  state plus source verification, not by an observed `ValidatorSlash`.
- Node status for the three selectable validators is unknown to the
  monitor (operator input); their WATCH verdicts rest on the
  zero-buffer finding, which is pure chain data.
- Projected post-prime stake excludes rewards/fees between snapshot
  and prime.
