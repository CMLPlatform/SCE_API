from collections import Counter
import re
import uuid
from unittest.mock import patch

import pandas as pd

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from ..models import *
from .. import lca


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def grams(qty, unit="g"):
    """Value as produced by Flow.calc_composition (converted to grams)."""
    return qty * CONVERSIONS[unit] * 1000

def make_facility(name="ACME"):
    operator = Company.objects.create(
            name=name,
            website="www.example.com",
            country="DE",
            vat_number="DE812345678",
        )
    return Facility.objects.create(
        operator=operator, country="NL", address="Industrieweg 1"
    )

def make_product(name="Widget", **kwargs):
    return ProductModel.objects.create(name=name, **kwargs)

def make_line(final_product, facility=None, name="Line"):
    user, _ = User.objects.get_or_create(username="testuser", password="notsosecret")
    return ProductionLine.objects.create(
        name=name, final_product=final_product, facility=facility, created_by=user
    )

def make_process(line, output, amount=1, **kwargs):
    return Process.objects.create(
        name=f"make {output.name}", amount=amount,
        production_line=line, functional_flow=output, **kwargs
    )

def add_exchange(process, product, amount, direction="in", type_="prod"):
    return ProductExchange.objects.create(
        process=process, product=product, amount=amount,
        direction=direction, type=type_,
    )

def add_properties(product, weight=1.0, unit="kg", **kwargs):
    return ProductProperties.objects.create(
        product=product, weight=weight, weight_unit=unit,
        volume=1.0, density=1.0, **kwargs
    )

def make_batch(model, number=1, gtin="0000000000001"):
    return ProductBatch.objects.create(batch_number=number, model=model, GTIN=gtin)

def make_emission(process, substance, amount, compartment="air"):
    return EnvExchange.objects.create(
        process=process, substance=substance, compartment=compartment,
        direction="out", amount=amount,
    )


class SupplyChainTestCase(TestCase):
    """
    Shared setup of a two-step production line

        raw --(2x)--> [P1] --> part --(3x)--> [P2] --> final
    """
    def setUp(self):
        self.facility = make_facility(name="Example manufacturer")
        self.raw = make_product("Raw")
        self.part = make_product("Part")
        self.final = make_product("Final", unit="bottles", brand="brand name")
        self.line = make_line(self.final, self.facility)
        self.p1 = make_process(self.line, self.part)
        self.p2 = make_process(self.line, self.final)
        add_exchange(self.p1, self.raw, 2)
        add_exchange(self.p2, self.part, 3)


# --------------------------------------------------------------------------
# Document
# --------------------------------------------------------------------------

class DocumentTest(TestCase):
    def setUp(self):
        self.instruction = Instruction.objects.create(label="Assembly")
        self.document = Document.objects.create(type="other", file="documents/test.pdf")
        self.manual = Document.objects.create(type="manual", file="documents/manual.pdf")

    # Test manuals type
    def test_manual_with_instruction_is_valid(self):
        """A manual with at least one instruction should not raise."""
        instruction2 = Instruction.objects.create(label="Maintenance")
        self.manual.instructions.add(instruction2)

    def test_manual_without_instruction_raises(self):
        """A manual must have at least one instruction."""
        self.manual.instructions.add(self.instruction)
        with self.assertRaises(ValidationError):
            self.manual.instructions.remove(self.instruction)

    def test_manual_after_clear_raises(self):
        """Clearing all instructions from a manual should raise."""
        self.manual.instructions.add(self.instruction)
        with self.assertRaises(ValidationError):
            self.manual.instructions.clear()

    # Test non-manual documents
    def test_non_manual_without_instruction_is_valid(self):
        """A non-manual without instructions should not raise."""
        self.document.instructions.count()

    def test_non_manual_with_instruction_raises(self):
        """Adding an instruction to a non-manual should raise."""
        with self.assertRaises(ValidationError):
            self.document.instructions.add(self.instruction)


# --------------------------------------------------------------------------
# Unknown-entity helpers
# --------------------------------------------------------------------------

class UnknownEntityTests(TestCase):
    def test_get_unknown_company_is_equal(self):
        first = get_unknown_company()
        second = get_unknown_company()
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Company.objects.filter(name="Unknown company").count(), 1)

    def test_get_unknown_servicer_sets_description(self):
        servicer = get_unknown_servicer()
        self.assertEqual(servicer.service_description, "Deleted service")
        self.assertEqual(get_unknown_servicer().pk, servicer.pk)

    def test_deleting_importer_reassigns_details_to_unknown_importer(self):
        product = make_product()
        importer = Importer.objects.create(name="Imp", country="NL", EORI_number="X1")
        details = DppDetails.objects.create(product=product, importer=importer)

        importer.delete()

        details.refresh_from_db()
        self.assertEqual(details.importer.name, "Unknown importer")
        self.assertEqual(details.importer.pk, get_unknown_importer().pk)


# --------------------------------------------------------------------------
# Flow
# --------------------------------------------------------------------------

class FlowBasicsTests(SupplyChainTestCase):
    def test_str_and_model_of_product_model(self):
        flow = Flow.objects.get(pk=self.final.pk)
        self.assertEqual(str(flow), "Final")
        self.assertEqual(flow.model, self.final)

    def test_model_of_product_batch_is_its_product_model(self):
        batch = make_batch(self.final)
        flow = Flow.objects.get(pk=batch.pk)
        self.assertEqual(flow.model, self.final)

    def test_plain_flow_str_and_model(self):
        flow = Flow.objects.create()
        self.assertEqual(str(flow), f"Unspecified flow #{flow.pk}")
        self.assertEqual(flow.model, flow)

    def test_manufacturer_is_operator_of_producing_facility(self):
        self.assertEqual(self.final.manufacturer, self.facility.operator)

    def test_manufacturer_is_none_without_producing_process(self):
        self.assertIsNone(self.raw.manufacturer)


