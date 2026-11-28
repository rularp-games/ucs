from django.contrib import admin

from .models import Analysis, Channel, Console, Event, Game, Message, Report, Session


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = ('title', 'running', 'version', 'created_at')


@admin.register(Channel)
class ChannelAdmin(admin.ModelAdmin):
    list_display = ('game', 'name', 'sound', 'started_at')


@admin.register(Console)
class ConsoleAdmin(admin.ModelAdmin):
    list_display = ('game', 'station', 'code', 'deputy_key', 'rockets', 'strike_sector', 'strike_at')


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = ('game', 'at', 'kind', 'text')
    list_filter = ('kind',)


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    list_display = ('game', 'station', 'kind', 'key', 'conclusion', 'value', 'status', 'verdict', 'master_verdict')
    list_filter = ('status', 'kind')


@admin.register(Analysis)
class AnalysisAdmin(admin.ModelAdmin):
    list_display = ('game', 'station', 'sample', 'shape', 'matched', 'tick')


@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    list_display = ('game', 'status', 'created_at')


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ('game', 'created_at', 'post', 'sender', 'addressee', 'personal', 'receipt', 'status', 'answer')
    list_filter = ('status', 'post', 'personal')
