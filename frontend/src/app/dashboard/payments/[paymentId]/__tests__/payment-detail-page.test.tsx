import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { customerPaymentDetail } from "@/test/payment-fixtures";
import { ApiError } from "@/types/auth";

const api = vi.hoisted(() => ({ getPaymentDetail: vi.fn() }));

vi.mock("next/navigation", () => ({ useParams: () => ({ paymentId: "payment-7" }) }));
vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));
vi.mock("@/lib/payments-api", () => ({ paymentsApi: api }));

import CustomerPaymentDetailPage from "../page";

beforeEach(() => {
  vi.resetAllMocks();
  api.getPaymentDetail.mockResolvedValue(customerPaymentDetail({ website_name: "Acme Site" }));
});

describe("customer payment detail page", () => {
  it("loads the payment named in the address and shows it", async () => {
    render(<CustomerPaymentDetailPage />);
    expect(await screen.findByTestId("customer-payment-detail")).toBeInTheDocument();
    expect(api.getPaymentDetail).toHaveBeenCalledWith("payment-7");
    expect(screen.getAllByText("Acme Site").length).toBeGreaterThan(0);
  });

  it("says it couldn't find the payment for a 404 — which is also what another customer's payment looks like", async () => {
    api.getPaymentDetail.mockRejectedValue(new ApiError(404, { detail: "Not found." }));
    render(<CustomerPaymentDetailPage />);
    expect(await screen.findByText("We couldn't find that payment.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
  });

  it("shows other failures with a working Try again", async () => {
    api.getPaymentDetail
      .mockRejectedValueOnce(new ApiError(500, { detail: "Server exploded." }))
      .mockResolvedValue(customerPaymentDetail());
    render(<CustomerPaymentDetailPage />);
    expect(await screen.findByText("Server exploded.")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByTestId("customer-payment-detail")).toBeInTheDocument();
    expect(api.getPaymentDetail).toHaveBeenCalledTimes(2);
  });

  it("uses a plain message for a failure that isn't an API error", async () => {
    api.getPaymentDetail.mockRejectedValue(new Error("network down"));
    render(<CustomerPaymentDetailPage />);
    expect(await screen.findByText("Couldn't load this payment.")).toBeInTheDocument();
  });
});
