import { useEffect, useMemo, useState } from "react";
import type { AccountPosition } from "../../api/account";
import { Badge } from "../../components/Badge";
import { DataTable, type Column } from "../../components/DataTable";
import { Pagination } from "../../components/Pagination";
import { Section } from "../../components/Section";
import { fmtNum, fmtPct, pnlClass } from "../../lib/format";
import { usePagination } from "../../lib/pagination";
import { PositionChartPopover } from "./PositionChartPopover";

function positionKey(row: AccountPosition): string {
  return `${row.code}|${row.entry_date}|${row.exit_date}`;
}

const BASE_COLUMNS: Column<AccountPosition>[] = [
  {
    key: "stock",
    header: "股票",
    render: (row) => (
      <span className="text-body text-ink">
        <span className="num text-ink-3">{row.code}</span> {row.name}
      </span>
    ),
  },
  {
    key: "entry",
    header: "买入日",
    render: (row) => <span className="num text-ink-2">{row.entry_date}</span>,
  },
  {
    key: "exit",
    header: "卖出日",
    render: (row) => <span className="num text-ink-2">{row.exit_date}</span>,
  },
  {
    key: "entry_price",
    header: "买入价",
    align: "right",
    render: (row) => <span className="num">{fmtNum(row.entry_price)}</span>,
  },
  {
    key: "exit_price",
    header: "卖出价",
    align: "right",
    render: (row) => <span className="num">{fmtNum(row.exit_price)}</span>,
  },
  {
    key: "return",
    header: "收益",
    align: "right",
    render: (row) => (
      <span className={`num ${pnlClass(row.realized_return)}`}>{fmtPct(row.realized_return)}</span>
    ),
  },
  {
    key: "hold",
    header: "持有天",
    align: "right",
    render: (row) => <span className="num text-ink-2">{row.hold_days}</span>,
  },
  {
    key: "reason",
    header: "退出逻辑",
    render: (row) => <span className="font-mono text-body text-ink-2">{row.exit_reason_code}</span>,
  },
  {
    key: "post_return",
    header: "清仓5日内最高盈利",
    align: "right",
    render: (row) => (
      <span className="inline-flex items-center justify-end gap-1.5">
        <span className={`num ${pnlClass(row.post_exit_max_return)}`}>
          {fmtPct(row.post_exit_max_return)}
        </span>
        {row.post_exit_max_return != null &&
        row.post_exit_window_days != null &&
        row.post_exit_window_days < 5 ? (
          <Badge tone="neutral">{row.post_exit_window_days}/5</Badge>
        ) : null}
      </span>
    ),
  },
  {
    key: "post_drawdown",
    header: "清仓5日内最大回撤",
    align: "right",
    render: (row) => (
      <span className={`num ${pnlClass(row.post_exit_max_drawdown)}`}>
        {fmtPct(row.post_exit_max_drawdown)}
      </span>
    ),
  },
];

export function PositionsTable({
  positions,
  runId,
}: {
  positions: AccountPosition[];
  runId: number;
}) {
  const [pageSize] = useState(10);
  const pager = usePagination(positions, pageSize);
  const [selected, setSelected] = useState<AccountPosition | null>(null);

  // run 或持仓身份变化时重置图表状态，避免展示上一批次的旧响应。
  useEffect(() => {
    setSelected(null);
  }, [runId]);

  useEffect(() => {
    if (!selected) return;
    const key = positionKey(selected);
    if (!positions.some((row) => positionKey(row) === key)) {
      setSelected(null);
    }
  }, [positions, selected]);

  const columns = useMemo<Column<AccountPosition>[]>(() => {
    const bsColumn: Column<AccountPosition> = {
      key: "bs",
      header: "BS点",
      render: (row) => {
        const active = selected != null && positionKey(selected) === positionKey(row);
        return (
          <button
            type="button"
            className="whitespace-nowrap rounded-md border border-hairline bg-panel-2 px-2.5 py-1 text-body text-brand-bright hover:bg-hover"
            aria-haspopup="dialog"
            aria-expanded={active}
            data-testid={`show-bs-${row.code}-${row.entry_date}`}
            onClick={() => setSelected(row)}
          >
            展示买卖点
          </button>
        );
      },
    };
    const insertAt = BASE_COLUMNS.findIndex((column) => column.key === "reason") + 1;
    return [
      ...BASE_COLUMNS.slice(0, insertAt),
      bsColumn,
      ...BASE_COLUMNS.slice(insertAt),
    ];
  }, [selected]);

  const selectedKey = selected
    ? `${runId}|${positionKey(selected)}`
    : null;

  return (
    <>
      <Section
        title="单票收益汇总"
        description="按已平仓持仓统计；窗口指标为卖出后 5 个交易日，可能含回测区间外数据（事后评估，不参与交易决策）"
        right={<Badge tone="outline">{positions.length} 笔</Badge>}
        bodyClassName="p-0"
        className="overflow-hidden"
      >
        <DataTable
          columns={columns}
          rows={pager.pageItems}
          rowKey={(row, index) => `${row.code}-${row.entry_date}-${index}`}
          minWidth={1180}
          empty="暂无已平仓持仓。"
        />
        <Pagination
          page={pager.page}
          pageCount={pager.pageCount}
          total={pager.total}
          pageSize={pageSize}
          onPageChange={pager.setPage}
        />
      </Section>
      {selected && selectedKey ? (
        <PositionChartPopover
          key={selectedKey}
          runId={runId}
          position={selected}
          onClose={() => setSelected(null)}
        />
      ) : null}
    </>
  );
}
