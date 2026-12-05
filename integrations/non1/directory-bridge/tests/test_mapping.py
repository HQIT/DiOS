import copy
import json
from pathlib import Path
import tempfile
import unittest

from dios_directory.mapping import plan, load, MappingError, LIST, USER, GROUP


def listing(schema, rows):
    return {"schemas": [LIST], "totalResults": len(rows),
            "Resources": [dict(schemas=[schema], **row) for row in rows]}


def fixture():
    snapshot = {"version": 1, "source": "directory:test", "observed_at": 1000,
                "users": listing(USER, [{"id": "u1", "active": True}, {"id": "u2", "active": True}]),
                "groups": listing(GROUP, [{"id": "engineering", "members": [{"value": "u1"}]},
                                          {"id": "sales", "members": [{"value": "u2"}]}])}
    grant = {"review": {"actions": ["run.submit", "run.read"], "permissions": []}}
    mapping = {"version": 1, "source": "directory:test", "issuer": "trusted:test", "scope": "one",
               "subjects": {"u1": "p1", "u2": "p2"}, "roles": {"engineering": grant, "sales": grant}}
    current = [{"issuer": "trusted:test", "scope": "one", "principal_id": pid,
                "revision": 1, "enabled": True, "profiles": {}} for pid in ("p1", "p2")]
    return snapshot, mapping, current


class MappingTests(unittest.TestCase):
    pass










if __name__ == "__main__": unittest.main()
