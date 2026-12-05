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
