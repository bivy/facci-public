-- A store of schema 1001 with fields a caller may set, written by an earlier version of this executor and dumped (test_job_executor.OldStoreTest).
BEGIN TRANSACTION;
CREATE TABLE attempt_bytes (job INTEGER NOT NULL, attempt INTEGER NOT NULL, bytes_written INTEGER,
  PRIMARY KEY (job, attempt));
INSERT INTO "attempt_bytes" VALUES(1,1,NULL);
CREATE TABLE attempt_reads (job INTEGER NOT NULL, attempt INTEGER NOT NULL, bytes_read INTEGER,
  PRIMARY KEY (job, attempt));
CREATE TABLE attempts (
  job INTEGER NOT NULL, attempt INTEGER NOT NULL, started_at REAL, finished_at REAL, outcome TEXT NOT NULL,
  exit_code INTEGER, cpu_seconds REAL, peak_mem_gb REAL, PRIMARY KEY (job, attempt));
INSERT INTO "attempts" VALUES(1,1,1797000003.0,1797000005.0,'succeeded',0,NULL,NULL);
CREATE TABLE devices (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job INTEGER NOT NULL, attempt INTEGER NOT NULL, kind TEXT NOT NULL,
  name TEXT NOT NULL, ident TEXT, state TEXT NOT NULL, booting_at REAL NOT NULL, up_at REAL, down_at REAL,
  peak_mem_gb REAL, cpu_seconds REAL, detail TEXT);
CREATE TABLE events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job INTEGER NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT);
INSERT INTO "events" VALUES(1,1,1797000002.0,'submitted','session');
INSERT INTO "events" VALUES(2,1,1797000004.0,'claimed','attempt 1');
INSERT INTO "events" VALUES(3,1,1797000006.0,'succeeded',NULL);
INSERT INTO "events" VALUES(4,2,1797000009.0,'submitted','nightly');
INSERT INTO "events" VALUES(5,3,1797000011.0,'submitted','session');
INSERT INTO "events" VALUES(6,4,1797000013.0,'submitted','session');
INSERT INTO "events" VALUES(7,4,1797000014.0,'decision','{"cause": null, "entry": "rule-7", "facts": {"step": "build"}, "kind": "run", "matched": null, "reason": "step", "rule": "heavy_slots.py::run"}');
INSERT INTO "events" VALUES(8,5,1797000016.0,'submitted','session');
INSERT INTO "events" VALUES(9,6,1797000018.0,'submitted','session');
INSERT INTO "events" VALUES(10,6,1797000020.0,'raised','sam (ticket o/r#8)');
INSERT INTO "events" VALUES(11,7,1797000022.0,'submitted','session');
INSERT INTO "events" VALUES(12,7,1797000024.0,'reused','result from mac-2 at 2026-11-20T00:00:00Z, taken while queued');
INSERT INTO "events" VALUES(13,8,1797000026.0,'submitted','session');
INSERT INTO "events" VALUES(14,8,1797000028.0,'claimed','attempt 1');
CREATE TABLE folders (
  path TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT, project TEXT, project_root TEXT, shared INTEGER NOT NULL,
  bytes INTEGER, measured_at REAL, used_at REAL NOT NULL, delete_at REAL, freed_at REAL);
CREATE TABLE job_folders (job INTEGER NOT NULL, path TEXT NOT NULL, PRIMARY KEY (job, path));
CREATE TABLE jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  command TEXT NOT NULL, cwd TEXT NOT NULL, env TEXT NOT NULL,
  priority TEXT NOT NULL, cores REAL NOT NULL, mem_gb REAL NOT NULL, resources TEXT NOT NULL, after TEXT NOT NULL,
  cancel_key TEXT, submitter TEXT NOT NULL, parent INTEGER, machine TEXT NOT NULL,
  state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
  queued_at REAL NOT NULL, started_at REAL, finished_at REAL,
  exit_code INTEGER, cpu_seconds REAL, peak_mem_gb REAL,
  wait_kind TEXT, wait_reason TEXT, pid INTEGER, pgid INTEGER,
  cancel_requested INTEGER NOT NULL DEFAULT 0, requeue_requested INTEGER NOT NULL DEFAULT 0,
  meta TEXT NOT NULL DEFAULT '{}',
  devices TEXT NOT NULL DEFAULT '{}', devices_granted TEXT NOT NULL DEFAULT '{}', fallback_since REAL, launched_at REAL,
  ticket TEXT, raised INTEGER, raised_by TEXT, raised_at REAL,
  time_limit REAL, latest_start REAL, bytes_written INTEGER, bytes_read INTEGER,
  type TEXT, resource_key TEXT, project TEXT, project_root TEXT, added_by TEXT NOT NULL, labels TEXT NOT NULL DEFAULT '[]',
  folders TEXT NOT NULL DEFAULT '{}', watch INTEGER NOT NULL DEFAULT 1, watched TEXT);
