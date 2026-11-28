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

/**
 * What a payment phase is shown as. The backend decides this from the
 * payment's own status (apps/payments/lifecycle.py: display_state) and
 * sends it with every payment and every project summary; the app never
 * maps a raw status to one of these itself, so it can never invent "Paid"
 * for money the backend has not verified.
 */
export type PaymentDisplayState =
  | "NOT_DUE"
  | "DUE"
  | "PROCESSING"
  | "VERIFICATION_PENDING"
  | "PAID"
  | "FAILED"
  | "CANCELLED"
  | "RECONCILIATION_REQUIRED"
  | "REFUNDED";

/** The one-line answer to "where is this project's money?". */
export type ProjectPaymentStatus = "ADVANCE_PENDING" | "ADVANCE_PAID" | "FINAL_PENDING" | "FULLY_PAID";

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
  /** The state to show for this payment, and its ready-to-show name. */
  display_state: PaymentDisplayState;
  display_state_display: string;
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
  /** Money received beyond the agreed price (normally "0.00"). The
   * backend flags such a payment for a person to look at; the page only
   * says so. */
  overpaid_amount: string;
  amount_refunded: string;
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
  /** Nothing is left to pay: the backend's verified payments cover the
   * agreed price. */
  is_fully_paid: boolean;
  /** The state each phase is shown in, with its ready-to-show name. */
  advance_state: PaymentDisplayState;
  advance_state_display: string;
  final_state: PaymentDisplayState;
  final_state_display: string;
  project_payment_status: ProjectPaymentStatus;
  project_payment_status_display: string;
  /** A payment on this project is waiting for a person to look at it
   * (the books and Razorpay disagree). It holds the project's
   * completion; it never un-pays money that was received. */
  needs_review: boolean;
  /** The advance is verified, so work may begin. */
  work_eligible: boolean;
  /** The final payment is verified and only the delivery is missing:
   * the project completes by itself once it has been delivered. */
  completes_on_delivery: boolean;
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
 * No amounts, no payment ids, no gateway state, and nothing about a
 * review in progress. */
export interface DeveloperPaymentSummary {
  booking_id: string;
  advance_payment_status: PaymentStatus | null;
  final_payment_status: PaymentStatus | null;
  is_advance_captured: boolean;
  is_final_captured: boolean;
  project_payment_status: ProjectPaymentStatus;
  project_payment_status_display: string;
  work_eligible: boolean;
}

/** What the summary endpoint can send: the full shape to the customer and
 * to admins, the developer's slice to an assigned developer. */
export type AnyPaymentSummary = ProjectPaymentSummary | DeveloperPaymentSummary;

/** Tells the two summary shapes apart by what actually came back (amounts
 * are present or they are not), not by who the page believes is signed
 * in. */
export function isFullPaymentSummary(summary: AnyPaymentSummary): summary is ProjectPaymentSummary {
  return "total_amount" in summary;
}

/** What "check my payment again" returns: how the check went, and the
 * project's payment summary as the books now stand. */
export interface PaymentRefreshResponse {
  result: {
    /** "updated" — a payment's state changed; "unchanged" — Razorpay was
     * asked and had nothing new; "nothing_to_check" — no unfinished
     * payment; "unavailable" — Razorpay can't be reached (or the gateway
     * is switched off) right now. */
    status: "updated" | "unchanged" | "nothing_to_check" | "unavailable";
    refreshed: boolean;
  };
  summary: ProjectPaymentSummary;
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
  is_paid: boolean;
  display_state: PaymentDisplayState;
  display_state_display: string;
  transaction_reference: string | null;
  created_at: string;
  captured_at: string | null;
}

/** One attempt at paying a payment, as the customer who made it sees it
 * — never a signature, never a raw gateway response. */
export interface CustomerPaymentAttempt {
  id: string;
  razorpay_order_id: string;
  amount: string;
  currency: string;
  status: string;
  status_display: string;
  /** The Razorpay payment id of the captured payment on this order —
   * what a customer would quote to support. */
  payment_reference: string | null;
  created_at: string;
}

export interface CustomerPaymentRefund {
  id: string;
  amount: string;
  status: "INITIATED" | "PROCESSED" | "FAILED";
  status_display: string;
  created_at: string;
  processed_at: string | null;
}

/** One of the customer's own payments in full. */
export interface CustomerPaymentDetail extends Payment {
  booking_id: string;
  website_name: string;
  /** The project's status as the project page words it. */
  project_status: string;
  attempts: CustomerPaymentAttempt[];
  refunds: CustomerPaymentRefund[];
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
  customer: { id: number; username: string; full_name: string; role?: string };
  phase: PaymentPhase;
  phase_display: string;
  amount: string;
  currency: string;
  status: PaymentStatus;
  status_display: string;
  is_paid: boolean;
  /** What the customer is shown for this payment. */
  display_state: PaymentDisplayState;
  display_state_display: string;
  failure_code: string;
  failure_reason: string;
  /** Set when the books and Razorpay disagree in a way code must not
   * settle on its own; cleared only by an admin signing it off. */
  needs_review: boolean;
  review_reason: string;
  /** The identifiers an admin searches Razorpay's dashboard (or a
   * support request) by: the transaction that carries this payment, its
   * Razorpay order and its Razorpay payment. Null until one exists. */
  internal_transaction_id: string | null;
  razorpay_order_id: string | null;
  razorpay_payment_id: string | null;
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

/** The ways the books and Razorpay can disagree, by the backend's own
 * code (services.FINDING_*). */
export type ReconcileFindingCode =
  | "internal_paid_razorpay_differs"
  | "razorpay_captured_internal_pending"
  | "amount_mismatch"
  | "currency_mismatch"
  | "missing_internal_transaction"
  | "duplicate_transaction";

export interface ReconcileFinding {
  code: ReconcileFindingCode;
  /** The backend's own sentence, with the specifics. */
  detail: string;
}

/** What checking a payment against Razorpay found. `fetch_failed` means
 * the check itself couldn't run (nothing is flagged for that). */
export interface ReconcileResult {
  status: "match" | "mismatch" | "fetch_failed" | "no_order";
  match: boolean | null;
  findings?: ReconcileFinding[];
  razorpay_order_status?: string | null;
  razorpay_order_statuses?: Record<string, string | null>;
}

export interface ReconcileResponse {
  result: ReconcileResult;
  payment: AdminPaymentDetail;
}

/** The outcome chips on the admin payments page, as the backend's
 * `outcome` filter spells them. */
export type AdminOutcome =
  | "successful"
  | "failed"
  | "pending"
  | "verification_failed"
  | "reconciliation_required";

/** What is waiting for a person, counted by the backend. */
export interface ReconciliationOverview {
  needs_review: number;
  /** Of those, how many involve money the books count as received. */
  needs_review_settled: number;
  needs_review_unsettled: number;
  needs_review_advance: number;
  needs_review_final: number;
  verification_failed: number;
  last_checked_at: string | null;
  recent_findings: AdminPaymentEvent[];
}
