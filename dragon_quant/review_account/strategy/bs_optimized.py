"""唯一内建策略 ``builtin:bs_optimized`` 的展示元数据（策略模式 Adapter）。

内建策略只剩这一个身份：与规则实现（``BuiltinStrategyRuntime`` Adapter →
同一 ``evaluate_buy`` / ``evaluate_sell`` / 账户与撮合逻辑）配套，默认参数由
``StrategyConfig`` 单一承载（``strategy_name=builtin:bs_optimized``、
``require_rising_ma5=True``），本模块不再维护第二份默认 profile：

- ``require_rising_ma5=True``：MA5 回踩与弱转强买点增加趋势确认——要求上一交易日
  MA5 高于其前一日（``prev_row["ma5"] > row["previous_ma5"]``）。两个值都是 T-1 /
  更早的已完成日K指标，判定时点安全（无未来数据）；不满足时候选直接不产生买点，
  同日后排候选仍可正常参与排序。

退役旧 ID ``builtin:dragon_pullback_daily`` 只保留为历史冻结引用/旧记录兼容身份，
不能再用于新选择；本模块只承载目录展示元数据，不复制任何买点/卖出规则。冻结身份
时以**本次实际生效 cfg**写入 ``strategy_ref.params``（见 ``review_account/service.py``）。
"""

from __future__ import annotations

from dragon_quant.strategy_sdk import SDK_VERSION
from dragon_quant.workspace.config import BUILTIN_STRATEGY_ID

#: 展示/可覆盖参数 schema（Web/CLI 策略清单按此渲染；默认值须与 StrategyConfig 一致）。
BS_OPTIMIZED_PARAMETERS: dict = {
    "require_rising_ma5": {
        "type": "bool", "default": True, "label": "要求 MA5 上行",
        "help": "回踩 MA5 / 弱转强买点要求上一交易日 MA5 高于其前一日（趋势确认）；关闭可复现旧规则",
    },
    "min_score": {
        "type": "number", "default": 50.0, "label": "最低综合分",
        "help": "低于该分数的候选不进入常规买入判断", "unit": "分", "step": 0.1,
    },
    "max_open_gap": {
        "type": "number", "default": 7.0, "label": "最高开盘涨幅",
        "help": "开盘涨幅超过该值时不再追入", "unit": "%", "step": 0.1,
    },
    "stop_loss_pct": {
        "type": "number", "default": -5.0, "label": "常规止损线",
        "help": "持仓亏损达到该幅度时执行硬止损（负数）", "unit": "%", "step": 0.1,
    },
    "take_profit_pct": {
        "type": "number", "default": 12.0, "label": "止盈参考值",
        "help": "兼容/参考参数；当前内建实现不直接读取该值，实际止盈由卖出链规则决定",
        "unit": "%", "step": 0.1,
    },
    "max_hold_days": {
        "type": "int", "default": 5, "label": "最大持有天数",
        "help": "到期仍未退出则触发时间止损（封板豁免）", "unit": "天", "step": 1,
    },
    "max_positions": {
        "type": "int", "default": 5, "label": "最大同时持仓",
        "help": "限制账户同时持有的股票数量", "unit": "只", "step": 1,
    },
}


def descriptor_payload() -> dict:
    """``builtin:bs_optimized`` 的目录展示元数据（唯一内建策略）。"""
    return {
        "id": BUILTIN_STRATEGY_ID,
        "label": "龙头回踩日线 · BS 优化（内建）",
        "description": (
            "项目唯一内建 BS 策略：四类买点 + 十条卖出规则，默认开启 "
            "MA5 趋势确认（require_rising_ma5=True）。"),
        "sdk_version": SDK_VERSION,
        "source": "builtin",
        "entrypoint": "",
        "parameters": {name: dict(spec) for name, spec in BS_OPTIMIZED_PARAMETERS.items()},
        "required_factors": [],
        "data_requirements": ["1d", "5m"],
    }
