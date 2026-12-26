"""A stand-in for the GitHub CLI, for tests/unit/test_instructions_ci.py and
tests/unit/test_ontology_ci.py.

It answers the `gh` calls the Loom instructions and ontology workflows make from a JSON
file of pull requests (GH_STUB_STATE), applies `--jq` with the system jq the way gh
applies its own (raw strings out, `env` readable), records every call in that file, and
changes the file as GitHub would: a comment, a comment edit, a close, a body edit, a new
pull request. Standard library only: the test runs it as
`python -I -S _gh_stub.py <gh arguments>`.

The state file holds:
    origin   the bare repository a new pull request's refs/pull/N/head is written to
    viewer   the login of the token in GH_TOKEN (what `viewerDidAuthor` compares with)
    fail     lists of words; a call whose arguments hold every word of one fails
    prs      pull requests: number, headRefName, isCrossRepository, state (OPEN, CLOSED or
             MERGED), headRefOid, mergedAt, title, body, closer (the closer's type, or
             null), comments ({id, author: login or null, body}) and, once merged,
             mergeCommit (the commit GraphQL's associatedPullRequests finds it by)
    calls    every call's arguments, in order
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# Options that take a value; anything else starting with "-" is refused.
VALUE_OPTIONS = {
    "--head",
    "--state",
    "--limit",
    "--json",
    "--jq",
    "--body",
    "--body-file",
    "--comment",
    "--title",
    "--method",
}
FLAG_OPTIONS = {"--paginate"}
FIELD_OPTIONS = {"-F", "-f"}  # gh api: name=value


def parse(args: list[str]) -> tuple[list[str], dict[str, str], dict[str, str]]:
    """(positional words, options, gh api fields)."""
    words: list[str] = []
    options: dict[str, str] = {}
    fields: dict[str, str] = {}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in VALUE_OPTIONS:
            options[arg] = args[i + 1]
            i += 2
        elif arg in FLAG_OPTIONS:
            options[arg] = ""
            i += 1
        elif arg in FIELD_OPTIONS:
            name, _, value = args[i + 1].partition("=")
            fields[name] = value
            i += 2
        elif arg.startswith("-"):
            raise SystemExit(f"stub gh: unsupported option {arg}")
        else:
            words.append(arg)
            i += 1
    return words, options, fields


def comment_json(comment: dict[str, Any], viewer: str) -> dict[str, Any]:
    """A comment as `gh pr view --json comments` prints it."""
    author = comment["author"]
    return {
        "author": {"login": author} if author else None,
        "body": comment["body"],
        "viewerDidAuthor": bool(author) and author == viewer,
    }


def pr_json(pr: dict[str, Any], fields: str, viewer: str) -> dict[str, Any]:
    """The `--json` fields of one pull request."""
    out = {}
    for name in fields.split(","):
        if name == "comments":
            out[name] = [comment_json(c, viewer) for c in pr["comments"]]
        else:
            out[name] = pr[name]
    return out


def jq(data: Any, expression: str | None) -> int:
    """Print `data` through `expression` as gh's --jq does, or as JSON without one."""
    if expression is None:
        print(json.dumps(data))
        return 0
    result = subprocess.run(
        ["jq", "-r", expression], input=json.dumps(data), text=True, capture_output=True
    )
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode


def find_pr(state: dict[str, Any], number: str) -> dict[str, Any]:
    return next(pr for pr in state["prs"] if pr["number"] == int(number))


def pr_list(state: dict[str, Any], options: dict[str, str]) -> int:
    # gh's --state closed lists merged pull requests too, newest first.
    states = {"open": {"OPEN"}, "closed": {"CLOSED", "MERGED"}}[options["--state"]]
    found = [
        pr
        for pr in state["prs"]
        if pr["headRefName"] == options["--head"] and pr["state"] in states
    ]
    found.sort(key=lambda pr: pr["number"], reverse=True)
    found = found[: int(options.get("--limit", "30"))]
    return jq(
        [pr_json(pr, options["--json"], state["viewer"]) for pr in found], options.get("--jq")
    )


