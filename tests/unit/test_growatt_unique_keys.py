"""Entity keys must be unique for every inverter type the Growatt plugin can detect.

Home Assistant derives each entity's unique_id from "<platform>_<key>", so two
entity descriptions that share a key and both match the same inverter produce
a duplicate entity that HA keeps only once (issue #2471).
"""

from collections import Counter
from typing import Any

import pytest

from custom_components.solax_modbus.plugin_growatt import (
    BUTTON_TYPES,
    DCB,
    EPS,
    FIRMWARE_PREFIX_TYPES,
    NO_VPP,
    NUMBER_TYPES,
    SELECT_TYPES,
    SENSOR_TYPES,
    SERIAL_PREFIX_TYPES,
    TIME_TYPES,
    VPP,
    plugin_instance,
)

ENTITY_LISTS: dict[str, list[Any]] = {
    "button": BUTTON_TYPES,
    "number": NUMBER_TYPES,
    "select": SELECT_TYPES,
    "sensor": SENSOR_TYPES,
    "time": TIME_TYPES,
}

# Duplicated for GEN2 inverters: input registers 32 (GEN2) and 93 (GEN2|GEN3)
# share key="inverter_temperature"; renaming either changes an existing entity,
# so which register keeps the key is left to the maintainer.
KNOWN_DUPLICATES = {"inverter_temperature"}


def _detected_specs() -> list[tuple[str, int]]:
    """Every (serial number, invertertype) pair async_determineInverterType can produce.

    Detection returns a serial/firmware prefix mask, then ORs the EPS and DCB
    config flags and exactly one of VPP/NO_VPP onto it.
    """
    specs = []
    for prefix_types in (SERIAL_PREFIX_TYPES, FIRMWARE_PREFIX_TYPES):
        for prefix, base in prefix_types.items():
            for flags in (0, EPS, DCB, EPS | DCB):
                for vpp in (VPP, NO_VPP):
                    specs.append((prefix, base | flags | vpp))
    return specs


@pytest.mark.parametrize("list_name", sorted(ENTITY_LISTS))
def test_entity_keys_unique_per_detected_inverter(list_name: str) -> None:
    descriptions = ENTITY_LISTS[list_name]
    collisions: dict[str, str] = {}
    for serial, spec in _detected_specs():
        matched = [
            description
            for description in descriptions
            if plugin_instance.matchInverterWithMask(spec, description.allowedtypes, serial, description.blacklist)
        ]
        for key, count in Counter(getattr(description, "unique_id_key", None) or description.key for description in matched).items():
            if count > 1 and key not in KNOWN_DUPLICATES:
                collisions.setdefault(key, f"serial={serial!r} invertertype=0x{spec:x}")
    assert not collisions, f"duplicate entity keys in {list_name}: {collisions}"


def test_battery_type_key_matches_at_most_once() -> None:
    collisions: list[str] = []
    for serial, spec in _detected_specs():
        matched = [
            description
            for description in SENSOR_TYPES
            if (getattr(description, "unique_id_key", None) or description.key) == "battery_type"
            and plugin_instance.matchInverterWithMask(spec, description.allowedtypes, serial, description.blacklist)
        ]
        if len(matched) > 1:
            collisions.append(f"serial={serial!r} invertertype=0x{spec:x}")
    assert not collisions, f"battery_type matched multiple sensor entries: {collisions}"
