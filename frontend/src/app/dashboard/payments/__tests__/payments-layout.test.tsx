import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
const auth = vi.hoisted(() => ({
  user: { username: "cust", email: "cust@example.com", role: "CUSTOMER" } as {
    username: string;
    email: string;
    role: string;
  } | null,
  isLoading: false,
}));

vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: nav.replace }) }));
vi.mock("@/contexts/auth-context", () => ({ useAuth: () => auth }));

import CustomerPaymentsLayout from "../layout";

/**
 * The payment pages under the dashboard are the customer's. The backend
 * refuses everyone else regardless; this is the front door being friendly
 * about it, so these tests are about what a visitor sees, not about
 * security.
 */

function renderLayout() {
  return render(
    <CustomerPaymentsLayout>
      <p>the customer payments page</p>
    </CustomerPaymentsLayout>
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  auth.user = { username: "cust", email: "cust@example.com", role: "CUSTOMER" };
  auth.isLoading = false;
});

describe("the customer payment pages' guard", () => {
  it("lets a customer in", () => {
    renderLayout();

    expect(screen.getByText("the customer payments page")).toBeInTheDocument();
    expect(nav.replace).not.toHaveBeenCalled();
  });

  it("sends a developer to the access-denied page without rendering anything", () => {
    auth.user = { username: "dev", email: "dev@example.com", role: "DEVELOPER" };
    renderLayout();

    expect(screen.queryByText("the customer payments page")).not.toBeInTheDocument();
    expect(nav.replace).toHaveBeenCalledWith("/access-denied");
  });

  it("sends an admin to the access-denied page too — admins have their own payments screen", () => {
    auth.user = { username: "admin", email: "admin@example.com", role: "ADMIN" };
    renderLayout();

    expect(screen.queryByText("the customer payments page")).not.toBeInTheDocument();
    expect(nav.replace).toHaveBeenCalledWith("/access-denied");
  });

  it("renders nothing, and redirects nobody, while the session is still being checked", () => {
    auth.user = null;
    auth.isLoading = true;
    renderLayout();

    expect(screen.queryByText("the customer payments page")).not.toBeInTheDocument();
    expect(nav.replace).not.toHaveBeenCalled();
  });
});
