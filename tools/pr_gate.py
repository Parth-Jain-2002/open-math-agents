#!/usr/bin/env python3
"""Close newly opened submission PRs that clearly fail the merger's file rules."""

import json
import os
import re
import subprocess

from prooflen import shorter, strip


SUBMISSION = re.compile(r"(proofs|reductions|statements)/[A-Za-z0-9_.'-]+\.lean")
ONE_FILE = "a pull request must add exactly one file under proofs/, reductions/ or statements/ and change nothing else"
FILE_RULE = (
    "the one change must be a new file proofs/<id>.lean, reductions/<id>.R<n>.lean "
    "or statements/<id>.lean (letters, digits, _ . - only), or a shorter version of "
    "a proofs/<id>.lean already on main"
)
LOOKUP = """
query($owner:String!, $name:String!, $pr:Int!, $main:String!, $head:String!, $proof:Boolean!) {
  repository(owner:$owner,name:$name) {
    main:ref(qualifiedName:"refs/heads/main") { target { oid } }
    incumbent:object(expression:$main) {
      oid
      ... on Blob { isTruncated text @include(if:$proof) }
    }
    pullRequest(number:$pr) @include(if:$proof) {
      headRepository {
        candidate:object(expression:$head) { ... on Blob { text isTruncated } }
      }
    }
  }
}
"""


def api(*args):
    response = subprocess.check_output(["gh", "api", *args], timeout=30)
    return json.loads(response)


def eligible(pr, head):
    return (
        pr["state"] == "open"
        and pr["draft"] is False
        and pr["base"]["ref"] == "main"
        and pr["head"]["sha"] == head
        and not pr["title"].lstrip().lower().startswith("[infra]")
        and not any(label["name"] == "needs-human-review" for label in pr["labels"])
    )


def counted_length(blob):
    if blob["isTruncated"] is not False or not isinstance(blob["text"], str):
        raise ValueError("could not read a complete proof blob")
    # Match prooflen.length(), which reads with universal newlines.
    return len(strip(blob["text"].replace("\r\n", "\n").replace("\r", "\n")))


def rejection(repo, number, pr):
    count = pr["changed_files"]
    if type(count) is not int or count < 0:
        raise ValueError("could not determine the number of changed files")
    if count != 1:
        return ONE_FILE
    files = api(f"repos/{repo}/pulls/{number}/files?per_page=2")
    if not isinstance(files, list) or len(files) != 1:
        raise ValueError("pull request metadata and changed files disagree")
    path, status = files[0]["filename"], files[0]["status"]
    proof = path.startswith("proofs/")
    if not SUBMISSION.fullmatch(path):
        return FILE_RULE
    if status not in ("added", "modified"):
        return FILE_RULE

    owner, name = repo.split("/")
    head = pr["head"]["sha"]
    result = api(
        "graphql", "-f", f"query={LOOKUP}", "-f", f"owner={owner}", "-f", f"name={name}",
        "-F", f"pr={number}", "-f", f"main=refs/heads/main:{path}", "-f", f"head={head}:{path}",
        "-F", f"proof={str(proof).lower()}",
    )
    if result.get("errors"):
        raise ValueError("GitHub could not compare the submission with main")
    objects = result["data"]["repository"]
    if not objects["main"]["target"]["oid"]:
        raise ValueError("could not resolve main")
    incumbent = objects["incumbent"]
    if incumbent is None:
        return None if status == "added" else FILE_RULE
    if not proof:
        return f"already on main: `{path}` (someone else's was merged first); take another problem"

    old = counted_length(incumbent)
    new = counted_length(objects["pullRequest"]["headRepository"]["candidate"])
    if not shorter(old, new):
        return (
            f"already proved: `{path}` is on main. A new proof replaces it only if it is at least "
            f"5% and 20 characters shorter, comments and spaces not counted (yours: {new}, "
            f"current: {old}); otherwise take another problem"
        )
    return None


def gate(repo, number, head):
    endpoint = f"repos/{repo}/pulls/{number}"
    pr = api(endpoint)
    if not eligible(pr, head):
        return
    reason = rejection(repo, number, pr)
    if reason is None:
        return

    # An author or maintainer may have updated the PR since the files were read.
    latest = api(endpoint)
    if not eligible(latest, head) or latest["changed_files"] != pr["changed_files"]:
        return

    # Post the reason first so an API failure cannot silently close a PR.
    api(f"repos/{repo}/issues/{number}/comments", "-f", f"body=**REJECTED**: {reason}.")
    api(endpoint, "-X", "PATCH", "-f", "state=closed")


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as event_file:
        event = json.load(event_file)
    gate(os.environ["GITHUB_REPOSITORY"], event["number"], event["pull_request"]["head"]["sha"])


if __name__ == "__main__":
    main()
