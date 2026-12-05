"""Field settings: the game server inside the offline larp_net network.

Built on top of settings_ls_local; the laptop serves players at 10.42.0.1.
"""

import os

from .settings_ls_local import *  # noqa: F401,F403
from .settings_ls_local import ALLOWED_HOSTS, BASE_DIR, DATABASES

FIELD_HOST = os.environ.get('LS_FIELD_HOST', '10.42.0.1')
FIELD_PORT = os.environ.get('LS_FIELD_PORT', '8000')

ALLOWED_HOSTS = [*ALLOWED_HOSTS, FIELD_HOST, 'larp.lan']
LS_PUBLIC_URL = os.environ.get('LS_PUBLIC_URL', f'http://{FIELD_HOST}:{FIELD_PORT}')

# Persistent database instead of /tmp, which is wiped on reboot.
DATABASES['default']['NAME'] = os.environ.get('LS_LOCAL_DB', str(BASE_DIR / 'db.sqlite3'))
