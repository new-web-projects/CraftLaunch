"use client";

import { useEffect, useState } from "react";
import { ShieldAlert } from "lucide-react";

import { ErrorState, LoadingState } from "@/components/shared/states";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { paymentsApi } from "@/lib/payments-api";
import { ApiError } from "@/types/auth";
import type { AdminOutcome, ReconciliationOverview } from "@/types/payments";

interface ReconciliationOverviewPanelProps {
  /** Changed by the page whenever an action (a check, a sign-off) may have
   * changed what is waiting, so the counts are read again. */
  reloadKey?: number;
  /** Narrow the list below to the payments behind a count. */
  onShow?: (outcome: AdminOutcome) => void;
}

function Figure({ label, value }: { label: string; value: number }) {
  return (
    <div>
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="text-sm font-medium text-foreground">{value}</dd>
    </div>
  );
}

/**
 * What is waiting for a person: payments the books and Razorpay disagree
 * about (split by whether the books count the money as received, and by
 * phase), payments whose verification failed, when a check last ran, and
 * the most recent findings behind the counts. Read-only — a disagreement
 * is flagged here and never corrected or hidden by the app; an admin looks
 * at each one and signs it off with a written note.
 */
export function ReconciliationOverviewPanel({ reloadKey = 0, onShow }: ReconciliationOverviewPanelProps) {
  const [overview, setOverview] = useState<ReconciliationOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [retryKey, setRetryKey] = useState(0);

  useEffect(() => {
    let cancelled = false;
    paymentsApi
      .adminReconciliationOverview()
      .then((result) => {
        if (!cancelled) {
          setOverview(result);
          setError(null);
        }
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof ApiError ? err.message : "Couldn't load the reconciliation summary.");
      });
    return () => {
      cancelled = true;
    };
  }, [reloadKey, retryKey]);

  return (
    <Card data-testid="reconciliation-overview">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <ShieldAlert className="h-4 w-4" /> Reconciliation
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4 text-sm">
        {error && (
          <ErrorState
            message={error}
            onRetry={() => {
              setError(null);
              setRetryKey((key) => key + 1);
            }}
          />
        )}
        {!error && !overview && <LoadingState label="Loading reconciliation summary…" />}
        {!error && overview && (
          <>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="font-medium text-foreground">
                    {overview.needs_review === 0
                      ? "Nothing is waiting for review."
                      : `${overview.needs_review} waiting for review`}
                  </p>
                  {overview.needs_review > 0 && onShow && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-auto max-w-full whitespace-normal py-2 text-left"
                      onClick={() => onShow("reconciliation_required")}
                    >
                      Show payments waiting for review
                    </Button>
                  )}
                </div>
                <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                  <Figure label="Money received" value={overview.needs_review_settled} />
                  <Figure label="Not paid" value={overview.needs_review_unsettled} />
                  <Figure label="Advance" value={overview.needs_review_advance} />
                  <Figure label="Final" value={overview.needs_review_final} />
                </dl>
              </div>
              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="font-medium text-foreground">{overview.verification_failed} failed verification</p>
                  {overview.verification_failed > 0 && onShow && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-auto max-w-full whitespace-normal py-2 text-left"
                      onClick={() => onShow("verification_failed")}
                    >
                      Show failed verifications
                    </Button>
                  )}
                </div>
                <p className="text-muted-foreground">
                  Last check:{" "}
                  {overview.last_checked_at ? new Date(overview.last_checked_at).toLocaleString() : "no check has run yet"}
                </p>
              </div>
            </div>

            <section aria-label="Recent findings" className="space-y-2">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Recent findings</h3>
              {overview.recent_findings.length === 0 ? (
                <p className="text-muted-foreground">No disagreement has been found.</p>
              ) : (
                <ol className="space-y-2">
                  {overview.recent_findings.map((finding) => (
                    <li key={finding.id} className="min-w-0 rounded-md bg-muted/40 px-3 py-2">
                      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
                        <span className="font-medium text-foreground">{finding.event_type_display}</span>
                        <span className="text-xs text-muted-foreground">
                          {new Date(finding.created_at).toLocaleString()}
                        </span>
                      </div>
                      <p className="break-words text-muted-foreground">{finding.description}</p>
                    </li>
                  ))}
                </ol>
              )}
            </section>
          </>
        )}
      </CardContent>
    </Card>
  );
}