class FlowCompositionTests(SupplyChainTestCase):
    def setUp(self):
        super().setUp()
        self.copper = Material.objects.create(name="Copper")
        Composition.objects.create(product=self.raw, material=self.copper, quantity=5, unit="g")

    def test_calc_composition_recurses_through_the_line(self):
        # final = 3 part = 3 * (2 raw) = 6 raw
        result = self.final.calc_composition(self.line)
        self.assertAlmostEqual(result[self.copper], 6 * grams(5))

    def test_calc_composition_of_background_product_uses_its_bom(self):
        result = self.raw.calc_composition(self.line)
        self.assertAlmostEqual(result[self.copper], grams(5))

    def test_calc_composition_subtracts_waste(self):
        scrap = make_product("Scrap")
        Composition.objects.create(product=scrap, material=self.copper, quantity=1, unit="g")
        add_exchange(self.p2, scrap, 1, direction="out", type_="waste")

        result = self.final.calc_composition(self.line)
        self.assertAlmostEqual(result[self.copper], 6 * grams(5) - grams(1))

    def test_calc_composition_scales_by_process_reference_amount(self):
        # P1 now makes 2 parts from 2 raw, so final = 3 part = 3 raw
        self.p1.amount = 2
        self.p1.save()
        result = self.final.calc_composition(self.line)
        self.assertAlmostEqual(result[self.copper], 3 * grams(5))

    def test_calc_composition_resolves_loops(self):
        # part = 2 raw + 0.1 final, final = 3 part
        # => part = 2 raw + 0.3 part => part = 2/0.7 raw, final = 6/0.7 raw
        add_exchange(self.p1, self.final, 0.1)
        result = self.final.calc_composition(self.line)
        self.assertAlmostEqual(result[self.copper], 6 / 0.7 * grams(5))

    def test_calc_composition_raises_on_unsolvable_loop(self):
        # part = 2 raw + 1/3 final = 2 raw + 1 part: no finite solution
        add_exchange(self.p1, self.final, 1 / 3)
        with self.assertRaises(ValueError):
            self.final.calc_composition(self.line)

    def test_get_composition_stores_rows_and_caches_them(self):
        rows = self.final.get_composition()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(
            Composition.objects.get(product=self.final, material=self.copper).quantity,
            6 * grams(5),
        )
        # Changing the input does not change the cached result...
        Composition.objects.filter(product=self.raw).update(quantity=10)
        self.final.get_composition()
        self.assertAlmostEqual(
            Composition.objects.get(product=self.final).quantity, 6 * grams(5)
        )
        # ...unless a recalculation is requested.
        self.final.get_composition(recalculate=True)
        self.assertAlmostEqual(
            Composition.objects.get(product=self.final).quantity, 6 * grams(10)
        )

    def test_find_missing_bom_returns_components_without_composition(self):
        missing = self.final.find_missing_bom()   # `part` has no composition
        self.assertEqual([ex.product_id for ex in missing], [self.part.pk])
        self.assertEqual(self.part.find_missing_bom(), [])   # part has it
        self.assertEqual(self.raw.find_missing_bom(), [])    # no upstream

    def test_get_hazardous_concentrations_only_includes_hazardous_materials(self):
        lead = HazardousMaterial.objects.create(name="Lead", CAS_number="7439-92-1")
        Composition.objects.create(
            product=self.raw, material=Material.objects.get(pk=lead.pk), quantity=5, unit="g"
        )
        add_properties(self.final, weight=10, unit="kg")

        result = {m.name: v for m, v in self.final.get_hazardous_concentrations().items()}

        expected = 6 * grams(5) * CONVERSIONS["g"] / (10 * CONVERSIONS["kg"])
        self.assertEqual(set(result), {"Lead"})   # Copper is not hazardous
        self.assertAlmostEqual(result["Lead"], expected)

    def test_add_concentrations_creates_hazardous_rows(self):
        lead = HazardousMaterial.objects.create(name="Lead", CAS_number="7439-92-1")
        Composition.objects.create(
            product=self.raw, material=Material.objects.get(pk=lead.pk), quantity=5, unit="g"
        )
        add_properties(self.final, weight=10, unit="kg")

        self.final.add_concentrations()

        conc = Concentration.objects.get(product=self.final, material__name="Lead")
        self.assertAlmostEqual(
            conc.fraction, 6 * grams(5) * CONVERSIONS["g"] / (10 * CONVERSIONS["kg"])
        )

    def test_add_concentrations_without_packaging_adds_no_packaging_row(self):
        add_properties(self.final, weight=10, unit="kg")
        self.final.add_concentrations()
        self.assertFalse(Concentration.objects.filter(
            product=self.final, material__name="Total packaging material"
        ).exists())

    def test_add_concentrations_adds_packaging_row(self):
        box = make_product("Box")
        add_properties(box, weight=500, unit="g")
        add_exchange(self.p2, box, 1, type_="pack")
        add_properties(self.final, weight=10, unit="kg")
        self.final.add_concentrations()
        conc = Concentration.objects.get(
            product=self.final, material__name="Total packaging material"
        )
        self.assertAlmostEqual(conc.fraction, 0.5 / 10)


class FlowComponentTests(SupplyChainTestCase):
    def test_add_components_uses_only_incoming_components(self):
        self.p2.amount = 1.5
        self.p2.save()
        add_exchange(self.p2, make_product("Glue"), 9, type_="cons")   # not a component

        self.final.add_components()

        self.assertEqual(Component.objects.filter(product=self.final).count(), 1)
        comp = Component.objects.get(product=self.final, component=self.part)
        self.assertEqual(comp.amount, 2)   # 3/1.5

    def test_add_subcomponents_raises_if_component_not_present(self):
        with self.assertRaises(Component.DoesNotExist):
            self.final.add_subcomponents(self.part)

    def test_add_subcomponents_replaces_component_by_its_parts(self):
        Component.objects.create(product=self.final, component=self.part, amount=2)
        Component.objects.create(product=self.part, component=self.raw, amount=3)

        self.final.add_subcomponents(self.part)

        self.assertFalse(Component.objects.filter(product=self.final, component=self.part).exists())
        self.assertEqual(Component.objects.get(product=self.final, component=self.raw).amount, 6)

    def test_add_subcomponents_sums_with_existing_entries(self):
        Component.objects.create(product=self.final, component=self.part, amount=2)
        Component.objects.create(product=self.final, component=self.raw, amount=1)
        Component.objects.create(product=self.part, component=self.raw, amount=3)

        self.final.add_subcomponents(self.part)

        self.assertEqual(Component.objects.get(product=self.final, component=self.raw).amount, 7)


