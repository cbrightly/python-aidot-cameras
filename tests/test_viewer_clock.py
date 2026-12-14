"""What a keepalive knows about its viewers, kept in one place.

Both serve loops carried the same six values under different names and
updated them in step by hand. ``_ViewerClock`` holds them once. These tests
pin each transition, and then replay random histories through the clock and
through the loops' earlier hand-written updates to show the two never part.
"""

from __future__ import annotations

import random

from aidot_cameras.camera.protocol import _no_viewer_carries, _ViewerClock


def test_a_keepalive_starts_with_no_viewer_and_the_window_at_its_start():
    c = _ViewerClock.starting(100.0)
    assert c.last_known_viewer == 100.0
    assert c.window_from == 100.0
    assert c.ever_viewed is False
    assert c.viewer_seen is False
    assert c.absent_since is None
    assert c.media_at_end == 0.0


def test_a_viewer_seen_while_serving_restarts_everything():
    c = _ViewerClock.starting(100.0)
    c.saw_no_viewer(110.0)
    c.saw_viewer(120.0)
    assert c.last_known_viewer == 120.0
    assert c.window_from == 120.0
    assert c.ever_viewed is True
    assert c.viewer_seen is True
    assert c.absent_since is None


def test_a_viewer_found_during_a_busy_refusal_leaves_the_window_alone():
    """No session is being served, so its window and grace are not touched."""
    c = _ViewerClock.starting(100.0)
    c.saw_no_viewer(110.0)
    c.saw_viewer_while_refused(130.0)
    assert c.last_known_viewer == 130.0
    assert c.ever_viewed is True
    assert c.window_from == 100.0
    assert c.viewer_seen is False
    assert c.absent_since == 110.0


def test_only_the_first_no_viewer_answer_since_a_viewer_is_kept():
    c = _ViewerClock.starting(100.0)
    c.saw_no_viewer(110.0)
    c.saw_no_viewer(115.0)
    assert c.absent_since == 110.0
    c.saw_viewer(120.0)
    c.saw_no_viewer(125.0)
    assert c.absent_since == 125.0


def test_an_absence_seen_while_media_flowed_carries_into_the_reopen():
    c = _ViewerClock.starting(100.0)
    c.saw_viewer(105.0)
    c.saw_no_viewer(110.0)
    c.session_ended(120.0)
    assert c.carries() is True
    c.grace_restarts()
    c.window_restarts(130.0)
    assert c.window_from == 105.0
    assert c.viewer_seen is True


def test_an_absence_first_seen_after_the_media_stopped_restarts_at_the_reopen():
    """The viewer may have dropped because the stream did."""
    c = _ViewerClock.starting(100.0)
    c.saw_viewer(105.0)
    c.session_ended(108.0)
    c.saw_no_viewer(110.0)
    assert c.carries() is False
    c.grace_restarts()
    c.window_restarts(130.0)
    assert c.window_from == 130.0
    assert c.viewer_seen is False


def test_a_reopen_never_moves_the_last_known_viewer():
    c = _ViewerClock.starting(100.0)
    c.saw_viewer(105.0)
    c.session_ended(106.0)
    c.grace_restarts()
    c.window_restarts(130.0)
    assert c.last_known_viewer == 105.0
    assert c.ever_viewed is True


# --------------------------------------------------------------------------- #
# The same histories through the loops' earlier updates
# --------------------------------------------------------------------------- #


class _ByHand:
    """The six values as each serve loop kept them before, statement for
    statement (the DTLS loop's names; the SDES loop's ``_last_consumer`` is
    ``no_viewer_from`` here)."""

    def __init__(self, now: float) -> None:
        self.last_known_viewer = now
        self.ever_viewed = False
        self.no_viewer_from = self.last_known_viewer
        self.absent_since = None
        self.media_at_end = 0.0
        self.viewer_seen = False

    def saw_viewer(self, now: float) -> None:
        self.no_viewer_from = now
        self.absent_since = None
        self.viewer_seen = True
        self.last_known_viewer = now
        self.ever_viewed = True

    def saw_viewer_while_refused(self, now: float) -> None:
        self.last_known_viewer = now
        self.ever_viewed = True

    def saw_no_viewer(self, now: float) -> None:
        if self.absent_since is None:
            self.absent_since = now

    def grace_restarts(self) -> None:
        if not _no_viewer_carries(self.absent_since, self.media_at_end):
            self.viewer_seen = False

    def window_restarts(self, now: float) -> None:
        if not _no_viewer_carries(self.absent_since, self.media_at_end):
            self.no_viewer_from = now

    def session_ended(self, last_media: float) -> None:
        self.media_at_end = last_media

    def values(self):
        return (
            self.last_known_viewer,
            self.no_viewer_from,
            self.ever_viewed,
            self.viewer_seen,
            self.absent_since,
            self.media_at_end,
        )


def _values(c: _ViewerClock):
    return (
        c.last_known_viewer,
        c.window_from,
        c.ever_viewed,
        c.viewer_seen,
        c.absent_since,
        c.media_at_end,
    )


def test_random_histories_match_the_hand_written_updates():
    rng = random.Random(20261214)
    steps = (
        "saw_viewer",
        "saw_viewer_while_refused",
        "saw_no_viewer",
        "saw_no_viewer",
        "grace_restarts",
        "window_restarts",
        "session_ended",
    )
    for _ in range(300):
        now = rng.uniform(0.0, 1000.0)
        clock, by_hand = _ViewerClock.starting(now), _ByHand(now)
        for _ in range(60):
            now += rng.choice((0.0, 0.5, 0.5, 5.0, 40.0))
            step = rng.choice(steps)
            if step == "grace_restarts":
                clock.grace_restarts()
                by_hand.grace_restarts()
            elif step == "session_ended":
                # The last media is at or before now, sometimes long before.
                at = now - rng.choice((0.0, 0.2, 30.0))
                clock.session_ended(at)
                by_hand.session_ended(at)
            else:
                getattr(clock, step)(now)
                getattr(by_hand, step)(now)
            assert _values(clock) == by_hand.values(), step
