"""The log line that says which SRTP key our RTCP to a camera went out under.

SRTP keys are per direction, and only our own offer key is one the camera can
check what we send against. The line names the key that was used and where it
came from, and whether the camera's answer had a different one at all
(``differ=yes``).
"""

from aidot_cameras.camera.sdes_open import _srtp_tx_key_note

OFFER = "b3VyLW93bi1vZmZlci1rZXktMDAwMDAwMDA="
ANSWER = "Y2FtZXJhLWFuc3dlci1rZXktMDAwMDAwMDA="


def test_it_names_the_sender():
    """The line is useless if it does not say whose key it is."""
    note = _srtp_tx_key_note("PLI", OFFER, OFFER, ANSWER)

    assert "sender=PLI" in note


def test_it_says_the_key_came_from_our_offer():
    assert "used=offer" in _srtp_tx_key_note("PLI", OFFER, OFFER, ANSWER)


def test_it_says_the_key_came_from_the_cameras_answer():
    assert "used=answer" in _srtp_tx_key_note("REMB", ANSWER, OFFER, ANSWER)


def test_it_flags_that_the_two_candidates_differ():
    """`differ=yes` is the case where only one of the two keys is right."""
    assert "differ=yes" in _srtp_tx_key_note("REMB", ANSWER, OFFER, ANSWER)


def test_it_flags_that_the_candidates_are_the_same_key():
    """A camera that echoes our key makes the choice of no consequence."""
    assert "differ=no" in _srtp_tx_key_note("REMB", OFFER, OFFER, OFFER)


def test_an_absent_answer_key_is_not_a_disagreement():
    """No answer key at all means ours was used; nothing to compare."""
    note = _srtp_tx_key_note("REMB", OFFER, OFFER, "")

    assert "differ=no" in note
    assert "answer=none" in note


def test_it_leaks_no_fragment_of_any_key():
    """The note reaches home-assistant.log, and users paste that into issues.

    An SDES inline key is base64 of a 30-byte master key + salt. A leading
    fragment of it is not a nickname, it is key material with the search space
    reduced by however many characters were printed - so the note must carry no
    run of any key long enough to be worth having.
    """
    note = _srtp_tx_key_note("REMB", ANSWER, OFFER, ANSWER)

    for name, key in (("offer", OFFER), ("answer", ANSWER)):
        for start in range(len(key) - 5):
            run = key[start : start + 6]
            assert run not in note, f"{name} key fragment {run!r} leaked: {note}"


def test_it_does_not_print_the_key_prefix():
    """The specific regression: an 8-char prefix is ~48 bits of key material."""
    note = _srtp_tx_key_note("PLI", OFFER, OFFER, ANSWER)

    assert OFFER[:8] not in note
    assert ANSWER[:8] not in note


def test_it_still_tells_two_different_keys_apart():
    """Distinguishing keys across log lines is the whole job of the field."""
    note = _srtp_tx_key_note("REMB", ANSWER, OFFER, ANSWER)

    offer_field = note.split("offer=")[1].split(" ")[0]
    answer_field = note.split("answer=")[1].split(" ")[0]
    assert offer_field != answer_field


def test_the_same_key_gets_the_same_fingerprint_every_time():
    """Two log lines from one session have to be correlatable."""
    first = _srtp_tx_key_note("PLI", OFFER, OFFER, ANSWER)
    second = _srtp_tx_key_note("REMB", OFFER, OFFER, ANSWER)

    assert (
        first.split("used=offer(")[1].split(")")[0]
        == (second.split("used=offer(")[1].split(")")[0])
    )