# --------------------------------------------------------------------------
# ProductProperties / ProductItem / Component / Material
# --------------------------------------------------------------------------

class ProductPropertiesTests(SupplyChainTestCase):
    def test_zero_weight_gives_zero_packaging_ratio(self):
        props = add_properties(self.final, weight=0)
        self.assertEqual(props.packaging_ratio, 0)

    def test_net_weight_without_packaging_is_weight(self):
        props = add_properties(self.final, weight=10)
        self.assertEqual(props.net_weight, 10)

    def test_packaging_ratio_excluding_packaging(self):
        box = make_product("Box")
        add_properties(box, weight=1, unit="kg")
        add_exchange(self.p2, box, 1, type_="pack")
        props = add_properties(self.final, weight=10, unit="kg", includes_packaging=False)
        self.assertAlmostEqual(props.packaging_ratio, 0.1)

    def test_packaging_ratio_and_net_weight_including_packaging(self):
        box = make_product("Box")
        add_properties(box, weight=1, unit="kg")
        add_exchange(self.p2, box, 1, type_="pack")
        props = add_properties(self.final, weight=11, unit="kg", includes_packaging=True)
        self.assertAlmostEqual(props.packaging_ratio, 0.1)   # 1 / (11-1)
        self.assertAlmostEqual(props.net_weight, 10)


class ProductItemTests(TestCase):
    def setUp(self):
        self.item = ProductItem.objects.create(
            product_batch=make_batch(make_product()), serial_number="SN-1"
        )

    def test_update_circularity_appends_and_persists(self):
        self.item.update_circularity("R3")
        self.item.update_circularity("R8")
        self.item.refresh_from_db()
        self.assertEqual(self.item.circularity, "new,R3,R8")

    def test_update_circularity_rejects_unknown_code(self):
        with self.assertRaises(AssertionError):
            self.item.update_circularity("R99")
        self.item.refresh_from_db()
        self.assertEqual(self.item.circularity, "new")

    # -- disassemble --------------------------------------------------------
    def _add_parts(self, *amounts):
        """
        Give the item's product model one part (a ProductBatch) per amount.
        Returns the part batches, in order.
        """
        parent = self.item.product_batch.model
        batches = []
        for n, amount in enumerate(amounts):
            batch = make_batch(make_product(f"Part {n}"), gtin=f"10000000000{n:02d}")
            Component.objects.create(product=parent, component=batch, amount=amount)
            batches.append(batch)
        return batches

    def test_disassemble_creates_one_item_per_component_unit(self):
        screws, motor = self._add_parts(3, 1)

        created = self.item.disassemble()

        self.assertEqual(len(created), 4)
        self.assertEqual(ProductItem.objects.count(), 5)   # the original + 4 parts
        per_batch = Counter(item.product_batch_id for item in created)
        self.assertEqual(per_batch, {screws.pk: 3, motor.pk: 1})

    def test_disassemble_without_components_creates_nothing(self):
        self.assertEqual(self.item.disassemble(), [])
        self.assertEqual(ProductItem.objects.count(), 1)

    def test_disassemble_parts_inherit_production_date(self):
        self._add_parts(2)
        self.item.production_date = datetime.date(2024, 1, 15)
        self.item.save()

        created = self.item.disassemble()

        self.assertTrue(created)
        for part in created:
            self.assertEqual(part.production_date, datetime.date(2024, 1, 15))

    def test_disassemble_serial_numbers_are_unique_and_derived_from_parent(self):
        self._add_parts(3, 1)
        created_items = self.item.disassemble()

        serials = [item.serial_number for item in created_items]
        self.assertEqual(len(set(serials)), len(serials))
        multi = [s for s in serials if re.fullmatch(r"SN-1-C\d+-\d+", s)]
        single = [s for s in serials if re.fullmatch(r"SN-1-C\d+", s)]
        self.assertEqual(len(multi), 3)    # amount > 1: numbered per unit
        self.assertEqual(len(single), 1)   # amount == 1: no unit suffix


class ComponentTests(TestCase):
    def test_clean_rejects_self_containment(self):
        product = make_product()
        with self.assertRaises(ValidationError):
            Component(product=product, component=product, amount=1).clean()

    def test_clean_accepts_different_products(self):
        Component(product=make_product("A"), component=make_product("B"), amount=1).clean()


class MaterialTests(TestCase):
    def test_critical_material_needs_country(self):
        with self.assertRaises(ValidationError):
            Material.objects.create(name="Cobalt", criticality_level="c")

    def test_country_needs_criticality_level(self):
        with self.assertRaises(ValidationError):
            Material.objects.create(name="Cobalt", origin_country="CD")

    def test_valid_crm_and_str(self):
        mat = Material.objects.create(name="Cobalt", criticality_level="c", origin_country="CD")
        self.assertTrue(mat.is_critical)
        self.assertEqual(str(mat), "Cobalt (CD)")

    def test_plain_material_is_neither_critical_nor_hazardous(self):
        mat = Material.objects.create(name="Steel")
        self.assertFalse(mat.is_critical)
        self.assertFalse(mat.is_hazardous)
        self.assertEqual(str(mat), "Steel")

    def test_is_hazardous_for_hazardous_material(self):
        haz = HazardousMaterial.objects.create(name="Lead", CAS_number="7439-92-1")
        self.assertTrue(Material.objects.get(pk=haz.pk).is_hazardous)


# --------------------------------------------------------------------------
# Activities, exchanges
# --------------------------------------------------------------------------


