"""L1 artifact: the AppModel — a structured model of the explored site.

Per design doc §3.5: NodeModel with selector candidate chains is the core
output of exploration. The AppModel is rebuildable (incremental re-explore)
and never carries human intent — that lives in L2 TestSpecs.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

Danger = Literal["green", "yellow", "red"]
Confidence = Literal["high", "medium", "low"]


class SelectorCandidate(BaseModel):
    """One candidate selector for an element, probed at generation time."""

    strategy: Literal["testid", "role_name", "label", "placeholder", "text", "css"]
    value: str
    unique: bool = False
    stability: Literal["high", "medium", "low"] = "medium"

    def priority(self) -> int:
        order = ["testid", "role_name", "label", "placeholder", "text", "css"]
        return order.index(self.strategy)


class FormField(BaseModel):
    field_id: str
    label: str | None = None
    input_type: str = "text"
    required: bool = False
    validation: str | None = None


class FormModel(BaseModel):
    form_id: str
    action: str | None = None
    fields: list[FormField] = Field(default_factory=list)
    submit_element: str | None = None


class Element(BaseModel):
    element_id: str
    role: str
    name: str
    kind: Literal["link", "button", "input", "select", "checkbox", "custom"] = "custom"
    selectors: list[SelectorCandidate] = Field(default_factory=list)
    danger: Danger = "green"
    count: int = 1
    form_field: FormField | None = None

    def best_selector(self) -> SelectorCandidate:
        """Highest-priority candidate that probed unique, else first."""
        unique = [s for s in self.selectors if s.unique]
        pool = unique or self.selectors
        return min(pool, key=SelectorCandidate.priority) if pool else SelectorCandidate(
            strategy="css", value="*", unique=False, stability="low"
        )


class Edge(BaseModel):
    from_node: str
    to_hint: str  # url template of target, or "#element" when unknown
    label: str = ""
    element_id: str | None = None
    danger: Danger = "green"


class Finding(BaseModel):
    """A problem observed during exploration or execution.

    type is an invariant key (console_errors, http_5xx, ...) or a
    suspicious-pattern id. Evidence is machine-collected, never inferred.
    """

    type: str
    severity: Literal["critical", "high", "medium", "low"] = "medium"
    node_id: str | None = None
    url: str | None = None
    detail: str = ""
    evidence: str = ""
    at: str | None = None


class BlockedAction(BaseModel):
    """A dangerous action the tool layer refused to execute (design §6.1)."""

    url: str
    kind: Literal["click", "fill", "submit", "press_key", "request"] = "click"
    element_name: str = ""
    selector: str = ""
    matched_rule: str = ""


class ObservedText(BaseModel):
    """An observation recorded during exploration: what an element showed.
    Judgment is deferred to the review gate — this is data, not truth."""

    element_id: str
    text: str


class NodeModel(BaseModel):
    node_id: str
    url_template: str
    sample_url: str | None = None  # concrete URL first seen for this node (codegen goto)
    title: str = ""
    purpose: str = ""
    fingerprint: str = ""
    requires_role: list[str] = Field(default_factory=list)
    elements: list[Element] = Field(default_factory=list)
    forms: list[FormModel] = Field(default_factory=list)
    outgoing_edges: list[Edge] = Field(default_factory=list)
    invariant_findings: list[Finding] = Field(default_factory=list)
    observed_texts: list[ObservedText] = Field(default_factory=list)
    testid_gaps: list[str] = Field(default_factory=list)
    confidence: Confidence = "medium"
    snapshot_path: str | None = None

    def element_by_id(self, element_id: str) -> Element | None:
        return next((e for e in self.elements if e.element_id == element_id), None)

    def observed_map(self) -> dict[str, str]:
        return {o.element_id: o.text for o in self.observed_texts}

    def observed_of(self, element_id: str) -> str | None:
        return next((o.text for o in self.observed_texts if o.element_id == element_id), None)


class AppModel(BaseModel):
    explore_run_id: str = ""
    generated_at: str = ""
    nodes: list[NodeModel] = Field(default_factory=list)
    blocked_actions: list[BlockedAction] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)

    def node_by_id(self, node_id: str) -> NodeModel | None:
        return next((n for n in self.nodes if n.node_id == node_id), None)

    def resolve(self, ref: str) -> tuple[NodeModel, Element] | None:
        """Resolve 'node_id.element_id' element reference."""
        if "." not in ref:
            return None
        node_id, element_id = ref.split(".", 1)
        node = self.node_by_id(node_id)
        if node is None:
            return None
        element = node.element_by_id(element_id)
        if element is None:
            return None
        return node, element


class SelectorChange(BaseModel):
    node_id: str
    element_id: str
    element_name: str = ""
    old_best: str = ""
    new_best: str = ""


class NodeChange(BaseModel):
    node_id: str
    url_template: str = ""
    change: Literal["added", "removed", "changed"] = "changed"
    detail: str = ""


class ModelDiff(BaseModel):
    """Diff between two AppModels — the highest-value triage signal (§7.1)."""

    nodes_added: list[NodeChange] = Field(default_factory=list)
    nodes_removed: list[NodeChange] = Field(default_factory=list)
    nodes_changed: list[NodeChange] = Field(default_factory=list)
    selector_changes: list[SelectorChange] = Field(default_factory=list)

    @property
    def has_selector_drift(self) -> bool:
        return bool(self.selector_changes)


def node_id_for(url_template: str) -> str:
    """Deterministic node id from a URL template: /orders/:id -> node_orders__id."""
    slug = url_template.strip("/")
    slug = slug if slug else "root"
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", slug).strip("_")
    return f"node_{slug.lower()}"


def model_hash(model: AppModel) -> str:
    return hashlib.sha256(model.model_dump_json(exclude={"stats"}).encode()).hexdigest()[:12]


def diff_models(old: AppModel, new: AppModel) -> ModelDiff:
    """Structural diff used by triage: selector drift vs real bug discrimination."""
    diff = ModelDiff()
    old_nodes = {n.node_id: n for n in old.nodes}
    new_nodes = {n.node_id: n for n in new.nodes}

    for node_id, node in new_nodes.items():
        if node_id not in old_nodes:
            diff.nodes_added.append(
                NodeChange(node_id=node_id, url_template=node.url_template, change="added")
            )
    for node_id, node in old_nodes.items():
        if node_id not in new_nodes:
            diff.nodes_removed.append(
                NodeChange(node_id=node_id, url_template=node.url_template, change="removed")
            )
    for node_id, node in new_nodes.items():
        prev = old_nodes.get(node_id)
        if prev is None:
            continue
        if prev.fingerprint != node.fingerprint:
            detail = "page structure changed"
            diff.nodes_changed.append(
                NodeChange(node_id=node_id, url_template=node.url_template, change="changed", detail=detail)
            )
        old_elements = {e.element_id: e for e in prev.elements}
        old_by_name = {(e.name, e.kind): e for e in prev.elements if e.name}
        matched_old: set[str] = set()
        for element in node.elements:
            prev_el = old_elements.get(element.element_id)
            if prev_el is None:
                # a renamed testid changes the element_id too — fall back to
                # semantic correspondence (same accessible name + kind)
                prev_el = old_by_name.get((element.name, element.kind))
                if prev_el is not None and prev_el.element_id in matched_old:
                    prev_el = None
            if prev_el is None:
                continue
            matched_old.add(prev_el.element_id)
            old_best = prev_el.best_selector()
            new_best = element.best_selector()
            if old_best.strategy != new_best.strategy or old_best.value != new_best.value:
                diff.selector_changes.append(
                    SelectorChange(
                        node_id=node_id,
                        element_id=prev_el.element_id,
                        element_name=element.name,
                        old_best=f"{old_best.strategy}:{old_best.value}",
                        new_best=f"{new_best.strategy}:{new_best.value}",
                    )
                )
    return diff
