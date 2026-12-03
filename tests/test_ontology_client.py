"""The typed S2 client (src/s1aip/ontology.py) is generated from S2's core-fleet pack and
ours, ontologies/inspection-drafts/pack.json, by S2's s2-codegen: `make ontology-client`."""

import hashlib
import re

from conftest import REPO

CLIENT = REPO / "src/s1aip/ontology.py"
PACK = REPO / "ontologies/inspection-drafts/pack.json"


def test_client_was_generated_from_our_pack_as_it_is_now():
    header = re.search(r"^# pack inspection-drafts (\S+) pack\.json sha256:([0-9a-f]{64})$", CLIENT.read_text(), re.MULTILINE)
    assert header, "ontology.py was not generated from inspection-drafts"
    assert header.group(2) == hashlib.sha256(PACK.read_bytes()).hexdigest(), (
        "ontologies/inspection-drafts/pack.json changed since ontology.py was generated: run `make ontology-client`"
    )


def test_the_action_the_proposer_files_is_in_the_client():
    from s1aip import ontology
    from s1aip.propose import ACTION

    assert ACTION == "fileInspectionSummary" and hasattr(ontology.Actions, "file_inspection_summary")
    assert set(ontology.PACKS) == {"core-fleet", "inspection-drafts"}
