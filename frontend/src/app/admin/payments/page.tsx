"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { ChevronDown, ChevronUp, ExternalLink, Receipt } from "lucide-react";

import { AdminPaymentDetailPanel } from "@/components/payments/admin-payment-detail";
import { PaymentStateBadge } from "@/components/payments/payment-state-badge";
import { PaymentStatusBadge } from "@/components/payments/payment-status-badge";
import { ReconciliationOverviewPanel } from "@/components/payments/reconciliation-overview-panel";
import { EmptyState, ErrorState, LoadingState } from "@/components/shared/states";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { paymentsApi, type AdminPaymentFilters, type PaginatedResponse } from "@/lib/payments-api";
import { formatMoney } from "@/lib/utils";
import { ApiError } from "@/types/auth";
import type { AdminOutcome, AdminPayment, PaymentPhase } from "@/types/payments";

type PhaseFilter = PaymentPhase | "";
/** "refunded" is a status of its own, not one of the backend's outcomes
 * (a refund is something that happens to money already received). */
type OutcomeFilter = AdminOutcome | "refunded" | "";

const PHASE_FILTERS: { label: string; value: PhaseFilter }[] = [
  { label: "All phases", value: "" },
  { label: "Advance", value: "ADVANCE_PAYMENT" },
  { label: "Final", value: "FINAL_PAYMENT" },
];

const OUTCOME_FILTERS: { label: string; value: OutcomeFilter }[] = [
  { label: "All", value: "" },
  { label: "Successful", value: "successful" },
  { label: "Failed", value: "failed" },
  { label: "Pending", value: "pending" },
  { label: "Verification failed", value: "verification_failed" },
  { label: "Reconciliation required", value: "reconciliation_required" },
  { label: "Refunded", value: "refunded" },
];

/** The two filter groups combine: "Final" + "Failed" is the failed final
 * payments. Each is evaluated by the backend; the page filters nothing
 * itself. */
function toApiFilters(phase: PhaseFilter, outcome: OutcomeFilter, page: number): AdminPaymentFilters | undefined {
  const filters: AdminPaymentFilters = {};
  if (phase) filters.phase = phase;
  if (outcome === "refunded") filters.status = "REFUNDED";
  else if (outcome) filters.outcome = outcome;
  if (page > 1) filters.page = page;
  return Object.keys(filters).length ? filters : undefined;
}

