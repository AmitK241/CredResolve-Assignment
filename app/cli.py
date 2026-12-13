"""Command line interface.

    python -m app.cli chat --mode live [--message TEXT] [--request-id N] [--user-id N] [--record F]
    python -m app.cli chat [--mode replay] --fixture F          # replays a recorded scenario
    python -m app.cli scenario NAME [--mode replay|live] [--fixture F] [--record F]
    python -m app.cli audit --request-id N [--full] [--db URL]
    python -m app.cli verify-models
    python -m app.cli list-models

--mode replay (the default) plays back recorded Groq responses from a fixture: no network, no key.
--mode live calls Groq with GROQ_API_KEY. It refuses to run under pytest.
"""

import argparse
import json
import sys
from pathlib import Path

from app.config import PROJECT_ROOT, get_settings
from app.db import audit
from app.db.demo import ensure_demo_users
from app.db.models import Request, User
from app.db.session import configure

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
RUNS = PROJECT_ROOT / "runs"


def _fixture_path(args, name: str | None = None) -> Path:
    if args.fixture:
        return Path(args.fixture)
    if name:
        return FIXTURES / f"{name}.json"
    raise SystemExit("--mode replay needs --fixture PATH (recorded with --mode live --record PATH)")


def _provider(args, name: str | None = None):
    from app.llm.provider import get_provider
    from app.llm.replay import RecordingProvider

    if getattr(args, "mode", "live") == "replay":
        return get_provider(mode="replay", fixture=_fixture_path(args, name))
    if getattr(args, "mode", "live") == "resume":
        from app.llm.replay import ResumeProvider

        return ResumeProvider(_fixture_path(args, name), get_provider(mode="live"))
    provider = get_provider(mode="live")
    return RecordingProvider(provider) if getattr(args, "record", None) else provider


def _save_recording(provider, args, **meta) -> None:
    if getattr(args, "record", None) and hasattr(provider, "save"):
        settings = get_settings()
        provider.save(Path(args.record), models={"classifier": settings.model_classifier,
                                                 "reasoner": settings.model_reasoner}, **meta)
        print(f"[recorded {len(provider.calls)} calls to {args.record}]")


def _fresh_db(name: str) -> str:
    RUNS.mkdir(exist_ok=True)
    db_file = RUNS / f"{name}.db"
    if db_file.exists():
        db_file.unlink()
    return f"sqlite:///{db_file.as_posix()}"


def cmd_scenario(args) -> int:
    from app.scenarios import run_scenario

    from app.llm.replay import settings_for_replay

    provider = _provider(args, args.name)
    settings = settings_for_replay(provider.fixture) if args.mode == "replay" else get_settings()
    url = args.db or _fresh_db(f"{args.name}-{args.mode}")
    session = configure(url)()
    run = run_scenario(args.name, session, provider, settings=settings, echo=print)
    print(f"\n[scenario {args.name} done: request #{run.request_id}, db {url}]")
    _save_recording(provider, args, scenario=args.name)
    if getattr(provider, "mismatches", None):
        print(f"[note: {len(provider.mismatches)} request(s) differ from the recording; re-record if prompts changed]")
    return 0


def cmd_init_demo(args) -> int:
    session = configure(args.db)()
    users = ensure_demo_users(session)
    for role, user in users.items():
        print(f"X-User-Id {user.id}: {user.name} ({role})")
    return 0


def cmd_chat(args) -> int:
    if args.mode == "replay":
        data = json.loads(_fixture_path(args).read_text(encoding="utf-8"))
        if "scenario" not in data:
            raise SystemExit("this fixture has no scenario; replay chat needs a scenario fixture")
        args.name = data["scenario"]
        return cmd_scenario(args)

    from app.agent.loop import AgentLoop

    session = configure(args.db)()
    users = ensure_demo_users(session)
    user = session.get(User, args.user_id) if args.user_id else users["requester"]
    provider = _provider(args)
    loop = AgentLoop(session, provider)
    request = session.get(Request, args.request_id) if args.request_id else None

    def send(text: str) -> None:
        nonlocal request
        if request is None:
            request = Request(requester_id=user.id, raw_text=text)
            session.add(request)
            session.flush()
            audit.record(session, entity_type="request", entity_id=request.id, actor=f"user:{user.id}",
                         action="request_created", payload={"raw_text": text})
            session.commit()
            print(f"[request #{request.id} created]")
        result = loop.handle_user_message(request, text, author=f"user:{user.id}", principal_role=user.role)
        for o in result.outbound:
            if o["type"] == "question" and o["audience"] != "requester":
                print(f"[question routed to {o['audience']}] {o['text']}")
        print(f"agent> {result.message}")
        print(f"[stop={result.stop_reason} steps={result.steps} tokens_used={result.tokens_used} "
              f"state={request.status} classification={request.classification}]")

    if args.message:
        send(args.message)
    else:
        print("Type a message (empty line or Ctrl-D to quit).")
        for line in sys.stdin:
            if not line.strip():
                break
            send(line.strip())
    _save_recording(provider, args)
    return 0


