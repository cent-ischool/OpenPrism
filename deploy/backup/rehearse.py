"""Uses restored data the way people do (rehearse.sh runs it with `manage.py shell`): every project is opened through the API
as a member of its workspace, and every file and version PDF is downloaded. Prints counts only: no names, no contents."""
import sys

from rest_framework.test import APIClient

from projects.models import Membership, Project
from versions.models import ProjectVersion

opened = files = pdfs = 0
problems = []


def get(client, url, params=None):
    res = client.get(url, params or {})
    body = b''.join(res.streaming_content) if res.streaming else res.content
    if res.status_code != 200 or (res.headers.get('Content-Type', '').startswith('application/json') and res.json().get('ok') is False):
        problems.append(f'{url}: HTTP {res.status_code}')
        return None
    return res, body


for project in Project.objects.select_related('workspace'):
    member = Membership.objects.filter(workspace=project.workspace, user__is_active=True).select_related('user').first()
    if member is None:
        problems.append(f'project {project.pk}: nobody can open it')
        continue
    client = APIClient()
    client.force_authenticate(member.user)
    base = f'/api/projects/{project.pk}'
    if get(client, f'{base}/tree') is None:
        continue
    opened += 1
    for f in project.files.exclude(kind='dir'):
        got = get(client, f'{base}/{"file" if f.kind == "text" else "blob"}', {'path': f.path})
        if got and f.kind != 'text' and len(got[1]) != f.size:
            problems.append(f'project {project.pk}, file {f.pk}: {len(got[1])} bytes, not {f.size}')
        files += got is not None
    for version in ProjectVersion.objects.filter(project=project).exclude(pdf_key=''):
        got = get(client, f'{base}/versions/{version.pk}/pdf')
        if got and not got[1].startswith(b'%PDF'):
            problems.append(f'version {version.pk}: not a PDF')
        pdfs += got is not None

print(f'Used the restored data: {opened} projects opened, {files} files and {pdfs} version PDFs downloaded.')
if problems:
    print(f'{len(problems)} problems:', *problems[:30], sep='\n')
    sys.stdout.flush()
    raise SystemExit(1)
