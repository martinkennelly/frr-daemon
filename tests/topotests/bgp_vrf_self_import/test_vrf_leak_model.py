#!/usr/bin/env python
# SPDX-License-Identifier: ISC

"""Model vpn_leak_postchange_vrf() against vpn_leak_postchange_all().

This is an offline equivalence check for the changed-VRF optimization.  It
covers explicit import_vrf/RT-derived imports, auto-VRFs, the default
instance, and the pathspace topology shape that missed the self-import bug.
"""

import itertools

import pytest

pytestmark = [pytest.mark.bgpd]


class VRF:
    def __init__(self, name, originated, imports=(), auto=False, default=False):
        self.name = name
        self.originated = set(originated)
        self.imports = set(imports)
        self.auto = auto
        self.default = default


def refresh_importers(source, vrfs, vpn_rib, ribs):
    """vpn_leak_to_vrf_update() offers a new VPN path to every importing VRF."""
    for vrf in vrfs.values():
        if vrf.auto or vrf.name == source:
            continue
        if source in vrf.imports:
            ribs[vrf.name] = import_from_vpn(vrf, vrfs, vpn_rib)


def export(vrf, vpn_rib, vrfs=None, ribs=None):
    for route in vrf.originated:
        vpn_rib[route] = vrf.name
    if vrfs is not None:
        refresh_importers(vrf.name, vrfs, vpn_rib, ribs)


def withdraw(vrf, vpn_rib, vrfs=None, ribs=None):
    for route in [route for route, source in vpn_rib.items() if source == vrf.name]:
        del vpn_rib[route]
    if vrfs is not None:
        refresh_importers(vrf.name, vrfs, vpn_rib, ribs)


def import_from_vpn(vrf, vrfs, vpn_rib):
    if vrf.auto:
        return set(vrf.originated)
    imported = {
        route
        for route, source in vpn_rib.items()
        if source in vrf.imports and source != vrf.name
    }
    return set(vrf.originated) | imported


def full_releak(vrfs, vpn_rib):
    """Mirror vpn_leak_postchange_all(): TOVPN all, then FROMVPN all."""
    ribs = {name: set(vrf.originated) for name, vrf in vrfs.items()}
    for vrf in vrfs.values():
        if vrf.auto or vrf.default:
            continue
        withdraw(vrf, vpn_rib, vrfs, ribs)
        export(vrf, vpn_rib, vrfs, ribs)
    for vrf in vrfs.values():
        if vrf.auto or vrf.default:
            continue
        ribs[vrf.name] = import_from_vpn(vrf, vrfs, vpn_rib)
    return ribs


def changed_vrf_releak(changed, vrfs, vpn_rib, ribs, self_import):
    """Mirror vpn_leak_postchange_vrf(), with or without the self-import fix."""
    if changed.auto or changed.default:
        return full_releak(vrfs, vpn_rib)
    ribs = {name: set(routes) for name, routes in ribs.items()}
    withdraw(changed, vpn_rib, vrfs, ribs)
    export(changed, vpn_rib, vrfs, ribs)
    if self_import:
        ribs[changed.name] = import_from_vpn(changed, vrfs, vpn_rib)
    for vrf in vrfs.values():
        if vrf is changed or vrf.auto or vrf.default:
            continue
        if changed.name in vrf.imports:
            ribs[vrf.name] = import_from_vpn(vrf, vrfs, vpn_rib)
        else:
            ribs[vrf.name] = import_from_vpn(vrf, vrfs, vpn_rib)
    return ribs


def initial_state(vrfs, down):
    """All VRFs except `down` have exported and imported before the event."""
    vpn_rib = {}
    ribs = {name: set(vrf.originated) for name, vrf in vrfs.items()}
    for vrf in vrfs.values():
        if vrf.name != down and not vrf.auto:
            export(vrf, vpn_rib, vrfs, ribs)
    for name, vrf in vrfs.items():
        ribs[name] = import_from_vpn(vrf, vrfs, vpn_rib)
    ribs[down] = set(vrfs[down].originated)
    return vpn_rib, ribs