class ManufacturingProcessTests(TestCase):
    def test_save_requires_facility(self):
        mp = ManufacturingProcess(name="mp", functional_flow=make_product())
        with self.assertRaises(ValidationError) as cm:
            mp.save()
        self.assertIn("facility", cm.exception.message_dict)

    def test_save_with_facility_succeeds(self):
        mp = ManufacturingProcess(
            name="mp", functional_flow=make_product(), facility=make_facility()
        )
        mp.save()
        self.assertIsNotNone(mp.pk)


class ProcessSaveTests(TestCase):
    def setUp(self):
        self.facility = make_facility()
        self.product = make_product()
        self.line = make_line(self.product, self.facility)

    def test_facility_defaults_to_production_line_facility(self):
        proc = make_process(self.line, self.product)
        self.assertEqual(proc.facility, self.facility)
        self.assertFalse(proc.is_outsourced)

    def test_other_facility_marks_process_as_outsourced(self):
        proc = make_process(self.line, self.product, facility=make_facility("Other"))
        self.assertTrue(proc.is_outsourced)

    def test_functional_flow_is_required(self):
        proc = Process(name="p", production_line=self.line, functional_flow=None)
        with self.assertRaises(ValidationError):
            proc.save()


class ExchangeTests(TestCase):
    def setUp(self):
        self.process = Activity.objects.create(name="act")
        self.substance = Emission.objects.create(name="CO2")

    def test_consumable_input_creates_waste_and_treatment_market(self):
        consumable = make_product("Solvent", unit="kg")
        exchange = ProductExchange.objects.create(
            process=self.process,
            product=consumable,
            amount=2,
            direction="in",
            type="cons",
        )

        waste = SecondaryProduct.objects.get(name="waste Solvent", unit="kg")
        self.assertTrue(waste.is_waste)
        waste_output = ProductExchange.objects.get(
            process=self.process, product=waste, direction="out"
        )
        self.assertEqual(waste_output.type, "waste")
        self.assertEqual(waste_output.amount, 2)
        self.assertEqual(waste_output.generated_from, exchange)

        service = ProductModel.objects.get(
            name="waste treatment service for waste Solvent"
        )
        market = BackgroundProcess.objects.get(functional_flow=service)
        waste_input = ProductExchange.objects.get(
            process=market, product=waste, direction="in"
        )
        self.assertEqual(market.name, "market for waste treatment: waste Solvent")
        self.assertEqual(waste_input.type, "waste")
        self.assertEqual(waste_input.amount, 1)

        exchange.amount = 3
        exchange.save()
        waste_output.refresh_from_db()
        self.assertEqual(waste_output.amount, 3)
        self.assertEqual(SecondaryProduct.objects.filter(name="waste Solvent").count(), 1)
        self.assertEqual(BackgroundProcess.objects.filter(name=market.name).count(), 1)

    def test_updating_consumable_cleans_up_old_generated_waste(self):
        exchange = ProductExchange.objects.create(
            process=self.process,
            product=make_product("Solvent", unit="kg"),
            amount=1,
            direction="in",
            type="cons",
        )
        exchange.product = make_product("Cleaner", unit="kg")
        exchange.save()

        self.assertFalse(SecondaryProduct.objects.filter(name="waste Solvent").exists())
        cleaner_waste = SecondaryProduct.objects.get(name="waste Cleaner")
        generated = ProductExchange.objects.get(generated_from=exchange)
        self.assertEqual(generated.product_id, cleaner_waste.pk)
        self.assertEqual(BackgroundProcess.objects.count(), 1)

        exchange.type = "prod"
        exchange.save()
        self.assertFalse(SecondaryProduct.objects.filter(name="waste Cleaner").exists())
        self.assertEqual(BackgroundProcess.objects.count(), 0)

    def test_deleting_consumable_cleans_up_generated_waste_market(self):
        exchange = ProductExchange.objects.create(
            process=self.process,
            product=make_product("Solvent", unit="kg"),
            amount=1,
            direction="in",
            type="cons",
        )
        exchange.delete()

        self.assertEqual(SecondaryProduct.objects.count(), 0)
        self.assertEqual(BackgroundProcess.objects.count(), 0)

    def market_for(self, waste):
        return BackgroundProcess.objects.filter(
            prod_exchanges__product=waste, prod_exchanges__direction="in",
            prod_exchanges__type="waste",
        ).first()

    def test_manual_waste_output_gets_treatment_market(self):
        scrap = make_product("Scrap", unit="kg")
        add_exchange(self.process, scrap, 0.5, direction="out", type_="waste")

        market = self.market_for(scrap)
        self.assertEqual(market.name, "market for waste treatment: Scrap")
        self.assertEqual(market.functional_flow.model.name, "waste treatment service for Scrap")
        waste_input = ProductExchange.objects.get(process=market, product=scrap)
        self.assertEqual((waste_input.direction, waste_input.type, waste_input.amount), ("in", "waste", 1))
        scrap.refresh_from_db()  # the user's product stays as it is
        self.assertEqual(scrap.name, "Scrap")

    def test_same_manual_waste_shares_one_market(self):
        scrap = make_product("Scrap", unit="kg")
        add_exchange(self.process, scrap, 0.5, direction="out", type_="waste")
        add_exchange(Activity.objects.create(name="other"), scrap, 2, direction="out", type_="waste")

        self.assertEqual(BackgroundProcess.objects.count(), 1)

    def test_changing_manual_waste_moves_market_and_keeps_product(self):
        scrap, chips = make_product("Scrap", unit="kg"), make_product("Chips", unit="kg")
        exchange = add_exchange(self.process, scrap, 0.5, direction="out", type_="waste")

        exchange.product = chips
        exchange.save()

        self.assertIsNone(self.market_for(scrap))
        self.assertIsNotNone(self.market_for(chips))
        self.assertFalse(ProductModel.objects.filter(name="waste treatment service for Scrap").exists())
        self.assertTrue(ProductModel.objects.filter(pk=scrap.pk).exists())

        exchange.direction, exchange.type = "in", "prod"  # no longer a waste output
        exchange.save()
        self.assertEqual(BackgroundProcess.objects.count(), 0)
        self.assertTrue(ProductModel.objects.filter(pk=chips.pk).exists())

    def test_deleting_manual_waste_removes_market_and_keeps_product(self):
        scrap = make_product("Scrap", unit="kg")
        add_exchange(self.process, scrap, 0.5, direction="out", type_="waste").delete()

        self.assertEqual(BackgroundProcess.objects.count(), 0)
        self.assertTrue(ProductModel.objects.filter(pk=scrap.pk).exists())

    def test_market_stays_while_another_process_outputs_the_waste(self):
        scrap = make_product("Scrap", unit="kg")
        exchange = add_exchange(self.process, scrap, 0.5, direction="out", type_="waste")
        add_exchange(Activity.objects.create(name="other"), scrap, 2, direction="out", type_="waste")

        exchange.delete()

        self.assertIsNotNone(self.market_for(scrap))

    def test_type_defaults_from_direction(self):
        ex_in = ProductExchange.objects.create(
            process=self.process, product=make_product("a"),
            amount=1, direction="in",
        )
        ex_out = ProductExchange.objects.create(
            process=self.process, product=make_product("b"),
            amount=1, direction="out",
        )
        self.assertEqual(ex_in.type, "prod")
        self.assertEqual(ex_out.type, "waste")

    def test_output_must_be_waste(self):
        with self.assertRaises(ValidationError):
            ProductExchange.objects.create(
                process=self.process, product=make_product(), amount=1,
                direction="out", type="cons")

    def test_functional_flow_direction_is_rejected(self):
        with self.assertRaises(ValidationError):
            EnvExchange.objects.create(
                process=self.process, substance=self.substance,
                compartment="air", direction="ff", amount=1)

    def test_direction_defaults_to_out(self):
        ex = EnvExchange.objects.create(
            process=self.process, substance=self.substance,
            compartment="air", direction="", amount=1)
        self.assertEqual(ex.direction, "out")


