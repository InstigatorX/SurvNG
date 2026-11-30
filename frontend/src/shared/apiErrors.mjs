// Readable text for an API error body. FastAPI sends a string detail for
// errors the handler raises, and a list of {loc, msg} items when the request
// body fails validation; both should reach the person, not a bare status.
export function apiErrorDetail(payload, fallback) {
  const detail = payload?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    const messages = detail.map((item) => {
      const text = typeof item === "string" ? item : item?.msg || item?.message || "";
      const message = String(text).replace(/^Value error, /, "").trim();
      if (!message) return "";
      // "body" is where FastAPI found the payload, not a field the person set.
      const location = (Array.isArray(item?.loc) ? item.loc : [])
        .filter((part, index) => !(index === 0 && part === "body"))
        .join(" › ");
      return location ? `${location}: ${message}` : message;
    }).filter(Boolean);
    if (messages.length) return messages.join("; ");
  }
  if (detail && typeof detail === "object" && typeof detail.message === "string" && detail.message.trim()) return detail.message;
  return fallback;
}
