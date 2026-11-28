import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { adminPayment, adminPaymentDetail, reconciliationOverview } from "@/test/payment-fixtures";
import { ApiError } from "@/types/auth";

// --- module mocks -------------------------------------------------------

const api = vi.hoisted(() => ({
  adminListPayments: vi.fn(),
  adminGetPayment: vi.fn(),
  adminReconcilePayment: vi.fn(),
  adminResolveReview: vi.fn(),
  adminReconciliationOverview: vi.fn(),
}));

vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));
vi.mock("@/lib/payments-api", () => ({ paymentsApi: api }));

import AdminPaymentsPage from "../page";

// --- fixtures -----------------------------------------------------------

const ADVANCE_PAID = adminPayment({
  id: "p-advance",
  website_name: "Alpha Site",
  customer: { id: 7, username: "cust", full_name: "Casey Customer" },
  internal_transaction_id: "txn-advance",
  razorpay_order_id: "order_ADVANCE",
  razorpay_payment_id: "pay_ADVANCE",
});

const FINAL_FAILED = adminPayment({
  id: "p-final",
  website_name: "Beta Shop",
  customer: { id: 8, username: "dana", full_name: "" },
  phase: "FINAL_PAYMENT",
  phase_display: "Final Payment",
  amount: "750.50",
  status: "FAILED",
  status_display: "Failed",
  is_paid: false,
  display_state: "FAILED",
  display_state_display: "Failed",
  failure_reason: "Bank declined the card.",
  internal_transaction_id: "txn-final",
  razorpay_order_id: "order_FINAL",
  razorpay_payment_id: null,
  captured_at: null,
});

const DOLLARS = adminPayment({
  id: "p-usd",
  website_name: "Gamma Labs",
  amount: "10.00",
  currency: "USD",
});

const FLAGGED = adminPayment({
  id: "p-flagged",
  website_name: "Flagged Ltd",
  needs_review: true,
  review_reason: "Amount mismatch.",
  status: "PENDING",
  status_display: "Pending",
  is_paid: false,
  display_state: "RECONCILIATION_REQUIRED",
  display_state_display: "Reconciliation required",
});

function listOf(...payments: ReturnType<typeof adminPayment>[]) {
  return { count: payments.length, next: null, previous: null, results: payments };
}

/** A payment's card on the page. */
function rowOf(name: string): HTMLElement {
  return screen.getByText(name).closest("div[class*='space-y-4']") as HTMLElement;
}

/** The value shown under a label within one row. */
function fieldIn(row: HTMLElement, label: string): HTMLElement {
  return within(row).getByText(label, { selector: "dt" }).nextElementSibling as HTMLElement;
}

const phaseGroup = () => within(screen.getByRole("group", { name: "Phase" }));
const outcomeGroup = () => within(screen.getByRole("group", { name: "Outcome" }));

beforeEach(() => {
  vi.resetAllMocks();
  api.adminListPayments.mockResolvedValue(listOf(ADVANCE_PAID, FINAL_FAILED));
  api.adminReconciliationOverview.mockResolvedValue(reconciliationOverview());
});

// --- tests --------------------------------------------------------------

