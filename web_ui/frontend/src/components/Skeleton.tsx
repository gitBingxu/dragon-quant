import type { CSSProperties } from "react";

/** 通用加载占位原语：纯装饰，aria-hidden，不进入可访问树/焦点顺序。 */
export function Skeleton({
  className = "",
  style,
}: {
  className?: string;
  style?: CSSProperties;
}) {
  return <span aria-hidden="true" className={`skeleton ${className}`} style={style} />;
}

/** 指标单元格骨架（metric-strip / 自定义统计栏共用）。 */
export function SkeletonMetricCell({
  className = "metric-cell",
  valueClassName = "skeleton-value",
}: {
  className?: string;
  valueClassName?: string;
}) {
  return (
    <div aria-hidden="true" className={className}>
      <Skeleton className="skeleton-label" />
      <Skeleton className={valueClassName} />
      <Skeleton className="skeleton-sub" />
    </div>
  );
}

/** 接近真实 DataTable 行高的适度表格占位。 */
export function SkeletonDataTable({
  rows = 5,
  columns = 6,
  minWidth = 0,
  footer = false,
}: {
  rows?: number;
  columns?: number;
  minWidth?: number;
  footer?: boolean;
}) {
  const cellWidths = ["72%", "54%", "80%", "46%", "64%", "58%"];
  return (
    <div aria-hidden="true">
      <div className="dt-wrap">
        <table className="dt skeleton-table" style={minWidth ? { minWidth } : undefined}>
          <thead>
            <tr>
              {Array.from({ length: columns }, (_, col) => (
                <th key={`h-${col}`}>
                  <Skeleton className="skeleton-line" style={{ width: "56%" }} />
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {Array.from({ length: rows }, (_, row) => (
              <tr key={`r-${row}`}>
                {Array.from({ length: columns }, (_, col) => (
                  <td key={`c-${row}-${col}`}>
                    <Skeleton
                      className="skeleton-line"
                      style={{ width: cellWidths[(row + col) % cellWidths.length] }}
                    />
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {footer ? (
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-hairline px-4 py-2.5">
          <Skeleton className="skeleton-line" style={{ width: 150 }} />
          <Skeleton className="skeleton-line" style={{ width: 120 }} />
        </div>
      ) : null}
    </div>
  );
}
