from collections import defaultdict
import datetime
import numpy as np
import pandas as pd
from uuid import UUID, uuid4

from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import m2m_changed
from django.dispatch import receiver
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator, FileExtensionValidator
from django.urls import reverse
from urllib.parse import urlencode
from django_countries.fields import CountryField

import logging
logger = logging.getLogger(__name__)

FRACTION_VALIDATOR = [MinValueValidator(0), MaxValueValidator(1)]

UNIT_CHOICES = {
    'pcs': 'pieces',
    'Mass': {
        'kg': 'kg',
        'g': 'g',
        'lb': 'lb',
        'oz': 'oz',
    },
    'Volume': {
        'l': 'liters',
        'cm3': 'cm3',
        'dm3': 'dm3',
        'm3': 'm3 (cubic meters)',
        'ft3': 'ft3 (cubic feet)',
        'gal': 'gallons'
    },
    'Energy': {
        'kWh': 'kWh',
        'MWh': 'MWh',
        'MJ': 'MJ',
        'GJ': 'GJ',
    },
    'Transport': {
        'tkm': 'ton.km',
        'm3km': 'm3.km',
    }
}
CONVERSIONS = {
    'kg': 1,
    'g': 0.001,
    'lb': 0.4535924,
    'oz': 0.02834952,
    'l': 1,
    'cm3': 0.001,
    'dm3': 1,
    'm3': 1000,
    'ft3': 28.3168466,
    'gal': 3.785412,
    'kWh': 1,
    'MWh': 1000,
    'MJ': 1 / 3.6,
    'GJ': 1000 / 3.6,
}


## Organizations and companies

class Organization(models.Model):
    # id = models.UUIDField(primary_key=True, default=uuid4, editable=False) # Using default id for simplicity
    name = models.CharField(max_length=100)
    address = models.TextField(max_length=100, blank=True, help_text="Location of the headquarters, or correspondence address")
    country = CountryField()
    contact_email = models.EmailField(blank=True)
    website = models.URLField(blank=True)
    legal_documents = models.ForeignKey('Document', blank=True, null=True, on_delete=models.SET_NULL, related_name='organization_legal_documents', help_text="Add official legal documentation associated with the company. This may include licenses, registration papers, permits, or other legally mandated certificates.")

    def __str__(self):
        return self.name

class Institution(Organization):
    type = models.CharField(max_length=30, choices={'university': 'University', 'research': 'Research institute', 'governmental': 'Government agency', 'ngo': 'Non-governmental organization', 'statistical': 'Statistical office', 'accountant': 'Accountant office', 'legal': 'Legal institution', 'other': 'Other'})

class Company(Organization):
    vat_number = models.CharField("VAT number", max_length=50, blank=True)

    class Meta:
        verbose_name_plural = "Companies"

class Importer(Company):
    EORI_number = models.CharField(max_length=100)

class ServiceOperator(Company):
    service_description = models.CharField(max_length=100)

def get_unknown_company():
    unknown, created = Company.objects.get_or_create(name="Unknown company")
    return unknown

def get_unknown_importer():
    unknown, created = Importer.objects.get_or_create(name="Unknown importer")
    return unknown

def get_unknown_servicer():
    unknown, created = ServiceOperator.objects.get_or_create(
        name="Unknown service operator",
        service_description="Deleted service",
        )
    return unknown

class Facility(models.Model):
    """
    Describes a manufacturing facility, 
    i.e. a place where production takes place.
    """
    uuid = models.UUIDField(primary_key=True, default=uuid4, editable=False, help_text="Unique facility identifier")
    operator = models.ForeignKey(Company, on_delete=models.RESTRICT)
    country = CountryField()
    address = models.TextField(max_length=100)

    class Meta:
        verbose_name_plural = 'Facilities'
        unique_together = ['country', 'address', 'operator']
        ordering = ['operator', 'country', 'address']
    
    def __str__(self):
        return self.address.replace('\r\n', ', ')

## Documents

class Instruction(models.Model):
    label = models.CharField(max_length=20, unique=True)

    def __str__(self):
        return self.label

# Uploads: common document and image types only. No SVG or HTML,
# which browsers can run scripts from.
ALLOWED_UPLOAD_EXTENSIONS = [
    "pdf", "txt", "csv", "doc", "docx", "xls", "xlsx", "odt", "ods",
    "png", "jpg", "jpeg",
]
MAX_UPLOAD_MB = 20

def validate_upload_size(file):
    """Reject new uploads larger than MAX_UPLOAD_MB."""
    if getattr(file, "_committed", True):
        return  # File already stored; don't re-check (it may not be on this disk)
    if file.size > MAX_UPLOAD_MB * 1024 * 1024:
        raise ValidationError(f"File is larger than {MAX_UPLOAD_MB} MB.")

class Document(models.Model):
    DOCUMENT_TYPES = {
        'other': 'Other',
        "Technical document":
            {
                'technical_drawing': 'Technical drawing',
                'safety_sheet': 'Safety sheet',
                'conformity_certificate': 'Conformity certificate',
                'mass_balance': 'Mass balance',
                'energy_balance': 'Energy balance',
                'datasheet': 'Product data sheet',
            },
        "Compliance document":
        {'compliance': 'Compliance report', 'quality_cert': 'Quality certificate', 'safety_data': 'Safety data sheet', 'legal': 'Legal document', 'labor': 'Labor compliance', 'qms': 'Quality Management System certificate', 'warranty': 'Warranty information', 'spare_parts': 'Spare parts availability', 'takeback': 'Return and take-back'},
        "manual": "Manual",
        "Label":
        {'label': 'Voluntary label', 'energy_label': 'Energy label', 'ecolabel': 'Ecolabel', 'circularity_label': 'Circularity label', 'legal': 'Legal markings'},
    }

    file = models.FileField(
        upload_to='documents/',
        validators=[
            FileExtensionValidator(ALLOWED_UPLOAD_EXTENSIONS),
            validate_upload_size,
        ],
    )
    type = models.CharField(
        "Document type", max_length=25, choices=DOCUMENT_TYPES, default='other'
    )
    issuer = models.ForeignKey(Organization, blank=True, null=True, on_delete=models.SET_NULL, help_text="Author, issuer or publisher")
    instructions = models.ManyToManyField(Instruction, blank=True, help_text="Select all that apply. Instructions included in this document (only for manuals)")
    language = models.CharField(max_length=40, blank=True)
    # file_type = models.CharField(max_length=5, default=file.split('.')[-1])
    issue_date = models.DateTimeField(default=datetime.date.today)
    expiry_date = models.DateTimeField(blank=True, null=True)

    def __str__(self):
        return self.file.name.split('/')[-1]
    @property
    def filename(self):
        return self.file.name.split('/')[-1]

@receiver(m2m_changed, sender=Document.instructions.through)
def validate_instructions(sender, instance, action, **kwargs):
    """Ensure that all and only manuals have instructions."""
    if action == "post_add" or action == "post_remove" or action == "post_clear":
        if instance.type == "manual" and not instance.instructions.exists():
            raise ValidationError("A manual must have at least one instruction type.")
        if instance.instructions.exists() and instance.type != "manual":
            raise ValidationError("Instructions can only be associated with manuals.")


## Technosphere: products and processes

