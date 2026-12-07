#!/usr/bin/env python3
"""
daily_snapshot_sync.py - 每日快照宽表增量同步脚本

用于将 stock_quotes、stock_basic、stock_indicators 三表数据合并到
stock_daily_snapshot 宽表，支持首次全量同步和每日增量同步。

可通过 Airflow/Cron 调度执行。

【必需的数据库索引】
CREATE INDEX idx_quotes_cycle_date_code ON stock_quotes(cycle, trade_date DESC, code);
CREATE INDEX idx_indicators_code_cycle_date ON stock_indicators(code, cycle, trade_date DESC);
CREATE UNIQUE INDEX idx_snapshot_code_date ON stock_daily_snapshot(code, trade_date);
CREATE INDEX idx_basic_code ON stock_basic(code);
CREATE INDEX idx_daily_basic_code_date ON stock_daily_basic(code, trade_date);

【依赖说明】
- stock_indicators 表需预先计算并存储 MA5/MA10/MA20/V_MA5/BOLL 等指标。
- 本脚本从该表直接读取这些指标，避免重复计算。
"""

import os
import sys
import json
import argparse
import logging
from datetime import datetime, timedelta
from typing import Optional

backend_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
project_dir = os.path.dirname(backend_dir)
sys.path.insert(0, backend_dir)
sys.path.insert(0, project_dir)  # 确保 backend 包可导入

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, Session
from collector.db.models import StockDailySnapshot, Base
from backend.utils.market_classifier import build_listed_board_sql_case
from utils.logger import configure_root_logging

logger = logging.getLogger(__name__)

# TODO(P2): 从 StockDailySnapshot 模型动态生成 INSERT/SELECT/UPDATE 列清单，
# 消除 3 处硬编码的字段列表，降低新增字段时的维护成本。
# 示例：columns = [c.name for c in StockDailySnapshot.__table__.columns if not c.primary_key]


def _get_snapshot_columns() -> list[str]:
    """从模型动态获取宽表列清单（排除主键 code/trade_date）。"""
    from sqlalchemy import inspect
    mapper = inspect(StockDailySnapshot)
    return [c.name for c in mapper.columns if c.name not in ('code', 'trade_date')]


# 2026-06-22 修复：涨跌停阈值使用精确值（考虑浮点误差，使用略低于理论阈值）
# 理论阈值：主板10%，创业板/科创板20%，北交所30%
# 实际判断：>=9.95/>=19.95/>=29.95，避免浮点误差导致漏判
LIMIT_THRESHOLDS = {
    'main_board': 9.95,  # 主板涨停阈值（理论10%）
    'gem': 19.95,        # 创业板/科创板涨停阈值（理论20%）
    'beijing': 29.95,    # 北交所涨停阈值（理论30%）
}

# 宽表布尔字段契约数量（2026-12-07 选股导出缺陷）：
# 导出链路按「布尔字段数」做契约校验，多一个少一个都视为回归。
# 当前 27 个 = 状态 4 + 突破 2 + 技术形态 14 + MACD 交叉 2 + K线形态 5。
EXPECTED_BOOL_COLUMN_COUNT = 27

# CCI 覆盖率下限：停牌/次新股不足 14 日会为空，但整列全空即视为采集链路失败。
CCI_MIN_COVERAGE = 0.8


def _build_listed_board_sql(market: str) -> str:
    """构建 listed_board 的 SQL 片段。

    港股/美股不适用 A 股代码前缀板块分类（build_listed_board_sql_case 会落到 ELSE），
    因此按 market 分支直接映射到 '港股'/'美股'。

    Args:
        market: 市场类型（cn/hk/us）

    Returns:
        生成 listed_board 的 CASE WHEN ... END SQL 表达式
    """
    if market == 'cn':
        return build_listed_board_sql_case()
    # 港股/美股直接用 market 映射板块名称
    return """
        CASE
            WHEN q.market = 'hk' THEN '港股'
            WHEN q.market = 'us' THEN '美股'
            ELSE '其他'
        END"""


def _build_is_st_sql(market: str) -> str:
    """构建 is_st（是否 ST）的 SQL 片段。

    A 股通过股票名称是否含 'ST' 判断；港股/美股名称可能误含 'ST'
    （如 "3M Company" 之类），且无 ST 标记约定，因此非 A 股恒为 FALSE。

    Args:
        market: 市场类型（cn/hk/us）

    Returns:
        is_st 的布尔 SQL 表达式
    """
    if market == 'cn':
        return "CASE WHEN b.name LIKE '%ST%' THEN TRUE ELSE FALSE END"
    # 港股/美股无 ST 概念，恒为 FALSE
    return "FALSE"


