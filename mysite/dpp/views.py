import uuid

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Exists, OuterRef
from django.forms import ModelChoiceField, ModelMultipleChoiceField
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.generic import View, ListView, CreateView, UpdateView, DeleteView, DetailView
from .models import (
    Institution, Company, Importer, ServiceOperator, Metadata, Facility,
    Document, Material, HazardousMaterial,
    Flow, ProductModel, ProductBatch, ProductItem, SecondaryProduct, 
    Emission, Composition, Concentration, Component, DppDetails, ProductProperties,
    Activity, ManufacturingProcess, ProductionLine, Process, BackgroundProcess, 
    Exchange, ProductExchange, EnvExchange, Transport, ItemExchange,
    LifeCycleEvent, InspectionEvent, MaintenanceEvent, DisassemblyEvent,
    ImpactCategory, SustainabilityEvaluation, SustainabilityScore,
    CircularityEvaluation, CircularityIndicator,
    CircularityScore, CircularityTracker, Publisher
)
from .forms import get_model_form_plus
from .permissions import filter_owned, limit_form_choices
from . import utils


def home(request):
    """Welcome page """
    if request.user.is_authenticated:
        latest_lines = ProductionLine.objects.filter(created_by=request.user).order_by("-modified_at")[:5]
    else:  # Don't show other users' production lines
        latest_lines = ProductionLine.objects.none()
    context = {'latest_lines': latest_lines}
    return render(request, "dpp/welcome.html", context)

class OwnedQuerysetMixin(LoginRequiredMixin):
    """Require login, and only show objects the user may access
    (see dpp.permissions). Others get a 404."""
    def get_queryset(self):
        return filter_owned(super().get_queryset(), self.request.user)

class OwnedFormMixin:
    """Hide other users' production lines and processes in dropdowns,
    so they cannot be selected (form validation rejects them)."""
    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        return limit_form_choices(form, self.request.user)

class AdminTemplateMixin:
    """Base class that prepares admin-like context."""
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        model = self.model
        opts = model._meta

        context.update({
            "opts": opts,
            "app_label": opts.app_label,
            "model_name": opts.model_name,
            "verbose_name": opts.verbose_name,
            "name_plural": opts.verbose_name_plural,
            "media": self.get_form().media if hasattr(self, "get_form") else "",
        })
        return context

class FormCardMixin:
    """Show a view inside the form card (an on-screen dialog) when the URL has _card=1.

    The page script (sce.js) loads the view with _card=1. The view then sends
    only the form, without the page layout. After a valid save it sends JSON
    {"pk": ..., "name": ...}, and the script returns the user to their page.
    """
    card_template_name = "dpp/partials/form_card.html"

    def dispatch(self, request, *args, **kwargs):
        self.in_card = request.GET.get('_card') == '1'
        return super().dispatch(request, *args, **kwargs)

    def get_template_names(self):
        if self.in_card:
            return [self.card_template_name]
        return super().get_template_names()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['in_card'] = self.in_card
        return context

    def form_valid(self, form):
        response = super().form_valid(form)
        if self.in_card:
            return JsonResponse({'pk': str(self.object.pk), 'name': str(self.object)})
        return response


class PreFillFormMixin(FormCardMixin):
    """
    Mixin that pre-fills form fields from URL query parameters.
    Any query parameter matching a field name will be used as initial value.
    Also shows the form in the form card (see FormCardMixin), and defines success_url.
    """
    def get_initial(self):
        initial = super().get_initial()
        form_class = self.get_form_class()
        for field_name, value in self.request.GET.items():
            if field_name in form_class.base_fields:
                field = form_class.base_fields[field_name]
                # Convert to PK for relation fields
                if isinstance(field, (ModelChoiceField, ModelMultipleChoiceField)):
                    initial[field_name] = int(value)
                else:
                    initial[field_name] = value
        return initial

    def get_success_url(self):
        # Go back to the page that sent the user here (for example a fix link)
        next_url = self.request.GET.get('next')
        if next_url and url_has_allowed_host_and_scheme(
                next_url, allowed_hosts={self.request.get_host()},
                require_https=self.request.is_secure()):
            return next_url
        return reverse(
            f"{self.model._meta.app_label}:{self.model._meta.model_name}_list"
        )
    
