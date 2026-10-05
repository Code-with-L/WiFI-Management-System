from django.contrib import admin
from django.urls import include, path

from core import health

urlpatterns = [
    path("admin/", admin.site.urls),
    path("dashboard/", include("dashboard.urls")),
    # Staff invoicing screens. Every view checks its own group permission.
    path("billing/", include("billing.urls")),
    # Health, for the update tooling, the container healthcheck and 2am phone
    # checks. Unauthenticated on purpose (a load balancer cannot log in) and
    # deliberately free of secrets: component names and booleans only.
    path("healthz", health.healthz, name="healthz"),
    path("readyz", health.readyz, name="readyz"),
    # The customer portal is the site root; the public payment API sits under
    # /api/ and does not collide with it.
    path("", include("portal.urls")),
    path("", include("payments.urls")),
]