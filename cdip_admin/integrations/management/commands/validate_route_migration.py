"""Compare what each provider delivers before and after the arrows.

For every provider, the set of (destination, configuration, filters) of the
legacy routes (union of destinations, default route's configuration and filters)
must equal the one of its enabled arrows. Pairs migrated disabled are listed as
expected exceptions. Exit code 1 on any other difference.
"""
from django.core.management.base import BaseCommand, CommandError

from integrations import route_graph


class Command(BaseCommand):
    help = "Check that the arrows deliver exactly what the legacy routes deliver."

    def handle(self, *args, **options):
        result = route_graph.validate()
        self.stdout.write(
            f"providers: {result.providers} same: {result.same} "
            f"expected_disabled: {len(result.expected_disabled)} "
            f"missing: {len(result.missing)} extra: {len(result.extra)} "
            f"differing: {len(result.differing)}"
        )
        for label, pairs in (
            ("expected disabled", result.expected_disabled),
            ("MISSING", result.missing),
            ("EXTRA", result.extra),
            ("DIFFERS", result.differing),
        ):
            for provider_id, destination_id in sorted(pairs):
                self.stdout.write(f"{label}: {provider_id} -> {destination_id}")
        if not result.ok:
            raise CommandError("Validation failed.")
