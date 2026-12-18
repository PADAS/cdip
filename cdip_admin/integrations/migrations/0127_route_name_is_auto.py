from django.db import migrations, models


def flag_generated_names(apps, schema_editor):
    Route = apps.get_model("integrations", "Route")
    for route in Route.objects.filter(provider__isnull=False, destination__isnull=False).select_related(
        "provider", "destination"
    ):
        if route.name == f"{route.provider.name} → {route.destination.name}"[:200]:
            route.name_is_auto = True
            route.save(update_fields=["name_is_auto"])


class Migration(migrations.Migration):

    dependencies = [
        ("integrations", "0126_route_graph_pair_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="route",
            name="name_is_auto",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(flag_generated_names, migrations.RunPython.noop),
        # Django drops the DEFAULT after AddField. The previous release inserts routes without
        # these columns (a new integration's default route) while pods roll and after an image
        # rollback, so the database keeps the defaults itself.
        migrations.RunSQL(
            sql="""
                ALTER TABLE integrations_route ALTER COLUMN enabled SET DEFAULT true;
                ALTER TABLE integrations_route ALTER COLUMN superseded SET DEFAULT false;
                ALTER TABLE integrations_route ALTER COLUMN notes SET DEFAULT '';
                ALTER TABLE integrations_route ALTER COLUMN name_is_auto SET DEFAULT false;
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
