"use client";

import { useEffect, useRef, useState } from "react";
import { RefreshCw } from "lucide-react";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useAuth } from "@/contexts/auth-context";
import { paymentsApi } from "@/lib/payments-api";
import { openRazorpayCheckout } from "@/lib/razorpay-checkout";
import { formatMoney } from "@/lib/utils";
import type { Payment, PaymentPhase, RazorpayCheckoutSuccessResponse } from "@/types/payments";
import { PaymentStatusBadge } from "./payment-status-badge";

type FlowState = "idle" | "opening" | "verifying" | "checking";

/** Statuses where an earlier attempt ended without a capture and the
 * customer can simply pay again (the backend allows a new order). */
const RETRYABLE_STATUSES = new Set(["FAILED", "VERIFICATION_FAILED", "CANCELLED", "EXPIRED"]);

interface PaymentPhaseSectionProps {
  bookingId: string;
  phase: PaymentPhase;
  label: string;
  amount: string;
  currency: string;
  /** From the backend's payment summary (`advance_can_pay` /
   * `final_can_pay`): whether Pay Now should be offered. */
  canPay: boolean;
  /** From the summary (`*_blocked_reason`): why not, when `canPay` is
   * false. Shown as-is. */
  blockedReason: string | null;
  websiteName: string;
  onCaptured: () => void;
}

/**
 * The actual "pay" flow for one phase. Handles every UX case the spec
 * calls out: closing checkout without paying, a network interruption
 * mid-verify, duplicate clicks, and "payment completed but the
 * verification response didn't come back" — that last one is why a
 * verify failure never says "payment failed" outright; only the
 * backend's own recorded status (fetched via Check Status) is ever
 * treated as authoritative.
 *
 * Whether the customer may pay at all is not decided here: the page
 * passes the backend's `canPay` / `blockedReason` for this phase. This
 * component only decides what to *render* for each combination of that
 * and the payment's recorded status.
 */
