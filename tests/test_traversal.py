# SPDX-License-Identifier: AGPL-3.0-only
"""Resource limits and sequential evidence for the offline traversal."""
import math

import pytest
from sequential_search.core.edge import Decision, Edge, threshold_rule
from sequential_search.core.graph import SearchGraph
from sequential_search.policy.base import Budgets

from sequentialist_agentic import AgentTraversal, LLMSearchNode

LOG_TWO = math.log(2)


def setup_agent(*keys, limit=2, budgets=None, increment=LOG_TWO, upper=3):
    """Each tool emits one fresh observation with a known log likelihood ratio."""
    calls = []

    def observe(query):
        calls.append(query)
        return [f"{query}-{len(calls)}"]

    def score(values, *, context=None):
        sign = -1 if values["query"] == "negative" else 1
        return sign * increment, {}

    graph = SearchGraph(root="root")
    graph.add_node(LLMSearchNode("root", observe, key="root"))
    for key in keys:
        node = LLMSearchNode(key, observe, cost_per_step=1, key=key)
        node.set_query(key)
        graph.add_node(node)
        graph.add_edge(Edge("root", key, threshold_rule(upper, 0.5)))
    agent = AgentTraversal(
        graph, discriminator=score, budgets=budgets or Budgets(0.05, 2), max_steps=limit
    )
    return agent, calls


def test_sequential_evidence_reaches_threshold_on_last_step():
    agent, calls = setup_agent("x")
    result = agent.run()
    assert calls == ["x", "x"]
    assert [row["e_value"] for row in result.history] == [2, 4]
    assert (result.evidence.n, result.evidence.e) == (2, 4)
    assert result.decision is Decision.ACCEPT
    assert (result.steps, result.spent_cost, result.alpha_spent) == (2, 2, 0.05)
    assert agent.budgets == Budgets(0, 0)


def test_one_step_per_call_preserves_evidence_and_existing_reservations():
    agent, calls = setup_agent("x", limit=1, budgets=Budgets(0.05, 2, cost_reserved=3))
    first = agent.run()
    assert first.decision is None
    assert (first.steps, first.evidence.n, first.evidence.e) == (1, 1, 2)
    assert agent.budgets == Budgets(0.05, 1, cost_reserved=3)
    second = agent.run()
    assert calls == ["x", "x"]
    assert second.decision is Decision.ACCEPT
    assert (second.steps, second.evidence.n, second.evidence.e) == (1, 2, 4)
    assert (second.spent_cost, second.alpha_spent) == (2, 0.05)
    assert agent.budgets == Budgets(0, 0, cost_reserved=3)


def test_zero_steps_cannot_invoke_a_tool_or_charge_the_caller():
    original = Budgets(0.05, 2)
    agent, calls = setup_agent("x", limit=0, budgets=original)
    result = agent.run()
    assert not calls
    assert result.decision is None
    assert (result.steps, result.spent_cost, result.alpha_spent) == (0, 0, 0)
    assert agent.budgets == original


@pytest.mark.parametrize("limit", [-1, 0.5, math.nan, math.inf, True])
def test_bad_limits_fail_before_traversal(limit):
    with pytest.raises(ValueError, match="max_steps"):
        setup_agent("x", limit=limit)


def test_step_limit_applies_across_edges_after_rejection():
    agent, calls = setup_agent("negative", "x", limit=1)
    result = agent.run()
    assert calls == ["negative"]
    assert result.decision is None  # The second branch has not been tested.
    assert [h["decision"] for h in result.history] == ["reject"]
    assert (result.steps, result.spent_cost, result.alpha_spent) == (1, 1, 0.025)
    assert agent.budgets == Budgets(0.025, 1)


def test_evidence_is_local_to_each_node():
    agent, calls = setup_agent("negative", "x", limit=3, budgets=Budgets(0.05, 3))
    result = agent.run()
    assert calls == ["negative", "x", "x"]
    assert [row["e_value"] for row in result.history] == [0.5, 2, 4]
    assert result.evidence.n == 2
    assert result.decision is Decision.ACCEPT


def test_resume_skips_closed_edges_and_never_charges_twice():
    agent, calls = setup_agent("negative", "x", limit=1, budgets=Budgets(0.05, 3))
    assert agent.run().decision is None
    assert agent.run().decision is None
    result = agent.run()
    assert calls == ["negative", "x", "x"]
    assert result.decision is Decision.ACCEPT
    assert (result.evidence.n, result.evidence.e) == (2, 4)
    assert (result.spent_cost, result.alpha_spent) == (3, 0.05)
    assert agent.budgets == Budgets(0, 0)


def test_log_evidence_remains_available_beyond_float_range():
    agent, calls = setup_agent("x", increment=500, upper=1e300)
    result = agent.run()
    assert calls == ["x", "x"]
    assert result.decision is Decision.ACCEPT
    assert (result.evidence.n, result.evidence.stat, result.evidence.e) == (2, 1000, math.inf)
    assert agent.budgets == Budgets(0, 0)
