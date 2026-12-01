.PHONY: test demo demo-fake verify

MODEL ?= llama3.1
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

verify:
	uv run s1aip trace verify
