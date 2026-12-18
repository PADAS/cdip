"""What is reachable from an integration through routes, in either direction, within a
number of hops. Derived, not stored; nothing here groups routes into a persistent object."""
from django.db.models import Q

from integrations.models import Route

# A request stays bounded however large the connected group is (the largest in
# production has 96 nodes); the response says when the cap applied.
NEIGHBORHOOD_MAX_NODES = 150


def _arrows():
    # Drafts have no second end, and superseded rows are legacy copies of the arrows.
    return Route.objects.filter(
        superseded=False, provider__isnull=False, destination__isnull=False
    )


def _step(frontier):
    """Integration ids one route away from `frontier`, in either direction."""
    reached = set()
    for provider_id, destination_id in _arrows().filter(
        Q(provider_id__in=frontier) | Q(destination_id__in=frontier)
    ).values_list("provider_id", "destination_id"):
        if provider_id in frontier:
            reached.add(destination_id)
        if destination_id in frontier:
            reached.add(provider_id)
    return reached


def get_neighborhood(start_id, hops=None, max_nodes=None):
    """Return ({integration id: hop}, arrows between those integrations, truncated).

    `hops=None` keeps walking until nothing new is reached. One query per hop, so the
    cost follows the length of the walk, not the number of routes."""
    max_nodes = max_nodes or NEIGHBORHOOD_MAX_NODES
    hop_of = {start_id: 0}
    frontier = {start_id}
    truncated = False
    hop = 0
    while frontier and (hops is None or hop < hops):
        hop += 1
        new = _step(frontier) - hop_of.keys()
        room = max_nodes - len(hop_of)
        if len(new) > room:
            truncated = True
            new = set(sorted(new, key=str)[:room])
        hop_of.update({node: hop for node in new})
        frontier = new
    arrows = list(
        _arrows()
        .filter(provider_id__in=hop_of.keys(), destination_id__in=hop_of.keys())
        .order_by("id")
    )
    return hop_of, arrows, truncated
