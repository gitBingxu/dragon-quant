import type { ReactNode } from "react";

export function PageHeader({
  title,
  description,
  actions,
}: {
  /** 兼容既有调用方；视觉体系不再渲染英文眉题。 */
  eyebrow?: string;
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <div className="page-header mb-4 flex flex-wrap items-end justify-between gap-3 sm:mb-5 sm:gap-4">
      <div className="min-w-0">
        <h1 className="text-page font-semibold leading-tight tracking-[-0.02em] text-ink sm:text-[2rem] sm:font-bold sm:leading-[2.375rem]">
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
