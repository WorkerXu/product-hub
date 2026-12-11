export function formatDuration(value: number | string | null | undefined): string {
  const milliseconds = typeof value === "string" && value.trim() ? Number(value.trim().replace(/\s*ms$/i, "")) : value;
  if (typeof milliseconds !== "number" || !Number.isFinite(milliseconds) || milliseconds < 0) return "—";
  const wholeMs = Math.round(milliseconds);
  if (wholeMs < 1000) return `${wholeMs}ms`;

  const shortSeconds = Math.round(milliseconds / 100) / 10;
  if (shortSeconds < 60) return `${shortSeconds}s`;

  const seconds = Math.round(milliseconds / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainder = (seconds % 60).toString().padStart(2, "0");
  if (hours === 0) return `${minutes}m${remainder}s`;
  if (minutes === 0 && seconds % 60 === 0) return `${hours}h`;
  return `${hours}h${minutes.toString().padStart(2, "0")}m${remainder}s`;
}