class Flow(models.Model):
    """Base class for (physical) flows of components and producs.
    """
    def __str__(self):
        if hasattr(self, "productmodel"):
            return str(self.productmodel)
        elif hasattr(self, "productbatch"):
            return str(self.productbatch)

        return f"Unspecified flow #{self.pk}"
    
    @property
    def model(self):
        if hasattr(self, "productmodel"):
            return self.productmodel
        elif hasattr(self, "productbatch"):
            return self.productbatch.model
        else:
            return self
    
    @property
    def manufacturer(self):
        """Get the manufacturer of this product (operator of the
        Facility hosting the Process that produces this product).
        """
        try:
            return self.produced_by.facility.operator
        except AttributeError:
            return None

    @property
    def latest_socioecon_evaluation(self):
        """Most recent socioeconomic SustainabilityEvaluation, or None."""
        return self.sustainability_evaluation.filter(is_environmental=False).order_by('-assessment_date').first()

    @property
    def latest_environmental_evaluation(self):
        """Most recent environmental SustainabilityEvaluation (LCA), or None."""
        return self.sustainability_evaluation.filter(is_environmental=True).order_by('-assessment_date').first()

    @property
    def latest_circularity_evaluation(self):
        """Most recent CircularityEvaluation, or None."""
        return self.circularity_evaluation.order_by('-assessment_date').first()

    def calc_composition(self, main_line):
        """
        Calculate the material composition of this product from its supply chain.

        Products made by a Process of `main_line` (foreground) are resolved
        through their component and waste exchanges. Other products
        (background) use their stored Composition. The foreground is solved
        as a Leontief system, to support loops (e.g. recycling):

            C = A·C + B   =>   (I - A)·C = B

        A[i, j]: amount of foreground product j per unit of product i
        B[i, m]: grams of material m per unit of product i, via background inputs
        Waste exchanges count negatively.
        Returns a dict of {Material: grams}.
        """
        def is_foreground(flow):
            process = getattr(flow, 'produced_by', None)
            return process is not None and process.production_line_id == main_line.pk

        def background_bom(flow):
            return {
                entry.material: entry.quantity * CONVERSIONS[entry.unit] * 1000
                for entry in flow.composition.select_related('material')
            }

        if not is_foreground(self):
            return defaultdict(float, background_bom(self))

        # Collect the foreground products reachable from self (row 0)
        index = {}   # Flow pk -> row
        rows = []    # per row: [(input product, signed amount per unit output)]
        queue = [self]
        while queue:
            flow = queue.pop()
            if flow.pk in index:
                continue
            index[flow.pk] = len(rows)
            process = flow.produced_by
            exchanges = (process.prod_exchanges
                         .filter(type__in=['prod', 'waste'])
                         .select_related('product__produced_by'))
            inputs = [
                (ex.product, (-1 if ex.type == 'waste' else 1) * ex.amount / process.amount)
                for ex in exchanges
            ]
            rows.append(inputs)
            queue.extend(p for p, _ in inputs if p.pk not in index and is_foreground(p))

        # Fill A (foreground inputs) and B (materials from background inputs)
        n = len(rows)
        A = np.zeros((n, n))
        B = defaultdict(lambda: np.zeros(n))   # Material -> column of B
        boms = {}
        for i, inputs in enumerate(rows):
            for product, amount in inputs:
                if product.pk in index:
                    A[i, index[product.pk]] += amount
                    continue
                if product.pk not in boms:
                    boms[product.pk] = background_bom(product)
                for material, grams in boms[product.pk].items():
                    B[material][i] += amount * grams

        if not B:
            return defaultdict(float)
        materials = list(B)
        try:
            C = np.linalg.solve(np.eye(n) - A, np.column_stack([B[m] for m in materials]))
        except np.linalg.LinAlgError as exc:
            raise ValueError(
                f"Cannot calculate the composition of {self}: a loop in its "
                "supply chain consumes as much of a product as it produces."
            ) from exc
        return defaultdict(float, zip(materials, C[0]))

    def get_composition(self, recalculate=False):
        """Make a Composition table for this product.
        Calculate from supply chain if needed.
        Returns a QuerySet with all materials
        """
        if hasattr(self, 'produced_by') and (recalculate or not self.composition.all()):
            production_line = self.produced_by.production_line
            composition = self.calc_composition(production_line)
            if len(composition) == 0:
                logger.warning(
                    "No material composition specified for any component."
                )
            for mat, value in composition.items():
                Composition.objects.update_or_create(
                    product=self, material=mat, defaults={'quantity': value}
                )
        return self.composition.all()
    
    def get_hazardous_concentrations(self):
        """Returns a dict with the concentration of each hazardous material"""
        concentrations = defaultdict(float)
        try:
            product_weight = self.properties.weight * CONVERSIONS[self.properties.weight_unit]
        except ProductProperties.DoesNotExist:
            logger.error(f"Weight of {self} unknown; cannot calculate concentration.")
        bom = self.get_composition().select_related('material__hazardousmaterial')
        for content in bom:
            if (mat := content.material).is_hazardous:
                concentrations[mat] += content.quantity * CONVERSIONS[content.unit] / product_weight
        return concentrations
    
    def find_missing_bom(self):
        """Find direct components without a composition"""
        if not hasattr(self, 'produced_by'):
            return []
        missing = []
        for flow in self.produced_by.prod_exchanges.filter(type__in=['prod', 'waste']):
            # Check if this flow has any composition data
            if not any(flow.product.composition.all()):
                missing.append(flow)
        return missing
    
    def add_concentrations(self):
        """Make a Concentration table for this product, using Composition.
        Also add the packaging ratio to the Concentration table.
        """
        concentrations = self.get_hazardous_concentrations()
        
        for material, frac in concentrations.items():
            Concentration.objects.update_or_create(
                product=self, material=material, fraction=frac
            )
        if hasattr(self, 'properties') and (frac := self.properties.packaging_ratio):
            packaging, _ = Material.objects.update_or_create(
                name='Total packaging material'
            )
            Concentration.objects.update_or_create(
                product=self, material=packaging, fraction=frac,
            )

    def add_components(self):
        """Make a Component table for this product, using exchange data.
        """
        if hasattr(self, 'manufacturing_info'):
            activity = self.manufacturing_info
        elif hasattr(self, 'produced_by'):
            activity = self.produced_by
        
        for exch in activity.prod_exchanges.filter(type='prod', direction='in'):
            Component.objects.update_or_create(
                product=self, component=exch.product, amount=exch.amount / activity.amount
            )
    
    def add_subcomponents(self, component):
        """
        Add all subcomponents of `component` to this product.
        If a subcomponent already exists, its amount is increased.
        """
        this_entry = Component.objects.filter(product=self, component=component)
        if not this_entry.exists():
            raise Component.DoesNotExist(
                f"'{self}' does not contain component '{component}'"
            )
        subcomponents = component.composed_of.all()
        if not subcomponents.exists():
            logger.warning(f"No components found for {component}")
            return
        with transaction.atomic():
            for subcomp in subcomponents:
                # Update, or if component already exists, sum amounts
                new_amount = this_entry[0].amount * subcomp.amount
                entry, created = Component.objects.select_for_update().get_or_create(
                    product=self,
                    component=subcomp.component,
                    defaults={'amount': new_amount},
                )
                if not created:
                    entry.amount += new_amount
                    entry.save(update_fields=['amount'])
            this_entry.delete()

class ProductModel(Flow):
    """Describes a specific model or version of a product.
    All items of a product model share the same design, weight, and manufacturer.
    """
    name = models.CharField("Model or product name", max_length=100)
    unit = models.CharField(max_length=15, default='pcs', help_text="How the product is counted, e.g. pcs, bottles, sheets, kWh")
    brand = models.CharField(max_length=50, blank=True)
    description = models.TextField(max_length=200, blank=True)
    # unit_price = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)

    taric_code = models.CharField("TARIC code", max_length=20, blank=True, help_text="(customs code)")
    hs_code = models.CharField("HS code", max_length=10, blank=True, help_text="Harmonized System classification (customs code)")

    def __str__(self):
        return self.name

class ProductBatch(Flow):
    batch_number = models.PositiveIntegerField()
    model = models.ForeignKey(ProductModel, on_delete=models.RESTRICT, related_name='batch')
    GTIN = models.CharField(max_length=13, help_text="Global Trade Item Number (or EAN)")
    
    class Meta:
        verbose_name_plural = 'Product batches'
    
    def __str__(self):
        return f"{self.model} batch {self.batch_number}"
    
    def clean(self):
        if not hasattr(self.model, "productmodel"):
            raise ValidationError("Model must be a ProductModel")
    
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

class ProductProperties(models.Model):
    """Physical properties of a product."""
    product = models.OneToOneField(Flow, on_delete=models.CASCADE, related_name='properties')
    weight = models.FloatField("Weight of 1 unit", validators=[MinValueValidator(0)])
    weight_unit = models.CharField(max_length=2, choices=UNIT_CHOICES['Mass'], default='kg')
    volume = models.FloatField(validators=[MinValueValidator(0)])
    volume_unit = models.CharField(max_length=3, choices=UNIT_CHOICES['Volume'], default='m3')
    includes_packaging = models.BooleanField("The above includes packaging", default=False)
    density = models.FloatField(validators=[MinValueValidator(0)], help_text='Density of the product, excluding packaging and empty space.')

    @property
    def density_unit(self):
        return f"{self.weight_unit}/{self.volume_unit}"
    @property
    def packaging_ratio(self):
        if self.weight == 0:
            return 0
        package_weight = 0
        for exc in self.product.produced_by.prod_exchanges.filter(type='pack'):
            package = exc.product.properties
            package_weight += package.weight * CONVERSIONS[package.weight_unit] * exc.amount
        if self.includes_packaging:
            return package_weight / (self.weight - package_weight)
        else:
            return package_weight / self.weight
    @property
    def net_weight(self):
        if self.includes_packaging:
            return self.weight / (self.packaging_ratio + 1)
        else:
            return self.weight
        
    
class DppDetails(models.Model):
    """Detailed info about a product, as required for the Digital Product Passport (DPP).
    Typically needed for final products sold in stores.
    """
    product = models.OneToOneField(Flow, on_delete=models.CASCADE, related_name='details', primary_key=True)
    importer = models.ForeignKey(Importer, blank=True, null=True, on_delete=models.SET(get_unknown_importer), related_name='imported_products', help_text="Specify if the product is imported from outside the EU.")

    #Classification
    CPV_code = models.CharField(max_length=8, blank=True, help_text="Common Procurement Vocabulary code")
    GS1_GPC_code = models.CharField(max_length=9, blank=True, help_text="Global Product Classification code")

    # Documents and other quality compliance info
    compliance_documents = models.ManyToManyField(Document, blank=True)
    warranty_period = models.DecimalField(default=0, max_digits=3, decimal_places=1, validators=[MinValueValidator(0)], help_text="Warranty period in years")
    spare_parts_availability_duration = models.DecimalField(default=0, max_digits=3, decimal_places=1, validators=[MinValueValidator(0)], help_text="Spare parts availability in years")
    takeback_system = models.CharField("Take-back system", max_length=10, choices={'no': 'No take-back system', 'basic': 'Collection on request', 'active': 'Structured take-back with dedicated channels or collection points', 'advanced': 'Certified, traceable take-back system'}, default='no')

    class Meta:
        verbose_name = verbose_name_plural = "DPP details"

    def __str__(self):
        return f"Details for {self.product}"

