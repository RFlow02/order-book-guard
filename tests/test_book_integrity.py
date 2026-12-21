import math

import pytest

from book_integrity import (
    BookIntegrityError,
    BookSupervisor,
    BookValidity,
    FaultKind,
    RecoveryBreaker,
    RecoveryLimits,
    RecoveryPolicy,
    structure_reason,
)


def book(bids=((100.0, 1.0), (99.0, 2.0)), asks=((101.0, 1.0), (102.0, 2.0)), nonce=100):
    """A small order book: bids high to low, asks low to high, [price, quantity] per level."""
    return {'bids': [list(level) for level in bids], 'asks': [list(level) for level in asks], 'nonce': nonce}


def seeded_supervisor(nonce=100, **policies):
    """A supervisor whose book 'X' was seeded from a snapshot at `nonce` (state VALIDATING)."""
    supervisor = BookSupervisor(**policies)
    snapshot = book(nonce=nonce)
    supervisor.seeded('X', snapshot, snapshot)
    return supervisor


def make_active(supervisor):
    """Two contiguous deltas after the seed at 100: the book becomes ACTIVE at nonce 110."""
    assert supervisor.before_delta('X', 101, 105)
    supervisor.applied('X', book(nonce=105))
    assert supervisor.before_delta('X', 106, 110)
    supervisor.applied('X', book(nonce=110))


# --- book structure -------------------------------------------------------------------------------------------

def test_valid_book_has_no_problem():
    assert structure_reason(book()) is None


def test_crossed_book_is_rejected():
    assert structure_reason(book(bids=((101.0, 1.0),), asks=((101.0, 1.0),))) == 'CROSSED'
    assert structure_reason(book(bids=((102.0, 1.0),), asks=((101.0, 1.0),))) == 'CROSSED'


def test_unsorted_or_duplicate_levels_are_rejected():
    assert structure_reason(book(bids=((99.0, 1.0), (100.0, 1.0)))) == 'UNSORTED_OR_DUPLICATE_LEVEL'
    assert structure_reason(book(asks=((102.0, 1.0), (101.0, 1.0)))) == 'UNSORTED_OR_DUPLICATE_LEVEL'
    assert structure_reason(book(asks=((101.0, 1.0), (101.0, 2.0)))) == 'UNSORTED_OR_DUPLICATE_LEVEL'


@pytest.mark.parametrize('level', [(math.nan, 1.0), (math.inf, 1.0), (-100.0, 1.0), (100.0, 0.0), ('100', 1.0),
                                   (True, 1.0), (100.0,)])
def test_invalid_level_values_are_rejected(level):
    assert structure_reason(book(bids=(level,))) == 'NONFINITE_OR_NONPOSITIVE_LEVEL'


def test_empty_side_and_bad_nonce_are_rejected():
    assert structure_reason(book(bids=())) == 'EMPTY_BIDS'
    assert structure_reason(book(asks=())) == 'EMPTY_ASKS'
    assert structure_reason(book(nonce=-1)) == 'INVALID_NONCE'
    assert structure_reason(book(nonce=None)) == 'INVALID_NONCE'


# --- sequence of deltas ---------------------------------------------------------------------------------------

def test_book_becomes_active_after_two_valid_deltas():
    supervisor = seeded_supervisor()
    assert supervisor.books['X'].state is BookValidity.VALIDATING
    assert not supervisor.consumable('X')

    assert supervisor.before_delta('X', 101, 105)
    supervisor.applied('X', book(nonce=105))
    assert supervisor.books['X'].state is BookValidity.VALIDATING

    assert supervisor.before_delta('X', 106, 110)
    supervisor.applied('X', book(nonce=110))
    assert supervisor.books['X'].state is BookValidity.ACTIVE
    assert supervisor.consumable('X')


def test_stale_delta_right_after_the_seed_is_skipped():
    supervisor = seeded_supervisor()
    assert supervisor.before_delta('X', 90, 100) is False
    assert supervisor.books['X'].state is BookValidity.VALIDATING


def test_gap_in_the_sequence_stops_the_book():
    supervisor = seeded_supervisor()
    make_active(supervisor)

    with pytest.raises(BookIntegrityError) as error:
        supervisor.before_delta('X', 112, 115)  # 111 is missing
    assert error.value.kind is FaultKind.BOOK_GAP and error.value.reason == 'GAP'
    assert supervisor.books['X'].state is BookValidity.FAIL_STOP
    assert not supervisor.consumable('X')


def test_gap_at_the_first_delta_after_the_seed_is_detected():
    supervisor = seeded_supervisor()
    with pytest.raises(BookIntegrityError) as error:
        supervisor.before_delta('X', 105, 110)  # 101..104 are missing
    assert error.value.reason == 'GAP'


def test_overlapping_delta_stops_the_book():
    supervisor = seeded_supervisor()
    make_active(supervisor)

    with pytest.raises(BookIntegrityError) as error:
        supervisor.before_delta('X', 108, 115)  # 108..110 were already applied
    assert error.value.reason == 'OVERLAP'
    assert supervisor.books['X'].state is BookValidity.FAIL_STOP


# --- faults and policies --------------------------------------------------------------------------------------

def test_crossed_book_after_a_delta_is_fail_stop_by_default():
    supervisor = seeded_supervisor()
    make_active(supervisor)

    assert supervisor.before_delta('X', 111, 112)
    with pytest.raises(BookIntegrityError) as error:
        supervisor.applied('X', book(bids=((102.0, 1.0),), asks=((101.0, 1.0),), nonce=112))
    assert error.value.kind is FaultKind.BOOK_CROSSED
    assert supervisor.books['X'].state is BookValidity.FAIL_STOP
    assert supervisor.before_delta('X', 113, 114) is False  # a stopped book ignores further deltas


