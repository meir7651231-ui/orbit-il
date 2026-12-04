"""Package 3: billing and bookkeeping (plan 4.2, 4.6 and all money logic).

All amounts are integer agorot. Nothing here calls an LLM. Financial rows are changed
only through ORM objects, so app.core.audit records every change. Functions never
commit; the caller (a job, a webhook, a route) owns the transaction.
See docs/wp3-handoff.md.
"""
