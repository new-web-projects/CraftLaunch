import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { customerPayment } from "@/test/payment-fixtures";
import type { Payment, PaymentOrderResponse, PaymentRefreshResponse } from "@/types/payments";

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

/**
 * What a payment phase shows for every state the backend can describe it
 * in. The section decides only how to *render* each state: the state is the
 * backend's (`display_state`), "paid" is the backend's (`is_paid`), and
 * whether a payment may be started is the backend's (`canPay`). Fixtures
 * come from the shared builders, which fill in the fields the backend
 * would send with a status.
 */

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

type RefreshResult = PaymentRefreshResponse["result"];
const UNCHANGED: RefreshResult = { status: "unchanged", refreshed: false };
const UNAVAILABLE: RefreshResult = { status: "unavailable", refreshed: false };

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function props(overrides: Partial<React.ComponentProps<typeof PaymentPhaseSection>> = {}) {
  return {
    bookingId: "booking-1",
    phase: "ADVANCE_PAYMENT" as const,
    label: "Advance Payment",
    amount: "500.00",
    currency: "INR",
    canPay: true,
    blockedReason: null,
    websiteName: "Acme Site",
    onChanged: vi.fn(),
    ...overrides,
  };
}

function renderSection(overrides: Partial<React.ComponentProps<typeof PaymentPhaseSection>> = {}) {
  const all = props(overrides);
  const view = render(<PaymentPhaseSection {...all} />);
  return { ...view, onChanged: all.onChanged as ReturnType<typeof vi.fn>, all };
}

/** The state badge the section shows, by the name the backend gave it. */
function badge(label: string): HTMLElement {
  return screen.getByText(label, { selector: "[data-state]" });
}

const queryPay = () => screen.queryByRole("button", { name: /pay now|try again/i });
const queryCheck = () => screen.queryByRole("button", { name: /check status/i });

beforeEach(() => {
  vi.resetAllMocks();
  api.getAdvanceStatus.mockResolvedValue(null);
  api.getFinalStatus.mockResolvedValue(null);
  api.createAdvanceOrder.mockResolvedValue(ORDER);
  checkout.openRazorpayCheckout.mockResolvedValue(undefined);
});

// --- tests --------------------------------------------------------------

describe("a phase with no payment record yet shows the summary's state", () => {
  it("says Due, and offers Pay Now, when the summary says the phase is due", async () => {
    renderSection({ state: "DUE", stateLabel: "Due" });

    expect(badge("Due")).toHaveAttribute("data-state", "DUE");
    expect(screen.getByRole("button", { name: "Pay Now" })).toBeEnabled();
    await waitFor(() => expect(api.getAdvanceStatus).toHaveBeenCalled());
    expect(badge("Due")).toBeInTheDocument(); // there is no record to replace it
  });

  it("says Not due, with the backend's reason and no way to pay, when the phase can't be paid yet", async () => {
    renderSection({
      phase: "FINAL_PAYMENT",
      label: "Final Payment",
      state: "NOT_DUE",
      stateLabel: "Not due",
      canPay: false,
      blockedReason: "The advance payment must be completed before the final payment.",
    });

    expect(badge("Not due")).toHaveAttribute("data-state", "NOT_DUE");
    expect(screen.getByText("The advance payment must be completed before the final payment.")).toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
    await waitFor(() => expect(api.getFinalStatus).toHaveBeenCalledWith("booking-1"));
  });

  it("shows no badge at all when it has been given no state, rather than guessing one", async () => {
    renderSection();

    await waitFor(() => expect(api.getAdvanceStatus).toHaveBeenCalled());
    expect(screen.queryByText(/^(Due|Not due|Paid|Processing|Failed|Cancelled|Refunded)$/)).not.toBeInTheDocument();
    expect(document.querySelector("[data-state]")).toBeNull();
  });

  it("treats a summary that says Paid as paid before the record is read, and never offers Pay Now", async () => {
    api.getAdvanceStatus.mockReturnValue(new Promise(() => undefined)); // the read never comes back
    renderSection({ state: "PAID", stateLabel: "Paid", canPay: true });

    expect(badge("Paid")).toHaveAttribute("data-state", "PAID");
    expect(screen.getByText(/Payment received/)).toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
    expect(queryCheck()).not.toBeInTheDocument();
  });
});

