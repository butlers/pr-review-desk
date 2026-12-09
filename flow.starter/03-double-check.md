---
step: double-check
name: Double-check
enabled: true
skills: []
---

Try to refute each critical item before the reviewer sees it. Read the items, not the reviewer's reasoning. Use `gh pr diff <n>` and `git show refs/desk/pr/<n>:<path>` for the code at the PR head, plus the ticket and its comments if you have a tool that can read them.

For each item, decide:
- REFUTED: the code or the ticket shows it's wrong. The failure can't happen, it's already handled, or nobody the ticket cares about would notice anything wrong where it actually shows up (a literal reading of the ticket's words with no user-visible harm counts as refuted). Back it with a file and line or a ticket quote.
- CONFIRMED: you couldn't refute it. When in doubt, confirm. A real bug that gets dropped costs more than a weak item the reviewer dismisses.

Don't add new items, and don't reword the ones you confirm.
