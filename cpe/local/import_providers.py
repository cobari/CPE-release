"""Provider names shared by local previews, host grants and tool schemas."""

from typing import Literal, get_args

OfflineProvider = Literal["cbeta", "nikh-partial", "dunhuang", "dmct", "shijing-net"]
PreviewProvider = Literal["gutenberg", "ndl", "rise", OfflineProvider]

# An offline preview reads a host path. Use the same subset in the GUI and
# path policy so a newly exposed file reader cannot bypass the read roots.
OFFLINE_PROVIDERS: tuple[str, ...] = get_args(OfflineProvider)
PREVIEW_PROVIDERS: tuple[str, ...] = get_args(PreviewProvider)
IMPORT_PROVIDERS = ("portal", "ctp", *PREVIEW_PROVIDERS)
