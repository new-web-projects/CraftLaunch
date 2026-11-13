import type { AdminPayment, AdminPaymentDetail } from "@/types/payments";

/**
 * Builders for the admin payment shapes the payments tests share. Plain
 * data with sensible defaults; a test overrides only what it is about.
 */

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
    failure_code: "",
    failure_reason: "",
    needs_review: false,
    review_reason: "",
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