# --------------------------------------------------------------------------
# ProductionLine
# --------------------------------------------------------------------------

class ProductionLineTest(SupplyChainTestCase):
    def test_check_unused_outputs_ok_for_linked_chain(self):
        self.assertEqual(self.line.check_unused_outputs(), "")

    def test_check_unused_outputs_warns_about_dangling_product(self):
        make_process(self.line, make_product("Byproduct"))
        msg = self.line.check_unused_outputs()
        self.assertIn("Byproduct", msg)
        self.assertNotIn("Final", msg)   # the final product is allowed to be unused

    def test_check_missing_origins_warns_about_unproduced_input(self):
        msg = self.line.check_missing_origins()
        self.assertIn("Raw", msg)
        self.assertNotIn("Part", msg)    # produced by P1

    def test_check_missing_origins_accepts_manufacturing_process_as_origin(self):
        ManufacturingProcess.objects.create(
            name="Raw production", facility=self.facility, functional_flow=self.raw)
        self.assertEqual(self.line.check_missing_origins(), "")

    def test_check_missing_origins_ignores_generated_waste_outputs(self):
        cleaner = make_product("Cleaner", unit="kg")
        add_exchange(self.p1, cleaner, 1, type_="cons")
        waste = SecondaryProduct.objects.get(name="waste Cleaner")

        message = self.line.check_missing_origins()

        self.assertIn("Raw", message)
        self.assertNotIn(str(waste), message)

    def test_create_transport_ignores_generated_waste_outputs(self):
        cleaner = make_product("Cleaner", unit="kg")
        add_exchange(self.p1, cleaner, 1, type_="cons")
        waste = SecondaryProduct.objects.get(name="waste Cleaner")

        self.line.create_transport()

        self.assertFalse(Transport.objects.filter(
            production_line=self.line, product=waste
        ).exists())

    def test_create_transport_only_for_inputs_from_outside_the_line(self):
        self.line.create_transport()
        transports = Transport.objects.filter(production_line=self.line)
        self.assertEqual([t.product_id for t in transports], [self.raw.pk])
        self.assertEqual(transports[0].distance, 150)

    def test_create_transport_is_idempotent_and_keeps_edits(self):
        self.line.create_transport()
        Transport.objects.filter(production_line=self.line).update(distance=400)
        self.line.create_transport()
        transport = Transport.objects.get(production_line=self.line)
        self.assertEqual(transport.distance, 400)

    def test_production_line_list(self):
        response = self.client.get(reverse("dpp:productionline_list"))
        response = self.client.get(
            reverse("dpp:productionline_detail", args=(self.line.id,))
        )

