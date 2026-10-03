from django.urls import path

from . import views

app_name = "payments"

urlpatterns = [
    path("api/payments/initiate/", views.initiate_payment_view, name="initiate"),
    path("api/payments/<int:payment_id>/status/", views.payment_status_view, name="status"),
    path("api/mpesa/callback/<str:secret>/", views.mpesa_callback_view, name="mpesa-callback"),
]