def _build_limit_threshold_sql(market: str, is_up: bool) -> str:
    """构建涨跌停判断的 SQL 片段。

    港股/美股无涨跌停限制，limit_up / limit_down 恒为 FALSE。
    A 股沿用代码前缀（创业板/科创板 20%、北交所 30%、其余主板 10%）分档判断。

    Args:
        market: 市场类型（cn/hk/us）
        is_up: True 表示涨停，False 表示跌停

    Returns:
        涨/跌停判断的布尔 SQL 表达式
    """
    if market != 'cn':
        # 港股/美股无涨跌停，恒为 FALSE（不再使用 code 前缀判断）
        return "FALSE"
    op = '>=' if is_up else '<='
    neg = '' if is_up else '-'
    return f"""
        CASE
          WHEN q.pre_close IS NOT NULL AND q.pre_close > 0
            AND (b.list_date IS NULL
                 OR CAST(:target_date AS DATE) - b.list_date > 5) THEN
            CASE
              WHEN q.code LIKE '300%' OR q.code LIKE '301%' OR q.code LIKE '302%'
                   OR q.code LIKE '688%' OR q.code LIKE '689%' THEN
                (q.close - q.pre_close) / q.pre_close * 100 {op} {neg}:gem_limit
              WHEN q.code LIKE '92%' OR q.code LIKE '8%' OR q.code LIKE '43%' THEN
                (q.close - q.pre_close) / q.pre_close * 100 {op} {neg}:bj_limit
              ELSE
                (q.close - q.pre_close) / q.pre_close * 100 {op} {neg}:main_limit
            END
          ELSE FALSE
        END"""


