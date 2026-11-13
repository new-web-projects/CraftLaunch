import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { adminPaymentDetail } from "@/test/payment-fixtures";
import { ApiError, type ApiErrorBody } from "@/types/auth";
import type { AdminPaymentDetail, ReconcileResult } from "@/types/payments";

// --- module mocks -------------------------------------------------------

const api = vi.hoisted(() => ({
  adminGetPayment: vi.fn(),
  adminReconcilePayment: vi.fn(),
  adminResolveReview: vi.fn(),
}));

vi.mock("@/lib/payments-api", () => ({ paymentsApi: api }));

import { AdminPaymentDetailPanel } from "../admin-payment-detail";

// --- fixtures -----------------------------------------------------------

const FLAGGED_REASON = "Razorpay payment pay_SECOND was captured for a payment that was already paid.";

function flagged(overrides: Partial<AdminPaymentDetail> = {}) {
  return adminPaymentDetail({ needs_review: true, review_reason: FLAGGED_REASON, ...overrides });
}

function reconciled(result: ReconcileResult["status"], payment: AdminPaymentDetail) {
  return { result: { status: result, match: result === "match" ? true : result === "mismatch" ? false : null }, payment };
}

/**
 * The error the API actually sends for a rule it refuses to break: DRF
 * serializes a service's ValidationError as {"detail": ["message"]}. The
 * declared ApiErrorBody types `detail` as a plain string (and the login
 * and registration pages rely on that), so the realistic wire shape is
 * built explicitly here rather than by widening a type other pages read.
 */
function refusedWithList(status: number, message: string) {
  return new ApiError(status, { detail: [message] } as unknown as ApiErrorBody);
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function renderPanel(onChanged = vi.fn()) {
  render(<AdminPaymentDetailPanel paymentId="payment-1" onChanged={onChanged} />);
  return { onChanged };
}

beforeEach(() => {
  vi.resetAllMocks();
  api.adminGetPayment.mockResolvedValue(adminPaymentDetail());
});

// --- tests --------------------------------------------------------------

describe("AdminPaymentDetailPanel — what it shows", () => {
  it("loads the payment by id and shows its orders, transactions and refunds", async () => {
    renderPanel();

    const orders = await screen.findByRole("region", { name: "Razorpay orders" });
    expect(api.adminGetPayment).toHaveBeenCalledWith("payment-1");
    expect(within(orders).getByText("order_RZP1")).toBeInTheDocument();
    expect(within(orders).getByText("pay_RZP1")).toBeInTheDocument();
    expect(within(orders).getByText("rfnd_RZP1")).toBeInTheDocument();
    expect(within(orders).getByText(/₹100\.00/)).toBeInTheDocument(); // the refund, in the order's currency
    expect(within(orders).getByText("Processed")).toBeInTheDocument();
  });

  it("shows the audit trail with who did what", async () => {
    renderPanel();

    const trail = await screen.findByRole("region", { name: "Audit trail" });
    expect(within(trail).getByText("Payment captured")).toBeInTheDocument();
    expect(within(trail).getByText("Payment captured via webhook.")).toBeInTheDocument();
    expect(within(trail).getByText("By Casey Customer")).toBeInTheDocument();
    // A system-generated event has no actor line at all.
    expect(within(trail).getAllByText(/^By /)).toHaveLength(1);
  });

  it("says so when there is nothing to list yet", async () => {
    api.adminGetPayment.mockResolvedValue(adminPaymentDetail({ orders: [], events: [] }));
    renderPanel();

    expect(await screen.findByText("No order has been created for this payment.")).toBeInTheDocument();
    expect(screen.getByText("Nothing has been recorded yet.")).toBeInTheDocument();
  });

  it("falls back to the refund's own id when Razorpay hasn't given it one", async () => {
    const detail = adminPaymentDetail();
    detail.orders[0].transactions[0].refunds[0].razorpay_refund_id = null;
    api.adminGetPayment.mockResolvedValue(detail);
    renderPanel();

    expect(await screen.findByText("refund-1")).toBeInTheDocument();
  });

  it("offers no review form for a payment that isn't marked for review", async () => {
    renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });

    expect(screen.queryByText("Marked for review")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Mark reviewed" })).not.toBeInTheDocument();
  });

  it("shows the reason a payment was marked for review", async () => {
    api.adminGetPayment.mockResolvedValue(flagged());
    renderPanel();

    expect(await screen.findByText("Marked for review")).toBeInTheDocument();
    expect(screen.getByText(FLAGGED_REASON)).toBeInTheDocument();
  });

  it("shows a loading state, then an error with a working retry", async () => {
    api.adminGetPayment.mockRejectedValueOnce(new ApiError(500, { detail: "Server exploded." }));
    renderPanel();

    expect(screen.getByText("Loading payment…")).toBeInTheDocument();
    expect(await screen.findByText("Server exploded.")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("region", { name: "Razorpay orders" })).toBeInTheDocument();
    expect(api.adminGetPayment).toHaveBeenCalledTimes(2);
  });

  it("uses a plain message when the failure isn't an API error", async () => {
    api.adminGetPayment.mockRejectedValue(new TypeError("Failed to fetch"));
    renderPanel();
    expect(await screen.findByText("Couldn't load this payment.")).toBeInTheDocument();
  });
});

