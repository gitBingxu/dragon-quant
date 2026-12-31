import { useEffect, useMemo, useState } from "react";
import type {
  AccountLedgerRow,
  AccountPosition,
  AccountPositionStats,
  AccountTrade,
} from "../../api/account";
import { Badge } from "../../components/Badge";
import { DataTable, type Column } from "../../components/DataTable";
import { EmptyState } from "../../components/EmptyState";
import { fmtMoney, fmtPct, pnlClass } from "../../lib/format";
import {
  BUY_REASON_LABELS,
  SELL_REASON_LABELS,
  type ContributionHighlights,
  type DiagnosticGroupRow,
  type DrawdownEpisode,
  type GroupDimension,
  type GroupDrilldown,
  type MonthlyReturnRow,
} from "../../lib/accountCompute";

const DIMENSIONS: Array<{
  key: "buy" | "sell" | "hold" | "stock";
  label: string;
}> = [
  { key: "buy", label: "按买点" },
  { key: "sell", label: "按卖点" },
  { key: "hold", label: "按持仓天数" },
  { key: "stock", label: "按个股" },
];

export function DrawdownPanel({
  episode,
  onViewRange,
}: {
  episode: DrawdownEpisode;
  onViewRange: (dateFrom: string, dateTo: string, source: string) => void;
}) {
  const rangeAvailable = Boolean(episode.peakDate && episode.troughDate);
  return (
    <section className="panel" aria-label="最大回撤区间">
      <header className="panel-head flex-wrap">
        <div className="min-w-0">
          <h3 className="panel-title">最大回撤区间</h3>
          <p className="panel-desc">
            高点 → 谷底 → 首次恢复前高；未恢复时显示截至期末。
          </p>
        </div>
        <span className={`num text-title font-semibold ${pnlClass(episode.amountPct)}`}>
          {fmtPct(episode.amountPct)}
        </span>
      </header>
      <div className="panel-body grid gap-2.5">
        {!episode.hasData ? (
          <p className="text-body text-ink-3">暂无快照，无法计算回撤区间。</p>
        ) : !episode.hasDrawdown ? (
          <div className="grid gap-1.5" data-no-drawdown="true">
            <p className="text-body text-ink">
              本段无回撤：权益未跌破前期高点，不虚构峰谷/修复事件。
            </p>
            <div className="text-caption text-ink-3">
              {episode.peakDate ? (
                <span className="num">观察起点 {episode.peakDate}</span>
              ) : null}
              {episode.endDate ? (
                <span className="num"> · 截至 {episode.endDate}</span>
              ) : null}
            </div>
          </div>
        ) : (
          <>
            <div className="grid grid-cols-3 gap-2 text-caption">
              <div className="min-w-0">
                <div className="text-ink-3">前高</div>
                <div className="num mt-0.5 text-body text-ink">
                  {episode.peakDate ?? (episode.peakDateUnknown ? "未知" : "—")}
                </div>
              </div>
              <div className="min-w-0">
                <div className="text-ink-3">谷底</div>
                <div className="num mt-0.5 text-body text-ink">
                  {episode.troughDate ?? "—"}
                </div>
              </div>
              <div className="min-w-0">
                <div className="text-ink-3">{episode.recovered ? "修复日" : "截至"}</div>
                <div className="num mt-0.5 text-body text-ink">
                  {episode.endDate ?? "—"}
                </div>
              </div>
            </div>
            <div className="flex flex-wrap gap-x-4 gap-y-1 text-caption text-ink-2">
              {episode.peakDateUnknown ? (
                <span className="text-warning">
                  缺区间外前高日期，不猜测日期
                </span>
              ) : null}
              {episode.durationPeakToTroughDays != null ? (
                <span>前高→谷底 {episode.durationPeakToTroughDays} 个交易日</span>
              ) : null}
              {episode.durationToRecoveryDays != null ? (
                <span>
                  {episode.recovered ? "前高→修复" : "前高→期末"}{" "}
                  {episode.durationToRecoveryDays} 个交易日
                </span>
              ) : null}
              <span>{episode.recovered ? "首次修复前高" : "尚未修复"}</span>
            </div>
            <p className="text-caption text-ink-3">
              高点至谷底的交易属于同期记录；未平仓盯市也会影响回撤，不能把卖出金额直接当成区间损失。
            </p>
            {rangeAvailable ? (
              <div>
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={() =>
                    onViewRange(
                      episode.peakDate as string,
                      episode.troughDate as string,
                      "drawdown"
                    )
                  }
                >
                  查看区间原始明细
                </button>
              </div>
            ) : null}
          </>
        )}
      </div>
    </section>
  );
}

