import { act, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { developerSummary, projectSummary } from "@/test/payment-fixtures";

const api = vi.hoisted(() => ({ getSummary: vi.fn() }));

vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));
vi.mock("@/lib/payments-api", () => ({ paymentsApi: api }));

import { ProjectPaymentPanel } from "../project-payment-panel";

/** The value shown under a label (`<dt>` → its `<dd>`). Looking it up by
 * label keeps these tests about what is shown *where*, not just whether a
 * word appears somewhere on the card. */
function valueOf(label: string): HTMLElement {
  return screen.getByText(label, { selector: "dt" }).nextElementSibling as HTMLElement;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

const ADVANCE_PAID = projectSummary({
  amount_paid: "500.00",
  amount_due: "500.00",
  advance_state: "PAID",
  advance_state_display: "Paid",
  final_state: "DUE",
  final_state_display: "Due",
  project_payment_status_display: "Advance paid",
});

beforeEach(() => {
  vi.resetAllMocks();
  api.getSummary.mockResolvedValue(ADVANCE_PAID);
});

describe("ProjectPaymentPanel — the full summary (customer, admin)", () => {
  it("asks the backend for this project's summary and shows its figures and states", async () => {
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink />);

    expect(await screen.findByTestId("project-payment-status")).toBeInTheDocument();
    expect(api.getSummary).toHaveBeenCalledWith("booking-7");
    expect(screen.getByText("Advance paid")).toBeInTheDocument();
    expect(valueOf("Paid").textContent).toBe("₹500.00");
    expect(valueOf("Remaining balance").textContent).toBe("₹500.00");
    expect(within(valueOf("Advance")).getByText("Paid")).toHaveAttribute("data-state", "PAID");
    expect(within(valueOf("Final")).getByText("Due")).toHaveAttribute("data-state", "DUE");
  });

  it("shows a loading line until the backend answers", async () => {
    const pending = deferred<typeof ADVANCE_PAID>();
    api.getSummary.mockReturnValue(pending.promise);
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink />);

    expect(screen.getByText("Loading payment status…")).toBeInTheDocument();
    expect(screen.queryByTestId("project-payment-status")).not.toBeInTheDocument();

    await act(async () => pending.resolve(ADVANCE_PAID));
    expect(await screen.findByTestId("project-payment-status")).toBeInTheDocument();
    expect(screen.queryByText("Loading payment status…")).not.toBeInTheDocument();
  });

  it("shows the money in the currency the backend gave", async () => {
    api.getSummary.mockResolvedValue(projectSummary({ currency: "USD", amount_paid: "12.50", amount_due: "37.50" }));
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink />);

    await screen.findByTestId("project-payment-status");
    expect(valueOf("Paid").textContent).toBe("$12.50");
    expect(valueOf("Remaining balance").textContent).toBe("$37.50");
  });

  it("shows the state the backend gives a phase, not one it works out — a payment under review is not Paid", async () => {
    api.getSummary.mockResolvedValue(
      projectSummary({
        advance_state: "RECONCILIATION_REQUIRED",
        advance_state_display: "Reconciliation required",
        advance_payment_status: "PENDING",
      })
    );
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink />);

    await screen.findByTestId("project-payment-status");
    const advance = within(valueOf("Advance")).getByText("Reconciliation required");
    expect(advance).toHaveAttribute("data-state", "RECONCILIATION_REQUIRED");
    expect(within(valueOf("Advance")).queryByText("Paid")).not.toBeInTheDocument();
  });
});

describe("ProjectPaymentPanel — the developer's slice", () => {
  it("shows whether each phase is paid, and no money at all", async () => {
    api.getSummary.mockResolvedValue(
      developerSummary({
        is_advance_captured: true,
        advance_payment_status: "CAPTURED",
        work_eligible: true,
        project_payment_status_display: "Advance paid",
      })
    );
    const { container } = render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink={false} />);

    expect(await screen.findByTestId("developer-payment-status")).toBeInTheDocument();
    expect(screen.queryByTestId("project-payment-status")).not.toBeInTheDocument();
    expect(screen.getByText("Advance paid")).toBeInTheDocument();
    expect(valueOf("Advance").textContent).toBe("Paid");
    expect(valueOf("Final").textContent).toBe("Not paid yet");
    const text = container.textContent ?? "";
    expect(text).not.toMatch(/₹|\$/);
    expect(text).not.toMatch(/\d+\.\d{2}/);
    expect(text).not.toMatch(/Remaining balance/i);
  });

  it("tells the developer work can't start until the advance has been verified", async () => {
    api.getSummary.mockResolvedValue(developerSummary({ work_eligible: false }));
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink={false} />);

    await screen.findByTestId("developer-payment-status");
    expect(screen.getByText(/advance payment hasn.t been verified yet/i)).toBeInTheDocument();
    expect(valueOf("Advance").textContent).toBe("Not paid yet");
  });

  it("says nothing about verification once work may start", async () => {
    api.getSummary.mockResolvedValue(developerSummary({ work_eligible: true, is_advance_captured: true }));
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink={false} />);

    await screen.findByTestId("developer-payment-status");
    expect(screen.queryByText(/hasn.t been verified yet/i)).not.toBeInTheDocument();
  });

  it("shows the final payment as paid once the backend says so", async () => {
    api.getSummary.mockResolvedValue(
      developerSummary({ is_advance_captured: true, is_final_captured: true, work_eligible: true })
    );
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink={false} />);

    await screen.findByTestId("developer-payment-status");
    expect(valueOf("Advance").textContent).toBe("Paid");
    expect(valueOf("Final").textContent).toBe("Paid");
  });
});

