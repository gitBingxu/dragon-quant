import { Skeleton, SkeletonDataTable, SkeletonMetricCell } from "../../components/Skeleton";

function PanelHeadSkeleton({
  desc = true,
  right = false,
}: {
  desc?: boolean;
  right?: boolean;
}) {
  return (
    <header className="panel-head flex-wrap items-center">
      <div className="min-w-0 grid gap-2">
        <Skeleton className="skeleton-line" style={{ width: 120, height: "1.125rem" }} />
        {desc ? <Skeleton className="skeleton-line" style={{ width: 220 }} /> : null}
      </div>
      {right ? <Skeleton className="skeleton-button" /> : null}
    </header>
  );
}

export function AccountRunMetaSkeleton() {
  const widths = [150, 168, 84, 72, 112];
  return (
    <div className="panel run-meta-bar mb-2" aria-hidden="true">
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1 sm:hidden">
        <Skeleton className="skeleton-line" style={{ width: 178, height: "1rem" }} />
        <Skeleton className="skeleton-button" style={{ width: 92 }} />
      </div>
      <div className="hidden panel-body flex-wrap items-center gap-x-4 gap-y-2 py-2 sm:flex">
        {widths.map((width) => (
          <Skeleton
            key={width}
            className="skeleton-line"
            style={{ width, height: "1.125rem" }}
          />
        ))}
        <div className="ml-auto flex items-center gap-2">
          <Skeleton className="skeleton-button" />
          <Skeleton className="skeleton-button" />
        </div>
      </div>
    </div>
  );
}

export function AccountTabsSkeleton() {
  return (
    <div
      className="account-tabs-skeleton flex flex-wrap items-center justify-between gap-2 border-b border-hairline pb-1.5"
      aria-hidden="true"
    >
      <div className="tabs items-center gap-1 px-1">
        {[48, 54, 54, 58].map((width) => (
          <Skeleton
            key={width}
            className="skeleton-line"
            style={{ width, height: "1.25rem", margin: "12px 6px" }}
          />
        ))}
      </div>
      <Skeleton className="skeleton-button hidden sm:inline-block" />
      <div className="flex w-full justify-end sm:hidden">
        <Skeleton className="skeleton-button" style={{ width: 76, height: 30 }} />
      </div>
    </div>
  );
}

function OverviewMetricsPanelSkeleton() {
  return (
    <section className="panel" aria-hidden="true">
      <PanelHeadSkeleton desc={false} />
      <div className="panel-body grid gap-2">
        <div className="grid grid-cols-2 gap-x-4 gap-y-2">
          {Array.from({ length: 7 }, (_, index) => (
            <div key={index} className={index === 6 ? "col-span-2" : undefined}>
              <Skeleton className="skeleton-line" style={{ width: "68%", height: "1rem" }} />
              <Skeleton className="skeleton-line" style={{ width: "54%", height: "1.25rem", marginTop: 5 }} />
            </div>
          ))}
        </div>
        <Skeleton className="skeleton-button" style={{ width: "100%", height: 40 }} />
      </div>
    </section>
  );
}

function EquityCurvePanelSkeleton() {
  return (
    <section className="panel" aria-hidden="true">
      <header className="panel-head flex-wrap items-center">
        <div className="min-w-0 grid gap-2">
          <Skeleton className="skeleton-line" style={{ width: 112, height: "1.125rem" }} />
          <Skeleton className="skeleton-line" style={{ width: 210 }} />
        </div>
        <div className="flex items-center gap-2">
          <Skeleton className="skeleton-button" style={{ width: 72, height: 30 }} />
          <Skeleton className="skeleton-button" style={{ width: 72, height: 30 }} />
          <Skeleton className="skeleton-button" style={{ width: 56, height: 30 }} />
        </div>
      </header>
      <div className="panel-body">
        <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1">
          <Skeleton className="skeleton-line" style={{ width: 132 }} />
          <Skeleton className="skeleton-line" style={{ width: 176 }} />
          <Skeleton className="skeleton-line" style={{ width: 92 }} />
        </div>
        <Skeleton className="skeleton-chart" />
        <div className="mt-3 grid h-52 content-start gap-1.5 rounded-lg border border-hairline px-3.5 py-3 sm:h-36" aria-hidden="true">
          <Skeleton className="skeleton-line" style={{ width: "72%", height: 20 }} />
          <Skeleton
            className="skeleton-line sm:hidden"
            style={{ width: "48%", height: 20 }}
          />
        </div>
      </div>
    </section>
  );
}

function SidePanelSkeleton({ lines = 4 }: { lines?: number }) {
  const widths = ["88%", "72%", "82%", "64%", "76%"];
  return (
    <section className="panel" aria-hidden="true">
      <PanelHeadSkeleton right />
      <div className="panel-body grid gap-2.5">
        <Skeleton className="skeleton-line" style={{ width: "46%", height: "1.5rem" }} />
        {Array.from({ length: lines }, (_, index) => (
          <Skeleton
            key={index}
            className="skeleton-line"
            style={{ width: widths[index % widths.length] }}
          />
        ))}
        <div className="pt-1">
          <Skeleton className="skeleton-button" />
        </div>
      </div>
    </section>
  );
}

