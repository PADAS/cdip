import pytest
from django_celery_beat.models import PeriodicTask

from integrations.models import Integration, Route, RouteProvider

pytestmark = pytest.mark.django_db


@pytest.fixture
def pull_task(provider_lotek_panthera, lotek_action_auth, lotek_action_pull_positions):
    # The fixture's legacy default route keeps the task on; remove it so only arrows count.
    RouteProvider.objects.filter(integration=provider_lotek_panthera).delete()
    task = PeriodicTask.objects.get(task="integrations.tasks.run_integration")
    task.refresh_from_db()
    return task


@pytest.fixture
def destination(organization, integration_type_er):
    return Integration.objects.create(
        type=integration_type_er, owner=organization, name="Pull destination", base_url="https://dest.test.org"
    )


def _arrow(provider, destination, enabled=True):
    return Route.objects.create(
        owner=provider.owner, name="arrow", provider=provider, destination=destination, enabled=enabled
    )


def test_an_enabled_arrow_turns_the_pull_task_on(provider_lotek_panthera, pull_task, destination):
    assert not pull_task.enabled

    _arrow(provider_lotek_panthera, destination)

    pull_task.refresh_from_db()
    assert pull_task.enabled


def test_disabling_the_last_arrow_pauses_the_pull_task(provider_lotek_panthera, pull_task, destination):
    arrow = _arrow(provider_lotek_panthera, destination)

    arrow.enabled = False
    arrow.save()

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_the_pull_task_stays_on_while_another_arrow_is_enabled(
    provider_lotek_panthera, pull_task, destination, organization, integration_type_er
):
    other = Integration.objects.create(
        type=integration_type_er, owner=organization, name="Other", base_url="https://other.test.org"
    )
    first = _arrow(provider_lotek_panthera, destination)
    _arrow(provider_lotek_panthera, other)

    first.delete()

    pull_task.refresh_from_db()
    assert pull_task.enabled


def test_deleting_the_last_arrow_pauses_the_pull_task(provider_lotek_panthera, pull_task, destination):
    arrow = _arrow(provider_lotek_panthera, destination)

    arrow.delete()

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_a_disabled_integration_keeps_its_pull_task_off(provider_lotek_panthera, pull_task, destination):
    provider_lotek_panthera.enabled = False
    provider_lotek_panthera.save()

    _arrow(provider_lotek_panthera, destination)

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_a_draft_does_not_turn_the_pull_task_on(provider_lotek_panthera, pull_task):
    Route.objects.create(
        owner=provider_lotek_panthera.owner, name="draft", provider=provider_lotek_panthera, enabled=False
    )

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_a_partial_save_that_leaves_enabled_alone_does_not_resume_a_paused_task(
    provider_lotek_panthera, pull_task, destination
):
    arrow = _arrow(provider_lotek_panthera, destination)
    PeriodicTask.objects.filter(pk=pull_task.pk).update(enabled=False)

    arrow.notes = "renamed"
    arrow.save(update_fields=["notes"])

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_a_full_save_of_an_unchanged_pair_does_not_resume_a_paused_task(
    provider_lotek_panthera, pull_task, destination
):
    arrow = _arrow(provider_lotek_panthera, destination)
    PeriodicTask.objects.filter(pk=pull_task.pk).update(enabled=False)

    arrow.notes = "only a note"
    arrow.save()

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_deleting_an_arrow_never_resumes_a_paused_task(
    provider_lotek_panthera, pull_task, destination, organization, integration_type_er
):
    other = Integration.objects.create(
        type=integration_type_er, owner=organization, name="Other", base_url="https://other.test.org"
    )
    _arrow(provider_lotek_panthera, destination)
    doomed = _arrow(provider_lotek_panthera, other)
    PeriodicTask.objects.filter(pk=pull_task.pk).update(enabled=False)

    doomed.delete()

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_a_new_pull_configuration_stays_paused_when_every_arrow_of_the_provider_is_off(
    organization, integration_type_lotek, lotek_action_pull_positions, destination
):
    from integrations.models import IntegrationConfiguration

    provider = Integration.objects.create(
        type=integration_type_lotek, owner=organization, name="Lotek", base_url="https://lotek.test.org"
    )
    RouteProvider.objects.filter(integration=provider).delete()
    _arrow(provider, destination, enabled=False)

    config = IntegrationConfiguration.objects.create(
        integration=provider, action=lotek_action_pull_positions, data={}
    )

    config.periodic_task.refresh_from_db()
    assert not config.periodic_task.enabled


