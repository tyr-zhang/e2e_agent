"""Typed configuration loading (design §2.3 config/)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

DEFAULTS_DIR = Path(__file__).parent / "defaults"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Authentication is a prerequisite for reading a protected site, so the
# login POST is exempt from the read-only write ban (other danger rules still
# apply). Business writes remain blocked.
DEFAULT_READ_ONLY_EXEMPT_PATHS = [r"^/login/?$", r"^/api/auth/login/?$"]


def _load_yaml(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


# ---------------------------------------------------------------- danger rules


@dataclass
class RequestPattern:
    methods: list[str]
    url: str  # regex

    def matches(self, method: str, url: str) -> bool:
        if method.upper() not in [m.upper() for m in self.methods]:
            return False
        return re.search(self.url, url) is not None


@dataclass
class AllowlistEntry:
    node: str | None = None
    element: str | None = None
    url: str | None = None  # regex
    reason: str = ""


@dataclass
class DangerRules:
    """Design §6.1 — tool-layer rule matching, zero LLM."""

    red_texts: list[str] = field(default_factory=list)
    yellow_texts: list[str] = field(default_factory=list)
    red_requests: list[RequestPattern] = field(default_factory=list)
    yellow_requests: list[RequestPattern] = field(default_factory=list)
    red_attributes: list[str] = field(default_factory=list)
    allowlist: list[AllowlistEntry] = field(default_factory=list)
    # set from the environment: in a read-only environment yellow means red
    read_only: bool = False
    read_only_exempt_paths: list[str] = field(
        default_factory=lambda: list(DEFAULT_READ_ONLY_EXEMPT_PATHS))

    def _escalate(self, hit: tuple[str, str] | None) -> tuple[str, str] | None:
        if hit and hit[0] == "yellow" and self.read_only:
            return ("red", f"{hit[1]} (read_only 环境)")
        return hit

    @classmethod
    def load(cls, path: Path | None) -> DangerRules:
        data = _load_yaml(path or DEFAULTS_DIR / "danger_rules.yaml")
        rules = cls()
        red = data.get("red", {}) or {}
        rules.red_texts = red.get("text_patterns", []) or []
        rules.red_attributes = red.get("attributes", []) or []
        rules.red_requests = [
            RequestPattern(methods=p.get("method", []), url=p["url"])
            for p in red.get("request_patterns", []) or []
        ]
        yellow = data.get("yellow", {}) or {}
        rules.yellow_texts = yellow.get("text_patterns", []) or []
        rules.yellow_requests = [
            RequestPattern(methods=p.get("method", []), url=p["url"])
            for p in yellow.get("request_patterns", []) or []
        ]
        rules.allowlist = [
            AllowlistEntry(node=e.get("node"), element=e.get("element"),
                           url=e.get("url"), reason=e.get("reason", ""))
            for e in data.get("allowlist", []) or []
        ]
        rules.read_only_exempt_paths = list(
            data.get("read_only_exempt_paths") or DEFAULT_READ_ONLY_EXEMPT_PATHS)
        return rules

    def match_text(self, text: str) -> tuple[str, str] | None:
        """Return (level, rule) for the first matching text pattern."""
        for pattern in self.red_texts:
            if re.search(pattern, text):
                return ("red", f"red.text_patterns[{pattern}]")
        for pattern in self.yellow_texts:
            if re.search(pattern, text):
                return self._escalate(("yellow", f"yellow.text_patterns[{pattern}]"))
        return None

    def is_read_only_exempt(self, url: str) -> bool:
        path = urlparse(url).path
        return any(re.search(pattern, path) for pattern in self.read_only_exempt_paths)

    def match_request(self, method: str, url: str) -> tuple[str, str] | None:
        if (self.read_only and method.upper() not in SAFE_METHODS
                and not self.is_read_only_exempt(url)):
            # the hard guarantee for read-only environments: no request that can
            # write, whatever the button looked like
            return ("red", f"read_only: 只读环境禁止 {method.upper()} 请求")
        for p in self.red_requests:
            if p.matches(method, url):
                return ("red", f"red.request_patterns[{p.url}]")
        for p in self.yellow_requests:
            if p.matches(method, url):
                return self._escalate(("yellow", f"yellow.request_patterns[{p.url}]"))
        return None

    def is_allowlisted(self, node: str | None = None, element: str | None = None,
                       url: str | None = None) -> AllowlistEntry | None:
        for entry in self.allowlist:
            if entry.node and node and entry.node == node and (not entry.element or entry.element == element):
                return entry
            if entry.url and url and re.search(entry.url, url):
                return entry
        return None

    def classify_element(self, name: str, attributes: dict[str, str] | None = None) -> tuple[str, str]:
        """Classify an element's danger level from accessible name + attributes."""
        attributes = attributes or {}
        for attr_pattern in self.red_attributes:
            for value in attributes.values():
                if re.fullmatch(attr_pattern, value or ""):
                    return ("red", f"red.attributes[{attr_pattern}]")
        hit = self.match_text(name or "")
        if hit:
            return hit
        return ("green", "")


# ------------------------------------------------------------------ invariants


@dataclass
class InvariantConfig:
    """Design §4.1 ② — free assertions, executed on every page/test."""

    entries: dict[str, dict[str, Any]] = field(default_factory=lambda: {
        k: v for k, v in _load_yaml(DEFAULTS_DIR / "invariants.yaml").items()
    })

    @classmethod
    def load(cls, path: Path | None) -> InvariantConfig:
        data = _load_yaml(path or DEFAULTS_DIR / "invariants.yaml")
        return cls(entries=data)

    def enabled(self) -> dict[str, dict[str, Any]]:
        return {k: v for k, v in self.entries.items() if v.get("enabled", True)}

    def severity(self, key: str) -> str:
        return self.entries.get(key, {}).get("severity", "medium")