describe("processing and verification pending", () => {
  it("says Processing and does not invite a second payment while the first is still going through", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("PENDING"));
    renderSection({ canPay: true, state: "DUE", stateLabel: "Due" });

    expect(await screen.findByText(/Your payment is being processed/)).toBeInTheDocument();
    expect(badge("Processing")).toHaveAttribute("data-state", "PROCESSING");
    expect(queryPay()).not.toBeInTheDocument(); // however much the summary says canPay
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
    expect(screen.queryByText(/Payment received/)).not.toBeInTheDocument();
  });

  it("says Verification pending, and that we're verifying it, once the gateway has the payment but we haven't confirmed it", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("AUTHORIZED"));
    renderSection();

    expect(await screen.findByText(/verifying it with our payment provider/)).toBeInTheDocument();
    expect(badge("Verification pending")).toHaveAttribute("data-state", "VERIFICATION_PENDING");
    expect(queryPay()).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
    expect(screen.queryByText(/Payment received/)).not.toBeInTheDocument();
  });

  it("tells the customer not to pay again in both pending states", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("PENDING"));
    const { unmount } = renderSection();
    expect(await screen.findByText(/don.t pay again/i)).toBeInTheDocument();
    unmount();

    api.getAdvanceStatus.mockResolvedValue(customerPayment("AUTHORIZED"));
    renderSection();
    expect(await screen.findByText(/don.t pay again/i)).toBeInTheDocument();
  });

  it("still shows a processing payment after a browser refresh, by asking the backend rather than assuming", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("PENDING"));
    renderSection({ state: "PROCESSING", stateLabel: "Processing" });

    expect(await screen.findByText(/Your payment is being processed/)).toBeInTheDocument();
    expect(api.getAdvanceStatus).toHaveBeenCalledWith("booking-1");
    expect(queryPay()).not.toBeInTheDocument();
  });
});

describe("paid", () => {
  it("says Paid, shows when, and leaves nothing to click", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    renderSection({ state: "DUE", stateLabel: "Due" });

    expect(await screen.findByText(/Payment received on/)).toBeInTheDocument();
    expect(badge("Paid")).toHaveAttribute("data-state", "PAID");
    expect(screen.queryByText("Due")).not.toBeInTheDocument(); // the stale summary state is gone
    expect(queryPay()).not.toBeInTheDocument();
    expect(queryCheck()).not.toBeInTheDocument();
  });

  it("calls a phase paid when the backend says money was received, even if its state says otherwise — never the other way round", async () => {
    // Contradictory fields: the worst a wrong guess could do is offer a
    // second payment for a phase that is already paid, so money received wins.
    api.getAdvanceStatus.mockResolvedValue(
      customerPayment("FAILED", { is_paid: true, display_state: "FAILED", display_state_display: "Failed" })
    );
    renderSection({ canPay: true });

    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(badge("Paid")).toHaveAttribute("data-state", "PAID");
    expect(queryPay()).not.toBeInTheDocument();
    // …and nothing else about the contradictory state is shown either.
    expect(screen.queryByText(/didn.t go through/)).not.toBeInTheDocument();
    expect(queryCheck()).not.toBeInTheDocument();
  });

  it.each([
    ["FAILED", "Failed"],
    ["CANCELLED", "Cancelled"],
    ["PROCESSING", "Processing"],
    ["VERIFICATION_PENDING", "Verification pending"],
    ["RECONCILIATION_REQUIRED", "Reconciliation required"],
  ] as const)(
    "shows a phase the backend says was paid as paid, with no %s notice, however its state is worded",
    async (state, label) => {
      api.getAdvanceStatus.mockResolvedValue(
        customerPayment("CAPTURED", { is_paid: true, display_state: state, display_state_display: label })
      );
      renderSection({ canPay: true });

      expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
      expect(badge("Paid")).toHaveAttribute("data-state", "PAID");
      for (const notice of [
        /didn.t go through/,
        /was cancelled/,
        /being processed/,
        /verifying it with our payment provider/,
        /being checked with our payment provider/,
      ]) {
        expect(screen.queryByText(notice)).not.toBeInTheDocument();
      }
      expect(queryPay()).not.toBeInTheDocument();
      expect(queryCheck()).not.toBeInTheDocument();
    }
  );

  it("does not call a phase paid because the status text says CAPTURED when the backend's own fields say it isn't", async () => {
    api.getAdvanceStatus.mockResolvedValue(
      customerPayment("CAPTURED", { is_paid: false, display_state: "VERIFICATION_PENDING", display_state_display: "Verification pending" })
    );
    renderSection({ canPay: false, blockedReason: "Not available yet." });

    expect(await screen.findByText(/verifying it with our payment provider/)).toBeInTheDocument();
    expect(screen.queryByText(/Payment received/)).not.toBeInTheDocument();
    expect(screen.queryByText("Paid")).not.toBeInTheDocument();
  });
});

