from django.contrib.auth.decorators import user_passes_test
from django.shortcuts import render

from . import services


def staff_member_required(view):
    """Only active staff may view the dashboard; everyone else hits the admin login."""

    @user_passes_test(lambda user: user.is_active and user.is_staff)
    def _wrapped(request, *args, **kwargs):
        return view(request, *args, **kwargs)

    return _wrapped


@staff_member_required
def index(request):
    context = services.dashboard_context()
    return render(request, "dashboard/index.html", context)