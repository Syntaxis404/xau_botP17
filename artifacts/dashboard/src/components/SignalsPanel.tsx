// ─────────────────────────────────────────────────────────────────────────────
// SignalsPanel — SIGNALS_ONLY mode dashboard.
//
// Polls /api/signals every 5 s and shows:
//   · Stats banner (total sent, active, TP, SL, winrate)
//   · Active signals list
//   · Recent signals history table
// ─────────────────────────────────────────────────────────────────────────────

import { useState, useEffect, useCallback } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Radio, RefreshCcw, TrendingUp, TrendingDown,
  CheckCircle2, XCircle, Clock, Target, ShieldAlert,
} from "lucide-react";

// ── Types ─────────────────────────────────────────────────────────────────────

interface SignalRecord {
  id:           number;
  timestamp:    string;
  symbol:       string;
  direction:    "BUY" | "SELL";
  entry_price:  number;
  stop_loss:    number;
  take_profit:  number;
  sl_pts:       number;
  tp_pts:       number;
  rr_ratio:     number | null;
  atr:          number;
  lot:          number;
  confidence:   number;
  quality:      string;
  score:        number;
  eq_score:     number | null;
  strategy:     string | null;
  session:      string;
  regime:       string;
  volatility:   string;
  reasons:      string[];
  status:       "active" | "hit_tp" | "hit_sl" | "expired";
  outcome_price: number | null;
  outcome_at:   string | null;
  sent:         boolean;
}

interface SignalStats {
  total_analyzed:  number;
  total_sent:      number;
  total_active:    number;
  total_hit_tp:    number;
  total_hit_sl:    number;
  total_expired:   number;
  winrate:         number | null;
  avg_confidence:  number | null;
  last_signal_at:  string | null;
}

interface SignalsData {
  available:       boolean;
  stats:           SignalStats;
  active_signals:  SignalRecord[];
  recent_signals:  SignalRecord[];
  config: {
    signals_enabled: boolean;
    min_confidence:  number;
  };
}

// ── Helpers ───────────────────────────────────────────────────────────────────

const QUALITY_STYLE: Record<string, string> = {
  EXTREME: "bg-orange-500/15 text-orange-400 border-orange-500/30",
  HIGH:    "bg-amber-500/15  text-amber-400  border-amber-500/30",
  MEDIUM:  "bg-yellow-500/15 text-yellow-400 border-yellow-500/30",
  LOW:     "bg-gray-500/15   text-gray-400   border-gray-500/30",
};

const STATUS_STYLE: Record<string, string> = {
  active:  "bg-blue-500/15  text-blue-400  border-blue-500/30",
  hit_tp:  "bg-emerald-500/15 text-emerald-400 border-emerald-500/30",
  hit_sl:  "bg-red-500/15   text-red-400   border-red-500/30",
  expired: "bg-gray-500/15  text-gray-400  border-gray-500/30",
};

const STATUS_LABEL: Record<string, string> = {
  active:  "Active",
  hit_tp:  "TP Hit",
  hit_sl:  "SL Hit",
  expired: "Expired",
};

function directionColor(dir: string) {
  return dir === "BUY" ? "text-emerald-400" : "text-red-400";
}

function confidenceColor(c: number) {
  if (c >= 85) return "text-orange-400";
  if (c >= 70) return "text-amber-400";
  if (c >= 50) return "text-yellow-400";
  return "text-gray-400";
}

function shortTs(ts: string) {
  if (!ts) return "—";
  return ts.slice(0, 16).replace("T", " ");
}

// ── Stats card ────────────────────────────────────────────────────────────────

