"use client";

import { RequireRole } from "@/components/auth/require-role";

/**
 * The payment pages under the dashboard are the customer's. The dashboard
 * itself also serves developers, who get no amounts and no payment pages —
 * a developer's view of a project's payments is the small status panel on
 * the project page — so anyone else who types one of these addresses is
 * sent to the access-denied page rather than shown an error from an
 * endpoint that would refuse them anyway. (The backend refuses them
 * regardless; this is only the friendlier front door.)
 */
export default function CustomerPaymentsLayout({ children }: { children: React.ReactNode }) {
  return <RequireRole roles={["CUSTOMER"]}>{children}</RequireRole>;
}