def sync_daily_snapshot(session: Session, target_date: str, market: str = 'cn') -> int:
    """同步指定日期的宽表数据，返回影响行数。

    Args:
        session: SQLAlchemy 会话
        target_date: 目标交易日（YYYY-MM-DD）
        market: 市场类型（cn/hk/us），默认 'cn'（原 A 股行为）
    """
    try:
        logger.info(f"🔄 开始同步 {market} {target_date} 的宽表数据...")

        # 按 market 分支生成差异 SQL 片段（两种分支结构不同，允许 f-string 选段）
        listed_board_sql = _build_listed_board_sql(market)
        is_st_sql = _build_is_st_sql(market)
        limit_up_sql = _build_limit_threshold_sql(market, is_up=True)
        limit_down_sql = _build_limit_threshold_sql(market, is_up=False)

        upsert_sql = text(f"""
            INSERT INTO stock_daily_snapshot (
                code, market, stock_name, listed_board, industry, sub_industry, area,
                trade_date, open, high, low, close, pre_close, volume, amount, adjust_type,
                change, change_pct, pe, pe_ttm, pb, market_cap, circ_mv, turnover_rate, volume_ratio,
                dv_ratio, dv_ttm, ps, ps_ttm, float_share,
                ma5, ma10, ma20, ma60, v_ma5, rsi_6, macd, dif, dea, rsi_12, rsi_24,
                boll_upper, boll_mid, boll_lower,
                ema5, ema10, ema20, ema60, atr, kdj_k, kdj_d, kdj_j,
                break_high_20, break_high_60, consec_up_days, vol_ratio_5,
                is_st, is_new, limit_up, limit_down,
                is_macd_golden_cross, is_macd_dead_cross,
                pattern_morning_star, pattern_evening_star,
                pattern_bullish_engulfing, pattern_bearish_engulfing,
                pattern_hammer
            )
            WITH
            qdata AS (
                SELECT code, market, trade_date, open, high, low, close, pre_close, volume, amount, adjust_type
                FROM stock_quotes
                WHERE cycle = '1d' AND trade_date = :target_date AND market = :market
            ),
            win AS (
                SELECT code, trade_date, close, high, volume
                FROM stock_quotes
                WHERE cycle = '1d'
                  AND trade_date <= :target_date
                  AND trade_date >= CAST(:target_date AS DATE) - INTERVAL '70 days'
                  AND code IN (SELECT code FROM qdata)
                  AND market = :market
            ),
            ranked AS (
                SELECT code, trade_date, close, high, volume,
                       ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn
                FROM win
            ),
            stats AS (
                SELECT code,
                       MAX(high) FILTER (WHERE rn BETWEEN 2 AND 21) AS high_20,
                       MAX(high) FILTER (WHERE rn BETWEEN 2 AND 61) AS high_60,
                       AVG(volume) FILTER (WHERE rn BETWEEN 2 AND 6) AS vol_5_avg
                FROM ranked
                GROUP BY code
            ),
            -- 【修复】先计算LEAD，再计算SUM，避免窗口函数嵌套
            lead_calc AS (
                SELECT code, close, rn,
                       LEAD(close) OVER (PARTITION BY code ORDER BY rn) AS prev_close
                FROM ranked
            ),
            consec AS (
                SELECT code, COUNT(*) AS consec_up_days
                FROM (
                    SELECT code,
                           SUM(CASE WHEN close > prev_close THEN 0 ELSE 1 END)
                               OVER (PARTITION BY code ORDER BY rn) AS grp
                    FROM lead_calc
                ) flagged
                WHERE grp = 0
                GROUP BY code
            )
            SELECT
                q.code,
                q.market,
                COALESCE(b.name, '') AS stock_name,
                {listed_board_sql} AS listed_board,
                COALESCE(b.industry, '') AS industry,
                COALESCE(b.industry, '') AS sub_industry,
                COALESCE(b.area, '') AS area,
                q.trade_date,
                q.open, q.high, q.low, q.close, q.pre_close, q.volume, q.amount, q.adjust_type,
                ROUND(q.close - q.pre_close, 4) AS change,
                ROUND((q.close - q.pre_close) / NULLIF(q.pre_close, 0) * 100, 2) AS change_pct,
                db.pe, db.pe_ttm, db.pb,
                db.total_mv AS market_cap,
                db.circ_mv, db.turnover_rate, db.volume_ratio,
                db.dv_ratio, db.dv_ttm, db.ps, db.ps_ttm, db.float_share,
                ROUND(i.ma5::numeric, 2) AS ma5,
                ROUND(i.ma10::numeric, 2) AS ma10,
                ROUND(i.ma20::numeric, 2) AS ma20,
                ROUND(i.ma60::numeric, 2) AS ma60,
                s.vol_5_avg::bigint AS v_ma5,
                ROUND(i.rsi6::numeric, 2) AS rsi_6,
                ROUND(i.macd::numeric, 4) AS macd,
                ROUND(i.dif::numeric, 4) AS dif,
                ROUND(i.dea::numeric, 4) AS dea,
                ROUND(i.rsi12::numeric, 2) AS rsi_12,
                ROUND(i.rsi24::numeric, 2) AS rsi_24,
                ROUND(i.boll_upper::numeric, 2) AS boll_upper,
                ROUND(i.boll_mid::numeric, 2) AS boll_mid,
                ROUND(i.boll_lower::numeric, 2) AS boll_lower,
                ROUND(i.ema5::numeric, 2) AS ema5,
                ROUND(i.ema10::numeric, 2) AS ema10,
                ROUND(i.ema20::numeric, 2) AS ema20,
                ROUND(i.ema60::numeric, 2) AS ema60,
                ROUND(i.atr::numeric, 4) AS atr,
                ROUND(i.kdj_k::numeric, 2) AS kdj_k,
                ROUND(i.kdj_d::numeric, 2) AS kdj_d,
                ROUND(i.kdj_j::numeric, 2) AS kdj_j,
                (s.high_20 IS NOT NULL AND q.high > s.high_20) AS break_high_20,
                (s.high_60 IS NOT NULL AND q.high > s.high_60) AS break_high_60,
                COALESCE(c.consec_up_days, 0) AS consec_up_days,
                CASE WHEN s.vol_5_avg IS NOT NULL AND s.vol_5_avg > 0
                     THEN ROUND((q.volume / s.vol_5_avg)::numeric, 2) ELSE NULL END AS vol_ratio_5,
                {is_st_sql} AS is_st,
                CASE WHEN b.list_date IS NOT NULL 
                     AND b.list_date >= CAST(:target_date AS DATE) - INTERVAL '365 days' 
                     THEN TRUE ELSE FALSE END AS is_new,
                {limit_up_sql} AS limit_up,
                {limit_down_sql} AS limit_down,
                FALSE AS is_macd_golden_cross,
                FALSE AS is_macd_dead_cross,
                COALESCE(i.pattern_morning_star != 0, FALSE) AS pattern_morning_star,
                COALESCE(i.pattern_evening_star != 0, FALSE) AS pattern_evening_star,
                COALESCE(i.pattern_bullish_engulfing != 0, FALSE) AS pattern_bullish_engulfing,
                COALESCE(i.pattern_bearish_engulfing != 0, FALSE) AS pattern_bearish_engulfing,
                COALESCE(i.pattern_hammer != 0, FALSE) AS pattern_hammer
            FROM qdata q
            LEFT JOIN stock_basic b ON q.code = b.code AND b.market = :market
            LEFT JOIN stats s ON q.code = s.code
            LEFT JOIN consec c ON q.code = c.code
            LEFT JOIN stock_indicators i ON q.code = i.code AND i.cycle = '1d'
                AND i.trade_date = :target_date AND i.market = :market
            LEFT JOIN stock_daily_basic db ON q.code = db.code AND db.trade_date = :target_date
                AND db.market = :market
            ON CONFLICT (market, code, trade_date) DO UPDATE SET
                market = EXCLUDED.market,
                stock_name = EXCLUDED.stock_name,
                listed_board = EXCLUDED.listed_board,
                industry = EXCLUDED.industry,
                sub_industry = EXCLUDED.sub_industry,
                area = EXCLUDED.area,
                open = EXCLUDED.open,
                high = EXCLUDED.high,
                low = EXCLUDED.low,
                close = EXCLUDED.close,
                pre_close = EXCLUDED.pre_close,
                volume = EXCLUDED.volume,
                amount = EXCLUDED.amount,
                adjust_type = EXCLUDED.adjust_type,
                change = EXCLUDED.change,
                change_pct = EXCLUDED.change_pct,
                pe = EXCLUDED.pe,
                pe_ttm = EXCLUDED.pe_ttm,
                pb = EXCLUDED.pb,
                market_cap = EXCLUDED.market_cap,
                circ_mv = EXCLUDED.circ_mv,
                turnover_rate = EXCLUDED.turnover_rate,
                volume_ratio = EXCLUDED.volume_ratio,
                dv_ratio = EXCLUDED.dv_ratio,
                dv_ttm = EXCLUDED.dv_ttm,
                ps = EXCLUDED.ps,
                ps_ttm = EXCLUDED.ps_ttm,
                float_share = EXCLUDED.float_share,
                ma5 = EXCLUDED.ma5,
                ma10 = EXCLUDED.ma10,
                ma20 = EXCLUDED.ma20,
                ma60 = EXCLUDED.ma60,
                v_ma5 = EXCLUDED.v_ma5,
                rsi_6 = EXCLUDED.rsi_6,
                macd = EXCLUDED.macd,
                dif = EXCLUDED.dif,
                dea = EXCLUDED.dea,
                rsi_12 = EXCLUDED.rsi_12,
                rsi_24 = EXCLUDED.rsi_24,
                boll_upper = EXCLUDED.boll_upper,
                boll_mid = EXCLUDED.boll_mid,
                boll_lower = EXCLUDED.boll_lower,
                ema5 = EXCLUDED.ema5,
                ema10 = EXCLUDED.ema10,
                ema20 = EXCLUDED.ema20,
                ema60 = EXCLUDED.ema60,
                atr = EXCLUDED.atr,
                kdj_k = EXCLUDED.kdj_k,
                kdj_d = EXCLUDED.kdj_d,
                kdj_j = EXCLUDED.kdj_j,
                break_high_20 = EXCLUDED.break_high_20,
                break_high_60 = EXCLUDED.break_high_60,
                consec_up_days = EXCLUDED.consec_up_days,
                vol_ratio_5 = EXCLUDED.vol_ratio_5,
                is_st = EXCLUDED.is_st,
                is_new = EXCLUDED.is_new,
                limit_up = EXCLUDED.limit_up,
                limit_down = EXCLUDED.limit_down,
                is_macd_golden_cross = EXCLUDED.is_macd_golden_cross,
                is_macd_dead_cross = EXCLUDED.is_macd_dead_cross,
                pattern_morning_star = EXCLUDED.pattern_morning_star,
                pattern_evening_star = EXCLUDED.pattern_evening_star,
                pattern_bullish_engulfing = EXCLUDED.pattern_bullish_engulfing,
                pattern_bearish_engulfing = EXCLUDED.pattern_bearish_engulfing,
                pattern_hammer = EXCLUDED.pattern_hammer,
                updated_at = CURRENT_TIMESTAMP
        """)

        params = {
            'target_date': target_date,
            'market': market,
        }
        if market == 'cn':
            # 仅 A 股有涨跌停限制，需要主板/创业板/北交所阈值参数
            params['main_limit'] = LIMIT_THRESHOLDS['main_board']
            params['gem_limit'] = LIMIT_THRESHOLDS['gem']
            params['bj_limit'] = LIMIT_THRESHOLDS['beijing']

        session.execute(upsert_sql, params)
        result = session.execute(
            text("SELECT COUNT(*) FROM stock_daily_snapshot WHERE trade_date = :d AND market = :m"),
            {"d": target_date, "m": market}
        )
        row_count = result.scalar()
        logger.info(f"✅ {market} {target_date} 基础数据同步完成，共 {row_count} 条")

        try:
            _update_tech_patterns(session, target_date, market)
        except Exception as e:
            logger.warning(f"⚠️ {target_date} 技术形态更新失败（基础数据已保存）: {e}")
            # 技术形态更新失败不阻塞基础数据同步

        # CCI 与契约校验：失败必须回滚并中断，避免「整列空值」再次流入选股导出。
        _update_cci(session, target_date, market)
        _validate_snapshot_contract(session, target_date, market)

        session.commit()
        logger.info(f"✅ {target_date} 宽表同步完成")
        return row_count

    except Exception as e:
        session.rollback()
        logger.error(f"❌ {target_date} 同步失败: {e}")
        raise


