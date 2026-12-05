"""Properties of RtpReorderBuffer, over thousands of seeded random cases.

The buffer sits between the camera and every viewer on the SDES direct
publish path, and its counters are what the `publish ended` line reports as
`duplicate`, `late` and `lost`. Example tests pin single scenarios; these
check the invariants across random reorderings, losses, duplicates and the
16-bit wrap. Seeded, so any failure reproduces from the case number in its
message.
"""

import random

from aidot_cameras.camera.rtsp_publish import RtpReorderBuffer

CASES = 2000


def _unwrap(seqs, start):
    """16-bit sequence numbers -> monotonic ints, anchored at ``start``."""
    out, last = [], start
    for s in seqs:
        d = (s - last) & 0xFFFF
        if d >= 0x8000:
            d -= 0x10000
        last += d
        out.append(last)
    return out


def _run(packets, buf, *, expire_at=None):
    """Push (seq, arrival) packets; items are the seqs. Optionally expire."""
    out = []
    for seq, arrival in packets:
        out += buf.push(seq, seq, arrival)
    if expire_at is not None:
        out += buf.expire(expire_at)
    return out


def _case(rng):
    start = rng.randrange(0x10000)  # anywhere, so many cases cross the wrap
    n = rng.randrange(1, 200)
    return start, [(start + i) & 0xFFFF for i in range(n)]


def test_a_reordering_inside_the_window_comes_out_whole_and_in_order():
    for case in range(CASES):
        rng = random.Random(case)
        start, seqs = _case(rng)
        # Bounded displacement, as NACK retransmits and network reordering
        # produce: each packet moves at most `span` places.
        span = rng.randrange(1, 30)
        keyed = sorted(range(len(seqs)), key=lambda i: i + rng.uniform(0, span))
        packets = [(seqs[i], 0.001 * k) for k, i in enumerate(keyed)]
        # The first arrival anchors the expected sequence; a packet before it
        # that arrives later is late by definition, so start from the first.
        first = packets[0][0]
        buf = RtpReorderBuffer()
        out = _run(packets, buf)
        expected = [s for s in seqs if ((s - first) & 0xFFFF) < 0x8000]
        late = len(seqs) - len(expected)
        assert out == expected, f"case {case}"
        assert (buf.skipped, buf.late, buf.duplicate, buf.resyncs) == (
            0,
            late,
            0,
            0,
        ), f"case {case}"


def test_nothing_is_emitted_twice_and_everything_is_accounted_for():
    """Every push is emitted, held, or counted - as exactly one of the two.

    With no gap given up on (no expiry, fewer packets than ``max_packets``),
    the buffer releases a contiguous run from the first packet it saw. So a
    packet numbered before that first one can never be released and is
    ``late`` every time it comes; a second copy of one at or after it is a
    ``duplicate``, whether the first copy was already released or is held.
    """
    resync_free = 0
    for case in range(CASES):
        rng = random.Random(10_000 + case)
        start, seqs = _case(rng)
        pushed = list(seqs)
        pushed += rng.sample(seqs, k=rng.randrange(0, len(seqs) + 1))  # dups
        rng.shuffle(pushed)
        # Keep the shuffle inside the reset span so this tests reordering,
        # not resynchronisation (covered by the example tests).
        buf = RtpReorderBuffer(max_delay_s=1e9)
        out = []
        for k, s in enumerate(pushed):
            out += buf.push(s, s, 0.001 * k)
        held = len(buf._held)
        assert set(out) <= set(seqs), f"case {case}"
        if buf.resyncs:
            continue
        resync_free += 1
        first = pushed[0]
        ahead = [s for s in pushed if RtpReorderBuffer._delta(s, first) >= 0]
        assert len(out) == len(set(out)), f"case {case}: emitted twice"
        assert buf.skipped == 0, f"case {case}"
        assert buf.late == len(pushed) - len(ahead), f"case {case}"
        assert buf.duplicate == len(ahead) - len(set(ahead)), f"case {case}"
        assert len(out) + held == len(set(ahead)), f"case {case}"
        assert len(out) + held + buf.late + buf.duplicate == len(pushed), f"case {case}"
    # A run of `late_run_resync` packets behind the release point resyncs (see
    # below); most cases must still get here or the property says little.
    assert resync_free > CASES * 0.9, resync_free


def test_only_a_late_run_resync_re_emits_a_published_packet():
    """By design: `late_run_resync` consecutive packets behind the release
    point (late or duplicate alike) are taken for a new sender that kept its
    SSRC, so the buffer resyncs and emits the packet in hand - even when it is
    the same sender re-sending one already published. Found by the case above
    (seed 10057); pinned here so a change to that trade-off is a decision, not
    an accident.
    """
    buf = RtpReorderBuffer(late_run_resync=3)
    out = []
    for i, s in enumerate([100, 101, 102, 103]):
        out += buf.push(s, s, 0.001 * i)
    for i, s in enumerate([101, 102, 103]):  # three re-sends in a row
        out += buf.push(s, s, 1.0 + 0.001 * i)
    # All three are counted as duplicates, and the third, which triggers the
    # resync, is also emitted: the one packet both counted and published.
    assert (buf.duplicate, buf.late, buf.resyncs) == (3, 0, 1)
    assert out == [100, 101, 102, 103, 103]


def test_output_is_ascending_across_the_wrap():
    for case in range(CASES):
        rng = random.Random(20_000 + case)
        start, seqs = _case(rng)
        packets = [(s, 0.001 * k) for k, s in enumerate(seqs)]
        for _ in range(rng.randrange(0, 10)):  # a few local swaps
            i = rng.randrange(len(packets))
            j = min(len(packets) - 1, i + rng.randrange(1, 5))
            packets[i], packets[j] = packets[j], packets[i]
        buf = RtpReorderBuffer()
        out = _run(packets, buf, expire_at=1e9)
        if buf.resyncs == 0:
            u = _unwrap(out, packets[0][0])
            assert u == sorted(u) and len(set(u)) == len(u), f"case {case}"


def test_skipped_counts_exactly_the_packets_that_never_came():
    """What the SDES health line reports as `lost`."""
    for case in range(CASES):
        rng = random.Random(30_000 + case)
        start, seqs = _case(rng)
        if len(seqs) < 3:
            continue
        # Keep the first and last; drop a random set in between.
        middle = seqs[1:-1]
        dropped = set(rng.sample(middle, k=rng.randrange(0, len(middle) + 1)))
        sent = [s for s in seqs if s not in dropped]
        buf = RtpReorderBuffer(max_delay_s=0.5)
        out = []
        t = 0.0
        for s in sent:
            t += 0.01
            out += buf.push(s, s, t)
            out += buf.expire(t)
        out += buf.expire(t + 10.0)  # let every remaining gap time out
        assert out == sent, f"case {case}"
        assert buf.skipped == len(dropped), f"case {case}"
        assert buf._held == {}, f"case {case}"