export function PaymentPhaseSection({
  bookingId,
  phase,
  label,
  amount,
  currency,
  canPay,
  blockedReason,
  websiteName,
  onCaptured,
}: PaymentPhaseSectionProps) {
  const { user } = useAuth();
  const [payment, setPayment] = useState<Payment | null>(null);
  const [flowState, setFlowState] = useState<FlowState>("idle");
  const [error, setError] = useState<string | null>(null);
  const [dismissedNotice, setDismissedNotice] = useState(false);

  // The current flow state, readable synchronously. React state lags a
  // render behind, which is enough room for a fast double-click to
  // start two orders' worth of checkout, and for Razorpay's "modal
  // dismissed" callback — which can arrive right after a successful
  // payment — to be mistaken for "the customer walked away" while we
  // are still verifying that very payment.
  const flowRef = useRef<FlowState>("idle");
  const moveTo = (next: FlowState) => {
    flowRef.current = next;
    setFlowState(next);
  };

  const getStatus = phase === "ADVANCE_PAYMENT" ? paymentsApi.getAdvanceStatus : paymentsApi.getFinalStatus;
  const createOrder = phase === "ADVANCE_PAYMENT" ? paymentsApi.createAdvanceOrder : paymentsApi.createFinalOrder;
  const verify = phase === "ADVANCE_PAYMENT" ? paymentsApi.verifyAdvancePayment : paymentsApi.verifyFinalPayment;

  useEffect(() => {
    // On mount (including a browser refresh mid-flow) — always ask
    // the backend what actually happened, rather than assuming
    // "idle/never started".
    getStatus(bookingId).then(setPayment).catch(() => undefined);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bookingId, phase]);

  const handleCheckStatus = () => {
    if (flowRef.current !== "idle") return;
    moveTo("checking");
    getStatus(bookingId)
      .then((p) => {
        setPayment(p);
        if (p?.is_paid) {
          setError(null);
          setDismissedNotice(false);
          onCaptured();
        }
      })
      .catch(() => setError("Couldn't check the payment status. Please try again in a moment."))
      .finally(() => moveTo("idle"));
  };

  const handleCheckoutSuccess = async (result: RazorpayCheckoutSuccessResponse) => {
    moveTo("verifying");
    try {
      const verified = await verify(bookingId, result);
      setPayment(verified);
      setError(null);
      setDismissedNotice(false);
      moveTo("idle");
      onCaptured();
    } catch {
      // A verify call can fail two very different ways: the backend
      // genuinely rejected it (bad signature, amount mismatch — a
      // real failure), or the request itself never completed
      // (network interruption) even though Razorpay's side may have
      // gone through. Either way, don't tell the customer the
      // payment failed — only the backend's own recorded status,
      // fetched via Check Status, is authoritative.
      moveTo("idle");
      setError(
        "We couldn't confirm your payment right away. If you completed checkout, use \"Check Status\" below rather than paying again."
      );
      getStatus(bookingId).then(setPayment).catch(() => undefined);
    }
  };

  const handlePayNow = async () => {
    if (flowRef.current !== "idle") return; // duplicate click
    setError(null);
    setDismissedNotice(false);
    moveTo("opening");
    try {
      const order = await createOrder(bookingId);
      await openRazorpayCheckout({
        order,
        name: "CraftLaunch",
        description: `${label} — ${websiteName}`,
        customerName: user?.username,
        customerEmail: user?.email,
        onSuccess: handleCheckoutSuccess,
        onDismiss: () => {
          if (flowRef.current === "verifying") return; // a payment is being confirmed — not a walk-away
          moveTo("idle");
          setDismissedNotice(true);
        },
      });
    } catch (err) {
      moveTo("idle");
      setError(err instanceof Error ? err.message : "Couldn't start the payment. Please try again.");
    }
  };

  // "Paid" is the backend's call (`is_paid`: captured, or only partly
  // refunded afterwards) — not a comparison against one status here, which
  // would show a partly refunded phase as unpaid.
  const isPaid = payment?.is_paid === true;
  const isInFlight = flowState !== "idle";
  const isUnconfirmed = payment?.status === "PENDING" || payment?.status === "AUTHORIZED";
  const isRetry = payment !== null && RETRYABLE_STATUSES.has(payment.status);
  // An unconfirmed payment can be resolved whether or not a *new*
  // payment is currently allowed (e.g. the gateway was switched off
  // after the customer paid), so Check Status doesn't depend on canPay.
  const showCheckStatus = isUnconfirmed || dismissedNotice || Boolean(error);

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center justify-between">
          <CardTitle className="text-base">{label}</CardTitle>
          {payment && <PaymentStatusBadge status={payment.status} label={payment.status_display} />}
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        <p className="text-2xl font-semibold text-foreground">{formatMoney(amount, currency)}</p>

        {error && (
          <Alert variant="destructive">
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
        {dismissedNotice && !error && (
          <Alert>
            <AlertDescription>
              Checkout was closed before the payment was confirmed. You can try again, or use &quot;Check Status&quot; if
              you did complete it.
            </AlertDescription>
          </Alert>
        )}
        {isRetry && !error && !dismissedNotice && (
          <p className="text-sm text-muted-foreground">The last attempt didn&apos;t go through. You can try again.</p>
        )}

        {isPaid ? (
          <p className="text-sm text-emerald-600 dark:text-emerald-400">
            Payment received{payment?.captured_at ? ` on ${new Date(payment.captured_at).toLocaleDateString()}` : ""}.
          </p>
        ) : (
          <>
            {!canPay && <p className="text-sm text-muted-foreground">{blockedReason ?? "Not available yet."}</p>}
            {(canPay || showCheckStatus) && (
              <div className="flex flex-wrap gap-2">
                {canPay && (
                  <Button onClick={handlePayNow} disabled={isInFlight}>
                    {flowState === "opening"
                      ? "Opening…"
                      : flowState === "verifying"
                        ? "Confirming payment…"
                        : isRetry
                          ? "Try Again"
                          : "Pay Now"}
                  </Button>
                )}
                {showCheckStatus && (
                  <Button variant="outline" onClick={handleCheckStatus} disabled={isInFlight}>
                    <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                    {flowState === "checking" ? "Checking…" : "Check Status"}
                  </Button>
                )}
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}