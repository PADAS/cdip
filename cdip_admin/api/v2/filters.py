import operator
from functools import reduce

from django.db.models import Q
from rest_framework import exceptions as drf_exceptions, filters

from integrations.models.v2.services import get_user_integrations_qs


class CustomizableSearchFilter(filters.SearchFilter):
    """
    This search filter allows specifying the search_fields dynamically with a query parameter
    """
    def get_search_fields(self, view, request):
        if search_fields := request.query_params.get('search_fields'):
            return search_fields.split(",")
        # If the query param is not set, check in the view
        return super().get_search_fields(view, request)


class RouteSearchFilter(CustomizableSearchFilter):
    """Route search where only what the user may see can match.

    A route is visible by its owner, but its ends may belong to another organization: a
    match on the name of an end the user cannot see would tell them that name. The paths
    through the legacy lists only apply to a route with no ends of its own, since a graph
    row keeps stale list rows after it is edited."""

    _LOOKUPS = {"^": "istartswith", "=": "iexact"}

    _ARROW_PATHS = {"data_providers": "provider", "destinations": "destination"}

    def get_search_fields(self, view, request):
        fields = super().get_search_fields(view, request)
        if not request.query_params.get("search_fields"):
            return fields
        # a path the view does not search could walk through a relation the guard cannot see
        allowed = {f.lstrip("^=@$") for f in view.search_fields}
        for name in {f.lstrip("^=@$") for f in fields}:
            if name not in allowed:
                raise drf_exceptions.ValidationError(
                    {"search_fields": f"'{name}' cannot be searched. Use: {', '.join(sorted(allowed))}."}
                )
        return fields

    def _guard(self, field_name, visible):
        if field_name == "name":
            # a generated name carries both end names
            return Q(name_is_auto=False) | (
                (Q(provider__isnull=True) | Q(provider__in=visible))
                & (Q(destination__isnull=True) | Q(destination__in=visible))
            )
        if field_name.startswith("provider__"):
            return Q(provider__in=visible)
        if field_name.startswith("destination__"):
            return Q(destination__in=visible)
        if field_name.startswith(("data_providers__", "destinations__")):
            return Q(provider__isnull=True, destination__isnull=True)
        return Q()

    def filter_queryset(self, request, queryset, view):
        fields = self.get_search_fields(view, request)
        terms = self.get_search_terms(request)
        if not fields or not terms:
            return queryset
        visible = get_user_integrations_qs(request.user).values("pk")
        per_term = []
        for term in terms:
            matches = []
            for field in fields:
                lookup = self._LOOKUPS.get(field[:1], "icontains")
                name = field.lstrip("^=@$")
                matches.append(Q(**{f"{name}__{lookup}": term}) & self._guard(name, visible))
                # a graph row reaches its ends through provider/destination, not the M2Ms
                arrow = self._ARROW_PATHS.get(name.split("__")[0])
                if arrow and "__" in name:
                    arrow_name = f"{arrow}__{name.split('__', 1)[1]}"
                    matches.append(Q(**{f"{arrow_name}__{lookup}": term}) & self._guard(arrow_name, visible))
            per_term.append(reduce(operator.or_, matches))
        return queryset.filter(reduce(operator.and_, per_term)).distinct()
