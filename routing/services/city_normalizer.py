import re

US_STATES: dict[str, str] = {
    "AL": "Alabama",
    "AK": "Alaska",
    "AZ": "Arizona",
    "AR": "Arkansas",
    "CA": "California",
    "CO": "Colorado",
    "CT": "Connecticut",
    "DE": "Delaware",
    "DC": "District of Columbia",
    "FL": "Florida",
    "GA": "Georgia",
    "HI": "Hawaii",
    "ID": "Idaho",
    "IL": "Illinois",
    "IN": "Indiana",
    "IA": "Iowa",
    "KS": "Kansas",
    "KY": "Kentucky",
    "LA": "Louisiana",
    "ME": "Maine",
    "MD": "Maryland",
    "MA": "Massachusetts",
    "MI": "Michigan",
    "MN": "Minnesota",
    "MS": "Mississippi",
    "MO": "Missouri",
    "MT": "Montana",
    "NE": "Nebraska",
    "NV": "Nevada",
    "NH": "New Hampshire",
    "NJ": "New Jersey",
    "NM": "New Mexico",
    "NY": "New York",
    "NC": "North Carolina",
    "ND": "North Dakota",
    "OH": "Ohio",
    "OK": "Oklahoma",
    "OR": "Oregon",
    "PA": "Pennsylvania",
    "RI": "Rhode Island",
    "SC": "South Carolina",
    "SD": "South Dakota",
    "TN": "Tennessee",
    "TX": "Texas",
    "UT": "Utah",
    "VT": "Vermont",
    "VA": "Virginia",
    "WA": "Washington",
    "WV": "West Virginia",
    "WI": "Wisconsin",
    "WY": "Wyoming",
}

STATE_NAME_TO_CODE: dict[str, str] = {
    name.lower(): code for code, name in US_STATES.items()
}
STATE_NAME_TO_CODE["washington dc"] = "DC"
STATE_NAME_TO_CODE["washington d.c."] = "DC"
STATE_NAME_TO_CODE["d.c."] = "DC"

NON_US_PROVINCES: frozenset[str] = frozenset(
    {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}
)

_CENSUS_SUFFIXES: tuple[str, ...] = (
    " city and borough",
    " unified government",
    " consolidated government",
    " metro government",
    " urban county",
    " municipality",
    " borough",
    " village",
    " town",
    " city",
    " cdp",
)

_DIRECTION_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bst\b"), "saint"),
    (re.compile(r"\bste\b"), "sainte"),
    (re.compile(r"\bft\b"), "fort"),
    (re.compile(r"\bmt\b"), "mount"),
    (re.compile(r"\bn\b"), "north"),
    (re.compile(r"\bs\b"), "south"),
    (re.compile(r"\be\b"), "east"),
    (re.compile(r"\bw\b"), "west"),
)


def normalize_city(name: str) -> str:
    value = name.strip().lower()
    value = re.sub(r"\s*\(.*?\)\s*", " ", value).strip()
    for suffix in _CENSUS_SUFFIXES:
        if value.endswith(suffix):
            value = value[: -len(suffix)].strip()
            break
    value = re.sub(r"[.,'\-/]", " ", value)
    for pattern, repl in _DIRECTION_REPLACEMENTS:
        value = pattern.sub(repl, value)
    return re.sub(r"\s+", " ", value).strip()


def spaceless_city(name: str) -> str:
    return normalize_city(name).replace(" ", "")


def parse_us_state_code(token: str) -> str | None:
    cleaned = token.strip()
    upper = cleaned.upper()
    if upper in US_STATES:
        return upper
    return STATE_NAME_TO_CODE.get(cleaned.lower())
