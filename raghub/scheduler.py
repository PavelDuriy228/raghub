"""Check source snapshots and refresh the index from a dedicated process."""

import json
import logging
import signal
from datetime import datetime, time, timedelta, timezone
from threading import Event

from .connectors import ConnectorError
from .indexing import Index
from .policy import HubError, Principal, Session, require_role
from .redaction import RedactionError

LOGGER = logging.getLogger(__name__)
MOSCOW = timezone(timedelta(hours=3))


def utc_string(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def next_refresh_at(now, interval_minutes):
    if interval_minutes:
        return utc_string(now + timedelta(minutes=interval_minutes))
    local = now.astimezone(MOSCOW)
    night = datetime.combine(local.date(), time(3), MOSCOW)
    return utc_string(night if night > local else night + timedelta(days=1))


JOB = """SELECT t.*, p.name, p.role, p.active, f.indexed_digest, f.changed_at
         FROM source_schedules t JOIN principals p ON p.id=t.principal_id
         LEFT JOIN source_freshness f ON f.source_id=t.source_id WHERE t.source_id=?"""


class Scheduler:
    def __init__(self, hub):
        self.hub = hub

    def configure(self, session, uid, data):
        hub = self.hub
        now = datetime.now(timezone.utc)
        next_run = next_refresh = None
        with hub.db.connect(write=True) as connection:
            source = hub.source_for_management(connection, session, uid)
            if data.interval_minutes:
                self.validate_credentials(session, source, data.token_env)
                next_run = utc_string(now + timedelta(minutes=data.interval_minutes))
                changed = connection.execute(
                    """SELECT f.changed_at, t.refresh_interval_minutes, t.next_refresh
                       FROM source_freshness f LEFT JOIN source_schedules t ON t.source_id=f.source_id
                       WHERE f.source_id=?""", (uid,),
                ).fetchone()
                if changed and changed["changed_at"]:
                    if changed["refresh_interval_minutes"] == data.refresh_interval_minutes:
                        next_refresh = changed["next_refresh"]
                    next_refresh = next_refresh or next_refresh_at(now, data.refresh_interval_minutes)
                connection.execute(
                    """INSERT INTO source_schedules(source_id, principal_id, interval_minutes, token_env, next_run,
                                                    refresh_interval_minutes, next_refresh)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(source_id) DO UPDATE SET principal_id=excluded.principal_id,
                         interval_minutes=excluded.interval_minutes, token_env=excluded.token_env,
                         next_run=excluded.next_run, refresh_interval_minutes=excluded.refresh_interval_minutes,
                         next_refresh=excluded.next_refresh""",
                    (uid, session.actor.id, data.interval_minutes, data.token_env, next_run,
                     data.refresh_interval_minutes, next_refresh),
                )
            else:
                connection.execute("DELETE FROM source_schedules WHERE source_id=?", (uid,))
        hub.telemetry.record("source.schedule", session, matches=[{"source_id": uid}])
        return {"interval_minutes": data.interval_minutes, "token_env": data.token_env, "next_run": next_run,
                "refresh_interval_minutes": data.refresh_interval_minutes, "next_refresh": next_refresh}

    def validate_credentials(self, session, source, token_env):
        if token_env:
            # Only administrators can assign server-held credentials to a connector.
            require_role(session, "admin")
            if not self.hub.settings.source_tokens.get(token_env):
                raise HubError(422, "Переменная токена расписания не настроена на сервере.")
        if source["kind"] == "upload":
            raise HubError(422, "Загруженные файлы обновляются повторной загрузкой.")
        config = json.loads(source["config"])
        needs_token = source["kind"] in {"notion", "jira", "confluence"}
        needs_token |= source["kind"] == "internal_api" and config.get("auth_mode") != "none"
        needs_token |= source["kind"] == "yandex_disk" and any(
            not value.startswith("https://") for value in config.get("document_ids", [])
        )
        if needs_token and not config.get("fixture") and not token_env:
            raise HubError(422, "Для этого источника укажите переменную окружения с токеном.")

    def authorize_job(self, connection, job, session):
        if not job["active"]:
            raise HubError(403, "Участник расписания отключён.")
        source = self.hub.source_for_management(connection, session, job["source_id"])
        self.validate_credentials(session, source, job["token_env"])
        return source, self.hub.settings.source_tokens.get(job["token_env"], "")

    @staticmethod
    def job_session(job):
        return Session(Principal(job["principal_id"], job["name"], job["role"]), client_id="source-checker")

    def check_due(self, uid, clock):
        hub = self.hub
        with hub.db.source_lock(uid) as acquired:
            if not acquired:
                return
            started = clock()
            with hub.db.connect() as connection:
                job = connection.execute(JOB, (uid,)).fetchone()
                if job is None or job["next_run"] > utc_string(started):
                    return
            session = self.job_session(job)
            digest = job["indexed_digest"]
            changed_at = job["changed_at"]
            checked_at = error_detail = None
            try:
                with hub.db.connect() as connection:
                    source, token = self.authorize_job(connection, job, session)
                documents = hub.load_source(source, token)
                index = Index(hub.db, hub.key, hub.embedder)
                repository = source["kind"] in {"github", "gitlab"}
                observed = index.fingerprint(documents, repository=repository)
                if digest is None and source["last_sync"]:
                    with hub.db.connect() as connection:
                        if index.matches_legacy_index(connection, uid, documents, repository=repository):
                            digest = observed
                checked_at = utc_string(clock())
                changed_at = (changed_at or checked_at) if observed != digest else None
                outcome = "ok"
            except (ConnectorError, HubError, RedactionError) as error:
                error_detail = str(error)
                outcome = "denied" if isinstance(error, HubError) and error.status in {403, 404} else "error"
            finished = max(started, clock())
            due = datetime.fromisoformat(job["next_run"])
            interval = timedelta(minutes=job["interval_minutes"])
            next_run = utc_string(due + interval * ((finished - due) // interval + 1))
            with hub.db.connect(write=True) as connection:
                # A schedule edited while the connector was running takes effect on its own due time.
                current = connection.execute(JOB, (uid,)).fetchone()
                if current is None or current["next_run"] != job["next_run"]:
                    return
                next_refresh = current["next_refresh"]
                if checked_at:
                    next_refresh = (
                        next_refresh or next_refresh_at(finished, job["refresh_interval_minutes"])
                    ) if changed_at else None
                connection.execute(
                    """INSERT INTO source_freshness(source_id, indexed_digest, changed_at, last_checked, check_error)
                       VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_id) DO UPDATE SET
                         indexed_digest=excluded.indexed_digest, changed_at=excluded.changed_at,
                         last_checked=COALESCE(excluded.last_checked, source_freshness.last_checked),
                         check_error=excluded.check_error""",
                    (uid, digest, changed_at, checked_at, error_detail),
                )
                connection.execute("UPDATE source_schedules SET next_run=?, next_refresh=? WHERE source_id=?",
                                   (next_run, next_refresh, uid))
            hub.telemetry.record("source.schedule.check", session, outcome=outcome, matches=[{"source_id": uid}])

    def refresh_due(self, uid, clock):
        hub = self.hub
        with hub.db.connect() as connection:
            job = connection.execute(JOB, (uid,)).fetchone()
            if job is None or not job["next_refresh"] or job["next_refresh"] > utc_string(clock()):
                return
        session = self.job_session(job)
        try:
            with hub.db.connect() as connection:
                _, token = self.authorize_job(connection, job, session)
            hub.sync(session, uid, token, scheduled_for=job["next_refresh"])
        except HubError as error:
            if error.status == 409:
                return
            with hub.db.connect(write=True) as connection:
                connection.execute(
                    """UPDATE source_schedules SET next_refresh=?
                       WHERE source_id=? AND next_refresh=? AND next_run=?""",
                    (next_refresh_at(clock(), job["refresh_interval_minutes"]), uid, job["next_refresh"], job["next_run"]),
                )
            outcome = "denied" if error.status in {403, 404} else "error"
        else:
            outcome = "ok"
        hub.telemetry.record("source.schedule.run", session, outcome=outcome, matches=[{"source_id": uid}])

    def tick(self, now=None):
        def clock():
            return now or datetime.now(timezone.utc)

        due_at = utc_string(clock())
        with self.hub.db.connect() as connection:
            due = [row["source_id"] for row in connection.execute(
                """SELECT t.source_id FROM source_schedules t JOIN sources s ON s.id=t.source_id
                   WHERE s.kind!='upload' AND (t.next_run<=? OR t.next_refresh<=?)
                   ORDER BY MIN(t.next_run, COALESCE(t.next_refresh, t.next_run))""", (due_at, due_at),
            )]
        for uid in due:
            try:
                self.check_due(uid, clock)
                self.refresh_due(uid, clock)
            except Exception:
                # Logs must not contain exception text from upstream sources or models.
                LOGGER.error("Source job failed; source_id=%s", uid)


def main():
    from .config import Settings
    from .hub import Hub

    logging.basicConfig(level=logging.INFO)
    stop = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    hub = Hub(Settings.from_env())
    hub.initialize(seed_demo=False)
    scheduler = Scheduler(hub)
    LOGGER.info("Source checker started")
    while not stop.is_set():
        try:
            scheduler.tick()
        except Exception:
            LOGGER.error("Could not read the source schedules")
        stop.wait(timeout=10)


if __name__ == "__main__":
    main()
