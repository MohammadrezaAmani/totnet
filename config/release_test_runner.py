"""Keep the isolated acceptance suite away from the real Redis pub/sub channel."""
from unittest.mock import patch
from django.test.runner import DiscoverRunner


class ReleaseTestRunner(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._redis_publish = patch('redis.Redis.publish', return_value=0)
        self._redis_publish.start()

    def teardown_test_environment(self, **kwargs):
        self._redis_publish.stop()
        super().teardown_test_environment(**kwargs)
