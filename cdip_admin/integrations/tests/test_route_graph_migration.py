"""Migration of hyperedge routes to one-arrow routes (spec: route-graph POC proposal).

Setup bypasses signals (bulk_create / QuerySet.update) so each test starts from
exactly the legacy state it describes.
"""
import io
import uuid

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction

from integrations import route_graph
from integrations.models import (
    Integration,
    Route,
    RouteConfiguration,
    RouteDestination,
    RouteProvider,
    Source,
    SourceFilter,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def make_provider(organization, integration_type_lotek):
    def _make(name="Provider"):
        return Integration.objects.create(
            type=integration_type_lotek,
            owner=organization,
            name=f"{name} {uuid.uuid4().hex[:6]}",
            base_url="https://api.test.lotek.com",
        )

    return _make


@pytest.fixture
def make_destination(organization, integration_type_er):
    def _make(name="ER Site"):
        return Integration.objects.create(
            type=integration_type_er,
            owner=organization,
            name=f"{name} {uuid.uuid4().hex[:6]}",
            base_url=f"https://{uuid.uuid4().hex[:8]}.pamdas.org",
        )

    return _make


def mappings(provider, *destinations, action="obv", default="x"):
    return {
        "field_mappings": {
            str(provider.pk): {
                action: {str(d.pk): {"default": default} for d in destinations}
            }
        }
    }


@pytest.fixture
def make_route(organization):
    def _make(providers=(), destinations=(), data=None, name="Route"):
        configuration = (
            RouteConfiguration.objects.create(name="cfg", data=data)
            if data is not None
            else None
        )
        route = Route.objects.create(
            owner=organization,
            name=f"{name} {uuid.uuid4().hex[:6]}",
            configuration=configuration,
        )
        RouteProvider.objects.bulk_create(
            [RouteProvider(integration=p, route=route) for p in providers]
        )
        RouteDestination.objects.bulk_create(
            [RouteDestination(integration=d, route=route) for d in destinations]
        )
        return route

    return _make


def set_default(provider, route):
    Integration.objects.filter(pk=provider.pk).update(default_route=route)


def arrow(provider, destination):
    return Route.objects.get(provider=provider, destination=destination)


def migrate():
    route_graph.apply_plan(route_graph.build_plan())


# --- trim_configuration -------------------------------------------------------


@pytest.mark.parametrize(
    "data, expected",
    [
        (None, {}),
        ({}, {}),
        ({"other": 1}, {"other": 1}),
        ({"field_mappings": None}, {"field_mappings": None}),
        ({"field_mappings": {}}, {"field_mappings": {}}),
    ],
)
def test_trim_keeps_data_without_usable_mappings(data, expected):
    assert route_graph.trim_configuration(data, "p", "d") == expected


def test_trim_keeps_only_the_pair_and_every_other_key():
    data = {
        "keep": True,
        "field_mappings": {
            "p": {"obv": {"d": {"default": 1}, "other": {"default": 2}}},
            "other-provider": {"obv": {"d": {"default": 3}}},
        },
    }

    assert route_graph.trim_configuration(data, "p", "d") == {
        "keep": True,
        "field_mappings": {"p": {"obv": {"d": {"default": 1}}}},
    }


# --- planning and applying ----------------------------------------------------


def test_single_arrow_route_keeps_its_row_and_gets_its_own_configuration(
    make_provider, make_destination, make_route
):
    provider, destination = make_provider(), make_destination()
    route = make_route(
        [provider], [destination], data=mappings(provider, destination)
    )
    set_default(provider, route)
    original_configuration = route.configuration

    migrate()

    migrated = arrow(provider, destination)
    assert migrated.pk == route.pk
    assert migrated.enabled is True
    assert migrated.legacy_route_id == route.pk
    assert migrated.legacy_configuration == original_configuration
    assert migrated.configuration.pk != original_configuration.pk
    assert migrated.configuration.data == original_configuration.data


def test_one_to_many_route_becomes_one_arrow_per_destination_with_trimmed_configuration(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    route = make_route([provider], [d1, d2], data=mappings(provider, d1, d2))
    set_default(provider, route)

    migrate()

    first, second = arrow(provider, d1), arrow(provider, d2)
    assert first.pk != route.pk and second.pk != route.pk
    assert first.enabled and second.enabled
    assert first.configuration.data == mappings(provider, d1)
    assert second.configuration.data == mappings(provider, d2)
    route.refresh_from_db()
    assert route.provider is None, "the legacy hyperedge row is left as it was"
    assert route_graph.validate().ok


def test_many_to_one_route_gives_each_provider_its_own_arrow(
    make_provider, make_destination, make_route
):
    p1, p2, destination = make_provider(), make_provider(), make_destination()
    route = make_route([p1, p2], [destination], data=mappings(p1, destination))
    set_default(p1, route)
    set_default(p2, route)

    migrate()

    assert arrow(p1, destination).configuration.data == mappings(p1, destination)
    assert arrow(p2, destination).configuration.data == {"field_mappings": {}}
    assert route_graph.validate().ok


def test_colliding_pair_merges_into_one_arrow_with_the_default_configuration(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    default = make_route(
        [provider], [d1, d2], data=mappings(provider, d1, d2, default="from-default")
    )
    other = make_route(
        [provider], [d1], data=mappings(provider, d1, default="from-other")
    )
    set_default(provider, default)

    plan = route_graph.build_plan()
    apply = route_graph.apply_plan
    apply(plan)

    merged = arrow(provider, d1)
    assert merged.enabled
    assert merged.configuration.data == mappings(provider, d1, default="from-default")
    other.refresh_from_db()
    assert other.provider is None
    assert Route.objects.filter(provider=provider).count() == 2
    collision = next(p for p in plan.pairs if p.destination_id == str(d1.pk))
    assert collision.merged_route_ids == [str(other.pk)]
    assert route_graph.validate().ok


def test_pair_only_in_a_non_default_route_migrates_disabled_and_is_an_expected_exception(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    default = make_route([provider], [d1], data=mappings(provider, d1))
    non_default = make_route([provider], [d2])
    set_default(provider, default)

    migrate()

    assert arrow(provider, d1).enabled
    assert arrow(provider, d2).enabled is False
    result = route_graph.validate()
    assert result.ok
    assert result.expected_disabled == [(str(provider.pk), str(d2.pk))]


def test_provider_without_default_route_migrates_disabled(
    make_provider, make_destination, make_route
):
    provider, destination = make_provider(), make_destination()
    make_route([provider], [destination])

    migrate()

    assert arrow(provider, destination).enabled is False
    assert route_graph.validate().ok


def test_routes_missing_a_node_become_disabled_drafts_that_keep_their_row_and_configuration(
    make_provider, make_destination, make_route
):
    provider, destination = make_provider(), make_destination()
    no_destination = make_route([provider], [], data={"a": 1})
    no_provider = make_route([], [destination])
    empty = make_route([], [])

    plan = route_graph.build_plan()
    route_graph.apply_plan(plan)

    assert plan.unmigrated == {}
    assert plan.counts()["drafts"] == 3
    no_destination.refresh_from_db()
    assert (no_destination.provider, no_destination.destination) == (provider, None)
    assert no_destination.configuration.data == {"a": 1}
    no_provider.refresh_from_db()
    assert (no_provider.provider, no_provider.destination) == (None, destination)
    empty.refresh_from_db()
    assert empty.enabled is False and empty.legacy_route_id == empty.pk
    assert Route.objects.filter(enabled=False).count() == 3


def test_a_route_with_several_providers_and_no_destination_gives_each_its_own_draft(
    make_provider, make_route
):
    p1, p2 = make_provider(), make_provider()
    route = make_route([p1, p2], [], data={"a": 1})

    migrate()

    drafts = Route.objects.filter(legacy_route_id=route.pk)
    assert sorted(str(d.provider_id) for d in drafts) == sorted([str(p1.pk), str(p2.pk)])
    assert all(d.destination_id is None and not d.enabled for d in drafts)
    assert drafts.exclude(pk=route.pk).get().configuration.data == {"a": 1}


def test_drafts_do_not_deliver_and_do_not_fail_validation(
    make_provider, make_destination, make_route
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    make_route([provider], [])

    migrate()

    assert route_graph.validate().ok
    assert list(route_graph.arrow_deliveries(provider.pk)) == [str(destination.pk)]


def test_a_route_whose_provider_is_also_its_destination_is_not_an_arrow(
    make_provider, make_destination, make_route
):
    provider, destination = make_provider(), make_destination()
    route = make_route([provider], [provider, destination])
    set_default(provider, route)

    plan = route_graph.build_plan()

    assert [p.destination_id for p in plan.pairs] == [str(destination.pk)]
    assert plan.unmigrated[str(route.pk)] == "provider_is_destination"


def test_a_provider_that_is_also_its_destination_blocks_the_migration_unless_allowed(
    make_provider, make_destination, make_route
):
    provider, destination = make_provider(), make_destination()
    route = make_route([provider], [provider, destination])
    set_default(provider, route)
    plan = route_graph.build_plan()

    with pytest.raises(RuntimeError, match=str(route.pk)):
        route_graph.apply_plan(plan)

    assert not Route.objects.filter(legacy_route_id__isnull=False).exists()
    route.refresh_from_db()
    assert not route.superseded

    route_graph.apply_plan(plan, allow_unmigrated=True)

    assert Route.objects.filter(provider=provider, destination=destination).exists()


def test_filters_follow_their_destination_when_a_route_is_split(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    route = make_route([provider], [d1, d2])
    set_default(provider, route)
    source = Source.objects.create(integration=provider, external_id="collar-1")
    legacy = SourceFilter.objects.create(
        type="list", mode="blacklist", routing_rule=route, destination=d1
    )
    legacy.sources.add(source)
    legacy.covered_providers.add(provider)

    migrate()

    copied = SourceFilter.objects.get(routing_rule=arrow(provider, d1))
    assert copied.destination == d1 and copied.mode == "blacklist"
    assert list(copied.sources.all()) == [source]
    assert list(copied.covered_providers.all()) == [provider]
    assert not SourceFilter.objects.filter(routing_rule=arrow(provider, d2)).exists()
    assert route_graph.validate().ok


def test_applying_twice_changes_nothing_the_second_time(make_provider, make_destination, make_route):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    migrate()
    rows = set(Route.objects.values_list("pk", "enabled", "superseded"))

    migrate()

    assert set(Route.objects.values_list("pk", "enabled", "superseded")) == rows


# --- rollback -----------------------------------------------------------------


def test_rollback_restores_legacy_rows_and_removes_what_the_migration_created(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    single = make_route([provider], [d1], data=mappings(provider, d1))
    hyper = make_route([provider], [d1, d2], data=mappings(provider, d1, d2))
    set_default(provider, hyper)
    make_route([provider, d1], [], data={"a": 1})
    routes_before = set(Route.objects.values_list("pk", flat=True))
    configurations_before = set(RouteConfiguration.objects.values_list("pk", flat=True))
    single_configuration = single.configuration_id

    migrate()
    assert Route.objects.count() > len(routes_before)
    route_graph.rollback(force=True)

    assert set(Route.objects.values_list("pk", flat=True)) == routes_before
    assert set(RouteConfiguration.objects.values_list("pk", flat=True)) == configurations_before
    single.refresh_from_db()
    assert single.configuration_id == single_configuration
    assert single.provider is None and single.legacy_route_id is None
    assert not Route.objects.filter(legacy_route_id__isnull=False).exists()


def test_rollback_restores_a_split_route_whose_arrows_were_all_deleted(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    hyper = make_route([provider], [d1, d2], data=mappings(provider, d1, d2))
    set_default(provider, hyper)
    migrate()
    Route.objects.filter(legacy_route_id__isnull=False).delete()
    assert Route.objects.get(pk=hyper.pk).superseded

    route_graph.rollback(force=True)

    assert not Route.objects.get(pk=hyper.pk).superseded


def test_rollback_keeps_a_configuration_an_api_arrow_still_uses(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1, d2], data=mappings(provider, d1, d2)))
    migrate()
    migrated = Route.objects.filter(provider=provider, legacy_route_id__isnull=False).first()
    api_arrow = Route.objects.create(
        owner=provider.owner,
        name="api",
        provider=provider,
        destination=make_destination(),
        configuration=migrated.configuration,
    )

    route_graph._rollback([], force=True)

    api_arrow.refresh_from_db()
    assert api_arrow.configuration_id == migrated.configuration_id
    assert RouteConfiguration.objects.filter(pk=migrated.configuration_id).exists()


# --- validation ---------------------------------------------------------------


def test_validation_reports_an_arrow_that_no_longer_matches(
    make_provider, make_destination, make_route
):
    provider, destination = make_provider(), make_destination()
    set_default(
        provider,
        make_route([provider], [destination], data=mappings(provider, destination)),
    )
    migrate()
    migrated = arrow(provider, destination)
    RouteConfiguration.objects.filter(pk=migrated.configuration_id).update(
        data=mappings(provider, destination, default="tampered")
    )

    result = route_graph.validate()

    assert not result.ok
    assert result.differing == [(str(provider.pk), str(destination.pk))]


def test_validation_ignores_an_arrow_made_after_the_migration(
    make_provider, make_destination, make_route
):
    provider, destination, later = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    migrate()
    Route.objects.create(name="later", owner=provider.owner, provider=provider, destination=later, enabled=True)

    result = route_graph.validate()

    assert result.ok
    assert result.extra == []


def test_validation_reports_a_pair_that_stopped_delivering(
    make_provider, make_destination, make_route
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    migrate()
    Route.objects.filter(provider=provider).update(destination=None)

    result = route_graph.validate()

    assert result.missing == [(str(provider.pk), str(destination.pk))]


# --- constraints --------------------------------------------------------------


def test_the_same_pair_cannot_exist_twice(
    organization, make_provider, make_destination
):
    provider, destination = make_provider(), make_destination()
    Route.objects.create(
        owner=organization, name="a", provider=provider, destination=destination
    )

    with pytest.raises(IntegrityError), transaction.atomic():
        Route.objects.create(
            owner=organization, name="b", provider=provider, destination=destination
        )


def test_a_route_cannot_point_an_integration_at_itself(organization, make_provider):
    provider = make_provider()

    with pytest.raises(IntegrityError), transaction.atomic():
        Route.objects.create(
            owner=organization, name="loop", provider=provider, destination=provider
        )


def test_legacy_routes_with_no_pair_do_not_collide_with_each_other(organization):
    Route.objects.create(owner=organization, name="a")
    Route.objects.create(owner=organization, name="b")

    assert Route.objects.filter(provider__isnull=True).count() == 2


# --- commands -----------------------------------------------------------------


def test_dry_run_writes_nothing_and_apply_then_validate_passes(
    make_provider, make_destination, make_route, tmp_path
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    out = io.StringIO()

    call_command("migrate_routes_to_pairs", stdout=out)
    assert "Dry run" in out.getvalue()
    assert not Route.objects.filter(legacy_route_id__isnull=False).exists()

    call_command("migrate_routes_to_pairs", "--apply", "--snapshot", str(tmp_path / "s.json"), stdout=io.StringIO())
    out = io.StringIO()
    call_command("validate_route_migration", stdout=out)
    assert "differing: 0" in out.getvalue()


def test_validate_command_fails_when_arrows_do_not_match(
    make_provider, make_destination, make_route, tmp_path
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    call_command("migrate_routes_to_pairs", "--apply", "--snapshot", str(tmp_path / "s.json"), stdout=io.StringIO())
    Route.objects.filter(provider=provider).update(destination=None)

    with pytest.raises(CommandError):
        call_command("validate_route_migration", stdout=io.StringIO())


def test_rollback_command_restores_the_legacy_state(
    make_provider, make_destination, make_route, tmp_path
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    snapshot = str(tmp_path / "s.json")
    call_command("migrate_routes_to_pairs", "--apply", "--snapshot", snapshot, stdout=io.StringIO())

    call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", snapshot, stdout=io.StringIO())

    assert not Route.objects.filter(legacy_route_id__isnull=False).exists()


# --- age of migrated rows -----------------------------------------------------


def test_new_arrows_keep_the_age_of_the_legacy_route_so_return_of_survives_migration(
    make_provider, make_destination, make_route
):
    from datetime import timedelta

    from django.utils import timezone

    from integrations import provider_views

    a, b, c = make_provider(), make_provider(), make_destination()
    # old: A sends to B and C (split into two new rows); newer: B sends back to A
    out = make_route([a], [b, c], data=mappings(a, b, c))
    back = make_route([b], [a], data=mappings(b, a))
    now = timezone.now()
    Route.objects.filter(pk=out.pk).update(created_at=now - timedelta(days=30))
    Route.objects.filter(pk=back.pk).update(created_at=now - timedelta(days=10))

    migrate()

    assert arrow(a, b).created_at == now - timedelta(days=30)
    assert arrow(a, c).created_at == now - timedelta(days=30)
    assert arrow(b, a).created_at == now - timedelta(days=10)
    assert provider_views.return_of(arrow(a, b)) is None
    assert provider_views.return_of(arrow(b, a)) == arrow(a, b).pk


def test_a_merged_pair_takes_the_oldest_claiming_route_age(
    make_provider, make_destination, make_route
):
    from datetime import timedelta

    from django.utils import timezone

    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    default = make_route([provider], [d1, d2], data=mappings(provider, d1, d2))
    other = make_route([provider], [d1], data=mappings(provider, d1))
    set_default(provider, default)
    now = timezone.now()
    Route.objects.filter(pk=default.pk).update(created_at=now - timedelta(days=5))
    Route.objects.filter(pk=other.pk).update(created_at=now - timedelta(days=50))

    migrate()

    assert arrow(provider, d1).created_at == now - timedelta(days=50)


def test_drafts_keep_the_age_of_their_legacy_route(
    make_provider, make_destination, make_route
):
    from datetime import timedelta

    from django.utils import timezone

    p1, p2 = make_provider(), make_provider()
    route = make_route([p1, p2], [])
    when = timezone.now() - timedelta(days=20)
    Route.objects.filter(pk=route.pk).update(created_at=when)

    migrate()

    assert Route.objects.filter(provider=p2).get().created_at == when


# --- review fixes -------------------------------------------------------------


@pytest.fixture
def pull_task(provider_lotek_panthera, lotek_action_auth, lotek_action_pull_positions):
    from django_celery_beat.models import PeriodicTask

    RouteProvider.objects.filter(integration=provider_lotek_panthera).delete()
    return PeriodicTask.objects.get(task="integrations.tasks.run_integration")


def _set_task(task, enabled):
    type(task).objects.filter(pk=task.pk).update(enabled=enabled)
    task.refresh_from_db()


def test_a_superseded_legacy_route_no_longer_connects_its_provider_to_a_destination(
    make_provider, make_destination, make_route
):
    from integrations.filters import ConnectionFilter

    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    hyper = make_route([provider], [d1, d2])
    set_default(provider, hyper)
    migrate()
    hyper.refresh_from_db()
    assert hyper.superseded and RouteDestination.objects.filter(route=hyper).count() == 2

    def providers_of(destination):
        return ConnectionFilter(
            data={"destination_id": str(destination.pk)}, queryset=Integration.objects.all()
        ).qs

    assert provider in providers_of(d1)
    arrow(provider, d1).delete()
    assert provider not in providers_of(d1)
    assert provider in providers_of(d2)


def test_rollback_keeps_the_pull_task_of_a_provider_that_still_has_routes(
    pull_task, provider_lotek_panthera, make_destination, make_route
):
    d1, d2 = make_destination(), make_destination()
    set_default(provider_lotek_panthera, make_route([provider_lotek_panthera], [d1, d2]))
    migrate()
    _set_task(pull_task, True)

    route_graph.rollback(force=True)

    pull_task.refresh_from_db()
    assert pull_task.enabled


def test_migrating_a_provider_whose_pairs_all_come_out_disabled_pauses_its_pull_task(
    pull_task, provider_lotek_panthera, make_destination, make_route
):
    make_route([provider_lotek_panthera], [make_destination()])
    _set_task(pull_task, True)

    migrate()

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_rollback_resumes_the_pull_task_that_the_migration_paused(
    pull_task, provider_lotek_panthera, make_destination, make_route
):
    make_route([provider_lotek_panthera], [make_destination()])
    _set_task(pull_task, True)
    migrate()
    pull_task.refresh_from_db()
    assert not pull_task.enabled

    route_graph.rollback(force=True)

    pull_task.refresh_from_db()
    assert pull_task.enabled


def test_an_arrow_made_through_the_api_survives_a_new_plan(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1]))
    migrate()
    made = Route.objects.create(owner=provider.owner, name="by hand", provider=provider, destination=d2)
    route_graph.rollback(force=True)

    plan = route_graph.build_plan()
    route_graph.apply_plan(plan)

    made.refresh_from_db()
    assert (made.provider_id, made.destination_id) == (provider.pk, d2.pk)
    assert not plan.drafts


def test_rollback_command_refuses_when_arrows_were_made_after_the_migration_unless_forced(
    make_provider, make_destination, make_route, tmp_path
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1]))
    snapshot = str(tmp_path / "s.json")
    call_command("migrate_routes_to_pairs", "--apply", "--snapshot", snapshot, stdout=io.StringIO())
    Route.objects.create(owner=provider.owner, name="new", provider=provider, destination=d2)

    with pytest.raises(CommandError, match="--force"):
        call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", snapshot, stdout=io.StringIO())

    call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", snapshot, "--force", stdout=io.StringIO())
    assert not Route.objects.filter(legacy_route_id__isnull=False).exists()


def test_a_default_route_arrow_that_is_disabled_later_fails_validation(
    make_provider, make_destination, make_route
):
    provider, d1 = make_provider(), make_destination()
    default = make_route([provider], [d1])
    set_default(provider, default)
    migrate()
    Route.objects.filter(pk=arrow(provider, d1).pk).update(enabled=False)

    result = route_graph.validate()

    assert not result.ok
    assert result.missing == [(str(provider.pk), str(d1.pk))]
    assert result.expected_disabled == []


def test_a_list_filter_covers_the_providers_of_its_sources_even_with_no_stored_scope(
    make_provider, make_destination, make_route
):
    provider, other, d1 = make_provider(), make_provider(), make_destination()
    route = make_route([provider, other], [d1])
    set_default(provider, route)
    set_default(other, route)
    source = Source.objects.create(integration=provider, external_id="collar-1")
    legacy = SourceFilter.objects.create(
        type="list", mode="whitelist", routing_rule=route, destination=d1
    )
    legacy.sources.add(source)

    migrate()

    assert list(SourceFilter.objects.get(routing_rule=arrow(provider, d1)).sources.all()) == [source]
    assert not SourceFilter.objects.filter(routing_rule=arrow(other, d1)).exists()


def test_a_list_filter_with_no_sources_and_no_scope_restricts_nobody(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    route = make_route([provider], [d1, d2])
    set_default(provider, route)
    SourceFilter.objects.create(type="list", mode="whitelist", routing_rule=route, destination=d1)

    migrate()

    assert not SourceFilter.objects.filter(routing_rule=arrow(provider, d1)).exists()
    assert route_graph.validate().ok


def _migrated_whitelist(make_provider, make_destination, make_route):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    route = make_route([provider], [d1, d2])
    set_default(provider, route)
    source = Source.objects.create(integration=provider, external_id="collar-1")
    legacy = SourceFilter.objects.create(
        type="list", mode="whitelist", routing_rule=route, destination=d1
    )
    legacy.sources.add(source)
    legacy.covered_providers.add(provider)
    migrate()
    return provider, d1, source


def test_validation_flags_an_arrow_that_lost_its_filter(
    make_provider, make_destination, make_route
):
    provider, d1, _ = _migrated_whitelist(make_provider, make_destination, make_route)
    assert route_graph.validate().ok

    SourceFilter.objects.filter(routing_rule=arrow(provider, d1)).delete()

    assert (str(provider.pk), str(d1.pk)) in route_graph.validate().differing


def test_validation_flags_an_arrow_whose_filter_lists_other_sources(
    make_provider, make_destination, make_route
):
    provider, d1, source = _migrated_whitelist(make_provider, make_destination, make_route)
    copied = SourceFilter.objects.get(routing_rule=arrow(provider, d1))
    copied.sources.remove(source)

    assert (str(provider.pk), str(d1.pk)) in route_graph.validate().differing


def test_rollback_without_a_migration_resumes_no_task(
    pull_task, provider_lotek_panthera, make_destination, make_route
):
    set_default(provider_lotek_panthera, make_route([provider_lotek_panthera], [make_destination()]))
    _set_task(pull_task, False)

    route_graph.rollback(force=True)

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_rollback_does_not_resume_a_task_an_admin_paused_before_the_migration(
    pull_task, provider_lotek_panthera, make_destination, make_route
):
    d1 = make_destination()
    set_default(provider_lotek_panthera, make_route([provider_lotek_panthera], [d1]))
    _set_task(pull_task, False)
    migrate()

    route_graph.rollback(force=True)

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_a_destination_filter_ignores_the_rollback_rows_of_a_migrated_arrow(
    make_provider, make_destination, make_route
):
    from integrations.filters import RouteFilter

    provider, d1 = make_provider(), make_destination()
    route = make_route([provider], [d1])
    set_default(provider, route)
    migrate()
    migrated = arrow(provider, d1)
    Route.objects.filter(pk=migrated.pk).update(destination=None)

    matched = RouteFilter(
        data={"destination": str(d1.pk)}, queryset=Route.objects.all()
    ).qs

    assert migrated not in matched


# --- snapshot, lock and later runs --------------------------------------------


def _apply_with_snapshot(tmp_path, name="s.json"):
    path = tmp_path / name
    call_command("migrate_routes_to_pairs", "--apply", "--snapshot", str(path), stdout=io.StringIO())
    return str(path)


def test_rollback_without_a_snapshot_needs_force(make_provider, make_destination, make_route, tmp_path):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    _apply_with_snapshot(tmp_path)

    with pytest.raises(CommandError, match="--snapshot"):
        call_command("migrate_routes_to_pairs", "--rollback", stdout=io.StringIO())


@pytest.mark.parametrize(
    "change, expected",
    [
        (lambda arrow, other: Route.objects.filter(pk=arrow.pk).update(enabled=False), "enabled"),
        (lambda arrow, other: Route.objects.filter(pk=arrow.pk).update(destination=other), "destination"),
        (lambda arrow, other: arrow.delete(), "was deleted"),
    ],
)
def test_rollback_reports_what_changed_in_a_migrated_row_since_the_migration(
    make_provider, make_destination, make_route, tmp_path, change, expected
):
    provider, destination, other = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    snapshot = _apply_with_snapshot(tmp_path)
    arrow = Route.objects.get(provider=provider)
    change(arrow, other)
    out = io.StringIO()

    with pytest.raises(CommandError, match="--force"):
        call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", snapshot, stdout=out)

    assert expected in out.getvalue()


def _edit_mapping_in_place(arrow, provider, destination):
    RouteConfiguration.objects.filter(pk=arrow.configuration_id).update(
        data=mappings(provider, destination, default="edited")
    )


def _add_filter(arrow, provider, destination):
    SourceFilter.objects.create(type="list", mode="whitelist", routing_rule=arrow, destination=destination)


@pytest.mark.parametrize(
    "change, expected",
    [(_edit_mapping_in_place, "configuration data changed"), (_add_filter, "filters data changed")],
)
def test_rollback_reports_an_in_place_edit_of_a_migrated_arrow(
    make_provider, make_destination, make_route, tmp_path, change, expected
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination], data=mappings(provider, destination)))
    snapshot = _apply_with_snapshot(tmp_path)
    change(arrow(provider, destination), provider, destination)
    out = io.StringIO()

    with pytest.raises(CommandError, match="--force"):
        call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", snapshot, stdout=out)

    assert expected in out.getvalue()


def test_rollback_refuses_when_a_run_is_missing_from_the_given_snapshots(
    make_provider, make_destination, make_route, tmp_path
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1]))
    first = _apply_with_snapshot(tmp_path, "one.json")
    later = make_route([provider], [d2])
    _apply_with_snapshot(tmp_path, "two.json")
    out = io.StringIO()

    with pytest.raises(CommandError, match="--force"):
        call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", first, stdout=out)

    assert f"route {later.pk} was migrated by a run whose snapshot is not given" in out.getvalue()
    assert arrow(provider, d1).legacy_route_id is not None


def test_rollback_checks_its_snapshots_under_the_lock(make_provider, make_destination, make_route, tmp_path):
    import json

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    snapshot = _apply_with_snapshot(tmp_path)
    Route.objects.filter(pk=arrow(provider, destination).pk).update(enabled=False)
    with open(snapshot) as handle:
        snapshots = [json.load(handle)]

    with CaptureQueriesContext(connection) as queries, pytest.raises(route_graph.RollbackRefused):
        route_graph.rollback(snapshots)

    statements = [q["sql"] for q in queries if not q["sql"].startswith("SAVEPOINT")]
    assert statements[0].startswith("LOCK TABLE")


def test_apply_aborts_without_writing_when_the_arrows_would_not_deliver_what_the_legacy_routes_did(
    make_provider, make_destination, make_route, tmp_path, mocker
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    failed = route_graph.Validation(missing=[("p", "d")])
    mocker.patch.object(route_graph, "validate", return_value=failed)

    with pytest.raises(CommandError, match="Validation failed") as raised:
        call_command("migrate_routes_to_pairs", "--apply", "--snapshot", str(tmp_path / "s.json"), stdout=io.StringIO())

    assert "missing p -> d" in str(raised.value)
    assert not Route.objects.filter(legacy_route_id__isnull=False).exists()
    assert not (tmp_path / "s.json").exists()


def test_a_second_apply_validates_only_its_own_pairs_so_earlier_arrows_may_have_been_edited(
    make_provider, make_destination, make_route, tmp_path
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1]))
    _apply_with_snapshot(tmp_path, "one.json")
    Route.objects.filter(pk=arrow(provider, d1).pk).update(enabled=False)
    make_route([provider], [d2])

    _apply_with_snapshot(tmp_path, "two.json")

    assert arrow(provider, d2).legacy_route_id is not None


def test_a_snapshot_that_cannot_be_written_leaves_nothing_migrated(
    make_provider, make_destination, make_route, tmp_path, mocker
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    mocker.patch("integrations.management.commands.migrate_routes_to_pairs.json.dump", side_effect=OSError("disk full"))

    with pytest.raises(OSError, match="disk full"):
        _apply_with_snapshot(tmp_path)

    assert not Route.objects.filter(legacy_route_id__isnull=False).exists()
    assert not (tmp_path / "s.json").exists()


def test_apply_refuses_an_existing_snapshot_file_before_writing_anything(
    make_provider, make_destination, make_route, tmp_path
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    (tmp_path / "s.json").write_text("keep")

    with pytest.raises(CommandError, match="already exists"):
        _apply_with_snapshot(tmp_path)

    assert not Route.objects.filter(legacy_route_id__isnull=False).exists()
    assert (tmp_path / "s.json").read_text() == "keep"


def test_apply_prints_the_absolute_snapshot_path(make_provider, make_destination, make_route, tmp_path, monkeypatch):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()

    call_command("migrate_routes_to_pairs", "--apply", "--snapshot", "s.json", stdout=out)

    assert f"Snapshot: {tmp_path / 's.json'} " in out.getvalue()


def test_apply_takes_a_lock_on_the_route_tables(make_provider, make_destination, make_route):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))

    with CaptureQueriesContext(connection) as queries:
        route_graph.apply()

    assert any(q["sql"].startswith("LOCK TABLE") for q in queries)


def test_a_second_apply_only_converts_the_legacy_routes_made_since(
    make_provider, make_destination, make_route, tmp_path
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1]))
    first = _apply_with_snapshot(tmp_path, "one.json")
    arrows_before = set(Route.objects.filter(provider=provider).values_list("pk", flat=True))
    later = make_route([provider], [d2])

    second = _apply_with_snapshot(tmp_path, "two.json")

    assert arrows_before <= set(Route.objects.filter(provider=provider).values_list("pk", flat=True))
    # the untouched legacy route delivered (routing_rules counts it), so its arrow must too
    assert arrow(provider, d2).enabled
    assert not Route.objects.filter(pk=later.pk, legacy_route_id__isnull=True, provider__isnull=True).exclude(
        superseded=True
    ).exists() or Route.objects.filter(pk=later.pk).exists()
    call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", first, "--snapshot", second, stdout=io.StringIO())
    assert not Route.objects.filter(legacy_route_id__isnull=False).exists()