def cmd_audit(args) -> int:
    session = configure(args.db)()
    for ev in audit.events_for(session, "request", args.request_id):
        payload = json.loads(ev.payload_json)
        if not args.full:
            for k in ("system", "messages"):
                if k in payload:
                    payload[k] = f"<{len(json.dumps(payload[k]))} chars>"
        print(f"#{ev.id} {ev.created_at:%H:%M:%S} {ev.actor:<12} {ev.action:<22} "
              f"{ev.provider or '-'} {ev.model or '-'} in={ev.input_tokens or 0} out={ev.output_tokens or 0} "
              f"{ev.latency_ms or 0}ms")
        print("    " + json.dumps(payload, ensure_ascii=False)[: (100000 if args.full else 400)])
    return 0


def cmd_verify_models(args) -> int:
    """Check that each configured Groq model exists and returns a parseable tool call."""
    from app.llm.provider import ToolSpec

    settings = get_settings()
    provider = _provider(args)
    models = {"MODEL_CLASSIFIER": settings.model_classifier, "MODEL_REASONER": settings.model_reasoner}
    available = provider.list_models() if hasattr(provider, "list_models") else []
    spec = ToolSpec("record_number", "Record a number.",
                    {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]})
    ok = True
    for var, model in models.items():
        if not model:
            print(f"{var}: not set")
            ok = False
            continue
        listed = model in available
        resp = provider.complete("Use the tool to answer.", [{"role": "user", "content": "Record the number 42."}],
                                 [spec], model, max_tokens=100)
        call = resp.tool_calls[0] if resp.tool_calls else None
        works = bool(call and call.name == "record_number" and call.arguments == {"value": 42})
        print(f"{var}={model}: listed={listed} tool_call={'OK' if works else 'FAILED'} "
              f"args={call.arguments_raw if call else None} latency={resp.latency_ms}ms")
        ok = ok and listed and works
    return 0 if ok else 1


def cmd_list_models(args) -> int:
    for model_id in _provider(args).list_models():
        print(model_id)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    def llm_flags(p, default_mode="replay"):
        p.add_argument("--mode", choices=["replay", "live", "resume"], default=default_mode,
                       help="replay (default, no network) | live (Groq) | resume (replay the fixture's calls, "
                            "then continue live; use with --record)")
        p.add_argument("--fixture", help="recorded fixture to replay")
        p.add_argument("--record", help="live mode: save the Groq responses to this fixture file")
        p.add_argument("--db", help="database URL (default: DATABASE_URL, or a fresh runs/*.db for scenarios)")

    chat = sub.add_parser("chat", help="talk to the agent")
    llm_flags(chat)
    chat.add_argument("--message", help="live: send one message and exit")
    chat.add_argument("--request-id", type=int)
    chat.add_argument("--user-id", type=int)
    chat.set_defaults(fn=cmd_chat)

    sc = sub.add_parser("scenario", help="run a demo scenario (human side scripted, agent free)")
    sc.add_argument("name")
    llm_flags(sc)
    sc.set_defaults(fn=cmd_scenario)

    au = sub.add_parser("audit", help="print a request's audit trail")
    au.add_argument("--request-id", type=int, required=True)
    au.add_argument("--full", action="store_true", help="include full prompts/messages")
    au.add_argument("--db", help="database URL")
    au.set_defaults(fn=cmd_audit)

    ini = sub.add_parser("init-demo", help="create the database tables and one demo user per role (for the API/UI)")
    ini.add_argument("--db", help="database URL (default: DATABASE_URL)")
    ini.set_defaults(fn=cmd_init_demo)

    df = sub.add_parser("demo-fix", help="offline scripted demo of the worktree fix loop (scenario 5)")
    df.set_defaults(fn=lambda a: __import__("app.demo.fix_demo", fromlist=["run"]).run())

    vm = sub.add_parser("verify-models", help="check configured models support tool calling (live)")
    vm.set_defaults(fn=cmd_verify_models, mode="live")
    lm = sub.add_parser("list-models", help="list model ids available to this Groq key (live)")
    lm.set_defaults(fn=cmd_list_models, mode="live")
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
