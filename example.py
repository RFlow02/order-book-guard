"""Offline demo with made-up data: a valid book becomes ACTIVE, then a gap in the sequence stops it."""
from book_integrity import BookIntegrityError, BookSupervisor


def book(nonce, bid=100.0, ask=101.0):
    return {'bids': [[bid, 1.0], [bid - 1, 2.0]], 'asks': [[ask, 1.0], [ask + 1, 2.0]], 'nonce': nonce}


def main():
    supervisor = BookSupervisor()  # default policy: any fault stops the book (FAIL_STOP)
    supervisor.listeners.append(lambda e: print(f"  state {e['previous']} -> {e['state']}"
                                                + (f"  ({e['fault_kind']}: {e['reason']})" if e['reason'] else '')))

    print('1. Seed from a snapshot at nonce 100')
    snapshot = book(100)
    supervisor.seeded('DEMO', snapshot, snapshot)

    for head, tail in ((101, 105), (106, 110)):
        print(f'2. Delta {head}..{tail}')
        if supervisor.before_delta('DEMO', head, tail):
            supervisor.applied('DEMO', book(tail))
    print(f"   consumable: {supervisor.consumable('DEMO')}")

    print('3. Delta 112..115 (update 111 never arrived)')
    try:
        supervisor.before_delta('DEMO', 112, 115)
    except BookIntegrityError as error:
        print(f'   refused: {error}')
    print(f"   consumable: {supervisor.consumable('DEMO')}")

    print('4. Delta 116..120 after the stop')
    print(f"   accepted: {supervisor.before_delta('DEMO', 116, 120)}")


if __name__ == '__main__':
    main()