describe("admin payments page — what each payment shows", () => {
  it("shows the customer, project, phase, amount and every reference an admin looks up", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    const row = rowOf("Alpha Site");
    expect(within(row).getByText("Casey Customer")).toBeInTheDocument();
    expect(within(row).getByText("Advance Payment")).toBeInTheDocument();
    expect(within(row).getByText("₹500.00")).toBeInTheDocument();
    expect(fieldIn(row, "Internal transaction").textContent).toBe("txn-advance");
    expect(fieldIn(row, "Razorpay order").textContent).toBe("order_ADVANCE");
    expect(fieldIn(row, "Razorpay payment").textContent).toBe("pay_ADVANCE");
    expect(fieldIn(row, "Created").textContent).not.toBe("—");
    expect(fieldIn(row, "Captured").textContent).not.toBe("—");
  });

  it("shows a dash for what doesn't exist yet, and the customer's username when they have no full name", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Beta Shop");

    const row = rowOf("Beta Shop");
    expect(within(row).getByText("Final Payment")).toBeInTheDocument();
    expect(within(row).getByText("₹750.50")).toBeInTheDocument();
    expect(fieldIn(row, "Razorpay payment").textContent).toBe("—");
    expect(fieldIn(row, "Captured").textContent).toBe("—");
    expect(fieldIn(row, "Razorpay order").textContent).toBe("order_FINAL");
    expect(within(row).getByText("dana · Bank declined the card.")).toBeInTheDocument();
  });

  it("shows each amount in its own currency", async () => {
    api.adminListPayments.mockResolvedValue(listOf(ADVANCE_PAID, DOLLARS));
    render(<AdminPaymentsPage />);
    await screen.findByText("Gamma Labs");

    expect(within(rowOf("Alpha Site")).getByText("₹500.00")).toBeInTheDocument();
    expect(within(rowOf("Gamma Labs")).getByText("$10.00")).toBeInTheDocument();
  });

  it("shows the state the customer sees beside the payment's own status", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    const paid = rowOf("Alpha Site");
    expect(within(paid).getByText("Paid")).toHaveAttribute("data-state", "PAID");
    // "Captured" is also the label of a timestamp in the row; the badge is the other one.
    expect(within(paid).getByText("Captured", { selector: ":not(dt)" })).toBeInTheDocument();

    const failed = rowOf("Beta Shop");
    expect(within(failed).getAllByText("Failed")).toHaveLength(2); // customer-facing state, then raw status
    expect(within(failed).queryByText("Paid")).not.toBeInTheDocument();
  });

  it("shows a payment waiting for review as Reconciliation required, never as Paid", async () => {
    api.adminListPayments.mockResolvedValue(listOf(FLAGGED));
    render(<AdminPaymentsPage />);
    await screen.findByText("Flagged Ltd");

    const row = rowOf("Flagged Ltd");
    expect(within(row).getByText("Reconciliation required")).toHaveAttribute("data-state", "RECONCILIATION_REQUIRED");
    expect(within(row).queryByText("Paid")).not.toBeInTheDocument();
    expect(within(row).getByText("Needs review")).toBeInTheDocument();
  });

  it("says plainly that financial records are never edited here", async () => {
    render(<AdminPaymentsPage />);
    expect(await screen.findByText(/Financial records are never edited here/)).toBeInTheDocument();
  });
});

