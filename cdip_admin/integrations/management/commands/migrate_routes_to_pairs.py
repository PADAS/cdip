"""Turn hyperedge routes into one-arrow routes (provider -> destination).

Dry by default: prints what would be created. --apply writes it in one
transaction; --rollback restores the legacy rows. Run validate_route_migration
after --apply.
"""
from django.core.management.base import BaseCommand, CommandError

from integrations import route_graph


class Command(BaseCommand):
    help = "Plan, apply or roll back the migration of routes to one provider and one destination."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the arrows.")
        parser.add_argument("--rollback", action="store_true", help="Restore the legacy routes.")
        parser.add_argument(
            "--force", action="store_true", help="Roll back even if arrows were created after the migration."
        )

        parser.add_argument(
            "--allow-unmigrated",
            action="store_true",
            help="Apply even if some route has a provider that is also its own destination (that pair stops delivering).",
        )

    def handle(self, *args, **options):
        if options["apply"] and options["rollback"]:
            raise CommandError("Use --apply or --rollback, not both.")
        if options["rollback"]:
            created_since = route_graph.arrows_created_since_migration()
            if created_since and not options["force"]:
                raise CommandError(
                    f"{created_since} arrow(s) were created after the migration and have no legacy route "
                    "to go back to; a rollback would leave them as they are. Pass --force to roll back anyway."
                )
            route_graph.rollback()
            self.stdout.write("Rolled back: legacy routes restored.")
            return
        plan = route_graph.build_plan()
        for name, value in plan.counts().items():
            self.stdout.write(f"{name}: {value}")
        for route_id, reason in sorted(plan.unmigrated.items()):
            self.stdout.write(f"not migrated: route {route_id} ({reason})")
        for pair in plan.pairs:
            if len(pair.route_ids) > 1 or not pair.enabled:
                self.stdout.write(
                    f"review: {pair.provider_id} -> {pair.destination_id} "
                    f"reason={pair.reason} routes={','.join(pair.route_ids)}"
                )
        if not options["apply"]:
            self.stdout.write("Dry run. Nothing written; pass --apply.")
            return
        try:
            route_graph.apply_plan(plan, allow_unmigrated=options["allow_unmigrated"])
        except RuntimeError as exc:
            raise CommandError(str(exc))
        self.stdout.write("Applied.")
