import Link from "next/link";
import { ArrowLeft } from "lucide-react";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { formatMoney } from "@/lib/utils";
import type { CustomerPaymentDetail } from "@/types/payments";
import { PaymentStateBadge } from "./payment-state-badge";

function formatDateTime(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString() : "—";
}

/**
 * One payment, in full, for the customer who made it: the phase, its
 * amount and the state the backend gives it, every attempt at paying it
 * and any refunds. Everything shown is the backend's. The failure reason
 * appears only while the payment is shown as failed — a payment that went
 * on to succeed carries none, and one under review is not "failed". No
 * identifier here is more than a customer would quote to support: no
 * signature, no gateway payload, no internal note.
 */
export function CustomerPaymentDetailView({ payment }: { payment: CustomerPaymentDetail }) {
  const reference = payment.attempts.find((attempt) => attempt.payment_reference)?.payment_reference ?? null;

  return (
    <div className="space-y-6" data-testid="customer-payment-detail">
      <div>
        <Button variant="ghost" size="sm" asChild className="mb-2 -ml-2">
          <Link href="/dashboard/payments">
            <ArrowLeft className="mr-1.5 h-3.5 w-3.5" /> All payments
          </Link>
        </Button>
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-2xl font-semibold tracking-tight text-foreground">{payment.phase_display}</h1>
          <PaymentStateBadge state={payment.display_state} label={payment.display_state_display} />
        </div>
        <p className="break-words text-muted-foreground">{payment.website_name}</p>
      </div>

      {payment.display_state === "FAILED" && payment.failure_reason && (
        <Alert variant="destructive">
          <AlertDescription className="break-words">{payment.failure_reason}</AlertDescription>
        </Alert>
      )}
      {payment.display_state === "RECONCILIATION_REQUIRED" && (
        <Alert role="status">
          <AlertDescription>
            This payment is being checked with our payment provider. You don&apos;t need to do anything, and please
            don&apos;t pay again — it will be updated here as soon as it is confirmed.
          </AlertDescription>
        </Alert>
      )}

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Payment</CardTitle>
        </CardHeader>
        <CardContent>
          <dl className="grid grid-cols-1 gap-4 text-sm sm:grid-cols-2">
            <div className="min-w-0">
              <dt className="text-xs uppercase tracking-wide text-muted-foreground">Amount</dt>
              <dd className="mt-1 break-words text-lg font-semibold text-foreground">
                {formatMoney(payment.amount, payment.currency)}
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs uppercase tracking-wide text-muted-foreground">Project</dt>
              <dd className="mt-1 break-words text-foreground">
                {payment.website_name} · {payment.project_status}
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs uppercase tracking-wide text-muted-foreground">Started</dt>
              <dd className="mt-1 text-foreground">{formatDateTime(payment.created_at)}</dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs uppercase tracking-wide text-muted-foreground">Paid on</dt>
              <dd className="mt-1 text-foreground">{payment.is_paid ? formatDateTime(payment.captured_at) : "—"}</dd>
            </div>
            {reference && (
              <div className="min-w-0 sm:col-span-2">
                <dt className="text-xs uppercase tracking-wide text-muted-foreground">Payment reference</dt>
                <dd className="mt-1 break-all font-mono text-xs text-foreground">{reference}</dd>
              </div>
            )}
          </dl>
          <Button variant="outline" size="sm" asChild className="mt-4">
            <Link href={`/bookings/${payment.booking_id}/payment`}>Go to this project&apos;s payments</Link>
          </Button>
        </CardContent>
      </Card>

      <section aria-label="Attempts" className="space-y-2">
        <h2 className="text-sm font-semibold text-foreground">Attempts</h2>
        {payment.attempts.length === 0 ? (
          <p className="text-sm text-muted-foreground">No payment has been attempted yet.</p>
        ) : (
          <ul className="space-y-2">
            {payment.attempts.map((attempt) => (
              <li key={attempt.id} className="min-w-0 rounded-md border border-border p-3 text-sm">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="min-w-0 break-all font-mono text-xs text-foreground">{attempt.razorpay_order_id}</span>
                  <span className="min-w-0 break-words text-foreground">{formatMoney(attempt.amount, attempt.currency)}</span>
                </div>
                <p className="mt-1 text-muted-foreground">
                  {attempt.status_display} · {formatDateTime(attempt.created_at)}
                </p>
                {attempt.payment_reference && (
                  <p className="mt-1 break-words text-xs text-muted-foreground">
                    Payment reference <span className="break-all font-mono text-foreground">{attempt.payment_reference}</span>
                  </p>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>

      {payment.refunds.length > 0 && (
        <section aria-label="Refunds" className="space-y-2">
          <h2 className="text-sm font-semibold text-foreground">Refunds</h2>
          <ul className="space-y-2">
            {payment.refunds.map((refund) => (
              <li key={refund.id} className="min-w-0 rounded-md border border-border p-3 text-sm">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="min-w-0 break-words text-foreground">{formatMoney(refund.amount, payment.currency)}</span>
                  <span className="text-muted-foreground">{refund.status_display}</span>
                </div>
                <p className="mt-1 text-muted-foreground">
                  {refund.processed_at
                    ? `Processed ${formatDateTime(refund.processed_at)}`
                    : `Requested ${formatDateTime(refund.created_at)}`}
                </p>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
