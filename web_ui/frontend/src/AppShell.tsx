import React, { useEffect, useRef, useState } from "react";
import { Link, usePathname } from "./router";
import { ThemeToggle } from "./components/ThemeToggle";
import {
  IconCalendar,
  IconChevronDown,
  IconGrid,
  IconRadar,
  IconSigma,
  IconWallet,
} from "./components/icons";
import { IconClock, IconTrendUp } from "./components/icons-extra";

/** README 品牌图标（assets/icon.svg）：红渐变圆角方块 + 白色 K 线蜡烛。 */
function BrandMark({ size = 28 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 512 512" aria-hidden="true">
      <defs>
        <linearGradient id="dq-brand" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#D93A32" />
          <stop offset="100%" stopColor="#AE201E" />
        </linearGradient>
      </defs>
      <rect width="512" height="512" rx="112" fill="url(#dq-brand)" />
      <g transform="translate(100,105)">
        <line x1="50" y1="174" x2="50" y2="336" stroke="#FFFFFF" strokeWidth="9" strokeLinecap="round" />
        <rect x="0" y="200" width="100" height="110" rx="16" fill="#FFFFFF" />
        <rect x="106" y="76" width="100" height="28" rx="14" fill="#FFFFFF" />
        <rect x="212" y="-34" width="100" height="28" rx="14" fill="#FFFFFF" />
      </g>
    </svg>
  );
}

/** 两个同级中心：始终并排可见、一键互切，手机也不折叠。 */
const PRIMARY_NAV = [
  {
    to: "/",
    label: "选股策略",
    icon: IconGrid,
    match: (p: string) =>
      p === "/" || p.startsWith("/scans") || p.startsWith("/research"),
  },
  {
    to: "/account",
    label: "操盘策略",
    icon: IconWallet,
    match: (p: string) =>
      p === "/account" || p.startsWith("/strategies") || p.startsWith("/bs"),
  },
];

/** 研究工具：低频路由收进可键盘操作菜单，所有旧深链仍可达。 */
const RESEARCH_TOOLS = [
  { to: "/scans", label: "龙头扫描", icon: IconRadar },
  { to: "/research", label: "筛选诊断", icon: IconRadar },
  { to: "/prep", label: "盘后复盘", icon: IconCalendar },
  { to: "/auction", label: "集合竞价", icon: IconClock },
  { to: "/factors", label: "因子检索", icon: IconSigma },
];

/** 操盘相关入口：保留全部深链，命名对齐双中心与假想研究语义。 */
const ACCOUNT_TOOLS = [
  { to: "/strategies", label: "操盘策略配置", icon: IconSigma },
  { to: "/bs", label: "买卖点回放", icon: IconTrendUp },
];

function ToolMenu({
  label,
  items,
  pathname,
}: {
  label: string;
  items: Array<{ to: string; label: string; icon: React.ComponentType<{ size?: number }> }>;
  pathname: string;
}) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setOpen(false);
  }, [pathname]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      if (!wrapRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    window.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const active = items.some((item) => pathname === item.to || pathname.startsWith(`${item.to}/`));

  return (
    <div className="relative" ref={wrapRef}>
      <button
        type="button"
        className={`nav-btn ${active ? "nav-btn-active" : ""}`}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
      >
        {label}
        <IconChevronDown size={13} />
      </button>
      {open ? (
        <div className="nav-menu" role="menu" aria-label={label}>
          {items.map((item) => {
            const Icon = item.icon;
            const itemActive = pathname === item.to || pathname.startsWith(`${item.to}/`);
            return (
              <Link
                key={item.to}
                to={item.to}
                className={`nav-menu-item ${itemActive ? "nav-menu-item-active" : ""}`}
                style={{ display: "flex" }}
              >
                <Icon size={14} />
                <span>{item.label}</span>
              </Link>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

/**
 * 顶栏把真实高度写进 ``--dq-header-h``，供日历面板 sticky 使用；
 * 桌面与手机都保持紧凑单行/定高，避免遮挡内容。
 */
function useHeaderHeightVar(ref: React.RefObject<HTMLElement>) {
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    const apply = () => {
      const height = Math.ceil(node.getBoundingClientRect().height);
      document.documentElement.style.setProperty(
        "--dq-header-h",
        `${height > 0 ? height : 56}px`
      );
    };
    apply();
    window.addEventListener("resize", apply);
    const observer =
      typeof ResizeObserver !== "undefined" ? new ResizeObserver(apply) : null;
    observer?.observe(node);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", apply);
    };
  }, [ref]);
}

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const headerRef = useRef<HTMLElement>(null);
  useHeaderHeightVar(headerRef);

  return (
    <div className="min-h-screen">
      <header
        ref={headerRef}
        className="sticky top-0 z-40 border-b border-hairline bg-header backdrop-blur-xl"
      >
        <div className="app-header mx-auto flex max-w-[1600px] items-center gap-2 px-3 py-1.5 sm:gap-3 sm:px-5 2xl:max-w-none 2xl:px-12">
          <Link to="/" className="flex shrink-0 items-center gap-2 no-underline" aria-label="Dragon Quant 选股策略">
            <BrandMark size={26} />
            <span className="hidden flex-col leading-none md:flex">
              <span className="text-caption font-semibold tracking-[0.04em] text-ink">
                DRAGON QUANT
              </span>
              <span className="mt-0.5 font-mono text-caption uppercase tracking-[0.16em] text-ink-3">
                双中心终端
              </span>
            </span>
          </Link>

          <nav className="flex min-w-0 flex-1 items-center gap-1" aria-label="主导航">
            {PRIMARY_NAV.map((item) => {
              const active = item.match(pathname);
              const Icon = item.icon;
              return (
                <Link
                  key={item.to}
                  to={item.to}
                  className={`nav-btn nav-primary ${active ? "nav-btn-active" : ""}`}
                  style={{ display: "flex" }}
                >
                  <Icon size={15} />
                  {item.label}
                </Link>
              );
            })}
            <span aria-hidden="true" className="mx-1 hidden h-5 w-px shrink-0 bg-hairline sm:block" />
            <div className="hidden items-center gap-1 sm:flex">
              <ToolMenu label="研究工具" items={RESEARCH_TOOLS} pathname={pathname} />
              <ToolMenu label="操盘工具" items={ACCOUNT_TOOLS} pathname={pathname} />
            </div>
            <div className="sm:hidden">
              <ToolMenu
                label="研究工具"
                items={[...RESEARCH_TOOLS, ...ACCOUNT_TOOLS]}
                pathname={pathname}
              />
            </div>
          </nav>

          <div className="ml-auto flex shrink-0 items-center gap-1">
            <ThemeToggle />
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-[1600px] px-3 py-4 sm:px-5 sm:py-5 2xl:max-w-none 2xl:px-12">
        {children}
      </main>

      <footer className="mx-auto flex max-w-[1600px] flex-wrap items-center justify-between gap-2 px-3 pb-5 pt-1 text-caption text-ink-3 sm:px-5 2xl:max-w-none 2xl:px-12">
        <span>Dragon Quant · 选股策略 / 操盘策略双中心</span>
        <span className="font-mono">A股语义：红涨 · 绿跌</span>
      </footer>
    </div>
  );
}