describe("admin payments page — phase and outcome filters", () => {
  it("has the three phase filters and the seven outcome filters, and nothing else", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    expect(phaseGroup().getAllByRole("button").map((b) => b.textContent)).toEqual(["All phases", "Advance", "Final"]);
    expect(outcomeGroup().getAllByRole("button").map((b) => b.textContent)).toEqual([
      "All",
      "Successful",
      "Failed",
      "Pending",
      "Verification failed",
      "Reconciliation required",
      "Refunded",
    ]);
  });

  it("starts with nothing filtered and both groups on their first option", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    expect(phaseGroup().getByRole("button", { name: "All phases" })).toHaveAttribute("aria-pressed", "true");
    expect(outcomeGroup().getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
    expect(api.adminListPayments).toHaveBeenCalledWith(undefined);
  });

  it("asks the backend for one phase at a time, and for all of them again", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    await userEvent.click(phaseGroup().getByRole("button", { name: "Advance" }));
    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith({ phase: "ADVANCE_PAYMENT" }));
    expect(phaseGroup().getByRole("button", { name: "Advance" })).toHaveAttribute("aria-pressed", "true");
    expect(phaseGroup().getByRole("button", { name: "All phases" })).toHaveAttribute("aria-pressed", "false");

    await userEvent.click(phaseGroup().getByRole("button", { name: "Final" }));
    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith({ phase: "FINAL_PAYMENT" }));

    await userEvent.click(phaseGroup().getByRole("button", { name: "All phases" }));
    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith(undefined));
  });

  it.each([
    ["Successful", "successful"],
    ["Failed", "failed"],
    ["Pending", "pending"],
    ["Verification failed", "verification_failed"],
    ["Reconciliation required", "reconciliation_required"],
  ])("sends the backend's own value for the %s filter", async (label, value) => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    await userEvent.click(outcomeGroup().getByRole("button", { name: label }));

    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith({ outcome: value }));
    expect(outcomeGroup().getByRole("button", { name: label })).toHaveAttribute("aria-pressed", "true");
  });

  it("combines the groups — Final and Failed asks for failed final payments, whichever is chosen first", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    await userEvent.click(phaseGroup().getByRole("button", { name: "Final" }));
    await userEvent.click(outcomeGroup().getByRole("button", { name: "Failed" }));
    await waitFor(() =>
      expect(api.adminListPayments).toHaveBeenLastCalledWith({ phase: "FINAL_PAYMENT", outcome: "failed" })
    );

    await userEvent.click(phaseGroup().getByRole("button", { name: "All phases" }));
    await userEvent.click(outcomeGroup().getByRole("button", { name: "All" }));
    await userEvent.click(outcomeGroup().getByRole("button", { name: "Pending" }));
    await userEvent.click(phaseGroup().getByRole("button", { name: "Advance" }));
    await waitFor(() =>
      expect(api.adminListPayments).toHaveBeenLastCalledWith({ phase: "ADVANCE_PAYMENT", outcome: "pending" })
    );
  });

  it("asks for refunded payments by status, since a refund isn't one of the backend's outcomes", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    await userEvent.click(outcomeGroup().getByRole("button", { name: "Refunded" }));
    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith({ status: "REFUNDED" }));

    await userEvent.click(phaseGroup().getByRole("button", { name: "Advance" }));
    await waitFor(() =>
      expect(api.adminListPayments).toHaveBeenLastCalledWith({ phase: "ADVANCE_PAYMENT", status: "REFUNDED" })
    );
  });

  it("shows what the backend returned for a filter and filters nothing itself", async () => {
    api.adminListPayments.mockResolvedValueOnce(listOf(ADVANCE_PAID, FINAL_FAILED)).mockResolvedValueOnce(listOf(FINAL_FAILED));
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    await userEvent.click(outcomeGroup().getByRole("button", { name: "Failed" }));

    await waitFor(() => expect(screen.queryByText("Alpha Site")).not.toBeInTheDocument());
    expect(screen.getByText("Beta Shop")).toBeInTheDocument();

    // And a backend that sends a payment the filter would not match is believed:
    // the list is the backend's answer, not something the page re-checks.
    api.adminListPayments.mockResolvedValueOnce(listOf(ADVANCE_PAID));
    await userEvent.click(outcomeGroup().getByRole("button", { name: "Successful" }));
    expect(await screen.findByText("Alpha Site")).toBeInTheDocument();
  });

  it("says so when a filter matches nothing", async () => {
    api.adminListPayments.mockResolvedValueOnce(listOf(ADVANCE_PAID)).mockResolvedValueOnce(listOf());
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    await userEvent.click(outcomeGroup().getByRole("button", { name: "Verification failed" }));

    expect(await screen.findByText("No payments found")).toBeInTheDocument();
    expect(screen.getByText("No payments match this filter.")).toBeInTheDocument();
  });
});

