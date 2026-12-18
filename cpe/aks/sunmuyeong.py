"""Selected AKS Sunmuyeong Deungnok articles from official release 15052764.

The inspected wrapper, container mapping and exclusions are recorded in
docs/research/aks-sunmuyeong-import.md. Line and page markers are layout; a
spacing marker stands for a space, and unverified structures exclude complete
articles instead of disappearing from an accepted body.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from cpe.aks.register import (
    SUNMUYEONG_NAME_ATTRIBUTES,
    RegisterProfile,
    import_register,
)
from cpe.local.releases import ReleaseDocument

_PROFILE = RegisterProfile(
    pk="15052764",
    slug="sunmuyeong",
    book="巡撫營謄錄",
    edition="AKS Jangseogak, release 15052764 (20200929), K2-3335",
    wrapper="escaped_article",
    root_tag="자료",
    id_pattern=re.compile(r"23335_[0-9]{3}_[0-9]{4}"),
    inline_text_tags=frozenset({"duties", "geo", "building"}),
    allow_paragraph=True,
    allow_br=True,
    allow_kspace=True,
    # A name may carry the institute's entity metadata; the attributes are not
    # body text, so they are checked and then left out of the saved string.
    name_attributes=SUNMUYEONG_NAME_ATTRIBUTES,
    strict_title_children=True,
    invalid_type_reason="unsupported_item_structure",
    scope=(
        "Supplied body order; line and page markers are layout, a spacing "
        "marker becomes one space, and notes, unresolved glyphs or "
        "unverified structures exclude whole articles."
    ),
)

BOOK = _PROFILE.book
SOURCE = _PROFILE.source
EDITION = _PROFILE.edition
PREFIX = _PROFILE.prefix


def import_documents(
    found: Iterable[ReleaseDocument], folder: Path
) -> dict[str, object]:
    return import_register(found, folder, _PROFILE)
