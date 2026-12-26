import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { exportOntology, type OntologyExport, type OntologyFileFormat } from "../../api/structure";
import { Alert, ChoiceGroup, type ChoiceOption } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { saveText } from "../../lib/download";
import { docsCount, docsText } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { mibUp, PLAN_LIMIT_MIB, PLAN_MAX_BYTES } from "./planLimit";

const FORMATS: ChoiceOption<OntologyFileFormat>[] = [
  { value: "yaml", label: docsText("ui.structure.export.yaml") },
  { value: "json", label: docsText("ui.structure.export.json") },
];

/** What an export wrote, for the page's status line: how many terms the file holds, what
 *  it left out, then, for a file past the UTF-8 bytes a plan reads, that it applies in
 *  parts. */
export function exportedWords({
  document,
  terms,
  partial,
}: Pick<OntologyExport, "document" | "terms" | "partial">): string {
  const said = [docsCount("ui.structure.export.done", terms)];
  if (partial.code_refs_hidden > 0) said.push(docsCount("ui.structure.export.refs_hidden", partial.code_refs_hidden));
  if (partial.unreadable.length > 0) {
    const names = partial.unreadable.join(", ");
    said.push(docsCount("ui.structure.export.unreadable", partial.unreadable.length, { names }));
  }
  const bytes = new TextEncoder().encode(document).length;
  if (bytes > PLAN_MAX_BYTES) {
    said.push(docsText("ui.structure.export.past_plan", { size: mibUp(bytes), limit: PLAN_LIMIT_MIB }));
  }
  return said.join(" ");
}

/** Export vocabulary, from the toolbar's More menu: the namespace's vocabulary as a
 *  loom-ontology/1 file (`namespace.export_ontology`), in YAML or JSON, with Loom's version
 *  of each term only when asked, since those lines change with every write in Loom. The file
 *  downloads as `ontology.yaml` or `ontology.json`, the dialog closes, the focus goes back
 *  to More (`Modal`), and `onExported` gets the status line's sentence. Cancel or Escape
 *  while the call runs drops its answer. A failed export stays in the dialog, with why and
 *  Retry; a server without the op says it has no files yet. */
export function ExportDialog({
  scope,
  onExported,
  onClose,
}: {
  scope: { org: string; namespace: string };
  onExported: (said: string) => void;
  onClose: () => void;
}) {
  const [format, setFormat] = useState<OntologyFileFormat>("yaml");
  const [withMeta, setWithMeta] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const helpId = useId();
  const mounted = useMounted();
  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      const answer = await exportOntology(scope, { format, withMeta });
      // Closed while the call ran: the user cancelled, so nothing downloads.
      if (!mounted.current) return;
      saveText(answer.document, `ontology.${format}`);
      onExported(exportedWords(answer));
      onClose();
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={docsText("ui.structure.export.title")}
      className="w-full max-w-[520px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void run();
        }}
      >
        <div className="space-y-4">
          <ChoiceGroup
            inline
            label={docsText("ui.structure.export.format")}
            value={format}
            onChange={setFormat}
            options={FORMATS}
            disabled={busy}
          />
          <div className="space-y-1">
            <Checkbox
              label={docsText("ui.structure.export.with_meta")}
              checked={withMeta}
              onCheckedChange={(c) => setWithMeta(c === true)}
              disabled={busy}
              aria-describedby={helpId}
            />
            <p id={helpId} className="m-0 text-xs text-text-muted">
              {docsText("ui.structure.export.with_meta_help")}
            </p>
          </div>
          <p role="status" className="m-0 text-sm text-text-muted">
            {busy && docsText("ui.structure.export.busy")}
          </p>
          {error !== null &&
            (isOpAbsent(error) ? (
              <Alert role="alert" state="warning" text={docsText("ui.structure.files_unsupported")} />
            ) : (
              <div className="space-y-2">
                <Alert
                  role="alert"
                  state="danger"
                  title={docsText("ui.structure.export.failed")}
                  text={errorLine(error, { read: true })}
                />
                <Button type="secondary" htmlType="button" onClick={() => void run()}>
                  {docsText("ui.structure.export.retry")}
                </Button>
              </div>
            ))}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose}>
            {docsText("ui.dialog.cancel")}
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy} loading={busy}>
            {docsText("ui.structure.export.submit")}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
