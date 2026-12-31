"""review-account 命令：账户级模拟交易回测，或账户 Web UI。"""

from __future__ import annotations

import json
import sys


def handle(args, services):
    """账户级模拟交易 review 命令（退出码/错误通道与原 handler 一致）。"""
    if args.ui_only:
        _start_ui(args)
        return

    if not args.date_from or not args.date_to:
        print("错误: review-account 需要 --from 和 --to，或使用 --ui-only", file=sys.stderr)
        return

    market_cache = getattr(args, "market_cache", None)
    market_cache_specified = market_cache is not None
    market_cache_only = bool(getattr(args, "market_cache_only", False))
    want_json = bool(getattr(args, "json", False))
    if market_cache_only and not market_cache_specified:
        print("错误: --market-cache-only 必须同时指定 --market-cache NAME", file=sys.stderr)
        sys.exit(2)
    if market_cache_specified:
        from dragon_quant.review_account.main import (
            MarketCacheUsageError, validate_cache_name,
        )
        try:
            validate_cache_name(market_cache)
        except MarketCacheUsageError as exc:
            if want_json:
                payload = {"ok": False, "error": str(exc),
                           "error_type": type(exc).__name__}
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"错误: {exc}", file=sys.stderr)
            sys.exit(2)

    from dragon_quant.commands import _shared
    from dragon_quant.review_account.main import run_review_account

    from dragon_quant.workspace.config import BUILTIN_STRATEGY_ID

    options: dict = (
        {"strategy_params": _shared.load_strategy_params(args.config)}
        if args.config else {}
    )
    selection = _resolve_selection(getattr(args, "workspace", None),
                                   getattr(args, "strategy", None))
    call_kwargs = dict(
        date_from=_normalize_cli_date(args.date_from),
        date_to=_normalize_cli_date(args.date_to),
        initial_cash=args.capital,
        source=args.source,
        # 未显式给出策略时使用唯一内建默认（不是退役旧策略名）。
        strategy_name=getattr(args, "strategy", None) or BUILTIN_STRATEGY_ID,
        verbose=not want_json,
        services=services,
    )
    # 无 workspace 选择时不传 selection，保持既有调用签名（旧测试/兼容层逐位兼容）。
    if selection is not None:
        call_kwargs["selection"] = selection
    # 默认调用不传命名缓存参数，保持旧签名与旧路径逐位一致；显式传入
    # （含空/非法名称已在上方拒绝）时始终携带参数，不静默走普通模式。
    if market_cache_specified or market_cache_only:
        call_kwargs["market_cache"] = market_cache
        call_kwargs["market_cache_only"] = market_cache_only
    try:
        result = run_review_account(**call_kwargs, **(options or {}))
    except Exception as exc:
        if not (market_cache_specified or market_cache_only):
            raise
        from dragon_quant.review_account.main import (
            MarketCacheError, MarketCacheGapError, MarketCacheUsageError,
        )
        if not isinstance(exc, MarketCacheError):
            raise
        if want_json:
            payload = {"ok": False, "error": str(exc),
                       "error_type": type(exc).__name__}
            if isinstance(exc, MarketCacheGapError):
                payload["gap"] = exc.as_dict()
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"错误: {exc}", file=sys.stderr)
        sys.exit(2 if isinstance(exc, MarketCacheUsageError) else 1)
    if want_json:
        # 兼容回执：只新增 JSON 输出，人读默认格式不变；供 Agent 取得真实 run_id
        # 后再用 `research account --run-id` 读回。
        payload = {
            "ok": True,
            "run_id": result.get("run_id"),
            "source": result.get("source") or args.source,
            "strategy_name": (result.get("strategy_name")
                              or result.get("strategy_id") or args.strategy),
            "date_from": result.get("date_from"),
            "date_to": result.get("date_to"),
            "date_to_clamped": bool(result.get("date_to_clamped")),
            "initial_cash": result.get("initial_cash"),
            "final_equity": result.get("final_equity"),
            "total_return": result.get("total_return"),
            "max_drawdown": result.get("max_drawdown"),
            "trade_count": result.get("trade_count"),
            "win_rate": result.get("win_rate"),
            "strategy_id": result.get("strategy_id"),
            "strategy_ref": result.get("strategy_ref"),
        }
        if result.get("market_cache") is not None:
            payload["market_cache"] = result.get("market_cache")
        if result.get("evidence_prepare") is not None:
            payload["evidence_prepare"] = result.get("evidence_prepare")
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    if getattr(args, "ui", False):
        _start_ui(args)


def _start_ui(args):
    """启动账户级 review Web UI（deprecated 别名，转发 dashboard 语义）。"""
    from dragon_quant.commands.dashboard import ensure_web_extra
    from web_ui.server import start_server

    ensure_web_extra(auto=False)
    print(
        "review-account: --ui/--ui-only 已弃用，"
        "请改用 dragon-quant dashboard（后续版本将移除）",
        file=sys.stderr,
    )
    start_server(
        port=args.port,
        open_browser=not args.no_browser,
        default_source=getattr(args, "source", "v2"),
        default_page="account",
    )


def _normalize_cli_date(d: str) -> str:
    from dragon_quant.commands._shared import normalize_cli_date
    return normalize_cli_date(d)


def _resolve_selection(workspace, strategy_name):
    """解析本次回测的策略选择；无 workspace 且未给出策略 ID 时返回 None。

    None 时由 ``run_review_account`` 使用唯一内建策略默认（``builtin:bs_optimized``）；
    显式退役旧 ID / 裸旧名会在解析阶段明确拒绝。
    """
    explicit = strategy_name or None
    from dragon_quant.workspace.config import resolve_workspace_path

    looks_like_id = bool(explicit and ":" in explicit)
    if not (workspace or looks_like_id or resolve_workspace_path(None) is not None):
        return None
    from dragon_quant.workspace.main import resolve_selection

    return resolve_selection(explicit_workspace=workspace,
                             explicit_strategy_id=explicit)