def test_reseed_policy_leaves_the_book_invalid_instead_of_fail_stop():
    supervisor = seeded_supervisor(book_policy=RecoveryPolicy.SYMBOL_INVALIDATE_RESEED)
    with pytest.raises(BookIntegrityError):
        supervisor.before_delta('X', 105, 110)
    assert supervisor.books['X'].state is BookValidity.INVALID

    supervisor.begin_reseed('X')
    assert supervisor.books['X'].state is BookValidity.RESEEDING
    assert supervisor.books['X'].recovery_attempts == 1


def test_seed_with_a_depth_other_than_2000_is_refused():
    supervisor = BookSupervisor()
    snapshot = book()
    with pytest.raises(BookIntegrityError) as error:
        supervisor.seeded('X', snapshot, snapshot, depth=500)
    assert error.value.kind is FaultKind.BOOTSTRAP and error.value.reason == 'WRONG_DEPTH'
    assert supervisor.books['X'].state is BookValidity.FAIL_STOP


# --- a stopped book stays stopped ------------------------------------------------------------------------------

def stopped_supervisor():
    """Book 'X' was ACTIVE at nonce 110, then a gap moved it to FAIL_STOP."""
    supervisor = seeded_supervisor()
    make_active(supervisor)
    with pytest.raises(BookIntegrityError):
        supervisor.before_delta('X', 112, 115)
    return supervisor


def test_valid_updates_cannot_revive_a_stopped_book():
    supervisor = stopped_supervisor()
    events = supervisor.event_count
    for nonce in (115, 120, 125):
        with pytest.raises(BookIntegrityError) as error:
            supervisor.applied('X', book(nonce=nonce))
        assert error.value.reason == 'APPLIED_WHILE_FAIL_STOP' and error.value.kind is FaultKind.BOOK_GAP
        assert supervisor.books['X'].state is BookValidity.FAIL_STOP
        assert not supervisor.consumable('X')
    assert supervisor.books['X'].nonce == 110          # the refused updates left no trace
    assert supervisor.event_count == events


def test_update_before_any_seed_is_refused():
    supervisor = BookSupervisor()
    with pytest.raises(BookIntegrityError) as error:
        supervisor.applied('X', book())
    assert error.value.reason == 'APPLIED_WHILE_BOOTSTRAPPING'
    assert supervisor.books['X'].state is BookValidity.BOOTSTRAPPING


def test_update_during_a_reseed_is_refused_until_the_new_seed():
    supervisor = seeded_supervisor(book_policy=RecoveryPolicy.SYMBOL_INVALIDATE_RESEED)
    make_active(supervisor)
    with pytest.raises(BookIntegrityError):
        supervisor.before_delta('X', 112, 115)
    for state in ('INVALID', 'RESEEDING'):
        with pytest.raises(BookIntegrityError) as error:
            supervisor.applied('X', book(nonce=115))
        assert error.value.reason == f'APPLIED_WHILE_{state}'
        if state == 'INVALID': supervisor.begin_reseed('X')

    snapshot = book(nonce=100)
    supervisor.seeded('X', snapshot, snapshot)
    make_active(supervisor)
    assert supervisor.consumable('X')


def test_update_not_checked_by_before_delta_stops_the_book():
    supervisor = seeded_supervisor()
    make_active(supervisor)
    with pytest.raises(BookIntegrityError) as error:
        supervisor.applied('X', book(nonce=115))
    assert error.value.reason == 'UNCHECKED_DELTA'
    assert supervisor.books['X'].state is BookValidity.FAIL_STOP


def test_same_checked_update_cannot_be_applied_twice():
    supervisor = seeded_supervisor()
    assert supervisor.before_delta('X', 101, 105)
    supervisor.applied('X', book(nonce=105))
    with pytest.raises(BookIntegrityError) as error:
        supervisor.applied('X', book(nonce=105))
    assert error.value.reason == 'UNCHECKED_DELTA'
    assert not supervisor.consumable('X')


def test_book_that_does_not_match_the_checked_range_stops():
    supervisor = seeded_supervisor()
    make_active(supervisor)
    assert supervisor.before_delta('X', 111, 115)
    with pytest.raises(BookIntegrityError) as error:
        supervisor.applied('X', book(nonce=114))
    assert error.value.reason == 'NONCE_MISMATCH'
    assert supervisor.books['X'].state is BookValidity.FAIL_STOP


# --- recovery attempt limit -----------------------------------------------------------------------------------

def test_recovery_attempts_are_limited_within_the_window():
    breaker = RecoveryBreaker(RecoveryLimits(max_attempts=2, window_seconds=600, backoff_seconds=1, backoff_multiplier=2))
    assert breaker.reserve(now=0) == 1    # first attempt, wait 1 s
    assert breaker.reserve(now=1) == 2    # second attempt, wait 2 s
    assert breaker.reserve(now=2) is None  # third attempt in the window: refused
    assert breaker.trips == 1


def test_recovery_attempt_is_allowed_again_after_the_window():
    breaker = RecoveryBreaker(RecoveryLimits(max_attempts=2, window_seconds=600))
    breaker.reserve(now=0)
    breaker.reserve(now=1)
    assert breaker.reserve(now=600) == 2  # the attempt at 0 left the window, the one at 1 has not
    assert breaker.total_attempts == 3


@pytest.mark.parametrize('kwargs', [dict(max_attempts=0), dict(window_seconds=0), dict(backoff_seconds=-1),
                                    dict(backoff_multiplier=0.5), dict(window_seconds=math.inf)])
def test_invalid_recovery_limits_are_refused(kwargs):
    with pytest.raises(ValueError):
        RecoveryLimits(**kwargs)
