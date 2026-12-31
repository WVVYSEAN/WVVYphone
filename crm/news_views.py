from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST
from .models import Company
from .views import workspace_required
from .services.company_news import refresh, NewsError


@workspace_required
@require_POST
def company_news(request, pk, workspace, membership):
    company = get_object_or_404(Company, pk=pk, workspace=workspace)
    try:
        feed = refresh(company)
        return JsonResponse({'articles': feed.articles, 'checked_at': feed.checked_at,
            'error': feed.error, 'query': feed.query})
    except NewsError as error:
        return JsonResponse({'articles': [], 'error': str(error)})
