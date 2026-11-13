import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { formatMoney } from "@/lib/utils";
import type { ProjectPaymentSummary } from "@/types/payments";

/**
 * Every figure here is exactly what the backend sent — see
 * ProjectPaymentSummary / PaymentCalculationService. This component
 * does no arithmetic of its own, on purpose: the spec is explicit
 * that the frontend must display backend-provided values, not
 * recompute the authoritative amount. That includes the progress bar
 * (`percent_paid`) and which step is next (`current_phase`).
 */
export function PaymentSummaryCard({ summary }: { summary: ProjectPaymentSummary }) {
  const isFullyPaid = summary.current_phase === null;

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center justify-between gap-2">
          <CardTitle className="text-base">Payment Summary</CardTitle>
          <Badge variant={isFullyPaid ? "default" : "outline"} data-testid="payment-current-phase">
            {isFullyPaid ? summary.current_phase_display : `Next: ${summary.current_phase_display}`}
          </Badge>
        </div>
      </CardHeader>
      <CardContent>
        <div className="mb-4 space-y-1.5">
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span>Progress</span>
            <span>{summary.percent_paid}% paid</span>
          </div>
          <Progress value={summary.percent_paid} aria-label="Share of the total that has been paid" />
        </div>
        <dl className="grid grid-cols-2 gap-4 text-sm sm:grid-cols-4">
          <div>
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Total Amount</dt>
            <dd className="mt-1 text-lg font-semibold text-foreground">
              {formatMoney(summary.total_amount, summary.currency)}
            </dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Paid</dt>
            <dd className="mt-1 text-lg font-semibold text-emerald-600 dark:text-emerald-400">
              {formatMoney(summary.amount_paid, summary.currency)}
            </dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Due</dt>
            <dd className="mt-1 text-lg font-semibold text-foreground">
              {formatMoney(summary.amount_due, summary.currency)}
            </dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Currency</dt>
            <dd className="mt-1 text-lg font-semibold text-foreground">{summary.currency}</dd>
          </div>
        </dl>
        <div className="mt-4 grid grid-cols-2 gap-4 border-t border-border pt-4 text-sm">
          <div>
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Advance ({summary.advance_percent}%)</dt>
            <dd className="mt-1 text-foreground">{formatMoney(summary.advance_amount, summary.currency)}</dd>
          </div>
          <div>
            <dt className="text-xs uppercase tracking-wide text-muted-foreground">Final ({summary.final_percent}%)</dt>
            <dd className="mt-1 text-foreground">{formatMoney(summary.final_amount, summary.currency)}</dd>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}