INSERT INTO "jobs" VALUES(1,'["true"]','/','{}','checks',1.0,1.0,'{}','[]','gate:o/r#70@a','session',NULL,'mac','succeeded',1,1797000001.0,1797000003.0,1797000005.0,0,NULL,NULL,NULL,NULL,NULL,NULL,0,0,'{"graph": "gate", "repo": "o/r", "pr": 70, "head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "node": "select", "branch": "fix/7-slug", "job_type": "backend"}','{}','{}',NULL,NULL,'o/r#7',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'backend',NULL,NULL,'/','{"agent": null, "session": null}','[]','{}',1,NULL);
INSERT INTO "jobs" VALUES(2,'["true"]','/','{"PATH": "/usr/bin:/bin"}','worker',1.0,1.0,'{"worker": 1}','[]',NULL,'nightly',NULL,'mac','queued',0,1797000008.0,NULL,NULL,NULL,NULL,NULL,'pending','waiting for the executor''s next pass',NULL,NULL,0,0,'{"kind": "worker", "worker": "07-A", "attempt": "2026-11-12T10:00:00Z", "ticket_folder": "o-r-7"}','{}','{}',NULL,NULL,'o/r#7',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'/','{"agent": null, "session": null}','[]','{}',1,NULL);
INSERT INTO "jobs" VALUES(3,'["true"]','/','{"PATH": "/usr/bin:/bin"}','checks',1.0,1.0,'{}','[1]','gate:o/r#70@a','session',NULL,'mac','queued',0,1797000010.0,NULL,NULL,NULL,NULL,NULL,'pending','waiting for the executor''s next pass',NULL,NULL,0,0,'{"graph": "gate", "repo": "o/r", "pr": 70, "head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "node": "backend", "branch": "fix/7-slug", "job_type": "backend", "node_claim": {"machine": "air-1", "first_seen": 1.0}, "held_until": 1806000011.0}','{}','{}',NULL,NULL,'o/r#7',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'backend',NULL,NULL,'/','{"agent": null, "session": null}','[]','{}',1,NULL);
INSERT INTO "jobs" VALUES(4,'["/bin/sh", "-c", "echo ran"]','/','{"PATH": "/usr/bin:/bin"}','checks',1.0,1.0,'{}','[]',NULL,'session',NULL,'mac','queued',0,1797000012.0,NULL,NULL,NULL,NULL,NULL,'pending','waiting for the executor''s next pass',NULL,NULL,0,0,'{"type":"helper-tests","kind":"interactive","suite":{"branch":"fix/7-slug","args":[]},"decision":{"kind":"run","reason":"step","entry":"rule-7","matched":null,"record":7}}','{}','{}',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'helper-tests',NULL,NULL,'/','{"agent": null, "session": null}','[]','{}',1,NULL);
INSERT INTO "jobs" VALUES(5,'["true"]','/','{"PATH": "/usr/bin:/bin"}','child',1.0,1.0,'{}','[]',NULL,'session',2,'mac','queued',0,1797000015.0,NULL,NULL,NULL,NULL,NULL,'pending','waiting for the executor''s next pass',NULL,NULL,0,0,'{}','{}','{}',NULL,NULL,'o/r#7',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'/','{"agent": null, "session": null}','[]','{}',1,NULL);
INSERT INTO "jobs" VALUES(6,'["true"]','/','{"PATH": "/usr/bin:/bin"}','checks',1.0,1.0,'{}','[]',NULL,'session',NULL,'mac','queued',0,1797000017.0,NULL,NULL,NULL,NULL,NULL,'pending','waiting for the executor''s next pass',NULL,NULL,0,0,'{}','{}','{}',NULL,NULL,'o/r#8',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'/','{"agent": null, "session": null}','[]','{}',1,NULL);
INSERT INTO "jobs" VALUES(7,'["true"]','/','{}','checks',1.0,1.0,'{}','[]',NULL,'session',NULL,'mac','succeeded',0,1797000021.0,NULL,1797000023.0,0,NULL,NULL,NULL,NULL,NULL,NULL,0,0,'{"graph": "gate", "repo": "o/r", "pr": 70, "head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "node": "lint", "branch": "fix/7-slug", "job_type": "backend", "reused": {"machine": "mac-2", "finished_at": "2026-11-20T00:00:00Z"}}','{}','{}',NULL,NULL,'o/r#7',NULL,NULL,NULL,NULL,NULL,NULL,NULL,'backend',NULL,NULL,'/','{"agent": null, "session": null}','[]','{}',1,NULL);
INSERT INTO "jobs" VALUES(8,'["true"]','/','{"PATH": "/usr/bin:/bin"}','checks',1.0,1.0,'{}','[]',NULL,'session',NULL,'mac','running',1,1797000025.0,1797000027.0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,0,'{}','{}','{}',NULL,NULL,'o/r#7',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'/','{"agent": null, "session": null}','[]','{}',1,NULL);
CREATE TABLE places (job INTEGER NOT NULL, place TEXT NOT NULL, PRIMARY KEY (job, place));
CREATE TABLE ticket_marks (
  ticket TEXT PRIMARY KEY, raised INTEGER NOT NULL, by TEXT NOT NULL, at REAL NOT NULL);
INSERT INTO "ticket_marks" VALUES('o/r#8',1,'sam',1797000019.0);
CREATE TABLE unwatched_types (type TEXT PRIMARY KEY, reason TEXT NOT NULL, job INTEGER, at REAL NOT NULL);
CREATE INDEX jobs_state ON jobs(state);
CREATE INDEX jobs_ticket ON jobs(ticket);
CREATE INDEX jobs_cancel_key ON jobs(cancel_key);
CREATE INDEX events_job ON events(job);
CREATE INDEX devices_job ON devices(job);
CREATE INDEX devices_state ON devices(state);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('jobs',8);
INSERT INTO "sqlite_sequence" VALUES('events',14);
COMMIT;
PRAGMA user_version = 1001;
