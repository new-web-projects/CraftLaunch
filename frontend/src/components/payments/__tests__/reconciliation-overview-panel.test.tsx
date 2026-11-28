import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { reconciliationOverview } from "@/test/payment-fixtures";
import { ApiError } from "@/types/auth";
import type { AdminPaymentEvent } from "@/types/payments";

const api = vi.hoisted(() => ({ adminReconciliationOverview: vi.fn() }));

vi.mock("@/lib/payments-api", () => ({ paymentsApi: api }));

import { ReconciliationOverviewPanel } from "../reconciliation-overview-panel";

function finding(overrides: Partial<AdminPaymentEvent> = {}): AdminPaymentEvent {
  return {
    id: 1,
    payment_id: "payment-1",
    event_type: "RECONCILIATION_MISMATCH",
    event_type_display: "Reconciliation mismatch",
    actor: null,
    description: "Internal status CAPTURED disagrees with Razorpay.",
    metadata: {},
    created_at: "2026-01-03T00:00:00Z",
    ...overrides,
  };
}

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

const BUSY = reconciliationOverview({
  needs_review: 3,
  needs_review_settled: 1,
  needs_review_unsettled: 2,
  needs_review_advance: 2,
  needs_review_final: 1,
  verification_failed: 4,
  last_checked_at: "2026-01-04T10:00:00Z",
  recent_findings: [
    finding({ id: 12, event_type_display: "Duplicate capture", description: "pay_A and pay_B were both captured." }),
    finding({ id: 11 }),
  ],
});

beforeEach(() => {
  vi.resetAllMocks();
  api.adminReconciliationOverview.mockResolvedValue(BUSY);
});

describe("ReconciliationOverviewPanel — what it shows", () => {
  it("shows a loading state, then the counts the backend gave", async () => {
    const pending = deferred<typeof BUSY>();
    api.adminReconciliationOverview.mockReturnValue(pending.promise);
    render(<ReconciliationOverviewPanel />);
    expect(screen.getByText("Loading reconciliation summary…")).toBeInTheDocument();

    await act(async () => pending.resolve(BUSY));

    expect(await screen.findByText("3 waiting for review")).toBeInTheDocument();
    expect(screen.queryByText("Loading reconciliation summary…")).not.toBeInTheDocument();
    expect(screen.getByText("4 failed verification")).toBeInTheDocument();
    expect(valueOf("Money received").textContent).toBe("1");
    expect(valueOf("Not paid").textContent).toBe("2");
    expect(valueOf("Advance").textContent).toBe("2");
    expect(valueOf("Final").textContent).toBe("1");
  });

  it("shows each figure exactly as sent and never adds them up itself", async () => {
    api.adminReconciliationOverview.mockResolvedValue(
      reconciliationOverview({
        needs_review: 5,
        needs_review_settled: 1,
        needs_review_unsettled: 1,
        needs_review_advance: 1,
        needs_review_final: 1,
      })
    );
    render(<ReconciliationOverviewPanel />);

    expect(await screen.findByText("5 waiting for review")).toBeInTheDocument();
    expect(valueOf("Money received").textContent).toBe("1");
    expect(valueOf("Not paid").textContent).toBe("1");
  });

  it("says plainly when nothing is waiting, nothing failed, no check has run and nothing was found", async () => {
    api.adminReconciliationOverview.mockResolvedValue(reconciliationOverview());
    render(<ReconciliationOverviewPanel onShow={vi.fn()} />);

    expect(await screen.findByText("Nothing is waiting for review.")).toBeInTheDocument();
    expect(screen.getByText("0 failed verification")).toBeInTheDocument();
    expect(screen.getByText(/no check has run yet/)).toBeInTheDocument();
    expect(screen.getByText("No disagreement has been found.")).toBeInTheDocument();
    expect(screen.queryAllByRole("button")).toHaveLength(0);
  });

  it("shows when the last check ran", async () => {
    render(<ReconciliationOverviewPanel />);

    const line = await screen.findByText(/^Last check:/);
    expect(line.textContent).not.toMatch(/no check has run yet/);
    expect(line.textContent).toMatch(/2026/);
  });

  it("lists the recent findings in the order the backend sent them", async () => {
    render(<ReconciliationOverviewPanel />);

    const section = await screen.findByRole("region", { name: "Recent findings" });
    const items = within(section).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(within(items[0]).getByText("Duplicate capture")).toBeInTheDocument();
    expect(within(items[0]).getByText("pay_A and pay_B were both captured.")).toBeInTheDocument();
    expect(within(items[1]).getByText("Reconciliation mismatch")).toBeInTheDocument();
    expect(within(items[1]).getByText("Internal status CAPTURED disagrees with Razorpay.")).toBeInTheDocument();
    expect(screen.queryByText("No disagreement has been found.")).not.toBeInTheDocument();
  });
});