function StatsRow({ stats, enabled }: { stats: SignalStats; enabled: boolean }) {
  const winrate = stats.winrate != null ? `${stats.winrate.toFixed(1)}%` : "—";
  const avgConf = stats.avg_confidence != null ? `${stats.avg_confidence.toFixed(0)}%` : "—";

  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
      {/* Signals enabled indicator */}
      <Card className="border-border/50 bg-card/50 shadow-none">
        <CardContent className="pt-4 pb-3">
          <div className="text-[10px] text-muted-foreground uppercase tracking-widest mb-1">Mode</div>
          <div className={`text-sm font-semibold flex items-center gap-1 ${enabled ? "text-emerald-400" : "text-gray-400"}`}>
            <Radio className="w-3 h-3" />
            {enabled ? "Active" : "Paused"}
          </div>
        </CardContent>
      </Card>

      <Card className="border-border/50 bg-card/50 shadow-none">
        <CardContent className="pt-4 pb-3">
          <div className="text-[10px] text-muted-foreground uppercase tracking-widest mb-1">Signals Sent</div>
          <div className="text-lg font-bold text-white">{stats.total_sent}</div>
          <div className="text-[10px] text-muted-foreground">{stats.total_analyzed} analyzed</div>
        </CardContent>
      </Card>

      <Card className="border-border/50 bg-card/50 shadow-none">
        <CardContent className="pt-4 pb-3">
          <div className="text-[10px] text-muted-foreground uppercase tracking-widest mb-1">Active</div>
          <div className="text-lg font-bold text-blue-400">{stats.total_active}</div>
          <div className="text-[10px] text-muted-foreground">open signals</div>
        </CardContent>
      </Card>

      <Card className="border-border/50 bg-card/50 shadow-none">
        <CardContent className="pt-4 pb-3">
          <div className="text-[10px] text-muted-foreground uppercase tracking-widest mb-1">Win Rate</div>
          <div className={`text-lg font-bold ${
            stats.winrate == null ? "text-gray-400"
            : stats.winrate >= 55 ? "text-emerald-400"
            : stats.winrate >= 45 ? "text-amber-400"
            : "text-red-400"
          }`}>{winrate}</div>
          <div className="text-[10px] text-muted-foreground">
            {stats.total_hit_tp}W / {stats.total_hit_sl}L
          </div>
        </CardContent>
      </Card>

      <Card className="border-border/50 bg-card/50 shadow-none">
        <CardContent className="pt-4 pb-3">
          <div className="text-[10px] text-muted-foreground uppercase tracking-widest mb-1">Avg Confidence</div>
          <div className={`text-lg font-bold ${confidenceColor(stats.avg_confidence ?? 0)}`}>{avgConf}</div>
          <div className="text-[10px] text-muted-foreground">composite</div>
        </CardContent>
      </Card>

      <Card className="border-border/50 bg-card/50 shadow-none">
        <CardContent className="pt-4 pb-3">
          <div className="text-[10px] text-muted-foreground uppercase tracking-widest mb-1">Expired</div>
          <div className="text-lg font-bold text-gray-400">{stats.total_expired}</div>
          <div className="text-[10px] text-muted-foreground">no outcome</div>
        </CardContent>
      </Card>
    </div>
  );
}

// ── Active signal card ────────────────────────────────────────────────────────

function ActiveSignalCard({ sig }: { sig: SignalRecord }) {
  const DirIcon = sig.direction === "BUY" ? TrendingUp : TrendingDown;
  const slPts   = sig.sl_pts.toFixed(1);
  const tpPts   = sig.tp_pts.toFixed(1);
  const rr      = sig.rr_ratio != null ? `1:${sig.rr_ratio}` : "—";

  return (
    <Card className="border-border/50 bg-card/50 shadow-none">
      <CardContent className="pt-4">
        <div className="flex items-start justify-between mb-3">
          <div className="flex items-center gap-2">
            <DirIcon className={`w-4 h-4 ${directionColor(sig.direction)}`} />
            <span className={`font-bold ${directionColor(sig.direction)}`}>
              {sig.direction}
            </span>
            <span className="text-muted-foreground text-xs">{sig.symbol}</span>
            <span className="text-xs text-muted-foreground">#{sig.id}</span>
          </div>
          <div className="flex items-center gap-1.5">
            <Badge variant="outline" className={`text-[10px] ${QUALITY_STYLE[sig.quality] ?? QUALITY_STYLE.LOW}`}>
              {sig.quality}
            </Badge>
            <Badge variant="outline" className="text-[10px] bg-blue-500/15 text-blue-400 border-blue-500/30">
              ACTIVE
            </Badge>
          </div>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-sm mb-3">
          <div>
            <div className="text-[10px] text-muted-foreground uppercase tracking-widest">Entry</div>
            <div className="font-semibold text-white">{sig.entry_price.toFixed(2)}</div>
          </div>
          <div>
            <div className="text-[10px] text-muted-foreground uppercase tracking-widest">Stop Loss</div>
            <div className="font-semibold text-red-400">{sig.stop_loss.toFixed(2)}</div>
            <div className="text-[10px] text-muted-foreground">{slPts} pts</div>
          </div>
          <div>
            <div className="text-[10px] text-muted-foreground uppercase tracking-widest">Take Profit</div>
            <div className="font-semibold text-emerald-400">{sig.take_profit.toFixed(2)}</div>
            <div className="text-[10px] text-muted-foreground">{tpPts} pts</div>
          </div>
          <div>
            <div className="text-[10px] text-muted-foreground uppercase tracking-widest">R:R / Lot</div>
            <div className="font-semibold">{rr}</div>
            <div className="text-[10px] text-muted-foreground">{sig.lot} lots</div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-[10px] text-muted-foreground border-t border-border/30 pt-2">
          <span className={`font-semibold ${confidenceColor(sig.confidence)}`}>
            {sig.confidence.toFixed(0)}% conf
          </span>
          <span>·</span>
          <span>{sig.session}</span>
          <span>·</span>
          <span>{sig.regime}</span>
          {sig.strategy && <><span>·</span><span>{sig.strategy}</span></>}
          <span className="ml-auto">{shortTs(sig.timestamp)}</span>
        </div>
      </CardContent>
    </Card>
  );
}

