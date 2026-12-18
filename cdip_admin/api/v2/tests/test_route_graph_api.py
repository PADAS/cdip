"""Routes as arrows (provider -> destination) through the v2 API: the list, the walk with
`integration_id` and `hop`, and the provider group.

Rows are created directly so each test starts from the exact graph it describes.
"""
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from django.urls import reverse
from rest_framework import status

from integrations import neighborhood, route_graph
from integrations.provider_views import auto_route_name
from integrations.models import (
    Integration,
    IntegrationStatus,
    IntegrationType,
    Route,
    RouteConfiguration,
    RouteDestination,
    RouteProvider,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def make_node(integration_type_lotek):
    def _make(owner, name="Node"):
        return Integration.objects.create(
            type=integration_type_lotek,
            owner=owner,
            name=f"{name} {uuid.uuid4().hex[:6]}",
            base_url=f"https://{uuid.uuid4().hex[:8]}.test.org",
        )

    return _make


@pytest.fixture
def make_arrow():
    def _make(provider, destination, *, owner=None, enabled=True, name=None, **kwargs):
        return Route.objects.create(
            owner=owner or provider.owner,
            name=name or f"{provider.name} to {destination.name}",
            provider=provider,
            destination=destination,
            enabled=enabled,
            **kwargs,
        )

    return _make


@pytest.fixture
def make_draft():
    def _make(owner, provider=None, destination=None):
        return Route.objects.create(
            owner=owner,
            name="Draft",
            provider=provider,
            destination=destination,
            enabled=False,
            legacy_route_id=uuid.uuid4(),
        )

    return _make


def routes_url(pk=None):
    return reverse("routes-detail", kwargs={"pk": pk}) if pk else reverse("routes-list")


def walk(api_client, user, integration, **params):
    api_client.force_authenticate(user)
    return api_client.get(routes_url(), {"integration_id": str(integration.id), **params})


def rows(response):
    return response.json()["results"]


def edge_pairs(response):
    return {
        (r["provider"]["id"], r["destination"]["id"])
        for r in rows(response)
        if r["provider"] and r["destination"]
    }


def node_ids(response):
    return {
        end["id"] for r in rows(response) for end in (r["provider"], r["destination"]) if end
    }


# --- reading ------------------------------------------------------------------


def test_list_shows_arrows_drafts_and_legacy_routes_but_not_superseded_ones(
    api_client, org_admin_user, organization, make_node, make_arrow, make_draft
):
    a, b = make_node(organization), make_node(organization)
    arrow = make_arrow(a, b)
    draft = make_draft(organization, provider=a)
    legacy = Route.objects.create(owner=organization, name="legacy")
    RouteProvider.objects.create(route=legacy, integration=a)
    RouteDestination.objects.create(route=legacy, integration=b)
    superseded = Route.objects.create(owner=organization, name="old", superseded=True)
    api_client.force_authenticate(org_admin_user)

    response = api_client.get(routes_url())

    assert response.status_code == status.HTTP_200_OK, response.content
    by_id = {r["id"]: r for r in response.json()["results"]}
    # a legacy route not yet migrated is a group of its own
    assert set(by_id) == {str(arrow.id), str(draft.id), str(legacy.id)}
    assert str(superseded.id) not in by_id
    shown = by_id[str(arrow.id)]
    assert shown["provider"]["id"] == str(a.id)
    assert shown["destination"]["id"] == str(b.id)
    assert shown["enabled"] is True and shown["is_draft"] is False
    # the routing contract: the same lists, with one element each
    assert [p["id"] for p in shown["data_providers"]] == [str(a.id)]
    assert [d["id"] for d in shown["destinations"]] == [str(b.id)]
    assert by_id[str(draft.id)]["is_draft"] is True
    assert by_id[str(draft.id)]["destination"] is None
    assert [d["id"] for d in by_id[str(legacy.id)]["destinations"]] == [str(b.id)]


def test_list_can_be_filtered_by_provider_and_destination_for_arrows_and_legacy_routes(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b, c = make_node(organization), make_node(organization), make_node(organization)
    arrow = make_arrow(a, b)
    legacy = Route.objects.create(owner=organization, name="legacy")
    RouteProvider.objects.create(route=legacy, integration=a)
    RouteDestination.objects.create(route=legacy, integration=c)
    api_client.force_authenticate(org_admin_user)

    by_provider = api_client.get(routes_url(), {"provider": str(a.id)}).json()["results"]
    by_destination = api_client.get(routes_url(), {"destination": str(b.id)}).json()["results"]
    by_url = api_client.get(routes_url(), {"destination_url": c.base_url}).json()["results"]

    assert {r["id"] for r in by_provider} == {str(arrow.id), str(legacy.id)}
    assert [r["id"] for r in by_destination] == [str(arrow.id)]
    assert [r["id"] for r in by_url] == [str(legacy.id)]
    assert api_client.get(routes_url(), {"provider": "not-a-uuid"}).json()["results"] == []


# --- writing ------------------------------------------------------------------


@pytest.mark.parametrize("who", ["superuser", "org_admin_user"])
def test_create_an_arrow_stores_two_ends_and_no_m2m_rows(
    request, api_client, organization, make_node, who
):
    user = request.getfixturevalue(who)
    a, b = make_node(organization), make_node(organization)
    api_client.force_authenticate(user)

    response = api_client.post(
        routes_url(),
        data={"provider": str(a.id), "destination": str(b.id), "notes": "inreach"},
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    route = Route.objects.get(id=response.json()["id"])
    assert (route.provider, route.destination) == (a, b)
    assert route.enabled is True and route.notes == "inreach"
    assert route.owner == organization  # the provider's organization
    assert route.name == f"{a.name} → {b.name}"
    assert not RouteProvider.objects.filter(route=route).exists()
    assert not RouteDestination.objects.filter(route=route).exists()
    assert response.json()["data_providers"] == [str(a.id)]
    assert response.json()["destinations"] == [str(b.id)]


def test_create_with_configuration_validates_field_mappings_against_the_pair(
    api_client, org_admin_user, organization, make_node
):
    a, b, stranger = make_node(organization), make_node(organization), make_node(organization)
    api_client.force_authenticate(org_admin_user)

    ok = api_client.post(
        routes_url(),
        data={
            "provider": str(a.id),
            "destination": str(b.id),
            "configuration": {
                "name": "cfg",
                "data": {"field_mappings": {str(a.id): {"obv": {str(b.id): {"default": "x", "destination_field": "title"}}}}},
            },
        },
        format="json",
    )
    bad = api_client.post(
        routes_url(),
        data={
            "provider": str(a.id),
            "destination": str(stranger.id),
            "configuration": {
                "name": "cfg",
                "data": {"field_mappings": {str(a.id): {"obv": {str(b.id): {"default": "x", "destination_field": "title"}}}}},
            },
        },
        format="json",
    )

    assert ok.status_code == status.HTTP_201_CREATED, ok.content
    assert bad.status_code == status.HTTP_400_BAD_REQUEST, bad.content


def test_cannot_create_an_arrow_as_org_viewer(api_client, org_viewer_user, organization, make_node):
    a, b = make_node(organization), make_node(organization)
    api_client.force_authenticate(org_viewer_user)

    response = api_client.post(
        routes_url(), data={"provider": str(a.id), "destination": str(b.id)}, format="json"
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert not Route.objects.filter(provider=a).exists()


def test_cannot_create_an_arrow_with_an_integration_of_another_organization(
    api_client, org_admin_user, organization, other_organization, make_node
):
    mine, theirs = make_node(organization), make_node(other_organization)
    api_client.force_authenticate(org_admin_user)

    as_destination = api_client.post(
        routes_url(), data={"provider": str(mine.id), "destination": str(theirs.id)}, format="json"
    )
    as_provider = api_client.post(
        routes_url(), data={"provider": str(theirs.id), "destination": str(mine.id)}, format="json"
    )

    assert as_destination.status_code == status.HTTP_400_BAD_REQUEST
    # the route would belong to the other organization, where this user is not an admin
    assert as_provider.status_code == status.HTTP_403_FORBIDDEN
    assert not Route.objects.filter(provider__isnull=False).exists()


def test_a_second_route_for_the_same_pair_is_a_conflict(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    make_arrow(a, b)
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(
        routes_url(), data={"provider": str(a.id), "destination": str(b.id)}, format="json"
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert Route.objects.filter(provider=a, destination=b).count() == 1


def test_two_requests_creating_the_same_pair_get_a_conflict_from_the_unique_constraint(
    api_client, org_admin_user, organization, make_node, make_arrow, monkeypatch
):
    from api.v2 import serializers as v2_serializers

    a, b = make_node(organization), make_node(organization)
    make_arrow(a, b)
    # The other request committed after this one validated: the clash check sees nothing.
    monkeypatch.setattr(
        v2_serializers.RouteCreateUpdateSerializer,
        "_validate_graph_shape",
        lambda self, attrs: {**attrs, "owner": organization, "name": "racing"},
    )
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(
        routes_url(), data={"provider": str(a.id), "destination": str(b.id)}, format="json"
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert Route.objects.filter(provider=a, destination=b).count() == 1


def test_moving_an_arrow_onto_an_existing_pair_is_a_conflict(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b, c = make_node(organization), make_node(organization), make_node(organization)
    make_arrow(a, b)
    moving = make_arrow(a, c)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(routes_url(moving.id), data={"destination": str(b.id)}, format="json")

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    moving.refresh_from_db()
    assert moving.destination == c


def test_an_integration_cannot_be_routed_to_itself(
    api_client, org_admin_user, organization, make_node
):
    a = make_node(organization)
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(
        routes_url(), data={"provider": str(a.id), "destination": str(a.id)}, format="json"
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


@pytest.mark.parametrize(
    "data, expected",
    [
        # no end: the organization cannot be resolved, so there is nobody to authorize
        ({}, status.HTTP_403_FORBIDDEN),
        ({"enabled": True}, status.HTTP_403_FORBIDDEN),
        ({"provider": "p", "data_providers": ["p"]}, status.HTTP_400_BAD_REQUEST),
        ({"destination": "d", "destinations": ["d"]}, status.HTTP_400_BAD_REQUEST),
    ],
    ids=["no end", "nothing but enabled", "provider and data_providers", "destination and destinations"],
)
def test_create_rejects_a_body_that_is_neither_an_arrow_nor_a_legacy_route(
    api_client, org_admin_user, organization, make_node, data, expected
):
    a, b = make_node(organization), make_node(organization)
    ids = {"p": str(a.id), "d": str(b.id)}
    body = {
        k: ids.get(v, v) if isinstance(v, str) else [ids.get(i, i) for i in v] if isinstance(v, list) else v
        for k, v in data.items()
    }
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(routes_url(), data=body, format="json")

    assert response.status_code == expected, response.content
    assert not Route.objects.exists()


def test_legacy_create_with_lists_still_works(
    api_client, org_admin_user, organization, make_node
):
    a, b = make_node(organization), make_node(organization)
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(
        routes_url(),
        data={
            "name": "legacy",
            "owner": str(organization.id),
            "data_providers": [str(a.id)],
            "destinations": [str(b.id)],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    route = Route.objects.get(id=response.json()["id"])
    assert route.provider is None and route.is_graph_row is False
    assert list(route.data_providers.all()) == [a]


def test_an_arrow_does_not_accept_the_legacy_lists_and_a_legacy_route_does_not_accept_ends(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    arrow = make_arrow(a, b)
    legacy = Route.objects.create(owner=organization, name="legacy")
    RouteProvider.objects.create(route=legacy, integration=a)
    api_client.force_authenticate(org_admin_user)

    on_arrow = api_client.patch(routes_url(arrow.id), data={"destinations": [str(b.id)]}, format="json")
    on_legacy = api_client.patch(routes_url(legacy.id), data={"destination": str(b.id)}, format="json")

    assert on_arrow.status_code == status.HTTP_400_BAD_REQUEST, on_arrow.content
    assert on_legacy.status_code == status.HTTP_400_BAD_REQUEST, on_legacy.content


# --- drafts -------------------------------------------------------------------


def test_a_route_with_one_end_is_stored_as_a_disabled_draft(
    api_client, org_admin_user, organization, make_node
):
    a = make_node(organization)
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(routes_url(), data={"provider": str(a.id)}, format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    route = Route.objects.get(id=response.json()["id"])
    assert route.provider == a and route.destination is None
    assert route.enabled is False and route.is_draft


def test_a_draft_cannot_be_enabled_until_it_has_both_ends(
    api_client, org_admin_user, organization, make_node, make_draft
):
    a, b = make_node(organization), make_node(organization)
    draft = make_draft(organization, provider=a)
    api_client.force_authenticate(org_admin_user)

    too_early = api_client.patch(routes_url(draft.id), data={"enabled": True}, format="json")
    completed = api_client.patch(routes_url(draft.id), data={"destination": str(b.id)}, format="json")
    enabled = api_client.patch(routes_url(draft.id), data={"enabled": True}, format="json")

    assert too_early.status_code == status.HTTP_400_BAD_REQUEST, too_early.content
    assert completed.status_code == status.HTTP_200_OK, completed.content
    assert completed.json()["enabled"] is False  # completing is not enabling
    assert enabled.status_code == status.HTTP_200_OK, enabled.content
    draft.refresh_from_db()
    assert (draft.provider, draft.destination, draft.enabled) == (a, b, True)
    assert draft.is_draft is False


def test_removing_an_end_from_an_enabled_arrow_is_refused(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    arrow = make_arrow(a, b)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(routes_url(arrow.id), data={"destination": None}, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    arrow.refresh_from_db()
    assert arrow.destination == b


def test_editing_a_draft_keeps_it_a_draft_and_writing_back_the_same_values_is_fine(
    api_client, org_admin_user, organization, make_node, make_draft
):
    a = make_node(organization)
    draft = make_draft(organization, provider=a)
    api_client.force_authenticate(org_admin_user)
    body = {"provider": str(a.id), "destination": None, "enabled": False, "notes": "wip"}

    first = api_client.patch(routes_url(draft.id), data=body, format="json")
    second = api_client.patch(routes_url(draft.id), data=body, format="json")

    assert first.status_code == second.status_code == status.HTTP_200_OK, second.content
    draft.refresh_from_db()
    assert draft.notes == "wip" and draft.is_draft


def test_drafts_and_arrows_of_another_organization_are_not_reachable(
    api_client,
    org_admin_user,
    org_viewer_user,
    org_admin_user_2,
    superuser,
    other_organization,
    make_node,
    make_arrow,
    make_draft,
):
    theirs = make_node(other_organization)
    their_draft = make_draft(other_organization, provider=theirs)
    their_arrow = make_arrow(theirs, make_node(other_organization))

    for user in (org_admin_user, org_viewer_user):
        api_client.force_authenticate(user)
        listed = {r["id"] for r in api_client.get(routes_url()).json()["results"]}
        assert not listed & {str(their_draft.id), str(their_arrow.id)}
        assert api_client.get(routes_url(their_draft.id)).status_code == status.HTTP_404_NOT_FOUND
        assert api_client.get(routes_url(their_arrow.id)).status_code == status.HTTP_404_NOT_FOUND
    api_client.force_authenticate(org_admin_user)
    assert (
        api_client.patch(routes_url(their_draft.id), data={"notes": "x"}, format="json").status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert api_client.delete(routes_url(their_arrow.id)).status_code == status.HTTP_403_FORBIDDEN
    their_draft.refresh_from_db()
    assert their_draft.notes == ""

    for user in (org_admin_user_2, superuser):
        api_client.force_authenticate(user)
        listed = {r["id"] for r in api_client.get(routes_url()).json()["results"]}
        assert {str(their_draft.id), str(their_arrow.id)} <= listed


def test_org_viewer_cannot_edit_a_draft(
    api_client, org_viewer_user, organization, make_node, make_draft
):
    draft = make_draft(organization, provider=make_node(organization))
    api_client.force_authenticate(org_viewer_user)

    response = api_client.patch(routes_url(draft.id), data={"notes": "x"}, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN


# --- GUNDI-5694: disabling a return route leaves the original alone -----------


def test_disabling_the_return_route_does_not_touch_the_original_multi_destination_routes(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b1, b2 = make_node(organization), make_node(organization), make_node(organization)
    a_to_b1, a_to_b2, b1_to_a = make_arrow(a, b1), make_arrow(a, b2), make_arrow(b1, a)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(routes_url(b1_to_a.id), data={"enabled": False}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert Route.objects.filter(id__in=[a_to_b1.id, a_to_b2.id], enabled=True).count() == 2
    b1_to_a.refresh_from_db()
    assert b1_to_a.enabled is False  # kept, with its configuration, not deleted
    assert {r.pk for r in a.routing_rules} == {a_to_b1.pk, a_to_b2.pk}
    assert {d.pk for d in a.destinations} == {b1.pk, b2.pk}
    assert list(b1.routing_rules) == []


def test_enabling_it_again_brings_the_return_route_back_with_the_same_row(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    make_arrow(a, b)
    back = make_arrow(b, a, enabled=False, notes="why it was off")
    api_client.force_authenticate(org_admin_user)

    api_client.patch(routes_url(back.id), data={"enabled": True}, format="json")

    assert list(b.routing_rules) == [back]
    back.refresh_from_db()
    assert back.notes == "why it was off"


# --- what routing reads --------------------------------------------------------


def test_connection_serves_only_enabled_arrows_as_routing_rules(
    api_client, org_admin_user, organization, make_node, make_arrow, make_draft
):
    a, b, c, d = (make_node(organization) for _ in range(4))
    on = make_arrow(a, b)
    make_arrow(a, c, enabled=False)
    make_draft(organization, provider=a, destination=None)
    make_draft(organization, provider=None, destination=d)
    api_client.force_authenticate(org_admin_user)

    response = api_client.get(reverse("connections-detail", kwargs={"pk": a.id}))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert [r["id"] for r in response.json()["routing_rules"]] == [str(on.id)]
    assert [d["id"] for d in response.json()["destinations"]] == [str(b.id)]


def test_connection_lists_routing_rules_oldest_route_first(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b, c, d = (make_node(organization) for _ in range(4))
    routes = [make_arrow(a, b), make_arrow(a, c), make_arrow(a, d)]
    # created in one order, aged in the reverse: the first is the oldest
    for age, route in enumerate(reversed(routes)):
        Route.objects.filter(pk=route.pk).update(created_at=timezone.now() - timedelta(days=age))
    api_client.force_authenticate(org_admin_user)

    response = api_client.get(reverse("connections-detail", kwargs={"pk": a.id}))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert [r["id"] for r in response.json()["routing_rules"]] == [str(r.id) for r in routes]


def test_an_arrow_is_served_with_one_provider_one_destination_and_its_own_configuration(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    configuration = RouteConfiguration.objects.create(
        name="cfg", data={"field_mappings": {str(a.id): {"obv": {str(b.id): {"destination_field": "event_type", "default": "x"}}}}}
    )
    arrow = make_arrow(a, b, configuration=configuration)
    api_client.force_authenticate(org_admin_user)

    body = api_client.get(routes_url(arrow.id)).json()

    assert [p["id"] for p in body["data_providers"]] == [str(a.id)]
    assert [d["id"] for d in body["destinations"]] == [str(b.id)]
    assert body["configuration"]["data"] == configuration.data
    assert body["filters"] == {}


def test_after_the_migration_routing_reads_the_arrows_and_after_rollback_the_legacy_routes(
    make_node, organization
):
    provider, d1, d2 = make_node(organization), make_node(organization), make_node(organization)
    hyper = Route.objects.create(owner=organization, name="hyper")
    RouteProvider.objects.create(route=hyper, integration=provider)
    RouteDestination.objects.bulk_create(
        [RouteDestination(route=hyper, integration=d) for d in (d1, d2)]
    )
    Integration.objects.filter(pk=provider.pk).update(default_route=hyper)
    assert [r.pk for r in provider.routing_rules] == [hyper.pk]

    route_graph.apply_plan(route_graph.build_plan())

    rules = list(provider.routing_rules)
    assert hyper.pk not in {r.pk for r in rules}
    assert {(r.provider_id, r.destination_id) for r in rules} == {
        (provider.pk, d1.pk),
        (provider.pk, d2.pk),
    }
    assert {d.pk for d in provider.destinations} == {d1.pk, d2.pk}

    route_graph.rollback(force=True)

    assert [r.pk for r in provider.routing_rules] == [hyper.pk]


def test_a_migrated_one_to_one_route_obeys_enabled_even_though_it_keeps_its_m2m_rows(
    make_node, organization
):
    provider, destination = make_node(organization), make_node(organization)
    route = Route.objects.create(owner=organization, name="1x1")
    RouteProvider.objects.create(route=route, integration=provider)
    RouteDestination.objects.create(route=route, integration=destination)
    Integration.objects.filter(pk=provider.pk).update(default_route=route)
    route_graph.apply_plan(route_graph.build_plan())

    Route.objects.filter(pk=route.pk).update(enabled=False)

    assert list(provider.routing_rules) == []
    assert list(provider.destinations) == []


# --- GET /v2/routes/?integration_id= --------------------------------------------


def test_the_routes_of_a_star_come_with_both_directions_and_their_hop(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    hub = make_node(organization)
    spokes = [make_node(organization) for _ in range(3)]
    for s in spokes:
        make_arrow(hub, s)
    back = make_arrow(spokes[0], hub)

    response = walk(api_client, org_admin_user, spokes[1])

    assert response.status_code == status.HTTP_200_OK, response.content
    assert node_ids(response) == {str(n.id) for n in [hub, *spokes]}
    assert len(rows(response)) == 4
    assert response.json()["truncated"] is False
    shown = {r["id"]: r for r in rows(response)}
    assert shown[str(back.id)]["return_of"] == str(Route.objects.get(provider=hub, destination=spokes[0]).id)
    assert shown[str(back.id)]["hop"] == 2
    assert [r["hop"] for r in rows(response)] == sorted(r["hop"] for r in rows(response))
    assert rows(response)[0]["provider"]["id"] == str(hub.id)


def test_a_walk_follows_a_chain_in_both_directions(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b, c = make_node(organization), make_node(organization), make_node(organization)
    make_arrow(a, b)
    make_arrow(b, c)

    from_start = walk(api_client, org_admin_user, a)
    from_end = walk(api_client, org_admin_user, c)

    assert node_ids(from_start) == node_ids(from_end) == {str(n.id) for n in (a, b, c)}
    assert edge_pairs(from_end) == {(str(a.id), str(b.id)), (str(b.id), str(c.id))}


def test_groups_that_are_not_connected_stay_apart(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b, c, d, e = (make_node(organization) for _ in range(5))
    for pair in ((a, b), (b, a), (a, c), (d, e)):
        make_arrow(*pair)

    first = walk(api_client, org_admin_user, a)
    second = walk(api_client, org_admin_user, e)

    assert node_ids(first) == {str(n.id) for n in (a, b, c)}
    assert node_ids(second) == {str(d.id), str(e.id)}
    assert edge_pairs(second) == {(str(d.id), str(e.id))}


def test_a_cycle_does_not_loop_and_lists_each_route_once(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    make_arrow(a, b)
    make_arrow(b, a)

    response = walk(api_client, org_admin_user, a)

    assert len(rows(response)) == 2
    assert [r["hop"] for r in rows(response)] == [1, 1]


def test_an_integration_with_no_routes_has_no_rows(api_client, org_admin_user, organization, make_node):
    response = walk(api_client, org_admin_user, make_node(organization))

    assert response.status_code == status.HTTP_200_OK
    assert rows(response) == []


def test_disabled_routes_are_walked_and_the_drafts_of_the_integration_are_listed_but_not_followed(
    api_client, org_admin_user, organization, make_node, make_arrow, make_draft
):
    a, b, c, d = (make_node(organization) for _ in range(4))
    off = make_arrow(a, b, enabled=False)
    provider_draft = make_draft(organization, provider=a)
    destination_draft = make_draft(organization, destination=a)
    make_draft(organization, provider=c)
    make_arrow(a, d, superseded=True)

    response = walk(api_client, org_admin_user, a)

    assert node_ids(response) == {str(a.id), str(b.id)}
    by_id = {r["id"]: r for r in rows(response)}
    assert set(by_id) == {str(off.id), str(provider_draft.id), str(destination_draft.id)}
    assert by_id[str(off.id)]["enabled"] is False
    assert by_id[str(provider_draft.id)]["is_draft"] is True


def test_include_returns_false_leaves_the_return_routes_out(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, m = make_node(organization), make_node(organization)
    original = make_arrow(d, m)
    back = make_arrow(m, d)

    with_returns = walk(api_client, org_admin_user, d)
    without = walk(api_client, org_admin_user, d, include_returns="false")

    assert {r["id"] for r in rows(with_returns)} == {str(original.id), str(back.id)}
    assert {r["id"] for r in rows(without)} == {str(original.id)}
    assert rows(without)[0]["return_of"] is None


def test_integrations_of_another_organization_are_ids_only_and_their_routes_keep_the_graph_connected(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    mine, theirs, beyond = make_node(organization), make_node(other_organization), make_node(organization)
    make_arrow(mine, theirs, owner=other_organization)
    visible = make_arrow(theirs, beyond, owner=organization)

    response = walk(api_client, org_admin_user, mine)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert node_ids(response) == {str(n.id) for n in (mine, theirs, beyond)}
    hidden_route = next(r for r in rows(response) if r["id"] is None)
    # a route of another organization: its ends are shown, nothing else
    assert hidden_route == {
        "id": None,
        "provider": {"id": str(mine.id)},
        "destination": {"id": str(theirs.id)},
        "return_of": None,
        "hop": 1,
    }
    shown = next(r for r in rows(response) if r["id"] == str(visible.id))
    assert shown["provider"] == {"id": str(theirs.id)}
    assert [i["id"] for i in shown["data_providers"]] == []


def test_the_routes_of_an_integration_the_user_cannot_see_are_not_found(
    api_client, org_admin_user, other_organization, make_node
):
    response = walk(api_client, org_admin_user, make_node(other_organization))

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_walk_permissions(
    api_client, org_viewer_user, org_admin_user_2, superuser, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    make_arrow(a, b)

    assert walk(api_client, org_viewer_user, a).status_code == status.HTTP_200_OK
    assert walk(api_client, superuser, a).status_code == status.HTTP_200_OK
    assert walk(api_client, org_admin_user_2, a).status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("value", ["", "nope"])
def test_the_walk_requires_a_valid_integration_id(api_client, org_admin_user, value):
    api_client.force_authenticate(org_admin_user)

    response = api_client.get(routes_url(), {"integration_id": value})

    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_a_walk_larger_than_the_cap_is_truncated_and_says_so(
    api_client, org_admin_user, organization, make_node, make_arrow, monkeypatch
):
    monkeypatch.setattr(neighborhood, "NEIGHBORHOOD_MAX_NODES", 5)
    chain = [make_node(organization) for _ in range(8)]
    for left, right in zip(chain, chain[1:]):
        make_arrow(left, right)

    response = walk(api_client, org_admin_user, chain[0])

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["truncated"] is True
    assert len(node_ids(response)) == 5
    assert str(chain[0].id) in node_ids(response)


def test_a_star_of_about_a_hundred_nodes_fits_under_the_default_cap(
    api_client, org_admin_user, organization, make_node
):
    hub = make_node(organization)
    Integration.objects.bulk_create(
        [
            Integration(
                type=hub.type, owner=organization, name=f"leaf {i}", base_url=f"https://l{i}.test.org"
            )
            for i in range(95)
        ]
    )
    leaves = list(Integration.objects.filter(name__startswith="leaf "))
    Route.objects.bulk_create(
        [
            Route(owner=organization, name=f"r{i}", provider=hub, destination=leaf)
            for i, leaf in enumerate(leaves)
        ]
    )

    response = walk(api_client, org_admin_user, leaves[0])

    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(node_ids(response)) == 96
    assert len(rows(response)) == 95
    assert response.json()["truncated"] is False


def test_hop_limits_the_walk_and_each_route_says_how_far_it_is(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    chain = [make_node(organization) for _ in range(4)]
    for left, right in zip(chain, chain[1:]):
        make_arrow(left, right)

    response = walk(api_client, org_admin_user, chain[0], hop=2)

    assert [(r["destination"]["id"], r["hop"]) for r in rows(response)] == [
        (str(chain[1].id), 1),
        (str(chain[2].id), 2),
    ]


@pytest.mark.parametrize("params", [{"hop": "0"}, {"hop": "x"}])
def test_the_walk_rejects_an_invalid_hop(api_client, org_admin_user, organization, make_node, params):
    response = walk(api_client, org_admin_user, make_node(organization), **params)

    assert response.status_code == status.HTTP_400_BAD_REQUEST


# --- GET /v2/routes/: one provider view per provider -----------------------------


def providers_in(response):
    return [r["provider"]["id"] for r in rows(response)]


def counts(response):
    body = response.json()
    return {"changed": body["changed"], "skipped": body["skipped"]}


def listing(api_client, user, **params):
    api_client.force_authenticate(user)
    return api_client.get(routes_url(), params)


def test_the_list_has_every_route_of_a_provider_and_its_returns_under_that_provider(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, p, m = (make_node(organization) for _ in range(3))
    to_p, to_m, back = make_arrow(d, p), make_arrow(d, m), make_arrow(m, d)

    response = listing(api_client, org_admin_user)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["count"] == 1
    by_id = {r["id"]: r for r in rows(response)}
    assert set(by_id) == {str(to_p.id), str(to_m.id), str(back.id)}
    assert by_id[str(back.id)]["return_of"] == str(to_m.id)
    assert by_id[str(to_p.id)]["return_of"] is None


def test_the_older_of_two_opposite_routes_is_the_original(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    first, second = make_node(organization), make_node(organization)
    older = make_arrow(second, first)
    newer = make_arrow(first, second)

    by_id = {r["id"]: r for r in rows(listing(api_client, org_admin_user))}

    assert by_id[str(older.id)]["return_of"] is None
    assert by_id[str(newer.id)]["return_of"] == str(older.id)


def test_a_provider_draft_is_listed_and_a_destination_draft_is_not(
    api_client, org_admin_user, organization, make_node, make_draft
):
    provider, destination = make_node(organization), make_node(organization)
    draft = make_draft(organization, provider=provider)
    make_draft(organization, destination=destination)

    result = rows(listing(api_client, org_admin_user))

    assert [r["id"] for r in result] == [str(draft.id)]


def test_a_page_counts_providers_and_never_splits_one(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    providers = [make_node(organization, f"P{i}") for i in range(3)]
    targets = [make_node(organization) for _ in range(4)]
    for provider in providers:
        for target in targets:
            make_arrow(provider, target)
    make_arrow(targets[0], providers[0])

    first = listing(api_client, org_admin_user, pager="page", page_size=2)
    second = listing(api_client, org_admin_user, pager="page", page_size=2, page=2)

    assert first.json()["count"] == 3
    assert len(rows(first)) + len(rows(second)) == 12 + 1
    # a return travels with the provider of the original it returns for
    group_of = lambda r: r["destination"]["id"] if r["return_of"] else r["provider"]["id"]
    on_first = {group_of(r) for r in rows(first)}
    on_second = {group_of(r) for r in rows(second)}
    assert len(on_first) == 2 and len(on_second) == 1 and not on_first & on_second
    assert on_first | on_second == {str(p.id) for p in providers}


def test_a_page_never_holds_more_than_a_hundred_providers(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    target = make_node(organization)
    for _ in range(101):
        make_arrow(make_node(organization), target)

    response = listing(api_client, org_admin_user, pager="page", page_size=500)

    assert response.json()["count"] == 101
    assert len(rows(response)) == 100


def test_an_automatic_name_does_not_show_an_integration_the_user_cannot_see(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    mine, theirs = make_node(organization), make_node(other_organization)
    route = make_arrow(mine, theirs, name=auto_route_name(mine.name, theirs.name), name_is_auto=True)
    api_client.force_authenticate(org_admin_user)

    listed = next(r for r in rows(listing(api_client, org_admin_user)) if r["id"] == str(route.id))
    detail = api_client.get(routes_url(route.id))

    expected = f"{mine.name} → (hidden)"
    assert listed["name"] == expected
    assert detail.json()["name"] == expected
    route.refresh_from_db()
    assert theirs.name in route.name  # stored as is; the reading is what changes


def test_an_automatic_name_is_kept_for_those_who_see_both_ends_and_a_typed_name_always(
    api_client, org_admin_user, superuser, organization, other_organization, make_node, make_arrow
):
    mine, theirs, third = make_node(organization), make_node(other_organization), make_node(organization)
    automatic = make_arrow(mine, theirs, name=auto_route_name(mine.name, theirs.name), name_is_auto=True)
    typed = make_arrow(mine, third, name=f"{third.name} secret plan")

    as_superuser = {r["id"]: r["name"] for r in rows(listing(api_client, superuser))}
    as_admin = {r["id"]: r["name"] for r in rows(listing(api_client, org_admin_user))}

    assert as_superuser[str(automatic.id)] == automatic.name
    assert as_admin[str(typed.id)] == typed.name


def test_the_list_orders_providers_by_name_and_filters_by_owner_and_search(
    api_client, superuser, organization, other_organization, make_node, make_arrow
):
    a, b = make_node(organization, "Alpha"), make_node(other_organization, "Beta")
    target = make_node(organization, "Target")
    make_arrow(b, make_node(other_organization))
    make_arrow(a, target)

    everything = listing(api_client, superuser)
    by_owner = listing(api_client, superuser, owner=str(organization.id))

    assert providers_in(everything)[0] == str(a.id)
    assert set(providers_in(by_owner)) == {str(a.id)}


@pytest.fixture
def typed_nodes(organization, make_node, integration_type_lotek):
    """A provider of each of two types, each sending to a destination of its own type."""
    other_type = IntegrationType.objects.create(name="Other type", value="other_type")
    a, b = make_node(organization, "Alpha"), make_node(organization, "Beta")
    b.type = other_type
    b.save()
    return a, b, other_type


def test_the_list_can_be_filtered_by_provider_type_and_still_shows_every_route_of_the_provider(
    api_client, org_admin_user, organization, make_node, make_arrow, typed_nodes
):
    a, b, _ = typed_nodes
    one, two = make_node(organization), make_node(organization)
    make_arrow(a, one)
    make_arrow(a, two)
    make_arrow(b, one)

    response = listing(api_client, org_admin_user, provider_type__in=a.type.value)

    assert set(providers_in(response)) == {str(a.id)}
    assert len(rows(response)) == 2
    assert response.json()["count"] == 1


def test_the_list_can_be_filtered_by_the_type_of_a_destination(
    api_client, org_admin_user, organization, make_node, make_arrow, typed_nodes
):
    a, b, other_type = typed_nodes
    plain = make_node(organization)
    make_arrow(a, b)  # a sends to a destination of the other type
    make_arrow(b, plain)

    response = listing(api_client, org_admin_user, destination_type__in=other_type.value)

    assert set(providers_in(response)) == {str(a.id)}


def test_the_list_can_be_filtered_by_destination_url_with_the_provider_view_switch(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    target, other = make_node(organization), make_node(organization)
    make_arrow(a, target)
    make_arrow(a, other)
    make_arrow(b, other)

    flat = listing(api_client, org_admin_user, destination_url=target.base_url)
    grouped = listing(api_client, org_admin_user, destination_url=target.base_url, view="provider")

    assert [r["destination"]["id"] for r in rows(flat)] == [str(target.id)]
    assert set(providers_in(grouped)) == {str(a.id)}
    assert len(rows(grouped)) == 2  # both routes of the provider, not only the matching one


def test_the_list_can_be_filtered_by_the_health_of_the_provider(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    healthy, broken, target = make_node(organization), make_node(organization), make_node(organization)
    make_arrow(healthy, target)
    make_arrow(broken, target)
    IntegrationStatus.objects.update_or_create(integration=broken, defaults={"status": "unhealthy"})

    response = listing(api_client, org_admin_user, status="unhealthy")

    assert set(providers_in(response)) == {str(broken.id)}


def test_an_integration_of_another_organization_is_only_an_id_in_a_route_row(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    mine, theirs = make_node(organization), make_node(other_organization)
    route = make_arrow(mine, theirs, name=auto_route_name(mine.name, theirs.name), name_is_auto=True)
    api_client.force_authenticate(org_admin_user)

    listed = next(r for r in rows(listing(api_client, org_admin_user)) if r["id"] == str(route.id))
    detail = api_client.get(routes_url(route.id)).json()

    for row in (listed, detail):
        assert row["destination"] == {"id": str(theirs.id)}
        assert row["destinations"] == []
        assert row["provider"]["name"] == mine.name
        assert [p["id"] for p in row["data_providers"]] == [str(mine.id)]
        assert theirs.name not in str(row)


def test_search_does_not_match_the_name_of_an_integration_the_user_cannot_see(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    mine, theirs = make_node(organization, "Mine"), make_node(other_organization, "Hidden-Name")
    make_arrow(mine, theirs, name="plain")

    by_foreign_name = listing(api_client, org_admin_user, search="Hidden-Name")
    by_own_name = listing(api_client, org_admin_user, search=mine.name)

    assert rows(by_foreign_name) == []
    assert len(rows(by_own_name)) == 1


def test_a_destination_filter_does_not_match_the_stale_list_rows_of_an_edited_arrow(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b, c = make_node(organization), make_node(organization), make_node(organization)
    moved = make_arrow(a, c)
    RouteDestination.objects.create(route=moved, integration=b)

    response = listing(api_client, org_admin_user, destination_url=b.base_url)

    assert rows(response) == []


def test_a_destination_type_filter_looks_at_what_a_provider_sends_not_at_its_returns(
    api_client, org_admin_user, organization, make_arrow, typed_nodes
):
    a, b, _ = typed_nodes
    make_arrow(a, b)
    make_arrow(b, a)  # the return: it ends at a node of a's type

    response = listing(api_client, org_admin_user, destination_type__in=a.type.value)

    assert rows(response) == []


def test_connections_are_found_by_the_name_of_an_arrow_destination(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization, "Findable")
    make_arrow(a, b)
    api_client.force_authenticate(org_admin_user)

    response = api_client.get(reverse("connections-list"), {"search": "Findable"})

    assert response.status_code == status.HTTP_200_OK, response.content
    assert [r["id"] for r in response.json()["results"]] == [str(a.id)]


def test_a_page_of_providers_costs_at_most_one_query_more_per_provider(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def build(n):
        for _ in range(n):
            provider, destination = make_node(organization), make_node(organization)
            for node in (provider, destination):
                IntegrationStatus.objects.get_or_create(integration=node)
            make_arrow(provider, destination)

    def queries():
        with CaptureQueriesContext(connection) as captured:
            listing(api_client, org_admin_user, pager="page", page_size=50)
        return len(captured)

    build(2)
    few = queries()
    build(6)

    # The one query per route is the activity log's ChangeLogMixin reading `first_provider`
    # while the row is built; the summaries, owners, types and statuses are joined.
    assert queries() <= few + 6 + 1


def test_the_list_orders_by_workspace_and_technology_and_refuses_anything_else(
    api_client, superuser, organization, other_organization, make_node, make_arrow, typed_nodes
):
    a, b, _ = typed_nodes
    mine, theirs = make_node(organization, "Zed"), make_node(other_organization, "Gamma")
    target = make_node(organization)
    for node in (a, b, mine, theirs):
        make_arrow(node, target)

    by_name_desc = listing(api_client, superuser, ordering="-name")
    by_type = listing(api_client, superuser, ordering="type__name")
    refused = listing(api_client, superuser, ordering="base_url")

    names = [r["provider"]["name"] for r in rows(by_name_desc)]
    assert names == sorted(names, reverse=True)
    types = [r["provider"]["type"]["name"] for r in rows(by_type)]
    assert types == sorted(types)
    assert refused.status_code == status.HTTP_400_BAD_REQUEST


def test_include_returns_false_leaves_the_returns_out_of_the_list(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, m = make_node(organization), make_node(organization)
    original = make_arrow(d, m)
    make_arrow(m, d)

    result = rows(listing(api_client, org_admin_user, include_returns="false"))

    assert [r["id"] for r in result] == [str(original.id)]


def test_the_flat_list_with_a_filter_carries_return_of(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, m = make_node(organization), make_node(organization)
    original = make_arrow(d, m)
    back = make_arrow(m, d)

    result = {r["id"]: r for r in rows(listing(api_client, org_admin_user, provider=str(m.id)))}

    assert result[str(back.id)]["return_of"] == str(original.id)


def test_the_list_of_another_organization_is_not_visible(
    api_client, org_admin_user, other_organization, make_node, make_arrow
):
    make_arrow(make_node(other_organization), make_node(other_organization))

    assert rows(listing(api_client, org_admin_user)) == []


# --- shared settings -------------------------------------------------------------


def group_url(pk, action):
    return reverse(f"routes-group-{action}", kwargs={"pk": pk})


def test_a_new_out_route_copies_the_shared_settings_but_not_the_rules(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, p, m = make_node(organization), make_node(organization), make_node(organization)
    make_arrow(
        d, p,
        configuration=RouteConfiguration.objects.create(
            data={"token": "x", "field_mappings": {}}
        ),
    )
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(
        routes_url(), {"provider": str(d.id), "destination": str(m.id)}, format="json"
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    created = Route.objects.get(pk=response.json()["id"])
    assert created.configuration.data == {"token": "x"}
    assert created.configuration_id != Route.objects.get(provider=d, destination=p).configuration_id


def test_a_return_route_does_not_copy_the_providers_settings(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, m = make_node(organization), make_node(organization)
    make_arrow(d, m, configuration=RouteConfiguration.objects.create(data={"token": "x"}))
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(
        routes_url(), {"provider": str(m.id), "destination": str(d.id)}, format="json"
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert Route.objects.get(pk=response.json()["id"]).configuration is None


def test_editing_shared_settings_propagates_to_out_routes_and_keeps_rules_and_returns(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, p, m = (make_node(organization) for _ in range(3))
    to_p = make_arrow(d, p, configuration=RouteConfiguration.objects.create(
        data={"token": "old", "field_mappings": {"kept": 1}}))
    to_m = make_arrow(d, m)
    back = make_arrow(m, d, configuration=RouteConfiguration.objects.create(data={"token": "own"}))
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(
        group_url(to_p.id, "settings"), {"settings": {"token": "new"}}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json() == {"changed": 2, "skipped": 0}
    for route in (to_p, to_m, back):
        route.refresh_from_db()
    assert to_p.configuration.data == {"token": "new", "field_mappings": {"kept": 1}}
    assert to_m.configuration.data == {"token": "new"}
    assert back.configuration.data == {"token": "own"}


def test_writing_the_same_shared_settings_again_changes_nothing(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, p = make_node(organization), make_node(organization)
    route = make_arrow(d, p, configuration=RouteConfiguration.objects.create(data={"token": "x"}))
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(
        group_url(route.id, "settings"), {"settings": {"token": "x"}}, format="json"
    )

    assert response.json() == {"changed": 0, "skipped": 0}


@pytest.mark.parametrize(
    "body", [{}, {"settings": []}, {"settings": {"field_mappings": {}}}], ids=["missing", "list", "rule"]
)
def test_shared_settings_reject_invalid_bodies(
    api_client, org_admin_user, organization, make_node, make_arrow, body
):
    route = make_arrow(make_node(organization), make_node(organization))
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(group_url(route.id, "settings"), body, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST


# --- group switch ----------------------------------------------------------------


def test_the_group_switch_writes_enabled_on_everything_downstream_and_turning_it_on_enables_all(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, p, m, n, elsewhere, upstream = (make_node(organization) for _ in range(6))
    to_p = make_arrow(d, p)
    to_m = make_arrow(d, m, enabled=False)
    back = make_arrow(m, d)
    beyond = make_arrow(m, n)
    unrelated = make_arrow(elsewhere, upstream)
    sends_to_d = make_arrow(upstream, d)
    group = [to_p.pk, to_m.pk, back.pk, beyond.pk]
    api_client.force_authenticate(org_admin_user)

    off = api_client.patch(group_url(to_p.id, "enabled"), {"enabled": False}, format="json")
    assert off.status_code == status.HTTP_200_OK, off.content
    # D to M and the rest of M's routes go too, even those that are also in M's view
    assert counts(off) == {"changed": 3, "skipped": 0}
    assert not Route.objects.filter(pk__in=group, enabled=True).exists()
    assert Route.objects.get(pk=unrelated.pk).enabled is True
    assert Route.objects.get(pk=sends_to_d.pk).enabled is True

    on = api_client.patch(group_url(to_p.id, "enabled"), {"enabled": True}, format="json")
    assert counts(on) == {"changed": 4, "skipped": 0}
    assert not Route.objects.filter(pk__in=group, enabled=False).exists()


def test_the_group_switch_stops_at_a_cycle(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b, c = (make_node(organization) for _ in range(3))
    routes = [make_arrow(a, b), make_arrow(b, c), make_arrow(c, a)]
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(group_url(routes[0].id, "enabled"), {"enabled": False}, format="json")

    assert counts(response) == {"changed": 3, "skipped": 0}


def test_the_group_of_a_return_route_is_the_group_of_the_original_provider(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    d, m, other = (make_node(organization) for _ in range(3))
    make_arrow(d, m)
    back = make_arrow(m, d)
    make_arrow(m, other)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(group_url(back.id, "enabled"), {"enabled": False}, format="json")

    assert counts(response) == {"changed": 3, "skipped": 0}


def test_the_group_switch_skips_routes_of_organizations_the_user_does_not_administer(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    d, m, n = make_node(organization), make_node(organization), make_node(other_organization)
    mine = make_arrow(d, m)
    visible_but_not_theirs = make_arrow(m, n, owner=other_organization)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(group_url(mine.id, "enabled"), {"enabled": False}, format="json")

    assert counts(response) == {"changed": 1, "skipped": 1}
    assert Route.objects.get(pk=visible_but_not_theirs.pk).enabled is True


def test_a_route_with_no_provider_has_no_group(
    api_client, org_admin_user, organization, make_node, make_draft
):
    draft = make_draft(organization, destination=make_node(organization))
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(group_url(draft.id, "enabled"), {"enabled": False}, format="json")

    # no provider means no organization to authorize the group write against
    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize("body", [{}, {"enabled": "yes"}])
def test_the_group_switch_rejects_invalid_bodies(
    api_client, org_admin_user, organization, make_node, make_arrow, body
):
    route = make_arrow(make_node(organization), make_node(organization))
    api_client.force_authenticate(org_admin_user)

    assert api_client.patch(
        group_url(route.id, "enabled"), body, format="json"
    ).status_code == status.HTTP_400_BAD_REQUEST


def test_group_writes_need_an_admin_of_the_providers_organization(
    api_client, org_viewer_user, org_admin_user_2, superuser, organization, make_node, make_arrow
):
    d, p = make_node(organization), make_node(organization)
    route = make_arrow(d, p)
    for user, expected in (
        (org_viewer_user, status.HTTP_403_FORBIDDEN),
        (org_admin_user_2, status.HTTP_403_FORBIDDEN),
        (superuser, status.HTTP_200_OK),
    ):
        api_client.force_authenticate(user)
        for action, body in (("enabled", {"enabled": True}), ("settings", {"settings": {}})):
            response = api_client.patch(group_url(route.id, action), body, format="json")
            assert response.status_code == expected, (user, action, response.content)


def test_group_settings_never_write_into_a_configuration_another_provider_uses(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    from integrations.models import RouteConfiguration

    p1, p2, d = (make_node(organization) for _ in range(3))
    shared = RouteConfiguration.objects.create(name="shared", data={"timeout": 5})
    mine = make_arrow(p1, d, configuration=shared)
    theirs = make_arrow(p2, d, configuration=shared)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(
        group_url(mine.id, "settings"), {"settings": {"timeout": 9}}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    mine.refresh_from_db()
    theirs.refresh_from_db()
    assert mine.configuration.data == {"timeout": 9}
    assert theirs.configuration_id == shared.pk
    assert RouteConfiguration.objects.get(pk=shared.pk).data == {"timeout": 5}


def test_an_unmigrated_route_cannot_be_switched_off(api_client, org_admin_user, organization, make_node):
    p, d = make_node(organization), make_node(organization)
    legacy = Route.objects.create(owner=organization, name="legacy")
    legacy.data_providers.add(p)
    legacy.destinations.add(d)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(routes_url(legacy.id), {"enabled": False}, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "enabled" in response.json()


def test_search_does_not_match_a_generated_name_but_matches_a_typed_one(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    mine, theirs = make_node(organization, "Mine"), make_node(other_organization, "Hidden-Name")
    make_arrow(mine, theirs, name=auto_route_name(mine.name, theirs.name), name_is_auto=True)
    make_arrow(make_node(organization), make_node(organization), name="Hidden-Name plan")

    found = rows(listing(api_client, org_admin_user, search="Hidden-Name"))

    assert [r["name"] for r in found] == ["Hidden-Name plan"]


def test_a_patch_response_does_not_show_the_name_of_a_hidden_end(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    mine, theirs = make_node(organization), make_node(other_organization)
    route = make_arrow(mine, theirs, name=auto_route_name(mine.name, theirs.name), name_is_auto=True)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(routes_url(route.id), {"notes": "n"}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert theirs.name not in response.json()["name"]
    assert response.json()["name"] == f"{mine.name} → (hidden)"


def test_renaming_a_hidden_end_does_not_expose_its_previous_name(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    mine, theirs = make_node(organization), make_node(other_organization)
    old_name = theirs.name
    route = make_arrow(mine, theirs, name=auto_route_name(mine.name, theirs.name), name_is_auto=True)
    Integration.objects.filter(pk=theirs.pk).update(name="Renamed")
    api_client.force_authenticate(org_admin_user)

    detail = api_client.get(routes_url(route.id)).json()

    assert old_name not in detail["name"] and "Renamed" not in detail["name"]


def test_a_typed_name_survives_a_patch_and_stays_typed(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    route = make_arrow(a, b, name=auto_route_name(a.name, b.name), name_is_auto=True)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(routes_url(route.id), {"name": "Our name"}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    route.refresh_from_db()
    assert route.name == "Our name" and not route.name_is_auto


def test_a_new_out_route_does_not_copy_settings_from_a_route_the_user_cannot_see(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    provider, foreign_dest, m = make_node(organization), make_node(other_organization), make_node(organization)
    make_arrow(
        provider, foreign_dest, owner=other_organization,
        configuration=RouteConfiguration.objects.create(data={"token": "secret"}),
    )
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(
        routes_url(), {"provider": str(provider.id), "destination": str(m.id)}, format="json"
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert Route.objects.get(pk=response.json()["id"]).configuration is None


def test_a_route_with_no_endpoint_is_rejected_with_400(
    api_client, org_admin_user, organization
):
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(
        routes_url(), {"owner": str(organization.id), "provider": None, "destination": None}, format="json"
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_clearing_the_only_end_of_an_api_draft_is_rejected(
    api_client, org_admin_user, organization, make_node
):
    provider = make_node(organization)
    api_client.force_authenticate(org_admin_user)
    created = api_client.post(routes_url(), {"provider": str(provider.id)}, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content

    response = api_client.patch(routes_url(created.json()["id"]), {"provider": None}, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


@pytest.mark.parametrize("missing", ["owner", "name", "data_providers", "destinations"])
def test_legacy_create_still_requires_its_fields(
    api_client, superuser, organization, make_node, missing
):
    a, b = make_node(organization), make_node(organization)
    body = {
        "name": "legacy",
        "owner": str(organization.id),
        "data_providers": [str(a.id)],
        "destinations": [str(b.id)],
    }
    del body[missing]
    api_client.force_authenticate(superuser)

    response = api_client.post(routes_url(), data=body, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert missing in response.json()
    assert not Route.objects.exists()


def test_search_by_destination_url_finds_an_arrow_and_respects_visibility(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    mine, shared = make_node(organization), make_node(organization)
    hidden = make_node(other_organization)
    visible_arrow = make_arrow(mine, shared)
    make_arrow(make_node(organization), hidden)

    for params in ({"search": shared.base_url}, {"search": shared.base_url, "search_fields": "destinations__base_url"}):
        found = rows(listing(api_client, org_admin_user, **params))
        assert [r["id"] for r in found] == [str(visible_arrow.id)]

    assert rows(listing(api_client, org_admin_user, search=hidden.base_url, search_fields="destinations__base_url")) == []


def test_a_superseded_legacy_route_is_hidden_from_the_list_but_readable_by_id(
    api_client, org_admin_user, organization, make_node
):
    provider, destination = make_node(organization), make_node(organization)
    legacy = Route.objects.create(owner=organization, name="legacy")
    RouteProvider.objects.create(route=legacy, integration=provider)
    RouteDestination.objects.create(route=legacy, integration=destination)
    Route.objects.filter(pk=legacy.pk).update(superseded=True)
    api_client.force_authenticate(org_admin_user)

    assert legacy.pk not in {r["id"] for r in rows(api_client.get(routes_url()))}
    assert api_client.get(routes_url(legacy.pk)).status_code == status.HTTP_200_OK
    assert api_client.patch(routes_url(legacy.pk), {"notes": "n"}, format="json").status_code == status.HTTP_404_NOT_FOUND
    assert api_client.delete(routes_url(legacy.pk)).status_code == status.HTTP_404_NOT_FOUND


def test_search_fields_outside_the_views_list_are_rejected(
    api_client, org_admin_user
):
    api_client.force_authenticate(org_admin_user)

    response = api_client.get(routes_url(), {"search": "x", "search_fields": "provider__owner__users__email"})

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_provider_view_filters_and_order_ignore_the_attributes_of_a_hidden_provider(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    visible_provider = make_node(organization, "M-visible")
    hidden_provider = make_node(other_organization, "A-hidden")
    destination = make_node(organization)
    visible_arrow = make_arrow(visible_provider, destination)
    hidden_arrow = make_arrow(hidden_provider, destination, owner=organization)
    IntegrationStatus.objects.update_or_create(integration=hidden_provider, defaults={"status": "unhealthy"})
    IntegrationStatus.objects.update_or_create(integration=visible_provider, defaults={"status": "healthy"})

    unhealthy = rows(listing(api_client, org_admin_user, status="unhealthy"))
    before = [r["id"] for r in rows(listing(api_client, org_admin_user, ordering="name"))]
    Integration.objects.filter(pk=hidden_provider.pk).update(name="Z-hidden")
    after = [r["id"] for r in rows(listing(api_client, org_admin_user, ordering="name"))]

    assert unhealthy == []
    assert before == after and set(before) == {str(visible_arrow.id), str(hidden_arrow.id)}


def test_destination_url_filter_does_not_match_a_hidden_destination(
    api_client, org_admin_user, organization, other_organization, make_node, make_arrow
):
    mine, hidden = make_node(organization), make_node(other_organization)
    make_arrow(mine, hidden)

    assert rows(listing(api_client, org_admin_user, destination_url=hidden.base_url)) == []
    assert rows(listing(api_client, org_admin_user, view="flat", destination_url=hidden.base_url)) == []


def test_view_flat_returns_the_flat_list_and_ordering_by_id_is_accepted(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b = make_node(organization), make_node(organization)
    arrow = make_arrow(a, b)

    flat = listing(api_client, org_admin_user, view="flat")
    by_id = listing(api_client, org_admin_user, ordering="id")
    empty_filter = listing(api_client, org_admin_user, provider="")

    assert [r["id"] for r in rows(flat)] == [str(arrow.id)]
    assert by_id.status_code == status.HTTP_200_OK, by_id.content
    assert empty_filter.status_code == status.HTTP_200_OK
    assert "next" in empty_filter.json() and rows(empty_filter)[0]["id"] == str(arrow.id)


def test_an_arrow_cannot_be_created_for_a_pair_a_legacy_route_still_delivers(
    api_client, org_admin_user, organization, make_node
):
    provider, destination = make_node(organization), make_node(organization)
    legacy = Route.objects.create(owner=organization, name="legacy")
    RouteProvider.objects.create(route=legacy, integration=provider)
    RouteDestination.objects.create(route=legacy, integration=destination)
    api_client.force_authenticate(org_admin_user)

    response = api_client.post(
        routes_url(), {"provider": str(provider.id), "destination": str(destination.id)}, format="json"
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content


def test_repointing_an_arrow_needs_its_field_mappings_to_follow(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    provider, d1, d2 = make_node(organization), make_node(organization), make_node(organization)
    configuration = RouteConfiguration.objects.create(
        data={"field_mappings": {str(provider.id): {"obv": {str(d1.id): {"destination_field": "event_type", "default": "x"}}}}}
    )
    arrow = make_arrow(provider, d1, configuration=configuration)
    api_client.force_authenticate(org_admin_user)

    refused = api_client.patch(routes_url(arrow.id), {"destination": str(d2.id)}, format="json")
    moved = api_client.patch(
        routes_url(arrow.id),
        {
            "destination": str(d2.id),
            "configuration": {"data": {"field_mappings": {str(provider.id): {"obv": {str(d2.id): {"destination_field": "event_type", "default": "x"}}}}}},
        },
        format="json",
    )

    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    assert moved.status_code == status.HTTP_200_OK, moved.content


def test_the_group_switch_returns_the_ids_of_the_routes_it_changed(
    api_client, org_admin_user, organization, make_node, make_arrow
):
    a, b, c = (make_node(organization) for _ in range(3))
    off = make_arrow(a, b, enabled=False)
    on = make_arrow(a, c)
    api_client.force_authenticate(org_admin_user)

    response = api_client.patch(group_url(on.id, "enabled"), {"enabled": False}, format="json")

    assert response.json()["route_ids"] == [str(on.id)]
    assert str(off.id) not in response.json()["route_ids"]
