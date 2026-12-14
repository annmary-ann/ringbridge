# ringbridge-sim

Simulated-caller scenario runner and evals for Ringbridge agents.

- **Scenario suites** (`ringbridge sim run`, or `python -m ringbridge_sim run`): an LLM plays
  each scenario's caller against the agent's graph runtime and connectors in text mode, and
  deterministic assertions check every transcript. See
  [docs/simulation.md](../../docs/simulation.md).
- **The latency benchmark** (`python -m ringbridge_sim bench`): a scripted caller rings an
  agent, speaks real audio and times the replies it hears. See
  [docs/benchmarks/latency.md](../../docs/benchmarks/latency.md).

Part of [Ringbridge](https://github.com/annmary-ann/ringbridge). Pre-alpha: APIs will change.