export function MonthlyReturnsPanel({
  rows,
  onSelectMonth,
}: {
  rows: MonthlyReturnRow[];
  onSelectMonth: (row: MonthlyReturnRow) => void;
}) {
  const maxAbs = Math.max(
    1,
    ...rows.map((row) => Math.abs(row.returnPct ?? 0))
  );
  return (
    <section className="panel" aria-label="月度收益">
      <header className="panel-head flex-wrap">
        <div className="min-w-0">
          <h3 className="panel-title">月度收益</h3>
          <p className="panel-desc">
            首月用已知期初权益，其后按上月末至当月末；边界月份标实际范围。
          </p>
        </div>
      </header>
      <div className="panel-body">
        {rows.length === 0 ? (
          <p className="text-body text-ink-3">暂无月度快照。</p>
        ) : (
          <div className="grid gap-1.5">
            {rows.map((row) => {
              const value = row.returnPct;
              const width =
                value == null ? 0 : Math.max(4, (Math.abs(value) / maxAbs) * 50);
              const positive = (value ?? 0) >= 0;
              return (
                <button
                  key={row.month}
                  type="button"
                  className="bar-row"
                  onClick={() => onSelectMonth(row)}
                  aria-label={`${row.month} 收益 ${fmtPct(value)}，实际区间 ${row.from} 至 ${row.to}`}
                >
                  <span className="bar-label bar-label-stack">
                    <span className="block">{row.month}</span>
                    <span className="block text-caption text-ink-3">
                      {row.from.slice(5)} ~ {row.to.slice(5)}
                    </span>
                  </span>
                  <span className="bar-track" aria-hidden="true">
                    <span className="bar-zero" />
                    {value != null ? (
                      <span
                        className={`bar-fill ${positive ? "bar-up" : "bar-down"}`}
                        style={{
                          width: `${width}%`,
                          left: positive ? "50%" : `${50 - width}%`,
                        }}
                      />
                    ) : null}
                  </span>
                  <span className={`num bar-value ${pnlClass(value)}`}>
                    {fmtPct(value)}
                  </span>
                </button>
              );
            })}
          </div>
        )}
      </div>
    </section>
  );
}

export function ContributionSidePanel({
  highlights,
  fees,
  onOpenDiagnosis,
}: {
  highlights: ContributionHighlights;
  fees: number | null;
  onOpenDiagnosis: () => void;
}) {
  return (
    <section className="panel" aria-label="贡献与样本">
      <header className="panel-head flex-wrap">
        <div className="min-w-0">
          <h3 className="panel-title">贡献集中度与样本</h3>
          <p className="panel-desc">{highlights.note}</p>
        </div>
      </header>
      <div className="panel-body grid gap-2">
        {highlights.precision === "unavailable" || highlights.precision === "unknown" ? (
          <p className="text-body text-ink-3">{highlights.note}</p>
        ) : (
          <>
            {highlights.topPositive ? (
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <span className="min-w-0 truncate text-body text-ink-2">
                  最大正贡献：{highlights.topPositive.label}
                </span>
                <span className={`num text-body ${pnlClass(highlights.topPositive.periodPnl)}`}>
                  {fmtMoney(highlights.topPositive.periodPnl)}
                </span>
              </div>
            ) : null}
            {highlights.topNegative ? (
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <span className="min-w-0 truncate text-body text-ink-2">
                  最大负贡献：{highlights.topNegative.label}
                </span>
                <span className={`num text-body ${pnlClass(highlights.topNegative.periodPnl)}`}>
                  {fmtMoney(highlights.topNegative.periodPnl)}
                </span>
              </div>
            ) : null}
            {highlights.concentrationPct != null &&
            highlights.concentrationLabel ? (
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <span className="text-body text-ink-2">
                  正贡献集中度：{highlights.concentrationLabel}
                </span>
                <span className="num text-body text-ink">
                  {highlights.concentrationPct.toFixed(1)}%
                </span>
              </div>
            ) : null}
            {highlights.precision === "precise" && !highlights.reconcilable ? (
              <p className="text-caption text-warning">
                对账不通过或期间归因不完整，不输出精确归因排名。
              </p>
            ) : null}
          </>
        )}
        {fees != null ? (
          <div className="text-caption text-ink-3">
            费用合计 <span className="num">{fmtMoney(fees)}</span>
            {" · "}口径 {highlights.precision === "precise" ? "精确" : "近似/未知"}
          </div>
        ) : null}
        <div>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={onOpenDiagnosis}
          >
            查看盈亏诊断与原始持仓
          </button>
        </div>
      </div>
    </section>
  );
}

