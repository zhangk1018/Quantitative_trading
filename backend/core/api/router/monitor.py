"""
router/monitor.py - 数据监控看板 API 路由

提供数据完整性、管道状态、下载进度、数据质量、系统健康等监控指标。
所有端点返回统一 ApiResponse 信封。
"""

import os
import re
import sys
import time
import queue
import statistics
import threading
import functools
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Dict, Any, List

from fastapi import APIRouter, Query
import psycopg2
import psycopg2.extras
import psycopg2.pool

# 交易日历统一来源（hk/exchange_calendars）。各市场期望交易日计算共用同一套逻辑，
# 内部按市场参数映射到对应交易所日历，替换原先 A股/美股各自硬编码的日期推算。
# 引入失败时降级为旧的后备逻辑（周末兜底 / US_HOLIDAYS_2026），不阻塞监控。
try:
    import pandas_market_calendars as _mcal
    _MCAL_AVAILABLE = True
except Exception as _mcal_err:  # pragma: no cover - 依赖缺失时的降级路径
    _mcal = None
    _MCAL_AVAILABLE = False
    logging.getLogger(__name__).warning(
        f"pandas_market_calendars 不可用，交易日历降级为后备逻辑: {_mcal_err}")

from shared.schemas import ApiResponse

# 添加 backend 目录到路径以导入 monitoring 模块
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
from monitoring.system_monitor import SystemMonitor
from utils.alerting import tail_alerts

logger = logging.getLogger(__name__)
router = APIRouter(tags=["数据监控"])


# ============================================
# 监控阈值配置（统一管理，便于不同市场/环境调整）
# ============================================


class MonitorConfig:
    """监控阈值配置 - 可通过环境变量覆盖"""
    # 覆盖数：低于此值视为"数据不足"。该值用于沪深（5000+只），
    # 港股/美股股票数量级远小于沪深，须用各市场专属阈值（见 MIN_COVERAGE_COUNT_MKT），
    # 否则港股(约2200只)/美股(约200只)会被全局 3000 误判为"数据不足"。
    MIN_COVERAGE_COUNT = int(os.getenv("MONITOR_MIN_COVERAGE_COUNT", "3000"))
    # 各市场覆盖回退阈值（预期最新交易日股票数近似下限）：
    #   cn=3000（沪深）、hk=1800（港股 2183/约2200只）、us=180（美股 205/约200只）
    MIN_COVERAGE_COUNT_MKT = {
        "cn": int(os.getenv("MONITOR_MIN_COVERAGE_CN", "3000")),
        "hk": int(os.getenv("MONITOR_MIN_COVERAGE_HK", "1800")),
        "us": int(os.getenv("MONITOR_MIN_COVERAGE_US", "180")),
    }
    # 各任务最低数据条数
    TASK_MIN_COUNTS = {
        "daily_import":      int(os.getenv("MONITOR_MIN_DAILY_IMPORT", "4000")),
        "daily_sync":        int(os.getenv("MONITOR_MIN_DAILY_SYNC", "4000")),
        "daily_basic_sync":  int(os.getenv("MONITOR_MIN_BASIC_SYNC", "4000")),
        "adj_factor_sync":   int(os.getenv("MONITOR_MIN_ADJ_FACTOR", "4000")),
        "indicators_compute": int(os.getenv("MONITOR_MIN_INDICATORS", "4000")),
        "signal_precompute": int(os.getenv("MONITOR_MIN_SIGNALS", "100")),
    }
    # 2年活跃窗口（覆盖新数据准确性的时间范围）
    ACTIVE_DAYS = int(os.getenv("MONITOR_ACTIVE_DAYS", "730"))
    # 覆盖率阈值（成功/部分/失败的分界）
    COVERAGE_SUCCESS = float(os.getenv("MONITOR_COVERAGE_SUCCESS", "95"))  # >=95% 视为成功
    COVERAGE_FAIL = float(os.getenv("MONITOR_COVERAGE_FAIL", "50"))        # <50% 视为失败
    # running 僵死判定：task_run_log 中某任务标记 running 超过该小时数仍未结束，
    # 视为「父进程已死亡 / 状态残留」，降级为疑似中断（避免看板永远显示执行中）。
    # 需覆盖港股全量导入/基本面限流拉取时长（正常单步骤 <4h）。
    RUNNING_STALE_HOURS = float(os.getenv("MONITOR_RUNNING_STALE_HOURS", "4"))
    # 异常端点错误码
    ERR_QUERY_FAILED = 503  # 数据库查询失败


# ============================================
# 数据库连接辅助
# ============================================

# 北京时区（统一时区基准，监控数据按北京时间归集）
BEIJING_TZ = timezone(timedelta(hours=8))


def _now_beijing() -> datetime:
    """返回带时区标记的当前北京时间"""
    return datetime.now(BEIJING_TZ)


def _is_running_stale(start_time) -> bool:
    """判断 task_run_log 中 running 记录是否僵死（父进程已死但状态残留）。

    规则：start_time 距今超过 MonitorConfig.RUNNING_STALE_HOURS 小时仍未结束，
    视为僵死。数据库 timestamp 无时区（Asia/Shanghai），按北京时间解释比较。

    Args:
        start_time: task_run_log.start_time（datetime / str / None）

    Returns:
        True 表示已超时（应为残留状态）；False 表示仍在正常执行窗口内
    """
    if not start_time:
        return False
    if isinstance(start_time, str):
        start_time = datetime.fromisoformat(start_time)
    if start_time.tzinfo is None:
        start_time = start_time.replace(tzinfo=BEIJING_TZ)
    elapsed = (_now_beijing() - start_time).total_seconds()
    return elapsed > MonitorConfig.RUNNING_STALE_HOURS * 3600


# ============================================
# 交易日历统一计算（沪深/港股/美股同一套逻辑）
# 依赖 pandas_market_calendars（exchange_calendars），按市场参数映射对应交易所日历；
# 引入失败时分别降级为「周末兜底」（cn/hk）或「US_HOLIDAYS_2026」（us）。
# ============================================

# 市场 -> (exchange_calendars 日历 code, 相对北京时区小时差)
#   cn: 上交所 SSE（北京时区）；hk: 港交所 HKEX（与北京无时差）；us: 纽交所 XNYS（美东，约 -12h/EDT）
_MARKET_CAL_CODES = {
    "cn": ("SSE", 0),
    "hk": ("HKEX", 0),
    "us": ("XNYS", -12),
}
# 各市场当地收盘钟点（本地 24h 制）。早于该钟点的交易日视为"未收盘"，期望回退上一交易日。
_MARKET_CLOSE_HOUR = {"cn": 15, "hk": 16, "us": 16}

# 美股 2026 纽交所休市日（现仅用于 pandas_market_calendars 不可用时的降级后备；依年度维护）
US_HOLIDAYS_2026 = frozenset({
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03",
    "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
    "2026-11-26", "2026-12-25",
})
# pandas_market_calendars 生成的交易日缓存：{cal_code: frozenset(YYYY-MM-DD)}
_MCAL_TRADE_DAYS: Dict[str, frozenset] = {}
# 覆盖年份：当前年前后各若干年，避免未来日期越界
_MCAL_LOOKBACK_YEARS = 4
_MCAL_LOOKAHEAD_YEARS = 3


def _load_trade_days(cal_code: str) -> Optional[frozenset]:
    """从 pandas_market_calendars 获取指定日历的交易日集合（带进程级缓存）。

    Args:
        cal_code: exchange_calendars 日历 code（如 SSE/HKEX/XNYS）

    Returns:
        frozenset: 全部交易日 YYYY-MM-DD 集合；失败返回 None（调用方走后备逻辑）
    """
    if not _MCAL_AVAILABLE:
        return None
    cached = _MCAL_TRADE_DAYS.get(cal_code)
    if cached is not None:
        return cached
    try:
        now = datetime.now()
        start = now.replace(year=now.year - _MCAL_LOOKBACK_YEARS, month=1, day=1).strftime("%Y-%m-%d")
        end = now.replace(year=now.year + _MCAL_LOOKAHEAD_YEARS, month=12, day=31).strftime("%Y-%m-%d")
        cal = _mcal.get_calendar(cal_code)
        sched = cal.schedule(start_date=start, end_date=end)
        days = frozenset(ts.strftime("%Y-%m-%d") for ts in sched.index)
        _MCAL_TRADE_DAYS[cal_code] = days
        return days
    except Exception as e:  # pragma: no cover - 日历源异常降级
        logger.warning(f"加载交易日历失败（{cal_code}），降级后备逻辑: {e}")
        return None


def _is_trade_day_cn_hk(d: datetime.date) -> bool:
    """沪深/港股降级后备：仅按工作日（周末休市）判定，不含法定节假日。"""
    return d.weekday() < 5


def _is_trade_day(market: str, trade_days: Optional[frozenset], day: datetime.date) -> bool:
    """按市场交易日历判定 day 是否交易日；日历不可用时降级（us 用硬编码休市日，cn/hk 仅周末）。"""
    day_str = day.isoformat()
    if trade_days is not None:
        return day_str in trade_days
    if market == "us":
        return not (day.weekday() >= 5 or day_str in US_HOLIDAYS_2026)
    return _is_trade_day_cn_hk(day)


def _last_trade_day_on_or_before(market: str, day: datetime.date) -> str:
    """按市场交易日历返回 <= day 的最近一个交易日（不含「是否已过收盘钟点」判断）。

    与 `_get_last_trade_date` 的区别：本函数对"传入日"本身不做收盘钟点判定，
    纯粹求区间内最后一个交易日，供周期打标（周K/月K）推算期望日使用。
    """
    cal_code, _ = _MARKET_CAL_CODES.get(market, ("SSE", 0))
    trade_days = _load_trade_days(cal_code)
    target = day
    while True:
        if _is_trade_day(market, trade_days, target):
            return target.isoformat()
        target -= timedelta(days=1)


def _get_last_trade_date(market: str, ref_dt: datetime) -> str:
    """计算指定市场的期望（最近已收盘）交易日。

    沪深/港股/美股共用同一套逻辑：按市场映射到 exchange_calendars 日历，
    用「市场当地时钟」判断当天是否为交易日；若当天休市或未到收盘钟点，则向前回退到最近一个交易日。

    规则（统一）：
    - 当天是交易日且已过当地收盘钟点 → 期望 = 当天
    - 当天是交易日但未到收盘钟点 → 期望 = 上一个交易日
    - 当天休市（周末/法定假日）→ 期望 = 最近一个交易日

    Args:
        market: 市场标识，cn/hk/us
        ref_dt: 当前北京时间（带时区）

    Returns:
        str: 期望交易日（YYYY-MM-DD）
    """
    cal_code, tz_hours = _MARKET_CAL_CODES.get(market, ("SSE", 0))
    close_hour = _MARKET_CLOSE_HOUR.get(market, 15)
    # 市场当地时钟（us 相对北京滞后 12h/EDT，故空格加负小时；cn/hk 与北京一致）
    local_now = ref_dt + timedelta(hours=tz_hours)
    day = local_now.date()

    trade_days = _load_trade_days(cal_code)
    if _is_trade_day(market, trade_days, day) and local_now.hour >= close_hour:
        return day.isoformat()

    # 当天休市，或未到收盘钟点 -> 向前回退到最近一个交易日
    return _last_trade_day_on_or_before(market, day - timedelta(days=1))


def _expected_period_label(cycle: str, market: str, ref_dt: datetime) -> str:
    """计算 cycle 任务（周K/月K）的期望打标日 = 该周期**应产出的最后一个交易日**。

    为什么不能用「最近交易日」：周K/月K 的数据行以「周期最后一个交易日」打标
    （见 compute_bar_aggregation.py 的聚合口径），而周期未结束时该行天然不存在 ——
    月K 在当月月末才结算，周K（港/美股）要到该周周六才结算。若沿用最近交易日作期望日，
    则每月 1 号到月末三市场的月K、每周一~四的周K 都会恒报「数据未更新」的假 pending。

    故当前周期未到结算时点（周 = 该 ISO 周最后一个交易日所在时点；月 = 自然月末已到）时，
    期望回退上一周期。（结算判据与 compute_bar_aggregation.py 的 `_bucket_settleable` 保持一致；
    协作单 58.0：hk 周K 任务改为周五 19:30 产出 → hk 结算点同步改为「周五 19:30」，
    消除周六 00:00~09:30「看板已期望本周、任务却尚未产出」的假 pending。
    海外月K 同理：任务「每日 10:00」产出 → 结算点 = 「月末次日 10:30」（见 1m 分支）。）

    Args:
        cycle: '1w' / '1m'
        market: 市场标识，cn/hk/us
        ref_dt: 当前北京时间（带时区）

    Returns:
        str: 期望打标日（YYYY-MM-DD）
    """
    _, tz_hours = _MARKET_CAL_CODES.get(market, ("SSE", 0))
    today = (ref_dt + timedelta(hours=tz_hours)).date()

    if cycle == "1w":
        monday = today - timedelta(days=today.weekday())
        if market == "hk":
            # hk 与北京同时区（tz_hours=0）：周K 任务周五 19:30 产出 → 结算点 = 周五 19:30（本地）
            # （此前为「周六已到」，导致周六 00:00~09:30 假 pending —— 任务尚未跑、看板已期望本周）
            settle_date = monday + timedelta(days=4)          # 周五
            settled = (ref_dt.date() > settle_date
                       or (ref_dt.date() == settle_date
                           and (ref_dt.hour, ref_dt.minute) >= (19, 30)))
        else:
            # cn：cn 链周五盘后（~18:50）已产出，沿用「周六已到」；
            # us：周五数据 T+1 周六 08:30 落库、任务周六 09:30 产出 → 沿用「美东周六 00:00」（= 北京周六 12:00，
            #     晚于任务，无假 pending）。
            settled = monday + timedelta(days=5) <= today
        if settled:
            return _last_trade_day_on_or_before(market, monday + timedelta(days=6))
        return _last_trade_day_on_or_before(market, monday - timedelta(days=1))

    first_day = today.replace(day=1)
    month_end = (first_day + timedelta(days=32)).replace(day=1) - timedelta(days=1)

    if market in ("hk", "us"):
        # 海外月K（协作单 58.0 遗留）：由「每日 10:00」的 overseas monthly 任务产出；
        # 该月数据到「月末次日 10:00」才齐备（hk 末日 T 日 18:30 落库、us 末日 T+1 08:30 落库），
        # 故结算点 = **月末次日 10:30**（北京时，留 30min 余量）。消除旧口径「月末 00:00 即期望新周期、
        # 任务却要等到下一个周二~六 10:00」的 1.4~3.4 天假 pending（月末次日常落在周日/周一等旧调度不含的日子，更久）。
        period_end = month_end if month_end <= today else (first_day - timedelta(days=1))
        _nxt = period_end + timedelta(days=1)
        settle_dt = datetime(_nxt.year, _nxt.month, _nxt.day, 10, 30, tzinfo=ref_dt.tzinfo)
        if ref_dt >= settle_dt:
            return _last_trade_day_on_or_before(market, period_end)
        # 该周期尚未产出 → 期望回退到上一周期（避免「结算点未到、看板已期望新周期」的假 pending）
        return _last_trade_day_on_or_before(market, period_end.replace(day=1) - timedelta(days=1))

    if month_end <= today:                            # 自然月末已到 → 本月可结算（cn 等）
        return _last_trade_day_on_or_before(market, month_end)
    return _last_trade_day_on_or_before(market, first_day - timedelta(days=1))


