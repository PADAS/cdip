"""Migrate hyperedge routes (M2M providers x destinations) into one-arrow routes.

POC for the route-graph proposal: every arrow is a Route with `provider` and
`destination` set. The M2M tables and `Integration.default_route` are left as they
are, so `rollback` can put every legacy row back, and `validate` can compare what
routing delivers today (union of the provider's destinations, configuration and
filters of its default route) with what the arrows deliver.
"""
import copy
import hashlib
import json
from datetime import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from integrations.models import (
    Integration,
    Route,
    RouteConfiguration,
    RouteDestination,
    RouteProvider,
    SourceFilter,
)
from integrations.provider_views import auto_route_name

Pair = Tuple[str, str]


@dataclass
class PairPlan:
    provider_id: str
    destination_id: str
    route_ids: List[str]  # legacy routes that contain the pair, oldest first
    config_route_id: str  # the legacy route whose configuration and filters apply
    enabled: bool
    reason: str  # default | untouched_legacy | non_default_only | no_default_route
    reuse_route_id: Optional[str] = None  # a 1x1 legacy row that becomes the arrow
    merged_route_ids: List[str] = field(default_factory=list)


@dataclass
class DraftPlan:
    """A route still missing its provider or its destination. It is kept, disabled,
    so the user can finish configuring it; routing and the neighborhood walk ignore it."""

    route_id: str  # legacy route it comes from
    provider_id: Optional[str]
    destination_id: Optional[str]
    reuse: bool  # the legacy row becomes the draft; otherwise a copy is created


@dataclass
class Plan:
    pairs: List[PairPlan] = field(default_factory=list)
    drafts: List[DraftPlan] = field(default_factory=list)
    unmigrated: Dict[str, str] = field(default_factory=dict)  # route id -> reason
    skipped_existing: int = 0  # pairs that already have an arrow; the arrow stays as it is
    skipped_route_ids: List[str] = field(default_factory=list)  # their legacy routes

    def counts(self):
        return {
            "arrows": len(self.pairs),
            "reused_rows": sum(1 for p in self.pairs if p.reuse_route_id),
            "new_rows": sum(1 for p in self.pairs if not p.reuse_route_id),
            "disabled": sum(1 for p in self.pairs if not p.enabled),
            "collisions": sum(1 for p in self.pairs if len(p.route_ids) > 1),
            "drafts": len(self.drafts),
            "unmigrated": len(self.unmigrated),
            "skipped_existing": self.skipped_existing,
        }


def trim_configuration(data, provider_id, destination_id):
    """`data` with field_mappings cut down to the single (provider, destination)
    pair; every other key is kept as it is."""
    data = copy.deepcopy(data or {})
    mappings = data.get("field_mappings")
    if not isinstance(mappings, dict):
        return data
    trimmed = {}
    for provider_key, actions in mappings.items():
        if str(provider_key) != str(provider_id) or not isinstance(actions, dict):
            continue
        kept = {}
        for action, destinations in actions.items():
            if not isinstance(destinations, dict):
                continue
            for destination_key, rule in destinations.items():
                if str(destination_key) == str(destination_id):
                    kept.setdefault(action, {})[destination_key] = rule
        if kept:
            trimmed[provider_key] = kept
    data["field_mappings"] = trimmed
    return data


def _load_legacy():
    providers = defaultdict(list)
    for route_id, integration_id in RouteProvider.objects.values_list(
        "route_id", "integration_id"
    ):
        providers[str(route_id)].append(str(integration_id))
    destinations = defaultdict(list)
    for route_id, integration_id in RouteDestination.objects.values_list(
        "route_id", "integration_id"
    ):
        destinations[str(route_id)].append(str(integration_id))
    defaults = {
        str(pk): str(route_id) if route_id else None
        for pk, route_id in Integration.objects.values_list("pk", "default_route_id")
    }
    # a row with ends is an arrow made through the API; one an earlier run converted carries
    # legacy_route_id; a superseded one is already represented by its arrows
    routes = list(
        Route.objects.filter(
            legacy_route_id__isnull=True, provider__isnull=True, destination__isnull=True, superseded=False
        )
        .order_by("created_at", "pk")
        .values_list("pk", flat=True)
    )
    return providers, destinations, defaults, [str(r) for r in routes]


