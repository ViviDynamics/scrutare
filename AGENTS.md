# Agent instructions

## This repository is public

Everything pushed here is public, and history rewrites do not reach clones, caches or pull
request refs. Nothing from live infrastructure belongs here: no internal addresses, host,
node or hardware names, key aliases, client lists, spend logs, probe output or runbooks, in
code, reports, commit messages, PR bodies or comments. Keep raw evidence in a private
repository and publish only aggregates and placeholders. An issue here never asks to publish
such evidence.

`.github/disclosure/disclosure-guard` enforces this on every pull request. Run it before you
push:

    cp repo.env.example repo.env
    .github/disclosure/disclosure-guard --body-file <draft PR body>

It reads the private term list from `~/.config/vivi/disclosure-terms` (never commit that
file). `private_terms: false` means the list is missing on this machine: stop rather than
push unchecked. A `private_term` hit cannot be justified; remove it. A generic hit that is
not a real host or person (for example a made-up address in a test fixture) is justified by
naming its file under `### Disclosure review` in the PR body.

## Acceptance criteria with QARE

During issue planning, offer to draft acceptance criteria with
[qare-author](.agents/skills/qare-author/SKILL.md). During pull request preparation,
read the closing issues and description first. If criteria are missing or stale,
offer to use qare-author to draft or revise them. Skip the offer if the author
already declined.

Ask only about unresolved decisions and map each outcome to evidence the project
can collect, such as the number of reviews queued when a draft becomes ready.
Flag missing proof. Keep drafts in chat until you have explicit human approval of
the wording and destination. Use the pull request description only when the
closing issues supply no criteria. Leave nightly checks unchanged.

### Before implementation with ship-issue

At the issue-reading step, check for approved criteria in the current issue.
Match each one to an observable result and a test or fixture. If criteria are
missing, offer to draft them with qare-author unless the author declined.
Keep drafts in chat until you have human approval of the wording and destination.
In unattended runs, record the gap and continue under the existing project rules.
Before opening the PR, recheck all closing issues and compare the effective
criteria with the approved list. Flag malformed sections or displaced items.
