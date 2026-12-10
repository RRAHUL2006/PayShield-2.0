"""Agentic layer. Principle: payment EXECUTION is deterministic code; agents EXPLAIN and RECOMMEND; HUMANS authorise money movement.

Agents have no tool that approves, executes or settles anything. The only write-capable tools create *requests* (refund request,
routing proposal) that sit in PENDING_APPROVAL until a human with the right role decides.
"""