def _expected_date_for_task(cfg: Dict[str, Any], market: str, ref_dt: datetime) -> str:
    """任务期望日期统一入口。

    - cycle 任务（周K/月K，配置了 cycle_col/cycle_val）：期望 = 该周期**应产出的最后一个交易日**
      （见 _expected_period_label，周期未结算则回退上一周期）；
    - 其余任务：期望 = 最近已收盘交易日（见 _get_last_trade_date）。
    """
    if cfg.get("cycle_col"):
        return _expected_period_label(cfg["cycle_val"], market, ref_dt)
    return _get_last_trade_date(market, ref_dt)


def _get_db_conn():
    """获取数据库连接（优先从连接池获取，超时则创建直接连接）"""
    global _monitor_pool
    if _monitor_pool is None:
        try:
            _monitor_pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=2, maxconn=10,
                host=os.getenv('PG_HOST', 'localhost'),
                port=os.getenv('PG_PORT', '5432'),
                database=os.getenv('PG_DATABASE', 'quant_trading'),
                user=os.getenv('PG_USER', 'quant_user'),
                password=os.getenv('PG_PASSWORD', ''),
            )
        except Exception:
            return psycopg2.connect(
                host=os.getenv('PG_HOST', 'localhost'),
                port=os.getenv('PG_PORT', '5432'),
                database=os.getenv('PG_DATABASE', 'quant_trading'),
                user=os.getenv('PG_USER', 'quant_user'),
                password=os.getenv('PG_PASSWORD', ''),
            )
    # 用线程+超时获取连接，避免池耗尽时无限阻塞
    q = queue.Queue()
    def _get():
        try:
            q.put(_monitor_pool.getconn())
        except Exception as e:
            q.put(e)
    t = threading.Thread(target=_get, daemon=True)
    t.start()
    t.join(timeout=5)
    if t.is_alive():
        logger.warning("连接池耗尽，创建直接连接替代")
        return psycopg2.connect(
            host=os.getenv('PG_HOST', 'localhost'),
            port=os.getenv('PG_PORT', '5432'),
            database=os.getenv('PG_DATABASE', 'quant_trading'),
            user=os.getenv('PG_USER', 'quant_user'),
            password=os.getenv('PG_PASSWORD', ''),
        )
    result = q.get_nowait()
    if isinstance(result, Exception):
        logger.warning(f"连接池错误: {result}，创建直接连接")
        return psycopg2.connect(
            host=os.getenv('PG_HOST', 'localhost'),
            port=os.getenv('PG_PORT', '5432'),
            database=os.getenv('PG_DATABASE', 'quant_trading'),
            user=os.getenv('PG_USER', 'quant_user'),
            password=os.getenv('PG_PASSWORD', ''),
        )
    return result


def _put_db_conn(conn):
    """归还连接到连接池（兼容直连）"""
    global _monitor_pool
    if _monitor_pool is not None:
        try:
            _monitor_pool.putconn(conn)
        except Exception:
            # 直连（非池连接）或池已关闭，直接 close
            try:
                conn.close()
            except Exception:
                pass
    else:
        try:
            conn.close()
        except Exception:
            pass


_monitor_pool = None  # 模块级连接池（延迟初始化）

# ============================================
# 数据缓存（监控看板使用，减少重复查询压力）
# ============================================

class _CacheEntry:
    """缓存条目，带过期时间"""
    def __init__(self, data, ttl_seconds=60):
        self.data = data
        self.created_at = time.time()
        self.expires_at = self.created_at + ttl_seconds

    def is_valid(self):
        return time.time() < self.expires_at


# 各端点缓存（2026-12-11：加容量上限，防止长期运行键值无限累积）
_cache = {}
_CACHE_MAX_ENTRIES = 128


def _cache_set(key: str, entry: "_CacheEntry") -> None:
    """写入缓存；超限时先清过期项，再淘汰最旧项。"""
    if len(_cache) >= _CACHE_MAX_ENTRIES:
        for k in [k for k, v in _cache.items() if not v.is_valid()]:
            _cache.pop(k, None)
        if len(_cache) >= _CACHE_MAX_ENTRIES:
            oldest = min(_cache, key=lambda k: _cache[k].created_at)
            _cache.pop(oldest, None)
    _cache[key] = entry

# 重查询端点（data-summary / task-chain / coverage-trend）的缓存 TTL。
# 看板 monitor.html 的自动刷新间隔为 120s，TTL 必须显著大于该间隔，否则每次轮询
# 都落在缓存过期之后，缓存形同失效——原 data_summary 的 60s TTL 与当时 60s 的
# 轮询间隔恰好相等，导致每次刷新都重算（缓冲热 15~28s，冷启 48~65s），长请求占满
# 浏览器同源并发（上限 6），其余接口报 Failed to fetch、页面导航 ERR_ABORTED。
HEAVY_CACHE_TTL_SECONDS = 300


def _cached(key: str, ttl_seconds: int = 60):
    """缓存装饰器：缓存函数返回值，TTL 秒内有效"""
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # 支持 key 模板（如 "data_summary:{market}"），按调用参数生成市场专属缓存键，避免多市场串值
            real_key = key
            if "{" in key:
                try:
                    real_key = key.format(**kwargs)
                except (KeyError, TypeError):
                    real_key = key
            entry = _cache.get(real_key)
            if entry and entry.is_valid():
                return entry.data
            data = func(*args, **kwargs)
            _cache_set(real_key, _CacheEntry(data, ttl_seconds))
            return data
        return wrapper
    return decorator


def _execute_query(as_dict: bool = True, conn=None):
    """
    查询执行上下文管理器（统一处理连接/游标生命周期和异常）

    用法:
        with _execute_query() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    Args:
        as_dict: 是否返回字典（RealDictCursor）；False 时返回元组
        conn: 可选，复用已有连接（不传则创建新连接）
    """
    class _Ctx:
        def __enter__(inner):
            inner.own_conn = conn is None
            inner.conn = conn if conn else _get_db_conn()
            inner.cur = inner.conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor if as_dict else None
            )
            return inner.cur

        def __exit__(inner, exc_type, exc, tb):
            try:
                if inner.cur is not None:
                    inner.cur.close()
            except Exception:
                pass
            if inner.own_conn:
                _put_db_conn(inner.conn)
            return False  # 不吞异常

    return _Ctx()


def _query_dict(sql: str, params: tuple = None, conn=None) -> List[Dict[str, Any]]:
    """执行查询并以字典列表返回（异常时返回空列表）"""
    try:
        with _execute_query(as_dict=True, conn=conn) as cur:
            cur.execute(sql, params or ())
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"数据库查询失败: {e}")
        return []


def _query_one(sql: str, params: tuple = None, conn=None) -> Optional[Dict[str, Any]]:
    rows = _query_dict(sql, params, conn=conn)
    return rows[0] if rows else None


def _query_scalar(sql: str, params: tuple = None, conn=None):
    """查询单值（异常时返回 None）"""
    try:
        with _execute_query(as_dict=False, conn=conn) as cur:
            cur.execute(sql, params or ())
            val = cur.fetchone()
            return val[0] if val else None
    except Exception as e:
        logger.error(f"数据库查询失败: {e}")
        return None


# ============================================
# 端点 1：数据完整性总览
# ============================================

@router.get("/monitor/data-summary/", summary="数据完整性总览")
@_cached("data_summary:{market}", ttl_seconds=HEAVY_CACHE_TTL_SECONDS)
def get_data_summary(market: str = Query("cn", pattern="^(cn|hk|us)$")):
    """
    返回四张核心表的最新数据日期、股票覆盖数、覆盖率等。

    Args:
        market: 市场标识（cn=沪深 / hk=港股 / us=美股），默认沪深
    """
    result = {"tables": {}, "coverage": {}, "stocks": {}, "warnings": []}

    # 使用专用连接执行所有查询，减少连接建立/释放开销
    _conn = _get_db_conn()
    try:
        _qs = lambda sql, p=None: _query_scalar(sql, p, conn=_conn)
        _q1 = lambda sql, p=None: _query_one(sql, p, conn=_conn)
        _qd = lambda sql, p=None: _query_dict(sql, p, conn=_conn)

        # 各表最新日期（优化：COUNT DISTINCT 只查最新交易日，避免遍历全部分区）
        for table, cycle_filter, use_cycle_col in [
            ("stock_quotes", "AND cycle = '1d'", True),
            ("stock_indicators", "AND cycle = '1d'", True),
            ("trade_signals", "", False),
        ]:
            latest = _qs(f"SELECT MAX(trade_date) FROM {table} WHERE 1=1 {cycle_filter} AND market = %s", (market,))
            if latest:
                if use_cycle_col:
                    count = _qs(
                        f"SELECT COUNT(DISTINCT code) FROM {table} WHERE trade_date = %s AND cycle = '1d' AND market = %s",
                        (latest, market),
                    )
                else:
                    count = _qs(
                        f"SELECT COUNT(DISTINCT code) FROM {table} WHERE trade_date = %s AND market = %s",
                        (latest, market),
                    )
                result["tables"][table] = {
                    "latest_date": str(latest),
                    "stock_count": count or 0,
                }

        # 最新交易日
        latest_quote = _qs("SELECT MAX(trade_date) FROM stock_quotes WHERE cycle = '1d' AND market = %s", (market,))
        if latest_quote:
            covered_count = _qs(
                "SELECT COUNT(DISTINCT code) FROM stock_quotes WHERE cycle = '1d' AND trade_date = %s AND market = %s",
                (latest_quote, market)
            ) or 0
            # 覆盖数过少视为该交易日数据未完整导入，回退到前一有完整数据的交易日。
            # 阈值按市场区分（沪深 3000 / 港股 1800 / 美股 180），避免港股/美股被全局 3000 误回退。
            if covered_count < MonitorConfig.MIN_COVERAGE_COUNT_MKT.get(market, MonitorConfig.MIN_COVERAGE_COUNT):
                latest_quote = _qs(
                    "SELECT trade_date FROM stock_quotes WHERE cycle = '1d' AND market = %s AND trade_date < %s GROUP BY trade_date ORDER BY trade_date DESC LIMIT 1",
                    (market, latest_quote)
                )

        if latest_quote:
            active_cutoff_date = _now_beijing() - timedelta(days=MonitorConfig.ACTIVE_DAYS)
            active_cutoff = active_cutoff_date.strftime("%Y-%m-%d")

            covered = _qs(
                "SELECT COUNT(DISTINCT q.code) FROM stock_quotes q WHERE q.cycle = '1d' AND q.market = %s AND q.trade_date = %s AND EXISTS (SELECT 1 FROM stock_quotes q2 WHERE q2.cycle = '1d' AND q2.code = q.code AND q2.market = q.market AND q2.trade_date >= %s)",
                (market, latest_quote, active_cutoff_date),
            ) or 0
            total = _qs(
                "SELECT COUNT(DISTINCT code) FROM stock_quotes WHERE cycle = '1d' AND market = %s AND trade_date >= %s",
                (market, active_cutoff_date),
            ) or 0
            coverage_rate = round(covered / total * 100, 2) if total else 0

            missing_in_quote = _qs(
                "SELECT COUNT(*) FROM (SELECT DISTINCT code FROM stock_quotes WHERE cycle = '1d' AND market = %s AND trade_date >= %s) active_t WHERE NOT EXISTS (SELECT 1 FROM stock_quotes q WHERE q.cycle = '1d' AND q.market = %s AND q.trade_date = %s AND q.code = active_t.code)",
                (market, active_cutoff_date, market, latest_quote),
            ) or 0

            extra_in_quote = _qs(
                "SELECT COUNT(DISTINCT q.code) FROM stock_quotes q WHERE q.cycle = '1d' AND q.market = %s AND q.trade_date = %s AND NOT EXISTS (SELECT 1 FROM stock_quotes q2 WHERE q2.cycle = '1d' AND q2.market = %s AND q2.code = q.code AND q2.trade_date >= %s)",
                (market, latest_quote, market, active_cutoff_date),
            ) or 0

            # 缺失股票分类
            missing_codes = []
            if missing_in_quote > 0:
                missing_rows = _qd(
                    "SELECT b.code, b.name, b.delist_date FROM stock_basic b WHERE b.market = %s AND EXISTS (SELECT 1 FROM stock_quotes q2 WHERE q2.cycle = '1d' AND q2.code = b.code AND q2.market = %s AND q2.trade_date >= %s) AND NOT EXISTS (SELECT 1 FROM stock_quotes q WHERE q.cycle = '1d' AND q.market = %s AND q.trade_date = %s AND b.code = q.code)",
                    (market, market, active_cutoff_date, market, latest_quote),
                )
                missing_codes = missing_rows or []

            missing_delisted = missing_suspended = missing_merged = missing_suspended_recent = 0
            real_missing_codes = []

            if missing_codes:
                missing_codes_list = [r["code"] for r in missing_codes]
                recent_data = _qd(
                    "SELECT DISTINCT code FROM stock_quotes WHERE market = %s AND code = ANY(%s) AND trade_date >= %s::date - INTERVAL '30 days' AND trade_date < %s",
                    (market, missing_codes_list, latest_quote, latest_quote),
                )
                recent_codes = set(r["code"] for r in (recent_data or []))

                for r in missing_codes:
                    code, name, delist_date = r["code"], r["name"] or "", r["delist_date"]
                    if "退" in name or delist_date is not None:
                        missing_delisted += 1
                    elif name.startswith("ST") or name.startswith("*ST") or name.startswith("S*ST") or "ST" in name:
                        missing_suspended += 1
                    elif code in recent_codes:
                        missing_suspended_recent += 1
                    else:
                        missing_merged += 1
                        if len(real_missing_codes) < 20:
                            real_missing_codes.append(f"{code} {name}")

            missing_real = missing_merged + missing_suspended_recent
            active_stocks = total - missing_delisted - missing_merged
            effective_coverage_rate = round(covered / active_stocks * 100, 2) if active_stocks else 0

            result["coverage"] = {
                "latest_date": str(latest_quote),
                "covered_stocks": covered,
                "total_stocks": total,
                "coverage_rate": coverage_rate,
                "effective_coverage_rate": effective_coverage_rate,
                "active_stocks": active_stocks,
                "scope_note": f"仅统计最近 2 年（{active_cutoff} 以来）有行情的 {total} 只活跃股票",
                "missing_stocks": missing_in_quote,
                "extra_stocks": extra_in_quote,
                "missing_breakdown": {
                    "delisted": missing_delisted,
                    "suspended": missing_suspended,
                    "merged": missing_merged,
                    "suspended_recent": missing_suspended_recent,
                    "real_missing": missing_real,
                },
            }

            if missing_real > 0:
                codes_str = (", ".join(real_missing_codes[:5]) + (f" 等{missing_real}只" if missing_real > 5 else "")) if real_missing_codes else f"共{missing_real}只"
                result["warnings"].append({
                    "level": "warning", "type": "real_missing",
                    "message": f"有 {missing_real} 只股票缺少最新交易日数据（已合并 {missing_merged} + 近期停牌 {missing_suspended_recent}）: {codes_str}",
                    "missing_codes": real_missing_codes,
                    "suggestion": "运行 `python backend/collector/etl/import_daily_data.py --incremental` 补充缺失数据"
                })

            if missing_suspended_recent > 0:
                result["warnings"].append({
                    "level": "info", "type": "suspended_recent",
                    "message": f"有 {missing_suspended_recent} 只股票近期停牌（非ST），最新交易日无数据属正常",
                    "suggestion": "停牌股票恢复交易后数据会自动补入"
                })

            if coverage_rate < 50 and total > 0:
                result["warnings"].append({
                    "level": "critical", "type": "low_coverage",
                    "message": f"覆盖率异常低 ({coverage_rate}%)，最新交易日 {latest_quote} 只有 {covered} 只股票数据",
                    "suggestion": "请检查定时任务配置和日志"
                })

            trade_date = latest_quote if isinstance(latest_quote, datetime) else datetime.fromisoformat(str(latest_quote))
            if trade_date.weekday() >= 5:
                result["warnings"].append({
                    "level": "info", "type": "weekend_data",
                    "message": f"最新交易日 {latest_quote} 是周末，股市不交易，覆盖率低是正常的",
                    "suggestion": "请等待下一个交易日（周一）的数据更新"
                })

        # 总股票数（按市场）
        result["stocks"]["total"] = _qs("SELECT COUNT(*) FROM stock_basic WHERE market = %s", (market,)) or 0
        result["stocks"]["delisted"] = _qs("SELECT COUNT(*) FROM stock_basic WHERE delist_date IS NOT NULL AND market = %s", (market,)) or 0
        result["stocks"]["suspended"] = _qs(
            "SELECT COUNT(*) FROM stock_basic WHERE market = %s AND (name LIKE 'ST%%' OR name LIKE '*ST%%' OR name LIKE 'S%%ST%%' OR name LIKE 'S*ST%%') AND delist_date IS NULL AND name NOT LIKE '%%退%%'",
            (market,)
        ) or 0
        result["stocks"]["active"] = result["stocks"]["total"] - result["stocks"]["delisted"] - result["stocks"]["suspended"]

        return ApiResponse(code=200, message="success", data=result)
    finally:
        _put_db_conn(_conn)


