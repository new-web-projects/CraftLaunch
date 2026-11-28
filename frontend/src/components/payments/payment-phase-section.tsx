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
import type {
  Payment,
  PaymentDisplayState,
  PaymentPhase,
  PaymentRefreshResponse,
  RazorpayCheckoutSuccessResponse,
} from "@/types/payments";
import { isPendingState, PaymentStateBadge } from "./payment-state-badge";

type FlowState = "idle" | "opening" | "verifying" | "checking";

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
  /** The state the summary gives this phase (`advance_state` /
   * `final_state`) and its ready-to-show name. Shown until this phase's own
   * payment record has been read — and when there is none yet — and,
   * because the section reads that record again whenever this changes, it
   * keeps the section in step with a page that is refreshing. */
  state?: PaymentDisplayState;
  stateLabel?: string;
  /** Something happened here that the backend's summary should reflect (a
   * payment was verified, a check found it settled): the page reads it
   * again. */
  onChanged: () => void;
  /** Asks the backend to look at the customer's orders with Razorpay (the
   * secure refresh) and applies what it finds to the page. Absent for a
   * viewer who can't ask (an admin): "Check Status" then only reads the
   * payment's recorded state again. Resolves with how the check went. */
  onRefresh?: () => Promise<PaymentRefreshResponse["result"] | void>;
}

