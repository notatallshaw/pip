"""Close new pull requests without a linked issue assigned to the author."""

import json
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

QUERY = Path(__file__).with_suffix(".graphql")
COMMENT = Path(__file__).with_suffix(".md")


def needs_closing(node_id: str) -> bool:
    # Only the trusted query file uses -F. Pass event data literally with -f.
    result = subprocess.check_output(
        ["gh", "api", "graphql", "-F", f"query=@{QUERY}", "-f", f"id={node_id}"]
    )
    pr = json.loads(result)["data"]["node"]
    if pr["state"] != "OPEN":
        return False

    repo_id = pr["repository"]["id"]
    author_id = pr["author"]["id"]
    for issue in pr["closingIssuesReferences"]["nodes"]:
        if issue["state"] != "OPEN" or issue["repository"]["id"] != repo_id:
            continue

        if any(user["id"] == author_id for user in issue["assignees"]["nodes"]):
            return False

    return True


def main() -> None:
    pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())["pull_request"]
    repo = os.environ["GITHUB_REPOSITORY"]
    author = pr["user"]["login"]

    if pr["head"]["repo"]["full_name"] == repo and author in {
        "dependabot[bot]",
        "github-actions[bot]",
        "pre-commit-ci[bot]",
    }:
        return

    # The top-level "permission" is "read" even for triagers.
    result = subprocess.check_output(
        ["gh", "api", f"repos/{repo}/collaborators/{quote(author)}/permission"]
    )
    if json.loads(result)["user"]["permissions"]["triage"]:
        return

    # GitHub resolves closing keywords asynchronously. Give it a minute to
    # register the link before closing an otherwise valid pull request.
    if not needs_closing(pr["node_id"]):
        return

    time.sleep(60)
    if needs_closing(pr["node_id"]):
        number = str(pr["number"])
        comment = COMMENT.read_text(encoding="utf-8")
        subprocess.run(
            ["gh", "pr", "close", number, "--repo", repo, "--comment", comment],
            check=True,
        )


if __name__ == "__main__":
    main()
