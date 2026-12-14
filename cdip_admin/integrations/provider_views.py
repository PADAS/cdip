"""Provider views: computed from the routes, never stored.

A provider view is a provider's out-routes plus the return routes that come back to it.
When D -> M and M -> D both exist, the older one is the original and the newer one is the
return, so only the original makes its provider appear in the list.
"""
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery

from accounts.models import AccountProfileOrganization
from core.enums import RoleChoices
from integrations.models import (
    Integration,
    Route,
    RouteConfiguration,
    get_user_integrations_qs,
    get_user_routes_qs,
)

# Rules live on one route and never propagate; everything else in a configuration is a
# shared setting of the provider.
RULE_KEYS = frozenset({"field_mappings"})


def shared_settings(configuration):
    data = (configuration.data if configuration else None) or {}
    return {k: v for k, v in data.items() if k not in RULE_KEYS}


def arrows():
    return Route.objects.filter(
        superseded=False, provider__isnull=False, destination__isnull=False
    )


def with_return_of(queryset):
    """Annotate `return_of_id`: the older route between the same two integrations in the
    opposite direction, which makes this one its return. Ties on `created_at` break by id."""
    older_reverse = Route.objects.filter(
        superseded=False,
        provider_id=OuterRef("destination_id"),
        destination_id=OuterRef("provider_id"),
    ).filter(
        Q(created_at__lt=OuterRef("created_at"))
        | Q(created_at=OuterRef("created_at"), id__lt=OuterRef("id"))
    )
    return queryset.annotate(
        return_of_id=Subquery(older_reverse.order_by("created_at", "id").values("id")[:1])
    )


def return_of(route):
    """The id of the original route `route` returns for, or None."""
    return (
        with_return_of(Route.objects.filter(pk=route.pk))
        .values_list("return_of_id", flat=True)
        .first()
    )


def provider_drafts():
    return Route.objects.filter(
        superseded=False, provider__isnull=False, destination__isnull=True
    )


def destination_drafts():
    return Route.objects.filter(
        superseded=False, provider__isnull=True, destination__isnull=False
    )


def listed_provider_ids():
    """Providers that get an entry: they own an original arrow or a draft."""
    originals = with_return_of(arrows()).filter(return_of_id__isnull=True)
    return Q(id__in=originals.values("provider_id")) | Q(
        id__in=provider_drafts().values("provider_id")
    )


def provider_originals(provider_id, user=None):
    """The provider's out-routes that are not returns, oldest first. With a user, only the
    ones that user may see."""
    routes = arrows().filter(provider_id=provider_id)
    if user is not None:
        routes = routes.filter(pk__in=get_user_routes_qs(user).values("pk"))
    return (
        with_return_of(routes)
        .filter(return_of_id__isnull=True)
        .select_related("configuration")
        .order_by("created_at", "id")
    )


def settings_for_new_route(provider, destination, user):
    """A configuration carrying a copy of the provider's shared settings for a route about
    to be created, or None. A return route (the opposite arrow already exists) and a draft
    get nothing. Settings carry credentials, so they are copied only from routes the user
    may see."""
    if provider is None or destination is None:
        return None
    if arrows().filter(provider=destination, destination=provider).exists():
        return None
    for route in provider_originals(provider.pk, user):
        settings = shared_settings(route.configuration)
        if settings:
            return RouteConfiguration.objects.create(data=settings)
    return None


HIDDEN_END_NAME = "(hidden)"


def auto_route_name(provider_name, destination_name):
    """The name a route gets when nobody names it. `None` is a missing end."""
    return f"{provider_name or '…'} → {destination_name or '…'}"[:200]


def display_route_name(route, visible_ids):
    """The route's name, without another organization's integration name. A generated name is
    rebuilt from the current end names, hiding the ones the user cannot see; a name somebody
    typed is theirs."""
    if not route.name_is_auto:
        return route.name

    def shown(integration):
        if integration is None:
            return None
        return integration.name if integration.pk in visible_ids else HIDDEN_END_NAME

    return auto_route_name(shown(route.provider), shown(route.destination))


