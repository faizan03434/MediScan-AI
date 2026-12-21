SUPPORTED_TAXONOMIES = ("6class", "4class")

CANONICAL_6CLASS = (
    "Atopic Dermatitis (AD)",
    "Contact Dermatitis (CD)",
    "Eczema (EC)",
    "Scabies (SC)",
    "Seborrheic Dermatitis (SD)",
    "Tinea Corporis (TC)",
)

CLINICAL_4CLASS = (
    "Dermatitis / Eczema (DE)",
    "Scabies (SC)",
    "Seborrheic Dermatitis (SD)",
    "Tinea Corporis (TC)",
)

TAXONOMY_CLASSES: dict[str, tuple[str, ...]] = {
    "6class": CANONICAL_6CLASS,
    "4class": CLINICAL_4CLASS,
}

FOUR_CLASS_REMAP: dict[str, str] = {
    "Atopic Dermatitis (AD)": "Dermatitis / Eczema (DE)",
    "Contact Dermatitis (CD)": "Dermatitis / Eczema (DE)",
    "Eczema (EC)": "Dermatitis / Eczema (DE)",
    "Scabies (SC)": "Scabies (SC)",
    "Seborrheic Dermatitis (SD)": "Seborrheic Dermatitis (SD)",
    "Tinea Corporis (TC)": "Tinea Corporis (TC)",
}

DEFAULT_EXCLUDED_SOURCES: dict[str, tuple[str, ...]] = {
    "6class": (),
    "4class": ("dermnet_ad",),
}


def get_taxonomy_classes(taxonomy: str) -> tuple[str, ...]:
    if taxonomy not in TAXONOMY_CLASSES:
        raise ValueError(f"Unsupported taxonomy {taxonomy!r}; expected one of {SUPPORTED_TAXONOMIES}")
    return TAXONOMY_CLASSES[taxonomy]


def remap_canonical_class(canonical_class: str, taxonomy: str) -> str:
    if taxonomy not in TAXONOMY_CLASSES:
        raise ValueError(f"Unsupported taxonomy {taxonomy!r}; expected one of {SUPPORTED_TAXONOMIES}")
    if canonical_class not in CANONICAL_6CLASS:
        raise ValueError(f"Unknown canonical skin class: {canonical_class!r}")
    if taxonomy == "6class":
        return canonical_class
    return FOUR_CLASS_REMAP[canonical_class]


def get_default_excluded_sources(taxonomy: str) -> tuple[str, ...]:
    if taxonomy not in DEFAULT_EXCLUDED_SOURCES:
        raise ValueError(f"Unsupported taxonomy {taxonomy!r}; expected one of {SUPPORTED_TAXONOMIES}")
    return DEFAULT_EXCLUDED_SOURCES[taxonomy]
