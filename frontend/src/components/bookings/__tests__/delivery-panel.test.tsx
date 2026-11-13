import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/types/auth";
import type { BookingDetail, ProjectAttachment, ProjectDelivery } from "@/types/bookings";

// --- module mocks -------------------------------------------------------

const api = vi.hoisted(() => ({ downloadAttachment: vi.fn() }));
vi.mock("@/lib/bookings-api", () => ({ bookingsApi: api }));

import { DeliveryPanel } from "../delivery-panel";

// --- fixtures -----------------------------------------------------------

function file(id: string, filename: string): ProjectAttachment {
  return {
    id,
    original_filename: filename,
    content_type: "application/zip",
    file_category: "ZIP",
    file_size: 4096,
    uploaded_by: { id: 2, username: "dev", full_name: "Dev", role: "DEVELOPER" },
    created_at: "2026-01-01T00:00:00Z",
  };
}

function delivery(overrides: Partial<ProjectDelivery> = {}): ProjectDelivery {
  return {
    notes: "Everything is on the staging site.",
    final_url: "https://shop.example",
    access_instructions: "Log in at /wp-admin",
    files: [file("f1", "final.zip"), file("f2", "handover.pdf")],
    delivered_by: null,
    delivered_at: "2026-01-05T00:00:00Z",
    accepted_at: null,
    ...overrides,
  };
}

/** Only what the panel reads. */
function booking(
  overrides: { status?: string; delivery?: ProjectDelivery | null; attachments?: ProjectAttachment[] } = {},
): BookingDetail {
  return {
    id: "b1",
    status: { code: overrides.status ?? "ready_for_delivery" },
    delivery: "delivery" in overrides ? overrides.delivery : delivery(),
    attachments: overrides.attachments ?? [],
  } as unknown as BookingDetail;
}

function deferred<T = void>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function renderPanel(props: Partial<React.ComponentProps<typeof DeliveryPanel>> = {}) {
  const handlers = {
    onSubmitDelivery: vi.fn().mockResolvedValue(undefined),
    onAcceptDelivery: vi.fn().mockResolvedValue(undefined),
    onRequestRevisionClick: vi.fn(),
  };
  render(
    <DeliveryPanel booking={booking()} canDeliver={false} canAcceptOrRevise={false} {...handlers} {...props} />,
  );
  return handlers;
}

beforeEach(() => {
  vi.resetAllMocks();
});

// --- the delivered files -------------------------------------------------

