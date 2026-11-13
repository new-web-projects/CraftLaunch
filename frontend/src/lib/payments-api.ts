import { apiClient } from "@/lib/api-client";
import type {
  AdminPayment,
  AdminPaymentDetail,
  Payment,
  PaymentHistoryItem,
  PaymentOrderResponse,
  ProjectPaymentSummary,
  ReconcileResponse,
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

  getSummary: (bookingId: string) =>
    apiClient.get<ProjectPaymentSummary>(`/api/payments/bookings/${bookingId}/summary/`),

  getHistory: () => apiClient.get<PaginatedResponse<PaymentHistoryItem>>("/api/payments/history/"),

  // ---- Admin ----
  // Nothing here edits a payment. Reconciling *records* what Razorpay
  // says (and marks a disagreement for review); resolving a review
  // records who signed it off and why. Both leave an audit event.

  adminListPayments: (filters?: AdminPaymentFilters) => {
    const params = new URLSearchParams();
    if (filters?.status) params.set("status", filters.status);
    if (filters?.phase) params.set("phase", filters.phase);
    if (filters?.needsReview) params.set("needs_review", "true");
    if (filters?.page && filters.page > 1) params.set("page", String(filters.page));
    const query = params.toString() ? `?${params}` : "";
    return apiClient.get<PaginatedResponse<AdminPayment>>(`/api/payments/admin/payments/${query}`);
  },

  adminGetPayment: (paymentId: string) =>
    apiClient.get<AdminPaymentDetail>(`/api/payments/admin/payments/${paymentId}/`),

  adminReconcilePayment: (paymentId: string) =>
    apiClient.post<ReconcileResponse>(`/api/payments/admin/payments/${paymentId}/reconcile/`, {}),

  adminResolveReview: (paymentId: string, note: string) =>
    apiClient.post<AdminPaymentDetail>(`/api/payments/admin/payments/${paymentId}/resolve-review/`, { note }),
};