describe("ReconciliationOverviewPanel — narrowing the list", () => {
  it("has a button for each count that narrows the list to the payments behind it", async () => {
    const onShow = vi.fn();
    render(<ReconciliationOverviewPanel onShow={onShow} />);
    await screen.findByText("3 waiting for review");

    await userEvent.click(screen.getByRole("button", { name: "Show payments waiting for review" }));
    expect(onShow).toHaveBeenLastCalledWith("reconciliation_required");

    await userEvent.click(screen.getByRole("button", { name: "Show failed verifications" }));
    expect(onShow).toHaveBeenLastCalledWith("verification_failed");
    expect(onShow).toHaveBeenCalledTimes(2);
  });

  it("offers no button for a count of zero", async () => {
    api.adminReconciliationOverview.mockResolvedValue(reconciliationOverview({ verification_failed: 2 }));
    const { unmount } = render(<ReconciliationOverviewPanel onShow={vi.fn()} />);
    await screen.findByText("2 failed verification");
    expect(screen.queryByRole("button", { name: "Show payments waiting for review" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Show failed verifications" })).toBeInTheDocument();
    unmount();

    api.adminReconciliationOverview.mockResolvedValue(reconciliationOverview({ needs_review: 2 }));
    render(<ReconciliationOverviewPanel onShow={vi.fn()} />);
    await screen.findByText("2 waiting for review");
    expect(screen.queryByRole("button", { name: "Show failed verifications" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Show payments waiting for review" })).toBeInTheDocument();
  });

  it("offers no button when the page gave it nothing to call", async () => {
    render(<ReconciliationOverviewPanel />);
    await screen.findByText("3 waiting for review");
    expect(screen.queryAllByRole("button")).toHaveLength(0);
  });

  it("is read-only: the only things it offers are those two ways of looking at the list", async () => {
    render(<ReconciliationOverviewPanel onShow={vi.fn()} />);
    await screen.findByText("3 waiting for review");

    const names = screen.getAllByRole("button").map((button) => button.textContent);
    expect(names.sort()).toEqual(["Show failed verifications", "Show payments waiting for review"]);
  });
});

describe("ReconciliationOverviewPanel — reading again and failing", () => {
  it("reads the counts again when the page says something changed", async () => {
    api.adminReconciliationOverview
      .mockResolvedValueOnce(reconciliationOverview({ needs_review: 2 }))
      .mockResolvedValueOnce(reconciliationOverview({ needs_review: 1 }));
    const { rerender } = render(<ReconciliationOverviewPanel reloadKey={0} />);
    expect(await screen.findByText("2 waiting for review")).toBeInTheDocument();

    rerender(<ReconciliationOverviewPanel reloadKey={1} />);

    expect(await screen.findByText("1 waiting for review")).toBeInTheDocument();
    expect(api.adminReconciliationOverview).toHaveBeenCalledTimes(2);
  });

  it("doesn't blank the counts while it reads them again", async () => {
    const second = deferred<ReturnType<typeof reconciliationOverview>>();
    api.adminReconciliationOverview
      .mockResolvedValueOnce(reconciliationOverview({ needs_review: 2 }))
      .mockReturnValueOnce(second.promise);
    const { rerender } = render(<ReconciliationOverviewPanel reloadKey={0} />);
    await screen.findByText("2 waiting for review");

    rerender(<ReconciliationOverviewPanel reloadKey={1} />);

    expect(screen.getByText("2 waiting for review")).toBeInTheDocument();
    expect(screen.queryByText("Loading reconciliation summary…")).not.toBeInTheDocument();
    await act(async () => second.resolve(reconciliationOverview({ needs_review: 0 })));
    expect(await screen.findByText("Nothing is waiting for review.")).toBeInTheDocument();
  });

  it("shows the backend's message when it can't load, and Try again loads it", async () => {
    api.adminReconciliationOverview
      .mockRejectedValueOnce(new ApiError(500, { detail: "Summary exploded." }))
      .mockResolvedValue(BUSY);
    render(<ReconciliationOverviewPanel />);
    expect(await screen.findByText("Summary exploded.")).toBeInTheDocument();
    expect(screen.queryByText(/waiting for review/)).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByText("3 waiting for review")).toBeInTheDocument();
    expect(screen.queryByText("Summary exploded.")).not.toBeInTheDocument();
  });

  it("uses a plain message for a failure that isn't an API error", async () => {
    api.adminReconciliationOverview.mockRejectedValue(new Error("network down"));
    render(<ReconciliationOverviewPanel />);
    expect(await screen.findByText("Couldn't load the reconciliation summary.")).toBeInTheDocument();
  });

  it("clears an earlier error when a later read succeeds", async () => {
    api.adminReconciliationOverview
      .mockRejectedValueOnce(new ApiError(500, { detail: "Summary exploded." }))
      .mockResolvedValueOnce(BUSY);
    const { rerender } = render(<ReconciliationOverviewPanel reloadKey={0} />);
    await screen.findByText("Summary exploded.");

    rerender(<ReconciliationOverviewPanel reloadKey={1} />);

    expect(await screen.findByText("3 waiting for review")).toBeInTheDocument();
    expect(screen.queryByText("Summary exploded.")).not.toBeInTheDocument();
  });
});
