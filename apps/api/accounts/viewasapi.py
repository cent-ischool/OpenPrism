"""`/api/admin/impersonate`: start and stop viewing the app as someone else. The rules are in viewas.py."""
from django.conf import settings
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import viewas


class ImpersonateView(APIView):
    """POST {code}: start viewing (the code is the credential). DELETE with the viewing token: stop."""
    allow_unverified = True   # stopping must work whatever state the viewed account is in
    throttle_scope = 'auth'

    def get_authenticators(self):
        return [] if self.request.method == 'POST' else super().get_authenticators()

    def get_permissions(self):
        return [AllowAny()] if self.request.method == 'POST' else super().get_permissions()

    def post(self, request):
        found = viewas.redeem((request.data or {}).get('code') if isinstance(request.data, dict) else None)
        if found is None:
            return Response({'ok': False, 'error': 'This link has expired or was already used. Start again from the admin.'},
                            status=403)
        access, session = found
        return Response({'ok': True, 'access': access, 'expiresIn': settings.VIEW_AS_MINUTES * 60})

    def delete(self, request):
        session = viewas.viewing(request)
        if session is None:
            return Response({'ok': False, 'error': 'You are not viewing anyone.'}, status=400)
        viewas.stop(session)
        return Response({'ok': True})