/**
 * The actual "pay" flow for one phase. Handles every UX case the spec
 * calls out: closing checkout without paying, a network interruption
 * mid-verify, duplicate clicks, and "payment completed but the
 * verification response didn't come back" — that last one is why a
 * verify failure never says "payment failed" outright; only the
 * backend's own recorded state is ever treated as authoritative.
 *
 * What is shown, and whether Pay Now is offered, is the backend's call
 * from start to finish: the state comes from the payment record's
 * `display_state` (or the summary's), "paid" from its `is_paid`, and
 * whether paying is allowed from the summary's `canPay` / `blockedReason`.
 * This component decides only what to *render* for each combination. It
 * never reports a payment, and nothing Razorpay's checkout hands back is
 * believed: it is forwarded to the backend, which checks it with Razorpay.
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
  state,
  stateLabel,
  onChanged,
  onRefresh,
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
    // On mount (including a browser refresh mid-flow) — and again whenever
    // the summary's state for this phase changes — ask the backend what
    // actually happened, rather than assuming "idle/never started" or
    // trusting what was read a while ago.
    let current = true;
    getStatus(bookingId)
      .then((next) => {
        if (current) setPayment(next);
      })
      .catch(() => undefined);
    return () => {
      current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bookingId, phase, state]);

  /** Reads this phase's payment from the backend again and shows it. */
  const reread = async (): Promise<Payment | null> => {
    const next = await getStatus(bookingId);
    setPayment(next);
    return next;
  };

  const handleCheckStatus = async () => {
    if (flowRef.current !== "idle") return;
    moveTo("checking");
    try {
      // The secure refresh first — the backend asks Razorpay, and what it
      // learns goes through the same state machine the webhook uses — then
      // this phase's own record, as the books now stand.
      const outcome = await onRefresh?.();
      const next = await reread();
      if (outcome && outcome.status === "unavailable") {
        setError(
          "We couldn't reach our payment provider just now, so nothing was updated. Please try again in a moment."
        );
      } else if (next?.is_paid) {
        setError(null);
        setDismissedNotice(false);
        onChanged();
      }
    } catch {
      setError("Couldn't check the payment status. Please try again in a moment.");
    } finally {
      moveTo("idle");
    }
  };

  const handleCheckoutSuccess = async (result: RazorpayCheckoutSuccessResponse) => {
    moveTo("verifying");
    try {
      const verified = await verify(bookingId, result);
      setPayment(verified);
      setError(null);
      setDismissedNotice(false);
      moveTo("idle");
      onChanged();
    } catch {
      // A verify call can fail two very different ways: the backend
      // genuinely rejected it (bad signature, amount mismatch — a
      // real failure), or the request itself never completed
      // (network interruption) even though Razorpay's side may have
      // gone through. Either way, don't tell the customer the
      // payment failed — only the backend's own recorded state is
      // authoritative. So ask it to look (it checks with Razorpay and
      // answers from its own books), and leave "Check Status" in view.
      moveTo("idle");
      setError(
        "We couldn't confirm your payment right away. If you completed checkout, use \"Check Status\" below rather than paying again."
      );
      void (async () => {
        try {
          await onRefresh?.();
        } catch {
          // The page's own "Check Status" is still there.
        }
        try {
          await reread();
        } catch {
          // Likewise.
        }
      })();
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

  // What this phase is, by the backend's own words: its payment record's
  // `display_state` once that has been read, the summary's until then.
  const recordedState: PaymentDisplayState | null = payment ? payment.display_state : (state ?? null);
  // "Paid" is the backend's call (`is_paid`: captured, or only partly
  // refunded afterwards) — not a comparison against a status here. If the
  // two fields it sent ever disagreed, money received wins: the worst a
  // wrong guess here could do is offer a second payment for a phase that
  // is already paid.
  const isPaid = payment?.is_paid === true || recordedState === "PAID";
  const shownState: PaymentDisplayState | null = isPaid ? "PAID" : recordedState;
  const shownLabel = isPaid && recordedState !== "PAID" ? undefined : payment ? payment.display_state_display : stateLabel;

  const isInFlight = flowState !== "idle";
  // These all read `shownState`, which is already "PAID" whenever money was
  // received — so a paid phase is never also pending, under review, failed
  // or cancelled, and none of them needs to rule that out again.
  const isPending = isPendingState(shownState);
  const isUnderReview = shownState === "RECONCILIATION_REQUIRED";
  const isFailed = shownState === "FAILED";
  const isCancelled = shownState === "CANCELLED";
  const isRetry = isFailed || isCancelled;
  // Money may already be on its way, or be under review: don't invite a
  // second payment whatever `canPay` says. (A paid phase renders its own
  // branch below, which has no buttons at all.)
  const offerPay = canPay && !isPending && !isUnderReview;
  // A payment that is still unsettled can be resolved whether or not a
  // *new* payment is currently allowed (e.g. the gateway was switched off
  // after the customer paid), so Check Status doesn't depend on canPay.
  const showCheckStatus = isPending || dismissedNotice || Boolean(error);

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle className="text-base">{label}</CardTitle>
          {shownState && <PaymentStateBadge state={shownState} label={shownLabel} />}
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        <p className="break-words text-2xl font-semibold text-foreground">{formatMoney(amount, currency)}</p>

        {error && (
          <Alert variant="destructive">
            <AlertDescription className="break-words">{error}</AlertDescription>
          </Alert>
        )}
        {dismissedNotice && !error && !isPaid && (
          <Alert>
            <AlertDescription className="break-words">
              Checkout was closed before the payment was confirmed. You can try again, or use &quot;Check Status&quot; if
              you did complete it.
            </AlertDescription>
          </Alert>
        )}
        {isPending && !error && !dismissedNotice && (
          <Alert role="status">
            <AlertDescription className="break-words">
              {shownState === "PROCESSING"
                ? "Your payment is being processed. Please don't pay again — this page updates on its own, and you can use \"Check Status\" to look again."
                : "We've received your payment and are verifying it with our payment provider. Please don't pay again — this page updates on its own once it's confirmed."}
            </AlertDescription>
          </Alert>
        )}
        {isUnderReview && (
          <Alert role="status">
            <AlertDescription className="break-words">
              This payment is being checked with our payment provider. You don&apos;t need to do anything, and please
              don&apos;t pay again — it will be updated here as soon as it is confirmed.
            </AlertDescription>
          </Alert>
        )}
        {isFailed && !error && !dismissedNotice && (
          <p className="break-words text-sm text-muted-foreground">
            The last attempt didn&apos;t go through.
            {payment?.failure_reason ? ` ${payment.failure_reason}` : ""}
            {canPay ? " You can try again." : ""}
          </p>
        )}
        {isCancelled && !error && !dismissedNotice && (
          <p className="break-words text-sm text-muted-foreground">
            That attempt was cancelled.{canPay ? " You can try again." : ""}
          </p>
        )}

        {isPaid ? (
          <p className="break-words text-sm text-emerald-600 dark:text-emerald-400">
            Payment received{payment?.captured_at ? ` on ${new Date(payment.captured_at).toLocaleDateString()}` : ""}.
          </p>
        ) : (
          <>
            {!canPay && <p className="break-words text-sm text-muted-foreground">{blockedReason ?? "Not available yet."}</p>}
            {(offerPay || showCheckStatus) && (
              <div className="flex flex-wrap gap-2">
                {offerPay && (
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
