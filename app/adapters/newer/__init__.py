"""
Councils mended in a newer uk-bin-collection than the one we're on: its own files, unchanged (0.174.3, MIT,
see LICENSE). Taking the whole new version isn't safe yet. Tried 23 Dec 2026 on homes we serve, it renames
bins people already have settings for (Lancaster, Cheshire East), lists new ones (North Kesteven) and can't
find a home in West Oxfordshire that the old one does. When we do move up, delete this folder.
"""
COUNCILS = frozenset({
    "AshfieldDistrictCouncil", "BlackburnCouncil", "CherwellDistrictCouncil", "GedlingBoroughCouncil",
    "LondonBoroughHavering", "NewportCityCouncil", "SevenoaksDistrictCouncil", "WolverhamptonCityCouncil"})
# What a council's lookup needs now, where input.json is out of date: these, and the ones we've written
# ourselves (recollect.py). None: it's gone.
INPUT = {
    "BassetlawDistrictCouncil": {"uprn": None},
    "NottinghamCityCouncil": {"uprn": None, "postcode": "NG6 8JU", "house_number": "2 Downing Street"},
    "AshfieldDistrictCouncil": {"web_driver": None},
    "GedlingBoroughCouncil": {"url": "https://waste.digital.gedling.gov.uk/w/webpage/bin-collections",
                              "postcode": "NG5 6LU", "house_number": "Civic Centre"},
    "WolverhamptonCityCouncil": {"house_number": "20"},
}
