import { formatBytes } from "../shared/format.js";

export function signedBytes(value) {
  if (!Number.isFinite(value)) return "—";
  return (value > 0 ? "+" : value < 0 ? "−" : "") + formatBytes(Math.abs(value));
}

export function growthForecast(file) {
  if (file.trend === "insufficient") return `Insufficient history · ${file.history_hours} of 168 hourly samples`;
  if (file.trend === "no_consistent_growth") return "No consistent growth over the last seven days.";
  if (!Number.isFinite(file.days_to_full)) return "Forecast unavailable.";
  const days = file.days_to_full;
  const time = days < 1 ? "under a day" : days > 365 ? "over a year"
    : `about ${days} ${days === 1 ? "day" : "days"}`;
  return `At its seven-day growth rate this file could use the remaining space in ${time}. Assumes all other disk use stays level.`;
}
