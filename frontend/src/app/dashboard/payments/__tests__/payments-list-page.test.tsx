import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { historyItem } from "@/test/payment-fixtures";
import { ApiError } from "@/types/auth";

const api = vi.hoisted(() => ({ getHistory: vi.fn() }));

vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));
vi.mock("@/lib/payments-api", () => ({ paymentsApi: api }));

import PaymentsPage from "../page";

const FIRST = historyItem({ id: "p1", website_name: "Acme Site" });
const SECOND = historyItem({ id: "p2", website_name: "Beta Shop" });

function page(results: ReturnType<typeof historyItem>[], extra: { next?: string | null; previous?: string | null; count?: number } = {}) {
  return { count: extra.count ?? results.length, next: extra.next ?? null, previous: extra.previous ?? null, results };
}

beforeEach(() => {
  vi.resetAllMocks();
  api.getHistory.mockResolvedValue(page([FIRST, SECOND]));
});

describe("customer payments page", () => {
  it("lists the customer's payments with the states the backend gave them", async () => {
    render(<PaymentsPage />);
    expect(await screen.findByText("Acme Site")).toBeInTheDocument();
    expect(screen.getByText("Beta Shop")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Payments" })).toBeInTheDocument();
    expect(screen.getAllByText("Paid")).toHaveLength(2);
    expect(api.getHistory).toHaveBeenCalledWith(1);
  });

  it("says so when the customer has no payments", async () => {
    api.getHistory.mockResolvedValue(page([]));
    render(<PaymentsPage />);
    expect(await screen.findByText("No payments yet")).toBeInTheDocument();
  });

  it("shows no pager when everything fits on one page", async () => {
    render(<PaymentsPage />);
    await screen.findByText("Acme Site");
    expect(screen.queryByRole("navigation", { name: "Payments pages" })).not.toBeInTheDocument();
  });

  it("pages forward and back, showing the total — so a long history is never silently cut short", async () => {
    api.getHistory
      .mockResolvedValueOnce(page([FIRST], { next: "http://api/api/payments/history/?page=2", count: 25 }))
      .mockResolvedValueOnce(page([SECOND], { previous: "http://api/api/payments/history/", count: 25 }))
      .mockResolvedValueOnce(page([FIRST], { next: "http://api/api/payments/history/?page=2", count: 25 }));
    render(<PaymentsPage />);
    await screen.findByText("Acme Site");
    const pager = () => screen.getByRole("navigation", { name: "Payments pages" });
    expect(within(pager()).getByText("25 payments · Page 1")).toBeInTheDocument();
    expect(within(pager()).getByRole("button", { name: "Previous" })).toBeDisabled();

    await userEvent.click(within(pager()).getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Beta Shop")).toBeInTheDocument();
    expect(api.getHistory).toHaveBeenLastCalledWith(2);
    expect(within(pager()).getByText("25 payments · Page 2")).toBeInTheDocument();
    expect(within(pager()).getByRole("button", { name: "Next" })).toBeDisabled();

    await userEvent.click(within(pager()).getByRole("button", { name: "Previous" }));
    expect(await screen.findByText("Acme Site")).toBeInTheDocument();
    expect(api.getHistory).toHaveBeenLastCalledWith(1);
  });

  it("falls back to the first page when the page it asked for no longer exists", async () => {
    api.getHistory
      .mockResolvedValueOnce(page([FIRST], { next: "http://api/api/payments/history/?page=2", count: 25 }))
      .mockRejectedValueOnce(new ApiError(404, { detail: "Invalid page." }))
      .mockResolvedValueOnce(page([FIRST, SECOND]));
    render(<PaymentsPage />);
    await screen.findByText("Acme Site");

    await userEvent.click(screen.getByRole("button", { name: "Next" }));

    await waitFor(() => expect(api.getHistory).toHaveBeenLastCalledWith(1));
    expect(await screen.findByText("Beta Shop")).toBeInTheDocument();
    expect(screen.queryByText("Invalid page.")).not.toBeInTheDocument();
  });

  it("shows a load error and recovers when Try again succeeds", async () => {
    api.getHistory.mockReset();
    api.getHistory.mockRejectedValueOnce(new ApiError(500, { detail: "Server exploded." })).mockResolvedValue(page([FIRST]));
    render(<PaymentsPage />);
    expect(await screen.findByText("Server exploded.")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByText("Acme Site")).toBeInTheDocument();
  });

  it("uses a plain message for a failure that isn't an API error", async () => {
    api.getHistory.mockReset();
    api.getHistory.mockRejectedValue(new Error("network down"));
    render(<PaymentsPage />);
    expect(await screen.findByText("Couldn't load your payments.")).toBeInTheDocument();
  });
});
