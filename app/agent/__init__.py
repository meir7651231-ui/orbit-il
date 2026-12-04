"""Package 4: the WhatsApp agent for residents (plan 4.3).

router            who is writing (resident / committee / vendor / unknown) and where it goes
emergency_detect  deterministic emergency detection, works with no LLM (plan 4.5)
guardrails        checks before the model is called and on every reply before it is sent
tools             the eleven tools of the resident agent and their Claude definitions
resident_agent    the agent loop over LLMProvider
handoff           transfer to a human (the owner / the committee)
onboarding_flow   an unknown phone number, until the committee verifies it
committee_commands  approve / reject by a committee member in WhatsApp
events            extension points for package 5 (tickets, emergencies, ticket status)
conversation      conversation state, history and the one place that sends a reply
texts             every fixed Hebrew text
"""