def _update_cci(session: Session, target_date: str, market: str = 'cn') -> int:
    """计算并写入 CCI(14)。

    CCI = (TP - MA(TP,14)) / (0.015 * MD)
      TP = (high + low + close) / 3
      MD = 14 日内 TP 相对其均值的平均绝对偏差

    2026-12-07：选股导出声明了 cci 字段，但库内一直没有该列/计算，
    导致导出整列为空。此处按日补齐，样本不足 14 日（次新股/长期停牌）保持 NULL。
    """
    sql = text("""
        WITH win AS (
            SELECT code,
                   (high::numeric + low::numeric + close::numeric) / 3.0 AS tp,
                   ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn
            FROM stock_quotes
            WHERE cycle = '1d' AND market = :market
              AND trade_date <= :target_date
              AND trade_date >= CAST(:target_date AS DATE) - INTERVAL '40 days'
        ),
        stats AS (
            SELECT code, COUNT(*) AS n, AVG(tp) AS ma
            FROM win
            WHERE rn <= 14
            GROUP BY code
        ),
        dev AS (
            SELECT w.code, AVG(ABS(w.tp - s.ma)) AS md
            FROM win w
            JOIN stats s ON w.code = s.code
            WHERE w.rn <= 14
            GROUP BY w.code
        )
        UPDATE stock_daily_snapshot snap
        SET cci = ROUND(((w.tp - s.ma) / NULLIF(0.015 * d.md, 0))::numeric, 2)
        FROM win w
        JOIN stats s ON w.code = s.code
        JOIN dev d ON w.code = d.code
        WHERE w.rn = 1 AND s.n = 14
          AND snap.code = w.code
          AND snap.trade_date = :target_date
          AND snap.market = :market
    """)
    result = session.execute(sql, {'target_date': target_date, 'market': market})
    logger.info(f"  ✓ CCI(14) 更新完成，影响 {result.rowcount} 行")
    return result.rowcount


