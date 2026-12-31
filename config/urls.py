import mimetypes
from pathlib import Path

from django.conf import settings
from django.contrib import admin
from django.http import FileResponse, Http404
from django.urls import include, path, re_path

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('crm.urls')),
]


def serve_media(request, path):
    """Public email assets; private source files require workspace membership."""
    root = Path(settings.MEDIA_ROOT).resolve()
    full_path = (root / path).resolve()
    if not full_path.is_relative_to(root) or not full_path.is_file():
        raise Http404
    relative = full_path.relative_to(root).as_posix()
    public = relative.split('/')[0] in {'email_images', 'workspace_logos'}
    if not public:
        from crm.authflow import is_master
        from crm.models import ManualImport, PdfEmailImport, WorkspaceMembership
        if not request.user.is_authenticated:
            raise Http404
        workspace_id = ManualImport.objects.filter(upload=relative).values_list('workspace_id', flat=True).first()
        if workspace_id is None:
            workspace_id = PdfEmailImport.objects.filter(pdf=relative).values_list('workspace_id', flat=True).first()
        if workspace_id is None or not (is_master(request.user.email) or
                WorkspaceMembership.objects.filter(workspace_id=workspace_id, user=request.user).exists()):
            raise Http404
    content_type, _ = mimetypes.guess_type(str(full_path))
    inline = public and content_type in {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}
    response = FileResponse(full_path.open('rb'), as_attachment=not inline,
                            content_type=content_type if inline else 'application/octet-stream')
    response['Content-Security-Policy'] = "sandbox; default-src 'none'"
    response['X-Content-Type-Options'] = 'nosniff'
    if not public:
        response['Cache-Control'] = 'private, no-store'
    return response


urlpatterns += [
    re_path(r'^media/(?P<path>.+)$', serve_media),
]
