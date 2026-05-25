// ─────────────────────────────────────────────────────────────────────────────
// Dashboard — sectioned, collapsible orchestrator.
//
// Accepts `activeSection` from AppShell and shows only the matching panels.
// All panels are wrapped in ErrorBoundary + useCollapsible for safe-mode.
// Lazy-loaded heavy panels stay lazy — Suspense boundaries are preserved.
// ─────────────────────────────────────────────────────────────────────────────

import { useMemo, memo, lazy, Suspense, useCallback } from "react";
import { useShallow } from "zustand/react/shallow";
import { useBotStore } from "@/store/botStore";
import type { Section } from "@/components/layout/AppShell";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { Button } from "@/components/ui/button";
import {
  AlertTriangle, ArrowDownRight, ArrowUpRight,
  Clock, RefreshCcw, Timer, ChevronDown, ChevronUp,
  WifiOff, ActivitySquare,
} from "lucide-react";
import { format } from "date-fns";

import BotControls          from "./BotControls";
import SetupWizard          from "./SetupWizard";
import Mt5StatusCard        from "./Mt5Status";
import EnvHealthCard        from "./EnvHealth";
import ActivityTimeline     from "./ActivityTimeline";
import RiskDashboard        from "./RiskDashboard";
import SignalQualityCard    from "./SignalQualityCard";
import StabilityDashboard   from "./StabilityDashboard";
import AdaptiveStatus       from "./AdaptiveStatus";
import AiStatus             from "./AiStatus";
import ErrorBoundary        from "./ErrorBoundary";
import CycleDecisionPanel   from "./CycleDecisionPanel";
import ConfidenceScoreCard  from "./ConfidenceScoreCard";
import LiveSignalCenter     from "./LiveSignalCenter";
import LiveMarketRiskPanel  from "./LiveMarketRiskPanel";
import EntryQualityPanel    from "./EntryQualityPanel";
import SignalsPanel         from "./SignalsPanel";
import { useCollapsible }   from "@/hooks/useCollapsible";

// ── Lazy-loaded heavy panels ───────────────────────────────────────────────────

const AnalyticsDashboard         = lazy(() => import("./AnalyticsDashboard"));
const ForwardTestingPanel        = lazy(() => import("./ForwardTestingPanel"));
const AiCalibrationPanel         = lazy(() => import("./AiCalibrationPanel"));
const TradeQualityPanel          = lazy(() => import("./TradeQualityPanel"));
const OvertradingPanel           = lazy(() => import("./OvertradingPanel"));
const AdaptiveOptimizationPanel  = lazy(() => import("./AdaptiveOptimizationPanel"));
const ExecutionAnalyticsPanel    = lazy(() => import("./ExecutionAnalyticsPanel"));
const SmartTradeManagementPanel     = lazy(() => import("./SmartTradeManagementPanel"));
const ExecutionIntelligencePanel    = lazy(() => import("./ExecutionIntelligencePanel"));

// ── Memoised panel wrappers ────────────────────────────────────────────────────

const MemoSetupWizard        = memo(SetupWizard);
const MemoEnvHealthCard      = memo(EnvHealthCard);
const MemoStabilityDashboard = memo(StabilityDashboard);
const MemoActivityTimeline   = memo(ActivityTimeline);
const MemoRiskDashboard      = memo(RiskDashboard);
const MemoSignalQualityCard  = memo(SignalQualityCard);
const MemoAdaptiveStatus     = memo(AdaptiveStatus);
const MemoAiStatus           = memo(AiStatus);
const MemoMt5StatusCard      = memo(Mt5StatusCard);
const MemoCycleDecisionPanel = memo(CycleDecisionPanel);

// ── Helpers ────────────────────────────────────────────────────────────────────

