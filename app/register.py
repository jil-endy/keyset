"""The national landlord register ("Register your rental property", the PRS Database).

Each region has a three-month window; the deadline depends on where the property is.
Source: GOV.UK "Register your rental property service: guidance for landlords" (November 2026).
"""

from __future__ import annotations

import re
from datetime import date

# key: (name, opens, deadline)
REGIONS = {
    "west_midlands": ("West Midlands", date(2026, 12, 15), date(2027, 3, 14)),
    "east_of_england": ("East of England", date(2027, 1, 15), date(2027, 4, 14)),
    "east_midlands": ("East Midlands", date(2027, 2, 15), date(2027, 5, 14)),
    "south_east": ("South East", date(2027, 3, 15), date(2027, 6, 14)),
    "yorkshire": ("Yorkshire and the Humber", date(2027, 4, 15), date(2027, 7, 14)),
    "north_west": ("North West", date(2027, 5, 15), date(2027, 8, 14)),
    "north_east": ("North East", date(2027, 6, 15), date(2027, 9, 14)),
    "london": ("London", date(2027, 7, 15), date(2027, 10, 14)),
    "south_west": ("South West", date(2027, 8, 15), date(2027, 11, 14)),
}
SERVICE_OPENS = date(2026, 12, 15)

# Postcode area (the letters at the start) -> region. Areas that cross a regional border
# map to the region most of the area is in, and are listed in BORDER_AREAS so we ask the landlord to check.
_AREAS = {
    "london": "E EC N NW SE SW W WC BR CR HA SM UB EN IG KT RM TW",
    "west_midlands": "B CV DY WS WV WR HR TF ST SY",
    "east_midlands": "DE LE LN NG NN",
    "east_of_england": "AL CB CM CO IP LU NR PE SG SS WD",
    "south_east": "BN CT DA GU HP ME MK OX PO RG RH SL SO TN",
    "south_west": "BA BH BS DT EX GL PL SN SP TA TQ TR",
    "north_west": "BB BL CA CH CW FY L LA M OL PR SK WA WN",
    "north_east": "DH DL NE SR TS",
    "yorkshire": "BD DN HD HG HU HX LS S WF YO",
}
POSTCODE_AREAS = {area: region for region, areas in _AREAS.items() for area in areas.split()}
BORDER_AREAS = {"CA", "CH", "DA", "DN", "EN", "HP", "IG", "KT", "LA", "LN", "NN", "PE", "RM", "S", "SY", "TW", "WD"}
NOT_ENGLAND = set(
    "CF LD LL NP SA "  # Wales
    "AB DD DG EH FK G HS IV KA KW KY ML PA PH TD ZE "  # Scotland
    "BT GY JE IM".split()  # Northern Ireland and Crown dependencies
)


def postcode_area(postcode: str) -> str:
    match = re.match(r"\s*([A-Za-z]{1,2})\d", postcode or "")
    return match.group(1).upper() if match else ""


def region_from_postcode(postcode: str) -> tuple[str | None, bool]:
    """(region key or None, whether the landlord should check it)."""
    area = postcode_area(postcode)
    if not area or area in NOT_ENGLAND:
        return None, False
    region = POSTCODE_AREAS.get(area)
    return region, (region is None or area in BORDER_AREAS)


def in_england(postcode: str) -> bool:
    return postcode_area(postcode) not in NOT_ENGLAND
