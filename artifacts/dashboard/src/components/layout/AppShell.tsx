// ─────────────────────────────────────────────────────────────────────────────
// AppShell — main layout shell.
//
// · Fixed MasterStatusBar at top
// · Collapsible sidebar on desktop
// · Hamburger drawer on mobile
// · Section state managed here, passed down to Dashboard
// ─────────────────────────────────────────────────────────────────────────────

import { useState, useCallback, memo, useEffect } from "react";
import { useBotStore } from "@/store/botStore";
import MasterStatusBar from "@/components/MasterStatusBar";
import {
  LayoutDashboard, TrendingUp, ShieldAlert, Brain,
  BarChart3, FlaskConical, TestTube2, Sliders, Cpu,
  ScrollText, Settings, ChevronLeft, ChevronRight, Menu, X,
  Radio,
} from "lucide-react";

// ── Section type ──────────────────────────────────────────────────────────────

export type Section =
  | "dashboard"
  | "trading"
  | "signals"
  | "risk"
  | "ai"
  | "analytics"
  | "forward-testing"
  | "backtesting"
  | "calibration"
  | "mt5"
  | "logs"
  | "settings";

interface NavItem {
  id:      Section;
  label:   string;
  Icon:    React.ComponentType<{ className?: string }>;
  badge?:  () => string | null;
}

// ── Nav items ─────────────────────────────────────────────────────────────────

const NAV_ITEMS: NavItem[] = [
  { id: "dashboard",      label: "Dashboard",       Icon: LayoutDashboard },
  { id: "trading",        label: "Trading",         Icon: TrendingUp      },
  { id: "signals",        label: "Signals",         Icon: Radio           },
  { id: "risk",           label: "Risk Engine",     Icon: ShieldAlert     },
  { id: "ai",             label: "AI Engine",       Icon: Brain           },
  { id: "analytics",      label: "Analytics",       Icon: BarChart3       },
  { id: "forward-testing",label: "Forward Testing", Icon: FlaskConical    },
  { id: "backtesting",    label: "Backtesting",     Icon: TestTube2       },
  { id: "calibration",    label: "Calibration",     Icon: Sliders         },
  { id: "mt5",            label: "MT5 Connection",  Icon: Cpu             },
  { id: "logs",           label: "Recovery Logs",   Icon: ScrollText      },
  { id: "settings",       label: "Settings",        Icon: Settings        },
];

// ── Sidebar item ──────────────────────────────────────────────────────────────

interface SidebarItemProps {
  item:       NavItem;
  active:     boolean;
  collapsed:  boolean;
  onSelect:   (id: Section) => void;
  badgeText?: string | null;
}

const SidebarItem = memo(({ item, active, collapsed, onSelect, badgeText }: SidebarItemProps) => {
  const { Icon } = item;
  return (
    <button
      onClick={() => onSelect(item.id)}
      title={collapsed ? item.label : undefined}
      className={`w-full flex items-center gap-3 px-3 py-2.5 rounded-lg text-left transition-all
        hover:bg-accent/60 active:scale-[.98]
        ${active
          ? "bg-primary/15 text-primary border border-primary/20"
          : "text-muted-foreground hover:text-foreground border border-transparent"
        }
      `}
    >
      <Icon className={`w-4 h-4 shrink-0 ${active ? "text-primary" : ""}`} />
      <span className={`text-xs font-medium truncate transition-all ${collapsed ? "w-0 opacity-0 overflow-hidden" : "w-auto opacity-100"}`}>
        {item.label}
      </span>
      {badgeText && !collapsed && (
        <span className="ml-auto text-[9px] px-1.5 py-0.5 rounded-full bg-red-500/20 text-red-400 font-bold shrink-0">
          {badgeText}
        </span>
      )}
    </button>
  );
});
SidebarItem.displayName = "SidebarItem";

// ── Sidebar ───────────────────────────────────────────────────────────────────

interface SidebarProps {
  active:    Section;
  onSelect:  (id: Section) => void;
  collapsed: boolean;
  onToggle:  () => void;
}

function Sidebar({ active, onSelect, collapsed, onToggle }: SidebarProps) {
  const risk    = useBotStore(s => s.risk);
  const runtime = useBotStore(s => s.runtime);

  const riskBadge =
    risk?.safe_mode ? "!!" :
    risk?.blocked   ? "!" : null;

  const logsBadge =
    (runtime?.total_crashes ?? 0) > 0
      ? String(runtime!.total_crashes)
      : null;

  return (
    <aside
      className={`hidden md:flex flex-col shrink-0 border-r border-border/50 bg-background/95 transition-all duration-200 overflow-hidden
        ${collapsed ? "w-[52px]" : "w-[188px]"}
      `}
    >
      {/* Collapse toggle */}
      <div className="flex items-center justify-end p-2 border-b border-border/30">
        <button
          onClick={onToggle}
          className="p-1.5 rounded-md hover:bg-accent text-muted-foreground hover:text-foreground transition-colors"
          title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
        >
          {collapsed
            ? <ChevronRight className="w-3.5 h-3.5" />
            : <ChevronLeft  className="w-3.5 h-3.5" />
          }
        </button>
      </div>

      {/* Nav items */}
      <nav className="flex-1 overflow-y-auto p-2 space-y-0.5">
        {NAV_ITEMS.map(item => (
          <SidebarItem
            key={item.id}
            item={item}
            active={active === item.id}
            collapsed={collapsed}
            onSelect={onSelect}
            badgeText={
              item.id === "risk" ? riskBadge :
              item.id === "logs" ? logsBadge : null
            }
          />
        ))}
      </nav>
    </aside>
  );
}