describe("failed and cancelled", () => {
  it("says Failed, gives the backend's reason and offers Try Again", async () => {
    api.getAdvanceStatus.mockResolvedValue(
      customerPayment("FAILED", { failure_reason: "Your bank declined the payment." })
    );
    renderSection();

    expect(await screen.findByText(/The last attempt didn.t go through\. Your bank declined the payment\. You can try again\./)).toBeInTheDocument();
    expect(badge("Failed")).toHaveAttribute("data-state", "FAILED");
    expect(screen.getByRole("button", { name: "Try Again" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Pay Now" })).not.toBeInTheDocument();
  });

  it("does not say the customer can try again when the backend says they can't", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("FAILED"));
    renderSection({ canPay: false, blockedReason: "Online payments are not available right now." });

    expect(await screen.findByText(/The last attempt didn.t go through\./)).toBeInTheDocument();
    expect(screen.queryByText(/You can try again/)).not.toBeInTheDocument();
    expect(screen.getByText("Online payments are not available right now.")).toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
  });

  it("treats a payment that failed verification as failed, and lets the customer try again", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("VERIFICATION_FAILED"));
    renderSection();

    expect(await screen.findByRole("button", { name: "Try Again" })).toBeEnabled();
    expect(badge("Failed")).toHaveAttribute("data-state", "FAILED");
  });

  it("says Cancelled, and offers Try Again, for a cancelled attempt", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("CANCELLED"));
    renderSection();

    expect(await screen.findByText(/That attempt was cancelled\. You can try again\./)).toBeInTheDocument();
    expect(badge("Cancelled")).toHaveAttribute("data-state", "CANCELLED");
    expect(screen.getByRole("button", { name: "Try Again" })).toBeEnabled();
  });

  it("does not say the customer can try again after a cancelled attempt when the backend says they can't", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("CANCELLED"));
    renderSection({ canPay: false, blockedReason: "Online payments are not available right now." });

    expect(await screen.findByText(/That attempt was cancelled\./)).toBeInTheDocument();
    expect(screen.queryByText(/You can try again/)).not.toBeInTheDocument();
    expect(screen.getByText("Online payments are not available right now.")).toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
  });

  it("gives an expired attempt the same treatment as a cancelled one", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("EXPIRED"));
    renderSection();

    expect(await screen.findByText(/That attempt was cancelled/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try Again" })).toBeEnabled();
  });

  it("starts a fresh payment when Try Again is clicked", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("FAILED"));
    renderSection();

    await userEvent.click(await screen.findByRole("button", { name: "Try Again" }));

    await waitFor(() => expect(api.createAdvanceOrder).toHaveBeenCalledWith("booking-1"));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalledTimes(1));
  });

  describe.each([
    ["FAILED", /The last attempt didn.t go through/],
    ["CANCELLED", /That attempt was cancelled/],
  ] as const)("a %s attempt, when the customer tries again", (status, oldNotice) => {
    it("says why the new attempt couldn't start, in place of the old notice rather than on top of it", async () => {
      api.getAdvanceStatus.mockResolvedValue(customerPayment(status));
      api.createAdvanceOrder.mockRejectedValue(new Error("Online payments are not available right now."));
      renderSection();
      expect(await screen.findByText(oldNotice)).toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: "Try Again" }));

      expect(await screen.findByText("Online payments are not available right now.")).toBeInTheDocument();
      expect(screen.queryByText(oldNotice)).not.toBeInTheDocument();
    });

    it("says checkout was closed, in place of the old notice, when the customer closes it", async () => {
      api.getAdvanceStatus.mockResolvedValue(customerPayment(status));
      renderSection();
      expect(await screen.findByText(oldNotice)).toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: "Try Again" }));
      await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalledTimes(1));
      const options = checkout.openRazorpayCheckout.mock.calls[0][0] as { onDismiss: () => void };
      act(() => options.onDismiss());

      expect(await screen.findByText(/Checkout was closed before the payment was confirmed/)).toBeInTheDocument();
      expect(screen.queryByText(oldNotice)).not.toBeInTheDocument();
    });
  });
});

