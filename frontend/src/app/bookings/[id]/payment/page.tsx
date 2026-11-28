"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import Link from "next/link";
import { ArrowLeft } from "lucide-react";

import { RequireAuth } from "@/components/auth/require-auth";
import { RequireRole } from "@/components/auth/require-role";
import { ErrorState, LoadingState } from "@/components/shared/states";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/contexts/auth-context";
import { bookingsApi } from "@/lib/bookings-api";
import { paymentsApi } from "@/lib/payments-api";
import { usePaymentPolling } from "@/lib/use-payment-polling";
import { ApiError } from "@/types/auth";
import type { BookingDetail } from "@/types/bookings";
import type { ProjectPaymentSummary } from "@/types/payments";
import { PaymentSummaryCard } from "@/components/payments/payment-summary-card";
import { PaymentPhaseSection } from "@/components/payments/payment-phase-section";
import { isPendingState } from "@/components/payments/payment-state-badge";

function PaymentPageContent() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const { user } = useAuth();
  // Only the customer can ask the backend to check with Razorpay (the
  // refresh endpoint is theirs); an admin looking at the page reads.
  const isCustomer = user?.role === "CUSTOMER";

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

  // The secure refresh: the backend asks Razorpay what became of this
  // project's payments, applies the answer through the one state machine
  // the webhook also uses, and sends back the summary as the books now
  // stand — which is what the page then shows. Nothing here reports a
  // payment's outcome; the page only ever asks.
  const refreshFromGateway = useCallback(async () => {
    const { summary: fresh, result } = await paymentsApi.refreshBooking(params.id);
    setSummary(fresh);
    return result;
  }, [params.id]);

  // While a payment is processing or being verified, keep asking (a
  // bounded number of times) instead of leaving the customer to wonder —
  // or to pay again. After that the "Check Status" buttons are still
  // there, and the backend's webhook settles the payment either way.
  usePaymentPolling({
    active: isCustomer && (isPendingState(summary?.advance_state) || isPendingState(summary?.final_state)),
    refresh: refreshFromGateway,
  });

  if (error) {
    return (
      <main className="mx-auto w-full max-w-3xl px-4 py-12 sm:px-6">
        <ErrorState message={error} onRetry={retry} />
      </main>
    );
  }
  if (!booking || !summary) {
    return (
      <main className="mx-auto w-full max-w-3xl px-4 py-12 sm:px-6">
        <LoadingState label="Loading payment details…" />
      </main>
    );
  }

  return (
    <main className="mx-auto w-full max-w-3xl space-y-6 px-4 py-12 sm:px-6">
      <div>
        <Button variant="ghost" size="sm" asChild className="mb-2 -ml-2">
          <Link href={`/bookings/${booking.id}`}>
            <ArrowLeft className="mr-1.5 h-3.5 w-3.5" /> Back to project
          </Link>
        </Button>
        <h1 className="text-2xl font-semibold tracking-tight text-foreground">Payments</h1>
        <p className="break-words text-muted-foreground">{booking.website_name}</p>
      </div>

      <PaymentSummaryCard summary={summary} />

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <PaymentPhaseSection
          bookingId={booking.id}
          phase="ADVANCE_PAYMENT"
          label="Advance Payment"
          amount={summary.advance_amount}
          currency={summary.currency}
          canPay={summary.advance_can_pay}
          blockedReason={summary.advance_blocked_reason}
          websiteName={booking.website_name}
          state={summary.advance_state}
          stateLabel={summary.advance_state_display}
          onChanged={refetchSummary}
          onRefresh={isCustomer ? refreshFromGateway : undefined}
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
          state={summary.final_state}
          stateLabel={summary.final_state_display}
          onChanged={refetchSummary}
          onRefresh={isCustomer ? refreshFromGateway : undefined}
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
