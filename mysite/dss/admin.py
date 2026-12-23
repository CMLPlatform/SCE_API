from django.contrib import admin

from .models import (
    CritGroup, Criterion, DecisionMatrix, DppDefaults, Experiment, McdaDefaults,
    McdaSession, ResultPlot, Results, WeldingSetup, WeldStation,
)


@admin.register(Experiment)
class ExperimentAdmin(admin.ModelAdmin):
    list_display = ["experiment_id", "country", "laser_power_kw", "weld_speed", "weld_length", "recommended"]
    list_filter = ["recommended", "country"]
    search_fields = ["experiment_id"]


@admin.register(WeldStation)
class WeldStationAdmin(admin.ModelAdmin):
    list_display = ["__str__", "country", "operator", "max_power_kw", "welding_station_power_kw", "n_operators"]
    list_filter = ["country"]
    search_fields = ["name"]


@admin.register(WeldingSetup)
class WeldingSetupAdmin(admin.ModelAdmin):
    list_display = ["__str__", "experiment", "station", "cycle_time", "scrap_rate", "created_at"]
    list_select_related = ["experiment", "station"]
    list_filter = ["station"]


class DecisionMatrixInline(admin.TabularInline):
    model = DecisionMatrix
    extra = 0
    fields = ["name", "experiment", "setup", "production_line"]
    show_change_link = True


class CritGroupInline(admin.TabularInline):
    model = CritGroup
    extra = 0
    show_change_link = True


@admin.register(McdaSession)
class McdaSessionAdmin(admin.ModelAdmin):
    list_display = ["pk", "token", "user", "role", "status", "method", "created_at"]
    list_filter = ["status", "role", "method"]
    search_fields = ["token", "user__username"]
    readonly_fields = ["token", "created_at"]
    inlines = [DecisionMatrixInline, CritGroupInline]


@admin.register(DecisionMatrix)
class DecisionMatrixAdmin(admin.ModelAdmin):
    list_display = ["name", "session", "experiment", "setup", "production_line"]
    search_fields = ["name"]


@admin.register(CritGroup)
class CritGroupAdmin(admin.ModelAdmin):
    list_display = ["name", "session", "weight"]
    search_fields = ["name"]


@admin.register(Criterion)
class CriterionAdmin(admin.ModelAdmin):
    list_display = ["name", "session", "group", "source", "direction", "weight", "unit", "used"]
    list_filter = ["source", "used", "mandatory"]
    search_fields = ["name", "key"]


class ResultPlotInline(admin.TabularInline):
    model = ResultPlot
    extra = 0
    fields = ["name"]
    show_change_link = True


@admin.register(Results)
class ResultsAdmin(admin.ModelAdmin):
    list_display = ["title", "session", "computed_at"]
    search_fields = ["title"]
    inlines = [ResultPlotInline]


@admin.register(ResultPlot)
class ResultPlotAdmin(admin.ModelAdmin):
    list_display = ["name", "results"]
    search_fields = ["name"]


@admin.register(DppDefaults)
class DppDefaultsAdmin(admin.ModelAdmin):
    list_display = ["user", "issuer", "reo", "version", "language"]


@admin.register(McdaDefaults)
class McdaDefaultsAdmin(admin.ModelAdmin):
    list_display = ["user", "updated_at"]