class AggregateProductionTests(SupplyChainTestCase):
    """
    Scaling for 1 unit of `final`:  P2 = 1, P1 = 3 (3 part per final),
    raw supplier = 6 (2 raw per part).
    """
    def setUp(self):
        super().setUp()
        ManufacturingProcess.objects.create(
            name="Raw production", amount=1, facility=self.facility,
            functional_flow=self.raw)
        self.co2 = Emission.objects.create(name="CO2")
        make_emission(self.p1, self.co2, 1)
        make_emission(self.p2, self.co2, 2)

    def test_aggregate_biosphere_exchanges(self):
        """Test the Activity function `aggregate_biosphere`,
        that should scale and aggregates environmental exchanges.
        """
        target = Activity.objects.create(name="aggregated")
        ch4 = Emission.objects.create(name="CH4")
        co2 = self.co2

        # Add 2 environmental exchanges, additional to those in setUp
        make_emission(self.p1, ch4, 4)
        make_emission(target, ch4, 99, compartment="soil")   # stale, must be removed

        target.aggregate_biosphere(pd.Series({self.p1.id: 2.0, self.p2.id: 3.0}))

        result = {
            (e.substance.name, e.compartment): e.amount
            for e in EnvExchange.objects.filter(process=target)
        }
        self.assertEqual(set(result), {(co2.name, "air"), (ch4.name, "air")})
        self.assertAlmostEqual(result[(co2.name, "air")], 2 * 1 + 3 * 2)
        self.assertAlmostEqual(result[(ch4.name, "air")], 2 * 4)
        # Source exchanges are untouched
        self.assertEqual(
            EnvExchange.objects.get(process=self.p1, substance=co2).amount, 1
        )

    def test_aggregate_production_creates_manufacturing_process(self):
        agg = self.line.aggregate_production()

        self.assertEqual(agg.name, "Final production")
        self.assertEqual(agg.functional_flow_id, self.final.pk)
        self.assertEqual(agg.facility_id, self.facility.pk)
        self.assertAlmostEqual(agg.amount, 1)

    def test_aggregate_production_creates_scaled_product_exchanges(self):
        agg = self.line.aggregate_production()

        ex = ProductExchange.objects.get(process=agg)
        self.assertEqual(ex.product_id, self.raw.pk)
        self.assertEqual(ex.direction, "in")
        self.assertEqual(ex.type, "prod")
        self.assertAlmostEqual(ex.amount, 6)

    def test_aggregate_production_aggregates_biosphere(self):
        agg = self.line.aggregate_production()

        co2 = EnvExchange.objects.get(process=agg, substance=self.co2)
        self.assertAlmostEqual(co2.amount, 3 * 1 + 1 * 2)

    def test_aggregate_production_is_repeatable(self):
        first = self.line.aggregate_production()
        second = self.line.aggregate_production()

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(ProductExchange.objects.filter(process=second).count(), 1)
        self.assertEqual(EnvExchange.objects.filter(process=second).count(), 1)
        self.assertAlmostEqual(
            EnvExchange.objects.get(process=second).amount, 5)

    def test_aggregate_production_updates_after_line_edit(self):
        """A second run after a change to the line updates the same
        ManufacturingProcess. It does not try to make a second one."""
        first = self.line.aggregate_production()
        self.line.description = "Changed description"
        self.line.save()

        second = self.line.aggregate_production()

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(second.description, "Changed description")
        self.assertEqual(
            ManufacturingProcess.objects.filter(functional_flow=self.final).count(), 1)

    def add_consumable(self):
        """1 kg cleaner per P1 run (3 per final). Saving it generates the
        output 'waste Cleaner' and its treatment market."""
        cleaner = make_product("Cleaner", unit="kg")
        ManufacturingProcess.objects.create(
            name="Cleaner production", amount=1, facility=self.facility, functional_flow=cleaner)
        add_exchange(self.p1, cleaner, 1, type_="cons")
        return cleaner, SecondaryProduct.objects.get(name="waste Cleaner")

    def test_aggregate_production_sends_waste_to_treatment_market(self):
        cleaner, waste = self.add_consumable()

        agg = self.line.aggregate_production()

        exchanges = {(ex.product_id, ex.direction): ex for ex in ProductExchange.objects.filter(process=agg)}
        self.assertEqual(set(exchanges), {
            (self.raw.pk, "in"), (cleaner.pk, "in"), (waste.pk, "out")})  # no treatment service
        self.assertAlmostEqual(exchanges[(cleaner.pk, "in")].amount, 3)
        self.assertAlmostEqual(exchanges[(waste.pk, "out")].amount, 3)
        self.assertEqual(exchanges[(waste.pk, "out")].type, "waste")

    def test_aggregate_production_with_waste_is_repeatable(self):
        self.add_consumable()
        first = self.line.aggregate_production()
        second = self.line.aggregate_production()

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(ProductExchange.objects.filter(process=second).count(), 3)

    def test_aggregate_production_sends_manual_waste_to_treatment_market(self):
        scrap = make_product("Scrap", unit="kg")
        add_exchange(self.p1, scrap, 0.5, direction="out", type_="waste")

        agg = self.line.aggregate_production()

        waste_out = ProductExchange.objects.get(process=agg, product=scrap)
        self.assertEqual((waste_out.direction, waste_out.type), ("out", "waste"))
        self.assertAlmostEqual(waste_out.amount, 3 * 0.5)  # P1 runs 3 times

    def test_aggregate_production_names_waste_without_treatment_market(self):
        scrap = make_product("Scrap", unit="kg")
        add_exchange(self.p1, scrap, 0.5, direction="out", type_="waste")
        BackgroundProcess.objects.filter(prod_exchanges__product=scrap).delete()  # e.g. removed by hand

        with self.assertRaisesRegex(lca.DppDataError, "Scrap"):
            self.line.aggregate_production()


# --------------------------------------------------------------------------
# Publisher
# --------------------------------------------------------------------------