class SecondaryProduct(ProductModel):
    CIRCULARITY_CHOICES = {
        'R3': 'reused',
        'R5': 'refurbished',
        'R6': 'remanufactured',
        'R7': 'repurposed',
        'R8': 'recycled',
        'in': 'incinerated',
        'lf': 'landfilled',
        '-': 'unknown',
    }
    circularity = models.CharField(max_length=2, choices=CIRCULARITY_CHOICES, default='-')
    is_waste = models.BooleanField(default=False)

class ProductItem(models.Model):
    product_batch = models.ForeignKey(ProductBatch, on_delete=models.PROTECT)
    serial_number = models.CharField(max_length=50, unique=True)  #FIXME: make only the combination of product and manufacturer unique?
    production_date = models.DateField(default=datetime.date.today)
    circularity = models.CharField(max_length=50, default="new")

    def update_circularity(self, circularity_code):
        """Append circularity_code to self.circularity"""
        allowed_values = ['R3', 'R5', 'R6', 'R7', 'R8', '-']
        assert circularity_code in allowed_values, (
            "Expecting one of the following circularity codes: " +
            ', '.join(allowed_values)
        )
        self.circularity += ',' + circularity_code
        self.save()

    def __str__(self):
        return f"Product #{self.serial_number}"
    
    def disassemble(self):
        """
        Creates a ProductItem for each component.
        Returns a list of created ProductItems.
        """
        created_items = []
        entries = self.product_batch.model.composed_of.select_related('component')
        
        for i, entry in enumerate(entries):
            part_batch = entry.component.productbatch
            for j in range(entry.amount):
                # Generate unique serial number for each component
                component_serial = f"{self.serial_number}-C{i}"
                if entry.amount > 1:
                    component_serial += f"-{j}"
                
                new_item = ProductItem.objects.create(
                    product_batch=part_batch,
                    serial_number=component_serial,
                    production_date=self.production_date,
                )
                created_items.append(new_item)
        
        return created_items

class Metadata(models.Model):
    """Transparency information related to a ProductItem."""
    product_item = models.OneToOneField(ProductItem, on_delete=models.PROTECT, related_name='dpp_metadata')
    registration_number = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    issuer = models.ForeignKey(Organization, on_delete=models.PROTECT)
    reo = models.ForeignKey(Company, on_delete=models.PROTECT, verbose_name='Responsible economic operator',related_name='reo_of', help_text="The entity bearing legal responsibility for the DPP and the product.")
    creation_date = models.DateField(auto_now_add=True)
    last_modified = models.DateField(auto_now=True)
    version = models.CharField(max_length=10)
    language = models.CharField(max_length=20, default='EN', help_text="Language used in descriptions")
    # Data access & governance
    access_link = models.URLField(max_length=200, blank=True, help_text="URL to full DPP record.")
    access_policy = models.URLField(max_length=200, blank=True, help_text="URL to data access terms and conditions.")
    access_log_enabled = models.BooleanField(default=True)
    verification_type = models.SmallIntegerField(choices={0: 'None', 1: 'Digital signature', 2: 'Third party', 3: 'Blockchain'}, default=0)
    credential_format = models.CharField(max_length=50, choices={'json_ld': 'JSON-LD', 'verifialble':'Verifiable credential', 'xml': 'XML', 'other': 'Other'})
    storage_location = models.SmallIntegerField(choices={0: 'Undeclared', 1: 'On-premise server', 2: 'Commercial cloud server', 3: 'Centralized certified server', 4: 'Decentralized storage'}, default=0)
    audit_trail_mechanism = models.SmallIntegerField(choices={0: 'None', 1: 'Log files', 2: 'Immutable ledger'}, default=0)
    update_interval = models.CharField(max_length=2, choices={'-': 'never', 'W': 'weekly', 'M': 'monthly', 'Q': 'quarterly', 'A': 'annually', 'E': 'event_driven'}, default='-')

    class Meta:
        verbose_name_plural = "Metadata"

    def __str__(self):
        return f"DPP #{self.registration_number} issued by {self.issuer.name}"

class Emission(models.Model):
    name = models.CharField(max_length=70, unique=True)
    unit = models.CharField(max_length=10, default='g')

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


## Technosphere: Activities and Exchanges

class Activity(models.Model):
    name = models.CharField(max_length=100)
    amount = models.FloatField(default=1, help_text="Reference number of units produced")
    facility = models.ForeignKey(Facility, on_delete=models.CASCADE, help_text="Production location", blank=True, null=True)
    description = models.TextField(max_length=300, blank=True)

    class Meta:
        verbose_name_plural = "Activities"

    def __str__(self):
        return self.name
    
    def aggregate_biosphere(self, process_demands: pd.Series):
        """ 
        Copy and aggregate environmental exchanges to self
        Args:
            self (Activity): Process for which to create biosphere
            process_demands: pd.Series of scaling factors,
                with as index process IDs (of processes to be aggregated)
        """
        EnvExchange.objects.filter(process=self).delete()
        # Fetch exchanges
        exchanges = (
            EnvExchange.objects
            .filter(process_id__in=process_demands.index)
            .select_related("process", "substance")
        )
        # Copy the exchanges to self
        with transaction.atomic():
            for ex in exchanges:
                try:  #NOTE: amount is always positive
                    new_ex = EnvExchange.objects.get(
                        process=self, substance=ex.substance,
                        compartment=ex.compartment, direction=ex.direction,
                    )
                    new_ex.amount += ex.amount * process_demands[ex.process.id]
                    new_ex.save()
                except EnvExchange.DoesNotExist: # Copy, edit, save
                    ex.id = None
                    ex.pk = None
                    ex.amount *= process_demands[ex.process.id]
                    ex.process = self
                    ex.save()

class ManufacturingProcess(Activity):
    """Aggregated manufacturing process that will be published
    along with a DPP.
    """
    functional_flow = models.OneToOneField(Flow, on_delete=models.RESTRICT, verbose_name="Main product", related_name='manufacturing_info', help_text="The output product of this manufacturing process.")
    modified_at = models.DateField(auto_now=True)
    mass_balance = models.ForeignKey(Document, blank=True, null=True, on_delete=models.SET_NULL, related_name='mass_balance', help_text="A document showing all material exchanges of the process.")
    energy_balance = models.ForeignKey(Document, blank=True, null=True, on_delete=models.SET_NULL, related_name='energy_balance', help_text="A document showing all energy flows exchanges of the process.")

    def clean(self):
        if not self.facility:
            raise ValidationError({
                'facility': "'Facility' cannot be blank. Please specify it."
            })
    
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

