"""Settings for docker/compose.yml: a local server, no internet needed."""

import os

from .settings import *  # noqa: F401,F403

SECRET_KEY = os.environ['UCS_SECRET_KEY']
DEBUG = False

# The server address differs from venue to venue, so any host is accepted.
ALLOWED_HOSTS = ['*']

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
