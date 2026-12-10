"""Versioned API URL configuration and site-wide JSON error handlers.

This service is an API and nothing else, so every request - matched or
unmatched - receives the one error contract. Django-level handler404,
handler405, and handler500 cover the cases DRF's exception handler
never sees (no URL matched, no view resolved) and render the same
{"error": {"code": ..., "message": ...}} shape without leaking stack
traces or configuration details.
"""
from django.http import JsonResponse
from django.urls import include, path

from wallets.errors import error_payload

urlpatterns = [path("api/v1/", include("wallets.urls"))]


def api_routing_not_found(request, exception=None):
    """No URL matched the request: plain 404 in the error contract."""
    return JsonResponse(
        {"error": error_payload("not_found", "Resource not found.")}, status=404
    )


def api_method_not_allowed(request, *args, **kwargs):
    """A Django-level view rejected the method: 405 in the contract."""
    return JsonResponse(
        {"error": error_payload("method_not_allowed", "HTTP method not allowed.")},
        status=405,
    )


def api_server_error(request, *args, **kwargs):
    """Middleware-level failure with DEBUG off: 500 without internals."""
    return JsonResponse(
        {"error": error_payload("server_error", "Internal server error.")},
        status=500,
    )


handler404 = api_routing_not_found
handler405 = api_method_not_allowed
handler500 = api_server_error