def _plan_drafts(plan, route_id, providers, destinations):
    """One draft per node of the side that exists; the first one keeps the row."""
    if providers:
        nodes = [(p, None) for p in providers]
    elif destinations:
        nodes = [(None, d) for d in destinations]
    else:
        nodes = [(None, None)]
    for index, (provider_id, destination_id) in enumerate(nodes):
        plan.drafts.append(DraftPlan(route_id, provider_id, destination_id, index == 0))


def build_plan() -> Plan:
    providers, destinations, defaults, route_ids = _load_legacy()
    plan = Plan()
    routes_by_pair: Dict[Pair, List[str]] = {}
    for route_id in route_ids:
        route_providers = providers.get(route_id, [])
        route_destinations = destinations.get(route_id, [])
        if not route_providers or not route_destinations:
            _plan_drafts(plan, route_id, route_providers, route_destinations)
            continue
        for provider_id in route_providers:
            for destination_id in route_destinations:
                if provider_id == destination_id:
                    plan.unmigrated.setdefault(route_id, "provider_is_destination")
                    continue
                pair_routes = routes_by_pair.setdefault((provider_id, destination_id), [])
                if route_id not in pair_routes:
                    pair_routes.append(route_id)

    existing = {
        (str(p), str(d))
        for p, d in Route.objects.filter(provider__isnull=False, destination__isnull=False).values_list(
            "provider_id", "destination_id"
        )
    }
    graph_providers = {
        str(p) for p in Route.objects.filter(provider__isnull=False).values_list("provider_id", flat=True)
    }
    used_rows = set()
    for (provider_id, destination_id), pair_routes in routes_by_pair.items():
        if (provider_id, destination_id) in existing:
            # a later run over legacy routes created since: the arrow already delivers this pair
            plan.skipped_existing += 1
            plan.skipped_route_ids.extend(pair_routes)
            continue
        default_route_id = defaults.get(provider_id)
        if default_route_id is not None and default_route_id in pair_routes:
            config_route_id, enabled, reason = default_route_id, True, "default"
        elif provider_id in graph_providers:
            # routing_rules delivers an untouched legacy route of such a provider as it is,
            # whatever its default route; the oldest one wins a destination two routes reach
            config_route_id, enabled, reason = pair_routes[0], True, "untouched_legacy"
        elif default_route_id is None:
            config_route_id, enabled, reason = pair_routes[0], False, "no_default_route"
        else:
            config_route_id, enabled, reason = pair_routes[0], False, "non_default_only"
        is_single_arrow = (
            len(providers[config_route_id]) == 1
            and len(destinations[config_route_id]) == 1
        )
        reuse = config_route_id if is_single_arrow and config_route_id not in used_rows else None
        if reuse:
            used_rows.add(reuse)
        plan.pairs.append(
            PairPlan(
                provider_id=provider_id,
                destination_id=destination_id,
                route_ids=pair_routes,
                config_route_id=config_route_id,
                enabled=enabled,
                reason=reason,
                reuse_route_id=reuse,
                merged_route_ids=[r for r in pair_routes if r != config_route_id],
            )
        )
    return plan


def _filter_coverage(legacy_filter):
    """Providers a legacy list filter restricts: its stored scope plus the providers of its
    sources. A filter with neither restricts nobody."""
    covered = {str(pk) for pk in legacy_filter.covered_providers.values_list("pk", flat=True)}
    covered |= {
        str(pk)
        for pk in legacy_filter.sources.values_list("integration_id", flat=True)
    }
    return covered


def _copy_filters(source_route, new_route, provider, destination):
    for legacy in SourceFilter.objects.filter(
        routing_rule=source_route, destination=destination
    ):
        if str(provider.pk) not in _filter_coverage(legacy):
            continue
        sources = list(legacy.sources.filter(integration=provider))
        copied = SourceFilter.objects.create(
            type=legacy.type,
            mode=legacy.mode,
            order_number=legacy.order_number,
            name=legacy.name,
            description=legacy.description,
            selector=copy.deepcopy(legacy.selector),
            routing_rule=new_route,
            destination=destination,
            include_default_source=legacy.include_default_source,
            enabled=legacy.enabled,
        )
        copied.sources.set(sources)
        copied.covered_providers.set([provider])


