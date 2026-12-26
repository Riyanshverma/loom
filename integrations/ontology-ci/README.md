# ontology-ci — plan and apply a Loom vocabulary file from GitHub

`loom-ontology.yml` is a GitHub Actions workflow for a repository that keeps a Loom
namespace's team vocabulary as a `loom-ontology/1` file
([ontology files](../../docs/features/ontology-files.md)). On a pull request into the
default branch that changes the file, it comments what merging would apply and fails the
check while a term is refused or a conflict is unresolved. On a push to the default branch
it applies the file, one run at a time, and Loom records the commit, which the next run
compares against. It plans and applies one namespace's file; an org vocabulary file is not
supported.

The jobs run `python -P -m loom ontology applied` and `python -P -m loom ontology apply`
from the `clickhouse-loom` package. `fetch.sh` here makes the git and GitHub reads both jobs
share, and `render.py` (standard library only) writes the comment, the job summary and the
flags the resolution lines ask for.

Experimental: no release up to 1.4.2 runs the template, and each part fails in its own
way on an earlier release:

- `LOOM_REF`, where `render.py` and `fetch.sh` come from, must be the release that ships
  this template or a later one. With an earlier one each job fails when it calls
  `render.py`, the job log names the missing file, and the plan posts no comment.
- `LOOM_VERSION`'s CLI needs `loom ontology apply --base` and
  `loom ontology applied --source`. With an earlier one the comment and the summary read
  "No plan: the call to Loom failed (exit 2)".
- The server needs `namespace.plan_ontology`, `namespace.apply_ontology` and the
  `files_source` field of `namespace.list_ontology`. With an earlier one they read "No plan:
  the call to Loom failed (exit 1)", and the job log reads "this server does not support
  ontology files yet".

The template is tested by `tests/unit/test_ontology_ci.py`, which runs each job's steps
against a local git origin, a stub gh, the CLI from this repository and a stub Loom server.

## Setup

1. Copy `loom-ontology.yml` to `.github/workflows/loom-ontology.yml` and set its `push:`
   branch to your default branch.
2. In the workflow's `env:`, set:
   - `LOOM_REF`, the 40-character commit of the Loom release you run, and `LOOM_VERSION`,
     that release's version (the release page lists both). `render.py` comes from
     `LOOM_REF`, the CLI from `pip install clickhouse-loom==LOOM_VERSION`. The jobs refuse a
     branch, a tag or a version range, which can move under a green run.
   - `ONTOLOGY_PATH`, the file (default `ontology.yaml`), and `LOOM_NAMESPACE`, the
     namespace whose vocabulary it is. Export the namespace's vocabulary to start the file:
     `loom ontology export --namespace billing -o ontology.yaml`.
   - `ONTOLOGY_PRUNE: "true"` to retire the terms the file drops (off by default).
3. Add the repository variable `LOOM_BASE_URL`, the server (the jobs refuse to run without
   it). A repository holds one copy of the template, so one vocabulary file: a second copy
   would share the apply's concurrency group `ontology-apply`, the plan comment and the
   check's name with the first.
4. Add a repository secret `LOOM_VIEWER_TOKEN`, a viewer token of the namespace:

   ```bash
   loom mint-token --subject loom-ontology-plan --org <org> --namespaces <ns> --roles viewer
   ```

5. In **Settings → Environments**, create the environment `loom-ontology`. Under
   **Deployment branches and tags** choose **Selected branches and tags** and add the
   default branch alone. Add the environment secret `LOOM_ADMIN_TOKEN`, an admin token of
   the namespace:

   ```bash
   loom mint-token --subject loom-ontology-apply --org <org> --namespaces <ns> --roles admin
   ```

   **Required reviewers** on the environment make every push to the default branch wait
   for a person's approval, a push that leaves the file alone included: the push trigger
   has no paths filter, since a commit message can carry a resolution line.

6. To block merges on the plan, add the `loom-ontology plan` check to the default branch's
   protection rule. Branch protection matches a check by its name alone, so the job's name
   is one no other workflow's job uses. A merge queue waits for the check on each merge
   group's commit: the `merge_group` trigger reports it there as skipped, which passes,
   since the pull request's own plan gated the change.

A Loom server the GitHub-hosted runners cannot reach needs a self-hosted runner with
Python 3.11 or later, bash 4.4 or later (the jobs read the flags with `mapfile -d ''`), git
and gh.