def test_a_later_legacy_route_of_a_migrated_provider_keeps_its_own_configuration_and_validates(
    make_provider, make_destination, make_route, tmp_path
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1], data=mappings(provider, d1, d2, default="old")))
    _apply_with_snapshot(tmp_path, "one.json")
    make_route([provider], [d2], data=mappings(provider, d2, default="later"))
    plan = route_graph.build_plan()
    assert [(p.reason, p.enabled) for p in plan.pairs] == [("untouched_legacy", True)]

    _apply_with_snapshot(tmp_path, "two.json")

    assert arrow(provider, d2).configuration.data == mappings(provider, d2, default="later")
    assert route_graph.validate().ok


def test_a_later_legacy_pair_that_ends_up_disabled_is_missing_not_expected(
    make_provider, make_destination, make_route
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1]))
    migrate()
    make_route([provider], [d2])
    plan = route_graph.build_plan()
    route_graph.apply_plan(plan)
    Route.objects.filter(pk=arrow(provider, d2).pk).update(enabled=False)

    result = route_graph.validate(plan)

    assert result.missing == [(str(provider.pk), str(d2.pk))]
    assert result.expected_disabled == []


def test_dry_run_lists_the_pairs_that_stop_delivering(make_provider, make_destination, make_route):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1]))
    make_route([provider], [d2])
    out = io.StringIO()

    call_command("migrate_routes_to_pairs", stdout=out)

    assert f"stops delivering: {provider.pk} -> {d2.pk} reason=non_default_only" in out.getvalue()
    assert f"-> {d1.pk}" not in out.getvalue()