export function AccountOverviewSkeleton({
  statusText = "正在加载批次详情…",
}: {
  statusText?: string | null;
}) {
  return (
    <div className="grid gap-3" aria-busy="true">
      {statusText ? (
        <span className="sr-only" role="status">
          {statusText}
        </span>
      ) : null}
      <div
        className="metric-strip account-metrics grid-cols-2 lg:grid-cols-4"
        aria-hidden="true"
      >
        <div className="metric-cell">
          <Skeleton className="skeleton-line" style={{ width: "42%", height: 21 }} />
          <Skeleton
            className="skeleton-line"
            style={{ width: "62%", height: 40, marginTop: 5 }}
          />
          <Skeleton
            className="skeleton-line"
            style={{ width: "46%", height: 19, marginTop: 5 }}
          />
        </div>
        {[1, 2, 3].map((index) => (
          <div key={index} className="metric-cell">
            <Skeleton className="skeleton-line" style={{ width: "42%", height: 21 }} />
            <Skeleton
              className="skeleton-line"
              style={{ width: "58%", height: 32, marginTop: 5 }}
            />
            <Skeleton
              className="skeleton-line"
              style={{ width: "46%", height: 19, marginTop: 5 }}
            />
          </div>
        ))}
      </div>

      <div className="grid gap-3 lg:grid-cols-[minmax(0,7fr)_minmax(0,3fr)]">
        <div className="min-w-0">
          <EquityCurvePanelSkeleton />
          <div className="mt-2 grid gap-1.5" aria-hidden="true">
            <Skeleton className="skeleton-line" style={{ width: "86%", height: 20 }} />
            <Skeleton
              className="skeleton-line sm:hidden"
              style={{ width: "62%", height: 14 }}
            />
          </div>
        </div>
        <aside className="grid min-w-0 content-start gap-3" aria-hidden="true">
          <SidePanelSkeleton lines={4} />
          <SidePanelSkeleton lines={3} />
        </aside>
      </div>

      <div className="grid gap-3 lg:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]" aria-hidden="true">
        <SidePanelSkeleton lines={4} />
        <OverviewMetricsPanelSkeleton />
      </div>
    </div>
  );
}

function AccountDiagnosisSkeleton() {
  return (
    <div className="grid gap-3">
      <section className="panel" aria-hidden="true">
        <PanelHeadSkeleton />
        <div className="panel-body grid gap-3">
          <div className="metric-strip grid-cols-2 sm:grid-cols-4">
            <SkeletonMetricCell />
            <SkeletonMetricCell />
            <SkeletonMetricCell />
            <SkeletonMetricCell />
          </div>
          <div className="grid gap-1.5">
            {[0, 1, 2, 3].map((index) => (
              <Skeleton
                key={index}
                className="skeleton-line"
                style={{ width: ["92%", "78%", "84%", "68%"][index] }}
              />
            ))}
          </div>
        </div>
      </section>
      <section className="panel overflow-hidden" aria-hidden="true">
        <PanelHeadSkeleton />
        <SkeletonDataTable rows={5} columns={6} footer />
      </section>
    </div>
  );
}

function AccountDetailsSkeleton() {
  return (
    <div className="grid gap-3">
      <section className="panel" aria-hidden="true">
        <PanelHeadSkeleton />
        <div className="panel-body grid grid-cols-2 gap-3 md:grid-cols-4">
          {[0, 1, 2, 3].map((index) => (
            <div key={index} className="grid gap-2">
              <Skeleton className="skeleton-label" />
              <Skeleton className="skeleton-line" style={{ width: "100%", height: "2rem" }} />
            </div>
          ))}
        </div>
      </section>
      <section className="panel overflow-hidden" aria-hidden="true">
        <PanelHeadSkeleton right />
        <SkeletonDataTable rows={6} columns={7} footer />
      </section>
    </div>
  );
}

function AccountExperimentsSkeleton() {
  return (
    <div className="grid gap-3">
      <section className="panel" aria-hidden="true">
        <PanelHeadSkeleton />
        <div className="panel-body grid gap-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <Skeleton className="skeleton-button" />
            <Skeleton className="skeleton-button" />
            <Skeleton className="skeleton-button" />
          </div>
          <Skeleton className="skeleton-line" style={{ width: "76%" }} />
          <Skeleton className="skeleton-line" style={{ width: "62%" }} />
        </div>
      </section>
      <section className="panel overflow-hidden" aria-hidden="true">
        <PanelHeadSkeleton />
        <SkeletonDataTable rows={5} columns={6} footer />
      </section>
    </div>
  );
}

export function AccountViewSkeleton({
  view,
  includeChrome = false,
}: {
  view: "overview" | "diagnosis" | "details" | "experiments";
  includeChrome?: boolean;
}) {
  const label =
    view === "diagnosis"
      ? "正在加载盈亏诊断…"
      : view === "details"
        ? "正在加载交易明细…"
        : view === "experiments"
          ? "正在加载对比与实验…"
          : null;
  const viewBody =
    view === "overview" ? (
      <AccountOverviewSkeleton />
    ) : view === "diagnosis" ? (
      <AccountDiagnosisSkeleton />
    ) : view === "details" ? (
      <AccountDetailsSkeleton />
    ) : (
      <AccountExperimentsSkeleton />
    );
  return (
    <div className="grid gap-3" aria-busy="true">
      {label ? (
        <span className="sr-only" role="status">
          {label}
        </span>
      ) : null}
      {includeChrome ? (
        <>
          <AccountRunMetaSkeleton />
          <AccountTabsSkeleton />
          {viewBody}
        </>
      ) : (
        viewBody
      )}
    </div>
  );
}
