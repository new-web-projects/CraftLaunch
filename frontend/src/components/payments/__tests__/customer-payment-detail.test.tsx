import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { customerPayment, customerPaymentDetail, stateLabel } from "@/test/payment-fixtures";
import type { CustomerPaymentDetail, PaymentDisplayState, PaymentStatus } from "@/types/payments";

vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

import { CustomerPaymentDetailView } from "../customer-payment-detail";

function inState(state: PaymentDisplayState, status: PaymentStatus, extra: Partial<CustomerPaymentDetail> = {}) {
  return customerPaymentDetail({
    ...customerPayment(status, { id: "payment-1", display_state: state, display_state_display: stateLabel(state) }),
    ...extra,
  });
}

describe("CustomerPaymentDetailView", () => {
  it("shows the phase, the project, the amount and the state the backend gives the payment", () => {
    render(<CustomerPaymentDetailView payment={customerPaymentDetail()} />);
    expect(screen.getByRole("heading", { level: 1, name: "Advance Payment" })).toBeInTheDocument();
    expect(screen.getAllByText("Acme Site").length).toBeGreaterThan(0);
    // The amount sits under its own label — the attempts list below repeats
    // the same figure, so look it up by its label rather than by its text.
    expect((screen.getByText("Amount").nextElementSibling as HTMLElement).textContent).toBe("₹500.00");
    expect(screen.getByText("Paid")).toHaveAttribute("data-state", "PAID");
    expect(screen.getByText(/In progress/)).toBeInTheDocument();
  });

  it("links back to all payments and on to the project's payments", () => {
    render(<CustomerPaymentDetailView payment={customerPaymentDetail({ booking_id: "booking-9" })} />);
    expect(screen.getByRole("link", { name: /all payments/i })).toHaveAttribute("href", "/dashboard/payments");
    expect(screen.getByRole("link", { name: /this project.s payments/i })).toHaveAttribute(
      "href",
      "/bookings/booking-9/payment"
    );
  });

  it("lists every attempt with its Razorpay order, amount, status and the payment reference that paid", () => {
    render(
      <CustomerPaymentDetailView
        payment={customerPaymentDetail({
          attempts: [
            {
              id: "o2",
              razorpay_order_id: "order_SECOND",
              amount: "500.00",
              currency: "INR",
              status: "PAID",
              status_display: "Paid",
              payment_reference: "pay_WINNER",
              created_at: "2026-01-02T00:00:00Z",
            },
            {
              id: "o1",
              razorpay_order_id: "order_FIRST",
              amount: "500.00",
              currency: "INR",
              status: "CREATED",
              status_display: "Created",
              payment_reference: null,
              created_at: "2026-01-01T00:00:00Z",
            },
          ],
        })}
      />
    );
    const attempts = screen.getByRole("region", { name: "Attempts" });
    expect(within(attempts).getAllByRole("listitem")).toHaveLength(2);
    expect(within(attempts).getByText("order_SECOND")).toBeInTheDocument();
    expect(within(attempts).getByText("order_FIRST")).toBeInTheDocument();
    expect(within(attempts).getAllByText("pay_WINNER").length).toBeGreaterThan(0);
  });

  it("says so when nothing has been attempted", () => {
    render(<CustomerPaymentDetailView payment={customerPaymentDetail({ attempts: [] })} />);
    expect(screen.getByText("No payment has been attempted yet.")).toBeInTheDocument();
  });

  it("lists refunds, and shows no Refunds heading when there are none", () => {
    const { rerender } = render(<CustomerPaymentDetailView payment={customerPaymentDetail()} />);
    expect(screen.queryByRole("region", { name: "Refunds" })).not.toBeInTheDocument();

    rerender(
      <CustomerPaymentDetailView
        payment={customerPaymentDetail({
          refunds: [
            {
              id: "r1",
              amount: "100.00",
              status: "PROCESSED",
              status_display: "Processed",
              created_at: "2026-01-03T00:00:00Z",
              processed_at: "2026-01-04T00:00:00Z",
            },
          ],
        })}
      />
    );
    const refunds = screen.getByRole("region", { name: "Refunds" });
    expect(within(refunds).getByText("₹100.00")).toBeInTheDocument();
    expect(within(refunds).getByText("Processed")).toBeInTheDocument();
    expect(within(refunds).getByText(/^Processed /)).toBeInTheDocument();
  });

  it("shows the failure reason — and only — while the payment is shown as failed", () => {
    const { rerender } = render(
      <CustomerPaymentDetailView payment={inState("FAILED", "FAILED", { failure_reason: "Your bank declined it." })} />
    );
    expect(screen.getByText("Your bank declined it.")).toBeInTheDocument();

    for (const [state, status] of [
      ["PAID", "CAPTURED"],
      ["RECONCILIATION_REQUIRED", "PENDING"],
      ["CANCELLED", "CANCELLED"],
      ["PROCESSING", "PENDING"],
    ] as const) {
      rerender(<CustomerPaymentDetailView payment={inState(state, status, { failure_reason: "Your bank declined it." })} />);
      expect(screen.queryByText("Your bank declined it.")).not.toBeInTheDocument();
    }
  });

  it("explains a payment under review, and tells the customer not to pay again", () => {
    render(<CustomerPaymentDetailView payment={inState("RECONCILIATION_REQUIRED", "PENDING")} />);
    expect(screen.getByRole("status")).toHaveTextContent(/being checked with our payment provider/i);
    expect(screen.getByRole("status")).toHaveTextContent(/don.t pay again/i);
  });

  it("says nothing about a review for a payment that isn't under one", () => {
    const { rerender } = render(<CustomerPaymentDetailView payment={customerPaymentDetail()} />);
    const review = () => screen.queryByText(/being checked with our payment provider/i);
    expect(review()).not.toBeInTheDocument();

    for (const [state, status] of [
      ["FAILED", "FAILED"],
      ["CANCELLED", "CANCELLED"],
      ["PROCESSING", "PENDING"],
      ["VERIFICATION_PENDING", "AUTHORIZED"],
      ["REFUNDED", "REFUNDED"],
      ["DUE", "CREATED"],
    ] as const) {
      rerender(<CustomerPaymentDetailView payment={inState(state, status)} />);
      expect(review(), state).not.toBeInTheDocument();
    }
  });

  it("shows 'Paid on' only for a payment the backend says is paid", () => {
    const { rerender } = render(<CustomerPaymentDetailView payment={customerPaymentDetail()} />);
    const paidOn = () => screen.getByText("Paid on").nextElementSibling as HTMLElement;
    expect(paidOn().textContent).not.toBe("—");

    rerender(<CustomerPaymentDetailView payment={inState("PROCESSING", "PENDING", { captured_at: "2026-01-02T00:00:00Z" })} />);
    expect(paidOn().textContent).toBe("—");
  });

  it("shows nothing a customer should not have — no signature, no gateway payload, no internal note", () => {
    const { container } = render(<CustomerPaymentDetailView payment={customerPaymentDetail()} />);
    const text = container.textContent ?? "";
    for (const forbidden of [/signature/i, /raw_response/i, /webhook/i, /review_reason/i, /needs_review/i, /secret/i]) {
      expect(text).not.toMatch(forbidden);
    }
  });
});
