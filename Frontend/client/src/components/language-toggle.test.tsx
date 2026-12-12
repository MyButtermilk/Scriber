import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it } from "vitest";
import { LANGUAGE_STORAGE_KEY, LocaleProvider } from "@/i18n";
import { LanguageToggle } from "./language-toggle";

afterEach(() => localStorage.removeItem(LANGUAGE_STORAGE_KEY));

it("lets keyboard users compare both language names and change only on activation", async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  const user = userEvent.setup();
  render(
    <LocaleProvider>
      <LanguageToggle />
    </LocaleProvider>,
  );
  const [german, english] = screen.getAllByRole("radio");
  expect(german).toHaveTextContent("Deutsch");
  expect(english).toHaveTextContent("English");
  await user.tab();
  expect(english).toHaveFocus();
  await user.keyboard("{ArrowLeft}");
  await waitFor(() => expect(german).toHaveFocus());
  expect(english).toHaveAttribute("aria-checked", "true");
  expect(document.documentElement.lang).toBe("en");
  await user.keyboard("{Enter}");
  await waitFor(() => expect(german).toHaveAttribute("aria-checked", "true"));
  expect(document.documentElement.lang).toBe("de");
  expect(german).toHaveFocus();
  expect(localStorage.getItem(LANGUAGE_STORAGE_KEY)).toBe("de");
  await user.tab();
  expect(english).not.toHaveFocus();
});

it("shows the current locale on the folded sidebar and names the destination", async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  const user = userEvent.setup();
  render(
    <LocaleProvider>
      <LanguageToggle compact />
    </LocaleProvider>,
  );
  const button = screen.getByRole("button", { name: "Switch interface to German" });
  expect(button).toHaveTextContent("EN");
  await user.click(button);
  await waitFor(() => expect(button).toHaveTextContent("DE"));
  expect(button).toHaveAccessibleName("Oberfläche auf Englisch umstellen");
  await user.keyboard(" ");
  expect(button).toHaveTextContent("EN");
  expect(button).toHaveFocus();
});
