import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Payment, PaymentOrderResponse, PaymentStatus } from "@/types/payments";

// --- module mocks -------------------------------------------------------

const api = vi.hoisted(() => ({
  getAdvanceStatus: vi.fn(),
  getFinalStatus: vi.fn(),
  createAdvanceOrder: vi.fn(),
  createFinalOrder: vi.fn(),
  verifyAdvancePayment: vi.fn(),
  verifyFinalPayment: vi.fn(),
}));
const checkout = vi.hoisted(() => ({ openRazorpayCheckout: vi.fn() }));

vi.mock("@/lib/payments-api", () => ({ paymentsApi: api }));
vi.mock("@/lib/razorpay-checkout", () => checkout);
vi.mock("@/contexts/auth-context", () => ({
  useAuth: () => ({ user: { username: "cust", email: "cust@example.com" } }),
}));

import { PaymentPhaseSection } from "../payment-phase-section";

// --- fixtures -----------------------------------------------------------

const ORDER: PaymentOrderResponse = {
  id: "order-1",
  payment_id: "pay-1",
  phase: "ADVANCE_PAYMENT",
  razorpay_order_id: "order_RZP1",
  amount: "500.00",
  amount_paise: 50000,
  currency: "INR",
  status: "CREATED",
  razorpay_key_id: "rzp_test_key",
  created_at: "2026-01-01T00:00:00Z",
};

const CHECKOUT_RESULT = {
  razorpay_order_id: "order_RZP1",
  razorpay_payment_id: "pay_RZP1",
  razorpay_signature: "sig",
};

/** Statuses the *backend* reports as `is_paid` — fixture data only. The
 * component under test never looks at the status to decide that. */
const PAID_BY_THE_BACKEND = new Set<PaymentStatus>(["CAPTURED", "PARTIALLY_REFUNDED"]);

function payment(status: PaymentStatus, extra: Partial<Payment> = {}): Payment {
  return {
    id: "pay-1",
    phase: "ADVANCE_PAYMENT",
    phase_display: "Advance Payment",
    amount: "500.00",
    currency: "INR",
    status,
    status_display: status.replace(/_/g, " ").toLowerCase(),
    is_paid: PAID_BY_THE_BACKEND.has(status),
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    captured_at: PAID_BY_THE_BACKEND.has(status) ? "2026-01-02T00:00:00Z" : null,
    failure_reason: "",
    ...extra,
  };
}

/** The options the section handed to openRazorpayCheckout — lets a test
 * play the part of Razorpay's modal calling back. */
function lastCheckoutOptions() {
  const calls = checkout.openRazorpayCheckout.mock.calls;
  return calls[calls.length - 1][0] as {
    order: PaymentOrderResponse;
    onSuccess: (r: typeof CHECKOUT_RESULT) => void;
    onDismiss: () => void;
  };
}

/** Razorpay's handler ignores whatever the callback returns, so these
 * deliberately don't hand the callback's promise to act() — doing so
 * would make a test that holds verification open wait on it forever. */
async function fireSuccess() {
  await act(async () => {
    lastCheckoutOptions().onSuccess(CHECKOUT_RESULT);
  });
}