class PublisherTests(SupplyChainTestCase):
    def setUp(self):
        super().setUp()
        self.issuer = Organization.objects.create(name="Issuer", country="NL")
        self.reo = Company.objects.create(name="REO", country="NL")
        self.publisher = Publisher.objects.create(
            production_line=self.line,
            amount=2,
            gtin="11111",
            issuer=self.issuer,
            reo=self.reo,
            credential_format="json_ld",
            access_link_base="https://dpp.example/",
        )

    # -- small helpers ----------------------------------------------------
    def test_show_status(self):
        self.assertEqual(self.publisher.show_status(), "Not started")
        self.publisher.status = 5
        self.assertEqual(self.publisher.show_status(), "Do Life Cycle Assessment")
        self.publisher.status = 42
        self.assertEqual(self.publisher.show_status(), "Unknown")

    def test_can_publish_requires_final_step_and_no_error(self):
        self.assertFalse(self.publisher.can_publish())
        self.publisher.status = 5
        self.assertTrue(self.publisher.can_publish())
        self.publisher.error_message = "boom"
        self.assertFalse(self.publisher.can_publish())

    def test_get_registration_nrs_unpacks_and_strips(self):
        self.publisher.registration_numbers = " a, b ,c"
        self.assertEqual(self.publisher.get_registration_nrs(), ["a", "b", "c"])

    def test_get_registration_nrs_generates_unique_numbers(self):
        numbers = self.publisher.get_registration_nrs()
        self.assertEqual(len(numbers), 2)
        self.assertEqual(len(set(numbers)), 2)

    # -- check_details ------------------------------------------------------
    def test_check_details_reports_missing_details_and_properties(self):
        msg = self.publisher.check_details(self.line.final_product)
        self.assertIn("DPP details missing", msg)
        self.assertIn("Product Properties missing", msg)

    def test_check_details_ok_when_complete(self):
        DppDetails.objects.create(product=self.final)
        add_properties(self.final)
        fresh = Flow.objects.get(pk=self.final.pk)   # avoid cached "missing" relations
        self.assertEqual(self.publisher.check_details(fresh), "")

    def test_check_details_warns_about_too_few_registration_numbers(self):
        DppDetails.objects.create(product=self.final)
        add_properties(self.final)
        fresh = Flow.objects.get(pk=self.final.pk)
        publisher = Publisher(amount=3, registration_numbers="a,b")
        self.assertIn("Insufficient registration numbers", publisher.check_details(fresh))

    # -- get_issues ---------------------------------------------------------
    def test_get_issues_lists_problems_with_fix_links(self):
        messages = [i["message"] for i in self.publisher.get_issues()]
        self.assertIn("No process makes the input 'Raw'.", messages)
        self.assertTrue(any("no DPP details" in m for m in messages))
        self.assertTrue(any("no product properties" in m for m in messages))
        for issue in self.publisher.get_issues():
            self.assertTrue(issue["fixes"])  # every problem offers a fix

    def test_get_issues_empty_line_links_to_prefilled_process_form(self):
        Process.objects.filter(production_line=self.line).delete()
        issue = self.publisher.get_issues()[0]
        self.assertIn("has no processes", issue["message"])
        label, url = issue["fixes"][0]
        self.assertIn(reverse("dpp:process_add"), url)
        self.assertIn(f"production_line={self.line.pk}", url)
        self.assertIn(f"functional_flow={self.final.pk}", url)
        self.assertIn("next=", url)

    def test_get_issues_flags_line_without_inputs_or_emissions(self):
        ProductExchange.objects.filter(process__in=self.line.bop.all()).delete()
        issue = next(i for i in self.publisher.get_issues() if "nothing to count" in i["message"])
        urls = [url for _, url in issue["fixes"]]
        self.assertIn(f"process={self.p2.pk}", urls[0])  # the process that makes the final product
        self.assertIn(reverse("dpp:envexchange_add"), urls[1])

    def test_get_issues_flags_background_process_without_installed_database(self):
        BackgroundProcess.objects.create(name="market for raw", functional_flow=self.raw,
                                         facility=self.facility, database="Demo stand-in")
        status = {"bafu-2026": True, "ecoinvent-3.12-biosphere": True, "dpp_Some product_1": True}
        with patch.object(lca, "project_status", return_value=status):
            issue = next(i for i in self.publisher.get_issues() if "not installed" in i["message"])
        self.assertIn("Link it to a process in bafu-2026.", issue["message"])
        self.assertIn("/dpp/backgroundprocess/", issue["fixes"][0][1])
        self.assertIn("next=", issue["fixes"][0][1])

    def test_run_shows_data_error_without_type_name(self):
        mocks = self.patch_pipeline()
        mocks["lca"].side_effect = lca.DppDataError("Add emissions.")
        self.publisher.run_from_step(1)
        self.assertEqual(self.publisher.error_message, "Error at step 5: Add emissions.")

    def test_get_issues_empty_when_ready(self):
        make_process(self.line, self.raw)
        DppDetails.objects.create(product=self.final)
        add_properties(self.final)
        self.publisher.production_line = ProductionLine.objects.get(pk=self.line.pk)
        self.assertEqual(self.publisher.get_issues(), [])

    def test_run_stops_at_step_1_when_no_process_makes_final_product(self):
        Process.objects.filter(production_line=self.line).delete()
        self.assertTrue(self.publisher.run_from_step(1))
        self.assertEqual(self.publisher.status, 0)
        self.assertIn("main output", self.publisher.error_message)

    # -- run_from_step ------------------------------------------------------
    def patch_pipeline(self):
        """Mock every step of the pipeline; returns {name: mock}."""
        targets = {
            "origins": patch.object(ProductionLine, "check_missing_origins", return_value=""),
            "outputs": patch.object(ProductionLine, "check_unused_outputs", return_value=""),
            "details": patch.object(Publisher, "check_details", return_value=""),
            "aggregate": patch.object(ProductionLine, "aggregate_production"),
            "concentrations": patch.object(ProductModel, "add_concentrations"),
            "components": patch.object(ProductModel, "add_components"),
            "transport": patch.object(ProductionLine, "create_transport"),
            "lca": patch.object(lca, "create_supply_chain_lca"),
        }
        mocks = {}
        for name, patcher in targets.items():
            mocks[name] = patcher.start()
            self.addCleanup(patcher.stop)
        return mocks

    def test_run_from_step_full_run(self):
        mocks = self.patch_pipeline()

        had_error = self.publisher.run_from_step(1)

        self.assertFalse(had_error)
        self.assertEqual(self.publisher.status, 5)
        self.assertEqual(self.publisher.error_message, "")
        self.assertTrue(self.publisher.can_publish())
        for name, mock in mocks.items():
            mock.assert_called_once()

    def test_run_from_step_stops_when_validation_fails(self):
        mocks = self.patch_pipeline()
        mocks["origins"].return_value = "Warning: Production process missing for ['Raw']"

        had_error = self.publisher.run_from_step(1)

        self.assertTrue(had_error)
        self.assertEqual(self.publisher.status, 0)
        self.assertTrue(self.publisher.error_message.startswith("Error at step 1"))
        mocks["aggregate"].assert_not_called()

    def test_run_from_step_records_failure_of_later_step(self):
        mocks = self.patch_pipeline()
        mocks["aggregate"].side_effect = RuntimeError("boom")

        had_error = self.publisher.run_from_step(1)

        self.assertTrue(had_error)
        self.assertEqual(self.publisher.status, 1)
        self.assertEqual(self.publisher.error_message, "Error at step 2: RuntimeError: boom")
        mocks["transport"].assert_not_called()
        self.assertFalse(self.publisher.can_publish())

    def test_run_from_step_resumes_after_last_completed_step(self):
        mocks = self.patch_pipeline()
        self.publisher.status = 2
        self.publisher.save()

        self.assertFalse(self.publisher.run_from_step(3))

        mocks["origins"].assert_not_called()
        mocks["aggregate"].assert_not_called()
        mocks["concentrations"].assert_called_once()
        self.assertEqual(self.publisher.status, 5)

    def test_run_from_step_cannot_skip_uncompleted_steps(self):
        mocks = self.patch_pipeline()
        self.publisher.status = 1
        self.publisher.save()

        self.publisher.run_from_step(4)   # is clamped to step 2

        mocks["origins"].assert_not_called()
        mocks["aggregate"].assert_called_once()
        self.assertEqual(self.publisher.status, 5)

    # -- create_dpps --------------------------------------------------------
    def test_create_dpps_creates_item_and_metadata_per_registration_number(self):
        numbers = [str(uuid.uuid4()), str(uuid.uuid4())]
        self.publisher.registration_numbers = ",".join(numbers)
        self.publisher.status = 5

        self.publisher.create_dpps()

        self.assertEqual(ProductItem.objects.count(), 2)
        for nr in numbers:
            md = Metadata.objects.get(registration_number=nr)
            self.assertEqual(md.access_link, "https://dpp.example/" + nr)
            self.assertEqual(md.issuer_id, self.issuer.pk)
            self.assertEqual(md.reo_id, self.reo.pk)

    @override_settings(SITE_URL="https://dpp.host.example")
    def test_access_link_base_defaults_to_site_url(self):
        publisher = Publisher(credential_format="json_ld")
        self.assertEqual(publisher.access_link_base, "https://dpp.host.example/dpp/final/")
        # An emptied base falls back to the site's DPP address
        nr = str(uuid.uuid4())
        self.publisher.access_link_base = ""
        self.publisher.registration_numbers = nr
        self.publisher.status = 5
        self.publisher.create_dpps()
        md = Metadata.objects.get(registration_number=nr)
        self.assertEqual(md.access_link, f"https://dpp.host.example/dpp/final/{nr}")
        from django.urls import resolve  # The link opens the full DPP page
        match = resolve(md.access_link.removeprefix("https://dpp.host.example") + "/")
        self.assertEqual((match.view_name, str(match.kwargs["pk"])), ("dpp:dpp_full", nr))

    def test_create_dpps_does_nothing_when_pipeline_incomplete(self):
        self.publisher.registration_numbers = ",".join(str(uuid.uuid4()) for _ in range(2))
        self.publisher.status = 3

        self.publisher.create_dpps()

        self.assertEqual(ProductItem.objects.count(), 0)
        self.assertEqual(Metadata.objects.count(), 0)

    def publish(self, amount=2):
        self.publisher.registration_numbers = ",".join(
            str(uuid.uuid4()) for _ in range(amount)
        )
        self.publisher.status = 5
        self.publisher.create_dpps()

    def test_create_dpps_twice_gives_new_serial_numbers(self):
        self.publish()
        self.publish()

        serials = list(ProductItem.objects.values_list("serial_number", flat=True))
        self.assertEqual(len(serials), 4)
        self.assertEqual(len(set(serials)), 4)
        self.assertEqual(Metadata.objects.count(), 4)

    def test_create_dpps_after_delete_does_not_reuse_serial_numbers(self):
        # Deleting DPPs keeps their product items (metadata_bulk_delete)
        self.publish()
        old = set(ProductItem.objects.values_list("serial_number", flat=True))
        Metadata.objects.all().delete()

        self.publish()

        new = set(
            ProductItem.objects.filter(dpp_metadata__isnull=False)
            .values_list("serial_number", flat=True)
        )
        self.assertEqual(len(new), 2)
        self.assertFalse(new & old)