function FilterChips<T extends string>({
  label,
  options,
  value,
  onChange,
}: {
  label: string;
  options: { label: string; value: T }[];
  value: T;
  onChange: (next: T) => void;
}) {
  return (
    <div role="group" aria-label={label} className="flex flex-wrap items-center gap-2">
      <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">{label}</span>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          onClick={() => onChange(option.value)}
          aria-pressed={value === option.value}
          className={`rounded-full px-3 py-1 text-sm transition-colors ${
            value === option.value
              ? "bg-primary text-primary-foreground"
              : "bg-secondary text-secondary-foreground hover:bg-secondary/80"
          }`}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}

function formatDateTime(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString() : "—";
}

function Identifier({ label, value }: { label: string; value: string | null }) {
  return (
    <div className="min-w-0">
      <dt className="text-[11px] uppercase tracking-wide text-muted-foreground">{label}</dt>
      <dd className="truncate font-mono text-xs text-foreground" title={value ?? undefined}>
        {value ?? "—"}
      </dd>
    </div>
  );
}

export default function AdminPaymentsPage() {
  // The backend serves the list a page at a time, so the whole response is
  // kept: its `next`/`previous` say whether there is another page, and its
  // `count` is the total across all of them.
  const [list, setList] = useState<PaginatedResponse<AdminPayment> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [phase, setPhase] = useState<PhaseFilter>("");
  const [outcome, setOutcome] = useState<OutcomeFilter>("");
  const [page, setPage] = useState(1);
  const [reloadKey, setReloadKey] = useState(0);
  // Bumped when an action in an opened row may have changed what the
  // reconciliation panel counts.
  const [overviewKey, setOverviewKey] = useState(0);
  const [openId, setOpenId] = useState<string | null>(null);
  const payments = list?.results ?? null;

  useEffect(() => {
    let cancelled = false;
    paymentsApi
      .adminListPayments(toApiFilters(phase, outcome, page))
      .then((res) => {
        if (!cancelled) setList(res);
      })
      .catch((err) => {
        if (cancelled) return;
        // The list got shorter while the admin was on its last page, so
        // that page no longer exists. Show the first page, not an error.
        if (err instanceof ApiError && err.status === 404 && page > 1) {
          setPage(1);
          return;
        }
        setError(err instanceof ApiError ? err.message : "Couldn't load payments.");
      });
    return () => {
      cancelled = true;
    };
  }, [phase, outcome, page, reloadKey]);

  const startOver = () => {
    setList(null);
    setError(null);
    setOpenId(null);
    setPage(1);
  };

  const changePhase = (next: PhaseFilter) => {
    if (next === phase) return;
    startOver();
    setPhase(next);
  };

  const changeOutcome = (next: OutcomeFilter) => {
    if (next === outcome) return;
    startOver();
    setOutcome(next);
  };

  const goToPage = (next: number) => {
    setList(null);
    setError(null);
    setOpenId(null);
    setPage(next);
  };

  const retry = () => {
    setList(null);
    setError(null);
    setReloadKey((key) => key + 1);
  };

  // An action in an opened row (a check against Razorpay, a review sign-off)
  // changed that payment — show its new state in the list straight away,
  // without a reload that would collapse the row the admin is reading.
  const handleChanged = (updated: AdminPayment) => {
    setList(
      (current) =>
        current && {
          ...current,
          results: current.results.map((p) => (p.id === updated.id ? { ...p, ...updated } : p)),
        }
    );
    setOverviewKey((key) => key + 1);
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-foreground">Payments</h1>
        <p className="text-muted-foreground">
          Financial records are never edited here. Open a payment to see its Razorpay orders, refunds and audit trail,
          to check it against Razorpay, or to sign off one that was marked for review — each of those is recorded in
          the audit trail.
        </p>
      </div>

      <ReconciliationOverviewPanel reloadKey={overviewKey} onShow={changeOutcome} />

      <div className="space-y-3">
        <FilterChips label="Phase" options={PHASE_FILTERS} value={phase} onChange={changePhase} />
        <FilterChips label="Outcome" options={OUTCOME_FILTERS} value={outcome} onChange={changeOutcome} />
      </div>

      {error && <ErrorState message={error} onRetry={retry} />}
      {!error && !payments && <LoadingState label="Loading payments…" />}
      {!error && payments && payments.length === 0 && (
        <EmptyState
          icon={Receipt}
          title="No payments found"
          description={
            outcome === "reconciliation_required"
              ? "No payment is waiting for review."
              : "No payments match this filter."
          }
        />
      )}
      {!error && payments && payments.length > 0 && (
        <div className="space-y-2">
          {payments.map((payment) => {
            const isOpen = openId === payment.id;
            return (
              <Card key={payment.id}>
                <CardContent className="space-y-4 py-4">
                  <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <p className="min-w-0 break-words font-medium text-foreground">{payment.website_name}</p>
                        <Badge variant="outline" className="text-xs">
                          {payment.phase_display}
                        </Badge>
                        {payment.needs_review && <Badge variant="destructive">Needs review</Badge>}
                      </div>
                      <p className="min-w-0 break-words text-sm text-muted-foreground">
                        {payment.customer.full_name || payment.customer.username}
                        {payment.failure_reason && ` · ${payment.failure_reason}`}
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-3">
                      <p className="break-words font-semibold text-foreground">{formatMoney(payment.amount, payment.currency)}</p>
                      <PaymentStateBadge state={payment.display_state} label={payment.display_state_display} />
                      <PaymentStatusBadge status={payment.status} label={payment.status_display} />
                      <Button
                        variant="ghost"
                        size="sm"
                        aria-expanded={isOpen}
                        aria-label={`${isOpen ? "Hide" : "Show"} details for ${payment.website_name} — ${payment.phase_display}`}
                        onClick={() => setOpenId(isOpen ? null : payment.id)}
                      >
                        {isOpen ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
                        <span className="ml-1">Details</span>
                      </Button>
                      <Link
                        href={`/bookings/${payment.booking_id}/payment`}
                        className="text-muted-foreground hover:text-foreground"
                        title="View on booking"
                      >
                        <ExternalLink className="h-4 w-4" />
                      </Link>
                    </div>
                  </div>
                  <dl className="grid grid-cols-1 gap-x-4 gap-y-2 sm:grid-cols-2 lg:grid-cols-5">
                    <Identifier label="Internal transaction" value={payment.internal_transaction_id} />
                    <Identifier label="Razorpay order" value={payment.razorpay_order_id} />
                    <Identifier label="Razorpay payment" value={payment.razorpay_payment_id} />
                    <div className="min-w-0">
                      <dt className="text-[11px] uppercase tracking-wide text-muted-foreground">Created</dt>
                      <dd className="text-xs text-foreground">{formatDateTime(payment.created_at)}</dd>
                    </div>
                    <div className="min-w-0">
                      <dt className="text-[11px] uppercase tracking-wide text-muted-foreground">Captured</dt>
                      <dd className="text-xs text-foreground">{formatDateTime(payment.captured_at)}</dd>
                    </div>
                  </dl>
                  {isOpen && <AdminPaymentDetailPanel paymentId={payment.id} onChanged={handleChanged} />}
                </CardContent>
              </Card>
            );
          })}
        </div>
      )}
      {!error && list && (list.previous || list.next) && (
        <nav aria-label="Payments pages" className="flex items-center justify-between gap-2">
          <p className="text-sm text-muted-foreground">
            {list.count} payments · Page {page}
          </p>
          <div className="flex gap-2">
            <Button variant="outline" size="sm" disabled={!list.previous} onClick={() => goToPage(page - 1)}>
              Previous
            </Button>
            <Button variant="outline" size="sm" disabled={!list.next} onClick={() => goToPage(page + 1)}>
              Next
            </Button>
          </div>
        </nav>
      )}
    </div>
  );
}
