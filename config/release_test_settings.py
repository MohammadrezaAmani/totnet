"""Run release acceptance tests against the configured PostgreSQL without external queues."""
from .settings import *  # noqa: F403

CELERY_BROKER_URL = 'memory://'
CELERY_RESULT_BACKEND = 'cache+memory://'
CELERY_TASK_ALWAYS_EAGER = False
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
CONNECTIX_USERNAME = ''
CONNECTIX_PASSWORD = ''
TELEGRAM_BOT_TOKEN = ''
SOCKS5_PROXY = None
TEST_RUNNER = 'config.release_test_runner.ReleaseTestRunner'
DEBUG = True
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
