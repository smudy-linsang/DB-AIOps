"""Use the current Redis primary for shared authentication state and event streams."""
from django.conf import settings
from django.core.cache.backends.redis import RedisCache, RedisCacheClient
import redis
from redis.sentinel import Sentinel


def create_client():
    timeout = settings.REDIS_SOCKET_TIMEOUT
    options = dict(
        max_connections=settings.REDIS_MAX_CONNECTIONS,
        socket_timeout=timeout, socket_connect_timeout=timeout, health_check_interval=30,
    )
    if not settings.REDIS_SENTINELS:
        return redis.from_url(settings.REDIS_URL, **options)
    endpoints = []
    for entry in settings.REDIS_SENTINELS:
        host, sep, port = entry.rpartition(':')
        if not sep or not host or not port.isdigit() or not 0 < int(port) <= 65535:
            raise ValueError('REDIS_SENTINELS 应为逗号分隔的 host:port')
        endpoints.append((host.strip('[]'), int(port)))
    discovery = Sentinel(
        endpoints, min_other_sentinels=1,
        sentinel_kwargs={'password': settings.REDIS_SENTINEL_PASSWORD,
                         'socket_timeout': timeout, 'socket_connect_timeout': timeout},
        **options,
    )
    return discovery.master_for(settings.REDIS_SENTINEL_SERVICE, password=settings.REDIS_PASSWORD)


class SentinelCacheClient(RedisCacheClient):
    def __init__(self, servers, **options):
        super().__init__(servers, **options)
        self._primary = create_client()

    def get_client(self, key=None, *, write=False):
        return self._primary


class SentinelRedisCache(RedisCache):
    def __init__(self, server, params):
        super().__init__(server, params)
        self._class = SentinelCacheClient