## How the tokens are kept apart

- `LOOM_VIEWER_TOKEN` is a repository secret, so anyone who can push a branch can take it,
  by editing the workflow in their pull request. A viewer token reads every memory and every
  term in the namespace; it writes nothing (`namespace.plan_ontology` takes a viewer,
  `namespace.apply_ontology` an admin). Use the workflow only for a namespace whose memories
  everyone with push access may read. Only the `plan` step holds it.
- `LOOM_ADMIN_TOKEN` is a secret of the `loom-ontology` environment alone. GitHub gives an
  environment's secrets only to a job that names the environment, and only when the job
  runs on a branch the environment's deployment rule admits: the default branch. A job a
  pull request adds, or one on another branch, never gets it. In the template only `apply`
  names the environment, its `if:` admits a push or a dispatch on the default branch, and
  its first step exits 1 on any other ref.
- Pull requests from forks get no secrets, so they get no plan: the job writes "Pull
  requests from forks get no secrets, so no plan." to its summary and passes. The push
  after the merge plans and applies.
- Every Python call runs with `-P`, so Python never puts the working directory, the
  repository's checkout, on its module path. Without it, a `json.py` or a `loom/`
  directory merged into the repository's root would run in the apply step beside
  `LOOM_ADMIN_TOKEN`, with no change under `.github/workflows/`.

## On a pull request

The job plans the pull request's merge commit, the file as merging would apply it, on every
event of an open pull request: opened, a push, reopened and any edit of the title, body or
base branch. A pull request that leaves the file unchanged since its merge base passes with
"ontology.yaml is unchanged in this pull request.", whatever main changed since. One into
another branch passes with "This pull request does not merge into main, so no plan: only a
push to main applies the file." Either way an earlier plan comment is edited to that line,
so a conflict it showed does not stay up.

The plan is one comment, edited at each run, and the job summary:

- The headline names the base: the file at the commit Loom last applied, "(base
  `3f2a1c9e4b7d`, applied 2 days ago by `ci-bot`)". With none recorded, every term is
  compared with Loom as it is ("no earlier applied version"). So it is with an applied
  version that records no commit (an apply run with `--source` and no `--commit`), with a
  recorded commit this repository's history lacks, after a rewritten branch, and with a
  file whose `scope` names another namespace, whose base Loom ignores.
- One row per term the merge changes, refuses or leaves to Loom (same terms are counted),
  with each field's base, Loom and file values and what applying it does. Conflicts and
  refused terms come first. The comment holds at most 100 rows; the summary holds every
  row.
- A refused term or an unresolved conflict fails the check.

A term changed both in the file and in Loom since the base is a conflict. Resolve it with a
line in the pull request body, which the comment prints under the conflict:

```text
Loom-Ontology: take-file entity_type/customer
Loom-Ontology: keep-loom entity_type/customer
```

`take-file` writes the file's version, `keep-loom` keeps Loom's. Editing the body plans
again. The term is `KIND/NAME` as the comment prints it, and a name with a space is
written in double quotes (`entity_type/"Sales Order"`). The last line for a term wins. A
line is read only from its first character. Any other line that starts `Loom-Ontology:`, in
any letter case and after any indent or `-`, `*` or `>` marker, is ignored: a bare `NAME`, a
list item, or a line copied from the comment's source with the code block's indent. The
comment and the job summary name its line number and the body or commit it is in: a pushed
commit message cannot be edited, so no line in one may stop a later apply.

The plan reads the lines the apply will read, in the same order: those of every default
branch commit since the one Loom holds, then the pull request body's. A resolution merged
with another pull request whose apply has not landed yet (it waits for a reviewer, or
failed) therefore still resolves its conflict here.

With no base, a change over a value Loom holds shows who set it, and the comment prints
the line that keeps Loom's value, `Loom-Ontology: keep-loom entity_type/deal`, under it.
The comment prints each line whole in a code block, ready to paste. A name no line can
carry, one with a double quote or a character that does not print, gets no line: change
the file's value or Loom's so the two match.

When a call to Loom fails (a refused token, too many requests, a server that does not
answer, applied versions it could not read), the comment reads "No plan: the call to Loom
failed (exit 1); the job log says why. Re-run the job." and the check fails. When a git or
GitHub call fails before the plan, such as the lookup of the commits' pull requests, it
reads "No plan: a git or GitHub call failed; the job log says why. Re-run the job." and
Loom is asked for no plan. An apply's summary reads the same lines. A pull request that
deletes or moves the file at `ONTOLOGY_PATH` gets no Loom call: the comment names the
missing file and the check fails.