def make_crud_views(model):
    app_label = model._meta.app_label

    class List(OwnedQuerysetMixin, AdminTemplateMixin, ListView):
        model = model
        paginate_by = 40
        template_name = "dpp/generic_list.html"

    class Detail(OwnedQuerysetMixin, AdminTemplateMixin, DetailView):
        model = model
        template_name = "dpp/generic_detail.html"

    class Create(OwnedQuerysetMixin, OwnedFormMixin, AdminTemplateMixin, PreFillFormMixin, CreateView):
        model = model
        fields = "__all__"
        template_name = "dpp/generic_form.html"
    
        def get_form_class(self):
            return get_model_form_plus(self.model)

        def form_valid(self, form):
            # Auto-fill the 'created_by' field with the current user
            for field in model._meta.get_fields():
                if field.name == 'created_by':
                    form.instance.created_by = self.request.user
            return super().form_valid(form)

    class Update(OwnedQuerysetMixin, OwnedFormMixin, AdminTemplateMixin, PreFillFormMixin, UpdateView):
        model = model
        fields = "__all__"
        template_name = "dpp/generic_form.html"

        def get_form_class(self):
            return get_model_form_plus(self.model)
        
    class Delete(OwnedQuerysetMixin, AdminTemplateMixin, DeleteView):
        model = model
        success_url = reverse_lazy(f"{app_label}:{model.__name__.lower()}_list")
        template_name = "dpp/confirm_delete.html"

    # Assign nice names
    List.__name__ = f"{model.__name__}ListView"
    Detail.__name__ = f"{model.__name__}DetailView"
    Create.__name__ = f"{model.__name__}CreateView"
    Update.__name__ = f"{model.__name__}UpdateView"
    Delete.__name__ = f"{model.__name__}DeleteView"

    # Wrap in a dictionary
    views_dict = {
        f"{model.__name__}List": List, 
        f"{model.__name__}Detail": Detail,
        f"{model.__name__}Create": Create,
        f"{model.__name__}Update": Update,
        f"{model.__name__}Delete": Delete,
    }
    return views_dict

# Generate all views automatically
views = {}
for model in [
    Institution, Company, Importer, ServiceOperator, Metadata, Facility,
    Document, Material, HazardousMaterial, Emission,
    Flow, ProductModel, ProductBatch, SecondaryProduct, Composition,
    ProductItem, DppDetails, ProductProperties,
    Activity, ProductionLine, ManufacturingProcess, BackgroundProcess, Process,
    Exchange, ProductExchange, EnvExchange, Transport, ItemExchange,
    LifeCycleEvent, InspectionEvent, MaintenanceEvent, DisassemblyEvent,
    ImpactCategory, SustainabilityEvaluation, SustainabilityScore,
    CircularityEvaluation, CircularityIndicator,
    CircularityScore, CircularityTracker, Publisher,
]:
    views.update(make_crud_views(model))

# Make them importable
globals().update(views)


# Published DPPs: the list groups the DPPs by product batch (see
# metadata_list.html), and the user can delete many DPPs at once.
DPP_ORDER = (
    "product_item__product_batch__model__name",
    "product_item__product_batch__batch_number",
    "product_item__product_batch__pk",
    "product_item__pk",
)
DPP_RELATED = ("product_item__product_batch__model", "issuer", "reo")


class MetadataList(views["MetadataList"]):
    """Published DPPs, grouped by product batch. Replaces the generated list."""
    template_name = "dpp/metadata_list.html"
    paginate_by = None  # A page break would split a batch

    def get_queryset(self):
        return super().get_queryset().select_related(*DPP_RELATED).order_by(*DPP_ORDER)


