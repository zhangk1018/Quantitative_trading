-- V026: 宽表补 CCI 指标列
--
-- 背景（2026-12-07 选股导出缺陷）：
--   StockResponse / 导出 CSV 一直声明 cci 字段，但 stock_daily_snapshot 从未有该列，
--   选股接口读出 None → 导出整列为空；同时下游把「空字符串列」误计为布尔列，
--   导致导出布尔字段数被算成 28（应为 27）。
--
-- 口径：CCI(14) = (TP - MA(TP,14)) / (0.015 * MD)，TP=(high+low+close)/3，
--       MD 为 14 日内 TP 相对其均值的平均绝对偏差，由 daily_snapshot_sync 计算写入。

ALTER TABLE stock_daily_snapshot
    ADD COLUMN IF NOT EXISTS cci NUMERIC(10, 2);

COMMENT ON COLUMN stock_daily_snapshot.cci IS 'CCI顺势指标（14日）';
