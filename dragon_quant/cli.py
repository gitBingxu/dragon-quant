"""
CLI 入口 — dragon-quant 命令行工具

命令:
  dragon-quant -v | --version
  dragon-quant scan [--top 5] [--candidates 5] [--workers 2]
  dragon-quant logs {tail,query,clear,list} [options]
  dragon-quant data {sector,components,kline,minute,quote,batch-quote} [options]
  dragon-quant review [--date DATE] [--top N] [--force]
  dragon-quant dragons [--date DATE] [--true-only]
  dragon-quant dashboard [--port PORT] [--no-browser] [--yes] [--workspace-writes|--no-workspace-writes] [--bs-autogen|--no-bs-autogen]
  dragon-quant storage {status,size,clear} [options]
"""

import argparse
import sys

from dragon_quant import commands
# 既有调用方与测试仍从 cli 取这些 helper：单一实现在 _shared，此处仅重导出。
from dragon_quant.commands._shared import (  # noqa: F401
    kbar_to_dict as _kbar_to_dict,
    normalize_cli_date as _normalize_cli_date,
    resolve_trade_date as _resolve_trade_date,
    to_dict as _to_dict,
)
from dragon_quant.infra.provider.tdx import warn_if_unavailable



class DragonHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Keep curated help text layout while using argparse parsing behavior."""

    def _format_action_invocation(self, action):
        if not action.option_strings:
            return super()._format_action_invocation(action)

        parts = []
        if action.nargs == 0:
            parts.extend(action.option_strings)
        else:
            default = action.dest.upper()
            args_string = self._format_args(action, default)
            parts.extend(action.option_strings[:-1])
            parts.append(f"{action.option_strings[-1]} {args_string}")
        return ", ".join(parts)


class DragonArgumentParser(argparse.ArgumentParser):
    """Project parser with Linux-style help section names."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("formatter_class", DragonHelpFormatter)
        super().__init__(*args, **kwargs)
        self._optionals.title = "Options"
        self._positionals.title = "Arguments"

    def format_help(self):
        text = super().format_help()
        return text.replace("usage:", "Usage:", 1)


def _parser(*args, **kwargs):
    return DragonArgumentParser(*args, **kwargs)


