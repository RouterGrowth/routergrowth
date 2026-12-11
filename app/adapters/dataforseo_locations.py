"""Free-text locations → DataForSEO's own location list."""

import re
import time
import unicodedata
from dataclasses import dataclass, replace
from functools import lru_cache

import httpx

from ..config import get_settings

API_BASE = "https://api.dataforseo.com/v3"
TIMEOUT_S = 20

COUNTRIES: dict[str, str] = {
    "AF": "Afghanistan", "AL": "Albania", "DZ": "Algeria", "AD": "Andorra", "AO": "Angola",
    "AG": "Antigua and Barbuda", "AR": "Argentina", "AM": "Armenia", "AU": "Australia", "AT": "Austria",
    "AZ": "Azerbaijan", "BS": "Bahamas", "BH": "Bahrain", "BD": "Bangladesh", "BB": "Barbados",
    "BY": "Belarus", "BE": "Belgium", "BZ": "Belize", "BJ": "Benin", "BT": "Bhutan", "BO": "Bolivia",
    "BA": "Bosnia and Herzegovina", "BW": "Botswana", "BR": "Brazil", "BN": "Brunei", "BG": "Bulgaria",
    "BF": "Burkina Faso", "BI": "Burundi", "KH": "Cambodia", "CM": "Cameroon", "CA": "Canada",
    "CV": "Cape Verde", "CF": "Central African Republic", "TD": "Chad", "CL": "Chile", "CN": "China",
    "CO": "Colombia", "KM": "Comoros", "CG": "Republic of the Congo", "CD": "Democratic Republic of the Congo",
    "CR": "Costa Rica", "CI": "Cote d'Ivoire", "HR": "Croatia", "CU": "Cuba", "CY": "Cyprus", "CZ": "Czechia",
    "DK": "Denmark", "DJ": "Djibouti", "DM": "Dominica", "DO": "Dominican Republic", "EC": "Ecuador",
    "EG": "Egypt", "SV": "El Salvador", "GQ": "Equatorial Guinea", "ER": "Eritrea", "EE": "Estonia",
    "SZ": "Eswatini", "ET": "Ethiopia", "FJ": "Fiji", "FI": "Finland", "FR": "France", "GA": "Gabon",
    "GM": "Gambia", "GE": "Georgia", "DE": "Germany", "GH": "Ghana", "GR": "Greece", "GD": "Grenada",
    "GT": "Guatemala", "GN": "Guinea", "GW": "Guinea-Bissau", "GY": "Guyana", "HT": "Haiti", "HN": "Honduras",
    "HU": "Hungary", "IS": "Iceland", "IN": "India", "ID": "Indonesia", "IR": "Iran", "IQ": "Iraq",
    "IE": "Ireland", "IL": "Israel", "IT": "Italy", "JM": "Jamaica", "JP": "Japan", "JO": "Jordan",
    "KZ": "Kazakhstan", "KE": "Kenya", "KI": "Kiribati", "KW": "Kuwait", "KG": "Kyrgyzstan", "LA": "Laos",
    "LV": "Latvia", "LB": "Lebanon", "LS": "Lesotho", "LR": "Liberia", "LY": "Libya", "LI": "Liechtenstein",
    "LT": "Lithuania", "LU": "Luxembourg", "MG": "Madagascar", "MW": "Malawi", "MY": "Malaysia",
    "MV": "Maldives", "ML": "Mali", "MT": "Malta", "MH": "Marshall Islands", "MR": "Mauritania",
    "MU": "Mauritius", "MX": "Mexico", "FM": "Micronesia", "MD": "Moldova", "MC": "Monaco", "MN": "Mongolia",
    "ME": "Montenegro", "MA": "Morocco", "MZ": "Mozambique", "MM": "Myanmar (Burma)", "NA": "Namibia",
    "NR": "Nauru", "NP": "Nepal", "NL": "Netherlands", "NZ": "New Zealand", "NI": "Nicaragua", "NE": "Niger",
    "NG": "Nigeria", "KP": "North Korea", "MK": "North Macedonia", "NO": "Norway", "OM": "Oman",
    "PK": "Pakistan", "PW": "Palau", "PS": "Palestine", "PA": "Panama", "PG": "Papua New Guinea",
    "PY": "Paraguay", "PE": "Peru", "PH": "Philippines", "PL": "Poland", "PT": "Portugal", "QA": "Qatar",
    "RO": "Romania", "RU": "Russia", "RW": "Rwanda", "KN": "Saint Kitts and Nevis", "LC": "Saint Lucia",
    "VC": "Saint Vincent and the Grenadines", "WS": "Samoa", "SM": "San Marino", "ST": "Sao Tome and Principe",
    "SA": "Saudi Arabia", "SN": "Senegal", "RS": "Serbia", "SC": "Seychelles", "SL": "Sierra Leone",
    "SG": "Singapore", "SK": "Slovakia", "SI": "Slovenia", "SB": "Solomon Islands", "SO": "Somalia",
    "ZA": "South Africa", "KR": "South Korea", "SS": "South Sudan", "ES": "Spain", "LK": "Sri Lanka",
    "SD": "Sudan", "SR": "Suriname", "SE": "Sweden", "CH": "Switzerland", "SY": "Syria", "TW": "Taiwan",
    "TJ": "Tajikistan", "TZ": "Tanzania", "TH": "Thailand", "TL": "Timor-Leste", "TG": "Togo", "TO": "Tonga",
    "TT": "Trinidad and Tobago", "TN": "Tunisia", "TR": "Turkiye", "TM": "Turkmenistan", "TV": "Tuvalu",
    "UG": "Uganda", "UA": "Ukraine", "AE": "United Arab Emirates", "GB": "United Kingdom",
    "US": "United States", "UY": "Uruguay", "UZ": "Uzbekistan", "VU": "Vanuatu", "VA": "Vatican City",
    "VE": "Venezuela", "VN": "Vietnam", "YE": "Yemen", "ZM": "Zambia", "ZW": "Zimbabwe",
    "HK": "Hong Kong", "MO": "Macao", "PR": "Puerto Rico", "XK": "Kosovo", "GI": "Gibraltar", "JE": "Jersey",
    "GG": "Guernsey", "IM": "Isle of Man", "BM": "Bermuda", "KY": "Cayman Islands", "GL": "Greenland",
    "FO": "Faroe Islands", "NC": "New Caledonia", "PF": "French Polynesia", "RE": "Reunion",
    "GP": "Guadeloupe", "MQ": "Martinique", "GF": "French Guiana", "YT": "Mayotte", "AW": "Aruba",
    "CW": "Curacao", "SX": "Sint Maarten", "VG": "British Virgin Islands", "VI": "U.S. Virgin Islands",
    "GU": "Guam", "AS": "American Samoa", "MP": "Northern Mariana Islands", "CK": "Cook Islands",
    "TC": "Turks and Caicos Islands", "FK": "Falkland Islands", "AI": "Anguilla", "MS": "Montserrat",
}

