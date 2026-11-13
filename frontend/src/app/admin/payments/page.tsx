"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { ChevronDown, ChevronUp, ExternalLink, Receipt } from "lucide-react";

import { AdminPaymentDetailPanel } from "@/components/payments/admin-payment-detail";
import { PaymentStatusBadge } from "@/components/payments/payment-status-badge";
import { EmptyState, ErrorState, LoadingState } from "@/components/shared/states";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { paymentsApi, type AdminPaymentFilters, type PaginatedResponse } from "@/lib/payments-api";
import { formatMoney } from "@/lib/utils";
import { ApiError } from "@/types/auth";
import type { AdminPayment, PaymentStatus } from "@/types/payments";

type Filter = PaymentStatus | "" | "needs_review";

const FILTERS: { label: string; value: Filter }[] = [
  { label: "All", value: "" },
  { label: "Needs review", value: "needs_review" },
  { label: "Captured", value: "CAPTURED" },
  { label: "Failed", value: "FAILED" },
  { label: "Pending", value: "PENDING" },
  { label: "Verification Failed", value: "VERIFICATION_FAILED" },
  { label: "Refunded", value: "REFUNDED" },
];

function toApiFilters(filter: Filter, page: number): AdminPaymentFilters | undefined {
  const filters: AdminPaymentFilters = {};
  if (filter === "needs_review") filters.needsReview = true;
  else if (filter !== "") filters.status = filter;
  if (page > 1) filters.page = page;
  return Object.keys(filters).length ? filters : undefined;
}

export default function AdminPaymentsPage() {
  // The backend serves the list a page at a time, so the whole response is
  // kept: its `next`/`previous` say whether there is another page, and its
  // `count` is the total across all of them.
  const [list, setList] = useState<PaginatedResponse<AdminPayment> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<Filter>("");
  const [page, setPage] = useState(1);
  const [reloadKey, setReloadKey] = useState(0);
  const [openId, setOpenId] = useState<string | null>(null);
  const payments = list?.results ?? null;

  useEffect(() => {
    let cancelled = false;
    paymentsApi
      .adminListPayments(toApiFilters(filter, page))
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
  }, [filter, page, reloadKey]);

  const changeFilter = (next: Filter) => {
    if (next === filter) return;
    setList(null);
    setError(null);
    setOpenId(null);
    setPage(1);
    setFilter(next);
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

      <div className="flex flex-wrap gap-2">
        {FILTERS.map((option) => (
          <button
            key={option.value}
            type="button"
            onClick={() => changeFilter(option.value)}
            aria-pressed={filter === option.value}
            className={`rounded-full px-3 py-1 text-sm transition-colors ${
              filter === option.value
                ? "bg-primary text-primary-foreground"
                : "bg-secondary text-secondary-foreground hover:bg-secondary/80"
            }`}
          >
            {option.label}
          </button>
        ))}
      </div>

      {error && <ErrorState message={error} onRetry={retry} />}
      {!error && !payments && <LoadingState label="Loading payments…" />}
      {!error && payments && payments.length === 0 && (
        <EmptyState
          icon={Receipt}
          title="No payments found"
          description={
            filter === "needs_review" ? "No payment is waiting for review." : "No payments match this filter."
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
                        <p className="font-medium text-foreground">{payment.website_name}</p>
                        <Badge variant="outline" className="text-xs">
                          {payment.phase_display}
                        </Badge>
                        {payment.needs_review && <Badge variant="destructive">Needs review</Badge>}
                      </div>
                      <p className="text-sm text-muted-foreground">
                        {payment.customer.full_name || payment.customer.username} ·{" "}
                        {new Date(payment.created_at).toLocaleDateString()}
                        {payment.failure_reason && ` · ${payment.failure_reason}`}
                      </p>
                    </div>
                    <div className="flex items-center gap-3">
                      <p className="font-semibold text-foreground">{formatMoney(payment.amount, payment.currency)}</p>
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