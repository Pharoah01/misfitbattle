<<<<<<< HEAD
"""
Disable CSRF entirely — API uses token auth, admin is behind login + VPN/IP restriction.
"""

from django.utils.deprecation import MiddlewareMixin


class DisableCSRFMiddleware(MiddlewareMixin):
    def process_request(self, request):
        setattr(request, '_dont_enforce_csrf_checks', True)
=======
from django.middleware.csrf import CsrfViewMiddleware
from django.conf import settings

class DisableCSRFMiddleware(CsrfViewMiddleware):
    def process_view(self, request, callback, callback_args, callback_kwargs):
        if request.path.startswith('/api/'):
            return None
            
        if request.path.startswith('/admin/'):
            return None
        
        return super().process_view(request, callback, callback_args, callback_kwargs)
>>>>>>> 34ec2d7 (cleanup)