_ALIASES: dict[str, str] = {
    "usa": "US", "u s a": "US", "u s": "US", "united states of america": "US", "america": "US",
    "the united states": "US", "etats unis": "US", "estados unidos": "US", "vereinigte staaten": "US",
    "uk": "GB", "u k": "GB", "great britain": "GB", "britain": "GB", "england": "GB", "scotland": "GB",
    "wales": "GB", "northern ireland": "GB", "royaume uni": "GB", "reino unido": "GB", "grossbritannien": "GB",
    "uae": "AE", "emirates": "AE", "korea": "KR", "republic of korea": "KR", "russian federation": "RU",
    "czech republic": "CZ", "holland": "NL", "the netherlands": "NL", "pays bas": "NL", "niederlande": "NL",
    "paises bajos": "NL", "ivory coast": "CI", "swaziland": "SZ", "burma": "MM", "myanmar": "MM",
    "macedonia": "MK", "turkey": "TR", "viet nam": "VN", "east timor": "TL", "macau": "MO",
    "vatican": "VA", "holy see": "VA", "the bahamas": "BS", "the gambia": "GM", "drc": "CD", "congo": "CG",
    "congo kinshasa": "CD", "congo brazzaville": "CG", "cabo verde": "CV", "saint kitts": "KN",
    "st lucia": "LC", "st vincent": "VC", "sao tome": "ST", "brasil": "BR", "espagne": "ES", "espana": "ES",
    "spanien": "ES", "allemagne": "DE", "deutschland": "DE", "alemania": "DE", "germania": "DE",
    "suisse": "CH", "schweiz": "CH", "svizzera": "CH", "suiza": "CH", "italie": "IT", "italia": "IT",
    "italien": "IT", "belgique": "BE", "belgie": "BE", "belgien": "BE", "belgica": "BE", "francia": "FR",
    "frankreich": "FR", "franca": "FR", "portugal": "PT", "osterreich": "AT", "autriche": "AT",
    "irlande": "IE", "irland": "IE", "suede": "SE", "schweden": "SE", "suecia": "SE", "norvege": "NO",
    "norwegen": "NO", "danemark": "DK", "dinamarca": "DK", "finlande": "FI", "pologne": "PL", "polen": "PL",
    "polonia": "PL", "grece": "GR", "griechenland": "GR", "grecia": "GR", "japon": "JP", "chine": "CN",
    "inde": "IN", "mexique": "MX", "mejico": "MX", "canada": "CA", "australie": "AU", "australien": "AU",
    "bresil": "BR", "brasilien": "BR", "maroc": "MA", "marruecos": "MA", "tunisie": "TN", "algerie": "DZ",
    "luxemburg": "LU", "luxembourg": "LU", "luxemburgo": "LU", "tschechien": "CZ", "republique tcheque": "CZ",
    "hongrie": "HU", "ungarn": "HU", "roumanie": "RO", "rumanien": "RO", "turquie": "TR", "turkiye": "TR",
    "turkei": "TR", "arabie saoudite": "SA", "afrique du sud": "ZA", "sudafrika": "ZA", "nouvelle zelande": "NZ",
    "neuseeland": "NZ", "singapour": "SG", "singapur": "SG", "hong kong": "HK", "taiwan": "TW",
    "coree du sud": "KR", "sudkorea": "KR", "corea del sur": "KR", "philippines": "PH", "filipinas": "PH",
    "indonesie": "ID", "indonesien": "ID", "malaisie": "MY", "thailande": "TH", "vietnam": "VN",
}

