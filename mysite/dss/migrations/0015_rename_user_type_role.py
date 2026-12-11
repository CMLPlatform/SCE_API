from django.db import migrations, models


def fill_roles(apps, schema_editor):
    """Sessions made through the API had no role: infer it from the names
    that calculate_kpis gave their alternatives."""
    McdaSession = apps.get_model("dss", "McdaSession")
    for session in McdaSession.objects.filter(role__isnull=True):
        kam = session.alternatives.filter(name__startswith="Welding station #").exists()
        session.role = "kam" if kam else "pd"
        session.save(update_fields=["role"])


class Migration(migrations.Migration):

    dependencies = [
        ('dss', '0014_ui_workflow'),
    ]

    operations = [
        migrations.RenameField(
            model_name='mcdasession',
            old_name='user_type',
            new_name='role',
        ),
        migrations.RunPython(fill_roles, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='mcdasession',
            name='role',
            field=models.CharField(choices=[('pd', 'Process developer'), ('kam', 'Key account manager')], default='pd', help_text='Role of the user in this session', max_length=3),
        ),
    ]
