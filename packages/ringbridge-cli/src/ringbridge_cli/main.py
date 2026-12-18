"""`ringbridge`: build agents, publish them, attach numbers and place test calls from a terminal.

Every command that talks to the control plane takes `--server` (or RINGBRIDGE_SERVER_URL), and
`--json` for machine-readable output. Errors go to stderr with exit code 1.
"""

from __future__ import annotations

import json
import re
import sys
import time
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from ringbridge_cli import __version__
from ringbridge_cli.client import DEFAULT_SERVER, ApiError, Client, normalize_number
from ringbridge_core import spec

app = typer.Typer(
    name="ringbridge",
    help="Ringbridge: open-source voice agents for phone calls.",
    no_args_is_help=True,
    add_completion=False,
)
agent_app = typer.Typer(help="Agent specs: validate, publish, list.", no_args_is_help=True)
trunks_app = typer.Typer(help="SIP trunks: your phone lines.", no_args_is_help=True)
numbers_app = typer.Typer(
    help="Phone numbers and the agents that answer them.", no_args_is_help=True
)
call_app = typer.Typer(help="Place test calls.", no_args_is_help=True)
calls_app = typer.Typer(help="Call history and transcripts.", no_args_is_help=True)
connectors_app = typer.Typer(
    help="Connectors: the calendars, CRMs and messaging an agent's tools act on.",
    no_args_is_help=True,
)
app.add_typer(agent_app, name="agent")
app.add_typer(trunks_app, name="trunks")
app.add_typer(numbers_app, name="numbers")
app.add_typer(call_app, name="call")
app.add_typer(calls_app, name="calls")
sim_app = typer.Typer(
    help="Simulated callers: run scenario suites against an agent (needs ringbridge-sim).",
    no_args_is_help=True,
)
app.add_typer(connectors_app, name="connectors")
outbox_app = typer.Typer(
    help="Webhooks, CRM updates and messages waiting to go out, or that failed.",
    no_args_is_help=True,
)
app.add_typer(outbox_app, name="outbox")
project_app = typer.Typer(help="This project's settings: how long recordings are kept.")
callbacks_app = typer.Typer(
    help="Callers to call back: handoffs nobody took, with their messages.", no_args_is_help=True
)
app.add_typer(callbacks_app, name="callbacks")
app.add_typer(project_app, name="project")
app.add_typer(sim_app, name="sim")

Server = Annotated[
    str,
    typer.Option("--server", envvar="RINGBRIDGE_SERVER_URL", help="Control plane URL."),
]
Json = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]


def fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(1)


def emit(data: Any, text: str, as_json: bool) -> None:
    typer.echo(json.dumps(data, indent=2, default=str) if as_json else text)


def connect(server: str) -> Client:
    """The API client; tests replace this to talk to an in-process server."""
    return Client(server)


def version_callback(value: bool) -> None:
    if value:
        typer.echo(f"ringbridge {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: Annotated[
        bool,
        typer.Option("--version", callback=version_callback, is_eager=True, help="Show version."),
    ] = False,
) -> None:
    """Ringbridge: open-source voice agents for phone calls."""


# ------------------------------------------------------------------ init


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:63].strip("-")
    return slug or "my-agent"


@app.command()
def init(
    directory: Annotated[Path, typer.Argument(help="Folder to create.")] = Path("my-agent"),
    name: Annotated[str | None, typer.Option(help="Agent name (default: the folder's).")] = None,
    business: Annotated[str, typer.Option(help="Business name for the greeting.")] = "the clinic",
) -> None:
    """Create an agent folder with a starter agent.yaml that runs on the free local models."""
    target = directory / "agent.yaml"
    if target.exists():
        fail(f"{target} already exists; not overwriting it")
    agent_name = _slug(name or directory.resolve().name)
    template = files("ringbridge_cli").joinpath("templates/agent.yaml").read_text(encoding="utf-8")
    directory.mkdir(parents=True, exist_ok=True)
    target.write_text(template.format(name=agent_name, business=business), encoding="utf-8")
    typer.echo(f"Created {target} (agent '{agent_name}'). Next:")
    typer.echo(f"  ringbridge agent validate {target}")
    typer.echo(f"  ringbridge agent publish {target}")


