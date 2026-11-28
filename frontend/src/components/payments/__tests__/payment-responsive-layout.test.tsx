import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  adminPayment,
  adminPaymentDetail,
  customerPayment,
  customerPaymentDetail,
  historyItem,
  projectSummary,
  reconciliationOverview,
} from "@/test/payment-fixtures";

// --- module mocks -------------------------------------------------------

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
const bookings = vi.hoisted(() => ({ detail: vi.fn() }));
const api = vi.hoisted(() => ({
  getSummary: vi.fn(),
  refreshBooking: vi.fn(),
  getAdvanceStatus: vi.fn(),
  getFinalStatus: vi.fn(),
  createAdvanceOrder: vi.fn(),
  createFinalOrder: vi.fn(),
  verifyAdvancePayment: vi.fn(),
  verifyFinalPayment: vi.fn(),
  adminListPayments: vi.fn(),
  adminGetPayment: vi.fn(),
  adminReconcilePayment: vi.fn(),
  adminResolveReview: vi.fn(),
  adminReconciliationOverview: vi.fn(),
}));
const auth = vi.hoisted(() => ({
  user: { username: "cust", email: "cust@example.com", role: "CUSTOMER" },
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
vi.mock("@/lib/payments-api", () => ({ paymentsApi: api }));
vi.mock("@/lib/razorpay-checkout", () => ({ openRazorpayCheckout: vi.fn() }));
vi.mock("@/contexts/auth-context", () => ({ useAuth: () => auth }));

import AdminPaymentsPage from "@/app/admin/payments/page";
import BookingPaymentPage from "@/app/bookings/[id]/payment/page";
import { AdminPaymentDetailPanel } from "../admin-payment-detail";
import { CustomerPaymentDetailView } from "../customer-payment-detail";
import { PaymentHistoryList } from "../payment-history-list";
import { PaymentPhaseSection } from "../payment-phase-section";
import { PaymentSummaryCard } from "../payment-summary-card";
import { ProjectPaymentPanel } from "../project-payment-panel";
import { ReconciliationOverviewPanel } from "../reconciliation-overview-panel";

/**
 * jsdom lays nothing out, so this can't show that a screen fits a phone.
 * What it pins is the markup that makes one fit — found, one defect at a
 * time, by rendering these screens in a real browser at 320–1280 px with
 * the worst data that could reach them: a project name that is one long
 * word, a 15-digit amount, a gateway message with an unbroken code in it,
 * reference IDs several times longer than Razorpay's. Each assertion below
 * is the fix for something that visibly broke.
 */

const ONE_WORD = "Supercalifragilistic" + "x".repeat(44);
const LONG_REASON = "Your bank declined the payment (code BAD_REQUEST_ERROR_" + "X".repeat(60) + ") — try another card.";
const LONG_ID = "order_" + "Q".repeat(48);
const LONG_REF = "pay_" + "Z".repeat(46);

beforeEach(() => {
  vi.resetAllMocks();
  api.getAdvanceStatus.mockResolvedValue(null);
  api.getFinalStatus.mockResolvedValue(null);
  api.adminReconciliationOverview.mockResolvedValue(reconciliationOverview());
});

describe("history list", () => {
  it("lets a long project name and reference break instead of widening the card, and stacks the row on a phone", () => {
    render(<PaymentHistoryList payments={[historyItem({ website_name: ONE_WORD, transaction_reference: LONG_REF })]} />);

    const name = screen.getByText(ONE_WORD);
    expect(name).toHaveClass("break-words");
    expect(name.parentElement).toHaveClass("min-w-0");
    expect(screen.getByText(/Ref:/)).toHaveClass("break-words");
    expect(name.closest('[class*="flex-col"]')).toHaveClass("flex-col", "sm:flex-row");
  });
});

describe("one payment's page", () => {
  const payment = customerPaymentDetail({
    ...customerPayment("FAILED", {
      id: "payment-1",
      display_state: "FAILED",
      display_state_display: "Failed",
      failure_reason: LONG_REASON,
    }),
    website_name: ONE_WORD,
    attempts: [
      {
        id: "o1",
        razorpay_order_id: LONG_ID,
        amount: "500.00",
        currency: "INR",
        status: "PAID",
        status_display: "Paid",
        payment_reference: LONG_REF,
        created_at: "2026-01-01T00:00:00Z",
      },
    ],
  });

  it("breaks a long project name, failure reason, order ID and payment reference", () => {
    render(<CustomerPaymentDetailView payment={payment} />);

    expect(screen.getByText(ONE_WORD, { selector: "p" })).toHaveClass("break-words");
    expect(screen.getByText("Project", { selector: "dt" }).nextElementSibling).toHaveClass("break-words");
    expect(screen.getByText(LONG_REASON)).toHaveClass("break-words");
    expect(screen.getByText(LONG_ID)).toHaveClass("break-all", "min-w-0");
    for (const reference of screen.getAllByText(LONG_REF)) expect(reference).toHaveClass("break-all");
  });
});

describe("payment phase section", () => {
  function renderSection(props: Partial<React.ComponentProps<typeof PaymentPhaseSection>> = {}) {
    return render(
      <PaymentPhaseSection
        bookingId="booking-1"
        phase="ADVANCE_PAYMENT"
        label="Advance Payment"
        amount="500.00"
        currency="INR"
        canPay
        blockedReason={null}
        websiteName="Acme Site"
        onChanged={vi.fn()}
        {...props}
      />
    );
  }

  it("breaks a long failure reason and a long blocked reason", async () => {
    api.getAdvanceStatus.mockResolvedValue(
      customerPayment("FAILED", { display_state: "FAILED", display_state_display: "Failed", failure_reason: LONG_REASON })
    );
    renderSection({ canPay: false, blockedReason: "Not now. " + LONG_ID });

    expect(await screen.findByText(/The last attempt didn.t go through/)).toHaveClass("break-words");
    expect(screen.getByText(/Not now\./)).toHaveClass("break-words");
  });

  it("lets its buttons wrap onto a second line", async () => {
    api.getAdvanceStatus.mockResolvedValue(
      customerPayment("PENDING", { display_state: "PROCESSING", display_state_display: "Processing" })
    );
    renderSection({ onRefresh: vi.fn() });

    const button = await screen.findByRole("button", { name: "Check Status" });
    expect(button.parentElement).toHaveClass("flex-wrap");
  });

  it("breaks a long error message from starting the payment", async () => {
    api.createAdvanceOrder.mockRejectedValue(new Error("Couldn't start: " + LONG_ID + LONG_ID));
    renderSection();

    await userEvent.click(await screen.findByRole("button", { name: "Pay Now" }));

    expect(await screen.findByText(/Couldn.t start:/)).toHaveClass("break-words");
  });
});

describe("payment summary card", () => {
  const big = projectSummary({ total_amount: "250000000.00", amount_paid: "125000000.00", amount_due: "125000000.00" });

  it("shows the four headline figures one under another on a small phone, two across from 420 px, four on a wide screen", () => {
    const { container } = render(<PaymentSummaryCard summary={big} />);

    const figures = container.querySelectorAll("dl")[0];
    expect(figures).toHaveClass("grid-cols-1", "min-[420px]:grid-cols-2", "lg:grid-cols-4");
    expect(figures).not.toHaveClass("grid-cols-2");
  });

  it("does the same for the advance and final split, which carries an amount and a badge", () => {
    const { container } = render(<PaymentSummaryCard summary={big} />);

    const split = container.querySelectorAll("dl")[1];
    expect(split).toHaveClass("grid-cols-1", "min-[420px]:grid-cols-2");
    expect(split).not.toHaveClass("grid-cols-2");
  });

  it("lets a figure too wide for its cell wrap rather than print over its neighbour", () => {
    render(<PaymentSummaryCard summary={big} />);

    for (const label of ["Total Amount", "Paid", "Remaining balance"]) {
      expect(screen.getByText(label, { selector: "dt" }).nextElementSibling, label).toHaveClass("break-words");
    }
  });
});

describe("project payment panel", () => {
  it("stacks its two money figures on a small phone and lets them wrap", async () => {
    api.getSummary.mockResolvedValue(projectSummary({ amount_paid: "125000000.00", amount_due: "125000000.00" }));
    render(<ProjectPaymentPanel bookingId="booking-1" showPaymentsLink />);

    const grid = (await screen.findByTestId("project-payment-status")).querySelector("dl");
    expect(grid).toHaveClass("grid-cols-1", "min-[420px]:grid-cols-2");
    for (const label of ["Paid", "Remaining balance"]) {
      expect(within(grid as HTMLElement).getByText(label, { selector: "dt" }).nextElementSibling, label).toHaveClass("break-words");
    }
  });
});

describe("reconciliation panel", () => {
  it("stacks its two halves on a phone, breaks a long finding, and lets its long buttons wrap", async () => {
    api.adminReconciliationOverview.mockResolvedValue(
      reconciliationOverview({
        needs_review: 2,
        verification_failed: 1,
        recent_findings: [
          {
            id: 1,
            payment_id: "p1",
            event_type: "RECONCILIATION_MISMATCH",
            event_type_display: "Reconciliation mismatch",
            actor: null,
            description: "Disagrees with " + LONG_ID,
            metadata: {},
            created_at: "2026-01-01T00:00:00Z",
          },
        ],
      })
    );
    render(<ReconciliationOverviewPanel onShow={vi.fn()} />);

    const waiting = await screen.findByRole("button", { name: "Show payments waiting for review" });
    expect(waiting).toHaveClass("h-auto", "whitespace-normal", "max-w-full");
    expect(screen.getByRole("button", { name: "Show failed verifications" })).toHaveClass("whitespace-normal");
    expect(waiting.closest('[class*="grid-cols-1"]')).toHaveClass("grid-cols-1", "sm:grid-cols-2");
    expect(screen.getByText(/Disagrees with/)).toHaveClass("break-words");
  });
});

describe("admin payment detail", () => {
  it("breaks every identifier, the review reason, a finding and an audit-trail line", async () => {
    api.adminGetPayment.mockResolvedValue(
      adminPaymentDetail({
        needs_review: true,
        review_reason: "Review: " + LONG_REASON,
        orders: [
          {
            id: "o1",
            razorpay_order_id: LONG_ID,
            amount: "500.00",
            currency: "INR",
            receipt: "adv_1",
            status: "PAID",
            created_at: "2026-01-01T00:01:00Z",
            transactions: [
              {
                id: "t1",
                razorpay_payment_id: LONG_REF,
                status: "CAPTURED",
                method: "upi",
                verified_at: null,
                captured_at: null,
                created_at: "2026-01-01T00:04:00Z",
                refunds: [
                  {
                    id: "r1",
                    razorpay_refund_id: "rfnd_" + "R".repeat(40),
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
            id: 1,
            payment_id: "payment-1",
            event_type: "CAPTURED",
            event_type_display: "Payment captured",
            actor: null,
            description: "Captured via webhook event evt_" + "E".repeat(40),
            metadata: {},
            created_at: "2026-01-01T00:05:00Z",
          },
        ],
      })
    );
    api.adminReconcilePayment.mockResolvedValue({
      result: { status: "mismatch", match: false, findings: [{ code: "amount_mismatch", detail: "Captured " + LONG_REF }] },
      payment: adminPaymentDetail({ needs_review: true }),
    });
    render(<AdminPaymentDetailPanel paymentId="payment-1" />);

    expect(await screen.findByText(LONG_ID)).toHaveClass("break-all", "min-w-0");
    expect(screen.getByText(LONG_REF)).toHaveClass("break-all", "min-w-0");
    expect(screen.getByText(/^rfnd_R+$/)).toHaveClass("break-all", "min-w-0");
    expect(screen.getByText(/^Review: /)).toHaveClass("break-words");
    expect(screen.getByText(/Captured via webhook event/)).toHaveClass("break-words");

    await userEvent.click(screen.getByRole("button", { name: "Check with Razorpay" }));
    const finding = (await screen.findByText(/Amount differs from the order/)).closest("li");
    expect(finding).toHaveClass("break-words");
  });
});

describe("admin payments list", () => {
  it("breaks a long project name and customer line, and truncates a long identifier while keeping the whole of it in a tooltip", async () => {
    api.adminListPayments.mockResolvedValue({
      count: 1,
      next: null,
      previous: null,
      results: [
        adminPayment({
          website_name: ONE_WORD,
          failure_reason: LONG_REASON,
          razorpay_order_id: LONG_ID,
          razorpay_payment_id: LONG_REF,
        }),
      ],
    });
    render(<AdminPaymentsPage />);

    expect(await screen.findByText(ONE_WORD)).toHaveClass("min-w-0", "break-words");
    expect(screen.getByText(/Casey Customer/)).toHaveClass("break-words");
    const order = screen.getByText("Razorpay order", { selector: "dt" });
    expect(order.parentElement).toHaveClass("min-w-0");
    const value = order.nextElementSibling as HTMLElement;
    expect(value).toHaveClass("truncate");
    expect(value).toHaveAttribute("title", LONG_ID);
    expect(value.textContent).toBe(LONG_ID);
  });
});

describe("a project's payment page", () => {
  beforeEach(() => {
    bookings.detail.mockResolvedValue({ id: "booking-1", website_name: ONE_WORD, status: { code: "IN_PROGRESS" } });
    api.getSummary.mockResolvedValue(projectSummary());
  });

  it("is as wide as the screen up to its maximum, however long a word is in it — loading, failed or showing", async () => {
    const { container, unmount } = render(<BookingPaymentPage />);
    expect(container.querySelector("main")).toHaveClass("w-full", "max-w-3xl");
    expect(await screen.findByText("Payment Summary")).toBeInTheDocument();
    expect(container.querySelector("main")).toHaveClass("w-full", "max-w-3xl");
    unmount();

    api.getSummary.mockRejectedValue(new Error("Something went wrong."));
    const failed = render(<BookingPaymentPage />);
    expect(await screen.findByText("Couldn't load payment details.")).toBeInTheDocument();
    expect(failed.container.querySelector("main")).toHaveClass("w-full", "max-w-3xl");
  });

  it("breaks a long project name, and stacks its two payments on a phone", async () => {
    const { container } = render(<BookingPaymentPage />);

    const name = await screen.findByText(ONE_WORD, { selector: "p" });
    expect(name).toHaveClass("break-words");
    const phases = container.querySelector("main > div.grid");
    expect(phases).toHaveClass("grid-cols-1", "sm:grid-cols-2");
  });
});
