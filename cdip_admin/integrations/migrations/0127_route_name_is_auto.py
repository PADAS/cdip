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
    ]