# ---------------------------------------------------------- suspicious patterns


@dataclass
class SuspiciousPattern:
    id: str
    text_regex: str | None = None
    target_kind: str | None = None
    context: str | None = None  # e.g. "error_region"
    severity: str = "high"
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class PatternConfig:
    patterns: list[SuspiciousPattern] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | None) -> PatternConfig:
        data = _load_yaml(path or DEFAULTS_DIR / "suspicious_patterns.yaml")
        patterns = []
        for item in data or []:
            match = item.get("match", {}) or {}
            patterns.append(SuspiciousPattern(
                id=item["id"],
                text_regex=match.get("text_regex") or match.get("value_regex"),
                target_kind=match.get("target_kind"),
                context=match.get("in"),
                severity=item.get("severity", "high"),
                extra={k: v for k, v in match.items()
                       if k not in ("text_regex", "target_kind", "in")},
            ))
        return cls(patterns=patterns)


# ---------------------------------------------------------------- explore policy


@dataclass
class Budget:
    max_nodes: int = 40
    max_actions: int = 400
    max_depth: int = 6
    max_seconds: float = 600.0
    max_turns_per_node: int = 12

    def ok(self, nodes: int = 0, actions: int = 0, depth: int = 0, seconds: float = 0.0) -> bool:
        return (nodes <= self.max_nodes and actions <= self.max_actions
                and depth <= self.max_depth and seconds <= self.max_seconds)


@dataclass
class ExplorePolicy:
    budget: Budget = field(default_factory=Budget)
    exclude_paths: list[str] = field(default_factory=list)
    keep_query_params: list[str] = field(default_factory=list)
    strip_roles: list[str] = field(default_factory=list)  # a11y roles to strip from skeleton
    priority_weights: dict[str, float] = field(default_factory=lambda: {
        "requirement_hit": 1.0, "form_complexity": 0.6, "state_change": 0.8,
        "depth": 0.3, "similarity": 0.5,
    })

    @classmethod
    def load(cls, path: Path | None) -> ExplorePolicy:
        data = _load_yaml(path or DEFAULTS_DIR / "explore_policy.yaml")
        policy = cls()
        if "budget" in data:
            policy.budget = Budget(**{k: v for k, v in data["budget"].items()
                                      if hasattr(Budget, k)})
        policy.exclude_paths = data.get("exclude_paths", []) or []
        policy.keep_query_params = data.get("keep_query_params", []) or []
        policy.strip_roles = data.get("strip_roles", []) or []
        if "priority_weights" in data:
            policy.priority_weights.update(data["priority_weights"])
        return policy

    def allows_path(self, url_path: str) -> bool:
        return not any(re.search(p, url_path) for p in self.exclude_paths)


# --------------------------------------------------------------------- targets


@dataclass
class RoleTarget:
    role: str
    username: str = ""
    password_env: str = ""
    landing: str = "/"

    def password(self) -> str:
        return os.environ.get(self.password_env, "")


@dataclass
class Target:
    name: str
    base_url: str
    roles: dict[str, RoleTarget] = field(default_factory=dict)
    default_role: str = "customer"
    # read-only environments (e.g. prod): every write-ish action is blocked
    read_only: bool = False

    @classmethod
    def load(cls, path: Path | None) -> Target:
        data = _load_yaml(path or DEFAULTS_DIR / "targets.yaml")
        roles = {}
        for role, spec in (data.get("roles", {}) or {}).items():
            roles[role] = RoleTarget(
                role=role,
                username=spec.get("username", ""),
                password_env=spec.get("password_env", ""),
                landing=spec.get("landing", "/"),
            )
        return cls(
            name=data.get("name", "default"),
            base_url=data.get("base_url", "http://localhost:8000"),
            roles=roles,
            default_role=data.get("default_role", "customer"),
            read_only=bool(data.get("read_only", False)),
        )

    def role(self, name: str) -> RoleTarget | None:
        return self.roles.get(name)


# ------------------------------------------------------------------- model cfg


@dataclass
class ModelConfig:
    """Which reasoner backs the agents: 'heuristic' (deterministic, zero-cost,
    hermetic — used for tests and offline dev) or 'llm' (real model via the
    OpenAI Agents SDK; requires OPENAI_API_KEY)."""

    reasoner: str = "heuristic"
    model_name: str = "gpt-5.5"
    reasoning_effort: str = "high"

    @classmethod
    def load(cls, path: Path | None) -> ModelConfig:
        data = _load_yaml(path or DEFAULTS_DIR / "model.yaml")
        return cls(
            reasoner=data.get("reasoner", os.environ.get("WEBPROBE_REASONER", "heuristic")),
            model_name=data.get("model_name", os.environ.get("WEBPROBE_MODEL", "gpt-5.5")),
            reasoning_effort=data.get("reasoning_effort", "high"),
        )


@dataclass
class WebprobeConfig:
    target: Target
    danger: DangerRules
    invariants: InvariantConfig
    patterns: PatternConfig
    explore_policy: ExplorePolicy
    model: ModelConfig

    @classmethod
    def load(cls, project_dir: Path) -> WebprobeConfig:
        cfg = project_dir / "config"
        target = Target.load(cfg / "targets.yaml")
        danger = DangerRules.load(cfg / "danger_rules.yaml")
        danger.read_only = target.read_only
        return cls(
            target=target,
            danger=danger,
            invariants=InvariantConfig.load(cfg / "invariants.yaml"),
            patterns=PatternConfig.load(cfg / "suspicious_patterns.yaml"),
            explore_policy=ExplorePolicy.load(cfg / "explore_policy.yaml"),
            model=ModelConfig.load(cfg / "model.yaml"),
        )
