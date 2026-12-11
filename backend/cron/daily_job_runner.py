#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
量化交易 - 每日盘后多阶段任务调度脚本（v11）

任务顺序（仅日级数据）：
  阶段1 (15:30): 健康检查 + 股票列表同步 + 复权因子同步
  阶段2 (17:30): 日线行情导入（使用阶段1的最新复权因子转换前复权）
  阶段3 (18:15): 缺失数据补全 → 基本面 → 技术指标 → 形态识别 → 信号 → 宽表 → Parquet

v11 核心改进：
- sync_adj_factor 从阶段3迁移至阶段1，确保阶段2导入时使用最新复权因子
- 仅保留日级数据流程，分钟/周线/月线数据下载任务已下线
- 阶段3与阶段4合并为单一阶段3（18:15），避免文件锁冲突
- 阶段间通过 task_run_log 实现断点续跑
"""
import os
import sys
import time
import json
import uuid
import subprocess
import argparse
import re
import traceback
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime, date, timedelta
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

# ===================== 数据库连接 =====================
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
load_dotenv(os.path.join(BASE_DIR, ".env"))  # 显式加载

# 复用统一日志格式（时间戳 - LEVEL - logger - thread - message）
sys.path.insert(0, os.path.join(BASE_DIR, "backend"))
from utils.logger import IsoFormatter, LOG_FORMAT  # noqa: E402
from utils.log_retention import cleanup_cron_logs  # noqa: E402
from utils.alerting import append_alerts  # noqa: E402

def _get_db_engine():
    """构建 SQLAlchemy Engine"""
    return create_engine(
        f"postgresql+psycopg2://{os.getenv('PG_USER')}:{os.getenv('PG_PASSWORD')}"
        f"@{os.getenv('PG_HOST')}:{os.getenv('PG_PORT')}/{os.getenv('PG_DATABASE')}",
        pool_pre_ping=True,
        pool_recycle=3600,
    )


BACKEND_LIFECYCLE = os.path.join(BASE_DIR, "scripts", "backend_lifecycle.sh")
BACKEND_PIN = "daily-pipeline"


def _backend_lifecycle(action: str, *extra: str) -> bool:
    """数据任务期间保活量化后端；失败只告警，不阻断数据管道。"""
    try:
        proc = subprocess.run(
            ["bash", BACKEND_LIFECYCLE, action, BACKEND_PIN, *extra],
            capture_output=True, text=True, timeout=180,
        )
        if proc.returncode != 0:
            print(f"[WARN] 后端生命周期 {action} 失败: {(proc.stderr or proc.stdout).strip()[:300]}")
            return False
        print(f"[INFO] 后端生命周期 {action} 完成")
        return True
    except Exception as e:
        print(f"[WARN] 后端生命周期 {action} 异常: {e}")
        return False

# ===================== 配置项 =====================
LOG_DIR = os.path.join(BASE_DIR, "logs", "cron")
LOCK_FILE = os.path.join(LOG_DIR, ".daily_job_runner.lock")

PYTHON = sys.executable  # 跨平台兼容

MAX_RETRIES = 3               
RETRY_INTERVAL_SEC = 15 * 60  
TASK_TIMEOUT_SEC = 3600       # 1 小时
ZOMBIE_THRESHOLD_SEC = 7200   # 2 小时

# ===================== Stage 常量 =====================
STAGE_PRE_IMPORT = 1      # 阶段1：健康检查 + 股票列表同步 + 复权因子同步 (15:30)
STAGE_DAILY_IMPORT = 2    # 阶段2：日线行情导入 (17:30)
STAGE_DAILY_COMPUTE = 3   # 阶段3：补全→基本面→指标→形态→信号→宽表→Parquet (18:15)
PIPELINE_STAGE = 0        # etl_pipeline 整体状态记录专用值，与子任务 stage 语义隔离

# ===================== 阶段定义 =====================
STAGE1_TASKS = [
    {"name": "pipeline_health_check", "script": os.path.join("backend", "collector", "etl", "pipeline_health_check.py"), "args": ["--pre-import"]},
    {"name": "stock_list_sync", "script": os.path.join("backend", "collector", "etl", "sync_stock_list_baostock.py"), "args": []},
    {"name": "adj_factor_sync", "script": os.path.join("backend", "collector", "etl", "sync_adj_factor.py"), "args": ["--incremental"]},
]

STAGE2_TASKS = [
    {"name": "daily_import", "script": os.path.join("backend", "collector", "etl", "import_daily_data.py"), "args": ["--incremental"], "timeout": TASK_TIMEOUT_SEC},
    # 协作单 37.0：指数（沪深300/上证）日线随沪深日线一起更新，供指数 MA20 择时 & 基准收益对比
    {"name": "index_sync", "script": os.path.join("backend", "collector", "etl", "sync_index_daily.py"), "args": ["--incremental"]},
]

STAGE3_TASKS = [
    {"name": "fill_missing_data", "script": os.path.join("backend", "collector", "etl", "fill_missing_data.py"), "args": []},
    {"name": "daily_basic_sync", "script": os.path.join("backend", "collector", "etl", "sync_daily_basic.py"), "args": ["--latest"], "timeout": 7200},  # Tushare 限速，需更长时间
    {"name": "indicators_compute", "script": os.path.join("backend", "clean", "etl", "compute_indicators_daily.py"), "args": []},
    {"name": "pattern_precompute", "script": os.path.join("backend", "clean", "etl", "pattern_precompute.py"), "args": ["--latest"]},
    {"name": "signal_precompute", "script": os.path.join("backend", "clean", "etl", "signal_precompute.py"), "args": []},
    {"name": "daily_sync", "script": os.path.join("backend", "collector", "etl", "daily_snapshot_sync.py"), "args": ["--latest"]},
    {"name": "parquet_export", "script": os.path.join("backend", "clean", "enrich", "export_parquet.py"), "args": []},
]

# ===================== 工具函数 =====================
_loggers = {}
def setup_task_logger(task_name: str) -> logging.Logger:
    """带缓存的 Logger，防止重复打印"""
    if task_name in _loggers:
        return _loggers[task_name]
        
    logger = logging.getLogger(f"task_{task_name}")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    
    date_str = datetime.now().strftime("%Y%m%d")
    log_path = os.path.join(LOG_DIR, f"{task_name}_{date_str}.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    
    handler = RotatingFileHandler(log_path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    handler.setFormatter(IsoFormatter(LOG_FORMAT))
    logger.addHandler(handler)
    
    _loggers[task_name] = logger
    return logger

def _parse_task_result(stdout_text: str) -> tuple:
    """使用 ^ 锚点防止匹配错误日志中的 JSON"""
    rows_affected = None
    extra_metrics = None
    match = re.search(r'^TASK_RESULT:(\{.*\})', stdout_text, re.MULTILINE | re.DOTALL)
    if match:
        try:
            payload = json.loads(match.group(1))
            rows_affected = payload.get("rows_affected")
            extra_metrics = payload.get("extra_metrics")
        except json.JSONDecodeError:
            pass
    return rows_affected, extra_metrics

def get_latest_trade_date(engine) -> str:
    queries = [
        "SELECT MAX(cal_date) FROM trade_calendar WHERE is_open = 1 AND cal_date <= CURRENT_DATE",
        "SELECT MAX(trade_date) FROM stock_quotes",
    ]
    with engine.connect() as conn:
        for q in queries:
            try:
                r = conn.execute(text(q)).scalar()
                if r is not None: return str(r)[:10]
            except Exception:
                pass  # 查询失败时静默跳过，使用默认日期
    return datetime.now().strftime("%Y-%m-%d")

def generate_batch_id() -> str:
    return f"{date.today().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"

def is_retryable_error(exit_code: int, stderr: str) -> bool:
    if exit_code == 0: return True
    fatal_keywords = ["SyntaxError", "ImportError", "ModuleNotFoundError", "TableNotFound",
                      "ProgrammingError", "AttributeError", "NameError", "TypeError",
                      "KeyError", "ValueError", "NotImplementedError"]
    for keyword in fatal_keywords:
        if keyword in stderr: return False
    return True


# ===================== 阶段门禁 + 行数骤降告警（协作单 56.0） =====================
# 背景：2026-10-15 阶段 2（daily_import）**静默死亡**（当日日线 0 落库、台账卡 running、stdout
# 因全缓冲随进程被杀而丢失），阶段 3 仍照跑并全部报成功 → 对近乎空的数据算指标/宽表并回写
# 成功状态，形成「假成功静默丢一天 A 股数据」（当日 cn 仅 26 行 vs 近 20 日中位数 ~5211）。
GATE_MARKET = 'cn'
GATE_MIN_RATIO = 0.90          # 当日覆盖数 / 近 N 日中位数
GATE_LOOKBACK = 20
ROWS_COLLAPSE_MIN_RATIO = 0.50  # 任务行数 / 近 N 次中位数（仅告警，不阻断）
# 覆盖量稳定、可用于「骤降」判定的任务白名单（排除 signal_precompute 等天然波动大的任务）
ROWS_COLLAPSE_TASKS = {'daily_import', 'daily_sync', 'fill_missing_data',
                       'indicators_compute', 'parquet_export'}


def _market_daily_median(engine, before_date: str, lookback: int = GATE_LOOKBACK) -> float:
    """近 `lookback` 个交易日的 cn 日线覆盖数中位数（不含 `before_date` 当天）；无基线返回 0。"""
    sql = """
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY n)
        FROM (
            SELECT trade_date, COUNT(DISTINCT code) AS n
            FROM stock_quotes
            WHERE market = :m AND cycle = '1d' AND trade_date < :d
            GROUP BY trade_date
            ORDER BY trade_date DESC
            LIMIT :k
        ) t
    """
    with engine.connect() as conn:
        v = conn.execute(text(sql), {"m": GATE_MARKET, "d": before_date, "k": lookback}).scalar()
    return float(v) if v is not None else 0.0


def check_coverage_gate(engine, data_date: str = None) -> tuple:
    """阶段 3 前置门禁：消费上游产物前校验「当日该市场入库覆盖」是否达近 20 日中位数的 90%。

    数据不足即**拒绝执行**（非零退出）并 CRITICAL 告警，避免「上游没产出、下游照跑报成功」。
    应急开关：环境变量 `CN_STAGE3_GATE=0` 可临时关闭；查询/基线不可用时按**不阻断**处理。

    Returns:
        (passed: bool, message: str)
    """
    if os.environ.get('CN_STAGE3_GATE', '1') == '0':
        return True, '门禁已通过环境变量 CN_STAGE3_GATE=0 关闭'
    d = data_date or get_latest_trade_date(engine)
    try:
        with engine.connect() as conn:
            n = conn.execute(text(
                "SELECT COUNT(DISTINCT code) FROM stock_quotes "
                "WHERE market = :m AND cycle = '1d' AND trade_date = :d"
            ), {"m": GATE_MARKET, "d": d}).scalar()
        n = int(n or 0)
        baseline = _market_daily_median(engine, str(d)[:10])
    except Exception as e:  # 查询异常时不阻断（下游任务本身也需要 DB，会自行失败）
        return True, f'门禁查询异常（{type(e).__name__}: {e}），按不阻断处理'
    if baseline <= 0:
        return True, f'无近 {GATE_LOOKBACK} 日基线（可能为新库），跳过门禁'
    ratio = n / baseline
    msg = (f'A股 {str(d)[:10]} 入库 {n} 只 / 近 {GATE_LOOKBACK} 日中位数 {baseline:.0f} '
           f'= {ratio:.1%}（阈值 {GATE_MIN_RATIO:.0%}）')
    return ratio >= GATE_MIN_RATIO, msg


def check_task_rows_collapse(engine, task_name: str, stage: int) -> str:
    """任务行数骤降**告警**（不阻断）：本次 `rows_affected` < 近 N 次中位数一半时返回告警文案。

    用于「阶段 2 跑完但只写入极少量行」这类**假成功**场景（本次 26 行即属此列）。
    """
    sql = """
        SELECT rows_affected FROM task_run_log
        WHERE task_name = :t AND stage = :s AND status = 'success'
          AND rows_affected IS NOT NULL AND rows_affected > 0
        ORDER BY id DESC LIMIT :k
    """
    try:
        with engine.connect() as conn:
            rows = [int(r[0]) for r in conn.execute(
                text(sql), {"t": task_name, "s": stage, "k": GATE_LOOKBACK}).fetchall()]
    except Exception:
        return None
    if len(rows) < 3:            # 样本不足不判（避免新任务误报）
        return None
    cur, history = rows[0], sorted(rows[1:])
    median = history[len(history) // 2]
    if median <= 0 or cur >= median * ROWS_COLLAPSE_MIN_RATIO:
        return None
    return (f'[{task_name}] 行数骤降：本次 {cur} 行 / 近 {len(history)} 次中位数 {median} 行'
            f' = {cur / median:.1%}（阈值 {ROWS_COLLAPSE_MIN_RATIO:.0%}），疑似上游未产出')

# ===================== 跨平台文件锁 =====================
class FileLock:
    """兼容 Windows (msvcrt) 和 Unix (fcntl)，支持僵尸锁检测与清理"""

    def __init__(self, lock_path: str):
        self.lock_path = lock_path
        self.lock_fd = None

    def _read_lock_info(self) -> tuple:
        """读取锁文件内容，返回 (pid: int|None, info: str)"""
        try:
            if os.path.exists(self.lock_path):
                content = open(self.lock_path).read().strip()
                if not content:
                    return None, ""
                # 格式: "PID|timestamp"
                parts = content.split("|", 1)
                pid = int(parts[0]) if parts[0].isdigit() else None
                return pid, content
        except Exception:
            pass
        return None, ""

    def _is_pid_alive(self, pid: int) -> bool:
        """检查进程是否存活"""
        try:
            os.kill(pid, 0)
            return True
        except (OSError, ProcessLookupError):
            return False

    def _cleanup_stale_lock(self):
        """清理僵尸锁文件"""
        try:
            if os.path.exists(self.lock_path):
                os.remove(self.lock_path)
        except OSError:
            pass

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)

        # 先检查已有锁是否僵尸锁
        prev_pid, prev_info = self._read_lock_info()
        if prev_pid is not None and not self._is_pid_alive(prev_pid):
            print(f"[INFO] 检测到僵尸锁 (PID={prev_pid} 已不存在)，自动清理")
            self._cleanup_stale_lock()
            prev_pid, prev_info = None, ""

        self.lock_fd = open(self.lock_path, "w")
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.lock_fd.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            self.lock_fd.write(f"{os.getpid()}|{datetime.now().isoformat()}\n")
            self.lock_fd.flush()
            return True
        except (IOError, OSError):
            self.lock_fd.close()
            self.lock_fd = None

            # 再次检查是否是僵尸锁（持有锁的进程可能刚好在获取锁之后退出）
            if prev_pid is not None:
                if self._is_pid_alive(prev_pid):
                    print(f"[WARN] 另一个 runner 实例正在运行 (PID={prev_pid})，本次退出")
                else:
                    print(f"[WARN] 锁文件被占用但进程 (PID={prev_pid}) 已不存在，可能是瞬时竞争，稍后重试")
            else:
                print(f"[WARN] 另一个 runner 实例正在运行 (未知PID)，本次退出")
            return False

    def release(self):
        if self.lock_fd:
            try:
                if os.name == 'nt':
                    import msvcrt
                    self.lock_fd.seek(0)
                    msvcrt.locking(self.lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
                self.lock_fd.close()
            except Exception:
                pass
            finally:
                self.lock_fd = None
            # 清理锁文件
            self._cleanup_stale_lock()

# ===================== TaskLogger =====================
class TaskLogger:
    def __init__(self, engine):
        self.engine = engine
        self.data_date = get_latest_trade_date(engine)
        self.batch_id = generate_batch_id()

    def log_start(self, task_name: str, stage: int) -> int:
        insert_sql = text("""
            INSERT INTO task_run_log (task_name, stage, start_time, status, data_date, batch_id)
            VALUES (:task_name, :stage, :start_time, 'running', :data_date, :batch_id) RETURNING id
        """)
        try:
            with self.engine.connect() as conn:
                r = conn.execute(insert_sql, {"task_name": task_name, "stage": stage,
                    "start_time": datetime.now(), "data_date": self.data_date, "batch_id": self.batch_id})
                conn.commit()
                return r.scalar()
        except OperationalError as e:
            print(f"  [WARN] task_run_log 写入失败: {e}")
            return -1

    def log_end(self, log_id: int, task_name: str, stage: int, success: bool, exit_code: int, 
                error_message: str, rows_affected: int = None, extra_metrics: dict = None):
        if log_id < 0: return
        update_sql = text("""
            UPDATE task_run_log SET end_time = :end_time, status = :status, exit_code = :exit_code,
            error_message = :error_message, rows_affected = :rows_affected, extra_metrics = :extra_metrics
            WHERE id = :id
        """)
        try:
            with self.engine.connect() as conn:
                conn.execute(update_sql, {"id": log_id, "end_time": datetime.now(),
                    "status": "success" if success else "failed", "exit_code": exit_code,
                    "error_message": error_message or None, "rows_affected": rows_affected,
                    "extra_metrics": json.dumps(extra_metrics) if extra_metrics else None})
                conn.commit()
        except OperationalError as e:
            print(f"  [WARN] task_run_log 更新失败: {e}")

# ===================== 状态查询与僵尸清理（增加 stage 过滤） =====================
def get_last_batch_status(engine, data_date: str, tasks: list, stage: int = None) -> tuple:
    """返回 (success_count, total, has_bad)
    
    total 始终为任务列表长度，防止部分任务有记录时误判为全部完成。
    """
    task_names = [t["name"] for t in tasks]
    total_tasks = len(tasks)
    sql = text("""
        WITH latest_tasks AS (
            SELECT DISTINCT ON (task_name) task_name, status
            FROM task_run_log
            WHERE data_date = :data_date 
              AND task_name = ANY(:task_names)
              AND (stage = :stage OR :stage IS NULL)
            ORDER BY task_name, id DESC
        )
        SELECT 
            COUNT(*) FILTER (WHERE status = 'success') AS success_count,
            COUNT(*) FILTER (WHERE status IN ('failed', 'running')) AS bad_count
        FROM latest_tasks
    """)
    with engine.connect() as conn:
        row = conn.execute(sql, {"data_date": data_date, "task_names": task_names, "stage": stage}).fetchone()
        if row is None:
            return 0, total_tasks, False
        success_cnt, bad_cnt = row
        return (success_cnt or 0), total_tasks, (bad_cnt or 0) > 0

def get_task_db_status(engine, data_date: str, task_name: str, stage: int = None) -> str:
    sql = text("""
        SELECT status FROM task_run_log
        WHERE data_date = :data_date AND task_name = :task_name
          AND (stage = :stage OR :stage IS NULL)
        ORDER BY id DESC LIMIT 1
    """)
    with engine.connect() as conn:
        r = conn.execute(sql, {"data_date": data_date, "task_name": task_name, "stage": stage}).scalar()
        return r if r else "pending"

def is_zombie_task(engine, data_date: str, task_name: str, stage: int = None) -> bool:
    sql = text("""
        SELECT start_time FROM task_run_log
        WHERE data_date = :data_date AND task_name = :task_name 
          AND status = 'running'
          AND (stage = :stage OR :stage IS NULL)
        ORDER BY id DESC LIMIT 1
    """)
    with engine.connect() as conn:
        row = conn.execute(sql, {"data_date": data_date, "task_name": task_name, "stage": stage}).fetchone()
        if row is None: return False
        return (datetime.now() - row[0]).total_seconds() > ZOMBIE_THRESHOLD_SEC

def cleanup_zombie_task(engine, data_date: str, task_name: str, stage: int = None) -> bool:
    sql = text("""
        UPDATE task_run_log SET status = 'failed',
        error_message = :err_msg, end_time = NOW()
        WHERE data_date = :data_date AND task_name = :task_name 
          AND status = 'running'
          AND (stage = :stage OR :stage IS NULL)
    """)
    with engine.connect() as conn:
        result = conn.execute(sql, {
            "data_date": data_date, "task_name": task_name,
            "stage": stage,
            "err_msg": f"僵尸进程自动清理（超过 {ZOMBIE_THRESHOLD_SEC//60} 分钟无响应）"
        })
        conn.commit()
        return result.rowcount > 0

# ===================== 任务执行 =====================
def run_task(task, task_logger: TaskLogger, stage: int, engine) -> bool:
    task_name = task["name"]
    script_path = os.path.join(BASE_DIR, task["script"])
    cmd = [PYTHON, script_path] + task["args"]
    
    log_id = task_logger.log_start(task_name, stage)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] 开始执行任务: {task_name}")
    
    task_logger_instance = setup_task_logger(task_name)
    task_logger_instance.info(f"开始执行 {task_name} | CMD: {' '.join(cmd)}")
    
    try:
        task_timeout = task.get("timeout", TASK_TIMEOUT_SEC)
        env = os.environ.copy()
        backend_dir = os.path.join(BASE_DIR, "backend")
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{backend_dir}:{existing_pythonpath}" if existing_pythonpath else backend_dir
        proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, 
                              encoding="utf-8", timeout=task_timeout, env=env)
        
        if proc.stdout: task_logger_instance.info(proc.stdout)
        if proc.stderr: task_logger_instance.warning(proc.stderr)
        
        elapsed = (datetime.now() - datetime.strptime(now, "%Y-%m-%d %H:%M:%S")).total_seconds()
        task_logger_instance.info(f"完成 {task_name}，耗时 {elapsed:.1f}s，退出码 {proc.returncode}")
        
        rows_affected, extra_metrics = _parse_task_result(proc.stdout or "")
        
        if proc.returncode == 0:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] ✅ {task_name} 成功" + (f" | 行数: {rows_affected}" if rows_affected else ""))
            task_logger.log_end(log_id, task_name, stage, True, 0, None, rows_affected, extra_metrics)
            return True
        else:
            raise subprocess.CalledProcessError(proc.returncode, cmd, proc.stdout, proc.stderr)

    except subprocess.TimeoutExpired:
        err_msg = f"任务超时 (超过 {task_timeout // 60} 分钟)"
        print(f"[{datetime.now().strftime('%H:%M:%S')}] ⏰ {task_name} {err_msg}")
        task_logger_instance.error(err_msg)
        task_logger.log_end(log_id, task_name, stage, False, -2, err_msg)
        return False
        
    except subprocess.CalledProcessError as e:
        err_msg = f"Exit code: {e.returncode}"
        print(f"[{datetime.now().strftime('%H:%M:%S')}] ❌ {task_name} 失败，错误码: {e.returncode}")
        if e.stdout: task_logger_instance.error(e.stdout)
        if e.stderr: task_logger_instance.error(e.stderr)
            
        stderr = e.stderr or ""
        retryable = is_retryable_error(e.returncode, stderr)
        if not retryable:
            err_msg += " (不可重试错误，建议检查代码)"
            
        rows_affected, extra_metrics = _parse_task_result(e.stdout or "")
        task_logger.log_end(log_id, task_name, stage, False, e.returncode, err_msg, rows_affected, extra_metrics)
        return False
        
    except Exception as e:
        err_msg = str(e)
        print(f"[{datetime.now().strftime('%H:%M:%S')}] 💥 {task_name} 异常: {err_msg}")
        task_logger_instance.error(f"异常: {err_msg}", exc_info=True)
        task_logger.log_end(log_id, task_name, stage, False, -1, err_msg)
        return False

def run_task_chain(task_logger: TaskLogger, engine, tasks: list, stage: int) -> tuple:
    data_date = task_logger.data_date
    batch_id = task_logger.batch_id
    completed = 0
    failed_task = None
    
    print(f"\n[INFO] batch_id={batch_id} | data_date={data_date} | 任务数={len(tasks)} | stage={stage}")
    
    for i, task in enumerate(tasks, 1):
        task_name = task["name"]
        
        # 查询全局最新状态（按阶段过滤）
        db_status = get_task_db_status(engine, data_date, task_name, stage)
            
        if db_status == "success":
            print(f"  [{i}/{len(tasks)}] ⏭ {task_name} — 今日已成功，跳过")
            completed += 1
            continue
            
        if db_status == "running":
            # 文件锁保证单实例，任何 running 状态都是遗留状态 → 直接清理并继续执行
            print(f"  [{i}/{len(tasks)}] 💀 {task_name} — 检测到遗留 running 状态，自动清理并重新执行")
            cleanup_zombie_task(engine, data_date, task_name, stage)
            # 清理后重置状态为 pending，继续执行
            db_status = "pending"

        print(f"\n--- [{i}/{len(tasks)}] 执行 {task_name} ---")
        success = run_task(task, task_logger, stage=stage, engine=engine)
        if success:
            completed += 1
            # 行数骤降告警（协作单 56.0，仅告警不阻断）：覆盖量稳定任务的行数跌破近 N 次中位数一半
            if task_name in ROWS_COLLAPSE_TASKS:
                _collapse = check_task_rows_collapse(engine, task_name, stage)
                if _collapse:
                    print(f"  ⚠️ {_collapse}")
                    append_alerts([{'level': 'CRITICAL', 'market': GATE_MARKET, 'message': _collapse}])
        else:
            failed_task = task_name
            print(f"\n!!! 任务链中断：{failed_task} 失败 !!!")
            break
            
    return (failed_task is None and completed == len(tasks)), failed_task

# ===================== 主函数 =====================
def main():
    parser = argparse.ArgumentParser(description='每日盘后多阶段任务调度器 v11')
    parser.add_argument('--stage', type=int,
                        choices=[STAGE_PRE_IMPORT, STAGE_DAILY_IMPORT, STAGE_DAILY_COMPUTE],
                        help='执行阶段: 1=健康检查+股票列表+复权因子, 2=日线导入, 3=补全→基本面→指标→信号→宽表→Parquet')
    parser.add_argument('--dry-run', action='store_true', help='试运行模式：只打印计划执行的任务')
    args = parser.parse_args()

    stage_map = {
        STAGE_PRE_IMPORT: (STAGE1_TASKS, STAGE_PRE_IMPORT, "阶段1 (15:30) | 健康检查 + 股票列表同步 + 复权因子同步"),
        STAGE_DAILY_IMPORT: (STAGE2_TASKS, STAGE_DAILY_IMPORT, "阶段2 (17:30) | 日线行情导入"),
        STAGE_DAILY_COMPUTE: (STAGE3_TASKS, STAGE_DAILY_COMPUTE, "阶段3 (18:15) | 补全→基本面→指标→形态→信号→宽表→Parquet"),
    }

    if args.stage in stage_map:
        tasks, current_stage, stage_label = stage_map[args.stage]
    else:
        # 全量模式：顺序执行阶段1→3（仅日级数据）
        tasks = STAGE1_TASKS + STAGE2_TASKS + STAGE3_TASKS
        current_stage = None
        stage_label = "全量 (阶段1→3 顺序执行，仅日级数据)"

    file_lock = FileLock(LOCK_FILE)
    lock_acquired = file_lock.acquire()
    if not lock_acquired:
        # 锁被占用时等待重试（最多 5 次，每次 60 秒），避免 Stage 间时间窗口重叠导致跳过
        for retry in range(1, 6):
            print(f"[WARN] 文件锁被占用，60 秒后重试 ({retry}/5)...")
            time.sleep(60)
            lock_acquired = file_lock.acquire()
            if lock_acquired:
                break
        if not lock_acquired:
            print("[ERROR] 5 次重试后仍无法获取文件锁，退出")
            sys.exit(1)

    os.makedirs(LOG_DIR, exist_ok=True)

    # 2026-12-11：数据下载/清洗期间保活后端；阶段3（或全量）结束后释放并停止后端。
    pin_acquired = False
    if not args.dry_run:
        pin_acquired = _backend_lifecycle("acquire")

    # 日志保留治理：删除超过 30 天的 cron 每日任务明细日志（文件锁保证单实例，每日清理一次）
    try:
        _removed = cleanup_cron_logs(LOG_DIR, keep_days=30)
        if _removed:
            print(f"[INFO] 已清理 {_removed} 个超过 30 天的 cron 明细日志")
    except Exception as e:
        print(f"[WARN] 日志保留清理失败: {e}")
    try:
        engine = _get_db_engine()
        task_logger = TaskLogger(engine)
        
        start_time = datetime.now()
        print("=" * 60)
        print(f"【每日盘后多阶段任务 v11】| {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"执行阶段: {stage_label}")
        print(f"Python: {PYTHON}")
        print(f"任务数: {len(tasks)} | batch_id: {task_logger.batch_id}")
        print(f"data_date: {task_logger.data_date}")
        print("=" * 60)

        # 启动时清理：文件锁保证单实例，清理当前阶段所有遗留 running 记录
        cleaned = 0
        for task in tasks:
            if get_task_db_status(engine, task_logger.data_date, task["name"], current_stage) == "running":
                cleanup_zombie_task(engine, task_logger.data_date, task["name"], current_stage)
                cleaned += 1
        if cleaned:
            print(f"[INFO] 启动时清理了 {cleaned} 个遗留 running 记录")
        else:
            print("[INFO] 无遗留 running 记录需清理")

        # Dry-run 模式
        if args.dry_run:
            print("\n🔍 [DRY-RUN] 试运行模式，以下任务将被执行：")
            for i, task in enumerate(tasks, 1):
                status = get_task_db_status(engine, task_logger.data_date, task["name"], current_stage)
                if status == "success":
                    icon = "⏭"
                elif status == "running":
                    icon = "⏳"  # 运行中
                else:
                    icon = "▶️"
                print(f"  [{i}/{len(tasks)}] {icon} {task['name']} (当前状态: {status})")
            sys.exit(0)

        # 阶段 3 前置门禁（协作单 56.0）：上游未产出当日数据时拒绝执行，避免「对空数据算下游并报成功」
        if current_stage == STAGE_DAILY_COMPUTE:
            _gate_ok, _gate_msg = check_coverage_gate(engine, task_logger.data_date)
            if _gate_ok:
                print(f"[INFO] 阶段3 前置门禁通过：{_gate_msg}")
            else:
                _alert = f"[阶段3 门禁] A股当日数据未产出，已拒绝执行下游任务（防假成功）：{_gate_msg}"
                print(f"[ERROR] {_alert}")
                append_alerts([{'level': 'CRITICAL', 'market': GATE_MARKET, 'message': _alert}])
                sys.exit(2)

        # 检查是否该阶段全部任务已完成（忽略批次）
        success_cnt, total, has_bad = get_last_batch_status(engine, task_logger.data_date, tasks, current_stage)
        if success_cnt == total and not has_bad:
            print(f"\n[INFO] 今日({task_logger.data_date})该阶段全部任务已完成，无需重复执行")
            sys.exit(0)

        for attempt in range(1, MAX_RETRIES + 1):
            if attempt > 1:
                print(f"\n{'=' * 60}\n【第 {attempt}/{MAX_RETRIES} 次重试】\n{'=' * 60}")
                
            if current_stage is not None:
                all_success, failed_task = run_task_chain(task_logger, engine, tasks, current_stage)
            else:
                # 全量模式：顺序执行阶段1→3，每个阶段独立写入 stage 值
                all_success, failed_task = run_task_chain(task_logger, engine, STAGE1_TASKS, STAGE_PRE_IMPORT)
                if all_success:
                    all_success, failed_task = run_task_chain(task_logger, engine, STAGE2_TASKS, STAGE_DAILY_IMPORT)
                if all_success:
                    all_success, failed_task = run_task_chain(task_logger, engine, STAGE3_TASKS, STAGE_DAILY_COMPUTE)
            
            if all_success:
                elapsed = (datetime.now() - start_time).total_seconds()
                print("\n" + "=" * 60)
                print(f"【全部完成】{len(tasks)}/{len(tasks)} 任务成功 | 耗时 {elapsed:.1f}s | batch_id: {task_logger.batch_id}")
                print("=" * 60)
                # 记录整体流水线状态
                _pid = task_logger.log_start('etl_pipeline', PIPELINE_STAGE)
                task_logger.log_end(_pid, 'etl_pipeline', PIPELINE_STAGE, True, 0, None, None,
                                    {"elapsed_seconds": round(elapsed, 1), "total_tasks": len(tasks), "failed_task": None})
                sys.exit(0)
                
            if failed_task:
                sql = text("""
                    SELECT error_message FROM task_run_log
                    WHERE data_date = :data_date AND task_name = :task_name
                      AND (stage = :stage OR :stage IS NULL)
                    ORDER BY id DESC LIMIT 1
                """)
                with engine.connect() as conn:
                    row = conn.execute(sql, {"data_date": task_logger.data_date, "task_name": failed_task, "stage": current_stage}).fetchone()
                    if row and row[0] and "不可重试错误" in row[0]:
                        print(f"\n!!! 任务 {failed_task} 发生不可重试错误，终止重试 !!!")
                        elapsed = (datetime.now() - start_time).total_seconds()
                        _pid = task_logger.log_start('etl_pipeline', PIPELINE_STAGE)
                        task_logger.log_end(_pid, 'etl_pipeline', PIPELINE_STAGE, False, 1,
                                            f"不可重试错误: {failed_task}", None,
                                            {"elapsed_seconds": round(elapsed, 1), "total_tasks": len(tasks), "failed_task": failed_task})
                        sys.exit(1)

            if attempt < MAX_RETRIES:
                next_time = datetime.now() + timedelta(seconds=RETRY_INTERVAL_SEC)
                print(f"\n⏸ 等待 {RETRY_INTERVAL_SEC // 60} 分钟后重试... | 下次: {next_time.strftime('%H:%M:%S')}")
                time.sleep(RETRY_INTERVAL_SEC)

        elapsed = (datetime.now() - start_time).total_seconds()
        print("\n" + "=" * 60)
        print(f"【达到最大重试次数】{MAX_RETRIES}次后仍未全部成功 | 在 [{failed_task}] 中断")
        print("=" * 60)
        _pid = task_logger.log_start('etl_pipeline', PIPELINE_STAGE)
        task_logger.log_end(_pid, 'etl_pipeline', PIPELINE_STAGE, False, 1,
                            f"重试{MAX_RETRIES}次后未全部成功，在 [{failed_task}] 中断", None,
                            {"elapsed_seconds": round(elapsed, 1), "total_tasks": len(tasks), "failed_task": failed_task})
        # 告警落盘（协作单 57.0）：重试耗尽后此前只退出码 1、无 alerts.log 记录，
        # 与「失败即响铃」口径不符 → 补一条 CRITICAL，供看板汇总与人工晨检
        append_alerts([{'level': 'CRITICAL', 'market': GATE_MARKET,
                        'message': f"{failed_task} 重试{MAX_RETRIES}次后仍失败，任务链中断"}])
        sys.exit(1)

    finally:
        file_lock.release()
        if pin_acquired and args.stage in (None, STAGE_DAILY_COMPUTE):
            _backend_lifecycle("release", "--stop")

if __name__ == "__main__":
    main()