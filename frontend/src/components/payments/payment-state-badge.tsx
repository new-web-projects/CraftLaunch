import { Badge } from "@/components/ui/badge";
import { cn } from "@/lib/utils";
import type { PaymentDisplayState } from "@/types/payments";

/**
 * The label each display state is shown under when the backend did not
 * send one of its own (every payment response carries
 * `display_state_display`, which wins).
 */
export const PAYMENT_STATE_LABELS: Record<PaymentDisplayState, string> = {
  NOT_DUE: "Not due",
  DUE: "Due",
  PROCESSING: "Processing",
  VERIFICATION_PENDING: "Verification pending",
  PAID: "Paid",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
  RECONCILIATION_REQUIRED: "Reconciliation required",
  REFUNDED: "Refunded",
};

const STATE_STYLES: Record<PaymentDisplayState, string> = {
  NOT_DUE: "bg-secondary text-secondary-foreground",
  DUE: "bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-300",
  PROCESSING: "bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300",
  VERIFICATION_PENDING: "bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300",
  PAID: "bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300",
  FAILED: "bg-red-100 text-red-800 dark:bg-red-950 dark:text-red-300",
  CANCELLED: "bg-secondary text-secondary-foreground",
  RECONCILIATION_REQUIRED: "bg-orange-100 text-orange-800 dark:bg-orange-950 dark:text-orange-300",
  REFUNDED: "bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-300",
};

/**
 * Money may be on its way: the page keeps asking the backend rather than
 * inviting the customer to pay again. (Mirrors lifecycle.is_pending_state
 * on the backend; the state itself is always the backend's call.)
 */
export function isPendingState(state: PaymentDisplayState | null | undefined): boolean {
  return state === "PROCESSING" || state === "VERIFICATION_PENDING";
}

/**
 * Shows a payment phase's state. It only ever *displays* what the backend
 * decided: "Paid" appears when — and only when — `state` is PAID, which
 * the backend sends for money it verified itself, never for anything a
 * browser reported. A state this build has never heard of is shown
 * neutrally with whatever label came with it, rather than guessed at.
 */
export function PaymentStateBadge({ state, label }: { state: PaymentDisplayState; label?: string }) {
  const known = state in STATE_STYLES;
  return (
    <Badge
      data-state={state}
      className={cn(known ? STATE_STYLES[state] : "bg-secondary text-secondary-foreground")}
    >
      {label || (known ? PAYMENT_STATE_LABELS[state] : String(state))}
    </Badge>
  );
}
