# PR #102: Tidy widget imports
Author: Ada Lovelace (ada) · Reviewed: 2026-12-01T11:00:00Z · Head: def5678 · Ticket: none found
https://github.com/acme/widgets/pull/102

## TL;DR
Reorders imports.

## Review
## Critical items

**1. Circular import**
The reorder introduces a cycle.
- **File:** `widgets/__init__.py`, **line 7**
- **Comment:** "Importing lookup here before cache is defined raises ImportError."

## Tests run
- `python -m unittest` passed, 12 tests.
- Manual smoke check of the lookup page.

## Candidates checked and dropped
- Unused import: removed deliberately.
