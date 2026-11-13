import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, type ApiErrorBody } from "@/types/auth";
import type { ProjectAttachment } from "@/types/bookings";

// --- module mocks -------------------------------------------------------

const api = vi.hoisted(() => ({
  uploadAttachment: vi.fn(),
  deleteAttachment: vi.fn(),
  downloadAttachment: vi.fn(),
}));
const auth = vi.hoisted(() => ({ user: null as { id: number; role: string } | null }));

vi.mock("@/lib/bookings-api", () => ({ bookingsApi: api }));
vi.mock("@/contexts/auth-context", () => ({ useAuth: () => ({ user: auth.user }) }));

import { AttachmentList } from "../attachment-list";

// --- fixtures -----------------------------------------------------------

const CUSTOMER = { id: 1, role: "CUSTOMER" };
const DEVELOPER = { id: 2, role: "DEVELOPER" };
const ADMIN = { id: 9, role: "ADMIN" };

function attachment(
  id: string,
  filename: string,
  uploader: { id: number; role: string } | null,
  size = 2048,
): ProjectAttachment {
  return {
    id,
    original_filename: filename,
    content_type: "application/pdf",
    file_category: "PDF",
    file_size: size,
    uploaded_by: uploader && {
      id: uploader.id,
      username: `user${uploader.id}`,
      full_name: `User ${uploader.id}`,
      role: uploader.role as "ADMIN" | "DEVELOPER" | "CUSTOMER",
    },
    created_at: "2026-01-01T00:00:00Z",
  };
}

/**
 * The error the API actually sends for a rule it refuses to break: DRF
 * serializes a service's ValidationError as {"detail": ["message"]}. The
 * declared ApiErrorBody types `detail` as a plain string (and the login
 * and registration pages rely on that), so the realistic wire shape is
 * built explicitly here rather than by widening a type other pages read.
 */
function refusedWithList(status: number, message: string) {
  return new ApiError(status, { detail: [message] } as unknown as ApiErrorBody);
}

function deferred<T = void>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function renderList(
  attachments: ProjectAttachment[],
  props: Partial<React.ComponentProps<typeof AttachmentList>> = {},
) {
  return render(<AttachmentList bookingId="b1" attachments={attachments} canModify {...props} />);
}

beforeEach(() => {
  vi.resetAllMocks();
  auth.user = CUSTOMER;
});

// --- what is listed -------------------------------------------------------

