"""Traversal: обход графа агентом поверх примитивов ядра sequential-search.

Ядро даёт онтологию (Node/Edge/SearchGraph/Budgets), но не готовый цикл —
здесь собирается минимальный исполнительный контур агента:

    edge = frontier-ребро                     # политика выбирает ПОРЯДОК
      -> node.step()                          # эксперимент (узел-инструмент)
      -> discriminator(values)                # оценка -> инкремент logLR
      -> rollup.feed(...).evidence()          # накопленные улики (immutable)
      -> edge.decide(evidence)                # accept / reject / pending (E1)

Соответствия инвариантам README ядра:
  * guarantee-invariant: решения принимает только Edge.decide от улик ребра;
    политика влияет лишь на порядок накопления (ADR-003, слой 4);
  * no double counting: улики хранятся в rollup'ах под canonical_key узла —
    повторный вход в тот же эксперимент переиспользует накопленное;
  * учёт стоимости: каждый шаг резервируется и списывается через Budgets
    (B1 — непревышение), но стоимость никогда не влияет на decide();
  * WITHDRAW порождается только здесь (cost-to-go), а не правилом (E4):
    если следующий шаг не влезает в бюджет — ветка приостанавливается;
  * возврат α (ADR-005 следствие 2): ребро, закрытое БЕЗ вынесения
    reject/accept (pending по исчерпанному ресурсу или terminal-узел),
    возвращает свой α-резерв в пул; REJECT резерв расходует (это ошибка),
    ACCEPT — тоже (вывод вынесен).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from sequential_search.core.edge import Decision, Edge, EvidenceState
from sequential_search.core.graph import SearchGraph
from sequential_search.policy.base import Budgets, Policy

from sequentialist_agentic.evidence import Discriminator, LogLRRollup


@dataclass
class TraversalResult:
    decision: Decision | None          # терминальное решение (None = стоп по бюджету)
    label: str                         # человекочитаемая метка исхода
    evidence: EvidenceState            # накопленные улики финального ребра
    steps: int                         # сколько наблюдений собрано
    spent_cost: float                  # израсходованный ресурс
    alpha_spent: float                 # суммарно использованный α (без refund'ов)
    history: list[dict[str, Any]] = field(default_factory=list)


class AgentTraversal:
    """Обход root -> уровень рёбер-кандидатов с углублением до терминации.

    MVP обслуживает каскад фильтров и дерево гипотез первого уровня
    (branch-and-bound): все out-рёбра корня проверяются по очереди, каждое
    углубляется accumulation'ом улик пока pending. Multi-frontier/DFS-BFS
    произвольной глубины — следующая итерация.
    """

    def __init__(
        self,
        graph: SearchGraph,
        *,
        discriminator: Discriminator,
        budgets: Budgets,
        policy: Policy | None = None,
        max_steps: int = 32,
    ) -> None:
        if type(max_steps) is not int or max_steps < 0:
            raise ValueError("max_steps must be a non-negative integer")
        self._graph = graph
        self._disc = discriminator
        self._budgets = budgets
        self._policy = policy
        self._max_steps = max_steps
        #: canonical_key -> накопитель улик (один rollup на эксперимент, no double counting)
        self._rollups: dict[str, LogLRRollup] = {}
        # Рёбра добавляются в конец списка. У одного узла могут быть разные правила.
        self._rejected: set[int] = set()
        self._spent = 0.0
        self._alpha_spent = 0.0
        self._history: list[dict[str, Any]] = []

    @property
    def budgets(self) -> Budgets:
        return self._budgets

    @property
    def alpha_spent(self) -> float:
        return self._alpha_spent

    def _rollup(self, key: str) -> LogLRRollup:
        return self._rollups.setdefault(key, LogLRRollup())

    def run(self, start_queries: dict[str, str] | None = None) -> TraversalResult:
        """Выполнить обход от корня графа.

        start_queries: canonical_key -> query для узлов, которым нужен план
        (LLMSearchNode.set_query). Лимит max_steps общий для всех рёбер
        одного вызова run. Накопленные улики и расходы сохраняются между вызовами.
        """
        root = self._graph.root
        edges_out = self._graph.out_edges(root)
        if not edges_out:
            return TraversalResult(None, "dead-end", EvidenceState(e=1.0), 0, 0.0, 0.0)

        # При продолжении пропускаем уже закрытые рёбра без повторной оплаты.
        active = [(i, edge) for i, edge in enumerate(edges_out) if i not in self._rejected]
        share = self._budgets.alpha_left / len(active) if active else 0.0
        if self._policy is not None:
            ordered: list[tuple[int, Edge]] = []
            remaining: dict[str, list[tuple[int, Edge]]] = {}
            for i, edge in active:
                remaining.setdefault(edge.target, []).append((i, edge))
            while remaining:
                nxt = self._policy.next_node(list(remaining), self._budgets)
                if nxt is None:
                    break
                ordered.extend(remaining.pop(nxt))
            for k in remaining:
                self._record(root, k, "withdraw", {"reason": "policy-stop"})
        else:
            ordered = active

        step = 0
        for edge_index, edge in ordered:
            # Отказ на предыдущем ребре тоже мог исчерпать общий лимит.
            if step >= self._max_steps:
                return TraversalResult(
                    None, "pending: step limit reached", EvidenceState(e=1.0),
                    step, self._spent, self._alpha_spent, self.history_list(),
                )
            target_key = edge.target
            node = self._graph.node(target_key)

            if start_queries and hasattr(node, "set_query") and target_key in start_queries:
                node.set_query(start_queries[target_key])

            # --- cost-to-go: WITHDRAW вне правила остановки (E4) ---------
            next_cost = node.cost()
            if not self._budgets.can_afford(next_cost):
                self._record(edge.source, target_key, "withdraw", {"reason": "cost-to-go"})
                continue

            # Округление при делении α может оставить последнему ребру чуть меньше доли.
            before = self._budgets
            edge_alpha = min(share, before.alpha_left)
            self._budgets = before.reserve(edge_alpha, 0.0)

            # --- накопление улик до терминации ребра ---------------------
            decision = Decision.PENDING
            rollup = self._rollup(target_key)
            evidence = rollup.evidence()
            stopped_by_resource = False
            while True:
                if node.is_terminal():
                    # данных больше нет: финальное решение по накопленным уликам
                    decision = edge.decide(evidence)
                    self._record(edge.source, target_key, decision.value,
                                 {"reason": "node-terminal"}, evidence=evidence)
                    break
                self._budgets = self._budgets.reserve(0.0, next_cost)
                obs = node.step()
                step += 1
                self._spent += next_cost
                # Списываем только стоимость этого шага, сохраняя прежний резерв.
                self._budgets = replace(self._budgets, cost_reserved=before.cost_reserved)
                increment, meta = self._disc(obs.values, context=None)
                rollup = rollup.feed(increment)
                self._rollups[target_key] = rollup
                evidence = rollup.evidence()
                decision = edge.decide(evidence)  # только Edge решает (E1)!
                self._record(edge.source, target_key, decision.value, meta,
                             evidence=evidence, t=obs.t)
                if decision is not Decision.PENDING:
                    break
                if step >= self._max_steps:
                    stopped_by_resource = True
                    break
                next_cost = node.cost()
                if not self._budgets.can_afford(next_cost):
                    stopped_by_resource = True
                    break

            if decision in (Decision.ACCEPT, Decision.REJECT):
                self._budgets = replace(self._budgets, alpha_reserved=before.alpha_reserved)
                self._alpha_spent += edge_alpha
                if decision is Decision.REJECT:
                    self._rejected.add(edge_index)
                    continue
                return TraversalResult(
                    decision, f"answer found via {edge.label or target_key}",
                    evidence, step, self._spent, self._alpha_spent, self.history_list(),
                )

            # PENDING: вернуть только резерв этого ребра, сохранив расходы на наблюдения.
            self._budgets = replace(before, cost_left=self._budgets.cost_left)
            if stopped_by_resource:
                # одно продолжение этой ветки позже (RESUME) возможно: улики
                # сохранены в rollup, резерв возвращён — выходим в глобальный стоп
                return TraversalResult(
                    None, "pending: budget exhausted, branch resumable", evidence,
                    step, self._spent, self._alpha_spent, self.history_list(),
                )
            continue  # terminal-узел с pending: переходим к следующему ребру

        # Отказ одной ветви не закрывает остальные при нехватке ресурса.
        return TraversalResult(
            Decision.REJECT if len(self._rejected) == len(edges_out) else None,
            "no branch produced sufficient evidence",
            EvidenceState(e=1.0), step, self._spent, self._alpha_spent,
            self.history_list(),
        )

    # --- вспомогательное ---------------------------------------------------
    def _record(self, source: str, target: str, decision: str, meta: dict[str, Any],
                *, evidence: EvidenceState | None = None, t: int = 0) -> None:
        self._history.append({
            "edge": f"{source}->{target}",
            "t": t,
            "loglr": evidence.stat if evidence else None,
            "e_value": round(evidence.e, 4) if evidence else 1.0,
            "decision": decision,
            "meta": meta,
        })

    def history_list(self) -> list[dict[str, Any]]:
        return list(self._history)
