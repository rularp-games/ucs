from django.urls import path

from . import views

app_name = 'rg'

urlpatterns = [
    path('', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('post/', views.post, name='post'),
    path('post/state/', views.post_state, name='post_state'),
    path('post/control/', views.post_control, name='post_control'),
    path('post/console/unlock/', views.console_unlock, name='console_unlock'),
    path('post/console/close/', views.console_close, name='console_close'),
    path('post/console/launch/', views.console_launch, name='console_launch'),
    path('post/console/strike/<slug:op>/', views.console_strike, name='console_strike'),
    path('post/cup/<slug:op>/', views.post_cup, name='post_cup'),
    path('post/science/<slug:op>/', views.post_science, name='post_science'),
    path('audio/<str:name>', views.audio, name='audio'),
    path('master/', views.master_index, name='master_index'),
    path('master/<int:game_id>/', views.master_game, name='master_game'),
    path('master/<int:game_id>/state/', views.master_state, name='master_state'),
    path('master/<int:game_id>/action/', views.master_action, name='master_action'),
]
