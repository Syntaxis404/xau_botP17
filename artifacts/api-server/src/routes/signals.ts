import { Router, type IRouter } from "express";
import fs from "fs";
import path from "path";

const router: IRouter = Router();

const BOT_DIR        = path.resolve(process.cwd(), "../../python-app");
const SIGNALS_FILE   = path.join(BOT_DIR, "trades", "signals_log.json");
const SIG_CFG_FILE   = path.join(BOT_DIR, "trades", "signal_config.json");

function readJson(file: string): Record<string, unknown> {
  try {
    return JSON.parse(fs.readFileSync(file, "utf-8")) as Record<string, unknown>;
  } catch {
    return {};
  }
}

function writeJson(file: string, data: Record<string, unknown>): void {
  const tmp = file + ".tmp";
  fs.writeFileSync(tmp, JSON.stringify(data, null, 2));
  fs.renameSync(tmp, file);
}

const FALLBACK_STATS = {
  total_analyzed:  0,
  total_sent:      0,
  total_active:    0,
  total_hit_tp:    0,
  total_hit_sl:    0,
  total_expired:   0,
  winrate:         null,
  avg_confidence:  null,
  last_signal_at:  null,
};

/**
 * GET /signals
 * Full signal log: stats + recent + active signals.
 */
router.get("/signals", (_req, res) => {
  const store = readJson(SIGNALS_FILE);
  const signals = (store["signals"] as unknown[]) ?? [];
  const stats   = (store["stats"]   as Record<string, unknown>) ?? FALLBACK_STATS;

  const sent   = (signals as Array<Record<string, unknown>>).filter(s => s["sent"]);
  const active = sent.filter(s => s["status"] === "active");
  const recent = [...sent].reverse().slice(0, 20);

  const cfg = readJson(SIG_CFG_FILE);

  return res.json({
    available:       signals.length > 0,
    stats,
    active_signals:  active,
    recent_signals:  recent,
    config: {
      signals_enabled: cfg["signals_enabled"] ?? true,
      min_confidence:  cfg["min_confidence"]  ?? 70,
    },
  });
});

/**
 * GET /signals/active
 * Only the currently active (open) signals.
 */
router.get("/signals/active", (_req, res) => {
  const store   = readJson(SIGNALS_FILE);
  const signals = (store["signals"] as Array<Record<string, unknown>>) ?? [];
  const active  = signals.filter(s => s["sent"] && s["status"] === "active");
  return res.json({ active_signals: active, count: active.length });
});

/**
 * GET /signals/stats
 * Aggregated performance stats only.
 */
router.get("/signals/stats", (_req, res) => {
  const store = readJson(SIGNALS_FILE);
  return res.json((store["stats"] as Record<string, unknown>) ?? FALLBACK_STATS);
});

/**
 * POST /signals/config
 * Update runtime signal configuration.
 * Body: { signals_enabled?: boolean, min_confidence?: number }
 */
router.post("/signals/config", (req, res) => {
  const body = req.body as Record<string, unknown>;
  const cfg  = readJson(SIG_CFG_FILE);

  if (typeof body["signals_enabled"] === "boolean") {
    cfg["signals_enabled"] = body["signals_enabled"];
  }
  if (typeof body["min_confidence"] === "number") {
    const val = Number(body["min_confidence"]);
    if (val >= 0 && val <= 100) cfg["min_confidence"] = val;
  }

  try {
    writeJson(SIG_CFG_FILE, cfg);
    return res.json({ ok: true, config: cfg });
  } catch (err) {
    return res.status(500).json({ ok: false, error: String(err) });
  }
});

export default router;
