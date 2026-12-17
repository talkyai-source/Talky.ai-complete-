"""Stream the data section of one authenticated nightly backup without emitting rows."""
from __future__ import annotations

import re
import subprocess
from threading import Timer

from recovery import RecoveryError, TABLES, identifier


COPY = re.compile(rb'COPY public\."?([A-Za-z_][A-Za-z0-9_]*)"? \((.+)\) FROM stdin;')


def inventory(lines):
    counts, heads = {}, set()
    table = None
    for raw in lines:
        line = raw.rstrip(b"\r\n")
        if table is None:
            if line.startswith(b"INSERT INTO "):
                raise RecoveryError("only COPY-format dumps are supported")
            if not line.startswith(b"COPY "):
                continue
            match = COPY.fullmatch(line)
            if match is None:
                raise RecoveryError("unsupported table in the backup")
            table = match[1].decode("ascii")
            identifier(table)
            if table in counts:
                raise RecoveryError("duplicate table data section")
            if table == "alembic_version" and match[2] != b"version_num":
                raise RecoveryError("unsupported migration history")
            counts[table] = 0
        elif line == b"\\.":
            table = None
        else:
            counts[table] += 1
            if table == "alembic_version":
                if not re.fullmatch(rb"[\w.-]{1,128}", line) or line in heads:
                    raise RecoveryError("invalid migration head")
                heads.add(line)
    if table is not None or not heads or not set(TABLES).issubset(counts):
        raise RecoveryError("incomplete archive inventory")
    return {"table_counts": counts, "heads": sorted(value.decode("ascii") for value in heads)}


def read_archive(pg, path):
    command = [pg.executable("pg_restore"), "--exit-on-error", "--data-only", "--file=-", str(path)]
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as reader:
        timeout = Timer(pg.timeout, reader.kill)
        timeout.start()
        try:
            result = inventory(reader.stdout)
            if reader.wait():
                raise RecoveryError("archive data stream could not be read")
            return result
        finally:
            timeout.cancel()
            if reader.poll() is None:
                reader.kill()


def read_target(pg, service, database, expected):
    # Never accept a count hidden by row policies. A suitably privileged
    # operator must run verification against the new, still isolated database.
    tables = pg.json(service, """
        SELECT COALESCE(json_agg(c.relname), '[]'::json)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'r'
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                          AND d.objid = c.oid AND d.deptype = 'e')
    """, database=database)
    if set(tables) != set(expected["table_counts"]):
        raise RecoveryError("archive and destination table lists differ")
    queries = [f"SELECT '{name}' AS relation, count(*) AS n FROM ONLY public.{identifier(name)}"
               for name in sorted(tables)]
    counts = pg.json(service, """
        BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
        SET LOCAL row_security = off;
        SELECT json_build_object(
          'table_counts', json_object_agg(relation, n),
          'heads', (SELECT json_agg(version_num ORDER BY version_num) FROM public.alembic_version)
        ) FROM (""" + " UNION ALL ".join(queries) + """) AS counts;
        ROLLBACK;
    """, database=database)
    if counts != expected:
        raise RecoveryError("restored table counts or migration heads differ from the dump")
    return counts
