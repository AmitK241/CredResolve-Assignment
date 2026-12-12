"""Every API route must enforce a role (project rule 4)."""

from fastapi.routing import APIRoute

from app.api.main import create_app


def _required_roles(dependant) -> set[str]:
    found: set[str] = set()
    for dep in dependant.dependencies:
        roles = getattr(dep.call, "required_roles", None)
        if roles:
            found |= set(roles)
        found |= _required_roles(dep)
    return found


def test_every_route_declares_roles():
    app = create_app()
    routes = [r for r in app.routes if isinstance(r, APIRoute)]
    assert routes
    missing = [f"{sorted(r.methods)} {r.path}" for r in routes if not _required_roles(r.dependant)]
    assert not missing, f"routes without require_role: {missing}"