# ------------------------------------------------------------------ agent


@agent_app.command()
def validate(
    files_: Annotated[list[Path], typer.Argument(metavar="FILES", help="AgentSpec files.")],
    strict: Annotated[bool, typer.Option(help="Treat warnings as errors.")] = False,
    as_json: Json = False,
) -> None:
    """Check agent spec files. Errors fail; warnings fail only with --strict."""
    reports = [spec.load_file(f) for f in files_]
    failed = [r for r in reports if r.errors or (strict and r.warnings)]
    if as_json:
        out = [
            {
                "file": r.source,
                "ok": r not in failed,
                "issues": [
                    {
                        "severity": i.severity,
                        "path": i.dotted,
                        "line": i.line,
                        "message": i.message,
                    }
                    for i in r.issues
                ],
            }
            for r in reports
        ]
        emit(out, "", True)
    else:
        for r in reports:
            if r.issues:
                typer.echo(r.format())
            counts = f"{len(r.errors)} error(s), {len(r.warnings)} warning(s)"
            typer.echo(f"{'FAIL' if r in failed else 'ok'}  {r.source}  ({counts})")
    if failed:
        raise typer.Exit(1)


@agent_app.command()
def schema() -> None:
    """Print the AgentSpec JSON Schema."""
    sys.stdout.write(spec.json_schema_text())