def _validate_snapshot_contract(session: Session, target_date: str, market: str = 'cn') -> None:
    """宽表采集契约断言。

    1) 布尔字段数必须为 27（防止新增/误删布尔列导致导出字段数漂移）；
    2) cci 覆盖率必须 >= CCI_MIN_COVERAGE（防止再次整列空值）；
    3) consec_up_days 必须全量非空（连涨 flag 在 API 层由该列派生，见 screener_service）。
    """
    actual_bool = session.execute(text("""
        SELECT COUNT(*) FROM information_schema.columns
        WHERE table_name = 'stock_daily_snapshot' AND data_type = 'boolean'
    """)).scalar()
    if actual_bool != EXPECTED_BOOL_COLUMN_COUNT:
        raise RuntimeError(
            f"宽表布尔字段数断言失败: 实际 {actual_bool}，期望 {EXPECTED_BOOL_COLUMN_COUNT}"
        )

    row = session.execute(text("""
        SELECT COUNT(*) AS total,
               COUNT(cci) AS cci_cnt,
               COUNT(consec_up_days) AS consec_cnt
        FROM stock_daily_snapshot
        WHERE trade_date = :target_date AND market = :market
    """), {'target_date': target_date, 'market': market}).mappings().one()

    total = int(row['total'] or 0)
    if total == 0:
        raise RuntimeError(f"宽表契约断言失败: {market} {target_date} 无快照数据")

    covered = int(row['cci_cnt'] or 0)
    if covered / total < CCI_MIN_COVERAGE:
        raise RuntimeError(
            f"CCI 覆盖率断言失败: {market} {target_date} 仅 {covered}/{total}"
            f"（要求 >= {CCI_MIN_COVERAGE:.0%}）"
        )
    if int(row['consec_cnt'] or 0) != total:
        raise RuntimeError(
            f"consec_up_days 完整性断言失败: {market} {target_date} "
            f"{row['consec_cnt']}/{total}"
        )

    # 区分两类合法 NaN 与真实计算失败：
    #   insufficient: 近 40 日不足 14 根 K 线（次新股/长期停牌）→ 合法
    #   flat:         K 线足够但 14 日 TP 无波动（MD=0，CCI 分母为 0）→ 合法
    #   illegal:      K 线足够且有波动，却仍未算出 CCI → 计算/写入失败，必须拦截
    miss = session.execute(text("""
        WITH win AS (
            SELECT code,
                   (high::numeric + low::numeric + close::numeric) / 3.0 AS tp,
                   ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn
            FROM stock_quotes
            WHERE cycle = '1d' AND market = :market
              AND trade_date <= :target_date
              AND trade_date >= CAST(:target_date AS DATE) - INTERVAL '40 days'
        ),
        stats AS (
            SELECT code, COUNT(*) AS n, AVG(tp) AS ma
            FROM win WHERE rn <= 14 GROUP BY code
        ),
        dev AS (
            SELECT w.code, AVG(ABS(w.tp - s.ma)) AS md
            FROM win w JOIN stats s ON w.code = s.code
            WHERE w.rn <= 14 GROUP BY w.code
        )
        SELECT
            COUNT(*) FILTER (WHERE COALESCE(st.n, 0) < 14) AS insufficient,
            COUNT(*) FILTER (WHERE COALESCE(st.n, 0) >= 14 AND d.md = 0) AS flat,
            COUNT(*) FILTER (
                WHERE COALESCE(st.n, 0) >= 14 AND (d.md IS NULL OR d.md <> 0)
            ) AS illegal
        FROM stock_daily_snapshot s
        LEFT JOIN stats st ON st.code = s.code
        LEFT JOIN dev d ON d.code = s.code
        WHERE s.trade_date = :target_date AND s.market = :market AND s.cci IS NULL
    """), {'target_date': target_date, 'market': market}).mappings().one()

    illegal = int(miss['illegal'] or 0)
    if illegal > 0:
        raise RuntimeError(
            f"CCI 非法空值断言失败: {market} {target_date} 有 {illegal} 行"
            f"K线足够且有波动却未算出 CCI"
        )

    logger.info(
        f"  ✓ 契约断言通过: 布尔字段 {actual_bool} 个, CCI {covered}/{total} "
        f"(不足14根 {int(miss['insufficient'] or 0)}, MD=0 {int(miss['flat'] or 0)}, "
        f"非法 0), consec_up_days {row['consec_cnt']}/{total}"
    )


