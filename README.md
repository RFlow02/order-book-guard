# order-book-guard

A small, dependency-free Python module that decides whether a locally maintained order book can be trusted.

## Problem

A trading program usually builds its order book from a snapshot plus a stream of incremental updates, each carrying a
sequence number. If one update is lost, duplicated or applied out of order, the local book silently drifts away from
the exchange's, and every decision based on it is wrong. The program needs a strict rule for when the book is usable
and what happens when it is not.

## What it does

`book_integrity.py` (standard library only) provides:

- `structure_reason(book)`: checks one book. Both sides non-empty, prices and quantities finite and positive, bids
  strictly descending, asks strictly ascending, best bid below best ask, a non-negative integer `nonce`. It returns
  `None` or the reason, such as `CROSSED` or `UNSORTED_OR_DUPLICATE_LEVEL`.
- `BookSupervisor`: a state machine per symbol: `BOOTSTRAPPING -> VALIDATING -> ACTIVE`, and `INVALID`, `RESEEDING`,
  `FAIL_STOP` on faults.
  - `seeded()` accepts a snapshot; `before_delta(head, tail)` classifies the next update range against the last
    sequence number (contiguous, gap, overlap, backwards); `applied()` re-checks the book after the update and
    requires its `nonce` to match the range `before_delta()` accepted.
  - The book becomes `ACTIVE` after two valid updates following the snapshot. Any gap, overlap or invalid book raises
    `BookIntegrityError` and, under the default policy, moves the book to `FAIL_STOP`.
  - A stopped book stays stopped: `applied()` refuses any update unless the book is `VALIDATING` or `ACTIVE`, and an
    update that skipped `before_delta()` stops the book. Only an explicit `begin_reseed()` followed by a new snapshot
    through `seeded()` can bring it back.
  - Every state change is recorded as an event and passed to listeners.
- `RecoveryBreaker`: limits recovery attempts within a time window, with exponential backoff.

## Try it

Requires Python 3.10 or later.

```bash
python -m pip install -r requirements.txt
python -m pytest
python example.py
```

`example.py` uses made-up data and no network: a book becomes `ACTIVE`, then a missing update stops it.

## Limits

- It checks consistency, not freshness: a book that stops receiving updates stays `ACTIVE`. Staleness must be checked
  by the caller.
- Some details come from the exchange it was written for: `seeded()` refuses any snapshot depth other than 2000, the
  default `book_source` names a specific ccxt/MEXC feed, and `invalidate()` clears fields of the original project's
  market-state dictionary.
- `raw_book_consumable()` returns `True` for a state the supervisor never registered, so register every state first.
- The supervisor counts reseeds but does not enforce `RecoveryBreaker`; the caller must use the breaker.
- After a transport fault `transport_healthy` stays `False` until the caller resets it.

## Background

Extracted from a personal research project on crypto trading. That project ran on public market data in paper
trading only and never traded real money. It was developed with heavy AI assistance. This module makes no claim about
trading performance; it only checks order-book consistency.
