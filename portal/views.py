"""Customer-facing portal.

Design notes:
- Payment progress is polled by HTMX against `pay_status`, which reads the
  payment's `public_token` from the *session*. Neither the token nor the
  sequential payment id ever appears in a URL.
- Purchase is delegated entirely to `payments.services.initiate_payment`.
- Sign-in is phone + voucher code. There is no password, so every attempt is
  rate limited per IP and per phone.
- Voucher codes are only ever revealed to someone who has proven they own them:
  by signing in with the code, or by matching an M-Pesa receipt.
"""

from django.conf import settings
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from customers.models import Customer
from core.net import client_ip, rate_limited
from packages.models import Package
from payments.models import Payment
from payments.services import (
    DuplicatePendingPaymentError,
    PaymentValidationError,
    initiate_payment,
)

from . import context_processors, services
from .forms import BuyForm, LoginForm, RecoverForm, RedeemForm, RevealCodeForm
from .services import RedemptionError
from .translations import translate

# Session keys. Values are server-side (Redis); the browser only holds an
# opaque session id, so nothing sensitive is readable from the cookie.
SESSION_PAYMENT_TOKEN = "portal_payment_token"
SESSION_CUSTOMER_ID = "portal_customer_id"
SESSION_VOUCHER_ID = "portal_voucher_id"
SESSION_RECOVER_PHONE = "portal_recover_phone"

HISTORY_PAGE_SIZE = 10


def customer_login_required(view):
    """Redirect to the sign-in page unless a customer is in the session."""

    def _wrapped(request, *args, **kwargs):
        if request.session.get(SESSION_CUSTOMER_ID) is None:
            return redirect("portal:login")
        return view(request, *args, **kwargs)

    return _wrapped


def current_customer(request):
    """The signed-in Customer, or None.

    Re-reads the row each time so a block takes effect immediately rather than
    at next sign-in.
    """
    customer_id = request.session.get(SESSION_CUSTOMER_ID)
    if customer_id is None:
        return None
    customer = Customer.objects.filter(pk=customer_id).first()
    if customer is None or customer.is_blocked:
        # Signed in but since blocked: drop the session.
        request.session.pop(SESSION_CUSTOMER_ID, None)
        request.session.pop(SESSION_VOUCHER_ID, None)
        return None
    return customer


def _is_blocked(phone):
    return Customer.objects.filter(phone=phone, is_blocked=True).exists()


# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------
@require_GET
def packages(request):
    """Home page: every active package as a card."""
    package_list = Package.objects.filter(is_active=True)
    return render(request, "portal/packages.html", {"packages": package_list})


@require_GET
def buy(request, package_id):
    """Step 1: confirm the package and collect the paying phone number."""
    package = get_object_or_404_active(package_id)
    return _buy_page(request, package, BuyForm(package=package))


def get_object_or_404_active(package_id):
    try:
        package = Package.objects.get(pk=package_id, is_active=True)
    except (Package.DoesNotExist, ValueError):
        raise Http404("That package is not available.")
    return package


def _buy_page(request, package, form, status=200, extra=None):
    """Shared render for the buy page.

    The heading and the Pay label embed the price, so they are formatted here
    rather than in the template: that keeps the translation strings generic and
    means no inline JavaScript is needed to interpolate the amount.
    """
    language = context_processors.get_language(request)
    amount = f"KES {package.price:f}"
    context = {
        "package": package,
        "form": form,
        "page_title": translate("buy_title", language).format(package=package.name),
        "pay_label": translate("pay", language).format(amount=amount),
    }
    context.update(extra or {})
    return render(request, "portal/buy.html", context, status=status)


@require_http_methods(["GET", "POST"])
def start_payment(request, package_id):
    """Step 2: fire the STK push, then send the customer to the waiting screen.

    The actual M-Pesa work is `payments.services.initiate_payment`; this view
    only validates input and stores the resulting token in the session.
    """
    package = get_object_or_404_active(package_id)
    form = BuyForm(request.POST or None, package=package)

    if request.method == "POST" and form.is_valid():
        phone = form.cleaned_data["phone"]

        # Throttle here as well as in the JSON API. `initiate_payment` fires a
        # real STK push, and this view is unauthenticated, so without a limit
        # anyone could drive Daraja quota and send unsolicited M-Pesa prompts to
        # arbitrary handset numbers. Both dimensions are counted so neither one
        # noisy device nor a spray across many numbers gets through.
        if _throttled(request, "purchase", phone):
            return _buy_page(
                request, package, form,
                status=429,
                extra={"lockout_message": _lockout_message(request)},
            )

        try:
            payment = initiate_payment(phone=phone, package_id=package.pk)
        except DuplicatePendingPaymentError as exc:
            form.add_error(None, str(exc))
        except PaymentValidationError as exc:
            if _is_blocked(phone):
                return render(request, "portal/blocked.html", status=403)
            form.add_error(None, str(exc))
        else:
            # The token is the only handle we keep, and it lives server-side.
            request.session[SESSION_PAYMENT_TOKEN] = payment.public_token
            return redirect("portal:pay")

    return _buy_page(request, package, form)


