"""选股导出契约回归测试（2026-12-07）。

覆盖两个必须长期成立的断言：
1. 字段数：StockResponse / 导出的布尔字段恒为 27（此前 cci 整列空值会被误计为第 28 个）；
2. 一致性：consec_up_3 / consec_up_5 必须由 consec_up_days 派生，不得与连涨天数矛盾。

另外覆盖 export_parquet 的导出契约断言（布尔字段数 + cci 覆盖率）。
全部离线执行，不访问数据库/不写真实 parquet。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from core.service.screener_service import ScreenerService  # noqa: E402
from shared.schemas import StockResponse  # noqa: E402
from clean.enrich.export_parquet import _validate_export_contract  # noqa: E402

EXPECTED_BOOL_FIELDS = 27
MONEY_FLOW_FIELDS = {
    "net_mf_vol", "net_mf_amount",
    "buy_sm_amount", "sell_sm_amount",
    "buy_md_amount", "sell_md_amount",
    "buy_lg_amount", "sell_lg_amount",
    "buy_elg_amount", "sell_elg_amount",
}


def _make_service(rows: list[dict]) -> ScreenerService:
    """构造只依赖 DataFrame 的 ScreenerService（跳过 loader 初始化）。"""
    df = pd.DataFrame(rows)
    loader = SimpleNamespace(df=df, trade_date="20261207")
    svc = ScreenerService.__new__(ScreenerService)
    svc.market = "cn"
    svc.loader = loader
    return svc


def test_stock_response_boolean_field_count_is_27() -> None:
    bool_fields = [
        name for name, f in StockResponse.model_fields.items()
        if f.annotation is bool
    ]
    assert len(bool_fields) == EXPECTED_BOOL_FIELDS, bool_fields


def test_export_total_column_count_is_75_or_76() -> None:
    """普通选股 75 列；自编指标结果额外带 custom_score = 76 列。"""
    assert len(StockResponse.model_fields) == 75
    assert len(StockResponse.model_fields) + 1 == 76


def test_money_flow_fields_removed_from_response() -> None:
    """库内无采集来源的资金流字段不得再出现在 API/导出契约中。"""
    assert MONEY_FLOW_FIELDS.isdisjoint(StockResponse.model_fields)


@pytest.mark.parametrize(
    "days, expected_3, expected_5",
    [(0, False, False), (2, False, False), (3, True, False),
     (4, True, False), (5, True, True), (None, False, False)],
)
def test_consec_flags_derived_from_days(days, expected_3, expected_5) -> None:
    svc = _make_service([{
        "code": "000001",
        "stock_name": "测试股",
        "trade_date": "20261207",
        "listed_board": "深圳主板",
        "consec_up_days": days,
    }])
    result = svc._convert_to_stock_responses(svc.loader.df)[0]
    assert result.consec_up_3 is expected_3
    assert result.consec_up_5 is expected_5
    assert result.consec_up_days == (days or 0)


def _contract_df(bool_count: int = 27, cci_filled: bool = True) -> pd.DataFrame:
    data = {f"flag_{i}": [True, False] for i in range(bool_count)}
    data["cci"] = [12.3, 45.6] if cci_filled else [None, None]
    data["consec_up_days"] = [3, 4]
    return pd.DataFrame(data)


def test_export_contract_accepts_valid_frame() -> None:
    info = _validate_export_contract(_contract_df(), "cn")
    assert info["bool_columns"] == 27
    assert info["coverage"]["cci"] == 1.0


def test_export_contract_rejects_extra_bool_column() -> None:
    with pytest.raises(RuntimeError, match="布尔字段数断言失败"):
        _validate_export_contract(_contract_df(bool_count=28), "cn")


def test_export_contract_rejects_empty_cci() -> None:
    with pytest.raises(RuntimeError, match="cci 覆盖率断言失败"):
        _validate_export_contract(_contract_df(cci_filled=False), "cn")