describe("AdminPaymentDetailPanel — checking with Razorpay", () => {
  async function openAndCheck() {
    renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });
  }

  it("reports a match without changing anything", async () => {
    api.adminReconcilePayment.mockResolvedValue(reconciled("match", adminPaymentDetail()));
    const { onChanged } = renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));

    expect(await screen.findByText("Matches Razorpay — no discrepancy found.")).toBeInTheDocument();
    expect(api.adminReconcilePayment).toHaveBeenCalledWith("payment-1");
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Marked for review")).not.toBeInTheDocument();
  });

  it("reports a mismatch and shows the review banner the backend just raised", async () => {
    api.adminReconcilePayment.mockResolvedValue(reconciled("mismatch", flagged()));
    const { onChanged } = renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));

    expect(await screen.findByText(/doesn.t match Razorpay\. It has been marked for review/)).toBeInTheDocument();
    expect(screen.getByText("Marked for review")).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalledWith(expect.objectContaining({ needs_review: true }));
  });

  it("says plainly when the check itself couldn't run, and that nothing was changed", async () => {
    api.adminReconcilePayment.mockResolvedValue(reconciled("fetch_failed", adminPaymentDetail()));
    renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));

    expect(await screen.findByText(/Couldn.t reach Razorpay.*nothing was changed/)).toBeInTheDocument();
  });

  it("says plainly when there is no Razorpay order to check", async () => {
    api.adminReconcilePayment.mockResolvedValue(reconciled("no_order", adminPaymentDetail({ orders: [] })));
    renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));

    expect(await screen.findByText(/no Razorpay order for this payment yet/)).toBeInTheDocument();
  });

  it("refreshes the audit trail with the event the check just recorded", async () => {
    const withCheckEvent = adminPaymentDetail();
    withCheckEvent.events = [
      {
        id: 3, payment_id: "payment-1", event_type: "RECONCILIATION_OK", event_type_display: "Reconciliation confirmed",
        actor: { id: 1, username: "admin", full_name: "Ada Admin", role: "ADMIN" },
        description: "Internal and Razorpay payment state agree.", metadata: {}, created_at: "2026-01-03T00:00:00Z",
      },
      ...withCheckEvent.events,
    ];
    api.adminReconcilePayment.mockResolvedValue(reconciled("match", withCheckEvent));
    renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));

    expect(await screen.findByText("Reconciliation confirmed")).toBeInTheDocument();
    expect(screen.getByText("By Ada Admin")).toBeInTheDocument();
  });

  it("shows the backend's message when the check is refused, and lets the admin try again", async () => {
    api.adminReconcilePayment.mockRejectedValue(
      refusedWithList(400, "Payments are not currently enabled on this platform.")
    );
    renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));

    expect(await screen.findByText("Payments are not currently enabled on this platform.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check with Razorpay" })).toBeEnabled();
  });

  it("uses a plain message for a failure that isn't an API error", async () => {
    api.adminReconcilePayment.mockRejectedValue(new TypeError("Failed to fetch"));
    renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));
    expect(await screen.findByText("Couldn't check this payment with Razorpay.")).toBeInTheDocument();
  });

  it("clears the previous outcome when the next action starts", async () => {
    api.adminReconcilePayment
      .mockResolvedValueOnce(reconciled("match", adminPaymentDetail()))
      .mockRejectedValueOnce(new ApiError(400, { detail: "Try later." }));
    renderPanel();
    await screen.findByRole("region", { name: "Razorpay orders" });

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));
    await screen.findByText("Matches Razorpay — no discrepancy found.");
    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));

    expect(await screen.findByText("Try later.")).toBeInTheDocument();
    expect(screen.queryByText("Matches Razorpay — no discrepancy found.")).not.toBeInTheDocument();
  });

  it("sends one request for a double click, even one that lands before the button re-renders as disabled", async () => {
    const pending = deferred<ReturnType<typeof reconciled>>();
    api.adminReconcilePayment.mockReturnValue(pending.promise);
    await openAndCheck();

    const button = screen.getByRole("button", { name: "Check with Razorpay" });
    await act(async () => {
      button.click();
      button.click();
    });

    expect(api.adminReconcilePayment).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Checking…" })).toBeDisabled();

    await act(async () => pending.resolve(reconciled("match", adminPaymentDetail())));
    expect(await screen.findByText("Matches Razorpay — no discrepancy found.")).toBeInTheDocument();
  });
});

