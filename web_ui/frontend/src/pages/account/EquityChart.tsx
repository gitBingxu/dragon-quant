import { useEffect, useMemo, useState } from "react";
import type { AccountBenchmarkPoint, AccountSnapshot } from "../../api/account";
import { buildEquityChart, chartGeometry, nearestIndex } from "../../lib/chart";
import { fmtMoney, fmtPct } from "../../lib/format";
import { useElementSize } from "../../lib/hooks";
import { EquityPlot } from "./EquityPlot";
import { useEquityKeyboard } from "./useEquityKeyboard";

export function EquityChart({
  data,
  benchmark,
  onSelectDate,
}: {
  data: AccountSnapshot[];
  benchmark: AccountBenchmarkPoint[];
  onSelectDate?: (date: string | null) => void;
}) {
  const { ref, width } = useElementSize<HTMLDivElement>();
  const geom = useMemo(() => chartGeometry(width), [width]);
  const chart = useMemo(() => buildEquityChart(data, benchmark, geom), [data, benchmark, geom]);
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
  const [lockedIndex, setLockedIndex] = useState<number | null>(null);
  const activeIndex = lockedIndex ?? hoverIndex;
  const active =
    activeIndex == null
      ? null
      : chart.points.find((point) => point.index === activeIndex) ?? null;

  useEffect(() => {
    setHoverIndex(null);
    setLockedIndex(null);
  }, [data]);

  useEffect(() => {
    onSelectDate?.(active?.data.trade_date ?? null);
  }, [active?.data.trade_date, onSelectDate]);

  const indexAtEvent = (event: React.PointerEvent<SVGSVGElement>) => {
    if (!chart.points.length) return null;
    const svg = event.currentTarget;
    const matrix = svg.getScreenCTM();
    if (!matrix) return null;
    const point = svg.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    const local = point.matrixTransform(matrix.inverse());
    const x = Math.max(geom.equity.left, Math.min(geom.equity.right, local.x));
    return nearestIndex(chart.points, x);
  };

  const handleMove = (event: React.PointerEvent<SVGSVGElement>) => {
    if (lockedIndex != null) return;
    const index = indexAtEvent(event);
    if (index != null) setHoverIndex(index);
  };

  const handleDown = (event: React.PointerEvent<SVGSVGElement>) => {
    const index = indexAtEvent(event);
    if (index == null) return;
    setLockedIndex((current) => (current === index ? null : index));
  };

  const handleLeave = () => {
    if (lockedIndex == null) setHoverIndex(null);
  };

  const keyboard = useEquityKeyboard({
    length: chart.points.length,
    hoverIndex: activeIndex,
    setHoverIndex: (index) => {
      setLockedIndex(null);
      setHoverIndex(index);
    },
  });

  const onKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Escape") {
      setLockedIndex(null);
      setHoverIndex(null);
      return;
    }
    keyboard.onKeyDown(event);
  };

  return (
    <div
      ref={ref}
      className="w-full rounded-lg"
      tabIndex={0}
      role="group"
      aria-label="账户权益与回撤曲线，可用左右方向键移动读数，Home/End 跳转首尾，点击锁定，Escape 解除"
      onKeyDown={onKeyDown}
      onFocus={keyboard.onFocus}
    >
      <span className="sr-only" aria-live="polite">
        {active
          ? `${active.data.trade_date} 总权益 ${fmtMoney(active.data.total_equity)}，累计收益 ${fmtPct(
              active.data.cumulative_return
            )}，回撤 ${fmtPct(active.data.drawdown)}${lockedIndex != null ? "，已锁定" : ""}`
          : ""}
      </span>
      <EquityPlot
        chart={chart}
        geom={geom}
        hover={active}
        locked={lockedIndex != null}
        onPointerMove={handleMove}
        onPointerDown={handleDown}
        onPointerLeave={handleLeave}
      />
    </div>
  );
}
