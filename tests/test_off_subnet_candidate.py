"""Detecting a camera whose only ICE candidate is on an unreachable subnet.

Measured on an A001513 advertising 10.0.100.4 to a host on 10.0.0.0/24:
STUN binding successes still accumulate (18 of them - they come back by other
paths), the data channel never establishes, and the session spends its whole
75 s first-media budget on a path that never had a chance. The symptom reads as
"first media never arrived", which sends people looking at the camera.
"""

from unittest import mock

from aidot_cameras.camera import sdes_open


def _on(net):
    import ipaddress

    return mock.patch.object(
        sdes_open, "_local_ipv4_networks", lambda: [ipaddress.ip_network(net)]
    )


class TestItSpotsTheUnreachableCase:
    def test_the_measured_case(self):
        """10.0.100.4 offered to a host on 10.0.0.0/24."""
        with _on("10.0.0.0/24"):
            assert sdes_open._candidate_is_off_subnet("203.0.113.4") is True

    def test_a_camera_on_our_own_subnet_is_fine(self):
        with _on("10.0.0.0/24"):
            assert sdes_open._candidate_is_off_subnet("10.0.0.140") is False


class TestItNeverCondemnsWhatItCannotJudge:
    def test_public_addresses_are_never_off_subnet(self):
        """Relay and reflexive candidates are reached via the gateway by
        design - calling those unreachable would condemn the working path."""
        with _on("10.0.0.0/24"):
            assert sdes_open._candidate_is_off_subnet("3.230.182.123") is False
            assert sdes_open._candidate_is_off_subnet("8.8.8.8") is False

    def test_unknown_local_networks_means_no_verdict(self):
        """If we cannot tell what we are on, we must not call anything
        unreachable - a wrong guess would blame a working camera."""
        with mock.patch.object(sdes_open, "_local_ipv4_networks", lambda: []):
            assert sdes_open._candidate_is_off_subnet("203.0.113.4") is False

    def test_garbage_is_not_a_verdict(self):
        with _on("10.0.0.0/24"):
            assert sdes_open._candidate_is_off_subnet("not-an-ip") is False

    def test_loopback_and_link_local_are_left_alone(self):
        with _on("10.0.0.0/24"):
            assert sdes_open._candidate_is_off_subnet("127.0.0.1") is False
            assert sdes_open._candidate_is_off_subnet("169.254.1.1") is False


class TestItOnlyWarnsWhenEveryCandidateIsUnreachable:
    def test_the_guard_requires_all_candidates_off_subnet(self):
        """One reachable candidate means the session can still work, so the
        warning fires only when the off-subnet list is every candidate."""
        import ast

        from tests.ast_guards import (
            calls_to,
            function,
            log_calls,
            module_tree,
            sdes_open_family,
        )

        helper = function(
            module_tree("aidot_cameras.camera.sdes_open"),
            "_warn_if_every_candidate_off_subnet",
        )
        warns = [
            n
            for n in ast.walk(helper)
            if isinstance(n, ast.If)
            and any(c.func.attr == "warning" for c in log_calls(n))
            and calls_to(n.test, "len")
            and "_off" in {getattr(x, "id", None) for x in ast.walk(n.test)}
        ]
        assert len(warns) == 1, "the off-subnet warning moved"
        test = warns[0].test
        assert isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And)
        compare = [v for v in test.values if isinstance(v, ast.Compare)]
        assert compare and isinstance(compare[0].ops[0], ast.Eq)
        sides = {ast.unparse(compare[0].left), ast.unparse(compare[0].comparators[0])}
        assert sides == {"len(_off)", "len(cands)"}
        # Reached for an answer in hand at setup and for one that lands later.
        callers = [
            c
            for fn in sdes_open_family()
            for c in calls_to(fn, "_warn_if_every_candidate_off_subnet")
        ]
        assert len(callers) >= 2


class TestItKnowsEveryInterface:
    """The host's networks come from every interface, not a /24 guess.

    Field case (2026-12-03): a Home Assistant box with wired Ethernet on one
    subnet and Wi-Fi on another. The guess saw only the default route's
    subnet and called a camera on the Wi-Fi subnet unreachable.
    """

    def _host(self, interface_nets, default_src):
        import ipaddress

        class _Sock:
            def __init__(self, *a):
                pass

            def connect(self, _addr):
                pass

            def getsockname(self):
                return (default_src, 40000)

            def close(self):
                pass

        return (
            mock.patch.object(
                sdes_open,
                "_interface_ipv4_networks",
                lambda: [ipaddress.ip_network(n) for n in interface_nets],
            ),
            mock.patch("socket.socket", _Sock),
        )

    def test_a_camera_on_the_second_interfaces_subnet_is_on_subnet(self):
        a, b = self._host(["192.0.2.0/24", "198.51.100.0/24"], "192.0.2.111")
        with a, b:
            assert sdes_open._candidate_is_off_subnet("198.51.100.37") is False
            assert sdes_open._candidate_is_off_subnet("203.0.113.4") is True

    def test_a_real_prefix_narrower_than_24_is_honoured(self):
        a, b = self._host(["203.0.113.0/25"], "203.0.113.20")
        with a, b:
            assert sdes_open._candidate_is_off_subnet("203.0.113.200") is True

    def test_the_default_route_guess_stays_when_no_interface_covers_it(self):
        a, b = self._host(["192.0.2.0/24"], "203.0.113.20")
        with a, b:
            nets = [str(n) for n in sdes_open._local_ipv4_networks()]
        assert nets == ["192.0.2.0/24", "203.0.113.0/24"]

    def test_with_no_interface_listing_it_falls_back_to_the_guess(self):
        a, b = self._host([], "203.0.113.20")
        with a, b:
            assert [str(n) for n in sdes_open._local_ipv4_networks()] == [
                "203.0.113.0/24"
            ]

    def test_the_kernel_listing_runs_and_skips_loopback(self):
        nets = sdes_open._interface_ipv4_networks()
        assert all(not n.network_address.is_loopback for n in nets)

    def test_off_linux_the_listing_is_empty_rather_than_an_error(self):
        # fcntl does not exist on Windows and the ioctl numbers are Linux's;
        # either way the off-subnet check falls back to the guess.
        with mock.patch("sys.platform", "win32"):
            assert sdes_open._interface_ipv4_networks() == []
