import sqlite3
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def transaction(path, write=True):
    con = sqlite3.connect(path, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield con
        con.commit()
    finally:
        con.close()


def initialize(path, ddl):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as con:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            raise RuntimeError("Unsupported database version")
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("BEGIN IMMEDIATE;\n" + ddl + "\nPRAGMA user_version=1; COMMIT;")


DDL = """
CREATE TABLE IF NOT EXISTS store_identity (provider TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS bootstrap_bindings (
    owner TEXT NOT NULL, ref TEXT NOT NULL, lease TEXT NOT NULL, PRIMARY KEY(owner,ref)
);
CREATE TABLE IF NOT EXISTS groups_ (
    owner TEXT NOT NULL, id TEXT NOT NULL, fingerprint TEXT, mode TEXT, removing INTEGER DEFAULT 0,
    updated TEXT NOT NULL, PRIMARY KEY(owner,id)
);
CREATE TABLE IF NOT EXISTS leases (
    owner TEXT NOT NULL, id TEXT NOT NULL, gid TEXT, fingerprint TEXT, request TEXT,
    spec TEXT, phase TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1, updated TEXT NOT NULL,
    deadline TEXT, hourly TEXT, vm_id TEXT, disk_id TEXT, resource TEXT, error TEXT,
    PRIMARY KEY(owner,id), FOREIGN KEY(owner,gid) REFERENCES groups_(owner,id)
);
CREATE INDEX IF NOT EXISTS lease_members ON leases(owner,gid);
CREATE TABLE IF NOT EXISTS lease_history (
    owner TEXT, lease TEXT, revision INTEGER, phase TEXT, observed TEXT, error TEXT,
    PRIMARY KEY(owner,lease,revision)
);
CREATE TRIGGER IF NOT EXISTS lease_created AFTER INSERT ON leases BEGIN
    INSERT INTO lease_history VALUES(NEW.owner,NEW.id,NEW.revision,NEW.phase,NEW.updated,NEW.error);
END;
CREATE TRIGGER IF NOT EXISTS lease_changed AFTER UPDATE OF revision ON leases BEGIN
    INSERT INTO lease_history VALUES(NEW.owner,NEW.id,NEW.revision,NEW.phase,NEW.updated,NEW.error);
END;
CREATE TABLE IF NOT EXISTS operations (
    owner TEXT NOT NULL, lease TEXT NOT NULL, action TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL DEFAULT 'planned', operation TEXT, target_id TEXT,
    PRIMARY KEY(owner,lease,action), FOREIGN KEY(owner,lease) REFERENCES leases(owner,id)
);
CREATE TABLE IF NOT EXISTS dispatches (
    request_id TEXT PRIMARY KEY, started TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS previous_attempts (
    request_id TEXT PRIMARY KEY, owner TEXT NOT NULL, lease TEXT NOT NULL, action TEXT NOT NULL,
    operation TEXT, target_id TEXT, outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plans (
    owner TEXT NOT NULL, id TEXT NOT NULL, count INTEGER NOT NULL, expires TEXT NOT NULL,
    selections TEXT NOT NULL, PRIMARY KEY(owner,id)
);
CREATE TABLE IF NOT EXISTS plan_usage (
    owner TEXT NOT NULL, id TEXT NOT NULL, usage TEXT NOT NULL, PRIMARY KEY(owner,id),
    FOREIGN KEY(owner,id) REFERENCES plans(owner,id) ON DELETE CASCADE
);
"""
