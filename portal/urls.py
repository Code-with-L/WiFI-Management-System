from django.urls import path

from . import views

app_name = "portal"

urlpatterns = [
    # Home: the package list.
    path("", views.packages, name="packages"),
    # Purchase flow. The in-flight payment is held in the session, so no
    # payment id or token is ever part of a URL.
    path("buy/<int:package_id>/", views.buy, name="buy"),
    path("buy/<int:package_id>/pay/", views.start_payment, name="start-payment"),
    path("pay/", views.pay, name="pay"),
    path("pay/status/", views.pay_status, name="pay-status"),
    # Sign in with phone + voucher code.
    path("sign-in/", views.login, name="login"),
    path("sign-out/", views.logout, name="logout"),
    path("account/", views.account, name="account"),
    path("account/payments/", views.payment_history, name="payment-history"),
    # Codes bought elsewhere.
    path("redeem/", views.redeem, name="redeem"),
    path("recover/", views.recover, name="recover"),
    path("recover/reveal/", views.reveal_code, name="reveal-code"),
]