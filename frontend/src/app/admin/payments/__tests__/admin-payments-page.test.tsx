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

const CLEAN = adminPayment({ id: "payment-clean", website_name: "Clean Co" });
const FLAGGED = adminPayment({
  id: "payment-flagged",
  website_name: "Flagged Ltd",
  needs_review: true,
  review_reason: "Amount mismatch.",
});

function listOf(...payments: ReturnType<typeof adminPayment>[]) {
  return { count: payments.length, next: null, previous: null, results: payments };
}

beforeEach(() => {
  vi.resetAllMocks();
  api.adminListPayments.mockResolvedValue(listOf(CLEAN, FLAGGED));
  api.adminReconciliationOverview.mockResolvedValue(reconciliationOverview());
});

// --- tests --------------------------------------------------------------

describe("admin payments page — the list", () => {
  it("lists every payment and flags only the ones waiting for review", async () => {
    render(<AdminPaymentsPage />);

    expect(await screen.findByText("Clean Co")).toBeInTheDocument();
    expect(screen.getByText("Flagged Ltd")).toBeInTheDocument();
    expect(screen.getAllByText("Needs review")).toHaveLength(1); // the one flagged row's badge
    const flaggedRow = screen.getByText("Flagged Ltd").closest("div[class*='space-y-4']") as HTMLElement;
    expect(within(flaggedRow).getByText("Needs review")).toBeInTheDocument();
    const cleanRow = screen.getByText("Clean Co").closest("div[class*='space-y-4']") as HTMLElement;
    expect(within(cleanRow).queryByText("Needs review")).not.toBeInTheDocument();
  });

  it("asks for everything by default", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    expect(api.adminListPayments).toHaveBeenCalledWith(undefined);
  });

  it("filters by outcome through the API", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");

    await userEvent.click(screen.getByRole("button", { name: "Successful" }));

    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith({ outcome: "successful" }));
    expect(screen.getByRole("button", { name: "Successful" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "false");
  });

  it("has a Reconciliation required filter that asks the API for the payments waiting for review", async () => {
    api.adminListPayments.mockResolvedValueOnce(listOf(CLEAN, FLAGGED)).mockResolvedValueOnce(listOf(FLAGGED));
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");

    await userEvent.click(screen.getByRole("button", { name: "Reconciliation required" }));

    await waitFor(() => expect(api.adminListPayments).toHaveBeenLastCalledWith({ outcome: "reconciliation_required" }));
    await waitFor(() => expect(screen.queryByText("Clean Co")).not.toBeInTheDocument());
    expect(screen.getByText("Flagged Ltd")).toBeInTheDocument();
  });

  it("says so when nothing is waiting for review", async () => {
    api.adminListPayments.mockResolvedValueOnce(listOf(CLEAN)).mockResolvedValueOnce(listOf());
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");

    await userEvent.click(screen.getByRole("button", { name: "Reconciliation required" }));

    expect(await screen.findByText("No payment is waiting for review.")).toBeInTheDocument();
  });

  it("says so when a status filter matches nothing", async () => {
    api.adminListPayments.mockResolvedValueOnce(listOf(CLEAN)).mockResolvedValueOnce(listOf());
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");

    await userEvent.click(screen.getByRole("button", { name: "Refunded" }));

    expect(await screen.findByText("No payments match this filter.")).toBeInTheDocument();
  });

  it("shows a load error and recovers when Try again succeeds", async () => {
    api.adminListPayments.mockReset();
    api.adminListPayments
      .mockRejectedValueOnce(new ApiError(500, { detail: "Server exploded." }))
      .mockResolvedValue(listOf(CLEAN));
    render(<AdminPaymentsPage />);

    expect(await screen.findByText("Server exploded.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByText("Clean Co")).toBeInTheDocument();
    expect(screen.queryByText("Server exploded.")).not.toBeInTheDocument();
  });

  it("links each payment to its booking's payment page", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    const links = screen.getAllByTitle("View on booking");
    expect(links[0]).toHaveAttribute("href", "/bookings/booking-1/payment");
  });
});