describe("AdminPaymentDetailPanel — signing off a review", () => {
  async function renderFlagged() {
    api.adminGetPayment.mockResolvedValue(flagged());
    const handlers = renderPanel();
    await screen.findByText("Marked for review");
    return handlers;
  }

  it("won't submit without a note", async () => {
    await renderFlagged();
    const submit = screen.getByRole("button", { name: "Mark reviewed" });
    expect(submit).toBeDisabled();

    await userEvent.type(screen.getByLabelText("Review note"), "   ");
    expect(submit).toBeDisabled();

    await userEvent.type(screen.getByLabelText("Review note"), "Checked in the Razorpay dashboard.");
    expect(submit).toBeEnabled();
  });

  it("sends the trimmed note, then shows the payment as reviewed", async () => {
    const resolved = adminPaymentDetail(); // needs_review: false again
    api.adminResolveReview.mockResolvedValue(resolved);
    const { onChanged } = await renderFlagged();

    await userEvent.type(screen.getByLabelText("Review note"), "  Refunded the duplicate charge.  ");
    await userEvent.click(screen.getByRole("button", { name: "Mark reviewed" }));

    expect(api.adminResolveReview).toHaveBeenCalledWith("payment-1", "Refunded the duplicate charge.");
    expect(await screen.findByText("Review recorded.")).toBeInTheDocument();
    expect(screen.queryByText("Marked for review")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Review note")).not.toBeInTheDocument();
    expect(onChanged).toHaveBeenCalledWith(resolved);
  });

  it("keeps the note and shows the backend's message when the sign-off is refused", async () => {
    api.adminResolveReview.mockRejectedValue(new ApiError(400, { note: ["Ensure this field has no more than 500 characters."] }));
    await renderFlagged();

    await userEvent.type(screen.getByLabelText("Review note"), "A very long note");
    await userEvent.click(screen.getByRole("button", { name: "Mark reviewed" }));

    expect(await screen.findByText("Ensure this field has no more than 500 characters.")).toBeInTheDocument();
    expect(screen.getByLabelText("Review note")).toHaveValue("A very long note");
    expect(screen.getByText("Marked for review")).toBeInTheDocument();
  });

  it("disables the form while the sign-off is being saved", async () => {
    const pending = deferred<AdminPaymentDetail>();
    api.adminResolveReview.mockReturnValue(pending.promise);
    await renderFlagged();

    await userEvent.type(screen.getByLabelText("Review note"), "Done.");
    await userEvent.click(screen.getByRole("button", { name: "Mark reviewed" }));

    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
    expect(screen.getByLabelText("Review note")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Check with Razorpay" })).toBeDisabled();

    await act(async () => pending.resolve(adminPaymentDetail()));
    expect(await screen.findByText("Review recorded.")).toBeInTheDocument();
  });

  it("can't be submitted twice while the first is in flight", async () => {
    const pending = deferred<AdminPaymentDetail>();
    api.adminResolveReview.mockReturnValue(pending.promise);
    await renderFlagged();

    await userEvent.type(screen.getByLabelText("Review note"), "Done.");
    const form = screen.getByLabelText("Review note").closest("form")!;
    await act(async () => {
      form.requestSubmit();
      form.requestSubmit();
    });

    await waitFor(() => expect(api.adminResolveReview).toHaveBeenCalledTimes(1));
    await act(async () => pending.resolve(adminPaymentDetail()));
  });
});