DEFAULT_LANGUAGES: dict[str, str] = {
    "PT": "pt", "BR": "pt", "FR": "fr", "BE": "nl", "LU": "fr", "MC": "fr", "DE": "de", "AT": "de", "CH": "de",
    "LI": "de", "ES": "es", "MX": "es", "AR": "es", "CO": "es", "CL": "es", "PE": "es", "VE": "es", "EC": "es",
    "UY": "es", "PY": "es", "BO": "es", "GT": "es", "CR": "es", "PA": "es", "DO": "es", "SV": "es", "HN": "es",
    "NI": "es", "CU": "es", "IT": "it", "SM": "it", "NL": "nl", "SE": "sv", "NO": "no", "DK": "da", "FI": "fi",
    "IS": "is", "PL": "pl", "CZ": "cs", "SK": "sk", "HU": "hu", "RO": "ro", "MD": "ro", "BG": "bg", "GR": "el",
    "CY": "el", "HR": "hr", "SI": "sl", "RS": "sr", "BA": "bs", "ME": "sr", "MK": "mk", "AL": "sq", "LT": "lt",
    "LV": "lv", "EE": "et", "UA": "uk", "RU": "ru", "BY": "ru", "KZ": "ru", "TR": "tr", "IL": "iw", "SA": "ar",
    "AE": "ar", "EG": "ar", "MA": "ar", "DZ": "ar", "TN": "ar", "JO": "ar", "KW": "ar", "QA": "ar", "BH": "ar",
    "OM": "ar", "LB": "ar", "IQ": "ar", "IR": "fa", "JP": "ja", "KR": "ko", "VN": "vi", "TH": "th", "ID": "id",
    "MY": "ms", "TW": "zh-TW", "HK": "zh-TW", "CN": "zh-CN", "IN": "en", "PK": "ur", "BD": "bn", "LK": "en",
    "PH": "en", "SG": "en", "US": "en", "GB": "en", "IE": "en", "CA": "en", "AU": "en", "NZ": "en", "ZA": "en",
    "NG": "en", "KE": "en", "GH": "en", "ET": "en", "TZ": "en", "UG": "en",
}

