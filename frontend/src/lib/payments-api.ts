import { apiClient } from "@/lib/api-client";
import type {
  AdminOutcome,
  AdminPayment,
  AdminPaymentDetail,
  AnyPaymentSummary,
  CustomerPaymentDetail,
  Payment,
  PaymentHistoryItem,
  PaymentOrderResponse,
  PaymentRefreshResponse,
  ProjectPaymentSummary,
  ReconcileResponse,
  ReconciliationOverview,
  VerifyPaymentInput,
} from "@/types/payments";

export interface PaginatedResponse<T> {
  count: number;
  next: string | null;
  previous: string | null;
  results: T[];
}

export interface AdminPaymentFilters {
  status?: string;
  phase?: string;
  /** One of the backend's outcome groups (successful, failed, pending,
   * verification failed, reconciliation required). The backend applies
   * it; the page filters nothing itself. */
  outcome?: AdminOutcome;
  /** Only payments waiting for an admin's review. */
  needsReview?: boolean;
  /** 1-based page of the list. The backend serves a page at a time. */
  page?: number;
}

export const paymentsApi = {
  // Every number in every response below comes straight from the
  // backend (PaymentCalculationService) — nothing here is
  // recalculated client-side. See PaymentSummaryCard/PaymentPhaseSection.
  //
  // These are the customer's (and an admin's) calls. An assigned
  // developer gets a narrower shape from the status and summary
  // endpoints (types/payments.ts: DeveloperPaymentStatus,
  // DeveloperPaymentSummary) and has no payment page — see
  // app/bookings/[id]/payment/page.tsx.

  createAdvanceOrder: (bookingId: string) =>
    apiClient.post<PaymentOrderResponse>(`/api/payments/bookings/${bookingId}/advance/order/`, {}),
  createFinalOrder: (bookingId: string) =>
    apiClient.post<PaymentOrderResponse>(`/api/payments/bookings/${bookingId}/final/order/`, {}),

  verifyAdvancePayment: (bookingId: string, input: VerifyPaymentInput) =>
    apiClient.post<Payment>(`/api/payments/bookings/${bookingId}/advance/verify/`, input),
  verifyFinalPayment: (bookingId: string, input: VerifyPaymentInput) =>
    apiClient.post<Payment>(`/api/payments/bookings/${bookingId}/final/verify/`, input),

  getAdvanceStatus: (bookingId: string) =>
    apiClient.get<Payment | null>(`/api/payments/bookings/${bookingId}/advance/status/`),
  getFinalStatus: (bookingId: string) =>
    apiClient.get<Payment | null>(`/api/payments/bookings/${bookingId}/final/status/`),

  // The summary comes back in the full shape for the customer and for
  // admins, and in the narrower developer shape for an assigned
  // developer. A page that only customers and admins can open says so
  // (the default); one every role can reach asks for AnyPaymentSummary and
  // tells the two apart with isFullPaymentSummary.
  getSummary: <T extends AnyPaymentSummary = ProjectPaymentSummary>(bookingId: string) =>
    apiClient.get<T>(`/api/payments/bookings/${bookingId}/summary/`),

  // "Check my payment again". Sends nothing: the backend asks Razorpay
  // what became of the customer's orders, applies the answer through the
  // same state machine the webhook uses, and returns the summary as the
  // books now stand. Safe to repeat. This is the only thing the page does
  // to find out whether a payment landed — it never reports one itself.
  refreshBooking: (bookingId: string) =>
    apiClient.post<PaymentRefreshResponse>(`/api/payments/bookings/${bookingId}/refresh/`, {}),

  // The backend serves the customer's payments a page at a time (newest
  // first); `page` is 1-based.
  getHistory: (page = 1) =>
    apiClient.get<PaginatedResponse<PaymentHistoryItem>>(`/api/payments/history/${page > 1 ? `?page=${page}` : ""}`),

  // One of the customer's own payments with every attempt at paying it
  // and any refunds. Another customer's id is a 404, not a 403.
  getPaymentDetail: (paymentId: string) =>
    apiClient.get<CustomerPaymentDetail>(`/api/payments/history/${paymentId}/`),

  // ---- Admin ----
  // Nothing here edits a payment. Reconciling *records* what Razorpay
  // says (and marks a disagreement for review); resolving a review
  // records who signed it off and why. Both leave an audit event.

  adminListPayments: (filters?: AdminPaymentFilters) => {
    const params = new URLSearchParams();
    if (filters?.status) params.set("status", filters.status);
    if (filters?.phase) params.set("phase", filters.phase);
    if (filters?.outcome) params.set("outcome", filters.outcome);
    if (filters?.needsReview) params.set("needs_review", "true");
    if (filters?.page && filters.page > 1) params.set("page", String(filters.page));
    const query = params.toString() ? `?${params}` : "";
    return apiClient.get<PaginatedResponse<AdminPayment>>(`/api/payments/admin/payments/${query}`);
  },

  // What is waiting for a person: counts of flagged and failed-
  // verification payments, when a check last ran, and the findings behind
  // them. Read-only.
  adminReconciliationOverview: () =>
    apiClient.get<ReconciliationOverview>("/api/payments/admin/reconciliation/"),

  adminGetPayment: (paymentId: string) =>
    apiClient.get<AdminPaymentDetail>(`/api/payments/admin/payments/${paymentId}/`),

  adminReconcilePayment: (paymentId: string) =>
    apiClient.post<ReconcileResponse>(`/api/payments/admin/payments/${paymentId}/reconcile/`, {}),

  adminResolveReview: (paymentId: string, note: string) =>
    apiClient.post<AdminPaymentDetail>(`/api/payments/admin/payments/${paymentId}/resolve-review/`, { note }),
};