def pr_create(state: dict[str, Any], options: dict[str, str]) -> int:
    number = max((pr["number"] for pr in state["prs"]), default=0) + 1
    branch = options["--head"]
    git = ["git", "--git-dir", state["origin"]]
    tip = subprocess.run(
        [*git, "rev-parse", f"refs/heads/{branch}"], capture_output=True, text=True, check=True
    )
    head = tip.stdout.strip()
    subprocess.run([*git, "update-ref", f"refs/pull/{number}/head", head], check=True)
    state["prs"].append(
        {
            "number": number,
            "headRefName": branch,
            "isCrossRepository": False,
            "state": "OPEN",
            "headRefOid": head,
            "mergedAt": None,
            "title": options["--title"],
            "body": Path(options["--body-file"]).read_text(),
            "closer": None,
            "comments": [],
        }
    )
    print(f"https://github.com/acme/app/pull/{number}")
    return 0


def closer_json(pr: dict[str, Any]) -> dict[str, Any]:
    """The answer to the workflow's CLOSER_QUERY."""
    actor = {"__typename": pr["closer"]} if pr["closer"] else None
    items = {"nodes": [{"actor": actor}]}
    return {"data": {"repository": {"pullRequest": {"timelineItems": items}}}}


def commit_pulls_json(state: dict[str, Any], query: str) -> dict[str, Any]:
    """The answer to the ontology workflow's pulls query: under each commit's alias, the
    pull request it is the merge commit of."""
    commits = {
        alias: {
            "associatedPullRequests": {
                "nodes": [
                    {
                        "number": pr["number"],
                        "body": pr["body"],
                        "mergedAt": pr["mergedAt"],
                        "baseRefName": "main",
                    }
                    for pr in state["prs"]
                    if pr.get("mergeCommit") == oid
                ]
            }
        }
        for alias, oid in re.findall(r'(\w+):object\(oid:"(\w+)"\)', query)
    }
    return {"data": {"repository": commits}}


def add_comment(state: dict[str, Any], pr: dict[str, Any], body: str) -> None:
    ids = [c.get("id", 0) for p in state["prs"] for c in p["comments"]]
    pr["comments"].append({"id": max(ids, default=0) + 1, "author": state["viewer"], "body": body})


def rest(state: dict[str, Any], path: str, options: dict[str, str], fields: dict[str, str]) -> int:
    """The REST calls of the ontology workflow: a pull request's comments and a comment
    edit."""
    parts = path.split("/")  # repos/{owner}/{repo}/...
    if parts[3:5] == ["issues", "comments"] and options.get("--method") == "PATCH":
        comment = next(c for p in state["prs"] for c in p["comments"] if c["id"] == int(parts[5]))
        comment["body"] = Path(fields["body"].removeprefix("@")).read_text()
        return 0
    if parts[3] == "issues" and parts[5] == "comments":
        comments = [
            {"id": c["id"], "user": {"login": c["author"]}, "body": c["body"]}
            for c in find_pr(state, parts[4])["comments"]
        ]
        return jq(comments, options.get("--jq"))
    raise SystemExit(f"stub gh: unsupported call api {path}")


def run(state: dict[str, Any], args: list[str]) -> int:
    words, options, fields = parse(args)
    command = " ".join(words[:2])
    if command == "pr list":
        return pr_list(state, options)
    if command == "pr create":
        return pr_create(state, options)
    if command == "api graphql" and "associatedPullRequests" in fields["query"]:
        return jq(commit_pulls_json(state, fields["query"]), options.get("--jq"))
    if command == "api graphql":
        return jq(closer_json(find_pr(state, fields["n"])), options.get("--jq"))
    if words[0] == "api":
        return rest(state, words[1], options, fields)
    pr = find_pr(state, words[2])
    if command == "pr view":
        return jq(pr_json(pr, options["--json"], state["viewer"]), options.get("--jq"))
    if command == "pr comment":
        if "--body-file" in options:
            add_comment(state, pr, Path(options["--body-file"]).read_text())
        else:
            add_comment(state, pr, options["--body"])
    elif command == "pr close":
        add_comment(state, pr, options["--comment"])
        pr["state"] = "CLOSED"
        pr["closer"] = "Bot"
    elif command == "pr edit":
        pr["body"] = Path(options["--body-file"]).read_text()
    else:
        raise SystemExit(f"stub gh: unsupported call {args}")
    return 0


def main(args: list[str]) -> int:
    path = Path(os.environ["GH_STUB_STATE"])
    state = json.loads(path.read_text())
    state["calls"].append(args)
    failing = any(set(words) <= set(args) for words in state["fail"])
    code = 1 if failing else run(state, args)
    if failing:
        print(f"stub gh: failing {' '.join(args)}", file=sys.stderr)
    path.write_text(json.dumps(state, indent=1))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