def test_a_pair_that_already_has_an_arrow_is_not_converted_again(
    make_provider, make_destination, make_route, tmp_path
):
    provider, destination = make_provider(), make_destination()
    set_default(provider, make_route([provider], [destination]))
    _apply_with_snapshot(tmp_path, "one.json")
    duplicate = make_route([provider], [destination])

    snapshot = _apply_with_snapshot(tmp_path, "two.json")

    assert Route.objects.filter(provider=provider, destination=destination).count() == 1
    assert Route.objects.get(pk=duplicate.pk).superseded


def test_rollback_with_a_snapshot_keeps_a_configuration_somebody_attached_afterwards(
    make_provider, make_destination, make_route, tmp_path
):
    provider, d1, d2 = make_provider(), make_destination(), make_destination()
    set_default(provider, make_route([provider], [d1], data=mappings(provider, d1)))
    snapshot = _apply_with_snapshot(tmp_path)
    arrow = Route.objects.get(provider=provider)
    chosen = RouteConfiguration.objects.create(name="chosen", data={"a": 1})
    Route.objects.filter(pk=arrow.pk).update(configuration=chosen)
    out = io.StringIO()

    call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", snapshot, "--force", stdout=out)

    assert RouteConfiguration.objects.filter(pk=chosen.pk).exists()


