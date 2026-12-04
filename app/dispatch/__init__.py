"""Package 5: vendors, service tickets and emergencies (plan 4.4, 4.5, recurring tasks).

Everything that decides something here is deterministic code: the ticket state machine
(tickets.py), the spending route by the building's limits (triage.py), approvals
(approvals.py), the emergency timers and escalation order (emergency.py) and the SLA
watch (sla.py). The language model is used for one thing only: reading a price and a
date out of a vendor's free text (vendor_agent.py), and its answer is validated, echoed
back to the vendor and never trusted for an approval.

The package is loaded through `app.dispatch.jobs` (listed in app.main.EXTENSION_MODULES),
which registers the handlers of app.agent.events and app.core.hooks, the scheduled jobs
and the committee commands. docs/wp5-handoff.md lists the functions package 6 wraps.
"""
