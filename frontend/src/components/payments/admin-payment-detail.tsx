"use client";

import { useEffect, useRef, useState } from "react";
import { AlertTriangle, RefreshCw } from "lucide-react";

import { ErrorState, LoadingState } from "@/components/shared/states";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { paymentsApi } from "@/lib/payments-api";
import { formatMoney } from "@/lib/utils";
import { ApiError } from "@/types/auth";
import type { AdminPaymentDetail, ReconcileFinding, ReconcileFindingCode, ReconcileResult } from "@/types/payments";
import { PaymentStateBadge } from "./payment-state-badge";

/** What each outcome of "check with Razorpay" means, keyed by the
 * backend's own result status. */
const RECONCILE_MESSAGES: Record<ReconcileResult["status"], string> = {
  match: "Matches Razorpay — no discrepancy found.",
  mismatch: "This payment doesn't match Razorpay. It has been marked for review.",
  fetch_failed: "Couldn't reach Razorpay, so nothing was checked and nothing was changed.",
  no_order: "There is no Razorpay order for this payment yet, so there is nothing to check.",
};

/** The six ways the books and Razorpay can disagree, named for an admin.
 * The backend's own sentence (`detail`) follows each, with the specifics. */
const FINDING_LABELS: Record<ReconcileFindingCode, string> = {
  internal_paid_razorpay_differs: "Recorded as paid here, but Razorpay disagrees",
  razorpay_captured_internal_pending: "Captured at Razorpay, but not yet paid here",
  amount_mismatch: "Amount differs from the order",
  currency_mismatch: "Currency differs from the order",
  missing_internal_transaction: "Razorpay captured a payment we have no record of",
  duplicate_transaction: "More than one captured payment (possible double charge)",
};

interface Notice {
  message: string;
  findings: ReconcileFinding[];
}

interface AdminPaymentDetailPanelProps {
  paymentId: string;
  /** Called with the fresh record after an action changed it, so the
   * list the panel sits in can show the new review state. */
  onChanged?: (payment: AdminPaymentDetail) => void;
}

type Action = "reconcile" | "resolve";

/**
 * One payment, opened up: its Razorpay orders, transactions and
 * refunds, its audit trail, and the two things an admin may do about
 * it. Neither edits the record — checking *records* what Razorpay says
 * (and marks a disagreement for review), and signing off a review
 * records who closed it and why. Both leave an audit event the panel
 * shows straight away.
 */