def visible_integration_ids(user, integration_ids):
    return set(
        get_user_integrations_qs(user=user)
        .filter(pk__in=integration_ids)
        .values_list("pk", flat=True)
    )


def visible_route_ids(user, routes):
    return set(
        get_user_routes_qs(user=user)
        .filter(pk__in=[r.pk for r in routes])
        .values_list("pk", flat=True)
    )


def _writable(user, routes):
    """Ids of `routes` owned by an organization the user administers. A group can reach
    routes of other organizations that the user may see but not change."""
    if user.is_superuser:
        return {r.pk for r in routes}
    admin_orgs = set(
        AccountProfileOrganization.objects.filter(
            accountprofile__user=user, role=RoleChoices.ADMIN.value
        ).values_list("organization_id", flat=True)
    )
    return {r.pk for r in routes if r.owner_id in admin_orgs}


def group_routes(provider_id):
    """Every route downstream of the provider: its out-routes, their return routes and the
    routes that follow them, however many hops away. `seen` stops cycles such as D -> M -> D."""
    seen = {provider_id}
    frontier = {provider_id}
    routes = {}
    while frontier:
        found = list(arrows().filter(provider_id__in=frontier))
        frontier = set()
        for route in found:
            routes[route.pk] = route
            if route.destination_id not in seen:
                seen.add(route.destination_id)
                frontier.add(route.destination_id)
    return list(routes.values())


def apply_shared_settings(provider_id, settings, user):
    """Write `settings` as the shared settings of every out-route of the provider the user
    can edit, keeping each route's rules. Returns (changed, skipped): the routes written and the
    routes left alone because the user cannot edit them.

    A configuration that a route outside this write also uses (another provider, or a route
    of an organization the user cannot edit) is copied first, so the write never reaches it."""
    originals = list(provider_originals(provider_id))
    writable = _writable(user, originals)
    changed = 0
    copies = {}
    with transaction.atomic():
        for route in originals:
            if route.pk not in writable:
                continue
            if route.configuration is None:
                if not settings:
                    continue
                route.configuration = RouteConfiguration.objects.create(data=dict(settings))
                route.save(update_fields=["configuration"])
                changed += 1
                continue
            # lock the row so a concurrent edit of field_mappings is not overwritten
            configuration = RouteConfiguration.objects.select_for_update().get(
                pk=route.configuration_id
            )
            current = configuration.data or {}
            data = {k: v for k, v in current.items() if k in RULE_KEYS}
            data.update(settings)
            shared_outside = (
                Route.objects.filter(configuration_id=configuration.pk)
                .exclude(pk__in=writable)
                .exists()
            )
            if shared_outside:
                if current == data:
                    continue
                if configuration.pk not in copies:
                    copies[configuration.pk] = RouteConfiguration.objects.create(
                        name=configuration.name, data=data
                    )
                route.configuration = copies[configuration.pk]
                route.save(update_fields=["configuration"])
            elif current != data:
                configuration.data = data
                configuration.save()
            else:
                continue
            changed += 1
    return changed, len(originals) - len(writable)


def set_group_enabled(provider_id, enabled, user):
    """The group switch: write `enabled` on every route downstream of the provider that the
    user can change. Nothing is stored for the group. Returns (changed, skipped): the ids of the
    routes written and the number left alone because the user cannot change them.

    Saves run in provider order, the order each save locks its provider's row in, so two
    overlapping switches cannot wait on each other."""
    routes = sorted(group_routes(provider_id), key=lambda r: (str(r.provider_id), str(r.pk)))
    allowed = _writable(user, routes)
    changed = []
    with transaction.atomic():
        for route in routes:
            if route.pk not in allowed or route.enabled == enabled:
                continue
            route.enabled = enabled
            route.save(update_fields=["enabled"])
            changed.append(route.pk)
    return changed, len(routes) - len(allowed)