describe("ProjectPaymentPanel — which shape it draws", () => {
  it("draws what came back, not what the page believes about the viewer: no amounts arrived, so none are shown", async () => {
    // The page offered the payments link as if for a customer, but the
    // backend answered with the developer's slice. The panel must not
    // invent a figure, a balance, or a payment state.
    api.getSummary.mockResolvedValue(developerSummary({ is_advance_captured: true, work_eligible: true }));
    const { container } = render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink />);

    await screen.findByTestId("developer-payment-status");
    expect(screen.queryByTestId("project-payment-status")).not.toBeInTheDocument();
    expect(container.textContent).not.toMatch(/₹/);
  });

  it("draws the full summary whenever the backend sent one", async () => {
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink={false} />);

    expect(await screen.findByTestId("project-payment-status")).toBeInTheDocument();
    expect(screen.queryByTestId("developer-payment-status")).not.toBeInTheDocument();
  });
});

describe("ProjectPaymentPanel — what it offers", () => {
  it("links to the project's payment page when asked to", async () => {
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink />);

    await screen.findByTestId("project-payment-status");
    expect(screen.getByRole("link", { name: /view payments/i })).toHaveAttribute("href", "/bookings/booking-7/payment");
  });

  it("offers no link when the viewer has no payments page", async () => {
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink={false} />);

    await screen.findByTestId("project-payment-status");
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("only reads: there is nothing to press, so it can't pay, retry or change anything", async () => {
    const { unmount } = render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink />);
    await screen.findByTestId("project-payment-status");
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    unmount();

    api.getSummary.mockResolvedValue(developerSummary());
    render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink={false} />);
    await screen.findByTestId("developer-payment-status");
    expect(screen.queryAllByRole("button")).toHaveLength(0);
  });
});

describe("ProjectPaymentPanel — when things go wrong", () => {
  it("says so when the status can't be loaded, and shows no figure and no state", async () => {
    api.getSummary.mockRejectedValue(new Error("network down"));
    const { container } = render(<ProjectPaymentPanel bookingId="booking-7" showPaymentsLink />);

    expect(await screen.findByText("Payment status isn't available right now.")).toBeInTheDocument();
    expect(screen.queryByTestId("project-payment-status")).not.toBeInTheDocument();
    expect(screen.queryByTestId("developer-payment-status")).not.toBeInTheDocument();
    expect(screen.queryByText("Loading payment status…")).not.toBeInTheDocument();
    expect(container.textContent).not.toMatch(/₹|Paid/);
  });

  it("reads again when the project changes, and ignores an answer that arrives late for the previous one", async () => {
    const first = deferred<ReturnType<typeof projectSummary>>();
    const second = deferred<ReturnType<typeof projectSummary>>();
    api.getSummary.mockImplementation((id: string) => (id === "booking-1" ? first.promise : second.promise));

    const { rerender } = render(<ProjectPaymentPanel bookingId="booking-1" showPaymentsLink />);
    rerender(<ProjectPaymentPanel bookingId="booking-2" showPaymentsLink />);
    expect(api.getSummary).toHaveBeenCalledWith("booking-1");
    expect(api.getSummary).toHaveBeenCalledWith("booking-2");

    await act(async () => second.resolve(projectSummary({ amount_paid: "222.00" })));
    await screen.findByTestId("project-payment-status");
    expect(valueOf("Paid").textContent).toBe("₹222.00");

    // The first project's answer finally arrives — it must not replace the
    // second project's figures.
    await act(async () => first.resolve(projectSummary({ amount_paid: "111.00" })));
    expect(valueOf("Paid").textContent).toBe("₹222.00");
  });
});
