# PR #101: Add widget caching
Author: Ada Lovelace (ada) · Reviewed: 2026-12-01T10:00:00Z · Head: abc1234 · Ticket: ABC-12
https://github.com/acme/widgets/pull/101

## TL;DR
The ticket asks for cached widget lookups. The author added a small in-memory cache in `cache.py`.

## Review
## Ticket contract
The cache must expire entries after a minute.

The overview text sits above the first item.

## Critical items

**1. Cache never expires**
The TTL is stored but never compared against the clock.
- **File:** `cache.py`, **line 3**
- **Comment:** "This stores a ttl but get() never checks it, so entries live forever."

**2. Key collision across tenants**
The key ignores the tenant id.
- **File:** `widgets/lookup.py`, **line 42**
- **Comment:** "Two tenants asking for the same widget id share one cache slot."

Also: naming nit in `cache.py`; error message wording.

## Candidates checked and dropped
- Thread safety of the dict: single worker, fine.
- Also: ignored style nits
- Missing docstring: not required here.
