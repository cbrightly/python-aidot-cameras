"""NackTracker says what became of each loss it noticed (diagnostics).

Live, about 90% of the A001064's lost packets never reached the publisher
(python-aidot-cameras-ci run 47548089137). Whether the camera answers the
bridge's retransmission requests at all, and how fast when it does, decides
what can be done about it; these counters answer that per session.
"""

import random

from aidot_cameras.camera.protocol import NackTracker


def test_a_packet_that_was_only_reordered_is_not_a_retransmission():
    t = NackTracker(min_report_interval=1.0)
    t.observe(100, 0.0)
    assert t.observe(102, 0.0) == [101]  # asked at once: a report at t=0
    t.observe(101, 0.01)  # answered
    assert t.observe(104, 0.02) == []  # 103 missing, reports rate-limited
    t.observe(103, 0.03)  # arrives before anyone asked: reordering
    s = t.stats()
    assert (s["missed"], s["recovered_asked"], s["recovered_unasked"]) == (2, 1, 1)


def test_an_answered_request_is_timed_from_the_loss():
    t = NackTracker()
    t.observe(100, 0.0)
    asked = t.observe(102, 0.0)
    assert asked == [101]
    t.observe(101, 0.3)  # the retransmission, 0.3 s after the loss
    s = t.stats()
    assert (s["recovered_asked"], s["recovered_unasked"]) == (1, 0)
    assert s["recovered_asked_by_s"] == [0, 0, 1, 0, 0]


def test_a_loss_never_answered_is_abandoned_after_the_last_request():
    t = NackTracker(max_requests=3, retry_after=0.15, min_report_interval=0.0)
    t.observe(100, 0.0)
    now = 0.0
    seq = 102
    t.observe(seq, now)  # request 1 for 101
    for _ in range(6):
        now += 0.2
        seq += 1
        t.observe(seq, now)  # requests 2, 3, then given up
    s = t.stats()
    assert s["abandoned"] == 1 and s["recovered_asked"] == 0
    assert s["outstanding"] == 0


def test_every_loss_noticed_is_accounted_for():
    for case in range(1000):
        rng = random.Random(case)
        t = NackTracker(min_report_interval=0.0)
        start = rng.randrange(0x10000)
        now = 0.0
        seqs = [(start + i) & 0xFFFF for i in range(rng.randrange(10, 400))]
        stream = [s for s in seqs if rng.random() > 0.05]
        late = rng.sample(seqs, k=len(seqs) // 20)  # some arrive late
        for s in late:
            stream.insert(rng.randrange(len(stream) + 1), s)
        if rng.random() < 0.1:
            stream.insert(len(stream) // 2, (start + 30000) & 0xFFFF)  # a jump
        for s in stream:
            now += rng.uniform(0.0, 0.03)
            t.observe(s, now)
        st = t.stats()
        settled = (
            st["recovered_unasked"]
            + st["recovered_asked"]
            + st["abandoned"]
            + st["pruned"]
            + st["cleared"]
            + st["outstanding"]
        )
        assert settled == st["missed"], (case, st)
        assert sum(st["recovered_asked_by_s"]) == st["recovered_asked"], case


def test_the_session_reports_its_bridges_tracker():
    from types import SimpleNamespace

    from aidot_cameras.camera.sdes import SdesSession

    tracker = NackTracker()
    tracker.observe(1, 0.0)
    tracker.observe(3, 0.0)
    sess = SdesSession.__new__(SdesSession)
    sess._bridge_diag = SimpleNamespace(
        _nack_tracker=tracker, _nack_sent=4, _nack_seqs=9, _nack_late_drops=0
    )
    st = sess.nack_stats()
    assert st["missed"] == 1 and st["nack_sent"] == 4 and st["nack_seqs"] == 9
    assert SdesSession.__new__(SdesSession).nack_stats() == {}