def _throttled(request, scope, raw_phone):
    """True when this purchase attempt is over a limit.

    Keyed on both the caller's IP and the phone number being charged, so
    neither a single host spraying many numbers nor many hosts hammering one
    number gets through. The phone is normalised first so the four common
    spellings of one MSISDN share a single bucket.
    """
    phone = _rate_limit_phone(raw_phone)
    if rate_limited(
        f"ratelimit:{scope}:ip:{client_ip(request)}",
        settings.PURCHASE_RATE_LIMIT_PER_IP,
        settings.PURCHASE_RATE_LIMIT_IP_WINDOW_SECONDS,
    ):
        return True
    if phone and rate_limited(
        f"ratelimit:{scope}:phone:{phone}",
        settings.PURCHASE_RATE_LIMIT_PER_PHONE,
        settings.PURCHASE_RATE_LIMIT_PHONE_WINDOW_SECONDS,
    ):
        return True
    return False


# ---------------------------------------------------------------------------
# Waiting / polling
# ---------------------------------------------------------------------------
@require_GET
def pay(request):
    """The "check your phone" screen, which polls until M-Pesa answers."""
    if not request.session.get(SESSION_PAYMENT_TOKEN):
        return redirect("portal:packages")
    return render(request, "portal/pay.html")


@require_GET
def pay_status(request):
    """HTMX endpoint polled every few seconds; returns a small HTML fragment.

    Returns one of four fragments: still pending (keeps polling), success
    (voucher code), failed/cancelled, or "still waiting" once the poll window has
    elapsed. The pending fragment carries the polling attributes; the terminal
    ones do not, which is what stops the loop.
    """
    token = request.session.get(SESSION_PAYMENT_TOKEN)
    if not token:
        return render(request, "portal/fragments/pay_none.html", status=404)

    payment = (
        Payment.objects.filter(public_token=token)
        .select_related("voucher", "package")
        .first()
    )
    if payment is None:
        return render(request, "portal/fragments/pay_none.html", status=404)

    context = {"payment": payment, "package": payment.package}
    elapsed = (timezone.now() - payment.created_at).total_seconds()

    if payment.status == Payment.Status.SUCCESS:
        return render(request, "portal/fragments/pay_success.html", context)
    if payment.status in (Payment.Status.FAILED, Payment.Status.CANCELLED):
        return render(request, "portal/fragments/pay_failed.html", context)
    if elapsed > services.POLL_TIMEOUT_SECONDS:
        return render(request, "portal/fragments/pay_timeout.html", context)
    return render(request, "portal/fragments/pay_pending.html", context)


# ---------------------------------------------------------------------------
# Sign in / out
# ---------------------------------------------------------------------------
def _lockout_message(request):
    """Build the lockout text with the real wait time."""
    language = context_processors.get_language(request)
    return translate("locked_out", language).format(
        minutes=settings.LOGIN_LOCKOUT_SECONDS // 60
    )


@require_http_methods(["GET", "POST"])
def login(request):
    """Sign in with phone + voucher code. No password to leak or reset."""
    if request.method == "POST":
        form = LoginForm(request.POST)
        ip = client_ip(request)
        raw_phone = (request.POST.get("phone") or "").strip()

        # Rate limit on IP always; on phone when it parses, so one device
        # spraying many numbers is still throttled.
        phone_scope = _rate_limit_phone(raw_phone)
        if services.login_locked_out("ip", ip) or (
            phone_scope and services.login_locked_out("phone", phone_scope)
        ):
            return render(
                request,
                "portal/login.html",
                {
                    "form": form,
                    "locked": True,
                    "lockout_message": _lockout_message(request),
                },
                status=429,
            )

        if form.is_valid():
            found = services.find_customer_for_code(
                phone=form.cleaned_data["phone"],
                code=form.cleaned_data["code"],
            )
            if found is not None:
                customer, voucher = found
                services.clear_login_failures("ip", ip)
                services.clear_login_failures("phone", phone_scope or "")
                # New session id on privilege change. Without this a session id
                # planted in someone's browser before sign-in stays valid and
                # inherits the account they sign into.
                request.session.cycle_key()
                request.session[SESSION_CUSTOMER_ID] = customer.pk
                request.session[SESSION_VOUCHER_ID] = voucher.pk
                return redirect("portal:account")

            # One message for "no such phone", "wrong code" and "blocked", so
            # the form cannot be used to discover who has an account.
            services.record_login_failure("ip", ip)
            if phone_scope:
                services.record_login_failure("phone", phone_scope)
            form.add_error(
                None,
                translate("login_failed", context_processors.get_language(request)),
            )

        return render(request, "portal/login.html", {"form": form, "locked": False})

    return render(request, "portal/login.html", {"form": LoginForm(), "locked": False})


