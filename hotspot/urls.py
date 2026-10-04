from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("dashboard/", include("dashboard.urls")),
    # Staff invoicing screens. Every view checks its own group permission.
    path("billing/", include("billing.urls")),
    # The customer portal is the site root; the public payment API sits under
    # /api/ and does not collide with it.
    path("", include("portal.urls")),
    path("", include("payments.urls")),
]