// ── Mobile drawer ─────────────────────────────────────────────────────────────

interface MobileDrawerProps {
  open:      boolean;
  onClose:   () => void;
  active:    Section;
  onSelect:  (id: Section) => void;
}

function MobileDrawer({ open, onClose, active, onSelect }: MobileDrawerProps) {
  const risk    = useBotStore(s => s.risk);
  const runtime = useBotStore(s => s.runtime);

  const riskBadge =
    risk?.safe_mode ? "!!" :
    risk?.blocked   ? "!" : null;

  const logsBadge =
    (runtime?.total_crashes ?? 0) > 0
      ? String(runtime!.total_crashes)
      : null;

  const handleSelect = useCallback((id: Section) => {
    onSelect(id);
    onClose();
  }, [onSelect, onClose]);

  // Lock body scroll when open
  useEffect(() => {
    if (open) {
      document.body.style.overflow = "hidden";
    } else {
      document.body.style.overflow = "";
    }
    return () => { document.body.style.overflow = ""; };
  }, [open]);

  return (
    <>
      {/* Backdrop */}
      <div
        className={`md:hidden fixed inset-0 z-40 bg-black/60 backdrop-blur-sm transition-opacity duration-200
          ${open ? "opacity-100 pointer-events-auto" : "opacity-0 pointer-events-none"}`}
        onClick={onClose}
      />

      {/* Drawer */}
      <aside
        className={`md:hidden fixed left-0 top-0 bottom-0 z-50 w-64 bg-background border-r border-border/50
          flex flex-col transition-transform duration-200
          ${open ? "translate-x-0" : "-translate-x-full"}`}
      >
        <div className="flex items-center justify-between px-4 h-14 border-b border-border/30 shrink-0">
          <span className="font-bold text-sm">XAUUSD Bot</span>
          <button onClick={onClose} className="p-1.5 rounded-md hover:bg-accent text-muted-foreground">
            <X className="w-4 h-4" />
          </button>
        </div>
        <nav className="flex-1 overflow-y-auto p-3 space-y-0.5">
          {NAV_ITEMS.map(item => (
            <SidebarItem
              key={item.id}
              item={item}
              active={active === item.id}
              collapsed={false}
              onSelect={handleSelect}
              badgeText={
                item.id === "risk" ? riskBadge :
                item.id === "logs" ? logsBadge : null
              }
            />
          ))}
        </nav>
      </aside>
    </>
  );
}

// ── Mobile top bar ────────────────────────────────────────────────────────────

interface MobileTopBarProps {
  activeSection: Section;
  onOpenMenu: () => void;
}

function MobileTopBar({ activeSection, onOpenMenu }: MobileTopBarProps) {
  const item = NAV_ITEMS.find(i => i.id === activeSection);
  const Icon = item?.Icon ?? LayoutDashboard;
  return (
    <div className="md:hidden flex items-center gap-3 px-4 h-10 border-b border-border/30 bg-background/95 shrink-0">
      <button
        onClick={onOpenMenu}
        className="p-1.5 rounded-md hover:bg-accent text-muted-foreground"
      >
        <Menu className="w-4 h-4" />
      </button>
      <Icon className="w-3.5 h-3.5 text-muted-foreground" />
      <span className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
        {item?.label ?? "Dashboard"}
      </span>
    </div>
  );
}

// ── AppShell ──────────────────────────────────────────────────────────────────

interface AppShellProps {
  children: (props: { activeSection: Section }) => React.ReactNode;
}

export default function AppShell({ children }: AppShellProps) {
  const [activeSection, setActiveSection] = useState<Section>("dashboard");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);

  // Persist sidebar state
  useEffect(() => {
    try {
      const stored = localStorage.getItem("sidebar_collapsed");
      if (stored !== null) setSidebarCollapsed(JSON.parse(stored) as boolean);
    } catch { /* noop */ }
  }, []);

  const toggleSidebar = useCallback(() => {
    setSidebarCollapsed(prev => {
      const next = !prev;
      try { localStorage.setItem("sidebar_collapsed", JSON.stringify(next)); } catch { /* noop */ }
      return next;
    });
  }, []);

  const handleSelect = useCallback((id: Section) => {
    setActiveSection(id);
    // Scroll content to top on section change
    window.scrollTo({ top: 0, behavior: "smooth" });
  }, []);

  return (
    <div className="min-h-screen bg-background text-foreground font-mono flex flex-col">
      {/* Global status bar (sticky) */}
      <MasterStatusBar />

      {/* Mobile breadcrumb bar */}
      <MobileTopBar
        activeSection={activeSection}
        onOpenMenu={() => setMobileOpen(true)}
      />

      {/* Body: sidebar + content */}
      <div className="flex flex-1 overflow-hidden">
        <Sidebar
          active={activeSection}
          onSelect={handleSelect}
          collapsed={sidebarCollapsed}
          onToggle={toggleSidebar}
        />

        <main className="flex-1 overflow-y-auto">
          {children({ activeSection })}
        </main>
      </div>

      {/* Mobile drawer */}
      <MobileDrawer
        open={mobileOpen}
        onClose={() => setMobileOpen(false)}
        active={activeSection}
        onSelect={handleSelect}
      />
    </div>
  );
}
