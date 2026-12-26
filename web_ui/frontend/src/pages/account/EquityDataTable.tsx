import type { AccountBenchmarkPoint, AccountSnapshot } from "../../api/account";
import { DataTable, type Column } from "../../components/DataTable";
import { fmtMoney, fmtPct, pnlClass } from "../../lib/format";

interface Row {
  snapshot: AccountSnapshot;
  benchmark: AccountBenchmarkPoint | null;
  sameStartAccountPct: number | null;
  relativePct: number | null;
}

function finite(value: unknown): number | null {
  if (value == null || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function fmtSignedPoints(value: number | null): string {
  if (value == null) return "—";
  return `${value >= 0 ? "+" : ""}${value.toFixed(2)}`;
}

const COLUMNS: Column<Row>[] = [
  {
    key: "date",
    header: "交易日",
    render: (row) => <span className="num text-ink">{row.snapshot.trade_date}</span>,
  },
  {
    key: "equity",
    header: "总权益",
    align: "right",
    render: (row) => <span className="num text-ink">{fmtMoney(row.snapshot.total_equity)}</span>,
  },
  {
    key: "daily",
    header: "当日收益",
    align: "right",
    render: (row) => (
      <span className={`num ${pnlClass(row.snapshot.daily_return)}`}>
        {fmtPct(row.snapshot.daily_return)}
      </span>
    ),
  },
  {
    key: "return",
    header: "原批次累计",
    align: "right",
    render: (row) => (
      <span className={`num ${pnlClass(row.snapshot.cumulative_return)}`}>
        {fmtPct(row.snapshot.cumulative_return)}
      </span>
    ),
  },
  {
    key: "same_start",
    header: "同起点账户",
    align: "right",
    render: (row) => (
      <span className={`num ${pnlClass(row.sameStartAccountPct)}`}>
        {fmtPct(row.sameStartAccountPct)}
      </span>
    ),
  },
  {
    key: "benchmark",
    header: "同起点基准",
    align: "right",
    render: (row) => (
      <span className="num text-ink-2">
        {row.benchmark ? fmtPct(row.benchmark.cumulative_return) : "—"}
      </span>
    ),
  },
  {
    key: "diff",
    header: "相对基准（百分点）",
    align: "right",
    render: (row) => (
      <span className={`num ${pnlClass(row.relativePct)}`}>
        {fmtSignedPoints(row.relativePct)}
      </span>
    ),
  },
  {
    key: "drawdown",
    header: "回撤",
    align: "right",
    render: (row) => (
      <span className="num text-down">{fmtPct(row.snapshot.drawdown)}</span>
    ),
  },
];

export function EquityDataTable({
  data,
  benchmark,
}: {
  data: AccountSnapshot[];
  benchmark: AccountBenchmarkPoint[];
}) {
  const byDate = new Map(benchmark.map((point) => [point.trade_date, point]));
  const firstEquity = finite(data[0]?.total_equity);
  const rows: Row[] = data.map((snapshot) => {
    const equity = finite(snapshot.total_equity);
    const benchmarkPoint = byDate.get(snapshot.trade_date) ?? null;
    const sameStartAccountPct =
      firstEquity != null && firstEquity > 0 && equity != null
        ? (equity / firstEquity - 1) * 100
        : null;
    const benchCum = finite(benchmarkPoint?.cumulative_return);
    return {
      snapshot,
      benchmark: benchmarkPoint,
      sameStartAccountPct,
      relativePct:
        sameStartAccountPct != null && benchCum != null
          ? sameStartAccountPct - benchCum
          : null,
    };
  });
  return (
    <div className="mt-3 overflow-hidden rounded-lg border border-hairline">
      <DataTable
        columns={COLUMNS}
        rows={rows}
        rowKey={(row) => row.snapshot.trade_date}
        maxHeight={304}
        minWidth={780}
        empty="暂无快照数据。"
      />
    </div>
  );
}
