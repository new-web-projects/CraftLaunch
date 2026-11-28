import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { POLL_INTERVAL_MS, POLL_MAX_ATTEMPTS, usePaymentPolling } from "../use-payment-polling";

/**
 * The polling hook asks the backend about an unsettled payment a bounded
 * number of times, one request at a time, and only while it is told to.
 * It decides nothing about what it finds.
 */

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

const tick = (ms: number) => act(async () => vi.advanceTimersByTimeAsync(ms));

describe("usePaymentPolling", () => {
  it("never asks while it is not active", async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    renderHook(() => usePaymentPolling({ active: false, refresh }));

    await tick(POLL_INTERVAL_MS * POLL_MAX_ATTEMPTS * 2);

    expect(refresh).not.toHaveBeenCalled();
  });

  it("waits a full interval before the first question, then asks once per interval", async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    renderHook(() => usePaymentPolling({ active: true, refresh }));

    await tick(POLL_INTERVAL_MS - 1);
    expect(refresh).not.toHaveBeenCalled();

    await tick(1);
    expect(refresh).toHaveBeenCalledTimes(1);

    await tick(POLL_INTERVAL_MS);
    expect(refresh).toHaveBeenCalledTimes(2);
  });

  it("gives up after its attempts are spent, leaving the rest to the customer's own Check Status", async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    renderHook(() => usePaymentPolling({ active: true, refresh }));

    await tick(POLL_INTERVAL_MS * (POLL_MAX_ATTEMPTS + 5));

    expect(refresh).toHaveBeenCalledTimes(POLL_MAX_ATTEMPTS);
  });

  it("stays inside what the backend allows a customer", () => {
    // payment_refresh is 20 a minute; polling must use no more than that.
    expect(60_000 / POLL_INTERVAL_MS).toBeLessThanOrEqual(20);
    expect(POLL_MAX_ATTEMPTS).toBeLessThanOrEqual(20);
  });

  it("never has two questions in flight — a slow answer holds the next one back", async () => {
    let calls = 0;
    const refresh = vi.fn(() => {
      calls += 1;
      return new Promise<void>(() => undefined); // never answers
    });
    renderHook(() => usePaymentPolling({ active: true, refresh }));

    await tick(POLL_INTERVAL_MS * 5);

    expect(calls).toBe(1);
  });

  it("counts a failed question as an attempt and carries on", async () => {
    const refresh = vi.fn().mockRejectedValue(new Error("Network error"));
    renderHook(() => usePaymentPolling({ active: true, refresh }));

    await tick(POLL_INTERVAL_MS * 3);

    expect(refresh).toHaveBeenCalledTimes(3);
  });

  it("uses a maximum and an interval it is given", async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    renderHook(() => usePaymentPolling({ active: true, refresh, intervalMs: 1000, maxAttempts: 3 }));

    await tick(10_000);

    expect(refresh).toHaveBeenCalledTimes(3);
  });

  it("stops asking the moment the page goes", async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    const { unmount } = renderHook(() => usePaymentPolling({ active: true, refresh }));
    await tick(POLL_INTERVAL_MS);
    expect(refresh).toHaveBeenCalledTimes(1);

    unmount();
    await tick(POLL_INTERVAL_MS * 5);

    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("does not carry on asking after the page has gone, even if a question was still out when it went", async () => {
    let answer!: () => void;
    const refresh = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          answer = resolve;
        })
    );
    const { unmount } = renderHook(() => usePaymentPolling({ active: true, refresh }));
    await tick(POLL_INTERVAL_MS);
    expect(refresh).toHaveBeenCalledTimes(1); // asked, and not answered yet

    unmount();
    await act(async () => answer()); // the answer arrives after the page has gone
    await tick(POLL_INTERVAL_MS * 5);

    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("does not carry on asking once the payment has settled, even if a question was still out when it did", async () => {
    let answer!: () => void;
    const refresh = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          answer = resolve;
        })
    );
    const { rerender } = renderHook(({ active }) => usePaymentPolling({ active, refresh }), {
      initialProps: { active: true },
    });
    await tick(POLL_INTERVAL_MS);
    expect(refresh).toHaveBeenCalledTimes(1);

    rerender({ active: false });
    await act(async () => answer());
    await tick(POLL_INTERVAL_MS * 5);

    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("stops when the payment settles, and starts a fresh round if one is pending again", async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    const { rerender } = renderHook(({ active }) => usePaymentPolling({ active, refresh }), {
      initialProps: { active: true },
    });
    await tick(POLL_INTERVAL_MS * 2);
    expect(refresh).toHaveBeenCalledTimes(2);

    rerender({ active: false });
    await tick(POLL_INTERVAL_MS * 5);
    expect(refresh).toHaveBeenCalledTimes(2);

    rerender({ active: true });
    await tick(POLL_INTERVAL_MS * POLL_MAX_ATTEMPTS * 2);
    expect(refresh).toHaveBeenCalledTimes(2 + POLL_MAX_ATTEMPTS); // a full new round, not what was left of the last
  });

  it("uses the latest refresh function without restarting its timer", async () => {
    const first = vi.fn().mockResolvedValue(undefined);
    const second = vi.fn().mockResolvedValue(undefined);
    const { rerender } = renderHook(({ refresh }) => usePaymentPolling({ active: true, refresh }), {
      initialProps: { refresh: first },
    });

    await tick(POLL_INTERVAL_MS - 1000);
    rerender({ refresh: second }); // a re-render with a new function must not push the next question back
    await tick(1000);

    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);
  });
});