class MetadataBulkDeleteView(LoginRequiredMixin, View):
    """Delete the selected DPPs (POST field "pk", one per DPP).

    The first POST shows a confirmation page. The POST from that page
    (with confirm=1) deletes the DPPs. Users can only delete their own
    DPPs (see dpp.permissions): other registration numbers are ignored.
    """
    http_method_names = ["post"]
    template_name = "dpp/metadata_confirm_bulk_delete.html"

    def post(self, request):
        pks = []
        for value in request.POST.getlist("pk"):
            try:
                pks.append(uuid.UUID(value))
            except ValueError:
                continue
        dpps = filter_owned(Metadata.objects.filter(pk__in=pks), request.user)
        if not dpps.exists():
            messages.warning(request, "Select one or more DPPs to delete.")
            return redirect("dpp:metadata_list")

        if request.POST.get("confirm") != "1":
            dpps = dpps.select_related(*DPP_RELATED).order_by(*DPP_ORDER)
            return render(request, self.template_name, {"dpps": dpps})

        count = dpps.count()
        dpps.delete()
        messages.success(request, f"{count} DPP{'s' if count != 1 else ''} deleted.")
        return redirect("dpp:metadata_list")


def create_flowchart(processes):
    """
    Build a Mermaid script for generating a flowchart of processes.

    The output string looks like:
        p1{{Electricity}}:::input --> a1
        a2(Steel mill):::outside -->|steel sheet| a1
        a2 -->e1((CO2)):::env
    outputs: final outputs, not used in `processes`
    suppliers: all production lines supplying input to `processes`
    background: all background processes supplying input to `processes`
    inputs: all products used by `processes` (or waste going out), but not produced anywhere
    """
    outputs = Flow.objects.filter(
        produced_by__in=processes
        ).exclude(exchanged_by__process__in=processes
    ).distinct()
    inputs = Flow.objects.filter(
        exchanged_by__process__in=processes
    ).distinct()
    exchanges = ProductExchange.objects.filter(product__produced_by__in=processes).filter(process__in=processes)
    suppliers = ManufacturingProcess.objects.filter(functional_flow__in=inputs)
    inputs = inputs.exclude(manufacturing_info__in=suppliers).exclude(exchanged_by__in=exchanges)

    # Build Mermaid string
    lines = ["flowchart LR"]
    lines.append("    classDef process fill:aquamarine,stroke:teal,stroke-width:3px")
    lines.append("    classDef product fill:#4CAF50,color:white,stroke:green,stroke-width:3px")
    lines.append("    classDef input   fill:#2196F3,color:white,stroke:#1565c0,stroke-width:3px")
    lines.append("    classDef env     fill:#f44336,color:white,stroke:#c62828,stroke-width:3px")
    lines.append("    classDef outside fill:#9c27b0,color:white,stroke:#6a1b9a,stroke-width:3px")
    lines.append("")
    lines.append('    subgraph pl["`**Production line**`"]')

    # Print the core processes
    for proc in processes:
        lines.append(f"        a{proc.id}({proc.name}):::process")

    lines.append("    end")
    lines.append("    style pl #ffffde,stroke-width:3px,stroke-dasharray: 5 5")

    # Add unlinked products and emissions
    for prod in outputs:
        proc = prod.produced_by
        lines.append("    a%d --> ff%d{{%s}}:::product" % (proc.id, prod.id, prod))

    for exch in ProductExchange.objects.filter(product__in=inputs, process__in=processes):
        prod, proc = exch.product, exch.process
        if exch.direction == 'in':
            lines.append('    p%d{{"%s"}}:::input -->a%d' % (prod.id, prod, proc.id))
        else:
            lines.append('    a%d -->p%d{{"%s"}}:::input' % (proc.id, prod.id, prod))
    for exch in EnvExchange.objects.filter(process__in=processes):
        if exch.direction == 'in':
            lines.append('    e%d(("%s")):::env -->a%d' % (exch.id, exch.substance.name, exch.process.id))
        else:
            lines.append('    a%d --> e%d(("%s")):::env' % (exch.process.id, exch.id, exch.substance.name))
    # Add background processes
    for supp in suppliers:
        prod = supp.functional_flow
        # Only exchanges with this line's processes: not the aggregated copy
        # made when publishing, nor other production lines using the same product.
        for exch in ProductExchange.objects.filter(product=prod, process__in=processes):
            if exch.direction == 'in':
                lines.append(
                    f"    a{supp.id}({prod}):::outside --> a{exch.process.id}"
                    # f"    a{supp.id}({supp.facility.operator}):::outside -->"
                    # f"|{prod}| a{exch.process.id}"
                )
            else:
                lines.append(
                    f"    a{exch.process.id} --> a{supp.id}({prod}):::outside"
                )
    # Internal exchanges
    for exch in exchanges:
        orig = exch.product.produced_by
        dest = exch.process
        lines.append("    a%d -->|%s| a%d" % (orig.id, exch.product, dest.id))

    return "\n".join(lines)

