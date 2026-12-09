"""catalog-gate: local TNS/VSX catalogues with a fail-closed freshness contract.

Why this exists
---------------
A transient pipeline asks one question per candidate: "is there a known TNS
object / VSX variable within N arcsec of this position?"  Asking the live API
per candidate does not scale -- a single night can queue tens of thousands of
questions, the shared rate limiter serialises them, and the API answers 429
long before the batch finishes.

The fields are fixed and objects do not move, so the answer can be cached:
one box/cone search per observed field, one detail call per object ever, then
every candidate is a local great-circle test.

The freshness rule is enforced by the CALLER-facing API, not assumed:
``trusted_cone_search`` returns ``(rows, reason)`` and ``rows`` is ``None``
whenever the catalogue is not evidence (position outside every catalogued
cone, cone never listed, listing too old, unreadable database).  A caller must
then ask the live API -- never read ``None`` as "no known object".
"""

from .catalog_positions import (
    angular_separation_arcsec,
    normalize_sky_coordinates,
    separation_within,
    tns_match_with_position,
)
from .catalog_rate_limit import (
    CatalogRateLimitError,
    CrossProcessIntervalLimiter,
    RateLimitReservation,
)
from .tns_catalogue import cone_search, trusted_cone_search
from .vsx_catalogue import trusted_cone_search as trusted_vsx_cone_search

__version__ = "0.1.0"

__all__ = [
    "CatalogRateLimitError",
    "CrossProcessIntervalLimiter",
    "RateLimitReservation",
    "angular_separation_arcsec",
    "cone_search",
    "normalize_sky_coordinates",
    "separation_within",
    "tns_match_with_position",
    "trusted_cone_search",
    "trusted_vsx_cone_search",
]