describe("admin payments page — the reconciliation panel", () => {
  it("shows what is waiting for review above the list", async () => {
    api.adminReconciliationOverview.mockResolvedValue(
      reconciliationOverview({ needs_review: 2, needs_review_settled: 1, needs_review_unsettled: 1 })
    );
    render(<AdminPaymentsPage />);

    const panel = await screen.findByTestId("reconciliation-overview");
    expect(await within(panel).findByText("2 waiting for review")).toBeInTheDocument();
    expect(await screen.findByText("Alpha Site")).toBeInTheDocument();
  });

  it("narrows the list to the payments waiting for review, and shows that filter as chosen", async () => {
    api.adminReconciliationOverview.mockResolvedValue(reconciliationOverview({ needs_review: 1 }));
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    await userEvent.click(await screen.findByRole("button", { name: "Show payments waiting for review" }));

    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith({ outcome: "reconciliation_required" }));
    expect(outcomeGroup().getByRole("button", { name: "Reconciliation required" })).toHaveAttribute("aria-pressed", "true");
  });

  it("narrows the list to the payments whose verification failed", async () => {
    api.adminReconciliationOverview.mockResolvedValue(reconciliationOverview({ verification_failed: 3 }));
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    await userEvent.click(await screen.findByRole("button", { name: "Show failed verifications" }));

    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith({ outcome: "verification_failed" }));
    expect(outcomeGroup().getByRole("button", { name: "Verification failed" })).toHaveAttribute("aria-pressed", "true");
  });

  it("keeps the phase that was chosen when it narrows the list", async () => {
    api.adminReconciliationOverview.mockResolvedValue(reconciliationOverview({ needs_review: 1 }));
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");
    await userEvent.click(phaseGroup().getByRole("button", { name: "Final" }));
    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith({ phase: "FINAL_PAYMENT" }));

    await userEvent.click(await screen.findByRole("button", { name: "Show payments waiting for review" }));

    await waitFor(() =>
      expect(api.adminListPayments).toHaveBeenLastCalledWith({ phase: "FINAL_PAYMENT", outcome: "reconciliation_required" })
    );
  });

  it("still shows the list when the summary can't be loaded, and says why", async () => {
    api.adminReconciliationOverview.mockRejectedValue(new ApiError(500, { detail: "Summary exploded." }));
    render(<AdminPaymentsPage />);

    expect(await screen.findByText("Summary exploded.")).toBeInTheDocument();
    expect(await screen.findByText("Alpha Site")).toBeInTheDocument();
    expect(screen.getByText("Beta Shop")).toBeInTheDocument();
  });

  it("counts again after an action in an opened payment changes what is waiting", async () => {
    api.adminListPayments.mockResolvedValue(listOf(FLAGGED));
    api.adminGetPayment.mockResolvedValue(
      adminPaymentDetail({ id: "p-flagged", website_name: "Flagged Ltd", needs_review: true, review_reason: "Amount mismatch." })
    );
    api.adminResolveReview.mockResolvedValue(adminPaymentDetail({ id: "p-flagged", website_name: "Flagged Ltd" }));
    render(<AdminPaymentsPage />);
    await screen.findByText("Flagged Ltd");
    await waitFor(() => expect(api.adminReconciliationOverview).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: /show details for Flagged Ltd/i }));
    await screen.findByText("Marked for review");

    await userEvent.type(screen.getByLabelText("Review note"), "Confirmed with Razorpay.");
    await userEvent.click(screen.getByRole("button", { name: "Mark reviewed" }));

    await screen.findByText("Review recorded.");
    await waitFor(() => expect(api.adminReconciliationOverview).toHaveBeenCalledTimes(2));
  });
});

describe("admin payments page — financial history is not editable", () => {
  it("offers, on an opened payment, only to check it with Razorpay or sign off its review", async () => {
    api.adminListPayments.mockResolvedValue(listOf(FLAGGED));
    api.adminGetPayment.mockResolvedValue(
      adminPaymentDetail({ id: "p-flagged", website_name: "Flagged Ltd", needs_review: true, review_reason: "Amount mismatch." })
    );
    render(<AdminPaymentsPage />);
    await screen.findByText("Flagged Ltd");
    await userEvent.click(screen.getByRole("button", { name: /show details for Flagged Ltd/i }));
    await screen.findByText("Marked for review");

    const row = rowOf("Flagged Ltd");
    const names = within(row)
      .getAllByRole("button")
      .map((button) => button.textContent?.trim());
    expect(names.sort()).toEqual(["Check with Razorpay", "Details", "Mark reviewed"]);
    // The one text box is the note recorded with a sign-off. There is no field
    // for an amount, a status or a date.
    const boxes = within(row).getAllByRole("textbox");
    expect(boxes).toHaveLength(1);
    expect(boxes[0]).toHaveAccessibleName("Review note");
  });

  it("has nothing anywhere on the page to edit, delete, mark paid, refund or change a status", async () => {
    api.adminListPayments.mockResolvedValue(listOf(ADVANCE_PAID, FINAL_FAILED, FLAGGED));
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    expect(
      screen.queryByRole("button", {
        name: /\b(edit|delete|remove|mark as paid|mark paid|issue refund|refund payment|capture payment|set status|change status)\b/i,
      })
    ).not.toBeInTheDocument();
    expect(screen.queryAllByRole("textbox")).toHaveLength(0);
    expect(screen.queryAllByRole("combobox")).toHaveLength(0);
    expect(screen.queryAllByRole("spinbutton")).toHaveLength(0);
  });

  it("links each row to the project's own payment page", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Alpha Site");

    const link = within(rowOf("Alpha Site")).getByRole("link", { name: /view on booking/i });
    expect(link).toHaveAttribute("href", "/bookings/booking-1/payment");
  });
});