describe("reconciliation required", () => {
  it("says so, tells the customer nothing is needed, and does not invite a second payment", async () => {
    api.getAdvanceStatus.mockResolvedValue(
      customerPayment("PENDING", {
        display_state: "RECONCILIATION_REQUIRED",
        display_state_display: "Reconciliation required",
      })
    );
    renderSection({ canPay: true });

    expect(await screen.findByText(/being checked with our payment provider/)).toBeInTheDocument();
    expect(badge("Reconciliation required")).toHaveAttribute("data-state", "RECONCILIATION_REQUIRED");
    expect(screen.getByText(/don.t pay again/i)).toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
  });

  it("still calls a flagged payment paid when the money was received — the flag is for our team, not a reason to hide a payment", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    renderSection({ state: "RECONCILIATION_REQUIRED", stateLabel: "Reconciliation required" });

    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(screen.queryByText(/being checked with our payment provider/)).not.toBeInTheDocument();
    expect(badge("Paid")).toBeInTheDocument();
  });
});

describe("refunded", () => {
  it("says Refunded, gives the backend's reason, and is not 'received'", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("REFUNDED"));
    renderSection({
      canPay: false,
      blockedReason: "The Advance Payment was refunded. Please contact support if you need to pay again.",
    });

    expect(await screen.findByText(/was refunded\. Please contact support/)).toBeInTheDocument();
    expect(badge("Refunded")).toHaveAttribute("data-state", "REFUNDED");
    expect(screen.queryByText(/Payment received/)).not.toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
  });
});

describe("staying in step with the page", () => {
  it("reads the payment again when the page's state for the phase changes", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("PENDING"));
    const { rerender, all } = renderSection({ state: "PROCESSING", stateLabel: "Processing" });
    expect(await screen.findByText(/Your payment is being processed/)).toBeInTheDocument();
    expect(api.getAdvanceStatus).toHaveBeenCalledTimes(1);

    api.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    rerender(<PaymentPhaseSection {...all} state="PAID" stateLabel="Paid" />);

    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(api.getAdvanceStatus).toHaveBeenCalledTimes(2);
    expect(badge("Paid")).toBeInTheDocument();
  });

  it("drops the 'checkout was closed' notice once the phase turns out to have been paid", async () => {
    const { rerender, all } = renderSection({ state: "DUE", stateLabel: "Due" });
    await userEvent.click(await screen.findByRole("button", { name: "Pay Now" }));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalledTimes(1));
    const options = checkout.openRazorpayCheckout.mock.calls[0][0] as { onDismiss: () => void };
    act(() => options.onDismiss());
    expect(await screen.findByText(/Checkout was closed before the payment was confirmed/)).toBeInTheDocument();

    // The customer had paid after all, and the page finds out.
    api.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    rerender(<PaymentPhaseSection {...all} state="PAID" stateLabel="Paid" />);

    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(screen.queryByText(/Checkout was closed/)).not.toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
    expect(queryCheck()).not.toBeInTheDocument();
  });

  it("does not read it again when nothing the phase shows has changed", async () => {
    api.getAdvanceStatus.mockResolvedValue(customerPayment("PENDING"));
    const { rerender, all } = renderSection({ state: "PROCESSING", stateLabel: "Processing" });
    await screen.findByText(/Your payment is being processed/);

    rerender(<PaymentPhaseSection {...all} state="PROCESSING" stateLabel="Processing" />);
    await act(async () => undefined);

    expect(api.getAdvanceStatus).toHaveBeenCalledTimes(1);
  });

  it("lets a newer answer win over an older one that arrives late", async () => {
    const older = deferred<Payment | null>();
    api.getAdvanceStatus.mockReturnValueOnce(older.promise);
    const { rerender, all } = renderSection({ state: "PROCESSING", stateLabel: "Processing" });

    api.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    rerender(<PaymentPhaseSection {...all} state="PAID" stateLabel="Paid" />);
    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();

    await act(async () => older.resolve(customerPayment("PENDING"))); // the old read, late

    expect(screen.getByText(/Payment received/)).toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
  });

  it("ignores an answer that arrives after the phase has gone", async () => {
    const late = deferred<Payment | null>();
    api.getAdvanceStatus.mockReturnValue(late.promise);
    const { unmount } = renderSection();
    unmount();

    await act(async () => late.resolve(customerPayment("CAPTURED")));

    expect(screen.queryByText(/Payment received/)).not.toBeInTheDocument();
  });
});

