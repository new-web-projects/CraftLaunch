import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/types/auth";
import type { BookingDetail } from "@/types/bookings";
import type { Payment, ProjectPaymentSummary } from "@/types/payments";

// --- module mocks -------------------------------------------------------

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
const bookings = vi.hoisted(() => ({ detail: vi.fn() }));
const payments = vi.hoisted(() => ({
  getSummary: vi.fn(),
  getAdvanceStatus: vi.fn(),
  getFinalStatus: vi.fn(),
  createAdvanceOrder: vi.fn(),
  createFinalOrder: vi.fn(),
  verifyAdvancePayment: vi.fn(),
  verifyFinalPayment: vi.fn(),
}));
const checkout = vi.hoisted(() => ({ openRazorpayCheckout: vi.fn() }));
// Whoever is "signed in" for the test; the real RequireRole reads this.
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

// --- fixtures -----------------------------------------------------------

function booking(statusCode: string): BookingDetail {
  return { id: "booking-1", website_name: "Acme Site", status: { code: statusCode } } as unknown as BookingDetail;
}

function summary(overrides: Partial<ProjectPaymentSummary> = {}): ProjectPaymentSummary {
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
    percent_paid: 0,
    current_phase: "ADVANCE_PAYMENT",
    current_phase_display: "Advance Payment",
    advance_payment_id: null,
    advance_payment_status: null,
    final_payment_id: null,
    final_payment_status: null,
    is_advance_captured: false,
    is_final_captured: false,
    gateway_enabled: true,
    advance_can_pay: true,
    advance_blocked_reason: null,
    final_can_pay: false,
    final_blocked_reason: "The advance payment must be completed before the final payment.",
    ...overrides,
  };
}

function capturedAdvance(): Payment {
  return {
    id: "pay-1", phase: "ADVANCE_PAYMENT", phase_display: "Advance Payment", amount: "500.00", currency: "INR",
    status: "CAPTURED", status_display: "Captured", is_paid: true, created_at: "", updated_at: "",
    captured_at: "2026-01-02T00:00:00Z", failure_reason: "",
  };
}

beforeEach(() => {
  vi.resetAllMocks();
  auth.user = { username: "cust", email: "cust@example.com", role: "CUSTOMER" };
  auth.isLoading = false;
  bookings.detail.mockResolvedValue(booking("accepted"));
  payments.getSummary.mockResolvedValue(summary());
  payments.getAdvanceStatus.mockResolvedValue(null);
  payments.getFinalStatus.mockResolvedValue(null);
  checkout.openRazorpayCheckout.mockResolvedValue(undefined);
});

// --- tests --------------------------------------------------------------

describe("booking payment page", () => {
  it("renders the summary's figures in the summary's currency", async () => {
    payments.getSummary.mockResolvedValue(summary({ currency: "USD", total_amount: "2000.00", advance_amount: "1000.00" }));
    render(<BookingPaymentPage />);
    expect(await screen.findByText("Payment Summary")).toBeInTheDocument();
    expect(screen.getAllByText(/\$2,000\.00/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/₹/)).not.toBeInTheDocument();
  });

  it("offers Pay Now for the phase the backend says is payable and the backend's reason for the other", async () => {
    render(<BookingPaymentPage />);
    expect(await screen.findByText("Advance Payment")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Pay Now" })).toHaveLength(1);
    expect(screen.getByText("The advance payment must be completed before the final payment.")).toBeInTheDocument();
  });

  it("trusts the backend, not the project status, about what can be paid", async () => {
    // A completed project: the old hardcoded status lists offered Pay on
    // it. The backend (here) says it can't be paid — and that wins.
    bookings.detail.mockResolvedValue(booking("completed"));
    payments.getSummary.mockResolvedValue(
      summary({
        advance_can_pay: false,
        advance_blocked_reason: "This project is not yet eligible for the advance payment.",
        final_can_pay: false,
        final_blocked_reason: "This project is not yet eligible for the final payment.",
      })
    );
    render(<BookingPaymentPage />);
    expect(await screen.findByText("This project is not yet eligible for the advance payment.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Pay Now" })).not.toBeInTheDocument();
  });

  it("shows nothing payable when the gateway is unavailable, with the backend's wording", async () => {
    payments.getSummary.mockResolvedValue(
      summary({
        gateway_enabled: false,
        advance_can_pay: false,
        advance_blocked_reason: "Online payments are not available right now.",
      })
    );
    render(<BookingPaymentPage />);
    expect(await screen.findByText("Online payments are not available right now.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Pay Now" })).not.toBeInTheDocument();
  });

  it("sends someone who can't see this booking to the unauthorized page", async () => {
    bookings.detail.mockRejectedValue(new ApiError(404, { detail: "Not found." }));
    render(<BookingPaymentPage />);
    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith("/unauthorized"));
  });

  it("shows the load error and recovers when Try again succeeds", async () => {
    payments.getSummary.mockRejectedValueOnce(new ApiError(500, { detail: "Server exploded." }));
    render(<BookingPaymentPage />);
    expect(await screen.findByText("Server exploded.")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Payment Summary")).toBeInTheDocument();
    expect(screen.queryByText("Server exploded.")).not.toBeInTheDocument();
  });

  it("re-reads the summary after a capture, so the final payment unlocks without a page refresh", async () => {
    payments.getSummary
      .mockResolvedValueOnce(summary())
      .mockResolvedValue(
        summary({
          amount_paid: "500.00",
          amount_due: "500.00",
          percent_paid: 50,
          current_phase: "FINAL_PAYMENT",
          current_phase_display: "Final Payment",
          is_advance_captured: true,
          advance_can_pay: false,
          advance_blocked_reason: "The Advance Payment has already been completed.",
          final_can_pay: true,
          final_blocked_reason: null,
        })
      );
    payments.createAdvanceOrder.mockResolvedValue({
      id: "o1", payment_id: "pay-1", phase: "ADVANCE_PAYMENT", razorpay_order_id: "order_1", amount: "500.00",
      amount_paise: 50000, currency: "INR", status: "CREATED", razorpay_key_id: "rzp_test_k", created_at: "",
    });
    payments.verifyAdvancePayment.mockResolvedValue(capturedAdvance());

    render(<BookingPaymentPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Pay Now" }));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalled());

    const options = checkout.openRazorpayCheckout.mock.calls[0][0] as {
      onSuccess: (r: { razorpay_order_id: string; razorpay_payment_id: string; razorpay_signature: string }) => void;
    };
    await act(async () => {
      options.onSuccess({ razorpay_order_id: "order_1", razorpay_payment_id: "pay_1", razorpay_signature: "sig" });
    });

    // Final payment is now offered; the advance shows as received.
    await waitFor(() => expect(screen.getByRole("button", { name: "Pay Now" })).toBeInTheDocument());
    expect(screen.getAllByRole("button", { name: "Pay Now" })).toHaveLength(1);
    expect(screen.getByText(/Payment received/)).toBeInTheDocument();
    expect(payments.getSummary).toHaveBeenCalledTimes(2);
    // ...and the summary card moved on to the next step without a refresh.
    expect(screen.getByTestId("payment-current-phase")).toHaveTextContent("Next: Final Payment");
    expect(screen.getByText("50% paid")).toBeInTheDocument();
  });
});