// ── History row ───────────────────────────────────────────────────────────────

function SignalRow({ sig }: { sig: SignalRecord }) {
  const StatusIcon =
    sig.status === "hit_tp"  ? CheckCircle2
    : sig.status === "hit_sl" ? XCircle
    : sig.status === "active" ? Target
    : Clock;

  return (
    <tr className="border-b border-border/20 hover:bg-muted/5 transition-colors">
      <td className="py-2 px-3 text-xs text-muted-foreground">#{sig.id}</td>
      <td className="py-2 px-3">
        <span className={`text-xs font-semibold ${directionColor(sig.direction)}`}>
          {sig.direction}
        </span>
      </td>
      <td className="py-2 px-3 text-xs font-mono">{sig.entry_price.toFixed(2)}</td>
      <td className="py-2 px-3 text-xs font-mono text-red-400">{sig.stop_loss.toFixed(2)}</td>
      <td className="py-2 px-3 text-xs font-mono text-emerald-400">{sig.take_profit.toFixed(2)}</td>
      <td className="py-2 px-3">
        <Badge variant="outline" className={`text-[10px] ${QUALITY_STYLE[sig.quality] ?? QUALITY_STYLE.LOW}`}>
          {sig.quality}
        </Badge>
      </td>
      <td className="py-2 px-3">
        <span className={`text-xs font-semibold ${confidenceColor(sig.confidence)}`}>
          {sig.confidence.toFixed(0)}%
        </span>
      </td>
      <td className="py-2 px-3">
        <div className="flex items-center gap-1">
          <StatusIcon className={`w-3 h-3 ${
            sig.status === "hit_tp" ? "text-emerald-400"
            : sig.status === "hit_sl" ? "text-red-400"
            : sig.status === "active" ? "text-blue-400"
            : "text-gray-400"
          }`} />
          <Badge variant="outline" className={`text-[10px] ${STATUS_STYLE[sig.status] ?? STATUS_STYLE.expired}`}>
            {STATUS_LABEL[sig.status] ?? sig.status}
          </Badge>
        </div>
      </td>
      <td className="py-2 px-3 text-[10px] text-muted-foreground hidden md:table-cell">
        {shortTs(sig.timestamp)}
      </td>
    </tr>
  );
}

// ── Main component ────────────────────────────────────────────────────────────

