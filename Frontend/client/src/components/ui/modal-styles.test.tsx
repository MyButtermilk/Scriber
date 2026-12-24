import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { AlertDialog, AlertDialogContent, AlertDialogDescription, AlertDialogTitle } from "./alert-dialog";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "./dialog";
import { Sheet, SheetContent, SheetTitle } from "./sheet";

vi.mock("@/i18n", () => ({ useI18n: () => ({ t: (key: string) => key }) }));

const page = (sheet: boolean, dialog: boolean, alert: boolean) => (
  <>
    <Sheet open={sheet}>
      <SheetContent>
        <SheetTitle>Sheet</SheetTitle>
      </SheetContent>
    </Sheet>
    <Dialog open={dialog}>
      <DialogContent>
        <DialogTitle>Dialog</DialogTitle>
        <DialogDescription>Text</DialogDescription>
      </DialogContent>
    </Dialog>
    <AlertDialog open={alert}>
      <AlertDialogContent>
        <AlertDialogTitle>Alert</AlertDialogTitle>
        <AlertDialogDescription>Text</AlertDialogDescription>
      </AlertDialogContent>
    </AlertDialog>
  </>
);

it("marks the page as covered until the last stacked modal has closed", () => {
  const { rerender } = render(page(true, true, false));
  expect(screen.getByText("Dialog")).toBeInTheDocument();
  expect(document.body).toHaveAttribute("data-modal-open");
  rerender(page(false, true, true));
  expect(document.body).toHaveAttribute("data-modal-open");
  rerender(page(false, false, true));
  expect(document.body).toHaveAttribute("data-modal-open");
  rerender(page(false, false, false));
  expect(document.body).not.toHaveAttribute("data-modal-open");
});
