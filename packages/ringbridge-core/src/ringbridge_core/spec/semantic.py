"""Cross-field checks that need the whole AgentSpec: graph integrity, tool scoping, compliance."""

from __future__ import annotations

import re
from collections import deque
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ringbridge_core.spec import expressions
from ringbridge_core.spec.issues import Issue, Path
from ringbridge_core.spec.models import AgentSpec, TemplateText
from ringbridge_core.spec.templates import TEMPLATE_VARIABLES, placeholders
from ringbridge_core.spec.tools import BUILTIN_TOOLS, SIDE_EFFECT_TOOLS, TOOL_CONNECTOR

# A greeting that says the call is recorded: English, Hindi and Malayalam spellings.
_SAYS_RECORDED = re.compile(r"record|रिकॉर्ड|रेकॉर्ड|റെക്കോർഡ്|റിക്കോർഡ്", re.IGNORECASE)
# Names a follow-up `when` expression may use besides the agent's own outcome fields.
FOLLOW_UP_VARIABLES = frozenset({"attempt", "direction", "duration_s"})
_KNOWN_TOOLS = ", ".join(sorted(BUILTIN_TOOLS))


def check(agent: AgentSpec) -> list[Issue]:
    issues: list[Issue] = []
    body = agent.spec
    graph = body.graph
    root: Path = ("spec",)

    def err(path: Path, msg: str) -> None:
        issues.append(Issue("error", path, msg))

    def warn(path: Path, msg: str) -> None:
        issues.append(Issue("warning", path, msg))

    # ---- disclosures (ADR-0013)
    d = body.disclosures
    if d.unsafe_disable_disclosure:
        warn(
            (*root, "disclosures", "unsafe_disable_disclosure"),
            "disclosure check is disabled; you are responsible for AI and recording disclosure",
        )
    elif not d.greeting.strip():
        err(
            (*root, "disclosures", "greeting"),
            "a disclosure greeting is required (say it is an AI assistant and whether the call is "
            "recorded); set unsafe_disable_disclosure: true to opt out",
        )
    elif body.recording.enabled and not _SAYS_RECORDED.search(d.greeting):
        err(
            (*root, "disclosures", "greeting"),
            "recording is on, so the greeting must tell the caller the call is recorded",
        )

    # ---- language (ADR-0014)
    lang = body.language
    locales = {lang.default, *lang.allowed}
    if lang.default in lang.allowed:
        warn((*root, "language", "allowed"), f"{lang.default!r} is the default; no need to list it")
    if lang.detect and not lang.allowed:
        warn((*root, "language", "detect"), "detect is on but no other locales are allowed")
    for loc in body.voice.overrides:
        if loc not in locales:
            err(
                (*root, "voice", "overrides", loc),
                f"override for {loc!r}, which is not the default or an allowed locale",
            )

    # ---- business
    try:
        ZoneInfo(body.business.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        err(
            (*root, "business", "timezone"),
            f"unknown time zone {body.business.timezone!r}; use an IANA name like Asia/Kolkata",
        )

    # ---- graph integrity
    gpath: Path = (*root, "graph")
    if graph.start not in graph.nodes:
        err((*gpath, "start"), f"start node {graph.start!r} is not defined in nodes")

    for nid, node in graph.nodes.items():
        npath: Path = (*gpath, "nodes", nid)
        for i, t in enumerate(node.transitions):
            if t.to not in graph.nodes:
                err((*npath, "transitions", i, "to"), f"transition to unknown node {t.to!r}")
            elif t.to == nid:
                warn((*npath, "transitions", i, "to"), "transition points back to the same node")

        seen: set[str] = set()
        for i, tool in enumerate(node.tools):
            if tool not in BUILTIN_TOOLS:
                err(
                    (*npath, "tools", i),
                    f"unknown tool {tool!r}; built-in tools are: {_KNOWN_TOOLS}",
                )
            if tool in seen:
                warn((*npath, "tools", i), f"tool {tool!r} is listed twice")
            seen.add(tool)

        guarded = {g.confirm_before for g in node.guardrails}
        for i, g in enumerate(node.guardrails):
            if g.confirm_before not in node.tools:
                err(
                    (*npath, "guardrails", i, "confirm_before"),
                    f"confirm_before {g.confirm_before!r} is not in this node's tools",
                )
        for i, tool in enumerate(node.tools):
            if tool in SIDE_EFFECT_TOOLS and tool not in guarded:
                warn(
                    (*npath, "tools", i),
                    f"{tool!r} has side effects; add a guardrail `confirm_before: {tool}`",
                )
            kind = TOOL_CONNECTOR.get(tool)
            if kind and getattr(body.connectors, kind) is None:
                warn(
                    (*npath, "tools", i),
                    f"{tool!r} needs a {kind} connector (spec.connectors.{kind}); without one the "
                    "agent tells callers it can't do this yet",
                )

        if node.action == "transfer" and "call.transfer" in node.tools:
            warn((*npath, "tools"), "action: transfer already transfers; drop call.transfer")

    if graph.start in graph.nodes:
        reachable = _reachable(agent)
        for nid in graph.nodes:
            if nid not in reachable:
                warn((*gpath, "nodes", nid), f"node {nid!r} cannot be reached from {graph.start!r}")
        if not any(
            "call.end" in graph.nodes[n].tools or graph.nodes[n].action == "transfer"
            for n in reachable
        ):
            warn(gpath, "no reachable node can end the call (call.end) or transfer it")

    # ---- templates
    fields = set(body.post_call.extract)
    variables = fields | TEMPLATE_VARIABLES
    for name, by_locale in body.templates.items():
        for loc, by_channel in by_locale.items():
            tpath: Path = (*root, "templates", name, loc)
            if loc not in locales:
                warn(tpath, f"{loc!r} is not the default or an allowed locale; it is never used")
            for channel, text in by_channel.items():
                tt = text if isinstance(text, TemplateText) else TemplateText(body=text)
                cpath: Path = (*tpath, channel)
                if channel == "email" and tt.subject is None:
                    err(cpath, "an email template needs a subject")
                if channel != "email" and tt.subject is not None:
                    err((*cpath, "subject"), "only email templates have a subject")
                for part, value in (("subject", tt.subject), ("body", tt.body)):
                    if value is None:
                        continue
                    try:
                        used = placeholders(value)
                    except ValueError as e:
                        err((*cpath, part), str(e))
                        continue
                    for var in used:
                        if var not in variables:
                            known = ", ".join(sorted(variables))
                            err((*cpath, part), f"unknown variable {{{var}}}; known: {known}")

    # ---- post-call
    for i, fu in enumerate(body.post_call.follow_ups):
        fpath: Path = (*root, "post_call", "follow_ups", i)
        try:
            names = expressions.names(fu.when)
        except expressions.ExpressionError as e:
            err((*fpath, "when"), str(e))
            names = []
        for name in names:
            if name not in fields and name not in FOLLOW_UP_VARIABLES:
                known = ", ".join(sorted(fields | FOLLOW_UP_VARIABLES)) or "none"
                err((*fpath, "when"), f"unknown name {name!r} in condition; known: {known}")
        if fu.send is None:
            continue
        if fu.send.fallback == fu.send.channel:
            err((*fpath, "send", "fallback"), "fallback channel is the same as the channel")
        template = body.templates.get(fu.send.template)
        if template is None:
            known = ", ".join(sorted(body.templates)) or "none"
            err((*fpath, "send", "template"), f"no template {fu.send.template!r}; known: {known}")
        else:
            channels = [c for c in (fu.send.channel, fu.send.fallback) if c is not None]
            default = template.get(lang.default, {})
            if not any(c in default for c in channels):
                err(
                    (*fpath, "send", "template"),
                    f"template {fu.send.template!r} has no {' or '.join(channels)} text for the "
                    f"default locale {lang.default!r}",
                )
        if body.connectors.messaging is None:
            warn(
                (*fpath, "send"),
                "sending needs a messaging connector (spec.connectors.messaging); without one "
                "this follow-up is skipped",
            )

    return issues


def _reachable(agent: AgentSpec) -> set[str]:
    nodes = agent.spec.graph.nodes
    seen = {agent.spec.graph.start}
    queue = deque(seen)
    while queue:
        for t in nodes[queue.popleft()].transitions:
            if t.to in nodes and t.to not in seen:
                seen.add(t.to)
                queue.append(t.to)
    return seen
