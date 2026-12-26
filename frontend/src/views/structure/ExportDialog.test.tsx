/**
 * Settings → Structure → More → Export vocabulary: the format and Loom's version of each
 * term as sent, the file downloaded and the status line's sentence with what the file left
 * out, the busy state, a cancel while the call runs, a failure with Retry, and a server
 * without ontology files.
 */
import { act, cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { exportOntology, type OntologyExport } from "../../api/structure";
import { saveText } from "../../lib/download";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { ExportDialog, exportedWords } from "./ExportDialog";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  exportOntology: vi.fn(),
}));
vi.mock("../../lib/download", () => ({ saveText: vi.fn() }));

const scope = { org: "acme", namespace: "billing" };
const DOCUMENT = "format: loom-ontology/1\nscope: {org: acme, namespace: billing}\nterms: []\n";

function exported(extra: Partial<OntologyExport> = {}): OntologyExport {
  return { document: DOCUMENT, format: "yaml", terms: 40, partial: { code_refs_hidden: 0, unreadable: [] }, ...extra };
}

function show() {
  const onExported = vi.fn();
  const onClose = vi.fn();
  render(<ExportDialog scope={scope} onExported={onExported} onClose={onClose} />);
  return { onExported, onClose };
}
const exportButton = () => screen.getByRole("button", { name: "Export" });
const withMeta = () =>
  screen.getByRole("checkbox", {
    name: "Include Loom's version of each term",
  });

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ExportDialog", () => {
  it("exports YAML without Loom's version of each term at first, and says why to leave it off", async () => {
    vi.mocked(exportOntology).mockResolvedValueOnce(exported());
    const { onExported, onClose } = show();
    expect(screen.getByRole("radio", { name: "YAML" })).toBeChecked();
    expect(withMeta()).not.toBeChecked();
    expect(withMeta()).toHaveAccessibleDescription(
      "Leave this off for a file you keep in a repository: these lines change with every write to a term in Loom.",
    );
    await userEvent.click(exportButton());
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(vi.mocked(exportOntology).mock.calls).toEqual([[scope, { format: "yaml", withMeta: false }]]);
    expect(vi.mocked(saveText).mock.calls).toEqual([[DOCUMENT, "ontology.yaml"]]);
    expect(onExported).toHaveBeenCalledWith("Exported 40 terms.");
  });

  it("sends JSON with Loom's version of each term, and the status line says what the file left out", async () => {
    const partial = { code_refs_hidden: 3, unreadable: [] };
    vi.mocked(exportOntology).mockResolvedValueOnce(exported({ document: "{}\n", format: "json", partial }));
    const { onExported } = show();
    await userEvent.click(screen.getByRole("radio", { name: "JSON" }));
    await userEvent.click(withMeta());
    await userEvent.click(exportButton());
    await waitFor(() => expect(onExported).toHaveBeenCalledTimes(1));
    expect(vi.mocked(exportOntology).mock.calls).toEqual([[scope, { format: "json", withMeta: true }]]);
    expect(vi.mocked(saveText).mock.calls).toEqual([["{}\n", "ontology.json"]]);
    expect(onExported).toHaveBeenCalledWith(
      "Exported 40 terms. 3 code refs in repositories you cannot read were left out.",
    );
  });

  it("words one term, one hidden ref and the terms this server cannot read", () => {
    const one = { document: DOCUMENT, terms: 1, partial: { code_refs_hidden: 1, unreadable: ["relation_verb/owns"] } };
    expect(exportedWords(one)).toBe(
      "Exported 1 term. 1 code ref in a repository you cannot read was left out. " +
        "1 term this server cannot read was left out (relation_verb/owns).",
    );
    const two = { document: DOCUMENT, terms: 2, partial: { code_refs_hidden: 0, unreadable: ["a/x", "b/y"] } };
    expect(exportedWords(two)).toBe("Exported 2 terms. 2 terms this server cannot read were left out (a/x, b/y).");
  });

  it("says a file past the 2 MiB a plan reads applies in parts, counting UTF-8 bytes", () => {
    const partial = { code_refs_hidden: 0, unreadable: [] };
    // at the bound in bytes, one character short of it: é takes two bytes
    const at = DOCUMENT + "#".repeat(2 * 1024 * 1024 - DOCUMENT.length - 2) + "é";
    expect(exportedWords({ document: at, terms: 40, partial })).toBe("Exported 40 terms.");
    // one byte past the bound never reads as the bound
    expect(exportedWords({ document: `${at}#`, terms: 40, partial })).toBe(
      "Exported 40 terms. The file is 2.1 MiB, past the 2 MiB a plan reads: apply it in parts.",
    );
  });

  it("says it is exporting while the call runs", async () => {
    vi.mocked(exportOntology).mockReturnValueOnce(new Promise(() => {}));
    show();
    await userEvent.click(exportButton());
    expect(await screen.findByRole("status")).toHaveTextContent("Exporting the vocabulary…");
  });

  it("drops the answer of an export cancelled while it ran: no download, no status line", async () => {
    let answer: (value: OntologyExport) => void = () => {};
    vi.mocked(exportOntology).mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    const onExported = vi.fn();
    // Mounted as the Structure page mounts it: closing the dialog unmounts it.
    function Page() {
      const [open, setOpen] = useState(true);
      return open ? <ExportDialog scope={scope} onExported={onExported} onClose={() => setOpen(false)} /> : null;
    }
    render(<Page />);
    await userEvent.click(exportButton());
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    await act(async () => answer(exported()));
    expect(saveText).not.toHaveBeenCalled();
    expect(onExported).not.toHaveBeenCalled();
  });

  it("keeps a failed export in the dialog with why and Retry, which exports again", async () => {
    vi.mocked(exportOntology)
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL", message: "boom", requestId: "r-1" }))
      .mockResolvedValueOnce(exported());
    const { onExported, onClose } = show();
    await userEvent.click(exportButton());
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not export the vocabulary.");
    expect(alert).toHaveTextContent("Request id r-1.");
    expect(onClose).not.toHaveBeenCalled();
    expect(saveText).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(onExported).toHaveBeenCalledWith("Exported 40 terms."));
    expect(exportOntology).toHaveBeenCalledTimes(2);
  });

  it("says a server without ontology files has none yet, with no Retry", async () => {
    vi.mocked(exportOntology).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    const { onClose } = show();
    await userEvent.click(exportButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This server does not support ontology files yet; try again after its upgrade.",
    );
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("has no accessibility violations", async () => {
    show();
    expect(await axeViolations(screen.getByRole("dialog"))).toEqual([]);
  });
});
