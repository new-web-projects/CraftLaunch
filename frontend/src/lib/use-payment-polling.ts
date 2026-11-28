"use client";

import { useEffect, useRef } from "react";

/** How long to wait between checks. The backend allows a customer
 * twenty refreshes a minute; this uses ten at most. */
export const POLL_INTERVAL_MS = 6000;

/** How many times to ask before leaving it to the customer's own
 * "Check Status" — about a minute. A payment still unconfirmed after that
 * is waiting on a bank or a webhook, and asking every few seconds forever
 * would only hammer the gateway. */
export const POLL_MAX_ATTEMPTS = 10;

interface UsePaymentPollingOptions {
  /** Poll while this is true (a payment is processing or being
   * verified); stop when it goes false. Going false and true again
   * starts a fresh round. */
  active: boolean;
  /** Asks the backend to look again. Whatever it returns is the page's
   * to apply; a failure (a dropped connection, a rate limit) only costs
   * one attempt. */
  refresh: () => Promise<unknown>;
  intervalMs?: number;
  maxAttempts?: number;
}

/**
 * Keeps asking the backend about a payment that is not settled yet — a
 * bounded number of times, one request at a time, and never while the
 * page is not looking at one. It only *asks*: what the backend answers
 * is what the page shows, and nothing here decides an outcome.
 *
 * It is a chain of timeouts rather than an interval, so a slow response
 * can never overlap the next request, and it stops the moment the
 * component unmounts or `active` goes false.
 */
export function usePaymentPolling({
  active,
  refresh,
  intervalMs = POLL_INTERVAL_MS,
  maxAttempts = POLL_MAX_ATTEMPTS,
}: UsePaymentPollingOptions): void {
  // The latest refresh callback, without making a new function identity
  // (a re-render) restart the timer.
  const refreshRef = useRef(refresh);
  useEffect(() => {
    refreshRef.current = refresh;
  }, [refresh]);

  useEffect(() => {
    if (!active) return;

    let stopped = false;
    let attempts = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const schedule = () => {
      if (stopped || attempts >= maxAttempts) return;
      timer = setTimeout(async () => {
        attempts += 1;
        try {
          await refreshRef.current();
        } catch {
          // One attempt spent. The page's own "Check Status" is still there.
        }
        schedule();
      }, intervalMs);
    };

    schedule();
    return () => {
      stopped = true;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [active, intervalMs, maxAttempts]);
}