describe("admin payments page — paging", () => {
  // The backend serves 20 a page; these are a two-page list of 25.
  const firstOfTwo = () => ({
    count: 25,
    next: "http://api/api/payments/admin/payments/?page=2",
    previous: null,
    results: [CLEAN],
  });
  const secondOfTwo = () => ({
    count: 25,
    next: null,
    previous: "http://api/api/payments/admin/payments/",
    results: [FLAGGED],
  });
  const pager = () => screen.getByRole("navigation", { name: "Payments pages" });

  it("shows no pager when everything fits on one page", async () => {
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    expect(screen.queryByRole("navigation", { name: "Payments pages" })).not.toBeInTheDocument();
  });

  it("shows the total and pages forward and back", async () => {
    api.adminListPayments
      .mockResolvedValueOnce(firstOfTwo())
      .mockResolvedValueOnce(secondOfTwo())
      .mockResolvedValueOnce(firstOfTwo());
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    expect(within(pager()).getByText("25 payments · Page 1")).toBeInTheDocument();
    expect(within(pager()).getByRole("button", { name: "Previous" })).toBeDisabled();
    expect(within(pager()).getByRole("button", { name: "Next" })).toBeEnabled();

    await userEvent.click(within(pager()).getByRole("button", { name: "Next" }));

    expect(await screen.findByText("Flagged Ltd")).toBeInTheDocument();
    expect(api.adminListPayments).toHaveBeenLastCalledWith({ page: 2 });
    expect(screen.queryByText("Clean Co")).not.toBeInTheDocument();
    expect(within(pager()).getByText("25 payments · Page 2")).toBeInTheDocument();
    expect(within(pager()).getByRole("button", { name: "Next" })).toBeDisabled();

    await userEvent.click(within(pager()).getByRole("button", { name: "Previous" }));

    expect(await screen.findByText("Clean Co")).toBeInTheDocument();
    expect(api.adminListPayments).toHaveBeenLastCalledWith(undefined);
  });

  it("keeps the filter while paging and goes back to the first page when the filter changes", async () => {
    api.adminListPayments
      .mockResolvedValueOnce(firstOfTwo()) // All
      .mockResolvedValueOnce(firstOfTwo()) // Reconciliation required, page 1
      .mockResolvedValueOnce(secondOfTwo()) // Reconciliation required, page 2
      .mockResolvedValueOnce(firstOfTwo()); // Successful, page 1 again
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");

    await userEvent.click(screen.getByRole("button", { name: "Reconciliation required" }));
    await screen.findByText("Clean Co");
    expect(api.adminListPayments).toHaveBeenLastCalledWith({ outcome: "reconciliation_required" });

    await userEvent.click(within(pager()).getByRole("button", { name: "Next" }));
    await screen.findByText("Flagged Ltd");
    expect(api.adminListPayments).toHaveBeenLastCalledWith({ outcome: "reconciliation_required", page: 2 });

    await userEvent.click(screen.getByRole("button", { name: "Successful" }));
    await screen.findByText("Clean Co");
    expect(api.adminListPayments).toHaveBeenLastCalledWith({ outcome: "successful" });
  });

  it("doesn't bring an opened payment back when the admin returns to its page", async () => {
    api.adminListPayments
      .mockResolvedValueOnce(firstOfTwo())
      .mockResolvedValueOnce(secondOfTwo())
      .mockResolvedValueOnce(firstOfTwo());
    api.adminGetPayment.mockResolvedValue(adminPaymentDetail({ id: "payment-clean" }));
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    await userEvent.click(screen.getByRole("button", { name: /show details for Clean Co/i }));
    await screen.findByRole("region", { name: "Audit trail" });

    await userEvent.click(within(pager()).getByRole("button", { name: "Next" }));
    await screen.findByText("Flagged Ltd");
    expect(screen.queryByRole("region", { name: "Audit trail" })).not.toBeInTheDocument();
    await userEvent.click(within(pager()).getByRole("button", { name: "Previous" }));

    expect(await screen.findByText("Clean Co")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Audit trail" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /show details for Clean Co/i })).toHaveAttribute("aria-expanded", "false");
  });

  it("falls back to the first page when the page it asked for no longer exists", async () => {
    api.adminListPayments
      .mockResolvedValueOnce(firstOfTwo())
      .mockRejectedValueOnce(new ApiError(404, { detail: "Invalid page." }))
      .mockResolvedValueOnce(listOf(CLEAN));
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");

    await userEvent.click(within(pager()).getByRole("button", { name: "Next" }));

    await waitFor(() => expect(api.adminListPayments).toHaveBeenCalledTimes(3));
    expect(api.adminListPayments).toHaveBeenLastCalledWith(undefined);
    expect(await screen.findByText("Clean Co")).toBeInTheDocument();
    expect(screen.queryByText("Invalid page.")).not.toBeInTheDocument();
  });

  it("asks for the same page again when Try again follows an error", async () => {
    api.adminListPayments
      .mockResolvedValueOnce(firstOfTwo())
      .mockRejectedValueOnce(new ApiError(500, { detail: "Server exploded." }))
      .mockResolvedValueOnce(secondOfTwo());
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    await userEvent.click(within(pager()).getByRole("button", { name: "Next" }));
    await screen.findByText("Server exploded.");

    await userEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByText("Flagged Ltd")).toBeInTheDocument();
    expect(api.adminListPayments).toHaveBeenLastCalledWith({ page: 2 });
  });
});