@agent_app.command()
def publish(
    file: Annotated[Path, typer.Argument(help="The agent's YAML file.")],
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """Validate a spec and publish it as the agent's next version (creating the agent if new)."""
    report = spec.load_file(file)
    if report.spec is None or not report.ok:
        fail(f"{file} has errors; nothing published:\n{report.format()}")
    name = report.spec.metadata.name
    with connect(server) as c:
        try:
            agent = c.agent_by_name(name) or c.request(
                "POST",
                "/v1/agents",
                json={"name": name, "description": report.spec.metadata.description},
            )
            version = c.request(
                "POST",
                f"/v1/agents/{agent['id']}/versions",
                content=file.read_bytes(),
                headers={"content-type": "application/yaml"},
            )
        except ApiError as e:
            fail(str(e))
    unchanged = version["version"] == agent.get("latest_version")
    text = f"{'unchanged, still' if unchanged else 'published'} {name} v{version['version']}"
    for w in version.get("warnings", []):
        text += f"\n  warning: {w['path']}: {w['message']}"
    emit(version | {"agent": name, "unchanged": unchanged}, text, as_json)


@agent_app.command("list")
def list_agents(server: Server = DEFAULT_SERVER, as_json: Json = False) -> None:
    """Agents and their latest published version."""
    with connect(server) as c:
        try:
            agents = c.request("GET", "/v1/agents", params={"limit": 200})
        except ApiError as e:
            fail(str(e))
    lines = [f"{a['name']:40} v{a['latest_version'] or '-'}" for a in agents]
    emit(agents, "\n".join(lines) or "no agents yet", as_json)


# ------------------------------------------------------------------ trunks


@trunks_app.command("add")
def add_trunk(
    name: Annotated[str, typer.Argument(help="A name for the trunk, e.g. main or twilio.")],
    direction: Annotated[str, typer.Option(help="inbound, outbound or both.")] = "both",
    allow: Annotated[
        list[str] | None,
        typer.Option(help="IP or CIDR allowed to send calls (repeatable)."),
    ] = None,
    address: Annotated[
        str | None, typer.Option(help="Where outbound calls go: the SIP host[:port].")
    ] = None,
    username: Annotated[str | None, typer.Option(help="SIP digest auth username.")] = None,
    password: Annotated[str | None, typer.Option(help="SIP digest auth password.")] = None,
    provider: Annotated[str | None, typer.Option(help="e.g. twilio, telnyx, plivo.")] = None,
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """Register a SIP trunk; it is set up in LiveKit straight away."""
    body: dict[str, Any] = {"name": name, "direction": direction, "allowed_addresses": allow or []}
    for key, value in (
        ("sip_address", address),
        ("auth_username", username),
        ("auth_password", password),
        ("provider", provider),
    ):
        if value:
            body[key] = value
    with connect(server) as c:
        try:
            trunk = c.request("POST", "/v1/sip-trunks", json=body)
        except ApiError as e:
            fail(str(e))
    text = f"added trunk {trunk['name']} ({trunk['direction']}, LiveKit: {trunk['sync_status']})"
    for w in trunk.get("warnings", []):
        text += f"\n  warning: {w}"
    emit(trunk, text, as_json)


@trunks_app.command("list")
def list_trunks(server: Server = DEFAULT_SERVER, as_json: Json = False) -> None:
    """SIP trunks, their numbers and their LiveKit sync state."""
    with connect(server) as c:
        try:
            trunks = c.request("GET", "/v1/sip-trunks")
        except ApiError as e:
            fail(str(e))
    lines = [
        f"{t['name']:20} {t['direction']:9} {t['sync_status']:15} {', '.join(t['numbers']) or '-'}"
        for t in trunks
    ]
    emit(
        trunks,
        "\n".join(lines) or "no trunks yet: ringbridge trunks add main --allow <IP>",
        as_json,
    )


# ------------------------------------------------------------------ numbers


@numbers_app.command("attach")
def attach(
    number: Annotated[str, typer.Argument(help="The phone number, e.g. +914842000123.")],
    target: Annotated[str, typer.Argument(help="agent, or agent@version to pin that version.")],
    trunk: Annotated[
        str | None, typer.Option(help="Trunk the number is on (default: the only one).")
    ] = None,
    label: Annotated[str | None, typer.Option(help="A note, e.g. front desk.")] = None,
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """Make an agent answer a number. Adds the number if it isn't registered yet."""
    agent_name, _, pin = target.partition("@")
    if pin and not pin.isdigit():
        fail(f"'{target}': the version after @ must be a number, e.g. {agent_name}@3")
    with connect(server) as c:
        try:
            agent = c.agent_by_name(agent_name)
            if agent is None:
                fail(f"no agent named '{agent_name}'; publish it first: ringbridge agent publish")
            binding: dict[str, Any] = {
                "agent_id": agent["id"],
                "pinned_version": int(pin) if pin else None,
            }
            if label:
                binding["label"] = label
            existing = c.number(number)
            if existing is not None:
                result = c.request("PATCH", f"/v1/phone-numbers/{existing['id']}", json=binding)
            else:
                body = {"e164": normalize_number(number), "sip_trunk_id": _pick_trunk(c, trunk)}
                result = c.request("POST", "/v1/phone-numbers", json=body | binding)
        except ApiError as e:
            fail(str(e))
    route = result["route"]
    how = "pinned to" if route["pinned"] else "latest:"
    text = f"{result['e164']} -> {route['agent_name']} ({how} v{route['version']})"
    if route["reject"]:
        text += f"\n  warning: calls are rejected right now: {route['reject']}"
    emit(result, text, as_json)


def _pick_trunk(c: Client, name: str | None) -> str:
    if name:
        trunk = c.trunk_by_name(name)
        if trunk is None:
            fail(f"no trunk named '{name}' (see: ringbridge trunks list)")
        return str(trunk["id"])
    trunks = [t for t in c.request("GET", "/v1/sip-trunks") if t["direction"] != "outbound"]
    if len(trunks) != 1:
        options = ", ".join(t["name"] for t in trunks) or "none yet: ringbridge trunks add"
        fail(f"say which trunk the number is on with --trunk (inbound trunks: {options})")
    return str(trunks[0]["id"])


@numbers_app.command("list")
def list_numbers(server: Server = DEFAULT_SERVER, as_json: Json = False) -> None:
    """Numbers and the agent version each one answers with right now."""
    with connect(server) as c:
        try:
            numbers = c.request("GET", "/v1/phone-numbers")
        except ApiError as e:
            fail(str(e))
    lines = []
    for n in numbers:
        r = n["route"]
        pinned = " (pinned)" if r["pinned"] else ""
        answers = r["reject"] or f"{r['agent_name']} v{r['version']}{pinned}"
        lines.append(f"{n['e164']:16} {answers}")
    emit(numbers, "\n".join(lines) or "no numbers yet: ringbridge numbers attach", as_json)


# ------------------------------------------------------------------ calls


@call_app.command("test")
def place_test_call(
    destination: Annotated[str, typer.Argument(help="Who to call: a phone number or SIP user.")],
    as_number: Annotated[
        str, typer.Option("--as", help="Call as this Ringbridge number; its agent talks.")
    ],
    wait: Annotated[bool, typer.Option(help="Wait for the end, then print the transcript.")] = True,
    timeout_s: Annotated[int, typer.Option("--timeout", help="Seconds to wait.")] = 600,
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """Place an outbound test call: the agent on --as calls DESTINATION through its trunk."""
    with connect(server) as c:
        try:
            call = c.request(
                "POST",
                "/v1/calls/test",
                json={"to": destination, "from_number": normalize_number(as_number)},
            )
            if not as_json:
                typer.echo(f"calling {destination} as {call['from_number']} (call {call['id']})")
            transcript = ""
            if wait:
                call = _wait_for_end(c, call["id"], timeout_s)
                transcript = c.request(
                    "GET", f"/v1/calls/{call['id']}/transcript", params={"format": "text"}
                )
        except ApiError as e:
            fail(str(e))
    text = f"{call['status']} ({call['end_reason'] or 'in progress'})"
    if transcript:
        text += "\n" + transcript.rstrip()
    emit(call, text, as_json)


def _wait_for_end(c: Client, call_id: str, timeout_s: int, poll_s: float = 2) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while True:
        call: dict[str, Any] = c.request("GET", f"/v1/calls/{call_id}")
        if call["ended_at"] or time.monotonic() > deadline:
            return call
        time.sleep(poll_s)


@calls_app.command("list")
def list_calls(
    limit: Annotated[int, typer.Option(help="How many, newest first.")] = 20,
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """Recent calls."""
    with connect(server) as c:
        try:
            calls = c.request("GET", "/v1/calls", params={"limit": limit})
        except ApiError as e:
            fail(str(e))
    lines = [
        f"{x['id'][:8]}  {x['created_at'][:19]}  {x['direction']:8} {x['status']:11} "
        f"{x['from_number'] or '-'} -> {x['to_number'] or '-'}"
        for x in calls
    ]
    emit(calls, "\n".join(lines) or "no calls yet", as_json)


@outbox_app.command("list")
def list_outbox(
    dead: Annotated[bool, typer.Option("--dead", help="Only rows that gave up.")] = False,
    limit: Annotated[int, typer.Option(help="How many, newest first.")] = 50,
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """What the server still has to send, has sent, or gave up on."""
    params: dict[str, Any] = {"limit": limit} | ({"status": "dead"} if dead else {})
    with connect(server) as c:
        try:
            rows = c.request("GET", "/v1/outbox", params=params)
        except ApiError as e:
            fail(str(e))
    lines = [
        f"{x['id'][:8]}  {x['created_at'][:19]}  {x['status']:9} {x['event_type']:22} "
        f"{x['attempts']} attempt(s)" + (f"  {x['last_error']}" if x["last_error"] else "")
        for x in rows
    ]
    emit(rows, "\n".join(lines) or ("nothing dead" if dead else "the outbox is empty"), as_json)


@outbox_app.command("replay")
def replay_outbox(
    ids: Annotated[
        list[str] | None,
        typer.Argument(help="Dead rows to send again (ids from outbox list); none: all of them."),
    ] = None,
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """Send dead rows again. They keep their idempotency keys, so nothing is done twice."""
    with connect(server) as c:
        try:
            body: dict[str, Any] = {}
            if ids:
                dead = c.request("GET", "/v1/outbox", params={"status": "dead", "limit": 500})
                body["ids"] = [_full_id(i, dead) for i in ids]
            result = c.request("POST", "/v1/outbox/replay", json=body)
        except ApiError as e:
            fail(str(e))
    emit(result, f"requeued {result['requeued']} row(s)", as_json)


def _full_id(short: str, rows: list[dict[str, Any]]) -> str:
    matches = [r["id"] for r in rows if r["id"].startswith(short)]
    if len(matches) != 1:
        found = "no dead row" if not matches else f"{len(matches)} dead rows"
        fail(f"{found} with an id starting '{short}' (see: ringbridge outbox list --dead)")
    return str(matches[0])


def _call_id(c: Any, call_id: str) -> str:
    """A full call id from its start, as `calls list` shows it."""
    if len(call_id) >= 36:
        return call_id
    recent = c.request("GET", "/v1/calls", params={"limit": 200})
    matches = [x for x in recent if x["id"].startswith(call_id)]
    if len(matches) != 1:
        fail(f"'{call_id}' matches {len(matches)} recent calls; give more of the id")
    return str(matches[0]["id"])


@callbacks_app.command("list")
def list_callbacks(
    show_all: Annotated[bool, typer.Option("--all", help="Done ones too.")] = False,
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """Open callbacks, newest first."""
    params = {"status": "all" if show_all else "open"}
    with connect(server) as c:
        try:
            rows = c.request("GET", "/v1/callbacks", params=params)
        except ApiError as e:
            fail(str(e))
    if not rows:
        emit(rows, "no callbacks" if show_all else "no open callbacks", as_json)
        return
    lines = []
    for r in rows:
        who = f"{r['name']} " if r["name"] else ""
        what = r["message"] or "(no message)"
        done = "  [done]" if r["status"] == "done" else ""
        lines.append(
            f"{r['call_id'][:8]}  {r['created_at'][:16]}  {who}{r['callback_number'] or '-'}  "
            f"{r['reason']}: {what}{done}"
        )
    emit(rows, "\n".join(lines), as_json)


@callbacks_app.command("done")
def callback_done(
    call_id: Annotated[str, typer.Argument(help="Call id, or its start as callbacks list shows")],
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """Mark a callback done: someone called back."""
    with connect(server) as c:
        try:
            if len(call_id) < 36:
                rows = c.request("GET", "/v1/callbacks", params={"status": "all", "limit": 500})
                matches = [r["call_id"] for r in rows if r["call_id"].startswith(call_id)]
                if len(matches) != 1:
                    fail(f"'{call_id}' matches {len(matches)} callbacks; give more of the id")
                call_id = matches[0]
            row = c.request("POST", f"/v1/callbacks/{call_id}/done")
        except ApiError as e:
            fail(str(e))
    emit(row, f"callback {row['call_id'][:8]} done", as_json)


@calls_app.command("recording")
def call_recording(
    call_id: Annotated[str, typer.Argument(help="Call id, or its start as shown by calls list.")],
    delete: Annotated[
        bool, typer.Option("--delete", help="Delete the recording now, before retention ends.")
    ] = False,
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """A call's recording and a download link that expires; or delete it."""
    with connect(server) as c:
        try:
            call_id = _call_id(c, call_id)
            if delete:
                c.request("DELETE", f"/v1/calls/{call_id}/recording")
            rec = c.request("GET", f"/v1/calls/{call_id}/recording")
        except ApiError as e:
            fail(str(e))
    lines = [f"recording {rec['status']}"]
    if rec.get("error"):
        lines[0] += f": {rec['error']}"
    if rec.get("duration_ms"):
        lines.append(f"duration {rec['duration_ms'] / 1000:.0f} s, {rec['size_bytes'] or 0} bytes")
    if rec.get("delete_after"):
        lines.append(f"kept until {rec['delete_after']}")
    if rec.get("url"):
        lines.append(f"download (until {rec['url_expires_at']}):\n{rec['url']}")
    emit(rec, "\n".join(lines), as_json)


@project_app.command("show")
def show_project(server: Server = DEFAULT_SERVER, as_json: Json = False) -> None:
    """The project's settings."""
    with connect(server) as c:
        try:
            project = c.request("GET", "/v1/project")
        except ApiError as e:
            fail(str(e))
    default = " (the deployment default)" if project["recording_retention_is_default"] else ""
    text = f"{project['slug']}: recordings kept {_days(project)}{default}"
    emit(project, text, as_json)


def _days(project: dict[str, Any]) -> str:
    days = int(project["recording_retention_days"])
    return f"{days} day" if days == 1 else f"{days} days"


@project_app.command("retention")
def set_retention(
    days: Annotated[str, typer.Argument(help="Days to keep recordings, or 'default'.")],
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """Set how long recordings are kept. Shortening it deletes older ones at the next sweep."""
    if days != "default" and not days.isdigit():
        fail("give a number of days, or 'default'")
    value = None if days == "default" else int(days)
    with connect(server) as c:
        try:
            project = c.request("PATCH", "/v1/project", json={"recording_retention_days": value})
        except ApiError as e:
            fail(str(e))
    emit(project, f"recordings kept {_days(project)}", as_json)


@calls_app.command("show")
def show_call(
    call_id: Annotated[str, typer.Argument(help="Call id, or its start as shown by calls list.")],
    server: Server = DEFAULT_SERVER,
    as_json: Json = False,
) -> None:
    """A call's details and transcript."""
    with connect(server) as c:
        try:
            call_id = _call_id(c, call_id)
            call = c.request("GET", f"/v1/calls/{call_id}")
            transcript = c.request("GET", f"/v1/calls/{call_id}/transcript")
            try:
                analysis = c.request("GET", f"/v1/calls/{call_id}/analysis")
            except ApiError:
                analysis = None  # not ended yet, or ended before post-call existed
        except ApiError as e:
            fail(str(e))
    lines = [f"{call['direction']} {call['status']} ({call['end_reason'] or 'in progress'})"]
    if call.get("trace_id"):
        lines.append(
            f"trace {call['trace_id']} (dev stack: http://localhost:16688/trace/{call['trace_id']})"
        )
    for line in transcript["lines"]:
        secs = (line["offset_ms"] or 0) // 1000
        lines.append(
            f"[{secs // 60:02d}:{secs % 60:02d}] {line['speaker'].capitalize()}: {line['text']}"
        )
    lines += _analysis_lines(analysis)
    emit(
        call | {"transcript": transcript["lines"], "analysis": analysis}, "\n".join(lines), as_json
    )


def _follow_up_lines(follow_ups: list[dict[str, Any]]) -> list[str]:
    lines = []
    for f in follow_ups:
        if f["status"] == "not_matched":
            continue
        what = f"{f.get('template', f.get('action', ''))}"
        if f["status"] == "queued":
            delivery = f.get("delivery") or {}
            state = delivery.get("status", "queued")
            if delivery.get("last_error"):
                state += f": {delivery['last_error']}"
            lines.append(f"  {what} by {f['channel']} to {f['to']}: {state}")
        else:
            lines.append(f"  {what}: {f['status']} ({f.get('reason', '')})")
    return ["follow-ups:", *lines] if lines else []


def _analysis_lines(analysis: dict[str, Any] | None) -> list[str]:
    if analysis is None:
        return []
    status = analysis["status"]
    if status == "done":
        lines = ["outcome:", *(f"  {k}: {v}" for k, v in (analysis["outcome"] or {}).items())]
        return lines + _follow_up_lines(analysis.get("follow_ups") or [])
    if status == "failed":
        why = analysis["problems"] or [analysis["last_error"] or "unknown"]
        return ["outcome: failed, not guessed", *(f"  {p}" for p in why)]
    if status == "skipped":
        return [f"outcome: skipped ({analysis['last_error']})"]
    return ["outcome: not read yet"]


# ------------------------------------------------------------------ connectors


@connectors_app.command("list")
def list_connectors(as_json: Json = False) -> None:
    """Connectors installed here (built-in and third-party), and what each can back."""
    from ringbridge_core.connectors import Registry

    try:
        registry = Registry.discover()
    except Exception as e:  # a broken third-party package must not hide the rest
        fail(f"could not load connectors: {e}")
    found = [{"id": f.id, "kinds": sorted(f.kinds), "description": f.description} for f in registry]
    lines = [f"{c['id']:20} {', '.join(c['kinds']):25} {c['description']}" for c in found]
    emit(found, "\n".join(lines) or "no connectors installed", as_json)


# ------------------------------------------------------------------ sim


@sim_app.command("run")
def sim_run(
    agent_file: Annotated[Path, typer.Argument(metavar="AGENT", help="The AgentSpec to test.")],
    scenarios: Annotated[
        Path, typer.Argument(metavar="SCENARIOS", help="A scenario file, or a directory of them.")
    ],
    caller_model: Annotated[
        str, typer.Option(help="Chat model that plays the caller.")
    ] = "qwen3:4b-instruct",
    caller_url: Annotated[
        str | None,
        typer.Option(help="OpenAI-compatible API for the caller. Default: the local Ollama."),
    ] = None,
    caller_api_key_env: Annotated[
        str | None, typer.Option(help="Environment variable holding the caller API's key.")
    ] = None,
    seeds: Annotated[
        int | None, typer.Option(help="Runs per scenario, overriding each scenario's own.")
    ] = None,
    only: Annotated[
        list[str] | None, typer.Option(help="Run only this scenario (repeatable).")
    ] = None,
    min_pass_rate: Annotated[
        float | None, typer.Option(help="Overrides each scenario's pass_rate (0-1).")
    ] = None,
    concurrency: Annotated[int, typer.Option(help="Simulated calls at once.")] = 1,
    turn_timeout: Annotated[float, typer.Option(help="Seconds allowed per model reply.")] = 240,
    out: Annotated[
        Path | None, typer.Option(help="Write full results, with transcripts, as JSON.")
    ] = None,
    markdown: Annotated[Path | None, typer.Option(help="Also write the report here.")] = None,
    log: Annotated[
        Path | None,
        typer.Option(help="Append each run as a JSON line as it finishes; kept if the suite dies."),
    ] = None,
    judge: Annotated[bool, typer.Option(help="Also judge each call on the rubric.")] = False,
    judge_model: Annotated[str, typer.Option(help="Chat model that judges.")] = (
        "qwen3:4b-instruct"
    ),
    judge_url: Annotated[
        str | None, typer.Option(help="OpenAI-compatible API for the judge. Default: Ollama.")
    ] = None,
    judge_api_key_env: Annotated[
        str | None, typer.Option(help="Environment variable holding the judge API's key.")
    ] = None,
    judge_version: Annotated[str, typer.Option(help="Judge prompts version.")] = "v1",
    judge_min_rate: Annotated[
        float, typer.Option(help="Each criterion's pass rate over all runs must reach this.")
    ] = 0.9,
    max_tokens: Annotated[
        int | None, typer.Option(help="Cost cap: no run starts once this many tokens are spent.")
    ] = None,
) -> None:
    """Run scenarios in text mode: an LLM plays each caller against the agent's graph and
    connectors. Exits 1 if a scenario misses its pass rate (docs/simulation.md)."""
    try:
        from ringbridge_sim import run as sim
    except ImportError:
        fail("`ringbridge sim` needs the simulator: pip install 'ringbridge-cli[sim]'")
    code = sim.main(
        sim.Options(
            agent=agent_file,
            scenarios=scenarios,
            caller_model=caller_model,
            caller_url=caller_url,
            caller_api_key_env=caller_api_key_env,
            seeds=seeds,
            only=only or [],
            min_pass_rate=min_pass_rate,
            concurrency=concurrency,
            turn_timeout_s=turn_timeout,
            out=out,
            markdown=markdown,
            log=log,
            judge=judge,
            judge_model=judge_model,
            judge_url=judge_url,
            judge_api_key_env=judge_api_key_env,
            judge_version=judge_version,
            judge_min_rate=judge_min_rate,
            max_tokens=max_tokens,
        )
    )
    if code:
        raise typer.Exit(code)


def main() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