_COUNTRY_NAMES: dict[str, str] = {}


def _norm(text: str) -> str:
    """Lower-case ASCII with punctuation collapsed to single spaces."""
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _country_table() -> dict[str, str]:
    if not _COUNTRY_NAMES:
        for iso, name in COUNTRIES.items():
            _COUNTRY_NAMES[_norm(name)] = iso
            _COUNTRY_NAMES[iso.lower()] = iso
        for alias, iso in _ALIASES.items():
            _COUNTRY_NAMES.setdefault(_norm(alias), iso)
    return _COUNTRY_NAMES


def country_iso(text: str) -> str | None:
    """ISO alpha-2 for a country name, alias, native spelling or code; None otherwise."""
    return _country_table().get(_norm(text))


@lru_cache(maxsize=128)
def _country_locations(iso: str) -> tuple[dict, ...]:
    """(code, name, type) rows of the provider's list for one country, from the
    free listing call, cached per process. Empty when the call fails."""
    settings = get_settings()
    try:
        r = httpx.get(f"{API_BASE}/serp/google/locations/{iso.lower()}",
                      auth=(settings.dataforseo_login, settings.dataforseo_password), timeout=TIMEOUT_S)
        rows = []
        for task in (r.json().get("tasks") or []):
            for res in task.get("result") or []:
                if isinstance(res, dict) and res.get("location_code") and res.get("location_name"):
                    rows.append({"code": int(res["location_code"]), "name": str(res["location_name"]),
                                 "type": str(res.get("location_type") or "")})
        return tuple(rows)
    except Exception:
        return ()


MARKET_LISTS = {"labs": "/dataforseo_labs/locations_and_languages",
                "mentions": "/ai_optimization/llm_mentions/locations_and_languages"}
MARKETS_RETRY_S = 300
_MARKETS: dict[str, dict[int, dict]] = {}
_markets_failed_at: dict[str, float] = {}


