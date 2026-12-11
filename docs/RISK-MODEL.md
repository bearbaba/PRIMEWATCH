# PRIMEWATCH risk model — Clarke priming & slashing mechanics

This document states the mechanics PRIMEWATCH encodes, where each fact
was verified, and what remains uncertain. Verification date:
**2026-12-11**, against the live Clarke testnet (chain 4221) and its
verified contract source.

## Contract topology (verified live)

- AddressManager: `0xA79dA7c238905fD0F10298cD579B0733ad1B1d0E`
  (the Clarke consensus address). `getAddress("Staking")` resolves to
  the Staking proxy below; PRIMEWATCH re-resolves it at runtime instead
  of trusting a hardcoded address.
- Staking proxy: `0x711d111510Af2Bb35c3929b709677a1E9f8ffce2`
  (EIP-1967 proxy to router
  `0xc4e122611efa11d4dd0e4074fd95a2f92c4c74a9`, verified exact_match on
  the Clarke explorer).
- Facets (from FacetSet events, 261 selectors):
  - `validatorPrime` / `validatorExit` / `validatorDeposit` /
    `validatorClaim` → StakingValidators facet
    `0xeEe45073F7EEb3b80D1973F8398f8e508f893f9C` (exact_match;
    `validatorPrime` and `_validatorPrime` read directly);
  - `idlenessBan` / `validatorQuarantine` →
    `0x48c02Be848A4F1F86DcFf15f59EE080ee55ED186`;
  - `epochAdvance` → `0x9dBfFf835f7338dE5b459CD51458aa4c977fD33c`;
  - `validatorView` → `0xceaE56ebf260520B814eeCAC1d73AdD0EBfD341D`.

## Priming

- `validatorPrime` is permissionless: *"Anyone is allowed to call this
  function on behalf of a validator"* — no `msg.sender` check, no stake
  threshold for the prime to succeed.
- A deposit made in epoch D is priced only when a prime runs at epoch
  P ≥ D+1. A prime record written in epoch N serves selection in epoch
  **N+1**. Consequence: a deposit in epoch 2 becomes selection-effective
  in epoch 4 if primed during epoch 3; a first prime in epoch 4 serves
  epoch 5.
- If nobody primes, the deposit stays unpriced indefinitely — the prime
  record, not the calendar, activates stake.
- The SDK/CLI `needsPriming` flag computes `ePrimed < epoch − 1`. In
  epoch 3 with `ePrimed = 2` it reads **false**, even though priming in
  epoch 3 already prices the epoch-2 deposit for epoch-4 selection.
  PRIMEWATCH therefore derives `prime_window_open = epoch > ePrimed`
  and reports the SDK flag only for contrast.
- The CLI `prime-all` command iterates the whole joined-validator tree
  and primes every validator with **no filtering** by `needsPriming`,
  stake, or ban state. Any keeper hygiene run can prime an offline
  validator.
- Priming a healthy validator pays no reward; the economic incentive to
  prime exists only when a slash is pending (the settler receives 1% of
  the slash via work claims). Third-party priming risk comes from
  keeper automation, not from prime bounties.

## Slashing

Live Clarke parameters (epoch 2, read 2026-12-11):

| Parameter | Value |
|---|---|
| Idleness increment per event | 100 bps |
| Epoch bucket cap | 1,000 bps |
| Self-stake share of rate | 80% (0.8% per event) |
| Delegated share of rate | 20% (0.2% per event) |
| Strikes to ban | 3 |
| Ban form | quarantine [E, E+2) |
| Slash enactment | at prime epoch E+2 |
| Exit lock | 7 epochs |

- Idleness and failure-to-reveal share one path and one strike counter,
  at most one strike per transaction per validator.
- The bucket rate applies per pool: self-stake loses
  `bucket_bps × 80%` of vStake; delegated stake loses
  `bucket_bps × 20%` of dStake. With dStake = 0 the delegated part is
  zero and **does not shift onto self-stake**.
