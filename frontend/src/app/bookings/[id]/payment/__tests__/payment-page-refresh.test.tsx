import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { POLL_INTERVAL_MS, POLL_MAX_ATTEMPTS } from "@/lib/use-payment-polling";
import { customerPayment, projectSummary } from "@/test/payment-fixtures";
import type { BookingDetail } from "@/types/bookings";
import type { ProjectPaymentSummary } from "@/types/payments";

// --- module mocks -------------------------------------------------------

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
const bookings = vi.hoisted(() => ({ detail: vi.fn() }));
const payments = vi.hoisted(() => ({
  getSummary: vi.fn(),
  refreshBooking: vi.fn(),
  getAdvanceStatus: vi.fn(),
  getFinalStatus: vi.fn(),
  createAdvanceOrder: vi.fn(),
  createFinalOrder: vi.fn(),
  verifyAdvancePayment: vi.fn(),
  verifyFinalPayment: vi.fn(),
}));
const checkout = vi.hoisted(() => ({ openRazorpayCheckout: vi.fn() }));
const auth = vi.hoisted(() => ({
  user: { username: "cust", email: "cust@example.com", role: "CUSTOMER" } as {
    username: string;
    email: string;
    role: string;
  },
  isLoading: false,
}));

vi.mock("next/navigation", () => ({
  useParams: () => ({ id: "booking-1" }),
  useRouter: () => ({ replace: nav.replace }),
}));
vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));
vi.mock("@/components/auth/require-auth", () => ({ RequireAuth: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("@/lib/bookings-api", () => ({ bookingsApi: bookings }));
vi.mock("@/lib/payments-api", () => ({ paymentsApi: payments }));
vi.mock("@/lib/razorpay-checkout", () => checkout);
vi.mock("@/contexts/auth-context", () => ({ useAuth: () => auth }));

import BookingPaymentPage from "../page";

/**
 * A project's payment page while money is on its way: it keeps asking the
 * backend, a bounded number of times, and shows only what the backend
 * answers. It never reports an outcome and never invites a second payment.
 */

// --- fixtures -----------------------------------------------------------

function booking(): BookingDetail {
  return { id: "booking-1", website_name: "Acme Site", status: { code: "accepted" } } as unknown as BookingDetail;
}

/** The advance has been paid for and is being verified. */
const VERIFYING: ProjectPaymentSummary = projectSummary({
  advance_state: "VERIFICATION_PENDING",
  advance_state_display: "Verification pending",
  advance_can_pay: false,
  advance_blocked_reason: "A payment for this phase is already being processed.",
  project_payment_status_display: "Advance pending",
});

/** …and then it has been verified. */
const ADVANCE_PAID: ProjectPaymentSummary = projectSummary({
  amount_paid: "500.00",
  amount_due: "500.00",
  percent_paid: 50,
  current_phase: "FINAL_PAYMENT",
  current_phase_display: "Final Payment",
  is_advance_captured: true,
  advance_state: "PAID",
  advance_state_display: "Paid",
  final_state: "DUE",
  final_state_display: "Due",
  project_payment_status: "ADVANCE_PAID",
  project_payment_status_display: "Advance paid",
  work_eligible: true,
  advance_can_pay: false,
  advance_blocked_reason: "The Advance Payment has already been completed.",
  final_can_pay: false,
  final_blocked_reason: "The final payment is due once the project is ready for delivery.",
});

const UPDATED = { status: "updated", refreshed: true } as const;
const UNCHANGED = { status: "unchanged", refreshed: false } as const;

const advanceBadge = () =>
  within(screen.getByText("Advance (50%)", { selector: "dt" }).closest("div") as HTMLElement).getByText(/./, {
    selector: "[data-state]",
  });

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.resetAllMocks();
  auth.user = { username: "cust", email: "cust@example.com", role: "CUSTOMER" };
  auth.isLoading = false;
  bookings.detail.mockResolvedValue(booking());
  payments.getSummary.mockResolvedValue(VERIFYING);
  payments.getAdvanceStatus.mockResolvedValue(customerPayment("AUTHORIZED"));
  payments.getFinalStatus.mockResolvedValue(null);
  payments.refreshBooking.mockResolvedValue({ result: UNCHANGED, summary: VERIFYING });
  checkout.openRazorpayCheckout.mockResolvedValue(undefined);
});

afterEach(() => {
  vi.useRealTimers();
});

const tick = (ms: number) => act(async () => vi.advanceTimersByTimeAsync(ms));

// --- tests --------------------------------------------------------------

describe("a payment that is being verified (browser refresh during payment)", () => {
  it("shows it as verifying on load, from the backend, with no Pay button — however the page was reached", async () => {
    render(<BookingPaymentPage />);

    expect(await screen.findByText(/verifying it with our payment provider/)).toBeInTheDocument();
    expect(advanceBadge()).toHaveAttribute("data-state", "VERIFICATION_PENDING");
    expect(screen.queryByRole("button", { name: /pay now/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
    expect(payments.getSummary).toHaveBeenCalledWith("booking-1");
    await waitFor(() => expect(payments.getAdvanceStatus).toHaveBeenCalledWith("booking-1"));
  });
});

describe("automatic checking (a customer)", () => {
  it("asks the backend after a few seconds, shows the summary it answers with, and stops once nothing is pending", async () => {
    payments.refreshBooking.mockResolvedValue({ result: UPDATED, summary: ADVANCE_PAID });
    payments.getAdvanceStatus.mockResolvedValueOnce(customerPayment("AUTHORIZED")).mockResolvedValue(customerPayment("CAPTURED"));
    render(<BookingPaymentPage />);
    await screen.findByText(/verifying it with our payment provider/);
    expect(payments.refreshBooking).not.toHaveBeenCalled();

    await tick(POLL_INTERVAL_MS);

    expect(payments.refreshBooking).toHaveBeenCalledTimes(1);
    expect(payments.refreshBooking).toHaveBeenCalledWith("booking-1");
    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(screen.getByTestId("payment-current-phase")).toHaveTextContent("Next: Final Payment");
    expect(screen.getByText("50% paid")).toBeInTheDocument();

    await tick(POLL_INTERVAL_MS * 10);
    expect(payments.refreshBooking).toHaveBeenCalledTimes(1); // nothing is pending any more
  });

  it("keeps asking while the payment stays pending, up to its limit, and no further", async () => {
    render(<BookingPaymentPage />);
    await screen.findByText(/verifying it with our payment provider/);

    await tick(POLL_INTERVAL_MS * (POLL_MAX_ATTEMPTS + 5));

    expect(payments.refreshBooking).toHaveBeenCalledTimes(POLL_MAX_ATTEMPTS);
    // After that, the customer's own Check Status is still there.
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
  });

  it("asks just the same while only the final payment is pending", async () => {
    const FINAL_PROCESSING = projectSummary({
      ...ADVANCE_PAID,
      final_state: "PROCESSING",
      final_state_display: "Processing",
      final_can_pay: false,
      final_blocked_reason: "A payment for this phase is already being processed.",
    });
    payments.getSummary.mockResolvedValue(FINAL_PROCESSING);
    payments.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    payments.getFinalStatus.mockResolvedValue(
      customerPayment("PENDING", { phase: "FINAL_PAYMENT", phase_display: "Final Payment" })
    );
    payments.refreshBooking.mockResolvedValue({ result: UNCHANGED, summary: FINAL_PROCESSING });
    render(<BookingPaymentPage />);
    await screen.findByText(/Your payment is being processed/);
    expect(payments.refreshBooking).not.toHaveBeenCalled();

    await tick(POLL_INTERVAL_MS);

    expect(payments.refreshBooking).toHaveBeenCalledTimes(1);
    expect(payments.refreshBooking).toHaveBeenCalledWith("booking-1");
  });

  it("carries on, and shows no error, when a check fails", async () => {
    payments.refreshBooking.mockRejectedValue(new Error("Network error"));
    render(<BookingPaymentPage />);
    await screen.findByText(/verifying it with our payment provider/);

    await tick(POLL_INTERVAL_MS * 3);

    expect(payments.refreshBooking).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText("Payment Summary")).toBeInTheDocument();
  });

  it("never asks about a project with nothing pending", async () => {
    payments.getSummary.mockResolvedValue(projectSummary());
    payments.getAdvanceStatus.mockResolvedValue(null);
    render(<BookingPaymentPage />);
    await screen.findByText("Payment Summary");

    await tick(POLL_INTERVAL_MS * 20);

    expect(payments.refreshBooking).not.toHaveBeenCalled();
  });

  it("starts asking when a payment begins processing, without a page reload", async () => {
    payments.getSummary.mockResolvedValue(projectSummary());
    payments.getAdvanceStatus.mockResolvedValue(null);
    payments.createAdvanceOrder.mockResolvedValue({
      id: "o1", payment_id: "pay-1", phase: "ADVANCE_PAYMENT", razorpay_order_id: "order_1", amount: "500.00",
      amount_paise: 50000, currency: "INR", status: "CREATED", razorpay_key_id: "rzp_test_k", created_at: "",
    });
    payments.verifyAdvancePayment.mockResolvedValue(customerPayment("AUTHORIZED"));
    render(<BookingPaymentPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Pay Now" }));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalled());
    // The backend now reports the payment as being verified.
    payments.getSummary.mockResolvedValue(VERIFYING);
    const options = checkout.openRazorpayCheckout.mock.calls[0][0] as {
      onSuccess: (r: { razorpay_order_id: string; razorpay_payment_id: string; razorpay_signature: string }) => void;
    };

    await act(async () => {
      options.onSuccess({ razorpay_order_id: "order_1", razorpay_payment_id: "pay_1", razorpay_signature: "sig" });
    });
    expect(await screen.findByText(/verifying it with our payment provider/)).toBeInTheDocument();
    await tick(POLL_INTERVAL_MS);

    expect(payments.refreshBooking).toHaveBeenCalledTimes(1);
  });
});

describe("Check Status on the page (a customer)", () => {
  it("asks the backend to check the project, and shows the summary it answers with", async () => {
    // Once the check has settled the payment, the backend reports it settled
    // everywhere: the refresh's summary, and any summary read after it.
    payments.getSummary.mockResolvedValueOnce(VERIFYING).mockResolvedValue(ADVANCE_PAID);
    payments.refreshBooking.mockResolvedValue({ result: UPDATED, summary: ADVANCE_PAID });
    payments.getAdvanceStatus.mockResolvedValueOnce(customerPayment("AUTHORIZED")).mockResolvedValue(customerPayment("CAPTURED"));
    render(<BookingPaymentPage />);
    await screen.findByText(/verifying it with our payment provider/);

    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(payments.refreshBooking).toHaveBeenCalledWith("booking-1");
    await waitFor(() =>
      expect(screen.getByTestId("payment-current-phase")).toHaveTextContent("Next: Final Payment")
    );
  });

  it("says nothing was updated, rather than 'still pending', when the payment provider can't be reached", async () => {
    payments.refreshBooking.mockResolvedValue({
      result: { status: "unavailable", refreshed: false },
      summary: VERIFYING,
    });
    render(<BookingPaymentPage />);
    await screen.findByText(/verifying it with our payment provider/);

    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    expect(await screen.findByText(/couldn.t reach our payment provider just now, so nothing was updated/)).toBeInTheDocument();
  });
});

describe("an admin looking at a pending payment", () => {
  beforeEach(() => {
    auth.user = { username: "admin", email: "admin@example.com", role: "ADMIN" };
  });

  it("is never polled for — only the customer can ask the backend to check", async () => {
    render(<BookingPaymentPage />);
    await screen.findByText(/verifying it with our payment provider/);

    await tick(POLL_INTERVAL_MS * 5);

    expect(payments.refreshBooking).not.toHaveBeenCalled();
  });

  it("only re-reads the payment when Check Status is clicked, and never asks the payment provider", async () => {
    render(<BookingPaymentPage />);
    await screen.findByText(/verifying it with our payment provider/);
    const reads = payments.getAdvanceStatus.mock.calls.length;

    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    await waitFor(() => expect(payments.getAdvanceStatus.mock.calls.length).toBeGreaterThan(reads));
    expect(payments.refreshBooking).not.toHaveBeenCalled();
  });
});

describe("the final payment is offered only when the backend says it is eligible", () => {
  it("offers no way to pay it before the project is ready for delivery, and says why", async () => {
    payments.getSummary.mockResolvedValue(ADVANCE_PAID);
    payments.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    render(<BookingPaymentPage />);

    expect(await screen.findByText("The final payment is due once the project is ready for delivery.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /pay now/i })).not.toBeInTheDocument();
  });

  it("offers exactly one Pay Now — the final payment's — once the backend says it is eligible", async () => {
    payments.getSummary.mockResolvedValue({ ...ADVANCE_PAID, final_can_pay: true, final_blocked_reason: null });
    payments.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    render(<BookingPaymentPage />);

    const pay = await screen.findByRole("button", { name: "Pay Now" });
    expect(screen.getAllByRole("button", { name: /pay now/i })).toHaveLength(1);
    await userEvent.click(pay);
    await waitFor(() => expect(payments.createFinalOrder).toHaveBeenCalledWith("booking-1"));
    expect(payments.createAdvanceOrder).not.toHaveBeenCalled();
  });

  it("offers no active pay button on a completed, fully paid project", async () => {
    payments.getSummary.mockResolvedValue(
      projectSummary({
        amount_paid: "1000.00",
        amount_due: "0.00",
        percent_paid: 100,
        current_phase: null,
        current_phase_display: "Fully paid",
        is_advance_captured: true,
        is_final_captured: true,
        is_fully_paid: true,
        advance_state: "PAID",
        advance_state_display: "Paid",
        final_state: "PAID",
        final_state_display: "Paid",
        project_payment_status: "FULLY_PAID",
        project_payment_status_display: "Fully paid",
        advance_can_pay: false,
        advance_blocked_reason: "The Advance Payment has already been completed.",
        final_can_pay: false,
        final_blocked_reason: "The Final Payment has already been completed.",
      })
    );
    payments.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    payments.getFinalStatus.mockResolvedValue(customerPayment("CAPTURED", { phase: "FINAL_PAYMENT" }));
    render(<BookingPaymentPage />);

    expect(await screen.findByTestId("payment-current-phase")).toHaveTextContent(/^Fully paid$/);
    expect(screen.queryByRole("button", { name: /pay now|try again|check status/i })).not.toBeInTheDocument();
    expect(await screen.findAllByText(/Payment received/)).toHaveLength(2);
  });
});