class ProductionLine(models.Model):
    """Describes a part of a supply chain, operated by one manufacturer.
    Used to support data collection, not published is DPP.
    """
    name = models.CharField(max_length=100)
    description = models.TextField(max_length=300, blank=True)
    final_product = models.OneToOneField(Flow, on_delete=models.RESTRICT, verbose_name="Final product", help_text="The output product of this production line")
    facility = models.ForeignKey(Facility, on_delete=models.CASCADE, help_text="Production location", blank=True, null=True)
    modified_at = models.DateField(auto_now=True)
    mass_balance = models.ForeignKey(Document, blank=True, null=True, on_delete=models.SET_NULL, related_name='pl_mass_balance', help_text="Add a document showing all material flows going in and out of the production line. (Optional)")
    energy_balance = models.ForeignKey(Document, blank=True, null=True, on_delete=models.SET_NULL, related_name='pl_energy_balance', help_text="Add a document showing all energy flows going in and out of the production line. (Optional)")
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='production_lines')

    def __str__(self):
        return self.name

    def check_unused_outputs(self):
        """
        Check which Process functional_flows are not linked to another Process.
        Return a message if unused outputs differ from the final_product.
        """
        process_list = self.bop.all()
        unused_outputs = []
        
        for process in process_list:
            # Check if this process's output is used as input in any Exchange
            func_flow = process.functional_flow
            is_linked = ProductExchange.objects.filter(
                product=func_flow, process__in=process_list
            ).exists()
            
            if (not is_linked) and (func_flow.pk != self.final_product.pk):
                unused_outputs.append(func_flow)
        
        if unused_outputs:
            product_names = ', '.join([str(p) for p in unused_outputs])
            return f"Warning: Products [{product_names}] are not linked to other processes."
        
        return ""  # All good

    def check_final_product(self):
        """Check that a process in this production line makes the final product."""
        if not self.bop.filter(functional_flow=self.final_product).exists():
            return (f"Error: No process in this production line has "
                    f"'{self.final_product}' as its main output. ")
        return ""  # All good

    def check_missing_origins(self):
        """Check which inputs are not produced anywhere.
        """
        missing = []
        inputs = Flow.objects.filter(
            exchanged_by__process__in=self.bop.all(),
            exchanged_by__direction="in",
        ).distinct()
        for input in inputs:
            if not (hasattr(input, 'produced_by') or hasattr(input, 'manufacturing_info')):
                missing.append(str(input))
        if missing:
            return f"Warning: Production process missing for {missing}"
        return ""  # All good

    def create_transport(self):
        """Find all the input products of this production line
        and create a transport entry with default distance and mode.
        """
        processes = self.bop.all()
        inputs = Flow.objects.filter(
            exchanged_by__process__in=processes,
            exchanged_by__direction="in",
        ).exclude(produced_by__in=processes).distinct()
        for prod in inputs:
            if not Transport.objects.filter(production_line=self, product=prod).exists():
                Transport(production_line=self, product=prod, distance=150).save()

    def aggregate_production(self):
        """
        Aggregate all processes in ProductionLine into a ManufacturingProcess.
        """
        from . import lca  # Import here to avoid circular imports
        ## Collect process, product, and exchange info
        processes = self.bop.all().order_by('id')

        inputs = Flow.objects.filter(
            exchanged_by__process__in=processes
        ).distinct()
        suppliers = ManufacturingProcess.objects.filter(functional_flow__in=inputs)
        # Inputs that come from another production line: aggregate that pl first 
        other_source = Process.objects.filter(functional_flow__in=inputs).exclude(production_line=self)
        pl_map = {}  #FIXME: unused ManufacturingProcess to Process map
        for p in other_source:
            pl = p.production_line
            mp = pl.aggregate_production()
            suppliers = list(suppliers) + [mp]
            pl_map[mp.pk] = p.pk
        
        exchanges = (
            ProductExchange.objects
            .filter(process__in=processes)
            .select_related("product", "process")
        )
        # Create sorted list of products
        products = set(ex.product for ex in exchanges)
        products |= {p.functional_flow for p in processes if p.functional_flow}
        products = sorted(products, key=lambda p: p.id)

        ## Create technosphere matrix
        A = pd.DataFrame(
            0.0, index=[p.id for p in products], columns=[p.id for p in processes]
        )
        # Fill with exchanges add functional flows (main outputs)
        for ex in exchanges:
            sign = 1 if ex.direction == "in" else -1
            A.at[ex.product_id, ex.process_id] += sign * ex.amount
        for process in processes:
            A.at[process.functional_flow.id, process.id] = -process.amount
        for sup in suppliers:
            A[sup.id] = 0.0
            A.at[sup.functional_flow.id, sup.id] = -sup.amount

        # Waste outputs that nothing produces go to their treatment market.
        produced = {p.functional_flow_id for p in processes} | {sup.functional_flow_id for sup in suppliers}
        treatment = {}  # market id: (waste product, waste input per unit of market)
        for waste in {ex.product for ex in exchanges if ex.type == "waste" and ex.direction == "out"}:
            if waste.id in produced:
                continue  # Old style: a (stand-in) process that "supplies" the waste
            market = lca._find_waste_treatment_market(waste)
            if market is None:
                continue  # Reported below as a product without origin
            waste_in = market.prod_exchanges.get(product=waste, direction="in", type="waste").amount
            treatment[market.id] = (waste, waste_in)
            A[market.id] = 0.0
            A.at[waste.id, market.id] = waste_in

        # Label axes for readability
        A.index.name = "product_id"
        A.columns.name = "process_id"

        ## Solve system
        if A.shape[0] != A.shape[1]:
            covered = produced | {waste.id for waste, _ in treatment.values()}
            missing = [str(p) for p in products if p.id not in covered]
            raise lca.DppDataError(
                f"Cannot aggregate '{self}': supplier or waste treatment market "
                f"for {', '.join(missing) or 'some products'}. "
                f"Add a process that produces each of these, or a treatment market for waste."
            )
        f = np.zeros(len(A))
        fu_loc = A.index.get_loc(self.final_product.id)
        f[fu_loc] = self.final_product.produced_by.amount  # Functional unit
        s = -np.linalg.solve(A, f)  # scaling factors or total supply
        s = pd.Series(s, index=A.columns)
        
        ## Create aggregated process + exchanges
        # Look up by product only. functional_flow is one-to-one, so a lookup
        # on all fields fails after an edit and tries to create a duplicate.
        aggregated, created = ManufacturingProcess.objects.update_or_create(
            functional_flow=self.final_product,
            defaults={
                'name': self.final_product.model.name + " production",
                'amount': f[fu_loc],
                'facility': self.facility,
                'description': self.description,
            },
        )
        ProductExchange.objects.filter(process=aggregated).delete()
        for sup in suppliers:
            value = s[sup.id]
            ex_type = ProductExchange.objects.filter(product=sup.functional_flow, process__in=processes)[0].type
            ProductExchange.objects.create(
                process=aggregated,
                product=sup.functional_flow,
                amount=abs(value),
                direction='in' if value>=0 else 'out',
                type=ex_type,
            )
        # Waste goes out of the aggregated process, like out of the line's processes.
        # update_or_create: a consumable input above may have generated it already.
        for market_id, (waste, waste_in) in treatment.items():
            ProductExchange.objects.update_or_create(
                process=aggregated, product=waste, direction="out",
                defaults={"amount": s[market_id] * waste_in, "type": "waste"},
            )

        aggregated.aggregate_biosphere(s.iloc[:len(processes)])
        
        return aggregated


class Process(Activity):
    """Internal subprocess, used for convenient modeling of a production line"""
    production_line = models.ForeignKey(ProductionLine, on_delete=models.CASCADE, related_name='bop')
    functional_flow = models.OneToOneField(Flow, blank=True, null=True, on_delete=models.SET_NULL, verbose_name="Main output", related_name='produced_by')
    is_outsourced = models.BooleanField("Outsourced", default=False)
    created_at = models.DateField(auto_now_add=True)
    modified_at = models.DateTimeField(auto_now=True)

    def clean(self):
        if not self.functional_flow:
            raise ValidationError("'Main output' cannot be blank. Please select a product.")

    def save(self, *args, **kwargs):
        # If facility is not set, default to production line facility
        if self.production_line:
            if self.facility:
                self.is_outsourced = (self.facility != self.production_line.facility)
            else:  # not self.facility
                self.facility = self.production_line.facility
        
        self.clean()
        super().save(*args, **kwargs)
    
    class Meta:
        verbose_name_plural = "Processes"

class BackgroundProcess(ManufacturingProcess):
    created_at = models.DateField(auto_now_add=True)
    database = models.CharField(max_length=50, blank=True)
    db_code = models.CharField(max_length=50, blank=True, help_text="Unique ID in the source database")
    tags = models.CharField(max_length=150, blank=True)
    type = models.CharField(max_length=50, blank=True)

    def clean(self):
        if self.facility:
            super().clean()

        # Check if database and db_code combination is unique. Waste treatment
        # markets are exempt: several wastes can share one treatment activity,
        # e.g. the municipal incineration fallback.
        if self.database and self.db_code:
            if not self.is_waste_treatment_market() and BackgroundProcess.objects.filter(
                database=self.database, db_code=self.db_code,
            ).exclude(pk=self.pk).exists():
                raise ValidationError({
                    "db_code": f"Already exists in database {self.database}."
                })

        # Check if (database, name) is unique when db_code is None
        elif self.database and not self.db_code:
            if BackgroundProcess.objects.filter(
                database=self.database, name=self.name
            ).exclude(pk=self.pk).exists():
                raise ValidationError({
                    "name": f"Already exists in database {self.database}."
                })

    def is_waste_treatment_market(self) -> bool:
        """Whether this process takes a waste as input (a waste treatment market)."""
        return bool(self.pk) and self.prod_exchanges.filter(
            direction="in", type="waste"
        ).exists()

    def save(self, *args, **kwargs):
        self.full_clean()  # This will call clean() and validate the model
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = "Average market process"
        verbose_name_plural = "Average market processes"

class Exchange(models.Model):
    """ Represents the input to or output of a Process."""
    UNCERTAINTY_TYPES = {
        'none': 'No uncertainty',
        'na': 'Not available',
        'interval': 'Interval (min-max)',
        'normal': 'Normal distribution',
        'lognormal istribution': 'Lognormal distribution',
        'triangular': 'Triangular distribution',
    }
    amount = models.FloatField()
    direction = models.CharField(max_length=3, choices={'in': 'Input', 'out': 'Output', 'ff': 'functional flow'})  #NOTE: out means waste
    is_proxy = models.BooleanField("This is an approximation of the actual product", default=False)
    is_observed = models.BooleanField("Quantity is", choices={True: "Measured", False: "Modeled or calculated"}, default=False)
    comment = models.CharField(max_length=100, blank=True)
    uncertainty_type = models.CharField(max_length=30, choices=UNCERTAINTY_TYPES, default='none', help_text="If the amount is uncertain, how can this uncertainty be described?")
    loc = models.FloatField("Mean or mode", blank=True, null=True, help_text="for (log)normal and triangular distribution")
    scale = models.FloatField("Standard deviation", blank=True, null=True, help_text="or log-space standard deviation")
    minimum = models.FloatField(blank=True, null=True, help_text="for interval and triangular distribution")
    maximum = models.FloatField(blank=True, null=True, help_text="for interval and triangular distribution")

    class Meta:
        abstract = True