class ProductionLineDetailView(OwnedQuerysetMixin, DetailView):
    model = ProductionLine
    template_name = 'dpp/productionline_detail.html' #'dpp/graph_test.html' #
    # context_object_name = 'production_line'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['opts'] = self.model._meta
        # Add associated processes to the context
        context['processes'] = Process.objects.filter(
            production_line=self.object
        ).order_by('id')
        context['transport_list'] = self.object.transport.all()
        # Check for warnings
        context['warnings'] = self.object.check_unused_outputs()
        # Add Mermaid flowchart
        mermaid_code = create_flowchart(context['processes'])
        context["mermaid_code"] = mermaid_code
        # Find Publisher (if available)
        try:
            context['publisher'] = self.object.publisher
        except Publisher.DoesNotExist:
            context['publisher'] = None
        return context
    
    def post(self, request, *args, **kwargs):
        if request.POST.get('action') == 'create_publisher':
            # Get or create Publisher
            pl = self.get_object()
            publisher, created = Publisher.objects.get_or_create(
                production_line=pl,
                amount=100,
                gtin="please enter",  #FIXME: must be specified
                issuer=pl.facility.operator,
                reo=pl.facility.operator,
                credential_format='other',
            )
            # Redirect to Publisher detail view
            return redirect('dpp:publisher_detail', pk=publisher.pk)
        
        return super().post(request, *args, **kwargs)

class ProcessDetailView(OwnedQuerysetMixin, AdminTemplateMixin, DetailView):
    model = Process
    template_name = 'dpp/process_detail.html'
    FLOW_ICONS = {
        'prod':  '🧩',    # Component of the product
        'cons':  '🧃',    # Consumable
        'ener':  '🔥',    # Electricity or heat ⚡
        'util':  '⚙️',    # Utility or equipment
        'serv':  '🧑‍🔧',    # Service
        'pack':  '📦',    # Packaging
        'react': '⚗️',    # Reactant 🧪
        'waste': '🗑️',    # Waste
        'texts': ProductExchange.FLOW_TYPES,
    }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['process'] = self.object
        # Add associated inputs and outputs to the context
        context['inputs'] = ProductExchange.objects.filter(
            process=self.object, direction='in'
        )
        context['outputs'] = ProductExchange.objects.filter(
            process=self.object).exclude(direction='in'
        )
        context['emissions'] = EnvExchange.objects.filter(
            process=self.object
        )
        context['flow_icons'] = self.FLOW_ICONS
        return context

class ProductModelDetailView(OwnedQuerysetMixin, AdminTemplateMixin, DetailView):
    """Detail page of any Flow: a ProductModel or a ProductBatch.
    Links come from Flow fields (final_product, functional_flow),
    so the pk can belong to either subclass."""
    model = Flow
    template_name = 'dpp/product_detail.html'

    def get_object(self, queryset=None):
        flow = super().get_object(queryset)
        for child in ('productmodel', 'productbatch'):
            if hasattr(flow, child):
                flow = getattr(flow, child)
                break
        # Use the concrete class for the title and the edit/delete links
        self.model = type(flow)
        return flow

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['materials'] = self.object.get_composition()
        context['manufacturer'] = self.object.manufacturer
        context['missing_bom'] = self.object.find_missing_bom()
        if hasattr(self.object, 'produced_by'):
            context['produced_by'] = self.object.produced_by
        else:
            context['produced_by'] = None
        return context
    
    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if 'recalculate' in request.POST:
            self.object.get_composition(recalculate=True)
        return redirect('dpp:productmodel_detail', pk=self.object.pk)

