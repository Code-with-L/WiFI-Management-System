from django.urls import path

from . import views

app_name = "billing"

urlpatterns = [
    path("", views.invoice_list, name="invoice-list"),
    path("new/", views.invoice_create, name="invoice-create"),
    path("reports/", views.report, name="report"),
    path("products/", views.product_list, name="product-list"),
    path("invoice/<int:pk>/", views.invoice_detail, name="invoice-detail"),
    path("invoice/<int:pk>/edit/", views.invoice_edit, name="invoice-edit"),
    path("invoice/<int:pk>/issue/", views.invoice_issue, name="invoice-issue"),
    path("invoice/<int:pk>/pay/", views.invoice_pay, name="invoice-pay"),
    path("invoice/<int:pk>/void/", views.invoice_void, name="invoice-void"),
    path("invoice/<int:pk>/delete/", views.invoice_delete, name="invoice-delete"),
    path("invoice/<int:pk>/print/", views.invoice_print, name="invoice-print"),
]