describe("admin payments page — opening a payment", () => {
  it("loads the payment's detail only when its row is opened", async () => {
    api.adminGetPayment.mockResolvedValue(adminPaymentDetail({ id: "payment-clean", website_name: "Clean Co" }));
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    expect(api.adminGetPayment).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: /show details for Clean Co/i }));

    expect(await screen.findByRole("region", { name: "Audit trail" })).toBeInTheDocument();
    expect(api.adminGetPayment).toHaveBeenCalledWith("payment-clean");
    expect(screen.getByRole("button", { name: /hide details for Clean Co/i })).toHaveAttribute("aria-expanded", "true");
  });

  it("closes the detail again", async () => {
    api.adminGetPayment.mockResolvedValue(adminPaymentDetail({ id: "payment-clean" }));
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    await userEvent.click(screen.getByRole("button", { name: /show details for Clean Co/i }));
    await screen.findByRole("region", { name: "Audit trail" });

    await userEvent.click(screen.getByRole("button", { name: /hide details for Clean Co/i }));

    expect(screen.queryByRole("region", { name: "Audit trail" })).not.toBeInTheDocument();
  });

  it("keeps one payment open at a time", async () => {
    api.adminGetPayment.mockImplementation((id: string) => Promise.resolve(adminPaymentDetail({ id })));
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");

    await userEvent.click(screen.getByRole("button", { name: /show details for Clean Co/i }));
    await screen.findByRole("region", { name: "Audit trail" });
    await userEvent.click(screen.getByRole("button", { name: /show details for Flagged Ltd/i }));

    await waitFor(() => expect(api.adminGetPayment).toHaveBeenCalledWith("payment-flagged"));
    expect(screen.getAllByRole("region", { name: "Audit trail" })).toHaveLength(1);
    expect(screen.getByRole("button", { name: /show details for Clean Co/i })).toBeInTheDocument();
  });

  it("collapses an open payment when the filter changes", async () => {
    api.adminGetPayment.mockResolvedValue(adminPaymentDetail({ id: "payment-clean" }));
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    await userEvent.click(screen.getByRole("button", { name: /show details for Clean Co/i }));
    await screen.findByRole("region", { name: "Audit trail" });

    await userEvent.click(screen.getByRole("button", { name: "Successful" }));

    // Judged on the reloaded list, not on the blank moment before it: the
    // list is emptied while it loads, which hides every row (open or not)
    // — so the payment that was open has to be found again, and be closed.
    expect(await screen.findByRole("button", { name: /show details for Clean Co/i })).toHaveAttribute(
      "aria-expanded",
      "false"
    );
    expect(screen.queryByRole("region", { name: "Audit trail" })).not.toBeInTheDocument();
  });
});

describe("admin payments page — acting on a payment", () => {
  it("shows the new review state in the list right after a check marks a payment for review", async () => {
    api.adminGetPayment.mockResolvedValue(adminPaymentDetail({ id: "payment-clean", website_name: "Clean Co" }));
    api.adminReconcilePayment.mockResolvedValue({
      result: { status: "mismatch", match: false },
      payment: adminPaymentDetail({
        id: "payment-clean",
        website_name: "Clean Co",
        needs_review: true,
        review_reason: "Internal status CAPTURED disagrees with Razorpay.",
      }),
    });
    render(<AdminPaymentsPage />);
    await screen.findByText("Clean Co");
    await userEvent.click(screen.getByRole("button", { name: /show details for Clean Co/i }));
    await screen.findByRole("region", { name: "Audit trail" });
    expect(screen.getAllByText("Needs review")).toHaveLength(1); // Flagged Ltd's badge

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));

    await screen.findByText("Marked for review");
    expect(screen.getAllByText("Needs review")).toHaveLength(2); // both rows now
  });

  it("clears a row's review badge once the review is signed off, without collapsing the row", async () => {
    api.adminGetPayment.mockResolvedValue(
      adminPaymentDetail({ id: "payment-flagged", website_name: "Flagged Ltd", needs_review: true, review_reason: "Amount mismatch." })
    );
    api.adminResolveReview.mockResolvedValue(
      adminPaymentDetail({ id: "payment-flagged", website_name: "Flagged Ltd" })
    );
    render(<AdminPaymentsPage />);
    await screen.findByText("Flagged Ltd");
    await userEvent.click(screen.getByRole("button", { name: /show details for Flagged Ltd/i }));
    await screen.findByText("Marked for review");

    await userEvent.type(screen.getByLabelText("Review note"), "Confirmed with the customer.");
    await userEvent.click(screen.getByRole("button", { name: "Mark reviewed" }));

    expect(await screen.findByText("Review recorded.")).toBeInTheDocument();
    expect(api.adminResolveReview).toHaveBeenCalledWith("payment-flagged", "Confirmed with the customer.");
    expect(screen.queryByText("Needs review")).not.toBeInTheDocument(); // no row is waiting any more
    expect(screen.getByRole("region", { name: "Audit trail" })).toBeInTheDocument(); // still open
  });
});