class BackgroundProcessFormTests(TestCase):
    """The edit form only accepts a code that exists in the chosen database."""
    def setUp(self):
        from ..forms import get_model_form_plus
        self.Form = get_model_form_plus(BackgroundProcess)
        self.argon = make_product("Argon, welding grade", unit="kg")
        self.data = {"name": "market for argon", "amount": 1, "functional_flow": self.argon.pk,
                     "facility": make_facility().pk, "database": "bafu-2026"}
        patcher = patch.object(lca, "installed_databases", return_value=["bafu-2026"])
        patcher.start()
        self.addCleanup(patcher.stop)

    def form(self, code):
        return self.Form(data={**self.data, "db_code": code})

    def test_empty_code_is_refused_with_suggestions(self):
        match = {"code": "abc", "name": "Argon, liquid, at plant", "location": "RER", "unit": "kilogram"}
        with patch.object(lca, "find_activities", side_effect=[[], [match]]) as search:
            form = self.form("")
            self.assertFalse(form.is_valid())
        self.assertEqual([c.args[1] for c in search.call_args_list], ["Argon, welding grade", "Argon"])
        self.assertIn("choose an activity that matches 'Argon'", form.errors["db_code"][0])
        html = str(form["db_code"])
        self.assertIn('<option value="abc">Argon, liquid, at plant (RER, kilogram)</option>', html)
        self.assertIn('list="id_db_code_suggestions"', html)

    def test_unknown_code_is_refused(self):
        with patch.object(lca.bwd, "get_activity", side_effect=KeyError), \
             patch.object(lca, "find_activities", return_value=[]):
            form = self.form("wrong")
            self.assertFalse(form.is_valid())
        self.assertIn("The code 'wrong' is not in 'bafu-2026'.", form.errors["db_code"][0])

    def test_existing_code_is_accepted(self):
        with patch.object(lca.bwd, "get_activity", return_value=object()):
            self.assertTrue(self.form("abc").is_valid())

    def test_database_that_is_not_installed_is_not_checked(self):
        self.data["database"] = "Demo stand-in (no LCA data)"
        form = self.Form(data={**self.data, "db_code": ""},
                         instance=BackgroundProcess(database="Demo stand-in (no LCA data)"))
        self.assertTrue(form.is_valid(), form.errors)
