"""The obligations file a restarted service reads."""
from __future__ import annotations

import json

from metrideck.outputs.records import OBLIGATIONS_FILE, ObligationStore, record_key

RECORD = [{"channel": "CH1", "session": "A", "pid": 1, "needs_off": False, "uncertain": False}]


def test_saved_records_load_back_and_none_forgets_them(tmp_path):
    store = ObligationStore(tmp_path)
    key = record_key("siglent-spd3303x", "TCP://Host:5025 ")
    assert key == "siglent-spd3303x@tcp://host:5025"
    store.save(key, model="siglent-spd3303x", endpoint="tcp://host:5025", identity="X,Y,Z,1", records=RECORD)
    entry = store.load(key)
    assert entry["identity"] == "X,Y,Z,1" and entry["records"] == RECORD
    store.save(key, model="siglent-spd3303x", endpoint="tcp://host:5025", identity="X,Y,Z,1", records=[])
    assert store.load(key) is None
    assert json.loads((tmp_path / OBLIGATIONS_FILE).read_text("utf-8")) == {}


def test_other_instruments_records_are_kept(tmp_path):
    store = ObligationStore(tmp_path)
    store.save("a", model="m", endpoint="e1", identity=None, records=RECORD)
    store.save("b", model="m", endpoint="e2", identity=None, records=RECORD)
    store.save("a", model="m", endpoint="e1", identity=None, records=[])
    assert store.load("a") is None and store.load("b")["records"] == RECORD


def test_a_corrupt_file_is_set_aside_not_acted_on(tmp_path):
    (tmp_path / OBLIGATIONS_FILE).write_text("{not json", "utf-8")
    store = ObligationStore(tmp_path)
    assert store.load("a") is None
    assert (tmp_path / "outputs-obligations.corrupt").exists()
    store.save("a", model="m", endpoint="e", identity=None, records=RECORD)
    assert store.load("a")["records"] == RECORD


def test_the_latch_is_kept_with_or_without_records(tmp_path):
    store = ObligationStore(tmp_path)
    kw = {"model": "m", "endpoint": "e", "identity": "Siglent,X,1,1"}
    store.save_latch("m@e", latch={"revision": 2, "pending": False, "by": "panel"}, **kw)
    store.save("m@e", records=[{"channel": "CH1"}], **kw)
    store.save("m@e", records=[], **kw)
    entry = store.load("m@e")
    assert entry["latch"]["revision"] == 2 and entry["records"] == []
    store.save_latch("m@e", latch=None, **kw)
    assert store.load("m@e") is None and json.loads(store.path.read_text("utf-8")) == {}
