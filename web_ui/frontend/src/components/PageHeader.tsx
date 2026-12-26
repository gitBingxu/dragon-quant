import type { ReactNode } from "react";

export function PageHeader({
  eyebrow,
  title,
  description,
  actions,
}: {
  eyebrow?: string;
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <div className="page-header mb-3 flex flex-wrap items-end justify-between gap-2 sm:mb-5 sm:gap-4">
      <div className="min-w-0">
        {eyebrow ? (
          <div className="mb-1.5 hidden font-mono text-caption font-semibold uppercase tracking-[0.18em] text-brand sm:block">
            {eyebrow}
          </div>
        ) : null}
        <h1 className="text-metric font-semibold leading-tight tracking-[-0.02em] text-ink">
          {title}
        </h1>
        {description ? (
          <p className="mt-1.5 max-w-3xl text-body leading-relaxed text-ink-2">
            {description}
          </p>
        ) : null}
      </div>
      {actions ? <div className="flex flex-wrap items-center gap-2">{actions}</div> : null}
    </div>
  );
}
