"""Status "decided": PD recommended an experiment, or KAM started a DPP.

Also: thresholds are now absolute differences, no longer percentages, so
the saved ones are cleared. Step 3 fills them with defaults again
(dss.thresholds).
"""
from django.db import migrations, models


def rename_status(apps, schema_editor):
    """An earlier version of this status was stored as "decision made"."""
    McdaSession = apps.get_model("dss", "McdaSession")
    McdaSession.objects.filter(status="decision made").update(status="decided")


def clear_thresholds(apps, schema_editor):
    McdaSession = apps.get_model("dss", "McdaSession")
    McdaSession.objects.update(thresholds=None, veto_thresholds=None)
    McdaDefaults = apps.get_model("dss", "McdaDefaults")
    for defaults in McdaDefaults.objects.all():
        for name in ("thresholds", "veto_thresholds"):
            defaults.values.pop(name, None)
        defaults.save(update_fields=["values"])


class Migration(migrations.Migration):

    dependencies = [
        ('dss', '0017_mcda_defaults'),
    ]

    operations = [
        migrations.AlterField(
            model_name='mcdasession',
            name='status',
            field=models.CharField(choices=[('draft', 'Draft'), ('calculating', 'Calculating'), ('calculated', 'Calculated'), ('failed', 'Failed'), ('complete', 'Complete'), ('decided', 'Decision made')], default='draft', max_length=13),
        ),
        migrations.RunPython(rename_status, migrations.RunPython.noop),
        migrations.RunPython(clear_thresholds, migrations.RunPython.noop),
    ]
