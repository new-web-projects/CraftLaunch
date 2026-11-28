"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { CreditCard } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { paymentsApi } from "@/lib/payments-api";
import { formatMoney } from "@/lib/utils";
import { isFullPaymentSummary, type AnyPaymentSummary, type DeveloperPaymentSummary } from "@/types/payments";
import { PaymentStateBadge } from "./payment-state-badge";

interface ProjectPaymentPanelProps {
  bookingId: string;
  /** Whether to offer the link to the project's payment page: customers
   * and admins have one; an assigned developer does not. */
  showPaymentsLink: boolean;
}

/** The developer's slice of a project's payments: whether each phase is
 * paid — what they need to know whether work may start or a delivery be
 * accepted — and nothing else. There is no amount here to show: the
 * backend never sends one to a developer. */
function DeveloperView({ summary }: { summary: DeveloperPaymentSummary }) {
  return (
    <div className="space-y-3" data-testid="developer-payment-status">
      <Badge variant="outline">{summary.project_payment_status_display}</Badge>
      <dl className="grid grid-cols-2 gap-3 text-sm">
        <div>
          <dt className="text-xs uppercase tracking-wide text-muted-foreground">Advance</dt>
          <dd className="mt-1 text-foreground">{summary.is_advance_captured ? "Paid" : "Not paid yet"}</dd>
        </div>
        <div>
          <dt className="text-xs uppercase tracking-wide text-muted-foreground">Final</dt>
          <dd className="mt-1 text-foreground">{summary.is_final_captured ? "Paid" : "Not paid yet"}</dd>
        </div>
      </dl>
      {!summary.work_eligible && (
        <p className="text-sm text-muted-foreground">
          The customer&apos;s advance payment hasn&apos;t been verified yet. Work can start once it has.
        </p>
      )}
    </div>
  );
}

/**
 * A project's payment position, as a compact card for the project page —
 * the backend's own figures and states, in the shape the backend decided
 * this viewer may have. The two shapes are told apart by what came back,
 * not by who the page believes is signed in: a response without amounts
 * is rendered without them.
 *
 * It only reads. Paying, and checking a payment with Razorpay, happen on
 * the project's payment page.
 */
export function ProjectPaymentPanel({ bookingId, showPaymentsLink }: ProjectPaymentPanelProps) {
  const [summary, setSummary] = useState<AnyPaymentSummary | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    paymentsApi
      .getSummary<AnyPaymentSummary>(bookingId)
      .then((result) => {
        if (!cancelled) setSummary(result);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [bookingId]);

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Payments</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {failed && <p className="text-sm text-muted-foreground">Payment status isn&apos;t available right now.</p>}
        {!failed && !summary && <p className="text-sm text-muted-foreground">Loading payment status…</p>}
        {summary &&
          (isFullPaymentSummary(summary) ? (
            <div className="space-y-3" data-testid="project-payment-status">
              <Badge variant="outline">{summary.project_payment_status_display}</Badge>
              <dl className="grid grid-cols-1 gap-3 text-sm min-[420px]:grid-cols-2">
                <div className="min-w-0">
                  <dt className="text-xs uppercase tracking-wide text-muted-foreground">Paid</dt>
                  <dd className="mt-1 break-words font-medium text-foreground">
                    {formatMoney(summary.amount_paid, summary.currency)}
                  </dd>
                </div>
                <div className="min-w-0">
                  <dt className="text-xs uppercase tracking-wide text-muted-foreground">Remaining balance</dt>
                  <dd className="mt-1 break-words font-medium text-foreground">
                    {formatMoney(summary.amount_due, summary.currency)}
                  </dd>
                </div>
                <div className="min-w-0">
                  <dt className="text-xs uppercase tracking-wide text-muted-foreground">Advance</dt>
                  <dd className="mt-1">
                    <PaymentStateBadge state={summary.advance_state} label={summary.advance_state_display} />
                  </dd>
                </div>
                <div className="min-w-0">
                  <dt className="text-xs uppercase tracking-wide text-muted-foreground">Final</dt>
                  <dd className="mt-1">
                    <PaymentStateBadge state={summary.final_state} label={summary.final_state_display} />
                  </dd>
                </div>
              </dl>
            </div>
          ) : (
            <DeveloperView summary={summary} />
          ))}
        {showPaymentsLink && (
          <Button variant="outline" className="w-full" asChild>
            <Link href={`/bookings/${bookingId}/payment`}>
              <CreditCard className="mr-1.5 h-3.5 w-3.5" /> View Payments
            </Link>
          </Button>
        )}
      </CardContent>
    </Card>
  );
}
