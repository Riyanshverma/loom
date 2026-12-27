---
description: Inspect agent memories and runs, review conflicting facts, and manage access from the dashboard served by your Loom instance.
seo:
  title: Self-hosted agent memory dashboard
---

# The dashboard

The dashboard is a React single-page app the Loom server serves at its root URL. It calls the same operations agents call,
with the signed-in person's token, so it shows what that person may read and nothing more. It is where people decide
what Loom leaves to them: conflicts, proposals, triaged tasks, grant requests and policy modes.

![The Memories view of the dashboard](../images/dashboard-memories.png)

## Serving it

The server serves the built bundle from `frontend/dist/`. Without a build, every dashboard
page answers **503** with `Dashboard not built. Run npm --prefix frontend run build or
use the published Docker image.`

The server origin is the dashboard: open `http://localhost:7777/`, and a page's URL is
the origin plus its path (`<server>/settings`). The API (`/v1/*`), MCP (`/mcp`), OAuth
(`/oauth/*`, `/.well-known/*`) and the bundle's own files (`/assets/*`) keep their paths;
no page uses them.

| How you run Loom                | What to do                                                                                     |
| ------------------------------- | ---------------------------------------------------------------------------------------------- |
| The published Docker image      | Nothing: the image's frontend stage runs `npm ci` and `npm run build`.                         |
| From a checkout (`make server`) | `make frontend-build` (or `npm --prefix frontend run build`) once, and after frontend changes. |
| Working on the frontend         | `make frontend-dev`: a Vite dev server on `:5173` that proxies `/v1` and `/mcp` to `:7777`.    |

`LOOM_DASHBOARD_REDIRECT_URL`, when set on a deployment that requires auth, makes a dashboard page load
redirect (302) to another entry point instead, for a Loom that sits behind an
aggregating front end. `/me`, where a sign-in lands with its token in the URL
fragment, is the exception: it always serves the page, so the token never
follows the redirect to another origin.

## Signing in

Sign-in depends on the deployment's identity mode:

| Deployment                                                                    | What the person sees                                                                                                                                                                                                                                                                                                                                                                   |
| ----------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Auth off (`LOOM_AUTH_REQUIRED=false` or `LOOM_IDENTITY_PROVIDER=single-user`) | No sign-in and no **Sign out**; boot forgets a token a past sign-in left here, without ending its session. The page acts as the single user (`you`, in `LOOM_SELF_SIGNUP_ORG`), and the picker lists that user's namespaces. On a `single-user` server a call without a token takes the same org, and the same subject where only this machine reaches the server. A laptop mode only. |
| Auth on, password accounts                                                    | **Sign in** with an email or namespace and a password; the server mints the token and the page stores it without showing it.                                                                                                                                                                                                                                                           |
| Auth on, `LOOM_SELF_SIGNUP=open`                                              | A **Sign up** tab creates an account on a fresh namespace.                                                                                                                                                                                                                                                                                                                             |
| Auth on, `LOOM_OAUTH_LOGIN_PROVIDER=oidc`                                     | One **Sign in with SSO** button to the identity provider ([single sign-on](../operations/sso.md)); no password or sign-up form.                                                                                                                                                                                                                                                        |
| A token minted with `loom mint-token`                                         | Open `<server>/me#token=<jwt>`, the sign-in landing page, which never redirects. The page scrubs the token from the URL and asks to confirm the account it names, unless it names the account already signed in. A `?token=` query is ignored and removed.                                                                                                                             |
| Behind a reverse proxy that adds `Authorization`                              | The page sends no token of its own; the proxy's header authenticates every call.                                                                                                                                                                                                                                                                                                       |

A `#token=` link signs this browser in as whoever the token names, so the page stores one
without asking only when it answers the SSO sign-in this tab started from the sign-in screen
within the last ten minutes, or when it names the same subject and org as the token already
held. The sign-in screen sends a nonce it keeps in the tab to `/oauth/sso?n=<nonce>`, and
the server hands it back as `/me?n=<nonce>#token=<jwt>`; a token without that nonce, such as
one from an SSO sign-in started by typing `/oauth/sso`, is not the tab's own. Any other
link's token is first asked about with whoami: one the server refuses is dropped without
asking, and one it accepts waits on a screen that names the account the server says it signs
in as, and the account the browser is signed in as: **Sign in as …** stores it, and
**Cancel** drops it and keeps the session the browser had. Until then the token is held only
in the page's memory. A same-account token is stored only once the server accepts it, so a
refused one leaves the held token as it was. `/me?sign_in=sso` opens a sign-in screen that
starts SSO by itself with a nonce of that tab's own when a Loom page sent the browser there
(the server reads the load's `Sec-Fetch-Site`, or its `Referer` from a browser that sends
none); from another site, or typed, it shows the **Sign in with SSO** button. **Sign in in a
new tab** on the session-ended card opens it, and so does **Start again** when the server
could not finish an SSO sign-in. A `#token=` link behind a proxy that adds `Authorization`,
or with auth off, is dropped without asking.

`loom init --agent NAME` signs an agent up on its own and prints a claim code a person enters
once at `/oauth/agent-claim`, with a password of their own, to claim the namespace; they then
sign in here with the namespace name and that password. The token sits in the browser's local
storage; a stored token the server refuses (expired or revoked) ends the session on the next
call, from any page, and so does another tab dropping the token; a sign-out in another tab
reloads this one to the sign-in screen instead. Mid-session a card among the toasts says so,
over any open dialog (a pointer reaches it at once; a keyboard user closes the dialog to reach
it), and the page stays as it is. **Sign in in a new tab** signs in there, and this tab uses
the new token: a token another tab stores for someone else reloads the page as soon as the tab
hears of it, and no call of this page goes out under it; for the same person, the card goes
away once the server accepts the token. **Reload** signs in in this tab instead. While the page
loads, a refused token shows the sign-in screen saying the session ended. When that token was a
sign-in session's, with SSO on, the screen starts the sign-in again by itself (once in five
minutes per tab), so a person still signed in at the identity provider returns to the page they
were on. A minted token, and a refused `#token=` link, wait for a click instead, since either
may be the way in while the identity provider is down. **Sign out** forgets the token here, and
ends the server-side session of a sign-in session's token (the dashboard's SSO token, or a
`loom login` access token opened with `#token=`). A minted token opened with `#token=` is only
forgotten here: it may be the one a CLI or CI job uses.

## The pages

The left rail groups pages into Context (Memories, Review queue, Documents, Skills, Profile), Agent activity
(Conversations, Runs, Tasks, Flow), and Sources (Repositories). Documentation and Settings
sit below the rail. On a phone, Memories, Documents, and Runs are in the bottom bar, and
**More** opens the other pages in the same groups. The header selects the namespace.
The account menu names the organization, and the admin role the token carries: **Org admin**
or **Platform admin**. Every page has a shareable URL.

| Page                         | URL                   | What it is for                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ---------------------------- | --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Profile**                  | `/profile`            | The always-loaded context every AI client receives (`profile.*`), which clients read it and how (`profile.activity`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **Memories**                 | `/memories`           | Browse and search the namespace's memories, open its [guide](namespaces-and-sharing.md#a-namespaces-guide) from the header, with its history (who changed it, when and why); open one to see its versions, provenance and verification, add or edit, share it from its **More** menu (**Share with every agent here** keeps it in the namespace, **Propose to namespace…** offers it to another for review and **Copy live to namespace…** writes a live copy there now, with no review: [share across namespaces](namespaces-and-sharing.md#share-across-namespaces)), bring an earlier version back (**Restore this version** under its **History** shows that version's text and writes it as a new version over the one shown; a redacted version offers none, and the guide's history has **Restore** beside each earlier revision: [bringing an earlier version back](memory/history-and-provenance.md#bringing-an-earlier-version-back)), and restore one an expiry or a retirement removed, for 14 days, under **Recently deleted**; one whose text is refused is not restored: a row whose whole text was refused says so, with **Restore** unavailable, and a row the list did not mark, such as one with a long value or one that holds refused text inside other text, says the days left "unless its text is refused" and says the text is refused once its **Restore** is refused. Under **History**, **As recorded at** and **About the date** with **Show** read what the memory held then, in place of the version list, with what the answer covers ([past-time reads](memory/past-time-reads.md)); the two times stay in the address, and **Today** returns to the version list. **Show** under a memory's **History** also switches the list behind it to that time, and **Today** switches it back. **Another time** above the list (on a page narrower than 960 px, a phone's or one beside the Ask AI dock, in the row the **Filters** button opens, with the status and agent filters) takes the same two times and lists what the namespace held then, in key order, a page at a time with **Load more**: each row says when its version was recorded and whether the key changed or was deleted since, a redacted or withheld row shows no text and says which, the list does not refresh itself, and search, the status filter and recently deleted are off until **Today**. Its **Insights** button opens the [Ask AI panel](#ask-ai) on its starters, which read the namespace as a whole. **Expire by filter** in the header (not on a phone) sets an expiry, and under **At expiry** what the expiry does, on the memories of one agent that a tag, a type, a key prefix or a creation date selects: **Preview** lists them with the pinned, verified and file-rule ones marked, pinned and verified memories are left out unless their boxes are unticked, and the write is offered only for the request that was previewed. It is for someone who can write in the namespace and stays in view, unavailable with the reason, for anyone else ([bulk expire](memory/retention-and-erasure.md#writer-set-expiry)). Ticking memories puts **Pin**, **Change…**, **Expire…** and **Delete…** in the toolbar for someone who can write in the namespace. **Change…**, **Expire…** and **Delete…** open a review that takes a reason, for a change what it sets (the paragraph on **Change…** under this table) and, for an expiry, how long until the memories expire and, under **At expiry**, what the expiry does: **Preview** reads exactly the ticked memories, each under its own writer, and lists them with the pinned, verified and file-rule ones marked and what the write would do to each. A memory written since the page listed it is refused there, to be read and ticked again. The write changes only the memories the preview answered, each at the version it showed, and says what happened to each; one written since is refused and listed under **Changed since the preview**, where **Preview again** reviews the memories that were not changed. A review takes memories of at most ten writers, and a preview older than ten minutes is made again before it is applied. A deleted memory is not restored, and no later one of its user in the namespace that contains its text is saved, so a wrong value is edited instead ([delete is not erase](memory/retention-and-erasure.md#delete-is-not-erase)). A search hit opens in the namespace it was read in; a passage hit, a piece of a conversation with no memory of its own, is a preview that opens nothing and says so. For someone who can write there, an empty namespace, when the account reaches only its personal one (with auth off, any empty namespace), shows **Getting started** above the list, and it comes back on later visits, as one line with **Continue** once the namespace holds memories, until it is hidden or every step is done: connect an agent (the token form opens in place; the step ticks at the token's first call or an agent's first memory here), the first memory, and, for whoever can set them, the models while none is set (the list says all set only once they are; after both steps are done, **Settings** › **Models & keys** sets them). Each step ticks from what Loom holds; **Hide** keeps it hidden for that account and namespace in this browser.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **Clean up**                 | `/clean-up`           | A tab of Memories: the memories to consider removing, in three groups with why each is listed (`memory.clean_up`). A writer expires the selected ones, which can be restored for 14 days, or lowers their confidence (`memory.apply`). See [Clean up](#clean-up).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| **Recall** (tab of Memories) | `/recall`             | "Why did this rank here": the rows the Memories list shows for a query with no filters set, in its order (keyword matches newest first, then `memory.search` hits with their ranking terms), and read past searches with every key and score they returned (`memory.search_trace_log`). Your own [private notes](namespaces-and-sharing.md#private-notes) about the namespace are among the rows, each marked **Private**, and one opens where it is kept, in your own namespace; a search that abstained holds back the namespace's rows, not your notes. With a time chosen (`?known_as_of=`, `?as_of=`) the search reads what the namespace held then: each hit shows when its version was recorded, what happened to its key since and whether its similarity came from its text's stored vector (by meaning) or was not measured (by words), and neither the keyword list nor a private note is shown. The scope picker beside the query chooses what the search reads: **This namespace** (the default, the request the Memories list sends) or **This and the ones you took up**, which sends `namespace_scope: "taken_up"` and shows, below the scores, the hits of the namespaces you took up: under each namespace, each hit with its key, value, author and similarity, then the namespaces the search did not read and any part of the answer that is missing. A key of another namespace is text: switch to that namespace to open it. The second value is unavailable, with the line "You have taken up no other namespace", when your namespace list shows none taken up, and with "A search at another time reads this namespace alone" while a time is chosen. A server that refuses the value returns the picker to **This namespace**, searches again without it and says "This server does not take that scope" with the server's message and the request id. A search that abstained or found nothing offers **Report missing knowledge…**, unless your private notes are its only rows; it files a report that names the search ([knowledge reports](knowledge.md#knowledge-reports)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| **Copy rules**               | `/copy-rules`         | A tab of Memories: the namespace's [copy rules](namespaces-and-sharing.md#copy-rules), its saved criteria for proposing memories to it for review from another namespace, each with what it selects, its owner, its revision and its schedule. A rule's owner adds, revises, enables, pauses, schedules, runs and deletes it; a writer previews what a run would propose, and the page lists what each rule's last run did and the past previews and runs. See [Copy rules](#copy-rules).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| **Review queue**             | `/admin/review_queue` | Use **Find a queue by task** to open the right list. **To decide** shows pending work. **Browse** includes **Owners & review dates**, **Auto-resolved**, **Schema checks** and **Curator**. Open **Conflicts** for exceptions and **Reports** for corrections. See [the Review queue](#the-review-queue) and [conflicts and refusal](memory/conflicts-and-refusal.md).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| **Documents**                | `/documents`          | Knowledge documents in the namespace, **My files** and the collections: add, preview, edit, move and delete them, and find a passage in them ([Documents](#documents)). See [knowledge](knowledge.md).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| **Checks** (in Documents)    | `/documents?checks=1` | The document check of the namespace shown, opened by the Documents page's **Checks** button (`knowledge.inspect`): broken and unusable anchors, broken links to Loom documents and sources that are gone under Links and anchors, the repositories whose marks were mostly confirmed under Repositories, and near-duplicate sections and documents or sections over their size budget under Content. Each finding lists its places, each opening its document, and **Load more** pages the rest (`finding` with `sample_cursor`). A rule that did not run reads `Not checked:` with its reason, never as clean, and shared boilerplate is dimmed and not counted. **Leave out of content checks**, on each place of a content finding and in a document's preview, keeps that document out of the content checks (`knowledge.update_metadata` with `check: false`; a writer). A repository's card has **Check documents**, which runs the check of its trunk code namespace when pressed, never on its own, and opens it here. See [the document check](living-documents.md#the-document-check).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| **Skills**                   | `/skills`             | The skills the server and your namespaces hold (`skill.list`), each on its own page with its text and files (`skill.get`), a check of a folder against the package rules (`skill.check`), a draft saved from the editor or a folder (`skill.save`), a fork to another namespace (`skill.fork`), a delete (`skill.delete`), and an administrator's review of a draft: publish, send back or archive (`skill.decide`), and which revisions of a skill were fetched (`skill.usage`). See [Skills](#skills).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| **Conversations**            | `/conversations`      | Stored conversation threads, replayed turn by turn (a writer renames a thread; **Delete my session** deletes one for good, for its writer or an admin), searched from one box by words and meaning, with a phrase in quotes matched exactly, or only your own sessions, each hit opening the turns around it (`?ref=`), and the saved session briefs, which a writer forgets. See [conversations and sessions](conversations-and-sessions.md).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| **Runs**                     | `/runs`               | Two tabs. **Active**, the page's first, is the board of your runs and other people's in the namespaces you read, with their state, overlaps and open questions, and **Compare** for 2 to 4 of them ([on the dashboard](runs.md#on-the-dashboard)); the sidebar's Runs entry counts your runs that need you. **History** (`?runs_tab=history`) is the run ledger of the selected namespace, filtered by status and by grade: goal, how it ended (**Ended** for a run its client closed as completed, a green **Completed** once it is graded pass, **Idle-closed** or **Session ended** for a close Loom made), its grade, and what it used and wrote ([History](runs.md#a-link-to-a-run)). The replay tells the run's story first: the request, the final response, whether it held up, which a writer grades on a closed run, the memories it used and wrote, those that misled it or that it likely used, and what it observed and cost; then its summary, checks and requirements, commits and PRs, intents, decisions and questions, with the empty ones named in one line, what it read, counted: the revision of each item and what the agent reported as used, and its recall history. The address carries the open run (`?run=<id>`, with `run_namespace` for a run of another namespace), so a link, a reload and Back reopen it ([a link to a run](runs.md#a-link-to-a-run)), and a run with a session links to that session's timeline. The address also carries a request, to show what it served (`?request=<id>`), a served item, to list the runs that were served it (`?served_key=<key>`, with `served_kind` for a document or a skill), and an agent, to list its runs (`?agent=<name>`); each opens History. The run detail opens over either tab. A pull request number in the run detail or on a board row opens that pull request's review brief over the page (`?pr=<n>&pr_repo=<owner/name>`), the drawer the Repositories page opens. See [runs](runs.md).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| **Tasks**                    | `/tasks`              | The task inbox board. Tiles count what needs a person (triage, blocked on a person, failed, leases about to end); rows group as Triage, To do, In progress, Waiting, Closed, as a list or a board, with Accept / Won't do inline, and the inbox list counts each inbox's open tasks by those groups, leaving out the questions for another person (an inbox that holds only those reads "nothing for you"); the panel's buttons or a drag onto another group move a task. A [weekly reminder](../architecture/stewardship.md#reminders) shows the counts of the moment it was posted, the accounts that should act and a link to the **Owners & review dates** tab, and offers two moves, Dismiss and Cancel. When the namespace had sources with withheld copies it says how many and when the first deletion is due, with a link to the Documents page's Sources section of that namespace. A fifth tile counts the questions agents asked the person across the namespaces they read and opens the inbox of the oldest; a question's panel shows its options, precedents and asking run, and answers or dismisses it ([answering on the Tasks page](tasks-and-decisions.md#answering-on-the-tasks-page)). A task's `http(s)` origin is a link. See [tasks and decisions](tasks-and-decisions.md).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **Flow**                     | `/flow`               | Where memories flow — writes and recalls, cross-namespace reach, producer and consumer agents, memberships. Each memory namespace says whether it is in your sessions, with **Take it up** when it is not, the page's one action, and how many memories it served to agents in seven days, context packs included (**served: not recorded** when that read failed); collections and repositories are listed apart from the namespaces. The Tool activity table's **Pack size** column is the median size, in tokens, of the context packs an agent received in a namespace in seven days, and **Taken up** the largest size of the two pack sections served from taken-up namespaces (`other_namespaces` and `taken_up_memories`); either reads **not recorded** when no pack of that agent and namespace recorded a size. It reads the namespaces you hold a grant on, for every role; the Tool activity table lists the namespace picked in the header.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| **Repositories**             | `/repositories`       | Indexed code repositories, each with Health, Explore, PR packs, Catch up, Access and Agent use tabs, the open one in `?tab=` (the Health tab: each language's coverage [tier](code-index/overview.md#language-support), the languages searched only as text and the command that re-reads one not re-read yet; [the Agent use tab](code-index/agent-use.md#the-agent-use-tab): how coding agents used the index; [the Catch up tab](code-index/history-and-prs.md#catch-up-on-an-area): the pull requests merged into a folder, file or symbol since the viewer's last catch-up there, a date or a commit, oldest first by module, the area and the start in `?scope=` and `?since=`, and **Mark as caught up**); a pull request's review brief at `?pr=`, opened from a Catch up row, **Open review brief** on a PR packs row or **Go to PR** in the repository's header: whether it merged, the runs linked to it, and its changed symbols in [reading order](code-index/history-and-prs.md#reading-order), each with **Why** ([why a line exists](code-index/history-and-prs.md#why-a-line-exists)); [a session's timeline](code-index/agent-use.md#a-sessions-timeline) of code, memories and cost at `/repositories?session=<id>`, opened from the Agent use tab, a run or a session's id in Usage; a PR's change diagram and a symbol's calls diagram to copy as Mermaid ([draw a diagram of a change](../guides/diagram-a-change.md)); the org's repository groups, which their maintainers create and edit, with Request access on a member you cannot read ([repository groups](code-index/repositories.md#repository-groups)); and the org's trackers; a branch's admin re-indexes it after one of its commits. An opened repository lists its documents and their sources, each with its last sync; a source's name opens its settings, who reads its copies, its sync state and the documents it wrote (`knowledge.source.inspect`), and a caller with the role the [sources table](knowledge.md#document-sources) names adds, checks, edits, syncs, rotates and retires a source there. Under the documents, **Markdown files as documents** shows whether the repository's Markdown files are documents too, how many and at which commit; its maintainer turns that on or off and sets the paths, the link template and the anchor options there ([Markdown files as documents](code-index/repositories.md#on-the-repositorys-card)), and its **Documents** panel lists the files with their possibly stale sections, grouped by commit, by a decision they rest on and by source ([living documents in the dashboard](living-documents.md#repositories)). An opened repository's **Audience grants** row lists its trunk's audience grants to every reader, each group and **Public: readable outside the org** marked **Set here** or **Configuration**; whoever the gate admits on the trunk adds and removes groups there, and a maintainer who is also an org admin, or a platform admin, makes the repository readable outside the org after a dry run of what it opens ([audience grants](code-index/repositories.md#audience-grants)). An opened repository's **Settings**, for the maintainers of its trunk, hold **Decisions and pull requests**: the **Decisions blocks in PR descriptions** and **Read decisions from merged PR descriptions** switches, each saved when it is flipped, with what it changes under it, the second after a confirmation that repeats that sentence and says why read-back cannot take effect yet, with those reasons under it while it is on, and, while the trunk holds undecided decisions read back from merged PRs, how many with **Review**, which lists them on the trunk's Memories page ([decisions in pull requests](tasks-and-decisions.md#decisions-in-pull-requests)). Here and in the Documents page's **Sources**, a source's details and **Add a source** word who reads its copies from the rule the server states, and Add stays off until a check's answer states one ([who reads a source's copies](knowledge.md#who-reads-a-sources-copies)). On the Explore tab each result has **Docs covering this file**, and an opened symbol **Docs covering** its name: the document sections that cover it, nearest first (`knowledge.covering`, asked as the namespace picked at the top), each with the anchor that ties it to the code, its mark's class and note, and why coding sessions' file hook does not offer it when it does not; a section opens its document on the Documents page, and a repository's own file at its code host ([`loom docs covering`](living-documents.md#from-a-terminal-loom-docs-covering)). When no section covers a file, the panel offers **Draft a document** for the file's directory and, for a file deeper in a module, for the whole module, each with its file count (`code.draft_targets`): a maintainer of the repository drafts it into the trunk and lands on the draft's review on the Documents page, or reads why nothing was written (the document is up to date with the index; a person rejected the same draft, with **Draft it anyway**; or people edited the published text, with **Redraft anyway** after a confirmation); a draft already waiting shows **Review** instead. Anyone else sees the buttons off, with who can grant the role and the `loom docs from-code` command that drafts it into a namespace they write ([documents drafted from code](living-documents.md#documents-drafted-from-code)). An opened symbol lists its **Callers** and **Callees**; under the callers, **Can be called indirectly** says which table, event or list holds the function ([registrations](code-index/operations.md#structure-and-change)), so one without a direct call does not read as unused, and a list whose read failed says it could not be read. See [code index](code-index/overview.md) and [tracker](tracker/overview.md). |
| **Settings**                 | `/settings`           | **Tokens** (one form for every token: what it reads, where it saves, its expiry; the setup for each MCP client or a script; the list, with what each token reads); **Memory** (`?tab=memory`: patterns never to save, each added as text to find or as a regular expression, with a sweep of the memories it already matches, seeding memory from a document, and the webhooks that receive its memory changes and their deliveries); **Structure** (`?tab=structure`, on a memory namespace: the record schemas, each one's records, as they stand or as they were at a chosen time, when the table adds a **Recorded** column with when each record's version was recorded and "no stated date" beside it on a record whose period is counted from its first write, and disagreements with the record each disagreement superseded, the profile schema, the team vocabulary (every term of every kind: accepted and pending by default, possibly stale and retired and rejected under their own filters, which the address keeps; **Find a term** matches a name or an alias; each row shows the term's description, usage notes, aliases, last confirmation and code refs in full, each ref with its state, a possibly stale term's row shows **What changed** in its code with **Still accurate**, which confirms it, and a relation's row also shows seed or namespace, its inverse and when the namespace last changed it; one dialog adds or edits a term of any kind, where a save sends the description, cardinality and status, the stored ones unless changed, and only the other fields changed, a changed field of a seed relation makes the namespace's copy, and a namespace copy of a seed relation can follow the seed again; the dialog shows the line an agent reads for the term as the form leaves it, with why agents would not be told it, a delivered term's row says **Delivered to agents**, the heading says when delivery is off or terms are past the delivery limit, and **Try a prompt** under the list shows what agents would be told for a prompt and then for a file, which is the way to see what a coding-agent plugin delivers, since Loom does not record what a plugin delivered on a person's machine; a decision relation's row is Loom's, with no edit and no status change, and when the namespace's own relation of its name is shadowed the row says so and its menu retires that relation once confirmed, a namespace relation named as one of their inverses says that links no longer use it, and one that lists one of their spellings as its inverse or an alias says which spelling it lost: [team vocabulary in the dashboard](team-vocabulary.md#in-the-dashboard), [relation registry](../architecture/links.md#relation-registry)), the entity identity panel (names, decisions, automatic joins and the upgrade's separations: [correcting identity](entity-graph.md#correcting-identity)) and the categories; an admin registers and approves schemas, sets or clears the profile schema, adds, edits, accepts, rejects, retires, restores and confirms terms, and records identity decisions, a writer adds categories); and **Models & keys** for a platform admin, which also lists the jobs their model settings keep from running, each with its fix.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

Open **Namespaces in your org**
(`/spaces`, the namespaces you manage and the org's public namespaces, with each one's
[guide](namespaces-and-sharing.md#a-namespaces-guide) summary, and the guide itself for
a namespace you belong to) from the namespace picker. For an org admin, the namespaces it
manages are every memory namespace of its org but a restricted one, which it reads only
through a grant (`namespace.list`, up to 2,000; a line says when the org holds more), and it
manages a public one from its row rather than joining it. A row a first write registered with no owner says **No
owner**. The owner a first write named finds that namespace under **Namespaces you manage**, with **Settings**, until
someone else joins ([registering a namespace](namespaces-and-sharing.md#registering-a-namespace)).
A public namespace you belong to says the role you hold there (**You: viewer**). A row's **Join** asks which role to
join at: viewer, picked when you hold no role there, is granted at once where the
namespace's rule resolves to `open`; a writer or admin request, and any request where the
rule is `approval`, waits for an admin. Open **Graph** (`/graph`) from
an entity to see its connections; the Inspector's Identity section shows which stored
names are that entity, and `/graph?seed=<name>&panel=identity` opens it. See
[entity graph](entity-graph.md) and [correcting identity](entity-graph.md#correcting-identity).

Under the Graph's header, **Follow one relation** follows a relation the namespace marks
transitive from the walked seed, through the facts recorded in memories, not code imports.
Pick the relation and the direction, **What {seed} reaches** or **What reaches {seed}**,
then **Follow**: the closure replaces the walk in the picture and the outline, as a tree
by hop. Each outline row names its chain (`via: a -r-> b -r-> c`), hovering a node in the
picture names it too and hovering an edge names its relation, and the Inspector lists the
selected node's chain of facts in order.
A line says what was reached ("checkout reaches 5 entities by depends_on, from facts
recorded in memories."). A closure past the Graph's 200 nodes stops there and names the
`loom ontology closure … --max-nodes N` command that reads more, up to 5000. With no
relation marked transitive, the control says so and links to Structure, where an admin
opens a relation from its name and ticks **Transitive** under Graph rules
([team vocabulary](team-vocabulary.md#in-the-dashboard)). **Back to the walk** restores the walk, its selection and the focus
([following one transitive relation](entity-graph.md#following-one-transitive-relation)).

The Graph's **Entity type** facet starts closed. Opening it lists the namespace's accepted entity types, each
subtype after its parent type, with about how many entities each holds. Pick up to 8 types and the walk goes only
through entities of those types or their subtypes, the seed excepted, and each node's label names its type
("checkout (microservice)"). With one type picked, **Expand** keeps the neighbours of that type too; with more, and
in path mode, every type shows, and a line under the chips says which. In the Inspector, a node's **Other end's type**
keeps the facts whose other end has the chosen type or a subtype. A server that does not apply type filters yet shows
"Not applied by this server: entity type. Try again after the upgrade." in place of the walk or the list
([entity-type filters](entity-graph.md#entity-type-filters)).

**Memories** lists and counts memories across the users and sessions your token can
read. If its [read scope](../concepts/identities-and-namespaces.md#read-scope-inside-a-namespace)
requires a user or session it does not name, enter the requested **User id** or
**Session id** and choose **Show memories**. Use the session id the agent saved the
memory under.

In a memory's drawer, an **Edit** or the **Restore** of a superseded memory that a
required regression suite refuses is shown as a notice in place: under the text field of
the edit, or under the Status row of the restore. The editor stays open with the text as
typed, and a superseded memory keeps showing the text its restore would write. The
notice names the held key, the suite and its revision, the state of the suite's checks
for that text, and the **Content hash** results are recorded under, with **Copy hash**.
For a memory in the namespace the page shows, an administrator of that namespace reads
there to record passing results for the hash from a runner
(`knowledge.suites.submit_results`) and gets a link to the suite's page and one to
[how a runner records results](regression-suites.md#record-results-from-a-runner);
anyone else, and anyone reading a memory from another namespace, reads that an
administrator records them. A token narrowed below the namespace is shown no state, and a refusal that serves
no hash shows the server's sentence, which names the read that answers the hash. Where
the refusal served a hash, the administrator who gets the link also has **Show the
cases** under the notice. Nothing is read until it is pressed, and closing it and
opening it again reads again. It shows the suite's state for the held hash and its
cases as a proposal's review draws them, with "No results are recorded for this hash
yet." when none is. A read that fails says "The results could not be read." with the
reason and **Retry**, and a server a release behind says that it cannot show the cases
yet. The notice stays until the edit closes, a later attempt succeeds or fails for
another reason, or the drawer moves to another memory. See
[requiring passing results](regression-suites.md#require-passing-results).

On the Documents page, **Add document** with pasted text that a required regression suite
refuses keeps the form open with the title, the address and the text as typed, and shows
the same notice above its buttons, with the document's address in place of a key. An
administrator of the place the document goes to, when that place is the page's namespace
or a shared collection, reads there to record passing results for the hash from a
runner, under the document's address (`knowledge.suites.submit_results` with
`source_uri`), and gets the link to the suite's page, which for a collection opens that
collection's suites, and **Show the cases** as under a memory's notice; anyone else
reads that an administrator records them. The notice stays while the person types. Each
**Add** starts without it, so a second refusal is announced again, and it is never drawn
beside an error line: a link refused before sending or an error from another tab shows
alone.

A file is read by a job, so a held file's line reads "Held by a required regression
suite:" followed by the server's sentence, which names the address, the suite and the
hash, and the file stays chosen. In an upload of several files the held file's row
carries that line and the badge **Held by a suite** beside the rows of the files that
were stored. The summary counts it as held by a suite, apart from the failed ones, and
**Retry failed** does not send it again: it is stored when it is uploaded after results
exist for its hash. See
[requiring passing results](regression-suites.md#require-passing-results).

The drawer's **History** lists a memory's newest 20 versions. **Show older versions**
reads the next 20, beside a line that says how many are shown ("Showing the newest 20
versions"), and the header counts the versions only once all of them are loaded. A page
that fails says "Older versions could not be read." with the reason, keeps the rows and
offers **Retry**. A version is labelled **Current** or by the time it was written; the
list shows no version number
([versions](memory/history-and-provenance.md#versions-memoryhistory)). Under a version
that is not a delete, the list says the period its text holds for: "Holds from {time}
({basis})", then "to {time}" where the period has an end, with the basis in words ("date
stated", "counted from its first write" or "the event date it carries"), or "Holds from
an unknown time to {time}". A version that corrects a past period carries the mark
**Amended period**
([corrections of a past period](memory/past-time-reads.md#corrections-of-a-past-period)).
A redacted version reads "Redacted:" and its reason, or "Redacted: removed when the
memory expired" for an expiry that removed the text
([scrubbing history](memory/history-and-provenance.md#scrubbing-history-memoryredact)),
and a retired one reads "Retired" and the time.

The answer under **As recorded at** and **About the date** carries the same period line
and the same redaction line. Under **Another time**, once a record time is chosen,
**Changed since** lists what changed in the namespace after that time
([what changed between two times](memory/history-and-provenance.md#what-changed-between-two-times-memorychanges)).
Its filter row has **Until**, a day, then **Agent**, a select that opens on **Every
agent**, and beside **Load more** it reads "Showing 200 of 320": the rows listed, of the
keys that changed. A list the filters empty says which of them narrowed it: one agent,
the kinds chosen or an end to the period.

**Change…** on ticked memories opens the review that **Expire…** and **Delete…** open,
with a **Change** choice of **Label**, **Lock** and **Lower confidence**. A label takes
tags and a **Mode** of **Add**, **Replace all** or **Remove**. A lock is **Read-only**
or **No delete**, lasts **Until unlocked** or **For** a chosen time, and needs a reason,
which is stored as each memory's lock reason; only a namespace admin unlocks a memory. A
lowering takes **Multiply by** or **Subtract** with an **Amount** from 0.01 to 1, and
**Not below**, from 0 to 1, under which no memory ends. The preview lists what the write
would do to each memory, a lowering with a **Confidence** column that shows each
memory's confidence and what it becomes. The write button reads **Apply to** and the
count of memories, and is unavailable with "No selected memory can be changed." when no
previewed memory would change. A token narrowed to one user or session sees **Change…**
unavailable with the reason. **At expiry**, in **Expire…** and in **Expire by filter**,
chooses what an expiry does: **As set on each memory**, **Remove**, **Lower its
confidence** or **Remove its text**, each with one line under the select that says what
happens ([bulk expire](memory/retention-and-erasure.md#writer-set-expiry)).

The drawer of a memory the whole namespace shares has **Schema check** under its other
sections, with the state, the findings, **Run check**, **History** and the admin's
controls that a document's preview shows on the Documents page. It reads when it is opened, so
opening a memory reads no check, and one user's or one session's memory and a sensitive
memory have no such section. See
[schema checks](../architecture/schema-checks.md#in-the-dashboard).

The **Status** filter of Memories has **Verified by another person**: the memories a
person other than their writer verified at their current text
([reviewed rows only](memory/search-and-ask.md#reviewed-rows-only)). The search applies
this filter, so the choice shows rows only for a search:

- **No search typed.** The list shows no row and reads "Search to see the memories another
  person verified".
- **A search.** The list holds the ranked hits that pass. Keyword matches are hidden while
  the filter is on, and a line under the search box says so; the list has no pages.
- **Nothing passes.** "No memory here was verified by another person", with **Clear search**.
- **Not applied.** A server a release behind names the filter in `ignored_args`. The page
  shows none of its hits and says "This server did not apply the filter."
- **Reviews not read.** When the search could not check the reviews, the page shows no
  memory, says "Reviews could not be checked, so no memory is shown." and offers **Retry**.
  A search that failed offers **Retry** too.

The **Entity type** filter of Memories keeps the memories naming an entity of an accepted
type or a subtype ([memories of one entity type](memory/search-and-ask.md#memories-of-one-entity-type)).
Its options are the namespace's accepted types in tree order, a subtype named as a kind
of its parent ("microservice, a kind of service"), read when it is first opened; with
none accepted it says so and links to **Structure**. The type stays in the address, so a
reload keeps it, and a namespace switch clears it. The bar holds it on a page of 1,140 px
or more; a narrower one holds it in the row the **Filters** button opens. Like
**Verified by another person**, the search applies it:

- **No search typed.** The list shows no row and reads "Search to see memories naming an
  entity of type" and the type.
- **A search.** The list holds the ranked hits that pass, with no keyword matches and no
  pages. When the type was checked on the ranked results alone the page says fewer
  results may show, and when some hits could not be checked it says they were left out.
- **Nothing passes.** "No memory here names an entity of type" and the type, with **Clear
  filter**.
- **A type no longer accepted.** A line under the filter says so; pick another or clear it.
  A pending type's line says an admin accepts it in **Settings → Structure**. A search that
  left the namespace out, as only another namespace it read accepts the type, says the
  type is not accepted here in place of the empty list's words.
- **Not applied.** A server a release behind names the field in `ignored_args`: the page
  shows none of its hits, says "This server did not apply the Entity type filter; try
  again after its upgrade." and offers **Retry**.

**Another time** is unavailable while a type is picked, and the past list shows the
filter off: a search at another time takes no type.

A Memories search whose answer is missing a part shows "Part of this answer is missing:"
over one line for each cause, above the hits it did find. Recall, the Documents page's **Find a
passage** and the [Ask AI panel](#ask-ai)'s **Worklist** card show the same notice. The
search an opened report names lists the same lines in a row labelled **Degraded**, with
no such sentence over them.

A memory that a repository's instruction file carries
([instruction-file refs](../architecture/memory-architecture.md#instruction-file-refs))
shows a badge on its row, one per repository: "In AGENTS.md · acme/widgets" while the
file holds its current text, "AGENTS.md has an older wording · acme/widgets" after the
memory changed (Loom serves it there until the line is updated), and "Declined in review
· acme/widgets" for a line a reviewer refused. The badge's tooltip names the commit. The
**Status** filter has **In an instruction file** and **Declined in review**, which list
those memories; a server a release behind serves no badge and ignores the filter, so the
filter then lists nothing. A marker pasted into the search
(`loom:` followed by 12 and 8 hex digits) lists the memory that carries it in the current
namespace, or says "No memory in {namespace} carries this marker." with a hint to switch
namespace. A memory's panel has **Copy id**, and its edit form warns when an instruction
file carries the memory: the next plan rewrites that line.

A search hit that is a definition whose name another live definition holds with different
text shows a badge: on its row of a ranked search in Memories, beside its suggested use in
the header search and in the Recall tab, and under **Why this result**. The badge reads
**Disputed** (nobody decided between the definitions), **Disagreement confirmed** (a
reviewer confirmed that they disagree), **Alternatives** (each declares another team,
product or period) or **Both apply** (an admin recorded that both apply). No badge shows when the
dispute was not read or when no other definition holds the name. Under **Why this
result** and in the Recall tab, **Other definitions** opens the list: what this definition
applies to, then each other definition with its key, its writer, what it applies to and
its text (or "Its text is not shown." when the search serves none), one line that says
what the state means, a line that says the list may not be complete when a definition
or part of its text is left out, and **Open in the Review queue**, which opens the Definitions tab filtered to the name. The list
marks no definition as the right one. In the Review queue's Definitions tab a name nobody
decided reads **Disputed** too, and a name an admin allowed reads **Allowed**.

On the Definitions tab each definition of a name that differs shows who wrote it and how
it entered memory ("Written by …"), its source when it has one, as plain text, and one
chip for each open problem report the server serves the reader about the text on screen,
with the report's kind and state: every report for an admin, the reader's own for anyone
else. **More reports** follows the chips when more exist than the twenty listed, and one
line under the list says when the reports could not be read, with **Read them again**.
**Report a problem…** on a definition opens the [report dialog](../architecture/knowledge-reports.md#dashboard)
for the row saved for the whole namespace: it files nothing when the definition changed
since the list was read, and the names are read again when it closes. It is unavailable,
with the role it needs, below writer.

A name of exactly two definitions that needs review offers an admin two decisions:
**Allow both…** and **Confirm disagreement…**, which records with a reason that the two
disagree as they read now and settles nothing. A confirmed name reads **Disagreement
confirmed**, is listed after the names that need review and before the alternatives and
the allowed ones, and still offers **Allow both…**. Its line says who confirmed it, when
and why; an allowed name's line says who allowed it, when and why. **Withdraw** on either
line asks first and then removes the record, and the name needs review again. Once
either definition is edited the line reads **Changed since it was confirmed** or
**Changed since it was allowed** and the name needs review again, with both decisions,
and the line keeps **Withdraw**. Below admin the three controls stay in view, unavailable
with the role they need.

The Definitions tab has **As recorded at**: with a time and **Show**, the tab lists the
shared definitions as they were recorded at that time, under "Definitions as recorded at
{time}. Editing is off." The edit controls stay in view, unavailable with "Return to
today to edit." The names whose definitions differ stay today's and say so: "Today's
names and definitions, not those of the time asked." A time with no shared definition
reads "No definition was shared in this namespace at that time.", and **Today** returns.
The control is drawn for a caller who may read the list of shared definitions, an admin;
a caller below that reads the role the list needs and has no control. See
[typed records and definitions](memory/past-time-reads.md#typed-records-and-definitions).

The drawer of a definition the whole namespace shares has **Definitions of this name**:
the state's badge, then each other definition that holds the name with its term, its key
(which opens that definition), what it applies to and the first 600 characters of its
text, and the link to the Definitions tab filtered to the name. It reads
`memory.definitions.disputes` for the one name when the drawer opens and again when a
memory changes; a read that fails shows its reason with **Retry**. The section is absent
for every other memory, for a role that cannot call the read, on a server that refuses or
does not serve it, and when no other definition holds the name. When the definitions of
the name were too long to compare, it says so in one line with the same link. See
[definitions that differ](../concepts/identities-and-namespaces.md#definitions-that-differ).

On the Documents page, the list is sorted by **Latest upload** (newest write first) or **Newest
at the source** (newest first by the date of each document at its source, or its write
time when it has none: `knowledge.list` with `order: "recent"`), both ordered and paged
by the server, or by title, chunks or size over the documents loaded so far (on a phone,
the sort is in the **View** menu beside **Dates**). A server a
release behind lists by upload only, so the sort goes back to **Latest upload** and says
the other is not available. See [listing by date](knowledge.md#listing-by-date).

On the Documents page, a document's preview has **Check a quote** (`knowledge.citations.check`):
it says whether the words you paste stand in the document's text, exactly and on whole
words, and shows the sentence they stand in. A document that a connected source serves
is not checked. See [checking a quote](knowledge.md#checking-a-quote).

On the Documents page, the add dialog's **Source link** takes the https address a document came
from; a link that is not https is refused before anything is sent. Its **Document date**
takes the day the source last changed, a date from 1970 to 2099, and search and lists
order and filter by it; after a write to a server a release behind, which did not store
the date, the line that reports the write says so. A document's preview shows the link,
which opens in a new tab, and the date as its **Source date**, and its row shows the
source date in place of the upload time. A document with neither shows no link and no
source date. A passage that **Find a passage** finds is headed by its document's title;
one whose document has a source date shows it as **Source date**, and one whose document
has a link has **Source link** beside it, which opens that link in a new tab. A passage
and the preview of its document both show **Created** when the source says when the item
was created, where a copy was synced from and when that was last checked, and the
source's grade as **Authority** unless it is `unrated`. **Edit
content** fills the link from the document and sends the document's source date back
with the new content, because a write that leaves either out stores the document without
it. See [source link and source date](knowledge.md#source-link-and-source-date).

On the Documents page, **Owners & review dates…** in a document's row menu shows who answers for the
document: its steward, its review interval and its review's state to every reader, and
to a namespace admin the fields that name or change them. A review is recorded from the
Review queue. A document whose text was stored again after its review, with the same
content hash, carries the mark **Text stored again since the review** beside its state,
here and on the Review queue's **Owners & review dates** tab, with a link that opens the document; the
state's own label stays. The **Owners & review dates** tab also shows **Open marks: n** on a document
whose sections may be stale ([living documents](living-documents.md)). See [stewardship](memory/history-and-provenance.md#stewardship).

On the Documents page, a document's preview has **Schema check**: whether the tables and
columns the document names still exist in the registered source it is checked against.
The section reads when it is opened and stays open for the session once it is. It shows
the check's state in words (passed, drift, could not check and why, never run, attached
to earlier content, target missing), the source's name, when and by whom it was last
checked, each object that is not as declared and how many are. A writer runs the check
again with **Run check**, which a role below writer sees unavailable with the role it
needs; **History** lists the earlier results. On a check in drift, **Report this
result…** beside **Run check** reports the item with the check's newest result as
evidence; a role below writer sees it unavailable with the role it needs. Every reader
of the check sees what it declares and who attached it: **Declares**, a count of columns
that unfolds the list of them, **Attached by** and **Attached**, each drawn only where
the answer holds it. A namespace admin declares the check there:
**Attach check** and **Change check** open a dialog that takes a registered source and
the tables and columns the content depends on, **Keep these objects for the current
content** attaches the same declaration after the content changed, and **Detach** removes
the check after a confirmation. A role below admin sees each of them unavailable with the
role it needs, and the source's name is shown to everyone who reads the item. See
[schema checks](../architecture/schema-checks.md#in-the-dashboard).

The Documents page's **Sources** section adds a source to a destination picked in the dialog:
the place in view, or a collection you write. Under the pick the dialog says who can see
it, from its grants and those of each collection above it. Check and Add go to the pick,
a change of pick asks for a new check, and Add reads who can see it once more and adds
nothing when that changed or could not be read. A source added elsewhere than the place
in view is reported with that place's title and an **Open** action. **My files** take no
source: **Add a source** in their header (its icon alone on a phone) opens the same
dialog with nothing picked, and **New collection** beside the Destination creates the
collection to add to, saying who will see it before Create. See
[document sources](knowledge.md#document-sources).

For the kind **Google Drive**, **File types to pull** takes the types to read as file
patterns separated by commas, semicolons or spaces, `*.gdoc, *.gslides, *.pdf, *.pptx`
by default; Google Docs, Slides and Sheets files are `*.gdoc`, `*.gslides` and
`*.gsheet`. A chip under the field per type Loom reads adds its pattern, **Use the
default file types** puts the default patterns back, an audio or video pattern adds a
line saying every file of that kind is pulled and transcribed, and Check and Add stay
off while the field names a type Loom can't read, a file name, a path, a wildcard, or
nothing ([the patterns](knowledge.md#document-sources)).

For the kind **Slack channels** (a namespace admin's shared credential), the form takes
the channels' links or ids, one per line, the bot token, how many days of earlier
threads to read, and an optional contact for removal requests, which is added to the
notice and never sent. A passed **Check** lists each channel by name and shows the
notice to post in each one, with **Copy notice**; the box that says the members were
told stays off until a check of the form as it stands passed, and is cleared by any
change to the channels, the window or the contact. **Add** stays off until the box is
ticked. A refused check lists one line per channel that cannot be read, with the
`/invite` command for a channel the app is not in. **Edit items** on a Slack source lists
its channels to remove, and channel links to add go through the same check, notice and
box; a link to a channel the source already reads is named, to be removed, before the
check. The source's details list the earlier threads it reads in **Overview**, and for
the place's administrator its channels with the time each is read from and its notice in
**Coverage**. See
[read Slack channels into a namespace](../guides/slack-channels.md).

A namespace admin's row menu lists **Privacy and retention…** before **Retire** on every
source; on one whose copies live elsewhere (a connected, mirrored or worker source) it is
unavailable and says why. The dialog reads the source as it opens. **Delete
automatically**, the days inside the kind's sentence ("Delete meeting transcripts 30 days
after the meeting") and, on a Drive source, **Applies to** set its retention. **Save**
previews the change: one that deletes stored documents lists what it deletes and keeps,
with no clock time, and **Delete and save** stays off until the source's name is typed;
the deletion waits one hour, which the row's **Cancel** stops. A change that deletes
nothing is saved without the name, and turning retention off says what keeps the
documents then. While a deletion is pending, a save offers **Stop the deletion** and
**Keep it**. Settings Loom could not read show **On** and **Off** with neither picked, and
nothing is saved until the admin picks one; a blocked row's **Save the retention settings
again** opens the dialog there. A Zoom source's dialog also turns **Recording links** on,
once the source's name is typed under the number of transcripts that gain a link, or off.
A shared source with no retention says on its row what keeps its documents ("No
retention: kept while Drive has them"), and the **Access** section of its details lists,
for an admin, its retention, its pending deletions and what removals did to the decisions
mined from it, with **Privacy and retention…**. The add form's **Delete automatically** sets the retention
a shared source starts with, and retiring a source without its documents says that its
retention ends. See [retention of a source](knowledge.md#retention-of-a-source).

The dialog's **Exclusion rules** section lists every rule of the source by number, with
who added it, when, and how many items it deleted, and under each what removing it reads
again. **Add a rule** offers the kinds the source takes ("Never read meetings whose title
contains…", "Never read meetings attended by…", "Never read this series…", "Never read
one occurrence…" on Zoom; the title and attendee kinds on Drive; the title kind on Notion
and Linear; "Never read threads whose first message contains…", "Never read threads with
a message from…" and "Never read this thread…" on Slack) and previews the matches with up
to 20 samples, the items it cannot check and a warning for a name-only attendee or a rule
that matches more than half the stored items. A rule that deletes stored items asks "Add
this exclusion rule to _name_?" with the counts, and **Delete and add rule** stays off
until the source's name is typed; one that matches nothing saves on **Add rule**.
**Remove…** counts what comes back now before the typed confirm, and a `document` rule's
asks to let its document back in. A rule's pending deletion on the source's row has
**Cancel**, which removes the rule and deletes nothing, and a source blocked on rules Loom
could not read offers **Save the exclusion rules again**, which opens the section to
remove them. See [exclusion rules](knowledge.md#exclusion-rules).

On a Slack source the section ends with **Opt-out reaction (emoji name)**. Saving a new
reaction asks "Set :no_entry_sign: as the opt-out reaction?" with the number of documents
the source holds, and **Set reaction** stays off until the source's name is typed;
emptying the field and saving clears it at once and says that removed threads come back.
A token without `reactions:read` gets a line under the field. When a saved change (the
reaction, the retention, or decision mining in **Edit items**) rewrites the source's
notice, the dialog shows the new text once under "The notice changed. Post the new text
in …", with **Copy notice** and **Done**.

While a source of the place has copies that are withheld, the **Sources** button carries
a warning mark and its name says how many sources have withheld copies; the source's
row says how many copies, since when nobody verified its connection, and when they are
deleted
([how long an unverified source's copies are served](knowledge.md#how-long-an-unverified-sources-copies-are-served)).
The open section and its tab are in the address, so a reload and a copied link show them:
`/library?namespace=<namespace>&sources=open&sources_tab=live`. A switch of namespace
keeps the section open on the same tab and lists the new namespace's sources.

A source assigned to a worker subject whose last full listing dropped more documents
than one turn may retire carries the badge **Retirement held**, and the **Sources**
button's name counts such sources ("1 holds a retirement"). Its row says how many
documents the source no longer lists, that Loom kept them, and that they stay searchable
until a full sync lists them again or someone accepts the loss. While the source holds a
retirement, its row menu lists **Accept the loss…** after **Sync now** for every reader:
the subject that assigned the source or a platform administrator uses it, unless the
source is paused or its access withdrawn, and anyone else reads who can. Its dialog,
"Accept the loss of 3 documents?", says that accepting requests a full sync that retires
every copy the source no longer lists, that retired copies leave search and that a later
sync imports a document the source lists again; the button is **Accept and sync**. A
server a release behind requests the full sync and does not accept the loss, and the
dialog says so. The source's details have **Retirement held** and **Last full listing**
with its time. See [turns](knowledge.md#turns).

An assigned source whose turn failed carries the badge **Sync failed** and says why, in
the badge's tip and on its row: the source limited how often Loom may ask, did not
answer, took too long or answered in a form Loom could not read, or Loom failed while it
synced; any other reason is shown as sent. An assigned source's row also says how many
documents were not imported because the source is at its document limit, or because the
model gateway refused their embedding call for the namespace.

An assigned source whose field profile changed after its copies were made carries the
badge **Field profile changed: rewriting at next full pass** for every reader, until a
full listing sends every document again or finds it current and runs its absence check
([when the mark clears](knowledge.md#what-a-workers-field-profile-lets-leave)).
A document its field profile refused counts among those not converted as "refused by
the field profile".

A source that keeps an exclusion list, one assigned to a worker subject or one added
with a shared credential whose copies are in the namespace itself, has an **Excluded**
list in the **Access** section of its details, which the place's administrator sees, and
for an assigned source the subject that assigned it and a platform administrator: the
one list of what the source excludes. Each restorable entry carries "Restorable" and
**Let back in**; each exclusion rule follows by number ("Rule r_14 · Title contains '[privileged]'") with how many items it deleted for
good and **Open the rule**, which opens **Privacy and retention…** with the focus on that
rule's **Remove…**; then each document deleted for good, newest first, under its title
with "Deleted for good", the date and **Open the rule**, where **Remove…** lets it back
in. A document whose deletion waited on a legal hold reads "Deleted for good once no legal
hold covers it" and the date the rule was added, which stays true after the hold is
released. A server that sends no rule's text is read as how many rules there are ("3
exclusion rules"). A Slack source's opt-out reaction is the last row ("Threads with the
:no_entry_sign: reaction"), with **Open the setting**, which opens **Privacy and
retention…** at the reaction field; every reader of the source reads in **Overview** how to
leave out their messages ("To leave out your messages, add the :no_entry_sign: reaction to
a message, or to the first message of its thread."). "No document is excluded." shows
when there is nothing. Where the details list the source's documents, each has
**Exclude** for the place's administrator. An assigned source's details list none: opened
from the Documents page they read "This source's documents are listed in Documents." and
offer **Show its documents**, which closes the dialog and filters the Documents list to
them, and opened from a repository's card they say that a worker source's documents are
not shown. A mirrored source and a source worker's
registration have no such list, and a server a release behind answers
no list, so none is drawn. **Exclude** asks first: the document leaves search at once
and later syncs skip it, and the source itself is not changed. **Let back in** asks
first and requests a full sync, which imports the document again if the source still
lists it. An administrator of the place changes the list, or for an assigned source the
subject that assigned it or a platform administrator; an administrator who may not change
it sees the controls unavailable with that reason. The source's row counts its exclusions
("3 excluded") for every reader, and on the Documents page a document that is a source's
copy has **Exclude from its source…** in its row menu. For a namespace admin on a source
that takes exclusion rules it opens a dialog after a dry run of the document's rule:
**Keep a restorable copy for 89 days** excludes it as above; **Delete for good now** adds
a `document` rule, which deletes the copy and the decisions mined only from it at once,
after the source's name is typed; and on a Zoom transcript **Never read this meeting
series** previews a `meeting` rule for its series, counted when it is picked, and adds it
after the typed name. A copy under a legal hold cannot be excluded, so the restorable
choice is unavailable with the reason
and **Delete for good now**, whose deletion waits for the hold, is selected; a copy a
stored `document` rule already deletes is still listed only under a hold, so it opens the
same way, naming the rule, with nothing to add. Anyone else,
and a source that takes no rule, gets the one-step confirm. An assigned source's details
show **Assigned to**, **Reader**, **Reads**, **Document limit**, **Assigned by** and
**Address prefix**. A source whose exclusion list Loom cannot read is not synced, and its
details say so. See
[excluding documents from a source](knowledge.md#excluding-documents-from-a-source).

A source whose files a required regression suite holds counts them on its row ("2 held
by a suite") beside what its last sync listed and wrote, here and on a repository's
card, and the detail of its files that were not converted reads "held by a required
suite". The **Content** section of the source's details, which the place's administrator
sees, lists them under **Held by a required regression suite**: each file's address, the
suite and its revision, the state of its checks, and the hash results are recorded under,
with a **Copy hash** button named for the address. Each held file that has a hash also has
**Show the cases**, named for the file's address. Past the 20 files the server lists,
the section says how many more are held. The stored revision
of a held file stays served, and the next sync writes the file once an administrator of
the namespace recorded passing results for its hash with
`knowledge.suites.submit_results`. A source assigned to a worker subject counts and
lists the documents a suite holds the same way, and the next listing that names a
document stores it once results exist. A token narrowed below the namespace is shown no
state, and a source whose copies are in a mirror shows no held file. See
[requiring passing results](regression-suites.md#require-passing-results).

Where the server answers a member's own source worker accounts, the open section shows
**Worker accounts**: the worker profiles the collection approves, with **Connect my
account** and **Disconnect** for the member's account on each
([document sources](knowledge.md#document-sources)). A profile an operator provisions
takes the connection's ID and generation as the operator gave them, unless its worker
enrolls no account, where the row says to ask the operator, and **Enroll connection**
enrolls it; a refused enrollment is said in the dialog, which keeps what was typed. A
connected account there, and the
row menu of a source worker's registration for its owner, open **What this server
supports**: eight lines that each read Yes, No or Not known
([what a worker account's server supports](knowledge.md#seeing-what-a-worker-accounts-server-supports)).
A connected account there also offers **Add a source** wherever the section offers it: a
dialog names the source, takes how it is read and its resources, typed or picked from
the account's list, and adds it only after a preview
([registering a worker source](knowledge.md#registering-a-worker-source)).

A collection administrator also sees **Worker profiles** there: the worker profiles the
operator provisions for the organization, each by its whole worker id and profile digest,
with the modes and team reads the operator allows, the field profile the operator states
under **What leaves the worker**, and what the collection approves. **Save approval** and
**Revoke approval** each ask first, and a change of an approval and a revoke both say
that every source already registered on the profile in the collection ends
([collection approvals](../architecture/mcp-source-worker-boundary.md#collection-approvals)).

Above the rows the section says how many of the place's sources assigned to a worker
subject were not verified for more than a day, and how many lost their copies to the age
bound this week; the line is absent when both are zero. A silent source's row says for
how many days nobody verified it
([how long an unverified source's copies are served](knowledge.md#how-long-an-unverified-sources-copies-are-served)).

While sync is on, a source added to the place in view is reported with "The first sync
runs at the next scheduled pass." and, when everyone who can see the place reads its
copies, a **Sync now** action. **Sync now**, there and in a source's row menu, records a
request and says when the sync starts: within a minute; at a time, for a source synced a
moment ago; at the next scheduled pass, for an assigned source at its worker's next
check, or for a source worker's registration at its next turn; or not until sync is on,
where it is off on the deployment, and for a registration not until stored worker copies
are on too. See [syncing a source](knowledge.md#syncing-a-source).

A worker source's row menu holds **Pause** or **Resume**, **Sync now** and **Retire**, to
the callers the server serves each for: a source worker's registration to its owner with
the writer role or a namespace admin, and a source assigned to a worker subject to the
subject that assigned it, who pauses it with the writer role and resumes it with the
admin role, with Sync now for any writer and Retire for a platform admin.
Each asks first and then says what the server answered of the stored copies. The owner
of a source worker's registration, with the writer role, also gets **Edit selection**: a
dialog lists the source's resource ids, which are typed or picked from the account's
list, previews how many resources a change adds,
removes and keeps and how many stored copies go, and saves only a previewed selection
([changing a source worker's selection](knowledge.md#changing-a-source-workers-selection)).
The subject that assigned a source, with the admin role, also gets **Edit assignment**:
a dialog edits the source's document ids and document limit, reviews who will read the
copies and how many documents the change adds, removes and keeps, and saves only a
reviewed assignment
([a source assigned to a worker subject](knowledge.md#a-source-assigned-to-a-worker-subject)).
A paused source carries a **Paused** badge for every reader, and its **Sync now** stays
listed and cannot be chosen, with the reason "Paused" (for an assigned source, "Paused
by" the subject that assigned it). A registration's row shows its owner and a namespace
admin how its last turn ended and when. See
[a worker source's row menu](knowledge.md#document-sources).

A team source is a source worker's registration that reads live and whose entry states
that its owner and linked members read it. Its row menu holds, before **Retire**,
**Read with my account…** and **Stop reading with my account…** for every member who
does not own it, and **End a reader's link…** for a collection administrator. The first
lists the member's connected worker accounts, with an only account chosen, and links
the chosen one. The second ends the member's own link and says that nothing changes
without one: no answer says whether a member holds a link, so both are listed. The
third takes a reader's sign-in subject or email and ends that reader's links, leaving
the approval, the source and every other reader as they are. A dialog closes only on
the server's `ok`, and a refusal does not say which check refused. A place that takes
no new source leaves out **Read with my account…** and keeps the two unlinks. A paused
source, and a source where team reads are off, state another reader rule, so their rows
list none of the three, and `loom knowledge source worker-unlink` ends a link there
([team sources](../architecture/mcp-source-worker-boundary.md#team-sources)).

**Add a source** offers a third account, **A worker subject's connection**, listed
wherever an account is chosen. A caller who does not administer the place sees it
unavailable with the role it needs there, admin, or on a repository that it needs a
maintainer; with no place picked yet it is unavailable and says what the choice is. The
form takes the name, **Worker subject** (not the caller's own), **Reader**, the three
values copied from the worker's host under **From the host** (**Connection reference**,
**Generation** and **Profile digest**), **Selection** (**Documents named one by one**,
or **One container, listed on every pass** with **Changed since**), **Items**,
**Document limit** and **Start paused**. The dialog reads nothing from the host: every
value is typed or pasted. A review says who will read the copies before anything is
saved, and a save is taken only for the review on screen: a change of who can see the
place since the review saves nothing and asks for a new review. A name already assigned
there is reported and not changed from this form, and the caller's own subject is
refused. After a save the source imports at the worker's next turn, or stays paused
until it is resumed from its row. See
[a source assigned to a worker subject](knowledge.md#a-source-assigned-to-a-worker-subject).

A source connected with another person's account, whose sync state is not shown to
you, reads "Sync state is not available to you" on its card. An administrator of the
place reads instead who connected it: "Connected by" the owner, "who sees its sync
state. Ask them to reconnect it if results are missing." The source's details show the
owner in a **Connected by** row, to the owner and to an administrator.

A source's details show a **Permissions** row in **Overview** for a connected source whose
copies the provider's permissions decide. Its owner reads there whether a current
listing of those permissions stands behind the copies: current; not listed yet, until
the first sync completes; not current, with a warning badge, when nobody can read the
copies and **Sync now** on the source's row starts a listing; or that the state could
not be read. Any other reader is told the row is shown to the source's owner. A source
no person owns (one added with a shared credential, or a crawl) whose copies the
provider's permissions decide shows the row to the place's administrators: current; not
current, with a warning badge, when nobody can read the copies until a sync completes
its listing; or not known. Other readers of such a source see no row. A state
this dashboard does not know reads as one that could not be read. See
[whether a source's permissions are current](knowledge.md#whether-a-sources-permissions-are-current).

On the Runs page, `/runs?request=<id>` shows what one request served. A chip that reads
"Request" and the first 8 characters of the id sits over the list and removes the
request, and a panel headed "Served by request" and the same 8 characters lists the
memories, documents and skills the request served. A request that served nothing
recorded, or nothing that the reader may list, says "This request served nothing that
was recorded, or nothing that you may list.", a read that fails says "The request could
not be read." with **Retry**, and a server a release behind says that it cannot show
what a request served yet. A
[team vocabulary](team-vocabulary.md#in-a-coding-session) term that a coding-agent
plugin matched on the person's machine went with no request, so neither this panel, a
run nor Recall lists it: [Try a prompt](team-vocabulary.md#try-a-prompt) shows what a
prompt delivers. A search that finds no run and reads as a
request id offers **Look for a request with this id**. `served_key`, with `served_kind`
for a document or a skill, filters the list to the runs that were served one item, under
a chip that reads "Served:" and the key and removes the filter. **What this request
served** opens the request's panel: it is in the details of an Audit log row of the
picked namespace, in the search an opened report names and under Recall's scores.
**Runs that read this**, in the **More** menu of a memory of the page's namespace, opens
the list on that memory, and **Runs that were served this** does so under a document's
preview on the Documents page and on a skill's **Fetches** tab, for a document or a skill of
the picked namespace. A served skill's chip in a run opens the skill. See
[what one request was served](runs.md#what-one-request-was-served) and
[the runs an item was served to](runs.md#the-runs-an-item-was-served-to).

In Repositories, **Add a tracker** says under its database field that Loom reads the
database and does not fill it, with the link **Set up a feed**. A tracker that holds no
issue and no pull request, and for which no feed run was reported, is marked **Nothing
fills it yet**, in the Trackers list and on the tracker's line of an opened repository
card, with one line that says to run a feed; a tracker read through a mapping is never
marked. An opened repository card's **Settings** show, in the tracker's block, **Filled
by**, which names what filled the tracker or reads "Not reported" until a feed run
reported; then **Last filled** with the time after a run that succeeded, or **Last feed
error** with one sentence for the cause and the time after one that failed. The two last
rows are never shown together, a row of the Trackers list has the mark and its line
only, and a server a release behind shows none of the three. The causes are that the
provider refused the feed's credential ("Give the feed a valid token or key."), the
provider did not answer, the run reached its page limit, the feed refused to run, the
run passed its time limit or the feed stopped on an error; any other code is shown as
sent. The rows are read by whoever the card draws **Settings** for: its maintainer, or
an admin of one of its branches. See
[what fills a tracker](tracker/overview.md#what-fills-a-tracker).

**Documentation** opens the [Loom docs site](../index.md) in a new tab. The
site describes the latest `main`, which can be ahead of the running release.

On Namespaces in your org, a search for the exact name of a namespace the list does not
show offers **Request access**, which is how a private namespace is asked for by name; a
repository's or collection's name points to Repositories or Documents instead.
**Invite** on a namespace you manage opens its members on the add field. The field takes
a person's login handle, which their account menu shows under **Signed in as**, an
email, or a service account `sa:<name>`. A collection's **Share** also takes a group
`group:<id>`, an agent `agent:<id>` or `everyone`. Its **Grant readable outside the org…**,
enabled for a collection admin who is also an org admin and for a platform admin, runs a
dry run before its confirm, and `public` typed into the field points to it
([public grants](namespaces-and-sharing.md#public-grants)). A login
handle that owns no active namespace and holds no live grant is refused. An email is
granted at once only when it is verified for an account; any other email gets an
[invitation](namespaces-and-sharing.md#membership-and-grants). The add shows its link to
copy, and each link stays shown through later adds while the members dialog or the
Access tab stays open, until its invitation is cancelled: Loom keeps only its hash. When
the server sends mail, it emails only an address an account of the org signs in with:
the link to a password account's, and a notice to a person granted by a verified email.
The members dialog and a repository's Access tab list each open invitation under
**Invited**, with who made it and **Cancel**, until it is accepted, cancelled or
expired. One whose maker's admin, account or tokens no longer stand behind it admits
nobody now and is marked stopped while that lasts; it stays listed until it is cancelled
or expires. Where sign-in is single sign-on only, the email is granted instead and
reaches that person at their first sign-in. With auth off, any other handle, or an email
no account has verified, is granted as typed instead. Whoever opens the link signed in
accepts it on Namespaces in your org, which then switches to the namespace; a collection
opens in Documents, a repository in Repositories and a tracker namespace on its bug
board, none of them saved as the namespace a visit starts in. With sign-in on,
**Settings** › **Tokens** links to Namespaces in your org for giving a person access: a
token is for a tool, agent or script.

A collection's **Share**, and the members of a namespace or a repository, tell whoever can
change the members what a change does to the documents imported there, one sentence per
[rule its sources state](knowledge.md#who-reads-a-sources-copies). Anyone added reads every
copy of the sources named, whatever the provider permits, and a copy of a permission-checked
source only where the provider also admits them; a source that states no rule is counted as
one the change may open. Anyone added also reaches the collections inside and what their
sources imported. Where a connected source is listed, the dialog says that removing a
person, or lowering them below writer, stops a connected source they own there and deletes
its copies, and **Remove** on a person asks with the same warning. Moving a collection
under another says the same of everyone who reaches the new parent; a move to the top
level, which lets nobody in, says nothing. The sources are read each time the dialog opens.
When they cannot be read, the dialog says the change may open imported documents and
offers **Retry**, and its other controls stay available.

**Settings** on a namespace opens, for whoever manages it, on four tabs: **General**,
which holds the fields below; **Answers**, which holds the default answer set;
**Governance**, which holds the attribution opt-out, the labelling of people's writes, the
labels and the decision categories; and **Vector search**, which holds the **Document
vector search** block (a repository's namespace has the same tabs, with nothing to set
under Governance or Vector search). Anyone else reads one pane with no tab bar: General
with every field locked and the reason, then the vector search method and its state. A
field the server does not return, as from a server a release behind, is read-only with
"This server does not serve this setting yet." A shared collection's menu offers
**Settings…** before **Budget…**, to its admins and to platform admins (anyone else sees
it unavailable with the role it needs), on the same four tabs: General and Governance hold
the same archive, person grouping, opt-out, label and decision category fields as a
namespace's, saved through `collection.settings_set`, Answers holds the same default
answer set, and Vector search has nothing to set yet. A server without
`collection.settings_set` is said: "This server does not serve collection settings yet."

On both, Answers' **Default answer set** is the namespaces an answer there reads when its
question names none, each reader seeing only the ones they can read. It lists, as tick
boxes, the namespaces its admin reads besides the namespace or collection itself: those in
their namespace list and the collections they read, one shared with them through a parent
collection, a group or everyone included, read the first time the tab is shown. They are
grouped as Collections and Personal and working namespaces and named as the Library names
them, with a filter above a long list. A stored member in neither list stays ticked,
marked "not in your namespaces"; an org admin's namespace list holds the namespaces they
belong to or opened, so a namespace they read only through the org is marked too. For an
admin who reads more than 10,000 collections the tab says only the first 10,000 are
listed, and a stored collection past them is not marked. Once the set reaches the server's
limit, the namespace or collection itself counted, every unticked box is unavailable under
"Up to &lt;limit> namespaces, this namespace included." ("this collection included." on a
collection's), and a save over the limit says the same. **Save changes** sends the set
through `namespace.register` or `collection.settings_set`; until every replica runs the
release that stores it, a save is refused with the upgrade's words, and a server a release
behind that ignores the field is said, the change kept. Where `namespace.get` served the
set filtered to the members the caller reads, as it does to the owner completing a
namespace's registration, who manages it without administering it, and to an admin whose
admin check it could not read, the set is locked under "Only an admin of the namespace
changes this set." ("Only an admin of the collection changes this set." on a
collection's).

On both, General's **Archived since** and **Use instead** set the date the namespace or
collection is [archived](knowledge.md#archived-sources) from and the namespaces that
replace it, comma-separated; **Save changes** sends the fields changed. The search
down-rank factor has no field: `loom call` sets it
([settings of a namespace](namespaces-and-sharing.md#settings-of-a-namespace-or-a-collection)).
General's **Person grouping** is **Allow** or **Deny**, saved by **Save changes** too:
Deny refuses facet counts and group-by over the
[person fields](namespaces-and-sharing.md#person-grouping), while a filter by one person
still works. Like any field the server does not return, it is read-only on a server that
does not serve it.
Governance's **Attribution opt-out** lists the people on the
[list](namespaces-and-sharing.md#attribution-opt-out), masked, with when each was added.
To the owner who completes a namespace's registration without administering it, the row
says "Only an admin of the namespace reads this list." with **Add…** and **Remove…**
unavailable. **Add…** takes up to 50 people, one a line, and **Remove…** one email; each
first shows its dry run, the stored meeting maps the change rewrites and the people it
adds or takes off the list, and **Confirm** applies it. A removal that matches no one says
so and cannot be confirmed. A server a release behind counts every email a removal sends,
so a confirmed removal whose list read back still holds everyone it held says "The list
read back still holds everyone it held before" and keeps the email. When the list changed
since the dry run, the dialog says so and offers the dry run again. Governance's **Label
people's writes** is **Off** or **On**, saved by **Save changes**: On labels a person's
write there from what their run read, as an agent's is, and refuses a personal agent's
write that says nothing of where it came from
([labels](../architecture/labels.md#computing-a-writes-label)). To the owner who completes
a namespace's registration without administering it, the row says "Only an admin of the
namespace changes this." and is locked. When the server could not read the label settings,
the row shows neither value, is locked and says "Loom couldn't read this setting. Open the
settings again to retry." A server a release behind that ignores a field
answers "Not applied by this server: …", and what was typed stays. When the settings
cannot be read again after a stored change, the dialog says "Saved; couldn't read the
settings again" with the reason, and General's fields keep what was typed.

Governance's **Labels** sets the [label settings](../architecture/labels.md#default-label).
**Default label** and **Working for**, comma-separated namespaces and bots, show only to an
org admin. **Dry run…** answers who loses reach, the rows withheld, the admins who lose the
namespace's administration and whether you keep reach, and **Confirm** applies that exact
change; when the namespace changed since the dry run, the dialog says so and offers the dry
run again. A dry run that counts nothing says the labels already hold these values.
Emptying the label clears the bots too, since they need one. A label that names namespaces
you cannot read is locked, with how many it names, and the bots stay editable. Below them,
an admin of the namespace or collection sets, with **Save labels** and no dry run, who
declassifies (on a collection, **Group that declassifies**, a group with a grant on it; on
a namespace, its admins) and **List labelled rows for review**. When the server could not
read the label settings, the whole control is locked and says so.

Governance's **Decision categories** lists, comma-separated, the categories decisions
[mined from a conversation](knowledge.md#a-conversations-decisions) take; **Save
changes** sends it. Empty, the row names the defaults it reads as, and **Use the
defaults** empties a list. A change applies to decisions mined from then on. Anyone but an
admin reads the list locked, and **Use the defaults** says that only an admin changes it.

The **General** tab of a namespace you manage changes its description, visibility, spend
caps, join rule and capture consent. On a memory namespace it also sets the
[proposal policy](memory/writing.md#proposals): the counts of passed and failed graded
runs that mark a proposal ready to accept, and the count of failed graded runs that marks
one ready to reject, which also rejects it when rejecting is automatic. Loom never accepts
a proposal; an admin of the namespace does, one who did not propose it while independent
review is on. The same dialog sets
the extraction
[coverage sweep](memory/extraction.md#operator-extraction-policy) to always, never, or
left to Loom, which runs it only on fact-dense turns. **Curator** sets the
[namespace's curator mode](../architecture/curator.md#the-namespaces-mode): **Off**,
**Findings only, no model**, under which a scheduled pass reports what in the namespace
needs a person, or **Findings, opinions and drafts, uses a model**, under which the pass
also asks the deployment's model whether each pending proposal fits the namespace's
guide, and to draft an answer to a question people keep asking, or to an open
missing-knowledge report, from a shared document that answers it. A drafted answer waits in the **Review queue** until an admin accepts
it, rejects it or saves it in their own words with **Rewrite**
([the review in the dashboard](../architecture/curator.md#the-review-in-the-dashboard)). Before that third mode is saved, the dialog says what is sent to the model
provider, how much the curator's share of the namespace's daily cost cap allows in 24
hours, and each thing the curator still needs, with what it is needed for and who can
change it. Saving is allowed while some are missing. The pass runs only where the
deployment's operator has turned the curator on. On a person's own namespace the control
is disabled and says why.

Use **Settings → Proposals → Require proposals from writers** when an admin should
review what the team adds. Pick **Required** and **Save**. Writers' and agents' new
shared memories now wait in **Review queue → Proposals**. Admins can still save directly
or ask for review. Turning this off leaves pending proposals in the queue.

On a memory namespace the dialog's **Independent review** turns the namespace's
[review rule](memory/writing.md#the-review-rule) **On** or **Off**. Turn it on when another
admin needs to check each submission, including proposals and skill drafts by admins.
Leave it off if admins should be able to approve their own work. To have an agent
signed in as a person submit proposals too, use **Require proposals from writers**.
A pick of **On** first lists what changes and saves from **Save**: new shared facts from
service accounts and pipelines become proposals; they cannot revise a shared fact, settle
a conflict between shared rows or save the namespace guide; a fact is changed through a
correction that a person accepts, or by a person; a proposal or a skill draft is accepted
or published by an admin other than its author. A pick of **Off** saves at once. A stored rule the dashboard
does not set is listed under its own name and reads as on. The server takes a change
only from a signed-in person who administers the namespace
([registering a namespace](namespaces-and-sharing.md#registering-a-namespace)), so for
anyone else the control shows the stored rule read-only, with one reason: "Sign-in is off
on this server, so independent review cannot be turned on.", "A service account cannot
change this. Sign in as a person.", or the dialog's own reason for a caller who may not
change its settings. A turn-on that the server refuses while a rollout is under way says
"Not every replica enforces the policy yet. Try again when the rollout is done." under
the control, and any other refusal shows the server's message there. After a refusal the
control shows the rule the namespace holds. Under the rule a person edits the
namespace's [guide](namespaces-and-sharing.md#a-namespaces-guide): to a service account
that may otherwise edit it, **Edit** and **Restore** in the guide's dialog stay in view,
unavailable, with "This namespace requires independent review: a person saves the
guide." From a terminal, `loom proposals review-policy` reads and sets the rule
([without the dashboard](../guides/without-the-dashboard.md)).

**Protected memories** says who may change a memory that a person pinned or verified
([protected memories](memory/conflicts-and-refusal.md#protected-memories)). A pick of
**People only** counts the memories it protects and saves from **Save**; **Off** saves at
once. While a server of the deployment still runs an earlier release, the control reads
**Turning on**. The page asks every 30 seconds whether every server runs the release, and
then sends the change again. The wait goes on when the dialog is closed and when a try gets
no answer. A reload or a pick of **Off** ends it. So does a refusal for any reason but the
unfinished upgrade; its message shows under the control, or as a notice when the dialog is
closed. For anyone but a signed-in person who administers the namespace the control is
read-only and says why. On a server whose sign-in is off, a stored **People only** reads
"Not in force while this server does not require sign-in."

A signed-in person who creates a namespace gets the same rule as a checkbox, ticked: "Only
people can change pinned and verified memories". While the rule cannot be stored yet, the
namespace is created without it, and a notice says to turn it on later. A name that
already exists is not created. Where the create dialog can read the name, a deleted
namespace's too, nothing is written: it says the name is taken and stays open. Where the
server refuses the read for want of a role, the dialog sends the create: the server
refuses a person with no role on that namespace, and for a person it lets update the
namespace it changes the settings, which a notice says. In Memories and in the drawer, a
memory the rule covers has a **Protected** badge; a pinned memory without it is one an
agent may change.

For whoever can manage a memory namespace, the dialog's **Extraction rules** block shows,
read-only, what extraction never stores there: the rules **For the org**, those **Added
for this namespace** and both as extraction follows them (**In force**), each with a
line that says so when there are none
([operator extraction policy](memory/extraction.md#operator-extraction-policy)). The
org's admin sets them on the **Guardrails** page. A caller the server does not show the
rules to sees no block.

On a namespace that holds documents, the **Vector search** tab's
**Document vector search** block sets the
[vector search method](document-vector-search.md) of the namespace's documents:
**Exact scan**, **Compressed scan**, **Graph index (HNSW)** or **Clusters (IVF)**, each
with one line on what it does. Picking a method sends a dry run and shows what the
change would cost, one figure a line (the parts, loaded memory and storage, build,
rebuild and cold-load times, the dead-row rebuild cadence, the org's share of loaded
memory) and each warning with its setting; **Confirm** applies it and **Cancel** changes
nothing. Confirm is disabled when the server did not take a field of the call. A
namespace that follows the class default picks the default's own method like any other:
no build begins until it is set. A method the server refuses now is disabled, and its
sentence is under the control. Below it the block says the scope's phase with its
progress (read again every ten seconds while a method the namespace set is being built)
and the server's sentence, and for a ready graph the recall checked on the namespace's
own chunks and its size on disk and in memory. Under a ready graph one line adds the
embedding model and its dimensions, when the index was built and last verified, its
parts and the share of its rows that are dead. Under a graph searches can read, one row
for each ClickHouse replica says whether it has loaded the graph, when, and after a
restart how long it took ([warm-up](document-vector-search.md#warm-up-after-a-restart)):
searches read the graph only once every replica has, and a ready graph's phase reads
**Warming** until then. Under a scope read through clusters, one line in the words
`loom knowledge vector-search status` prints: the serving generation and its clusters or
the copy read as one cluster, the probes, the codes multiplier, the recall, the fresh
tier's rows and whether upkeep is due. Then each warning of the scope, the coded copy's
progress and every class's default, read-only; a platform admin is pointed at
**Deployment settings**, where the defaults are changed. A failed build offers
**Retry build**, which sends the dry run again. A viewer sees the method and the state;
an admin of the namespace changes them.

For every kind of namespace, the dialog's **SQL read access** line says who reads the
namespace through the [SQL views](../reference/sql-surface.md#who-can-see-a-grant):
"SQL read access: none", or the count of SQL users and the views they hold, as in
"SQL read access: 3 SQL users (memories, runs)". Opened, it shows the server's sentence
and a row for each grant: the SQL user's name, its views, whether the grant names the
namespace, every namespace of the organization or the whole deployment, and when it was
last changed. The line is read-only: an operator grants and revokes with
`loom sql-access`. A member who does not administer the namespace opens the same line
from **SQL read access** in the namespace's row menu on Namespaces in your org, and
sees the grants with no names. Where the users' views were not read, where nobody holds
a view, where the namespace is restricted and where the list stops at 500 users, the
line shows the server's sentence. A read that fails says that SQL read access could not
be read, with the server's message. A server that does not serve the operation shows no
line in the settings, and the dialog the row menu opens says that the server does not
report SQL read access.

The Documents page's **Find a passage** holds behind its count of passages, in a tip that
opens on hover or focus, the method that ranked their vector leg: **HNSW index**, **Brute
force** or both. Where a namespace was ranked by brute force rather than by its method
the tip says why in words, such as "index building", "filtered search" or "label
removals", with the place in a search of several. After it, it names what ranked their
lexical leg: **Postings** (a namespace's stored term counts), **Text** (its chunks' text)
or both. A leg the search did not run is not named. When more passages matched the
words equally than the page holds, the count ends "More passages matched the words
equally than this page holds; the closest in meaning are shown."

The panel lists **Live sources** when the person has connected sources that keep no copy
in the places searched. Up to three can be picked; the next **Find** searches them in the
same call, and their hits and one line per source (searched, skipped, unavailable, cut
off or not found, with the reason) show under the passages. A live hit links to its
source and opens no document. See
[searching named live sources](knowledge.md#searching-named-live-sources).

Under the query the panel has one row of filters, each a field of `knowledge.search`:

- **From** and **To** keep the passages of documents dated inside the range (`since`,
  `until`): each is a day in the browser's time zone, sent as the instant it starts or
  ends.
- **All of these tags** keeps the documents that carry every tag the list is filtered by
  (`tags` with `tags_every`). It is off, and cannot be set, until the list is filtered by
  a tag; while it is off the search reads every document, whatever the tag filter.
- **Dates by** is **Modified**, the date at the source, else the upload time, or
  **Created**, when each document was created at its source (`date: "created"`, sent
  with a day set), which leaves out a document whose source does not say. It is not
  offered for a search at a record time, which compares the last change.
- **Folder** keeps the documents whose address starts with the text typed
  (`uri_prefix`).
- **Match** is **Meaning and words** or **Words** (`search_mode: "lexical"`). **Order** is
  **Most relevant** or **Newest at the source** (`order: "recent"`, one passage per
  document), offered in both modes and not for a search at a record time; newest first
  matches by words only, as the line under it says. **All words** (`match: "all"`) and
  **Exact text** (`contains`, at most 200 characters) are offered in both modes.
- **Whole identifier** matches the exact text only as a whole identifier
  (`contains_whole`): `x-ab-12` but not `x-ab-123`. It is sent only with an exact text,
  and says so while the field is empty.
- **Source** keeps the documents of the sources ticked (`sources`), from the sources of
  the place shown, read again when the place changes. It is not offered for a search at a
  record time.

A change to the row searches the query on screen again from its first page, and the row
is in the page's address (`passage_from`, `passage_to`, `passage_date`, `passage_tags`,
`passage_folder`, `passage_source`, `passage_mode`, `passage_order`, `passage_match`,
`passage_text`, `passage_whole`), so a reload and a copied link keep it. A search at a
record time leaves the order, sources and creation date there unsent, and they apply
again once the time is cleared. An answer whose coverage is not complete, a source
behind or a count withheld, shows the server's sentence for it under the passages, and
a search that lists no passage then shows its count of none.
The states of a filtered search:

- **Loading.** The passages on screen stay, dimmed, and the row's controls stay
  enabled. An answer still on its way when a filter changes is dropped.
- **Nothing matches.** "No passage matches these filters." with **Clear filters**, which
  empties the row and searches again. A search with no filter that finds nothing says
  "No passage matches." An answer that is missing a part and lists no passage shows its
  count over the notice of what is missing, and neither sentence.
- **Refused.** The server's words show under the control the refusal is about: the order
  (`ORDER_RECENT_NEEDS_A_WORD`), the date range
  (`DATE_RANGE_EMPTY`) or the query (`TOO_MANY_TOKENS`). The passages on screen stay.
  A search that names live sources takes no filter on stored passages, and its refusal
  shows as the panel's own line.
- **Not applied.** A server a release behind names the filters it did not read in
  `ignored_args`. The panel then says "Not every filter was applied. Search again.",
  lists no passage and offers no **Show more**.
- **More.** A search by date is paged by the server's cursor: **Show more** reads the
  next page and adds it, takes no second press while the page loads, and is gone after
  the last page. A cursor refused as made for other filters (`CURSOR_FILTERS_CHANGED`)
  starts the list again from its first page. In the other order **Show more** asks for
  ten more passages, up to a hundred, or up to the server's `search_top_k_max` once a
  request past that setting was refused.

An answered search has **Report missing knowledge…** in its status row, with passages or
with none, which files the search as Recall's button does. A collection's search, the
collections inside it included, is one place, and the report names the collection's own
hits. Under a search **Everywhere** the entry is
unavailable with "A report is filed in one place. Search one place to report what is
missing from it." The entry is not drawn before the first answer, after a
search that failed, for an answer whose response carried no request id, or for a search
at a record time.

The documents list has its own **From** and **To** under the toolbar, sent to
`knowledge.list` as `since` and `until` and kept in the address as `from` and `to`, so
the range covers the documents not loaded yet. The list is read again once the two fields
have held still, so a year typed a digit at a time is one read. A range that holds no
document reads as a filter that matches nothing, and **Find a passage** stays offered. A
range the server refuses (`DATE_RANGE_EMPTY`) says why under its two fields. A server a
release behind lists documents of any date: when it answers the first page or a later
one, the range is dropped with a line that says so and the list is read again without
it. See [filtering by date](knowledge.md#filtering-by-date).

The dashboard's text follows the
[copy rules](../development/dashboard-design.md#rules-a-change-is-checked-against): its
sentences name what you see, never an operation or an API path; an operation's name shows
only where you copy it (a details panel, a code field, a tooltip); and an instruction only an
operator can carry out says so.

A page with nothing to list says what will appear there and offers the action that fills it.
Memories are filled by an agent or by hand; runs, conversations and connected clients only
by an agent. Where an agent fills it, **Connect an agent** opens the token form in a dialog
on that page (with auth off, the plugin's install lines), so connecting needs no trip to
**Settings**; Conversations offers it only while **Record conversations** is on. It is
offered only to someone who can write in the namespace; a viewer's empty Memories, Runs or
Conversations page says who can fill it instead. Where only an operator or an admin fills
it, the page says so, and names a deployment setting only to whoever runs the deployment (a
platform admin, or anyone with auth off). A viewer's empty Memories page also opens the
namespace's members, where its admins are listed.

A control your role cannot use stays in view, unavailable, and says what it needs and who
grants it: "Needs writer on team. An admin of it can grant that." A token scoped per
namespace, or a delegated one, is told the role it acts as there instead: "Needs writer on
team. This token acts as viewer there: its own role, and any grant it acts within there,
limit it." Choosing it sends nothing. While your role is still loading the control says
that instead, and a control
gated on the token's own claim says which claim it needs. A control whose role the
dashboard cannot know says the server decides and stays unavailable, except the Documents page's
writes on a memory namespace, which stay available and let the server decide. A list's
selection, which holds only its bulk writes, shows only where they are available: the
Documents page's for a role that writes or is the server's to decide, the others' for a role that
writes. This holds on every page, with these exceptions, offered only where the dashboard
can tell the token may use them: the Documents page's Sources section; on Repositories a
repository's Docs and Sources facets and a tracker's record sources; a repository card's
maintainer controls (its Settings, a branch's Re-index and Remove branch, Add branch, and
Remove repository…); and a tracker's Edit mapping, Rotate, Store… and Retire. A repository's
audience grants show Add group, Remove and Grant readable outside the org… only to a
caller the `code.repo.set_access` gate admits on the trunk; to that caller, two of them are
unavailable, with their reason: Add group on a restricted repository unless the caller is
an org admin with a direct admin grant there, and Grant readable outside the org… unless
the caller is also an org admin, or a platform admin, and always on a restricted
repository. The repository's
Access tab shows a reader its access controls with their reasons. A restricted namespace's
own gate (a token of its org that names it, and a direct grant) is checked by its
settings, its budget cap, a repository's Access tab and Refresh now; its other controls
follow the role, and the server refuses a token that gate does not admit. The header's New
menu (below 768 px the **New** group at the top of the phone's **More** sheet, so the top
bar stays one row) follows the role the dashboard knows, and the server decides the rest;
with no namespace selected it is unavailable, with the reason, and on a code or tracker
namespace it is not shown: neither takes a memory from the dashboard, a repository's
documents are added from its card in Repositories, and a tracker namespace holds none.
On a repository's namespace, a member's edit or delete of a row it wrote stays available
whatever its role, and the server checks that the row is the member's. Only what is for
the org or the platform rather than a namespace is left out: the platform pages, Health's
background workers, projection failures and operation mix sections, Settings › Models &
keys and the admin drawer's navigation.

### Reading a past time

Several pages read what was recorded at another time
([past-time reads](memory/past-time-reads.md)). Each names the operation it calls.

- **The time control.** Two inputs, **As recorded at** (`known_as_of`) and **About the
  date** (`as_of`), kept in the address as `?known_as_of=` and `?as_of=`, so a link
  reopens the same instant. Documents, skills, the guide and the Definitions tab take
  **As recorded at** alone.
- **What the answer covers.** Beside the control, the coverage sentence and a
  "complete" or "incomplete" mark. A popover lists the gaps and the kinds of content.
  On the Memories page and in a memory's **History** section the control asks
  `namespace.history_coverage` when a time is chosen, before the page reads content,
  and for a time before the retained history it offers **Earliest recorded**.
- **What happened since.** Each item carries a badge: "unchanged since", "changed
  since" or "deleted since". Once a record time is chosen, **Changed since** lists what
  changed in the namespace after it (`memory.changes`).
- **Memories.** The list reads the namespace at the chosen time (`memory.list`). In a
  memory's inspector the **History** section shows the key as recorded at the chosen
  time (`memory.get`), compares two versions, and holds **Correct a past period**
  (`memory.amend`). **Runs that read this**, in the **More** menu, opens Runs filtered
  by the memory (`?served_key=`).
- **Recall.** The control reads the search at the chosen time (`memory.search`). A hit
  that is a shared copy is labelled **Shared copy**, with "demoted since" where the copy
  was demoted after the time asked.
- **Documents.** With **As recorded at** set, **Find a passage** searches the passages
  recorded then (`knowledge.search`) and the document panel shows the document as
  recorded then (`knowledge.get`), marked "changed since", "deleted since" or, for a
  document restored with no recorded delete time, "may have been deleted then". A
  document written since shows the passages recorded then under today's title and tags,
  and the panel says so. The list is today's and the write actions are unavailable. The
  panel's **Revisions** list opens one revision (`knowledge.inspect`, `knowledge.get`).
- **Skills and the guide dialog.** The revision in force at the chosen time
  (`skill.get`, `namespace.guide_get`), read-only, with "changed since" or "removed
  since".
- **Settings, the Structure tab.** The records of a schema take both times
  (`memory.record.query`) and carry the badge on each record.
- **Graph.** Under its date, "Today's graph, filtered by date" with the coverage
  sentence of the walk or path shown (`facts.traverse`, `facts.path`).
- **Runs.** The panel **What this run read** has **Show as served**, which opens each
  item to **As served** beside what it says now, with "Nearest retained version" or
  "Not retained" where the history does not hold the revision served and "Withheld"
  where the text is not shown (`run.reliance` with `include_content`), and the link
  **Search as of this run**.

A past-time read the dashboard has no control for is made through the API, the SDKs,
`loom history` and `loom_op`. The coverage sentence shown on every page ends with
"Content removed on request or by a retention window is not returned. Access is checked
as of now."

### Undecided memories

A memory a coding session stored from an idea nobody decided reads `stage=undecided`
([stage and speaker](memory/extraction.md#stage-and-speaker)). In Memories its card shows
an **Undecided** badge and leads its tags with an **undecided** chip, and its drawer shows
the badge beside the key with **About undecided**. The chip and that button say:
"Undecided: put forward in a session, never decided. Left out of session start, prompts,
file edits and the profile; search still finds it, labelled. To decide it, pin it or edit
it."

The chip filters the list by **Status → Undecided**, and a second press goes back to
**Live**. The server applies that status over the whole namespace
(`memory.list undecided_only`). A replica a release behind, during an upgrade, sends no
stage, so the status can show no memory; pick it again once the upgrade is done.

Tags keep their stored text, except two. On a card `decision:proposed` gets no chip (the
**undecided** chip stands for it; from a server a release behind, which sends no stage,
its chip reads **undecided**), and in the drawer its chip reads **undecided** while the
memory reads undecided; once a pin decided it, the drawer leaves the tag out too.
`source_role:assistant` reads **said=assistant** unless a `source_role:user` tag is beside
it. A tag's chip still filters by the stored tag.

A person's pin or edit decides an undecided memory. In a namespace named `team`:

- **Pin.** The drawer's **More** menu offers **Pin and decide**, and the message after it
  reads "Pinned and decided: it loads at session start for everyone using team."
- **Edit.** Under **Save new version** the form reads "Saving marks this memory decided:
  it will load at session start for everyone using team." Tick **Keep it undecided** to
  reword the idea without deciding it.

In your own namespace both sentences end "for your sessions." instead.

Both write the tags `memory.get` serves as `kept_tags`, so the memory reads decided whether
or not it is pinned. Adding a tag or changing the expiry writes the memory's own tags and
decides nothing; removing `decision:proposed` or `source_role:assistant` in the drawer
changes the stage the server reads from the tags.

### Share a memory or ask for review

In **Add memory**, use a key such as `billing/howto/check-retries`. On a team, turn
on **Request review** to ask an admin to accept a new fact. If the [namespace
rule](memory/writing.md#the-review-rule) requires review for you, the button already
says **Submit proposal**. Teammates can read the proposal in review. Agents recall it
only after acceptance. Use **Open proposals** to check its progress.

An exact repeat can reuse an existing memory under a different key. Choose **Open
existing memory** to read the one Loom kept. For a possible duplicate, check the
original against the new copy. A conflict means the memories may disagree. Similar
text can describe two different limits or dates. Check both the key and the value
before choosing which claim still holds. An admin can compare the records in the
[Review queue](#the-review-queue).

### Private notes

**Add memory** has a **Private** switch under **Value**, off by default. A note saved with it
on goes to the person's own namespace, so the team cannot read it; the organisation's admins
can ([private notes](namespaces-and-sharing.md#private-notes)). Where the server cannot keep
a note private for the caller, the switch is off and disabled, and the line under it says why
and what to do. If a save asked for a private note and its answer does not say the note was
kept private, the dialog stays open as an error that names the namespace the note is in, with
**Open** to delete it there. When the save is done but its answer cannot say where the note is,
the page looks for it: a note it cannot find yet is reported as not confirmed private, with
**Open** to check for the badge. When the team holds another memory under the key, the report
says to look for the note and its badge on the Memories page.

On a team's Memories page the person's private notes about that team stand among its memories
at their dates, each with a **Private** badge. Only their owner is sent them. A team memory
that [applies to one person](memory/search-and-ask.md#memories-kept-for-one-session-branch-or-person)
is not private: the tooltip of its badge **applies to you** says "Everyone in this namespace
can read it."

- **Counts.** The toolbar reads "312 memories, 4 private to you". The pager counts the team's
  memories alone, so a page can show more cards than its size. Under an agent filter or
  **Verified**, only the private notes read so far are counted.
- **Filters, search and Recently deleted** show the notes that match, counted apart. A search
  returns at most three by similarity, and up to 50 that hold the words typed. When the team
  has no strong match, the low-confidence notice speaks of the team's memories alone.
- **The header search** lists up to three that match among its best matches, each with the
  badge. One opens in the namespace that holds it.
- **More than 50.** The list first carries the newest 50. **Show all your private notes** reads
  the others.
- **Bulk actions leave them out.** A private note has no checkbox, and while memories are
  ticked the toolbar says "Private notes are not included."

A private note opens in the namespace that holds it, and its edits, its deletion and its
restore act there. **Copy live to namespace…**, **Propose to namespace…** and the two sharing
items are not in its **More** menu. **Move to** the team's namespace gives it to the team, for
someone who can write there: everyone who can read that namespace then sees the note with the
person's name and its date, and the drawer shows the team's memory. A note kept for one
session, branch or person applies everywhere there. When another memory of the team holds the
note's key, nothing moves and the dialog shows both texts: give the note a new key with
**Rename**, or choose **Open the team's memory**. A memory with the same text holds the key
too when it applies to another repository, session, branch or person, or no search returns it.
A note written from reads of other namespaces, or one that carries a removal, a removal of
the team itself included, does not move, and the dialog says why (422
`LABELLED_COPY_REFUSED`, [labels](../architecture/labels.md#columns)): the team would serve
it to everyone who reads there.

### A repository's trunk

A repository's trunk code namespace, the one that indexes its default branch, opens on
Memories and in Documents for its review: list, open, decide, publish or reject. A
branch namespace, and every other memory page on a trunk, keep saying the namespace is a
repository index. A page knows a trunk once `code.repos` answers and shows its loading
state until then. On a repository a reader is a member (viewer on the trunk) and a
maintainer is its admin.

Memories on a trunk is titled with the repository (**Memories in acme/shop**) and keeps
search, the **Status** and **Agent** selects, the tag filter and the drawer. For a
reader and a maintainer alike it leaves out **Add memory**, **Expire by filter**,
**Insights**, the namespace guide, the getting-started checklist, row selection,
**Restore** under recently deleted rows, the **Clean up**, **Recall** and **Copy rules**
tabs, and the top bar's **New**. A trunk with no memory says "No memories in acme/shop
yet" and that its rows are the file rules and team decisions agents save for the
repository and, with **Read decisions from merged PR descriptions** on, the decisions
those pull requests state.

In the drawer a reader reads the value, provenance, evidence, links and history, the
upstream changes of the rows it rests on (with **Open upstream** and **Compare**), and
copies the memory. **Edit** and **Delete** are available on a row the reader wrote (its
`actor` is the reader's), as
[a repository's members write its team rows](../guides/tokens-and-grants.md#namespace-access).
On another member's row, and for **Pin and decide** (**Unpin**), **This helped** and
**This misled**, they read "Needs maintainer on acme/shop. A maintainer of it can grant
that." A maintainer has all of them. **Verify**, **Confirm**, **Withdraw my confirmation**,
**Still true**, **Owners & review dates…**, **Apply everywhere**, **Copy live to namespace…**, **Propose to namespace…**, **Lock…**,
sharing, **Rename**, **Runs that read this**, **Report a problem…**,
**Mark as wrong…**, **Amend**, **Redact**, a version's **Bring back**, **Restore**,
**Schema check**, settling an upstream change and adding, removing or re-pointing a link
are not offered there. Deciding a trunk row says it "is served before an edit of its
files and in searches from a checkout, not at session start." A decision read from a
pull request's description cites it as `pr:<host>/<owner>/<name>#<number>`: the
drawer's **Cited source** links to the pull request (`/pull/<number>` on GitHub,
`/pulls/<number>` on another host) and shows the decision's quote under it.

Two address keys set the list on any Memories page. `stage=proposed` selects **Status →
Undecided**, and `tag=<tag>` puts `tag:<tag>` in the search, as in
`/memories?namespace=code-shop&stage=proposed&tag=source-kind:pr_description`. `stage`
leaves the address when another status is picked, and `tag` when its token leaves the
search, so a reload shows what the page shows. Back and Forward set the list from the
address they reach: without `stage` an **Undecided** status returns to **Live**, and
without the link's `tag` its token leaves the search.

The Documents page on a trunk is titled **Documents in acme/shop** and lists the trunk's
documents with Preview, **Copy URI**, download, the document view with its callouts and
panels, and the [draft review](#draft-review). For a reader and a maintainer alike it
leaves out **Add document** and the top bar's **New**, file drop and upload,
**Sources**, **New collection**, row selection and every row write (**Replace
content**, **Edit details**, **Move to…**, **Owners & review dates…**, **Place legal hold…**,
**Delete**), **Restore** and **Let back in…** in **Recently
deleted**, and in the preview **Edit content**, the replaced documents,
**Leave out of checks**, **Schema check** and **Report a problem…**. All documents keeps
to memory namespaces and collections.
**Publish**, **Reject** and the review's note, and **Still accurate** on a callout and
the Possibly stale list's group confirms (also in the repository card's documents), need
the maintainer: a reader reads "Needs maintainer on acme/shop. A maintainer of it can
grant that." A group confirm that leaves documents out names them under that line, and
documents of another namespace under the writer it needs. The server serves a draft
only to the namespace's writers and its author, so the Documents page lists no draft to a
reader, and a reader's link to one reads "This draft is gone, or only maintainers of
acme/shop can review it." A trunk with no document says "No documents in acme/shop yet"
and where its documents come from: the repository's Markdown files when **Markdown files
as documents** is on, documents drafted from its code, and what agents write there.

### Out-of-date memories

A memory that calls a PR or issue unfinished ("until #4127 lands") is out of date once the
item merges or closes after the memory was written
([out-of-date memories](../architecture/memory-architecture.md#memories-made-stale-by-an-event)).
Its drawer shows the event, such as "Out of date: PR #4127 merged {day}, after this memory
was written", with three actions:

- **Still true** asks "Mark as still true, signed as you?" and verifies the text the drawer
  shows. It always verifies, also on a memory verified before the event, so the label
  goes, and the drawer then reads "Marked still true; the out-of-date label is cleared."
  When the memory has another writer, or none is recorded, the question says that it will
  count as verified by another person. Only a person verifies: a service account's session
  sees it unavailable, and so does a server without sign-in that no single user owns (a
  container stack), where the coding agent marks the memory still true instead.
- **Edit** and **Delete** are the drawer's own, with the role they need.

When the memory was verified before the event, the drawer also says who verified it and
on which day, so its "Verified by" and "Out of date" both read true.

The **Out of date** chip beside the **Status** filter counts the namespace's out-of-date
memories, in the repositories you may read, and a press lists them in place of the list:
each one's key, what happened and who wrote it, with "Showing 50 of {n}" past 50. A press
on a row opens the memory. The count shows only where the checks ran:

- **Some repositories partly checked.** With memories out of date, the label reads
  "Out of date (3) · partial", and its tooltip names up to three repositories that are not
  fully checked, why, and who fixes it (an operator's setting, or **Add repository** on
  the Code page).
- **Nothing out of date, and a repository not checked.** The chip is unavailable, and its
  tooltip lists those repositories.
- **No memory names a PR or issue.** The chip is unavailable: "No memory here names a PR
  or issue in a repository you may read". A server a release behind serves no
  out-of-date memories and reads the same way.
- **The check could not be read.** "Out of date — could not be read; try again".

"Out of date (0)" means every repository the memories name is checked and none is out of
date.

In the header search, the Recall tab and **Why this result**, an out-of-date hit's suggested
use names the event as well, such as "Suggested use: recheck source · Out of date: PR #4127
merged {day}", in place of the bare reason "event recheck needed".

### Memories whose code changed

A memory [linked to code](../concepts/memory.md#memories-linked-to-code) carries one badge on
its card in Memories, for the worst state of that code: **Code changed**, **Possibly renamed**
(the code was not found again) or **Code removed**. A card has no badge when the code is
current or only moved, when the links could not be read, on a list of another time, and from
a server a release behind.

The drawer says it above **Linked code**, with the code in the worst state, its file and the
commit: "Code changed: `src.auth::refresh_token` in `src/auth.py`, commit 9b5c03f, and 2 more
under Linked code." When the linked code stands and code it calls or reads changed, the line names
that code instead: "Code it relies on changed: `apply_pricing_rules` in `billing/rules.py`,
commit 9b5c03f. Read it before you rely on this note." No card shows a badge for that.

When all the linked code is gone, the drawer also says why a search does not find the memory:
"Search and recall leave out a memory when all its linked code is gone." Where it shows
**Still true**, "Still true brings it back." follows. The sentence is not there for a memory
that search still serves, because it is pinned, locked or verified by a person, or because the
namespace's [`code_change_policy`](../concepts/memory.md#memories-linked-to-code) is `flag`. It
is not there either when the policy could not be read, or when the memory has the 32 links
Loom keeps at most, since its list can then be cut.

Search can still serve the memory while the drawer, which cannot tell, shows the sentence: when
one of its links is pending, when its text names more code than Loom looks up, when the server
does not keep links current (`memory_code_links_enabled` off), or when a search of another
namespace answers it beside its own hits, as your private note or as a hit of a namespace you
took up. A search at another time leaves out no memory for its code.

- **Still true** beside the line does what it does for
  [an out-of-date memory](#out-of-date-memories), also on a memory already verified. Its
  question says that it signs the memory "against the code as it is now", and the drawer then
  reads "Marked still true; the code mark is cleared." The line and the card's badge go, and
  **Linked code** keeps the code's state with "Still true, confirmed" beside it. **Verify**
  clears the mark too. A later change of the code
  [marks the memory again](memory/history-and-provenance.md#still-true).
- With an out-of-date event on the same memory, the one **Still true** beside the event
  clears both marks.
- A decision that offers **Confirm** reads "Confirm also clears this." under the line and has
  no **Still true**. While its reviews could not be read, the line stands alone.

### Memories that name something from a replaced decision

A memory can name what a decision was about with no link to that decision. Once the decision
is replaced or set aside
([a name a replaced decision was about](memory/history-and-provenance.md#a-name-a-replaced-decision-was-about)),
the memory's drawer says so above **Upstream changes**: "Names `REDIS_URL`. A decision about
Redis was replaced on 3 Dec: decisions/session-store. Check this note before you rely on it."
The key opens the decision. The drawer shows the three newest, then how many more there are.
When the check could not run it says only "Could not check whether this names something from a
replaced decision."

- **Still true** clears every line. Its question says that it signs the memory as checked
  "after the decision it names something from was replaced or set aside". A memory that also
  has an out-of-date event or a code mark has one **Still true** for all of them. Focus then
  moves to the memory's status under Metadata.
- A decision that offers **Confirm** reads "Confirm also clears this." in place of
  **Still true**.

The Review queue lists these memories in its **Upstream changes** tab, under the changed
upstreams: one group per decision ("decisions/session-store; 12 memories name what a replaced
or set-aside decision was about"), and for each memory its key, its writer, what it names and
**Open**. A row has no settle of its own, because only the drawer shows the text that
**Still true** signs. When the drawer closes and the memory has left the list, focus moves to
the next row's **Open**. This list and the changed upstreams are read apart: one that cannot be
read leaves the other, and "No memory here waits on a change any more" shows once both are
empty. **Show only this upstream** leaves this list out.

### Upstream changes

A memory that rests on another (a `depends_on` or `derived_from` link) has an upstream note
once that upstream changes after the memory was written or last confirmed
([when what a fact rests on changes](../concepts/memory.md#when-what-a-fact-rests-on-changes)).
The dashboard shows the notes in the Review queue's **Upstream changes** tab and in the
memory's drawer, and warns before a change that would raise them. Reading the notes takes
the viewer role; settling one takes the writer role (`memory.link`, and `memory.set_aside`
for **Set this aside too** and **Restore**), and a viewer sees the actions unavailable.

**The tab.** The Review queue shows **Upstream changes** under To decide while the
worklist counts a changed upstream or a replaced decision whose
[subject a memory still names](#memories-that-name-something-from-a-replaced-decision), when that count could not be read or was cut short
before it found one, and when the address names the tab
(`/admin/review_queue?tab=upstream`). It reads `namespace.worklist` with the kind
`upstream_changed`: up to 100 memories, one group per changed upstream, newest change
first, with "3 of 12 changed upstreams" above them and "Older ones show here as these
are settled." when the list is cut. A group's header names the upstream, what happened
to it, who did it and when, how many memories rest on it and the row that replaced it. A
change kind without a wording of its own is printed as words, never as its wire name:
`set_aside` reads "was set aside on 15 Dec". Under a refuted or set-aside upstream, and
under one that holds again (`reinstated`), the header is followed by a note that quotes the
upstream's text, cut at 80 characters, or names its key when the text cannot be read:

- `Rests on "Ledger p99 stays under 50 ms", refuted by exp:latency-run on 14 Dec. Does
this still hold?`, naming the experiment, or "its writer" when its writer stated it;
- `Rests on "Use the ledger cache", set aside on 15 Dec (a premise changed), though it may
still be right. Is this still needed?`, with the reason's words, or the note's first
  words for the reason other;
- `Rested on "Ledger p99 stays under 50 ms", which holds again since 16 Dec (alice). Bring
this back?`, under memories set aside for that upstream, naming who ended its refutation
  or set-aside.

Inside a group the memories are split by the text of the upstream they last stood behind,
and each step has **Compare** (the text they stood behind, beside the text now or what
replaced it, for a revision, a supersession or a retirement), **Open upstream**, and, with
two memories or more, its actions for all of them. A refuted, set-aside or reinstated
upstream names no text, so its step gives only the count, and the memories under a
reinstated one form a step of their own, since other settles answer it. The tab prints its
days in UTC, and a time beside a day ("3 Dec 15:30 UTC") wherever two texts of one day
would otherwise read the same. A revision's **Compare** labels its two versions **Before**
and **After**, each with its writer and its written time in UTC. Each memory's row has the
settles its entry offers, **Edit** and **Open**:

- **Still holds after this change** re-affirms the edge (the entry's `keep_call`).
- **Rest on {key} instead**, on an upstream replaced at another key, re-points the edge to
  the row that replaced it.
- **Still holds; keep resting on {key}** re-affirms a replaced upstream where it is.
- **No longer rests on {key}** removes the link.
- **Set this aside too**, on a requirement, hypothesis, experiment or decision that is
  neither refuted nor set aside, sets the memory aside (`memory.set_aside`) with the reason
  premise, "a premise changed", and the upstream's key as its note. The memories that rest
  on it then get a set-aside note of their own, so a change moves one step at a time. It
  always asks first: "Set decisions/ledger aside because a premise changed?" With two
  memories or more in a step, the step offers it only when every one of them qualifies.
- **Keep set aside** and **Restore** take the place of the other settles under an upstream
  that holds again. **Keep set aside** re-affirms the edge, which settles the note and
  leaves the memory set aside. **Restore** brings the memory back (`memory.set_aside` with
  `restore`) and always asks first: "Bring decisions/ledger back?"

None of them marks the text verified. A settle over more than one memory, one that also
settles rows of other writers at the key, a removal, a set-aside and a restore ask first;
the confirm of an edge settle says how many rows it settles and how many of them other
writers wrote. A bulk settle shows its progress, then announces "12 re-affirmed, 1
refused" (or "3 set aside", "2 restored", "2 kept set aside") and lists each refusal: the
link was removed, what replaced the upstream changed since the page loaded, or the
server's reason for a set-aside or a restore. Settled memories leave the list at once,
focus moves to the next row's **Open**, and the list is read again in the background.
**Show only this upstream** lists one group's memories,
`/admin/review_queue?tab=upstream&upstream=<key>`, with **Back to all upstreams**. A server
a release behind lists nothing: "This list becomes available when every server runs this
release."

**The drawer.** A memory with upstream notes has an **Upstream changes** section that
names each changed upstream, with the same notes, **Open upstream**, **Compare** and the
same settles. After **Set this aside too** it announces the memory's new label, such as
`decisions/ledger (set aside: a premise changed, "hyp:x", 15 Dec)`, and after **Restore**
"Restored decisions/ledger"; either way focus moves to the memory's status under Metadata.
**Still true** and **Save** on an edit settle every note of the row without a question per
upstream: Still true's confirm says which notes go, and a line above **Save** says what an
edit settles (opened with **Edit** from a group of the tab, it names the other upstreams
the memory rests on). For an upstream replaced at another key, a ticked **Rest on {key}
instead of {upstream}** re-points the edge first, so its next change is watched, and Still
true's confirm names each re-point. **Verify** in the menu settles the notes and re-points
nothing. When a re-point leaves the edge on the old key because other rows replaced it too,
the tab and the section offer **Rest on {key} too** for each of them. A row whose upstream
notes could not be read says "Could not check what this rests on." A superseded memory's
status names the row that superseded it.

The **Links** section lists what the memory rests on, each link with the day it was last
confirmed and **No longer rests on {key}**, which asks first. **Rests on…** searches the
namespace's memories and links the one picked with `depends_on`; a key the memory already
rests on cannot be picked, and when that key changed, a link leads to its line in the
Upstream changes section.

**Elsewhere.** In a search on the Memories page, a flagged hit carries the
**Upstream changed** badge, and the assistant's worklist card links each group to its view of the tab.

**Before a change.** Where a memory has others resting on it, the surfaces that change it say
how many, from `memory.backlinks` (`dependents_total`, at most 20 keys counted for a change
over many rows):

| Surface                                       | What it says                                                                                 |
| --------------------------------------------- | -------------------------------------------------------------------------------------------- |
| The drawer's edit form                        | "12 memories rest on this; saving new wording flags them."                                   |
| Delete, in the drawer, Duplicates and Profile | "12 memories rest on this and will be flagged."                                              |
| Restore a version                             | "12 memories rest on this key; restoring text other than what they stood behind flags them." |
| Each side of a conflict                       | "12 memories rest on this"                                                                   |
| **Accept selected** in Conflicts              | how many rest on the memories the decisions retire                                           |
| A near-duplicate merge                        | how many rest on the memories it deletes                                                     |
| **Forget memories**                           | how many rest on the rows it retires                                                         |
| A Repairs rollback                            | how many rest on the rows it changes                                                         |

A count that is not known when a confirm opens is left out rather than waited for, except
in a Repairs rollback, which reads its count before its confirm opens. A namespace with no
watched edge reads no count.

### Kinds and the Why section

A memory recorded as a requirement, hypothesis or experiment, and a decision while it is
set aside, is served with its kind and status (`kind_state`). Its drawer shows them as one
badge beside the key, such as **hypothesis · refuted**, followed for a refuted hypothesis by
its label, "(refuted by exp:latency-run, 14 Dec)". A set-aside memory's words follow its
status under Metadata: `Active · set aside: a premise changed, "hyp:x", 15 Dec`, followed
by **Restore**, which asks "Bring decisions/ledger back?" and takes the set-aside away
(`memory.set_aside` with `restore`): the status stays, the notes the set-aside raised on the
memories resting on it clear, and the notes it settled on this memory show again. On the
Memories page, in the list and in a search, a refuted or set-aside memory carries the same
label as a badge, so a memory nobody pursues any more never reads as current. A memory of
no kind, and a decision that is not set aside, carry no badge: a decision's stage is its
status.

The drawer's **Why** section, closed by default, reads the memory's chain when it is
opened (`memory.chain`, three edges out): what the memory rests on and the evidence for and
against it, one sentence per edge, newest first, each end with its kind and status:

> exp:latency-run (experiment, done) refutes hyp:ledger-latency (hypothesis, refuted): "p99
> rose to 80 ms with FINAL" (14 Dec, alice).

Each sentence ends with **Open**, which opens the memory at the far end of the edge.
**Show what rests on it** turns the section to the memories that rest on this one, under
the heading **What rests on it**; pressed again, it turns back. Suggestions nobody accepted
are listed apart under **Suggested (not accepted)** and are never drawn as an edge. A
linked memory the reader cannot read, or one that does not exist (deleted, or linked before
anyone wrote it), is counted and never named, and the count does not say which:
"2 linked rows you cannot read or that do not exist", or "The only links lead to rows you
cannot read or that do not exist (2)." when no other memory links. With no link at all the
section says "Nothing this rests on yet." or "Nothing rests on this yet.", and a chain
longer than one answer ends with "Showing part of a longer chain; open a row to follow it
further." A memory with no live row, such as one opened from **Recently deleted**, says
"This memory has no live row, so it has no chain." A failed read says "The chain could not
be read." with the reason and **Retry**; a server a release behind answers that it does not
know the operation, and its list entries carry no badge.

### Skills

**Skills** (`/skills`) lists the [skills](skills.md) in the header's namespace by default. Choose **All namespaces** to include skills from your other namespaces. Each row names the namespace that owns the skill. Skills built into the server appear under their own heading, which links to
[skills without the plugin](integrations/standalone-skills.md). A built-in row shows its
name and description. A namespace's row also shows its namespace, its state (**Published**,
**Not published** or **Archived**), the revision that is served, when it last changed, and
**Draft** when it has an open draft. The server lists every skill of a namespace
to its writers. Any other reader of the namespace sees its published skills, each as the
revision that is served, and no draft. The Documents page's empty state and a procedural memory's
drawer link to the page.

A draft can also be started from memories. **Start a skill draft**, in the drawer of a
procedural memory and on the **Startup budget** and **Pins to remove** cards of the Review
queue's Curator tab, opens the editor of a new skill of the namespace on a text the server
built from those memories, with each of them as the draft's evidence
([start a draft from memories](skills.md#start-a-draft-from-memories)). The editor opens
over the drawer or the tab, and nothing of a memory is put in the page's address. The
control stays in view when it cannot be used, with the reason.

The toolbar searches names and descriptions and shows the server's count of the skills that
match: "73 skills", or "50 of 73 skills" while the list shows fewer than match. **Load
more**, under the rows, reads the next page with the same search and filters and adds its
rows; a change of the search, a filter or the header's namespace starts again from the
first page. When a later page cannot be read, the rows stay and **Retry** reads that page
again. The filters are sent with the read: all your namespaces or the header's alone, a
state, **Has draft**, and **Built into this server**. When the server left some of
your namespaces out of the read, the toolbar says how many. On a server that runs without
sign-in, the empty state says that a skill saved there stays a draft until an administrator
publishes it with a token.

Above the list, the page names the namespaces whose published skills your sessions are not
[listed](skills.md#what-a-session-is-listed): you can read them and have not opened them.
Picking one in the namespace picker takes it up.

A row opens the skill's own page. Its address (`?skill=builtin/<name>`, or
`?skill=<namespace>/<name>&revision=<n>` for a namespace's skill) reopens the page after a
reload, from a copied link and with Back. A row whose draft waits opens that draft on
**Changes** (`&tab=changes`) for an administrator of the row's namespace, whichever
namespace the header shows; a skill that holds one revision has no **Changes** and opens on
**Files**. The page shows the server's notice, the
description, and `SKILL.md` as stored. **Rendered** draws the text's emphasis, lists, tables
and code; a link or an image in it shows as written, and nothing is fetched. The **Files**
tab lists every other file with its size, and a file's text is read when the file is
picked. **Download**, beside `SKILL.md` and beside each file, saves the file as the
server stores it, under the file's own name and with no lock file. An address that names
no skill the server holds, or one you may not read, shows one not-found state. The
**Source** row says [where the text of the revision shown lives](skills.md#where-a-skills-text-lives)
(**Built into this server**, **Repository-backed** with the repository, path and commit its
save declared, or **Loom-managed**) and how that text changes. A built-in skill is the server's, so its page stays open when the
header's namespace changes, and is read again under the new one.

A namespace's skill opens at the revision its address names, and at its latest revision
when the address names none. Its page adds the skill's state, the revision with its own
state and when it was saved, its author and its contributors. The text of a revision that
is not published has a notice to read it for review only. Approval by itself does
not publish the text. A reader who may not write to the namespace opens the published revision,
or by its number one that was published before it. That page does not say when the
revision was saved: a skill's history is its writers'.

A namespace's skill page opens with **In the session listing**: the line a session's
context lists the revision by, how many of the description's characters the line carries,
the whole description, how a listing chooses among skills, and how many published skills
of the namespace can be listed. A skill kept out of the listing reads **Not listed: reached
by name only**. The editor shows the same line under the text once the text is checked.

The page names each [state](skills.md#a-namespaces-skills) in its own words. A draft is
**Draft** and a rejected revision is **Sent back**, as the button that rejects
it reads. The notice above a sent-back revision's text is the server's, with one word
changed: it says the revision was sent back, where the server's notice says rejected. A
**Superseded** revision was replaced by a newer published one, and a **Withdrawn** one was
published before the skill was archived. A skill that is **Not published** says, while
its open draft is shown, what it waits for: an administrator signed in as a person, or
you, when the server answers that you may publish it yourself. A draft that was sent back
waits for nothing, and says nothing. When the server
says the draft shown [may have nobody to publish it](skills.md#when-a-draft-may-have-nobody-to-publish-it),
the **State** row prints why and what fixes it in place of that line: the server runs
without sign-in, or no other administrator of the namespace holds a grant. A revision that
declares a source shows the repository, the path and the commit, marked as declared by the
author: Loom did not fetch it.

A namespace's skill that is **Published** has a **Get it** tab, for every reader. It
names the two routes to the skill. A client connected to Loom runs nothing: a session
that reads the namespace on this server is offered the skill. A client that reads a
skills folder and does not load Loom's context gets the files from
[`loom skill pull`](skills.md#pull-a-skill-to-a-folder); the tab shows the commands with
the address of the server that served the page and the skill's name. The tab says that
Loom does not see which skills a client loads, and to use one route per client.

The **Fetches** tab shows [which revisions were fetched](skills.md#see-which-revisions-were-fetched)
from the server (`skill.usage`), for a published skill to every reader and for any other
skill to its writers. It prints the server's own sentences: what the skill's counts say,
then what every count means and what Loom cannot see. Between them a table has one row a
revision that was fetched: the sessions and the principals that fetched it, each as "at
least" a number, when it was last fetched, and its looks. A look is a read from the
dashboard, the assistant or a command that shows a skill; it is shown and never counted
as a fetch. For an administrator of the namespace the tab adds **Who fetched**: each
principal that read a revision, between which times, over MCP or over HTTP (the command,
an SDK or a job), and under which consumer. That read is made for an administrator alone.
A look is listed there with the fetches, and its line says "looked at" where a fetch's
says "fetched". Of a fetch the tab says "fetched" and no more: Loom does not know whether
a session followed the text.
The tab's window buttons, a group named **Time window**, count the fetches of the last 7,
30 or 90 days, 30 as the tab opens.
Under the fetch counts, [Served revisions](#served-revisions) lists the runs that read each
revision and their grades, from the read record. Under the tab, for a skill of the
header's namespace, **Runs that were served this** opens the Runs page on
[the runs that were served the skill](runs.md#the-runs-an-item-was-served-to).

A skill that is stale carries a label, on its row of the list and beside its name on its
page, with one line that says what the label means. Writers see **Draft over 14 days old** when a draft has been open that long. **Draft evidence gone**: a
draft names evidence that no longer exists, so it cannot be published; save it again
without that evidence. Shown to a writer. **Names an unknown
operation**: the published revision names an operation this server does not serve.
**Original changed**: the original skill now serves another revision; copy it again to
take the new text, or keep the skill as the namespace's own. **Original gone**: the
original skill is no longer published, and the skill stays as the namespace's own. The
two labels of a fork are shown to a reader of the original's namespace. The
list reads the labels of the header namespace's skills in one request, only while it shows
a skill of that namespace; rows of your other namespaces carry none. On a server that does
not serve `skill.usage` the tab says so in one line and no label shows.

To a writer of the namespace the page is also the review of the revision it shows. It adds
the last decision on that revision (who decided, when, and the note they left) and three
tabs beside **Files**:

- **Changes** compares the published revision with the latest one, or the revision picked
  in **History** with the latest one. A summary comes first: whether the description and
  `SKILL.md` changed, and which other files were added, removed, changed or left as they
  were, by the file hashes the server answered. A file's lines are compared when the file
  is picked. A file of more than 1,500 lines in either revision is shown whole on both
  sides with no line marked, beside the [`loom skill diff`](skills.md#review-a-draft)
  command that compares it. With nothing published, every file is listed as new. On an
  archived skill, which serves no revision, the tab says so and **History** picks the
  revision to compare. A side that cannot be read shows the error, with a retry. The tab
  is absent for a skill that holds one revision. A reader below `writer` gets the tab on a
  superseded revision, compared with the published one.
- **Checks** lists the operations the revision named when it was saved, and what a check
  of its files finds **Worth a look** when the tab opens. An operation this server's build
  holds also says the least role a call needs ("needs writer"), carries **Not served over
  MCP** when MCP does not serve it, and names the toolsets that list it after "in
  toolsets:".
- **History** lists every act on the skill, newest first: each save, publish, sending
  back, archive and delete, with who did it, when, and the note. **Compare** on a revision
  opens **Changes** between it and the latest one.

Under the tabs, a revision that [names what it was built from](skills.md#name-what-a-draft-was-built-from)
has an **Evidence** section, for every reader the revision is shown to. It lists each
entry in a namespace you can read: its position in the revision's list, **Memory** or
**Run**, the namespace, the id, and **Available** or **Gone**. An available entry of the
namespace the header shows has **Open memory**, which opens the memory in the drawer or
says that it can no longer be opened, or **Open run**, which opens the run on the Runs
page. An entry of another namespace, and a gone entry, has no link. Entries in namespaces
you cannot read are not listed: the section says how many there are and names the
revision's contributors, who could read them when they saved it. A revision that names no
evidence has no section.

Use **Decision** to review a draft.

- **Approve** records your review and leaves the draft open. A writer can approve a
  teammate’s work. An administrator’s approval also lets the author publish the exact
  revision. A new revision needs a new approval.
- **Publish** serves the revision to every reader of the namespace. A publish is not
  undone, so it asks first ("Publish revision 3 of deploy-notes?"), with the focus on
  **Cancel**. When you saved part of the revision and the namespace does not require
  independent review, the question explains that you can publish your own work. The
  audit log records this as self-publication. It sends
  the content hash of the answer the page drew, so a draft that changed
  after the page was read is not published. Above the button stands who can read the namespace: the grants in force on
  it, each subject with its role.
- **Send back** rejects the draft that waits, with a note that says why. The revision
  stays, and what readers are served does not change. A send back that fails while the
  skill is as the page drew it (the namespace is busy with another write, the connection
  dropped, the server refuses the note) keeps its dialog open with the error and the note,
  to send again.
- **Publish** is available to a signed-in administrator or to an author with an
  administrator’s approval. You can publish only the latest draft. A service account
  that administers the namespace can still use **Send back**.
- With **Independent review** enabled, another administrator who did not contribute
  must approve or publish the revision. Choose **Settings…** to inspect the rule.
  Closing the settings reads the skill and rule again. If the rule cannot be read,
  the page explains that another administrator can approve or publish the draft.
- When the server says no other administrator of the namespace holds a grant, the section
  prints that sentence under its heading, as the **State** row does, with **Members…**,
  which opens the namespace's members to grant the admin role to a second person. Closing
  the dialog reads the skill again, so the line goes once a second administrator holds a
  grant. For anyone but an administrator of the namespace the button stays in view and
  says that only an administrator of the namespace grants roles. The sentence is a hint
  read from the grants: **Publish** and **Send back** are offered as without it. On a
  server without sign-in the reason beside **Publish** is the server's sentence for the
  draft.
- The server decides who publishes. When it refuses a decision, the page reads the skill
  again and shows the server's words under the **Decision** heading, or above the text
  when the revision has no decision left. After a decision or a refusal the keyboard's
  focus is on the **Decision** heading, or on the page's heading when the revision has no
  decision left.
- A draft that declares a source, over a published revision that declares none, is marked:
  publishing it replaces text that was edited in Loom. A draft that declares none, over a
  published revision that declares one, is marked too: publishing it makes the skill
  Loom-managed, and the declared repository no longer matches it.
- A revision that names an operation or a tool this server does not serve says so above
  **Publish**, with the names: a session that follows the skill is told to call them.
  **Publish** stays available, because a skill may name an operation of another server
  version or a tool of its host, and **Checks** lists every operation the revision names.
  The confirmation of a publish says how many such names the published revision holds. A
  revision that names operations MCP does not serve says how many above **Publish** and
  points to **Checks**.
- A draft that names evidence which no longer exists says above **Publish** that it
  cannot be published and to save it again without that evidence. The warning shows when
  an entry listed under **Evidence** is **Gone**, and on the draft that waits when the
  skill is labelled **Draft evidence gone**, which also covers entries you cannot read.
  **Publish** stays available: the server decides, and its refusal names the positions of
  the gone entries and the contributors to ask. While that refusal shows, the warning does
  not.

**Archive…**, in a row's menu and on a skill's page, stops a published skill being served;
its revisions stay. The confirmation lists who can read the namespace and says what
publishing the skill again takes: a human administrator, one other than the contributors
of its latest revision where the namespace requires independent review. It takes a **Note (optional)** of at most 500 characters, which
**History** shows with the archive. It also says that pulled copies stay where they are:
an archive does not reach a folder a pull wrote. An archived skill's page says the same,
and offers no restore. **Review revision N to publish** opens its latest revision with
the same decision, so the text is read before it
is served again, and the page says when that revision was never published. A contributor
of that revision is shown the reason in place of the button, unless they administer the
namespace as a person and its review rule is off: then they are offered the review too.

**Copy to namespace…**, in a row's menu and on a skill's page,
[forks](skills.md#fork-a-skill-to-another-namespace) a published skill into a memory
namespace you write, as a draft there.

- The control stays in view where it cannot be used and says why, the first that applies:
  only a published skill is forked, your namespaces are still loading or could not be
  read, or you write no other namespace. A built-in skill's page shows it too, with the
  reason that a built-in skill is not forked and a link to adding a skill of your own
  beside it. A built-in row of the list has no menu. A page read at a past time shows
  **Edit** alone, unavailable.
- The dialog offers the memory namespaces you write other than the skill's own, the
  header's first. On opening it reads the original's published revision and checks its
  files under the original's namespace. Each line that writes the original's namespace
  out by name is listed, with what a session of the namespace picked would be told, and
  `{{loom.skill_namespace}}` as the way to name the namespace that holds the skill. A
  read that fails shows the error with **Retry**.
- For the namespace picked, the dialog says who reviews the draft there, then what the
  fork does: nothing more when the namespace holds no skill of that name; which revision
  the fork replaces, and that lines the namespace added are removed, when it holds other
  text; that the draft records where the text came from when it holds the same text; and
  that there is nothing to fork when its latest revision holds the text and records the
  original.
- **Copy** works once a namespace is picked and the three reads have answered. It names
  the latest revision of the target that the dialog showed, 0 for a namespace that holds
  no such skill, and sends the dialog's **Note (optional)**, at most 500 characters,
  which the draft's **History** shows with the save. A saved copy selects the destination namespace and opens the draft's page. The original stays in place. A conflict says which revision the
  target is at and that nothing was saved; the dialog reads the target again, and the
  next press names the revision then shown. The server's refusals and errors show in the
  dialog in the server's words, and nothing is sent again by itself.
- A fork's page has a **Copy** row: the original and its revision, with a link to the
  original's page, while the revision holds the original's text; that the text changed
  since it was forked, once it differs; or that the original is in a namespace you cannot
  read. A draft whose text changed since it was forked carries a warning in **Decision**,
  beside **Publish**: review it as the namespace's own text.
- A fork labelled **Original changed** shows **Copy the latest published revision** under
  the label's line, to a reader of the original's namespace. It opens the same dialog
  with the fork's own namespace fixed, and names the latest revision the page shows, so a
  draft saved since the page was read gives a conflict. The dialog says so before the
  press, in place of what the fork replaces: the revision the namespace is at, the one
  the page showed, and that a fork made from it saves nothing. After the fork the page reads the
  skill at its latest revision and opens **Changes**: the new draft against the published
  revision. Lines that were only in a replaced draft show when that draft is picked in
  **History**.

**Check a folder** reads a folder picked in the browser and asks the server which
[package rules](../architecture/skills.md) it breaks. The server stores nothing.

- A path with a part that starts with a dot, and a `__MACOSX` folder, is not sent. The
  answer lists what was left out.
- A file that cannot be read, is not UTF-8 text or holds more than 400,000 characters
  stops the check and is named, and nothing is sent. So does a folder of more than 256
  files.
- The answer has three lists: **Refused** (the rules the folder breaks), **Worth a look**
  (what a reviewer may want to read) and **Operations it names** (an operation the
  server's build does not hold is marked; one it holds says the role a call needs,
  whether MCP serves it and the toolsets that list it, as on a skill's **Checks** tab).
  The name, the description and the content hash the folder declares follow.
- A finding that has a section on the [skills page](skills.md#check-a-folder) links to
  it with **What to do**, here and on a skill's **Checks** tab.
- A folder with no refusal is a package Loom accepts. The check does not say whether the
  folder's text is safe to follow.

**New skill** and **Edit** open the editor for `SKILL.md`. **Import a folder** offers
the same publishing choices. Check the namespace in the dialog. **Edit** uses the
skill's own namespace even when the header points elsewhere.

- In a private namespace where you're the only person, choose **Publish** to make
  the skill available to sessions or **Save draft** to finish it later.
- In a shared namespace, an administrator can **Publish** or **Send for review**.
  Sending saves a draft in the review queue. It sends no personal notification.
  The author can still publish it later.
- A writer can **Approve** a teammate's draft. The Decision section lists each
  reviewer. A peer approval records feedback. An administrator can publish now
  or approve the revision so its author can publish later. Editing starts a new
  revision with no approvals. If the namespace explicitly
  requires [independent review](skills.md#review-a-draft), an administrator who
  contributed to the draft needs another administrator to approve or publish it.

**Publish** asks you to confirm the skill and namespace, then saves the files and
publishes the checked revision. If publication fails after the save, open the
saved revision to see its status. You can also open a draft on **Changes** to
publish it later. Publishing makes the skill available to sessions. A local
installation and a scheduled job each need separate setup.

- **Edit** opens the skill's latest revision and says who saved it and when. The save
  names that revision, so it never replaces one its author did not see.
- The text is checked when the editor opens and 0.4 seconds after the last keystroke. The
  three lists of the check show under the text, the first named **Blocks saving**. You can save or publish only after the current text passes the check. A
  new skill's starter text, whose `name` and `description` are empty, is not checked: the
  editor asks for them until the text changes.
- The skill's other files are saved with the text, unchanged. They change through
  **Import a folder**.
- Once the revision names evidence or an entry is added, **Evidence this draft cites**
  has one checkbox for each of the revision's entries in a namespace you can read. An
  available entry is checked, and unchecking it
  leaves it out of the save. A gone entry is unchecked and cannot be checked: a draft
  cannot cite a row that does not exist. The save sends the checked entries and the
  added ones. While the
  latest revision is not the published one, the same text with fewer entries is stored as
  a new revision, which is how a draft that evidence blocks is saved again without it;
  over the published revision it stores nothing. Under the
  group it says how many entries are in namespaces you cannot read and how many no longer
  exist: a save from the editor carries neither. A server one release behind stores the
  draft without its evidence, and the confirmation says so.
- **Cite a run or a memory…**, under the group, opens one row: **Run** or **Memory**,
  its id and **Add**. An added entry is in the namespace that holds the skill and is not
  read before the save; the group lists it with **Remove**. A draft cites at most 50
  entries, an entry the draft already cites is refused in the row, and an id typed and
  not added prevents saving or publishing. When the server finds no such row, the entry
  says "No run with this id in this namespace. Nothing was saved.", or the same of a
  memory. The editor sets no source for the skill.
- **Note (optional)** takes at most 500 characters on what the revision changes and why.
  **History** shows it with the save.
- When the skill's latest revision is not the one your text started from, nothing is
  stored: someone saved or deleted a revision in between, or a new skill's name is already
  held. The editor shows the latest revision beside your text to merge, and the next save
  names it. With no revision left, the next save starts the skill as a new one. A draft
  started from memories keeps those memories as its evidence, and the editor says how many
  entries the latest revision cites that the save leaves out.
- A text saved on top of a revision must keep that skill's name.
- A save the server refuses, such as a namespace at its limit of skills, shows the
  server's reason and keeps the text.
- Closing the editor with unsent text, or with an entry unchecked, asks first, and so
  does leaving the page. The browser keeps no draft: work kept between sittings lives in a
  folder.

**Import a folder** reads a folder as **Check a folder** does, checks it, and names what a
save would do: start a new skill, or save a draft on top of the latest revision, with who
saved that revision and when, and who publishes the draft. You can save or publish once
that is read. The import sends the original files with the dialog's
**Note (optional)**, which is the editor's. An import sends no evidence: when
the revision it replaces cites entries, the dialog says how many and that an imported
folder cites none. **New skill** and **Import a folder** save to the namespace in
the header.

**Delete…**, in a row's menu and on a skill's page, deletes the skill and every revision it
holds; **Delete this revision**, on a skill's page, deletes the revision shown. The
confirmation names the skill and how many revisions it holds, or the revision and whether
it is the served one, and says that the audit log keeps its rows. The answer says what was
deleted and whether the text has left the server's table: **Removal started** with **Check
again**, which asks once more, or that no text is left. [Skills](skills.md#delete-a-revision-or-a-skill)
describes what a delete removes and how often a namespace may delete.

The list, a built-in skill's page and **Check a folder** need `viewer` on the namespace
the header selects. A namespace's skill is read in its own namespace: every revision by a
writer of it, what was published by any other reader.
**New skill** and **Import a folder** need `writer` on the header's namespace, **Edit**
needs `writer` on the skill's namespace, **Copy to namespace…** needs `viewer` on
the skill's namespace and `writer` on the one picked, and the deletes, **Publish**, **Send back** and
**Archive…** need `admin` on it; a control your role cannot use stays in view and says the
role it needs. A collection, a repository and a
tracker hold no skill: with one in the header the page says so and offers no way to write
one. A server that does not serve the skill operations, as a replica of the earlier build
during a [rolling upgrade](../architecture/rolling-upgrades.md), shows one line saying
skills are not available, with no action.

### Clean up

**Clean up** (`/clean-up`) is the second tab of Memories. It lists the memories the
[clean-up report](memory/retention-and-erasure.md#prune-what-is-never-read) names, in its
three groups: **Misleading**, **No use reported** and **Not served**. Each heading has the
group's count and lists 50 memories, with **Load more** for the rest. A row shows the key,
why it is listed, the last day it was served and what it was written from, as a link when
that is a conversation, a run or a web page. The key opens the memory's drawer. To keep a
memory, open it and press **Verify**: it then leaves the list until its text changes.

Every reader of the namespace sees the tab. The two actions need the writer role, and a
token that reads the whole namespace. Nothing is selected when the page opens, and a
group's **Select all** takes the rows on screen. Both actions ask first and change a memory
only while it is still at the version listed:

| Action               | What it does                                                                                                                                                                                                  |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Expire**           | The memories leave search and recall at once. Each can be restored for 14 days from the Memories tab's **Recently deleted** status, where one the expiry sweep has not deleted yet has the badge **Expired**. |
| **Lower confidence** | The confidence is halved, so search ranks the memories lower. They stay on the list, and the page does not take them again until it is left.                                                                  |

The page then says how many it changed and how many had changed since they were listed and
were left. In a namespace that removes memories by age the page says so in place of
**Expire**. While fewer than 90 days of reads are kept, **No use reported** and **Not
served** say since when Loom keeps them. A group that could not be read says so and offers
**Retry**. Against a server that does not serve the report, as a replica of the earlier
build during a [rolling upgrade](../architecture/rolling-upgrades.md), the page says clean
up is not available yet.

A namespace's admin can have Loom do this once a day: **Clean up automatically** on the
**General** tab of its settings is **Off**, **Misleading only** or **Misleading and no use
reported** ([automatic clean-up](memory/retention-and-erasure.md#automatic-clean-up)). Where
memories are removed by age it cannot be turned on, and the control says why.

### Copy rules

**Copy rules** (`/copy-rules`) is the fourth tab of Memories. It lists the
[copy rules](namespaces-and-sharing.md#copy-rules) stored in the namespace the header
selects, one row a rule, and reads them once when it opens. A copy rule is the namespace's
saved criteria for proposing memories to it from another namespace of the org: a run proposes
each new memory the rule selects, for review, and writes no live copy. A stored rule
copies nothing, approves nothing and gives nobody access to the source. The page says so
above the list, names the namespace, and points to **Copy live to namespace…** in a
memory's **More** menu for one live copy now. A rule is evaluated when someone previews
it, when its owner runs it, and on the schedule its owner turned on.

| Column   | Shows                                                                                                                                                          |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Rule     | The rule's name. A rule keeps it.                                                                                                                              |
| From     | The namespace the rule reads. A rule keeps it. A viewer who cannot read that namespace reads **withheld**.                                                     |
| Selects  | The conditions in words, such as "key starts with runbooks/; pinned". A memory is selected when it meets every one.                                            |
| Owner    | The person who saved the rule.                                                                                                                                 |
| Revision | A number that rises by one each time the conditions change. Enabling or pausing a rule does not change it.                                                     |
| Schedule | A **Run on a schedule** switch for the rule's owner. Anyone else reads the schedule in words. Under it, what the rule's last run did and when the next is due. |
| Enabled  | A switch for the rule's owner. Anyone else reads **On** or **Paused**.                                                                                         |

A rule whose conditions the server cannot read, such as one a later build saved with a
condition this build does not know, says so in place of its conditions. It shows its state
and its schedule as text, and it can be deleted but not switched or revised.

| Action                                    | Who                                                                 |
| ----------------------------------------- | ------------------------------------------------------------------- |
| See the rules, their schedules and runs   | Every viewer of the namespace.                                      |
| **Add copy rule**                         | A writer of the namespace. The rule is theirs, and is saved paused. |
| Enable, pause, **Revise**                 | The rule's owner, while a writer who can read the rule's source.    |
| **Preview**                               | A writer of the namespace who can read the rule's source.           |
| Run a previewed rule                      | The rule's owner, signed in as a person, while the rule is enabled. |
| Schedule a rule, or turn its schedule off | The rule's owner, while a writer and while the rule is enabled.     |
| See the past runs                         | Every viewer of the namespace.                                      |
| **Delete**                                | The rule's owner, while a writer, or an admin of the namespace.     |

An action you may not take stays in the row's menu, unavailable, with its reason. The
server stores a rule only for a signed-in person, so a service account's save is refused
and the dialog shows the refusal.

**Add copy rule** opens a dialog for the rule's name, the namespace to read and the
conditions. The name is lower-case letters, digits, `_` and `-`, at most 64 characters.
**From** offers the namespaces you can read, without this one and without collections;
the server decides whether the source may be read. When your namespaces cannot be read,
**From** says why and offers none. The conditions are a type, a key prefix, tags a memory
has all of, tags it has any of, pinned only, verified by another person only, a number of
days since the last update, an agent, and **Served to at least (readers)** with **in the
last (days)**: the memory's current text was served to that many readers other than its
writer, 1 to 20, in that many days, 1 to 90. Give both numbers, or leave both empty. A
rule needs one of the first six: the days, the agent and the served-to numbers only
narrow it. **Type** offers `semantic`, `preference`, `procedural`,
`decision`, `reflection` and `episodic`. A rule may name any other type except `profile`
and `definition`: save that rule through the API, an SDK or the CLI, and **Revise** keeps
its type. A key prefix and an agent are saved as typed, with a space at either end kept. A
refusal is shown on the field it is about: a source you cannot read under **From**, a name
another person's rule holds under **Name**, and read receipts turned off under the
served-to numbers.

**Revise** opens the same dialog with the name and the source fixed. Before a save that
changes the conditions, the dialog names the revision the rule rises to. A save keeps the
rule enabled or paused as it was. For a rule that holds a schedule the dialog says that
editing the conditions turns the schedule off. **Delete** asks once and deletes the rule
alone: the memories it already copied stay.

**Preview** opens a dialog that evaluates the rule and writes no memory. It shows what a
run would do, and a count of zero has no line:

- How many memories would be proposed to the namespace's reviewers, or that there is
  nothing new to propose.
- How many the namespace already holds an unchanged copy of.
- How many wait because the rule holds 25 undecided proposals at most.
- How many are held back, with the count for each reason.

Under the counts the dialog says that everyone who can read the namespace can read a
proposal before it is decided, with **See who can read it** opening the namespace's
members, and that an administrator accepts or rejects each proposal in the review queue, one
other than the rule's owner where the namespace requires independent review. A table lists the first 200 memories, each with its key, its
agent, the first eight characters of its content hash and its outcome. A highly sensitive
memory shows no hash. A memory the namespace already holds is counted and not listed. The
dialog shows keys and hashes and no memory text. A rule that selects more than 1,000
memories is counted up to the first 1,000 with a warning, and cannot be run until its
conditions are narrowed. A refused preview, such as one of a source you cannot read, shows
the server's reason.

| Outcome                                                         | The memory                                                                         |
| --------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| Would be proposed                                               | A run would write it to the namespace as a proposal.                               |
| Proposed                                                        | The run wrote it as a proposal.                                                    |
| Already proposed and undecided                                  | Is a proposal of this rule nobody has decided yet.                                 |
| Waits for room among undecided proposals                        | Is over the 25 undecided proposals a rule holds. A later run proposes it.          |
| The copy here and the source differ. The copy is kept as it is. | Has a copy here, and the source or the copy changed since.                         |
| No longer selected. Its copy stays.                             | Has a copy here the rule proposed, and the rule no longer selects its source.      |
| The key is used here by another memory                          | Has the key of another memory here, or of an earlier memory of this evaluation.    |
| Its copy was deleted here                                       | Was copied and the copy deleted, and the source has not changed since.             |
| Its copy was rejected here                                      | Was proposed with this text and a reviewer rejected it.                            |
| Awaiting review in the source                                   | Is itself a proposal in the source, or a rejected one.                             |
| Not current in the source                                       | Is superseded, conflicted, a duplicate, expired or not active in the source.       |
| Marked highly sensitive                                         | Is graded highly sensitive in the source.                                          |
| Redacted                                                        | Is redacted in the source.                                                         |
| Profiles and definitions are not copied                         | Is a profile or a definition.                                                      |
| Already a copy from another namespace                           | Is itself a copy.                                                                  |
| Changed while the rule ran. The next run looks again.           | Changed in the source between the evaluation and the write.                        |
| Blocked by a guardrail of this namespace                        | Has a text the namespace's guardrails refuse.                                      |
| The key here is locked                                          | Has a key that is locked here.                                                     |
| Could not be written. Run again to retry.                       | Failed to write for another reason. A later run tries it again.                    |
| Held back for a reason this dashboard does not know             | Has an outcome a later build of the server names. It is never counted as proposed. |

The dialog's one primary button runs the rule at the revision the preview answered, and
its label names the count: **Propose 12 memories**. It is unavailable, with its reason,
to anyone but the rule's owner, while the rule is paused, when the rule selects more than
1,000 memories and when there is nothing new to propose. After a run the dialog shows how
many memories were proposed, how many could not be written and how many were held back,
with the run's rows; an administrator of the namespace also gets a link to the review
queue's proposals. When the rule was revised or paused after the preview, the run is
refused, the dialog says the rule changed and offers **Preview again**, which reads the
rule and its preview again. A run sent while another run of the rule is writing asks you
to try again in a moment, and any other refusal shows the server's reason; the preview
stays on screen. A replica that only previews, as one of the earlier build during a
[rolling upgrade](../architecture/rolling-upgrades.md), answers a run with a preview: the
dialog says nothing was proposed and to try again in a moment. The page has no control
that accepts or rejects a proposal: the Review queue's Proposals tab does that
([the Review queue](#the-review-queue)).

**Schedule** holds the owner's **Run on a schedule** switch, over the line "Runs propose;
an administrator accepts". Turning it on opens the preview with one primary button,
**Save schedule**, in place of the run. Under what the preview answered, the dialog has a
**Run on a schedule** checkbox, ticked as it opens, over the schedule's fields:
**Every**, a number, and **hours** or **days**. The interval is 1 hour to 30 days, one
day as the dialog opens, and a value outside it reads "Enter 1 hour to 30 days.". The
button stores a [schedule](../architecture/copy-rules.md#schedule) at that interval for
the revision the preview answered and runs nothing. With the checkbox unticked the fields
leave, and the button stores no schedule and closes the dialog. The button is unavailable
until the preview answers, after a refused preview and
for a rule that selects more than 1,000 memories, and it is available when there is
nothing new to propose: a schedule is for what matches later. A consent the server refuses
stores nothing, the switch stays off and the dialog shows the server's reason: the rule
changed since the preview, the deployment does not require sign-in, the owner's sign-in is
revoked or deactivated, the owner's access to either namespace is not by a grant, a
namespace is restricted, or the access check could not be made. A replica of the earlier
build during a [rolling upgrade](../architecture/rolling-upgrades.md) stores no schedule:
the dialog says nothing was scheduled and to try again in a moment. Turning the switch off
saves at once, with no dialog.

Under the switch the row says the interval in words: "Runs daily", "Runs every 3 days",
"Runs every 6 hours" or "Runs every hour", whichever surface set it. A stored interval
has no edit control: the owner turns the switch off and on again, which opens the preview
with its fields at one day, whatever the rule held. Enabling, pausing and **Revise** send
no schedule. A paused rule keeps its schedule: it adds "; paused" to those words, as in
"Runs daily; paused", and its switch is unavailable until the rule is enabled. A paused
rule that holds no schedule reads "Enable the rule to schedule it." under its
unavailable switch. Anyone but the owner reads the same words, or "Not scheduled", with
no switch.

Under the schedule every viewer of the namespace reads what the rule's last run did, and
when the next is due:

- "Not run yet; due" and a time, for a scheduled rule that never ran.
- "Last run", a time and "proposed" with a count, then "Undecided" with the rule's
  undecided proposals when that run ended. Writes that failed are counted on the same
  line.
- "Last run", a time and one of the lines below, for a run that waited, stopped or failed.
- "Last run by hand" in place of "Last run" when that run was the owner's own. A restricted
  namespace stops only a scheduled or requested run.
- "Next run" and a time. A due time that has passed reads "due now". A paused rule and a
  rule with no schedule keep their last run line and show no due time.

| Line                                                                                | The last run                                                                      |
| ----------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| Waiting: 25 proposals undecided. Decide some and the next run proposes more.        | Proposed nothing, because the rule held its 25 undecided proposals.               |
| Stopped: the owner no longer reads the source or writes here by a grant.            | Was refused: the owner lost a grant on the source or on this namespace.           |
| Stopped: the owner's sign-in was revoked or deactivated after they scheduled it.    | Was refused: the owner can no longer sign in.                                     |
| Stopped: a scheduled run never reads a restricted namespace.                        | Was refused: the source or this namespace is restricted.                          |
| Stopped: the rule selects more than 1,000 memories. Narrow it.                      | Was refused: a run never covers a part of what a rule selects.                    |
| Stopped: read receipts are off, so the served-to condition cannot be checked.       | Was refused: a condition on recorded reads cannot be checked.                     |
| Stopped: this server cannot read what the rule selects.                             | Was refused: the stored conditions hold one this build does not know.             |
| Failed: the owner's access could not be checked. It is tried again within the hour. | Failed while reading the owner's access.                                          |
| Failed. It is tried again within the hour.                                          | Failed for another reason. The server log holds it.                               |
| Stopped. The reason is shown to the rule's owner and to readers of the source.      | Was refused or failed, and the viewer neither owns the rule nor reads its source. |
| Stopped for a reason this dashboard does not know, with the code.                   | Has an outcome or a reason a later build of the server names.                     |

When the deployment makes no scheduled run
([the switch](../architecture/copy-rules.md#the-switch)), the page says above the rules
"Scheduled runs are turned off on this deployment. Schedules are kept.". The switch still
stores a consent, which takes effect when runs are turned on, and no due time is shown.

**Past runs**, under the rules, is closed when the page opens and reads nothing until it
is opened. It lists the previews and runs of the namespace's rules in the last 90 days
from the namespace's [audit log](observability/audit.md), newest first, 50 at a time with
**Load more**: when, the rule and its revision, by whom, the kind, and how many memories
were proposed, held back and failed. Kind reads "Preview", "Run" for the owner's own run,
"Scheduled" for a run the schedule started, or "Requested" for a run a service account
asked for. By names who asked for a preview and the owner on whose authority a run was
made; a requested run reads the owner, then "requested by" and the account. A preview's
count reads as what it would have proposed. The counts of a rule's source namespace go only to a reader
of that namespace: for anyone else the Held back cell reads "withheld", and so does the
Proposed cell of a preview, while a run's Proposed and Failed cells keep their counts,
which record what was written into this namespace. A record the dashboard cannot read
shows when and by whom alone. The list covers every rule of the namespace, a deleted rule's included, and has no
filter by rule. A namespace that holds no rule shows it under the empty state.

A repository index and a tracker namespace hold no copy rule: with one in the header the
page says what the namespace holds instead. A server that does not serve the copy rule
operations, as a replica of the earlier build during a
[rolling upgrade](../architecture/rolling-upgrades.md), shows one line saying copy rules
are not available, with no action.

### Documents

The Documents page (`/documents`) holds knowledge documents. Documents are files and
pages; a collection groups them and is what you share. A `/library` address opens this
page, with its query string. There a person can:

- add a file, which is uploaded for the server's extractor, badged beforehand with the
  format `knowledge.formats` says it is read as, and whose ingest is followed to the
  revision it publishes, with **Stop ingestion** (`knowledge.ingest_cancel`) while it
  runs; an audio or video file also takes its transcription options, the spoken language,
  speaker labels and words to recognise, which a server of the earlier build does not
  apply: the dialog then cancels the upload and says so ([audio and video
  uploads](knowledge.md#audio-and-video-uploads));
- add several files at once, picked or dropped, each its own document followed in a list
  with **Retry failed** and **Stop** ([many
  files](knowledge.md#many-files-from-the-dashboard));
- add a folder, which becomes a collection with its folders nested inside it; on My
  files or a namespace, the person picks a top-level collection or files kept with their
  folder paths ([a folder](knowledge.md#a-folder-from-the-dashboard));
- add pasted text, at the source URI typed or, left empty, at one made from the title;
  pasted Markdown's frontmatter `title` and `tags` fill those fields until they are typed
  in. The empty Documents page names the kinds of file the deployment reads
  (`knowledge.formats`); where it reads none, it says that a document is added by pasting
  its text, offers no drop target, and **Add document** opens on **Paste text**;
- preview and download a document and edit its metadata. The preview says how the
  document came in, by where its text is changed: **Uploaded**, **Added as text**,
  **Synced from** its source or **Mirrored from** its repository, and from a server that
  names no owner **Uploaded** for a document with a file, else **Added**. A document with
  no original file, such as pasted text, opens on its **Text**, which a file's preview
  calls **Extracted text**. **Rests on**, **Built from** and **Properties** are drawn only when
  the document names a decision, a source or a property;
- move documents with **Move to…** on a row or a selection (`knowledge.move`), to a
  collection the person adds to, My files or the namespace at the top ([moving
  documents](knowledge.md#moving-documents)); beside the tree, a row dragged onto a
  place, with the selection when it is in one, opens **Move to…** set to that place, and
  only the places **Move to…** lists take the drop;
- delete documents: the notice a delete raises carries **Undo** (`knowledge.restore`),
  which restores the document's last deleted revision, whichever delete retired it; a
  bulk delete's notice has none. The confirm of a delete, of **Move to…** and of
  retiring a source's documents says how many decisions mined from them would be
  retired or deleted for good and how many would stay because a person stood behind
  them (`knowledge.inspect` `decisions_of`; `knowledge.source.inspect` `decisions`), and
  a restore's notice counts the decisions it brought back;
- list a namespace's or a collection's deleted documents with **Recently deleted**, an
  icon at the end of the figures line (on a phone, in the **View** menu beside **Dates**)
  (`knowledge.list` `deleted_only`; on All documents it stays in view,
  unavailable with its reason): newest first, each with why it was deleted, by whom for
  a writer, and what a restore brings back of its decisions, with a search over the
  rows read and **Load more**. **Restore** brings one back; **Restore…** first says the
  source may delete it again, and **Let back in…** removes an excluded copy from its
  source's exclusion list. A moved document's **Restore** stays in view, unavailable: its
  reason names the place the move took it to, when you can read it, as the one it is
  restored or moved back from ([restoring a deleted
  document](knowledge.md#restoring-a-deleted-document)); under **Memories**, a mined
  decision retired because its document was deleted offers **Restore its document…**,
  which restores the document and the decisions retired with it, beside **Restore this
  decision only…**, and one deleted for good after a privacy removal of its document
  offers no restore;
- review the typed tables a document's file became from its preview's **Tables** and
  approve their column types (`knowledge.dataset_get`, `knowledge.dataset_approve`);
- find a passage inside the documents with **Find a passage** (`knowledge.search`): on a
  collection the server also reads the collections inside it that the person reads, which
  the panel's hint names when the Library lists one, the panel says how many it left out
  past the server's cap, and a hit of one of them says which one it is in; each hit is cited by its revision and place, in lines, a key, pages
  or slides, or rows, and opens its document. Beside its filters, a facets panel lists the
  [facet fields](knowledge.md#facets) the place's sources declare: each counted field's
  values with how many readable items that pass the filters hold each, a value that
  filters by itself, and a control by type for a field it does not count, under **More
  fields**. Every pick that no control shows is listed with a remove button: under a
  counted field, a bound set before it was counted; under a field it does not count, a
  value its range control cannot hold. A pick of a field the place does not declare, such
  as one kept from another place, is listed as not applied and is not sent, since the
  search would be refused for it. `?passage_facets=` holds the picks. A later page of the
  hits asks no counts and keeps those of the first. A field whose values are masked for
  you ([field classes](../architecture/sharing.md#field-classes)) is counted only once its
  count is turned on, lists its counts as text that filters by nothing, and has no filter
  control; a pick of it, such as one carried in a link, is not sent and is listed as not
  applied, since your access does not include the field's class, with a remove button. A
  person field is counted only once its count is turned on, and a place that denies
  [person grouping](namespaces-and-sharing.md#person-grouping) offers no person count.
  When a search is refused because another namespace it reads denies it, the panel stops
  counting person fields, says which fields it stopped counting, and searches again.
  Either way it names the namespaces where grouping is off and keeps each person field,
  but a masked one, as a filter.

Where the page is at least 1036 px wide (from a 1280 px window with the sidebar open;
**Ask AI** beside the page narrows it), a tree beside the documents lists where they can
be: **All documents**, the namespace picked at the top, **My files**, the person's
[collections](../architecture/sharing.md) nested as they sit (a button before each one
that holds others shows or hides them, which the browser remembers per person and org;
the one shown and its parents open by themselves), and **Shared with you**
(`collection.list`); **New collection** at its foot turns into a title field that says
where the collection goes: inside the collection shown when it is pressed, if the person
writes there, else at the top level. Under the field it says who reads it, in the words
**New collection** uses: one inside another inherits its grants, and one at the top level
belongs to the org, not to the namespace shown, and only the members its maker adds read
it. Narrower, a select above the list shows **All
documents**, the namespace or one of the collections, as a tree with each one's title
and description (its `col-…` address in **About this place**; a title shown twice
carries its address); `?collection=` names it (`?place=all` names All documents). At
every width the browser tab names the place shown.

**All documents** is one list of the documents of every place the person reads on this
page (the namespace at the top, **My files** and the collections, in the tree's
order), read in one `knowledge.list` call that names them in `namespaces`, up to the 101
places one call takes; the rest are said to be left out. Each row says where it lives,
as a link to that place, and takes its writes from that place's role: a row of a
collection the person only reads has no checkbox and its writes say why, and **Move
to…** takes a selection from one place at a time. What the read left out is said above
the rows, never as part of the whole: when the read is refused, each place is read alone
to name the ones refused (and any whose own read then failed, with **Read again**), and
the rest are listed; a place refused is left out of later reads, still named, until the
collections answer again (they are read again the first time a place is refused, and a
grant that had not reached the reading replica yet is then read); any other failure is
the list's error, with **Retry**. The figures line counts the places read ("4 of 5
places"), or only those read ("3 places read") while the collections could not be loaded
or their list stops early. From a server a release behind that reads one place per call,
the page says only the first is shown, and a **Load more** that server cannot continue
reads the list again from the top. Its **Add** adds to the namespace at the
top, else to **My files**.

On any other place, while something is searched, a choice under the search bar keeps the
search in **This collection** (**This namespace** on a namespace) or takes it
**Everywhere**, which reads every place, for the list and for **Find a passage** (the
places the list read, saying how many it leaves out; the panel stays open and asks again
when the scope changes), each row saying where it lives; All documents always searches
everywhere.

A collection's path from the top runs on one line above the list (beside the tree, it
ends with the collection's title): the collections above the parent folded into a dots
button, and the parent, each a link (a parent the person cannot read shows as a dots
button, which gives its address when tapped). A top-level collection's path is its title
alone: a collection is a place of its own, granted apart, and sits in no namespace, the
one picked at the top included. From 640 px wide the collections
inside the one shown sit as a row of folder chips above its documents (on a phone the
select lists them), and, where the tree is not shown, on **My files** and on a
namespace, below the documents **Collections** lists the person's own top-level ones
(and their own whose parent they cannot read), with **Shared with you** below them: the
collections the person reads or writes but does not administer (one inside another
shared with them shows inside it), each list naming the parents of a collection inside
another, in words for a parent missing from the list (`collection.list` names no owner,
so one shared as admin sits with the person's own, and the role is the token's: a token
capped below admin lists the person's own here too). Each list of places in the tree
shows its first fifty (the way to the place shown always among them), the chips and each
list below the documents their first six, and each Show more adds fifty; on a phone the
path is one back button beside the select, and the select, a tree, lists the collections
inside. On a code or tracker namespace, or none, the select lists only collections; with
no namespace at the top, the page opens **My files** (a token that is not a person's
has no files of its own: it stays on the top level, which lists the collections).

Under the path, a collection's header says who can see it, in words: the grants on it
and on the parents it inherits from, as far as the person can read them (`grants.list`,
[inheritance](../architecture/sharing.md#the-model)); **My files** say they are the
person's alone. The header then says whether the place is in the person's sessions
(`in_sessions`): a collection taken up gives the coding plugins' file hook its documents
that cover a file being read or edited (`collection.list`), and a namespace its guide
and pinned memories at session start (`namespace.list_mine`); one not taken up offers
**Take it up** (a visit, `namespace.mark_seen`), which the collection's menu also holds.
**My files**, which is in them wherever the knowledge search spans personal collections,
and **All documents** say nothing of it.

**Share**, beside **Add** (its icon alone on a phone), opens the collection's
members in place for its admins (`grants.*`), titled with the collection's title and
adding a member as a viewer unless another role is picked, with who else can see it through each
parent listed beneath them, read-only and linked to the parent; anyone else gets **See
who**, the same dialog with its controls unavailable. Besides **Take it up**, the
collection's menu holds **Budget…** and **Regression suites**, both unavailable below
admin, the second opening [the collection's suites](#regression-suites), and for its admins
**Move…** and **Delete collection**: they move it under another collection or to the top
(`collection.move`; beside the tree, dragging it onto a collection it may go inside, or
onto **Drop here for the top level**, opens that move set to it) and delete it, which
erases what it holds (`collection.delete`). **New collection** creates one from a title,
inside the one shown when the person writes there; the server derives its address, and a
title already used inside the same collection (at the top level, one of the person's
own) opens that one (with **Choose the address myself**, the title is kept as given)
([names and titles](../architecture/sharing.md)). The header's **New** adds to the
header's namespace, so while the page shows a collection, or a namespace that holds
no documents, it offers no **Document**: the page's own **Add** adds where
the page shows. The select finds a collection by its title, address or description as
you type.

#### Document sources

**Document sources**, in the rail's **Sources** group (in the phone's **More** sheet),
opens this page with its Sources panel open for the namespace picked above
(`/library?namespace=<namespace>&sources=open`); **Documents** in the rail closes the
panel and keeps the place and document in view. **Sources**, in the header's actions and
counting them (its icon alone on a phone), opens and closes the same panel in place, with
the focus kept on it, and Back closes a panel it opened. The rail marks whichever of the
two entries is the page shown. The panel has three tabs, for every reader, the open one in
`?sources_tab=`:

- **Sources**: the document sources of the shared namespace or collection in view, each
  row with its name and state, then its kind, mode (how a source worker's registration
  reads), progress, who reads it and its last successful sync. A field the server does
  not send reads "—". The [sources table](knowledge.md#document-sources) says who changes
  them.
- **Catalogue**: each source's [catalogue card](knowledge.md#catalogue) as the server
  answers the reader, read each time the tab opens and on **Refresh**, never on the
  Library's load: the name, kind and type, the mode, the quality tier, the state and the
  authority grade in words (each with what it means in a tooltip), then the description,
  tags, document count, the four clocks (each "`<Clock>`: `<state>` · at `<time>` · within
  `<bound>`"), capability words, archive, the first 10 items (**Show all** lists the rest),
  the summary line of a source that follows more channels than it lists, waiting
  channels, a warning when the card's examples failed or its fields are no longer
  provided (to a namespace admin, each failing example's question and why, such as
  "found fewer than 2 hits"; to anyone else, the counts), and "Hit@1 3 of 5", how many
  examples find the card first among the catalogue hits for their question. The
  repository document sets and the pushed sets follow. A namespace admin's cards add
  the spend over 30 days, the upstream rate and the card's lint findings, and **Edit
  card…** on a source's card; the tab shows only what the answer carries, so a reader
  sees what the API answers them. When the Catalogue is empty, readers who can add a
  source see **Show Sources**. It opens the Sources tab and moves focus there. Other
  readers see who can add sources to the current namespace or collection. The tab
  omits these instructions when adding sources is off, when the namespace or collection
  takes no new sources, and until the Sources list has been read.
  Past 20 pages of cards it says more exist and names `loom sources catalog`; a failed
  read shows the error with its request id, and a server without the catalogue has no
  Catalogue tab. A card with
  [mode advice](../architecture/source-contract.md#mode-advice) shows it under
  **Mode advice** to every reader: the window and when it was computed, then one row per
  move with its data set, its rung now and the rung advised, and its reasons in words,
  with their figures only on an admin's card. **Apply** shows on a move the server marks
  applicable, which is a namespace admin's: it asks "Change `<data set>` from `<rung>` to
  `<rung>`? This is audited." and sends the advised rung unchanged in one
  `knowledge.source.update`, as the data set's mode, or, for a move to a rolling window
  on a Drive source whose mode is its window (one Loom syncs, not a worker's), as the
  window's days. The focus moves to the card's name, the tab and the Sources list read
  again and the move is gone. A refusal, or a server a release behind that ignores or
  refuses the field, shows as a failure in the open step and changes nothing.
- **Live**: the namespace's [live sources](../guides/live-clickhouse-registration.md#from-the-dashboard),
  read when the tab opens and every 30 seconds while it is shown, each row with its name,
  engine, state (ready, pending, refused, or stale with when its check expired) and when
  its checks last passed. For a namespace admin each row also shows its breaker, its
  outcomes over 24 hours and its rate, and the tab says how many live legs the org may run
  at once across the deployment. A name opens the source's details under its row: its
  connection, its checklist with each failing item's sentence and the statement that fixes
  it, its active and pending spec, and the operations the reader's audience admits with
  their probe state. A namespace admin adds a source, of ClickHouse or
  [Postgres](../guides/live-postgres-registration.md#from-the-dashboard), edits it (a save
  sends only the fields changed), rotates its credential, runs its checklist with
  **Check**, sets a spec, approves a pending one by the digest the dialog shows after
  reading what approving it changes and the hosts it lets the source reach, and removes a
  source after reading the server's summary and typing its name; a source removed since
  the list was read shows the summary that nothing was removed, with nothing to confirm. A
  server that does not serve live sources reads so, and the tab reads nothing more.

All documents, **My files** and a repository's trunk have no document sources of their
own: opened there, the panel says so.

A source's name opens its details in fixed sections. Every reader of the place sees
**Overview** (its card, then its kind and what it reads, who connected or added it, its
last sync, the opt-out line of a Slack source and the documents it wrote) and **Coverage**
(how far its import has come). The card shows the description, tags, authority grade and
archive, and the four clocks and the quality tier from one catalogue read of the source,
the details' only clocks; a failed read says "Clocks could not be read" with its request
id. The place's administrator also sees **Contract**, **Access** (who reads
its copies, the principals its bot mapping reads them as under **Bots read as**, with a
person target, and one Loom could not check, marked as admitting nothing, its legal
holds, its retention and the **Excluded** list), **Content** (the
files a required regression suite holds) and **Jobs**, in **Coverage** a Slack source's
channels with **Read again…** and **Remove from this source**, and in **Overview** when
a change notification last asked for a sync, with the share of written documents those
syncs wrote ([change notifications](knowledge.md#change-notifications)). **Access** also
shows to a reader who may change an assigned source's **Excluded** list: the subject that
assigned it and a platform administrator. A section a
reader does not see is not drawn, and one with nothing in it yet says so. **Contract**
reads the source's mode advice when the details open and shows the Catalogue's
**Mode advice** panel, with **Apply**, when the card holds any; an applied move moves the
focus to the **Contract** heading, reads the advice, the details with the Overview's tier
and the Sources list again.

**Edit card…**, at the end of the Overview's card for the place's administrator and on a
source's card in the Catalogue, opens one dialog for every text field of the card: the
description (500 characters), up to 8 tags, the authority grade, the examples as a JSON
list (a parse error names its line and column), **Archived on** and **Preferred
sources**, and each item's description and, on a channel, its tags, in pages of 50 with a
filter. The items are the card's own, so a followed channel has its row. Save sends only
the changed fields in one call. A refusal of the card lint shows the server's sentence
and each finding, and nothing is saved; advice is shown before the dialog closes. When
a server a release behind ignores a field, the dialog names it ("Saved without the
authority grade. Try again after the upgrade.") and stays open.

In **Access**, **Explain access** takes an item (its address as its source names it) and a
person (an email or a sign-in subject), and says whether that person can read the item
now: **Can read** or **Cannot read**, then each reason code the server answers, in its
order, with a sentence for it (`knowledge.access.explain`). It is offered to the place's
administrator and a platform administrator, and stays off until both fields hold text. It
never shows the item's title or text, and changing either field clears the answer. A
server that does not explain access yet says so and shows no answer.

In **Jobs**, a Slack source's history imports show under **History import of** the
source's name. The newest one's state is a status line, followed by the error it ended on
and what to do about it, or why it waits. Below come its job id with **Copy job id**, its
figures and who confirmed it. The figures are the preview's before the import starts
("Will write 120 documents"), and the written count against the preview's as it rises; a
job that ended before its import started, such as one stopped while queued, shows what its
preview would have written. Skipped messages and day files never read are listed per
reason, with the channels the source does not read live and those that changed since the
preview. A preview waiting for its confirmation shows its **Confirm by** time and the
command that confirms it, with **Copy the confirm command**: the dashboard does not import
or confirm one, the command line that uploaded the export does. **Stop import**
(**Discard preview** for a preview) asks first; **Undo import**, on the newest import that
wrote documents while no job is open, counts what an undo would remove and then asks for
the source's name. Up to four earlier jobs follow, one line each, and the details are read
again every 15 seconds while a job is open.

A document's row says whether its sections are possibly stale, with the **Possibly
stale** and **Assigned to me** filters, and a marked document opens on its text with a
callout above each marked section. A row a live document replaces names it (**Replaced
by …**), property filters and **Hide replaced** narrow the list (`property_equals`,
`exclude_replaced`), and the document view adds the **Built from**, **Built into** and
**Properties** panels and **Replaces…**, which sets the documents it replaces
(`knowledge.update_metadata`) ([living documents in the
dashboard](living-documents.md#documents-page)).

The document view's **Links** section, folded until it is opened, lists the document's
links (`knowledge.get` `links`) by hop: **Directly linked**, then **Two steps away** at a
depth of **2 steps**. It opens on the strong links one step away in either direction, as
a fetch that names no option reads them. Changing **Depth**, **Direction** (both,
outgoing or incoming), **Show leads** (which adds the leads, each marked **Lead**) or
**Relations** reads the links again; **Relations** offers the relations of the last read
that filtered none. A relation the document's namespace does not register, such as that
of a link asserted in another namespace, filters nothing: the server refuses it, the
filter goes back to the relations of the last read, and the server's words show under
**Relations**. Each hop draws its links 50 at a time. Each row names the linked
document, which it opens when the document is current or revised, then the relation as
read from the side nearer the document, its direction and, when more than one source
asserts the link, how many do. A badge says when the linked document is revised, deleted
or not found, and the row says when it moved from another address. Each cut the server
made shows where it applies: **More links** past a node's limit, with **Show more**; a
hub's link count, never expanded; **Stopped at the node limit.**, with **Show more**; and
a depth the server walked short of the one asked. When a page clears the cut whose
**Show more** was pressed, the focus goes to the first row it added.
**Include derived** reads the links again with `links.derived`, the other controls
unchanged: the links the namespace's [derived rules](knowledge.md#derived-links) compute
at read are listed apart under **Derived**, never among the hops. **Depth** and
**Direction** narrow the stored links alone, since a rule follows each step of its path
in the direction the step names: a read with no stored link to list then says there are
no stored links, while its derived links list below. Each names its rule,
the linked document, the documents its path passed (**via**) and the rule's facet values
of the linked document, with no **Lead** badge. A derived link names its documents by
address alone, so a document at an address that two namespaces hold is named by its
address and does not open. A line under them says why a rule
answered fewer links than it could, such as a relation of its path that was retired.
With a **Relations** filter set, the server applies only the rules the filter names, and
**Relations** offers stored relations alone, so a filtered read that derives no link says
the filter chose the rules instead of saying there are none. A server that does not
compute derived links names `links.derived` as ignored or answers without its rule
warnings, and the section then says the derived links were not applied instead of saying
there are none.
A link whose other end the reader cannot read is neither listed nor counted. A server of
the earlier build ignores `links`, and the section says that server does not support
them instead of showing an empty list ([reading an item's
links](knowledge.md#reading-an-items-links)).

An agent's finding, a typed record whose schema declares a link, is a lead, so it is
listed once **Show leads** is on. Its row names the record by its own text, which opens
nothing since no document stands at a record's address, and reads **Agent finding** with
the agent that asserted it. Every reader of the record's namespace sees the row and its
**Confirm**; Confirm is unavailable, with the role it needs, to anyone who does not
administer that namespace, which may not be the document's. Confirm asks first, naming
the item and the record, since no call takes a confirmation back, then records the
person's decision (`knowledge.links.confirm`) and reads the links again: the row then
reads **Decided** and who confirmed it, and takes the focus. The link becomes strong
unless its relation's authority class is `lead`, which keeps every link of the relation
a lead; only a strong link shows with **Show leads** off. A finding whose record names
another item since it was read is not confirmed: the section reads the links again,
which no longer include the finding, and the line that says it changed takes the focus.
A server of the earlier build does not serve the call, and the row says it does not
confirm findings yet ([findings as links](memory/writing.md#findings-as-links)).

A document whose original hid text carries a **Hidden text** badge (**New hidden text**
when a passage arrived after a person's review), one whose extraction did not check for
it **Not checked for hidden text**, and **Holds hidden text**, in the **Filters** menu
beside **Recently deleted** at the end of the figures line (its button counts the filters
in force; on a phone, the **View** menu), lists only those holding it (`knowledge.list holds_hidden_text`; a server a release behind lists
every document, and the page drops the filter and says so). Its preview reads the
passages (`knowledge.get include_hidden`): a banner above the text lists each
one with where it sits in the original, and, for someone who can write there, **Show to
agents** or **Hide from agents** beside each, **Show all to agents** and **Reset**
(`knowledge.update_metadata hidden_visible`; a choice a server a release behind ignored
is said not to be available); the text shows each passage dimmed, struck through while
agents do not read it ([hidden text](knowledge.md#hidden-text)).

A preview reads a long document a page at a time: a line under its header says which
characters it holds of how many ("Characters 1–100,000 of 150,000"), then **Complete**, or
**Read more**, which reads the next page and adds it to the text. A page that fails keeps
the text with the failure's request id and **Retry**; a document that changed between two
pages says to reopen it, and so does a next page that does not start where the text ends,
as a replica of an earlier build answers it during a rolling upgrade. While the preview
holds part of the text, **Replace…** starts from an empty text, not from that part, and
**Check a quote** finds a quote in the whole document but shows where it stands only in
the part read. A document whose original hid text is read whole, since a choice of the
passages agents read sends every one shown, and so is one with open marks, so each callout
sits at its section; a first page that finds either, which the list did not name, has the
document read again whole. A preview at a record time or of one revision is read whole,
with no line, as is one from a server that serves no range.

See [knowledge](knowledge.md).

### Document writes and the revision you opened

Each write of one document on the Documents page stores only over the document the person opened, with
`expected_revision` ([concurrent edits](knowledge.md#concurrent-edits)):

- **Add**, of a file or of pasted text, creates only: nothing is stored where a document
  is live. A file's address is checked before its bytes are sent, and its ingest carries
  the same guard, which a write that lands first fails.
- **Replace content** (**Edit content** in the preview), **Edit
  details** and **Delete** store only over the revision the preview loaded, else the one
  read as the dialog opens or as the delete is confirmed. The dialog's title,
  description, tags and source link come from the document's row in the list, which can
  be older than that revision: when the document's text was written, or its title or
  tags edited, after the list was read, the dialog or the delete sends nothing, says the
  document changed since the list was read and offers **Reload**. A delete that finds no
  document live is sent create-only, so a document added at the address meanwhile stays.
- A document stored before Loom numbered revisions is written without the guard. A
  replace numbers it; an edit of details or a delete does not.

An edit of details keeps the revision, so the guard does not see it. The list check sees
an edit of the title or tags made before the dialog opened, but not an edit of the
description alone, which it does not compare; a save stores over an edit of details
made after its dialog opened.

When another write landed first, nothing is stored. The dialog keeps what was typed and
says what is live now: its revision and when it was written, who wrote it when the
server's answer names the writer (the check of a file's address and the read as a dialog
opens do not), and the server's note; **Copy your text** copies the pasted text. A
replace, an edit or a delete offers **Reload**, which closes the dialog, reads the list
again and opens the document with its row as it is now. An add whose address is taken
offers **Replace it**, over the revision the notice names, and **Add as** the first
address after it at which no document is live (`guides/setup-2.md` after
`guides/setup.md`). A replica of the earlier build ignores the guard and stores the
write, which the dialog reads as stored
([rolling upgrades](../architecture/rolling-upgrades.md)).

The writes of many documents are not guarded: a folder or several files replace the
documents found at their addresses whatever their revision (each new one is added only
where none is live), and neither a bulk delete nor **Move to…** names a revision.

### Served revisions

**Served revisions** shows which revisions of one item reads were served, and the runs
behind each. It is a section of the memory drawer (after **Evidence**; a definition opens
in the same drawer), of a document's preview on the Documents page and of a skill's **Fetches**
tab. It is folded until you open it, and reads `run.revision_runs` when it opens and when
its window changes; it writes nothing. What each count means is on the
[runs page](runs.md#what-an-items-revisions-were-served-to): the section prints the
server's counts, flags and sentences and adds none of its own.

- **The window** is 7, 30 or 90 days back from now, 30 when the section opens. An item
  read too often for one request shows the server's refusal beside the control, which
  stays so a shorter window can be chosen.
- **The section lists the 10 most recently served revisions.** **Show more revisions**
  lists 10 more at a press, up to 50. Past that the section says "Set an earlier end date
  to see older ones.", and **Served before**, a date beside the window, sets that date.
  When the server cut the oldest served versions from the read, the section says so and
  to choose a shorter window.
- **A row is one revision**, the most recently served first: its versions, when a memory
  revision was written, when it was first and last served, the runs that read it, their
  grades (Pass, Fail, Ungraded), for a memory whether those runs reported using it
  (Reported, Retrieved only, Unknown), and its readers. Under the row stand the server's
  sentence for the revision and its flags. A document has no write time column, and a
  skill's table has the versions, the runs and the grades only. The reads whose revision
  was not recorded are one row, **Revision not recorded**, and a revision the record
  holds without a version reads **No version recorded**.
- **A row unfolds** to its readable runs: each run's id links to the run on the Runs
  page, in the namespace that stores it, with its status, grade and duration. A revision
  whose runs are all [stored where the read did not look](runs.md#runs-stored-where-the-call-did-not-read)
  says so.
- **Runs are read from the item's namespace and from the other namespaces you can read**,
  at most 100 of them: your own first, then the rest by name. When you can read more, a
  line says how many were not looked for. When the server refuses the read because of a
  namespace it names, or because their run rows are more than one request reads, the
  section reads the item's namespace alone and says how many namespaces it left out, with
  the server's reason.
- **Problem reports** show to an administrator of the namespace: how many open and closed
  [reports name the revision](runs.md#problem-reports-on-a-revision), each as a link to
  the report in the Review queue's Reports tab, and the reports the revision resolved. A
  report opened there that names a revision has a folded section, **Runs of this
  revision**, read when it is first opened, which shows this panel for the report's
  item. In that section alone, a revision's row carries the badge **Reported** or
  **Resolved here**.
- **Harm labels are not in the table**: they are counted against the key, not a version.

Two revisions that each have a recorded version can be compared. Each row has a checkbox,
and with two ticked **Compare**, beside the window, opens a **Comparison** panel under the
table. The panel reads `run.compare_revisions` for the window and the run namespaces of
the listing and prints the server's figures and sentences, which
[comparing two revisions](runs.md#comparing-two-revisions) defines; it computes none.

- **The baseline is the older revision**: the one named by the lower version, whichever
  was ticked first. The other is **Compared**. A revision is named by its lowest version
  that no other listed revision holds: the record can hold one version under two
  contents, and the operation refuses a version that two revisions hold. With two ticked,
  the other checkboxes are unavailable until one is cleared. A revision with no recorded
  version cannot be ticked, and neither can one whose every version another listed
  revision also holds. A listing with fewer than two revisions that have a recorded
  version has no checkbox and no button, and says what a comparison needs.
- **The table** has a column for each side and a row for each figure: the runs, those
  that passed, failed and are ungraded, the pass share with its interval, for a memory
  the runs by reliance, the median and the 90th percentile duration, the runs with no
  duration, the agent execution cost with its turns, and the runs with a known and with
  an unknown cost.
- **Missing data is said in words, never as zero**: a side with no graded run reads "no
  graded run" and has no interval, a side with no known cost reads "unknown", and a side
  with no duration reads "no duration recorded".
- **Under the table** stand the server's statement, the runs that were served both
  revisions, the runs the filters left out, and the work the cost does not include.
- **Filters** are chips for the agents, environments, models and clients of the two
  sides' runs, each with its runs on either side. Pressing a chip reads again for the
  runs with that value, and **Clear filters** takes every chip off. The chips stay those
  of the unfiltered comparison, so a filter can always be taken off again. A field whose
  values differ between the sides shown carries the badge **Differs between the sides**.
- **Regression suites** shows to an administrator of the namespace, for a memory: each
  suite revision that holds a
  [result set for either content](runs.md#suite-result-sets-of-the-two-contents), the
  suite's name as a link to its page. At most 50 suite revisions are listed, and a line
  says when more hold a set. A side the suite holds no set for reads "no set under this
  revision's stored hash".
- **The panel states an association, not a cause**: the server's note says so above the
  figures. It names no winner, draws no difference between the columns and ranks neither
  side.

Another window closes the panel, since its answer was read for the earlier one, and
keeps a ticked revision the new listing still names by the same version. A comparison
the server refuses as too wide shows the refusal in the panel. The window stays, so a
shorter one can be chosen; the filters stay when a comparison of the pair had already
answered, and a first comparison that is refused has none.

A read that has no record in the table may still have happened, and the section says so
under it. A server that does not serve `run.revision_runs`, as a replica of the earlier
build during a [rolling upgrade](../architecture/rolling-upgrades.md), shows no section;
one that does not serve `run.compare_revisions` answers the first press of **Compare**
with a line saying that it cannot compare revisions, and the section then draws no
checkbox and no button.

### Document rules and protection

A place's rules for its documents ([living documents](living-documents.md#protected-documents))
are set in two places, with the same two controls: **Agent drafts** (Off, or Agent
drafts, which first lists what it changes and saves from there) and **Protected
prefixes** (each with who set it and when, **Remove**, **Add a prefix**, and **Protect
every document here** for `""`). Both are unavailable, with the reason, to a token that
is not a person's and on a server without sign-in that is not single-user. Each prefix
change is applied to the prefixes read from `namespace.get` just before it is sent, so a
prefix another admin set since the dialog opened stays.

- **A namespace's** are the **Documents** section of its settings, read from
  `namespace.get` and saved through `namespace.register`, above **Automatic anchors** and
  **Documents here describe repository**. A server that serves no rules shows no section,
  and one that ignores a field says so beside the control.
- **A collection's** are in **Document rules…** in its menu (`collection.document_rules_set`),
  read from `namespace.get` as it opens; until that read answers, it offers no change.
  Its **Documents** section holds the same four controls as a namespace's. They apply to
  that collection only, and no weekly reminder covers it, which the dialog says. It lists
  the collections inside it with their rules, marks those the last save of its prefixes
  or Agent drafts named as lacking one, and **Apply to child collections** adds its
  prefixes and Agent drafts to each one the person administers, read just before,
  removing nothing they hold and listing each result. Anyone who reads the collection
  opens it; only its admins change anything.
  **Protect every document…** in the same menu adds `""` to the prefixes it reads just
  before, naming the collections inside it, which it does not cover. In the tree, a lock
  marks a collection with a protected prefix and a pencil one with Agent drafts on.

On the Documents page, a lock on a row says the document is protected (its words name who
protected it and when, or the prefix that covers it), and the preview says the same with
**Remove protection** for a document protected one by one. **Protected only**, in the
same **Filters** menu as **Holds hidden text** (on a phone, the **View** menu),
lists only protected documents (`knowledge.list` `protected`); a server that ignores it
drops the filter and says why. With documents selected, **Protect…** protects each one
(`knowledge.update_metadata` `protected`), skipping a repository's documents (protected in
the repository) and those protected already, and **Remove protection** removes each one's
protection; a document the server refuses is named with its reason.

### Draft review

An agent's draft of a document ([reviewing drafts](living-documents.md#reviewing-drafts))
opens in a dialog over the document's preview on the Documents page: from **Review** in the
preview, which lists its drafts of the last 30 days with their state; from the Review
queue's **Document drafts** tab; and from the link an agent's answer gives
(`/library?namespace=<ns>&doc=<uri>&draft=<id>`, or `collection=` for a collection).
Closing it leaves the preview open. A new document's draft, at an address no document
holds yet, opens on its own, and closing it leaves the address; its row in the Review
queue says it is a new document and names the documents publishing marks replaced. The
callout of a marked section an open draft clears offers **Review the draft** first, and
**Replace…** on a document with open drafts says the new revision outdates them, with
**Review the draft**. A row with an open draft shows **Draft waiting**, and **Has draft**
in the same **Filters** menu (on a phone, the **View** menu) lists only those rows
(`knowledge.list` `has_open_draft`; a
server that ignores it drops the filter and says why).

The dialog shows the change note first, then who made the draft and when, the revision it
builds on and who published the live one, the draft beside the published revision
(rendered, or as source with their diff) and, while the draft is open, what publishing
does: the address it creates for a new document, the documents it marks replaced and the
sources it records it built from (each one the person cannot replace or read says
publishing is refused), the documents it no longer marks replaced and the sources it no
longer records, the sections it clears, the marks opened after the draft, the other open
drafts it outdates and the source whose next sync overwrites the edit. A draft of the live
text says `Publishing applies its links; revision N stays live`. A character that displays
as nothing is shown as `⟨U+XXXX⟩`, and a draft that adds any says how many. **Publish**
(`knowledge.draft_decide` with the hash of the draft text shown) takes an optional note
and asks first, with the focus on **Cancel**, since a publish is not undone; **Reject**
takes a required one; a draft changed since the dialog read it is refused and
read again. An outdated draft offers only **Reject**, a decided one shows its decision,
and a token that is not a person's sees why both are unavailable. The tab's count joins
the Review queue's badge for a writer, and **Document drafts in collections** names the
other places where drafts wait. A stewardship row counts its document's open drafts.

### Ask AI

![The Ask AI panel answering a refunds question, its numbered citations checked against what Loom holds](../assets/screenshots/assistant-answer.webp)

The **Ask AI** button in the header, right after the search field (its icon alone below 1280
px), opens the chat with the [assistant](../architecture/assistant.md#surfaces) on every
page, and closes it again while it sits beside the page; no key opens it, and the search is
the other way in. Its tooltip says what it does, with the reason it cannot answer when one
is known; it looks pressed while the panel is open. After **Skip to main content**, a second
skip control, **Go to Ask AI**, opens it with the focus in its field. The button is never
disabled; its icon and name say when an answer is coming in, when one ended unseen, with the
panel closed and not shown in the search's card (until it opens again; a reload forgets the
mark), and when the assistant cannot answer, in which case the panel says why. On a
deployment whose chat is not set up it keeps its plain icon: the panel then holds the
starters, Loom's own reads.

The panel has one header row: the title, **Ask AI**, and the namespace in muted text, then
icon buttons, each named and with a tooltip: **New chat** (unavailable while an answer is
coming in), **History** (pressed while History shows), **Expand** (from 1024 px) and
**Close**; once the session has ended only **Close** stays, over the line that asks to sign
in again. The chat asks about the header's namespace under the person's own access: the
answer streams in as text with Markdown emphasis, lists, tables and code (no HTML, images or
links), each citation drawn as a number by where it first appears, as the search's card
numbers it, then its **Sources**, one row per citation as the server checked it, led by the
same number, which in the text links to its row once the check ends, named as the reader
knows it (a memory by its key, with its kind and version in the row's tooltip), a memory
found in Loom opening in the drawer (named, and opening nothing, while the conversation is
about another namespace than the header's), a document found in Loom named by its title and
any section it cites ("Refund policy § Refunds"), then its date's month and year ("Mar 2026";
the tooltip says whether it was created or last changed then), linking to its page at its
source in a new tab when it has an https link, else to the document in the Library (in
place for the header's namespace, otherwise loading the Library on the namespace it was read
in), a help citation found in the build's
docs linking its section on the docs site, a citation that quotes what it rests on showing
its verified quote in quotation marks under its row
([quotes](../architecture/assistant.md#quotes)), and any citation not found reading "not
confirmed" with why, linking nowhere, and a label for the answer's
[support](../architecture/assistant.md#support), none on an answer that makes no claim,
such as a greeting or an abstention. When a citation or name fails its check, the answer
writes its text once more
([the correction turn](../architecture/assistant.md#the-correction-turn)): the text
streamed so far is cleared, the steps stay, and the text that follows replaces it: the
corrected text, or the first one again when the correction turn cannot finish. An answer
that wrapped up before a hard budget says
so next, "I stopped early; not checked: Searching memories." or, when no call was refused,
"I stopped early." ([wrap-up](../architecture/assistant.md#wrap-up)). An abstention lists,
before any sources, what it
searched ("Searched: Wiki; all sources") and each part it did not search, with its state and
any reason ("Not searched: conversations (cut off: ran out of time)"), by
[one rule](../architecture/assistant.md#what-an-abstention-lists). A question asked in the
panel may be answered with a question in its place, when it has two or more readings
([asking which one](../architecture/assistant.md#asking-which-one)): its text streams as
that question with the numbered readings, and once the answer's checks arrive the question
alone takes its place, then one button per reading, in a group named by the question, the
recommended one reading "· Recommended" and taking the focus when the answer ends in the open
panel (not when the conversation is opened again from History). Beside each button is the
whole question it sends, which the model wrote, so it is read before a click asks it. The
answer lists nothing it searched, missed or stopped before, since it is a question, not an
abstention. A button sends its question as the next turn, which is answered rather than
asked about again, as it is when asked again; the earlier turn's buttons are then spent. A
question asked from the search's answer card is always answered. When the answer's reads
were not complete, a source behind or a count withheld, the server's sentence for it follows
the sources. An answer that charted its query results draws each chart under its text,
before its sources, with **Show data** to open the chart's values as a table, and a muted
line for each chart it left out, with why ([charts](../architecture/assistant.md#charts)).
While it answers, its working line shows the label of its latest step
("Searching Issues, Wiki", "Reading Release checklist", then "Writing the answer" once its
text starts), or "Answering…" before the first. Under the finished answer the disclosure
**What it read (n)** opens with a muted line that says what the answer cost and how long it
took, "Cost $0.0123 · Took 4s": "(estimated)" follows a cost that holds an estimate, and
"Cost unknown" stands in for a cost Loom could not price
([how an answer ran](../architecture/assistant.md#how-an-answer-ran)). The label of every
call follows it, a call that failed muted ("A read failed") (see
[steps](../architecture/assistant.md#steps)), and under the label of a SQL query or a facet
count the statement it ran (a SQL query's with one comment line per document set leading
it), in a box of capped height that scrolls, below a **Copy statement** button. An answer
that read nothing shows the same line in its actions row. **Stop** ends an answer;
closing the panel or leaving the page does not. Once the text is complete Stop goes, and the
answer shows "Checking sources…" until its check ends; the next question waits for that check.
An answer whose check never came back (the connection was lost, or the page was left) reads
"Check didn't finish". Each question goes with the conversation's newest 50 messages.

An answer's actions are small named icon buttons under it (44 px under a coarse pointer).
**Good answer** and **Bad answer** label it ([answer feedback](#answer-feedback)).
**Copy** copies a finished answer as stored, Markdown and citation markers included. The
last answer offers **Ask again**, which answers its question again in its place with the
page line it was asked with, after it ended or was stopped. An answer that failed says so in
one sentence: "The answer stopped before it finished. Your question is kept." for a stream
cut short, "The connection to Loom was lost before the answer finished. Your question is
kept." for a lost connection, and otherwise Loom's next step for the failure with the
request id ("A search or the model failed; try again in a minute. Request id 3f2a9c.",
[failures and next steps](../architecture/assistant.md#failures-and-next-steps)); someone who
cannot read the namespace reads "You can't read this namespace; ask one of its admins for
access." with the request id. **Retry** shows inside the alert where sending it again may
pass: the server marks the error retryable (a deadline, or a search or a provider that
failed or could not be reached, not a question that needs more reading than one answer
allows or a provider that refused the request itself, such as an HTTP 400), or the
connection was lost. Its partial text keeps its numbers, unlinked. **Edit question**, an icon button on the last question, puts it in the field while
the field is empty; Ask then replaces its answer (with sources when it was asked with them),
and **Cancel edit** empties the field; while an edit is open, Ask again and Ask again with
sources are not offered. Enter in the field asks and Shift+Enter adds a line. A label that
could not confirm the last answer offers **Ask again with sources**, which asks it again
with "Cite your sources." after it, shown with a "With sources" tag. A starter's turn asked
again reads its card again.

A question asked again replaces its answer only once new text comes: until then the turn
stays as it was, and a refusal the panel explains, or an edit that did not go, offers **Try
again** (see [asking again](../architecture/assistant.md#asking-again)).

An empty chat shows one line about what Ask AI answers, its starters, and, under the field,
"Chats are kept in this browser for 30 days." when the chat is saved: for a signed-in person
whose browser lets the dashboard store it, or with auth off for the single user (not where the
browser refused, which the panel says instead).

**Starters** list in an empty conversation, whether the assistant can answer or not, as
full-width rows, the page's own first (documents on the Documents page, relationships on the Graph,
a user's memories on Profile and Conversations, the worklist on the Review queue): four,
three on a phone, and the disclosure
**More questions** shows the rest in place. They cover what the namespace holds and who
appears in it (`namespace.inventory`), how it is used (the audit over the last 7 days,
`namespace.audit`), what a user, agent or session remembers
([`memory.inspect`](namespaces-and-sharing.md#inspecting-one-user-agent-or-session), with a
form for the id that suggests the users and agents an inventory card found), what its
documents are ([`knowledge.inspect`](knowledge.md#inspecting-a-namespaces-documents)), what
Loom would advise its most active writer (`mentor.brief`), how an entity and its neighbours
relate (a link to the Graph), what could be improved
([`namespace.tune`](namespaces-and-sharing.md#drafting-changes-to-how-memories-are-made))
and what waits for a decision
([`namespace.worklist`](namespaces-and-sharing.md#the-worklist), the last starter except on
the Review queue, where it leads). A
starter reads its **card** with the person's own token, gated on that read's own role and
token scope, and shows it in the conversation: Loom's own read, so exact and with no model
call (except the tune card's entity type drafts, below; its drafts from code take none),
marked "Loom's own read · `<time>`", with **Read again**, the audit's window and the mentor's agent and window as
selects that read again, and **Open in `<page>`** for the page that owns it. A mentor hint
links to the page that owns its plane, an admin page only for a
namespace admin. One line per card goes to the assistant's live region; the focus stays
where it is. With **Also ask the model** on (the default, kept per browser; its line under
it says that off answers from what Loom holds and on uses the namespace's model budget) the
starter also asks its question, naming the card's arguments, as the person's turn, which
spends a model answer; the answer's label is the one every answer gets. With it off the card
stands alone, and while the assistant cannot answer the box is not shown and the card says
why. Each user and agent on an inventory card is a button that runs the subject starter for
it: it reads what that one remembers and asks as the checkbox says, and it is off as the
subject starter is (while an answer is coming in, or when its read is refused and nothing
would be asked).

The card that answers what a namespace's documents are has a line that opens "Lexical
index:" and says how far the namespace's postings are: not read, a reset requested,
complete with when it was checked, filling with the share of the chunks that hold
postings, or not started. Where the last check filled postings or found orphans, the line
ends with how many. See
[inspecting a namespace's documents](knowledge.md#inspecting-a-namespaces-documents).

The **Audit** card ends with **Over time**: the finding counts the curator's scheduled
pass stored by day ([stored findings](namespaces-and-sharing.md#stored-findings)), over a
window of its own. A second select, **Over time**, beside the card's **Window**, offers
**30 days** and **90 days**, 30 as the card opens, where the section shows a read of the
counts. The counts are read with the audit, and again when either select changes or
**Read again** is pressed. The audit's window does not change them:
a stored count is at its report's default inputs. The table has a row for each code
that was above zero on a stored day, by report (audit, validation, worklist) and then
by newest count, with the count on the newest stored day, the count on the first stored
day of the window, the change between the two ("+3", "-2", "no change") and the day the
count last rose. A day with no stored count is a gap, never a zero: the line under the
table says "3 of 30 days stored", and no row or cell stands for a missing day. A code
whose rule did not run on a day reads "not counted" there. A code whose rule changed
after the first stored day says "Rule changed on `<day>`; earlier counts are not
comparable." and leaves its first count and its change blank; a change on the first
stored day itself comes before every count of the window, which all compare. Further lines name the days a report did
not finish and the worklist kinds the caller is not shown, which show as names
with no count, and say that the weekly reminder speaks for critical audit findings and
validation errors. A row of a finding the audit lists opens that finding in the card; a
worklist row runs the worklist starter, and is off while that starter is; a validation
row shows the check's sentence with a link to
[reading a namespace's health](namespaces-and-sharing.md#reading-a-namespaces-health).
Where no count is stored and none is being stored, the card says that daily counts are
stored when the curator worker runs and the namespace's curator mode is on, and links
to **Namespaces**, where the mode is set in the namespace's Settings; where counts
stopped, the stored days stay under "Counts are not being stored now."; where the
first pass has not run yet, it says when the first count is stored. The table needs a
token for the whole namespace: a token limited to one user or session is not asked
for it, and the card says so under the audit. A failed read of the counts is said
in the section and leaves the audit as it is; in front of a server that does not
serve the counts yet the card has no such section. A card restored from History shows
the table it stored.

The **Worklist** card lists what waits for a person's decision, read with
the operation's defaults (served reads over 30 days, 10 rows of each kind). It has no
window control, and **List all** is its one control over how many rows are read. Each
kind that holds a waiting row is a section (Conflicts, Disputed definitions, Contradicted
by the user, Evidence changed, Upstream changes, Possibly stale sections, Possibly stale
terms, Reports, Stale
verifications, Reviews, Proposals, Drafted answers, Skill drafts, Draft suite cases,
Questions, Corrections, Names something from a replaced decision) with why its rows wait and its count; a count the server could only bound
reads "at least M". A section shows five rows, and **Show the other N listed** shows the
rest of a kind the card read whole. A kind the dashboard does not know yet shows under its
own name, and its rows open nothing. A question row is named by the question's text, with
its inbox after its state. The text comes from one read of the inbox's open questions for
you, which the card shares for 30 seconds; an inbox whose shared read lacks a question
listed, as one asked since, is read once more. A question whose text could not be read is
named by its inbox. A memory row names its key, its writer (the agent, and the
user or session it is filed under) and a high sensitivity. Under the key a steward line
has one of four forms: "Steward `<name>`", followed by what keeps the steward from acting
and by "falls to `<name>`" or "nobody can act"; "No steward; the namespace's fallback is
`<name>`" when a fallback steward can act; "No steward"; or "Steward: not available" when
the stewards could not be read. A review, a report or another entry about a memory or a
document carries the same line. Two lines of numbers follow. The first holds the window's
numbers, which are the key's: "Served N× to A agents, of the namespace's M reads in the
last D days", then the runs the key was served to, "R runs: P passed, F failed, U ungraded
of K readable here", with "(newest E examined)" when the key has more runs than were
examined and "K of E examined runs are stored in this namespace" when some are stored
elsewhere. "runs: not recorded" means the deployment records no read receipts, and "runs:
not available" that the read failed; neither is a count of 0, which reads "no run". The
second line holds the row's own all-time used and harm totals, when it was last written
and, under Stale verifications, who verified it and when. Under Evidence changed it
starts with what happened to the document the fact cites, "Source changed" or "Source
gone"; the card names no document. A row whose key was served to a
run has a **Runs** link, which opens the memory drawer on its Served revisions section. A
legend under the sections says what served, runs, used and harm count, with the server's
sentences on what the served count and a grade cover; what each number proves is on
[the worklist](namespaces-and-sharing.md#what-each-number-on-an-item-proves). The card
shows each number as the server answered it and computes none. It shows no
value and no version, and the live copies of one key are separate rows told apart by their
writer. A conflict, a fact under Evidence changed or a stale verification opens in the
memory drawer under its writer's identity; a proposal opens in the Review queue's
Proposals tab. A waiting thing that is
not a memory row names what it points at, its state and since when it waits: a row under
Reviews is a memory or a document under stewardship whose review needs a person, and it
opens the Review queue's **Owners & review dates** tab at that item. A row under Disputed definitions
is a name whose definitions disagree: it shows the dispute's names and its state ("Needs
review"), and opens the Review queue's Definitions tab filtered to the name. A row under
Reports is an open problem report: it shows the report's kind ("Missing", "Incorrect" or
"Outdated"), the key of what it is about when the answer names one, and its state in the
Reports tab's words ("Open", "Taken", "Needs evidence"), and opens the Review queue's
Reports tab at that report. It shows no word of the report. A row under Drafted answers
is an answer the curator drafted that waits for review: it shows the key the answer
would be written under and "Waiting for review", and opens the Review queue's Learnings
tab at that candidate, where an admin reads and decides it. The tab lists the newest 50
pending learnings, so a draft older than those is not on it until newer ones are decided.
The row shows no word of the draft. A row under
Skill drafts shows the skill's name, its revision and "Waiting for review", and opens the
skill's page on Changes at that revision. Writers can approve another person's draft.
An administrator can publish it, send it back or approve it so the author can publish.
A row under Corrections is a correction that stopped or whose change plan waits: it
shows the correction's id, its state in the Corrections view's words ("Interrupted",
"Awaiting review" or "Partly published"), "N of M plan items applied" for a plan applied
in part, and since when it waits, and opens the correction's record on the Review
queue under **Reports** → **Corrections**. A row under Possibly stale sections is a document section whose
code changed since it was written; it opens the document on the Documents page with focus on the
section's callout ([living documents](living-documents.md#documents-page)). A row under
Possibly stale terms is a team vocabulary term whose code changed since it was accepted or
last confirmed: it shows the term's name and its worst ref state ("Renamed", "Changed" or
"Missing"), and opens Settings → Structure under **Possibly stale** with the focus on the
term's row and its **What changed** open ([team vocabulary in the
dashboard](team-vocabulary.md#in-the-dashboard)). Where the answer
lists the Corrections kind for the caller, the
card also reads the newest correction and shows one line under the sections, whether or
not anything waits: "Last correction:" with where it stands ("Interrupted", a closed
correction's result followed by its plan's state, or its state), "N of M published" when
a change of its plan is published, its cost when it has one and when it last changed.
The line opens that correction's record. It reads "No correction has run." when there is
none and "Last correction: could not be read." when that read failed, which leaves the
list in place. A caller who is not an admin of the namespace reads their own corrections
only, as "Your last correction:" and "You have opened no correction.". The card keeps
the line with what it read, so a card opened again from History shows it under its date
and reads nothing. Where the kind is not shown to the caller's role, or the server does
not answer it, there is no such line.
A kind the caller's role may not
list is a line with no count that names the kind and the role it needs ("not shown to
your role (needs admin)."), and a kind whose read failed is a line such as "Reviews:
could not be read."; the other kinds are
listed, and with nothing in them the card says "Nothing waits in the kinds you can list."
instead of "Nothing waits for a decision in this namespace.". Where the namespace
recorded no served read in the window the card says so once, above the sections, and its
rows carry no recall count. The card settles nothing: a namespace admin gets **Open in
Review queue**, and any other role reads that a namespace admin resolves conflicts and
decides proposals there. A token limited to one
user or session is
told that the worklist needs a token for the whole namespace, and nothing is read. In
front of a server that does not serve the operation yet the card says that the worklist is
not available on this deployment, with no **Read again**; a **Read again** that held the
focus when that answer came hands it to the card's heading.

A kind that holds more than the card read shows its first five rows over a line such as
"Showing 5 of 37" with **List all**, which reads that kind again, up to the 100 rows the
operation serves. A kind that holds more than those reads "Showing the first 100 of 240.
Settle these to list the rest." and has no button. When the read fails, the rows on hand
stay over "Showing 10 of 37. The rest could not be read." with **Retry**. An
administrator's row under Draft suite cases is a regression suite whose draft cases
wait: it names the suite, says how many of its draft cases wait and "Waiting for
review", and opens [that suite's page](#regression-suites). For an answer that is
missing a part, the card shows the "Part of this answer is missing:" notice of the
Memories search above its sections, and "Nothing waits in what was read." when such an
answer lists nothing.

**A draft's action is the person's own click**, under their role. A guide or category draft
has a tick box, and **Apply selected** opens a dialog that shows each ticked draft once: its
target, its title, the guide as a diff of its current and proposed text or the category's
name and description, and under it "Undo: available" for a guide draft or "Undo: available
while no memory is filed under it" for a category. **Apply** sends the ticked drafts in one
`namespace.tune_apply`, by id and never by value, so what is written is what the server
would itself propose now; a call that fails keeps the dialog open with the reason, and
**Apply** again is the same request, which writes nothing twice. Each draft then shows its
outcome in place of its tick box, with the answer's detail: **Applied**, **Already in
place**, **Refused: it changed since the drafts were read**, **No longer proposed**, or
**Failed**, which keeps its tick box so it can be sent again. A refused or no longer
proposed draft offers **Refresh drafts**, which reads the card again and moves the focus to
the card's heading. With nothing ticked, **Apply selected** says that no draft is ticked,
and it takes the focus back when the dialog closes. An applied guide draft
offers **Undo**: after a confirmation it saves the guide's previous text on top of the
revision the draft wrote and keeps the guide's summary; when the guide changed since, it
restores nothing and says to open the guide to merge. An applied category draft offers
**Undo** too: after a confirmation it removes the category with `namespace.remove_category`,
at the description the draft registered. When memories are filed under the category by then,
or its description changed since, it removes nothing and says which; a category that is
already gone reads **Undone**. A guide draft also opens in the guide
editor on top of the guide read now, on its conflict view when the guide changed since the
draft was read, for a person who wants to change it before saving. A relation verb or
entity type draft has a tick box, **Accept** and **Reject**, each named by the entry name
("Accept customer"); above the drafts, **Select all**, **Accept selected** and **Reject
selected** count the ones ticked. Accept sends the draft's own
`namespace.register_ontology` write, one draft at a time, and then shows "customer:
Accepted" in place of the buttons; a bulk accept says "Accepted 1 of 2…" as it goes,
keeps each draft it has still to send out of the selection with its buttons locked, and
names each draft that failed. An accept or a reject of a name the namespace stored after
the drafts were read is refused: the draft shows who changed it and when, and **Refresh
drafts**. Reject shows "customer: Rejected" at once and raises a notice
with **Undo**, which has no clock: the rejects are held while it shows, and Undo sends
nothing and gives the drafts their buttons back. They are sent when the notice leaves (its
close button, or pushed off by later notices), before the card is read again (the card
says "Sending 1 reject…"), when the card closes, and as the page goes; a reject that fails
gives its draft its buttons back and says why. As the page goes, each namespace's held
rejects are sent as one `namespace.apply_ontology`, which stores each draft rejected, keeps
a name stored since the drafts were read as it is, and skips one it refuses; with no page
to say so, a reject past the page's keepalive budget, or refused, comes back as a draft on
the next read. Each ontology draft shows its drafted
**Description** ("No description drafted" when empty). All of this is unavailable, with
the reason, to a role below admin. **Draft from code**, a toggle drawn pressed while on,
reads the card again with entity types drafted from the domain types in the namespace's
indexed repositories ([drafts from code](namespaces-and-sharing.md#drafts-from-code)), with
no model call: each shows the symbols it names, with their kind, path and the places
outside tests that use them, and when agents are told it once accepted, or for a common
word such as `order` that only a prompt writing it as code names it, with the alias that
lets plain prose name it. When the code drafts nothing, the card says why (no repository,
with a link to the Repositories page, one not indexed yet, every name registered, no
domain type qualifying), and a server that does not draft from code yet says so. Those
words take the place of the `code:` lines under **Skipped**, unless another `code:` line, a
note on what was read or a failed read, is among them. A card started from code alone, as **Draft from code** in Settings → Structure starts it, says
"Drafts from code only." and offers **Also draft from memories**. The card reads without entity type drafts, which take a model call:
**Draft entity types**, a toggle drawn pressed while on, reads the card again with them
(`draft_entity_types`); turning it on is unavailable, with the reason, to a role below
admin, and turning it off is anyone's. **Read again** keeps it on until it is pressed off,
and so does a card restored from History, whose **Read again** then also takes the model
call. **Apply selected** sends the same inputs either way: entity types are only accepted
or rejected. Any other draft is copied, its "How to apply" saying who applies it and
where. The tick boxes and **Apply selected** are unavailable, with the reason, to a role
below writer on the namespace the drafts were read in. A card restored from History shows
"Read `<time>`", keeps no outcome, and applies nothing until it is read again. The assistant
itself writes nothing.

The Memories page's **Insights** button opens the panel on the starters, with nothing asked
(also where the chat is not set up: the starters read Loom without it): over a finished
conversation it starts a new one; while an answer is coming in it opens on that conversation
and says to choose New chat once it ends. On a phone the button is left out, and the top
bar's Ask AI opens the panel, which shows the starters on an empty conversation (New chat
starts one). An old link to `/memories?section=insights` opens the panel on the audit's
card, nothing asked.

**Each answer reads a set of namespaces**, and the chip first in the row above the field
says which: "Reads: &lt;namespace> +2" names the namespace the conversation is about and
counts the others. It opens a popover, **Namespaces this answer reads**, with that
namespace ticked and fixed, then a tick box for each other namespace the person reads, as
the Answers tab lists, groups and names them, with the same filter and limit. It starts
from the namespace's default answer set within that list, so a default member the list
does not hold, as a namespace an org admin reads only through the org, is not sent; a
namespace with no settings stored has no default set, and starts with none. A change goes
with every later question on that namespace, and is remembered in this browser for that
person and namespace until **Use default** forgets it; signing out forgets it too, as does
another person signing in here. Until the namespace's settings, the person's namespaces
and the collections they read are read, the chip says "Reads: default set" and a question
sends no set, so the server reads the default one; when one of those reads fails the
popover says so and offers **Try again**. A question from a person who reads more than
10,000 collections sends no set either, and the popover says so, since a set picked from
part of them could leave out a default member. The settings and the collections are read
again when the panel opens 30 seconds or more after the last read, and after a save of the
settings in this tab, so a default set, limit or share changed meanwhile is the one the
next question follows; a read again that fails keeps the last one and the person's choice.
Against a server a release behind, which reads the namespace alone, the popover offers
only that namespace. After an answer comes back without the set it read, the popover
offers only that namespace too, and the answer says so; this lasts until an answer names
what it read. An answer that left some of its set unread, as namespaces the person cannot
read or that do not exist, says so under it. A set longer than the server's limit is
refused with the limit, and a stored default longer than it with Loom's words that an
admin must shorten it. The chip is absent while the panel cannot ask on the conversation's
namespace.

**Each question says which page it is asked from**, and shows it: a chip above the field,
"Includes: Memories", sends one leading line with the question (`Context: Memories page`),
which the transcript shows as the chip, not as text. The answer reads the line, but the
assistant's first reads search for the question and the item it names, never the page's
name, so a question asked on the Review queue page reads the worklist only when it asks
about what waits. A follow-up question searches with the question asked before it, so "And what if renewal fails?" searches with the subject asked about before. Its remove button, **Don't include this
page**, sends nothing about the page for that question; the next question, or another page,
carries the chip again. The chip's tooltip says the question names the page and that ×
leaves it out. **Ask about this** adds the item to the chip for one question ("Includes:
Memories · key user/pref/lang"; the line names the memory's key, writer agent and the user
and session it is filed under, the document's source URI and title, or the result's rank,
key and the query its rows came from, each quoted). It is in the memory drawer's footer
after Edit, in the document preview's actions before Download, and on each Recall lab result
row as **Ask**. It closes the drawer or the preview without handing the focus back to what
opened it, opens the panel in the mode the window gives with the focus in its field, keeps
the question being typed and sends nothing. The item leaves with the chip, after the
question is answered (one the route refuses comes back to the field with its chip), and when
the page, the namespace, the org or the signed-in person changes. On a conversation about
another namespace it starts a new one in the header's namespace, the question being typed
and the chip moving to it, and says "New chat in `<namespace>`; the one about `<old>` is in
History." While an answer is still coming in there, it starts none: the panel asks how to go
on with that conversation, as after any switch of namespace, and the chip keeps the item.
The button is there for anyone the assistant's route admits on the namespace. It is
unavailable, with the reason, while the assistant cannot answer, on a header namespace that
holds no memories, on a document of a collection linked on the Documents page (the answer reads
only the header's namespace), in the drawer of a memory read in another namespace than the
header's (a search hit's), whose tags and entities then name that namespace and lead to no
page of the header's, and in the drawer while an edit or a rename is open ("Save or
cancel the edit first."). Where the deployment's chat is not set up it is absent: it only
ever asks a model.

One panel serves every window width:

- **Beside the page** from 1280 px, the page keeping at least 640 px: 360 to 720 px wide
  (420 by default, and narrower before it covers the page), resized by its splitter's drag
  or arrow keys (a wider grab strip under a finger), and not modal, so Tab moves between the
  page and the panel. A navigation leaves it open.
- **Over the page** below 1280 px: full height at the right, the page dimmed and inert, the
  focus kept inside until it closes. A navigation, Back and Forward close it.
- **Full screen** under 640 px, with a history entry of its own: Back closes it.
- **Expanded** from 1024 px: **Expand** makes the open panel a window over the page,
  anchored at the right and full height, leaving a 24 px strip of the dimmed page at the
  left; its content keeps a reading width. The address, the history and the page under it do
  not change. **Collapse**, Esc or a click on the strip returns it to the mode the width
  gives; **Close** closes it, and the next open is docked. A navigation from it (a link in a
  card, Back, Forward) leaves the window first: beside the page the panel stays open, over
  it the panel closes. A window narrower than 1024 px collapses it.

Esc closes it from inside (after any menu or popover open in it), returning the focus to Ask
AI (expanded, Esc collapses the window). A change of width moves the panel to another mode
without losing the focus or the question being typed. It reopens on reload only where it
sits beside the page, never expanded. A bookmarked `/assistant` address lands on the
account's landing page and opens the assistant over it (expanded from 1024 px).

**Chat not set up** means the native assistant is disabled. The panel says
"Chat isn't set up" and links to the
[assistant configuration guide](../operations/assistant.md). Loom's own reads remain
available as starters. Their cards are not saved, and **New chat** empties them. History
can open saved conversations read-only.

An invalid configuration says "Chat configuration needs attention", with **Try again**.
A platform or namespace admin also gets a link to Admin › Health. Other callers are told
that an admin fixes the configuration. Before a question is refused, these states show
starters without a question field. If an invalid provider or budget configuration refuses a question, the panel keeps its
draft editable while **Ask** and **Edit** remain blocked; correcting the
configuration lets the caller continue with that draft.

With auth off, a server that has not read its token revocation list or signing keys recently
(`revocation_list_unready` or `signing_keyring_unready`) says "Chat can't answer yet", and
the state clears once the server reads them. The panel, the launcher's tooltip ("token state
out of date") and the Assistant row in Health say so in place of the configuration wording;
otherwise the state behaves as an invalid configuration does.

**Why it cannot answer** is said for the person reading it, with a link only for someone who
can open the page it names: the assistant disabled, unconfigured or failing its configuration
(`/v1/health/ready`'s `assistant` check, read when the panel opens and every 10 s while its
configuration fails or its token state is out of date; a read that takes over 10 s counts as
failed, and the chat route's refusal then decides), and the chat route's refusals by their
`detail.reason`: an org-wide or narrowed token (also read from the token's own claims), a token
that expires before an answer could finish, and model calls switched off for the org (see [the
assistant identity checks](../architecture/assistant.md#each-callers-own-identity)). A model
provider that failed the server's last assistant call (the `assistant_provider` check's
`provider_failing`) blocks no question: only an answer that succeeds clears it, and an answer that fails says why. **Try again**
reads readiness again and asks a refused question again once nothing refuses it, with what
the chip shows then; when the chip's line would make it longer than the route accepts it
sends nothing, leaving the question in the field, which says why, or, with other text there,
saying why in the panel. **Health** shows the same check as its Assistant row, once
readiness can be read: to platform admins always, and to anyone else who opens Health while
the assistant sets up or fails. For `provider_failing` the row says the assistant's last model
call on this server failed (the provider refused or failed it, or the answer passed its
output bound), that questions can still be asked and that the next answer that succeeds
clears it.

**The header search answers a question in place.** Its results end with an **Ask AI about
"`<the text>`"** option, with a visible **Ask**, under an **Ask AI** label; for text that
reads as a question (three words or more, ending with "?" or opening with a question word
such as what, how or is, or with explain, summarize, show me, tell me, list or compare),
unless it holds a search filter (`tag:`, `namespace:`, `type:`), that option comes first
instead. After keywords it follows the results once the memory search answers, so an Enter
before then asks nothing. No option shows a key, and Tab leaves the field as it does
anywhere. Typing never asks: choosing the option (a click, or Enter while it is highlighted)
asks the question through the assistant as the panel's **Ask** does, in the conversation
shown when it is about the header's namespace and otherwise in a new one, with the page's
line (none once the panel's page chip is removed) but without an item **Ask about this** set
for the panel's field; what is typed in the panel's field stays. It reads the namespace's
default answer set, never the set the panel's Reads chip picked. A card headed **Ask AI**
then sits on top of the results, which stay listed under it: the answer's first lines as
they stream, each citation in them drawn as its number that, once checked, links to its row
under the card, its working line, and once checked the label and sources the panel shows (on
a phone, 44 px rows with their text centred), with the panel's note when some of the set
went unread; its end is said once in the assistant's live region. Its one action,
**Continue in chat**, the first option under it, opens the panel on that conversation, the
question and answer its last turn. A question the card could not ask
(another answer coming in, or another tab holding the conversation) waits in the panel's
empty field. Closing the search while it answers leaves it answering: Ask AI shows the
answer coming in, then ready. Where the chat is not set up, a reason keeps the assistant
from answering (the token's own claims included, and a refusal the route gave earlier; the
setup starting or failing keeps the option, and the card says a refusal it causes), the
header's namespace is not a memory namespace (a code, tracker or collection one), or the
question with its page line is longer than one request carries, the search offers no Ask AI
option. Where it can be offered the empty field reads "Search or ask a question", and while
it is offered, a search that matches nothing says no "No matches" and gives no filter tips.

**Conversations are kept in this browser**, never on the server: 30 days from their last
use, the newest 25 turns of each, up to 256 KB a conversation and 2 MB in all, and listed
under **History** only for the person and token scope that asked them and the namespaces
their token reads. History is the panel's own view: its header reads **History** after a
**Back to the chat** button, the chat shown is marked, and choosing a row opens it. Each
row's menu holds **Delete**; at the end the privacy line and **Delete all chats**, confirmed
inside the panel. With auth off they are kept for the single user, so whoever uses this
browser sees them. With no one to save chats for (a session whose whoami names no subject),
History shows "Chats aren't saved in this session." Signing out, or another person signing
in, deletes them (a sign-in after auth off deletes the single user's); a session that
expired only hides them until the same person signs in again, and no other tab can write a
deleted one back.

One answer runs in a conversation at a time, across the browser's tabs. Ask in a
conversation another tab is answering in sends nothing, says so, and leaves the question in
the field; the other tab's answer appears here once it ends. Where the browser has no Web
Locks (a page served over plain HTTP, not from localhost), each tab answers on its own,
every save keeps the turns another tab finished, and an answer still unfinished an hour
after it started shows as stopped.

#### Answer feedback

A finished answer whose run takes a label shows two thumbs before **Copy**, **Good answer**
and **Bad answer**, each named with the answer's number and pressed while it holds your
label. A thumbs-up stores `correct`. A thumbs-down stores `unsure` first and then opens a
dialog that says so and asks what was wrong: **Wrong** or **Partly correct**, and "What
should it have said? (optional)", a note up to the length the server took when it answered
(`answer_feedback_note_chars`, 2,000 characters by default; no note field when it takes
none). **Send** replaces your label with the choice, or stores `unsure` with the note when
nothing is chosen. Closing the dialog sends nothing, so `unsure` stays. Pressing the
pressed thumbs-up withdraws your label. Pressing the pressed thumbs-down sends nothing and
opens the dialog again with your choice selected: **Send** replaces your earlier label and
note, and **Remove my label** withdraws it. While a label is saved both thumbs read
"Saving…". While chat is set up, whatever keeps Ask AI from asking a question leaves the
thumbs as they are: a label names the answer's run.

A note goes to the namespace's admins with your name, whatever you chose: it waits as an
answer report under Review queue → Reports → Answers, and only an admin who reads every
namespace the answer read sees it
([answer reports](../architecture/assistant.md#review-drafts-and-answer-reports)).
**Wrong** also opens a review draft on each item the answer cited that you read, and
"Sent." says how many. The dialog names the account that maintains the first document the
answer cited that Loom verified, in the namespace the answer read it from, or the
namespace's steward, when one is set. A note longer than the server
takes now is said on the note field, which keeps the text, and **Send** waits until it
fits. An answer the server no longer holds says "This answer can't take feedback."; any
other failure says "Not recorded:" with the server's words and the request id. Your label
is kept with the conversation in this browser, so a reload shows the pressed thumb; the
note is not. An answer whose record the server did not keep, or from a server that records
none, shows no thumbs ([answer feedback](../architecture/assistant.md#answer-feedback)).
Nor does a conversation History opens while chat is not set up: it is read-only and keeps
no label.

### A page's address and its namespace

A page's URL names the namespace it shows, first in its query
(`/memories?namespace=team-notes&memory=api%2Frate-limit`), so a reload or a shared link
shows the same namespace.

- **A link's namespace** opens in that tab when the account can read it: a namespace its
  token claims, or one it holds an active grant on. It is never saved as the picked
  namespace.
- **A namespace the account cannot read**, a pending request included, opens a page that
  says so, with the namespace picker in the header and a way to continue in the default
  namespace. Unless the server admits the token past its claim and grants (below),
  nothing of the link's namespace is read.
- **The link of a token the server admits past its claim and grants** (whoami's
  `reads_org`: an org or platform admin's own reach in the token's org, or a `*` claim)
  to a namespace no claim or active grant opens, a pending request included, first reads
  `namespace.get` for it. Found live, the namespace opens,
  and its pages, the picker and the header search's Jump to follow its kind. Not found (a
  repository before its first index pass has no namespace row yet), deleted, or refused (a
  restricted namespace, or a repository, which an org admin's reach does not cover), the
  page above opens. Where a request is waiting, it says so. Otherwise it says Loom finds no
  namespace by that name that the role reaches, and that a restricted namespace or a
  repository needs a grant, from one of its admins. A token of org `*` reaches no org this
  way: whoami answers `reads_org: false`. The dashboard opens such a token's own space `*`,
  so its denied link's page says the token is of no one org: it works across orgs over the
  API, and the dashboard opens one org at a time. It names the next step: sign in, or use a
  token, of the org that holds the namespace, or for a platform admin, open that org from
  Admin → Orgs (Open in dashboard). When `namespace.get` cannot answer, the link opens and
  the server answers each read. A URL without `?namespace=`, or a link that stays denied,
  reads `namespace.get` the same way for a saved pick that no `namespace.list_mine` row
  names, a claim the list leaves out included, and opens it when found live.
- **A link whose `?namespace=` is a collection** opens that collection on the Documents page
  (`?collection=`), on the default namespace: the header never holds a collection.
- **A URL without `?namespace=`** opens the default namespace: the saved pick while the
  account can still reach it, else a namespace it administers (its personal namespace
  first, then its oldest admin grant), else its first claimed memory namespace; a
  benchmark namespace only when nothing else is reachable, and a collection never. A token that reaches only repositories and tracker
  records opens the first of those on the pages that need no memory namespace; a memory
  page then opens on none and says so. An account that reaches no namespace but reads a
  shared collection (as `collection.list` says, or by a grant of its own when that cannot
  be read) lands on the Documents page; a person's own collection alone does not count. A claim
  `namespace.list_mine` leaves out (a soft-deleted namespace a claim names for its
  take-back, one a revoked grant caps) is neither landed on nor offered in the picker; the
  token's claims stand in for the list only when it could not be read.
- **With no namespace selected**, the memory pages and Skills, Graph, the Review queue,
  Policies and Regression suites, which read only the namespace in use, say so instead of
  reading, and a `?memory=` link opens no memory. The Documents page opens the person's own files.
  The header's search lists no documents, profile or memories, only the namespaces under
  **Jump to**, and New and an agent's **Forget its memories** are unavailable, with the
  reason. Guardrails, Health, Holds and erasures, the Audit log, Settings and Usage keep
  what they show of the org and say why their namespace's parts are empty: Holds and
  erasures opens, and only its Legal holds tab says so. For an org admin, Health's projection
  failures and Usage's breakdown by namespace then cover the org's namespaces they can
  read, with each row's namespace named, and Retry says it reaches across the org.
- **When the membership read fails**, a link to the saved pick still opens, since the server
  answers its reads, and any other link opens a page that says its access could not be
  checked, with Retry and a way to continue in the default namespace. A URL without
  `?namespace=` then opens the saved pick only when the token claims it, else its first
  claimed namespace.
- **A key that names one namespace's object** leaves the address when the namespace is
  switched: an open memory, document, run or report, the item the Review queue's
  **Owners & review dates** tab marks, and the name its Definitions tab is filtered to (`term`). The
  Review queue also drops `term` when another of its tabs opens, and the states its Schema
  checks tab is filtered to (`check_state`) when another tab opens or the namespace is
  switched.
- **Back and Forward** never switch namespace: an entry made in another namespace opens
  nothing it names, and the address names the page's namespace. The one exception is Back
  from a tracker's Patterns board, which returns to the namespace its Open left. A
  conversation opened from a memory read in another namespace (a search hit's source
  conversation) is read there while the page keeps its own: its entry names the
  conversation and its namespace, Back and Forward reopen it there, and closing it makes
  the entry the page's.
- **On the bare root**, a default memory namespace opens on Memories (the landing rules
  above give the rest), and `?view=` names another page by view id or path
  (`/?view=memories`, `/?view=admin/health`) and `?memory=<key>` opens that memory on
  Memories.
- **A single sign-on** started on a page returns to it, within ten minutes.
- **The namespace picker** lists namespaces only, each with its description, and folds
  repositories, tracker records and every three or more memory namespaces whose names
  share a prefix into groups of their own. An org admin's picker also lists its org's
  memory namespaces (`namespace.list`) in **Other namespaces in your org**, a group that
  starts open, and so does a namespace a link opened through the reach described above.
  Picking one opens it as such a link does. The org's namespaces you have not picked or
  opened stay out of the questions bell and the Runs board; one you picked or opened joins
  them. A uuid in a name counts as one part, so names
  built as `<kind>-<owner uuid>-<id>` fold per owner. A namespace you reach and have
  not taken up is badged **Not in your sessions** until you pick it there
  (`namespace.mark_seen`): picking it takes it up, which is when
  [its guide and pinned memories reach your sessions](namespaces-and-sharing.md#what-a-session-is-given-from-other-namespaces).
  A namespace a client token reads through its creator keeps the badge until the creator
  takes it up.
  A collection is never listed there, nor in header search, Namespaces in your org or
  the copy dialog's targets: it is known by its reserved `col-` name, and the picker's
  footer links to the
  Documents page, where collections are. **Find public namespaces to join** follows your
  namespaces until you have joined one; afterwards, and while you search, it is in the
  footer. **Invite people to this namespace** in the footer opens the members of the
  namespace in use on the add field; below admin (maintainer on a repository) it is
  unavailable, with the reason. The footer also says in one line what a namespace holds:
  memories, code or tracker data.

### The admin drawer

Admins of the current namespace get a drawer with the Rules and Observe groups; org and
platform admins also get Access, and platform admins Deployment. A viewer never sees an
entry that would answer 403, except while the caller's roles cannot be read (the membership
read has not answered or failed, or a scoped or delegated token's roles were not read): the
drawer then stays and the server decides each call. Guardrails is listed for an org admin,
and Policies while the deployment checks history policies (`LOOM_POLICY_MODE` is `shadow` or
`enforce`, which `/v1/health` reports as `policy_mode`).

| Group      | Page                    | URL                  | What it is for                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ---------- | ----------------------- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Rules      | **Guardrails**          | `/admin/guardrails`  | For an org admin: the org's and the namespace's extraction rules, the org's model-call switch and its [outbound screen terms](memory/conflicts-and-refusal.md#outbound-screen) (read when the panel is opened: add one or a pasted list, search, remove, and each detector's action), and with no namespace selected all but the namespace's rules. The namespace's never-save patterns are on **Settings** › **Memory**, which the page links to.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Rules      | **Policies**            | `/admin/policies`    | History policy rules, a dry run of a hypothetical call, and the decision ledger. With policies off, the page says so and how an operator turns them on.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| Rules      | **Holds and erasures**  | `/admin/legal-holds` | Two tabs. **Legal holds**: the namespace's [legal holds](memory/retention-and-erasure.md#legal-holds), and for an org admin every namespace's, each with its matter and how many documents it covers; a hold's panel lists its targets and documents, edits its matter, removes a target and releases it, after a preview of what the change lets run. A held document or source shows a namespace admin a **Legal hold** badge that opens its hold, as its row menu's **Open legal hold** does. On a release that places holds, **New legal hold…**, the panel's **Add targets…** and a document's or a source's **Place legal hold…** place one; this release hides them. **Erasures** (`?tab=erasures`): erasures with each one's details and, by role, erases or exports one namespace or what is filed under one user id; with no namespace selected only the org-wide scope is offered.                                                                                                                                                                                                                                                                                                                                                                            |
| Rules      | **Regression suites**   | `/admin/suites`      | On a memory namespace: its [regression suites](regression-suites.md), each with what it covers, its cases by kind and its revision. New suite creates one; a suite's page edits its keys, prefixes, documents and cases and publishes the changes as one revision; Retire leaves a suite covering nothing. See [Regression suites](#regression-suites).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| Observe    | **Health**              | `/admin/health`      | Three tabs. **Is it working**: a platform admin's worker status, with what the retirement of source copies counted in its newest pass and over 28 days; an org admin's projection failures, retried or dismissed; an admin's repairs (apply expiry, re-embed, remove an extractor's facts, roll back, snapshot and restore). **Is it good**: extraction quality by namespace; for an org admin, how agents in the namespace spend their calls; the namespace's memory report over 7, 30, 90 or 365 days (it counts memories older than the window that were not served in it), search gates and recent extractions; the [user corrections](memory/user-corrections.md#the-weekly-rate) by ISO week and your own, which you dismiss; the namespace's consolidation runs. **Sources**, for an org, platform or namespace admin: each document source's state, last sync, success age against its bound, last error, rate, failed items and last probe, with the totals of the sources the admin may see, and each live source with its breaker and outcomes; for an org or platform admin also a State filter ([every source's health](knowledge.md#every-sources-health)). `?tab=` names a tab or a section.                                                              |
| Observe    | **Audit log**           | `/admin/activity`    | The audit feed, one readable line per event; the Exposure tab shows which readers read the namespace's memories and one user's owner report, and the Reads tab lists the read receipts of the namespaces the reader administers.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| Observe    | **Usage**               | `/admin/usage`       | Two tabs. **Spend**: LLM and embedding cost by day, operation, agent, user or model (by model, each row is that model's own cost, and an op of two models counts in both rows), or by turn, run or session (its **Cache read** column counts the prompt tokens read from the provider's cache; an assistant answer's run counts the answer's own model turns, the figure its completion reports, and not its tool calls'), the namespace's daily cap, and on **Coding agents** the coding agents' own model spend. **Clients** (`?tab=clients`): which clients connected in a window (`agents.connected`), with the namespaces each wrote to, its primary namespace and when it was last seen; confirms a new MCP connection works. A namespace admin can forget every memory one client holds there.                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Access     | **Users**               | `/admin/users`       | Org and platform admins only. **People** lists every subject with a grant or an owned namespace outside the restricted namespaces the admin cannot read, those grants (namespaces, collections and repositories) and roles, which accounts are org admins, last activity, and releasing a namespace whose owner lost their password. A platform admin, or an org admin of the org, makes an account an org admin or removes one (**Make org admin**, **Remove org admin**), after a confirmation that says what the role reaches; the org's last org admin cannot be removed there ([org admins](../guides/tokens-and-grants.md#org-admins)). When Loom cannot check which namespaces the admin can read, the page lists nobody, says so and offers **Retry**; **Load more accounts** answered that way adds nothing and says so; an answer that left something else out shows the "Part of this answer is missing:" notice of the Memories search above the list. **Credentials** (`?tab=credentials`) lists the stored credentials the admin answers for, within its view. **Bots** (`?tab=bots`) lists the registered bots ([the Bots tab](#the-bots-tab)).                                                                                                           |
| Deployment | **Orgs**                | `/admin/orgs`        | Platform admins on a deployment that requires sign-in: every org in the directory, with its state, origin, cell (with a router) and owner claim, filtered by state and origin, and with no router the orgs that hold data with no directory row, each with **Register**, which opens Create on its name and warns that the org already holds data; create an org, edit its display name, issue a new owner claim (shown once), suspend or reactivate it, and delete a suspended one after typing its name. A **Limits** column shows each org's memories, documents and repository limits beside its usage, with "near limit" from 80% and "at limit" at the limit, and **Set limit…** sets or clears an org's own limit; on a ClickHouse-only deployment only the repository limit holds, and the page says so ([org limits](../architecture/org-quotas.md#orgs-page)). **Open in dashboard** makes an active org the one every page of this browser tab reads and changes, starting at its **Users**; the account menu names it and goes **Back to org** the token's own. A Postgres deployment with no router, and a router cell other than the first, have no org directory, and the page says so ([the org directory](../architecture/cells.md#the-org-directory)). |
| Deployment | **Deployment settings** | `/admin/settings`    | Platform admins only: every setting the deployment runs with, where each value comes from, and the live ones to override or reset, with their history.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Deployment | **Instance transfers**  | `/admin/transfers`   | Platform admins only: exports of whole orgs, each stored bundle's download, an upload of a bundle exported elsewhere, and its import, planned first and applied as reviewed ([consolidation](../operations/consolidation.md#from-the-dashboard-the-api-or-the-sdk)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |

Usage warns when the namespace is over its 24-hour cap, and otherwise counts the clients new in the last 24 hours. The header
carries a task bell (the questions for the person across the namespaces they read, and the selected namespace's triage
and blocked-on-person items; [answering on the Tasks page](tasks-and-decisions.md#answering-on-the-tasks-page)) and a
pending-approvals bell (grant requests the person can decide; for an org admin, also those on a namespace with no
admin, marked "no admin", or "no maintainer" on a repository). The phone's More sheet lists the same admin entries
with the same badges; a badge whose read fails is hidden.

**Health** answers two questions, one tab each. **Is it working** holds what an admin acts
on: **Background workers** (for a platform admin), **Writes not fully indexed** (the
projection failures, for an org admin) and **Repairs**. **Is it good** holds the quality of
what is stored: **Extraction quality**, **How agents use memory** (the operation mix of
agents' calls, for an org admin; the calls the dashboard and Ask AI make for a person are
not counted, and the section says so), **This namespace's memory** and, once the namespace
has a consolidation run, **Merged memories**. The operation mix's **Whole org** choice counts the org only for an
admin that reads all of it: for one a restricted namespace or a repository is hidden from,
the org is counted per namespace, so the namespace's mix stays and a note takes the
choice's place, or, with no namespace picked, the section asks for one. Each section says in a sentence or two what it shows and what to do
about it. On **Is it working**, a healthy part stays short: with every worker healthy the
workers' toolbar reads **All systems running** and their table opens from **Workers (n)**,
with no projection failure open that section is one line saying no write is waiting on a
projection, and **Repairs** stays folded until it is opened. Above the workers' toolbar a
platform admin sees the **Governance journal** row: the journal's state, its sentence and
repair, and its store, failure domain, genesis, coverage start, first covered restore
point, oldest undrained row and lag ([governance
journal](../architecture/governance-journal.md#verification)). A platform or org admin opens
on **Is it working**, anyone else on **Is it good**, and only the open tab's sections read.
The address carries a tab picked other than the one the page opens on (`?tab=good` or
`?tab=working`), and a value that names no tab or section leaves the address as the page
opens; `?tab=` naming a section (`workers`,
`projections`, `repairs`, `extraction`, `opmix`, `namespace` or `consolidations`) opens its
tab scrolled to it, and `?tab=repairs` also unfolds the repairs.

**Sources** (`?tab=sources`) shows to an org or platform admin and to anyone who
administers a namespace; for anyone else `?tab=sources` opens the page's home tab, **Is it
good**. It holds two tables. **Synced sources** lists each document source with its
namespace, name, kind, state, last sync, **First complete** (when its first complete
listing ended; "—" until its first complete listing, and for a source whose sync you are
not shown), **Progress** (how far its current listing has come, in the words the Library's
Progress column gives a listing: "40 of ~120,000 documents, 2 pages so far · 1,210/h"; a
re-derivation's progress, which that column shows while no listing is counted, is not
shown here), **Success age / bound** (the time since its last successful sync against the
age its copies may reach before it reads as behind: "2h 0m / 3h 0m"; a failing source
keeps ageing), upstream rate in a namespace you administer, **Failures** (its failed items
by class: "3 failed (item) · 5 queued", or "none") and **Probe** (how its last probe
ended, why, and when: "Failed ×3: credential refused"), with the last error under the
state. A line above the table totals the sources and the failing ones among them ("7
sources · 2 failing"). **Live sources** lists live sources with their engine, breaker and
outcomes of the last 24 hours, the three largest first. For an org or platform admin a
line above the synced table says how many sync turns each pod that runs them runs at once
(`knowledge_source_sync_concurrency`), read again with the rows.

An org or platform admin reads the org's sources a page at a time with **Previous** and
**Next**. The totals line comes with the first page and stays while paging; it counts every
page of the sources the admin may see, so a restricted namespace enters it only with a
grant on it. The **State** filter lists the sources of one state, from the first page, and
**All states** lists every one again from the first page. A page under the filter reads a
bounded number of sources, so it may hold fewer rows than a full page: with no match it
reads "No matching sources among the sources this page read", and **Next** reads on, or
"No matching sources" once nothing is left to read. A server that does not filter yet shows
every state's rows under the line "This server does not filter by state yet." The live
table lists each live source that ran in the last 24 hours or changed its breaker in the
last 7 days.

A namespace admin reads the namespaces they administer five at a time, with **Show more**,
from each namespace's own lists, and the totals line counts the rows loaded. Those lists
give a source's state, success age and bound only when it is shown to every reader of its
namespace, so a mirrored, connected, crawl or worker's source reads "—" in those cells.
Both paths show the first complete listing and the progress that the source's
`knowledge.source.list` entry answers the caller; a server that does not report them shows
"—". The live table lists the live sources registered in those namespaces, up to 1,000 of
each: a line above the table names a namespace that answered 1,000. The tab reads the rows
shown again every 30 seconds, only the first five namespaces on a namespace admin's tab,
and a failed refresh keeps the rows with a line that names when they were read and
**Retry**.

Each row of the workers' table says what the worker does and its state:
**Healthy**, **Degraded**, a count of consecutive failures, **Stalled — overdue for a
tick**, or **State unknown** from a server that answers none. A last pass that did not
end ok shows its verdict in place of **Healthy** or **Degraded**: **Idle — ran, nothing
to do**, **Partial — a leg failed**, **Timed out at its deadline**, **Last pass failed**
or **Cancelled — process stopped mid-pass**. A worker that is off says
why on its badge, **Not run in this mode** for one the answering process's mode does not
run, and disabled workers are folded behind a button such as **Show 3 disabled
workers**. **Details** opens a row's last pass:
**Items**, **Rows written**, **Model calls**, **Spend** and **Partial failures**
([seeing what the workers did](../reference/workers.md#seeing-what-the-workers-did)).
**Merged memories** lists each consolidation run as **Written**, **Failed** or
**Skipped**, with **Details** for why, the memories it merged or did not, what it wrote
and the model. The section lists the newest 50 runs and says so when it holds that many.
Under **This namespace's memory**, each row of **Recent extractions** says its status, and
a failed or pending one that was tried also says the attempt, as in "failed · attempt 2".

**Audit log** sends five filters to the server: the window (7, 30 or 90 days, a group of
buttons named **Time window**),
**Only my actions**, the two a row's **Details** offer, **Only this actor** and
**Only this event type**, and one team vocabulary term, read from the address as
`term=entity_type/customer` ([a term's history](team-vocabulary.md#a-terms-history)). Each
of the last three is shown as a chip that removes it; the term's chip reads
**Term: customer (entity type)**. A term's history is read whole, so while a term is set
the window is unavailable and the page sends none. The text field filters
only the events already loaded, as its placeholder says, and the count then reads "3 of
50 loaded events match". The window and the three chips are in the address (`period`,
`actor`, `event`, `term`). An org admin, who reads the whole org, sees a **Namespace** column. A
row's details show the request id with **Copy** and, for a row of the picked namespace,
**What this request served**, which opens the request's panel on the Runs page. When the
server reports audit rows it could not write, a notice above the list says "This log may
be incomplete."
([limits and failure modes](observability/audit.md#limits-and-failure-modes)). A page that
lists no row while older ones remain, as when its rows name labelled rows the reader does
not read, says that no event is loaded yet, never that there are none, above **Load more**.

The rows of one automatic pass are one line, at the place of the pass's newest row:
"214 meeting transcripts deleted for good from `weekly-planning` by the source's
retention", "3 deletions deferred by a legal hold", "Purged 214 documents", "Older
versions purged from 12 documents by an erasure" (the documents stay). A pass that
removed documents for two causes, such as retention and an exclusion rule, is two lines,
and so is an erasure that purged kept documents' older versions and deleted documents
whole. The count is of the rows loaded, with "+" while **Load more** can add to it, and
**Documents** under the line reads the pass back and lists each document by its item
type, item time and cause, never by its title. **Show previews**, off by default, draws
the rows of previews too (a retention dialog's Save, a legal hold's coverage check, a
namespace registration that wrote nothing), whose number is shown beside it ("12 previews
hidden"); they stay stored either way.

An admin of the picked namespace has **Check a document**: give a document's address, or
a Google Drive or Slack link to it, and the dialog says whether and why it was deleted
("Deleted for good by the source's retention on Dec 3, 2026, 14:12 UTC, pass
p_9f2c41d07a3e."), then lists each matching row. A Zoom link names no stored transcript,
so on a namespace with a recording source **Meeting date** takes the source and the
meeting's UTC day instead and answers one sentence per transcript of that day
([checking whether a document was deleted](memory/retention-and-erasure.md#checking-whether-a-document-was-deleted)).

The **Reads** tab (`?tab=reads`) lists the [read receipts](observability/audit.md#read-receipts)
of the namespaces the reader administers, newest first, 50 a page. It shows to an org admin and
to an admin of any namespace of the org, whichever namespace is picked, and to nobody else. The
filters are labelled by what they match: **Namespace** (every namespace the reader administers
by default), **Reader (exact principal)**, **Person (as reader, person read for or audience)**,
**Bot**, **Source**, **Item kind** with **Item key**, **Request id** and **Run id**; **Apply
filters** sends them. An address with `?run_id=` opens the tab filtered by that run, as a
labelled output's **Reads of this run** link does, and the address follows the run filter
applied. The window is the page's **Time window**. The table always shows the time, namespace,
operation and item, and of the source, leg, credential, bot, reader, person read for and
audience columns only those that hold a value on the query's first page; the choice holds
across **Next** and **Previous** until a filter or the window changes. A row's **Open request**
opens a dialog that lists every receipt of that request the reader can see over the same
window, with none of the tab's other filters, 50 a page on pages of its own ("Receipts 1–50
and more"); closing it leaves the table on its page. A page that expired says "This page
expired. Start again from the first page." with a button that does, a reader who
administers no namespace is told so, one who picked a namespace it does not administer is told
that of the namespace, and while the servers finish an upgrade the tab says that instead of
retrying.

### The Bots tab

**Users → Bots** (`/admin/users?tab=bots`) lists the registered bots: an org admin's own
org's, and those of every org that admits a platform admin, whose rows also name the org.
Each row shows the bot's ceiling, the namespaces and roles it is registered with; its
flags in the words `loom bot list` uses, with a line for each flag this build does not
know; its use within your view, the requests and spend the ledger counts for it over the
last 24 hours in the namespaces you can read; and whether it is active or disabled. A
bot whose `assistant.ask` answers (the op or the chat route) over the last 30 days, in the
namespaces you can read, went to people it could not match to a Loom account carries
**Answers unmapped people**, with a link to what that means
([chat app identity](../architecture/security.md#chat-app-identity)).
**Details** opens what the bot acts as, its audience groups, its key or issuer, its quota
as set, **Reads as**, and its delegations, read when the detail first opens: **Find**
filters them by a person, **Show more** reads the next page, and **Revoke** ends one after
a confirmation. **Reads as** lists each identity label the bot declares with the sources
that map it. A platform admin also has **Count items** there, which runs the dry run of
`loom bot create --reads-as … --dry-run`: each source then shows each principal its
mapping names, with how many of the source's copies hold a list naming it. A person
target, and one Loom could not check, is marked as admitting nothing, and a source whose
mirror is past what one dry run reads shows its targets as not counted. If the
count fails, the list stays, with the error under it, and **Count items** runs it again.

Every per-namespace field keeps to the reader's view. An org admin who cannot read a
restricted namespace sees none of the bot's role there, of the sources there that map its
labels, of its use there, of its unmapped answers there, or of a consent that names that
namespace alone, and nothing on the page marks what was left out. A platform admin sees
every role a bot is registered with: a role on a restricted namespace admits no bot without
a live direct grant. The mappings, use, unmapped answers and delegations follow a platform
admin's view too. Only a platform admin sets or clears a quota there, disables a bot
(**Disable**, after a confirmation: its tokens are revoked and its next request is
refused), and sees the `loom bot create` command, which offers `--read-only`,
`--grants-only` and `--acting-for` once every replica enforces them. While a replica of the
release before answers, an org admin's listing is refused, and the tab says bots are listed
once every replica runs this release; any other refusal, such as an org that refuses the
subject the token acts for, shows the server's reason.

### The Review queue

**Find a queue by task** opens a list even when it has no waiting items.
For example, choose **Schedule a review or see who last checked an item** to
open **Owners & review dates**. Choose **Revisit a pair allowed to coexist**
to open **Exceptions** under **Conflicts**. Choose **Check a proposed fix and
its evidence** to open **Corrections** under **Reports**. The guide explains which
actions your role allows. A viewer can read a proposal. An admin decides whether
to share it with the team. Writers can file reports and read their own reports.
Admins can investigate reports from anyone in the namespace.

**To decide** holds pending decisions. **Browse** includes history and scheduled
checks. The address carries the open tab (`?tab=proposals`), so a link, a reload
and Back reopen it in its group.

**To decide** shows a queue's tab while something waits in it, with how many, and the
page opens on the first of them. A queue where nothing waits has no tab unless
it is open or the address names it (`/admin/review_queue?tab=upstream`).

When the visible lists are empty, the page offers links to **Browse**. If your
role hides some totals, the empty message applies only to the queues you can
see. If a count fails, open the list named in the notice. **Reports** and
**Corrections** share a tab, but either count can fail on its own. A refresh
can open a queue when work arrives on an empty page. A list you already
opened stays open.

Conflicts, Duplicates, Definitions and Reports also show history. Meetings and chat lists
decisions marked wrong. While a queue has history to browse and nothing to decide,
its tab appears under **Browse** without a count for a role that reads it. A tab that
held something to decide while it was open stays under **To decide** after its last
decision, with no count, until another tab or namespace is opened. A count that
moves the open tab to the other group is announced to a screen reader: "Nothing waits in
Reports: it is under Browse.", or "Reports has something to decide: it is under To
decide." when its count is above 0 and "Reports may have something to decide: it is
under To decide." when its count is not known or was cut short before it found any. A
namespace switch opens the first queue of the new namespace where something waits. The
counts come from `namespace.worklist` calls with `count_only`, each naming at most 20
kinds (what one call takes), the counts the rail's badge sums, read again after each
decision taken in the Review queue, a draft review or a skill's page with `fresh`, so the
count holds that decision. Those calls leave out the kinds and links Loom suggested: the
page counts them in a `namespace.worklist` read of the `link_suggestion` kind alone, with
`count_only`, again each time a worklist answer arrives, the rail's included, so it moves
with the other counts, with `fresh` after a decision; the rail's badge leaves them out.
Conflicts are counted as a person decides them: two memories that are flagged against each
other are one conflict, not two. A tab combines the visible counts of its queues. When at least one
item is known to wait and another count is missing or cut short, a plus sign marks
the total as a lower bound. If no items are known to wait and a count is missing or
cut short, the tab appears without a count for a role that can read it. The page
opens on it only if no queue has a positive count. A queue of kinds the caller's role is not shown has no tab,
and where the role reads a queue it does not decide, a line under the tabs names who does
("An admin of team decides these."), or who decides the rest where the role decides some
of it: a writer its own captured sessions' proposals, an opener its correction, a
participant a meeting's decisions ("An admin of team decides the rest."). The strip
scrolls the open tab into view.

The To decide tabs, in order:

- **Conflicts** groups **Open conflicts** and **Exceptions**. An exception is a pair
  of memories or definitions an admin chose to keep with **Allow both**. It covers
  the recorded text or any text. Removing it allows the pair to be checked again.
  The count covers open conflicts only. A link with `?tab=exceptions` opens the
  exceptions list. Reviewers can request a suggested decision on an open conflict
  unless it names a sensitive memory. A conflict is two memories that say nearly the same
  thing with different values; their keys can differ (`deploy.region` and
  `deploy.primary_region`). The queue lists one line per conflict, named by the keys of
  both memories, and "Conflict 2 of 3" above the open one counts conflicts the same way. A
  memory that no listed memory names back is a conflict of its own, and one flagged
  against by two memories is a conflict with each. Open either key to inspect
  that exact memory. A key starting with `hint:` also identifies a memory.
  A restored copy can share a memory ID with the original. If you can read
  both, an ID lookup can be ambiguous. In **Memories**, search for the key
  in the intended namespace and check the ID before deciding.
  **Swap A and B** changes which memory the decision applies to.
  When both entries are loaded and flag each other, **Keep A** retires B and
  **Allow both** keeps both claims. A new conflict that arrives while you
  review the pair stays open. The suggested decision covers the same pair.
  You can see B's text before its entry loads. Choose **Check next page**
  to look for it. Until Loom finds the pair, it asks before applying a
  decision to every open conflict involving A.
  Open **Other memories named by A** to see which other claims
  a decision can affect. **Keep A in all conflicts** retires the memories
  still flagged against A. **Allow all** can also save exceptions for earlier
  conflicts that have already been settled and proposals still on trial.
  Those proposals stay on trial. This also applies to **Keep this
  restatement** when a memory repeats a replaced value. Keeping the repeated
  claim does not restore a deleted memory. Removing the repeated claim also
  makes any memories still flagged against it active. Only pairs with two
  different, nonempty keys can have a saved exception.
  **Drop A** deletes A after confirmation. **Memories** → **Recently deleted**
  can restore A for 14 days. A restored memory returns to the queue if a live
  conflict still names it.

  Expand **Resolver status and memory sources** to see how many memories are
  waiting for a comparison, have already been compared or were flagged by
  similarity alone. **Show resolver suggestions** checks the loaded pairs and
  up to 500 more memories for
  [current updates](memory/conflicts-and-refusal.md#the-conflict-resolver).
  Loom reads older comparisons as needed. A memory can belong to several pairs.
  When no update is ready, the summary counts only comparisons for the loaded pairs.
  A missing comparison means Loom has no saved judgment for that pair.
  Before accepting an update, check which memory will stay and which will be retired. If a comparison is missing or
  refers to different versions, read both current memories before deciding.
  A contradiction still needs your decision. A separate rule-based suggestion considers
  the keys and pins of the selected memory and its peers.

- **Proposals** are suggested memories awaiting review. Acceptance makes the memory
  available to ordinary searches. A disagreement then goes to Conflicts. The pass and
  fail counts describe graded runs that used the proposal.
- **Suggestions**, in two halves, each read on its own, so one that fails leaves the other.
  The first, **Changes agents ask for**, is what agents
  [ask a person to change](memory/conflicts-and-refusal.md#asking-for-a-change) on pinned
  and protected memories, one card a memory, the one asked about last first; it is left out
  while none waits. A card shows the memory's text now beside each suggested text with the
  changed words marked, how often it was asked ("asked 4 times by 2 agents"), the last
  agent, when and why, and who changed the memory since. No words are marked when either
  text is over 20,000 characters or the two differ too much. A person with the writer role
  decides: **Accept** writes the suggested text as their own change and keeps the pin and
  the protection, and **Reject**, which asks first, closes the request, so the agent that
  asks again is told. A change with no new text reads as a sentence ("An agent asks to
  delete this memory: …") with **Open memory** in place of **Accept**: the person makes the
  change there, which closes the card. A new text for a memory labelled highly sensitive
  after the ask is shown the same way, as a sentence with **Open memory**, and its card
  withholds both texts and the reason. A decision is bound to the version shown: when the
  memory changed since, nothing is written and the card shows the newer text. An accept that
  a pin on another memory of the key or a lock refuses says so on the card.
  The second, **Kinds and links Loom suggested**, is what Loom suggested from coding
  sessions ([link suggestions](memory/link-suggestions.md)), grouped by workstream, those of
  no workstream last, then by the memory each was suggested for. An item reads as the
  suggested kind and status, or as the relation's words around the other memory's text
  with that memory's state (refuted, or set aside and why), then the reason and who said
  what a link rests on. A high-sensitivity memory's text is withheld and named by its key.
  A writer accepts or rejects each item, or every item of a memory with **Accept all** or
  **Reject all**; a rejection asks first, since Loom does not suggest a rejected item
  again. Accepting a link also accepts the kind it needs when that kind's suggestion is
  listed, and otherwise the item says "Accept the kind too". A decision is bound to the
  text read, and an item it did not apply is listed with why ("Changed since you loaded
  it; reload"). **From my sessions** lists the suggestions from the caller's own sessions.
  Lines say when suggestions are paused and why, and how many suggestions name a memory
  the caller cannot read or one that changed since the suggestion was made. While a
  replica still runs a build without these suggestions, their count reads 0 and this half
  says so.
- **Skills**: the skill drafts that wait for review.
- **Document drafts**: for a writer, the agents' document drafts that wait for review,
  each opening its [draft review](#draft-review).
- **Duplicates**: duplicate memories and documents, with the namespace-wide repairs and,
  for one agent, its near-duplicates. **Review all duplicate memories** previews which
  memory to keep in each complete group. Keep the canonical memory or the newest
  by first write time. Uncheck any group to leave it alone. This needs no model.
  **Preview merges** asks the model for the merged
  text of each cluster and writes nothing; under `LOOM_LLM_PROVIDER=none` it is
  unavailable and says why. **Merge selected** then merges the ticked clusters as
  previewed, with no model call, and a cluster whose memories changed since
  the preview is skipped until it is previewed again. The preview of one agent's
  near-duplicates takes a **User**; left empty, it reads the agent's memories that belong
  to no user. A duplicate memory's key opens its text beside the text of the memory it
  duplicates, each read by its id (`memory.get_by_id`) when it opens. A sensitive memory
  shows "Sensitive: read it by key in Memories" in place of its text, a memory the read
  does not find in the namespace shows "Its text cannot be read here.", and a failed read
  says why with **Retry**. Its count is of duplicate memories: the clusters of duplicate
  documents are listed on the tab and not counted.
- **Definitions** helps agents use the team's meaning of a term. For example, Sales
  and Finance may count an active customer over different periods. A writer can say
  which team each meaning applies to. An admin can share one definition under that
  name for agents to retrieve in [search](../concepts/identities-and-namespaces.md#governed-definitions-in-search).
  For every role, the page lists the names whose
  definitions differ, those that need review before those marked as alternatives or
  allowed. Each name shows its definitions side by side, each with the team, product or
  period it applies to and the reason given, which a writer declares in a dialog, and
  **Scope not valid** on a definition whose stored scope the read does not accept.
  `/admin/review_queue?tab=definitions&term=<name>` filters the names whose definitions
  differ to that name, with **Clear the name filter** above that list. For an admin,
  **Allow both** on a name whose two definitions disagree records with a reason that
  both apply; this holds until either is edited, after which the name reads **Changed
  since it was allowed**, or until **Withdraw** on its line removes the record. An admin
  also sees the shared definitions: whether each is governed, why a lapsed one lapsed
  and what brings it back, and the names another definition serves.
- **Reports** groups problem reports with **Corrections**. The count includes both
  reports and corrections waiting for a decision. If only corrections need review,
  selecting the tab opens that list. Direct links keep the view they name.
  - Choose **Report a problem** on a memory or document to flag an incorrect or
    outdated answer. A writer can also choose **Report missing knowledge** on
    Reports to ask for an answer that does not exist yet. Admins see every report.
    Others see their own. **Show all reports** includes resolved and dismissed ones.
  - Open **Corrections** (`?tab=corrections`) to review an agent's investigation
    and any proposed changes. A report can be resolved without a correction.
    An investigation can start with evidence from a run even if nobody filed a report.
- **Upstream changes**: the memories that rest on a memory that changed, grouped by
  upstream, with the actions that settle them ([upstream changes](#upstream-changes)), then
  the memories that name something a replaced decision was about
  ([names](#memories-that-name-something-from-a-replaced-decision)).
- **Entity suggestions**: for a namespace admin, the pairs of entity addresses Loom
  suggests as one entity, with an **Open**, a **Decided** and a **Dropped** view and a
  filter by entity kind
  ([decisions on addresses](entity-graph.md#entity-suggestions-and-decisions-on-addresses)).
  Each end says what it is, then its address: a record's names, origin, partition and
  state, or a name-only mention's text with a link to the Library document of one item
  that mentions it, in that item's namespace; then the pair's evidence and when it
  opened. **Same**, **Different** and, in the Decided view, **Revoke** open a dialog that
  first lists the mentions the decision resolves differently, before and after, and
  records it with a reason. **Same** says which address the pair is shown as, and on two
  records lets the admin pick it. A decided pair no decision holds any more, left so by
  a revoke that failed part way, says so and offers **Revoke**, which finishes it. A pair
  whose record is gone or retired, or a decision already gone, is said and the list read
  again. To a role below admin, opened by its
  address, the tab says who decides. A namespace with no entity kind says so. While a
  replica still runs a build without the list, the tab says so.
- **Meetings and chat**: the meeting and Slack decisions no person confirmed yet, and
  under **Marked wrong** the decisions marked wrong
  ([decisions that wait for review](tasks-and-decisions.md#decisions-that-wait-for-review)).
  It opens on the decisions from conversations the caller took part in when any wait.
  While nothing waits, it is under **Browse** only once a decision is marked wrong, and
  opens there on **Marked wrong**. While a replica still runs a build without the list,
  the tab says so.
- **Learnings**: learnings proposed for promotion, with the curator's drafted answers.
- **Labelled outputs**: the rows an agent derived from namespaces that some readers of
  their target cannot read, which stay hidden from those readers until they are
  declassified ([labels](../architecture/labels.md#labelled-outputs)). It is offered to a
  caller whose `/v1/whoami` answers `declassifies: true` (it holds the declassify role of a
  namespace a label names, or answers for a target that holds derived rows or asks for
  review), and to the namespace's admin, under **Browse** while nothing waits for their
  review. Its count is one `namespace.worklist` read of the `labelled_output` kind, which
  the rail's badge adds to the Review queue count; on a namespace that holds no memory,
  such as a collection, it is the page's one tab, and the rail lists Review queue there
  for such a caller alone. **Waiting for review** lists the runs whose rows wait, each
  opening the dry run of that run's rows, or of its Declared complete writes with **Mark
  reviewed**. Under it, **Rows** and **Removal lapsed** list a label namespace's rows,
  each with its cited items and how many it cites that the caller cannot read, and
  **Declared complete** and **External content** list a target's writes, with a target
  admin's count of the rows it cannot read; a write's **Declassify** drops the namespaces
  of its label whose declassify role the caller holds, and **Mark reviewed** marks its
  run's writes reviewed, those made in no run included. A row written in a run links
  **Reads of this run** to the Audit log's [Reads tab](#the-admin-drawer) filtered by that
  run, for a caller that tab is shown to. A row whose label names a namespace the caller
  does not read shows how many in place of its title.
  **Declassify** opens the dry run (`governance.declassify`): its count, the titles the
  caller reads, the rest grouped, and the namespaces dropped; the confirm sends the dry
  run's hash, and a selection that changed since is refused, read again and shown with
  "The selection changed; review the new count before confirming." A run with more rows
  than one call takes (`declassify_rows_max`) is declassified in parts: the dialog takes a
  written-from and written-before time and dry-runs the run's rows written in that range.
- **Other**: what waits in the worklist kinds that have no tab of their own (memories a
  person contradicted, misleading memories, evidence that changed, stale document
  sections, team vocabulary terms and verifications, overdue stewardship reviews, suite
  drafts and questions), a section per kind that says why its rows wait, each row opening
  where it is settled: a misleading memory opens [Clean up](#clean-up) at its row. A
  question is named by its text, as on the Worklist card, and a question whose text could
  not be read by its inbox. A kind whose count was cut short before it found any is named
  ("Evidence changed: the count was cut short before it found any.").

The Browse tabs, each shown to a role that reads it; an address that names one the role
cannot read opens it with what the role needs. After them come the To decide tabs above
that hold more than what waits, while nothing waits in them.

- **Auto-resolved** shows the last 30 days of automatic retirements. The links
  open the current version of the retired memory and its replacement. Expired
  and deleted memories show their status. **Undo** can bring back a memory that
  automatic cleanup expired for up to 14 days.
- **Owners & review dates** tracks who reviews each shared memory or document and how often.
  **Last review** shows the reviewer and outcome. Choose **Review history** to see
  earlier results, including reviews of content that has since changed. A writer
  can choose **Review** from the item's menu to record a result. Assigning an
  owner alone records no review and does not change access or ranking.
  An admin chooses **Owners & review dates** from the item's menu. The dropdown
  lists active members of the namespace. Choose a writer or admin. Viewers
  need writer access before they can take responsibility. Groups supplied
  by an identity provider can already own items and keep their assignments. For example, the support team can review the refund policy every 90 days.
  Naming a fallback steward alone adds no items. For every role, it
  shows each item's steward, the state of its review, its last and next review and what
  keeps the steward from acting, with the namespace's counts and filters for the
  caller's own items, for items with a problem and by state.
  `/admin/review_queue?tab=stewardship&target_kind=<memory or document>&target_key=<key>&target_agent=<agent>`
  lists that item first and marks it **Selected**, or says that the item is not under
  stewardship any more. A writer who is signed in as a person records a review from the
  row, in a dialog that shows the whole content and records only the hash of the text
  shown; for a document, the dialog says what the review covers and what the extraction
  did not read, and for a correction request it asks what is wrong and files it as a
  report on the content read before it records the review. An admin chooses
  **Add for review**, finds a shared memory or document, then picks an owner and a
  review interval. For matching memory keys, check the writing agent. The picker
  skips keys starting with `chunk:`, which open passages, and the writer `*`, which
  matches any writer. A memory by an unnamed writer and one by the default
  writer can have the same key. The first review
  is due immediately. An admin can also start from the memory's More menu or the
  document's row menu on the Documents page. The row in the queue lets an admin
  change or remove an owner or stop scheduling reviews. A backup owner covers items
  already on the list. Under the backup owner, the **Weekly reminder** line shows
  the task inbox the namespace's [weekly
  reminder](../architecture/stewardship.md#reminders) is posted to, and whoever may
  change the namespace's settings picks one of the namespace's inboxes or turns the
  reminder off.
- **Schema checks** flags saved instructions that rely on a table or column that
  changed. From a shared memory or document, an admin chooses **Attach check**
  and declares what the instructions need in a registered ClickHouse source.
  A writer can choose **Run check** to compare the metadata, for example to see
  whether `orders.total` still exists with the expected type. The [list of checks](../architecture/schema-checks.md#the-schema-checks-tab)
  shows every role each check's item, source, state and newest
  result, with the namespace's count for each state. A state's chip filters the list,
  and `/admin/review_queue?tab=schema_checks&check_state=<states joined by commas>`
  opens it filtered. A row opens its document or its memory with the Schema check
  section open, and an admin detaches a check whose item is gone from its row.
- **Curator** checks the namespace when an admin opens the tab, even with the
  schedule off. **Overview** explains why each kind of finding needs attention.
  Select one to see its details. A plus sign means the list reached its display
  limit. **Full report** includes the schedule and checks with no findings.

The following sections describe Skills, Reports, Corrections, Proposals, Learnings and Curator.

The rail lists **Review queue** in Context, after Memories, on a namespace that holds
memories, for every role. The phone's More sheet lists it in the same group. The entry
opens `/admin/review_queue` with no tab in the address. A code or tracker namespace has no
entry.

The entry counts the decisions waiting that the caller's role makes: the To decide counts
of the kinds whose settling role (`settle_role`) the role holds, from the page's
`namespace.worklist` read. The changes agents ask for are among them. The kinds and links
Loom suggested are not: that read leaves them out, and the rail does not read them. A
writer counts what a writer settles, such as disputed definitions and document drafts, and
an admin every kind; a viewer settles no kind, so
its entry shows no count and the rail reads nothing for it. The icon warns while
conflicts the role decides wait. The count is read when a page loads, every fifth minute,
and at once after a decision in the Review queue, on a skill's page or in a draft review.
The entry and the Review queue's tabs draw the namespace's latest answer, whichever of the
two read it. A count that cannot
be read shows none, and the entry stays. A token narrowed below the namespace is refused
the worklist, so its entry shows no count. The count is named for what it counts, "1 item
you can decide", since the page's tabs count every kind: the badge's name and its tooltip
say it, and on the collapsed rail it is part of the link's name. While the role is being read the rail shows no entry. When the role cannot
be read, because the membership read failed or the caller holds no grant on the
namespace, the entry is listed with no count and no count is read.

Every client reads the same two counts: `conflicts.list` with `count_only` (`total`, the
conflicted memories, `open_conflicts`, the open conflicts, and `proposals`, the pending proposals)
and `memory.proposals` with `count_only` (`total`, the pending proposals). Each counts
inside the caller's [read scope](../concepts/identities-and-namespaces.md), so a token limited to one user or
one session counts that user's or session's rows only. A `conflicts.list` count comes from
the answering replica's cache, kept for each caller and audience apart, and is at most
`LOOM_MEMORY_CONFLICTS_COUNT_TTL_S` old (60 seconds by default) unless the call passes
`fresh: true`. HTTP, the SDKs and `loom call`
can pass it; the MCP listing does not offer it, so a count read over MCP can be that old.
`memory.proposals` with `count_only` is not cached.
`tests/integration/test_review_counts_across_clients.py` reads one scope over HTTP, MCP,
the Python SDK and the command line and fails when they differ.

The Skills tab lists the skill drafts that wait in the namespace picked in the header, read
with `skill.list` (`namespace_scope: "this"`, `state: "all"` and `open_draft_only`): the
drafts the worklist's `skill_draft` kind counts, so the list and the tab's count agree. Each row
names the skill, says what the draft is (**New skill**, **Update to revision N**, or
**Draft of an archived skill**), who saved it and when; a draft a service account saved says
so, and says **from recorded work** when its save declared the text `derived`. A row opens the
[skill's page](#skills) on **Changes** at that revision, where the draft is published or sent
back: the tab holds no decision of its own. Past one page, **Load more** reads the next and
the count above the rows is the server's. Below `writer` the tab names the role it takes and
reads nothing. On a server that does not serve the skill operations it says skills are not
available there.

The Reports tab lists the [problem reports](knowledge.md#knowledge-reports) filed about
the namespace's memories and documents, the latest change first: every report for an
admin, and for anyone else the reports they filed (under the heading **Reports you
filed** where the dashboard knows the caller is below admin). It opens on the reports that are open, taken or waiting for evidence, and
filters by state and by kind; an admin also filters to the reports assigned to them and,
with **Filed by me**, to the reports they filed.
**By revision** shows, under the same filters, each reported revision with its counts of
reports, reporters and runs and the time of its last report, and a row there opens the
list of that revision's reports. A row of the list opens the report in a dialog: the item
and the revision it is about,
whether that item changed or went away since, the reporter's words, the
[search that found nothing usable](../architecture/knowledge-reports.md#the-search-a-report-names)
as its caller reported it when the report names one, the evidence, the
related reports, each named by its kind and item, and what a maintainer decided.
`/admin/review_queue?tab=reports&report=<id>` opens one report, and `/admin/review_queue?tab=reports&key=<target key>`, the key
percent-encoded, lists the reports about one memory or document. A report that does not
exist, or that is not the caller's to read, shows one notice and no dialog.

**Answers**, offered to an admin of the namespace beside List and By revision, lists the
namespace's labelled assistant answers ([answer
feedback](../architecture/assistant.md#review-drafts-and-answer-reports)). Its name
counts the answer reports that wait ("Answers (2 waiting)"): a person's thumbs-down with
a note that no admin closed, which the tab's count and the sidebar badge count too. When
the first count of a visit opens the Review queue on Reports, the first queue with
something waiting, and only answer reports wait there, Reports opens on Answers.
**Waiting** lists the answers that hold an answer report,
over the whole retention; **All answers** lists the labelled answers of the last 30 days
and filters them by label and by the labeler's kind. Each answer shows when it was
answered, its run id, the label it counts, a Waiting badge, every labeler's latest label
with its note (or "Note hidden: the answer read a namespace you can't read.") and the
memories and documents it cited in namespaces the admin reads. After a person's `wrong`,
which opens a review draft on each cited item, an item offers **Open its reports**, the
Reports tab of the namespace that holds it filtered to its key; otherwise it offers
**Report a problem…**. **Close** on a waiting label settles it; it is unavailable, with
the reason, on a label whose note is hidden, since only an admin who reads the note may
close it, and a refused close says "Not closed".
`/admin/review_queue?tab=reports&reports_view=answers&answer_run=<run id>` opens one
answer, under All answers with no filter, as the Ask AI worklist card's link does. A
server that does not serve the answer labels shows "Answer labels are not available until
the upgrade finishes".

A person files a report with **Report a problem…**, which sits in a memory's **More**
menu beside **This misled** and **Mark as wrong…**, under a document's preview on the
Documents page, on each hit of its **Find a
passage**, on each memory and document row of a run's **What this run read**, and on each
definition of a name that differs on the Review queue's Definitions tab. Its
dialog says that it asks the namespace's administrators to correct the item and that
nothing changes now. It takes the kind (**Incorrect** or **Out of date**), what is wrong
and, optionally, what the item should say, and files one report about the revision on
screen in the namespace that holds the item. Opened from a run's read list, it reads the
item first and reports it as it reads now, with the run's id when the run's namespace
holds the item, and for a document says when it changed since the run read it. After
**File report** it says "Problem report filed", or "You already reported this" for a
report in the same words that an administrator took or asked evidence for, each with
**Open the report**, which opens that namespace's Reports tab at the report; a report in
the same words that is closed files nothing and the dialog asks for other words. An item
that changed since it was read files nothing and says so, and a failure keeps what was
typed. The control stays in view for a person who is not a writer of the namespace that
holds the item, unavailable with the role it needs. A **Schema check** section in drift
has **Report this result…**, which opens the same dialog.

A search on the Recall page that abstained or found nothing offers **Report missing
knowledge…** under its result, unless your private notes are its only rows, and an
answered search of the Documents page's **Find a passage** has it in its status row. Its
dialog asks what is missing and, optionally, what it should say, and files one report
with no item in the namespace the search read. The report names the search by the
request id of its response, with the verdict the answer carried and up to 20 of the
memories it served, and holds no word of the query. A search at another time, a ranked
search that failed and an answer with no request id offer none, and the control is
unavailable, with the role it needs, to a person who is not a writer of the namespace.

A report's dialog on the Reports tab holds the acts the report's state allows. An admin
presses **Take** or **Release**, and gives a reason to **Ask for evidence**, **Dismiss**
or **Reopen**; **Link a related report** takes the other report's id and adds it to the
links the report holds. **Resolve** opens a dialog that closes the report as fixed. For a
report about a memory or a document it reads the item, shows the reported revision beside
the one readers are served now, and records the served one as the revision that corrected
the item, so nobody types a revision; it sends nothing, and says why, for an item that has
not changed since the report or that cannot be read. For a report with no target it asks
what now holds the knowledge: a memory, by its key and its agent (no agent for a fact
shared with every agent), or a document, by its address. It takes a **Note (optional)**,
shown to the reporter with the resolution. A refused resolve is one alert
in that dialog, in words for the rule it broke, and the dialog keeps what was typed.
While a correction the report lists is open, **Resolve** and **Dismiss** each say "A
correction is open on this report." and that the act does not close it.
For a caller below admin the admin's controls stay in view, unavailable, with the
role they need. The person who filed a report presses **Add evidence** while the report
is open, taken or waiting for evidence, and gives a run
id, with or without its `run:` prefix; a filer who may update reports, an admin, chooses
the reference's kind: **Run**, **Knowledge gap** or **Reflection**. After each act the
dialog and the list read again. A report someone else changed
meanwhile is read again and shown, with "This report changed elsewhere. Check it and try
again.", and nothing is written over it. Any other refusal is one alert under the form
that names the act and gives the server's words, and the form keeps what was typed while
the report still offers the act: evidence that was refused reads the report again, so a
report that is no longer open shows as it is. The one refusal that closes the dialog
is a report that is no longer there, which shows the notice above. Each act can also be
done [without the dashboard](../guides/without-the-dashboard.md#work-the-report-queue).

**Add a suite case…** is the last of the admin's controls and is offered in every state.
Its dialog, **Add a suite case**, takes the **Suite**, and **Open suite** opens
[that suite's page](#regression-suites) with a new case that names the report. Nothing
is saved until the suite's changes are published, and nothing is written to the report. A
namespace with no suite says so and links to Regression suites. The report's dialog also
lists the report's corrections under **Corrections**, each a link to the correction on
the Corrections view named by where it stands ("Correction · Open", with its attempt after
the first and the head of its id when two would read the same), with "Showing the newest
20" and **List all** when the report has more than those, links the run of its evidence
to the Runs page, and holds **Runs of
this revision** ([Served revisions](#served-revisions)).

The **Corrections** view under **Reports** lists the namespace's [corrections](../architecture/corrections.md),
each the record of one investigation of doubtful shared knowledge, the latest change
first: every correction for an admin, and for anyone else the corrections they opened.
The server decides which, and the tab names no opener. A row names the correction by the
report it was opened on, its kind and item as on the Reports tab ("and 1 more" when it
was opened on more than one), or as "Correction" and the first 12 characters of its id
when no report opened it, with its attempt after the first; two rows that would read the
same (two first attempts on one report) add the first 12 characters of their ids. It shows
when it last changed, its state (**Open**, **Closed** or **Cancelled**, with **Interrupted** on an
open one that has had no write for longer than its idle limit), its
result, the state of its change plan, who opened it and what it cost in US dollars. A plan
that published changes says how many ("Rejected, 1 of 3 published"). Three presets
narrow the list: **Awaiting review** to the corrections whose plan awaits review or is
published in part, **Interrupted** to the open ones that stopped, and **Closed** to the
ones that are no longer open. The tab reads 50 rows, and
**Load more** reads the next 50; when a later page fails, the rows on hand stay, with the
failure and **Retry** under them. The tab does not poll: it reads when it opens, when the
filter changes, after a cancel and after a decision on a plan. Below `writer` the tab
names the role it takes and reads nothing. The tab reads `knowledge.corrections.list`;
the newest 200 reports of `knowledge.reports.list` for their names, when it opens and
again after a cancel, after a decision on a plan and at **Retry** (an older report is named "Report"
and the first 12 characters of its id); and, for an opened correction,
`knowledge.corrections.get`. **Cancel correction…** and **Reject plan…** call
`knowledge.corrections.cancel`, and **Accept and publish** calls
`knowledge.corrections.apply`.

A row opens the correction in place of the list, and **Back to corrections** returns to
it. `/admin/review_queue?tab=corrections&correction=<id>` opens one correction, and so does
an address that carries `correction` and no `tab`. `for_report=<report id>` lists the
corrections of one report, under a chip that names the report and removes the filter.
**Investigation** tells you whether the work is open, closed or cancelled.
**Proposed changes** shows the current decision on a plan. A closed
investigation can still have changes awaiting review. The report links to
the correction and shows the decision when someone publishes or rejects the plan.

The correction shows the attempt, who opened it, when it changed and any
result, reason, cancellation or linked run. An interrupted investigation
shows its idle limit.

- **Inputs** lists the revisions read when the investigation opened. **Changed
  since** marks an input that has been written again.
- If there is a change plan, review it after the inputs. The investigation
  limits and stages follow it.
- Each stage shows its outcome and reason, token use, model and cost in US
  dollars. **Reported** means the host measured the cost. **Metered** means
  the server measured it.
- Each reference a stage inspected shows its revision. **Changed since**
  marks a later write. **Changed since: not known** means the server cannot
  tell whether the reference changed. **Not read: no access** and **Not
  read: missing** explain a missing revision.
- Each stage lists sources read with the host's credentials and the references
  it produced. A source shows its label, address and state with “not verified”.

Everything the server sends is drawn as plain text, with one exception: a reference that
names a run or a report, and the correction's own run, is a link to that run or report
on its page, a report named by its kind and item. No reason, label, address, value or
passage is drawn as markup, and none of
them is a link. A correction
that does not exist, one that is not the caller's to read and an
address whose `correction` is not a correction's id all read "This correction is not
available: it does not exist, or you cannot read it."

**Cancel correction…** on an open correction asks for a reason of at most 500
characters and ends the correction, for its opener or an admin of the namespace. The
button works only where the server offers the call. On a correction that is already
final it stays in view, unavailable, with "This correction is already final." A closed
correction whose plan awaits review or is published in part shows no such button: there
the same call rejects the plan, which **Reject plan…** does. The dialog reads the
correction again before it sends the cancel, and for one that is no longer open it sends
nothing and closes on the correction as it is. A refused cancel is one alert in the dialog, in the server's words,
and the dialog keeps the reason that was typed. After a cancel the correction and the
list are read again.

Accepting a plan publishes its text to every reader of the affected rows.
Check what the plan covers before you accept. The plan's head holds its state with how many of its
changes are published, who decided it, on a rejected plan the rejecter's reason, and the
first 12 characters of the plan's hash, which is what an accept approves. Each item
shows, in the plan's order:

- its name, what it does (**Revise**, **Add** or **Revise procedure**) and who reads the
  result: "Everyone who reads this namespace" or "One user";
- the current and the proposed content with the lines that differ marked; a value that is
  not text is printed as indented JSON on both sides. An added memory shows the proposed
  content alone, as **New**, and a row the reader cannot read shows "You cannot read the
  current content." above the proposal;
- **Changed since the plan** on an item this plan has not published, when the memory or
  procedure it changes is not the one the plan was written on, or the key it adds now
  holds a memory;
- each citation with its document's address and revision. A quote that is in the cited
  revision shows the passage around it with the quoted words marked; any other shows why
  in words, such as "the document changed since" or "the quote cuts a word". A citation
  whose document the server does not name to the reader (one the reader cannot read, one
  that is gone, or one the check did not reach) is counted ("1 citation with no document
  shown to you") and nothing of it is shown;
- how many citations read found, not in the cited revision and not checked, with the
  reasons, and "Found means the words are in the cited text, not that they support the
  claim.": the check compares words and does not judge the claim;
- the references the item conflicts with and is supported by, the reports it resolves,
  and the memories, shared definitions and procedures it changes.

The verdicts, the passages and the document names are the ones the server computes for
the reader on each read. The page prints no memory version from a number: a published
row is named by the first 12 characters of its content hash, and a resolved report's line
carries its revision as the server writes it in text.

**Accept and publish** is shown while the plan awaits review or is published in part. An
accept is not undone, so it asks first. The question counts the items not published yet.
For a stale plan, and for one whose items are all published, where the accept resolves
the reports still open, the button and its question read **Accept**. It sends the hash
of the plan on the page, so a plan that changed since the page read it is refused and nothing is published; the page then reads the plan again and says "The plan
changed since you opened it. Read it again before accepting." The server decides who may
accept. Where it does not offer the call the button stays in view, unavailable, with the
reason: sign-in is off on the server, the caller is a service account, is not an admin of
the namespace, prepared the plan, or filed the report the plan rests on. A second press
while an accept runs sends nothing.

A stale plan is one whose target or source moved under it. When the row an unpublished
item changes moved, or a document it cites changed, is gone or is too large to check, a
warning above the button says that accepting checks every item again first, and that if a
target or a source still differs, the plan is marked stale and none of its items that are
not published yet is published. A definition whose row an earlier, interrupted accept
already wrote is promoted even when the plan ends stale. The button still works: where
one differs the server stores the plan stale, the page reads it again and shows why for
each item, and neither button is offered. The next open of the same inputs starts a new
attempt.

After an accept the page shows one line for each item ("Published and promoted to every
reader" for a definition the shared layer serves, "Published as revision 4, under test"
for a procedure revision that waits for its evaluation, "Published as revision 4" for
one that serves, **Published** with the first 12 characters of the published content
hash for an item that names neither, or **Refused** with the error code of the write)
and one line for each report the plan resolves: resolved on a revision, dismissed, or
still open with the reason. A refused item or an open report leaves the plan open to a
repeat of the accept, which tries them again: the plan reads published in part once an
item is published, and awaiting review while none is. When the reviewer cannot read a
document an item cites, the page names the item and says that an admin who can read the
document must accept; any other refusal is shown in the server's words.

**Reject plan…** is shown to the correction's opener or an admin of the namespace while
the plan awaits review or is published in part. It asks for a reason of at most 500
characters. What the plan published stays, and the plan reads **Rejected** with its
published count and the reason under who decided it.

When an accept or a rejection sent from the page leaves the plan with neither button, the
keyboard focus moves to the **Plan** heading.

A proposal opens from its key in the list, and
`/admin/review_queue?tab=proposals&key=<key>`, the key percent-encoded, opens the pending proposal under that
key. Under a proposal's text the tab shows the [advice](memory/writing.md#proposals) on it,
**Ready to accept** or **Suggest rejecting**, and the reasons for it in the server's words;
the review shows the same as **Advice**, below the graded runs. The advice decides nothing:
both decisions stay in the review. A server that sends no advice shows none. In a
namespace whose curator mode uses a model, an admin also sees the
[model's opinion](memory/writing.md#a-models-opinion-on-a-proposal) on a proposal that
has one: a line **Model opinion** under the advice, apart from it, and the same with its
reason in the review, which says that an opinion is not evidence. A proposal whose
opinion was given on other text, or under an earlier revision of the guide, shows
**Needs a new opinion** with which of the two changed, and no verdict. Below admin the
tab shows no opinion.

A proposal that [cites documents](memory/writing.md#citing-a-document-on-a-proposal)
has a line **Citations** under its advice: how many of its citations the server found in
the cited text for this reader, how many are not in the cited revision and how many it
did not check, each with the reason in words ("2 found, 1 unchecked (the document changed
since)"). A verdict with no citation is left out. Under the counts the tab says that
found means the words are in the cited text, not that they support the claim. One check
covers a page of the list, so a proposal past the citations that check takes reads
**not checked on this page**. The review reads its proposal alone, by its key, and shows
that proposal's own counts as **Citations**, below the advice, with each cited document
the reader can read: its key, its namespace when that is another than the one shown, the
revision cited, how its checked quotes read now and how many of its quotes were not found
when the proposal was written ("found, 1 not in the cited revision"). A document the
reader cannot read is counted and not named, and the review says so. While that read is
out the line says so, and it shows no count when the read fails or when the pending
proposals under its key together hold more citations than one check takes. The counts
change no advice, no order and no
decision: **Accept reviewed fact** and **Reject** stay as they are while the counts are
read and when they cannot be. A proposal that cites nothing has no such line and its
review makes no added read.

After an accept, the confirmation says when the server's check did not find all of the
accepted fact's citations: "Its citation was not found." or "1 of its 3 citations was
not found.". A batch lists the keys of those facts in a list named **Citations not
found**.

The review of a proposal that the run of a
[copy rule](namespaces-and-sharing.md#run-a-rule) wrote has a line **Copied from** under
the key: the namespace the copy came from, the rule and its revision ("field-notes by copy
rule shared, revision 3"). A reviewer who cannot read that namespace reads a line **Copied
by** instead, which names the rule and says the source is withheld ("copy rule shared,
revision 3; source withheld"). Every other proposal has no such line, and neither has a
proposal rewritten at the key of a run's proposal, whose text is its writer's. The list
row shows none.

The review has a **Source** row after it: where the proposal's writer said the text came
from, in words ("A conversation", "A run", "Two sessions compared", "An imported
document"), with the ids of the source when the reader can read it. A source that no
longer exists and one the reader may not read show the same line, "Cannot be read: it no
longer exists, or you may not read it.", and no id. A kind with nothing to look up reads
"Nothing is kept to read.", and a proposal whose writer named no source reads "Not
recorded. The writer named no source." Under it the row says "As its writer stated it"
with the class the server stamped on the row: Loom does not verify that the text came
from the source. A proposal whose source cannot be read carries the reason **Source
cannot be read** among its chips, in the list and in the review; it changes no advice.

A proposal whose text another key's pending proposal also holds carries the reason **Same
text also proposed** among its chips, in the list and in the review, and its review has a
**Same text** row after the source: "Also proposed under" and up to five of the other
keys, then "and N more" when more keys hold the text. Each key is a link that opens that
proposal's review. The text is the same when the stored hash is: two wordings of one fact
do not name each other. The reason changes no advice, and both proposals can still be
accepted.

When a listed proposal's key is covered by a regression suite, the tab has a **Suite
checks** column beside **Graded runs**: the state of the suite's checks for each proposal's
content, such as **4 of 4 passed**, **1 failed**, **No results yet** or **Results
outdated**, and an empty cell for a key no suite covers. The cell of a suite that
[requires](regression-suites.md#require-passing-results) its checks ends with **·
required**. It says **Checks unavailable** on
every row when the server could not read the checks. See
[The state on each pending proposal](regression-suites.md#the-state-on-each-pending-proposal).

The review of a proposal with checks also holds **Suite checks**, between the text and the
reason field. For an administrator of the namespace it shows how the regression suite that
covers the key went for the text shown: the state, who recorded the results, when, and
the settings they were recorded with (**Model**, **Grader**, **Trials**, **Candidate
read**, and any other under the runner's name for it), and one row a case with its
baseline outcome, its outcome with the proposed
text and the change between the two; a case's id opens its prompt and its expected
behaviour. A role below `admin` reads the state the list shows, with the suite's name and
revision, and no case. For a suite that is not required the panel decides nothing. For a
required suite whose results the review read as not satisfied, **Accept** is unavailable
with the reason **A required suite's checks are not satisfied:** and the panel's own
first line; the comparison and the rejection stay. A failed read of the panel leaves both
decisions as they are, and the server answers an acceptance it refuses with its reason.
See [Suite checks in a proposal's review](regression-suites.md#suite-checks-in-a-proposals-review).

In a namespace that is the reader's own ([own](../architecture/security.md#session-reach)),
whatever the reader's role, and for a writer of any other namespace, the toolbar holds the
switch **Waiting for my review**. It is on when the tab opens in the reader's own
namespace; a writer of another opens on every proposal, as the tab counts them. It lists only the session memories
waiting for the reader's review: every one in the namespace for the single user and for an
administrator of their own namespace, else the ones the reader wrote. Turned off, the tab
lists every proposal. Under it the decisions read **Keep** and **Drop**, the plans **Keep…**
and **Drop…**, and an empty list reads "No memories from your sessions are waiting for
review" under the switch. An administrator of a namespace that is not their own has no
switch. The tab reads whether the namespace is the reader's own once, when it opens, and
counts a failed read as not own. A server a release behind lists every proposal: the switch
goes off and says that it is not available yet.

In a namespace that is their own, a writer keeps and drops the session memories they wrote
([who decides](memory/writing.md#proposals)); any other proposal is left undecided with
"Only its writer decides this here; an administrator decides the rest." When a session
memory of theirs holds the key under another text, the server compares the hash with their
own row, and the answer reads "Changed since you read it. Read it again." A session memory
whose keep replaces memories its writer saved under the same key says so in its row, its
review and the accept plan: `Keeping this replaces: "<text>"` for each, up to five, then
"+N more". A pinned, locked or definition memory is not replaced: it reads
`Keeping this leaves "<text>" beside it, flagged as a conflict: it is pinned, locked or a definition.`
The accept plan marks a proposal that lands in Conflicts by the memories its accept flags,
which leaves out the ones it replaces. A Keep that records the reader as the memory's
reviewer has the tooltip "Keeping it here records you as its reviewer, so views of verified
memories include it. A keep through your coding agent does not.": an administrator's keep
of a session memory another writer captured, as the person who claimed an agent sign-up
keeps the agent's, and any keep with sign-in off.

A proposal nobody decided ([stage and speaker](memory/extraction.md#stage-and-speaker))
carries an **Undecided** badge under its key, with **said=assistant** beside it when the
assistant alone said it, and its review shows the same as **Stage**. One line under the list
says what the labels mean, in the server's words, and joins the parts a page Load more adds.
A server a release behind sends no stage, and the tab shows no label. In a namespace that is
the reader's own, a keep of a session memory that the assistant alone said, or that nobody
decided, records it as the keeper's decision: its review and the accept plan say "Keeping
this records it as your decision."

The Proposals tab's toolbar lists the queue **Newest first** or **Oldest first**, the
proposals that waited longest. It counts the list, and says which end it shows when the list
is cut ("the oldest 100 of 140 proposals"). A server a release behind lists the newest first
only: the toggle goes back to **Newest first** and says the other order is not available.
The list holds the first 100 proposals of that end. While more wait, **Load more** under
the table reads the next 100 and appends them; past the count the first read took, the
toolbar says "the newest 300 proposals, more below". A change of order and a decision read
the first page again. A server a release behind serves the first page only: the tab
appends nothing and says "More proposals wait. This deployment lists only the first page
for now." For an administrator of the namespace, and for a writer in a namespace that is
their own, each row has a checkbox, except a sensitive row, which says why and is decided
from its own review. Each of several pending proposals under one key is decided from its own
row, in its review or in a batch: a review and an acceptance send the hash of the full read,
a batch rejection the hash the list served. While another proposal holds the key, a review
whose hash would name another proposal, or none ([deciding proposals from a
script](memory/writing.md#deciding-proposals-from-a-script)), offers no decision and says
why, and an **Accept…** plan leaves such a text out. A text whose full-read hash is not its
listed one may have changed since the list was read: after a fresh list, if it still
differs, it can be rejected only from its checkbox, or decided once it is the key's only
proposal. The check compares the hashes the list served for the key, also for a writer,
whose decision the server makes among their own session memories alone, and does not see a
proposal whose hash the tab does not hold. A batch holds one row of a key: each row of a key
that several rows with a checkbox hold says so under its key, and while one of them is
selected, the checkboxes of the others are unavailable. The select-all checkbox takes one
row of each key. A link that names a key several pending proposals hold opens none of them
and says how many hold it. While rows are selected the toolbar holds **Reject…** and
**Accept…**, and each opens a plan before anything is sent:

- **Reject…** lists every selected row's key, proposer and preview, takes one optional
  reason kept on each rejected fact, and rejects the rows as listed. Each row shows the hash
  its rejection sends, the one the list served, cut to 12 digits: the whole hash is its
  tooltip on hover and on keyboard focus, and **Copy** beside it copies the whole hash. A
  row the list served no hash for, or whose hash another listed proposal of its key lists,
  shows none and is left out, with the reason. The plan's result offers **Undo**, as the
  toast after a proposal's review does: it puts each rejected fact back in the queue under
  the hash it was rejected with (`memory.proposal_decide` with `decision` `reopen`, see
  [proposals](memory/writing.md#proposals)), says how many came back ("Back in the queue: 3
  of 5"), names why for up to three of the others, then counts the rest. A failure that
  may pass offers **Undo** again; a server a release behind, which does not reopen, is
  said to be unavailable.
- **Accept…** takes at most 20 rows. Its plan reads each text whole and shows it with format
  and bidirectional control characters drawn as code points (`U+202E`), marks a proposal
  that lands in Conflicts when accepted, and leaves out, by name, a text it could not read
  or whose hash would name another proposal of its key, or none. Each row shows the hash of
  its read, cut and copied the same way, and a row left out shows none. It accepts each text
  under the hash its row shows.

The button of a plan counts the rows it sends, and sends each key with the hash its row
shows. It is unavailable while a text is being read and when every row is left out.

The plan then shows how many proposals were decided ("Rejected 37 of 40") and one line for
each one left pending, with the reason: its text changed, someone decided it first, the
reviewer proposed it where the namespace requires independent review, or an earlier
deletion refuses its text. Decided rows leave the
selection and the rows left pending stay selected.

Beside them the toolbar holds **Get opinions…**, which asks the deployment's model whether
each selected proposal fits the namespace's guide
([filing a request](../architecture/curator.md#filing-a-request)). It takes at most 20
rows. Its dialog reads the plan first and sends nothing to a model: the proposals that
would be asked about, by key; the rows passed over at no cost, each with why (not pending,
sensitive, filed under a user or a session, holding no text, or already holding an opinion
on this text and guide); the estimated cost, or "unknown" for a model with no listed price; what is sent
(the namespace's guide and each proposal's text, cut to 2,000 characters, to the
deployment's model provider); and that the request starts at the curator's next check,
within 5 minutes, and cannot be withdrawn once sent. **Cancel** holds the focus when the
dialog opens. **Ask the model** files the request for the proposals the plan would ask
about, never for a row it passed over, and closes the dialog; it is unavailable when every
selected row was passed over. A request that files nothing, because no proposal of the
plan is still to be asked about, reads the plan of every selected row again. The cost is
estimated for the guide and the texts as the plan read them: a guide saved before the
curator's check is the one sent. A prerequisite of the curator that is not met is
said as what opinions need ("Opinions need this first: The curator is turned on for this
deployment. An operator of this deployment can change this."), a namespace outside
`assist` mode reads that opinions are asked for in that mode, a request that is already queued or running is said,
and a busy curator offers **Retry**. The rows stay selected when the dialog closes.

A proposal's review offers **Get an opinion** beside its decisions. It opens the same
dialog on that one proposal, over the review, which stays open. It is unavailable, with the
reason, for a role that cannot file a request and for a sensitive proposal, which is not
sent to a model. It and **Get opinions…** are also unavailable while a prerequisite of
opinions does not hold, with the line the dialog would show for it; the tab reads the
prerequisites (`setup` and `mode`) from the `curator.status` answer that carries the rows'
opinions. Until that read answers, both are offered and the dialog's plan says what does
not hold; a read that fails keeps what the last answer said, and a prerequisite the answer
could not read gates neither.

Under the toolbar the tab says how the namespace's newest
[request for opinions](memory/writing.md#a-models-opinion-on-a-proposal) stands, whoever
filed it: when it was asked and that the curator starts at its next check, within 5
minutes; how many proposals the model is reading; how many of them got an opinion, with
why when fewer did and, for a request that made model calls, what they cost ("3 of 4
proposals got an opinion, $0.0123 for 4 model calls.", or ", cost unknown"); that the
request was not started within 20 minutes and was dropped,
or stopped before it finished, with what to do; or that the namespace left `assist` mode
before it finished, with the calls the request made and their cost. The line comes with
the tab's read of the opinions on the first 100
rows listed. While the request is queued or running and the page is visible, the tab
makes that one read again every 15 seconds, and once more when a request has been queued
for 20 minutes; it reads no more once the request ended. The opinions appear on the rows
with the read that says the request is done, and on the rows listed after the first 100
with the reads that follow it. A read of the opinions that fails, whichever rows it
named, leaves every row the opinion it showed, and the line says that the opinions could
not be loaded, with the reason, and offers **Retry**. Retry, and the next 15-second read
under a request that is queued or running, read the opinions of every row listed again,
and the failure leaves the line once all of those reads answered and no other read of
the opinions failed meanwhile, the read after **Load more** included. While the list
itself could not be read, the opinions' failure and its **Retry** are left off the line;
the list's own are shown. A request that ended is shown for an hour after it was filed. A
namespace with no request shows no line unless a read failed, and then the line is that
failure and **Retry**; an empty list and a role below admin show none.

The **Learnings** tab (`?tab=learnings`) shows a namespace admin each
[answer the curator drafted](memory/writing.md#a-drafted-answer-to-a-repeated-question)
with the badge **Curator draft** and, under its key, the question it answers. The key
opens the review in the row, and `/admin/review_queue?tab=learnings&candidate=<id>`
opens one draft's review. The review shows the question, the drafted answer, the passage
of the cited document with each quote marked under **Quote found in the document**, and
the document, its revision, who wrote it and when. The writer and the time are shown
only when the check compared the cited revision, not a later one that holds the same
text. All of it is plain text: nothing in a question, an answer or a passage is drawn as
markup or as a link. A question the namespace no longer keeps reads "The question is no
longer kept". A draft that answers a missing-knowledge report reads "Answers a
missing-knowledge report" under its key, and its review shows the report in place of
the question, under **Answers a report**: its text, who filed it, its state and **Open
the report**, which opens it in the **Reports** tab. A report that no longer exists
reads "The report is gone", and one that could not be read says so with **Retry**. The
[evidence is checked](../architecture/curator.md#drafts) when the review is read:

- A quote that is no longer in the cited document, or a document that is gone, reads
  **The evidence is gone** and says to reject the draft.
- A document whose text changed since the draft reads **The document changed since the
  draft**.
- Any other check that could not run reads **The evidence could not be checked**, with
  the server's reason.

**Accept** approves the text shown, by its hash. It is unavailable, with the reason, for
a caller who is not signed in as a person, when the draft changed after its evidence
was read (close the review and open it again), and for a report's draft while the
report's text is not shown. **Reject** needs a reason. A rejection
cannot be undone, which the review says under the reason, and no second dialog asks. The
check compares words; whether they support the answer is the reviewer's call. The same
review can be done
[without the dashboard](../guides/without-the-dashboard.md#what-a-namespace-needs-from-a-person).

**Rewrite** opens the field **Your text**, filled with the drafted answer. **Save
rewrite** stores that text as the reviewer's own fact, citing the draft's document, and
closes the draft, whose wording is not served. It is unavailable, with the reason,
wherever **Accept** is, and while the text is blank, is the draft's own or is longer
than 2,000 characters. A refusal is shown in the server's words and keeps the text. The
filter **Rejected or rewritten** lists a rewritten draft as "Rewritten", with its time
and who decided it, and **Open the fact**; a fact that can no longer be opened reads
"The fact is no longer stored."

While the report a draft answers is open or taken, the review shows the tick **Resolve
the report with this fact**, on at first. With it on, **Accept** or **Save rewrite**
writes the fact and then resolves the report with it, and says "The draft is accepted
and the report is resolved." or "The draft is rewritten and the report is resolved."
When the resolve does not go through, the draft stays accepted or rewritten and a notice
at the top of the tab says why the report is still open, with **Open the report** and
**Try again**, which reads the report again first
([the review in the dashboard](../architecture/curator.md#the-review-in-the-dashboard)).

The **Curator** tab (`?tab=curator`) opens on **What to review**. A namespace
admin can open one section or choose **Full report** to see all the cards in the
[curator's report](../architecture/curator.md#the-dashboard-tab).
The cards cover
**Proposals** (how many wait, how long the oldest has waited, how many were filed and
decided in the last 7 days, a line with how many were accepted and rejected in the last
7 and the last 30 days and how many times people decided against the model's opinion,
and a link to the Proposals tab), **Drafted answers** (how
many of the curator's drafts wait for review against the 20 that may, a link for each
that opens its review in the Learnings tab, a line with how many drafts were accepted,
rejected and rewritten in the last 30 days, and, in a namespace with a mirrored document
source, which searches the curator counts there), **Owners & review dates** (how many
items are in each review state and how many have nobody to act, the inbox of the
[weekly reminder](../architecture/stewardship.md#reminders) or that reminders are off or
not posted, the newest reminder with a link to its task, and a link to the Stewardship
tab), **Needs a second look**
(facts with an open report that they are incorrect or outdated, facts reported harmful,
and facts used by runs graded fail; a reported fact's count links to its report in
the Reports tab, or to its reports there when it has several; under a reported fact's
reason one line says where the newest correction on its report stands, such as
"Correction prepared", with **Open the correction**, which opens it in the Corrections
tab, and a fact no shared document covers says to add one and carries no link
([where a correction shows](../architecture/curator.md#where-a-correction-shows)); when
the corrections could not be read the card says so under the list; under the facts, the
reported documents the namespace holds, each opening on the Knowledge page with a link
to its reports, and one line with the open reports of each kind, when the oldest was
filed, a link to the Reports tab and how many reported items are not listed; reports
that could not be read are said so, with no count), **Out of date** (facts whose
linked code or source document changed, and facts whose cited document holds another
title or text or was deleted; under the list the card says what lists such a fact and
that saving the fact's text takes it off, and when those facts could not all be read it
says that they are not shown), **Startup budget** (the guide and the pinned
facts, each as a meter against its budget), **Worth pinning** and **Pins to remove**. A
finding shows why the fact is listed, in the server's words, with the fact's key and the
count behind the reason. A row of **Worth pinning** also says the days of the last 7 the
fact was served on, and the readers and sessions it was served to, as counts: "Served on
5 of 7 days to 4 readers in 9 sessions". It says the days alone for a fact whose readers
were not counted, and when the readers of the namespace could not be counted the card
says above its list that facts read by many readers are not listed. The key opens that fact in the drawer, where it is edited, pinned
or unpinned. The tab changes no memory; a skill draft started from it is saved by the skill
editor. **Start a skill draft** on **Startup budget** starts one from the namespace's pinned
facts, and on **Pins to remove** from the facts that card lists
([start a draft from memories](skills.md#start-a-draft-from-memories)). Where more than one agent, user or session
holds a fact under the key, the drawer opens the one the finding lists. Under each key of
**Needs a second look**, **Served revisions** opens the same fact with its
[Served revisions](#served-revisions) section unfolded. The tab asks for 50 findings a
section, and a card draws the first 10 of a list. The tab reads once each time it
opens. A section the server could not compute says why, and a section with no finding
says **Nothing to do**. Above the cards, **Scheduled pass** says
[whether the curator's scheduled pass runs](../architecture/curator.md#whether-the-pass-runs)
in the namespace: off, not turned on for the deployment, waiting for its first pass,
overdue, failed, or on with the time the next pass is due. Under that it lists
[what the curator still needs](../architecture/curator.md#what-the-curator-needs) in the
namespace, each with what it is needed for (a pass, model opinions or a draftable
question) and who can change it: an operator of the deployment, an org admin or a
namespace admin. It shows when the newest pass ran and how it ended and, for a pass that
asked a model, how that ended, the calls it made, what they cost and what the curator
spent "over the current hour and the 24 before it" against its share of the namespace's
daily cost cap. For a pass that
took up reported facts, a **Corrections:** line counts how each ended, such as "A
correction was prepared (2)". **Pass history**
opens the [Runs page](runs.md#curator-passes) on the curator's passes. Every role sees the tab: below admin it shows when the newest
pass ran and how it ended, and names the role the report needs.
On a deployment whose server does not serve the report, the tab says in one line that the
curator's findings are not available there.

A card whose list holds more than 10 findings has **Show the other N** under them and
says "Showing 10 of 24.", or "Showing 10 of at least 50." when the list is as long as the
tab asked for. A list drawn whole at that length reads "Showing the first 50. Settle
these to list the rest.", and the reported documents say "The first 50 documents are
listed.". The **Proposals** card says "More proposals are pending than the Proposals tab
lists at once." and how many need a new opinion, where the report says so. **Scheduled
pass** says how long the newest pass took, after "Took", and lists under **Questions**
the questions the pass counted, each a line of its title and its count.

### Regression suites

**Regression suites** (`/admin/suites`) lists the
[regression suites](regression-suites.md) of the picked namespace, or of a shared
collection when the address names one, one row a
suite: its name, the memory keys, key prefixes, document addresses and address prefixes
it covers, its cases counted by kind, its revision, and who published that revision and
when. A row names the first three of each selection and counts the rest. A suite that
covers no key and no document is retired and says **Covers nothing**, and a suite that
requires its checks says **Required** beside its name. The drawer lists the page on a memory namespace only.

**Regression suites** in a shared collection's menu on the Documents page opens the page on
that collection's suites (`/admin/suites?namespace=<namespace>&suites_of=<collection>`,
with `suite` and `revision` as on a namespace), under the line "Regression suites of"
and the collection's name. Below admin of the collection the item is unavailable with
the role it needs, and it needs a namespace picked. An address whose `suites_of` names
no shared collection shows the picked namespace's suites.

**New suite** opens a dialog for the suite's name, which cannot be changed afterwards, at
least one memory key, key prefix, document address or address prefix, and the first
case. A suite of documents only is created with no key. It publishes the suite's first
revision and opens the suite's page. When the namespace already holds a suite of that
name the dialog stays open and says so. When a server a release behind created the suite
and ignored its document lists, the notice says that the suite was created without its
documents, which are added on its page once the server is upgraded.

A row opens the suite's own page. Its address (`?suite=<name>`) reopens the page after a
reload, from a copied link and with Back; a namespace switch returns to the list. The
page shows the suite's current revision: every key, prefix, document address and address
prefix it covers, and a table of its cases with each case's id, its kind as **Expected answer**, **Should decline** or
**Must not state**, and its prompt. A name the namespace holds no suite under shows one
not-found state.

**Revision** picks an earlier revision, from the newest 100 with **Show older** for the
rest, and the address carries it (`?suite=<name>&revision=<n>`). A past revision reads
"Revision 3 of 7. Read-only.", shows what it covered and its cases, each opened in
place, serves no draft and edits nothing. **Back to the current revision** returns. A
number the suite does not hold reads "This suite has no revision 9.".

The suite's page is where the suite is edited. A key or prefix is added in its field and
removed with its own button, and so is a document address or an address prefix, in the
**Documents** and **Document prefixes** fields under the key fields. The page sends
the document lists only when one of them changed, and says after the publish when a
server a release behind did not take them. **Add case** and a case's id open the case form: the id,
the kind, the prompt, the expected behaviour or rubric, and for **Must not state** the
withdrawn statement. A case added in the page also has a group **Came from (optional)**:
up to 8 rows, each a **Run** or a **Report** with its id, the next added with **Add
another**. It is recorded when the case is first published and cannot be added later
([origin runs and reports](regression-suites.md#origin-runs-and-reports)). **Add a suite
case…** on an opened report in the Review queue opens the form with that report as its
first row. The id of a case that a published revision holds is fixed, and the
origin the server served the reader is shown under **Origin runs** and, for a
case written from a problem report the reader can open, **Origin reports**: an origin
run opens the run on the Runs page and an origin report the report on the Review queue's
Reports tab, each with its namespace when that is another than the page's. **Remove** in a case's menu
removes it, and **Restore** puts a published case back before the next publish. Removing
a case that was added or edited in the page asks first, because that text is not
published and **Restore** cannot bring it back. Each edit is an unpublished change,
marked **Added**, **Edited** or **Removed** on its row, and nothing is sent until
**Publish**. **Publish** counts the changes, lists them for confirmation, says that
[results](regression-suites.md#read-the-results-of-a-proposal) recorded for the revision
it replaces stop counting, and sends the whole suite as one revision, made from the
revision the page read. The switch **Require passing results for new text under these
keys and documents** is one of those changes: under it the page says **Every write of
new text under these keys and documents is refused until passing results are recorded
for that text: a direct write, an update, a restore, a copy, an accepted proposal and a
promotion to shared memory, and a document upload, edit, restore, move or sync.**, the
confirmation of a publish of a required suite adds that every write of new text under
these keys and documents is refused until results are recorded for the revision being
published, and after the publish the page says when a server a release
behind did not turn the requirement on, or off. After **Publish**:

- When the suite was published after the page read it, nothing is written. The page reads
  the newer revision, applies the unpublished changes to it, names the cases changed on
  both sides and waits for a second **Publish**. When the suite no longer exists, the
  page says that the changes were not published.
- A refusal shows the server's message, which names the case and the field or the key and
  the other suite, and keeps the changes.
- The page itself refuses, in the field concerned, a malformed or repeated case id, a
  case without the field its kind needs, a prompt or an expected behaviour over 4,000
  characters, a withdrawn statement over 2,000, a memory key over 1,024 and a key prefix
  over 256, and a document address or an address prefix over the same two bounds.
  **Publish** is unavailable, with the reason, for a suite that covers a key or a document
  but holds no case, or that holds more than
  200 memory keys, 50 key prefixes, 200 document addresses, 50 address prefixes or 200
  cases. It is also unavailable for a document change made on a suite that a server a
  release behind served: that server serves no document list, so the page cannot tell
  which addresses the change would replace.

Below the cases, **Draft cases** lists the suite's pending
[drafts](regression-suites.md#file-a-draft-case-from-an-agent), the cases agents filed
for it: each draft's prompt, its kind, who drafted it and when, and the origin runs and
reports the server served the reader. A suite with none says **Agents file cases here for a
maintainer to take.**, and the list of suites counts each suite's drafts under its cases.
**Add to suite** on a draft makes it an unpublished **Added** case under the draft's id,
which is fixed; the case opens in the case form like any other and is sent with
**Publish**. Removing it before the publish returns it to **Draft cases** as it was
drafted. **Dismiss…** in a draft's menu asks first, saying that a dismissed draft cannot
be restored, then dismisses the draft at once: a dismissal is not an unpublished change.
**Details** opens a draft to its whole prompt, its expected behaviour or rubric and, for
**Must not state**, its withdrawn statement.
Ticking drafts offers **Dismiss selected…** for all of them, at most 200, which asks
first ("Dismiss 3 drafts?", "A dismissed draft cannot be brought back.") and then says
how many were dismissed, or how many had already been added or dismissed.

Unpublished changes are kept in the open page only. The page's Back link, a navigation
to another page, the browser's Back and a namespace switch ask before they discard them,
and the browser asks before a reload or a closed tab. Text typed into the case form or
the **New suite** dialog is kept the same way: Escape, a click beside the dialog and its
Close button ask before they drop it, as does leaving the page while the dialog is open.

**Retire…** in a row's menu asks first, then publishes the suite's cases with no key, no
prefix and, for a suite that selects documents, no document address and no address
prefix, on the revision the row showed. The suite then covers nothing, and its cases
stay stored until the namespace is erased. The results recorded for the revision the row
showed stop counting, and the confirmation says so. When the suite was published after
the list was read, nothing is retired: the page says the suite changed and reads the list
again. When a server a release behind took the publish and ignored the empty document
lists, the page says that the suite still covers its documents and is to be retired
again once the server is upgraded. A retired suite covers again once a key, a prefix or
a document address is added on its page and published.

The page needs `admin` on the namespace. Below admin it reads nothing, names the role it
needs and shows no control that sends. A namespace with no suite offers **New suite** and
links to the guide for publishing one
[from a file](regression-suites.md#maintain-a-suite-from-a-file). A server that does not
serve the suite operations, as a replica of the
earlier build during a [rolling upgrade](../architecture/rolling-upgrades.md), shows one
line saying regression suites are not available, with no action.

## Where to use it

Where a person reaches each operation of this page that is not served the same way
everywhere: the dashboard, the command line and MCP. HTTP and the five SDKs serve every
operation.

- `assistant.feedback.close` ([reference](../reference/operations/assistant.md#assistantfeedbackclose)):
  in the dashboard, Review queue → Reports → Answers → Close;
  `loom call assistant.feedback.close run_id=<run id> labeler=<labeler>`. Not served over
  MCP: only a person settles a label
  ([answer feedback](../architecture/assistant.md#review-drafts-and-answer-reports)).
- `assistant.feedback.list` ([reference](../reference/operations/assistant.md#assistantfeedbacklist)):
  in the dashboard, Review queue → Reports → Answers;
  `loom call assistant.feedback.list namespace=<ns> include_notes=true`. Not served over
  MCP: an admin reads answer labels outside the chat
  ([answer feedback](../architecture/assistant.md#answer-feedback)).
- `assistant.feedback.submit` ([reference](../reference/operations/assistant.md#assistantfeedbacksubmit)):
  in the dashboard, the thumbs under an Ask AI answer and the feedback dialog
  ([answer feedback](#answer-feedback));
  `loom call assistant.feedback.submit run_id=<run id> label=wrong`. Not served over MCP:
  only a person labels an answer ([answer feedback](../architecture/assistant.md#answer-feedback)).

## Operations the dashboard uses

The dashboard calls public operations (`memory.*`, `conflicts.*`, `task.*`, `namespace.*`, …) with the person's own
role; an integration with the same grants can do everything it does. `ui.vitals`, the caller API (`/v1/me/*`) and the `/v1/admin/*`
routes serve the dashboard; they are not an integration surface.

- `ui.vitals` (hidden from MCP): one row per page view with
  the route, largest contentful paint, long tasks, DOM size, `/v1` call count and build,
  posted when the person leaves the view. The operation ledger row is the record;
  `loom deploy-delta` reads it per route before and after a deploy. The dashboard
  declares session protection on every request, so a browser profile that has shown an
  answer flagged `mirrored: true` posts no row, in any tab and for anyone who signs in,
  until its site data is cleared: on a deployment with mirrored sources the figures come
  only from browsers that never showed such an answer.
- `run.active`: the Runs page's Active tab reads it on open, at each filter change and
  every 15 seconds while the tab is visible, and its **Compare runs of this task** reads
  a task's runs; the sidebar's Runs badge reads the caller's runs that wait on them or
  are stuck after the page paints and every minute while the tab is visible. Each read
  names the namespaces the person reads, and the server leaves out one the caller cannot
  read.
- `run.revision_runs`: the [Served revisions](#served-revisions) section reads it when it
  is opened, with the viewer role on the item's namespace and on each other namespace
  whose runs it names.
- `run.compare_revisions`: the section's **Compare** button reads it, with the same role
  on the same namespaces.
- `insights.sql_access`: the **SQL read access** line of a namespace's settings and of
  its row menu reads it, with the viewer role on the namespace.
- `code.agent_use` (hidden from MCP): a repository's **Agent use** tab reads it when it
  opens and at each filter change or **Refresh**, with the viewer role on each repository
  it reports.
- `code.agent_sessions` (hidden from MCP): the tab's **Sessions** list reads it with the
  tab's filters, at the tab's **Refresh** and at **Load more**, and **Compare with…** on a
  session's timeline reads it for the sessions to pick from; it lists everyone's sessions
  on a repository the caller maintains and the caller's own elsewhere, and those that used
  only memory by the memory namespace they ran in.
- `code.session_timeline` (hidden from MCP): a session's timeline at
  `/repositories?session=<id>` reads it when it opens, at each compare or window change, at
  **Load more**, and at **Retry** or **Try again** after a failed read, with the steps the
  caller may see in every repository it reads, under the same rule as `code.agent_sessions`:
  everyone's steps on a repository the caller maintains, the caller's own elsewhere.
- `session.receipt` (hidden from MCP): the same page reads the session's memory steps, cost
  and silent recalls when it opens, at each window change, after a change in the memory
  drawer and at **Try again**, 1,000 memory steps a call until it has them all: every
  session's in a namespace the caller administers, the caller's own elsewhere.
- `code.catch_up`: a repository's **Catch up** tab reads it when an area is picked, at
  each change of the start, at **show the next 200** and at **Retry**, always with
  `remember` off, so opening the tab moves no catch-up position; **Mark as caught up**
  sends it once with `remember` on and the end the first page was read up to, which writes
  the read receipt. Each read has the viewer role on the repository's code namespace.
- `code.review_brief`: the review brief drawer reads a pull request's merged brief when it
  opens, then its open brief when no merged one is stored, with the viewer role on the
  repository's code namespace. Opened from a run, a board row or a question, the drawer
  reads the trunk namespace of the run's repository from `code.repos` first, and makes no
  call when that namespace is not one the person reads.
- `code.why`: a step's **Why** in the review brief drawer reads it when it is opened, for
  the step's lines at the brief's merge commit, with the viewer role on the repository's
  code namespace.
- `code.repo_group.set` and `code.repo_group.delete` (hidden from MCP): the Repositories
  page's **Repository groups** section creates, edits and deletes a group with them, with
  the maintainer role on every member, stored and sent.
- `collection.document_rules_set` (hidden from MCP): a collection's **Document rules…**
  dialog saves with it, and its **Apply to child collections** calls it once per child
  the person administers that lacks a rule ([document rules](#document-rules-and-protection)).
- `knowledge.catalog`: the Document sources' **Catalogue** tab reads its pages, up to
  20, each time the tab opens, at **Refresh**, when an Edit card dialog it opened
  closes and after a move of a card's mode advice is applied, with the viewer role on
  the namespace and, for a namespace admin, the card lint. A source's details read its
  card's clocks and tier with it when they open and each time they read the source
  again, their **Contract** section its mode advice, and the Edit card dialog its items,
  each for that one source. A repository's **Markdown files as documents** reads its
  document set's card when **Description and tags…** opens.
- `knowledge.source.worker_capabilities`: the **What this server supports** panel reads
  it each time it opens, for the person's own worker account, and keeps no answer.
- `knowledge.source.worker_resources`: **Pick from a list**, in the dialogs that take a
  worker source's selection, reads it when it is opened, searched or paged, for the
  person's own worker account, and keeps no answer.
- `knowledge.source.worker_enroll`: **Enroll connection**, on a profile an operator
  provisions in the **Worker accounts** dialog, sends it once for each press, with the
  row's worker and profile and the typed connection ID and generation.
- `knowledge.source.worker_link` and `knowledge.source.worker_unlink`: a team source's
  row menu sends one for each press of **Read with this account**, **Stop reading** or
  **End link**: the source's name with the chosen account, with no reader, or with the
  typed reader.
- `knowledge.source.worker_profiles` and `knowledge.source.worker_approve`: the **Worker
  profiles** dialog reads a page of profiles when it opens, is paged, has sent a change
  or **Retry** is pressed after a failed read, with the admin role on the collection, and
  sends one approval for each confirmed press, with the generation it read.
- `question.answer`: the **Answer a question** dialog of a question's panel on the Tasks
  page sends it, with the writer role on the question's namespace.
- `decision.precedents`: a question's panel reads the precedents like it when it opens,
  with the viewer role on the question's namespace and on the asking run's namespace when
  the person reads that one.
- `memory.move_to_team`: **Move to** the team, in the drawer of a
  [private note](#private-notes), sends it, with the writer role on the team's namespace and
  on the person's own.
- `memory.chain`: the memory drawer's [Why section](#kinds-and-the-why-section) reads it
  when it is opened, at **Show what rests on it** and at **Retry**, three edges out, with
  the viewer role on the memory's namespace. It counts the linked rows the caller cannot
  read or that do not exist, and names none of them. An answered question's panel reads
  the decision its answer recorded as the seed of its chain one edge deep, for the
  answer's own words, its reasoning and who answered, and **Edit and confirm** reads the
  outcome, reasoning and alternatives it edits the same way, with the viewer role on the
  decision's namespace. A read of a decision that reaches a replica a release behind,
  which does not serve the op, is sent once more.
- The caller API's `/v1/me/*` routes (the namespace default, sharing summary, service accounts) and
  `/v1/admin/*` routes (worker status) are HTTP endpoints outside the operation registry.

## Limits

- Dashboard pages answer 503 until `frontend/dist/index.html` exists.
- In auth-off mode the picker lists the namespaces `namespace.list_mine` grants the single
  user: the default's, and each one `namespace.register` or `code.repo_add` made. A
  namespace that holds data but has no registry row (an SDK write to a name never
  registered) is not listed. A pick stays in this browser: on a `single-user` server, a
  call without a token that names no namespace still lands in `LOOM_DEFAULT_NAMESPACE`,
  on the ops whose transport fills one ([HTTP](../reference/http-api.md#request),
  [MCP](../reference/mcp.md#sessions-and-identity)).
  The picker offers no joining and no invites, and connected accounts need sign-in on.
- With sign-in on, choosing a namespace in the picker also saves it server-side as the person's default,
  so a sign-in and a `*` token that names no namespace before `*` pick up the same
  namespace on their next call; a list token saves where its mint recorded
  ([tokens and grants](../guides/tokens-and-grants.md)). A link's namespace is never
  saved. The saved default steers those calls only where the token's claims and the
  person's grants and shares reach it: a pick whose grant was revoked since is passed
  over, and the call lands where it would with no pick saved. An org or platform admin's
  own reach decides no step of their default, in a namespace or a collection: their calls land
  where a claim of the token or a grant or share of theirs lets them write, else where
  one lets them read. On a token with no creator (one an operator mints, say), a `*`
  claim names no namespace, so no grant caps it: its calls may land in a pick whose
  grant was revoked, or where the person holds only a viewer grant, a platform admin's
  as anyone's.
- An org or platform admin's pick of a namespace no live claim or active grant names is
  saved in this browser only. The server-side default, which steers the person's agent calls that
  name no namespace, keeps the last pick saved there. A fresh `namespace.list_mine`, read
  as the pick is made, decides whether a live claim or active grant names it; a claim whose
  grant went does not count. When that read fails, the pick stays in this browser only.
- Staying on a link's namespace after the question about unsent work puts back the pick
  made before the switch, if any.
- A pick that question or a tracker's Back puts back is saved as any pick is, server-side
  only where the rules above allow. When nothing is saved server-side (no earlier pick, or
  an org or platform admin's pick no live claim or active grant names), the default stays
  where the switch left it.
- Boot trusts the token's claims, as for every account: a link to a namespace a claim
  still names after its grant went opens without `namespace.get`, and its pages treat it
  as a memory namespace.
- A namespace the reach opened or listed stays in the picker and Jump to, with its kind,
  until a reload or whoami stops answering `reads_org`, even if it is deleted or made
  restricted meanwhile.
- The rail's links carry no namespace: one opened in a new tab shows the saved pick.
- Admin badges poll only for a confirmed admin of a memory namespace; a code or tracker
  namespace has no conflicts or budget to count.

## Related

- [Quickstart](../getting-started/quickstart.md) — boot the stack and open the dashboard.
- [Tokens and grants](../guides/tokens-and-grants.md) — minting the token a sign-in uses.
- [Namespaces and sharing](namespaces-and-sharing.md) — roles, joining, the mentor.
- [Security architecture](../architecture/security.md) — identity modes and the proxy
  deployment.
