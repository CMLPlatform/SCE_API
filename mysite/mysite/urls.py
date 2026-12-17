"""
URL configuration for mysite project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.views.generic import TemplateView
from drf_spectacular.views import SpectacularAPIView, SpectacularRedocView, SpectacularSwaggerView

urlpatterns = [
    path('', TemplateView.as_view(template_name="landing.html"), name='landing'),  # Public landing page
    path('admin/', admin.site.urls),
    path('api/', include("api.urls")),  # API endpoints for DPP models
    path('dpp/', include("dpp.urls")),  # Frontend for DPP creation
    path('dss/app/', include("dss.ui_urls")),  # Decision support user interface
    path('dss/', include("dss.urls")),  # API for decision support
    path("accounts/", include("accounts.urls")),            # User registration
    path("accounts/", include("django.contrib.auth.urls")), # User login
    path("schema/", SpectacularAPIView.as_view(), name="schema"),  # OpenAPI schema (YAML/JSON)
    path("schema/swagger/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    path("schema/redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
]
