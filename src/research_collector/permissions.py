"""Route-specific permissions enforced where operations execute.

Unknown and denied are both treated as not permitted. A missing permission
row is treated as unknown.
"""

from dataclasses import dataclass
import sqlite3

from .database import OPERATIONS, utc_now


@dataclass(frozen=True)
class Route:
    id: int
    source_slug: str
    route_key: str
    kind: str
    network: str
    source_kind: str


@dataclass(frozen=True)
class Decision:
    route: Route
    operation: str
    state: str
    basis: str

    @property
    def permitted(self) -> bool:
        return self.state == "permitted"


class OperationNotPermitted(Exception):
    def __init__(self, decision: Decision) -> None:
        super().__init__(f"{decision.operation} is {decision.state} for route {decision.route.route_key}")
        self.decision = decision


def find_route(connection: sqlite3.Connection, source_slug: str, route_key: str) -> Route | None:
    row = connection.execute(
        """SELECT route.id, route.source_slug, route.route_key, route.kind, route.network, source.kind
           FROM routes AS route JOIN sources AS source ON source.slug = route.source_slug
           WHERE route.source_slug = ? AND route.route_key = ?""",
        (source_slug, route_key),
    ).fetchone()
    return Route(*row) if row else None


def route_by_id(connection: sqlite3.Connection, route_id: int) -> Route:
    row = connection.execute(
        """SELECT route.id, route.source_slug, route.route_key, route.kind, route.network, source.kind
           FROM routes AS route JOIN sources AS source ON source.slug = route.source_slug
           WHERE route.id = ?""",
        (route_id,),
    ).fetchone()
    if row is None:
        raise LookupError("unknown route")
    return Route(*row)


def decide(connection: sqlite3.Connection, route: Route, operation: str) -> Decision:
    if operation not in OPERATIONS:
        raise ValueError(f"unknown operation {operation}")
    row = connection.execute(
        "SELECT state, basis FROM route_permissions WHERE route_id = ? AND operation = ?",
        (route.id, operation),
    ).fetchone()
    state, basis = row if row else ("unknown", "")
    return Decision(route, operation, state, basis)


def require(connection: sqlite3.Connection, route: Route, *operations: str) -> None:
    for operation in operations:
        decision = decide(connection, route, operation)
        if not decision.permitted:
            raise OperationNotPermitted(decision)


def record_permission(
    connection: sqlite3.Connection, route: Route, operation: str, state: str,
    basis: str, evidence_ref: str,
) -> None:
    """Record a permission decision and its history. Call inside a transaction."""
    if state not in ("unknown", "denied", "permitted"):
        raise ValueError("invalid permission state")
    now = utc_now()
    connection.execute(
        """INSERT INTO route_permissions VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT (route_id, operation) DO UPDATE SET
               state = excluded.state, basis = excluded.basis,
               evidence_ref = excluded.evidence_ref, recorded_at = excluded.recorded_at""",
        (route.id, operation, state, basis, evidence_ref, now),
    )
    connection.execute(
        "INSERT INTO permission_events (route_id, operation, state, basis, evidence_ref, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (route.id, operation, state, basis, evidence_ref, now),
    )


def permission_summary(connection: sqlite3.Connection) -> list[tuple[str, str, str, str, str, dict[str, str]]]:
    """Return (source slug, source name, route key, description, network, {operation: state}) rows."""
    rows = connection.execute(
        """SELECT source.slug, source.display_name, route.route_key, route.description, route.network,
                  permission.operation, permission.state
           FROM routes AS route
           JOIN sources AS source ON source.slug = route.source_slug
           LEFT JOIN route_permissions AS permission ON permission.route_id = route.id
           ORDER BY source.kind, source.display_name, route.id"""
    ).fetchall()
    summary: dict[tuple[str, str], tuple[str, str, str, str, str, dict[str, str]]] = {}
    for slug, name, key, description, network, operation, state in rows:
        entry = summary.setdefault((slug, key), (slug, name, key, description, network, {}))
        if operation is not None:
            entry[5][operation] = state
    return list(summary.values())