def _rate_limit_phone(raw_phone):
    """Normalize for rate limiting, falling back to the raw string.

    An unparseable number still has to count towards the limit, otherwise an
    attacker can bypass the per-phone throttle by sending rubbish.
    """
    from django.core.exceptions import ValidationError

    from core.validators import normalize_kenyan_phone

    try:
        return normalize_kenyan_phone(raw_phone)
    except ValidationError:
        return raw_phone or None


@require_POST
def logout(request):
    # flush(), not pop(). Popping only the identity keys left
    # SESSION_PAYMENT_TOKEN behind, so on a shared or kiosk machine the next
    # person could read /pay/status/ and see the previous customer's voucher
    # code. flush() discards the whole session server-side and issues a new id.
    request.session.flush()
    return redirect("portal:packages")


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------
@customer_login_required
@require_GET
def account(request):
    customer = current_customer(request)
    if customer is None:
        return redirect("portal:login")

    summary = services.account_summary(customer, _session_voucher(request, customer))
    language = context_processors.get_language(request)
    context = {
        "customer": customer,
        "summary": summary,
        "remaining_label": services.remaining_label(summary["remaining_seconds"], language),
        "devices_label": services.devices_label(
            summary["active_devices"], summary["max_devices"], language
        ),
    }
    return render(request, "portal/account.html", context)


def _session_voucher(request, customer):
    """The voucher the customer signed in with, if it still belongs to them."""
    voucher_id = request.session.get(SESSION_VOUCHER_ID)
    if voucher_id is None:
        return None
    return (
        customer.vouchers.filter(pk=voucher_id)
        .select_related("package")
        .first()
    )


@customer_login_required
@require_GET
def payment_history(request):
    """Only ever the signed-in customer's own payments."""
    customer = current_customer(request)
    if customer is None:
        return redirect("portal:login")

    payments = services.payment_history(customer)
    paginator = Paginator(payments, HISTORY_PAGE_SIZE)
    page = paginator.get_page(request.GET.get("page"))
    return render(
        request,
        "portal/history.html",
        {"customer": customer, "page": page, "payments": page.object_list},
    )


# ---------------------------------------------------------------------------
# Redeem a code
# ---------------------------------------------------------------------------
@require_http_methods(["GET", "POST"])
def redeem(request):
    """Activate a code the customer bought by cash or over WhatsApp."""
    if request.method == "POST":
        form = RedeemForm(request.POST)
        if form.is_valid():
            phone = form.cleaned_data["phone"]
            code = form.cleaned_data["code"]

            # A voucher code is a bearer token for paid bandwidth, and this
            # endpoint is unauthenticated, so it is throttled on all three of:
            # the caller, the number being charged, and the CODE itself.
            #
            # The code limit is the one that was missing. IP and phone can both be
            # abandoned and a new one used: rotate the source address and retry
            # the same code forever. Keying on the code makes one code run out of
            # tries no matter where the attempt comes from, which is what stops
            # an attacker hammering a code they have partially guessed.
            #
            # Scopes are distinct from "phone" so guessing codes here cannot burn
            # a customer's sign-in lockout, and the code key is normalised first
            # so "abcd2345" and "ABCD-2345" are one bucket rather than two.
            redeem_ip = client_ip(request)
            redeem_phone = _rate_limit_phone(phone)
            redeem_code = services.normalize_voucher_code(code)
            if (
                services.login_locked_out("redeem-ip", redeem_ip)
                or (
                    redeem_phone
                    and services.login_locked_out("redeem-phone", redeem_phone)
                )
                or services.login_locked_out("redeem-code", redeem_code)
            ):
                return render(
                    request,
                    "portal/redeem.html",
                    {
                        "form": form,
                        "error": None,
                        "locked": True,
                        "lockout_message": _lockout_message(request),
                    },
                    status=429,
                )

            if _is_blocked(phone):
                return render(request, "portal/blocked.html", status=403)

            # get_or_create mirrors what initiate_payment does for a paying
            # customer: someone redeeming a printed code may not be in the
            # system yet.
            customer, _ = Customer.objects.get_or_create(phone=phone)
            try:
                voucher = services.redeem_voucher(code=code, customer=customer)
            except RedemptionError as exc:
                services.record_login_failure("redeem-ip", redeem_ip)
                if redeem_phone:
                    services.record_login_failure("redeem-phone", redeem_phone)
                services.record_login_failure("redeem-code", redeem_code)
                return render(
                    request,
                    "portal/redeem.html",
                    {"form": form, "error": str(exc.reason)},
                    status=400,
                )

            services.clear_login_failures("redeem-ip", redeem_ip)
            services.clear_login_failures("redeem-phone", redeem_phone or "")
            services.clear_login_failures("redeem-code", redeem_code)
            request.session.cycle_key()
            request.session[SESSION_CUSTOMER_ID] = customer.pk
            request.session[SESSION_VOUCHER_ID] = voucher.pk
            return render(
                request,
                "portal/redeem_success.html",
                {"voucher": voucher, "customer": customer},
            )

        return render(request, "portal/redeem.html", {"form": form, "error": None})

    return render(request, "portal/redeem.html", {"form": RedeemForm(), "error": None})