def _keep_age(route, created_at):
    # created_at is auto_now_add, so it can only be set with an UPDATE
    Route.objects.filter(pk=route.pk).update(created_at=created_at)


def apply_plan(plan: Plan, allow_unmigrated: bool = False):
    from integrations.signals import route_sync_suspended

    with route_sync_suspended():
        return _apply_plan(plan, allow_unmigrated)


def apply(allow_unmigrated: bool = False, write_snapshot=None):
    """Plan and write under a lock, and commit only if the arrows deliver what the legacy
    routes did. Returns the snapshot `rollback` checks against; `write_snapshot` is called
    with it before the commit, so a failed write leaves nothing migrated. It can run again
    later: it only reads legacy routes that no earlier run has converted."""
    from integrations.signals import route_sync_suspended

    with route_sync_suspended():
        return _apply(allow_unmigrated, write_snapshot)


def _lock(*models):
    # reads stay open; a row edited between the check and the write would otherwise be missed
    tables = ", ".join(connection.ops.quote_name(model._meta.db_table) for model in models)
    with connection.cursor() as cursor:
        cursor.execute(f"LOCK TABLE {tables} IN SHARE ROW EXCLUSIVE MODE")


@transaction.atomic
def _apply(allow_unmigrated, write_snapshot):
    _lock(Route, RouteProvider, RouteDestination)
    plan = build_plan()
    snapshot = _apply_plan(plan, allow_unmigrated)
    # pairs an earlier run migrated may have been edited since, legitimately
    result = validate(plan)
    if not result.ok:
        failing = [
            f"{kind} {provider_id} -> {destination_id}"
            for kind, pairs in (("missing", result.missing), ("extra", result.extra), ("differing", result.differing))
            for provider_id, destination_id in sorted(pairs)
        ]
        raise RuntimeError(
            f"Validation failed, nothing written: {len(result.missing)} missing, "
            f"{len(result.extra)} extra, {len(result.differing)} differing:\n" + "\n".join(failing)
        )
    if write_snapshot:
        write_snapshot(snapshot)
    return snapshot


