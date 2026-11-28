"""主备一致性读路由。

值班查验收批次优先读备用库；客户端在 X-Min-Consistency 请求头里携带本次
查阅见过的最高水位（WAL LSN），备用库追不上水位时改读主库，保证同一次
查阅状态不倒退、送验拿到编号后马上能查到。主库中断时，已在备用库同步的
批次继续可查，无法确认的返回 503 请值班稍后再查；主库恢复且备用库追平
后，查询自动接回备用库。读响应一律带 X-Read-Source 标出查询来自哪边，
并用 X-Consistency-Token 回传所读状态的水位，供客户端推进会话水位。
"""

import threading
import time
from contextlib import contextmanager

from fastapi import Header, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .resources import engine, replica_engine
from .settings import READ_PROBE_INTERVAL

SOURCE_HEADER = "X-Read-Source"
TOKEN_HEADER = "X-Consistency-Token"

_PROBE_TTL = 1.0  # 水位探测结果缓存秒数；缓存值只会偏旧，路由决策因此只会偏保守。
_RETRY_AFTER = "3"
_MAX_ATTEMPTS = 3

ENABLED = replica_engine is not None and engine.dialect.name == "postgresql"

_LSN_SQL = text("""
    SELECT CASE WHEN pg_is_in_recovery()
        THEN pg_last_wal_replay_lsn() ELSE pg_current_wal_lsn() END::text
""")


def parse_lsn(value):
    """'0/1800A40' 形式的 WAL LSN 文本转整数，便于比较。"""
    high, _, low = str(value).partition("/")
    return (int(high, 16) << 32) | int(low, 16)


def format_lsn(value):
    return f"{value >> 32:X}/{value & 0xFFFFFFFF:X}"


def parse_mark(raw):
    """解析客户端水位头；缺省或非法值按 0 处理（等同不带水位的最宽松读）。"""
    if not raw:
        return 0
    try:
        return parse_lsn(raw.strip())
    except ValueError:
        return 0


def parse_mark_header(x_min_consistency: str | None = Header(None)):
    """FastAPI 依赖：从 X-Min-Consistency 请求头取会话水位。"""
    return parse_mark(x_min_consistency)


def decide(required, standby_lsn, primary_lsn):
    """纯决策：备用库水位覆盖会话水位就用备用库，否则回主库；都不可用返回 None。

    required 为会话水位（0 表示无要求）；节点水位为 None 表示该节点不可用。
    """
    if standby_lsn is not None and standby_lsn >= required:
        return "standby"
    if primary_lsn is not None:
        return "primary"
    return None


def retry_later():
    return HTTPException(
        503, "主库中断，该批次暂时无法确认，请稍后再查", headers={"Retry-After": _RETRY_AFTER})


class _Node:
    """一个数据库节点的可用性与复制水位，带短 TTL 探测缓存。"""

    def __init__(self, node_engine, name):
        self.engine = node_engine
        self.name = name
        self.lock = threading.Lock()
        self.down_until = 0.0
        self.cached_lsn = None
        self.lsn_until = 0.0

    def _fresh_lsn(self):
        try:
            with self.engine.connect() as conn:
                return parse_lsn(conn.scalar(_LSN_SQL))
        except (SQLAlchemyError, ValueError):
            return None

    def lsn(self, ttl=_PROBE_TTL):
        now = time.monotonic()
        with self.lock:
            if now < self.down_until:
                return None
            if ttl and self.cached_lsn is not None and now < self.lsn_until:
                return self.cached_lsn
        value = self._fresh_lsn()
        with self.lock:
            if value is None:
                self.down_until = time.monotonic() + READ_PROBE_INTERVAL
                self.cached_lsn = None
            else:
                self.cached_lsn = value
                self.lsn_until = time.monotonic() + ttl
        return value

    def note_failure(self):
        with self.lock:
            self.down_until = time.monotonic() + READ_PROBE_INTERVAL
            self.cached_lsn = None


class ReadPlan:
    """一次查阅的落点：连接来源与所读状态水位。"""

    def __init__(self, node, lsn):
        self.node = node
        self.source = node.name
        self.lsn = lsn

    @contextmanager
    def connect(self):
        with self.node.engine.connect() as conn:
            yield conn


_primary = _Node(engine, "primary")
_standby = _Node(replica_engine, "standby") if ENABLED else None


def _plan(required, excluded=frozenset(), fresh=False):
    ttl = 0 if fresh else _PROBE_TTL
    standby_lsn = _standby.lsn(ttl) if _standby is not None and "standby" not in excluded else None
    primary_lsn = None
    if "primary" not in excluded and (standby_lsn is None or standby_lsn < required):
        primary_lsn = _primary.lsn(ttl)
    choice = decide(required, standby_lsn, primary_lsn)
    if choice == "standby":
        return ReadPlan(_standby, standby_lsn)
    if choice == "primary":
        return ReadPlan(_primary, primary_lsn)
    return None


def _attempt(required, excluded, fetch):
    # 缓存水位可能偏旧；决策失败时绕开缓存再核一次，避免主库中断期间误报 503。
    plan = _plan(required, excluded) or _plan(required, excluded, fresh=True)
    if plan is None:
        raise retry_later()
    try:
        with plan.connect() as conn:
            return plan, fetch(conn)
    except SQLAlchemyError:
        plan.node.note_failure()
        excluded.add(plan.source)
        return None


def fetch_all(required, fetch):
    """列表查阅：按水位路由到备用库或主库，节点故障自动换边。"""
    excluded = set()
    for _ in range(_MAX_ATTEMPTS):
        attempt = _attempt(required, excluded, fetch)
        if attempt is not None:
            return attempt
    raise retry_later()


def fetch_one(required, fetch, missing):
    """详情查阅：备用库未收录时回主库确认，主库不可用则提示稍后再查。"""
    excluded = set()
    for _ in range(_MAX_ATTEMPTS):
        attempt = _attempt(required, excluded, fetch)
        if attempt is None:
            continue
        plan, row = attempt
        if row is not None:
            return plan, row
        if plan.source == "primary":
            raise HTTPException(404, missing)
        excluded.add("standby")  # 备用库尚未收录该批次，需主库确认是缺失还是滞后。
    raise retry_later()


def stamp_read(response, plan):
    response.headers[SOURCE_HEADER] = plan.source
    response.headers[TOKEN_HEADER] = format_lsn(plan.lsn)


def stamp_write(response):
    """写入提交后回传主库水位，客户端凭它实现「拿到编号马上能查到」。"""
    if not ENABLED:
        return
    lsn = _primary._fresh_lsn()
    if lsn is not None:
        response.headers[TOKEN_HEADER] = format_lsn(lsn)


def status():
    """供 /read-path 展示当前主备状态与查询落点。"""
    if not ENABLED:
        return {"mode": "single", "serving": "primary",
                "primary": {"up": _primary.lsn(0) is not None}, "standby": None}
    primary_lsn = _primary.lsn(0)
    standby_lsn = _standby.lsn(0)
    return {
        "mode": "replica",
        "serving": decide(0, standby_lsn, primary_lsn),
        "primary": {"up": primary_lsn is not None,
                    "lsn": format_lsn(primary_lsn) if primary_lsn is not None else None},
        "standby": {"up": standby_lsn is not None,
                    "lsn": format_lsn(standby_lsn) if standby_lsn is not None else None,
                    "replay_lag_bytes": (primary_lsn - standby_lsn)
                    if primary_lsn is not None and standby_lsn is not None else None},
    }