describe("DeliveryPanel — delivered files", () => {
  it("offers every delivered file for download", () => {
    renderPanel();

    expect(screen.getByRole("button", { name: "Download final.zip" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download handover.pdf" })).toBeInTheDocument();
  });

  it("asks for the file by booking, attachment and its own name", async () => {
    api.downloadAttachment.mockResolvedValue(undefined);
    renderPanel();

    await userEvent.setup().click(screen.getByRole("button", { name: "Download handover.pdf" }));

    expect(api.downloadAttachment).toHaveBeenCalledWith("b1", "f2", "handover.pdf");
  });

  it("disables that file's button while it downloads", async () => {
    const pending = deferred();
    api.downloadAttachment.mockReturnValue(pending.promise);
    renderPanel();

    await userEvent.setup().click(screen.getByRole("button", { name: "Download final.zip" }));

    expect(screen.getByRole("button", { name: "Download final.zip" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Download handover.pdf" })).toBeEnabled();
    pending.resolve();
    await waitFor(() => expect(screen.getByRole("button", { name: "Download final.zip" })).toBeEnabled());
  });

  it("shows the reason the API gave when a file cannot be fetched", async () => {
    api.downloadAttachment.mockRejectedValue(new ApiError(404, { detail: "Not found." }));
    renderPanel();

    await userEvent.setup().click(screen.getByRole("button", { name: "Download final.zip" }));

    expect(await screen.findByText("Not found.")).toBeInTheDocument();
  });

  it("falls back to a plain message for a failure that is not the API's", async () => {
    api.downloadAttachment.mockRejectedValue(new TypeError("Failed to fetch"));
    renderPanel();

    await userEvent.setup().click(screen.getByRole("button", { name: "Download final.zip" }));

    expect(await screen.findByText("Couldn't download that file. Please try again.")).toBeInTheDocument();
  });

  it("shows no download buttons for a delivery without files", () => {
    renderPanel({ booking: booking({ delivery: delivery({ files: [] }) }) });

    expect(screen.queryByRole("button", { name: /^Download / })).not.toBeInTheDocument();
  });
});

// --- what a delivery shows --------------------------------------------------

describe("DeliveryPanel — the delivery", () => {
  it("shows the notes, the live site link and the access instructions", () => {
    renderPanel();

    expect(screen.getByText("Everything is on the staging site.")).toBeInTheDocument();
    expect(screen.getByText("Log in at /wp-admin")).toBeInTheDocument();
    const link = screen.getByRole("link", { name: /shop\.example/ });
    expect(link).toHaveAttribute("href", "https://shop.example");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  });

  it("says it is awaiting review until it is accepted", () => {
    renderPanel();
    expect(screen.getByText("Awaiting review")).toBeInTheDocument();
  });

  it("says it was accepted once it is", () => {
    renderPanel({ booking: booking({ delivery: delivery({ accepted_at: "2026-01-06T00:00:00Z" }) }) });

    expect(screen.getByText("Accepted")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting review")).not.toBeInTheDocument();
  });

  it("says there is no delivery yet when there is none and none can be submitted", () => {
    renderPanel({ booking: booking({ delivery: null }) });

    expect(screen.getByText("No delivery yet")).toBeInTheDocument();
  });
});

// --- accepting and asking for a revision -----------------------------------

describe("DeliveryPanel — accepting a delivery", () => {
  it("offers Accept and Request Revision to someone who may, on a delivery not yet accepted", async () => {
    const handlers = renderPanel({ canAcceptOrRevise: true });
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: "Accept Delivery" }));
    expect(handlers.onAcceptDelivery).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Request Revision" }));
    expect(handlers.onRequestRevisionClick).toHaveBeenCalledTimes(1);
  });

  it("offers neither to someone who may not", () => {
    renderPanel({ canAcceptOrRevise: false });

    expect(screen.queryByRole("button", { name: "Accept Delivery" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Request Revision" })).not.toBeInTheDocument();
  });

  it("offers neither once the delivery has been accepted", () => {
    renderPanel({
      canAcceptOrRevise: true,
      booking: booking({ delivery: delivery({ accepted_at: "2026-01-06T00:00:00Z" }) }),
    });

    expect(screen.queryByRole("button", { name: "Accept Delivery" })).not.toBeInTheDocument();
  });

  it("shows why when accepting fails", async () => {
    const handlers = renderPanel({ canAcceptOrRevise: true });
    handlers.onAcceptDelivery.mockRejectedValue(new Error("Payment is still pending."));

    await userEvent.setup().click(screen.getByRole("button", { name: "Accept Delivery" }));

    expect(await screen.findByText("Payment is still pending.")).toBeInTheDocument();
  });
});

// --- submitting a delivery ------------------------------------------------

describe("DeliveryPanel — submitting a delivery", () => {
  it("shows the form to the developer once the work is ready or waiting on the customer", () => {
    for (const status of ["ready_for_delivery", "waiting_for_customer"]) {
      const { unmount } = render(
        <DeliveryPanel
          booking={booking({ status, delivery: null })}
          canDeliver
          canAcceptOrRevise={false}
          onSubmitDelivery={vi.fn()}
          onAcceptDelivery={vi.fn()}
          onRequestRevisionClick={vi.fn()}
        />,
      );
      expect(screen.getByRole("button", { name: "Submit Delivery" })).toBeInTheDocument();
      unmount();
    }
  });

  it("hides the form while the project is still being built", () => {
    renderPanel({ booking: booking({ status: "in_progress", delivery: null }), canDeliver: true });

    expect(screen.queryByRole("button", { name: "Submit Delivery" })).not.toBeInTheDocument();
  });

  it("hides the form from someone who may not deliver", () => {
    renderPanel({ booking: booking({ status: "ready_for_delivery", delivery: null }), canDeliver: false });

    expect(screen.queryByRole("button", { name: "Submit Delivery" })).not.toBeInTheDocument();
  });

  it("calls a further delivery a new one", () => {
    renderPanel({ canDeliver: true });

    expect(screen.getByText("Submit a new delivery")).toBeInTheDocument();
  });

  it("submits the notes, URL, instructions and the uploaded files that were ticked", async () => {
    const handlers = renderPanel({
      booking: booking({
        delivery: null,
        attachments: [file("a1", "design.zip"), file("a2", "logo.zip")],
      }),
      canDeliver: true,
    });
    const user = userEvent.setup();

    await user.type(screen.getByLabelText("Delivery notes"), "All done");
    await user.type(screen.getByLabelText("Final website URL"), "https://shop.example");
    await user.type(screen.getByLabelText("Access instructions"), "Log in at /wp-admin");
    await user.click(screen.getByRole("checkbox", { name: "logo.zip" }));
    await user.click(screen.getByRole("button", { name: "Submit Delivery" }));

    expect(handlers.onSubmitDelivery).toHaveBeenCalledWith({
      notes: "All done",
      final_url: "https://shop.example",
      access_instructions: "Log in at /wp-admin",
      attachment_ids: ["a2"],
    });
    await waitFor(() => expect(screen.getByLabelText("Delivery notes")).toHaveValue(""));
    expect(screen.getByRole("checkbox", { name: "logo.zip" })).not.toBeChecked();
  });

  it("keeps what was typed and says why when the submission fails", async () => {
    const handlers = renderPanel({ booking: booking({ delivery: null }), canDeliver: true });
    handlers.onSubmitDelivery.mockRejectedValue(new Error("Add a URL or a file."));
    const user = userEvent.setup();

    await user.type(screen.getByLabelText("Delivery notes"), "All done");
    await user.click(screen.getByRole("button", { name: "Submit Delivery" }));

    expect(await screen.findByText("Add a URL or a file.")).toBeInTheDocument();
    expect(screen.getByLabelText("Delivery notes")).toHaveValue("All done");
  });
});