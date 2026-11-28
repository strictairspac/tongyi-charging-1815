from redis import Redis
from sqlalchemy import create_engine

from .settings import DATABASE_REPLICA_URL, DATABASE_URL, REDIS_URL


def _engine(url):
    # connect_timeout 让故障节点快速失败，读路由据此及时切换或给出 503。
    return create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 3})


engine = _engine(DATABASE_URL)
replica_engine = _engine(DATABASE_REPLICA_URL) if DATABASE_REPLICA_URL else None
cache = Redis.from_url(REDIS_URL, socket_connect_timeout=2, socket_timeout=3)