describe("booking payment page — progress and the split", () => {
  it("shows how far along the customer is and which payment is next", async () => {
    payments.getSummary.mockResolvedValue(
      summary({
        amount_paid: "500.00",
        amount_due: "500.00",
        percent_paid: 50,
        current_phase: "FINAL_PAYMENT",
        current_phase_display: "Final Payment",
      })
    );
    render(<BookingPaymentPage />);

    expect(await screen.findByTestId("payment-current-phase")).toHaveTextContent("Next: Final Payment");
    expect(screen.getByText("50% paid")).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: /share of the total/i })).toHaveAttribute("aria-valuenow", "50");
  });

  it("says 'Fully paid' — not 'Next: …' — once nothing is left to pay", async () => {
    payments.getSummary.mockResolvedValue(
      summary({
        amount_paid: "1000.00",
        amount_due: "0.00",
        percent_paid: 100,
        current_phase: null,
        current_phase_display: "Fully paid",
        is_advance_captured: true,
        is_final_captured: true,
        advance_can_pay: false,
        final_can_pay: false,
      })
    );
    render(<BookingPaymentPage />);

    expect(await screen.findByTestId("payment-current-phase")).toHaveTextContent(/^Fully paid$/);
    expect(screen.getByText("100% paid")).toBeInTheDocument();
  });

  it("labels the two phases with the backend's split, not a percentage of its own", async () => {
    payments.getSummary.mockResolvedValue(
      summary({ advance_percent: 30, final_percent: 70, advance_amount: "300.00", final_amount: "700.00" })
    );
    render(<BookingPaymentPage />);

    expect(await screen.findByText("Advance (30%)")).toBeInTheDocument();
    expect(screen.getByText("Final (70%)")).toBeInTheDocument();
    expect(screen.queryByText(/\(50%\)/)).not.toBeInTheDocument();
  });
});

describe("booking payment page — who may open it", () => {
  it("lets the customer in", async () => {
    render(<BookingPaymentPage />);
    expect(await screen.findByText("Payment Summary")).toBeInTheDocument();
    expect(nav.replace).not.toHaveBeenCalled();
  });

  it("shows an admin the page, with the backend's reason that they can't pay and no Pay button", async () => {
    auth.user = { username: "admin", email: "admin@example.com", role: "ADMIN" };
    payments.getSummary.mockResolvedValue(
      summary({
        advance_can_pay: false,
        advance_blocked_reason: "Only the customer who booked this project can make payments.",
      })
    );
    render(<BookingPaymentPage />);

    expect(await screen.findByText("Payment Summary")).toBeInTheDocument();
    expect(screen.getByText("Only the customer who booked this project can make payments.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Pay Now" })).not.toBeInTheDocument();
  });

  it("does not show an assigned developer the page — they have no amounts to render", async () => {
    auth.user = { username: "dev", email: "dev@example.com", role: "DEVELOPER" };
    render(<BookingPaymentPage />);

    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith("/access-denied"));
    expect(screen.queryByText("Payment Summary")).not.toBeInTheDocument();
    // Nothing was requested on their behalf either: the developer-safe
    // summary would have been missing the fields this page reads.
    expect(payments.getSummary).not.toHaveBeenCalled();
    expect(bookings.detail).not.toHaveBeenCalled();
  });
});