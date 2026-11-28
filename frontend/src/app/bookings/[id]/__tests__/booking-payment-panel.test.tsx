import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { developerSummary, projectSummary } from "@/test/payment-fixtures";
import type { BookingDetail } from "@/types/bookings";

// --- module mocks -------------------------------------------------------

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
const bookings = vi.hoisted(() => ({ detail: vi.fn() }));
const payments = vi.hoisted(() => ({ getSummary: vi.fn() }));
const auth = vi.hoisted(() => ({
  user: { id: 1, username: "cust", email: "cust@example.com", role: "CUSTOMER" } as {
    id: number;
    username: string;
    email: string;
    role: string;
  },
  isLoading: false,
}));

vi.mock("next/navigation", () => ({
  useParams: () => ({ id: "booking-1" }),
  useRouter: () => ({ replace: nav.replace }),
}));
vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));
vi.mock("@/components/auth/require-auth", () => ({ RequireAuth: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("@/contexts/auth-context", () => ({ useAuth: () => auth }));
vi.mock("@/lib/bookings-api", () => ({ bookingsApi: bookings }));
vi.mock("@/lib/payments-api", () => ({ paymentsApi: payments }));

// The rest of the project page is not what these tests are about.
vi.mock("@/components/bookings/attachment-list", () => ({ AttachmentList: () => null }));
vi.mock("@/components/bookings/delivery-panel", () => ({ DeliveryPanel: () => null }));
vi.mock("@/components/bookings/milestone-list", () => ({ MilestoneList: () => null }));
vi.mock("@/components/bookings/notes-panel", () => ({ NotesPanel: () => null }));
vi.mock("@/components/bookings/requirements-panel", () => ({ RequirementsPanel: () => null }));
vi.mock("@/components/bookings/revision-panel", () => ({ RevisionPanel: () => null }));
vi.mock("@/components/bookings/timeline", () => ({ Timeline: () => null }));
vi.mock("@/components/bookings/status-badge", () => ({ StatusBadge: () => <span>status</span> }));
vi.mock("@/components/shared/confirm-dialog", () => ({ ConfirmDialog: () => null }));

import BookingDetailPage from "../page";

/**
 * Who sees a project's payment position on the project page, and in what
 * shape. The panel itself is tested on its own; this is the wiring: the
 * customer and an admin get the figures and a link to the payment page, the
 * assigned developer gets a status with no amounts and no link, and nobody
 * else — and nobody before the project is accepted — gets the panel at all.
 */

const ASSIGNED_DEVELOPER_ID = 5;

function booking(overrides: Partial<BookingDetail> = {}): BookingDetail {
  return {
    id: "booking-1",
    website_name: "Acme Site",
    business_name: "Acme",
    description: "A site",
    business_type: "SMALL_BUSINESS",
    preferred_delivery_date: null,
    package: { name: "Starter", delivery_days: 14, revision_count: 2 },
    website_category: { id: 1, name: "Business" },
    website_type: null,
    status: { code: "in_progress", is_terminal: false },
    milestones: [{ id: 1 }],
    progress_percent: 0,
    developer_assignments: [
      { developer: { id: ASSIGNED_DEVELOPER_ID, username: "dev", full_name: "Dev" }, is_active: true, assigned_at: "2026-01-01T00:00:00Z" },
    ],
    booking_requirements: [],
    reference_links: [],
    customer_requirements: [],
    notes: [],
    attachments: [],
    revision_requests: [],
    timeline_events: [],
    delivery: null,
    ...overrides,
  } as unknown as BookingDetail;
}

function signInAs(role: "CUSTOMER" | "DEVELOPER" | "ADMIN", id = 1) {
  auth.user = { id, username: role.toLowerCase(), email: `${role.toLowerCase()}@example.com`, role };
}

beforeEach(() => {
  vi.resetAllMocks();
  signInAs("CUSTOMER");
  auth.isLoading = false;
  bookings.detail.mockResolvedValue(booking());
  payments.getSummary.mockResolvedValue(
    projectSummary({ amount_paid: "500.00", amount_due: "500.00", advance_state: "PAID", advance_state_display: "Paid" })
  );
});

describe("the payment panel on the project page", () => {
  it("shows the customer the backend's figures and a link to the project's payment page", async () => {
    render(<BookingDetailPage />);

    const panel = await screen.findByTestId("project-payment-status");
    expect(panel).toHaveTextContent("₹500.00"); // paid, and the remaining balance
    expect(screen.getByRole("link", { name: /view payments/i })).toHaveAttribute("href", "/bookings/booking-1/payment");
    expect(payments.getSummary).toHaveBeenCalledWith("booking-1");
  });

  it("shows an admin the same, with the link", async () => {
    signInAs("ADMIN", 99);
    render(<BookingDetailPage />);

    expect(await screen.findByTestId("project-payment-status")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /view payments/i })).toHaveAttribute("href", "/bookings/booking-1/payment");
  });

  it("shows the assigned developer a status with no amounts and no link", async () => {
    signInAs("DEVELOPER", ASSIGNED_DEVELOPER_ID);
    payments.getSummary.mockResolvedValue(developerSummary({ is_advance_captured: true, project_payment_status_display: "Advance paid", work_eligible: true }));
    render(<BookingDetailPage />);

    const panel = await screen.findByTestId("developer-payment-status");
    expect(panel).toHaveTextContent("Advance paid");
    expect(panel).not.toHaveTextContent(/₹|\$|\d\.\d\d/);
    expect(screen.queryByTestId("project-payment-status")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /view payments/i })).not.toBeInTheDocument();
  });

  it("tells the assigned developer when the advance hasn't been verified, so they know work can't start yet", async () => {
    signInAs("DEVELOPER", ASSIGNED_DEVELOPER_ID);
    payments.getSummary.mockResolvedValue(developerSummary({ work_eligible: false }));
    render(<BookingDetailPage />);

    expect(await screen.findByText(/advance payment hasn.t been verified yet/)).toBeInTheDocument();
  });

  it("shows a developer who isn't assigned to the project nothing about its payments, and asks for nothing", async () => {
    signInAs("DEVELOPER", 42);
    render(<BookingDetailPage />);

    await screen.findByText("Acme Site");
    expect(screen.queryByText("Payments")).not.toBeInTheDocument();
    expect(payments.getSummary).not.toHaveBeenCalled();
  });

  it("shows no panel, and asks for nothing, before the project has been accepted", async () => {
    bookings.detail.mockResolvedValue(booking({ milestones: [], status: { code: "submitted", is_terminal: false } as BookingDetail["status"] }));
    render(<BookingDetailPage />);

    await screen.findByText("Acme Site");
    expect(screen.queryByText("Payments")).not.toBeInTheDocument();
    expect(payments.getSummary).not.toHaveBeenCalled();
  });

  it("still shows the rest of the project page when payments can't be loaded, and says so quietly", async () => {
    payments.getSummary.mockRejectedValue(new Error("Network error"));
    render(<BookingDetailPage />);

    expect(await screen.findByText("Payment status isn't available right now.")).toBeInTheDocument();
    expect(screen.getByText("Acme Site")).toBeInTheDocument();
    await waitFor(() => expect(nav.replace).not.toHaveBeenCalled());
  });
});