@transaction.atomic
def _apply_plan(plan: Plan, allow_unmigrated: bool):
    if plan.unmigrated and not allow_unmigrated:
        raise RuntimeError(
            f"{len(plan.unmigrated)} route(s) hold a pair whose provider is also its destination, "
            "which a graph cannot store as an arrow and would stop delivering: "
            + ", ".join(sorted(plan.unmigrated))
            + ". Fix them or pass --allow-unmigrated."
        )
    touched = []
    created_configurations = []
    original_age = {}
    node_ids = {p.provider_id for p in plan.pairs} | {p.destination_id for p in plan.pairs}
    node_ids |= {d.provider_id for d in plan.drafts} | {d.destination_id for d in plan.drafts}
    integrations = {
        str(i.pk): i for i in Integration.objects.filter(pk__in=node_ids - {None})
    }
    source_ids = (
        {r for p in plan.pairs for r in p.route_ids}
        | {d.route_id for d in plan.drafts}
        | set(plan.skipped_route_ids)
    )
    legacy_routes = {
        str(r.pk): r
        for r in Route.objects.filter(pk__in=source_ids).select_related("configuration")
    }
    for draft in plan.drafts:
        source_route = legacy_routes[draft.route_id]
        provider = integrations.get(draft.provider_id)
        destination = integrations.get(draft.destination_id)
        if draft.reuse:
            route = source_route
            route.provider, route.destination = provider, destination
            route.enabled = False
            route.legacy_route_id = source_route.pk
            route.legacy_configuration = source_route.configuration
            route.save()
            touched.append(route.pk)
            continue
        configuration = None
        if source_route.configuration_id:
            configuration = RouteConfiguration.objects.create(
                name=source_route.configuration.name,
                data=copy.deepcopy(source_route.configuration.data),
            )
            created_configurations.append(configuration.pk)
        draft = Route.objects.create(
            owner=source_route.owner,
            name=f"{source_route.name} ({(provider or destination).name})"[:200],
            additional=copy.deepcopy(source_route.additional),
            configuration=configuration,
            provider=provider,
            destination=destination,
            enabled=False,
            legacy_route_id=source_route.pk,
            legacy_configuration=source_route.configuration,
        )
        _keep_age(draft, source_route.created_at)
        touched.append(draft.pk)
    for pair in plan.pairs:
        provider = integrations[pair.provider_id]
        destination = integrations[pair.destination_id]
        source_route = legacy_routes[pair.config_route_id]
        configuration = None
        if source_route.configuration_id:
            configuration = RouteConfiguration.objects.create(
                name=source_route.configuration.name,
                data=trim_configuration(
                    source_route.configuration.data, provider.pk, destination.pk
                ),
            )
            created_configurations.append(configuration.pk)
        if pair.reuse_route_id:
            original_age[source_route.pk] = source_route.created_at
            route = source_route
            route.provider, route.destination = provider, destination
            route.enabled = pair.enabled
            route.legacy_route_id = source_route.pk
            route.legacy_configuration = source_route.configuration
            route.configuration = configuration
            route.save()
        else:
            route = Route.objects.create(
                owner=source_route.owner,
                name=auto_route_name(provider.name, destination.name),
                name_is_auto=True,
                additional=copy.deepcopy(source_route.additional),
                configuration=configuration,
                provider=provider,
                destination=destination,
                enabled=pair.enabled,
                legacy_route_id=source_route.pk,
                legacy_configuration=source_route.configuration,
            )
            _copy_filters(source_route, route, provider, destination)
        # `return_of` orders reverse arrows by age; a reused row keeps its own, a new
        # one takes the age of the oldest legacy route that claimed the pair
        _keep_age(route, min(legacy_routes[r].created_at for r in pair.route_ids))
        touched.append(route.pk)
    reused = {p.reuse_route_id for p in plan.pairs if p.reuse_route_id}
    reused |= {d.route_id for d in plan.drafts if d.reuse}
    Route.objects.filter(pk__in=source_ids - reused).update(superseded=True)
    # `update` sends no signal: a provider whose pairs all migrated disabled no longer delivers
    from integrations.signals import PAUSED_BY_ROUTE_MIGRATION, pause_idle_pull_tasks

    provider_ids = set(
        RouteProvider.objects.filter(route_id__in=source_ids).values_list("integration_id", flat=True)
    )
    tasks_enabled_before = [
        task.pk
        for integration in Integration.objects.filter(pk__in=provider_ids)
        for config in integration.periodic_pull_action_configurations
        if (task := config.periodic_task) and task.enabled
    ]
    paused = pause_idle_pull_tasks(provider_ids)
    # without a snapshot, rollback resumes only the tasks paused here
    for task in paused:
        task.description = f"{task.description} {PAUSED_BY_ROUTE_MIGRATION}".strip()
        task.save()
    return {
        "applied_at": timezone.now().isoformat(),
        "routes": {str(r.pk): _route_state(r) for r in Route.objects.filter(pk__in=touched)},
        "superseded": sorted(str(pk) for pk in source_ids - reused),
        "configurations": sorted(str(pk) for pk in created_configurations),
        "created_at": {str(pk): at.isoformat() for pk, at in original_age.items()},
        "tasks_enabled_before": sorted(str(pk) for pk in tasks_enabled_before),
    }