# ---------------------------------------------------------------------------
# Recover a lost code
# ---------------------------------------------------------------------------
@require_http_methods(["GET", "POST"])
def recover(request):
    """Step 1: ask for the M-Pesa receipt that proves ownership.

    Deliberately reveals nothing about whether the number is known. The response
    is byte-for-byte the same shape whether or not a code exists, and no part of
    the code is shown at this stage. Previously a hit rendered a different
    template branch with the last four characters of the code and a receipt form,
    while a miss rendered a different card, which made this an unauthenticated
    customer-enumeration oracle that also leaked a third of the bearer token.
    The receipt is the real proof; the masked hint bought nothing.
    """
    if request.method == "POST":
        form = RecoverForm(request.POST)
        if form.is_valid():
            phone = form.cleaned_data["phone"]
            recover_phone = _rate_limit_phone(phone)
            ip = client_ip(request)
            if (
                services.login_locked_out("recover-step1-ip", ip)
                or (
                    recover_phone
                    and services.login_locked_out("recover-step1-phone", recover_phone)
                )
            ):
                return render(
                    request,
                    "portal/recover.html",
                    {
                        "form": form,
                        "step": "receipt",
                        "masked": "",
                        "found_code_message": "",
                        "reveal_form": RevealCodeForm(),
                        "locked": True,
                        "lockout_message": _lockout_message(request),
                    },
                    status=429,
                )

            services.find_recoverable_payment(phone)  # existence check only

            # Remembered only in the session, so step 2 cannot be aimed at a
            # different number than the one we just verified.
            request.session[SESSION_RECOVER_PHONE] = phone
            services.clear_login_failures("recover-step1-ip", ip)
            services.clear_login_failures("recover-step1-phone", recover_phone or "")
            return render(
                request,
                "portal/recover.html",
                {
                    "form": form,
                    "step": "receipt",
                    "masked": "",
                    "found_code_message": "",
                    "reveal_form": RevealCodeForm(),
                },
            )

        return render(request, "portal/recover.html", {"form": form, "step": "phone"})

    return render(
        request,
        "portal/recover.html",
        {"form": RecoverForm(), "step": request.GET.get("step") or "phone"},
    )


@require_http_methods(["POST"])
def reveal_code(request):
    """Step 2: the M-Pesa receipt is the proof; without it nothing is shown."""
    phone = request.session.get(SESSION_RECOVER_PHONE)
    if not phone:
        return redirect("portal:recover")

    ip = client_ip(request)
    if services.login_locked_out("recover-ip", ip) or services.login_locked_out(
        "recover-phone", phone
    ):
        return render(
            request,
            "portal/recover.html",
            {
                "form": RecoverForm(),
                "step": "phone",
                "locked": True,
                "lockout_message": _lockout_message(request),
            },
            status=429,
        )

    form = RevealCodeForm(request.POST)
    if form.is_valid():
        payment = services.find_payment_by_receipt(
            phone=phone, receipt=form.cleaned_data["receipt"]
        )
        if payment is not None:
            services.clear_login_failures("recover-ip", ip)
            services.clear_login_failures("recover-phone", phone)
            # Drop the lookup hint so it cannot be replayed from this session.
            request.session.pop(SESSION_RECOVER_PHONE, None)
            return render(
                request,
                "portal/reveal_success.html",
                {"voucher": payment.voucher, "payment": payment},
            )

        services.record_login_failure("recover-ip", ip)
        services.record_login_failure("recover-phone", phone)

    # Same masked-free markup as a fresh step 1, so a wrong receipt cannot be
    # used to confirm that the guessed number exists. The lookup hint stays in
    # the session, so the customer can keep guessing without going back.
    return render(
        request,
        "portal/recover.html",
        {
            "form": RecoverForm(),
            "step": "receipt",
            "masked": "",
            "found_code_message": "",
            "reveal_form": form,
            "reveal_error": True,
        },
        status=400,
    )