async function fireDismiss() {
  await act(async () => {
    lastCheckoutOptions().onDismiss();
  });
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function renderSection(props: Partial<React.ComponentProps<typeof PaymentPhaseSection>> = {}) {
  const onCaptured = vi.fn();
  render(
    <PaymentPhaseSection
      bookingId="booking-1"
      phase="ADVANCE_PAYMENT"
      label="Advance Payment"
      amount="500.00"
      currency="INR"
      canPay
      blockedReason={null}
      websiteName="Acme Site"
      onCaptured={onCaptured}
      {...props}
    />
  );
  return { onCaptured };
}

beforeEach(() => {
  vi.resetAllMocks();
  api.getAdvanceStatus.mockResolvedValue(null);
  api.createAdvanceOrder.mockResolvedValue(ORDER);
  checkout.openRazorpayCheckout.mockResolvedValue(undefined);
});

// --- tests --------------------------------------------------------------

describe("PaymentPhaseSection — what is offered", () => {
  it("shows the amount in the currency the backend sent and a Pay Now button", async () => {
    renderSection({ amount: "1250.50", currency: "INR" });
    expect(screen.getByText(/₹1,250\.50/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pay Now" })).toBeEnabled();
    await waitFor(() => expect(api.getAdvanceStatus).toHaveBeenCalledWith("booking-1"));
  });

  it("shows the backend's reason, and no Pay button, when the backend says it can't be paid", async () => {
    renderSection({ canPay: false, blockedReason: "This project is not yet eligible for the advance payment." });
    expect(screen.getByText("This project is not yet eligible for the advance payment.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /pay now|try again/i })).not.toBeInTheDocument();
    await waitFor(() => expect(api.getAdvanceStatus).toHaveBeenCalled());
  });

  it("uses the final-payment endpoints for the final phase", async () => {
    api.getFinalStatus.mockResolvedValue(null);
    api.createFinalOrder.mockResolvedValue({ ...ORDER, phase: "FINAL_PAYMENT" });
    renderSection({ phase: "FINAL_PAYMENT", label: "Final Payment" });
    await userEvent.click(screen.getByRole("button", { name: "Pay Now" }));
    await waitFor(() => expect(api.createFinalOrder).toHaveBeenCalledWith("booking-1"));
    expect(api.createAdvanceOrder).not.toHaveBeenCalled();
  });

  it("shows 'Payment received' and no Pay button once the backend reports it captured", async () => {
    api.getAdvanceStatus.mockResolvedValue(payment("CAPTURED"));
    renderSection();
    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /pay now/i })).not.toBeInTheDocument();
  });

  it("treats a partly refunded phase as paid — the money was received", async () => {
    api.getAdvanceStatus.mockResolvedValue(payment("PARTIALLY_REFUNDED"));
    renderSection({ canPay: false, blockedReason: "The Advance Payment has already been completed." });
    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(screen.getByText("partially refunded")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /pay now|try again/i })).not.toBeInTheDocument();
  });

  it("shows the backend's reason, not 'Payment received', for a fully refunded phase", async () => {
    api.getAdvanceStatus.mockResolvedValue(payment("REFUNDED"));
    renderSection({
      canPay: false,
      blockedReason: "The Advance Payment was refunded. Please contact support if you need to pay again.",
    });
    expect(await screen.findByText(/was refunded\. Please contact support/)).toBeInTheDocument();
    expect(screen.queryByText(/Payment received/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /pay now|try again/i })).not.toBeInTheDocument();
  });

  it("goes by the backend's is_paid, not by the status text", async () => {
    // A status this component has never heard of, but which the backend
    // says is paid: it is paid.
    api.getAdvanceStatus.mockResolvedValue(payment("FAILED", { is_paid: true }));
    renderSection({ canPay: false, blockedReason: "Already paid." });
    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
  });

  it("does not call a payment received just because its status says CAPTURED, if the backend says it isn't paid", async () => {
    api.getAdvanceStatus.mockResolvedValue(payment("CAPTURED", { is_paid: false }));
    renderSection({ canPay: false, blockedReason: "Not available yet." });
    expect(await screen.findByText("Not available yet.")).toBeInTheDocument();
    expect(screen.queryByText(/Payment received/)).not.toBeInTheDocument();
  });

  it("offers Try Again, with a gentle note, after a failed attempt", async () => {
    api.getAdvanceStatus.mockResolvedValue(payment("FAILED"));
    renderSection();
    expect(await screen.findByRole("button", { name: "Try Again" })).toBeEnabled();
    expect(screen.getByText(/last attempt didn.t go through/i)).toBeInTheDocument();
  });
});

describe("PaymentPhaseSection — starting a payment", () => {
  it("creates an order once and opens checkout with it", async () => {
    renderSection();
    await userEvent.click(screen.getByRole("button", { name: "Pay Now" }));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalledTimes(1));
    expect(api.createAdvanceOrder).toHaveBeenCalledTimes(1);
    expect(lastCheckoutOptions().order).toEqual(ORDER);
  });

  it("ignores repeated clicks while an order is being created", async () => {
    const order = deferred<PaymentOrderResponse>();
    api.createAdvanceOrder.mockReturnValue(order.promise);
    renderSection();

    const button = screen.getByRole("button", { name: "Pay Now" });
    await userEvent.click(button);
    await userEvent.click(screen.getByRole("button", { name: "Opening…" }));
    await userEvent.click(screen.getByRole("button", { name: "Opening…" }));

    expect(api.createAdvanceOrder).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Opening…" })).toBeDisabled();

    await act(async () => order.resolve(ORDER));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalledTimes(1));
  });

  it("ignores a second click that lands before React has re-rendered the button as disabled", async () => {
    // Both clicks are dispatched inside one act() scope, so the DOM
    // still shows an enabled button when the second arrives — only the
    // handler's own guard can stop a second order being requested.
    const order = deferred<PaymentOrderResponse>();
    api.createAdvanceOrder.mockReturnValue(order.promise);
    renderSection();

    const button = screen.getByRole("button", { name: "Pay Now" });
    await act(async () => {
      button.click();
      button.click();
    });

    expect(api.createAdvanceOrder).toHaveBeenCalledTimes(1);
    await act(async () => order.resolve(ORDER));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalledTimes(1));
  });

  it("ignores clicks while checkout is open", async () => {
    renderSection();
    await userEvent.click(screen.getByRole("button", { name: "Pay Now" }));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalled());
    await userEvent.click(screen.getByRole("button", { name: "Opening…" }));
    expect(api.createAdvanceOrder).toHaveBeenCalledTimes(1);
    expect(checkout.openRazorpayCheckout).toHaveBeenCalledTimes(1);
  });

  it("shows the backend's message and re-enables the button when the order can't be created", async () => {
    api.createAdvanceOrder.mockRejectedValue(new Error("Online payments are not available right now."));
    renderSection();
    await userEvent.click(screen.getByRole("button", { name: "Pay Now" }));
    expect(await screen.findByText("Online payments are not available right now.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pay Now" })).toBeEnabled();
    expect(checkout.openRazorpayCheckout).not.toHaveBeenCalled();
  });

  it("shows the error and re-enables the button when the checkout script can't load", async () => {
    checkout.openRazorpayCheckout.mockRejectedValue(new Error("Could not load the payment gateway."));
    renderSection();
    await userEvent.click(screen.getByRole("button", { name: "Pay Now" }));
    expect(await screen.findByText("Could not load the payment gateway.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pay Now" })).toBeEnabled();
  });
});

