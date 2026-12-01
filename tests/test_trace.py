import json
import threading

from s1aip.trace import GENESIS, SCHEMA, TraceLog, canonical, record_hash


def fill(log: TraceLog, n: int):
    return [log.append({"trace_id": f"t{i}", "n": i}) for i in range(n)]


def test_empty_log_verifies(log):
    r = log.verify()
    assert (r.ok, r.count, r.head) == (True, 0, GENESIS)


def test_records_chain(log):
    recs = fill(log, 3)
    assert [r["seq"] for r in recs] == [1, 2, 3]
    assert recs[0]["prev_hash"] == GENESIS
    assert recs[1]["prev_hash"] == recs[0]["hash"]
    assert all(r["schema"] == SCHEMA and r["hash"] == record_hash(r) for r in recs)
    r = log.verify()
    assert (r.ok, r.count, r.head) == (True, 3, recs[-1]["hash"])


def test_append_ignores_caller_chain_fields(log):
    rec = log.append({"trace_id": "x", "seq": 99, "prev_hash": "f" * 64, "hash": "e" * 64})
    assert (rec["seq"], rec["prev_hash"]) == (1, GENESIS)
    assert log.verify().ok


def _lines(log):
    return log.path.read_bytes().splitlines()


def _write(log, lines):
    log.path.write_bytes(b"\n".join(lines) + b"\n")


def test_edited_record_is_caught(log):
    fill(log, 3)
    lines = _lines(log)
    rec = json.loads(lines[1])
    rec["n"] = 42
    lines[1] = canonical(rec)
    _write(log, lines)
    r = log.verify()
    assert (r.ok, r.line, r.count) == (False, 2, 1)
    assert "hash does not match" in r.problem


def test_rehashed_edit_breaks_the_next_link(log):
    fill(log, 3)
    lines = _lines(log)
    rec = json.loads(lines[1])
    rec["n"] = 42
    rec["hash"] = record_hash(rec)
    lines[1] = canonical(rec)
    _write(log, lines)
    r = log.verify()
    assert (r.ok, r.line) == (False, 3)
    assert "prev_hash" in r.problem


def test_dropped_and_reordered_records_are_caught(log):
    fill(log, 3)
    lines = _lines(log)
    _write(log, [lines[0], lines[2]])
    assert log.verify().line == 2

    _write(log, [lines[1], lines[0], lines[2]])
    assert log.verify().line == 1


def test_non_canonical_line_is_caught(log):
    fill(log, 1)
    rec = json.loads(_lines(log)[0])
    _write(log, [json.dumps(rec, indent=1).replace("\n", "").encode()])
    assert "canonical" in log.verify().problem


def test_find_and_last(log):
    fill(log, 3)
    assert log.find("t1")["seq"] == 2
    assert log.find("missing") is None
    assert log.last()["trace_id"] == "t2"


def test_tail_reads_long_records(log):
    # Records bigger than the tail's read block still chain correctly.
    log.append({"trace_id": "big", "blob": "x" * 200_000})
    log.append({"trace_id": "after"})
    assert log.verify().ok and log.verify().count == 2


def test_concurrent_appends_keep_one_chain(log):
    def worker(k):
        for i in range(20):
            log.append({"trace_id": f"{k}-{i}"})

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    r = log.verify()
    assert (r.ok, r.count) == (True, 80)
