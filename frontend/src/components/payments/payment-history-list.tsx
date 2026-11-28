import Link from "next/link";

import { EmptyState } from "@/components/shared/states";
import { Card, CardContent } from "@/components/ui/card";
import { formatMoney } from "@/lib/utils";
import type { PaymentHistoryItem } from "@/types/payments";
import { Receipt } from "lucide-react";
import { PaymentStateBadge } from "./payment-state-badge";

/**
 * The customer's payments, one row each. Each row opens that payment's own
 * page (every attempt at paying it, any refunds); paying or checking a
 * payment happens on the project's payment page, which that page links
 * to. The state shown is the backend's (`display_state`) — a row is "Paid"
 * only when the backend says the money was verified.
 */
export function PaymentHistoryList({ payments }: { payments: PaymentHistoryItem[] }) {
  if (payments.length === 0) {
    return <EmptyState icon={Receipt} title="No payments yet" description="Your payment history will show up here." />;
  }

  return (
    <ul className="space-y-2">
      {payments.map((payment) => (
        <li key={payment.id}>
          <Link href={`/dashboard/payments/${payment.id}`}>
            <Card className="transition-colors hover:bg-accent">
              <CardContent className="flex flex-col gap-2 py-4 sm:flex-row sm:items-center sm:justify-between">
                <div className="min-w-0 flex-1">
                  <p className="break-words font-medium text-foreground">{payment.website_name}</p>
                  <p className="break-words text-sm text-muted-foreground">
                    {payment.phase_display} · {new Date(payment.created_at).toLocaleDateString()}
                    {payment.transaction_reference && ` · Ref: ${payment.transaction_reference}`}
                  </p>
                </div>
                <div className="flex items-center gap-3 sm:flex-col sm:items-end sm:gap-1">
                  <p className="font-semibold text-foreground">{formatMoney(payment.amount, payment.currency)}</p>
                  <PaymentStateBadge state={payment.display_state} label={payment.display_state_display} />
                </div>
              </CardContent>
            </Card>
          </Link>
        </li>
      ))}
    </ul>
  );
}