def test_rollback_with_a_snapshot_restores_the_age_of_a_reused_row_and_the_tasks_enabled_then(
    pull_task, provider_lotek_panthera, make_destination, make_route, tmp_path
):
    from datetime import timedelta

    old = make_route([provider_lotek_panthera], [make_destination()])
    set_default(provider_lotek_panthera, old)
    older = old.created_at - timedelta(days=30)
    Route.objects.filter(pk=old.pk).update(created_at=older)
    _set_task(pull_task, True)
    snapshot = _apply_with_snapshot(tmp_path)
    pull_task.enabled = False
    pull_task.save()

    call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", snapshot, "--force", stdout=io.StringIO())

    pull_task.refresh_from_db()
    assert pull_task.enabled
    assert Route.objects.get(pk=old.pk).created_at == older


def test_rollback_with_a_snapshot_keeps_paused_the_task_of_an_integration_disabled_since(
    pull_task, provider_lotek_panthera, make_destination, make_route, tmp_path
):
    set_default(provider_lotek_panthera, make_route([provider_lotek_panthera], [make_destination()]))
    _set_task(pull_task, True)
    snapshot = _apply_with_snapshot(tmp_path)
    provider_lotek_panthera.refresh_from_db()
    provider_lotek_panthera.enabled = False
    provider_lotek_panthera.save()

    call_command("migrate_routes_to_pairs", "--rollback", "--snapshot", snapshot, stdout=io.StringIO())

    pull_task.refresh_from_db()
    assert not pull_task.enabled
