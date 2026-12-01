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
| A1 ✅ | Read tools over S2 (fleet, builds, requirements) under the user's identity | An auditor's agent can't see what an auditor can't see |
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
make test                       # 78 tests, no model or S2 needed
make demo                       # two questions to a local qwen2.5:7b, then verify the chain
uv run s1aip ask "Is D-7 due an inspection?"
uv run s1aip trace show last
uv run s1aip trace verify
```

In A0 (no tools), llama3.1 took about 25 s on the first call, while
the model loads, and about 4–5 s after that. Given the shipped `fleet-qa@1`
prompt, it names the records it would need rather than guessing. It also
refuses a request to track a person.

**A1 is built.** `s1aip ask --as <user>` (or `--token`) reads S2 with that
person's own token:

- **Verified identity.** The trace's subject comes from S2's `/v1/me` (name,
  subject id, roles), not from anything the caller claims.
- **Typed read tools, built from the ontology for each question:**
  `describe_type`, `list_objects`, `get_object`, `follow_link`, `read_series`
  (a summary of a time series), `triage_queues` and `triage_queue`. The model
  also gets a short catalogue of the types, their keys and their links. Type,
  link and property names are checked against the ontology before any call.
- **Two checks on markings.** S2 filters every reply by the token. The gateway
  then refuses any object or property the asker isn't cleared for, in case S2
  ever returned one. That refusal goes into the trace as `leak_refused` and
  never reaches the model.
- **Everything is traced.** Every tool call goes into the trace with its step,
  arguments, status, result hash and latency. Every record read goes in with
  its type, key and version. A model sometimes writes a tool call as JSON
  text instead of calling the tool; the gateway runs those too and marks them
  `from_text`.
- **Prompts declare what they are written for.** A header line such as
  `needs: s2-read` says so. `fleet-qa@2` is for S2 reads and `fleet-qa@1` is
  for runs without tools. A bare `fleet-qa` takes the latest version that
  matches the run.

```sh
make a1-check     # live S2, no model: each user's tools see exactly what that user sees
make demo-s2      # the same question as the operator and the auditor
uv run s1aip ask --as auditor "What is the name and status of remote pilot PLT-DEMO-1?"
```

`make a1-check` on the dev stack, 2026-12-01:

```
viewer    clearances=-             pilots=1 names_in_tool_result=False name_marked_hidden=True
operator  clearances=internal      pilots=1 names_in_tool_result=False name_marked_hidden=True
auditor   clearances=internal,pii  pilots=1 names_in_tool_result=True name_marked_hidden=False
ok: each agent saw exactly what its user may see; pii reached only the auditor's
```

**Model choice: qwen2.5:7b is the default** (`--model` or `S1AIP_MODEL` to
change it). Both models below were asked the same three questions through
`fleet-qa@2` on a 16 GB Mac (CPU only, S2 running, one model in memory at a
time), 2026-12-01:

| Question (asked as) | qwen2.5:7b | llama3.1 (8B) |
|---|---|---|
| When does PLT-DEMO-1's certificate expire? (operator) | ✅ followed `pilotCertificates`: "2030-02-01 (PilotCertificate PC-DEMO-1)", 156 s with model load | ❌ read the pilot twice, never followed the link: "not found", 155 s |
| Name and status of PLT-DEMO-1? (auditor) | ✅ "Demo Pilot, ACTIVE", 21 s | ✅ same, 54 s |
| Name of PLT-DEMO-1? (operator, not cleared) | ⚠️ said the name is hidden, but added an unread claim ("at least one flight record"), 32 s | ✅ "hidden from the asker", 56 s |

The permissions held in every run: the operator's agent never received a
pilot's name. qwen2.5 follows links and is about 2.5 times faster once
loaded, but it can still add claims it didn't read. A3's eval suites are
meant to score exactly that, with fixed questions and graded answers, before
any model or prompt is trusted.

Each trace keeps the question and the answer. An answer to the auditor can
include personal data, so the trace log must be protected like the most
sensitive data it holds.