export default function SignalsPanel() {
  const [data,    setData]    = useState<SignalsData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error,   setError]   = useState<string | null>(null);
  const [toggling, setToggling] = useState(false);

  const fetchData = useCallback(async () => {
    try {
      const resp = await fetch("/api/signals");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const json = await resp.json() as SignalsData;
      setData(json);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unknown error");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchData();
    const id = setInterval(() => { void fetchData(); }, 5_000);
    return () => clearInterval(id);
  }, [fetchData]);

  const toggleSignals = useCallback(async () => {
    if (!data) return;
    setToggling(true);
    try {
      const resp = await fetch("/api/signals/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ signals_enabled: !data.config.signals_enabled }),
      });
      if (resp.ok) await fetchData();
    } finally {
      setToggling(false);
    }
  }, [data, fetchData]);

  if (loading) {
    return (
      <div className="space-y-4">
        <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
          {Array.from({ length: 6 }).map((_, i) => (
            <Card key={i} className="border-border/50 bg-card/50 shadow-none">
              <CardContent className="pt-4 pb-3">
                <Skeleton className="h-14 w-full" />
              </CardContent>
            </Card>
          ))}
        </div>
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  if (error) {
    return (
      <Card className="border-amber-500/30 bg-amber-500/5 shadow-none">
        <CardContent className="pt-5 flex items-center gap-3 text-amber-400 text-sm">
          <ShieldAlert className="w-4 h-4 shrink-0" />
          <span>Signals API unavailable — {error}. The bot may not be running yet.</span>
          <Button variant="ghost" size="sm" onClick={() => void fetchData()} className="ml-auto text-amber-400">
            <RefreshCcw className="w-3 h-3" />
          </Button>
        </CardContent>
      </Card>
    );
  }

  const stats          = data?.stats ?? {} as SignalStats;
  const activeSignals  = data?.active_signals  ?? [];
  const recentSignals  = data?.recent_signals  ?? [];
  const enabled        = data?.config.signals_enabled ?? true;
  const minConf        = data?.config.min_confidence ?? 70;

  return (
    <div className="space-y-6">

      {/* Header row */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <Radio className="w-4 h-4 text-amber-400" />
          <h2 className="text-sm font-semibold uppercase tracking-widest text-muted-foreground">
            Signal Service
          </h2>
          <Badge variant="outline" className={`text-[10px] ml-1 ${enabled
            ? "bg-emerald-500/10 text-emerald-400 border-emerald-500/20"
            : "bg-gray-500/10 text-gray-400 border-gray-500/20"
          }`}>
            {enabled ? "SENDING" : "PAUSED"}
          </Badge>
        </div>
        <div className="flex items-center gap-2">
          <span className="text-[10px] text-muted-foreground">
            Min conf: <span className="text-foreground font-medium">{minConf}%</span>
          </span>
          <Button
            variant="outline" size="sm"
            onClick={() => void toggleSignals()}
            disabled={toggling}
            className="text-xs h-7"
          >
            {enabled ? "Pause Signals" : "Enable Signals"}
          </Button>
          <Button variant="ghost" size="sm" onClick={() => void fetchData()} className="h-7 w-7 p-0">
            <RefreshCcw className="w-3 h-3" />
          </Button>
        </div>
      </div>

      {/* Stats row */}
      <StatsRow stats={stats} enabled={enabled} />

      {/* Active signals */}
      {activeSignals.length > 0 && (
        <div className="space-y-3">
          <h3 className="text-xs font-semibold text-muted-foreground uppercase tracking-widest flex items-center gap-1.5">
            <span className="w-1.5 h-1.5 rounded-full bg-blue-400 animate-pulse" />
            Active Signals ({activeSignals.length})
          </h3>
          <div className="space-y-3">
            {activeSignals.map(sig => (
              <ActiveSignalCard key={sig.id} sig={sig} />
            ))}
          </div>
        </div>
      )}

      {/* No data state */}
      {!data?.available && activeSignals.length === 0 && (
        <Card className="border-border/40 bg-card/30 shadow-none">
          <CardContent className="pt-8 pb-8 text-center text-muted-foreground">
            <Radio className="w-8 h-8 mx-auto mb-3 opacity-30" />
            <div className="text-sm">No signals yet</div>
            <div className="text-xs mt-1">
              The bot will send signals here when a HIGH or EXTREME quality setup passes all filters.
            </div>
          </CardContent>
        </Card>
      )}

      {/* Recent signals history */}
      {recentSignals.length > 0 && (
        <div className="space-y-3">
          <h3 className="text-xs font-semibold text-muted-foreground uppercase tracking-widest">
            Recent Signals
          </h3>
          <Card className="border-border/50 bg-card/50 shadow-none overflow-hidden">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-border/30 bg-muted/20">
                    <th className="py-2 px-3 text-left text-[10px] font-semibold text-muted-foreground uppercase tracking-widest">#</th>
                    <th className="py-2 px-3 text-left text-[10px] font-semibold text-muted-foreground uppercase tracking-widest">Dir</th>
                    <th className="py-2 px-3 text-left text-[10px] font-semibold text-muted-foreground uppercase tracking-widest">Entry</th>
                    <th className="py-2 px-3 text-left text-[10px] font-semibold text-muted-foreground uppercase tracking-widest">SL</th>
                    <th className="py-2 px-3 text-left text-[10px] font-semibold text-muted-foreground uppercase tracking-widest">TP</th>
                    <th className="py-2 px-3 text-left text-[10px] font-semibold text-muted-foreground uppercase tracking-widest">Quality</th>
                    <th className="py-2 px-3 text-left text-[10px] font-semibold text-muted-foreground uppercase tracking-widest">Conf</th>
                    <th className="py-2 px-3 text-left text-[10px] font-semibold text-muted-foreground uppercase tracking-widest">Status</th>
                    <th className="py-2 px-3 text-left text-[10px] font-semibold text-muted-foreground uppercase tracking-widest hidden md:table-cell">Time</th>
                  </tr>
                </thead>
                <tbody>
                  {recentSignals.map(sig => (
                    <SignalRow key={sig.id} sig={sig} />
                  ))}
                </tbody>
              </table>
            </div>
          </Card>
        </div>
      )}
    </div>
  );
}
