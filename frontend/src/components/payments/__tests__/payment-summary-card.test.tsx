import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { projectSummary } from "@/test/payment-fixtures";
import { PaymentSummaryCard } from "../payment-summary-card";
import { isPendingState, PAYMENT_STATE_LABELS, PaymentStateBadge } from "../payment-state-badge";

/**
 * The summary card shows the backend's figures and states as sent. It does
 * no arithmetic and works out no state: a figure that disagrees with the
 * others (as no real response would) is shown exactly as it came, which is
 * how these tests tell "displayed" from "recomputed".
 */

function value(label: string): HTMLElement {
  return screen.getByText(label, { selector: "dt" }).nextElementSibling as HTMLElement;
}

describe("PaymentSummaryCard — the figures", () => {
  it("shows the total, what is paid and the remaining balance in the backend's currency", () => {
    render(
      <PaymentSummaryCard
        summary={projectSummary({
          currency: "USD",
          total_amount: "2000.00",
          amount_paid: "1000.00",
          amount_due: "1000.00",
          percent_paid: 50,
        })}
      />
    );

    expect(value("Total Amount").textContent).toBe("$2,000.00");
    expect(value("Paid").textContent).toBe("$1,000.00");
    expect(value("Remaining balance").textContent).toBe("$1,000.00");
    expect(value("Currency").textContent).toBe("USD");
    expect(screen.queryByText(/₹/)).not.toBeInTheDocument();
  });

  it("shows the remaining balance exactly as sent, however the other figures add up — it works nothing out", () => {
    render(
      <PaymentSummaryCard
        summary={projectSummary({ total_amount: "1000.00", amount_paid: "100.00", amount_due: "123.45" })}
      />
    );

    expect(value("Remaining balance").textContent).toBe("₹123.45");
    expect(value("Paid").textContent).toBe("₹100.00");
  });

  it("shows the progress the backend reports, on the bar and beside it", () => {
    render(<PaymentSummaryCard summary={projectSummary({ percent_paid: 37 })} />);

    expect(screen.getByText("37% paid")).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: /share of the total/i })).toHaveAttribute("aria-valuenow", "37");
  });

  it("labels the split with the percentages the backend sent, and shows each part's amount", () => {
    render(
      <PaymentSummaryCard
        summary={projectSummary({ advance_percent: 30, final_percent: 70, advance_amount: "300.00", final_amount: "700.00" })}
      />
    );

    expect(value("Advance (30%)").textContent).toBe("₹300.00");
    expect(value("Final (70%)").textContent).toBe("₹700.00");
  });
});

describe("PaymentSummaryCard — the states", () => {
  it("shows each phase in the state the backend gave it", () => {
    render(
      <PaymentSummaryCard
        summary={projectSummary({
          advance_state: "PAID",
          advance_state_display: "Paid",
          final_state: "VERIFICATION_PENDING",
          final_state_display: "Verification pending",
        })}
      />
    );

    const split = screen.getByText("Advance (50%)", { selector: "dt" }).closest("dl") as HTMLElement;
    expect(within(split).getByText("Paid")).toHaveAttribute("data-state", "PAID");
    expect(within(split).getByText("Verification pending")).toHaveAttribute("data-state", "VERIFICATION_PENDING");
  });

  it("shows no phase as Paid unless the backend says it is", () => {
    const { container } = render(
      <PaymentSummaryCard
        summary={projectSummary({
          // A figure that says money has arrived, but states that don't:
          // the card goes by the states.
          amount_paid: "500.00",
          advance_state: "VERIFICATION_PENDING",
          advance_state_display: "Verification pending",
          final_state: "NOT_DUE",
          final_state_display: "Not due",
        })}
      />
    );

    expect(container.querySelectorAll('[data-state="PAID"]')).toHaveLength(0);
  });

  it("names the next step, and says Fully paid once nothing is left", () => {
    const { unmount } = render(<PaymentSummaryCard summary={projectSummary()} />);
    expect(screen.getByTestId("payment-current-phase")).toHaveTextContent("Next: Advance Payment");
    unmount();

    render(<PaymentSummaryCard summary={projectSummary({ current_phase: null, current_phase_display: "Fully paid" })} />);
    expect(screen.getByTestId("payment-current-phase")).toHaveTextContent(/^Fully paid$/);
  });
});

