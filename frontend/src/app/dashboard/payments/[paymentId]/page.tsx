"use client";

import { useEffect, useState } from "react";
import { useParams } from "next/navigation";

import { CustomerPaymentDetailView } from "@/components/payments/customer-payment-detail";
import { ErrorState, LoadingState } from "@/components/shared/states";
import { paymentsApi } from "@/lib/payments-api";
import { ApiError } from "@/types/auth";
import type { CustomerPaymentDetail } from "@/types/payments";

/**
 * One of the signed-in customer's own payments: its state, its attempts
 * and any refunds, as the backend has them. A payment that belongs to
 * someone else is answered with a 404 — exactly what a payment that does
 * not exist gets — so this page says only that it can't find it, and
 * there is nothing to retry.
 */
export default function CustomerPaymentDetailPage() {
  const params = useParams<{ paymentId: string }>();
  const paymentId = params.paymentId;

  const [payment, setPayment] = useState<CustomerPaymentDetail | null>(null);
  const [error, setError] = useState<{ message: string; canRetry: boolean } | null>(null);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let cancelled = false;
    paymentsApi
      .getPaymentDetail(paymentId)
      .then((result) => {
        if (!cancelled) setPayment(result);
      })
      .catch((err) => {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          setError({ message: "We couldn't find that payment.", canRetry: false });
          return;
        }
        setError({
          message: err instanceof ApiError ? err.message : "Couldn't load this payment.",
          canRetry: true,
        });
      });
    return () => {
      cancelled = true;
    };
  }, [paymentId, reloadKey]);

  const retry = () => {
    setPayment(null);
    setError(null);
    setReloadKey((key) => key + 1);
  };

  if (error) return <ErrorState message={error.message} onRetry={error.canRetry ? retry : undefined} />;
  if (!payment) return <LoadingState label="Loading payment…" />;
  return <CustomerPaymentDetailView payment={payment} />;
}
