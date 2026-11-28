import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/types/auth";

// --- module mocks -------------------------------------------------------

const auth = vi.hoisted(() => ({ register: vi.fn() }));

vi.mock("@/contexts/auth-context", () => ({
  useAuth: () => ({ register: auth.register }),
  ApiError,
}));

import RegisterPage from "../page";

// --- helpers ------------------------------------------------------------

// Meets every rule in the page's password schema (10+ characters, upper,
// lower, digit, special) so a submit gets past validation.
const VALID = {
  username: "newdeveloper",
  email: "dev@example.com",
  password: "Str0ng!Passw0rd",
};

const customerButton = () => screen.getByRole("radio", { name: "Customer" });
const developerButton = () => screen.getByRole("radio", { name: "Developer" });

async function fillValidForm(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText("Username"), VALID.username);
  await user.type(screen.getByLabelText("Email"), VALID.email);
  await user.type(screen.getByLabelText("Password"), VALID.password);
  await user.type(screen.getByLabelText("Confirm password"), VALID.password);
}

beforeEach(() => {
  auth.register.mockReset();
  auth.register.mockResolvedValue({ detail: "Verification email sent." });
});

// --- tests --------------------------------------------------------------

describe("RegisterPage account type", () => {
  it("offers Customer and Developer in one labelled group, with Customer selected", () => {
    render(<RegisterPage />);

    const group = screen.getByRole("radiogroup", { name: "Account type" });
    expect(group).toContainElement(customerButton());
    expect(group).toContainElement(developerButton());
    expect(customerButton()).toBeChecked();
    expect(developerButton()).not.toBeChecked();
  });

  it("selects Developer when it is clicked, and deselects Customer", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.click(developerButton());

    expect(developerButton()).toBeChecked();
    expect(customerButton()).not.toBeChecked();
  });

  it("switches back to Customer", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.click(developerButton());
    await user.click(customerButton());

    expect(customerButton()).toBeChecked();
    expect(developerButton()).not.toBeChecked();
  });

  it("keeps the chosen account type while the other fields are being filled in", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.click(developerButton());
    await fillValidForm(user);

    expect(developerButton()).toBeChecked();
    expect(customerButton()).not.toBeChecked();
  });
});

describe("RegisterPage submit", () => {
  it("sends role CUSTOMER when the account type was left alone", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await fillValidForm(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));

    await waitFor(() => expect(auth.register).toHaveBeenCalledTimes(1));
    expect(auth.register).toHaveBeenCalledWith(
      expect.objectContaining({ role: "CUSTOMER", username: VALID.username, email: VALID.email }),
    );
  });

  it("sends role DEVELOPER when Developer was chosen", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.click(developerButton());
    await fillValidForm(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));

    await waitFor(() => expect(auth.register).toHaveBeenCalledTimes(1));
    expect(auth.register).toHaveBeenCalledWith(
      expect.objectContaining({ role: "DEVELOPER", username: VALID.username, email: VALID.email }),
    );
  });

  it("shows the check-your-email screen once the account has been created", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await fillValidForm(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByText("Check your email")).toBeInTheDocument();
  });

  it("does not submit while the form is invalid", async () => {
    const user = userEvent.setup();
    render(<RegisterPage />);

    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByText("At least 3 characters")).toBeInTheDocument();
    expect(auth.register).not.toHaveBeenCalled();
  });
});
