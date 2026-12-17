"""Give every waste output that the user added a waste treatment market.

Since this version, ProductExchange.save() does this for new waste outputs
(see ProductExchange._ensure_treatment_market). Historical models have no
custom methods, so the same steps are repeated here.
"""
from django.db import migrations


def add_treatment_markets(apps, schema_editor):
    ProductExchange = apps.get_model("dpp", "ProductExchange")
    Flow = apps.get_model("dpp", "Flow")
    ProductModel = apps.get_model("dpp", "ProductModel")
    BackgroundProcess = apps.get_model("dpp", "BackgroundProcess")

    waste_ids = set(
        ProductExchange.objects.filter(
            direction="out", type="waste", generated_from__isnull=True,
        ).values_list("product_id", flat=True)
    )
    has_market = set(
        ProductExchange.objects.filter(
            direction="in", type="waste",
            process__in=BackgroundProcess.objects.values("pk"),
        ).values_list("product_id", flat=True)
    )
    for waste in ProductModel.objects.filter(pk__in=waste_ids - has_market):
        service = ProductModel.objects.filter(
            name=f"waste treatment service for {waste.name}", unit=waste.unit,
        ).first()
        if service is None:
            # In the migration state ProductModel does not inherit from Flow
            # (flow_ptr was added in 0027), so create the parent Flow explicitly.
            service = ProductModel.objects.create(
                flow_ptr=Flow.objects.create(),
                name=f"waste treatment service for {waste.name}", unit=waste.unit,
            )
        market, _ = BackgroundProcess.objects.get_or_create(
            functional_flow_id=service.pk,  # pk is flow_ptr_id
            defaults={"name": f"market for waste treatment: {waste.name}"},
        )
        ProductExchange.objects.get_or_create(
            process_id=market.pk, product_id=waste.pk, direction="in",
            defaults={"amount": 1, "type": "waste"},
        )


class Migration(migrations.Migration):

    dependencies = [
        ("dpp", "0045_productexchange_generated_from"),
    ]

    operations = [
        migrations.RunPython(add_treatment_markets, migrations.RunPython.noop),
    ]
