import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { arriveAt } from "../lib/place";
import { canAdministerOrgs } from "../lib/role";
import { useStore } from "../lib/state";
import { PageContainer } from "../layout/PageContainer";
import { EmptyState } from "./EmptyState";
import { PageHeader } from "./ui";

/** Keep namespace views unmounted until access is known, so they issue no reads. */
export function NamespaceNoAccess({ namespace }: { namespace: string }) {
  const identity = useStore((s) => s.identity);
  // A token of org `*` reads every org's namespaces over the API, but the page opens its own
  // space `*`, which holds no org's: the next step is the org, which no retry or grant gives.
  const orgFree = identity?.org === "*";
  const platform = useStore((s) => canAdministerOrgs(s.whoami));
  const unchecked = useStore((s) => s.myNamespaces === null) && !orgFree;
  const pending = useStore((s) => !!s.myNamespaces?.some((m) => m.namespace === namespace && m.status === "pending"));
  const setIdentity = useStore((s) => s.setIdentity);
  const setView = useStore((s) => s.setView);
  const navigate = useStore((s) => s.navigate);
  const openNamespacePicker = useStore((s) => s.openNamespacePicker);
  const current = identity?.namespace ?? "";
  // Boot asked namespace.get for the link of a token that reads past its claim (`readsOrg`),
  // which found nothing live or refused it (a restricted namespace, or a repository past an
  // org admin's reach).
  const refused = useStore((s) => s.reachRefused === namespace);
  const copy = orgFree
    ? {
        title: "This token is of org *, not of one org",
        why: `It works across orgs over the API, but the dashboard opens one org at a time. ${
          platform
            ? `Open the org that holds ${namespace} from Admin → Orgs, with Open in dashboard.`
            : `To open ${namespace}, sign in, or use a token, of the org that holds it.`
        }`,
        lead: "Until then you",
      }
    : unchecked
      ? {
          title: "Try again in a moment",
          why: "Loom could not read your memberships just now.",
          lead: "Until then you",
        }
      : pending
        ? {
            title: "Your request to join is waiting for approval",
            why: "It opens once one of its admins approves your request.",
            lead: "Until then you",
          }
        : refused
          ? {
              title: "Loom finds no namespace by this name that your role reaches",
              why: "Check the name. A restricted namespace or a repository needs a grant: ask one of its admins.",
              lead: "You",
            }
          : {
              title: "Your account cannot read this namespace",
              why: "Ask one of its admins for a grant, or join a public namespace from the namespace picker.",
              lead: "Until then you",
            };
  return (
    <PageContainer>
      <PageHeader title={unchecked ? `Couldn't check your access to ${namespace}` : `No access to ${namespace}`} />
      <EmptyState
        icon={unchecked ? "warning" : pending ? "clock" : "lock"}
        title={copy.title}
        description={current ? `${copy.why} ${copy.lead} can keep working in ${current}.` : copy.why}
        action={
          unchecked || orgFree || (identity && current)
            ? undefined
            : { label: "Find public namespaces to join", onClick: () => setView("browse") }
        }
      >
        {(unchecked || (orgFree && platform) || (identity && current)) && (
          <div className="mt-6 flex flex-wrap justify-center gap-2">
            {unchecked && (
              <Button type="primary" htmlType="button" onClick={() => window.location.reload()}>
                Retry
              </Button>
            )}
            {orgFree && platform && (
              <Button type="primary" htmlType="button" onClick={() => navigate("admin:orgs")}>
                Open Orgs
              </Button>
            )}
            {identity && current && (
              <Button
                type={unchecked || (orgFree && platform) ? "secondary" : "primary"}
                htmlType="button"
                aria-label={`Continue in ${current}`}
                onClick={() => {
                  setIdentity(identity);
                  arriveAt();
                }}
              >
                Continue
              </Button>
            )}
          </div>
        )}
      </EmptyState>
      <p className="text-center text-sm text-text-muted">
        Or pick another namespace from the{" "}
        <Link component="button" type="button" onClick={() => openNamespacePicker(true)}>
          namespace picker
        </Link>{" "}
        in the header.
      </p>
    </PageContainer>
  );
}