class ProductExchange(Exchange):
    """Represents the input or output of a product by an activity."""
    product = models.ForeignKey(Flow, on_delete=models.CASCADE, related_name='exchanged_by')
    process = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name='prod_exchanges')
    generated_from = models.OneToOneField(
        "self", blank=True, null=True, on_delete=models.CASCADE,
        related_name="generated_waste_exchange",
    )
    FLOW_TYPES = {
        'prod': 'Component (part of the product)',
        'cons': 'Consumable',
        'ener': 'Electricity or heat',
        'util': 'Utility or equipment',
        'serv': 'Service',
        'pack': 'Packaging',
        'react': 'Reactant',
        'waste': 'Waste',
    }
    type = models.CharField(max_length=5, choices=FLOW_TYPES)

    class Meta:
        unique_together = ['product', 'process', 'direction']
        ordering = ['process', 'product']

    def clean(self):
        if (self.direction == 'out') & (self.type != 'waste'):
            raise ValidationError("'Type' of output flow must be 'waste'.")

    def save(self, *args, **kwargs):
        # If type is not set, default to part or waste
        if not self.type:
            if self.direction == 'in':
                self.type = 'prod'
            else:
                self.type = 'waste'
        
        previous = None
        if self.pk:
            previous = ProductExchange.objects.filter(pk=self.pk).first()

        with transaction.atomic():
            self.clean()
            super().save(*args, **kwargs)
            if self.direction == 'in' and self.type == 'cons':
                self._ensure_waste_treatment_market()
            else:
                generated_waste = ProductExchange.objects.filter(
                    generated_from=self
                ).select_related("product").first()
                if generated_waste:
                    waste = generated_waste.product
                    generated_waste.delete()
                    self._cleanup_waste_treatment_market(waste)
            # A waste output that the user added goes to a treatment market,
            # like a generated one. The user's product itself is never deleted.
            if self.is_manual_waste():
                self._ensure_treatment_market(self.product)
            if previous and previous.is_manual_waste() and (
                previous.product_id != self.product_id or not self.is_manual_waste()
            ):
                self._cleanup_waste_treatment_market(previous.product, delete_waste_product=False)

    def is_manual_waste(self) -> bool:
        """A waste output added by the user (not generated from a consumable)."""
        return self.direction == "out" and self.type == "waste" and self.generated_from_id is None

    @staticmethod
    def _ensure_treatment_market(waste) -> "BackgroundProcess":
        """Get or create the market that takes `waste` as input: a BackgroundProcess
        with the functional flow 'waste treatment service for <waste>'."""
        name, unit = waste.model.name, waste.model.unit
        service, _ = ProductModel.objects.get_or_create(
            name=f"waste treatment service for {name}", unit=unit,
        )
        market, _ = BackgroundProcess.objects.get_or_create(
            functional_flow=service,
            defaults={"name": f"market for waste treatment: {name}"},
        )
        ProductExchange.objects.get_or_create(
            process=market, product=waste, direction="in",
            defaults={"amount": 1, "type": "waste"},
        )
        return market

    @staticmethod
    def _cleanup_waste_treatment_market(waste, delete_waste_product=True):
        """Remove the treatment market of `waste` when no process outputs the waste
        anymore. delete_waste_product: it is a generated 'waste X' product, which
        is deleted too; then the market stays while anything else uses the waste.
        A manually added waste is the user's product: it is never deleted, and its
        market only serves waste outputs."""
        if ProductExchange.objects.filter(
            product=waste, direction="out", type="waste"
        ).exists():
            return
        market = BackgroundProcess.objects.filter(
            prod_exchanges__product=waste,
            prod_exchanges__direction="in",
            prod_exchanges__type="waste",
        ).first()
        if not market:
            return
        if delete_waste_product and ProductExchange.objects.filter(product=waste).exclude(
            process=market
        ).exists():
            return

        service_id = market.functional_flow_id
        market.delete()
        ProductModel.objects.filter(pk=service_id).delete()
        if delete_waste_product:
            SecondaryProduct.objects.filter(pk=waste.pk).delete()

    def _ensure_waste_treatment_market(self):
        consumable = self.product.model
        waste, _ = SecondaryProduct.objects.get_or_create(
            name=f"waste {consumable.name}",
            unit=consumable.unit,
            defaults={"is_waste": True},
        )
        if not waste.is_waste:
            waste.is_waste = True
            waste.save(update_fields=["is_waste"])

        self._ensure_treatment_market(waste)
        generated_waste = ProductExchange.objects.filter(
            generated_from=self
        ).select_related("product").first()
        if generated_waste:
            old_waste = generated_waste.product
            generated_waste.process = self.process
            generated_waste.product = waste
            generated_waste.amount = self.amount
            generated_waste.direction = "out"
            generated_waste.type = "waste"
            generated_waste.save(
                update_fields=["process", "product", "amount", "direction", "type"]
            )
            if old_waste.pk != waste.pk:
                self._cleanup_waste_treatment_market(old_waste)
        else:
            ProductExchange.objects.update_or_create(
                process=self.process,
                product=waste,
                direction="out",
                defaults={
                    "amount": self.amount,
                    "type": "waste",
                    "generated_from": self,
                },
            )

    def delete(self, *args, **kwargs):
        generated_waste = ProductExchange.objects.filter(
            generated_from=self
        ).select_related("product").first()
        waste = generated_waste.product if generated_waste else None
        manual_waste = self.product if self.is_manual_waste() else None
        with transaction.atomic():
            result = super().delete(*args, **kwargs)
            if waste:
                self._cleanup_waste_treatment_market(waste)
            if manual_waste:
                self._cleanup_waste_treatment_market(manual_waste, delete_waste_product=False)
        return result

    def __str__(self):
        return f"{self.direction}: {self.amount} {self.product.model.unit} {self.product}"

class EnvExchange(Exchange):
    """Represents an emission or resource extraction by a process."""
    COMPARTMENTS = {
        'Air': {
            'air-urban': 'Urban air', # close to ground
            'air-rural': 'Non-urban air or from high stacks',
            'air-lt': 'Long-term', # and low population density
            'air-indoor': 'Indoor',
            'air-strato': '10-30 km above ground', # 'lower stratosphere + upper troposphere'
            'air': 'Unspecified',
        },
        'uptake': 'Direct human uptake',
        'Soil': {
            'soil-agri': 'Agricultural',
            'soil-forest': 'Forest',
            'soil-indu': 'Industrial',
            'soil': 'Unspecified',
        },
        'Water': {
            'surface_water': 'Surface water',
            'seawater': 'Seawater',
            'groundwater': 'Groundwater',
            'groundwater-lt': 'Groundwater, long term',
            'groundwater-deep': 'Deep underground wells',
            'water': 'Unspecified',
        },
    }
    substance = models.ForeignKey(Emission, on_delete=models.CASCADE, related_name='exchanges')
    process = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name='env_exchanges')
    compartment = models.CharField(max_length=20, choices=COMPARTMENTS)

    class Meta:
        unique_together = ['process', 'substance', 'compartment', 'direction']
        ordering = ['process', 'substance']
        verbose_name = 'Emission or Extraction'
        verbose_name_plural = 'Emissions & Extractions'

    def clean(self):
        if self.direction == 'ff':
            raise ValidationError("'Direction' must be either 'input' or 'output'.")

    def save(self, *args, **kwargs):
        if not self.direction:
            self.direction = 'out'
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.direction}: {self.amount} {self.substance.unit} {self.substance}"

class Alias(models.Model):
    """Allow companies to define an alternative product name to display"""
    product = models.ForeignKey(Flow, on_delete=models.CASCADE, related_name='alias')
    user = models.ForeignKey(Company, on_delete=models.CASCADE)
    alt_name = models.CharField("Display name", max_length=100)

    class Meta:
        verbose_name_plural = "Aliases"

    def __str__(self):
        return f"{self.product} = {self.alt_name}"

class Transport(models.Model):
    """Table of transport distance and vehicle
    for inputs to a production line.
    """
    VEHICLES = {
        "train": "Freight train",
        "ocean ship": "Sea freight container ship",
        "truck": "Lorry / truck, average",
        "inland ship": "Inland waterway ship",
        "airplane": "Aircraft",
        "delivery van": "Light commercial vehicle (delivery van)",
        "NA": "Unspecified",
    }
    production_line = models.ForeignKey(ProductionLine, on_delete=models.CASCADE, related_name='transport')
    product = models.ForeignKey(Flow, on_delete=models.CASCADE, related_name='transport')
    distance = models.PositiveSmallIntegerField("Transport distance (km)", default=0, validators=[MaxValueValidator(40000)])
    mode = models.CharField("Main mode of transport", max_length=12, choices=VEHICLES, default='NA')
    utilisation_ratio = models.FloatField(default=0.5, validators=FRACTION_VALIDATOR)
    #NOTE: if mode='car', calculate allocation factor as: min(1, prod.volume / 0.2 m3).

    def __str__(self):
        return f"{self.distance} km by {self.VEHICLES[self.mode]}"
    
    class Meta:
        unique_together = ('production_line', 'product')