describe("PaymentPhaseSection — after checkout", () => {
  async function openCheckout() {
    await userEvent.click(screen.getByRole("button", { name: "Pay Now" }));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalled());
  }

  it("verifies on the backend, then shows the captured state and tells the page", async () => {
    api.verifyAdvancePayment.mockResolvedValue(payment("CAPTURED"));
    const { onCaptured } = renderSection();
    await openCheckout();

    await fireSuccess();

    expect(api.verifyAdvancePayment).toHaveBeenCalledWith("booking-1", CHECKOUT_RESULT);
    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(onCaptured).toHaveBeenCalledTimes(1);
  });

  it("shows 'Confirming payment…' while verifying, with the button disabled", async () => {
    const verify = deferred<Payment>();
    api.verifyAdvancePayment.mockReturnValue(verify.promise);
    renderSection();
    await openCheckout();

    await fireSuccess();
    expect(screen.getByRole("button", { name: "Confirming payment…" })).toBeDisabled();

    await act(async () => verify.resolve(payment("CAPTURED")));
    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
  });

  it("never says the payment failed when verification can't be completed — it points to Check Status", async () => {
    api.verifyAdvancePayment.mockRejectedValue(new Error("Network error"));
    api.getAdvanceStatus.mockResolvedValue(payment("PENDING"));
    const { onCaptured } = renderSection();
    await openCheckout();

    await fireSuccess();

    expect(await screen.findByText(/couldn.t confirm your payment right away/i)).toBeInTheDocument();
    expect(screen.queryByText(/payment failed/i)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
    expect(onCaptured).not.toHaveBeenCalled();
  });

  it("Check Status asks the backend and, if it was in fact captured, shows it and tells the page", async () => {
    api.verifyAdvancePayment.mockRejectedValue(new Error("Network error"));
    api.getAdvanceStatus.mockResolvedValue(payment("PENDING"));
    const { onCaptured } = renderSection();
    await openCheckout();
    await fireSuccess();
    await screen.findByText(/couldn.t confirm/i);

    api.getAdvanceStatus.mockResolvedValue(payment("CAPTURED"));
    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(onCaptured).toHaveBeenCalledTimes(1);
  });

  it("says closing checkout isn't a failure and keeps both Try again and Check Status available", async () => {
    renderSection();
    await openCheckout();

    await fireDismiss();

    expect(screen.getByText(/checkout was closed before the payment was confirmed/i)).toBeInTheDocument();
    expect(screen.queryByText(/failed/i)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pay Now" })).toBeEnabled();
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
  });

  it("does not treat a 'modal closed' callback arriving mid-verification as the customer walking away", async () => {
    const verify = deferred<Payment>();
    api.verifyAdvancePayment.mockReturnValue(verify.promise);
    renderSection();
    await openCheckout();

    await fireSuccess();
    await fireDismiss(); // Razorpay closes its modal right after success

    expect(screen.queryByText(/checkout was closed/i)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Confirming payment…" })).toBeDisabled();

    await act(async () => verify.resolve(payment("CAPTURED")));
    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
  });
});

describe("PaymentPhaseSection — a refresh mid-flow", () => {
  it("asks the backend what happened rather than assuming nothing did, and offers Check Status for an unconfirmed payment", async () => {
    api.getAdvanceStatus.mockResolvedValue(payment("AUTHORIZED"));
    renderSection();
    expect(await screen.findByRole("button", { name: /check status/i })).toBeInTheDocument();
    expect(api.getAdvanceStatus).toHaveBeenCalledWith("booking-1");
  });

  it("still offers Check Status for an unconfirmed payment when a new payment is no longer allowed", async () => {
    api.getAdvanceStatus.mockResolvedValue(payment("PENDING"));
    renderSection({ canPay: false, blockedReason: "Online payments are not available right now." });
    expect(await screen.findByRole("button", { name: /check status/i })).toBeInTheDocument();
    expect(screen.getByText("Online payments are not available right now.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /pay now/i })).not.toBeInTheDocument();
  });
});