def _update_tech_patterns(session: Session, target_date: str, market: str = 'cn'):
    """更新技术形态 pattern（使用 ROW_NUMBER 仅取最近两日）。

    Args:
        session: SQLAlchemy 会话
        target_date: 目标交易日（YYYY-MM-DD）
        market: 市场类型（cn/hk/us），默认 'cn'
    """
    logger = logging.getLogger(__name__)

    check_sql = text("""
        SELECT COUNT(*) FROM stock_indicators
        WHERE trade_date = :target_date AND cycle = '1d' AND market = :market
    """)
    cnt = session.execute(check_sql, {'target_date': target_date, 'market': market}).scalar()
    if cnt == 0:
        logger.warning(f"⚠️ {target_date} 无当日指标数据，跳过 pattern 更新")
        return

    all_patterns_sql = text("""
        WITH
        cur_indicators AS (
            SELECT code, macd, dea, dif, rsi6, rsi24
            FROM stock_indicators
            WHERE cycle = '1d' AND trade_date = :target_date AND market = :market
        ),
        prev_indicators AS (
            SELECT code, macd, dea, dif, rsi6, rsi24
            FROM (
                SELECT code, macd, dea, dif, rsi6, rsi24,
                       ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn
                FROM stock_indicators
                WHERE cycle = '1d' AND trade_date <= :target_date AND market = :market
            ) ranked
            WHERE rn = 2
        ),
        cur_quotes AS (
            SELECT code, close
            FROM stock_quotes
            WHERE cycle = '1d' AND trade_date = :target_date AND market = :market
        ),
        -- 【已修复】使用 ROW_NUMBER 仅取第二近（前一交易日），避免全表扫描
        prev_close AS (
            SELECT code, close AS close_prev
            FROM (
                SELECT code, close,
                       ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn
                FROM stock_quotes
                WHERE cycle = '1d' AND trade_date <= :target_date AND market = :market
            ) ranked
            WHERE rn = 2
        ),
        -- 【修复】内联计算 BOLL 指标（20日中轨 ± 2倍标准差）
        boll_calc AS (
            SELECT code,
                   AVG(close) AS boll_mid,
                   STDDEV(close) AS boll_std
            FROM (
                SELECT code, close,
                       ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn
                FROM stock_quotes
                WHERE cycle = '1d'
                  AND trade_date <= :target_date
                  AND trade_date >= CAST(:target_date AS DATE) - INTERVAL '30 days'
                  AND market = :market
            ) recent
            WHERE rn <= 20
            GROUP BY code
            HAVING COUNT(*) >= 20
        )
        UPDATE stock_daily_snapshot s
        SET
            ma_long_align = (s.ma5 IS NOT NULL AND s.ma5 > s.ma10 AND s.ma10 > s.ma20),
            ma_short_align = (s.ma5 IS NOT NULL AND s.ma5 < s.ma10 AND s.ma10 < s.ma20),
            macd_low_golden_cross = (
                ci.macd IS NOT NULL AND pi.macd IS NOT NULL
                AND pi.macd < pi.dea AND ci.macd >= ci.dea
            ),
            macd_high_death_cross = (
                ci.macd IS NOT NULL AND pi.macd IS NOT NULL
                AND pi.macd > pi.dea AND ci.macd <= ci.dea
            ),
            is_macd_golden_cross = (
                ci.dif IS NOT NULL AND pi.dif IS NOT NULL
                AND ci.dea IS NOT NULL AND pi.dea IS NOT NULL
                AND pi.dif < pi.dea AND ci.dif > ci.dea
            ),
            is_macd_dead_cross = (
                ci.dif IS NOT NULL AND pi.dif IS NOT NULL
                AND ci.dea IS NOT NULL AND pi.dea IS NOT NULL
                AND pi.dif > pi.dea AND ci.dif < ci.dea
            ),
            macd_bottom_divergence = (
                cq.close IS NOT NULL AND pc.close_prev IS NOT NULL
                AND ci.macd IS NOT NULL AND pi.macd IS NOT NULL
                AND cq.close < pc.close_prev
                AND ci.macd > pi.macd
            ),
            macd_top_divergence = (
                cq.close IS NOT NULL AND pc.close_prev IS NOT NULL
                AND ci.macd IS NOT NULL AND pi.macd IS NOT NULL
                AND cq.close > pc.close_prev
                AND ci.macd < pi.macd
            ),
            rsi_low_golden_cross = (
                ci.rsi6 IS NOT NULL AND pi.rsi6 IS NOT NULL
                AND ci.rsi24 IS NOT NULL AND pi.rsi24 IS NOT NULL
                AND ci.rsi6 < 30 AND pi.rsi6 < 30
                AND pi.rsi6 <= pi.rsi24 AND ci.rsi6 > ci.rsi24
            ),
            rsi_high_death_cross = (
                ci.rsi6 IS NOT NULL AND pi.rsi6 IS NOT NULL
                AND ci.rsi24 IS NOT NULL AND pi.rsi24 IS NOT NULL
                AND ci.rsi6 > 70 AND pi.rsi6 > 70
                AND pi.rsi6 >= pi.rsi24 AND ci.rsi6 < ci.rsi24
            ),
            rsi_bottom_divergence = (
                cq.close IS NOT NULL AND pc.close_prev IS NOT NULL
                AND ci.rsi6 IS NOT NULL AND pi.rsi6 IS NOT NULL
                AND cq.close < pc.close_prev
                AND ci.rsi6 > pi.rsi6
            ),
            rsi_top_divergence = (
                cq.close IS NOT NULL AND pc.close_prev IS NOT NULL
                AND ci.rsi6 IS NOT NULL AND pi.rsi6 IS NOT NULL
                AND cq.close > pc.close_prev
                AND ci.rsi6 < pi.rsi6
            ),
            boll_break_upper = (
                bc.boll_mid IS NOT NULL AND bc.boll_std IS NOT NULL
                AND pc.close_prev IS NOT NULL
                AND s.close > (bc.boll_mid + 2 * bc.boll_std)
                AND pc.close_prev <= (bc.boll_mid + 2 * bc.boll_std)
            ),
            boll_break_middle_up = (
                bc.boll_mid IS NOT NULL
                AND pc.close_prev IS NOT NULL
                AND s.close > bc.boll_mid AND pc.close_prev <= bc.boll_mid
            ),
            boll_break_middle_down = (
                bc.boll_mid IS NOT NULL
                AND pc.close_prev IS NOT NULL
                AND s.close < bc.boll_mid AND pc.close_prev >= bc.boll_mid
            ),
            boll_break_lower = (
                bc.boll_mid IS NOT NULL AND bc.boll_std IS NOT NULL
                AND pc.close_prev IS NOT NULL
                AND s.close < (bc.boll_mid - 2 * bc.boll_std)
                AND pc.close_prev >= (bc.boll_mid - 2 * bc.boll_std)
            )
        FROM cur_indicators ci
        LEFT JOIN prev_indicators pi ON ci.code = pi.code
        LEFT JOIN cur_quotes cq ON ci.code = cq.code
        LEFT JOIN prev_close pc ON ci.code = pc.code
        LEFT JOIN boll_calc bc ON ci.code = bc.code
        WHERE s.code = ci.code AND s.trade_date = :target_date AND s.market = :market
    """)

    result = session.execute(
        all_patterns_sql, {'target_date': target_date, 'market': market}
    )
    logger.info(f"  ✓ 全部 pattern 更新完成，影响 {result.rowcount} 行")


