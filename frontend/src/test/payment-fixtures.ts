import type {
  AdminPayment,
  AdminPaymentDetail,
  CustomerPaymentDetail,
  DeveloperPaymentSummary,
  Payment,
  PaymentDisplayState,
  PaymentHistoryItem,
  PaymentStatus,
  ProjectPaymentSummary,
  ReconciliationOverview,
} from "@/types/payments";

/**
 * Builders for the payment shapes the payments tests share. Plain data
 * with sensible defaults; a test overrides only what it is about.
 *
 * Everything here is *fixture data*. The state a payment is shown in is
 * the backend's decision (apps/payments/lifecycle.py: display_state), and
 * the components under test never work it out — `stateFor` below only
 * lets a test say "a payment with this status, as the backend would
 * describe it" instead of spelling out two more fields each time.
 */

const STATE_LABELS: Record<PaymentDisplayState, string> = {
  NOT_DUE: "Not due",
  DUE: "Due",
  PROCESSING: "Processing",
  VERIFICATION_PENDING: "Verification pending",
  PAID: "Paid",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
  RECONCILIATION_REQUIRED: "Reconciliation required",
  REFUNDED: "Refunded",
};

/** The state the backend gives a payment of this status (the table in
 * lifecycle.display_state, for a payment that exists). */
export function stateFor(status: PaymentStatus, needsReview = false): PaymentDisplayState {
  if (status === "CAPTURED" || status === "PARTIALLY_REFUNDED") return "PAID";
  if (status === "REFUNDED") return "REFUNDED";
  if (needsReview) return "RECONCILIATION_REQUIRED";
  if (status === "AUTHORIZED") return "VERIFICATION_PENDING";
  if (status === "PENDING") return "PROCESSING";
  if (status === "FAILED" || status === "VERIFICATION_FAILED") return "FAILED";
  if (status === "CANCELLED" || status === "EXPIRED") return "CANCELLED";
  return "DUE";
}

export function stateLabel(state: PaymentDisplayState): string {
  return STATE_LABELS[state];
}

const SETTLED = new Set<PaymentStatus>(["CAPTURED", "PARTIALLY_REFUNDED"]);

/** A customer's own payment, as GET /bookings/<id>/advance/status/ returns it. */
export function customerPayment(status: PaymentStatus = "CAPTURED", overrides: Partial<Payment> = {}): Payment {
  const state = overrides.display_state ?? stateFor(status);
  return {
    id: "pay-1",
    phase: "ADVANCE_PAYMENT",
    phase_display: "Advance Payment",
    amount: "500.00",
    currency: "INR",
    status,
    status_display: status.replace(/_/g, " ").toLowerCase(),
    is_paid: SETTLED.has(status),
    display_state: state,
    display_state_display: stateLabel(state),
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    captured_at: SETTLED.has(status) ? "2026-01-02T00:00:00Z" : null,
    failure_reason: "",
    ...overrides,
  };
}

/** A project's full payment summary, as the customer and admins get it.
 * The default is a project at the start: nothing paid, advance due. */
export function projectSummary(overrides: Partial<ProjectPaymentSummary> = {}): ProjectPaymentSummary {
  return {
    booking_id: "booking-1",
    has_snapshot: true,
    total_amount: "1000.00",
    currency: "INR",
    advance_amount: "500.00",
    final_amount: "500.00",
    advance_percent: 50,
    final_percent: 50,
    amount_paid: "0.00",
    amount_due: "1000.00",
    overpaid_amount: "0.00",
    amount_refunded: "0.00",
    percent_paid: 0,
    current_phase: "ADVANCE_PAYMENT",
    current_phase_display: "Advance Payment",
    advance_payment_id: null,
    advance_payment_status: null,
    final_payment_id: null,
    final_payment_status: null,
    is_advance_captured: false,
    is_final_captured: false,
    is_fully_paid: false,
    advance_state: "DUE",
    advance_state_display: "Due",
    final_state: "NOT_DUE",
    final_state_display: "Not due",
    project_payment_status: "ADVANCE_PENDING",
    project_payment_status_display: "Advance pending",
    needs_review: false,
    work_eligible: false,
    completes_on_delivery: false,
    gateway_enabled: true,
    advance_can_pay: true,
    advance_blocked_reason: null,
    final_can_pay: false,
    final_blocked_reason: "The advance payment must be completed before the final payment.",
    ...overrides,
  };
}

