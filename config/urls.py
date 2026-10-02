from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path
from django.views.generic import RedirectView

from recovery import access, views

urlpatterns = [
    path("admin/login/", RedirectView.as_view(pattern_name="staff_login", query_string=True)),  # no password-only door
    path("admin/", admin.site.urls),
    path("login/", access.agent_login, name="login"),
    path("login/code/", access.agent_login_code, name="login_code"),
    path("staff/login/", access.staff_login, name="staff_login"),
    path("staff/login/code/", access.staff_code, name="staff_code"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("", views.agent_home, name="agent_home"),
    path("a/<int:pk>/", views.account_detail, name="account"),
    path("a/<int:pk>/call/", views.call, name="call"),
    path("a/<int:pk>/visit/", views.visit, name="visit"),
    path("a/<int:pk>/outcome/", views.outcome, name="outcome"),
    path("a/<int:pk>/preference/", views.preference, name="preference"),
    path("ops/import/", views.import_view, name="import"),
    path("ops/review/", views.review_queue, name="review_queue"),
    path("ops/review/<int:pk>/", views.review_flag, name="review_flag"),
    path("ops/recordings/<int:pk>/audio/", views.recording_audio, name="recording_audio"),
    path("ops/accounts/<int:pk>/evidence/", views.evidence_pack, name="evidence_pack"),
    path("ops/dashboard/", views.dashboard, name="dashboard"),
    path("agencies/<slug:code>/", views.agency_list, name="agency_list"),
    path("hooks/exotel/<str:token>/status/", views.exotel_status, name="exotel_status"),
    path("hooks/exotel/<str:token>/inbound/", views.exotel_inbound, name="exotel_inbound"),
]
