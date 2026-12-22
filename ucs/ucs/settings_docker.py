"""Settings for docker/compose.yml: a local server, no internet needed."""

import os

from .settings import *  # noqa: F401,F403

SECRET_KEY = os.environ['UCS_SECRET_KEY']
DEBUG = False

UCS_HOST = os.environ['UCS_HOST']
UCS_PORT = os.environ.get('UCS_PORT', '8000')
ALLOWED_HOSTS = [UCS_HOST, 'larp.lan', 'localhost', '127.0.0.1']
LS_PUBLIC_URL = f'http://{UCS_HOST}:{UCS_PORT}'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'ucs',
        'USER': 'ucs',
        'PASSWORD': os.environ['UCS_DB_PASSWORD'],
        'HOST': 'db',
        'PORT': '5432',
    },
}

CELERY_BROKER_URL = 'redis://redis:6379/0'
CELERY_RESULT_BACKEND = 'redis://redis:6379/0'