def _route_state(route):
    return {
        "provider": str(route.provider_id) if route.provider_id else None,
        "destination": str(route.destination_id) if route.destination_id else None,
        "enabled": route.enabled,
        "configuration": str(route.configuration_id) if route.configuration_id else None,
        # a nested PATCH edits the configuration row in place and filters change under the
        # same route id; rollback deletes both
        "configuration_hash": _digest(route.configuration.data if route.configuration_id else None),
        "filters_hash": _digest(
            [
                [
                    f.type, f.mode, f.order_number, f.name, f.description, f.selector,
                    str(f.destination_id), f.include_default_source, f.enabled,
                    sorted(str(pk) for pk in f.sources.values_list("pk", flat=True)),
                    sorted(str(pk) for pk in f.covered_providers.values_list("pk", flat=True)),
                ]
                for f in SourceFilter.objects.filter(routing_rule=route).order_by("pk")
            ]
        ),
    }


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def changes_since(snapshots):
    """What a rollback would revert or lose, one line each: changes to the migrated rows
    since the migration, rows of a run whose snapshot is not given (rollback undoes every
    run at once) and arrows made through the API."""
    problems = []
    for snapshot in snapshots:
        current = {str(r.pk): r for r in Route.objects.filter(pk__in=snapshot["routes"])}
        for pk, expected in snapshot["routes"].items():
            route = current.get(pk)
            if route is None:
                problems.append(f"route {pk} was deleted")
                continue
            now = _route_state(route)
            for key, value in expected.items():
                if now[key] == value:
                    continue
                if key.endswith("_hash"):
                    problems.append(f"route {pk}: {key[:-len('_hash')]} data changed")
                else:
                    problems.append(f"route {pk}: {key} was {value} and is now {now[key]}")
    covered = {pk for snapshot in snapshots for pk in snapshot["routes"]}
    covered_superseded = {pk for snapshot in snapshots for pk in snapshot["superseded"]}
    for pk in Route.objects.filter(legacy_route_id__isnull=False).values_list("pk", flat=True):
        if str(pk) not in covered:
            problems.append(f"route {pk} was migrated by a run whose snapshot is not given")
    for pk in Route.objects.filter(superseded=True).values_list("pk", flat=True):
        if str(pk) not in covered_superseded:
            problems.append(f"route {pk} was superseded by a run whose snapshot is not given")
    created_since = arrows_created_since_migration()
    if created_since:
        problems.append(f"{created_since} arrow(s) were created after the migration and have no legacy route")
    return problems


class RollbackRefused(Exception):
    def __init__(self, problems):
        super().__init__(f"{len(problems)} change(s) since the migration would be reverted or lost by a rollback.")
        self.problems = problems


def arrows_created_since_migration():
    """Arrows with no legacy route behind them: made through the API after the migration."""
    return Route.objects.filter(
        provider__isnull=False, destination__isnull=False, legacy_route_id__isnull=True
    ).count()


def rollback(snapshots=None, force=False):
    """Put every legacy row back and drop what the migration created. With the snapshots of
    the runs, only the configurations they created are deleted, the age of reused rows is
    restored and every pull task that was enabled then is enabled again. Raises
    RollbackRefused, unless forced, when `changes_since` reports anything."""
    from integrations.signals import route_sync_suspended

    with route_sync_suspended():
        _rollback(snapshots or [], force)


@transaction.atomic
def _rollback(snapshots, force=False):
    _lock(Route, RouteProvider, RouteDestination, RouteConfiguration, SourceFilter)
    if not force:
        problems = changes_since(snapshots)
        if problems:
            raise RollbackRefused(problems)
    # a split route whose arrows were all deleted leaves only its superseded row behind
    if not Route.objects.filter(Q(legacy_route_id__isnull=False) | Q(superseded=True)).exists():
        return
    Route.objects.filter(superseded=True).update(superseded=False)
    arrows = list(Route.objects.filter(legacy_route_id__isnull=False))
    if snapshots:
        made_by_migration = {pk for snapshot in snapshots for pk in snapshot["configurations"]}
    else:
        made_by_migration = {
            str(r.configuration_id)
            for r in arrows
            if r.configuration_id and r.configuration_id != r.legacy_configuration_id
        }
    original_age = {pk: at for snapshot in snapshots for pk, at in snapshot["created_at"].items()}
    # restore the legacy rows before deleting arrows: each delete re-syncs the provider's
    # pull tasks, which must already see the restored routing rules
    created = [r for r in arrows if r.legacy_route_id != r.pk]
    for route in arrows:
        if route.legacy_route_id != route.pk:
            continue
        route.configuration_id = route.legacy_configuration_id
        route.provider = route.destination = None
        route.enabled = True
        route.legacy_route_id = route.legacy_configuration = None
        route.save()
        if str(route.pk) in original_age:
            _keep_age(route, datetime.fromisoformat(original_age[str(route.pk)]))
    for route in created:
        route.delete()
    # an arrow made through the API after the migration may still use one of them
    still_used = {
        str(pk)
        for pk in Route.objects.filter(configuration_id__in=made_by_migration).values_list(
            "configuration_id", flat=True
        )
    } | {
        str(pk)
        for pk in Route.objects.filter(legacy_configuration_id__in=made_by_migration).values_list(
            "legacy_configuration_id", flat=True
        )
    }
    RouteConfiguration.objects.filter(pk__in=made_by_migration - still_used).delete()
    _resume_pull_tasks(snapshots)


