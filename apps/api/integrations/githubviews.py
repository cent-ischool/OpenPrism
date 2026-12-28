"""The signed-in person's GitHub connection (#230)."""
from django.db import transaction
from rest_framework.decorators import api_view
from rest_framework.response import Response

from . import audit, crypto, github
from .models import CredentialEvent, GitHubConnection


def _status(conn):
    if conn is None:
        return {'ok': True, 'connected': False}
    expires = conn.expires_at.isoformat().replace('+00:00', 'Z') if conn.expires_at else None
    return {'ok': True, 'connected': True, 'username': conn.username, 'lastFour': conn.last_four, 'expiresAt': expires}


def _same_token(conn, token):
    try:
        return crypto.decrypt(conn.api_key_encrypted) == token
    except ValueError:  # its encryption key is gone: the new token replaces it
        return False


@api_view(['GET', 'PUT', 'DELETE'])
def github_connection(request):
    mine = GitHubConnection.objects.filter(user=request.user)
    if request.method == 'GET':
        return Response(_status(mine.first()))
    if request.method == 'DELETE':
        with transaction.atomic():
            if mine.delete()[0]:
                audit.record(CredentialEvent.GITHUB, CredentialEvent.REMOVED, request.user, owner=request.user)
        return Response(_status(None))
    token = request.data.get('token') if isinstance(request.data, dict) else None
    token = token.strip() if isinstance(token, str) else ''
    if not token:
        return Response({'ok': False, 'error': 'Enter your GitHub token.'})
    try:
        github_id, username, expires = github.verify_token(token)
    except github.GitHubError as exc:
        return Response({'ok': False, 'error': str(exc)})
    with transaction.atomic():
        old = mine.select_for_update().first()
        same = old is not None and _same_token(old, token)
        values = {'github_user_id': github_id, 'username': username, 'expires_at': expires}
        if not same:
            values |= {'api_key_encrypted': crypto.encrypt(token), 'last_four': token[-4:]}
        conn, _ = GitHubConnection.objects.update_or_create(user=request.user, defaults=values)
        if not same:  # the same token again changes nothing worth recording
            audit.record(CredentialEvent.GITHUB, CredentialEvent.ROTATED if old else CredentialEvent.SET, request.user,
                         owner=request.user, last_four=conn.last_four, detail={'username': username})
    return Response(_status(conn))
