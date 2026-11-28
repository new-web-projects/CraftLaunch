import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { formatMoney } from "@/lib/utils";
import type { ProjectPaymentSummary } from "@/types/payments";
import { PaymentStateBadge } from "./payment-state-badge";

/** Whether a money figure the backend sent is above zero — the one place
 * the page turns a string into a number, and only to ask that. */
const isPositive = (figure: string) => Number(figure) > 0;

/**
 * Every figure here is exactly what the backend sent — see
 * ProjectPaymentSummary / PaymentCalculationService. This component
 * does no arithmetic of its own, on purpose: the spec is explicit
 * that the frontend must display backend-provided values, not
 * recompute the authoritative amount. That includes the progress bar
 * (`percent_paid`), the remaining balance (`amount_due`), which step is
 * next (`current_phase`) and the state each phase is shown in. "Paid"
 * appears only where the backend says a phase is paid.
 */
export function PaymentSummaryCard({ summary }: { summary: ProjectPaymentSummary }) {
  const isFullyPaid = summary.current_phase === null;

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle className="text-base">Payment Summary</CardTitle>
          <Badge variant={isFullyPaid ? "default" : "outline"} data-testid="payment-current-phase">
            {isFullyPaid ? summary.current_phase_display : `Next: ${summary.current_phase_display}`}
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="space-y-1.5">
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span>Progress</span>
            <span>{summary.percent_paid}% paid</span>
          </div>
          <Progress value={summary.percent_paid} aria-label="Share of the total that has been paid" />
        </div>

        <dl className="grid grid-cols-1 gap-4 text-sm min-[420px]:grid-cols-2 lg:grid-cols-4">
          <div className="min-w-0">
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Total Amount</dt>
            <dd className="mt-1 break-words text-lg font-semibold text-foreground">
              {formatMoney(summary.total_amount, summary.currency)}
            </dd>
          </div>
          <div className="min-w-0">
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Paid</dt>
            <dd className="mt-1 break-words text-lg font-semibold text-emerald-600 dark:text-emerald-400">
              {formatMoney(summary.amount_paid, summary.currency)}
            </dd>
          </div>
          <div className="min-w-0">
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Remaining balance</dt>
            <dd className="mt-1 break-words text-lg font-semibold text-foreground">
              {formatMoney(summary.amount_due, summary.currency)}
            </dd>
          </div>
          <div className="min-w-0">
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Currency</dt>
            <dd className="mt-1 break-words text-lg font-semibold text-foreground">{summary.currency}</dd>
          </div>
        </dl>

        <dl className="grid grid-cols-1 gap-4 border-t border-border pt-4 text-sm min-[420px]:grid-cols-2">
          <div className="min-w-0 space-y-1">
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Advance ({summary.advance_percent}%)</dt>
            <dd className="break-words text-foreground">{formatMoney(summary.advance_amount, summary.currency)}</dd>
            <dd>
              <PaymentStateBadge state={summary.advance_state} label={summary.advance_state_display} />
            </dd>
          </div>
          <div className="min-w-0 space-y-1">
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Final ({summary.final_percent}%)</dt>
            <dd className="break-words text-foreground">{formatMoney(summary.final_amount, summary.currency)}</dd>
            <dd>
              <PaymentStateBadge state={summary.final_state} label={summary.final_state_display} />
            </dd>
          </div>
        </dl>

        {summary.needs_review && (
          <Alert role="status">
            <AlertDescription className="break-words">
              A payment on this project is being checked with our payment provider. Money you have already paid is
              safe and still counted; please don&apos;t pay again while this is being looked at.
            </AlertDescription>
          </Alert>
        )}
        {isPositive(summary.overpaid_amount) && (
          <Alert role="status">
            <AlertDescription className="break-words">
              We received {formatMoney(summary.overpaid_amount, summary.currency)} more than the agreed price. Nothing
              further is due, and the extra payment has been flagged for our team to review.
            </AlertDescription>
          </Alert>
        )}
        {isPositive(summary.amount_refunded) && (
          <p className="break-words text-sm text-muted-foreground">
            {formatMoney(summary.amount_refunded, summary.currency)} of your payments has been refunded.
          </p>
        )}
        {summary.completes_on_delivery && (
          <p className="break-words text-sm text-muted-foreground">
            Your final payment is already confirmed, so the project will be marked complete as soon as it is
            delivered. There is nothing more for you to pay.
          </p>
        )}
      </CardContent>
    </Card>
  );
}