const getHealthColor = (health?: string) => {
  switch (health) {
    case "healthy":    return "bg-emerald-500/10 text-emerald-400 border-emerald-500/20";
    case "paused":     return "bg-amber-500/10  text-amber-400  border-amber-500/20";
    case "degraded":   return "bg-amber-500/10  text-amber-400  border-amber-500/20";
    case "critical":   return "bg-red-500/10    text-red-400    border-red-500/20";
    case "recovering": return "bg-blue-500/10   text-blue-400   border-blue-500/20";
    case "stopped":    return "bg-gray-500/10   text-gray-400   border-gray-500/20";
    default:           return "bg-gray-500/10   text-gray-400   border-gray-500/20";
  }
};

const pnlColor = (val: number) =>
  val > 0 ? "text-emerald-400" : val < 0 ? "text-red-400" : "text-gray-400";

const usd = (val?: number | null) => {
  if (val == null) return "--";
  return new Intl.NumberFormat("en-US", {
    style: "currency", currency: "USD", minimumFractionDigits: 2,
  }).format(val);
};

const PanelSkeleton = () => (
  <Card className="border-border/50 bg-card/50 shadow-none">
    <CardContent className="pt-6">
      <Skeleton className="h-32 w-full" />
    </CardContent>
  </Card>
);

// ── CollapsibleSection ─────────────────────────────────────────────────────────
// Wraps any content in a titled, collapsible card.

interface CollapsibleSectionProps {
  id:           string;
  title:        string;
  defaultOpen?: boolean;
  children:     React.ReactNode;
  badge?:       React.ReactNode;
}

function CollapsibleSection({ id, title, defaultOpen = true, children, badge }: CollapsibleSectionProps) {
  const { isOpen, toggle } = useCollapsible(id, defaultOpen);

  return (
    <div className="border border-border/40 rounded-lg overflow-hidden">
      <button
        onClick={toggle}
        className="w-full flex items-center justify-between px-4 py-3 bg-card/40 hover:bg-card/70 transition-colors"
      >
        <div className="flex items-center gap-2">
          <span className="text-xs font-semibold text-muted-foreground uppercase tracking-widest">
            {title}
          </span>
          {badge}
        </div>
        {isOpen
          ? <ChevronUp   className="w-3.5 h-3.5 text-muted-foreground" />
          : <ChevronDown className="w-3.5 h-3.5 text-muted-foreground" />
        }
      </button>
      <div className={isOpen ? "p-4 space-y-4 bg-background/30" : "hidden"}>
        {children}
      </div>
    </div>
  );
}

// ── Props ─────────────────────────────────────────────────────────────────────

interface DashboardProps {
  activeSection: Section;
}

// ── Dashboard ─────────────────────────────────────────────────────────────────

