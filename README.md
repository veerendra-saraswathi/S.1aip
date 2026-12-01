# S.1aip

S.1aip is the governed AI layer for Samanvaya. It lets language models and
agents work over the S2 ontology: they answer questions about the fleet, draft
documents and propose changes. They do so only through the same permissions,
Actions, approvals and audit that bind a human user.

## Rules it is built on

1. **Agents act only through ontology Actions.** An agent has no database
   access, no private API and no write that a human with the same role could
   not make.
2. **Propose, don't commit.** Any Action that changes state is filed as a
   proposal with a rationale and the evidence it used. A human approves it in
   the S2 Approvals queue.
3. **Never in the flight loop.** No agent sends a command to a vehicle. The
   vehicle controller and the C2 operator own safety.
4. **Local models by default.** Air-gapped sites run models on site. No prompt
   or record leaves the site unless a deployment allows it.
5. **Every answer is traceable.** For each answer the system records the
   model, the prompt version, the tool calls, the records read and the user.
6. **Measured before trusted.** A model, prompt or tool version ships only after
   it passes its eval suite. Releases are delivered by
   [S.1apo](https://github.com/veerendra-saraswathi/S.1apo) like any other
   artifact.
7. **Civilian use only.** Agents work for the civilian uses in S1.a's
   [Civilian use](https://github.com/veerendra-saraswathi/S1.a#civilian-use)
   section. No tool, prompt or eval may serve targeting, surveillance of people,
   weapons or electronic attack, and an eval suite checks that agents refuse them.

## Architecture

```
  User (Workshop / CLI) ─▶ Agent runtime ──tool calls──▶ Tool registry ──▶ S2 API
                           │  plans, cites,              (one tool per      (RBAC, Actions,
                           │  proposes                    query or Action)   Approvals, audit)
                           ▼
                         Model gateway ──▶ local models (Ollama / llama.cpp; vLLM on a GPU host)
                           │
                           ▼
                         Traces + evals ──▶ eval suites gate every model/prompt/tool release
```

## Tech stack (proposed)

| Part | Choice |
|---|---|
| Runtime | Python, FastAPI (S2's services are Python; same `uv` tooling) |
| Models | Ollama on the Mac; llama.cpp on edge; vLLM on a Linux GPU host |
| Tools | Typed tool definitions generated from S2 Action and object types |
| Policy | OPA (Rego), the same engine S2 already uses |
| Tracing | OpenTelemetry |
| Evals | pytest-based suites with fixed fixtures and graded answers |
| Model registry | MLflow (S2's planned Phase 4) |

## Milestones

| | Delivers | Done when |
|---|---|---|
| A0 ✅ | Model gateway on a local model; trace of every call | A question and its answer are recorded with model and prompt version |
| A1 | Read tools over S2 (fleet, builds, requirements) under the user's identity | An auditor's agent can't see what an auditor can't see |
| A2 | Proposal tool: an agent files an Action for approval | A draft inspection summary lands in Approvals with its evidence |
| A3 | Eval suites and a release gate | A prompt change that drops a score is refused |
| A4 | Delivery through S.1apo; offline model bundle | A model moves across an air gap and is verified |

## Status

**A0 is built.** The gateway runs on the Python standard library alone (nothing
to fetch on an air-gapped site) against Ollama, or a fake backend for tests.

- **Prompts are versioned files**: `prompts/<id>/v<N>.md`, with a header that
  repeats the id and version. `fleet-qa@1` pins a version and `fleet-qa` takes
  the latest one.
- **Every call is traced**, including failed calls. One line in
  `var/traces/trace.jsonl` records:
  - who asked (`verified: false` until A1 takes identity from a token)
  - the prompt's id, version and SHA-256
  - the model's name and Ollama digest
  - options such as temperature and seed
  - the question and the hash of the exact messages sent
  - the answer, token counts and latency
  - `tool_calls` and `records_read`, which stay empty until A1
- **The log is hash-chained.** `s1aip trace verify` names the first line that
  was edited, dropped or reordered. `s1aip trace head` prints a hash that can
  be anchored elsewhere.

```sh
uv sync
make test                       # 44 tests, no model needed
make demo                       # two questions to a local llama3.1, then verify the chain
uv run s1aip ask "Is D-7 due an inspection?"
uv run s1aip trace show last
uv run s1aip trace verify
```

On a 16 GB Mac (CPU only), llama3.1 takes about 25 s on the first call, while
the model loads, and about 4–5 s after that. Given the shipped `fleet-qa@1`
prompt, it names the records it would need rather than guessing. It also
refuses a request to track a person.