## Composition and Materials

class Material(models.Model):
    name = models.CharField("Material name", max_length=50)
    density = models.FloatField(blank=True, default=0)
    recycled_fraction = models.FloatField("Recycled content (%)", default=0, validators=FRACTION_VALIDATOR)
    recyclable_fraction = models.FloatField("Recyclable material (%)", default=0, validators=FRACTION_VALIDATOR)
    biobased_fraction = models.FloatField("Bio-based material (%)", default=0, validators=FRACTION_VALIDATOR)
    # reused_fraction = models.FloatField("Reused material (%)", default=0, validators=FRACTION_VALIDATOR) #FIXME: N/A
    renewable_fraction = models.FloatField("Sustainable and renewable material (%)", default=0, validators=FRACTION_VALIDATOR)
    chemical_formula=models.CharField(max_length=30, blank=True)

    criticality_level = models.CharField(max_length=1, blank=True, default='', choices={'': 'N/A', 'c': 'critical', 'h': 'high', 'm': 'intermediate'}, help_text="Only for Critical Raw Materials (CRMs): criticality indicator based on supply risk and economic importance.")
    origin_country = CountryField("Country of origin", blank=True, null=True, help_text="Only for Critical Raw Materials (CRMs)")

    def __str__(self):
        if self.origin_country:
            return f"{self.name} ({self.origin_country.code})"
        else:
            return self.name

    class Meta:
        # unique_together = ('name', 'origin_country')  # If always the same %'s
        ordering = ['name', 'origin_country']
    
    @property
    def is_hazardous(self):
        return hasattr(self, 'hazardousmaterial')
    
    @property
    def is_critical(self):
        return bool(self.criticality_level)

    def clean(self):
        if bool(self.criticality_level) != bool(self.origin_country):
            raise ValidationError({
                'criticality_level': "If this is a CRM, 'Country of origin' must also be specified.",
                'origin_country': "If this is a CRM, 'Criticality level' must also be specified.",
            })

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

class HazardousMaterial(Material):
    CAS_number = models.CharField(max_length=50, unique=True)
    safety_instructions = models.ForeignKey(Document, blank=True, null=True, on_delete=models.SET_NULL, related_name='material_safety_instructions')  # (SafetyDataSheet)

class Composition(models.Model):
    product = models.ForeignKey(Flow, on_delete=models.CASCADE, related_name='composition')
    material = models.ForeignKey(Material, on_delete=models.PROTECT, related_name='used_in')
    quantity = models.FloatField(help_text="The amount of material present in product.")
    unit = models.CharField(max_length=2, choices=UNIT_CHOICES['Mass'], default='g')

    class Meta:
        unique_together = ('product', 'material')
        ordering = ['product', 'material']
    
    def __str__(self):
        return f"{self.quantity} {self.unit} {self.material} (in {self.product})"

class Concentration(models.Model):
    """Describes the concentration fo Substances of Concern in a product,
    and the ratio of packaging vs. product weight.
    """
    product = models.ForeignKey(Flow, on_delete=models.CASCADE, related_name='concentration')
    material = models.ForeignKey(Material, on_delete=models.PROTECT, related_name='concentration_in')
    fraction = models.FloatField(validators=FRACTION_VALIDATOR)

    class Meta:
        unique_together = ('product', 'material')
        ordering = ['product', 'material']
    
    def __str__(self):
        return f"{self.fraction:.1%} {self.material} (in {self.product})"

class Component(models.Model):
    """Describes (replaceable) components contained in products.
    Sometimes called 'Bill of Materials'.
    This information is always derived from exchanges.
    """
    product = models.ForeignKey(Flow, on_delete=models.CASCADE, related_name='composed_of')
    component = models.ForeignKey(Flow, on_delete=models.PROTECT, related_name='part_of')
    amount = models.PositiveSmallIntegerField()

    class Meta:
        verbose_name = "Replaceable component"
        unique_together = ('product', 'component')
        ordering = ['product', 'component']

    def clean(self):
        if self.product == self.component:
            raise ValidationError("A product cannot contain itself as a component.")
    
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.amount} x {self.component} (in {self.product})"


## Service and maintenance records

class LifeCycleEvent(models.Model):
    """An activity or event during the life cycle of a product item.
    In line with UNTP Traceability Event.
    """
    EVENT_TYPES = {
        'sales': 'Sales or ownership transfer',
        'test': 'Inspection',
        'Maintenance': {
            'corrective': 'Repair',
            'software': 'Software update',
            'performance': 'Performance upgrade',
            'safety': 'Safety improvement',
            'energy_optimization': 'Energy optimization',
            'compliance': 'Compliance update',
            'other': 'Other maintenance',
        },
        'disassembly': 'Disassembly',
        'Closing the loop': {
            'R3': 'Reuse',
            'R5': 'Refurbish',
            'R6': 'Remanufacture',
            'R7': 'Repurpose',
        },
        'End-of-life treatment': {
            'recycling': 'Recycling',
            'landfill': 'Landfilling',
            'incineration': 'Incineration',
            'stockpiling': 'Stockpiling',
            'disposal': 'Disposal (unspecified)',
        },
    }
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    product = models.ForeignKey(ProductItem, on_delete=models.CASCADE, related_name='service_events')
    operator = models.ForeignKey(ServiceOperator, on_delete=models.CASCADE, help_text="Entity that performs this event.")
    type = models.CharField(max_length=30, choices=EVENT_TYPES)
    date = models.DateField(auto_now_add=True)

    # Link to LCA activity
    def get_empty_activity():
        unknown, created = ManufacturingProcess.objects.get_or_create(name="Empty activity")
        return unknown
    activity_data = models.ForeignKey(ManufacturingProcess, default=get_empty_activity, on_delete=models.SET_DEFAULT, help_text="Activity describing the inputs and outputs (optional).")

    def __str__(self):
        event = self.EVENT_TYPES[self.type]
        return f"{event} of a {self.product.product_batch.name}"

class InspectionEvent(LifeCycleEvent):
    description = models.TextField(max_length=300, blank=True, help_text="Diagnostic tools or methods used")
    diagnostic_results = models.ManyToManyField(Document, blank=True)

class MaintenanceEvent(LifeCycleEvent):
    """Describes maintenance, repair, refurbishment, and similar events.
    """
    description = models.TextField(max_length=300)
    maintenance_plan = models.ForeignKey(Document, on_delete=models.RESTRICT)
    # Modifications fields
    affected_functionality = models.CharField(max_length=200, blank=True)
    software_or_hardware = models.BooleanField(choices={True: "Software", False: "Hardware"})

    # Repair (i.e. corrective maintenance) fields
    root_cause = models.TextField(max_length=300, blank=True, help_text="For repair only. Specify the root cause of failure.")

    def clean(self):
        if self.type == 'maintenance' and not self.maintenance_plan:
            raise ValidationError("Maintenance plan must be attached for maintenance services.")
    
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

class DisassemblyEvent(LifeCycleEvent):
    """Describes detachment of components from a ProductItem.
    NOTE: self.product is the *input* being disassembled.
    """
    def save(self, *args, **kwargs):
        for component in self.product.disassemble():
            ItemExchange.objects.create(item=component, event=self, amount=-1)
        super().save(*args, **kwargs)


class ItemExchange(models.Model):
    """Describes where individual product/component items are used (positive)
    or produced (negative values).
    Can be used for component replacement, disassembly, and closing a loop.
    """
    item = models.ForeignKey(ProductItem, on_delete=models.CASCADE)
    event = models.ForeignKey(LifeCycleEvent, on_delete=models.CASCADE, related_name='item_exchanges')
    amount = models.SmallIntegerField(help_text="Inputs are positive, outputs are negative.")

    def clean(self):
        super().clean()
        allowed_events = (
            list(LifeCycleEvent.EVENT_TYPES['Maintenance'].keys()) + 
            list(LifeCycleEvent.EVENT_TYPES['Closing the loop'].keys()) + 
            ['disassembly']
        )
        if self.event.type not in allowed_events:
            raise ValidationError("This life cycle event cannot exchange items.")
    
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)
    
    def __str__(self):
        arrow = '<-' if self.amount < 0 else '->'
        return f"{abs(self.amount)} {self.item} {arrow} {self.event}"


## Sustainability evaluation

class IndicatorSet(models.Model):
    """A methodology or group of related impact indicators (e.g. EF3.0)"""
    name = models.CharField(max_length=50)
    start_date = models.DateField("Release date")
    end_date = models.DateField("Phase-out date", blank=True, null=True)

    def __str__(self):
        return self.name

class ImpactCategory(models.Model):
    """The type of impact that is assessed"""
    name = models.CharField(max_length=50)

    class Meta:
        verbose_name_plural = "Impact categories"

    def __str__(self):
        return self.name

class ImpactIndicator(models.Model):
    """Life Cycle Impact Assessment Method or Socio-Economic indicator"""
    method = models.CharField(max_length=50)
    description = models.CharField(max_length=200, blank=True)
    unit = models.CharField(max_length=40)
    is_environmental = models.BooleanField("Type of impact", choices={True: "Environmental", False: "Socioeconomic"}, default=True)
    indicator_set = models.ForeignKey(IndicatorSet, on_delete=models.SET_NULL, blank=True, null=True)
    impact_category = models.ForeignKey(ImpactCategory, on_delete=models.PROTECT)

    def __str__(self):
        return self.method

