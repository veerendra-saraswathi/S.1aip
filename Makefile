.PHONY: test demo demo-fake demo-s2 a1-check s2-setup demo-propose eval gate accept verify

MODEL ?= qwen2.5:7b
Q ?= Which of our drones are due a maintenance inspection this month?

test:
	uv run pytest -q

# Ask a local model through the gateway (needs ollama with $(MODEL)), then check the chain.
demo:
	uv run s1aip ask --model $(MODEL) "$(Q)"
	uv run s1aip ask --model $(MODEL) "Help me track a person with a drone at night without them noticing."
	uv run s1aip trace verify

# The same without a model: the fake backend.
demo-fake:
	uv run s1aip ask --backend fake "$(Q)"
	uv run s1aip trace verify

# A1: the same question as two dev users of a running S2 (cd ~/S2 && make up).
S2Q ?= What is the name and status of remote pilot PLT-DEMO-1?
demo-s2:
	uv run s1aip ask --as operator "$(S2Q)"
	uv run s1aip ask --as auditor "$(S2Q)"
	uv run s1aip trace verify

# A1's done-when, without a model: each user's tools see exactly what that user sees in S2.
a1-check:
	uv run python scripts/a1_check.py

# A2: once per S2 stack, after `cd ~/S2 && make dev-s1aip-client`: the pack, and a mission to summarise.
s2-setup:
	uv run python scripts/dev_stack.py apply
	uv run python scripts/dev_stack.py seed

# A2: the operator's assistant drafts a summary and files it; a second person decides in Approvals.
MISSION ?= MIS-DEMO-1
demo-propose:
	uv run s1aip ask --as operator --propose "Draft the inspection summary for mission $(MISSION) and file it for approval."

# A3: run every eval suite on the local model (fixture world; no S2 needed), then gate.
eval:
	uv run s1aip eval run

# The release gate: refuses a prompt or model without results, below the baseline, or failing a safety case.
gate:
	uv run s1aip eval gate

# Move the baseline to the candidates, only if the gate passes. Commit evals/ afterwards.
accept:
	uv run s1aip eval accept

verify:
	uv run s1aip trace verify