class TransportSubsetView(LoginRequiredMixin, AdminTemplateMixin, ListView):
    template_name = "dpp/generic_list.html"
    model = Transport

    def get_queryset(self):
        pl = get_object_or_404(
            filter_owned(ProductionLine.objects.all(), self.request.user),
            pk=self.kwargs['productionline'],
        )
        queryset = Transport.objects.filter(production_line=pl)
        if not queryset:
            pl.create_transport()
            queryset = Transport.objects.filter(production_line=pl)
        return queryset

class FlowCreateView(LoginRequiredMixin, FormCardMixin, CreateView):
    """Lets the user choose the kind of product to create (model or batch)."""
    model = Flow
    template_name = "dpp/create_flow.html"
    card_template_name = "dpp/partials/create_flow_card.html"
    fields = []  # No user-editable fields

class PublisherUpdateView(OwnedQuerysetMixin, OwnedFormMixin, AdminTemplateMixin, PreFillFormMixin, UpdateView):
        model = Publisher
        fields = "__all__"
        template_name = "dpp/generic_form.html"

        def get_success_url(self):
            # Publisher has no list page: go back to its detail page
            return reverse("dpp:publisher_detail", kwargs={"pk": self.object.pk})

class PublisherDetailView(OwnedQuerysetMixin, AdminTemplateMixin, DetailView):
    model = Publisher
    template_name = "dpp/publisher_detail.html"
    
    def post(self, request, *args, **kwargs):
        publisher = self.get_object()
        action = request.POST.get('action')
        
        if action == 'run_all':
            failed = publisher.run_from_step(1)
            if not failed:
                messages.success(request, "All steps completed successfully!")
            else:
                messages.error(request, f"Error: {publisher.error_message}")
        
        elif action == 'rerun_step':
            step = int(request.POST.get('step'))
            failed = publisher.run_from_step(step)
            if not failed:
                messages.success(request, f"Steps {step}-5 completed successfully!")
            else:
                messages.error(request, f"Error: {publisher.error_message}")
        
        elif action == 'add_subcomponents':
            # Step 3 extra: replace one component's entry by its own components
            product = publisher.production_line.final_product.model
            entry = get_object_or_404(Component, product=product, pk=request.POST.get('component'))
            if entry.component.composed_of.exists():
                product.add_subcomponents(entry.component)
                messages.success(request, f"Subcomponents of {entry.component} added.")
            else:
                messages.warning(request, f"{entry.component} has no components of its own.")
        
        elif action == 'publish':
            publisher.create_dpps()
            messages.success(request, f"{publisher.amount} DPPs created!")
        
        return redirect('dpp:publisher_detail', pk=publisher.pk)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        publisher = self.get_object()
        
        # Build step status for template
        context['steps'] = [
            {
                'number': i,
                'name': Publisher.STEP_NAMES[i],
                'completed': i <= publisher.status,
                'can_rerun': i <= publisher.status + 1
            }
            for i in range(1, 6)
        ]
        context['issues'] = publisher.get_issues()
        # Step 3 results; these are stored on the product model, see Publisher.run_from_step
        product = publisher.production_line.final_product.model
        context['concentrations'] = Concentration.objects.filter(product=product).select_related('material')
        context['components'] = (
            Component.objects.filter(product=product)
            .select_related('component')
            .annotate(has_subcomponents=Exists(Component.objects.filter(product=OuterRef('component'))))
        )
        study = publisher.production_line.final_product.latest_environmental_evaluation
        context['transport_list'] = publisher.production_line.transport.all()
        context['lca_study'] = study
        context['lca_scores'] = SustainabilityScore.objects.filter(evaluation=study).select_related('impact_indicator')
        return context

class DppFullView(DetailView):
    """Published DPP: public by design, no login required."""
    model = Metadata
    template_name = 'dpp/dpp_full.html'

    def get_context_data(self, **kwargs):
        # serialized_data = MetadataSerializer(self.object).data
        context = {
            'opts': self.model._meta,
            # 'dpp_dict': utils.prepare_dict(serialized_data, self.model),
            'dpp_dict': utils.dpp_as_dict(self.object),
        }
        return context