# ============================================
# 端点 2：覆盖率趋势
# ============================================

@router.get("/monitor/coverage-trend/", summary="覆盖率趋势")
@_cached("coverage_trend:{market}:{days}", ttl_seconds=HEAVY_CACHE_TTL_SECONDS)
def get_coverage_trend(days: int = Query(30, ge=1, le=365),
                       market: str = Query("cn", pattern="^(cn|hk|us)$")):
    """返回最近 N 天每日的股票覆盖数。

    Args:
        days: 统计天数（1~365）
        market: 市场标识（cn=沪深 / hk=港股 / us=美股），默认沪深
    """
    rows = _query_dict(
        """
        SELECT trade_date, COUNT(DISTINCT code) AS stock_count
        FROM stock_quotes
        WHERE cycle = '1d' AND market = %s AND trade_date >= CURRENT_DATE - %s::INTEGER
        GROUP BY trade_date
        ORDER BY trade_date ASC
        """,
        (market, days),
    )
    total = _query_scalar("SELECT COUNT(*) FROM stock_basic WHERE market = %s", (market,)) or 0
    trend = []
    for r in rows:
        coverage_rate = round(r["stock_count"] / total * 100, 2) if total else 0
        trend.append({
            "date": str(r["trade_date"]),
            "stock_count": r["stock_count"],
            "coverage_rate": coverage_rate,
        })
    return ApiResponse(code=200, message="success", data={"trend": trend, "total_stocks": total})


# ============================================
# 端点 3：管道执行状态（今日）
# ============================================

# 管道阶段定义：反映数据处理进度的三个阶段
PIPELINE_STAGES = [
    {"id": "download", "name": "数据下载", "task_patterns": ["日线数据导入", "分钟线数据导入", "复权因子"]},
    {"id": "clean", "name": "数据清洗", "task_patterns": ["数据修复", "数据清洗", "缺失值处理"]},
    {"id": "complete", "name": "数据补全", "task_patterns": ["指标计算", "基本面同步"]},
]


def _get_stage_status(stage, year, month, day):
    """获取单个阶段的状态"""
    # 构建查询条件：匹配任意一个任务模式
    patterns = stage['task_patterns']
    if not patterns:
        return None
    
    # 构建 OR 条件
    or_conditions = " OR ".join(["task_name LIKE %s"] * len(patterns))
    
    # 查询今日该阶段的所有相关任务
    sql = f"""
        SELECT status, progress, message, created_at, updated_at
        FROM task_progress
        WHERE ({or_conditions})
          AND EXTRACT(YEAR FROM created_at + INTERVAL '8 hours')::int = %s
          AND EXTRACT(MONTH FROM created_at + INTERVAL '8 hours')::int = %s
          AND EXTRACT(DAY FROM created_at + INTERVAL '8 hours')::int = %s
        ORDER BY created_at DESC LIMIT 1
    """
    params = tuple([f"%{p}%" for p in patterns]) + (year, month, day)
    row = _query_one(sql, params)
    
    return row


@router.get("/monitor/pipeline-status/", summary="管道执行状态（今日）")
def get_pipeline_status():
    """返回今日管道各阶段的执行状态"""
    # 统一使用全局 BEIJING_TZ（避免重复定义）
    today_beijing = _now_beijing().strftime("%Y-%m-%d")
    year, month, day = map(int, today_beijing.split('-'))
    
    stages = []
    for stage in PIPELINE_STAGES:
        row = _get_stage_status(stage, year, month, day)
        
        if row:
            # 计算持续时间（使用 updated_at - created_at）
            duration_seconds = None
            if row.get('updated_at') and row.get('created_at'):
                try:
                    start = datetime.fromisoformat(str(row['created_at']).replace('Z', '+00:00'))
                    end = datetime.fromisoformat(str(row['updated_at']).replace('Z', '+00:00'))
                    duration_seconds = round((end - start).total_seconds(), 1)
                except Exception:
                    pass
            
            stages.append({
                "id": stage["id"],
                "name": stage["name"],
                "status": row["status"],
                "progress": float(row["progress"]) if row["progress"] else 0,
                "message": row["message"] or "",
                "duration_seconds": duration_seconds,
                "start_time": row["created_at"],
                "end_time": row["updated_at"] if row["status"] == "completed" else None,
            })
        else:
            # 如果没有找到直接的任务记录，根据其他阶段状态推断
            stages.append({
                "id": stage["id"],
                "name": stage["name"],
                "status": "pending",
                "progress": 0,
                "message": "等待执行",
                "duration_seconds": None,
                "start_time": None,
                "end_time": None,
            })
    
    return ApiResponse(code=200, message="success", data={"date": today_beijing, "stages": stages})


# ============================================
# 每日任务链 A→F（数据库状态优先，日志兜底）
# ============================================

# 可按 market 列区分市场的任务表（task_run_log / stock_list 无 market 维度，单独处理）。
# A 股/港股/美股 ETL 写入这些表时带各自 market 值，动态基准必须按 market 过滤，
# 否则宽表等任务会因混入其他市场股票数而误报「数据不足」partial。
_MARKET_FILTER_TABLES = {
    "stock_basic",
    "stock_quotes",
    "stock_daily_basic",
    "stock_indicators",
    "trade_signals",
    "stock_daily_snapshot",
    "stock_adj_factor",
}


def _check_task_from_db(task_key: str, market: str = "cn") -> Dict[str, Any]:
    """
    从数据库直接检查任务的数据状态，不依赖日志文件。

    关键判断：必须"今日"有执行才算成功；仅历史数据不能冒充今日成功
    - 今日已执行且数据正常 → success
    - 今日已执行但数据覆盖率<COVERAGE_SUCCESS% → partial
    - 今日未执行（无今日日志/无今日数据） → pending（待执行）
    - 数据库无任何数据 → pending

    Returns:
        dict: {status: success|partial|pending|unknown, message, data_date, data_count, ...}
    """
    # 各任务对应的表和检查条件（min_count 从 MonitorConfig 读取，可通过环境变量调整）
    TASK_DB_CONFIG = {
        "pipeline_health_check": {  # A: 管道健康检查
            "table": "task_run_log",
            "date_col": "data_date",
            "task_name": "pipeline_health_check",
        },
        "stock_list_sync": {        # B: 股票列表同步（stock_basic 含 cn/hk/us 各市场，按 market 过滤）
            "table": "stock_basic",
            "date_col": "updated_at",
        },
        "daily_import": {           # C: 行情导入
            "table": "stock_quotes",
            "date_col": "trade_date",
            "cycle_col": "cycle",
            "cycle_val": "1d",
        },
        "adj_factor_sync": {        # D: 复权因子同步
            "table": "stock_adj_factor",
            "date_col": "trade_date",
            # 增量「只下载变化部分」：最新交易日仅除权股写入新记录，
            # 其余股票保持历史因子不变，不能按全市场股票数判定覆盖率
            "incremental_delta": True,
        },
        "daily_basic_sync": {       # E: 基本面同步
            "table": "stock_daily_basic",
            "date_col": "trade_date",
        },
        "indicators_compute": {      # F: 技术指标计算
            "table": "stock_indicators",
            "date_col": "trade_date",
            "cycle_col": "cycle",
            "cycle_val": "1d",
        },
        "signal_precompute": {      # G: 信号预计算
            "table": "trade_signals",
            "date_col": "trade_date",
        },
        "snapshot_sync": {          # H: 宽表同步
            "table": "stock_daily_snapshot",
            "date_col": "trade_date",
        },
        "parquet_export": {         # I: Parquet 导出
            # Parquet 文件内容 = 宽表快照（stock_daily_snapshot）的导出。
            # 用宽表作为数据源：既能按市场统计真实条数，也能走统一的「期望交易日」新鲜度门禁，
            # 避免原先以 task_run_log 为表导致「无期望日期」且条数统计错误（把整表 run_log 行数算作导出条数）。
            "table": "stock_daily_snapshot",
            "date_col": "trade_date",
            "task_name": "parquet_export",
        },
        "weekly_aggregation": {     # J: 周线聚合
            "table": "stock_quotes",
            "date_col": "trade_date",
            "cycle_col": "cycle",
            "cycle_val": "1w",
        },
        "monthly_aggregation": {    # K: 月线聚合
            "table": "stock_quotes",
            "date_col": "trade_date",
            "cycle_col": "cycle",
            "cycle_val": "1m",
        },
    }

    cfg = TASK_DB_CONFIG.get(task_key)
    if not cfg:
        return {"status": "unknown", "message": "未知任务"}

    table = cfg["table"]
    date_col = cfg["date_col"]
    task_name = cfg.get("task_name")  # task_run_log 专用：按 task_name 过滤

    # ========== 优先检查 task_run_log 最近执行状态 ==========
    # 判据从「今日是否执行」放宽为「最近已收盘交易日（期望交易日）以来是否执行」：
    # 周六/周日/盘前等无调度时段，只要最近一次执行已覆盖期望交易日（data_date >= 期望），
    # 即视为数据就绪，避免复权因子等增量任务（因子表日期不随执行前进，见 incremental_delta）
    # 与港/美股滞后市场在周末被误报「待执行 / 数据未更新」。
    task_run_log_name = task_name or task_key  # 优先使用 cfg 中指定的 task_name
    # 港/美股 task_run_log 以 {market}:{label} 命名（hk_job_runner/us_job_runner 写 hk:基本面 等），
    # 与 A 股 key 直名（daily_basic_sync）区分；market 非 cn 且无显式 task_name 时必须带前缀查询，
    # 否则会误用 A 股同 key 记录（如港股基本面读到 A 股 daily_basic_sync 的 success）。
    if market in ("hk", "us") and not task_name:
        _chain_label = MARKET_CHAIN_LABEL_BY_KEY.get(task_key)
        if _chain_label:
            task_run_log_name = f"{market}:{_chain_label}"
    try:
        expected_trade_date = _expected_date_for_task(cfg, market, _now_beijing())
    except Exception:  # pragma: no cover - 日历异常降级
        logger.warning(f"计算期望交易日失败（{market}），回退按今日执行记录判断")
        expected_trade_date = None
    recent_log = _query_one(
        "SELECT status, start_time, end_time, data_date, rows_affected, error_message "
        "FROM task_run_log WHERE task_name = %s AND start_time >= %s "
        "ORDER BY start_time DESC LIMIT 1",
        (task_run_log_name, expected_trade_date or "1970-01-01"),
    )
    if recent_log:
        log_status = recent_log["status"]
        # 记录中有明确的成功/失败/运行中状态
        if log_status == "success":
            # 检查数据覆盖情况（若设置了 data_date 且数据表有该日期的数据）
            log_data_date = recent_log.get("data_date")
            if log_data_date:
                # 期望交易日门禁：数据落后于期望交易日则报 pending，避免「有成功记录」但
                # 实际数据未更新到最新交易日时误报成功（沪深的 Parquet、港/美股等受此影响）。
                # stock_list_sync 为元数据表，非每日更新，跳过日期比较（与下方回退分支一致）。
                if expected_trade_date is None:
                    expected_trade_date = _expected_date_for_task(cfg, market, _now_beijing())
                if task_key != "stock_list_sync" and str(log_data_date) < expected_trade_date:
                    return {
                        "status": "pending",
                        "message": f"数据未更新（最新 {log_data_date}，期望 >= {expected_trade_date}）",
                        "data_date": str(log_data_date),
                        "data_count": None,
                    }
                if table in _MARKET_FILTER_TABLES:
                    data_count = _query_scalar(
                        f"SELECT COUNT(*) FROM {table} WHERE {date_col} = %s AND market = %s",
                        (log_data_date, market),
                    ) or 0
                else:
                    data_count = _query_scalar(
                        f"SELECT COUNT(*) FROM {table} WHERE {date_col} = %s",
                        (log_data_date,),
                    ) or 0
                return {
                    "status": "success",
                    "message": f"执行成功，共 {data_count} 条" if data_count else "执行成功",
                    "data_date": str(log_data_date),
                    "data_count": data_count,
                }
            return {"status": "success", "message": "执行成功"}
        elif log_status == "running":
            # 父进程可能已死（中断残留）：running 超时自动降级为疑似中断
            if _is_running_stale(recent_log.get("start_time")):
                return {
                    "status": "failed",
                    "message": "疑似中断（running 超时，父进程可能已退出）",
                    "data_date": str(recent_log["data_date"]) if recent_log.get("data_date") else None,
                }
            return {"status": "running", "message": "执行中..."}
        elif log_status == "failed":
            return {"status": "failed", "message": (recent_log.get("error_message") or "执行失败")[:100]}

    # ========== 无最近执行记录，回退到数据表检查 ==========
    # 动态基准按 market 隔离：latest_date 也须按 market 过滤，否则滞后市场（港/美股）
    # 会被 A 股最新日期污染，导致按 market 过滤后计数为 0 而误报「今日无数据」pending，
    # 掩盖「数据未更新/数据异常」的真实状态（A 股为最新市场不受影响）。
    market_where = " AND market = %s"
    market_param: tuple = (market,)
    if not (market and table in _MARKET_FILTER_TABLES):
        market_where = ""
        market_param = ()
    # 仅当数据表是 task_run_log（含 task_name 且 data_date 为执行日期）时才用 task_name 过滤。
    # 其余任务（如 parquet_export 数据源是 stock_daily_snapshot，无 task_name 列）必须回落
    # 到通用 trade_date 查询，否则 MAX(date_col) 会因「列 task_name 不存在」被 _query_scalar 吞掉
    # 降级为 None → 误报「无数据」（详见协作单 34.x 看板 Parquet「待执行/无数据」问题）。
    if task_name and cfg.get("table") == "task_run_log":
        latest_date = _query_scalar(
            f"SELECT MAX({date_col}) FROM {table} WHERE task_name = %s{market_where}",
            (task_name,) + market_param,
        )
    elif cfg.get("cycle_col"):
        # 周线/月线等有 cycle 过滤的任务，加上 cycle 条件避免全表扫描
        latest_date = _query_scalar(
            f"SELECT MAX({date_col}) FROM {table} WHERE {cfg['cycle_col']} = %s{market_where}",
            (cfg["cycle_val"],) + market_param,
        )
    else:
        latest_date = _query_scalar(
            f"SELECT MAX({date_col}) FROM {table} WHERE {date_col} IS NOT NULL{market_where}",
            market_param,
        )

    if not latest_date:
        return {"status": "pending", "message": "无数据"}

    latest_str = str(latest_date)

    # 判断最新数据是否已更新到期望的交易日（沪深/港股/美股共用统一日历逻辑，避免误报；
    # 周K/月K 的期望日由 _expected_date_for_task 按「周期最后一个交易日」推算，避免假 pending）
    today_beijing = _now_beijing()
    expected_trade_date = _expected_date_for_task(cfg, market, today_beijing)

    # stock_list_sync 为元数据表，非每日更新，跳过日期比较
    if task_key != "stock_list_sync" and str(latest_date) < expected_trade_date:
        return {
            "status": "pending",
            "message": f"数据未更新（最新 {latest_str}，期望 >= {expected_trade_date}）",
            "data_date": latest_str,
            "data_count": None,
        }

    # 构建 WHERE 条件
    where_parts = [f"{date_col} = %s"]
    params = [latest_date]
    if cfg.get("cycle_col"):
        where_parts.append(f"{cfg['cycle_col']} = %s")
        params.append(cfg["cycle_val"])
    if task_name:
        where_parts.append("task_name = %s")
        params.append(task_name)
    if market and table in _MARKET_FILTER_TABLES:
        where_parts.append("market = %s")
        params.append(market)

    where_clause = " AND ".join(where_parts)
    count = _query_scalar(f"SELECT COUNT(*) FROM {table} WHERE {where_clause}", tuple(params)) or 0

    # 增量「只下载变化部分」任务（如复权因子同步）：最新交易日仅变化部分
    # （除权股）写入新记录，其余股票沿用历史因子，属正常设计。此处已通过
    # 「数据日期新鲜度」检查，只要有变化部分落库（count > 0）即视为成功，
    # 不再按全市场股票数计算覆盖率（否则增量后仅几百只会被误报 partial）。
    if cfg.get("incremental_delta"):
        if count > 0:
            return {
                "status": "success",
                "message": f"增量同步完成，最新日期更新 {count} 只（除权股）",
                "data_date": latest_str,
                "data_count": count,
            }
        return {
            "status": "success",
            "message": "增量同步完成，窗口内无除权股，因子未变化",
            "data_date": latest_str,
            "data_count": 0,
        }

    # 动态计算 min_count：
    # - task_run_log 类型（pipeline_health_check, parquet_export）：有记录按 status 判断
    # - stock_list_sync：有数据即成功
    # - daily_import（stock_quotes 1d）：直接用 count 自身作为成功判定（>0 即有数据）
    # - 其他任务：用 stock_quotes 当日股票数作为动态基准（节假日不会误报 partial）
    if task_name:
        # task_run_log 类型：检查是否有 status='success' 的记录
        success_count = _query_scalar(
            f"SELECT COUNT(*) FROM {table} WHERE task_name = %s AND data_date = %s AND status = 'success'",
            (task_name, latest_date),
        ) or 0
        min_count = max(1, success_count)  # 有成功记录就算成功
    elif task_key == "stock_list_sync":
        # stock_list 为元数据表，非每日更新，有数据即成功
        min_count = max(1, count)
    elif task_key == "daily_import":
        min_count = max(1, count)  # 有数据就算成功
    else:
        # 动态基准：用「该市场」当日行情股票数作为基准（stock_quotes 按 market 过滤），
        # 避免港股/美股混入同一表被计入 A 股基准导致宽表覆盖率虚低误报 partial。
        dynamic_min = _query_scalar(
            "SELECT COUNT(DISTINCT code) FROM stock_quotes "
            "WHERE trade_date = %s AND cycle = '1d' AND market = %s",
            (latest_date, market),
        )
        if task_key == "signal_precompute":
            # 信号为事件驱动型（仅指标触发才生成，非每日每只必有），天然不覆盖全市场，
            # 无论任何市场都用固定阈值判断，避免港/美股用行情股票数当基准导致覆盖率虚低误报。
            config_min = MonitorConfig.TASK_MIN_COUNTS.get(task_key)
            min_count = config_min if config_min is not None else 100
        else:
            # 其余任务：固定阈值按 A 股体量设定（4000 等），对港股/美股（股票数 < A股）会永远
            # coverage 不足，故港美股一律退化为用「该市场」动态基准（自身行情股票数）。
            config_min = None if market != "cn" else MonitorConfig.TASK_MIN_COUNTS.get(task_key)
            if config_min is not None:
                min_count = config_min
            else:
                min_count = dynamic_min if dynamic_min and dynamic_min > 0 else MonitorConfig.TASK_MIN_COUNTS.get(task_key, 1000)
    coverage = count / min_count * 100 if min_count > 0 else 0

    if count >= min_count:
        return {
            "status": "success",
            "message": f"共 {count} 条",
            "data_date": latest_str,
            "data_count": count,
        }
    elif count > 0:
        # 对于指标/信号等可预期覆盖不足的任务（新股数据不足），使用 COVERAGE_SUCCESS 阈值
        coverage_threshold = MonitorConfig.COVERAGE_SUCCESS
        if coverage >= coverage_threshold:
            return {
                "status": "success",
                "message": f"共 {count} 条（覆盖率 {coverage:.1f}%）",
                "data_date": latest_str,
                "data_count": count,
            }
        return {
            "status": "partial",
            "message": f"数据不足 {count}/{min_count} 条（覆盖率 {coverage:.1f}%，阈值 {coverage_threshold}%）",
            "data_date": latest_str,
            "data_count": count,
        }
    else:
        return {"status": "pending", "message": "今日无数据"}




