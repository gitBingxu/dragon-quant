import type { ReviewCaliber, Summary } from "../../api/dragons";
import type { SelectionTrendPoint } from "../../lib/scanCompute";
import { fmtPct, pnlClass } from "../../lib/format";

function countLabel(point: SelectionTrendPoint): string {
  const parts = [
    `成熟 ${point.matureCount}/${point.totalRows}`,
    `部分 ${point.partialCount}`,
    `待重算 ${point.pendingRecomputeCount}`,
  ];
  if (point.pendingCount > 0) parts.push(`待回测 ${point.pendingCount}`);
  if (point.otherCount > 0) parts.push(`其他 ${point.otherCount}`);
  return parts.join(" · ");
}

function overallDrawdown(points: SelectionTrendPoint[]): number | null {
  let sum = 0;
  let count = 0;
  for (const point of points) {
    if (point.avgDrawdownPct == null || point.drawdownCount <= 0) continue;
    sum += point.avgDrawdownPct * point.drawdownCount;
    count += point.drawdownCount;
  }
  return count ? sum / count : null;
}

export function SelectionTrend({
  points,
  caliber,
  summary,
  granularity,
  onGranularityChange,
  activeKey,
  onSelect,
}: {
  points: SelectionTrendPoint[];
  caliber: ReviewCaliber;
  summary?: Summary | null;
  granularity: "week" | "month";
  onGranularityChange: (next: "week" | "month") => void;
  activeKey: string | null;
  onSelect: (key: string | null) => void;
}) {
  const maxAbs = Math.max(
    1,
    ...points.map((point) => Math.abs(point.avgReturnPct ?? 0))
  );
  const isStrict = caliber === "strict";
  const caliberLabel = isStrict ? "严格口径" : "宽松口径";
  const overallWin = isStrict ? summary?.win_rate_strict : summary?.win_rate_loose;
  const overallDen = isStrict
    ? summary?.win_rate_strict_n
    : summary?.win_rate_loose_n;
  const overallAvg = isStrict ? summary?.avg_return_strict : summary?.avg_return;
  const overallDd = overallDrawdown(points);
  return (
    <section
      className="panel selection-trend"
      aria-label="入榜表现趋势"
      data-testid="selection-trend"
    >
      <header className="panel-head flex-wrap">
        <div className="min-w-0">
          <h2 className="panel-title">最终入榜表现趋势 · {caliberLabel}</h2>
          <p className="panel-desc hidden sm:block">
            按入选日期聚合当前口径的成熟样本；命中率要求收益 &gt; 0 且峰值前不利波动 &gt; −5。
          </p>
          <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-caption text-ink-2">
            <span>
              整体命中率{" "}
              <span className="num text-ink">
                {overallWin == null ? "—" : `${overallWin.toFixed(1)}%`}
              </span>{" "}
              <span className="num text-ink-3">({overallDen ?? 0} 成熟)</span>
            </span>
            <span>
              均最大潜在涨幅{" "}
              <span className={`num ${pnlClass(overallAvg)}`}>
                {fmtPct(overallAvg ?? null)}
              </span>
            </span>
            <span>
              峰值前不利波动{" "}
              <span className={`num ${pnlClass(overallDd)}`}>
                {fmtPct(overallDd)}
              </span>
            </span>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="seg" role="group" aria-label="趋势粒度">
            <button
              type="button"
              className="seg-item"
              data-active={granularity === "week"}
              aria-pressed={granularity === "week"}
              onClick={() => onGranularityChange("week")}
            >
              按周
            </button>
            <button
              type="button"
              className="seg-item"
              data-active={granularity === "month"}
              aria-pressed={granularity === "month"}
              onClick={() => onGranularityChange("month")}
            >
              按月
            </button>
          </div>
          {activeKey ? (
            <button
              type="button"
              className="btn btn-subtle btn-sm"
              onClick={() => onSelect(null)}
            >
              清除期间筛选
            </button>
          ) : null}
        </div>
      </header>
      <div className="panel-body">
        {points.length === 0 ? (
          <p className="text-body text-ink-3">
            当前筛选下暂无已记录榜单，无法汇总趋势；不会补造样本。
          </p>
        ) : (
          <div className="grid gap-1">
            {points.map((point) => {
              const value = point.avgReturnPct;
              const width =
                value == null
                  ? 0
                  : Math.max(4, (Math.abs(value) / maxAbs) * 50);
              const positive = (value ?? 0) >= 0;
              const hitText =
                point.winRatePct == null
                  ? "—"
                  : `${point.winRatePct.toFixed(1)}%`;
              return (
                <button
                  key={point.key}
                  type="button"
                  className="trend-row"
                  data-active={activeKey === point.key}
                  aria-pressed={activeKey === point.key}
                  onClick={() =>
                    onSelect(activeKey === point.key ? null : point.key)
                  }
                  aria-label={`${point.label} ${point.range} 命中率 ${hitText} ${point.winCount}/${point.matureCount} 平均最大潜在涨幅 ${fmtPct(value)} 峰值前不利波动 ${fmtPct(point.avgDrawdownPct)} ${countLabel(point)}`}
                >
                  <span className="flex min-w-0 items-baseline justify-between gap-2">
                    <span className="min-w-0 truncate text-body text-ink">
                      {point.label}
                      <span className="ml-1.5 text-caption text-ink-3">
                        {point.range.slice(5)}
                      </span>
                    </span>
                    <span className="num shrink-0 text-body text-ink">
                      命中 {hitText}{" "}
                      <span className="text-caption text-ink-3">
                        ({point.winCount}/{point.matureCount})
                      </span>
                    </span>
                  </span>
                  <span className="flex min-w-0 items-center gap-2">
                    <span className="bar-track flex-1" aria-hidden="true">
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
                    <span className={`num shrink-0 text-caption ${pnlClass(value)}`}>
                      {fmtPct(value)}
                    </span>
                  </span>
                  <span className="num flex flex-wrap gap-x-3 gap-y-0.5 text-caption text-ink-2">
                    <span>
                      均最大潜在涨幅{" "}
                      <span className={pnlClass(value)}>{fmtPct(value)}</span>
                      <span className="text-ink-3"> n={point.avgReturnCount}</span>
                    </span>
                    <span>
                      峰值前不利波动{" "}
                      <span className={pnlClass(point.avgDrawdownPct)}>
                        {fmtPct(point.avgDrawdownPct)}
                      </span>
                      <span className="text-ink-3"> n={point.drawdownCount}</span>
                    </span>
                  </span>
                  <span className="num text-caption text-ink-3">
                    {countLabel(point)}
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
