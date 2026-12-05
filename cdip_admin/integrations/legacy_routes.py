from django.db.models import Q


def live_legacy(relation, **conditions):
    """Match through a legacy (many providers, many destinations) route that still delivers.

    A migrated legacy row keeps its RouteProvider and RouteDestination rows (rollback needs
    them), so a bare lookup through `relation` also sees rows that no longer deliver:
    superseded rows, drafts and the old rows behind a graph arrow. Only an untouched legacy
    row counts, the same rule as `Integration.routing_rules`. The conditions are applied to
    that same row, so use this inside a single filter() call.
    """
    live = Q(
        **{
            f"{relation}__provider__isnull": True,
            f"{relation}__legacy_route_id__isnull": True,
            f"{relation}__superseded": False,
        }
    )
    return live & Q(**{f"{relation}__{key}": value for key, value in conditions.items()})