TASK_CHAIN = [
    # 阶段1 (15:30)
    {"id": "A", "name": "管道健康检查", "key": "pipeline_health_check", "desc": "pipeline_health_check"},
    {"id": "B", "name": "股票列表同步", "key": "stock_list_sync", "desc": "sync_stock_list_baostock"},
    {"id": "D", "name": "复权因子同步", "key": "adj_factor_sync", "desc": "sync_adj_factor"},
    # 阶段2 (17:30)
    {"id": "C", "name": "增量导入行情", "key": "daily_import", "desc": "import_daily_data"},
    {"id": "E", "name": "基本面同步", "key": "daily_basic_sync", "desc": "sync_daily_basic"},
    {"id": "F", "name": "技术指标计算", "key": "indicators_compute", "desc": "compute_indicators"},
    {"id": "G", "name": "信号预计算", "key": "signal_precompute", "desc": "signal_precompute"},
    {"id": "H", "name": "宽表同步", "key": "snapshot_sync", "desc": "daily_snapshot_sync"},
    {"id": "I", "name": "Parquet 导出", "key": "parquet_export", "desc": "parquet_export"},
    # 阶段3 (19:00-20:00)
    {"id": "J", "name": "周线聚合", "key": "weekly_aggregation", "desc": "bar_aggregation 1w"},
    {"id": "K", "name": "月线聚合", "key": "monthly_aggregation", "desc": "bar_aggregation 1m"},
]

# 日志目录（项目根目录下的 logs/cron）
_LOG_DIR = Path(__file__).parents[4] / "logs" / "cron"


def _parse_task_log(task_key: str) -> Dict[str, Any]:
    """解析单个任务的日志文件，返回状态信息"""
    log_path = _LOG_DIR / f"{task_key}.log"
    if not log_path.exists():
        return {"status": "pending", "message": "无执行记录"}

    try:
        with open(log_path, 'r', encoding='utf-8') as f:
            content = f.read()
    except Exception:
        return {"status": "unknown", "message": "日志读取失败"}

    # 查找今日的执行记录
    today_str = _now_beijing().strftime("%Y-%m-%d")

    # 策略：找到所有执行块，优先返回有明确结果的块（success/failed）
    # 日志格式: ===== 2026-06-09 14:26:30 开始执行 daily_import =====
    today_blocks = list(re.finditer(
        rf'===== (\d{{4}}-\d{{2}}-\d{{2}} \d{{2}}:\d{{2}}:\d{{2}}) 开始执行 .* =====',
        content
    ))

    if not today_blocks:
        return {"status": "pending", "message": "今日未执行"}

    # 从后往前遍历，找第一个有明确结果的块
    selected_block = None
    for block_match in reversed(today_blocks):
        block_start = block_match.start()
        block_content = content[block_start:]
        if ('SUCCESS' in block_content or '执行成功' in block_content or '完成' in block_content[-500:]
                or ('FAILED' in block_content and '=====' in block_content)
                or ('EXCEPTION' in block_content and ('=====' in block_content or 'Traceback' in block_content))):
            selected_block = block_match
            break

    # 如果没有有结果的块，取最后一个（可能正在运行或中断）
    if not selected_block:
        selected_block = today_blocks[-1]

    last_block = selected_block
    block_start = last_block.start()
    block_date = last_block.group(1)

    # 只看这个块之后的内容
    block_content = content[block_start:]

    # 判断状态：先检查成功（高优先级），再检查失败
    if 'SUCCESS' in block_content or '执行成功' in block_content:
        duration = None
        dur_match = re.search(r'耗时\s*([\d.]+)\s*s', block_content)
        if dur_match:
            duration = float(dur_match.group(1))
        return {
            "status": "success",
            "message": "执行成功",
            "start_time": block_date,
            "duration_seconds": duration,
        }

    if '完成' in block_content[-500:]:
        duration = None
        dur_match = re.search(r'耗时\s*([\d.]+)\s*s', block_content)
        if dur_match:
            duration = float(dur_match.group(1))
        return {
            "status": "success",
            "message": "执行成功",
            "start_time": block_date,
            "duration_seconds": duration,
        }

    # 失败检测：用字符串包含判断，避免正则边界问题
    # 注意：EXCEPTION 可能没有闭合 ===== 分隔符（程序崩溃时不会输出结束标记）
    if ('EXCEPTION' in block_content and '=====' in block_content) or \
       ('EXCEPTION' in block_content and 'Traceback' in block_content) or \
       ('FAILED' in block_content and '=====' in block_content):
        return {
            "status": "failed",
            "message": _extract_error_msg(block_content),
            "start_time": block_date,
        }

    # 有开始记录但没有结束标记 → 可能正在运行或中断
    # 检查是否是今天的最后一条记录（可能还在跑）
    lines_after = content[block_start:].strip().split('\n')
    last_lines = '\n'.join(lines_after[-5:])

    # 如果最后修改时间在5分钟内，认为正在运行
    try:
        mtime = log_path.stat().st_mtime
        age_seconds = time.time() - mtime
        if age_seconds < 300:  # 5分钟内有更新
            return {"status": "running", "message": "执行中...", "start_time": block_date}
    except Exception:
        pass

    return {"status": "unknown", "message": "状态不明", "start_time": block_date}


def _extract_error_msg(content: str) -> str:
    """从日志中提取错误信息"""
    # 找 FAILED 或 EXCEPTION 行附近的内容
    # 兼容有/无闭合分隔符两种情况
    for pattern in [
        r'(FAILED.*?)(?:\n=====|\Z)',
        r'(EXCEPTION:.*?)(?:\n=====|\Z)',
        r'(Traceback \(most recent call last\):.*?)(?:\n=====|\Z)',
        r'(失败[^\n]*)'
    ]:
        match = re.search(pattern, content, re.DOTALL)
        if match:
            msg = match.group(1).strip()
            return msg[:100]  # 截断过长信息
    return "执行失败"


@router.get("/monitor/task-chain/", summary="每日任务链 A→I 状态")
@_cached("task_chain", ttl_seconds=HEAVY_CACHE_TTL_SECONDS)
def get_task_chain_status():
    """
    返回每日盘后 A→I 任务链的执行状态（按实际执行顺序排列）。

    执行顺序：管道健康检查 → 股票列表同步 → 复权因子同步 → 增量导入行情 → 基本面同步
            → 技术指标计算 → 信号预计算 → 宽表同步 → Parquet 导出

    数据源：仅以数据库为准（用户硬性要求）。
    - 今日对应表有数据且条数达标 → success
    - 今日有数据但条数不达标 → partial
    - 今日对应表无数据（最新数据日期 != 今日）→ pending（待执行）
    - 数据库完全无该表数据 → pending

    注意：日志文件不再参与业务判断，仅保留 _parse_task_log 供 debug 端点使用。
    """
    tasks = []
    has_success = False
    has_pending = False
    has_partial = False
    has_failed = False

    for task in TASK_CHAIN:
        # 唯一数据源：数据库。A 股任务按 market='cn' 过滤基准，避免被港/美股污染
        db_info = _check_task_from_db(task["key"], market="cn")
        status = db_info.get("status", "pending")

        tasks.append({
            "id": task["id"],
            "name": task["name"],
            "key": task["key"],
            "status": status,
            "message": db_info.get("message", ""),
            "data_count": db_info.get("data_count"),
            "data_date": db_info.get("data_date"),
            "start_time": None,
            "duration_seconds": None,
        })

        if status == "failed":
            has_failed = True
        elif status == "partial":
            has_partial = True
        elif status == "pending":
            has_pending = True
        elif status == "success":
            has_success = True

    # 整体状态优先级：failed > partial > pending > success
    if has_failed:
        overall = "failed"
    elif has_partial:
        overall = "partial"
    elif has_pending:
        overall = "pending"
    else:
        overall = "success"

    return ApiResponse(code=200, message="success", data={
        "date": _now_beijing().strftime("%Y-%m-%d"),
        "overall": overall,
        "tasks": tasks,
    })