def test_an_arrow_to_a_movebank_destination_refreshes_the_permissions(
    provider_lotek_panthera, organization, integration_type_movebank, django_capture_on_commit_callbacks
):
    from unittest import mock

    movebank = Integration.objects.create(
        type=integration_type_movebank, owner=organization, name="MB", base_url="https://mb.test.org"
    )

    with mock.patch("integrations.signals.recreate_and_send_movebank_permissions_csv_file") as task:
        with django_capture_on_commit_callbacks(execute=True):
            _arrow(provider_lotek_panthera, movebank)

    task.delay.assert_called_once()


def test_switching_an_arrow_takes_the_provider_row_lock(provider_lotek_panthera, pull_task, destination):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    arrow = _arrow(provider_lotek_panthera, destination)

    with CaptureQueriesContext(connection) as on_save:
        arrow.enabled = False
        arrow.save()
    with CaptureQueriesContext(connection) as on_delete:
        arrow.delete()

    assert any("FOR UPDATE" in q["sql"] for q in on_save)
    assert any("FOR UPDATE" in q["sql"] for q in on_delete)


def _status(integration, value):
    from integrations.models import IntegrationStatus

    IntegrationStatus.objects.update_or_create(integration=integration, defaults={"status": value})


def test_a_provider_made_of_arrows_alone_has_no_legacy_default_route_to_miss(
    provider_lotek_panthera, pull_task, destination
):
    from integrations.models.v2.services import DefaultRouteState, get_default_route_state

    Integration.objects.filter(pk=provider_lotek_panthera.pk).update(default_route=None)
    provider_lotek_panthera.refresh_from_db()
    assert provider_lotek_panthera.default_route is None
    _arrow(provider_lotek_panthera, destination)

    assert get_default_route_state(provider_lotek_panthera) == DefaultRouteState.VALID


def test_a_disabled_arrow_to_an_unhealthy_destination_does_not_make_the_connection_unhealthy(
    provider_lotek_panthera, pull_task, destination, organization, integration_type_er
):
    from integrations.models.v2.services import ConnectionStatus, filter_connections_by_status

    broken = Integration.objects.create(
        type=integration_type_er, owner=organization, name="Broken", base_url="https://broken.test.org"
    )
    _arrow(provider_lotek_panthera, destination)
    _arrow(provider_lotek_panthera, broken, enabled=False)
    _status(provider_lotek_panthera, "healthy")
    _status(destination, "healthy")
    _status(broken, "unhealthy")
    providers = Integration.objects.filter(pk=provider_lotek_panthera.pk)

    assert not filter_connections_by_status(providers, ConnectionStatus.UNHEALTHY.value).exists()
    assert filter_connections_by_status(providers, ConnectionStatus.HEALTHY.value).exists()



def test_route_columns_added_by_the_graph_keep_a_database_default():
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'integrations_route' "
            "AND column_name IN ('enabled', 'superseded', 'notes', 'name_is_auto') AND column_default IS NULL"
        )
        assert cursor.fetchall() == []


def test_a_switch_that_leaves_other_rules_does_not_resume_a_paused_task(
    provider_lotek_panthera, pull_task, destination, organization, integration_type_er
):
    other = Integration.objects.create(
        type=integration_type_er, owner=organization, name="Other", base_url="https://other2.test.org"
    )
    first = _arrow(provider_lotek_panthera, destination)
    _arrow(provider_lotek_panthera, other)
    pull_task.enabled = False
    pull_task.save()

    first.enabled = False
    first.save()
    first.enabled = True
    first.save()

    pull_task.refresh_from_db()
    assert not pull_task.enabled