export default function Dashboard({ activeSection }: DashboardProps) {
  const {
    runtime, trades, strategyResp, cooldown, risk, riskConfig, market,
    setup, mt5Status, envHealth, activityLog, signalQuality, stability,
    analytics, backtest, adaptive, aiState,
    forwardTesting, calibration, tradeQuality, overtrading, optimization, execAnalytics,
    cycleDecision, smartTradeManagement, lastRefreshed, isOffline,
  } = useBotStore(useShallow(s => ({
    runtime: s.runtime, trades: s.trades, strategyResp: s.strategyResp,
    cooldown: s.cooldown, risk: s.risk, riskConfig: s.riskConfig, market: s.market,
    setup: s.setup, mt5Status: s.mt5Status, envHealth: s.envHealth,
    activityLog: s.activityLog, signalQuality: s.signalQuality, stability: s.stability,
    analytics: s.analytics, backtest: s.backtest, adaptive: s.adaptive, aiState: s.aiState,
    forwardTesting: s.forwardTesting, calibration: s.calibration,
    tradeQuality: s.tradeQuality, overtrading: s.overtrading,
    optimization: s.optimization, execAnalytics: s.execAnalytics,
    cycleDecision: s.cycleDecision, smartTradeManagement: s.smartTradeManagement,
    lastRefreshed: s.lastRefreshed, isOffline: s.isOffline,
  })));

  const saveSetup          = useBotStore(s => s.saveSetup);
  const validateSetup      = useBotStore(s => s.validateSetup);
  const checkMt5           = useBotStore(s => s.checkMt5);
  const updateRiskConfig   = useBotStore(s => s.updateRiskConfig);
  const clearSafeMode      = useBotStore(s => s.clearSafeMode);
  const runBacktest        = useBotStore(s => s.runBacktest);
  const runCalibration     = useBotStore(s => s.runCalibration);
  const runOptimization    = useBotStore(s => s.runOptimization);
  const refreshForwardTest = useBotStore(s => s.refreshForwardTesting);

  const hasData     = !!(runtime || trades || market);
  const showOffline = isOffline && !runtime;
  const showCooldown = !!cooldown?.active;
  const strategies   = useMemo(() => strategyResp?.strategies ?? null, [strategyResp]);

  if (import.meta.env.DEV) {
    console.debug("[Dashboard] render", { hasData, isOffline, activeSection });
  }

  // ── Section: Dashboard (Overview) ─────────────────────────────────────────

  const sectionDashboard = (
    <div className="space-y-4">

      {/* Offline banner */}
      <div className={showOffline
        ? "flex items-center gap-3 px-4 py-3 rounded-md border border-amber-500/30 bg-amber-500/5 text-amber-400 text-sm"
        : "hidden"}>
        <ActivitySquare className="w-4 h-4 shrink-0" />
        <span>API unreachable — the bot data server may be starting up.</span>
      </div>

      {/* Bot Controls */}
      <ErrorBoundary label="BotControls">
        <BotControls />
      </ErrorBoundary>

      {/* Price / Perf / Risk row */}
      <div className={hasData ? "space-y-4" : "hidden"}>

        <CollapsibleSection id="overview-market" title="Market Overview">
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">

            {/* Live Price */}
            <Card className="lg:col-span-2 border-border/50 bg-card/50 shadow-none">
              <CardHeader className="pb-2 flex flex-row items-start justify-between">
                <CardTitle className="text-xs text-muted-foreground uppercase tracking-widest">Live Market · XAUUSD</CardTitle>
                <Badge variant="outline"
                  className={`text-amber-500 border-amber-500/20 bg-amber-500/10 text-[10px] ${market?._stale ? "visible" : "invisible pointer-events-none"}`}>
                  STALE
                </Badge>
              </CardHeader>
              <CardContent>
                {market ? (
                  <div className="flex flex-col sm:flex-row sm:items-end gap-5">
                    <div>
                      <div className="text-5xl font-bold tracking-tight text-white">
                        {market.price != null ? market.price.toFixed(2) : "—"}
                      </div>
                      <div className="flex flex-wrap items-center gap-2 mt-2">
                        <Badge variant="outline" className="bg-primary/10 text-primary border-primary/20 text-[10px]">
                          {market.regime?.label ?? market.regime?.regime ?? "Unknown"}
                        </Badge>
                        <span className="text-xs border border-border px-2 py-0.5 rounded flex items-center gap-0.5">
                          1H {market.trend_1h === "Bullish"
                            ? <ArrowUpRight className="w-3 h-3 text-emerald-400" />
                            : <ArrowDownRight className="w-3 h-3 text-red-400" />}
                          <span className={market.trend_1h === "Bullish" ? "text-emerald-400" : "text-red-400"}>
                            {market.trend_1h}
                          </span>
                        </span>
                        <span className="text-xs border border-border px-2 py-0.5 rounded flex items-center gap-0.5">
                          15M {market.trend_15m === "Bullish"
                            ? <ArrowUpRight className="w-3 h-3 text-emerald-400" />
                            : <ArrowDownRight className="w-3 h-3 text-red-400" />}
                          <span className={market.trend_15m === "Bullish" ? "text-emerald-400" : "text-red-400"}>
                            {market.trend_15m}
                          </span>
                        </span>
                      </div>
                    </div>
                    <div className="grid grid-cols-2 gap-x-8 gap-y-2 text-sm">
                      <div>
                        <div className="text-muted-foreground text-xs">RSI (5m)</div>
                        <div className={`font-semibold ${(market.rsi_5m ?? 50) < 30 ? "text-emerald-400" : (market.rsi_5m ?? 50) > 70 ? "text-red-400" : ""}`}>
                          {market.rsi_5m != null ? market.rsi_5m.toFixed(1) : "—"}
                        </div>
                      </div>
                      <div>
                        <div className="text-muted-foreground text-xs">ATR</div>
                        <div className="font-semibold">{market.atr != null ? market.atr.toFixed(2) : "—"}</div>
                      </div>
                      <div>
                        <div className="text-muted-foreground text-xs">EMA 50/1h</div>
                        <div className="font-semibold">{market.ema50_1h != null ? market.ema50_1h.toFixed(2) : "—"}</div>
                      </div>
                      <div>
                        <div className="text-muted-foreground text-xs">EMA 200/1h</div>
                        <div className="font-semibold">{market.ema200_1h != null ? market.ema200_1h.toFixed(2) : "—"}</div>
                      </div>
                    </div>
                  </div>
                ) : (
                  <Skeleton className="h-28 w-full" />
                )}
              </CardContent>
            </Card>

            {/* P&L Summary */}
            <Card className="border-border/50 bg-card/50 shadow-none">
              <CardHeader className="pb-2">
                <CardTitle className="text-xs text-muted-foreground uppercase tracking-widest">Performance</CardTitle>
              </CardHeader>
              <CardContent>
                {trades ? (
                  <div className="space-y-4">
                    <div>
                      <div className="text-xs text-muted-foreground mb-1">Total P&L</div>
                      <div className={`text-3xl font-bold ${pnlColor(trades.total_pnl_usd)}`}>
                        {trades.total_pnl_usd >= 0 ? "+" : ""}{usd(trades.total_pnl_usd)}
                      </div>
                    </div>
                    <div className="grid grid-cols-2 gap-2 text-sm border-t border-border/30 pt-3">
                      <div>
                        <div className="text-muted-foreground text-xs mb-1">Win Rate</div>
                        <div className="font-semibold">{trades.win_rate != null ? trades.win_rate.toFixed(1) : "0.0"}%</div>
                      </div>
                      <div>
                        <div className="text-muted-foreground text-xs mb-1">W / L</div>
                        <div className="font-semibold">
                          <span className="text-emerald-400">{trades.wins}</span>
                          {" / "}
                          <span className="text-red-400">{trades.losses}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                ) : <Skeleton className="h-24 w-full" />}
              </CardContent>
            </Card>

            {/* Risk Engine summary */}
            <Card className="border-border/50 bg-card/50 shadow-none">
              <CardHeader className="pb-2">
                <CardTitle className="text-xs text-muted-foreground uppercase tracking-widest">Risk Engine</CardTitle>
              </CardHeader>
              <CardContent>
                {risk ? (
                  <div className="space-y-3">
                    <div className={`p-2 rounded text-xs flex items-center gap-2 border ${
                      risk.safe_mode
                        ? "bg-red-500/10 border-red-500/20 text-red-400"
                        : risk.blocked
                          ? "bg-amber-500/10 border-amber-500/20 text-amber-400"
                          : "bg-emerald-500/10 border-emerald-500/20 text-emerald-400"
                    }`}>
                      <span className="font-bold">
                        {risk.safe_mode ? "⚡ SAFE MODE" : risk.blocked ? "⛔ BLOCKED" : "✓ ALLOWED"}
                      </span>
                      <span className={`opacity-75 truncate ${(risk.safe_mode || risk.blocked) ? "" : "hidden"}`}>
                        {risk.block_reason ?? risk.safe_mode_reason ?? ""}
                      </span>
                    </div>
                    <div className="grid grid-cols-2 gap-y-2 gap-x-2 text-sm">
                      <div>
                        <div className="text-muted-foreground text-xs">Daily P&L</div>
                        <div className={pnlColor(risk.daily_pnl)}>{usd(risk.daily_pnl)}</div>
                      </div>
                      <div>
                        <div className="text-muted-foreground text-xs">Trades Today</div>
                        <div className="text-gray-300">{risk.trades_today}</div>
                      </div>
                      <div>
                        <div className="text-muted-foreground text-xs">Loss Streak</div>
                        <div className={risk.consecutive_losses > 0 ? "text-amber-400" : "text-gray-300"}>
                          {risk.consecutive_losses} / {risk.max_consecutive_losses ?? riskConfig?.max_consecutive_losses ?? "—"}
                        </div>
                      </div>
                      <div>
                        <div className="text-muted-foreground text-xs">Session</div>
                        <div className={risk.session_blocked ? "text-amber-400" : "text-gray-300"}>
                          {risk.session_name ?? "—"}
                        </div>
                      </div>
                    </div>
                  </div>
                ) : <Skeleton className="h-24 w-full" />}
              </CardContent>
            </Card>

          </div>
        </CollapsibleSection>

        {/* Strategies */}
        <CollapsibleSection id="overview-strategies" title="Strategies">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            {strategies
              ? Object.entries(strategies).map(([key, s]) => (
                <Card key={key} className={`border-border/50 shadow-none ${
                  s.effectively_enabled ? "bg-card/50" : "bg-card/20 opacity-60"
                }`}>
                  <CardContent className="pt-4 pb-3">
                    <div className="flex items-start justify-between mb-2">
                      <span className="text-xs font-semibold text-gray-300">{s.display_name}</span>
                      <div className="flex gap-1">
                        {strategyResp?.active_strategy === key && (
                          <Badge variant="outline" className="text-[9px] px-1 py-0 text-primary border-primary/20 bg-primary/10">
                            ACTIVE
                          </Badge>
                        )}
                        {s.auto_disabled && (
                          <Badge variant="outline" className="text-[9px] px-1 py-0 text-red-400 border-red-500/20 bg-red-500/10">
                            AUTO-OFF
                          </Badge>
                        )}
                      </div>
                    </div>
                    <div className="grid grid-cols-3 gap-2 text-xs">
                      <div>
                        <div className="text-muted-foreground">Win Rate</div>
                        <div className="font-semibold">{s.win_rate != null ? `${s.win_rate.toFixed(0)}%` : "—"}</div>
                      </div>
                      <div>
                        <div className="text-muted-foreground">Trades</div>
                        <div className="font-semibold">{s.total_trades}</div>
                      </div>
                      <div>
                        <div className="text-muted-foreground">P&L</div>
                        <div className={pnlColor(s.total_pnl_usd)}>{usd(s.total_pnl_usd)}</div>
                      </div>
                    </div>
                  </CardContent>
                </Card>
              ))
              : <Skeleton className="h-24 w-full col-span-3" />}
          </div>
        </CollapsibleSection>

        {/* Entry Quality Score */}
        <CollapsibleSection id="overview-entry-quality" title="Entry Quality Score">
          <ErrorBoundary label="EntryQualityPanel">
            <EntryQualityPanel />
          </ErrorBoundary>
        </CollapsibleSection>

        {/* Active trades */}
        <div className={trades && trades.open_trades.length > 0 ? "block" : "hidden"}>
          <CollapsibleSection id="overview-trades" title="Open Trades">
            <div className="space-y-2">
              {trades?.open_trades.map(t => (
                <Card key={t.id} className="border-border/50 bg-card/50 shadow-none">
                  <CardContent className="pt-3 pb-3">
                    <div className="flex items-center justify-between gap-4 text-sm">
                      <div className="flex items-center gap-2">
                        <Badge variant="outline" className={t.direction === "BUY"
                          ? "text-emerald-400 border-emerald-500/30 bg-emerald-500/10 text-[10px]"
                          : "text-red-400 border-red-500/30 bg-red-500/10 text-[10px]"}>
                          {t.direction}
                        </Badge>
                        <span className="text-muted-foreground text-xs">{t.strategy}</span>
                      </div>
                      <div className="flex items-center gap-4 text-xs">
                        <span>Entry: <span className="font-mono">{t.entry_price != null ? t.entry_price.toFixed(2) : "—"}</span></span>
                        <span>Lots: <span className="font-mono">{t.lot_size}</span></span>
                        <span className={pnlColor(t.pnl_usd)}>
                          {t.pnl_usd >= 0 ? "+" : ""}{usd(t.pnl_usd)}
                        </span>
                      </div>
                    </div>
                  </CardContent>
                </Card>
              ))}
            </div>
          </CollapsibleSection>
        </div>

        {/* Recent closed trades */}
        <div className={trades && trades.closed_trades.length > 0 ? "block" : "hidden"}>
          <CollapsibleSection id="overview-closed" title="Recent Closed Trades" defaultOpen={false}>
            <div className="space-y-2">
              {trades?.closed_trades.slice(0, 10).map(t => (
                <div key={t.id} className="flex items-center justify-between text-xs border-b border-border/20 pb-1 last:border-0">
                  <div className="flex items-center gap-2">
                    <span className={t.outcome === "win" ? "text-emerald-400" : "text-red-400"}>
                      {t.outcome === "win" ? "✓" : "✗"}
                    </span>
                    <span className="text-muted-foreground">{t.direction}</span>
                    <span className="text-muted-foreground">{t.strategy}</span>
                  </div>
                  <div className="flex gap-4">
                    <span className="font-mono">{t.entry_price != null ? t.entry_price.toFixed(2) : "—"} → {t.exit_price != null ? t.exit_price.toFixed(2) : "—"}</span>
                    <span className={pnlColor(t.pnl_usd)}>{t.pnl_usd >= 0 ? "+" : ""}{usd(t.pnl_usd)}</span>
                  </div>
                </div>
              ))}
            </div>
          </CollapsibleSection>
        </div>

      </div>
    </div>
  );

  // ── Section: Trading ───────────────────────────────────────────────────────

  const sectionTrading = (
    <div className="space-y-4">

      {/* Live Signal Center — terminal panel */}
      <ErrorBoundary label="LiveSignalCenter">
        <LiveSignalCenter />
      </ErrorBoundary>

      {/* Confidence Score Engine */}
      <ErrorBoundary label="ConfidenceScoreCard">
        <ConfidenceScoreCard />
      </ErrorBoundary>

      {/* Cooldown */}
      <div className={showCooldown ? "block" : "hidden"}>
        <Card className="border-amber-500/30 bg-amber-500/5 shadow-none">
          <CardHeader className="pb-2 flex flex-row items-center justify-between">
            <CardTitle className="text-xs text-amber-400 uppercase tracking-widest">Cooldown Active</CardTitle>
            <Timer className="w-4 h-4 text-amber-400" />
          </CardHeader>
          <CardContent className="text-sm">
            <div className="text-amber-300/90 mb-1">{cooldown?.reason}</div>
            <div className="text-xs text-amber-500/70">
              Expires: {cooldown?.expires_at
                ? new Date(cooldown.expires_at).toLocaleTimeString()
                : "unknown"}
            </div>
          </CardContent>
        </Card>
      </div>

      {/* Signal filters */}
      <ErrorBoundary label="SignalQuality">
        <MemoSignalQualityCard data={signalQuality} />
      </ErrorBoundary>

      {/* Cycle Decision */}
      <ErrorBoundary label="CycleDecisionPanel">
        <MemoCycleDecisionPanel data={cycleDecision} />
      </ErrorBoundary>

      {/* Trade Quality */}
      <ErrorBoundary label="TradeQualityPanel">
        <Suspense fallback={<PanelSkeleton />}>
          <TradeQualityPanel data={tradeQuality} />
        </Suspense>
      </ErrorBoundary>

      {/* Overtrading */}
      <ErrorBoundary label="OvertradingPanel">
        <Suspense fallback={<PanelSkeleton />}>
          <OvertradingPanel data={overtrading} />
        </Suspense>
      </ErrorBoundary>

      {/* Execution Analytics */}
      <ErrorBoundary label="ExecutionAnalyticsPanel">
        <Suspense fallback={<PanelSkeleton />}>
          <ExecutionAnalyticsPanel data={execAnalytics} />
        </Suspense>
      </ErrorBoundary>

      {/* Smart Trade Management Engine */}
      <ErrorBoundary label="SmartTradeManagementPanel">
        <Suspense fallback={<PanelSkeleton />}>
          <SmartTradeManagementPanel data={smartTradeManagement} />
        </Suspense>
      </ErrorBoundary>

      {/* Live Execution Intelligence Engine */}
      <ErrorBoundary label="ExecutionIntelligencePanel">
        <Suspense fallback={<PanelSkeleton />}>
          <ExecutionIntelligencePanel />
        </Suspense>
      </ErrorBoundary>

    </div>
  );

  // ── Section: Risk ──────────────────────────────────────────────────────────

  const sectionRisk = (
    <div className="space-y-4">
      <div className={showCooldown ? "block" : "hidden"}>
        <Card className="border-amber-500/30 bg-amber-500/5 shadow-none">
          <CardHeader className="pb-2 flex flex-row items-center justify-between">
            <CardTitle className="text-xs text-amber-400 uppercase tracking-widest">Cooldown Active</CardTitle>
            <Timer className="w-4 h-4 text-amber-400" />
          </CardHeader>
          <CardContent className="text-sm">
            <div className="text-amber-300/90 mb-1">{cooldown?.reason}</div>
            <div className="text-xs text-amber-500/70">
              Expires: {cooldown?.expires_at
                ? new Date(cooldown.expires_at).toLocaleTimeString()
                : "unknown"}
            </div>
          </CardContent>
        </Card>
      </div>
      <ErrorBoundary label="RiskDashboard">
        <MemoRiskDashboard risk={risk} riskConfig={riskConfig} onSaveConfig={updateRiskConfig} />
      </ErrorBoundary>
      <ErrorBoundary label="LiveMarketRiskPanel">
        <LiveMarketRiskPanel />
      </ErrorBoundary>
    </div>
  );

  // ── Section: AI Engine ────────────────────────────────────────────────────

  const sectionAi = (
    <div className="space-y-4">
      <ErrorBoundary label="ConfidenceScoreCard">
        <ConfidenceScoreCard />
      </ErrorBoundary>
      <ErrorBoundary label="AiStatus">
        <MemoAiStatus data={aiState} />
      </ErrorBoundary>
      <ErrorBoundary label="AdaptiveStatus">
        <MemoAdaptiveStatus data={adaptive} />
      </ErrorBoundary>
      <ErrorBoundary label="AdaptiveOptimizationPanel">
        <Suspense fallback={<PanelSkeleton />}>
          <AdaptiveOptimizationPanel data={optimization} onRunOptimization={runOptimization} />
        </Suspense>
      </ErrorBoundary>
    </div>
  );

  // ── Section: Analytics ────────────────────────────────────────────────────

  const sectionAnalytics = (
    <div className="space-y-4">
      <ErrorBoundary label="AnalyticsDashboard">
        <Suspense fallback={<PanelSkeleton />}>
          <AnalyticsDashboard
            analytics={analytics}
            backtest={backtest}
            onRunBacktest={runBacktest}
          />
        </Suspense>
      </ErrorBoundary>
    </div>
  );

  // ── Section: Forward Testing ──────────────────────────────────────────────

  const sectionForwardTesting = (
    <div className="space-y-4">
      <ErrorBoundary label="ForwardTestingPanel">
        <Suspense fallback={<PanelSkeleton />}>
          <ForwardTestingPanel data={forwardTesting} onRefresh={refreshForwardTest} />
        </Suspense>
      </ErrorBoundary>
    </div>
  );

  // ── Section: Backtesting ──────────────────────────────────────────────────

  const sectionBacktesting = (
    <div className="space-y-4">
      <p className="text-xs text-muted-foreground px-1">
        Run and review backtests against historical XAUUSD data via the Analytics panel below.
      </p>
      <ErrorBoundary label="AnalyticsDashboard-backtest">
        <Suspense fallback={<PanelSkeleton />}>
          <AnalyticsDashboard
            analytics={analytics}
            backtest={backtest}
            onRunBacktest={runBacktest}
          />
        </Suspense>
      </ErrorBoundary>
    </div>
  );

  // ── Section: Calibration ──────────────────────────────────────────────────

  const sectionCalibration = (
    <div className="space-y-4">
      <ErrorBoundary label="AiCalibrationPanel">
        <Suspense fallback={<PanelSkeleton />}>
          <AiCalibrationPanel data={calibration} onRunCalibration={runCalibration} />
        </Suspense>
      </ErrorBoundary>
    </div>
  );

  // ── Section: MT5 ─────────────────────────────────────────────────────────

  const sectionMt5 = (
    <div className="space-y-4">
      <ErrorBoundary label="Mt5Status">
        <MemoMt5StatusCard mt5={mt5Status} onCheck={checkMt5} />
      </ErrorBoundary>
      <ErrorBoundary label="EnvHealth">
        <MemoEnvHealthCard envHealth={envHealth} />
      </ErrorBoundary>
    </div>
  );

  // ── Section: Signals ─────────────────────────────────────────────────────

  const sectionSignals = (
    <div className="space-y-4">
      <ErrorBoundary label="SignalsPanel">
        <SignalsPanel />
      </ErrorBoundary>
    </div>
  );

  // ── Section: Recovery Logs ────────────────────────────────────────────────

  const sectionLogs = (
    <div className="space-y-4">
      <ErrorBoundary label="StabilityDashboard">
        <MemoStabilityDashboard data={stability} onClearSafeMode={clearSafeMode} />
      </ErrorBoundary>
      <ErrorBoundary label="ActivityTimeline">
        <MemoActivityTimeline events={activityLog} />
      </ErrorBoundary>
    </div>
  );

  // ── Section: Settings ─────────────────────────────────────────────────────

  const sectionSettings = (
    <div className="space-y-4">
      <MemoSetupWizard setup={setup} onSave={saveSetup} onValidate={validateSetup} />
      <ErrorBoundary label="EnvHealth">
        <MemoEnvHealthCard envHealth={envHealth} />
      </ErrorBoundary>
    </div>
  );

  // ── Section router ────────────────────────────────────────────────────────

  const sectionContent: Record<Section, React.ReactNode> = {
    "dashboard":       sectionDashboard,
    "trading":         sectionTrading,
    "signals":         sectionSignals,
    "risk":            sectionRisk,
    "ai":              sectionAi,
    "analytics":       sectionAnalytics,
    "forward-testing": sectionForwardTesting,
    "backtesting":     sectionBacktesting,
    "calibration":     sectionCalibration,
    "mt5":             sectionMt5,
    "logs":            sectionLogs,
    "settings":        sectionSettings,
  };

  return (
    <div className="min-h-screen bg-background text-foreground pb-12 selection:bg-primary/30">
      <main className="container mx-auto px-4 pt-5">
        {/* Section heading */}
        <div className="mb-4 flex items-center justify-between">
          <div className="flex items-center gap-3">
            <div className={runtime ? "flex items-center gap-2" : "hidden"}>
              <Badge variant="outline"
                className={`rounded-sm text-[10px] uppercase px-1.5 py-0 ${getHealthColor(runtime?.health)}`}>
                {runtime?.health}
              </Badge>
              <span className="text-xs text-muted-foreground hidden sm:inline">
                {runtime?.status ?? ""}
              </span>
            </div>
          </div>
          <div className="flex items-center gap-3 text-xs text-muted-foreground">
            <span className={`flex items-center gap-1 ${runtime ? "" : "hidden"}`}>
              <Clock className="w-3 h-3" /> {runtime?.uptime ?? ""}
            </span>
            <span className="flex items-center gap-1">
              <RefreshCcw className="w-3 h-3" />
              {lastRefreshed ? format(lastRefreshed, "HH:mm:ss") : "--:--:--"}
            </span>
          </div>
        </div>

        {/* Active section */}
        {sectionContent[activeSection]}
      </main>
    </div>
  );
}