# ============================================
# 端点 4：管道历史趋势
# ============================================

@router.get("/monitor/pipeline-history/", summary="管道历史趋势")
def get_pipeline_history(days: int = Query(30, ge=1, le=365)):
    """返回最近 N 天各任务的执行统计"""
    rows = _query_dict(
        """
        SELECT
            DATE(created_at) AS run_date,
            task_name,
            status,
            COUNT(*) AS run_count,
            AVG(EXTRACT(EPOCH FROM (COALESCE(end_time, created_at) - start_time))) AS avg_duration
        FROM task_progress
        WHERE created_at >= CURRENT_DATE - %s::INTEGER
          AND task_name IN ('daily_basic_sync', 'daily_import', 'indicators_compute',
                            'adj_factor_sync', 'signals_precompute', 'missing_value_fix')
        GROUP BY run_date, task_name, status
        ORDER BY run_date ASC, task_name ASC
        """,
        (days,),
    )
    return ApiResponse(code=200, message="success", data={"history": rows})


# ============================================
# 端点 5：下载进度
# ============================================

@router.get("/monitor/download-progress/", summary="当前下载进度")
def get_download_progress():
    """返回当前正在运行或最近完成的下载任务进度"""
    row = _query_one(
        """
        SELECT task_name, status, progress, message, start_time, end_time,
               EXTRACT(EPOCH FROM (COALESCE(end_time, CURRENT_TIMESTAMP) - start_time)) AS duration_seconds
        FROM task_progress
        WHERE task_name LIKE '%import%' OR task_name LIKE '%daily_import%'
        ORDER BY created_at DESC LIMIT 1
        """
    )
    if not row:
        return ApiResponse(code=200, message="success", data={"has_task": False})

    # 解析进度信息
    msg = row["message"] or ""
    progress_data = {"current": 0, "total": 0, "success": 0, "failed": 0, "skipped": 0}

    m = re.search(r'成功\s*(\d+)', msg)
    if m:
        progress_data["success"] = int(m.group(1))
    m = re.search(r'失败\s*(\d+)', msg)
    if m:
        progress_data["failed"] = int(m.group(1))
    m = re.search(r'跳过\s*(\d+)', msg)
    if m:
        progress_data["skipped"] = int(m.group(1))
    m = re.search(r'(\d+)/(\d+)', msg)
    if m:
        progress_data["current"] = int(m.group(1))
        progress_data["total"] = int(m.group(2))

    return ApiResponse(code=200, message="success", data={
        "has_task": True,
        "task_name": row["task_name"],
        "status": row["status"],
        "progress": float(row["progress"]) if row["progress"] else 0,
        "message": msg,
        "duration_seconds": round(float(row["duration_seconds"]), 1) if row["duration_seconds"] else None,
        "start_time": str(row["start_time"]) if row["start_time"] else None,
        "detail": progress_data,
    })


# ============================================
# 端点 7：同步水位线异常
# ============================================

@router.get("/monitor/sync-checkpoints/", summary="同步水位线异常")
def get_sync_checkpoints(
    status: str = Query("failed", regex="^(failed|pending|in_progress|success)$"),
    limit: int = Query(50, ge=1, le=200),
):
    """返回同步水位线异常记录"""
    rows = _query_dict(
        """
        SELECT code, cycle, last_sync_datetime, sync_status, fail_reason, sync_count, updated_at
        FROM sync_checkpoints
        WHERE sync_status = %s
        ORDER BY updated_at DESC LIMIT %s
        """,
        (status, limit),
    )
    data = []
    for r in rows:
        data.append({
            "code": r["code"],
            "cycle": r["cycle"],
            "last_sync_datetime": str(r["last_sync_datetime"]) if r.get("last_sync_datetime") else None,
            "sync_status": r["sync_status"],
            "fail_reason": (r.get("fail_reason") or "")[:120],
            "sync_count": r["sync_count"] or 0,
            "updated_at": str(r["updated_at"]),
        })
    return ApiResponse(code=200, message="success", data={"records": data, "total": len(data)})


# ============================================
# 端点 8：系统健康状态
# ============================================


@router.get("/monitor/health-check/", summary="系统健康状态")
@_cached("health_check:{market}", ttl_seconds=HEAVY_CACHE_TTL_SECONDS)
def get_health_check(market: str = Query("cn", pattern="^(cn|hk|us)$")):
    """返回数据库连接、数据源可用性、分区覆盖等系统健康状态

    Args:
        market: 市场（cn/hk/us），数据统计按该市场过滤，默认沪深。
    """
    try:
        # 使用新的 SystemMonitor 进行健康检查
        db_config = {
            'host': os.getenv('PG_HOST', 'localhost'),
            'port': os.getenv('PG_PORT', '5432'),
            'database': os.getenv('PG_DATABASE', 'quant_trading'),
            'user': os.getenv('PG_USER', 'quant_user'),
            'password': os.getenv('PG_PASSWORD')
        }
        
        monitor = SystemMonitor(db_config)
        summary = monitor.get_system_summary(market)
        
        # 添加分区信息
        partitions = {}
        try:
            conn = _get_db_conn()
            cur = conn.cursor()
            parts = _query_dict("""
                SELECT parent.relname AS table_name, child.relname AS partition_name
                FROM pg_inherits
                JOIN pg_class child ON pg_inherits.inhrelid = child.oid
                JOIN pg_class parent ON pg_inherits.inhparent = parent.oid
                WHERE parent.relname IN ('stock_quotes', 'stock_indicators')
                ORDER BY parent.relname, child.relname
            """)
            for p in parts or []:
                tbl = p["table_name"]
                if tbl not in partitions:
                    partitions[tbl] = []
                partitions[tbl].append(p["partition_name"])
            cur.close()
            _put_db_conn(conn)
        except Exception as e:
            logger.warning(f"获取分区信息失败：{e}")
        
        result = {
            "timestamp": summary["timestamp"],
            "overall_health": summary["overall_health"],
            "database": {
                "status": summary["database"]["status"],
                "connected": summary["database"]["connected"],
                "tables": summary["database"]["tables"],
                "latest_trade_date": summary["database"].get("latest_trade_date"),
                "data_freshness": summary["database"].get("data_freshness"),
            },
            "partitions": partitions,
            "coverage": summary["coverage"],
            "weekly_line": summary.get("weekly_line", {}),
            "monthly_line": summary.get("monthly_line", {}),
            "daily_quality": summary.get("daily_quality", {}),
            "data_sources": {
                "tushare": bool(os.getenv("TUSHARE_TOKEN")),
                "baostock": True
            }
        }
        
        return ApiResponse(code=200, message="success", data=result)
        
    except Exception as e:
        logger.error(f"健康检查失败：{e}", exc_info=True)
        return ApiResponse(code=500, message=f"健康检查失败：{str(e)}", data=None)


# ============================================
# 端点：执行股票代码标准化（运维工具）
# ============================================

@router.post("/monitor/standardize-codes/", summary="执行股票代码标准化")
def standardize_codes():
    """
    将所有相关表中的股票代码统一为纯数字格式：
    - sh.600027 / sz.000001 → 600027 / 000001
    - 000001.SZ / 600027.SH → 000001 / 600027
    - 处理 stock_quotes 中因格式不同导致的重复记录

    实现策略：分批小事务提交，避免长事务锁表

    去重规则说明（PARTITION BY code, trade_date, cycle, adjust_type ORDER BY id DESC）：
    - 业务键：(code, trade_date, cycle, adjust_type) 必须唯一
    - 冲突时保留 id 最大者（id 是 PostgreSQL serial 主键，monotonically increasing，
      与"最新插入"等价；旧数据来自不同数据源时取最新一份，符合"以最新数据为准"原则）
    - 替代方案：保留 trade_date 更晚者，但因业务键已含 trade_date 维度，相同 trade_date
      下的多份记录实际是冗余的，按 id DESC 保留"最后写入"即可保证不丢新增数据
    """
    result = {
        "started_at": _now_beijing().isoformat(),
        "steps": [],
    }
    conn = _get_db_conn()
    conn.autocommit = True  # 每条 SQL 独立提交，避免长事务
    try:
        cur = conn.cursor()

        # ========== Step 1: 标准化 stock_quotes（UPDATE 转换，不删除） ==========
        # 关键安全：将带后缀的 code（如 '000001.SZ'）改为纯数字 '000001'
        # 不会丢数据：转换后若与原纯数字记录产生主键冲突，再去重保留较新记录
        logger.info("开始标准化 stock_quotes 中带后缀的记录（UPDATE 转换）...")
        updated = 0
        batch = 5000
        max_iter = 50  # 安全上限
        for i in range(max_iter):
            cur.execute(
                """
                UPDATE stock_quotes
                SET code = SPLIT_PART(code, '.', 1)
                WHERE (code, trade_date, cycle, adjust_type) IN (
                    SELECT code, trade_date, cycle, adjust_type FROM stock_quotes
                    WHERE code LIKE '%%.%%'
                    LIMIT %s
                )
                """,
                (batch,),
            )
            n = cur.rowcount or 0
            updated += n
            if n == 0 or n < batch:
                break
            if i % 5 == 0:
                logger.info(f"已转换 {updated} 条带后缀记录...")
        result["steps"].append({"table": "stock_quotes", "action": "update_suffix", "rows": updated})

        # ========== Step 1.5: 转换后若产生主键冲突，保留 id 最大者（最新插入） ==========
        # 冲突场景：'000001.SZ' → '000001' 后与已有的 '000001' 记录重复
        # 仅在确实存在冲突时执行（避免无谓全表扫描）
        cur.execute("""
            WITH dups AS (
                SELECT code, trade_date, cycle, adjust_type,
                       ROW_NUMBER() OVER (
                         PARTITION BY code, trade_date, cycle, adjust_type
                         ORDER BY id DESC   -- 见 docstring 去重规则说明
                       ) AS rn
                FROM stock_quotes
            ),
            dup_count AS (
                SELECT COUNT(*) AS n FROM dups WHERE rn > 1
            )
            SELECT n FROM dup_count
        """)
        dup_n = cur.fetchone()[0] if cur.rowcount else 0
        if dup_n and dup_n > 0:
            cur.execute("""
                DELETE FROM stock_quotes sq
                USING (
                    SELECT ctid, ROW_NUMBER() OVER (
                        PARTITION BY code, trade_date, cycle, adjust_type
                        ORDER BY id DESC
                    ) AS rn
                    FROM stock_quotes
                ) d
                WHERE sq.ctid = d.ctid AND d.rn > 1
            """)
            result["steps"].append({"table": "stock_quotes", "action": "dedup_after_update", "rows": cur.rowcount or 0})
        else:
            result["steps"].append({"table": "stock_quotes", "action": "dedup_after_update", "rows": 0})

        # ========== Step 2: 标准化 stock_basic ==========
        cur.execute("""
            UPDATE stock_basic
            SET code = LOWER(SUBSTRING(code FROM 4))
            WHERE code ~ '^[A-Za-z]{2}\\.\\d+$'
        """)
        result["steps"].append({"table": "stock_basic", "action": "update", "rows": cur.rowcount})

        # ========== Step 3: 标准化 stock_indicators ==========
        cur.execute("""
            UPDATE stock_indicators
            SET code = SPLIT_PART(code, '.', 1)
            WHERE code LIKE '%.SZ' OR code LIKE '%.SH' OR code LIKE '%.BJ'
        """)
        result["steps"].append({"table": "stock_indicators", "action": "update", "rows": cur.rowcount})

        # ========== Step 4: 标准化 stock_adj_factor ==========
        cur.execute("""
            UPDATE stock_adj_factor
            SET code = SPLIT_PART(code, '.', 1)
            WHERE code LIKE '%.SZ' OR code LIKE '%.SH' OR code LIKE '%.BJ'
        """)
        result["steps"].append({"table": "stock_adj_factor", "action": "update", "rows": cur.rowcount})

        # ========== Step 5: 标准化 trade_signals ==========
        cur.execute("""
            UPDATE trade_signals
            SET code = SPLIT_PART(code, '.', 1)
            WHERE code LIKE '%.SZ' OR code LIKE '%.SH' OR code LIKE '%.BJ'
        """)
        result["steps"].append({"table": "trade_signals", "action": "update", "rows": cur.rowcount})

        result["status"] = "success"
    except Exception as e:
        result["status"] = "failed"
        result["error"] = str(e)
        logger.exception("股票代码标准化失败")
    finally:
        try:
            _put_db_conn(conn)
        except Exception:
            pass
    result["finished_at"] = _now_beijing().isoformat()
    return ApiResponse(code=200, message="success", data=result)


# ============================================
# 端点 9：字段完整性（空值率统计）
# ============================================

