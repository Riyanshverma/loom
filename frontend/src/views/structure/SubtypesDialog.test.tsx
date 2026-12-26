/**
 * The retire of a parent type: its title and body, Cancel focused first, each action's
 * label by the count of subtypes, and which callback each button calls.
 */
import { cleanup, render, screen } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../../test/axe";
import { SubtypesDialog } from "./SubtypesDialog";

afterEach(cleanup);

function show(children: string[], below = children.length) {
  const calls = { all: vi.fn(), detach: vi.fn(), cancel: vi.fn() };
  render(
    <SubtypesDialog
      name="service"
      children={children}
      below={below}
      busy={false}
      onRetireAll={calls.all}
      onDetach={calls.detach}
      onCancel={calls.cancel}
    />,
  );
  return calls;
}

describe("SubtypesDialog", () => {
  it("names the subtypes and offers both actions, with Cancel focused first", async () => {
    const calls = show(["checkout_service", "microservice"], 3);
    const dialog = screen.getByRole("dialog", { name: "Retire service?" });
    expect(dialog).toHaveAccessibleDescription("service is the parent type of checkout_service and microservice.");
    expect(screen.getByRole("button", { name: "Cancel" })).toHaveFocus();
    await userEvent.click(screen.getByRole("button", { name: "Retire service and its 3 subtypes" }));
    await userEvent.click(screen.getByRole("button", { name: "Make them top-level, then retire" }));
    expect(calls.all).toHaveBeenCalledTimes(1);
    expect(calls.detach).toHaveBeenCalledTimes(1);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("words one subtype, and Escape cancels", async () => {
    const calls = show(["microservice"]);
    expect(screen.getByRole("button", { name: "Retire service and its subtype" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Make it top-level, then retire" })).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    expect(calls.cancel).toHaveBeenCalled();
  });
});
