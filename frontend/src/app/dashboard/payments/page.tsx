"use client";

import { useEffect, useState } from "react";

import { ErrorState, LoadingState } from "@/components/shared/states";
import { PaymentHistoryList } from "@/components/payments/payment-history-list";
import { Button } from "@/components/ui/button";
import { paymentsApi, type PaginatedResponse } from "@/lib/payments-api";
import { ApiError } from "@/types/auth";
import type { PaymentHistoryItem } from "@/types/payments";

/**
 * The customer's own payments, newest first, with the state the backend
 * gives each one. Every row opens that payment's page; paying (or checking
 * a payment) happens on the project's payment page. Nothing here is worked
 * out in the browser — an amount, a state, a reference is shown as sent —
 * and only the signed-in customer's payments ever reach this page: the
 * backend scopes the list to them.
 */
export default function PaymentsPage() {
  // The backend serves the list a page at a time, so the whole response is
  // kept: its `next`/`previous` say whether there is another page, and its
  // `count` is the total across all of them.
  const [list, setList] = useState<PaginatedResponse<PaymentHistoryItem> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let cancelled = false;
    paymentsApi
      .getHistory(page)
      .then((res) => {
        if (!cancelled) setList(res);
      })
      .catch((err) => {
        if (cancelled) return;
        // The history got shorter while the customer was on its last page,
        // so that page no longer exists. Show the first page, not an error.
        if (err instanceof ApiError && err.status === 404 && page > 1) {
          setPage(1);
          return;
        }
        setError(err instanceof ApiError ? err.message : "Couldn't load your payments.");
      });
    return () => {
      cancelled = true;
    };
  }, [page, reloadKey]);

  const goToPage = (next: number) => {
    setList(null);
    setError(null);
    setPage(next);
  };

  const retry = () => {
    setList(null);
    setError(null);
    setReloadKey((key) => key + 1);
  };

  if (error) return <ErrorState message={error} onRetry={retry} />;
  if (!list) return <LoadingState label="Loading your payments…" />;

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-foreground">Payments</h1>
        <p className="text-muted-foreground">Every advance and final payment across your projects.</p>
      </div>
      <PaymentHistoryList payments={list.results} />
      {(list.previous || list.next) && (
        <nav aria-label="Payments pages" className="flex flex-wrap items-center justify-between gap-2">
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