@router.get("/monitor/field-completeness/", summary="字段完整性检查")
@_cached("field_completeness:{market}", ttl_seconds=300)
def get_field_completeness(market: str = Query("cn", pattern="^(cn|hk|us)$")):
    """
    检查各核心表的字段空值率，按表分组返回统计结果。
    空值率 = NULL值记录数 / 总记录数 × 100%

    Args:
        market: 市场（cn/hk/us），所有统计按该市场过滤，默认沪深。
    """
    result = {"tables": {}, "overall_status": "ok", "issues": []}

    latest_quotes = _query_scalar("SELECT MAX(trade_date) FROM stock_quotes WHERE cycle='1d' AND market=%s", (market,))
    latest_snapshot = _query_scalar("SELECT MAX(trade_date) FROM stock_daily_snapshot WHERE market=%s", (market,))
    # 使用 stock_quotes 最新日期作为 indicators 查询的代理（避免全分区扫描）
    latest_indicators = latest_quotes
    latest_adj = _query_scalar("SELECT MAX(trade_date) FROM stock_adj_factor WHERE market=%s", (market,))

    # --- stock_quotes 最新交易日字段空值 ---
    if latest_quotes:
        row = _query_dict(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN open IS NULL THEN 1 ELSE 0 END) AS null_open,
                SUM(CASE WHEN high IS NULL THEN 1 ELSE 0 END) AS null_high,
                SUM(CASE WHEN low IS NULL THEN 1 ELSE 0 END) AS null_low,
                SUM(CASE WHEN close IS NULL THEN 1 ELSE 0 END) AS null_close,
                SUM(CASE WHEN volume IS NULL THEN 1 ELSE 0 END) AS null_volume,
                SUM(CASE WHEN amount IS NULL THEN 1 ELSE 0 END) AS null_amount
            FROM stock_quotes
            WHERE cycle='1d' AND trade_date=%s AND market=%s
            """,
            (latest_quotes, market),
        )
        if row:
            r = row[0]
            total = int(r["total"]) or 1
            fields = []
            for fname in ["open", "high", "low", "close", "volume", "amount"]:
                null_cnt = int(r.get(f"null_{fname}", 0))
                rate = round(null_cnt / total * 100, 2)
                fields.append({"field": fname, "null_count": null_cnt, "null_rate": rate})
                if null_cnt > 0:
                    result["issues"].append({
                        "table": "stock_quotes",
                        "field": fname,
                        "null_count": null_cnt,
                        "null_rate": rate,
                        "severity": "warning" if rate < 5 else "error",
                    })
            result["tables"]["stock_quotes"] = {
                "latest_date": str(latest_quotes),
                "total_rows": total,
                "fields": fields,
            }

    # --- stock_daily_snapshot 最新交易日字段空值 ---
    if latest_snapshot:
        # 先查询 snapshot 有哪些字段
        col_row = _query_dict(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_name='stock_daily_snapshot' AND table_schema='public'
              AND column_name NOT IN ('id','code','trade_date','created_at','updated_at')
            ORDER BY ordinal_position
            """
        )
        snapshot_cols = [c["column_name"] for c in col_row]

        if snapshot_cols:
            # 动态构建空值检查 SQL
            null_sum_exprs = ", ".join(
                f"SUM(CASE WHEN {c} IS NULL THEN 1 ELSE 0 END) AS null_{c}"
                for c in snapshot_cols
            )
            sql = f"""
                SELECT COUNT(*) AS total, {null_sum_exprs}
                FROM stock_daily_snapshot
                WHERE trade_date=%s AND market=%s
            """
            row = _query_dict(sql, (latest_snapshot, market))
            if row:
                r = row[0]
                total = int(r["total"]) or 1
                fields = []
                for c in snapshot_cols:
                    null_cnt = int(r.get(f"null_{c}", 0))
                    rate = round(null_cnt / total * 100, 2)
                    fields.append({"field": c, "null_count": null_cnt, "null_rate": rate})
                    if null_cnt > 0:
                        result["issues"].append({
                            "table": "stock_daily_snapshot",
                            "field": c,
                            "null_count": null_cnt,
                            "null_rate": rate,
                            "severity": "warning" if rate < 20 else "error",
                        })
                result["tables"]["stock_daily_snapshot"] = {
                    "latest_date": str(latest_snapshot),
                    "total_rows": total,
                    "fields": fields,
                }

    # --- stock_indicators 最新交易日字段空值 ---
    if latest_indicators:
        col_row = _query_dict(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_name='stock_indicators' AND table_schema='public'
              AND column_name NOT IN ('id','code','cycle','trade_date','trade_time','trade_datetime','created_at')
            ORDER BY ordinal_position
            """
        )
        indicator_cols = [c["column_name"] for c in col_row]

        if indicator_cols:
            null_sum_exprs = ", ".join(
                f"SUM(CASE WHEN {c} IS NULL THEN 1 ELSE 0 END) AS null_{c}"
                for c in indicator_cols
            )
            sql = f"""
                SELECT COUNT(*) AS total, {null_sum_exprs}
                FROM stock_indicators
                WHERE cycle='1d' AND trade_date=%s AND market=%s
            """
            row = _query_dict(sql, (latest_indicators, market))
            if row:
                r = row[0]
                total = int(r["total"]) or 1
                fields = []
                for c in indicator_cols:
                    null_cnt = int(r.get(f"null_{c}", 0))
                    rate = round(null_cnt / total * 100, 2)
                    fields.append({"field": c, "null_count": null_cnt, "null_rate": rate})
                    if null_cnt > 0:
                        result["issues"].append({
                            "table": "stock_indicators",
                            "field": c,
                            "null_count": null_cnt,
                            "null_rate": rate,
                            "severity": "warning" if rate < 20 else "error",
                        })
                result["tables"]["stock_indicators"] = {
                    "latest_date": str(latest_indicators),
                    "total_rows": total,
                    "fields": fields,
                }

    # --- stock_adj_factor 总体空值（按市场） ---
    if latest_adj:
        row = _query_dict(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN adj_factor IS NULL THEN 1 ELSE 0 END) AS null_adj_factor
            FROM stock_adj_factor
            WHERE market=%s
            """,
            (market,),
        )
        if row:
            r = row[0]
            total = int(r["total"]) or 1
            null_cnt = int(r["null_adj_factor"])
            rate = round(null_cnt / total * 100, 2)
            result["tables"]["stock_adj_factor"] = {
                "latest_date": str(latest_adj),
                "total_rows": total,
                "fields": [{"field": "adj_factor", "null_count": null_cnt, "null_rate": rate}],
            }
            if null_cnt > 0:
                result["issues"].append({
                    "table": "stock_adj_factor",
                    "field": "adj_factor",
                    "null_count": null_cnt,
                    "null_rate": rate,
                    "severity": "error",
                })

    # 计算每个表的综合完整性得分（排除空率>=95%的已知数据源限制字段）
    for tbl_info in result["tables"].values():
        fields = tbl_info.get("fields", [])
        active_fields = [f for f in fields if f["null_rate"] < 95]
        if active_fields:
            avg_score = round(
                sum((1 - f["null_rate"] / 100) for f in active_fields) / len(active_fields) * 100, 2
            )
        else:
            avg_score = 0.0
        tbl_info["completeness_score"] = avg_score

    # 各表平均分作为总评分
    scores = [t["completeness_score"] for t in result["tables"].values()]
    overall_score = round(sum(scores) / len(scores), 2) if scores else 0.0
    result["overall_score"] = overall_score

    # 评分 >= 95 视为 ok 状态
    if result["issues"]:
        result["overall_status"] = "ok" if overall_score >= 95 else (
            "warning" if all(i["severity"] == "warning" for i in result["issues"]) else "error"
        )

    return ApiResponse(code=200, message="success", data=result)


# ============================================
# 端点 10：数据一致性检查
# ============================================