def sync_date_range(
    session: Session,
    start_date: str,
    end_date: str,
    ignore_errors: bool = False,
    market: str = 'cn',
) -> int:
    """同步日期范围，返回总影响行数

    Args:
        session: SQLAlchemy 会话
        start_date: 开始日期（YYYY-MM-DD）
        end_date: 结束日期（YYYY-MM-DD）
        ignore_errors: 是否忽略单日错误
        market: 市场类型（cn/hk/us），默认 'cn'
    """
    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')

    failed_dates = []
    total_count = 0
    current = start
    while current <= end:
        date_str = current.strftime('%Y-%m-%d')
        try:
            cnt = sync_daily_snapshot(session, date_str, market)
            if cnt is not None:
                total_count += cnt
        except Exception as e:
            if ignore_errors:
                logger.warning(f"⚠️ 跳过 {date_str}: {e}")
                failed_dates.append(date_str)
            else:
                logger.error(f"❌ 同步 {date_str} 失败，终止执行")
                raise
        current += timedelta(days=1)

    if failed_dates:
        logger.error(f"❌ 同步失败的日期（共 {len(failed_dates)} 个）：{', '.join(failed_dates)}")
    else:
        logger.info(f"✅ 日期范围 {start_date} ~ {end_date} 全部同步成功，共 {total_count} 条")
    return total_count


