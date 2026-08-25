"""Canonical category taxonomy: single source of truth for category identity.

Every category comparison in the pipeline — LLM-extracted intent vs catalog
rows, policy allowlists vs proposed actions, accessory tags vs selected
products, search filters vs stored categories — resolves both sides through
`normalize_category`, so "laptop", "Laptops", "LAPTOP ", and a stored
"laptops" row all compare equal without naive string slicing (no malformed
tokens like "accessorie").

Supported-domain aliases are explicit; unknown terms fall through standard
English inflection rules. The canonical form is the singular noun
("laptop", "accessory", "battery"); mass nouns keep their plural-looking
form ("electronics").
"""

CANONICAL_ALIASES: dict[str, str] = {
    # electronics domain, including the irregulars
    "laptops": "laptop",
    "laptop": "laptop",
    "accessories": "accessory",
    "accessory": "accessory",
    "accessorie": "accessory",  # legacy malformed form, self-heals on read
    "batteries": "battery",
    "battery": "battery",
    "electronics": "electronics",  # mass noun: canonical keeps its plural form
    "electronic": "electronics",
    "phones": "phone",
    "phone": "phone",
    "cameras": "camera",
    "camera": "camera",
    "headphones": "headphone",
    "headphone": "headphone",
    "keyboards": "keyboard",
    "keyboard": "keyboard",
    "mice": "mouse",
    "mouse": "mouse",
    "monitors": "monitor",
    "monitor": "monitor",
    "tablets": "tablet",
    "tablet": "tablet",
    "chargers": "charger",
    "charger": "charger",
    "cables": "cable",
    "cable": "cable",
    "docks": "dock",
    "dock": "dock",
    "stands": "stand",
    "stand": "stand",
    "sleeves": "sleeve",
    "sleeve": "sleeve",
    "speakers": "speaker",
    "speaker": "speaker",
    "watches": "watch",
    "watch": "watch",
    "drives": "drive",
    "drive": "drive",
    "routers": "router",
    "router": "router",
    "glasses": "glasses",  # invariant plural (eyewear), never "glass"
}


def _default_singular(word: str) -> str:
    """Standard English inflection for terms without an explicit alias.

    Ordered so the irregular suffixes win over the bare -s rule, and words
    ending in 'ss' (glasses, chassis) are left alone.
    """
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"  # stories -> story
    if len(word) > 4 and word.endswith(("sses", "ches", "shes", "xes", "zes")):
        return word[:-2]  # classes -> class, watches -> watch, boxes -> box
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]  # monitors -> monitor
    return word


def pluralize(canonical: str) -> str:
    """Re-pluralize a canonical singular for SQL matching against catalogs
    that store plural category names. Already-plural forms pass through."""
    if not canonical or canonical.endswith("s"):
        return canonical
    if len(canonical) > 2 and canonical[-1] == "y" and canonical[-2] not in "aeiou":
        return canonical[:-1] + "ies"  # accessory -> accessories
    if canonical.endswith(("s", "x", "z", "ch", "sh")):
        return canonical + "es"
    return canonical + "s"


def normalize_category(name: str) -> str:
    """Trim, lowercase, resolve canonical aliases, then apply standard
    inflection for unknown terms. Returns "" for empty input."""
    cleaned = (name or "").strip().lower()
    if not cleaned:
        return ""
    if cleaned in CANONICAL_ALIASES:
        return CANONICAL_ALIASES[cleaned]
    return _default_singular(cleaned)


def category_match_set(name: str) -> frozenset[str]:
    """Every stored spelling that denotes the same category as `name` —
    the canonical form, its plural, and all alias spellings — for SQL
    `IN` matching against catalogs that store plural names."""
    canonical = normalize_category(name)
    if not canonical:
        return frozenset()
    forms = {canonical, pluralize(canonical)}
    forms.update(alias for alias, canon in CANONICAL_ALIASES.items() if canon == canonical)
    return frozenset(forms)


def categories_match(a: str, b: str) -> bool:
    """True when both non-empty names denote the same canonical category."""
    left, right = normalize_category(a), normalize_category(b)
    return bool(left) and bool(right) and left == right
