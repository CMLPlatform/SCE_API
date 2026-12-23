"""URLs of the UI-driven DSS workflow (namespace dss_ui), see ui_views.py."""
from django.urls import path

from . import ui_views as v

app_name = "dss_ui"

urlpatterns = [
    path("", v.WelcomeView.as_view(), name="welcome"),
    # PD 1
    path("pd/experiments/", v.ExperimentSelectView.as_view(), name="pd_select"),
    path("<uuid:token>/experiments/", v.ExperimentSelectView.as_view(), name="pd_edit"),
    # KAM 1a and 1
    path("kam/stations/", v.StationListView.as_view(), name="stations"),
    path("kam/stations/new/", v.StationCreateView.as_view(), name="station_create"),
    path("kam/stations/<int:pk>/duplicate/", v.StationDuplicateView.as_view(), name="station_duplicate"),
    path("kam/stations/<int:pk>/edit/", v.StationEditView.as_view(), name="station_edit"),
    path("kam/stations/<int:pk>/delete/", v.StationDeleteView.as_view(), name="station_delete"),
    path("kam/setups/", v.SetupBuilderView.as_view(), name="kam_setups"),
    path("<uuid:token>/setups/", v.SetupBuilderView.as_view(), name="kam_edit"),
    # Steps 2-4
    path("<uuid:token>/criteria/", v.CriteriaSelectView.as_view(), name="criteria"),
    path("<uuid:token>/calculate/", v.CalculateView.as_view(), name="calculate"),
    path("<uuid:token>/status/", v.CalculationStatusView.as_view(), name="status"),
    path("<uuid:token>/matrix/", v.PerformanceMatrixView.as_view(), name="matrix"),
    path("<uuid:token>/mcda-settings/<int:part>/", v.McdaSettings.as_view(), name="set-mcda"),
    # Step 5 uses the results view (dss/urls.py)
    path("<uuid:token>/recommend/<int:pk>/", v.RecommendView.as_view(), name="recommend"),
    # KAM 6
    path("<uuid:token>/dpp/<int:pk>/", v.DppMetadataView.as_view(), name="dpp"),
]