def test_repointing_an_arrow_pauses_the_pulls_of_the_provider_it_left(
    provider_lotek_panthera, pull_task, destination, organization, integration_type_lotek
):
    arrow = _arrow(provider_lotek_panthera, destination)
    assert PeriodicTask.objects.get(pk=pull_task.pk).enabled
    new_provider = Integration.objects.create(
        type=integration_type_lotek, owner=organization, name="New provider", base_url="https://np.test.org"
    )

    arrow.provider = new_provider
    arrow.save()

    pull_task.refresh_from_db()
    assert not pull_task.enabled


# --- admin and API guards ------------------------------------------------------


def _route_form(route, **overrides):
    from integrations.admin import RouteAdminForm

    data = {"name": route.name, "owner": route.owner_id, "enabled": route.enabled, **overrides}
    return RouteAdminForm(data=data, instance=route)


def test_the_admin_refuses_to_switch_off_an_untouched_legacy_route(organization):
    legacy = Route.objects.create(owner=organization, name="legacy")

    form = _route_form(legacy, enabled=False)

    assert not form.is_valid()
    assert "switched off" in str(form.errors)


def test_the_admin_refuses_to_enable_a_draft_and_to_set_the_ends_of_a_route_with_several_pairs(
    organization, provider_lotek_panthera, destination
):
    draft = Route.objects.create(
        owner=organization, name="draft", provider=provider_lotek_panthera, enabled=False, legacy_route_id=provider_lotek_panthera.pk
    )
    assert not _route_form(draft, provider=provider_lotek_panthera.pk, enabled=True).is_valid()

    many = Route.objects.create(owner=organization, name="many")
    for integration in (provider_lotek_panthera, destination):
        RouteProvider.objects.create(route=many, integration=integration)
    many.destinations.add(destination)
    form = _route_form(many, provider=provider_lotek_panthera.pk, destination=destination.pk, enabled=False)
    assert not form.is_valid()
    assert "several" in str(form.errors)


def test_a_graph_row_shows_no_list_inlines_in_the_admin(organization, provider_lotek_panthera, destination, rf, admin_user):
    from django.contrib.admin.sites import site
    from integrations.admin import RouteAdmin

    arrow = _arrow(provider_lotek_panthera, destination)
    request = rf.get("/")
    request.user = admin_user
    model_admin = RouteAdmin(Route, site)

    assert model_admin.get_inline_instances(request, arrow) == []
    assert model_admin.get_inline_instances(request, Route(owner=organization, name="legacy")) != []


def test_the_default_route_decision_ignores_superseded_and_disabled_rows(
    provider_lotek_panthera, destination, organization, integration_type_er
):
    from integrations.models.v2.default_route import decide_default_route

    other = Integration.objects.create(
        type=integration_type_er, owner=organization, name="Third", base_url="https://third.test.org"
    )
    old = Route.objects.create(owner=organization, name="old", superseded=True)
    RouteProvider.objects.create(route=old, integration=provider_lotek_panthera)
    off = _arrow(provider_lotek_panthera, destination, enabled=False)
    on = _arrow(provider_lotek_panthera, other)

    decision = decide_default_route(provider_lotek_panthera)

    assert decision.route.pk == on.pk
    assert off.pk != decision.route.pk and old.pk != decision.route.pk


def test_several_arrows_never_make_the_default_route_ambiguous(
    provider_lotek_panthera, destination, organization, integration_type_er
):
    from integrations.models.v2.default_route import decide_default_route

    RouteProvider.objects.filter(integration=provider_lotek_panthera).delete()
    other = Integration.objects.create(
        type=integration_type_er, owner=organization, name="Fourth", base_url="https://fourth.test.org"
    )
    first = _arrow(provider_lotek_panthera, destination)
    _arrow(provider_lotek_panthera, other)

    assert decide_default_route(provider_lotek_panthera).route.pk == first.pk
