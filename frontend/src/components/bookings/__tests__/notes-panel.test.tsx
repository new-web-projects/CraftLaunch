import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { BookingNote } from "@/types/bookings";

import { NotesPanel } from "../notes-panel";

// --- fixtures -----------------------------------------------------------

function note(id: number, content: string, extra: Partial<BookingNote> = {}): BookingNote {
  return {
    id,
    author: { id: 1, username: "cust", full_name: "Casey Customer", role: "CUSTOMER" },
    content,
    is_internal: false,
    created_at: "2026-01-02T10:00:00Z",
    ...extra,
  };
}

function deferred<T = void>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function renderPanel(props: Partial<React.ComponentProps<typeof NotesPanel>> = {}) {
  const onAddNote = vi.fn().mockResolvedValue(undefined);
  render(<NotesPanel notes={[]} onAddNote={onAddNote} {...props} />);
  return onAddNote;
}

const EVERYONE_PLACEHOLDER = "Add a note for everyone on this project…";
const ADMINS_PLACEHOLDER = "Add a note only admins can see…";

beforeEach(() => {
  vi.resetAllMocks();
});

// --- the notes ----------------------------------------------------------------

describe("NotesPanel — the notes", () => {
  it("shows each note with its author", () => {
    renderPanel({
      notes: [
        note(1, "Please use our brand blue."),
        note(2, "Will do.", { author: { id: 2, username: "dev", full_name: "", role: "DEVELOPER" } }),
      ],
    });

    expect(screen.getByText("Please use our brand blue.")).toBeInTheDocument();
    expect(screen.getByText(/Casey Customer/)).toBeInTheDocument();
    expect(screen.getByText("Will do.")).toBeInTheDocument();
    expect(screen.getByText(/dev ·/)).toBeInTheDocument();
  });

  it("marks an internal note as admins-only", () => {
    renderPanel({ notes: [note(1, "Staff view only.", { is_internal: true }), note(2, "Public note.")] });

    expect(screen.getAllByText(/Internal \(admins only\)/)).toHaveLength(1);
    expect(screen.getByText("Staff view only.").closest("div")).toHaveTextContent("Internal (admins only)");
    expect(screen.getByText("Public note.").closest("div")).not.toHaveTextContent("Internal (admins only)");
  });

  it("copes with a note whose author's account is gone", () => {
    renderPanel({ notes: [note(1, "Orphaned.", { author: null })] });

    expect(screen.getByText("Orphaned.")).toBeInTheDocument();
  });
});

// --- who may mark a note internal --------------------------------------------

describe("NotesPanel — the internal option", () => {
  it("is not offered unless the viewer is allowed to use it", () => {
    renderPanel();

    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER)).toBeInTheDocument();
  });

  it("is offered to an admin", () => {
    renderPanel({ canMarkInternal: true });

    expect(screen.getByRole("checkbox", { name: "Internal — visible to admins only" })).not.toBeChecked();
  });

  it("changes the prompt to say only admins will see the note", async () => {
    renderPanel({ canMarkInternal: true });

    await userEvent.setup().click(screen.getByRole("checkbox"));

    expect(screen.getByPlaceholderText(ADMINS_PLACEHOLDER)).toBeInTheDocument();
  });
});

// --- adding a note ------------------------------------------------------------

describe("NotesPanel — adding a note", () => {
  it("sends an ordinary note as not internal", async () => {
    const onAddNote = renderPanel();
    const user = userEvent.setup();

    await user.type(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER), "Hello team");
    await user.click(screen.getByRole("button", { name: "Add Note" }));

    expect(onAddNote).toHaveBeenCalledWith("Hello team", false);
  });

  it("sends a note an admin ticked as internal", async () => {
    const onAddNote = renderPanel({ canMarkInternal: true });
    const user = userEvent.setup();

    await user.type(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER), "Staff only");
    await user.click(screen.getByRole("checkbox"));
    await user.click(screen.getByRole("button", { name: "Add Note" }));

    expect(onAddNote).toHaveBeenCalledWith("Staff only", true);
  });

  it("sends an admin's note as not internal when the box is left unticked", async () => {
    const onAddNote = renderPanel({ canMarkInternal: true });
    const user = userEvent.setup();

    await user.type(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER), "Public from an admin");
    await user.click(screen.getByRole("button", { name: "Add Note" }));

    expect(onAddNote).toHaveBeenCalledWith("Public from an admin", false);
  });

  it("trims the note", async () => {
    const onAddNote = renderPanel();
    const user = userEvent.setup();

    await user.type(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER), "   spaced out   ");
    await user.click(screen.getByRole("button", { name: "Add Note" }));

    expect(onAddNote).toHaveBeenCalledWith("spaced out", false);
  });

  it("will not send an empty or whitespace-only note", async () => {
    const onAddNote = renderPanel();
    const user = userEvent.setup();

    expect(screen.getByRole("button", { name: "Add Note" })).toBeDisabled();
    await user.type(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER), "    ");

    expect(screen.getByRole("button", { name: "Add Note" })).toBeDisabled();
    expect(onAddNote).not.toHaveBeenCalled();
  });

  it("clears the note and the internal tick once it has been added", async () => {
    renderPanel({ canMarkInternal: true });
    const user = userEvent.setup();
    const box = screen.getByPlaceholderText(EVERYONE_PLACEHOLDER);

    await user.type(box, "Staff only");
    await user.click(screen.getByRole("checkbox"));
    await user.click(screen.getByRole("button", { name: "Add Note" }));

    await waitFor(() => expect(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER)).toHaveValue(""));
    expect(screen.getByRole("checkbox")).not.toBeChecked();
  });

  it("shows progress and blocks a second send while one is under way", async () => {
    const pending = deferred();
    const onAddNote = renderPanel();
    onAddNote.mockReturnValue(pending.promise);
    const user = userEvent.setup();

    await user.type(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER), "Slow one");
    await user.click(screen.getByRole("button", { name: "Add Note" }));

    expect(screen.getByRole("button", { name: "Adding…" })).toBeDisabled();
    pending.resolve();
    expect(await screen.findByRole("button", { name: "Add Note" })).toBeDisabled(); // box is empty again
  });

  it("keeps the note and the tick, and says why, when adding fails", async () => {
    const onAddNote = renderPanel({ canMarkInternal: true });
    onAddNote.mockRejectedValue(new Error("Only admins can mark a note as internal."));
    const user = userEvent.setup();

    await user.type(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER), "Staff only");
    await user.click(screen.getByRole("checkbox"));
    await user.click(screen.getByRole("button", { name: "Add Note" }));

    expect(await screen.findByText("Only admins can mark a note as internal.")).toBeInTheDocument();
    expect(screen.getByPlaceholderText(ADMINS_PLACEHOLDER)).toHaveValue("Staff only");
    expect(screen.getByRole("checkbox")).toBeChecked();
    expect(screen.getByRole("button", { name: "Add Note" })).toBeEnabled();
  });

  it("falls back to a plain message for a failure that has none", async () => {
    const onAddNote = renderPanel();
    onAddNote.mockRejectedValue("boom");
    const user = userEvent.setup();

    await user.type(screen.getByPlaceholderText(EVERYONE_PLACEHOLDER), "Hello");
    await user.click(screen.getByRole("button", { name: "Add Note" }));

    expect(await screen.findByText("Couldn't add that note.")).toBeInTheDocument();
  });
});