"""Synchronous fail-closed validity; freshness remains owned by existing callers."""
from collections import Counter, deque
from dataclasses import dataclass, field
from enum import Enum
import math
import time


class BookValidity(str, Enum):
    BOOTSTRAPPING = 'BOOTSTRAPPING'
    VALIDATING = 'VALIDATING'
    ACTIVE = 'ACTIVE'
    INVALID = 'INVALID'
    RESEEDING = 'RESEEDING'
    FAIL_STOP = 'FAIL_STOP'


class FaultKind(str, Enum):
    TRANSPORT = 'TRANSPORT'
    BOOK_GAP = 'BOOK_GAP'
    BOOK_CROSSED = 'BOOK_CROSSED'
    BOOK_STRUCTURAL = 'BOOK_STRUCTURAL'
    BOOTSTRAP = 'BOOTSTRAP'
    EXPLICIT_INVALIDATION = 'EXPLICIT_INVALIDATION'


class RecoveryPolicy(str, Enum):
    FAIL_STOP = 'FAIL_STOP'
    SHARED_EXCHANGE_RESEED = 'SHARED_EXCHANGE_RESEED'
    SYMBOL_INVALIDATE_RESEED = 'SYMBOL_INVALIDATE_RESEED'


class BookIntegrityError(RuntimeError):
    def __init__(self, symbol, kind, reason):
        self.symbol, self.kind, self.reason = symbol, FaultKind(kind), reason
        super().__init__(f'{symbol}: {self.kind.value}: {reason}')


def structure_reason(book):
    for side in ('bids', 'asks'):
        levels = book.get(side, [])
        if not levels: return 'EMPTY_' + side.upper()
        previous = None
        for level in levels:
            if len(level) < 2 or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in level[:2]):
                return 'NONFINITE_OR_NONPOSITIVE_LEVEL'
            price = level[0]
            if previous is not None and (price >= previous if side == 'bids' else price <= previous):
                return 'UNSORTED_OR_DUPLICATE_LEVEL'
            previous = price
    if book['bids'][0][0] >= book['asks'][0][0]: return 'CROSSED'
    if type(book.get('nonce')) is not int or book['nonce'] < 0: return 'INVALID_NONCE'
    return None


@dataclass
class BookStatus:
    symbol: str
    state: BookValidity = BookValidity.BOOTSTRAPPING
    fault_kind: FaultKind | None = None
    book_lineage_id: int = 0
    transport_generation: int = 0
    book_source: str = 'ccxt_mexc_toversion_deep_v1'
    bootstrap_depth: int = 2000
    nonce: int | None = None
    last_valid_monotonic_ns: int | None = None
    invalidation_reason: str | None = None
    transition_monotonic_ns: int = field(default_factory=time.monotonic_ns)
    recovery_attempts: int = 0
    seed_object_id: int | None = None
    post_seed_push_count: int = 0
    pending_tail: int | None = None  # last sequence number of the delta accepted by before_delta(), until applied


@dataclass(frozen=True)
class RecoveryLimits:
    max_attempts: int = 2
    window_seconds: float = 600
    backoff_seconds: float = 1
    backoff_multiplier: float = 2

    def __post_init__(self):
        if type(self.max_attempts) is not int or self.max_attempts < 1: raise ValueError('positive max_attempts required')
        for value in (self.window_seconds, self.backoff_seconds, self.backoff_multiplier):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0: raise ValueError('positive finite recovery limits required')
        if self.backoff_multiplier < 1: raise ValueError('backoff multiplier must be >=1')


class RecoveryBreaker:
    def __init__(self, limits=RecoveryLimits()):
        self.limits = limits
        self.attempts = deque()
        self.total_attempts = 0
        self.trips = 0

    def reserve(self, now):
        while self.attempts and now - self.attempts[0] >= self.limits.window_seconds: self.attempts.popleft()
        if len(self.attempts) >= self.limits.max_attempts:
            self.trips += 1
            return None
        delay = self.limits.backoff_seconds * self.limits.backoff_multiplier ** len(self.attempts)
        self.attempts.append(now); self.total_attempts += 1
        return delay