describe("PaymentSummaryCard — what the customer is told", () => {
  it("says nothing extra for an ordinary project", () => {
    render(<PaymentSummaryCard summary={projectSummary()} />);

    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.queryByText(/refunded/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/marked complete/i)).not.toBeInTheDocument();
  });

  it("says a payment is being checked, that paid money is safe, and not to pay again", () => {
    render(<PaymentSummaryCard summary={projectSummary({ needs_review: true })} />);

    const notice = screen.getByRole("status");
    expect(notice).toHaveTextContent(/being checked with our payment provider/);
    expect(notice).toHaveTextContent(/already paid is safe and still counted/);
    expect(notice).toHaveTextContent(/don.t pay again/i);
  });

  it("says how much was received over the agreed price, that nothing more is due, and that it was flagged", () => {
    render(
      <PaymentSummaryCard
        summary={projectSummary({
          amount_paid: "1200.00",
          amount_due: "0.00",
          overpaid_amount: "200.00",
          percent_paid: 100,
          current_phase: null,
          current_phase_display: "Fully paid",
        })}
      />
    );

    const notice = screen.getByRole("status");
    expect(notice).toHaveTextContent("We received ₹200.00 more than the agreed price.");
    expect(notice).toHaveTextContent(/Nothing further is due/);
    expect(notice).toHaveTextContent(/flagged for our team to review/);
  });

  it("mentions a refund only when something was refunded", () => {
    const { unmount } = render(<PaymentSummaryCard summary={projectSummary({ amount_refunded: "0.00" })} />);
    expect(screen.queryByText(/refunded/i)).not.toBeInTheDocument();
    unmount();

    render(<PaymentSummaryCard summary={projectSummary({ amount_refunded: "100.00" })} />);
    expect(screen.getByText("₹100.00 of your payments has been refunded.")).toBeInTheDocument();
  });

  it("tells a customer whose final payment is already confirmed that delivery completes the project and nothing more is due", () => {
    render(
      <PaymentSummaryCard
        summary={projectSummary({
          amount_paid: "1000.00",
          amount_due: "0.00",
          percent_paid: 100,
          current_phase: null,
          current_phase_display: "Fully paid",
          is_fully_paid: true,
          completes_on_delivery: true,
        })}
      />
    );

    expect(screen.getByText(/marked complete as soon as it is delivered/)).toBeInTheDocument();
    expect(screen.getByText(/nothing more for you to pay/)).toBeInTheDocument();
  });
});

describe("PaymentStateBadge", () => {
  it("shows the label the backend sent, and its state on the element", () => {
    render(<PaymentStateBadge state="VERIFICATION_PENDING" label="Verifying with Razorpay" />);

    expect(screen.getByText("Verifying with Razorpay")).toHaveAttribute("data-state", "VERIFICATION_PENDING");
  });

  it("names every state the backend can send when it sent no label", () => {
    for (const [state, label] of Object.entries(PAYMENT_STATE_LABELS)) {
      const { unmount } = render(<PaymentStateBadge state={state as keyof typeof PAYMENT_STATE_LABELS} />);
      expect(screen.getByText(label)).toHaveAttribute("data-state", state);
      unmount();
    }
    expect(Object.keys(PAYMENT_STATE_LABELS).sort()).toEqual(
      [
        "CANCELLED",
        "DUE",
        "FAILED",
        "NOT_DUE",
        "PAID",
        "PROCESSING",
        "RECONCILIATION_REQUIRED",
        "REFUNDED",
        "VERIFICATION_PENDING",
      ].sort()
    );
  });

  it("shows a state it has never heard of neutrally, with its own label, rather than guessing it means paid or failed", () => {
    render(<PaymentStateBadge state={"SETTLING" as never} label="Settling" />);

    const badge = screen.getByText("Settling");
    expect(badge).toHaveAttribute("data-state", "SETTLING");
    expect(badge.className).not.toMatch(/emerald|red-/);
  });
});

describe("isPendingState", () => {
  it("is true only while money may be on its way", () => {
    expect(isPendingState("PROCESSING")).toBe(true);
    expect(isPendingState("VERIFICATION_PENDING")).toBe(true);
    for (const state of ["NOT_DUE", "DUE", "PAID", "FAILED", "CANCELLED", "RECONCILIATION_REQUIRED", "REFUNDED"] as const) {
      expect(isPendingState(state), state).toBe(false);
    }
    expect(isPendingState(null)).toBe(false);
    expect(isPendingState(undefined)).toBe(false);
  });
});
