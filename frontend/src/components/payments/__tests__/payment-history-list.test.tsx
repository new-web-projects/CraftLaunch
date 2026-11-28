import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { historyItem } from "@/test/payment-fixtures";

vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

import { PaymentHistoryList } from "../payment-history-list";

describe("PaymentHistoryList", () => {
  it("says so when there are no payments", () => {
    render(<PaymentHistoryList payments={[]} />);
    expect(screen.getByText("No payments yet")).toBeInTheDocument();
  });

  it("shows each payment's project, phase, amount and the state the backend gives it", () => {
    render(
      <PaymentHistoryList
        payments={[
          historyItem({ id: "p1", website_name: "Acme Site", amount: "500.00" }),
          historyItem({
            id: "p2",
            website_name: "Beta Shop",
            phase: "FINAL_PAYMENT",
            phase_display: "Final Payment",
            amount: "750.50",
            status: "AUTHORIZED",
            status_display: "Authorized",
            is_paid: false,
            display_state: "VERIFICATION_PENDING",
            display_state_display: "Verification pending",
            transaction_reference: null,
            captured_at: null,
          }),
        ]}
      />
    );
    const acme = screen.getByText("Acme Site").closest("li") as HTMLElement;
    expect(within(acme).getByText(/Advance Payment/)).toBeInTheDocument();
    expect(within(acme).getByText("₹500.00")).toBeInTheDocument();
    expect(within(acme).getByText("Paid")).toHaveAttribute("data-state", "PAID");

    const beta = screen.getByText("Beta Shop").closest("li") as HTMLElement;
    expect(within(beta).getByText(/Final Payment/)).toBeInTheDocument();
    expect(within(beta).getByText("₹750.50")).toBeInTheDocument();
    expect(within(beta).getByText("Verification pending")).toHaveAttribute("data-state", "VERIFICATION_PENDING");
    expect(within(beta).queryByText("Paid")).not.toBeInTheDocument();
  });

  it("opens the payment's own page, not the project's", () => {
    render(<PaymentHistoryList payments={[historyItem({ id: "pay-42" })]} />);
    expect(screen.getByRole("link")).toHaveAttribute("href", "/dashboard/payments/pay-42");
  });

  it("shows the payment reference when there is one, and no empty 'Ref:' when there is not", () => {
    render(
      <PaymentHistoryList
        payments={[
          historyItem({ id: "a", website_name: "Has Ref", transaction_reference: "pay_ABC123" }),
          historyItem({ id: "b", website_name: "No Ref", transaction_reference: null }),
        ]}
      />
    );
    expect(screen.getByText(/Ref: pay_ABC123/)).toBeInTheDocument();
    expect(screen.getAllByText(/Ref:/)).toHaveLength(1);
  });

  it("shows a failed payment as Failed and a flagged one as Reconciliation required — never as Paid", () => {
    render(
      <PaymentHistoryList
        payments={[
          historyItem({ id: "f", website_name: "Failed Co", status: "FAILED", is_paid: false, display_state: "FAILED", display_state_display: "Failed" }),
          historyItem({
            id: "r",
            website_name: "Review Co",
            status: "PENDING",
            is_paid: false,
            display_state: "RECONCILIATION_REQUIRED",
            display_state_display: "Reconciliation required",
          }),
        ]}
      />
    );
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.getByText("Reconciliation required")).toBeInTheDocument();
    expect(screen.queryByText("Paid")).not.toBeInTheDocument();
  });
});