def cudn_topology():
    """The sdn-15 shape: every CUDN VRF imports default."""
    return {
        "default": VRF("default", {"default-route"}, default=True),
        "cudn-0": VRF("cudn-0", {"cudn-0-route"}, imports={"default"}),
        "cudn-1": VRF("cudn-1", {"cudn-1-route"}, imports={"default"}),
    }


def pathspace_topology():
    """The frr-bench shape: CUDN VRFs do not import default."""
    return {
        "default": VRF(
            "default", {"default-route"}, imports={"cudn-0", "cudn-1"}, default=True
        ),
        "cudn-0": VRF("cudn-0", {"cudn-0-route"}),
        "cudn-1": VRF("cudn-1", {"cudn-1-route"}),
    }


def test_fixed_changed_vrf_matches_full_releak_for_cudn_shape():
    vrfs = cudn_topology()
    vpn_rib, ribs = initial_state(vrfs, down="cudn-0")
    expected = full_releak(vrfs, dict(vpn_rib))
    actual = changed_vrf_releak(vrfs["cudn-0"], vrfs, vpn_rib, ribs, self_import=True)
    assert actual == expected
    assert "default-route" in actual["cudn-0"]


def test_old_changed_vrf_loses_self_import_for_cudn_shape():
    vrfs = cudn_topology()
    vpn_rib, ribs = initial_state(vrfs, down="cudn-0")
    expected = full_releak(vrfs, dict(vpn_rib))
    actual = changed_vrf_releak(vrfs["cudn-0"], vrfs, vpn_rib, ribs, self_import=False)
    assert actual != expected
    assert "default-route" not in actual["cudn-0"]


def test_pathspace_shape_is_blind_to_the_defect():
    vrfs = pathspace_topology()
    vpn_rib, ribs = initial_state(vrfs, down="cudn-0")
    expected = full_releak(vrfs, dict(vpn_rib))
    old = changed_vrf_releak(vrfs["cudn-0"], vrfs, vpn_rib, ribs, self_import=False)
    fixed = changed_vrf_releak(vrfs["cudn-0"], vrfs, vpn_rib, ribs, self_import=True)
    assert old == expected == fixed


def test_auto_vrf_and_default_events_keep_full_releak():
    vrfs = cudn_topology()
    vrfs["auto"] = VRF("auto", {"auto-route"}, imports={"default"}, auto=True)
    vrfs["cudn-1"].imports.add("auto")
    for name in ("auto", "default"):
        vpn_rib, ribs = initial_state(vrfs, down=name)
        expected = full_releak(vrfs, dict(vpn_rib))
        actual = changed_vrf_releak(vrfs[name], vrfs, vpn_rib, ribs, self_import=True)
        assert actual == expected


def test_random_import_graphs_match_full_releak():
    """Exhaustive small graphs: fixed changed-VRF re-leak is equivalent."""
    names = ["default", "vrf-a", "vrf-b", "vrf-c"]
    for import_bits in itertools.product((False, True), repeat=6):
        vrfs = {
            "default": VRF("default", {"r-default"}, default=True),
            "vrf-a": VRF("vrf-a", {"r-a"}),
            "vrf-b": VRF("vrf-b", {"r-b"}),
            "vrf-c": VRF("vrf-c", {"r-c"}),
        }
        edges = [
            ("vrf-a", "default"),
            ("vrf-b", "default"),
            ("vrf-c", "default"),
            ("vrf-b", "vrf-a"),
            ("vrf-c", "vrf-a"),
            ("vrf-c", "vrf-b"),
        ]
        for (vrf_name, source), enabled in zip(edges, import_bits):
            if enabled:
                vrfs[vrf_name].imports.add(source)
        for changed in ("vrf-a", "vrf-b", "vrf-c"):
            vpn_rib, ribs = initial_state(vrfs, down=changed)
            expected = full_releak(vrfs, dict(vpn_rib))
            actual = changed_vrf_releak(
                vrfs[changed], vrfs, vpn_rib, ribs, self_import=True
            )
            assert actual == expected, (import_bits, changed, actual, expected)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