def _resume_pull_tasks(snapshots):
    """`apply` paused the pull tasks of providers left without routes, and a route switched
    off afterwards can pause one too. The restored routes (saved with no provider, so no
    signal) give those providers routing rules again."""
    from integrations.signals import PAUSED_BY_ROUTE_MIGRATION, _sync_pull_tasks

    was_enabled = {pk for snapshot in snapshots for pk in snapshot["tasks_enabled_before"]}
    # the integration may have been disabled since; a sibling task an admin paused stays paused
    for integration in Integration.objects.filter(configurations_by_integration__periodic_task_id__in=was_enabled).distinct():
        runs = integration.enabled and integration.routing_rules.exists()
        for config in integration.periodic_pull_action_configurations:
            task = config.periodic_task
            if task and str(task.pk) in was_enabled and task.enabled != runs:
                task.enabled = runs
                task.save()
    for integration in Integration.objects.filter(
        pk__in=RouteProvider.objects.values("integration_id")
    ):
        resumed = False
        for config in integration.periodic_pull_action_configurations:
            task = config.periodic_task
            if task and PAUSED_BY_ROUTE_MIGRATION in task.description:
                task.description = task.description.replace(PAUSED_BY_ROUTE_MIGRATION, "").strip()
                task.save()
                resumed = True
        if resumed and not was_enabled:
            _sync_pull_tasks(integration)


# --- validation ---------------------------------------------------------------


def _wire_filters(route, cache):
    """What routing is told about this route's filters, by the same serializer that
    builds the payload, so a coverage mistake cannot cancel out on both sides."""
    if route.pk not in cache:
        from api.v2.serializers import RouteDetailSerializer

        cache[route.pk] = RouteDetailSerializer().get_filters(route)
    return cache[route.pk]


def _filters_signature(route, destination_id, provider_id, cache):
    entry = _wire_filters(route, cache).get(str(destination_id))
    if entry is None:
        return None
    by_provider = entry["by_provider"].get(str(provider_id))
    if by_provider is None:  # the rule does not speak for this provider
        return None
    return (
        entry["type"],
        entry["mode"],
        entry["enabled"],
        tuple(sorted(by_provider)),
    )


def _canonical(data):
    return json.dumps(data or {}, sort_keys=True)


def _legacy_delivery(route, provider_id, destination_id, cache):
    # a reused row already points at its arrow configuration; routing used the original
    original = route.legacy_configuration if route.legacy_route_id else route.configuration
    data = original.data if original else {}
    return (
        _canonical(trim_configuration(data, provider_id, destination_id)),
        _filters_signature(route, destination_id, provider_id, cache),
    )