def main():
    from dragon_quant._version import __version__

    shared = _parser(add_help=False)
    shared._optionals.title = "Scan Options"
    shared.add_argument("--top", type=int, default=25, help="最多展示和入选的真龙数量 (默认25)")
    shared.add_argument("--candidates", type=int, default=5, help="每板块取前N只 (默认5)")
    shared.add_argument("--workers", type=int, default=2, help="并发线程数 (默认2)")
    shared.add_argument("--force", action="store_true",
                        help="强制执行 (跳过交易时段拦截 + DB 结果缓存；仍复用 provider 磁盘缓存)")
    shared.add_argument("--no-cache", action="store_true",
                        help="跳过 provider 按交易日磁盘缓存，强制各数据源重新拉取并刷新缓存")

    parser = _parser(
        prog="dragon-quant",
        description="龙头战法量化筛选系统",
        epilog="""Examples:
  dragon-quant -h
  dragon-quant scan --top 25 --candidates 5 --workers 2
  dragon-quant data kline --code 600172 --days 20
  dragon-quant review --ui-only --source v2
  dragon-quant review-account --from 20260501 --to 20260601 --ui
  dragon-quant dashboard --no-browser --port 9000

Use \"dragon-quant <command> -h\" for command-specific help.
""",
    )
    parser.add_argument("-v", "--version", action="version",
                        version=f"%(prog)s {__version__}")
    parser.set_defaults(command="scan")
    sub = parser.add_subparsers(dest="command", title="Commands", metavar="<command>")

    # scan 子命令（五维「识别真龙」评分器）
    scan_p = sub.add_parser(
        "scan",
        help="批量扫描龙头股（五维识别真龙）",
        parents=[shared],
        usage="dragon-quant scan [options]",
        description="批量扫描龙头股（五维「识别真龙」评分器）。",
        epilog="""Examples:
  dragon-quant scan
  dragon-quant scan --top 25 --candidates 5 --workers 2
  dragon-quant scan --date 20260519 --top 5
""",
    )
    scan_p.add_argument("--date", default=None,
                        help="查询历史扫描记录 (YYYYMMDD)，指定后不执行实时扫描")

    # logs 子命令
    logs_p = sub.add_parser(
        "logs",
        help="日志查询与管理",
        usage="dragon-quant logs [options] <action> [action-options]",
        description="查询、汇总或清理扫描日志。",
        epilog="""Examples:
  dragon-quant logs tail -n 20
  dragon-quant logs --source v2 query --date 20260519 --level error
  dragon-quant logs summary
""",
    )
    logs_p.add_argument("--source", default="v2", choices=["v1", "v2"],
                        help="日志来源体系 (默认 v2；v1 仅用于历史记录查询)")
    logs_subs = logs_p.add_subparsers(dest="logs_action")
    logs_subs.title = "Actions"  # type: ignore[assignment]
    logs_subs.metavar = "<action>"

    tail_p = logs_subs.add_parser("tail", help="查看最新日志", usage="dragon-quant logs tail [options]")
    tail_p.add_argument("-n", "--lines", type=int, default=20, help="返回行数 (默认20)")

    query_p = logs_subs.add_parser("query", help="按条件查询日志", usage="dragon-quant logs query [options]")
    query_p.add_argument("--date", help="日期 (YYYYMMDD)")
    query_p.add_argument("--category", help="类别过滤，如 phase、api、scorer:drive")
    query_p.add_argument("--level", help="级别过滤，如 info、warn、error")
    query_p.add_argument("--code", help="股票代码过滤")
    query_p.add_argument("--tail", type=int, default=200, help="最多返回条数 (默认200)")

    clear_logs_p = logs_subs.add_parser("clear", help="清除旧日志", usage="dragon-quant logs clear [options]")
    clear_logs_p.add_argument("--days", type=int, default=7, help="保留最近N天 (默认7)")

    logs_subs.add_parser("list", help="列出所有日志文件", usage="dragon-quant logs list")
    sum_p = logs_subs.add_parser("summary", help="最新扫描摘要", usage="dragon-quant logs summary [options]")
    sum_p.add_argument("--date", help="日期过滤")

    # data 子命令
    data_p = sub.add_parser(
        "data",
        help="原子数据查询",
        usage="dragon-quant data <action> [action-options]",
        description="查询板块、成分股、K线、实时行情和 Cookie 状态。",
        epilog="""Examples:
  dragon-quant data sector
  dragon-quant data components --sector 881167
  dragon-quant data kline --code 600172 --days 20
  dragon-quant data cookie-status
""",
    )
    data_subs = data_p.add_subparsers(dest="data_action")
    data_subs.title = "Actions"  # type: ignore[assignment]
    data_subs.metavar = "<action>"

    sector_p = data_subs.add_parser("sector", help="板块排行榜", usage="dragon-quant data sector [options]")
    sector_p.add_argument("--asc", action="store_true", help="跌幅榜（默认涨幅榜）")

    comp_p = data_subs.add_parser("components", help="板块成分股", usage="dragon-quant data components --sector SECTOR")
    comp_p.add_argument("--sector", required=True, help="同花顺行业板块 6 位代码，如 881167")

    kline_p = data_subs.add_parser("kline", help="个股日K线", usage="dragon-quant data kline --code CODE [options]")
    kline_p.add_argument("--code", required=True, help="股票代码")
    kline_p.add_argument("--source", default="tdx", choices=["tdx", "tencent"],
                         help="数据源 (默认 tdx)")
    kline_p.add_argument("--days", type=int, default=20, help="拉取日K线根数 (默认20)")

    min_p = data_subs.add_parser("minute", help="个股1分钟K线（分时）",
                                 usage="dragon-quant data minute --code CODE [options]")
    min_p.add_argument("--code", required=True, help="股票代码")
    min_p.add_argument("--source", default="tdx", choices=["tdx", "tencent"],
                       help="数据源 (默认 tdx)")

    quote_p = data_subs.add_parser("quote", help="个股实时行情",
                                   usage="dragon-quant data quote --code CODE [options]")
    quote_p.add_argument("--code", required=True, help="股票代码")
    quote_p.add_argument("--source", default="tencent", choices=["tencent"],
                         help="数据源 (默认 tencent)")

    bq_p = data_subs.add_parser("batch-quote", help="批量实时行情",
                                usage="dragon-quant data batch-quote --codes CODES [options]")
    bq_p.add_argument("--codes", required=True, help="股票代码，逗号分隔")
    bq_p.add_argument("--source", default="tencent", choices=["tencent"],
                      help="数据源 (默认 tencent)")

    data_subs.add_parser("cookie-status",
                         help="查看 Cookie 状态（已弃用：本系统不再需要 Cookie）",
                         usage="dragon-quant data cookie-status")
    data_subs.add_parser("cookie-fetch",
                         help="刷新 Cookie（已弃用：不会再访问网络或写文件）",
                         usage="dragon-quant data cookie-fetch")

    cs_p = data_subs.add_parser("cookie-set",
                                help="手动设置 Cookie（已弃用：内容不会被保存或回显）",
                                usage="dragon-quant data cookie-set --cookie COOKIE")
    cs_p.add_argument("--cookie", "-c", required=True, help="完整 Cookie 字符串")

    # blacklist 子命令（板块黑名单，拉取领涨/领跌板块时过滤）
    bl_p = sub.add_parser(
        "blacklist",
        help="板块黑名单管理",
        usage="dragon-quant blacklist <action> [action-options]",
        description="管理拉取领涨/领跌板块时使用的板块黑名单。",
        epilog="""Examples:
  dragon-quant blacklist list
  dragon-quant blacklist add "次新股"
  dragon-quant blacklist remove "次新股"
""",
    )
    bl_subs = bl_p.add_subparsers(dest="blacklist_action")
    bl_subs.title = "Actions"  # type: ignore[assignment]
    bl_subs.metavar = "<action>"
    bl_subs.add_parser("list", help="列出黑名单", usage="dragon-quant blacklist list")
    bl_add_p = bl_subs.add_parser("add", help="新增黑名单板块",
                                  usage="dragon-quant blacklist add NAME")
    bl_add_p.add_argument("name", help="概念名称（子串匹配，如 次新股）")
    bl_rm_p = bl_subs.add_parser("remove", help="移除黑名单板块",
                                 usage="dragon-quant blacklist remove NAME")
    bl_rm_p.add_argument("name", help="概念名称")

    # review 子命令
    rev_p = sub.add_parser(
        "review",
        help="龙头回测验证",
        usage="dragon-quant review [options]",
        description="回测已入选龙头，或启动回测结果 Web UI。",
        epilog="""Examples:
  dragon-quant review
  dragon-quant review --source v2 --date 20260519
  dragon-quant review --ui-only --source v2
""",
    )
    rev_p.add_argument("--date", default=None, help="只回测指定日期 (YYYYMMDD)")
    rev_p.add_argument("--top", type=int, default=None, help="只回测 top N")
    rev_p.add_argument("--force", action="store_true", help="无视 review_status 全部重算")
    rev_p.add_argument("--recompute-all", dest="recompute_all", action="store_true",
                       help="全量重算所有状态（v2，最老优先；默认跳过已有严格结果）")
    rev_p.add_argument("--dry-run", dest="dry_run", action="store_true",
                       help="配合 --recompute-all：只统计，不写库、不拉个股 K 线")
    rev_p.add_argument("--limit", type=int, default=None,
                       help="配合 --recompute-all：只处理最老 N 条（canary）")
    rev_p.add_argument("--source", default="v2", choices=["v1", "v2"],
                       help="回测数据来源体系：v2=dragons_v2 (默认 v2；v1 仅用于历史记录查询)")
    rev_p.add_argument("--ui", action="store_true", help="回测后启动 Web UI")
    rev_p.add_argument("--ui-only", action="store_true", help="仅启动 Web UI（不执行回测）")
    rev_p.add_argument("--port", type=int, default=None,
                       help="Web UI 端口 (默认 8765；被占用时自动改用随机端口)")
    rev_p.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")

    # review-account 子命令
    acct_p = sub.add_parser(
        "review-account",
        help="账户级模拟交易回测",
        usage="dragon-quant review-account [options]",
        description="按真实账户、现金、持仓和买卖策略模拟交易员操作。",
        epilog="""Examples:
  dragon-quant review-account --from 20260501 --to 20260601
  dragon-quant review-account --from 20260501 --to 20260601 --capital 200000 --ui
  dragon-quant review-account --ui-only --source v2
""",
    )
    acct_p.add_argument("--from", dest="date_from", default=None,
                        help="回测开始日期 (YYYYMMDD 或 YYYY-MM-DD)")
    acct_p.add_argument("--to", dest="date_to", default=None,
                        help="回测结束日期 (YYYYMMDD 或 YYYY-MM-DD)")
    acct_p.add_argument("--capital", type=float, default=100000.0,
                        help="初始资金 (默认 100000)")
    acct_p.add_argument("--strategy", default=None,
                        help="策略 ID（user:<slug> / builtin:bs_optimized；默认沿用保存选择或唯一内建）")
    acct_p.add_argument("--workspace", default=None,
                        help="workspace 路径（默认按 DQ_WORKSPACE / 本机登记解析）")
    acct_p.add_argument("--source", default="v2", choices=["v1", "v2"],
                        help="候选数据来源体系 (默认 v2)")
    acct_p.add_argument("--ui", action="store_true", help="回测后启动账户 Web UI")
    acct_p.add_argument("--ui-only", action="store_true", help="仅启动账户 Web UI（不执行回测）")
    acct_p.add_argument("--port", type=int, default=8765, help="Web UI 端口 (默认 8765)")
    acct_p.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")

    acct_p.add_argument("--config", help="共享策略参数 JSON 文件")
    acct_p.add_argument("--market-cache", dest="market_cache", default=None,
                        metavar="NAME",
                        help="显式启用命名历史行情缓存（$DQ_DATA_DIR/cache/account-market/<NAME>.sqlite3），"
                             "首次按需补采并固定研究截止日；默认不启用")
    acct_p.add_argument("--market-cache-only", dest="market_cache_only", action="store_true",
                        help="仅使用命名缓存（必须同时给出 --market-cache NAME）；未知缺口明确报错且不触网/不写缓存")
    acct_p.add_argument("--json", dest="json", action="store_true",
                        help="只输出本次回执 JSON（run_id + 汇总），默认人读输出不变")

    # dragons 子命令（导出扫描物化的龙头，JSON）
    dragons_p = sub.add_parser(
        "dragons",
        help="导出扫描出的龙头（JSON）",
        usage="dragon-quant dragons [--date YYYYMMDD] [--true-only]",
        description="导出某交易日扫描物化的龙头股列表（JSON）。默认取最新有数据的交易日。",
        epilog="""Examples:
  dragon-quant dragons
  dragon-quant dragons --date 20260519
  dragon-quant dragons --date 20260519 --true-only
""",
    )
    dragons_p.add_argument("--date", default=None,
                           help="交易日，支持 YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD（默认最新有龙头数据的交易日）")
    dragons_p.add_argument("--true-only", action="store_true",
                           help="只输出真龙 (is_true_dragon=1)")

    # prep 子命令（盘后复盘：主线 + 情绪温度 + 候选池快照；固定 v2）
    prep_p = sub.add_parser(
        "prep",
        help="盘后复盘，生成候选池+情绪温度快照（默认增量采集）",
        usage="dragon-quant prep [--date YYYYMMDD] [--recompute | --force] [--json]",
        description="盘后执行复盘，采集原始数据资产（assets.db prep_assets）并计算候选池快照"
                    "（prep_snapshots），review-account 消费。默认增量：资产完好则跳过采集，"
                    "仅补采缺失/不健康项；--json 输出完整复盘 JSON。",
        epilog="""Examples:
  dragon-quant prep
  dragon-quant prep --date 20260519
  dragon-quant prep --date 20260519 --recompute   # 用已存资产重算快照（算法升级重放）
  dragon-quant prep --date 20260519 --force       # 强制重采全部可采资产（不绕过 16:40 门禁）
  dragon-quant prep --json                        # 输出完整复盘 JSON
""",
    )
    prep_p.add_argument("--date", default=None,
                        help="复盘日 (YYYYMMDD / YYYY-MM-DD；默认今日盘后，非交易日/无当日 scan 不重写旧快照；--recompute 无日期默认最近真实复盘资产/快照日)")
    prep_mode = prep_p.add_mutually_exclusive_group()
    prep_mode.add_argument("--recompute", action="store_true",
                           help="跳过检测与采集，用已存数据资产重算快照（无资产时报错）")
    prep_mode.add_argument("--force", action="store_true",
                           help="强制重采全部可采资产（历史日 same_day_only 仍不采）；"
                                "与 scan --force 不同：不绕过 16:40 与交易日校验")
    prep_p.add_argument("--json", dest="json", action="store_true",
                        help="输出完整复盘 JSON（默认只输出买入建议摘要）")

    # auction 子命令（采集最近 N 日龙头的当日集合竞价盘口并落库；或重算已存快照）
    auction_p = sub.add_parser(
        "auction",
        help="采集最近 N 日龙头的当日集合竞价盘口（TDX），或重算已存快照",
        usage="dragon-quant auction [--pool prep|legacy] [--days N] [--force] [--json] | "
              "dragon-quant auction --recompute DATE [--json]",
        description="默认先只读当日已存快照（命中即零采集/零评分/零写入）；无快照或"
                    "全部损坏时读取严格 T-1 的 prep 快照并采集 verdict∈{strong,light} 的"
                    "推荐标的。落库原始资产（assets.db/auction_assets）并计算强度快照"
                    "（auction_snapshots）。--force 绕过快照缓存重新采集；"
                    "--recompute 不触网，用已存原始资产重算。默认输出人读摘要；"
                    "--json 输出完整 JSON。",
        epilog="""Examples:
  dragon-quant auction                        # 优先已存快照，其次 prep 推荐
  dragon-quant auction --force                # 忽略快照缓存，重新采集并替换
  dragon-quant auction --pool legacy          # 未命中时强制旧口径
  dragon-quant auction --days 5               # 仅 legacy/回退路径生效
  dragon-quant auction --recompute 20261020   # 用已存原始资产重算（不触网）
  dragon-quant auction --json                 # 输出完整 JSON
""",
    )
    auction_p.add_argument("--pool", choices=["prep", "legacy"], default="prep",
                           help="候选池来源：prep=盘后复盘推荐（默认），legacy=最近 N 日龙头并集")
    auction_p.add_argument("--days", type=int, default=None,
                           help="legacy/回退路径取最近 N 个有龙头数据的交易日（默认 5）")
    auction_mode = auction_p.add_mutually_exclusive_group()
    auction_mode.add_argument("--force", action="store_true",
                              help="忽略当日已存快照，强制重新采集/评分并替换快照")
    auction_mode.add_argument("--recompute", metavar="DATE", default=None,
                              help="不触网，用已存原始资产重算该日竞价快照 (YYYYMMDD / YYYY-MM-DD)")
    auction_p.add_argument("--json", dest="json", action="store_true",
                           help="输出完整 JSON（默认只展示参与竞价判断的标的强弱与汇总）")

    # premarket 子命令（只读盘前上下文：T-1 prep + T 竞价 + 结构化降级；T0）
    premarket_p = sub.add_parser(
        "premarket",
        help="只读盘前预案上下文（T-1 复盘 + T 竞价，缺数据结构化降级）",
        usage="dragon-quant premarket [--date YYYYMMDD] [--json]",
        description="只读汇总盘前上下文：严格早于 T 的最近 prep 快照、T 日竞价"
                    "快照与结构化缺口。T0：不写库、不触网、不重算、不新增表；"
                    "缺 prep / 缺竞价 / 损坏 / 未到 09:25 均为结构化降级并 exit 0。",
        epilog="""Examples:
  dragon-quant premarket                    # T=今天，human 摘要
  dragon-quant premarket --date 20261030    # 指定 T
  dragon-quant premarket --json             # 完整 JSON
  dragon-quant premarket --date 2026-10-30 --json
""",
    )
    premarket_p.add_argument("--date", default=None,
                             help="预案交易日 (YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD；"
                                  "默认 Asia/Shanghai 当日)")
    premarket_p.add_argument("--json", dest="json", action="store_true",
                             help="输出完整 JSON（默认 human 摘要）")

    # assets 子命令（数据资产云端同步）
    assets_p = sub.add_parser(
        "assets",
        help="数据资产云端同步（备份/恢复）",
        usage="dragon-quant assets <action> [action-options]",
        description="把 assets.db 全部 15 张表的行级数据资产备份到 S3 兼容对象存储，"
                    "或从云端恢复（prep/auction 原始资产 + 快照/因子/财务表 + dragons 镜像）。",
        epilog="""Examples:
  dragon-quant assets push --profile r2
  dragon-quant assets pull --from 20261020 --to 20261022 --apply
  dragon-quant assets status --orphans
  dragon-quant assets verify --from 20261020 --to 20261022 --deep
  dragon-quant assets doctor --profile r2 --samples 50
  dragon-quant assets backfill-dragons --dry-run
""",
    )
    assets_subs = assets_p.add_subparsers(dest="assets_action")
    assets_subs.title = "Actions"  # type: ignore[assignment]
    assets_subs.metavar = "<action>"

    def _assets_common(parser, *, timeout=True):
        parser.add_argument("--profile", default=None, help="配置 profile（如 r2 / b2）")
        if timeout:
            parser.add_argument("--timeout", type=float, default=60.0,
                                help="单请求超时秒数（默认 60）")

    assets_doctor = assets_subs.add_parser(
        "doctor",
        help="连通性与元数据回环检查（门槛 A）",
        usage="dragon-quant assets doctor [--profile NAME] [--samples N]",
        description="对选定 S3 兼容后端执行 PUT/HEAD/GET/LIST/DELETE，验证元数据回环与成功率。",
    )
    _assets_common(assets_doctor)
    assets_doctor.add_argument("--samples", type=int, default=50,
                               help="PUT/HEAD/GET 样本数（默认 50）")

    assets_push = assets_subs.add_parser(
        "push",
        help="上传本地原始数据资产",
        usage="dragon-quant assets push [--from D] [--to D] [--all] [--dry-run]",
        description="增量上传 assets.db 全部表；按分区 + 来源判水位，volatile 单元强制重读。\n"
                    "--from/--to 对 fin 表按报告期末过滤，static 分区始终参与。",
    )
    _assets_common(assets_push)
    assets_push.add_argument("--from", dest="from_date", default=None,
                             help="起始日期 (YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD)；fin 表按报告期末比较")
    assets_push.add_argument("--to", dest="to_date", default=None,
                             help="结束日期 (同 --from 格式)；static 分区不受区间影响")
    assets_push.add_argument("--all", dest="all_dates", action="store_true",
                             help="忽略 state 水位，重算全部本地日期")
    assets_push.add_argument("--dry-run", dest="dry_run", action="store_true",
                             help="只输出计划，不写任何远端对象/state")
    assets_push.add_argument("--allow-shrink", dest="allow_shrink", action="store_true",
                             help="允许新 manifest 成为远端严格子集（默认拒绝）")

    assets_pull = assets_subs.add_parser(
        "pull",
        help="从云端恢复原始数据资产",
        usage="dragon-quant assets pull --from D --to D [--apply] [--force]",
        description="默认 dry-run；--apply 下载、逐片校验后写入 assets.db。"
                    "新表按行级合并（缺则补、冲突需 --force），prep/auction 保持分片级门禁。",
    )
    _assets_common(assets_pull)
    assets_pull.add_argument("--from", dest="from_date", required=False, default=None,
                             help="起始日期（必填）；fin 表按报告期末比较")
    assets_pull.add_argument("--to", dest="to_date", required=False, default=None,
                             help="结束日期（必填）；static 分区始终参与")
    assets_pull.add_argument("--apply", action="store_true",
                             help="执行下载与写库（默认只输出计划）")
    assets_pull.add_argument("--force", action="store_true",
                             help="覆盖本地内容不一致的资产（默认只报告冲突）")
    assets_pull.add_argument("--pick", choices=["latest"], default=None,
                             help="manifest 重建遇同日多候选时按 LastModified 取最新")
    assets_pull.add_argument("--target-dir", dest="target_dir", default=None,
                             help="恢复到隔离目录（<DIR>/assets.db）")

    assets_status = assets_subs.add_parser(
        "status",
        help="展示本地/云端差异",
        usage="dragon-quant assets status [--all] [--orphans]",
        description="逐分区比较本地与云端 manifest，输出缺失/不一致/drift/体积与同步覆盖图。"
                    "not_synced 已恒为空对象（factor_*/fin_* 已纳入同步）。",
    )
    _assets_common(assets_status)
    assets_status.add_argument("--all", dest="all_dates", action="store_true",
                               help="检查全部分区（默认最近 30 个 date + 全部 period/static）")
    assets_status.add_argument("--orphans", action="store_true",
                               help="额外统计未被 manifest 引用的孤儿 blob")

    assets_verify = assets_subs.add_parser(
        "verify",
        help="校验 manifest / blob 完整性",
        usage="dragon-quant assets verify [--from D --to D | --samples N] [--deep]",
        description="默认校验 manifest 哈希；--deep 下载并解压校验分片内容。"
                    "不做 drift 豁免：字节级差异一律报告。",
    )
    _assets_common(assets_verify)
    assets_verify.add_argument("--from", dest="from_date", default=None,
                               help="起始交易日")
    assets_verify.add_argument("--to", dest="to_date", default=None,
                               help="结束交易日")
    assets_verify.add_argument("--samples", type=int, default=None,
                               help="深度校验抽样条数（未给日期范围时必填）")
    assets_verify.add_argument("--deep", action="store_true",
                               help="下载并解压校验 blob 内容")
    assets_verify.add_argument("--md5", dest="show_md5", action="store_true",
                               help="展示校验分片的 md5")

    assets_backfill = assets_subs.add_parser(
        "backfill-dragons",
        help="把 dragon.db.dragons_v2 幂等回填到 assets.db.dragons（本地，不触网）",
        usage="dragon-quant assets backfill-dragons [--from D] [--to D] "
              "[--dry-run] [--prune] [--json]",
        description="按交易日区间把源库 dragons_v2 逐行 UPSERT 到镜像表。"
                    "--dry-run 只体检并区分 missing_rows（源有镜像无）/ "
                    "orphan_rows（源无镜像有）；--prune 删除源库已不存在的镜像行"
                    "（就地 pull 后的收敛命令）。源库是权威，镜像行可由源库重建。",
        epilog="""Examples:
  dragon-quant assets backfill-dragons --dry-run
  dragon-quant assets backfill-dragons
  dragon-quant assets backfill-dragons --from 20261001 --to 20261031
  dragon-quant assets backfill-dragons --prune
""",
    )
    assets_backfill.add_argument("--from", dest="from_date", default=None,
                                 help="起始交易日（默认全部）")
    assets_backfill.add_argument("--to", dest="to_date", default=None,
                                 help="结束交易日（默认全部）")
    assets_backfill.add_argument("--dry-run", dest="dry_run", action="store_true",
                                 help="只体检不写库（区分 missing_rows / orphan_rows）")
    assets_backfill.add_argument("--prune", action="store_true",
                                 help="删除源库不存在的镜像行（源库为权威）")
    assets_backfill.add_argument("--json", dest="json", action="store_true",
                                 help="输出完整 JSON（默认人读摘要）")

    assets_backfill_sd = assets_subs.add_parser(
        "backfill-stock-daily",
        help="回填近 N 日计划候选的本地日 K（补 dashboard 评估缺口）",
        usage="dragon-quant assets backfill-stock-daily [--dry-run] [--days N] "
              "[--codes A,B] [--json]",
        description="检测近 N 个「有快照交易日」的 review_candidates 候选，把本地"
                    "stock_daily 缺失或落后的日 K 补到执行日（或周末的本地最新 bar 日）"
                    "资产行。既有行的 requested_codes/coverage 一律不动，只扩 rows 并写"
                    "backfill 审计块；绝不回写更早历史日。",
        epilog="""Examples:
  dragon-quant assets backfill-stock-daily --dry-run
  dragon-quant assets backfill-stock-daily
  dragon-quant assets backfill-stock-daily --days 20 --json
  dragon-quant assets backfill-stock-daily --codes 600001,000002
""",
    )
    assets_backfill_sd.add_argument("--dry-run", dest="dry_run", action="store_true",
                                    help="只体检并报告缺口，不触网、不写库")
    assets_backfill_sd.add_argument("--days", type=int, default=10,
                                    help="检测窗口：近 N 个有快照交易日（1..60，默认 10）")
    assets_backfill_sd.add_argument("--codes", default=None,
                                    help="显式补采代码（逗号分隔；给定时跳过自动检测）")
    assets_backfill_sd.add_argument("--json", dest="json", action="store_true",
                                    help="输出完整 JSON（默认人读摘要）")

    assets_purge = assets_subs.add_parser(
        "purge-derived",
        help="清理可重建的 prep 派生数据（默认 dry-run，不触云端）",
        usage="dragon-quant assets purge-derived [--json] | "
              "dragon-quant assets purge-derived --apply --yes [--json]",
        description="删除 prep_snapshots、25 个 prep/prep_review 因子值/注册版本，"
                    "以及引用这些因子的模型快照；保护 prep_assets、auction 资产、"
                    "非目标因子、factor_build_runs 与云端。默认只读 dry-run；"
                    "--apply 必须叠加 --yes，在单事务内复核计数后删除。",
        epilog="""Examples:
  dragon-quant assets purge-derived
  dragon-quant assets purge-derived --json
  dragon-quant assets purge-derived --apply --yes
""",
    )
    assets_purge.add_argument("--apply", dest="apply_purge", action="store_true",
                              help="真正删除（默认 dry-run）；必须同时传 --yes")
    assets_purge.add_argument("--yes", action="store_true",
                              help="二次确认（与 --apply 成对使用）")
    assets_purge.add_argument("--json", dest="json", action="store_true",
                              help="输出稳定 JSON（默认人读摘要到 stderr）")

    # factor 子命令（因子层：只读迁移 scan/vpa 产物，落 assets.db）
    factor_p = sub.add_parser(
        "factor",
        help="因子层：构建 / 查询 / 状态",
        usage="dragon-quant factor <action> [action-options]",
        description="因子层（长表 + 注册表 + PIT 时点）。P0 只读迁移既有扫描/量价结果，"
                    "不重算、不接入决策（默认零影响）。",
        epilog="""Examples:
  dragon-quant factor list
  dragon-quant factor build --date 20260519
  dragon-quant factor build --from 20260501 --to 20260531
  dragon-quant factor query --date 20260519 --name five_dim_composite
  dragon-quant factor status
""",
    )
    factor_subs = factor_p.add_subparsers(dest="factor_action")
    factor_subs.title = "Actions"  # type: ignore[assignment]
    factor_subs.metavar = "<action>"

    factor_build = factor_subs.add_parser(
        "build",
        help="构建因子值：默认构建全部注册因子",
        usage="dragon-quant factor build --date D | --from D --to D [options]",
        description="单日或区间构建。默认构建当前注册表全部因子（内建 + workspace "
                    "用户因子）；构建全部只表示物化数据，策略/模型仍显式选择所需因子。"
                    "区间按「区间内有扫描记录的交易日」逐日展开，每日独立事务与审计报告；"
                    "缺失源不删除既有因子行。",
    )
    factor_build.add_argument("--date", default=None,
                              help="交易日 (YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD)")
    factor_build.add_argument("--from", dest="from_date", default=None,
                              help="区间起始日（与 --to 成对）")
    factor_build.add_argument("--to", dest="to_date", default=None,
                              help="区间结束日（与 --from 成对）")
    factor_build.add_argument("--only", default=None,
                              help="只构建指定因子（逗号分隔，如 five_dim_drive,vpa_breakout）")
    factor_build.add_argument("--all", dest="all_factors", action="store_true",
                              help="兼容参数：与默认行为等价（构建全部注册因子），"
                                   "与 --only 互斥")
    factor_build.add_argument("--json", dest="json", action="store_true",
                              help="输出完整 JSON（默认人读摘要）")
    factor_build.add_argument("--workspace", default=None,
                            help="workspace 路径（用户因子注册表覆盖）")
    factor_build.add_argument(
        "--evidence-strategy", default=None, dest="evidence_strategy",
        help="仅增量构建指定策略冻结 ref 声明的证据因子（按已有 prep/auction 快照日期；"
             "需 --from/--to 或 --date；版本与冻结 ref 不一致明确失败）")

    factor_list = factor_subs.add_parser(
        "list", help="列出注册表中的因子", usage="dragon-quant factor list [--json]")
    factor_list.add_argument("--json", dest="json", action="store_true",
                             help="输出完整 JSON")
    factor_list.add_argument("--workspace", default=None,
                            help="workspace 路径（用户因子注册表覆盖）")

    factor_query = factor_subs.add_parser(
        "query", help="查询因子值（点查或单因子时序）",
        usage="dragon-quant factor query --date D [--name N] [--code C] | "
              "dragon-quant factor query --from D --to D --name N [options]",
        description="按日点查（可按因子/代码过滤）或查询单因子区间时序；"
                    "输出始终带 resolved_versions（版本=None 绝不静默）。",
    )
    factor_query.add_argument("--date", default=None, help="交易日（点查）")
    factor_query.add_argument("--from", dest="from_date", default=None,
                              help="区间起始日（与 --to + --name 配合）")
    factor_query.add_argument("--to", dest="to_date", default=None,
                              help="区间结束日（与 --from + --name 配合）")
    factor_query.add_argument("--name", default=None, help="因子名（区间查询必填）")
    factor_query.add_argument("--code", default=None, help="股票代码过滤")
    factor_query.add_argument("--version", default=None,
                              help="因子版本（默认按注册表最新版本）")
    factor_query.add_argument("--json", dest="json", action="store_true",
                              help="输出完整 JSON（默认人读表格）")
    factor_query.add_argument("--workspace", default=None,
                            help="workspace 路径（用户因子注册表覆盖）")

    factor_status = factor_subs.add_parser(
        "status", help="查看因子存储/注册表/build 状态",
        usage="dragon-quant factor status [--json]")
    factor_status.add_argument("--json", dest="json", action="store_true",
                               help="输出完整 JSON")

    # 矩阵导出（P1）
    factor_export = factor_subs.add_parser(
        "export", help="导出 date × code 因子矩阵（CSV/JSON + sidecar）",
        usage="dragon-quant factor export --from D --to D --name N [--name N2] "
              "[--format csv|json] --out FILE [options]",
        description="长表 → 矩阵派生视图（不落主存储）。默认导出原始值；--clean 才按 "
                    "CleanConfig 在当日截面内缩尾/归一（MAD=0 跳过并记 mad_zero）。",
        epilog="""Examples:
  dragon-quant factor export --from 20260501 --to 20260531 \\
      --name five_dim_composite --out /tmp/matrix.csv
  dragon-quant factor export --from 20260501 --to 20260531 \\
      --name five_dim_composite --name vpa_breakout --clean --normalize rank \\
      --format json --out /tmp/matrix.json
""",
    )
    factor_export.add_argument("--from", dest="from_date", required=True,
                               help="区间起始日")
    factor_export.add_argument("--to", dest="to_date", required=True,
                               help="区间结束日")
    factor_export.add_argument("--name", dest="names", action="append", default=None,
                               help="因子名（可重复；逗号分隔也支持）")
    factor_export.add_argument("--code", dest="codes", action="append", default=None,
                               help="股票代码过滤（可重复）")
    factor_export.add_argument("--version", default=None,
                               help="统一版本（默认按注册表逐因子解析）")
    factor_export.add_argument("--format", dest="fmt", choices=("csv", "json"),
                               default="csv", help="输出格式（默认 csv）")
    factor_export.add_argument("--out", dest="out_path", required=True,
                               help="输出文件路径（sidecar 为 <out>.meta.json）")
    factor_export.add_argument("--clean", action="store_true",
                               help="启用清洗（默认 --winsorize mad + --normalize rank）")
    factor_export.add_argument("--missing", choices=("nan", "drop"), default=None,
                               help="缺失处理（drop = complete-case 丢行）")
    factor_export.add_argument("--winsorize", choices=("none", "mad", "quantile"),
                               default=None, help="缩尾方式")
    factor_export.add_argument("--normalize", choices=("none", "rank", "zscore"),
                               default=None, help="归一方式")
    factor_export.add_argument("--limits", default="0.05,0.95",
                               help="quantile 缩尾分位（默认 0.05,0.95）")
    factor_export.add_argument("--json", dest="json", action="store_true",
                               help="输出完整 JSON（默认人读摘要）")
    factor_export.add_argument("--workspace", default=None,
                               help="workspace 路径（用户因子注册表覆盖）")

    # 因子评估（P1）
    factor_eval = factor_subs.add_parser(
        "eval", help="单因子评估（RankIC / ICIR / NW-t / 分组 / 覆盖率）",
        usage="dragon-quant factor eval --name N --from D --to D [options]",
        description="按 available_at 之后第一个可成交日开盘起算前向收益；样本不足返回 "
                    "insufficient_data。财务因子额外输出 PIT 口径与 1q 修正。",
        epilog="""Examples:
  dragon-quant factor eval --name five_dim_composite --from 20260501 --to 20260831
  dragon-quant factor eval --name fin_roe --from 20260101 --to 20260930 \\
      --pit-policy research --groups 3 --json
""",
    )
    factor_eval.add_argument("--name", required=True, help="因子名")
    factor_eval.add_argument("--from", dest="from_date", required=True,
                             help="区间起始日")
    factor_eval.add_argument("--to", dest="to_date", required=True,
                             help="区间结束日")
    factor_eval.add_argument("--horizon", type=int, default=1,
                             help="前向收益交易日数（默认 1；nw_lag=horizon-1）")
    factor_eval.add_argument("--groups", type=int, default=2,
                             help="分组数（只允许 2 / 3）")
    factor_eval.add_argument("--version", default=None,
                             help="因子版本（默认按注册表最新版本）")
    factor_eval.add_argument("--min-days", dest="min_days", type=int, default=20,
                             help="最少有效交易日（默认 20）")
    factor_eval.add_argument("--min-cross-section", dest="min_cross_section",
                             type=int, default=10, help="单日最少有效截面（默认 10）")
    factor_eval.add_argument("--pit-policy", dest="pit_policy",
                             choices=("strict", "research"), default="strict",
                             help="PIT 口径（strict 默认剔除 statutory_backfilled）")
    factor_eval.add_argument("--json", dest="json", action="store_true",
                             help="输出完整 JSON（默认人读摘要）")
    factor_eval.add_argument("--workspace", default=None,
                             help="workspace 路径（用户因子注册表覆盖）")

    # 决策结果回测（只读冻结快照，不要求 factor build）
    factor_decision = factor_subs.add_parser(
        "decision-review", help="prep/auction 决策结果回测（分组 × 1/3/5 日）",
        usage="dragon-quant factor decision-review --source {prep,auction} "
              "--from D --to D [options]",
        description="只读冻结快照：把既有 prep/auction 决策按组归因，算可成交"
                    "开盘→第 N 日开盘、扣 13bp 净收益的方向命中与覆盖率。"
                    "不要求 factor build、不写任何表；insufficient_data 是有效结论。",
        epilog="""Examples:
  dragon-quant factor decision-review --source prep --from 20260501 --to 20260630
  dragon-quant factor decision-review --source auction --from 20260601 --to 20260630 \\
      --horizon 1 --json --include-samples
""",
    )
    factor_decision.add_argument("--source", required=True,
                                 choices=("prep", "auction"),
                                 help="决策来源（一次只回测一个）")
    factor_decision.add_argument("--from", dest="from_date", required=True,
                                 help="区间起始日")
    factor_decision.add_argument("--to", dest="to_date", required=True,
                                 help="区间结束日")
    factor_decision.add_argument("--horizon", dest="horizons", action="append",
                                 type=int, default=None,
                                 help="前向交易日数（可重复，默认 1/3/5）")
    factor_decision.add_argument("--cost-bps", dest="cost_bps", type=float,
                                 default=13.0, help="往返成本 bp（默认 13）")
    factor_decision.add_argument("--min-days", dest="min_days", type=int,
                                 default=20, help="组内有效决策日下限（默认 20）")
    factor_decision.add_argument("--min-group-samples", dest="min_group_samples",
                                 type=int, default=30,
                                 help="组内有效样本下限（默认 30）")
    factor_decision.add_argument("--include-samples", dest="include_samples",
                                 action="store_true",
                                 help="仅 --json：附完整账本 samples[]")
    factor_decision.add_argument("--json", dest="json", action="store_true",
                                 help="输出完整 JSON（默认人读摘要）")

    # 财务链接（P0.5）：观测 / 回填 / 校准 / 状态
    factor_fin = factor_subs.add_parser(
        "fin", help="财务原始链路：观测/回填/校准/状态",
        usage="dragon-quant factor fin <sync|calibrate|status> [options]",
        description="财务原始数据（fin_* 五表，落 assets.db）。观测仅当日可采；"
                    "回填按报告期追加式 vintage；字段映射未校准即财务因子 fail-closed。",
        epilog="""Examples:
  dragon-quant factor fin sync --snapshot
  dragon-quant factor fin sync --backfill --from-period 20250331
  dragon-quant factor fin calibrate --sample 20
  dragon-quant factor fin status
""",
    )
    fin_subs = factor_fin.add_subparsers(dest="fin_action")
    fin_subs.title = "Actions"  # type: ignore[assignment]
    fin_subs.metavar = "<action>"

    fin_sync = fin_subs.add_parser(
        "sync", help="同步财务数据（当日观测或按报告期回填）",
        usage="dragon-quant factor fin sync --snapshot [--date D] | "
              "dragon-quant factor fin sync --backfill [options]")
    fin_sync.add_argument("--snapshot", action="store_true",
                          help="当日观测（same_day_only，历史日直接拒绝）")
    fin_sync.add_argument("--backfill", action="store_true",
                          help="按 gpcw 报告期回填（可历史、可重复）")
    fin_sync.add_argument("--date", default=None,
                          help="观测日（默认今天；仅当日可采）")
    fin_sync.add_argument("--from-period", dest="from_period", default=None,
                          help="回填起始报告期（YYYYMMDD / YYYY-MM-DD）")
    fin_sync.add_argument("--to-period", dest="to_period", default=None,
                          help="回填结束报告期")
    fin_sync.add_argument("--force", action="store_true",
                          help="同 md5 也重新下载解析")
    fin_sync.add_argument("--host", default=None,
                          help="覆盖 gpcw 计算服务器地址")
    fin_sync.add_argument("--json", dest="json", action="store_true",
                          help="输出完整 JSON")

    fin_calibrate = fin_subs.add_parser(
        "calibrate", help="字段映射校准（恒等式 + 层级不等式锚定）",
        usage="dragon-quant factor fin calibrate [--sample N] [--period D] [--json]")
    fin_calibrate.add_argument("--sample", type=int, default=20,
                               help="校准样本数（默认 20）")
    fin_calibrate.add_argument("--period", default=None,
                               help="指定报告期对应的 gpcw 文件（默认最新）")
    fin_calibrate.add_argument("--host", default=None, help="覆盖计算服务器地址")
    fin_calibrate.add_argument("--json", dest="json", action="store_true",
                               help="输出完整 JSON")

    fin_status = fin_subs.add_parser(
        "status", help="财务账本/校准/观测状态",
        usage="dragon-quant factor fin status [--json]")
    fin_status.add_argument("--json", dest="json", action="store_true",
                            help="输出完整 JSON")

    # buy 子命令
    buy_p = sub.add_parser(
        "buy",
        help="实盘辅助：给出今日买入建议并记账（纯信号）",
        usage="dragon-quant buy [--live] [--config FILE] [--date YYYYMMDD --at HH:MM] [--force] [--json]",
        description="回放当日分时，复用 review-account 共享买点，候选池内所有触发买点的标的均记入买入信号。"
                    "默认输出四类买点逐条诊断；--json 输出完整结果（details[].checks）。",
        epilog="""Examples:
  dragon-quant buy
  dragon-quant buy --date 20260907 --at 10:00
  dragon-quant buy --force
  dragon-quant buy --json
""",
    )
    buy_p.add_argument("--date", default=None, help="交易日 (YYYYMMDD/YYYY-MM-DD，默认今日)")
    buy_p.add_argument("--source", default="v2", choices=["v1", "v2"],
                       help="候选数据来源体系 (默认 v2)")
    buy_p.add_argument("--json", dest="json", action="store_true",
                       help="输出完整 JSON（details[].checks 含四类买点诊断）")
    buy_p.add_argument("--live", action="store_true",
                       help="实时意图计划（只读共享实时决策；不写信号/不发单）")

    # sell 子命令
    sell_p = sub.add_parser(
        "sell",
        help="实盘辅助：给出今日卖出建议并记账（纯信号）",
        usage="dragon-quant sell [--live] [--config FILE] [--date YYYYMMDD --at HH:MM] [--force] [--json]",
        description="对已买入未卖出的信号回放当日分时，复用 review-account 共享卖出策略，触发即平。",
        epilog="""Examples:
  dragon-quant sell
  dragon-quant sell --date 20260908 --at 14:55
  dragon-quant sell --force
""",
    )
    sell_p.add_argument("--date", default=None, help="交易日 (YYYYMMDD/YYYY-MM-DD，默认今日)")
    sell_p.add_argument("--source", default="v2", choices=["v1", "v2"],
                        help="候选数据来源体系 (默认 v2)")

    for trade_parser in (buy_p, sell_p):
        trade_parser.add_argument("--at", help="历史回放截止时刻 HH:MM，仅与 --date 配合")
        trade_parser.add_argument("--config", help="共享策略参数 JSON 文件")
        trade_parser.add_argument("--workspace", default=None,
                                  help="workspace 路径（默认按 DQ_WORKSPACE / 本机登记解析）")
        trade_parser.add_argument("--strategy", default=None,
                                  help="策略 ID（user:<slug> / builtin:...）；sell 仅筛选归属持仓")
        trade_parser.add_argument(
            "--force", action="store_true",
            help="非交易时段仍强制跑当日回放（09:30 前仍拒绝；15:00–15:06 宽限窗口无需 --force）")

    sell_p.add_argument("--json", dest="json", action="store_true",
                        help="输出完整 JSON（含持仓归属与筛选结果）")
    sell_p.add_argument("--live", action="store_true",
                        help="实时卖出意图计划（只读共享实时决策；不发单）")

    # sim-trade 子命令（模拟账户生命周期/自动交易 + 配置）
    sim_p = sub.add_parser(
        "sim-trade",
        help="模拟账户自动交易（掘金仿真 gm SDK）",
        usage="dragon-quant sim-trade {start,status,stop,check,run,config,recover,logs} [options]",
        description="模拟交易：start/status/stop 管理独立运行生命周期；check 只读验证；run 手动运行；config 管理配置；recover 审计恢复委托；logs 只读查询结构化事件日志。",
        epilog="""Examples:
  dragon-quant sim-trade config set --account-id ID --token-stdin --strategy-id SID --endpoint 192.168.9.128:7001
  dragon-quant sim-trade config show
  dragon-quant sim-trade check --json
  dragon-quant sim-trade start                 # 人读终端：就绪后自动进入只读实时监控（Ctrl+C 仅退监控）
  dragon-quant sim-trade start --detach        # 人读终端：仅启动并返回，不进入监控
  dragon-quant sim-trade start --json
  dragon-quant sim-trade start --yes --json    # 非交互/JSON：授权自动安装 Windows 本地 gm sidecar
  dragon-quant sim-trade status --json
  dragon-quant sim-trade stop --json
  dragon-quant sim-trade logs --date 2026-12-26 --level error --json
  dragon-quant sim-trade logs --follow --json
  dragon-quant sim-trade run --once --dry-run
  dragon-quant sim-trade run --poll-seconds 60
  dragon-quant sim-trade run --yes --json      # 非交互/JSON：授权自动安装 Windows 本地 gm sidecar
""",
    )
    sim_subs = sim_p.add_subparsers(dest="sim_trade_action", metavar="<action>")
    sim_start = sim_subs.add_parser(
        "start",
        help="独立启动当日自动模拟交易（确认子进程就绪与账户锁后返回）",
        usage="dragon-quant sim-trade start [options]",
        description="以当前生效仿真账户配置启动受管独立子进程；重复 start 不新开进程；15:00 后拒绝。"
                    "普通交互式终端就绪后自动进入只读实时中文监控（Ctrl+C 仅退出监控，后台交易继续）；"
                    "非 TTY、--detach 或 --json 保持一次性启动输出。"
                    "Windows 无显式 sidecar_cmd 且本地安装缺失/不可用时需授权安装隔离 gm sidecar"
                    "（交互 TTY 默认 Y，非交互/--json 需 --yes）；macOS 无显式配置返回结构化错误并指向部署文档。",
    )
    sim_start.add_argument("--workspace", default=None, help="workspace 路径")
    sim_start.add_argument("--strategy", default=None,
                           help="本地策略 ID（builtin:... / user:...；不同于掘金策略 ID --strategy-id）")
    sim_start.add_argument("--config", help="共享策略参数 JSON 文件")
    sim_start.add_argument("--poll-seconds", type=int, default=60,
                           help="等待检查间隔秒数（默认60，≥5）")
    sim_start.add_argument("--detach", action="store_true",
                           help="启动成功后立即返回（不进入实时终端监控；后台受管交易继续）")
    sim_start.add_argument("--astra-shadow", action="store_true",
                           help="显式开启 Astra 影子观察旁路（固定冻结 A；默认关闭）")
    sim_start.add_argument("--continuous", action="store_true",
                           help="显式跨交易日连续运行（进程内休眠/唤醒/每日新会话；"
                                "不做主机自启；非交易时段/周末/盘后可启动）")
    sim_start.add_argument("--yes", action="store_true",
                           help="非交互/--json 下显式授权自动安装/修复 Windows 本地 gm sidecar"
                                "（仅 Windows 无显式 sidecar_cmd 时生效）")
    sim_start.add_argument("--json", dest="json", action="store_true",
                           help="机器可读输出")
    sim_status = sim_subs.add_parser(
        "status",
        help="只读查询模拟交易运行状态与最近安全日志",
        usage="dragon-quant sim-trade status [--account-id ID] [--json]",
    )
    sim_status.add_argument("--account-id", default=None,
                            help="显式账户 ID（不依赖当前默认账户配置）")
    sim_status.add_argument("--json", dest="json", action="store_true",
                            help="机器可读输出")
    sim_stop = sim_subs.add_parser(
        "stop",
        help="协作停止当前账户运行实例（保留委托/持仓）",
        usage="dragon-quant sim-trade stop [--account-id ID] [--json]",
    )
    sim_stop.add_argument("--account-id", default=None,
                          help="显式账户 ID（不依赖当前默认账户配置）")
    sim_stop.add_argument("--json", dest="json", action="store_true",
                          help="机器可读输出")
    sim_logs = sim_subs.add_parser(
        "logs",
        help="只读查询模拟交易结构化事件日志（JSONL）",
        usage="dragon-quant sim-trade logs [--account-id ID] [--run-id RUN] "
              "[--date YYYY-MM-DD] [--level LEVEL] [--event NAME] "
              "[--order-id N] [--tail N] [--follow] [--json]",
        description="只读查询按账户/日期/运行隔离的 .events.jsonl；支持级别/事件/本地订单过滤与跟踪，"
                    "不写库/不建目录/不构造 provider/broker/不清理日志。",
        epilog="""Examples:
  dragon-quant sim-trade logs --json
  dragon-quant sim-trade logs --account-id ID --date 2026-12-26 --level ERROR --json
  dragon-quant sim-trade logs --run-id RUN --event order.sent --event fill.applied
  dragon-quant sim-trade logs --order-id 12 --tail 50
  dragon-quant sim-trade logs --follow --json
""",
    )
    sim_logs.add_argument("--account-id", default=None,
                          help="显式账户 ID（不依赖当前默认账户配置）")
    sim_logs.add_argument("--run-id", default=None, help="精确 run_id（[A-Za-z0-9_.-]{1,64}）")
    sim_logs.add_argument("--date", default=None,
                          help="交易日期 YYYY-MM-DD 或 YYYYMMDD")
    sim_logs.add_argument("--level", default="info",
                          help="最低级别 debug|info|warn|error（不区分大小写，默认 info）")
    sim_logs.add_argument("--event", action="append", default=None,
                          help="精确事件名（可重复，多个为 OR）")
    sim_logs.add_argument("--order-id", type=int, default=None,
                          help="按本地订单号精确匹配 local_order_id")
    sim_logs.add_argument("--tail", type=int, default=100,
                          help="返回尾部 N 条（1-1000，默认 100）")
    sim_logs.add_argument("--follow", action="store_true",
                          help="持续跟踪新事件（JSON 为 NDJSON 事件行+summary）")
    sim_logs.add_argument("--shadow", action="store_true",
                          help="只读查询 Astra 影子观察独立账本（与事件日志过滤互斥）")
    sim_logs.add_argument("--shadow-account", default="all",
                          help="影子虚拟账户过滤 all|virtual_a|h_plus|s|r（默认 all）")
    sim_logs.add_argument("--shadow-scope", default=None,
                          help="影子 scope_id（默认最新 scope）")
    sim_logs.add_argument("--json", dest="json", action="store_true",
                          help="机器可读输出（非 follow 为 JSON，follow 为 NDJSON）")
    sim_check = sim_subs.add_parser(
        "check",
        help="只读登录并验证模拟账户身份/仿真证据/资金/持仓/委托/成交",
        usage="dragon-quant sim-trade check [--workspace ...] [--strategy ...] [--config ...] [--json]",
    )
    sim_check.add_argument("--workspace", default=None, help="workspace 路径（核对当前本地策略）")
    sim_check.add_argument("--strategy", default=None,
                           help="本地策略 ID（builtin:... / user:...；核对当前有效策略）")
    sim_check.add_argument("--config", help="共享策略参数 JSON 文件")
    sim_check.add_argument("--astra-shadow", action="store_true",
                           help="只读预检 Astra 影子观察目标（固定冻结 A；不建库/不启动）")
    sim_check.add_argument("--json", dest="json", action="store_true",
                           help="机器可读输出")
    sim_run = sim_subs.add_parser(
        "run",
        help="开启自动化模拟交易（默认常驻至收盘；--once 单周期）",
        usage="dragon-quant sim-trade run [options]",
        description="09:25 起采集竞价并构建因子，按策略窗口确认买点，每分钟评估卖出；收盘对账后退出。",
        epilog="""Examples:
  dragon-quant sim-trade run --once --dry-run
  dragon-quant sim-trade run --once
  dragon-quant sim-trade run --poll-seconds 60
""",
    )
    sim_run.add_argument("--once", action="store_true",
                         help="只执行一个周期后退出（冒烟/外部调度）")
    sim_run.add_argument("--dry-run", action="store_true",
                         help="隔离预演：不连券商/不发单/不写信号或交易数据")
    sim_run.add_argument("--poll-seconds", type=int, default=60,
                         help="等待检查间隔秒数（默认60，≥5），实时决策按分钟槽位运行")
    sim_run.add_argument("--config", help="共享策略参数 JSON 文件")
    sim_run.add_argument("--workspace", default=None, help="workspace 路径")
    sim_run.add_argument("--strategy", default=None,
                         help="本地策略 ID（builtin:... / user:...；不同于掘金策略 ID --strategy-id）")
    sim_run.add_argument("--astra-shadow", action="store_true",
                         help="显式开启 Astra 影子观察旁路（固定冻结 A；默认关闭）")
    sim_run.add_argument("--continuous", action="store_true",
                         help="显式跨交易日连续运行（仅进程内休眠；与 --once/--dry-run 互斥）")
    sim_run.add_argument("--yes", action="store_true",
                         help="非交互/--json 下显式授权自动安装/修复 Windows 本地 gm sidecar"
                              "（仅非 dry-run、Windows 无显式 sidecar_cmd 时生效）")
    sim_run.add_argument("--json", dest="json", action="store_true",
                         help="机器可读输出")
    sim_run.add_argument("--account-id", default=None,
                         help="掘金仿真账户 ID（覆盖配置/环境变量）")
    sim_run.add_argument("--token", default=None, help=argparse.SUPPRESS,
                         dest="token")
    sim_run.add_argument("--strategy-id", default=None,
                         help="掘金终端策略 ID（覆盖配置/环境变量；不同于本地 --strategy）")
    sim_run.add_argument("--endpoint", default=None,
                         help="掘金终端服务地址 HOST:PORT")
    sim_run.add_argument("--sidecar-cmd", default=None,
                         help="显式 sidecar 命令（Windows 默认本地安装，macOS 需配置 SSH 或其他命令）")

    sim_cfg = sim_subs.add_parser(
        "config", help="模拟账户配置 set/show/clear",
        usage="dragon-quant sim-trade config {set,show,clear} [options]")
    sim_cfg_subs = sim_cfg.add_subparsers(dest="sim_trade_config_action", metavar="<action>")
    cfg_set = sim_cfg_subs.add_parser(
        "set", help="设置/局部更新模拟账户配置",
        usage="dragon-quant sim-trade config set [options]")
    cfg_set.add_argument("--account-id", default=None, help="掘金仿真账户 ID")
    cfg_set.add_argument("--token", default=None, help=argparse.SUPPRESS)
    cfg_set.add_argument("--token-stdin", action="store_true",
                         help="从 stdin 读取 token（TTY 无回显 getpass）")
    cfg_set.add_argument("--strategy-id", default=None,
                         help="掘金终端策略 ID（不是本地 --strategy）")
    cfg_set.add_argument("--endpoint", default=None,
                         help="掘金终端服务地址 HOST:PORT")
    cfg_set.add_argument("--sidecar-cmd", default=None,
                         help="sidecar 启动命令（如 SSH 或自定义命令）")
    cfg_set.add_argument(
        "--confirm-simulation-account", action="store_true",
        help="显式确认当前本地配置的账户/终端策略/终端地址为仿真账户绑定")
    cfg_set.add_argument("--json", dest="json", action="store_true", help="输出 JSON")
    cfg_show = sim_cfg_subs.add_parser(
        "show", help="查看生效配置（token 掩码）",
        usage="dragon-quant sim-trade config show [--json]")
    cfg_show.add_argument("--json", dest="json", action="store_true", help="输出 JSON")
    cfg_clear = sim_cfg_subs.add_parser(
        "clear", help="删除配置文件（不动数据库）",
        usage="dragon-quant sim-trade config clear [--json]")
    cfg_clear.add_argument("--json", dest="json", action="store_true", help="输出 JSON")

    sim_recover = sim_subs.add_parser(
        "recover", help="精确委托 ID/人工确认未发单的审计恢复",
        usage="dragon-quant sim-trade recover --order-id N (--broker-order-id ID | --confirm-not-sent) [options]")
    sim_recover.add_argument("--order-id", type=int, required=True,
                             help="本地委托 ID（sim_trade_orders.id）")
    sim_recover.add_argument("--broker-order-id", default=None,
                             help="券商精确委托 ID（与券商快照校验代码/方向/数量）")
    sim_recover.add_argument("--cl-ord-id", default=None, help="券商 client order id")
    sim_recover.add_argument("--confirm-not-sent", action="store_true",
                             help="人工确认该本地委托从未发送（仅标 cancelled 并审计）")
    sim_recover.add_argument("--note", default="", help="恢复审计备注")
    sim_recover.add_argument("--account-id", default=None, help="覆盖配置账户 ID")
    sim_recover.add_argument("--token", default=None, help=argparse.SUPPRESS)
    sim_recover.add_argument("--strategy-id", default=None, help="覆盖掘金策略 ID")
    sim_recover.add_argument("--endpoint", default=None, help="覆盖服务地址")
    sim_recover.add_argument("--sidecar-cmd", default=None, help="覆盖 sidecar 命令")
    sim_recover.add_argument("--json", dest="json", action="store_true", help="输出 JSON")

    # bs-eval 子命令（离线批量回放 dragons_v2，生成假想买卖点）
    bs_p = sub.add_parser(
        "bs-eval",
        help="批量回放龙头买卖点，生成 BS 策略评测数据（只读页面消费）",
        usage="dragon-quant bs-eval [--from D] [--to D] [--limit N] [--force] "
              "[--source v2] [--json]",
        description="对全部 dragons_v2 逐龙头回放四类买点与十条卖出规则，"
                    "记录双口径入场与买后/卖后 5 日窗口指标，落库 bs_runs/bs_signals。"
                    "重复运行幂等：终态行跳过，partial/未成熟行重估；--force 全量重算。",
        epilog="""Examples:
  dragon-quant bs-eval --limit 5
  dragon-quant bs-eval --from 20260601 --to 20261102
  dragon-quant bs-eval --force
  dragon-quant bs-eval --json
""",
    )
    bs_p.add_argument("--from", dest="date_from", default=None,
                      help="入选日起始 (YYYYMMDD / YYYY-MM-DD)；不截断回放行情")
    bs_p.add_argument("--to", dest="date_to", default=None,
                      help="入选日结束 (YYYYMMDD / YYYY-MM-DD)")
    bs_p.add_argument("--limit", type=int, default=None,
                      help="增量选行后只处理最久未尝试的 N 行（canary）")
    bs_p.add_argument("--force", action="store_true",
                      help="忽略终态与 content_hash，区间内全量重算")
    bs_p.add_argument("--source", default="v2", choices=["v2"],
                      help="固定 v2（v1 已废弃，bs 结果只基于 dragons_v2）")
    bs_p.add_argument("--json", dest="json", action="store_true",
                      help="输出机器可读汇总（不输出逐行）")

    # vpa 子命令
    vpa_p = sub.add_parser(
        "vpa",
        help="个股量价分析",
        usage="dragon-quant vpa --code CODE [options]",
        description="执行独立的个股量价健康度分析。",
        epilog="""Examples:
  dragon-quant vpa --code 600519
  dragon-quant vpa --code 600519 --source tdx --days 60
  dragon-quant vpa --code 600519 --no-save
""",
    )
    vpa_p.add_argument("--code", required=True, help="股票代码，如 600519")
    vpa_p.add_argument("--source", default="tdx", choices=["tdx", "tencent"],
                       help="数据源 (默认 tdx，无 Cookie)")
    vpa_p.add_argument("--days", type=int, default=60, help="拉取日K线根数 (默认60)")
    vpa_p.add_argument("--no-save", action="store_true", help="不写入数据库")

    # storage 子命令
    st_p = sub.add_parser(
        "storage",
        help="持久化数据管理",
        usage="dragon-quant storage <action> [action-options]",
        description="查看磁盘占用或清理本地缓存、结果和日志。",
        epilog="""Examples:
  dragon-quant storage status
  dragon-quant storage size
  dragon-quant storage clear --cache --days 7
  dragon-quant storage clear --all
""",
    )
    st_subs = st_p.add_subparsers(dest="storage_action")
    st_subs.title = "Actions"  # type: ignore[assignment]
    st_subs.metavar = "<action>"

    st_subs.add_parser("status", help="查看存储状态", usage="dragon-quant storage status")
    st_subs.add_parser("size", help="查看磁盘占用", usage="dragon-quant storage size")

    clear_p = st_subs.add_parser("clear", help="清理数据",
                                 usage="dragon-quant storage clear [options]")
    clear_p.add_argument("--all", action="store_true",
                         help="清理全部(cache+results+logs)；数据库文件不清理")
    clear_p.add_argument("--cache", action="store_true", help="清理缓存")
    clear_p.add_argument("--results", action="store_true", help="清理结果")
    clear_p.add_argument("--logs", action="store_true", help="清理日志")
    clear_p.add_argument("--days", type=int, default=None, help="保留最近N天")

    # dashboard 子命令（本地 Web 仪表盘：龙头 / 扫描 / 因子 / 复盘 / 账户）
    dashboard_p = sub.add_parser(
        "dashboard",
        help="启动本地 Web 仪表盘（龙头/扫描/因子/复盘/账户）",
        usage=("dragon-quant dashboard [--port PORT] [--no-browser] [--yes] "
               "[--workspace-writes] [--no-workspace-writes] "
               "[--bs-autogen] [--no-bs-autogen]"),
        description="启动 127.0.0.1 上的可视化面板。首次使用时若未安装可选依赖 [web]，"
                    "会询问是否自动安装 fastapi/uvicorn；--yes 跳过询问。"
                    "启动本身不回测、不写业务记录；本机默认允许用户显式选择/执行 "
                    "workspace 用户策略（--no-workspace-writes 或 "
                    "DQ_DASHBOARD_WORKSPACE_WRITES=0 可关闭）；BS 派生数据默认不自动生成。",
        epilog="""Examples:
  dragon-quant dashboard
  dragon-quant dashboard --port 9000 --no-browser
  dragon-quant dashboard --yes
""",
    )
    dashboard_p.add_argument("--port", type=int, default=None,
                             help="监听端口 (默认 8765；被占用时自动改用系统分配端口)")
    dashboard_p.add_argument("--no-browser", action="store_true",
                             help="不自动打开浏览器")
    dashboard_p.add_argument("--yes", action="store_true",
                             help="[web] 未安装时直接安装，不再询问（等同 DQ_WEB_AUTO_INSTALL=1）")
    dashboard_p.add_argument("--workspace-writes", dest="workspace_writes", action="store_true",
                             help="兼容开关：本机 dashboard 默认已允许选择/执行用户策略")
    dashboard_p.add_argument("--no-workspace-writes", dest="no_workspace_writes", action="store_true",
                             help="显式关闭 Web 用户策略选择/执行（优先于 --workspace-writes / 环境变量）")
    dashboard_p.add_argument("--bs-autogen", action="store_true",
                             help="显式启用启动时后台增量生成 BS 派生数据"
                                  "（默认关闭；也可用 DQ_BS_AUTOGEN=1）")
    dashboard_p.add_argument("--no-bs-autogen", action="store_true",
                             help="关闭后台生成（兼容旧开关；优先级高于 DQ_BS_AUTOGEN=1）")

    # research 子命令（本地只读研究 Facade：数据集发现 / 查询 / 质量 / 账户 / 实验）
    research_p = sub.add_parser(
        "research",
        help="本地只读研究：数据集、查询、扫描质量、账户读回与对照实验",
        usage="dragon-quant research <action> [action-options]",
        description="研究 facade。除 experiments run 外全部只读、离线、固定 v2；"
                    "JSON 输出统一 research_v1 envelope，诊断走 stderr。",
        epilog="""Examples:
  dragon-quant research datasets
  dragon-quant research schema --dataset scan_candidates
  dragon-quant research query --dataset dragons --from 20260101 --to 20260131 --limit 20
  dragon-quant research scan-quality --from 20260101 --to 20260131
  dragon-quant research account --run-id 3 --view summary
  dragon-quant research experiments list --run-id 3
""",
    )
    research_subs = research_p.add_subparsers(dest="research_action")
    research_subs.title = "Actions"  # type: ignore[assignment]
    research_subs.metavar = "<action>"

    research_datasets = research_subs.add_parser(
        "datasets", help="数据集描述、字段契约版本、过滤器与可用性",
        usage="dragon-quant research datasets [--json]")
    research_datasets.add_argument("--json", dest="json", action="store_true",
                                   help="输出完整 JSON")

    research_schema = research_subs.add_parser(
        "schema", help="某数据集的字段、单位、过滤/排序与来源",
        usage="dragon-quant research schema --dataset NAME [--json]")
    research_schema.add_argument("--dataset", required=True, help="数据集名")
    research_schema.add_argument("--json", dest="json", action="store_true")

    research_query = research_subs.add_parser(
        "query", help="按注册表过滤器分页查询已存数据",
        usage="dragon-quant research query --dataset NAME [filters] [--fields] "
              "[--limit] [--cursor] [--json]")
    research_query.add_argument("--dataset", required=True, help="数据集名")
    research_query.add_argument("--from", dest="from_date", default=None,
                                help="起始日期（YYYYMMDD / YYYY-MM-DD）")
    research_query.add_argument("--to", dest="to_date", default=None,
                                help="结束日期")
    research_query.add_argument("--code", default=None, help="6 位股票代码")
    research_query.add_argument("--scan-id", dest="scan_id", default=None,
                                help="扫描 run 标识")
    research_query.add_argument("--run-id", dest="run_id", default=None,
                                help="账户回测批次 id")
    research_query.add_argument("--fields", default=None,
                                help="逗号分隔字段；大 payload 需显式选择")
    research_query.add_argument("--limit", type=int, default=100,
                                help="每页条数（默认100，上限1000）")
    research_query.add_argument("--cursor", default=None, help="上一页 next_cursor")
    research_query.add_argument("--json", dest="json", action="store_true")

    research_quality = research_subs.add_parser(
        "scan-quality", help="扫描原始候选质量（复用 Web 同一算法）",
        usage="dragon-quant research scan-quality --from D --to D [--json]")
    research_quality.add_argument("--from", dest="from_date", required=True)
    research_quality.add_argument("--to", dest="to_date", required=True)
    research_quality.add_argument("--include-samples", dest="include_samples",
                                  action="store_true",
                                  help="附样本账本（默认不含）；配合分页参数")
    research_quality.add_argument("--sample-limit", dest="sample_limit",
                                  type=int, default=100,
                                  help="样本账本每页条数（默认100，上限1000）")
    research_quality.add_argument("--sample-cursor", dest="sample_cursor",
                                  default=None, help="样本账本上一页游标")
    research_quality.add_argument("--json", dest="json", action="store_true")

    research_selection = research_subs.add_parser(
        "selection",
        help="最终入榜周/月趋势与汇总（只读；状态筛选不裁剪趋势）",
        usage=("dragon-quant research selection --from D --to D "
               "[--caliber strict|loose] [filters] [--json]"))
    research_selection.add_argument("--from", dest="from_date", required=True)
    research_selection.add_argument("--to", dest="to_date", required=True)
    research_selection.add_argument("--caliber", default="strict",
                                    choices=("strict", "loose"))
    research_selection.add_argument("--code", default=None,
                                    help="股票代码包含匹配（与页面筛选同口径）")
    research_selection.add_argument("--name", default=None,
                                    help="股票名称包含匹配")
    research_selection.add_argument("--score-min", dest="score_min", default=None)
    research_selection.add_argument("--score-max", dest="score_max", default=None)
    research_selection.add_argument("--return-min", dest="return_min", default=None)
    research_selection.add_argument("--return-max", dest="return_max", default=None)
    research_selection.add_argument("--drawdown-min", dest="drawdown_min", default=None)
    research_selection.add_argument("--drawdown-max", dest="drawdown_max", default=None)
    research_selection.add_argument("--version-min", dest="version_min", default=None)
    research_selection.add_argument("--version-max", dest="version_max", default=None)
    research_selection.add_argument("--json", dest="json", action="store_true")

    research_account = research_subs.add_parser(
        "account", help="账户结果读回（不触发回测）",
        usage=("dragon-quant research account --run-id N "
               "[--view summary|analysis|snapshots|trades|positions|events] "
               "[--compare-run-id M] [--benchmark-source local|tdx] [--json]"))
    research_account.add_argument("--run-id", dest="run_id", type=int, required=True)
    research_account.add_argument(
        "--view", default="summary",
        choices=("summary", "analysis", "snapshots", "trades", "positions",
                 "events"))
    research_account.add_argument("--compare-run-id", dest="compare_run_id",
                                  type=int, default=None)
    research_account.add_argument("--benchmark-source", dest="benchmark_source",
                                  choices=("local", "tdx"), default="local")
    research_account.add_argument("--limit", type=int, default=100)
    research_account.add_argument("--cursor", default=None)
    research_account.add_argument("--json", dest="json", action="store_true")

    research_signals = research_subs.add_parser(
        "signals", help="买卖信号历史（不运行 buy/sell）",
        usage="dragon-quant research signals [filters] [--json]")
    research_signals.add_argument("--from", dest="from_date", default=None)
    research_signals.add_argument("--to", dest="to_date", default=None)
    research_signals.add_argument("--code", default=None)
    research_signals.add_argument("--status", default="all",
                                  choices=("open", "closed", "all"))
    research_signals.add_argument("--limit", type=int, default=100)
    research_signals.add_argument("--cursor", default=None)
    research_signals.add_argument("--json", dest="json", action="store_true")

    research_snapshots = research_subs.add_parser(
        "snapshots", help="已存 prep / auction 快照（不采集、不重算）",
        usage="dragon-quant research snapshots --kind {prep,auction} [filters] [--json]")
    research_snapshots.add_argument("--kind", required=True,
                                    choices=("prep", "auction"))
    research_snapshots.add_argument("--date", default=None, help="单日")
    research_snapshots.add_argument("--from", dest="from_date", default=None)
    research_snapshots.add_argument("--to", dest="to_date", default=None)
    research_snapshots.add_argument("--code", default=None)
    research_snapshots.add_argument("--limit", type=int, default=100)
    research_snapshots.add_argument("--cursor", default=None)
    research_snapshots.add_argument("--json", dest="json", action="store_true")

    research_strategy = research_subs.add_parser(
        "strategy", help="当前运行时规则元信息或账户批次冻结参数",
        usage="dragon-quant research strategy --kind {scan,account} [--run-id N] [--json]")
    research_strategy.add_argument("--kind", required=True,
                                   choices=("scan", "account"))
    research_strategy.add_argument("--run-id", dest="run_id", default=None)
    research_strategy.add_argument("--json", dest="json", action="store_true")

    research_exp = research_subs.add_parser(
        "experiments", help="账户对照实验：list/show 只读，run 需 --confirm",
        usage="dragon-quant research experiments <list|show|run> [options]")
    exp_subs = research_exp.add_subparsers(dest="experiments_action")
    exp_subs.title = "Actions"  # type: ignore[assignment]
    exp_subs.metavar = "<action>"

    exp_list = exp_subs.add_parser(
        "list", help="列出某 run 的已存实验报告（只读）",
        usage="dragon-quant research experiments list --run-id N [--limit N] [--json]")
    exp_list.add_argument("--run-id", dest="run_id", type=int, required=True)
    exp_list.add_argument("--limit", type=int, default=100)
    exp_list.add_argument("--cursor", default=None,
                          help="上一页 next_cursor")
    exp_list.add_argument("--json", dest="json", action="store_true")

    exp_show = exp_subs.add_parser(
        "show", help="读取单个实验报告（只读）",
        usage="dragon-quant research experiments show --experiment-id N "
              "[--run-id N] [--json]")
    exp_show.add_argument("--experiment-id", dest="experiment_id", type=int,
                          required=True)
    exp_show.add_argument("--run-id", dest="run_id", type=int, default=None)
    exp_show.add_argument("--json", dest="json", action="store_true")

    exp_run = exp_subs.add_parser(
        "run", help="运行对照实验（写动作，必须 --confirm）",
        usage="dragon-quant research experiments run --run-id N --confirm "
              "[--sell-rule NAME] [--json]")
    exp_run.add_argument("--run-id", dest="run_id", type=int, required=True)
    exp_run.add_argument("--confirm", action="store_true",
                         help="显式确认消耗本地算力并写入实验报告")
    exp_run.add_argument("--sell-rule", dest="sell_rule", action="append",
                         default=None, help="消融的卖出规则名（可重复）")
    exp_run.add_argument("--strategy-param", dest="strategy_param", action="append",
                         default=None,
                         help="用户策略参数变体 k=v（可重复；需基准 run 有 strategy_ref）")
    exp_run.add_argument("--json", dest="json", action="store_true")

    # workspace 子命令：初始化 / 检查用户策略工作区
    ws_p = sub.add_parser(
        "workspace",
        help="用户策略工作区：初始化 / 检查",
        usage="dragon-quant workspace {init PATH | check} [options]",
        description="初始化独立于 site-packages 的 workspace，或在显式验证路径检查配置与策略。",
        epilog="""Examples:
  dragon-quant workspace init /path/to/my-workspace
  dragon-quant workspace check --workspace /path/to/my-workspace
""",
    )
    ws_subs = ws_p.add_subparsers(dest="workspace_action", metavar="<action>")
    ws_init = ws_subs.add_parser("init", help="初始化 workspace（不覆盖已有文件）",
                                 usage="dragon-quant workspace init PATH")
    ws_init.add_argument("path", help="workspace 目录")
    ws_init.add_argument("--json", dest="json", action="store_true", help="输出 JSON")
    ws_check = ws_subs.add_parser("check", help="检查 workspace 配置与策略",
                                  usage="dragon-quant workspace check [--workspace PATH] [--json]")
    ws_check.add_argument("--workspace", default=None, help="workspace 路径")
    ws_check.add_argument("--json", dest="json", action="store_true", help="输出 JSON")

    # strategy 子命令：策略清单 / 当前选择 / 持久切换 / 校验
    stg_p = sub.add_parser(
        "strategy",
        help="内建与用户策略：list / current / use / validate",
        usage="dragon-quant strategy {list,current,use,validate} [options]",
        description="列出内建与 workspace 用户策略、查看/持久切换当前选择、校验策略。",
        epilog="""Examples:
  dragon-quant strategy list --workspace /path/to/my-workspace --json
  dragon-quant strategy current
  dragon-quant strategy use user:example_momentum --workspace /path/to/my-workspace
  dragon-quant strategy validate user:example_momentum
""",
    )
    stg_subs = stg_p.add_subparsers(dest="strategy_action", metavar="<action>")
    stg_list = stg_subs.add_parser("list", help="列出策略（只读 descriptor）",
                                   usage="dragon-quant strategy list [--workspace PATH] [--json]")
    stg_current = stg_subs.add_parser("current", help="查看当前保存选择",
                                      usage="dragon-quant strategy current [--workspace PATH] [--json]")
    stg_use = stg_subs.add_parser("use", help="持久切换当前策略",
                                  usage="dragon-quant strategy use ID [--workspace PATH] [--json]")
    stg_use.add_argument("strategy_id", help="策略 ID")
    stg_validate = stg_subs.add_parser("validate", help="校验单个策略",
                                       usage="dragon-quant strategy validate ID [--workspace PATH] [--json]")
    stg_validate.add_argument("strategy_id", help="策略 ID")
    for stg in (stg_list, stg_current, stg_use, stg_validate):
        stg.add_argument("--workspace", default=None, help="workspace 路径")
        stg.add_argument("--json", dest="json", action="store_true", help="输出 JSON")

    argv = sys.argv[1:]
    if argv and argv[0] == "scan_v2":
        argv[0] = "scan"
    args = parser.parse_args(argv)

    # tmdx 缺失时提示补装（-h/--help/-v/--version 在 parse_args 内已 exit，不会到达这里）
    warn_if_unavailable()

    # 惰性命令注册表分发：所有命令按需加载 `handle(args, services)`；
    # 无法识别的命令（含无参数）打印帮助。
    if not commands.dispatch(args.command, args):
        parser.print_help()


if __name__ == "__main__":
    main()