export function ContributionTable({
  stats,
  ledgerRows,
  highlights,
}: {
  stats: AccountPositionStats | null;
  ledgerRows?: AccountLedgerRow[] | null;
  highlights: ContributionHighlights;
}) {
  const [selectedReason, setSelectedReason] = useState<string | null>(null);
  useEffect(() => {
    setSelectedReason(null);
  }, [stats]);
  if (!stats) {
    return (
      <p className="text-body text-ink-3">本段归因统计暂不可用。</p>
    );
  }
  const rows = stats.rows || [];
  const availableLedger = Array.isArray(ledgerRows) ? ledgerRows : null;
  const filteredLedger =
    availableLedger == null
      ? null
      : selectedReason == null
        ? []
        : selectedReason === "__all__"
          ? availableLedger
          : availableLedger.filter(
              (row) => row.entry_reason_code === selectedReason
            );
  const selectedLabel =
    selectedReason === "__all__"
      ? "全部买入批次"
      : rows.find((row) => row.reason_code === selectedReason)?.label ??
        selectedReason ??
        "";
  return (
    <div className="grid gap-2">
      <div className="flex flex-wrap items-center gap-2 text-body text-ink-2">
        <Badge tone={highlights.precision === "precise" ? "normal" : "warning"}>
          {highlights.precision === "precise"
            ? "精确（期初盯市）"
            : highlights.precision === "approximate"
              ? "旧数据近似"
              : stats.contribution_basis === "not_provided"
                ? "未提供口径"
                : "未知/不可精确归因"}
        </Badge>
        <span>{highlights.note}</span>
        {stats.reconciliation?.diff != null ? (
          <span className="num text-caption text-ink-3">
            权益对账差 {stats.reconciliation.diff.toFixed(2)}
          </span>
        ) : null}
        {stats.unknown_rows ? (
          <span className="text-caption text-warning">
            未知 {stats.unknown_rows} 行
          </span>
        ) : null}
      </div>
      <div className="dt-wrap rounded-lg border border-hairline">
        <table className="dt compact" style={{ minWidth: 520 }}>
          <thead>
            <tr>
              <th>买点</th>
              <th className="text-right">笔数</th>
              <th className="text-right">账本本段盈亏</th>
              <th className="text-right">累计贡献</th>
              <th>说明</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const active = selectedReason === row.reason_code;
              return (
                <tr
                  key={row.reason_code}
                  data-clickable="true"
                  data-active={active ? "true" : undefined}
                  style={active ? { background: "var(--color-brand-soft)" } : undefined}
                  onClick={() =>
                    setSelectedReason(active ? null : row.reason_code)
                  }
                >
                  <td>{row.label}</td>
                  <td className="num text-right">{row.trades}</td>
                  <td className={`num text-right ${pnlClass(row.period_pnl ?? null)}`}>
                    {fmtMoney(row.period_pnl ?? null)}
                  </td>
                  <td className={`num text-right ${pnlClass(row.contribution)}`}>
                    {fmtPct(row.contribution)}
                  </td>
                  <td className="text-caption text-ink-3">
                    {row.has_open ? "含未平仓盯市" : ""}
                    {row.trades > 0 && row.trades < 5 ? " · 小样本" : ""}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="flex flex-wrap items-center gap-2 text-caption text-ink-3">
        <span>点击买点行下钻原始本段账本（含继承仓 / 未平仓 / 跨段）</span>
        {availableLedger && availableLedger.length > 0 ? (
          <button
            type="button"
            className="btn btn-subtle btn-sm"
            data-testid="show-all-ledger"
            onClick={() =>
              setSelectedReason((prev) => (prev === "__all__" ? null : "__all__"))
            }
          >
            查看全部原始本段账本（{availableLedger.length}）
          </button>
        ) : (
          <span>旧批次未提供原始本段账本明细</span>
        )}
      </div>
      {selectedReason && filteredLedger ? (
        <div className="grid gap-1" data-testid="ledger-drilldown">
          <div className="text-caption font-semibold text-ink-3">
            原始本段账本 · {selectedLabel}（{filteredLedger.length} 笔，含继承仓与未平仓盯市；不混用已实现生命周期金额）
          </div>
          <div className="overflow-hidden rounded-lg border border-hairline">
            <div className="dt-wrap">
              <table className="dt compact" style={{ minWidth: 980 }}>
                <thead>
                  <tr>
                    <th>股票</th>
                    <th>买入日</th>
                    <th className="text-right">期初数量 / 价值</th>
                    <th className="text-right">本段买入成本</th>
                    <th className="text-right">卖出数量 / 净额</th>
                    <th className="text-right">期末数量 / 价值</th>
                    <th className="text-right">本段盈亏</th>
                    <th>类型 / 状态</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredLedger.map((row, index) => (
                    <tr key={`${row.code}-${row.entry_date}-${index}`}>
                      <td className="num">{row.code}</td>
                      <td className="num">{row.entry_date ?? "—"}</td>
                      <td className="num text-right">
                        {row.start_qty} / {fmtMoney(row.start_value)}
                      </td>
                      <td className="num text-right">{fmtMoney(row.buy_cost)}</td>
                      <td className="num text-right">
                        {row.sell_qty} / {fmtMoney(row.sell_net)}
                      </td>
                      <td className="num text-right">
                        {row.end_qty} / {fmtMoney(row.end_value)}
                      </td>
                      <td className={`num text-right ${pnlClass(row.period_pnl)}`}>
                        {fmtMoney(row.period_pnl)}
                      </td>
                      <td className="text-caption">
                        <Badge tone={row.inherited ? "brand" : "outline"}>
                          {row.inherited ? "继承仓（跨段）" : "本段新仓"}
                        </Badge>{" "}
                        <Badge tone={row.status === "open" ? "warning" : "neutral"}>
                          {row.status === "open" ? "未平仓" : "已平仓"}
                        </Badge>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}

function rawPositionColumns(): Column<AccountPosition>[] {
  return [
    {
      key: "code",
      header: "股票",
      render: (row) => (
        <span>
          <span className="num text-ink-3">{row.code}</span> {row.name}
        </span>
      ),
    },
    {
      key: "entry",
      header: "买入日",
      render: (row) => <span className="num">{row.entry_date}</span>,
    },
    {
      key: "exit",
      header: "卖出日",
      render: (row) => <span className="num">{row.exit_date}</span>,
    },
    {
      key: "buy",
      header: "买点",
      render: (row) => (
        <span>{BUY_REASON_LABELS[row.entry_reason_code] ?? row.entry_reason_code}</span>
      ),
    },
    {
      key: "sell",
      header: "卖点",
      render: (row) => (
        <span>{SELL_REASON_LABELS[row.exit_reason_code] ?? row.exit_reason_code}</span>
      ),
    },
    {
      key: "days",
      header: "持有",
      align: "right",
      render: (row) => <span className="num">{row.hold_days}</span>,
    },
    {
      key: "ret",
      header: "已实现收益",
      align: "right",
      render: (row) => (
        <span className={`num ${pnlClass(row.realized_return)}`}>
          {fmtPct(row.realized_return)}
        </span>
      ),
    },
    {
      key: "pnl",
      header: "已实现盈亏",
      align: "right",
      render: (row) => (
        <span className={`num ${pnlClass(row.realized_pnl ?? null)}`}>
          {fmtMoney(row.realized_pnl ?? null)}
        </span>
      ),
    },
    {
      key: "period",
      header: "本段账本",
      align: "right",
      render: (row) => (
        <span className={`num ${pnlClass(row.period_pnl ?? null)}`}>
          {fmtMoney(row.period_pnl ?? null)}
        </span>
      ),
    },
  ];
}

function rawTradeColumns(): Column<AccountTrade>[] {
  return [
    {
      key: "date",
      header: "日期",
      render: (row) => <span className="num">{row.trade_date}</span>,
    },
    {
      key: "side",
      header: "方向",
      render: (row) => (
        <Badge tone={row.side === "BUY" ? "up" : "down"}>
          {row.side === "BUY" ? "买入" : "卖出"}
        </Badge>
      ),
    },
    {
      key: "code",
      header: "股票",
      render: (row) => (
        <span>
          <span className="num text-ink-3">{row.code}</span> {row.name}
        </span>
      ),
    },
    {
      key: "price",
      header: "价格",
      align: "right",
      render: (row) => <span className="num">{row.price.toFixed(2)}</span>,
    },
    {
      key: "qty",
      header: "数量",
      align: "right",
      render: (row) => <span className="num">{row.qty}</span>,
    },
    {
      key: "amount",
      header: "金额",
      align: "right",
      render: (row) => <span className="num">{fmtMoney(row.amount)}</span>,
    },
    {
      key: "fee",
      header: "费用",
      align: "right",
      render: (row) => <span className="num">{fmtMoney(row.fee)}</span>,
    },
    {
      key: "pnl",
      header: "本笔收益",
      align: "right",
      render: (row) => (
        <span className={`num ${pnlClass(row.realized_pnl)}`}>
          {fmtMoney(row.realized_pnl)}
        </span>
      ),
    },
    {
      key: "reason",
      header: "逻辑",
      render: (row) => (
        <span className="block max-w-[280px] truncate" title={row.reason_text || row.reason_code}>
          {row.reason_text || row.reason_code}
        </span>
      ),
    },
  ];
}

export function AccountDiagnosis({
  positions,
  trades,
  stats,
  ledgerRows,
  highlights,
  episode,
  monthly,
  groupsByDimension,
  groupDrilldowns,
  topNegativeGroup,
  onSelectMonth,
  onViewRange,
}: {
  positions: AccountPosition[];
  trades: AccountTrade[];
  stats: AccountPositionStats | null;
  ledgerRows?: AccountLedgerRow[] | null;
  highlights: ContributionHighlights;
  episode: DrawdownEpisode;
  monthly: MonthlyReturnRow[];
  groupsByDimension: Record<GroupDimension, DiagnosticGroupRow[]>;
  groupDrilldowns: Record<string, GroupDrilldown>;
  topNegativeGroup: DiagnosticGroupRow | null;
  onSelectMonth: (row: MonthlyReturnRow) => void;
  onViewRange: (dateFrom: string, dateTo: string, source: string) => void;
}) {
  const [dimension, setDimension] = useState<GroupDimension>("buy");
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const groups = groupsByDimension[dimension] ?? [];
  useEffect(() => {
    setSelectedKey(null);
  }, [dimension]);

  const selected = groups.find((row) => row.key === selectedKey) ?? null;
  const selectedDrilldown =
    selected ? groupDrilldowns[`${dimension}:${selected.key}`] ?? null : null;
  const rawPositions = useMemo(() => {
    if (!selectedDrilldown) return [];
    return selectedDrilldown.positionIndexes
      .map((index) => positions[index])
      .filter((row): row is AccountPosition => Boolean(row));
  }, [selectedDrilldown, positions]);
  const rawTrades = useMemo(() => {
    const match = selectedDrilldown?.match;
    return {
      ambiguous: Boolean(match?.ambiguous),
      reason: match?.reason ?? null,
      trades: (match?.tradeIndexes ?? [])
        .map((index) => trades[index])
        .filter((row): row is AccountTrade => Boolean(row)),
    };
  }, [selectedDrilldown, trades]);
  const positionColumns = useMemo(rawPositionColumns, []);
  const tradeColumns = useMemo(rawTradeColumns, []);
  const topNegative = topNegativeGroup;

  return (
    <div className="grid gap-3">
      <div className="grid gap-3 lg:grid-cols-3">
        <DrawdownPanel episode={episode} onViewRange={onViewRange} />
        <MonthlyReturnsPanel rows={monthly} onSelectMonth={onSelectMonth} />
        <section className="panel" aria-label="本段归因口径">
          <header className="panel-head">
            <h3 className="panel-title">本段贡献与对账</h3>
          </header>
          <div className="panel-body">
            <ContributionTable
              stats={stats}
              ledgerRows={ledgerRows}
              highlights={highlights}
            />
          </div>
        </section>
      </div>

      <section className="panel" aria-label="分组盈亏诊断">
        <header className="panel-head flex-wrap">
          <div className="min-w-0">
            <h2 className="panel-title">分组盈亏诊断</h2>
            <p className="panel-desc">
              卖点与持有天数组使用已平仓持仓的整笔已实现盈亏和收益率；
              与本段账本贡献口径不同，不混算。点击分组直接展开对应原始持仓批次与交割记录。
            </p>
          </div>
          <div className="seg" role="group" aria-label="分组维度">
            {DIMENSIONS.map((item) => (
              <button
                key={item.key}
                type="button"
                className="seg-item"
                data-active={dimension === item.key}
                aria-pressed={dimension === item.key}
                onClick={() => setDimension(item.key)}
              >
                {item.label}
              </button>
            ))}
          </div>
        </header>
        <div className="panel-body grid gap-3">
          {topNegative ? (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2 text-body text-warning">
              <span>
                亏损组优先复查：{topNegative.label}，{topNegative.count} 笔，净额{" "}
                <span className="num">{fmtMoney(topNegative.netPnlAmount)}</span>
              </span>
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                onClick={() => {
                  setDimension("buy");
                  setSelectedKey(topNegative.key);
                }}
              >
                查看该组原始记录
              </button>
            </div>
          ) : null}

          {groups.length === 0 ? (
            <EmptyState
              title="暂无已平仓持仓"
              description="完成至少一笔平仓后展示按买点、卖点、持有天数与个股的分组。"
            />
          ) : (
            <div className="dt-wrap rounded-lg border border-hairline">
              <table className="dt" style={{ minWidth: 900 }}>
                <thead>
                  <tr>
                    <th>分组</th>
                    <th className="text-right">样本笔数</th>
                    <th className="text-right">胜率</th>
                    <th className="text-right">平均收益</th>
                    <th className="text-right">净额</th>
                    <th className="text-right">平均每笔金额</th>
                    <th className="text-right">金额覆盖</th>
                    <th className="text-right">盈亏比</th>
                    <th>标记</th>
                  </tr>
                </thead>
                <tbody>
                  {groups.map((row) => {
                    const active = row.key === selectedKey;
                    return (
                      <tr
                        key={row.key}
                        data-clickable="true"
                        style={active ? { background: "var(--color-brand-soft)" } : undefined}
                        onClick={() => setSelectedKey(active ? null : row.key)}
                      >
                        <td>
                          <button
                            type="button"
                            className="border-0 bg-transparent p-0 text-left text-body font-medium text-ink hover:underline"
                            onClick={(event) => {
                              event.stopPropagation();
                              setSelectedKey(active ? null : row.key);
                            }}
                          >
                            {row.label}
                          </button>
                        </td>
                        <td className="num text-right">{row.count}</td>
                        <td className="num text-right">
                          {row.winRatePct == null ? "—" : `${row.winRatePct.toFixed(1)}%`}
                        </td>
                        <td className={`num text-right ${pnlClass(row.avgReturnPct)}`}>
                          {fmtPct(row.avgReturnPct)}
                        </td>
                        <td className={`num text-right ${pnlClass(row.netPnlAmount)}`}>
                          {fmtMoney(row.netPnlAmount)}
                        </td>
                        <td className={`num text-right ${pnlClass(row.avgPnlAmount)}`}>
                          {fmtMoney(row.avgPnlAmount)}
                        </td>
                        <td className="num text-right">
                          {row.amountKnown}/{row.count}
                          <span className="ml-1 text-caption text-ink-3">
                            {row.amountCoverage === "realized_pnl"
                              ? "已实现"
                              : row.amountCoverage === "partial"
                                ? "部分"
                                : "无金额"}
                          </span>
                        </td>
                        <td className="num text-right">
                          {row.profitLossRatio == null
                            ? "—"
                            : row.profitLossRatio.toFixed(2)}
                        </td>
                        <td>
                          <span className="flex flex-wrap gap-1">
                            {row.flags.map((flag) => (
                              <Badge
                                key={flag}
                                tone={
                                  flag === "小样本"
                                    ? "warning"
                                    : flag === "全亏"
                                      ? "down"
                                      : flag === "全赢"
                                        ? "up"
                                        : "neutral"
                                }
                              >
                                {flag}
                              </Badge>
                            ))}
                          </span>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {selected ? (
            <div className="grid gap-3 rounded-lg border border-hairline bg-raise px-3.5 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="text-body font-semibold text-ink">
                    原始记录：{selected.label}
                  </div>
                  <div className="text-caption text-ink-3">
                    样本 {selected.count} 笔 · 净额 {fmtMoney(selected.netPnlAmount)} ·
                    金额覆盖 {selected.amountKnown}/{selected.count}
                  </div>
                </div>
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    className="btn btn-subtle btn-sm"
                    onClick={() => setSelectedKey(null)}
                  >
                    收起
                  </button>
                </div>
              </div>
              {rawPositions.length > 0 ? (
                <div className="grid gap-1">
                  <div className="text-caption font-semibold text-ink-3">
                    原始持仓批次（{rawPositions.length}）
                  </div>
                  <div className="overflow-hidden rounded-lg border border-hairline">
                    <DataTable
                      columns={positionColumns}
                      rows={rawPositions}
                      rowKey={(row, index) => `${row.code}-${row.entry_date}-${index}`}
                      maxHeight={260}
                      minWidth={960}
                      empty="无原始持仓"
                    />
                  </div>
                </div>
              ) : null}
              {rawTrades.ambiguous ? (
                <p className="rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2 text-caption text-warning">
                  {rawTrades.reason ?? "交割记录无法可靠归属"}；仅展示原始持仓批次，不猜测配对。
                </p>
              ) : null}
              {rawTrades.trades.length > 0 ? (
                <div className="grid gap-1">
                  <div className="text-caption font-semibold text-ink-3">
                    对应原始交割（按持仓期间配对，{rawTrades.trades.length}）
                  </div>
                  <div className="overflow-hidden rounded-lg border border-hairline">
                    <DataTable
                      columns={tradeColumns}
                      rows={rawTrades.trades}
                      rowKey={(row, index) =>
                        `${row.trade_date}-${row.code}-${row.side}-${index}`
                      }
                      maxHeight={240}
                      minWidth={940}
                      empty="无对应交割"
                    />
                  </div>
                </div>
              ) : null}
              {!rawTrades.ambiguous && rawTrades.trades.length === 0 ? (
                <p className="text-caption text-ink-3">
                  所选持仓没有可配对的交割记录；仅展示原始持仓批次。
                </p>
              ) : null}
            </div>
          ) : (
            <p className="text-caption text-ink-3">
              点击分组行（或上方亏损组按钮）最多两次操作即可核对原始持仓批次与交割记录。
            </p>
          )}
        </div>
      </section>
    </div>
  );
}