describe("AttachmentList — the list", () => {
  it("says so when there are no files", () => {
    renderList([]);
    expect(screen.getByText("No files uploaded yet.")).toBeInTheDocument();
  });

  it("shows each file's name, size and uploader", () => {
    renderList([
      attachment("a1", "brief.pdf", CUSTOMER, 2048),
      attachment("a2", "assets.zip", DEVELOPER, 3 * 1024 * 1024),
    ]);

    expect(screen.getByText("brief.pdf")).toBeInTheDocument();
    expect(screen.getByText("2 KB · user1")).toBeInTheDocument();
    expect(screen.getByText("assets.zip")).toBeInTheDocument();
    expect(screen.getByText("3.0 MB · user2")).toBeInTheDocument();
  });

  it("names the uploader of a file whose account has since been deleted", () => {
    renderList([attachment("a1", "old.pdf", null)]);
    expect(screen.getByText("2 KB · former user")).toBeInTheDocument();
  });

  it("offers every file for download, including to someone who may not modify the list", () => {
    renderList([attachment("a1", "brief.pdf", CUSTOMER), attachment("a2", "assets.zip", DEVELOPER)], {
      canModify: false,
    });

    expect(screen.getByRole("button", { name: "Download brief.pdf" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download assets.zip" })).toBeInTheDocument();
  });
});

// --- downloading ----------------------------------------------------------

describe("AttachmentList — downloading", () => {
  it("asks for the file by booking, attachment and its own name", async () => {
    api.downloadAttachment.mockResolvedValue(undefined);
    renderList([attachment("a1", "brief.pdf", CUSTOMER)]);

    await userEvent.setup().click(screen.getByRole("button", { name: "Download brief.pdf" }));

    expect(api.downloadAttachment).toHaveBeenCalledWith("b1", "a1", "brief.pdf");
  });

  it("disables that file's button while the download is under way", async () => {
    const pending = deferred();
    api.downloadAttachment.mockReturnValue(pending.promise);
    renderList([attachment("a1", "brief.pdf", CUSTOMER), attachment("a2", "other.pdf", CUSTOMER)]);

    await userEvent.setup().click(screen.getByRole("button", { name: "Download brief.pdf" }));

    expect(screen.getByRole("button", { name: "Download brief.pdf" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Download other.pdf" })).toBeEnabled();

    pending.resolve();
    await waitFor(() => expect(screen.getByRole("button", { name: "Download brief.pdf" })).toBeEnabled());
  });

  it("shows the reason the API gave when the file cannot be fetched", async () => {
    api.downloadAttachment.mockRejectedValue(new ApiError(404, { detail: "Not found." }));
    renderList([attachment("a1", "brief.pdf", CUSTOMER)]);

    await userEvent.setup().click(screen.getByRole("button", { name: "Download brief.pdf" }));

    expect(await screen.findByText("Not found.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download brief.pdf" })).toBeEnabled();
  });

  it("falls back to a plain message for a failure that is not the API's", async () => {
    api.downloadAttachment.mockRejectedValue(new TypeError("Failed to fetch"));
    renderList([attachment("a1", "brief.pdf", CUSTOMER)]);

    await userEvent.setup().click(screen.getByRole("button", { name: "Download brief.pdf" }));

    expect(await screen.findByText("Couldn't download that file. Please try again.")).toBeInTheDocument();
  });

  it("drops the old error when the next attempt works", async () => {
    api.downloadAttachment
      .mockRejectedValueOnce(new ApiError(404, { detail: "Not found." }))
      .mockResolvedValueOnce(undefined);
    renderList([attachment("a1", "brief.pdf", CUSTOMER)]);
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: "Download brief.pdf" }));
    expect(await screen.findByText("Not found.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Download brief.pdf" }));
    await waitFor(() => expect(screen.queryByText("Not found.")).not.toBeInTheDocument());
  });
});

// --- who is shown a Delete button -------------------------------------------

describe("AttachmentList — who is offered Delete (the API enforces the same rule)", () => {
  it("offers it on your own file and not on anyone else's", () => {
    auth.user = CUSTOMER;
    renderList([attachment("a1", "mine.pdf", CUSTOMER), attachment("a2", "theirs.pdf", DEVELOPER)]);

    expect(screen.getByRole("button", { name: "Delete mine.pdf" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete theirs.pdf" })).not.toBeInTheDocument();
  });

  it("offers it to an admin on every file, even one whose uploader is gone", () => {
    auth.user = ADMIN;
    renderList([
      attachment("a1", "customer.pdf", CUSTOMER),
      attachment("a2", "developer.pdf", DEVELOPER),
      attachment("a3", "orphan.pdf", null),
    ]);

    for (const name of ["customer.pdf", "developer.pdf", "orphan.pdf"]) {
      expect(screen.getByRole("button", { name: `Delete ${name}` })).toBeInTheDocument();
    }
  });

  it("does not offer it to anyone else on a file whose uploader is gone", () => {
    auth.user = CUSTOMER;
    renderList([attachment("a1", "orphan.pdf", null)]);

    expect(screen.queryByRole("button", { name: "Delete orphan.pdf" })).not.toBeInTheDocument();
  });

  it("never offers it for a file that is part of the delivery — not even to its uploader or an admin", () => {
    const delivered = attachment("a1", "final.zip", DEVELOPER);

    auth.user = DEVELOPER;
    const { unmount } = renderList([delivered], { lockedAttachmentIds: ["a1"] });
    expect(screen.queryByRole("button", { name: "Delete final.zip" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download final.zip" })).toBeInTheDocument();
    unmount();

    auth.user = ADMIN;
    renderList([delivered], { lockedAttachmentIds: ["a1"] });
    expect(screen.queryByRole("button", { name: "Delete final.zip" })).not.toBeInTheDocument();
  });

  it("still offers it on the other files of a project that has a delivery", () => {
    auth.user = DEVELOPER;
    renderList([attachment("a1", "final.zip", DEVELOPER), attachment("a2", "notes.txt", DEVELOPER)], {
      lockedAttachmentIds: ["a1"],
    });

    expect(screen.getByRole("button", { name: "Delete notes.txt" })).toBeInTheDocument();
  });

  it("offers neither Delete nor Upload when the project can no longer be modified", () => {
    auth.user = ADMIN;
    renderList([attachment("a1", "brief.pdf", CUSTOMER)], { canModify: false });

    expect(screen.queryByRole("button", { name: "Delete brief.pdf" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /upload file/i })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Upload a file")).not.toBeInTheDocument();
  });

  it("offers no Delete when nobody is signed in", () => {
    auth.user = null;
    renderList([attachment("a1", "brief.pdf", CUSTOMER)]);

    expect(screen.queryByRole("button", { name: "Delete brief.pdf" })).not.toBeInTheDocument();
  });
});

// --- deleting -----------------------------------------------------------------

describe("AttachmentList — deleting", () => {
  it("removes the file from the list straight away and asks the API to delete it", async () => {
    const pending = deferred();
    api.deleteAttachment.mockReturnValue(pending.promise);
    renderList([attachment("a1", "mine.pdf", CUSTOMER), attachment("a2", "keep.pdf", CUSTOMER)]);

    await userEvent.setup().click(screen.getByRole("button", { name: "Delete mine.pdf" }));

    expect(api.deleteAttachment).toHaveBeenCalledWith("b1", "a1");
    expect(screen.queryByText("mine.pdf")).not.toBeInTheDocument();
    expect(screen.getByText("keep.pdf")).toBeInTheDocument();
    pending.resolve();
  });

  it("puts the file back and says why when the API refuses", async () => {
    api.deleteAttachment.mockRejectedValue(refusedWithList(400, "This project is closed."));
    renderList([attachment("a1", "mine.pdf", CUSTOMER)]);

    await userEvent.setup().click(screen.getByRole("button", { name: "Delete mine.pdf" }));

    expect(await screen.findByText("This project is closed.")).toBeInTheDocument();
    expect(screen.getByText("mine.pdf")).toBeInTheDocument();
  });

  it("falls back to a plain message for a failure that is not the API's", async () => {
    api.deleteAttachment.mockRejectedValue(new TypeError("Failed to fetch"));
    renderList([attachment("a1", "mine.pdf", CUSTOMER)]);

    await userEvent.setup().click(screen.getByRole("button", { name: "Delete mine.pdf" }));

    expect(await screen.findByText("Couldn't delete that file.")).toBeInTheDocument();
    expect(screen.getByText("mine.pdf")).toBeInTheDocument();
  });
});

// --- uploading -----------------------------------------------------------------

describe("AttachmentList — uploading", () => {
  const pdf = () => new File(["%PDF"], "new.pdf", { type: "application/pdf" });

  it("uploads the chosen file and puts it at the top of the list", async () => {
    api.uploadAttachment.mockResolvedValue(attachment("a9", "new.pdf", CUSTOMER));
    renderList([attachment("a1", "older.pdf", CUSTOMER)]);

    await userEvent.setup().upload(screen.getByLabelText("Upload a file"), pdf());

    expect(api.uploadAttachment).toHaveBeenCalledWith("b1", expect.objectContaining({ name: "new.pdf" }));
    const names = (await screen.findAllByRole("listitem")).map((li) => within(li).getByText(/\.pdf$/).textContent);
    expect(names).toEqual(["new.pdf", "older.pdf"]);
  });

  it("shows progress and blocks a second upload while one is under way", async () => {
    const pending = deferred<ProjectAttachment>();
    api.uploadAttachment.mockReturnValue(pending.promise);
    renderList([]);

    await userEvent.setup().upload(screen.getByLabelText("Upload a file"), pdf());

    expect(screen.getByRole("button", { name: /uploading/i })).toBeDisabled();
    pending.resolve(attachment("a9", "new.pdf", CUSTOMER));
    expect(await screen.findByRole("button", { name: /upload file/i })).toBeEnabled();
  });

  it("shows the reason the API gave when it refuses the file, and adds nothing", async () => {
    api.uploadAttachment.mockRejectedValue(refusedWithList(400, "This project is closed."));
    renderList([attachment("a1", "older.pdf", CUSTOMER)]);

    await userEvent.setup().upload(screen.getByLabelText("Upload a file"), pdf());

    expect(await screen.findByText("This project is closed.")).toBeInTheDocument();
    expect(screen.queryByText("new.pdf")).not.toBeInTheDocument();
    expect(screen.getByText("older.pdf")).toBeInTheDocument();
  });

  it("falls back to a plain message for a failure that is not the API's", async () => {
    api.uploadAttachment.mockRejectedValue(new TypeError("Failed to fetch"));
    renderList([]);

    await userEvent.setup().upload(screen.getByLabelText("Upload a file"), pdf());

    expect(await screen.findByText("Upload failed. Please try again.")).toBeInTheDocument();
  });
});