def get_latest_trade_date(engine, market: str = 'cn') -> Optional[str]:
    """查询指定市场的最新交易日。

    Args:
        engine: SQLAlchemy 引擎
        market: 市场类型（cn/hk/us），默认 'cn'

    Returns:
        最新交易日（YYYY-MM-DD），无数据时返回 None
    """
    with engine.connect() as conn:
        result = conn.execute(
            text("SELECT MAX(trade_date) FROM stock_quotes WHERE cycle = '1d' AND market = :market"),
            {"market": market},
        )
        row = result.fetchone()
        return row[0].strftime('%Y-%m-%d') if row[0] else None


def main():
    configure_root_logging(logging.INFO)

    parser = argparse.ArgumentParser(description='股票每日快照宽表同步脚本')
    parser.add_argument('--market', type=str, choices=['cn', 'hk', 'us'], default='cn',
                        help='市场类型（cn/hk/us），默认 cn')
    parser.add_argument('--date', type=str, help='同步指定日期')
    parser.add_argument('--start-date', type=str, help='同步开始日期')
    parser.add_argument('--end-date', type=str, help='同步结束日期')
    parser.add_argument('--latest', action='store_true', help='同步最新交易日')
    parser.add_argument('--ignore-errors', action='store_true', help='范围同步时忽略单日错误')
    args = parser.parse_args()

    from collector.db.database import DATABASE_URL
    engine = create_engine(DATABASE_URL)
    Session = sessionmaker(bind=engine)
    session = Session()

    try:
        count = 0
        if args.date:
            count = sync_daily_snapshot(session, args.date, args.market)
        elif args.start_date and args.end_date:
            count = sync_date_range(session, args.start_date, args.end_date,
                                    args.ignore_errors, args.market)
        elif args.latest:
            latest_date = get_latest_trade_date(engine, args.market)
            if latest_date:
                count = sync_daily_snapshot(session, latest_date, args.market)
            else:
                logger.error("❌ 未找到最新交易日期")
        else:
            parser.print_help()
        if count > 0:
            print(f'TASK_RESULT:{json.dumps({"rows_affected": count})}')
    finally:
        session.close()
        engine.dispose()


if __name__ == '__main__':
    main()