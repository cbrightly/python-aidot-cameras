"""A DTLS open waits for neither the livePlayReq echo nor livePlayResp.

The official app waits for neither, and the two waits cost about 2.5 s of a
cold open, mostly to time out. A refusal that has arrived by the time the
signalling is done still ends the open.
"""

import ast

from tests.ast_guards import module_tree


def _awaited_futures() -> set:
    """The names of what the DTLS open passes to ``asyncio.wait_for``."""
    out = set()
    for call in ast.walk(module_tree("aidot_cameras.camera.webrtc_open")):
        if isinstance(call, ast.Call) and ast.unparse(call.func).endswith("wait_for"):
            out |= {
                n.attr for n in ast.walk(call.args[0]) if isinstance(n, ast.Attribute)
            }
    return out


def test_no_wait_for_the_echo_or_for_live_play_resp():
    waited = _awaited_futures()
    assert "ice_config_fut" in waited  # the walk sees the open's real waits
    assert not waited & {"liveplay_echo_ev", "liveplay_resp_fut"}


def test_a_refusal_that_has_arrived_still_ends_the_open():
    tree = module_tree("aidot_cameras.camera.webrtc_open")
    checks = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.If)
        and "ps.liveplay_resp_fut.done()" in ast.unparse(n.test)
        and "AidotLivePlayRefused" in ast.unparse(n)
    ]
    assert len(checks) == 1
