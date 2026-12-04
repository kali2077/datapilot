"""规则问数 SQL 生成单测：聚合函数与分组列的选择边界。"""
from app.services.llm import RuleLLM

COLS = [
    {"name": "id", "type": "INTEGER", "comment": "主键"},
    {"name": "city", "type": "TEXT", "comment": "城市"},
    {"name": "amount", "type": "REAL", "comment": "金额"},
]


def _sql(text: str) -> str:
    return RuleLLM(lambda: {}).query_sql(text, "orders", COLS)


def test_aggregate_uses_avg_for_average_questions():
    sql = _sql("统计 orders 的平均金额")
    assert "AVG(amount)" in sql
    assert "SUM(amount)" not in sql

    sql_group = _sql("统计 orders 按城市的平均金额")
    assert "AVG(amount)" in sql_group
    assert "GROUP BY city" in sql_group

    sql_top = _sql("统计 orders 按城市的平均金额 Top10")
    assert "AVG(amount)" in sql_top
    assert "GROUP BY city" in sql_top

    sql_sum = _sql("统计 orders 的金额")
    assert "SUM(amount)" in sql_sum


def test_topn_without_mentioned_group_column_does_not_guess():
    sql = _sql("统计 orders 金额 Top10")
    assert "GROUP BY" not in sql
    assert "ORDER BY amount DESC" in sql
