import hashlib
import secrets
from dataclasses import dataclass


class HubError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    return "rh_" + secrets.token_urlsafe(32)


@dataclass(frozen=True)
class Principal:
    id: str
    name: str
    role: str

    @classmethod
    def lookup(cls, connection, key):
        if not key or len(key) > 160:
            return None
        row = connection.execute(
            "SELECT id, name, role FROM principals WHERE key_hash = ? AND active = 1", (key_hash(key),)
        ).fetchone()
        return cls(**dict(row)) if row else None


@dataclass(frozen=True)
class Session:
    actor: Principal
    user: Principal | None = None
    client_id: str = ""

    @property
    def viewer(self):
        return self.user or self.actor


def authenticate(connection, key: str, user_key: str) -> Session:
    actor = Principal.lookup(connection, key)
    if actor is None:
        raise HubError(401, "Укажите действующий API-ключ.")
    if actor.role == "agent":
        user = Principal.lookup(connection, user_key)
        if user is None or user.role != "user":
            raise HubError(401, "Для агента нужен действующий пользовательский ключ в X-User-Key.")
        return Session(actor, user)
    if user_key:
        raise HubError(403, "Только агент может использовать X-User-Key.")
    return Session(actor)


def require_role(session: Session, *roles: str):
    if session.actor.role not in roles:
        raise HubError(403, "У роли нет прав на эту операцию.")


def manages(session: Session, source) -> bool:
    actor = session.actor
    return actor.role == "admin" or (actor.role == "owner" and source["owner_id"] == actor.id)


def scope(connection, session: Session, action: str, source_ids: list[str] | None = None):
    if source_ids == []:
        return [], []
    sources = connection.execute("SELECT id, last_sync FROM sources ORDER BY id").fetchall()
    wanted = set(source_ids) if source_ids is not None else None
    people = [session.actor] + ([session.user] if session.user else [])
    grants = {}
    for person in people:
        grants[person.id] = {
            row["source_id"]: row for row in connection.execute(
                """SELECT g.* FROM grants g JOIN principals p ON p.id = g.principal_id
                   WHERE p.active = 1 AND g.principal_id = ?""",
                (person.id,),
            )
        }
    allowed, decisions = [], []
    for source in sources:
        source_id = source["id"]
        if wanted is not None and source_id not in wanted:
            continue
        can_access = True
        for person in people:
            grant = grants[person.id].get(source_id)
            separate_role = person.role == "admin"
            permitted = bool(not separate_role and grant and grant["can_" + action])
            decisions.append({
                "source_id": source_id, "principal_id": person.id, "action": action,
                "decision": "allow" if permitted else "deny",
                "reason": "separate_reader_required" if separate_role else "explicit_grant" if permitted else "default_deny",
                "rule": "management-role" if separate_role else f"grant:{person.id}:{source_id}:{action}" if permitted else "default-deny",
            })
            can_access &= permitted
        # A failed refresh leaves the previous committed index available.
        if can_access and source["last_sync"]:
            allowed.append(source_id)
        elif can_access:
            decisions.append({
                "source_id": source_id, "action": action, "decision": "deny",
                "reason": "source_unavailable", "rule": "availability",
            })
    if wanted is not None:
        for source_id in wanted.difference(source["id"] for source in sources):
            decisions.append({"action": action, "decision": "deny", "reason": "not_found", "rule": "default-deny"})
    return allowed, decisions