class BookSupervisor:
    def __init__(self, *, book_policy=RecoveryPolicy.FAIL_STOP, transport_policy=RecoveryPolicy.FAIL_STOP):
        self.book_policy, self.transport_policy = RecoveryPolicy(book_policy), RecoveryPolicy(transport_policy)
        if self.book_policy not in (RecoveryPolicy.FAIL_STOP, RecoveryPolicy.SYMBOL_INVALIDATE_RESEED): raise ValueError('book-local policy required')
        if self.transport_policy not in (RecoveryPolicy.FAIL_STOP, RecoveryPolicy.SHARED_EXCHANGE_RESEED): raise ValueError('shared transport policy required')
        self.books, self.raw_states = {}, {}
        self.events = deque(maxlen=2000)
        self.listeners = []
        self.event_count = 0
        self.current_client = None
        self.transport_generation = 0
        self.transport_healthy = True
        self.native_counts = Counter()
        self.quarantined_pushes = Counter()

    def register(self, symbol, raw_state=None):
        if symbol not in self.books: self.books[symbol] = BookStatus(symbol, transport_generation=self.transport_generation)
        if raw_state is not None:
            self.raw_states[symbol] = raw_state
            raw_state['_book_status'] = self.books[symbol]
        return self.books[symbol]

    def transition(self, symbol, state, *, reason=None, kind=None):
        status = self.register(symbol)
        previous = status.state
        status.state = BookValidity(state)
        status.transition_monotonic_ns = time.monotonic_ns()
        if kind is not None: status.fault_kind = FaultKind(kind)
        if reason is not None: status.invalidation_reason = reason
        event = dict(symbol=symbol, previous=previous.value, state=status.state.value,
            monotonic_ns=status.transition_monotonic_ns, fault_kind=status.fault_kind.value if status.fault_kind else None,
            reason=reason, book_lineage_id=status.book_lineage_id, transport_generation=status.transport_generation,
            nonce=status.nonce, recovery_attempts=status.recovery_attempts,
            channels=['ticker', 'trades', 'depth'] if status.fault_kind is FaultKind.TRANSPORT else ['depth'])
        self.event_count += 1; self.events.append(event)
        for listener in tuple(self.listeners): listener(event)
        return event

    def attach_transport(self, client):
        if client is self.current_client: return
        if self.current_client is not None and any(s.state is BookValidity.ACTIVE for s in self.books.values()):
            self.invalidate(None, FaultKind.TRANSPORT, 'UNAUTHORITATIVE_TRANSPORT_REPLACEMENT')
        self.current_client = client
        self.transport_generation += 1
        for status in self.books.values(): status.transport_generation = self.transport_generation

    def invalidate(self, symbol, kind, reason):
        kind = FaultKind(kind)
        affected = list(self.books) if kind is FaultKind.TRANSPORT else [symbol]
        if kind is FaultKind.TRANSPORT: self.transport_healthy = False
        for item in affected:
            status = self.register(item)
            if status.state in (BookValidity.INVALID, BookValidity.FAIL_STOP) and status.fault_kind is kind: continue
            raw = self.raw_states.get(item)
            if raw is not None:
                raw.update(bid_depth=None, ask_depth=None, depth_timestamp_ms=None, depth_received_ms=None)
                if kind is FaultKind.TRANSPORT:
                    raw.update(best_bid=None, best_ask=None, bid_quantity=None, ask_quantity=None,
                        ticker_received_ms=None, trade_received_ms=None, flow_updated_ms=None)
            self.transition(item, BookValidity.INVALID, reason=reason, kind=kind)
            policy = self.transport_policy if kind is FaultKind.TRANSPORT else self.book_policy
            if policy is RecoveryPolicy.FAIL_STOP: self.transition(item, BookValidity.FAIL_STOP, reason=reason, kind=kind)
        return affected

    def begin_reseed(self, symbol):
        status = self.register(symbol)
        status.recovery_attempts += 1
        status.post_seed_push_count = 0
        status.pending_tail = None
        self.transition(symbol, BookValidity.RESEEDING)

    def seeded(self, symbol, snapshot, book, depth=2000):
        status = self.register(symbol)
        if status.state not in (BookValidity.BOOTSTRAPPING, BookValidity.RESEEDING): raise BookIntegrityError(symbol, FaultKind.BOOTSTRAP, 'UNEXPECTED_SEED')
        reason = structure_reason(snapshot)
        if reason or depth != 2000: self.fail(symbol, FaultKind.BOOTSTRAP, reason or 'WRONG_DEPTH')
        status.book_lineage_id += 1
        status.nonce = snapshot['nonce']
        status.seed_object_id = id(book)
        status.post_seed_push_count = 0
        status.pending_tail = None
        self.transition(symbol, BookValidity.VALIDATING)

    def fail(self, symbol, kind, reason):
        self.invalidate(symbol, kind, reason)
        raise BookIntegrityError(symbol, kind, reason)

    def before_delta(self, symbol, head, tail):
        status = self.register(symbol)
        if status.state not in (BookValidity.VALIDATING, BookValidity.ACTIVE): return False
        previous = status.nonce
        if type(head) is not int or type(tail) is not int or head < 0 or tail < head:
            classification = 'UNKNOWN'
        elif status.post_seed_push_count == 0:
            if tail <= previous: return False  # stale buffered ranges at the seed only
            classification = 'FIRST_OBSERVATION' if head <= previous + 1 else 'GAP'
        elif tail < previous: classification = 'BACKWARDS'
        elif head <= previous: classification = 'OVERLAP'
        elif head > previous + 1: classification = 'GAP'
        else: classification = 'CONTIGUOUS'
        self.native_counts[(symbol, classification)] += 1
        if classification not in ('FIRST_OBSERVATION', 'CONTIGUOUS'):
            self.fail(symbol, FaultKind.BOOK_GAP, classification)
        status.pending_tail = tail
        return True

    def applied(self, symbol, book):
        status = self.register(symbol)
        if status.state not in (BookValidity.VALIDATING, BookValidity.ACTIVE):
            # A stopped or unseeded book is never revived by an update: only a new seed can do that.
            raise BookIntegrityError(symbol, status.fault_kind or FaultKind.BOOTSTRAP, f'APPLIED_WHILE_{status.state.value}')
        reason = structure_reason(book)
        if reason: self.fail(symbol, FaultKind.BOOK_CROSSED if reason == 'CROSSED' else FaultKind.BOOK_STRUCTURAL, reason)
        if status.pending_tail is None: self.fail(symbol, FaultKind.BOOK_GAP, 'UNCHECKED_DELTA')
        if book['nonce'] != status.pending_tail: self.fail(symbol, FaultKind.BOOK_GAP, 'NONCE_MISMATCH')
        status.pending_tail = None
        status.nonce = book['nonce']; status.post_seed_push_count += 1
        if status.post_seed_push_count >= 2:
            status.last_valid_monotonic_ns = time.monotonic_ns()
            status.invalidation_reason = None
            if status.state is not BookValidity.ACTIVE: self.transition(symbol, BookValidity.ACTIVE)

    def consumable(self, symbol):
        return self.register(symbol).state is BookValidity.ACTIVE


def raw_book_consumable(raw_state):
    status = raw_state.get('_book_status')
    return status is None or status.state is BookValidity.ACTIVE
