from django.middleware.csrf import CsrfViewMiddleware


class DisableCSRFMiddleware(CsrfViewMiddleware):
    """Legacy import name; retain Django's normal CSRF protection."""
