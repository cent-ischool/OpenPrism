from django.urls import path

from . import views

urlpatterns = [
    path('integrations/github/repositories', views.repositories),
    path('integrations/github/repository', views.repository),
    path('projects/import-github', views.import_start),
    path('projects/<uuid:pk>/github', views.project_link),
    path('projects/<uuid:pk>/github/file', views.file),
    path('projects/<uuid:pk>/github/check', views.check),
    path('projects/<uuid:pk>/github/pull', views.pull),
    path('projects/<uuid:pk>/github/push', views.push),
]
