import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

/**
 * Merges Tailwind class names safely, resolving conflicting utility
 * classes (e.g. "p-2" vs "p-4") in favor of the last one supplied.
 * Standard shadcn/ui helper — every future shadcn component expects
 * this exact export at "@/lib/utils".
 */
export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/**
 * Validates a `next` redirect target pulled from a query string.
 * Only same-origin relative paths are accepted — the moment a login
 * (or login-adjacent) page starts honoring caller-supplied redirect
 * targets, it becomes a classic open-redirect vector unless every
 * value is checked. Rejects anything that isn't a plain path
 * ("https://evil.com", "javascript:...", a bare "evil.com"),
 * protocol-relative URLs ("//evil.com", which browsers resolve
 * against the current scheme as if it were absolute), and backslash
 * variants ("/\evil.com") that some browsers normalize into
 * protocol-relative URLs before navigating. Callers pick the fallback
 * so each call site stays explicit about what happens on a miss.
 */
export function getSafeRedirect(next: string | null | undefined, fallback: string): string {
  if (!next) return fallback;
  if (!next.startsWith("/") || next.startsWith("//") || next.includes("\\")) {
    return fallback;
  }
  return next;
}

/**
 * The one way a money amount is shown anywhere in the app. Amounts
 * arrive from the backend as decimal strings ("1000.00") already in
 * the currency named alongside them, so this only formats — it never
 * converts or recalculates (the payment pages' rule: display
 * backend-provided figures, never derive them).
 *
 * Intl supplies the right symbol and grouping for every ISO 4217
 * code the backend can send (₹, $, €, £, A$, CA$ …) instead of the
 * hand-rolled "INR → ₹, anything else → code" that four components
 * each carried their own, slightly different copy of, and that two
 * package views short-circuited with a literal "$". Always two
 * decimals: these are payable amounts, not marketing round numbers.
 * An unparseable amount or an unknown currency code falls back to
 * showing exactly what was received rather than throwing in render.
 */
export function formatMoney(amount: string | number, currency: string, locale?: string): string {
  const value = typeof amount === "number" ? amount : Number(amount);
  if (!Number.isFinite(value)) return `${currency} ${amount}`.trim();
  try {
    return new Intl.NumberFormat(locale, {
      style: "currency",
      currency,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(value);
  } catch {
    return `${currency} ${value.toFixed(2)}`;
  }
}