A re-run plans the merge commit of the event that started the run. When Loom has since
applied a later commit of the default branch, the file at that commit is no base for this
merge commit: each term the default branch changed after it would show as a change back.
The plan stops, the comment says "No plan: Loom has applied a commit of the default branch
that this run's merge commit predates", and the check fails until a push to the branch, or
closing and reopening the pull request, plans a new merge commit.

## On a push

Each run of `apply` reads the commit Loom last applied and:

1. Does nothing when that commit is this one or comes after it: "Already applied: Loom
   holds 3f2a1c9e4b7d, which includes this commit." A re-run of an older job is one.
2. Takes the file at that commit as the base, and collects the resolution lines of every
   commit since it, oldest first: from the body of the pull request that merged the commit,
   else from its message. GitHub keeps one waiting run per concurrency group and cancels the
   older one, so the run that applies the newest commit carries the lines of the runs it
   replaced. While applies are blocked that range grows at each push, and the plan of each
   pull request reads it too, so the jobs look up the pull requests 100 commits to a
   GraphQL call: `GITHUB_TOKEN` allows 1,000 requests an hour to every workflow in the
   repository together.
3. Applies the file with those resolutions and with
   `--source <repository>:<path> --commit <sha>`, and with `--prune` only when it has a
   base, so a first run, or one whose recorded commit this history lacks, retires nothing
   ("Prune skipped: …" in the summary), and a prune retires only terms the base listed: a
   term an admin added in Loom stays.

A commit with no file at `ONTOLOGY_PATH` fails the job with a summary line that names the
file, and Loom is not called. The push trigger has no paths filter, so commit the file
before or with the workflow.

A refused term or an unresolved conflict writes nothing and fails the job. Loom keeps the
earlier commit, so the next run plans this commit's changes again. The summary holds the
rows, and the job comments them once on the pull request that merged the commit, with two
commands that each resolve every conflict:

```bash
gh workflow run loom-ontology.yml -f take_file=$'entity_type/customer\nentity_type/deal'
gh workflow run loom-ontology.yml -f keep_loom=$'entity_type/customer\nentity_type/deal'
```

Each input takes one `KIND/NAME` per line. Move a term from one input to the other to
choose per term; one run must resolve every conflict. **Run workflow** in the Actions tab
takes the same `take_file` and `keep_loom` inputs, but its form takes one line per input,
so it resolves one term per input. For more, run the printed command, or push a follow-up
commit whose message, or the body of the pull request that merges it, holds one
`Loom-Ontology:` line per term. A term in both inputs keeps Loom's version. A refused term
is fixed in the file and pushed again.

The run that later applies the commit edits the failed run's comment to "Applied and
recorded `3f2a1c9e4b7d`", as it does such a comment on every pull request whose commit it
applies, so no conflict stays up after it is resolved. It posts no new comment. With no
recorded commit in this history (the first apply, an applied version that records no
commit, or after a rewritten branch), a run applies the head commit's lines alone and edits
only the head's pull request: a comment an earlier failed run left on another pull request
stays up.

A dispatch's inputs exist only in its own run. One still waiting behind a running apply is
cancelled when a push joins the concurrency group, and its inputs go with it: run it again
after the push's run, or put the lines in a commit message.

## Security

Every action is pinned to a full commit SHA, with its version in a comment. The workflow
grants no permission at the top; each job reads the repository and writes pull request
comments, nothing more. The jobs run for `pull_request`, never `pull_request_target`. Event
values, the pull request body and the dispatch inputs among them, reach the scripts only
through `env:`; the bodies and messages the jobs fetch go to files. `render.py`
alone reads them: it keeps only lines that match the resolution form, with no control
character, and writes the flags NUL-separated to a file that bash reads into an array, so no
name is split or evaluated. In the comment, each value from the file or Loom is a code span
cut at 80 characters and each sentence has its punctuation escaped, so no file text renders
as Markdown or HTML, and an `@` carries a word joiner, so no name in it notifies anyone. A
resolution line is printed in a code block, where nothing renders, and only for a name
whose every character prints, so no line break ends the block. The job edits only a comment
`github-actions[bot]` wrote with its marker.
