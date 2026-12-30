"""First metadata lookup for imported books without a provider ID.

The server does not look up books it imports from a watch directory, so this starts a
REPLACE_MISSING refresh for them. A book that is still unlinked after `stuck_after` sweeps
is marked stuck, left out of later sweeps and reported once for manual review.
"""
import os

from .grimmory import unseeded_ids  # module attribute on purpose: tests stub enrich.unseeded_ids
from .grimmory import when_free
from .heal import assert_preconditions

# Sweeps before a book is marked stuck: enough to outlast a short Hardcover outage.
STUCK_AFTER = int(os.environ.get("COLOPHON_ENRICH_STUCK_AFTER", "6"))


def run_enrich(g, store, apply=False, stuck_after=STUCK_AFTER):
    """Sweep once: record observations on apply, drop the stuck, refresh the rest."""
    unseeded = unseeded_ids()
    if apply:
        stuck = set(store.enrich_observe(unseeded, stuck_after))
    else:
        stuck = set(store.enrich_stuck_ids()) & set(unseeded)
    active = [b for b in unseeded if b not in stuck]
    submitted = False
    if apply and active:
        assert_preconditions(g)
        when_free(lambda: g.refresh(active, refresh_covers=True, replace_mode="REPLACE_MISSING"))
        submitted = True
    return {"apply": apply, "unseeded": unseeded, "active": active,
            "stuck": sorted(stuck), "submitted": submitted, "stuck_after": stuck_after}