describe("Check Status (the secure refresh)", () => {
  const pending = () => customerPayment("PENDING");

  it("asks the backend to check with the gateway first, then reads the payment as the books now stand", async () => {
    api.getAdvanceStatus.mockResolvedValue(pending());
    const onRefresh = vi.fn().mockResolvedValue(UNCHANGED);
    renderSection({ onRefresh });
    await screen.findByText(/Your payment is being processed/);

    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    await waitFor(() => expect(api.getAdvanceStatus).toHaveBeenCalledTimes(2));
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(onRefresh.mock.invocationCallOrder[0]).toBeLessThan(api.getAdvanceStatus.mock.invocationCallOrder[1]);
  });

  it("shows the payment and tells the page when the check finds it was paid", async () => {
    api.getAdvanceStatus.mockResolvedValue(pending());
    const onRefresh = vi.fn().mockResolvedValue({ status: "updated", refreshed: true } satisfies RefreshResult);
    const { onChanged } = renderSection({ onRefresh });
    await screen.findByText(/Your payment is being processed/);

    api.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(queryCheck()).not.toBeInTheDocument();
  });

  it("stays quiet — no error, no page reload — when the payment is still pending", async () => {
    api.getAdvanceStatus.mockResolvedValue(pending());
    const onRefresh = vi.fn().mockResolvedValue(UNCHANGED);
    const { onChanged } = renderSection({ onRefresh });
    await screen.findByText(/Your payment is being processed/);

    await userEvent.click(screen.getByRole("button", { name: /check status/i }));
    await waitFor(() => expect(api.getAdvanceStatus).toHaveBeenCalledTimes(2));

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(onChanged).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
  });

  it("says nothing was updated, and does not claim a result, when the gateway couldn't be reached", async () => {
    api.getAdvanceStatus.mockResolvedValue(pending());
    const onRefresh = vi.fn().mockResolvedValue(UNAVAILABLE);
    const { onChanged } = renderSection({ onRefresh });
    await screen.findByText(/Your payment is being processed/);

    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    const alert = await screen.findByRole("alert");
    expect(within(alert).getByText(/couldn.t reach our payment provider just now, so nothing was updated/)).toBeInTheDocument();
    expect(screen.queryByText(/Your payment is being processed/)).not.toBeInTheDocument(); // one message, not two
    expect(onChanged).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
  });

  it("says it couldn't check, and keeps the button, when the request itself fails", async () => {
    api.getAdvanceStatus.mockResolvedValue(pending());
    const onRefresh = vi.fn().mockRejectedValue(new Error("Network error"));
    const { onChanged } = renderSection({ onRefresh });
    await screen.findByText(/Your payment is being processed/);

    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    expect(await screen.findByText(/Couldn.t check the payment status/)).toBeInTheDocument();
    expect(screen.queryByText(/Your payment is being processed/)).not.toBeInTheDocument(); // one message, not two
    expect(onChanged).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
  });

  it("disables the button and says Checking… while the check runs, and sends one request however often it is clicked", async () => {
    api.getAdvanceStatus.mockResolvedValue(pending());
    const check = deferred<RefreshResult>();
    const onRefresh = vi.fn().mockReturnValue(check.promise);
    renderSection({ onRefresh });
    await screen.findByText(/Your payment is being processed/);

    const button = screen.getByRole("button", { name: /check status/i });
    await act(async () => {
      button.click();
      button.click(); // lands before React has re-rendered the button as disabled
    });

    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: /checking/i })).toBeDisabled();

    await act(async () => check.resolve(UNCHANGED));
    expect(screen.getByRole("button", { name: /check status/i })).toBeEnabled();
    expect(onRefresh).toHaveBeenCalledTimes(1);
  });

  it("only re-reads the payment when the viewer can't ask for a check (an admin looking on)", async () => {
    api.getAdvanceStatus.mockResolvedValue(pending());
    renderSection(); // no onRefresh
    await screen.findByText(/Your payment is being processed/);

    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    await waitFor(() => expect(api.getAdvanceStatus).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("clears the 'couldn't confirm' warning once a check finds the payment settled", async () => {
    api.verifyAdvancePayment.mockRejectedValue(new Error("Network error"));
    const onRefresh = vi.fn().mockResolvedValue(UNCHANGED);
    renderSection({ onRefresh });
    await userEvent.click(screen.getByRole("button", { name: "Pay Now" }));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalled());
    const options = checkout.openRazorpayCheckout.mock.calls[0][0] as { onSuccess: (r: typeof CHECKOUT_RESULT) => void };
    await act(async () => {
      options.onSuccess(CHECKOUT_RESULT);
    });
    expect(await screen.findByText(/couldn.t confirm your payment right away/i)).toBeInTheDocument();
    await waitFor(() => expect(onRefresh).toHaveBeenCalledTimes(1)); // the quiet look the section takes by itself

    api.getAdvanceStatus.mockResolvedValue(customerPayment("CAPTURED"));
    await userEvent.click(screen.getByRole("button", { name: /check status/i }));

    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(screen.queryByText(/couldn.t confirm/i)).not.toBeInTheDocument();
  });
});