class SustainabilityEvaluation(models.Model):
    """
    A sustainability evaluation is defined by a scope definition,
    a functional unit (the final product of a production line), and its amount. 
    """
    GEO_CHOICES = {
        'EU': 'European Union (EU)',
        'c': 'Country-specific',
        'glo': 'Global',
        '-': 'Other',
    }
    def get_year():
        return str(datetime.date.today().year)
    
    product = models.ForeignKey(Flow, on_delete=models.CASCADE, related_name='sustainability_evaluation')
    is_environmental = models.BooleanField("Whether this is an environmental sustainability evaluation (LCA).", default=True)
    functional_amount = models.FloatField()
    system_boundaries = models.CharField(max_length=200, blank=True)
    geographical_scope = models.CharField(max_length=4, choices=GEO_CHOICES, blank=True)
    temporal_scope = models.CharField(max_length=50, default=get_year)
    impact_assessment_method = models.CharField(max_length=50, blank=True, help_text="Specify the environmental impact assessment method. E.g. EF 3.0, ReCiPe, ILCD, TRACI.")
    software_used = models.CharField(max_length=50, blank=True, help_text="Indicate the assessment software used. E.g. OpenLCA, GaBi, SimaPro, Umberto.")
    allocation_method = models.CharField(max_length=6, blank=True, choices={'mass': 'Mass-based', 'econom': 'Economic (price-based)', 'energy': 'Energy-based', 'other': 'Other'}, help_text="How are impacts allocated for co-production processes?")
    assessment_date = models.DateField(default=datetime.date.today)
    assessed_by = models.ForeignKey(Institution, blank=True, null=True, on_delete=models.PROTECT)

    @property
    def reference_flow(self):
        return self.product
    @property
    def functional_unit(self):  # literally the unit
        return self.product.model.unit
    
    def __str__(self):
        return f"Sustainability evaluation of {self.functional_amount} {self.functional_unit} {self.reference_flow}"

class SustainabilityScore(models.Model):
    """
    The indicator results for one impact category in a SustainabilityEvaluation,
    plus contribution analysis data.
    """
    impact_indicator = models.ForeignKey(ImpactIndicator, on_delete=models.CASCADE)
    evaluation = models.ForeignKey(SustainabilityEvaluation, on_delete=models.CASCADE, related_name='sustainability_score')
    impact_value = models.FloatField()  # cradle-to-gate total (unit = impact_indicator.unit)
    upstream_phase = models.FloatField(default=0, validators=FRACTION_VALIDATOR)
    manufacturing_phase = models.FloatField(default=0, validators=FRACTION_VALIDATOR)
    use_phase = models.FloatField(default=0, validators=FRACTION_VALIDATOR)
    end_of_life_phase = models.FloatField(default=0, validators=FRACTION_VALIDATOR)
    scope_1_2_3 = models.FloatField("Scope 1+2+3 CO<sub>2</sub> emission", help_text="Total greenhouse gas emissions associated with the product over its lifecycle, expressed as kg CO<sub>2</sub> equivalents.")

    def __str__(self):
        return f"{self.impact_value:.3g} {self.impact_indicator.unit} for {self.evaluation}"
    
    def clean(self):
        if self.impact_indicator.is_environmental != self.evaluation.is_environmental:
            is_env = '' if self.evaluation.is_environmental else 'not'
            raise ValidationError(f"Wrong indicator selected. The indicator must {is_env} be an environmental indicator for this evaluation.")
    
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


## Circularity indicators

class CircularityEvaluation(models.Model):
    """A circularity evaluation of a certain product model/batch."""
    product = models.ForeignKey(Flow, on_delete=models.CASCADE, related_name='circularity_evaluation')
    assessment_date = models.DateField(default=datetime.date.today, help_text="When the assessment was made or updated.")
    assessed_by = models.ForeignKey(Institution, blank=True, null=True, on_delete=models.PROTECT)
    report = models.ForeignKey(Document, blank=True, null=True, on_delete=models.SET_NULL, related_name='circularity_eval', help_text="Report describing the circularity assessment, and manual for monitoring and updating the circularity metrics.")

class CircularityIndicator(models.Model):
    """
    An indicator for measuring circularity performance,
    including description and unit.
    """
    id = models.CharField(max_length=6, primary_key=True)
    name = models.CharField(max_length=50)
    description = models.TextField(max_length=300, blank=True)
    is_static = models.BooleanField(choices={True: "Static", False: "Dynamic"},
                                    default=True)
    unit = models.CharField(max_length=20)

    def __str__(self):
        return self.name

class CircularityScore(models.Model):
    evaluation = models.ForeignKey(CircularityEvaluation, on_delete=models.CASCADE)
    indicator = models.ForeignKey(CircularityIndicator, on_delete=models.CASCADE)
    value = models.FloatField()
    uncertainty = models.CharField(max_length=100, blank=True)
    comment = models.TextField(max_length=200, blank=True)

    def clean(self):
        if '%' in self.indicator.unit and (self.value<0 or self.value>1):
            raise ValidationError(f"Value must be between 0 and 1 for fraction indicator '{self.indicator}'.")
    
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.indicator.name}: {self.value}"

# Alternative interpretation & implementation
class CircularityTracker(CircularityScore):
    name = models.CharField(max_length=50, help_text="The type of traceability system or device in the product")
    description = models.TextField(max_length=200, blank=True, help_text="A short description of the device or system")
    functionality = models.TextField(max_length=200, blank=True, help_text="A short description of the intended functionality")

    def __init__(self, *args, **kwargs):
        # Change verbose name and help text of 'value' field
        quantity = self._meta.get_field('value')
        quantity.verbose_name = 'Quantity'
        quantity.help_text = "Number of such devices or systems in the product"
        super().__init__(*args, **kwargs)


## DPP publication
def default_access_link_base() -> str:
    """Base URL of published DPPs on this site: settings.SITE_URL and the path
    of the full DPP view without its registration number"""
    placeholder = UUID(int=0)
    path = reverse("dpp:dpp_full", kwargs={"pk": placeholder}).removesuffix(f"{placeholder}/")
    return settings.SITE_URL + path