- Worked numbers at vStake 42,001 GEN, dStake 0:
  - 1 event → 336.008 GEN loss → 41,664.992 GEN (below the 42,000
    minimum; re-entry needs ≈335 GEN);
  - 3 events → 1,008.024 GEN loss → 40,992.976 GEN, ban [E, E+2)
    (re-entry ≈1,007 GEN);
  - bucket cap (≥10 events) → 3,360.08 GEN (8% of self-stake).
- The ban blocks new selection, but transactions already seated before
  the ban can add strikes beyond 3; the only hard cap is the 1,000 bps
  bucket.
- Slash for epoch E enacts lazily inside `validatorPrime` at epoch E+2
  (at most 64 work items per prime). A window exists at E+2 where the
  ban has expired but the slash has not yet enacted if priming runs
  late in the epoch — monitoring `ePrimed` and slash events covers it.
- Live corroboration on 2026-12-11: two real validators
  (`0x0c1200dedb4b2663a9ff082effc7183ba652d261`,
  `0x74ba5d8a0dc03c48bc2dd102c716816d400adf7f`) sit in both the banned
  and quarantined lists with `untilEpochBanned = 4` and un-deducted
  stake — their epoch-2 slash is pending enactment at prime epoch 4,
  exactly as the model predicts. PRIMEWATCH's evidence snapshot records
  them.

## Exit (why monitoring beats reacting)

- `validatorExit(shares)` is owner-signed through the validator wallet
  and computed on *effective* shares. There is no cancel for a pending
  deposit: exiting before activation removes only the already-effective
  stake, and the pending deposit still prices at the next prime.
- Exit takes 1–2 epochs to leave selection (the validator remains
  selectable for the rest of the current epoch); exited stake is locked
  7 epochs and remains slashable for epochs already served.
- Re-entry is deposit + prime (+2 epochs); the remaining stake stays in
  the pool, so re-entry after a partial exit is cheap.
- There is no self-service selection pause: quarantine is imposed by the
  protocol/Foundation, not toggled by the operator. The only
  zero-transaction safeguard is *not being primed*, which is not fully
  in the operator's control — hence continuous monitoring of `ePrimed`,
  selectable-set membership, and `ValidatorPrime` events.

## Buffer arithmetic

Staying eligible after `n` events requires
`vStake × (1 − bucket_bps(n) × 0.8 / 10,000) ≥ 42,000`:

- survive 1 event: vStake ≥ 42,338.71 GEN;
- survive a 3-strike epoch: vStake ≥ 43,032.79 GEN.

A buffer also has a second-order effect operators should weigh: it
keeps the validator *in* selection after a first strike, so an offline
validator with a buffer can accumulate repeated slash epochs instead of
dropping below the minimum and self-extinguishing its exposure after
one 336 GEN event. PRIMEWATCH reports both the buffer math and the
selection consequence; the operating decision stays with the operator.

## Risk levels encoded by PRIMEWATCH

- **ALARM**: banned/quarantined in the current window; selectable while
  node reported offline; prime window open + threshold-crossing pending
  deposit + node offline.
- **WATCH**: prime window open (or opening next epoch) with a
  threshold-crossing deposit; selectable with unknown node status;
  buffer thinner than one event; slash/ban events in the scan window.
- **SAFE**: none of the above.

## Known limits

- Slash implementation at Clarke address
  `0x06Aa1ca3CfFDf648A4f4fA8a32DB0304E9D98F03` was not read line by
  line; slash logic is taken from the verified same-line v0.6
  deployment whose live Clarke parameters match (100 bps, 1,000 bps
  cap, delay 2, strikesMax 3, banPeriod 2), and the StakingValidators
  facet on Clarke itself is exact_match-verified.
- The exact epoch a partial exit leaves selection when exit and prime
  land in the same epoch (N+1 vs N+2) is not fully pinned; PRIMEWATCH
  does not depend on it.
- Governance can change slash parameters; they are explicit inputs
  (`SlashParams`) with the 2026-12-11 live values as defaults.
- Projected post-prime stake excludes rewards/fees accruing between
  snapshot and prime.
- Whether Foundation keepers run `prime-all` on Clarke was unconfirmed
  as of 2026-12-11; PRIMEWATCH treats third-party priming as possible
  regardless, which is the safe assumption for an offline validator.
