"""Command line interface.

    python -m app.cli chat [--message TEXT] [--request-id N] [--user-id N]
    python -m app.cli audit --request-id N [--full]
    python -m app.cli verify-models
    python -m app.cli list-models
"""

import argparse
import json
import sys

from sqlalchemy import select

from app.config import get_settings
from app.db import audit
from app.db.models import ROLES, Request, User
from app.db.session import configure


def ensure_demo_users(session) -> dict[str, User]:
    """One demo user per role (ids 1..5 in ROLES order) if the table is empty."""
    if session.scalar(select(User).limit(1)) is None:
        for role in ROLES:
            session.add(User(name=f"demo {role}", role=role))
        session.commit()
    return {u.role: u for u in session.scalars(select(User).order_by(User.id))}


def _provider(args):
    from app.llm.provider import get_provider

    return get_provider()


def cmd_chat(args) -> int:
    from app.agent.loop import AgentLoop

    session = configure()()
    users = ensure_demo_users(session)
    user = session.get(User, args.user_id) if args.user_id else users["requester"]
    loop = AgentLoop(session, _provider(args))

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
        return 0
    print("Type a message (empty line or Ctrl-D to quit).")
    for line in sys.stdin:
        if not line.strip():
            break
        send(line.strip())
    return 0


def cmd_audit(args) -> int:
    session = configure()()
    for ev in audit.events_for(session, "request", args.request_id):
        payload = json.loads(ev.payload_json)
        if not args.full:
            for k in ("system", "messages"):
                if k in payload:
                    payload[k] = f"<{len(json.dumps(payload[k]))} chars>"
        line = (f"#{ev.id} {ev.created_at:%H:%M:%S} {ev.actor:<12} {ev.action:<20} "
                f"{ev.provider or '-'} {ev.model or '-'} in={ev.input_tokens or 0} out={ev.output_tokens or 0} "
                f"{ev.latency_ms or 0}ms")
        print(line)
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
    chat = sub.add_parser("chat", help="talk to the agent")
    chat.add_argument("--message", help="send one message and exit")
    chat.add_argument("--request-id", type=int)
    chat.add_argument("--user-id", type=int)
    chat.set_defaults(fn=cmd_chat)
    au = sub.add_parser("audit", help="print a request's audit trail")
    au.add_argument("--request-id", type=int, required=True)
    au.add_argument("--full", action="store_true", help="include full prompts/messages")
    au.set_defaults(fn=cmd_audit)
    vm = sub.add_parser("verify-models", help="check configured models support tool calling")
    vm.set_defaults(fn=cmd_verify_models)
    lm = sub.add_parser("list-models", help="list model ids available to this Groq key")
    lm.set_defaults(fn=cmd_list_models)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