export function AdminPaymentDetailPanel({ paymentId, onChanged }: AdminPaymentDetailPanelProps) {
  const [detail, setDetail] = useState<AdminPaymentDetail | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState<Action | null>(null);
  const [note, setNote] = useState("");

  // Readable synchronously: state lags a render behind, which is enough
  // room for a double-click to send two requests.
  const busyRef = useRef<Action | null>(null);

  useEffect(() => {
    let cancelled = false;
    paymentsApi
      .adminGetPayment(paymentId)
      .then((payment) => {
        if (!cancelled) setDetail(payment);
      })
      .catch((err) => {
        if (!cancelled) setLoadError(err instanceof ApiError ? err.message : "Couldn't load this payment.");
      });
    return () => {
      cancelled = true;
    };
  }, [paymentId, reloadKey]);

  const retryLoad = () => {
    setLoadError(null);
    setReloadKey((key) => key + 1);
  };

  const run = async (action: Action, work: () => Promise<void>, failureMessage: string) => {
    if (busyRef.current) return;
    busyRef.current = action;
    setBusy(action);
    setActionError(null);
    setNotice(null);
    try {
      await work();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : failureMessage);
    } finally {
      busyRef.current = null;
      setBusy(null);
    }
  };

  const handleReconcile = () =>
    run(
      "reconcile",
      async () => {
        const { result, payment } = await paymentsApi.adminReconcilePayment(paymentId);
        setDetail(payment);
        setNotice({ message: RECONCILE_MESSAGES[result.status], findings: result.findings ?? [] });
        onChanged?.(payment);
      },
      "Couldn't check this payment with Razorpay."
    );

  const handleResolve = (event: React.FormEvent) => {
    event.preventDefault();
    const trimmed = note.trim();
    if (!trimmed) return;
    return run(
      "resolve",
      async () => {
        const payment = await paymentsApi.adminResolveReview(paymentId, trimmed);
        setDetail(payment);
        setNote("");
        setNotice({ message: "Review recorded.", findings: [] });
        onChanged?.(payment);
      },
      "Couldn't record the review."
    );
  };

  if (loadError) return <ErrorState message={loadError} onRetry={retryLoad} />;
  if (!detail) return <LoadingState label="Loading payment…" />;

  return (
    <div className="space-y-5 border-t border-border pt-4 text-sm" data-testid="admin-payment-detail">
      {detail.needs_review && (
        <Alert variant="destructive">
          <AlertTriangle />
          <div>
            <AlertTitle>Marked for review</AlertTitle>
            <AlertDescription>
              <p className="break-words">{detail.review_reason || "This payment disagrees with Razorpay."}</p>
              <form onSubmit={handleResolve} className="mt-3 space-y-2 text-foreground">
                <Label htmlFor={`review-note-${detail.id}`}>Review note</Label>
                <Textarea
                  id={`review-note-${detail.id}`}
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder="What did you check, and what was the outcome? (recorded in the audit trail)"
                  disabled={busy !== null}
                />
                <Button type="submit" size="sm" disabled={busy !== null || note.trim().length === 0}>
                  {busy === "resolve" ? "Saving…" : "Mark reviewed"}
                </Button>
              </form>
            </AlertDescription>
          </div>
        </Alert>
      )}

      {actionError && (
        <Alert variant="destructive">
          <AlertDescription>{actionError}</AlertDescription>
        </Alert>
      )}
      {notice && notice.findings.length === 0 && (
        <Alert variant="success" role="status">
          <AlertDescription>{notice.message}</AlertDescription>
        </Alert>
      )}
      {notice && notice.findings.length > 0 && (
        <Alert variant="destructive" role="status">
          <AlertTriangle />
          <div>
            <AlertTitle>{notice.message}</AlertTitle>
            <AlertDescription>
              <ul className="mt-1 list-disc space-y-1 pl-4">
                {notice.findings.map((finding, index) => (
                  <li key={`${finding.code}-${index}`} className="break-words">
                    <span className="font-medium">{FINDING_LABELS[finding.code] ?? finding.code}.</span> {finding.detail}
                  </li>
                ))}
              </ul>
              <p className="mt-2 text-xs">Nothing was changed or corrected. Each finding is recorded in the audit trail.</p>
            </AlertDescription>
          </div>
        </Alert>
      )}

      {/* A div, not a p: the badge is a div, and a div can't sit inside a p. */}
      <div className="flex flex-wrap items-center gap-2 text-muted-foreground">
        The customer sees this payment as
        <PaymentStateBadge state={detail.display_state} label={detail.display_state_display} />
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" onClick={handleReconcile} disabled={busy !== null}>
          <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
          {busy === "reconcile" ? "Checking…" : "Check with Razorpay"}
        </Button>
        <p className="text-xs text-muted-foreground">
          Compares this payment with Razorpay&apos;s own record. It never changes the payment.
        </p>
      </div>

      <section aria-label="Razorpay orders" className="space-y-2">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Razorpay orders</h3>
        {detail.orders.length === 0 ? (
          <p className="text-muted-foreground">No order has been created for this payment.</p>
        ) : (
          <ul className="space-y-2">
            {detail.orders.map((order) => (
              <li key={order.id} className="min-w-0 rounded-md border border-border p-3">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="min-w-0 break-all font-mono text-xs text-foreground">{order.razorpay_order_id}</span>
                  <Badge variant="outline">{order.status}</Badge>
                  <span className="text-muted-foreground">{formatMoney(order.amount, order.currency)}</span>
                </div>
                {order.transactions.length > 0 && (
                  <ul className="mt-2 space-y-1.5 border-l border-border pl-3">
                    {order.transactions.map((transaction) => (
                      <li key={transaction.id} className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="min-w-0 break-all font-mono text-xs text-foreground">{transaction.razorpay_payment_id}</span>
                          <Badge variant="outline">{transaction.status}</Badge>
                          {transaction.method && <span className="text-muted-foreground">{transaction.method}</span>}
                        </div>
                        {transaction.refunds.length > 0 && (
                          <ul className="mt-1 space-y-1 pl-3">
                            {transaction.refunds.map((refund) => (
                              <li key={refund.id} className="flex flex-wrap items-center gap-2 text-muted-foreground">
                                <span>Refund</span>
                                <span className="min-w-0 break-all font-mono text-xs">{refund.razorpay_refund_id ?? refund.id}</span>
                                <span>{formatMoney(refund.amount, order.currency)}</span>
                                <Badge variant="outline">{refund.status_display}</Badge>
                              </li>
                            ))}
                          </ul>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section aria-label="Audit trail" className="space-y-2">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Audit trail</h3>
        {detail.events.length === 0 ? (
          <p className="text-muted-foreground">Nothing has been recorded yet.</p>
        ) : (
          <ol className="space-y-2">
            {detail.events.map((event) => (
              <li key={event.id} className="min-w-0 rounded-md bg-muted/40 px-3 py-2">
                <div className="flex flex-wrap items-baseline justify-between gap-x-3">
                  <span className="font-medium text-foreground">{event.event_type_display}</span>
                  <span className="text-xs text-muted-foreground">{new Date(event.created_at).toLocaleString()}</span>
                </div>
                <p className="break-words text-muted-foreground">{event.description}</p>
                {event.actor && (
                  <p className="break-words text-xs text-muted-foreground">By {event.actor.full_name || event.actor.username}</p>
                )}
              </li>
            ))}
          </ol>
        )}
      </section>
    </div>
  );
}
