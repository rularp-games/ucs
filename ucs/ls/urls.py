from django.urls import path

from . import live, practice, train, views

app_name = 'ls'

urlpatterns = [
    path('', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('help/', views.help_view, name='help'),
    path('train/', train.train_index, name='train'),
    path('train/<str:param>/', train.train, name='train_model'),
    path('post/', views.post, name='post'),
    path('post/state/', views.post_state, name='post_state'),
    path('post/model/<str:param>/', views.model, name='model'),
    path('post/practice/<str:param>/', practice.practice, name='practice'),
    path('post/codes/', views.codes, name='codes'),
    path('post/cards/', views.cards, name='cards'),
    path('post/known/', views.known, name='known'),
    path('post/finale/', views.finale, name='finale'),
    path('post/finale/state/', views.finale_state, name='finale_state'),
    path('post/live/', live.player_state, name='live_state'),
    path('master/', views.master_index, name='master_index'),
    path('master/help/', views.master_help, name='master_help'),
    path('master/<int:game_id>/', views.master_game, name='master_game'),
    path('master/<int:game_id>/action/', views.master_action, name='master_action'),
    path('master/<int:game_id>/live/', views.master_live, name='master_live'),
    path('master/<int:game_id>/player/<int:player_id>/', views.master_player, name='master_player'),
    path('master/<int:game_id>/materials/', views.master_materials_view, name='master_materials'),
    path('master/<int:game_id>/player/<int:player_id>/role/', views.master_role, name='master_role'),
    path('master/<int:game_id>/finale/', views.master_finale, name='master_finale'),
]
