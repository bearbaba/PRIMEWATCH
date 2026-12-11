# PRIMEWATCH — Clarke Staking & Priming Risk Monitor

Read-only risk monitor for GenLayer Clarke testnet validators. PRIMEWATCH
reads the Staking contract through public JSON-RPC, derives each
validator's priming and slashing exposure from the verified Clarke staking
mechanics, and emits a reproducible JSON snapshot plus a Markdown report
with **SAFE / WATCH / ALARM** verdicts.

## Why this exists

On Clarke, `validatorPrime` is permissionless — anyone may prime any
validator — and a prime recorded in epoch N serves selection in epoch
N+1. A validator whose node is offline (maintenance, migration, waiting
for infrastructure) can therefore be primed into the selection set by a
third party, including a network-wide `prime-all` run, which applies no
filtering by stake, ban state, or priming need. Once selectable while
offline, the validator accrues idleness strikes:

- each event adds **100 bps** to an epoch slash bucket capped at
  **1,000 bps**;
- the self-stake bears **80% of the rate** (0.8% per event — 336 GEN on
  a 42,001 GEN stake), delegated stake bears 20%, and with zero delegated
  stake the delegated share is simply zero (it does not shift to self);
- **3 strikes** trigger a quarantine ban **[E, E+2)**;
- the slash for epoch E enacts at prime epoch **E+2**;
- partial exit cannot cancel a pending deposit and takes 1–2 epochs to
  leave selection, with exited stake locked 7 epochs.

The SDK/CLI `needsPriming` flag (`ePrimed < epoch − 1`) reads **false**
during the decisive epoch — e.g. a deposit made in epoch 2 is already
priceable by a prime in epoch 3 (selection epoch 4), while the flag
still says no priming is needed. Operators who watch only that flag see
the risk one epoch too late. PRIMEWATCH computes the real prime window,
the stake a prime would price, and the exact GEN exposure per strike
scenario, so the risk is visible *before* it becomes a slash.

## What it reads

All reads are public and keyless against
`https://rpc.testnet-chain.genlayer.com/` (chain 4221):

- Staking address resolved live through the AddressManager
  (`getAddress("Staking")`), as the protocol itself resolves it;
- `epoch()`, `validatorMinStake()`, `epochMinDuration()`,
  `canAdvance()`, `epochEven()`/`epochOdd()` (epoch start + countdown);
- `selectableValidators()`, `validatorsJoinedCount()`,
  `getAllBannedValidators`, `getAllQuarantinedValidators`;
- per validator: `validatorView` (eBanned, ePrimed, vStake, dStake,
  vDeposit, vWithdrawal), pending deposits/withdrawals,
  `isValidatorBanned`;
- `eth_getLogs` over a configurable window for `ValidatorPrime`,
  `ValidatorSlash`, `ValidatorBannedIdleness`, `ValidatorQuarantined`,
  `ValidatorDeposit`, `ValidatorExit`, `EpochAdvance`.

Requests are batched and paced with backoff, because the public endpoint
is rate-limited; a full 5-validator snapshot with a 2,000-block event
scan takes a handful of HTTP requests.

## What it computes

Per validator:

- prime record's selection epoch (`ePrimed + 1`), whether the **prime
  window is open now**, and the SDK flag for contrast;
- projected stake after a prime (vStake + pending deposit − pending
  withdrawal) and whether it **crosses the minimum stake on prime**;
- slash exposure table for 1 / 3 / 10 events: bucket bps, self and
  delegated GEN loss, post-slash stake, eligibility, re-entry GEN
  needed, ban trigger;
- buffer needed to survive 1 event and a full 3-strike epoch;
- risk level with reasons:
  - **ALARM** — banned/quarantined now; selectable while the operator
    reports the node offline; or a prime now would price a pending
    deposit into selection for an offline node;
  - **WATCH** — prime window open (or opening next epoch) with a
    threshold-crossing deposit; selectable with unknown node status;
    buffer thinner than one event; slash/ban events in the scan window;
  - **SAFE** — none of the above.

Between two snapshots it diffs alert conditions: `ePrimed` advanced,
vStake crossed the minimum, entered the selectable set, became banned,
new `ValidatorPrime` events.

## Usage

```bash
pip install -r requirements.txt

# Snapshot + report (node status is operator-supplied input)
python primewatch.py snapshot \
  --validators 0xfd24f8a2374ee17c771ab5cbadbcf03776bd1f04 \
  --scan-blocks 2000 \
  --node-status 0xfd24f8a2374ee17c771ab5cbadbcf03776bd1f04=offline \
  --out data/snapshot.json --report-out data/report.md

# Re-render a report from a saved snapshot (optionally diff vs previous)
python primewatch.py report --in data/snapshot.json \
  --prev data/snapshot-prev.json --out data/report.md

# Offline slash-exposure calculator (no network)
python primewatch.py risk --stake 42001 --dstake 0
```

Exit codes: `0` all SAFE, `1` any WATCH, `2` any ALARM or RPC failure —
suitable for cron/systemd alerting.

## Live evidence

`data/snapshot-2026-12-11.json` and `data/report-2026-12-11.md` record a
live run against Clarke on 2026-12-11 covering the Gaucon validator
(pending 42,000 GEN deposit, node not yet live), three selectable
validators, and one currently banned validator, with a 2,000-block event
scan. `docs/EVIDENCE.md` walks through the numbers and how to re-check
them. A static snapshot page is published from `docs/`.

## How this differs from sibling validator tools

- **CLARKEGUARD** preflights node identity/configuration before start;
  PRIMEWATCH watches *staking state over time* — priming, selection
  membership, bans and slash exposure.
- **FINALITYWATCH** measures base-chain finality lag and block stalls;
  PRIMEWATCH measures *economic* risk in the staking contract, a
  different data plane (contract state + staking events, not headers).
- **GASPROOF** tests fee-distribution behavior in contracts;
  **FAULTFORGE** adversarially tests contract failure classes. Neither
  monitors live validator staking risk.

## Scope and honesty notes

- Read-only: no keys, no transactions, no signing. Node status
  (online/offline) is operator-supplied input, never inferred from chain
  data.
- Slash parameters (100 bps/event, 1,000 bps cap, 80/20 pool split,
  3 strikes, 2-epoch ban and enact delay) are the live Clarke values
  verified 2026-12-11 from source and live reads; governance can change
  them, so they are explicit inputs in `SlashParams`, documented in
  `docs/RISK-MODEL.md`.
- Projected post-prime stake excludes rewards and fee accrual between
  snapshot and prime; treat it as the deposit/withdrawal component.
- Epoch countdown uses the minimum epoch duration; epochs may run
  longer (`canAdvance` is reported alongside).

## Tests

51 unit tests (Keccak vectors, slash math, epoch logic, ABI/event
decoding, risk levels, alert diffing, fake-transport snapshot, report
rendering) run in CI on Ubuntu+Windows × Python 3.11/3.12:

```bash
python -m unittest discover -s tests -v
```

## License

MIT — see `LICENSE`.
