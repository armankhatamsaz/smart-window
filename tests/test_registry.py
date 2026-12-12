from datetime import datetime, timedelta

from helpers import load

registry = load("registry", "main.py")


def test_passwords_never_leave_the_catalog():
    user = {"userID": 1, "userName": "user1", "password": "1234", "allowed_zones": ["Living Room"]}
    assert registry.public_user(user) == {"userID": 1, "userName": "user1", "allowed_zones": ["Living Room"]}


def test_entries_without_heartbeat_are_evicted():
    fmt = "%Y-%m-%d %H:%M:%S"
    now = datetime.now()
    fresh = now.strftime(fmt)
    old = (now - timedelta(seconds=registry.DEVICE_TTL_SECONDS + 60)).strftime(fmt)
    catalog = {"devicesList": [{"deviceID": "a", "lastUpdate": fresh}, {"deviceID": "b", "lastUpdate": old}],
               "servicesList": [{"serviceID": "s", "lastUpdate": old}]}
    assert registry.prune_stale(catalog)
    assert [d["deviceID"] for d in catalog["devicesList"]] == ["a"]
    assert catalog["servicesList"] == []