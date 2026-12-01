import { connection } from "next/server";
import { API_URL } from "@/lib/api";

// Gemini's reading of the newest closed candle: /api/analyze?symbol=XAUUSD&tf=15m, passed through from the private API
// (web/api.py /analysis). The API caches one answer per candle and caps requests per day, so repeat clicks are free.
const TFS = new Set(["5m", "15m", "1h"]);

export async function GET(request: Request) {
  await connection();   // request-time only: never prerendered or cached
  const query = new URL(request.url).searchParams;
  const symbol = (query.get("symbol") ?? "").toUpperCase();
  const tf = TFS.has(query.get("tf") ?? "") ? (query.get("tf") as string) : "15m";
  if (!/^[A-Z0-9]{3,20}$/.test(symbol)) return Response.json({ status: "bad_request", detail: "symbol is required" }, { status: 400 });
  try {
    const response = await fetch(`${API_URL}/analysis/${symbol}?tf=${tf}`, { cache: "no-store", signal: AbortSignal.timeout(120_000) });
    return new Response(await response.text(), { status: response.status, headers: { "Content-Type": "application/json" } });
  } catch {
    return Response.json({ status: "unavailable", detail: "API unavailable" }, { status: 503 });
  }
}
