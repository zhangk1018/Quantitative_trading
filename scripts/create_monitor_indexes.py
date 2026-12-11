#!/usr/bin/env python3
"""为监控重查询创建分区复合索引。

监控看板的 ``MAX(trade_date)`` / 覆盖数查询会按 ``market + cycle`` 过滤
``stock_indicators``，但 2024 年后的年度分区只有 ``(market, code, trade_date)``，
无法直接定位最新日期，导致每日收盘 ETL 期间走全分区顺序扫描。

PostgreSQL 不支持在分区父表上直接 ``CREATE INDEX CONCURRENTLY``，因此本脚本：
1. 在父表上创建 ``ON ONLY`` 索引（仅元数据，不阻塞读写）；
2. 逐分区 ``CREATE INDEX CONCURRENTLY``；
3. 把分区索引 ``ATTACH`` 到父索引，使其有效，后续新分区自动继承。

用法：
    PG_PASSWORD=xxx venv/bin/python scripts/create_monitor_indexes.py
    PG_PASSWORD=xxx venv/bin/python scripts/create_monitor_indexes.py --table stock_indicators
    PG_PASSWORD=xxx venv/bin/python scripts/create_monitor_indexes.py --table stock_quotes --start-year 2024
    PG_PASSWORD=xxx venv/bin/python scripts/create_monitor_indexes.py --dry-run

可重复执行；已存在的有效索引会跳过。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

from sqlalchemy import create_engine, text

COLUMNS = "(market, cycle, trade_date)"

TABLES = {
    "stock_indicators": {
        "parent_index": "idx_indicators_market_cycle_date",
        "part_index": "{part}_market_cycle_date_idx",
        "attach_parent": True,
    },
    "stock_quotes": {
        "parent_index": "idx_quotes_market_cycle_date",
        "part_index": "{part}_market_cycle_date_idx",
        "attach_parent": False,
    },
}


def database_url() -> str:
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    user = os.environ.get("PG_USER", "quant_user")
    password = os.environ.get("PG_PASSWORD", "")
    host = os.environ.get("PG_HOST", "localhost")
    port = os.environ.get("PG_PORT", "5432")
    database = os.environ.get("PG_DATABASE", "quant_trading")
    return f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{database}"


def partitions(conn, parent: str) -> list[tuple[str, int]]:
    rows = conn.execute(
        text(
            """
            SELECT child.relname
            FROM pg_inherits i
            JOIN pg_class parent ON parent.oid = i.inhparent
            JOIN pg_class child ON child.oid = i.inhrelid
            WHERE parent.relname = :parent
            ORDER BY child.relname
            """
        ),
        {"parent": parent},
    ).fetchall()
    result = []
    for (name,) in rows:
        match = re.fullmatch(rf"{re.escape(parent)}_(\d{{4}})", name)
        if match:
            result.append((name, int(match.group(1))))
    return result


def index_state(conn, index_name: str):
    return conn.execute(
        text(
            """
            SELECT i.indisvalid
            FROM pg_class c
            JOIN pg_index i ON i.indexrelid = c.oid
            WHERE c.relname = :name
            """
        ),
        {"name": index_name},
    ).scalar()


def create_partition_index(conn, part: str, index_name: str, dry_run: bool) -> None:
    state = index_state(conn, index_name)
    if state is True:
        print(f"  = {index_name} 已存在且有效")
        return
    if state is False:
        print(f"  ! {index_name} 存在但无效，重建")
        if not dry_run:
            conn.execute(text(f'DROP INDEX CONCURRENTLY IF EXISTS "{index_name}"'))
    print(f"  + CREATE INDEX CONCURRENTLY {index_name} ON {part} {COLUMNS}")
    if dry_run:
        return
    started = time.time()
    conn.execute(
        text(
            f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{index_name}" '
            f'ON "{part}" {COLUMNS}'
        )
    )
    print(f"    完成，用时 {time.time() - started:.1f}s")


def main() -> int:
    parser = argparse.ArgumentParser(description="为监控查询创建分区复合索引")
    parser.add_argument(
        "--table",
        action="append",
        choices=sorted(TABLES),
        help="目标表，可重复；默认 stock_indicators",
    )
    parser.add_argument(
        "--start-year",
        type=int,
        default=0,
        help="只处理该年份及以后的分区（父索引 attach 模式会忽略此参数）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印将要执行的 SQL")
    args = parser.parse_args()

    targets = args.table or ["stock_indicators"]
    engine = create_engine(database_url())

    for table in targets:
        cfg = TABLES[table]
        print(f"\n== {table} ==")
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("SET statement_timeout = 0"))
            parts = partitions(conn, table)
            if not parts:
                print("  未找到年度分区，跳过")
                continue

            if cfg["attach_parent"]:
                parent_index = cfg["parent_index"]
                print(f"  父索引: {parent_index}（ON ONLY，后续分区自动继承）")
                if not args.dry_run:
                    conn.execute(
                        text(
                            f'CREATE INDEX IF NOT EXISTS "{parent_index}" '
                            f'ON ONLY "{table}" {COLUMNS}'
                        )
                    )
                selected = parts
            else:
                selected = [(p, y) for p, y in parts if y >= args.start_year]
                print(f"  分区数: {len(selected)}（start-year={args.start_year}）")

            for part, _year in selected:
                index_name = cfg["part_index"].format(part=part)
                create_partition_index(conn, part, index_name, args.dry_run)

                if cfg["attach_parent"] and not args.dry_run:
                    # 已 attach 时 PostgreSQL 会报错，先判断依赖关系
                    attached = conn.execute(
                        text(
                            """
                            SELECT 1
                            FROM pg_inherits i
                            JOIN pg_class child ON child.oid = i.inhrelid
                            JOIN pg_class parent ON parent.oid = i.inhparent
                            WHERE child.relname = :child AND parent.relname = :parent
                            """
                        ),
                        {"child": index_name, "parent": cfg["parent_index"]},
                    ).scalar()
                    if attached:
                        print(f"    = 已 attach 到 {cfg['parent_index']}")
                    else:
                        conn.execute(
                            text(
                                f'ALTER INDEX "{cfg["parent_index"]}" '
                                f'ATTACH PARTITION "{index_name}"'
                            )
                        )
                        print(f"    -> attach 到 {cfg['parent_index']}")

            if cfg["attach_parent"] and not args.dry_run:
                state = index_state(conn, cfg["parent_index"])
                print(f"  父索引有效: {state}")
                if not state:
                    print("  ⚠️ 仍有分区未 attach，父索引保持 invalid（不影响已有分区查询）")

    return 0


if __name__ == "__main__":
    sys.exit(main())
