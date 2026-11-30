"""Geographic eligibility for YouCraft prospecting."""

import re
import unicodedata


def _key(value: str) -> str:
    text = unicodedata.normalize("NFKD", value.casefold())
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


_COUNTRY_NAMES = {
    "FR": "France",
    "CA": "Canada",
    "AT": "Autriche|Austria", "BE": "Belgique|Belgium", "BG": "Bulgarie|Bulgaria",
    "HR": "Croatie|Croatia", "CY": "Chypre|Cyprus", "CZ": "Tchéquie|République tchèque|Czechia|Czech Republic",
    "DK": "Danemark|Denmark", "EE": "Estonie|Estonia", "FI": "Finlande|Finland",
    "DE": "Allemagne|Germany|Deutschland", "GR": "Grèce|Greece", "HU": "Hongrie|Hungary",
    "IE": "Irlande|Ireland", "IT": "Italie|Italy|Italia", "LV": "Lettonie|Latvia",
    "LT": "Lituanie|Lithuania", "LU": "Luxembourg", "MT": "Malte|Malta",
    "NL": "Pays-Bas|Netherlands|Nederland", "PL": "Pologne|Poland", "PT": "Portugal",
    "RO": "Roumanie|Romania", "SK": "Slovaquie|Slovakia", "SI": "Slovénie|Slovenia",
    "ES": "Espagne|Spain|España", "SE": "Suède|Sweden", "GB": "Royaume-Uni|United Kingdom|UK|Great Britain",
    "CH": "Suisse|Switzerland", "NO": "Norvège|Norway", "IS": "Islande|Iceland",
    "LI": "Liechtenstein", "AL": "Albanie|Albania", "AD": "Andorre|Andorra", "BA": "Bosnie-Herzégovine|Bosnia and Herzegovina",
    "ME": "Monténégro|Montenegro", "MK": "Macédoine du Nord|North Macedonia", "MC": "Monaco",
    "MD": "Moldavie|Moldova", "RS": "Serbie|Serbia", "SM": "Saint-Marin|San Marino", "UA": "Ukraine",
    "XK": "Kosovo", "VA": "Vatican|Vatican City", "BY": "Biélorussie|Belarus",
    "RU": "Russie|Russia", "TR": "Turquie|Turkey|Türkiye",
}
_ALIASES = {
    _key(alias): code for code, names in _COUNTRY_NAMES.items()
    for alias in (code, *names.split("|"))
}


def is_youcraft(config) -> bool:
    return getattr(getattr(config, "product", None), "name", "").strip().casefold() == "youcraft"


def market_country(location: str = "", *, country: str = "") -> str:
    """Use an explicit CRM country or the final country component of an address."""
    if country.strip():
        return _ALIASES.get(_key(country), "")
    address_parts = re.split(r"[,;\n]", location)
    tail = _key(address_parts[-1])
    # Two-letter address suffixes can be US states (CA, DE, AL, ...).
    return "" if len(tail) == 2 and tail != "uk" else _ALIASES.get(tail, "")


def market_label(code: str) -> str:
    return _COUNTRY_NAMES[code].split("|")[0]


def market_order(code: str) -> int:
    return {"FR": 0, "CA": 1}.get(code, 2)


async def contact_in_market(state, prospect) -> bool:
    company = await state.get_company(prospect.company_id) if prospect.company_id else None
    return bool(company and market_country(company.location))
