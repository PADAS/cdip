"""Turn hyperedge routes into one-arrow routes (provider -> destination).

Dry by default: prints what would be created. --apply writes it in one transaction, under a
lock, validates before committing and writes a snapshot; it can run again later over legacy
routes created since. --rollback restores the legacy rows and checks the snapshots first.
"""
import json
import os
from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from integrations import route_graph


class Command(BaseCommand):
    help = "Plan, apply or roll back the migration of routes to one provider and one destination."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the arrows.")
        parser.add_argument("--rollback", action="store_true", help="Restore the legacy routes.")
        parser.add_argument(
            "--force",
            action="store_true",
            help="Roll back even if migrated rows changed or arrows were created after the migration.",
        )
        parser.add_argument(
            "--snapshot",
            action="append",
            default=[],
            help="--apply: file to create (default route_migration_<time>.json). "
            "--rollback: the snapshot of every run not yet rolled back, one option each. A rollback "
            "undoes all runs at once; without --force it refuses if a migrated row is in no given snapshot.",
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
            snapshots = []
            for path in options["snapshot"]:
                with open(path) as handle:
                    snapshots.append(json.load(handle))
            if not snapshots and not options["force"]:
                raise CommandError(
                    "Pass the --snapshot file(s) written by --apply, or --force to roll back without checking."
                )
            try:
                route_graph.rollback(snapshots, force=options["force"])
            except route_graph.RollbackRefused as exc:
                for problem in exc.problems[:50]:
                    self.stdout.write(problem)
                raise CommandError(f"{exc} Pass --force to roll back anyway.")
            self.stdout.write("Rolled back: legacy routes restored.")
            return
        plan = route_graph.build_plan()
        for name, value in plan.counts().items():
            self.stdout.write(f"{name}: {value}")
        for route_id, reason in sorted(plan.unmigrated.items()):
            self.stdout.write(f"not migrated: route {route_id} ({reason})")
        for pair in plan.pairs:
            if not pair.enabled:
                label = "stops delivering"
            elif len(pair.route_ids) > 1:
                label = "review"
            else:
                continue
            self.stdout.write(
                f"{label}: {pair.provider_id} -> {pair.destination_id} "
                f"reason={pair.reason} routes={','.join(pair.route_ids)}"
            )
        if not options["apply"]:
            self.stdout.write("Dry run. Nothing written; pass --apply.")
            return
        path = os.path.abspath(
            options["snapshot"][0] if options["snapshot"] else f"route_migration_{datetime.now():%Y%m%d_%H%M%S}.json"
        )
        try:
            handle = open(path, "x")
        except FileExistsError:
            raise CommandError(f"{path} already exists; pass another --snapshot file.")
        except OSError as exc:
            raise CommandError(f"Cannot create the snapshot {path}: {exc}")

        def write_snapshot(snapshot):
            json.dump(snapshot, handle, indent=1)
            handle.flush()
            os.fsync(handle.fileno())

        try:
            with handle:
                route_graph.apply(allow_unmigrated=options["allow_unmigrated"], write_snapshot=write_snapshot)
        except BaseException as exc:
            os.remove(path)
            if isinstance(exc, RuntimeError):
                raise CommandError(str(exc))
            raise
        self.stdout.write(f"Applied. Snapshot: {path} (keep it: --rollback reads it).")
