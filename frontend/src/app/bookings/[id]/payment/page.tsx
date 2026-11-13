"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import Link from "next/link";
import { ArrowLeft } from "lucide-react";

import { RequireAuth } from "@/components/auth/require-auth";
import { RequireRole } from "@/components/auth/require-role";
import { ErrorState, LoadingState } from "@/components/shared/states";
import { Button } from "@/components/ui/button";
import { bookingsApi } from "@/lib/bookings-api";
import { paymentsApi } from "@/lib/payments-api";
import { ApiError } from "@/types/auth";
import type { BookingDetail } from "@/types/bookings";
import type { ProjectPaymentSummary } from "@/types/payments";
import { PaymentSummaryCard } from "@/components/payments/payment-summary-card";
import { PaymentPhaseSection } from "@/components/payments/payment-phase-section";

function PaymentPageContent() {
  const params = useParams<{ id: string }>();
  const router = useRouter();

  const [booking, setBooking] = useState<BookingDetail | null>(null);
  const [summary, setSummary] = useState<ProjectPaymentSummary | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Kept in a ref so the loader below doesn't take the router as a
  // dependency: an effect that re-runs whenever `router` changes identity
  // would re-fetch on every render (and loop) the moment anything hands
  // back a fresh router object.
  const routerRef = useRef(router);
  useEffect(() => {
    routerRef.current = router;
  }, [router]);

  // One loader for both the first load and "Try again". Which phases
  // can be paid right now is *not* decided on this page: the summary
  // carries the backend's own answer (advance_can_pay / final_can_pay
  // and their reasons), computed by the same rules order creation
  // enforces. This page used to keep hardcoded lists of payable project
  // statuses with a comment saying they mirrored the backend — they had
  // drifted from it (they offered Pay on a completed project the
  // backend would refuse), which is the problem with keeping a copy.
  const fetchAll = useCallback(
    () =>
      Promise.all([bookingsApi.detail(params.id), paymentsApi.getSummary(params.id)])
        .then(([bookingRes, summaryRes]) => {
          setBooking(bookingRes);
          setSummary(summaryRes);
        })
        .catch((err) => {
          if (err instanceof ApiError && err.status === 404) {
            routerRef.current.replace("/unauthorized");
            return;
          }
          setError(err instanceof ApiError ? err.message : "Couldn't load payment details.");
        }),
    [params.id]
  );

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  const retry = () => {
    setError(null);
    fetchAll();
  };

  const refetchSummary = useCallback(() => {
    paymentsApi.getSummary(params.id).then(setSummary).catch(() => undefined);
  }, [params.id]);

  if (error) return <main className="mx-auto max-w-3xl px-6 py-12"><ErrorState message={error} onRetry={retry} /></main>;
  if (!booking || !summary) return <main className="mx-auto max-w-3xl px-6 py-12"><LoadingState label="Loading payment details…" /></main>;

  return (
    <main className="mx-auto max-w-3xl space-y-6 px-6 py-12">
      <div>
        <Button variant="ghost" size="sm" asChild className="mb-2 -ml-2">
          <Link href={`/bookings/${booking.id}`}>
            <ArrowLeft className="mr-1.5 h-3.5 w-3.5" /> Back to project
          </Link>
        </Button>
        <h1 className="text-2xl font-semibold tracking-tight text-foreground">Payments</h1>
        <p className="text-muted-foreground">{booking.website_name}</p>
      </div>

      <PaymentSummaryCard summary={summary} />

      <div className="grid gap-4 sm:grid-cols-2">
        <PaymentPhaseSection
          bookingId={booking.id}
          phase="ADVANCE_PAYMENT"
          label="Advance Payment"
          amount={summary.advance_amount}
          currency={summary.currency}
          canPay={summary.advance_can_pay}
          blockedReason={summary.advance_blocked_reason}
          websiteName={booking.website_name}
          onCaptured={refetchSummary}
        />
        <PaymentPhaseSection
          bookingId={booking.id}
          phase="FINAL_PAYMENT"
          label="Final Payment"
          amount={summary.final_amount}
          currency={summary.currency}
          canPay={summary.final_can_pay}
          blockedReason={summary.final_blocked_reason}
          websiteName={booking.website_name}
          onCaptured={refetchSummary}
        />
      </div>
    </main>
  );
}

/**
 * Customers pay; admins look (the summary tells them why they can't pay).
 * An assigned developer is deliberately not let in: they get a narrower
 * payment status from the API — whether a phase is paid, no amounts —
 * and this page renders amounts, so it would have nothing to show them.
 */
export default function BookingPaymentPage() {
  return (
    <RequireAuth>
      <RequireRole roles={["CUSTOMER", "ADMIN"]}>
        <PaymentPageContent />
      </RequireRole>
    </RequireAuth>
  );
}