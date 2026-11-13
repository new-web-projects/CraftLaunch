export type PaymentPhase = "ADVANCE_PAYMENT" | "FINAL_PAYMENT";

export type PaymentStatus =
  | "CREATED"
  | "ORDER_CREATED"
  | "PENDING"
  | "AUTHORIZED"
  | "CAPTURED"
  | "FAILED"
  | "REFUNDED"
  | "PARTIALLY_REFUNDED"
  | "CANCELLED"
  | "EXPIRED"
  | "VERIFICATION_FAILED";

export interface PaymentOrderResponse {
  id: string;
  payment_id: string;
  phase: PaymentPhase;
  razorpay_order_id: string;
  amount: string;
  amount_paise: number;
  currency: string;
  status: string;
  /** Public Razorpay Key ID only — read fresh from the backend on
   * every order creation, never a build-time env var. See
   * frontend/.env.example's Part 6 section for why. */
  razorpay_key_id: string;
  created_at: string;
}

/** A customer's (or an admin's) view of one payment phase. */
export interface Payment {
  id: string;
  phase: PaymentPhase;
  phase_display: string;
  amount: string;
  currency: string;
  status: PaymentStatus;
  status_display: string;
  /** The backend's own answer to "has this phase been paid for"
   * (captured, or only partly refunded afterwards). Read this instead
   * of comparing `status` to a list of values: the list is the
   * backend's to keep. */
  is_paid: boolean;
  created_at: string;
  updated_at: string;
  captured_at: string | null;
  /** Written for the customer to read — a fixed sentence, or the
   * gateway's own customer-facing reason. Never technical detail. */
  failure_reason: string;
}

/** What an assigned developer gets back from the payment status
 * endpoints: whether the phase is paid, and nothing else — no amount,
 * no payment id, no failure reason. Nothing in the app calls those
 * endpoints as a developer today; the type documents the contract. */
export interface DeveloperPaymentStatus {
  phase: PaymentPhase;
  phase_display: string;
  status: PaymentStatus;
  status_display: string;
  is_paid: boolean;
  captured_at: string | null;
}

export interface VerifyPaymentInput {
  razorpay_order_id: string;
  razorpay_payment_id: string;
  razorpay_signature: string;
}

export interface ProjectPaymentSummary {
  booking_id: string;
  has_snapshot: boolean;
  total_amount: string;
  currency: string;
  advance_amount: string;
  final_amount: string;
  /** The split the two amounts above were cut by (whole numbers adding
   * up to 100) — label the phases with these rather than a figure of the
   * page's own. */
  advance_percent: number;
  final_percent: number;
  amount_paid: string;
  amount_due: string;
  /** Whole-number percentage of the total that has been paid, worked
   * out by the backend (the page does no arithmetic of its own). */
  percent_paid: number;
  /** Where the customer is in the two-stage flow: the advance until it
   * is paid, then the final, then null once everything is paid. */
  current_phase: PaymentPhase | null;
  /** Ready-to-show name of `current_phase`, or "Fully paid". */
  current_phase_display: string;
  advance_payment_id: string | null;
  advance_payment_status: PaymentStatus | null;
  final_payment_id: string | null;
  final_payment_status: PaymentStatus | null;
  is_advance_captured: boolean;
  is_final_captured: boolean;
  /** Whether the payment gateway can take a payment at all right now
   * (enabled and configured). */
  gateway_enabled: boolean;
  /** Whether a Pay button should be offered for each phase right now,
   * and — when not — the backend's own reason, ready to show. These are
   * computed by the same rules order creation enforces (including who
   * is asking: only the booking's customer can pay), so the payment
   * page never keeps its own copy of "which project statuses are
   * payable" (an earlier version did, and it had already drifted). */
  advance_can_pay: boolean;
  advance_blocked_reason: string | null;
  final_can_pay: boolean;
  final_blocked_reason: string | null;
}

/** The assigned developer's slice of the summary: which phases are
 * paid, so they know whether work may start or a delivery be accepted.
 * No amounts and no gateway state. */
export interface DeveloperPaymentSummary {
  booking_id: string;
  advance_payment_status: PaymentStatus | null;
  final_payment_status: PaymentStatus | null;
  is_advance_captured: boolean;
  is_final_captured: boolean;
}

export interface PaymentHistoryItem {
  id: string;
  booking_id: string;
  website_name: string;
  phase: PaymentPhase;
  phase_display: string;
  amount: string;
  currency: string;
  status: PaymentStatus;
  status_display: string;
  transaction_reference: string | null;
  created_at: string;
  captured_at: string | null;
}

/** The shape Razorpay's Checkout success handler hands back — see
 * lib/razorpay-checkout.ts. */
export interface RazorpayCheckoutSuccessResponse {
  razorpay_order_id: string;
  razorpay_payment_id: string;
  razorpay_signature: string;
}

export interface AdminPaymentRefund {
  id: string;
  razorpay_refund_id: string | null;
  amount: string;
  status: "INITIATED" | "PROCESSED" | "FAILED";
  status_display: string;
  reason: string;
  created_at: string;
  processed_at: string | null;
}

export interface AdminPaymentOrderTransaction {
  id: string;
  razorpay_payment_id: string;
  status: string;
  method: string;
  verified_at: string | null;
  captured_at: string | null;
  created_at: string;
  refunds: AdminPaymentRefund[];
}

export interface AdminPaymentOrder {
  id: string;
  razorpay_order_id: string;
  amount: string;
  currency: string;
  receipt: string;
  status: string;
  created_at: string;
  transactions: AdminPaymentOrderTransaction[];
}

export interface AdminPayment {
  id: string;
  booking_id: string;
  website_name: string;
  customer: { id: number; username: string; full_name: string };
  phase: PaymentPhase;
  phase_display: string;
  amount: string;
  currency: string;
  status: PaymentStatus;
  status_display: string;
  failure_code: string;
  failure_reason: string;
  /** Set when the books and Razorpay disagree in a way code must not
   * settle on its own; cleared only by an admin signing it off. */
  needs_review: boolean;
  review_reason: string;
  created_at: string;
  updated_at: string;
  captured_at: string | null;
  orders: AdminPaymentOrder[];
}

/** One row of a payment's audit trail. */
export interface AdminPaymentEvent {
  id: number;
  payment_id: string | null;
  event_type: string;
  event_type_display: string;
  actor: { id: number; username: string; full_name: string; role: string } | null;
  description: string;
  metadata: Record<string, unknown>;
  created_at: string;
}

/** One payment with its audit trail — what opening a row loads. */
export interface AdminPaymentDetail extends AdminPayment {
  events: AdminPaymentEvent[];
}

/** What checking a payment against Razorpay found. `fetch_failed` means
 * the check itself couldn't run (nothing is flagged for that). */
export interface ReconcileResult {
  status: "match" | "mismatch" | "fetch_failed" | "no_order";
  match: boolean | null;
  razorpay_order_status?: string | null;
  razorpay_order_statuses?: Record<string, string | null>;
}

export interface ReconcileResponse {
  result: ReconcileResult;
  payment: AdminPaymentDetail;
}