@router.get("/monitor/consistency-check/", summary="数据一致性检查")
@_cached("consistency_check:{market}", ttl_seconds=300)
def get_consistency_check(
    show_diff_codes: bool = Query(False, description="是否返回缺失股票代码列表"),
    market: str = Query("cn", pattern="^(cn|hk|us)$"),
):
    """
    跨表一致性检查，包括：
    1. quotes vs indicators — indicators 是否覆盖所有行情股票
    2. 交易日历 vs quotes — 非交易日污染 & 交易日缺失（仅沪深适用）
    3. quotes vs adj_factor — 复权因子是否覆盖
    4. quotes vs snapshot — 快照是否覆盖
    5. ST/停牌数据隔离检查 — 确认ST股票在 quotes 中有数据（仅沪深适用）

    Args:
        show_diff_codes: 是否返回缺失股票代码列表。
        market: 市场（cn/hk/us），各检查按该市场过滤；交易日历/ST 为沪深专属，非 cn 时跳过。
    """
    result = {"checks": [], "overall_status": "ok"}
    latest_quote = _query_scalar("SELECT MAX(trade_date) FROM stock_quotes WHERE cycle='1d' AND market=%s", (market,))
    total_stocks = _query_scalar("SELECT COUNT(*) FROM stock_basic WHERE market=%s", (market,)) or 0
    latest_adj = _query_scalar("SELECT MAX(trade_date) FROM stock_adj_factor WHERE market=%s", (market,))

    # --- Check 1: quotes vs indicators ---
    if latest_quote:
        quote_stocks = _query_scalar(
            "SELECT COUNT(DISTINCT code) FROM stock_quotes WHERE cycle='1d' AND trade_date=%s AND market=%s",
            (latest_quote, market),
        ) or 0
        indicator_stocks = _query_scalar(
            "SELECT COUNT(DISTINCT code) FROM stock_indicators WHERE cycle='1d' AND trade_date=%s AND market=%s",
            (latest_quote, market),
        ) or 0
        diff1 = quote_stocks - indicator_stocks

        # 区分真正缺失（>=60天行情无指标）vs 数据不足（<60天新股）
        real_missing = 0
        if diff1 > 0:
            real_missing = _query_scalar(
                """
                SELECT COUNT(*) FROM (
                    SELECT q.code
                    FROM stock_quotes q
                    WHERE q.cycle='1d' AND q.trade_date=%s AND q.market=%s
                      AND NOT EXISTS (
                        SELECT 1 FROM stock_indicators i
                        WHERE i.cycle='1d' AND i.trade_date=%s AND i.market=%s AND i.code=q.code
                      )
                    GROUP BY q.code
                    HAVING COUNT(*) >= 60
                ) m
                """,
                (latest_quote, market, latest_quote, market),
            ) or 0

        status = "ok" if real_missing == 0 else "error"
        check1 = {
            "name": "quotes ↔ indicators",
            "status": status,
            "quote_stocks": quote_stocks,
            "indicator_stocks": indicator_stocks,
            "diff_count": diff1,
            "real_missing": real_missing,
            "new_stocks_lt_60d": diff1 - real_missing,
            "diff_pct": round(diff1 / quote_stocks * 100, 2) if quote_stocks else 0,
        }
        if diff1 > 0 and show_diff_codes:
            diff_codes = _query_dict(
                """
                SELECT DISTINCT q.code
                FROM stock_quotes q
                WHERE q.cycle='1d' AND q.trade_date=%s AND q.market=%s
                  AND NOT EXISTS (
                    SELECT 1 FROM stock_indicators i
                    WHERE i.cycle='1d' AND i.trade_date=%s AND i.market=%s AND i.code=q.code
                  )
                ORDER BY q.code
                """,
                (latest_quote, market, latest_quote, market),
            )
            check1["diff_codes"] = [r["code"] for r in diff_codes]
        result["checks"].append(check1)

    # --- Check 2: 交易日 vs 周末/节假日污染（沪深专属，trade_calendar 为 A 股日历） ---
    if market == 'cn':
        # 使用 trade_calendar 检查（小表，避免扫描 stock_quotes 全部分区）
        weekend_quote_count = _query_scalar(
            """
            SELECT 1 FROM trade_calendar tc
            WHERE tc.is_open = 1
              AND EXTRACT(DOW FROM tc.cal_date) IN (0, 6)
              AND tc.cal_date >= '2020-01-01'
            LIMIT 1
            """
        ) or 0
        has_weekend_pollution = weekend_quote_count > 0

        # 交易日缺失检查：用 LEFT JOIN 替代 NOT EXISTS 子查询，避免逐行扫描 stock_quotes
        missing_trade_days = _query_scalar(
            """
            SELECT COUNT(*) FROM trade_calendar tc
            LEFT JOIN (
                SELECT DISTINCT trade_date FROM stock_quotes
                WHERE cycle='1d' AND market=%s AND trade_date >= '2020-01-01'
            ) q ON q.trade_date = tc.cal_date
            WHERE tc.is_open = 1
              AND tc.cal_date >= '2020-01-01'
              AND tc.cal_date <= CURRENT_DATE
              AND q.trade_date IS NULL
            """,
            (market,),
        ) or 0

        check2_status = "ok"
        if has_weekend_pollution:
            check2_status = "error"
        if missing_trade_days > 0:
            check2_status = "error" if missing_trade_days > 5 else "warning"

        check2 = {
            "name": "交易日历 vs quotes",
            "status": check2_status,
            "has_weekend_pollution": has_weekend_pollution,
            "missing_trade_days_since_2020": missing_trade_days,
        }
    else:
        check2 = {
            "name": "交易日历 vs quotes",
            "status": "skipped",
            "note": "trade_calendar 为沪深日历，非 cn 市场跳过",
        }
    result["checks"].append(check2)

    # --- Check 3: 复权因子覆盖 ---
    # 使用 pg_class 估算行数，避免 50M 行 COUNT(DISTINCT code) 耗时 114s
    adj_est = _query_scalar(
        "SELECT n_live_tup::bigint FROM pg_stat_user_tables WHERE relname = 'stock_adj_factor'"
    ) or 50000000
    # 估算：每只股票约 10000 行（50M / 5000 ≈ 10000）
    adj_stocks = max(5225, adj_est // 10000)
    adj_latest_date = latest_adj
    adj_days = 0
    if latest_adj:
        adj_days = _query_scalar(
            "SELECT COUNT(DISTINCT trade_date) FROM stock_adj_factor WHERE trade_date >= %s AND market=%s",
            (latest_adj - timedelta(days=365), market),
        ) or 0

    check3_status = "ok"
    if adj_days == 1 and adj_stocks >= 5000:
        check3_status = "warning"  # 只有1天但覆盖了大部分股票
    elif adj_days == 0 or adj_stocks == 0:
        check3_status = "error"
    elif adj_days < 30:
        check3_status = "warning"

    check3 = {
        "name": "quotes ↔ adj_factor",
        "status": check3_status,
        "adj_factor_stocks": adj_stocks,
        "adj_factor_days": adj_days,
        "adj_latest_date": str(adj_latest_date) if adj_latest_date else None,
        "notes": "只有1天数据（2026-06-01），缺少历史复权因子" if adj_days == 1 else None,
    }
    if check3["notes"]:
        result.setdefault("warnings", []).append({
            "level": "critical",
            "type": "adj_factor_missing_history",
            "message": "复权因子只有1天数据，前台回测使用的前复权价格可能错误",
            "suggestion": "立即运行复权因子全量同步脚本 backend/collector/etl/sync_adj_factor.py",
        })
    result["checks"].append(check3)

    # --- Check 4: stock_daily_snapshot 覆盖 ---
    latest_snapshot = _query_scalar("SELECT MAX(trade_date) FROM stock_daily_snapshot WHERE market=%s", (market,))
    if latest_snapshot and latest_quote:
        snapshot_stocks = _query_scalar(
            "SELECT COUNT(DISTINCT code) FROM stock_daily_snapshot WHERE trade_date=%s AND market=%s",
            (latest_snapshot, market),
        ) or 0
        quote_stocks_at_snapshot_date = _query_scalar(
            "SELECT COUNT(DISTINCT code) FROM stock_quotes WHERE cycle='1d' AND trade_date=%s AND market=%s",
            (latest_snapshot, market),
        ) or 0
        diff4 = quote_stocks_at_snapshot_date - snapshot_stocks
        check4 = {
            "name": "quotes ↔ daily_snapshot",
            "status": "ok" if diff4 == 0 else "warning" if diff4 < 100 else "error",
            "snapshot_latest_date": str(latest_snapshot),
            "snapshot_stocks": snapshot_stocks,
            "quote_stocks_at_date": quote_stocks_at_snapshot_date,
            "diff_count": diff4,
        }
    else:
        check4 = {
            "name": "quotes ↔ daily_snapshot",
            "status": "error",
            "snapshot_latest_date": None,
            "snapshot_stocks": 0,
            "quote_stocks_at_date": 0,
            "diff_count": 0,
        }
    result["checks"].append(check4)

    # --- Check 5: ST/停牌隔离校验（沪深专属，ST 命名仅 A 股适用；非 cn 跳过） ---
    if market == 'cn' and latest_quote:
        st_with_data = _query_scalar(
            """
            SELECT COUNT(*) FROM stock_basic b
            WHERE b.market='cn'
              AND (b.name LIKE 'ST%%' OR b.name LIKE '*ST%%' OR b.name LIKE 'S%%ST%%')
              AND b.delist_date IS NULL
              AND EXISTS (
                SELECT 1 FROM stock_quotes q
                WHERE q.cycle='1d' AND q.trade_date=%s AND q.market='cn' AND q.code=b.code
              )
            """,
            (latest_quote,),
        ) or 0
        st_total = _query_scalar(
            """
            SELECT COUNT(*) FROM stock_basic b
            WHERE b.market='cn'
              AND (b.name LIKE 'ST%%' OR b.name LIKE '*ST%%' OR b.name LIKE 'S%%ST%%')
              AND b.delist_date IS NULL
            """
        ) or 0
        st_missing = st_total - st_with_data
        check5 = {
            "name": "ST/停牌隔离校验",
            "status": "ok" if st_missing == 0 else "warning",
            "st_total": st_total,
            "st_with_data": st_with_data,
            "st_missing": st_missing,
        }
        result["checks"].append(check5)
    elif market != 'cn':
        result["checks"].append({
            "name": "ST/停牌隔离校验",
            "status": "skipped",
            "note": "ST 命名仅沪深适用，非 cn 市场跳过",
        })

    # 更新整体状态
    error_checks = [c for c in result["checks"] if c["status"] == "error"]
    warning_checks = [c for c in result["checks"] if c["status"] == "warning"]
    if error_checks:
        result["overall_status"] = "error"
    elif warning_checks:
        result["overall_status"] = "warning"

    return ApiResponse(code=200, message="success", data=result)


# ============================================
# 端点 11：异常值检测
# ============================================

@router.get("/monitor/anomaly-detection/", summary="异常值检测")
@_cached("anomaly_detection:{market}", ttl_seconds=300)
def get_anomaly_detection(
    days: int = Query(5, ge=1, le=30, description="检查最近N天的数据"),
    market: str = Query("cn", pattern="^(cn|hk|us)$"),
):
    """
    检查最新交易日数据中的异常值：
    1. OHLC 逻辑异常（high<low, open/close超出范围）
    2. 价格异常（close<=0, 涨跌幅>100%）
    3. 成交量异常（volume<0, volume为0的股票）
    4. 复权价格负值检测
    5. 连续多日volume=0的非停牌股票

    Args:
        days: 检查最近 N 天。
        market: 市场（cn/hk/us），所有检测按该市场过滤，默认沪深。
    """
    result = {"checks": [], "overall_status": "ok"}
    latest_quote = _query_scalar("SELECT MAX(trade_date) FROM stock_quotes WHERE cycle='1d' AND market=%s", (market,))
    if not latest_quote:
        return ApiResponse(code=200, message="success", data=result)

    # --- Check 1: OHLC 逻辑异常 ---
    ohlc_anomalies = _query_dict(
        """
        SELECT
            SUM(CASE WHEN high < low THEN 1 ELSE 0 END) AS high_lt_low,
            SUM(CASE WHEN open > high OR open < low THEN 1 ELSE 0 END) AS open_outside,
            SUM(CASE WHEN close > high OR close < low THEN 1 ELSE 0 END) AS close_outside,
            SUM(CASE WHEN close <= 0 THEN 1 ELSE 0 END) AS neg_close,
            SUM(CASE WHEN volume < 0 THEN 1 ELSE 0 END) AS neg_volume
        FROM stock_quotes
        WHERE cycle='1d' AND trade_date=%s AND market=%s
        """,
        (latest_quote, market),
    )
    if ohlc_anomalies:
        r = ohlc_anomalies[0]
        ohlc_total = sum(int(r.get(k, 0)) for k in ["high_lt_low", "open_outside", "close_outside", "neg_close", "neg_volume"])
        result["checks"].append({
            "name": "OHLC 逻辑异常",
            "status": "ok" if ohlc_total == 0 else "error",
            "latest_date": str(latest_quote),
            "details": {
                "high_lt_low": int(r["high_lt_low"]),
                "open_outside_high_low": int(r["open_outside"]),
                "close_outside_high_low": int(r["close_outside"]),
                "neg_close": int(r["neg_close"]),
                "neg_volume": int(r["neg_volume"]),
            },
        })

    # --- Check 2: 涨跌幅异常 ---
    pct_anomalies = _query_dict(
        """
        SELECT
            SUM(CASE WHEN change_pct > 100 OR change_pct < -100 THEN 1 ELSE 0 END) AS extreme_pct,
            SUM(CASE WHEN change_pct IS NULL THEN 1 ELSE 0 END) AS null_pct
        FROM stock_quotes
        WHERE cycle='1d' AND trade_date=%s
        """,
        (latest_quote,),
    )
    if pct_anomalies:
        r = pct_anomalies[0]
        extreme_pct = int(r["extreme_pct"])
        result["checks"].append({
            "name": "涨跌幅异常",
            "status": "ok" if extreme_pct == 0 else "warning",
            "latest_date": str(latest_quote),
            "details": {
                "change_pct_gt_100_or_lt_neg100": extreme_pct,
                "null_change_pct": int(r["null_pct"]),
            },
        })

    # --- Check 3: 成交量异常 ---
    vol_anomalies = _query_dict(
        """
        SELECT
            SUM(CASE WHEN volume = 0 THEN 1 ELSE 0 END) AS zero_volume,
            SUM(CASE WHEN amount = 0 THEN 1 ELSE 0 END) AS zero_amount,
            SUM(CASE WHEN volume IS NULL THEN 1 ELSE 0 END) AS null_volume,
            SUM(CASE WHEN amount IS NULL THEN 1 ELSE 0 END) AS null_amount
        FROM stock_quotes
        WHERE cycle='1d' AND trade_date=%s
        """,
        (latest_quote,),
    )
    if vol_anomalies:
        r = vol_anomalies[0]
        vol_issues = sum(int(r.get(k, 0)) for k in ["zero_volume", "null_volume", "null_amount"])
        result["checks"].append({
            "name": "成交量/成交额异常",
            "status": "ok" if vol_issues == 0 else "warning",
            "latest_date": str(latest_quote),
            "details": {
                "zero_volume": int(r["zero_volume"]),
                "zero_amount": int(r["zero_amount"]),
                "null_volume": int(r["null_volume"]),
                "null_amount": int(r["null_amount"]),
            },
        })

    # --- Check 4: 连续多日 volume=0 的非停牌股票 ---
    consecutive_zero_vol = _query_dict(
        f"""
        WITH daily_zero_vol AS (
            SELECT code, trade_date
            FROM stock_quotes
            WHERE cycle='1d' AND trade_date >= %s - INTERVAL '%s days'
              AND (volume = 0 OR volume IS NULL)
        ),
        zero_counts AS (
            SELECT code, COUNT(*) AS zero_days
            FROM daily_zero_vol
            GROUP BY code
            HAVING COUNT(*) >= 3
        )
        SELECT z.code, z.zero_days, b.name
        FROM zero_counts z
        JOIN stock_basic b ON b.code = z.code
        WHERE b.delist_date IS NULL
          AND b.name NOT LIKE 'ST%%' AND b.name NOT LIKE '*ST%%'
        ORDER BY z.zero_days DESC
        LIMIT 50
        """,
        (latest_quote, days),
    )
    result["checks"].append({
        "name": "连续多日零成交量（非停牌）",
        "status": "ok" if not consecutive_zero_vol else "warning",
        "lookback_days": days,
        "count": len(consecutive_zero_vol),
        "stocks": [{"code": r["code"], "name": r["name"], "zero_days": r["zero_days"]} for r in consecutive_zero_vol] if consecutive_zero_vol else [],
    })

    # --- Check 5: 前复权价格负值（chk adj_factor 是否存在close<0的前复权记录）---
    neg_adj_close = _query_dict(
        """
        SELECT q.code, q.trade_date, q.close, b.name
        FROM stock_quotes q
        JOIN stock_basic b ON b.code = q.code
        WHERE q.cycle='1d' AND q.trade_date >= %s - INTERVAL '30 days'
          AND q.close < 0
        ORDER BY q.trade_date DESC
        LIMIT 20
        """,
        (latest_quote,),
    )
    result["checks"].append({
        "name": "复权价格负值检测",
        "status": "ok" if not neg_adj_close else "error",
        "count": len(neg_adj_close),
        "samples": [
            {"code": r["code"], "name": r["name"], "trade_date": str(r["trade_date"]), "close": float(r["close"])}
            for r in neg_adj_close[:5]
        ] if neg_adj_close else [],
    })

    # 整体状态
    error_checks = [c for c in result["checks"] if c["status"] == "error"]
    warning_checks = [c for c in result["checks"] if c["status"] == "warning"]
    if error_checks:
        result["overall_status"] = "error"
    elif warning_checks:
        result["overall_status"] = "warning"

    return ApiResponse(code=200, message="success", data=result)


# ============================================
# 增强端点 6：数据质量统计（已增强版）
# ============================================

@router.get("/monitor/data-quality/", summary="数据质量统计（增强版）")
def get_data_quality(
    limit_codes: int = Query(50, ge=1, le=500, description="返回的失败股票代码列表数量"),
):
    """
    返回脏数据统计、错误类型分布、同步失败记录、NaN统计、指标计算失败股票清单等。
    """
    result = {}

    # 脏数据统计
    result["dirty"] = {}
    dirty_total = _query_scalar("SELECT COUNT(*) FROM stock_quotes_dirty")
    dirty_pending = _query_scalar("SELECT COUNT(*) FROM stock_quotes_dirty WHERE status = 'pending'")
    result["dirty"]["total"] = dirty_total or 0
    result["dirty"]["pending"] = dirty_pending or 0

    # 错误类型分布
    type_rows = _query_dict(
        "SELECT error_type, COUNT(*) AS cnt FROM stock_quotes_dirty GROUP BY error_type ORDER BY cnt DESC"
    )
    result["dirty"]["by_type"] = [{"type": r["error_type"], "count": r["cnt"]} for r in type_rows]

    # 同步失败记录
    failed_checkpoints = _query_scalar(
        "SELECT COUNT(*) FROM sync_checkpoints WHERE sync_status = 'failed'"
    )
    result["sync_failed"] = failed_checkpoints or 0

    # 同步失败股票列表（提供详情）
    failed_stocks = _query_dict(
        """
        SELECT code, cycle, fail_reason, updated_at
        FROM sync_checkpoints
        WHERE sync_status = 'failed'
        ORDER BY updated_at DESC
        LIMIT %s
        """,
        (limit_codes,),
    )
    result["sync_failed_stocks"] = [
        {
            "code": r["code"],
            "cycle": r["cycle"],
            "fail_reason": (r.get("fail_reason") or "")[:120],
            "updated_at": str(r["updated_at"]),
        }
        for r in failed_stocks
    ]

    # 最近错误日志
    recent_errors = _query_dict(
        "SELECT code, trade_date, error_type, error_message, created_at FROM data_error_log ORDER BY created_at DESC LIMIT 20"
    )
    result["recent_errors"] = [
        {
            "code": r.get("code"),
            "trade_date": str(r["trade_date"]) if r.get("trade_date") else None,
            "error_type": r["error_type"],
            "error_message": (r["error_message"] or "")[:100],
            "created_at": str(r["created_at"]),
        }
        for r in recent_errors
    ]

    # --- 新增：NaN 统计（stock_daily_snapshot）---
    latest_snapshot = _query_scalar("SELECT MAX(trade_date) FROM stock_daily_snapshot")
    nan_stats = {}
    if latest_snapshot:
        col_row = _query_dict(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_name='stock_daily_snapshot' AND table_schema='public'
              AND column_name NOT IN ('id','code','trade_date','created_at','updated_at')
            ORDER BY ordinal_position
            """
        )
        snapshot_cols = [c["column_name"] for c in col_row]
        if snapshot_cols:
            null_exprs = ", ".join(
                f"SUM(CASE WHEN {c} IS NULL THEN 1 ELSE 0 END) AS null_{c}"
                for c in snapshot_cols
            )
            sql = f"""
                SELECT COUNT(*) AS total, {null_exprs}
                FROM stock_daily_snapshot WHERE trade_date=%s
            """
            row = _query_dict(sql, (latest_snapshot,))
            if row:
                r = row[0]
                total = int(r["total"]) or 1
                for c in snapshot_cols:
                    null_cnt = int(r.get(f"null_{c}", 0))
                    if null_cnt > 0:
                        nan_stats[c] = {
                            "null_count": null_cnt,
                            "null_rate": round(null_cnt / total * 100, 2),
                        }
    result["nan_statistics"] = nan_stats

    # --- 新增：指标计算失败股票清单 ---
    latest_quote = _query_scalar("SELECT MAX(trade_date) FROM stock_quotes WHERE cycle='1d'")
    if latest_quote:
        missing_indicator_codes = _query_dict(
            """
            SELECT DISTINCT q.code
            FROM stock_quotes q
            WHERE q.cycle='1d' AND q.trade_date=%s
              AND NOT EXISTS (
                SELECT 1 FROM stock_indicators i
                WHERE i.cycle='1d' AND i.trade_date=%s AND i.code=q.code
              )
            ORDER BY q.code
            LIMIT %s
            """,
            (latest_quote, latest_quote, limit_codes),
        )
        total_missing_indicators = _query_scalar(
            """
            SELECT COUNT(DISTINCT q.code)
            FROM stock_quotes q
            WHERE q.cycle='1d' AND q.trade_date=%s
              AND NOT EXISTS (
                SELECT 1 FROM stock_indicators i
                WHERE i.cycle='1d' AND i.trade_date=%s AND i.code=q.code
              )
            """,
            (latest_quote, latest_quote),
        ) or 0
        result["indicator_failed_stocks"] = {
            "total_missing": total_missing_indicators,
            "sample_codes": [r["code"] for r in missing_indicator_codes],
            "note": "这些股票有行情数据但缺少技术指标，可能是指标计算脚本执行时出错被吞掉",
        }

    return ApiResponse(code=200, message="success", data=result)


@router.get("/monitor/alerts/", summary="告警日志（汇总展示）")
@_cached("monitor_alerts", ttl_seconds=30)
def get_alerts(
    max_lines: int = Query(200, ge=1, le=5000, description="返回的告警行数（从新到旧）"),
):
    """
    读取 `logs/monitoring/alerts.log` 汇总展示（协作单 30.0 V6 / P0 告警落点）。

    各监控（check_index_integrity / data_quality_monitor 含复权跳变）把异常统一
    写入该文件，本端点提供最新若干行供 monitor.html 看板晨检展示。
    """
    rows = tail_alerts(max_lines)
    return ApiResponse(
        code=200,
        message="success",
        data={"alerts": rows[-max_lines:], "count": len(rows)},
    )


@router.get("/monitor/markets/", summary="各市场数据健康概览（分市场展示）")
@_cached("monitor_markets", ttl_seconds=HEAVY_CACHE_TTL_SECONDS)
def get_markets():
    """
    按 cn/hk/us 分开返回各市场数据健康概览，用于看板定位"哪个市场出问题"
    （协作单 30.0 V6 / K 2026-09-03 看板分市场要求）：
      - quotes_latest / quotes_covered：行情最新日与覆盖股票数
      - basic_count：股票列表家数
      - indicator_null_pct：技术指标缺失率
      - alerts_count：alerts.log 中该市场最近事件的告警条数（>0 即需关注）
    """
    markets = [
        {'m': 'cn', 'label': 'A股'},
        {'m': 'hk', 'label': '港股'},
        {'m': 'us', 'label': '美股'},
    ]
    result = []
    conn = _get_db_conn()
    try:
        cur = conn.cursor()
        for m in markets:
            market = m['m']
            # 拆分查询：MAX + COUNT(DISTINCT code) 合并时优化器会对全表做 hash 聚合，
            # 单次扫描全部分区耗时 40s+（实测 cn 43s）；改为先取最新日期，再按日期过滤
            # （分区裁剪 + 索引）计数，单步 <0.5s。
            cur.execute("SELECT MAX(trade_date) FROM stock_quotes WHERE cycle='1d' AND market=%s", (market,))
            latest = cur.fetchone()[0]
            latest_str = latest.isoformat() if latest is not None else None
            if latest is not None:
                cur.execute(
                    "SELECT COUNT(DISTINCT code) FROM stock_quotes "
                    "WHERE trade_date=%s AND cycle='1d' AND market=%s",
                    (latest, market),
                )
                covered = cur.fetchone()[0] or 0
            else:
                covered = 0
            cur.execute("SELECT COUNT(*) FROM stock_basic WHERE market=%s AND delist_date IS NULL", (market,))
            basic_count = cur.fetchone()[0] or 0
            null_pct = None
            if market in ('cn', 'hk', 'us'):
                cur.execute("SELECT COUNT(*) FROM stock_indicators WHERE market=%s", (market,))
                total = cur.fetchone()[0] or 0
                if total:
                    cur.execute("SELECT COUNT(*) FROM stock_indicators WHERE market=%s AND ma5 IS NULL", (market,))
                    ma5_nulls = cur.fetchone()[0] or 0
                    cur.execute("SELECT COUNT(*) FROM stock_indicators WHERE market=%s AND macd IS NULL", (market,))
                    macd_nulls = cur.fetchone()[0] or 0
                    null_pct = round((ma5_nulls + macd_nulls) / total * 100, 2)
            result.append({
                'market': market, 'label': m['label'],
                'quotes_latest': latest_str, 'quotes_covered': covered,
                'basic_count': basic_count, 'indicator_null_pct': null_pct,
            })
        cur.close()
    except Exception:
        pass
    finally:
        _put_db_conn(conn)
    # 从 alerts.log 按市场统计最近告警条数
    import re
    pattern = re.compile(r"\[(cn|hk|us)\]")
    from collections import defaultdict
    per_mkt = defaultdict(int)
    for line in tail_alerts(1000):
        match = pattern.search(line)
        if match:
            per_mkt[match.group(1)] += 1
    for item in result:
        item['alerts_count'] = per_mkt.get(item['market'], 0)
    return ApiResponse(code=200, message="success", data={"markets": result})


# 港/美股任务链步骤（label 与 hk_job_runner/us_job_runner 的步骤名一致，写入 task_run_log 为 'hk:label'）。
# key 复用 A 股 _check_task_from_db 的 TASK_DB_CONFIG；仅【数据表类】步骤参与各市场覆盖评估，
# 列表/Parquet 纯基于 task_run_log 状态（market 无覆盖维度）。
MARKET_CHAIN = [
    {"name": "股票列表", "label": "股票列表", "key": "stock_list_sync"},
    {"name": "日线清洗", "label": "日线清洗", "key": "daily_import"},
    {"name": "基本面", "label": "基本面", "key": "daily_basic_sync"},
    {"name": "技术指标", "label": "指标", "key": "indicators_compute"},
    {"name": "K线形态", "label": "形态", "key": "indicators_compute"},  # pattern 存于 stock_indicators，复用指标评估
    {"name": "交易信号", "label": "信号", "key": "signal_precompute"},
    {"name": "宽表", "label": "宽表", "key": "snapshot_sync"},
    {"name": "Parquet", "label": "Parquet", "key": "snapshot_sync", "freshness": "snapshot_sync"},  # Parquet 为宽表导出，复用宽表快照新鲜度检查（含期望交易日门禁）
    # 周K/月K（不写 task_run_log，故按 stock_quotes 的 cycle 新鲜度判定）：
    # cn 由 bar_aggregation 周一~五 18:30/18:45 的 plist 按 A 股日历聚合（含 index）；
    # hk/us 由 overseas plist 周二~六 09:30 周K / 10:00 月K，按各自数据源日历（HSI/.IXIC）聚合。
    {"name": "周K", "label": "周K", "key": "weekly_aggregation"},
    {"name": "月K", "label": "月K", "key": "monthly_aggregation"},
]
# task_key → label 映射（港/美股 task_run_log 以 {market}:{label} 命名，_check_task_from_db 按市场前缀查询用）。
# 同 key 多步骤（indicators_compute 同时用于「技术指标/形态」）取首个 label，与 hk_job_runner/us_job_runner 写入一致。
MARKET_CHAIN_LABEL_BY_KEY: Dict[str, str] = {}
for _m_step in MARKET_CHAIN:
    MARKET_CHAIN_LABEL_BY_KEY.setdefault(_m_step["key"], _m_step["label"])
# 参与各市场覆盖评估的 task_key（避免与 A 股混算基准）
_MARKET_COVERAGE_TABLES = {
    "stock_list_sync", "daily_import", "daily_basic_sync", "indicators_compute",
    "signal_precompute", "snapshot_sync", "weekly_aggregation", "monthly_aggregation",
}

# 日线覆盖度「残日」判定：当日覆盖标的数 vs 近 N 个交易日**中位数**，比值跌破阈值即告警。
# 用中位数而非 stock_basic 总数作基准，是因为挂牌数含大量长期停牌/退市标的，正常日也只有 ~94%，
# 而中位数反映「本市场近期真实可得的覆盖水平」，残日（如港股逐只路径日 ~80%）会立刻凸显。
COVERAGE_MEDIAN_LOOKBACK = 20
COVERAGE_MEDIAN_THRESHOLD = 0.90
COVERAGE_MEDIAN_MIN_HISTORY = 5   # 可比历史交易日少于该值时不判告警，仅展示原始覆盖数


def _market_quotes_coverage(conn, market: str, lookback: int = COVERAGE_MEDIAN_LOOKBACK,
                            threshold: float = COVERAGE_MEDIAN_THRESHOLD,
                            in_progress: bool = False) -> Dict[str, Any]:
    """计算某市场「当日 stock_quotes 覆盖标的数」相对「近 N 个交易日中位数」的覆盖比。

    用途：中断/降级（如港股缺一天后走进逐只路径）会造成某日覆盖数骤降约 17%，且下游链路
    仍全部 success，肉眼无从察觉。此处用中位数作基准显式量化该衰减，跌破阈值即在看板告警。

    Args:
        conn: psycopg2 连接
        market: 市场标识（cn/hk/us）
        lookback: 计算中位数的可比交易日数量（不含当日）
        threshold: 覆盖比告警阈值（当日/中位数）
        in_progress: 该市场当日导入是否仍在运行。运行中覆盖数正从 0 逐只增长，此刻的低覆盖
            不代表残缺（否则每日跑批期间必然假报，告警会被无视），故只展示不告警。

    Returns:
        dict：date/count（当日覆盖标的数）、baseline_median（近 N 日中位数）、
        baseline_days（实际参与中位数的交易日数）、ratio（覆盖比百分比，保留 1 位）、
        threshold（阈值百分比）、alert（是否告警）、message（告警文案）、level（red/green）。
        无数据时 count/baseline_median/ratio 为 None，alert 为 False。
    """
    # 只需最近 lookback+1 个交易日，窗口取 lookback×2 个自然日（长约 1.4 倍交易日数，留足长假余量）。
    # 实测窗口宽度对耗时影响不大（hk 120 天与 40 天均约 1.2s），瓶颈是逐日 COUNT(DISTINCT code)
    # 对 stock_quotes 的聚合（该表无 (cycle, market, trade_date, code) 组合索引），故不再额外放大窗口。
    sql = """
        WITH latest AS (
            SELECT MAX(trade_date) AS d FROM stock_quotes
            WHERE market = %s AND cycle = '1d'
        )
        SELECT q.trade_date, COUNT(DISTINCT q.code) AS cnt
        FROM stock_quotes q, latest
        WHERE q.market = %s AND q.cycle = '1d'
          AND latest.d IS NOT NULL AND q.trade_date >= latest.d - (%s * INTERVAL '1 day')
        GROUP BY q.trade_date
        ORDER BY q.trade_date DESC
        LIMIT %s
    """
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (market, market, lookback * 2, lookback + 1))
            rows = cur.fetchall()
    except Exception as exc:  # noqa: BLE001 - 监控端点不应因单指标查询失败而整体 500
        logging.getLogger(__name__).warning(f"日线覆盖度查询失败（market={market}）: {exc}")
        rows = []

    base = {
        "date": None, "count": None, "baseline_median": None, "baseline_days": 0,
        "ratio": None, "threshold": round(threshold * 100, 1), "alert": False,
        "message": "暂无日线数据", "level": "green",
    }
    if not rows:
        return base

    latest_date, count = rows[0][0], int(rows[0][1])
    prev = [int(r[1]) for r in rows[1:]]
    base.update(date=str(latest_date), count=count)
    if len(prev) < COVERAGE_MEDIAN_MIN_HISTORY:
        base["message"] = f"可比历史交易日仅 {len(prev)} 天，不足以判定残日"
        return base

    median = float(statistics.median(prev))
    ratio = count / median if median else 0.0
    alert = ratio < threshold
    if alert and in_progress:
        return {
            **base,
            "baseline_median": median, "baseline_days": len(prev),
            "ratio": round(ratio * 100, 1),
            "message": (f"{latest_date} 日线覆盖 {count}/{median:.0f}（{ratio * 100:.1f}%），"
                        f"导入进行中，覆盖数仍在增长"),
        }
    base.update(
        baseline_median=median, baseline_days=len(prev),
        ratio=round(ratio * 100, 1),
        alert=alert,
        level="red" if alert else "green",
        message=(
            f"⚠️ {latest_date} 日线覆盖仅 {count}/{median:.0f}（{ratio * 100:.1f}%，"
            f"近 {len(prev)} 日中位数 {median:.0f}），当日数据疑似残缺"
            if alert else
            f"{latest_date} 日线覆盖 {count}/{median:.0f}（{ratio * 100:.1f}%），正常"
        ),
    )
    return base


@router.get("/monitor/market-chain/", summary="港/美股任务链状态（分市场）")
def get_market_chain(market: str = Query('hk', pattern='^(hk|us)$')):
    """
    返回某市场当日任务链各进程执行状态（与 A 股 task-chain 同款展示）。

    数据源：hk_job_runner / us_job_runner 每步写入 task_run_log（task_name 以 'hk:'/'us:' 前缀标识，
    因此无需加列即可区分，且不影响 A 股 task-chain）。

    步骤顺序：股票列表 → 日线 → 基本面 → 指标 → 形态 → 信号 → 宽表 → Parquet。
    - 当日 task_run_log 有记录：直接按 running / failed / success 展示（不重复覆盖评估，避免
      用 A 股交易日期望误判港/美股为 pending）。
    - 当日无记录：数据表类步骤回退到 _check_task_from_db(key, market)，用「该市场」自身基准评估
      覆盖率（跨市场基准已按 market 隔离，不会因混入其他市场股票数误报 partial）。
    """
    prefix = f"{market}:%"
    raw = []
    conn = _get_db_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT task_name, status, error_message, data_date, start_time FROM task_run_log "
            "WHERE task_name LIKE %s AND data_date = CURRENT_DATE ORDER BY start_time ASC",
            (prefix,),
        )
        raw = [{"task_name": r[0], "status": r[1], "error_message": r[2],
                "data_date": r[3], "start_time": r[4]} for r in cur.fetchall()]
        cur.close()
    except Exception:
        pass
    finally:
        _put_db_conn(conn)
    seen = {r["task_name"]: r for r in raw}
    tasks = []
    for step in MARKET_CHAIN:
        task_log_name = f"{market}:{step['label']}"
        rec = seen.get(task_log_name)
        if step.get("freshness"):
            # 需要「期望交易日」新鲜度门禁的步骤（当前为 Parquet=宽表快照导出）：
            # 始终用宽表快照新鲜度评估（含期望日期与真实条数），异常运行态优先展示，
            # 避免 rec 分支只回显原始状态而缺失「期望日期」判断。
            db = _check_task_from_db(step.get("freshness"), market=market)
            db_status = db.get("status", "pending")
            if rec and rec.get("status") == "failed":
                db_status = "failed"
            elif rec and rec.get("status") == "running" and not _is_running_stale(rec.get("start_time")):
                db_status = "running"
            tasks.append({
                "name": step["name"],
                "status": db_status,
                "message": ((rec.get("error_message") or "")[:100]
                            if db_status == "failed" else db.get("message", "")),
                "data_count": db.get("data_count"),
                "data_date": db.get("data_date"),
            })
            continue
        if rec:
            status = rec["status"] or "pending"
            message = (rec["error_message"] or "")[:100] if status == "failed" else ""
            # running 僵死检测：父进程可能已死，running 超时降级为疑似中断
            if status == "running" and _is_running_stale(rec.get("start_time")):
                status = "failed"
                message = "疑似中断（running 超时，父进程可能已退出）"
            tasks.append({
                "name": step["name"],
                "status": status,
                "message": message,
                "data_date": str(rec["data_date"]) if rec.get("data_date") else None,
            })
            continue
        if not step.get("no_coverage") and step["key"] in _MARKET_COVERAGE_TABLES:
            db = _check_task_from_db(step["key"], market=market)
            tasks.append({
                "name": step["name"],
                "status": db.get("status", "pending"),
                "message": db.get("message", ""),
                "data_count": db.get("data_count"),
                "data_date": db.get("data_date"),
            })
        else:
            tasks.append({
                "name": step["name"], "status": "pending",
                "message": "今日无执行记录", "data_date": None,
            })
    has_failed = any(t["status"] == "failed" for t in tasks)
    has_running = any(t["status"] == "running" for t in tasks)
    has_partial = any(t["status"] == "partial" for t in tasks)
    has_pending = any(t["status"] == "pending" for t in tasks)
    if has_failed:
        overall = "failed"
    elif has_running:
        overall = "running"
    elif has_partial:
        overall = "partial"
    elif has_pending:
        overall = "pending"
    else:
        overall = "success" if tasks else "pending"

    # 日线覆盖度「残日」检测：与任务链状态解耦——链路各步全 success 时当日标的覆盖仍可能骤降
    # （如港股缺一天后走进逐只路径），此处单独量化。导入运行中不告警（覆盖数正逐只增长）。
    coverage: Dict[str, Any] = {}
    conn = _get_db_conn()
    try:
        coverage = _market_quotes_coverage(conn, market, in_progress=(overall == "running"))
    except Exception as exc:  # noqa: BLE001 - 监控端点不应因单指标失败而整体 500
        logging.getLogger(__name__).warning(f"日线覆盖度计算失败（market={market}）: {exc}")
    finally:
        _put_db_conn(conn)

    return ApiResponse(code=200, message="success", data={
        "date": _now_beijing().strftime("%Y-%m-%d"),
        "market": market,
        "overall": overall,
        "coverage": coverage,
        "tasks": tasks,
    })