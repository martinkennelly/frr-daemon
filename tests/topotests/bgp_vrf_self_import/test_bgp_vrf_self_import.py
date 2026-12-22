#!/usr/bin/env python
# SPDX-License-Identifier: ISC

"""Verify that a VRF applies its own import_vrf sources when it comes up.

A VRF state change must re-export the changed VRF and refresh both the
changed VRF's own imports and the imports of VRFs that import it.  The
topology creates DONNA after bgpd is configured, so the VRF-up event is the
only trigger that can populate DONNA's RIB from default and EVA.
"""

import os
import sys
import time
from functools import partial

import pytest

CWD = os.path.dirname(os.path.realpath(__file__))
sys.path.append(os.path.join(CWD, "../"))

# pylint: disable=C0413
from lib import topotest
from lib.topogen import Topogen, TopoRouter, get_topogen
from lib.topolog import logger

pytestmark = [pytest.mark.bgpd]

DONNA_IPV4 = {"10.0.0.0/24", "10.0.1.0/24", "10.0.4.0/24"}
DONNA_IPV6 = {"fd00::/64", "fd00:1::/64", "fd00:4::/64"}
EVA_IPV4 = {"10.0.1.0/24", "10.0.0.0/24"}
EVA_IPV6 = {"fd00:1::/64", "fd00::/64"}


def build_topo(tgen):
    "Build function"
    tgen.add_router("r1")


def setup_module(mod):
    "Sets up the pytest environment"
    tgen = Topogen(build_topo, mod.__name__)
    tgen.start_topology()

    for rname, router in tgen.routers().items():
        router.run("/bin/bash {}/setup_vrfs".format(CWD))
        router.load_config(
            TopoRouter.RD_ZEBRA, os.path.join(CWD, "{}/zebra.conf".format(rname))
        )
        router.load_config(
            TopoRouter.RD_BGP, os.path.join(CWD, "{}/bgpd.conf".format(rname))
        )

    tgen.start_router()


def teardown_module(mod):
    "Teardown the pytest environment"
    tgen = get_topogen()
    tgen.stop_topology()


def check_rib(router, vrf, afi, expected):
    """Return None when the exact BGP RIB prefix set matches, else a diff."""
    output = router.vtysh_cmd(
        "show bgp vrf {} {} unicast json".format(vrf, afi), isjson=True
    )
    routes = set(output.get("routes", {}))
    missing = sorted(expected - routes)
    unexpected = sorted(routes - expected)
    if missing or unexpected:
        return "{} {} missing={} unexpected={} have={}".format(
            vrf, afi, missing, unexpected, sorted(routes)
        )
    return None


def wait_for_rib(router, vrf, afi, expected):
    test_func = partial(check_rib, router, vrf, afi, expected)
    result, diff = topotest.run_and_expect(test_func, None, count=30, wait=1)
    assert result, "{} {} RIB did not converge:\n{}".format(vrf, afi, diff)


def create_donna(router):
    router.cmd("ip link add DONNA type vrf table 1001")
    router.cmd("ip link add dummy1 type dummy")
    router.cmd("ip link set dummy1 master DONNA")
    router.cmd("ip link set dummy1 up")
    router.vtysh_cmd(
        """
configure
interface DONNA
 no shutdown
interface dummy1
 ip address 10.0.0.1/24
 ipv6 address fd00::1/64
 no shutdown
"""
    )


def test_vrf_self_import_on_create_ipv4():
    """DONNA must import default and EVA when its kernel VRF appears."""
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    r1 = tgen.gears["r1"]
    create_donna(r1)
    wait_for_rib(r1, "DONNA", "ipv4", DONNA_IPV4)


def test_vrf_self_import_on_create_ipv6():
    """The same self-import must be applied for IPv6."""
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    wait_for_rib(tgen.gears["r1"], "DONNA", "ipv6", DONNA_IPV6)


def test_importers_still_refreshed():
    """EVA imports DONNA, so the TOVPN/importer path must keep working."""
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    r1 = tgen.gears["r1"]
    wait_for_rib(r1, "EVA", "ipv4", EVA_IPV4)
    wait_for_rib(r1, "EVA", "ipv6", EVA_IPV6)


def test_vrf_self_import_after_down_up():
    """A VRF down/up cycle must restore the changed VRF's own imports."""
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    r1 = tgen.gears["r1"]
    r1.cmd("ip link set DONNA down")
    time.sleep(2)
    r1.cmd("ip link set DONNA up")
    wait_for_rib(r1, "DONNA", "ipv4", DONNA_IPV4)
    wait_for_rib(r1, "DONNA", "ipv6", DONNA_IPV6)


def test_vrf_delete_withdraws_importers():
    """Deleting DONNA must withdraw its routes from importing VRFs."""
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    r1 = tgen.gears["r1"]
    r1.cmd("ip link del DONNA")
    test_func = partial(check_rib, r1, "EVA", "ipv4", {"10.0.1.0/24"})
    result, diff = topotest.run_and_expect(test_func, None, count=30, wait=1)
    assert result, "EVA did not withdraw DONNA routes:\n{}".format(diff)


def test_memory_leak():
    "Run the memory leak test and report results."
    tgen = get_topogen()
    if not tgen.is_memleak_enabled():
        pytest.skip("Memory leak test/report is disabled")

    tgen.report_memory_leaks()


if __name__ == "__main__":
    args = ["-s"] + sys.argv[1:]
    sys.exit(pytest.main(args))