/** What an assigned developer gets instead: no amounts, no payment ids. */
export function developerSummary(overrides: Partial<DeveloperPaymentSummary> = {}): DeveloperPaymentSummary {
  return {
    booking_id: "booking-1",
    advance_payment_status: null,
    final_payment_status: null,
    is_advance_captured: false,
    is_final_captured: false,
    project_payment_status: "ADVANCE_PENDING",
    project_payment_status_display: "Advance pending",
    work_eligible: false,
    ...overrides,
  };
}

export function historyItem(overrides: Partial<PaymentHistoryItem> = {}): PaymentHistoryItem {
  return {
    id: "payment-1",
    booking_id: "booking-1",
    website_name: "Acme Site",
    phase: "ADVANCE_PAYMENT",
    phase_display: "Advance Payment",
    amount: "500.00",
    currency: "INR",
    status: "CAPTURED",
    status_display: "Captured",
    is_paid: true,
    display_state: "PAID",
    display_state_display: "Paid",
    transaction_reference: "pay_RZP1",
    created_at: "2026-01-01T00:00:00Z",
    captured_at: "2026-01-01T00:05:00Z",
    ...overrides,
  };
}

/** One of the customer's own payments in full (GET /history/<id>/). */
export function customerPaymentDetail(overrides: Partial<CustomerPaymentDetail> = {}): CustomerPaymentDetail {
  return {
    ...customerPayment("CAPTURED", { id: "payment-1" }),
    booking_id: "booking-1",
    website_name: "Acme Site",
    project_status: "In progress",
    attempts: [
      {
        id: "order-1",
        razorpay_order_id: "order_RZP1",
        amount: "500.00",
        currency: "INR",
        status: "PAID",
        status_display: "Paid",
        payment_reference: "pay_RZP1",
        created_at: "2026-01-01T00:01:00Z",
      },
    ],
    refunds: [],
    ...overrides,
  };
}

export function reconciliationOverview(overrides: Partial<ReconciliationOverview> = {}): ReconciliationOverview {
  return {
    needs_review: 0,
    needs_review_settled: 0,
    needs_review_unsettled: 0,
    needs_review_advance: 0,
    needs_review_final: 0,
    verification_failed: 0,
    last_checked_at: null,
    recent_findings: [],
    ...overrides,
  };
}

export function adminPayment(overrides: Partial<AdminPayment> = {}): AdminPayment {
  return {
    id: "payment-1",
    booking_id: "booking-1",
    website_name: "Acme Site",
    customer: { id: 7, username: "cust", full_name: "Casey Customer" },
    phase: "ADVANCE_PAYMENT",
    phase_display: "Advance Payment",
    amount: "500.00",
    currency: "INR",
    status: "CAPTURED",
    status_display: "Captured",
    is_paid: true,
    display_state: "PAID",
    display_state_display: "Paid",
    failure_code: "",
    failure_reason: "",
    needs_review: false,
    review_reason: "",
    internal_transaction_id: "txn-1",
    razorpay_order_id: "order_RZP1",
    razorpay_payment_id: "pay_RZP1",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    captured_at: "2026-01-01T00:05:00Z",
    orders: [],
    ...overrides,
  };
}

export function adminPaymentDetail(overrides: Partial<AdminPaymentDetail> = {}): AdminPaymentDetail {
  return {
    ...adminPayment(),
    orders: [
      {
        id: "order-1",
        razorpay_order_id: "order_RZP1",
        amount: "500.00",
        currency: "INR",
        receipt: "adv_1",
        status: "PAID",
        created_at: "2026-01-01T00:01:00Z",
        transactions: [
          {
            id: "txn-1",
            razorpay_payment_id: "pay_RZP1",
            status: "CAPTURED",
            method: "upi",
            verified_at: null,
            captured_at: null,
            created_at: "2026-01-01T00:04:00Z",
            refunds: [
              {
                id: "refund-1",
                razorpay_refund_id: "rfnd_RZP1",
                amount: "100.00",
                status: "PROCESSED",
                status_display: "Processed",
                reason: "",
                created_at: "2026-01-02T00:00:00Z",
                processed_at: null,
              },
            ],
          },
        ],
      },
    ],
    events: [
      {
        id: 2,
        payment_id: "payment-1",
        event_type: "CAPTURED",
        event_type_display: "Payment captured",
        actor: null,
        description: "Payment captured via webhook.",
        metadata: {},
        created_at: "2026-01-01T00:05:00Z",
      },
      {
        id: 1,
        payment_id: "payment-1",
        event_type: "ORDER_CREATED",
        event_type_display: "Payment order created",
        actor: { id: 7, username: "cust", full_name: "Casey Customer", role: "CUSTOMER" },
        description: "Razorpay order created for Advance Payment.",
        metadata: {},
        created_at: "2026-01-01T00:01:00Z",
      },
    ],
    ...overrides,
  };
}