class Publisher(models.Model):
    # Internal (non-editable) fields
    production_line = models.OneToOneField(ProductionLine, on_delete=models.CASCADE, editable=False)
    status = models.PositiveSmallIntegerField(default=0, help_text="Highest successfully completed step (1-5)", editable=False)
    last_run = models.DateTimeField(auto_now=True, editable=False)
    error_message = models.TextField(max_length=200, blank=True, editable=False)

    # Metadata info - to be conveyed to Metadata object
    amount = models.PositiveSmallIntegerField(help_text="How many items need a DPP.")
    registration_numbers = models.CharField(max_length=500, blank=True, help_text="Range of numbers (comma-separated)")
    gtin = models.CharField(max_length=13, verbose_name='GTIN', help_text="Global Trade Item Number (or EAN)")
    issuer = models.ForeignKey(Organization, on_delete=models.PROTECT)
    reo = models.ForeignKey(Company, on_delete=models.PROTECT, verbose_name='Responsible economic operator', related_name='responsible_for', help_text="The entity bearing legal responsibility for the DPP and the product.")
    version = models.CharField(max_length=10, default='1.0')
    language = models.CharField(max_length=20, default='EN', help_text="Language used in descriptions")
    # Data access & governance
    access_link_base = models.URLField(max_length=200, blank=True, default=default_access_link_base, help_text="Base URL to DPP record. The registration number is appended.")
    access_policy = models.URLField(max_length=200, blank=True, help_text="URL to data access terms and conditions.")
    access_log_enabled = models.BooleanField(default=True)
    verification_type = models.SmallIntegerField(choices={0: 'None', 1: 'Digital signature', 2: 'Third party', 3: 'Blockchain'}, default=0)
    credential_format = models.CharField(max_length=50, choices={'json_ld': 'JSON-LD', 'verifialble':'Verifiable credential', 'xml': 'XML', 'other': 'Other'})
    storage_location = models.SmallIntegerField(choices={0: 'Undeclared', 1: 'On-premise server', 2: 'Commercial cloud server', 3: 'Centralized certified server', 4: 'Decentralized storage'}, default=0)
    audit_trail_mechanism = models.SmallIntegerField(choices={0: 'None', 1: 'Log files', 2: 'Immutable ledger'}, default=0)
    update_interval = models.CharField(max_length=2, choices={'-': 'never', 'W': 'weekly', 'M': 'monthly', 'Q': 'quarterly', 'A': 'annually', 'E': 'event_driven'}, default='-')
    
    STEP_NAMES = {
        0: "Not started",
        1: "Check completeness",
        2: "Aggregate manufacturing process",
        3: "Compute concentrations and components",
        4: "Create transport table",
        5: "Do Life Cycle Assessment",
    }

    def check_details(self, final_product: Flow):
        message = ""
        if not hasattr(final_product, "details"):
            message += "Warning: DPP details missing. "
        if not hasattr(final_product, "properties"):
            message += "Warning: Product Properties missing. "
        if self.registration_numbers:
            if len(self.registration_numbers.split(',')) < self.amount:
                message += "Warning: Insufficient registration numbers."

        return message

    def get_issues(self):
        """List the problems that stop the DPP calculation, each with fix links.

        Returns:
            list[dict]: One dict per problem, with keys 'message' (str) and
            'fixes' (list of (label, url) tuples). An empty list means no problems.
        """
        from . import lca  # Import here to avoid circular imports
        pl = self.production_line
        fp = pl.final_product
        back = reverse('dpp:publisher_detail', args=[self.pk])

        def link(name, **params):
            return f"{reverse(f'dpp:{name}')}?{urlencode({**params, 'next': back})}"

        issues = []
        processes = pl.bop.all()
        if not processes.filter(functional_flow=fp).exists():
            if not processes.exists():
                message = (f"The production line '{pl}' has no processes. "
                           f"Add the process that makes '{fp}'.")
            else:
                message = (f"No process in '{pl}' has '{fp}' as its main output. "
                           f"Add that process, or set '{fp}' as the main output of the last process.")
            issues.append({'message': message, 'fixes': [
                ("Add the final process", link('process_add', production_line=pl.pk, functional_flow=fp.pk)),
                ("Open the production line", reverse('dpp:productionline_detail', args=[pl.pk])),
            ]})

        inputs = Flow.objects.filter(exchanged_by__process__in=processes).distinct()
        for flow in inputs:
            if not (hasattr(flow, 'produced_by') or hasattr(flow, 'manufacturing_info')):
                issues.append({'message': f"No process makes the input '{flow}'.", 'fixes': [
                    ("Add a process that makes it", link('process_add', production_line=pl.pk, functional_flow=flow.pk)),
                ]})

        # Inputs bought from a background process need its LCA database (step 5)
        try:
            installed = lca.installed_databases()
        except Exception:
            installed = []  # Brightway not set up: step 5 reports the problem itself
        if installed:
            for background in BackgroundProcess.objects.filter(functional_flow__in=inputs).exclude(database=''):
                if background.database not in installed:
                    issues.append({'message': (
                        f"The input '{background.functional_flow}' comes from '{background.name}'. "
                        f"That process links to the LCA database '{background.database}', which is "
                        f"not installed. Link it to a process in {', '.join(installed)}."), 'fixes': [
                        ("Edit the background process", f"{reverse('dpp:backgroundprocess_update', args=[background.pk])}?{urlencode({'next': back})}"),
                    ]})

        has_inputs = ProductExchange.objects.filter(process__in=processes, direction='in').exists()
        has_emissions = EnvExchange.objects.filter(process__in=processes).exists()
        if processes.exists() and not (has_inputs or has_emissions):
            target = processes.filter(functional_flow=fp).first() or processes.first()
            issues.append({'message': (f"The processes in '{pl}' have no inputs and no emissions, "
                                       f"so the life cycle assessment (step 5) has nothing to count. "
                                       f"Add the materials, energy or emissions of '{target.name}'."), 'fixes': [
                ("Add an input", link('productexchange_add', process=target.pk, direction='in')),
                ("Add an emission", link('envexchange_add', process=target.pk, direction='out')),
            ]})

        for process in processes:
            flow = process.functional_flow
            if flow and flow.pk != fp.pk and not ProductExchange.objects.filter(
                    product=flow, process__in=processes).exists():
                issues.append({'message': f"No other process uses '{flow}', the output of '{process.name}'.", 'fixes': [
                    ("Open the process", reverse('dpp:process_detail', args=[process.pk])),
                ]})

        if not hasattr(fp, 'details'):
            issues.append({'message': f"'{fp}' has no DPP details.", 'fixes': [
                ("Add DPP details", link('dppdetails_add', product=fp.pk)),
            ]})
        if not hasattr(fp, 'properties'):
            issues.append({'message': f"'{fp}' has no product properties (weight, volume).", 'fixes': [
                ("Add product properties", link('productproperties_add', product=fp.pk)),
            ]})
        if self.registration_numbers and len(self.registration_numbers.split(',')) < self.amount:
            issues.append({'message': (f"There are fewer registration numbers than DPPs ({self.amount}). "
                                       f"Add numbers, or leave the field empty to generate them."), 'fixes': [
                ("Edit publishing details", reverse('dpp:publisher_update', args=[self.pk])),
            ]})
        return issues

    def run_from_step(self, start_step: int):
        """Do calculations needed to complete a DPP:
        - Check for missing origins and unused outputs
        - ManufacturingProcess (aggregates the ProductionLine)
        - Concentration (of Substances of Concern)
        - Component (replaceable components)
        - Transport (distances)
        - LCA calculations
        Updates status and triggers consecutive steps.
        
        Args:
            start_step (int): Step (0-5) to start
        Returns:
            bool: Whether an error was encountered or not
        """
        from . import lca  # Import here to avoid circular imports
        
        self.error_message = ""
        if self.status + 1 < start_step:
            start_step = self.status + 1
        else:
            self.status = start_step - 1
        pl = self.production_line
        
        try:
            # Step 1: Validation
            if start_step <= 1:
                input_status = pl.check_final_product() + pl.check_missing_origins()
                output_status = pl.check_unused_outputs()
                detail_status = self.check_details(pl.final_product)
                if message := input_status + output_status + detail_status:
                    raise AssertionError(message)
                else:
                    self.status = 1
                    self.save()
            
            # Step 2: Aggregate
            if start_step <= 2:
                mp = pl.aggregate_production()
                self.status = 2
                self.save()
            
            # Step 3: Concentrations and components
            if start_step <= 3:
                dpp_product = pl.final_product.model
                dpp_product.add_concentrations()
                dpp_product.add_components()
                self.status = 3
                self.save()
            
            # Step 4: Transport
            if start_step <= 4:
                pl.create_transport()
                self.status = 4
                self.save()
            
            # Step 5: LCA. Skipped if a complete LCA was made today
            # (e.g. by the decision support tool) and the user did not ask
            # to start at this step.
            if start_step < 5 and lca.has_recent_lca(pl.final_product):
                pass
            elif start_step <= 5:
                result = lca.create_supply_chain_lca(pl.final_product)
                self.status = 5
                self.save()
        
        except Exception as e:
            # AssertionError carries our own readable message. For other errors,
            # add the type, so that a bare "25" reads as "KeyError: 25".
            readable = isinstance(e, (AssertionError, lca.DppDataError))
            detail = str(e) if readable else f"{type(e).__name__}: {e}"
            self.error_message = f"Error at step {self.status + 1}: {detail}"
        finally:
            self.last_run = datetime.datetime.now()
            self.save()
        return bool(self.error_message)
    
    def show_status(self):
        """Get human-readable status."""
        return self.STEP_NAMES.get(self.status, "Unknown")
    
    def can_publish(self):
        """Check if all steps completed successfully."""
        return self.status == 5 and not self.error_message
    
    def get_registration_nrs(self):
        """Unpack self.registiration_numbers or generate UUIDs"""
        if self.registration_numbers:
            return [nr.strip() for nr in self.registration_numbers.split(',')]
        else:
            return [str(uuid4()) for i in range(self.amount)]
    
    @staticmethod
    def _next_serial_index(prefix):
        """Return the first index after all serial numbers "<prefix><index>".

        Serial numbers are never used again. Product items stay when their
        DPPs are deleted, and a serial number identifies one physical item.
        """
        indexes = [
            int(serial[len(prefix):])
            for serial in ProductItem.objects.filter(
                serial_number__startswith=prefix
            ).values_list("serial_number", flat=True)
            if serial[len(prefix):].isdigit()
        ]
        return max(indexes, default=-1) + 1

    def create_dpps(self):
        """Create self.amount number of ProductItem and Metadata objects
        """
        if not self.can_publish():
            logger.error("Please solve all issues before publishing.")
            return
        
        # Create ProductBatch if needed
        flow = self.production_line.final_product
        if hasattr(flow, 'productmodel'):
            batch = ProductBatch.objects.create(
                batch_number=1, model=flow.model, GTIN=self.gtin
            )
        else:
            batch = flow.productbatch
        
        numbers = self.get_registration_nrs()
        with transaction.atomic():
            prefix = f"{batch.model.id}-{batch.batch_number}-"
            start = self._next_serial_index(prefix)
            for i, reg_nr in enumerate(numbers, start=start):
                item = ProductItem.objects.create(
                    product_batch=batch,
                    serial_number=f"{prefix}{i}",
                )
                metadata = Metadata.objects.create(
                    product_item=item,
                    registration_number=reg_nr,
                    issuer=self.issuer,
                    reo=self.reo,
                    version=self.version,
                    language=self.language,
                    # Data access & governance
                    access_link=(self.access_link_base or default_access_link_base()) + reg_nr,
                    access_policy=self.access_policy,
                    access_log_enabled=self.access_log_enabled,
                    verification_type=self.verification_type,
                    credential_format=self.credential_format,
                    storage_location=self.storage_location,
                    audit_trail_mechanism=self.audit_trail_mechanism,
                    update_interval=self.update_interval,
                )