describe("while a payment is processing", () => {
  async function openCheckout() {
    await userEvent.click(screen.getByRole("button", { name: "Pay Now" }));
    await waitFor(() => expect(checkout.openRazorpayCheckout).toHaveBeenCalled());
    return checkout.openRazorpayCheckout.mock.calls[0][0] as { onSuccess: (r: typeof CHECKOUT_RESULT) => void };
  }

  it("never calls a payment paid on the strength of what checkout handed back — only on the backend's answer", async () => {
    const verify = deferred<Payment>();
    api.verifyAdvancePayment.mockReturnValue(verify.promise);
    renderSection();
    const options = await openCheckout();

    await act(async () => {
      options.onSuccess(CHECKOUT_RESULT);
    });

    expect(screen.getByRole("button", { name: "Confirming payment…" })).toBeDisabled();
    expect(screen.queryByText(/Payment received/)).not.toBeInTheDocument();
    expect(screen.queryByText("Paid")).not.toBeInTheDocument();
    expect(api.verifyAdvancePayment).toHaveBeenCalledWith("booking-1", CHECKOUT_RESULT);

    await act(async () => verify.resolve(customerPayment("CAPTURED")));
    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
  });

  it("shows Verification pending, not Paid, when the backend has the payment but hasn't confirmed it — and tells the page to look", async () => {
    api.verifyAdvancePayment.mockResolvedValue(customerPayment("AUTHORIZED"));
    const { onChanged } = renderSection();
    const options = await openCheckout();

    await act(async () => {
      options.onSuccess(CHECKOUT_RESULT);
    });

    expect(await screen.findByText(/verifying it with our payment provider/)).toBeInTheDocument();
    expect(badge("Verification pending")).toBeInTheDocument();
    expect(screen.queryByText(/Payment received/)).not.toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it("shows Failed, with the reason, and offers Try Again when the backend rejected the payment", async () => {
    api.verifyAdvancePayment.mockResolvedValue(
      customerPayment("VERIFICATION_FAILED", { failure_reason: "The payment could not be verified." })
    );
    renderSection();
    const options = await openCheckout();

    await act(async () => {
      options.onSuccess(CHECKOUT_RESULT);
    });

    expect(await screen.findByText(/The payment could not be verified\./)).toBeInTheDocument();
    expect(badge("Failed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try Again" })).toBeEnabled();
  });

  it("keeps a double-clicked Pay Now to one order", async () => {
    const order = deferred<PaymentOrderResponse>();
    api.createAdvanceOrder.mockReturnValue(order.promise);
    renderSection();

    const button = screen.getByRole("button", { name: "Pay Now" });
    await act(async () => {
      button.click();
      button.click();
    });

    expect(api.createAdvanceOrder).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Opening…" })).toBeDisabled();
    await act(async () => order.resolve(ORDER));
  });
});

describe("the final payment", () => {
  it("reads, creates and verifies through the final-payment endpoints, and shows its own state", async () => {
    api.getFinalStatus.mockResolvedValue(customerPayment("CAPTURED", { phase: "FINAL_PAYMENT" }));
    renderSection({ phase: "FINAL_PAYMENT", label: "Final Payment", state: "DUE", stateLabel: "Due" });

    expect(await screen.findByText(/Payment received/)).toBeInTheDocument();
    expect(api.getFinalStatus).toHaveBeenCalledWith("booking-1");
    expect(api.getAdvanceStatus).not.toHaveBeenCalled();
    expect(screen.getByText("Final Payment")).toBeInTheDocument();
    expect(queryPay()).not.toBeInTheDocument();
  });
});