def legacy_deliveries(provider_id, cache=None):
    """What routing delivers for this provider today: the union of the destinations
    of all its routes, each with the default route's configuration and filters. A pair
    migrated enabled from another legacy route (the provider already had graph rows, so
    routing_rules delivered that route as it is) delivers with that route's."""
    cache = {} if cache is None else cache
    provider = Integration.objects.get(pk=provider_id)
    deliveries = {}
    if provider.default_route_id is not None:
        route_ids = RouteProvider.objects.filter(integration=provider).values("route_id")
        destination_ids = (
            RouteDestination.objects.filter(route_id__in=route_ids)
            .values_list("integration_id", flat=True)
            .distinct()
        )
        default = Route.objects.select_related(
            "configuration", "legacy_configuration"
        ).get(pk=provider.default_route_id)
        deliveries = {
            str(d): _legacy_delivery(default, provider.pk, d, cache)
            for d in destination_ids
            if str(d) != str(provider.pk)
        }
    for arrow in Route.objects.filter(
        provider=provider, destination__isnull=False, enabled=True, legacy_route_id__isnull=False
    ).exclude(legacy_route_id=provider.default_route_id):
        source = Route.objects.select_related("configuration", "legacy_configuration").get(
            pk=arrow.legacy_route_id
        )
        deliveries[str(arrow.destination_id)] = _legacy_delivery(
            source, provider.pk, arrow.destination_id, cache
        )
    return deliveries


def arrow_deliveries(provider_id, cache=None):
    cache = {} if cache is None else cache
    deliveries = {}
    # arrows made through the API after the migration have no legacy route to compare with
    for route in Route.objects.filter(
        provider_id=provider_id, enabled=True, legacy_route_id__isnull=False
    ).select_related("configuration"):
        data = route.configuration.data if route.configuration_id else {}
        deliveries[str(route.destination_id)] = (
            _canonical(data),
            _filters_signature(route, route.destination_id, provider_id, cache),
        )
    return deliveries


@dataclass
class Validation:
    providers: int = 0
    same: int = 0
    expected_disabled: List[Tuple[str, str]] = field(default_factory=list)
    missing: List[Tuple[str, str]] = field(default_factory=list)
    extra: List[Tuple[str, str]] = field(default_factory=list)
    differing: List[Tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self):
        return not (self.missing or self.extra or self.differing)


def validate(plan: Optional[Plan] = None) -> Validation:
    """Compare, per provider, (destination, configuration, filters) before and after;
    with a plan, only its pairs.

    A pair that delivers today but whose arrow was migrated disabled (it was only in
    a non-default route, or the provider has no default route) is an expected
    exception, reported but not a failure."""
    result = Validation()
    planned = None if plan is None else {(p.provider_id, p.destination_id): p for p in plan.pairs}
    if planned is not None:
        provider_ids = {provider_id for provider_id, _ in planned}
    else:
        provider_ids = set(
            str(p) for p in RouteProvider.objects.values_list("integration_id", flat=True)
        ) | set(str(p) for p in Route.objects.filter(provider__isnull=False, destination__isnull=False).values_list("provider_id", flat=True))
    disabled = {
        (str(p), str(d))
        for p, d in Route.objects.filter(
            provider__isnull=False, destination__isnull=False, enabled=False
        ).values_list("provider_id", "destination_id")
    }
    default_route_of = dict(
        Integration.objects.filter(default_route__isnull=False).values_list("pk", "default_route_id")
    )
    destinations_of = defaultdict(set)
    for route_id, destination_id in RouteDestination.objects.values_list("route_id", "integration_id"):
        destinations_of[route_id].add(destination_id)
    default_destinations = {
        (str(provider_id), str(destination_id))
        for provider_id, route_id in default_route_of.items()
        for destination_id in destinations_of[route_id]
    }
    cache = {}
    for provider_id in sorted(provider_ids):
        result.providers += 1
        before = legacy_deliveries(provider_id, cache)
        after = arrow_deliveries(provider_id, cache)
        for destination_id in before.keys() | after.keys():
            key = (provider_id, destination_id)
            if planned is not None and key not in planned:
                continue
            if destination_id not in after:
                # only a pair outside the default route migrates disabled on purpose, and
                # never one of a provider that already had graph rows
                planned_enabled = planned is not None and planned[key].enabled
                if key in disabled and key not in default_destinations and not planned_enabled:
                    result.expected_disabled.append(key)
                else:
                    result.missing.append(key)
            elif destination_id not in before:
                result.extra.append(key)
            elif before[destination_id] != after[destination_id]:
                result.differing.append(key)
            else:
                result.same += 1
    return result