def market_list(family: str) -> dict[int, dict]:
    """location_code → {name, iso, languages} for the markets one endpoint
    family holds data in ("labs": DataForSEO Labs, "mentions": LLM mentions),
    from its free listing call, cached per process. `languages` maps a source
    ("google", "chat_gpt", ...) to its language codes, largest first. Both
    families keep countries only, in one to three languages each (France: fr;
    Canada: en, fr; ChatGPT mentions: United States in en and nothing else),
    and answer any other pair with 40501. Empty when the call fails; a failure
    is retried after MARKETS_RETRY_S."""
    held = _MARKETS.get(family)
    failed = _markets_failed_at.get(family)
    if held or (failed is not None and time.monotonic() - failed < MARKETS_RETRY_S):
        return held or {}
    settings = get_settings()
    out: dict[int, dict] = {}
    try:
        r = httpx.get(f"{API_BASE}{MARKET_LISTS[family]}",
                      auth=(settings.dataforseo_login, settings.dataforseo_password), timeout=TIMEOUT_S)
        for task in (r.json().get("tasks") or []):
            for res in task.get("result") or []:
                if not isinstance(res, dict) or not res.get("location_code"):
                    continue
                languages: dict[str, list[str]] = {}
                for lang in sorted(res.get("available_languages") or [],
                                   key=lambda lang: -(lang.get("keywords") or lang.get("responses_count") or 0)):
                    for source in lang.get("available_sources") or lang.get("available_platforms") or []:
                        if lang.get("language_code"):
                            languages.setdefault(str(source), []).append(str(lang["language_code"]))
                if languages:
                    out[int(res["location_code"])] = {
                        "name": str(res.get("location_name") or ""),
                        "iso": str(res.get("country_iso_code") or "").upper(),
                        "languages": {source: tuple(codes) for source, codes in languages.items()}}
    except Exception:
        out = {}
    if out:
        _MARKETS[family] = out
    else:
        _markets_failed_at[family] = time.monotonic()
    return out


@dataclass(frozen=True)
class Location:
    input: str
    code: int | None
    name: str
    type: str
    country_iso: str
    country_code: int | None
    country_name: str
    matched: bool
    language: str | None = None

    def at_country(self) -> "Location":
        return replace(self, code=self.country_code, name=self.country_name, type="Country", matched=False)

    def with_language(self, language: str) -> "Location":
        return replace(self, language=language)

    def as_dict(self) -> dict:
        return {"input": self.input, "location_code": self.code, "location_name": self.name,
                "location_type": self.type, "matched": self.matched, "language_code": self.language}


def _split(text: str) -> tuple[list[str], str | None]:
    """(place parts, country iso). Comma-separated first; otherwise the last one
    to three words may name the country ("Lisbon Portugal", "Austin United States")."""
    parts = [p.strip() for p in str(text).split(",") if p.strip()]
    if len(parts) > 1:
        iso = country_iso(parts[-1])
        return (parts[:-1], iso) if iso else (parts, None)
    words = str(text).split()
    if len(words) > 1:
        for n in (3, 2, 1):
            if len(words) > n:
                iso = country_iso(" ".join(words[-n:]))
                if iso:
                    return [" ".join(words[:-n])], iso
    return [], country_iso(text)


def _pick(rows: tuple[dict, ...], place: list[str]) -> dict | None:
    """The row whose first segment is the place: cities before regions, an
    exact "City,Region" match before a first-segment one, then the shortest
    name, then the provider's order."""
    want = [_norm(p) for p in place]
    order = {"City": 0, "Region": 1, "Country": 3}
    scored = []
    for r in rows:
        segs = [_norm(seg) for seg in r["name"].split(",")]
        if segs[0] != want[0]:
            continue
        exact = segs[:-1] == want
        scored.append(((order.get(r["type"], 2), 0 if exact else 1, len(r["name"])), r))
    scored.sort(key=lambda x: x[0])
    return scored[0][1] if scored else None


def resolve(text: str) -> Location | None:
    """Resolve free text to a provider location, or None when no country in
    the text is recognised (the caller then passes the text through)."""
    text = str(text or "").strip()
    if not text:
        return None
    place, iso = _split(text)
    if not iso:
        return None
    rows = _country_locations(iso)
    country = next((r for r in rows if r["type"] == "Country"), None) or \
        next((r for r in rows if "," not in r["name"]), None)
    country_code = country["code"] if country else None
    country_name = country["name"] if country else COUNTRIES.get(iso, iso)
    base = Location(input=text, code=country_code, name=country_name, type="Country",
                    country_iso=iso, country_code=country_code, country_name=country_name, matched=True)
    if not place:
        return base
    hit = _pick(rows, place) if rows else None
    if hit is None:
        return replace(base, matched=False)
    return replace(base, code=hit["code"], name=hit["name"], type=hit["type"] or "", matched=True)
