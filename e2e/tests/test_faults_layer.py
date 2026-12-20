"""Issue 11 at the layers without an IDE: the replay uploader, the fault steps' rule, the opt-in layer."""
from __future__ import annotations

import json
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from code4me_e2e import faults, prereqs, suite, workflow
from code4me_e2e.config import ScenarioError, load_scenario
from code4me_e2e.fault_proxy import PluginHop
from code4me_e2e.spool_replay import ReplayUploader, canonical_json, deterministic_batch_id
from code4me_e2e.steps import STEP_ORDER


class _AckServer:
    """Answers each batch from a script: a status, or an ack built from the batch."""

    def __init__(self, script):
        self.script = list(script)
        self.bodies = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.bodies.append((body, dict(self.headers)))
                step = server.script.pop(0) if server.script else "accept"
                ids = [event["event_id"] for event in body["events"]]
                if isinstance(step, int):
                    self.send_response(step)
                    self.end_headers()
                    return
                ack = {"accepted": [], "duplicate": [], "rejected": [], "retryable": []}
                if step == "accept":
                    ack["accepted"] = [{"event_id": item} for item in ids]
                elif step == "duplicate":
                    ack["duplicate"] = [{"event_id": item} for item in ids]
                elif step == "split":  # first accepted, second rejected, rest retryable
                    ack["accepted"] = [{"event_id": ids[0]}]
                    ack["rejected"] = [{"event_id": ids[1], "reason": "PRIVACY_BLOCKED"}]
                    ack["retryable"] = [{"event_id": item} for item in ids[2:]]
                elif step == "garbage":
                    payload = b"not json"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                payload = json.dumps(ack).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _event(session="s1", sequence=1):
    return {"event_id": str(uuid.uuid4()), "research_session_id": session, "emitter_sequence": sequence}


class ReplayUploaderTests(unittest.TestCase):
    def _uploader(self, server, **kwargs):
        return ReplayUploader(base_url=server.url, capability={"capability_id": "c"},
                              client_instance_id="test", **kwargs)

    def test_the_batch_id_is_javas_name_uuid_over_the_sorted_ids(self):
        # Reference: java.util.UUID.nameUUIDFromBytes("code4me.batch.v1:" + sorted ids joined by "\n").
        self.assertEqual("af0ad4b0-a212-331a-a196-a1b072f3d2c7", deterministic_batch_id(
            ["4f2c9a51-e0b8-4d7f-9c1a-2b3c4d5e6f70", "0b7e6c1a-3f2d-4c5b-9a8e-7d6c5b4a3f21"]))
        self.assertEqual('{"a":1,"b":[1,2]}', canonical_json({"b": [1, 2], "a": 1}))

    def test_the_request_has_the_uploaders_shape(self):
        server = _AckServer(["accept"])
        try:
            uploader = self._uploader(server)
            uploader.append(_event())
            result = uploader.upload_once()
            body, headers = server.bodies[0]
            self.assertEqual({"batch_id", "protocol_version", "telemetry_schema_version", "session_capability",
                              "client_instance_id", "events"}, set(body))
            self.assertEqual(("1", "1"), (body["protocol_version"], body["telemetry_schema_version"]))
            self.assertEqual(result.batch_id, body["batch_id"])
            self.assertEqual("application/json", headers["Accept"])
            self.assertNotIn("Cookie", headers)
            self.assertEqual(([], 1), (uploader.pending, result.acknowledged))
        finally:
            server.stop()

    def test_a_retry_of_the_same_pending_set_reuses_the_batch_id(self):
        server = _AckServer([503, "duplicate"])
        try:
            uploader = self._uploader(server)
            for sequence in range(3):
                uploader.append(_event(sequence=sequence))
            results = uploader.drain(sleep=lambda _seconds: None)
            self.assertEqual([503, 200], [item.http_status for item in results])
            self.assertEqual(results[0].batch_id, results[1].batch_id)
            self.assertEqual([], uploader.pending)  # duplicates count as delivered
        finally:
            server.stop()

    def test_acknowledged_rejected_and_retryable_ids_are_handled_like_the_spool(self):
        server = _AckServer(["split", "accept"])
        try:
            uploader = self._uploader(server)
            for sequence in range(4):
                uploader.append(_event(sequence=sequence))
            first = uploader.upload_once()
            self.assertEqual((1, 1, 2, {"PRIVACY_BLOCKED": 1}),
                             (first.acknowledged, first.rejected, first.retryable, first.rejected_reasons))
            self.assertEqual(2, len(uploader.pending))
            uploader.upload_once()
            self.assertEqual(([], 3, 1), (uploader.pending, len(uploader.acknowledged_ids), len(uploader.rejected_ids)))
        finally:
            server.stop()

    def test_401_stops_and_other_failures_keep_everything(self):
        for script, revoked in (([401], True), ([500], False), (["garbage"], False)):
            server = _AckServer(script)
            try:
                uploader = self._uploader(server)
                uploader.append(_event())
                result = uploader.upload_once()
                self.assertEqual(revoked, uploader.revoked, script)
                self.assertEqual(1, len(uploader.pending), script)
                self.assertEqual(0 if revoked else 1, result.retryable, script)
            finally:
                server.stop()
        uploader = ReplayUploader(base_url="http://127.0.0.1:9", capability={}, client_instance_id="t")
        uploader.append(_event())
        self.assertTrue(uploader.upload_once().error.startswith("transport:"))

    def test_a_pass_takes_at_most_100_events_of_one_session(self):
        server = _AckServer(["accept"] * 3)
        try:
            uploader = self._uploader(server)
            for sequence in range(150):
                uploader.append(_event("s1", sequence))
            uploader.append(_event("s2", 1))
            sizes = [uploader.upload_once().events for _ in range(3)]
            self.assertEqual([100, 50, 1], sizes)
            self.assertEqual({"s2"}, {event["research_session_id"] for event in server.bodies[2][0]["events"]})
        finally:
            server.stop()


class FaultStepRuleTests(unittest.TestCase):
    def test_exactly_once_requires_every_sent_id_once_and_nothing_else(self):
        self.assertTrue(faults.exactly_once(["a", "b"], ["b", "a"])["exactly_once"])
        self.assertEqual(["a"], faults.exactly_once(["a", "a", "b"], ["a", "b"])["duplicates"])
        self.assertEqual(["b"], faults.exactly_once(["a"], ["a", "b"])["missing"])
        self.assertEqual(["c"], faults.exactly_once(["a", "c"], ["a"])["unexpected"])
        self.assertFalse(faults.exactly_once(["a"], ["a", "b"])["exactly_once"])


class OptInLayerTests(unittest.TestCase):
    def test_fault_steps_run_only_when_asked_for(self):
        self.assertEqual(STEP_ORDER, workflow._select_steps(None, None))
        self.assertEqual(STEP_ORDER[STEP_ORDER.index("bootstrap"):], workflow._select_steps(None, "bootstrap"))
        self.assertEqual(["bootstrap", "fault_lost_ack"], workflow._select_steps("fault_lost_ack,bootstrap", None))
        with self.assertRaises(workflow.WorkflowError):
            workflow._select_steps("fault_nonexistent", None)

    def test_the_faults_layer_is_opt_in_and_judged_by_its_own_steps(self):
        self.assertNotIn("faults", suite.plan_layers("all"))
        self.assertEqual(("faults",), suite.plan_layers("faults"))
        self.assertEqual(prereqs.LAYER_REQUIREMENTS["backend"], prereqs.LAYER_REQUIREMENTS["faults"])
        self.assertEqual(faults.FAULT_STEP_ORDER, list(suite.LAYER_STEP_SETS["faults"])[-3:])
        self.assertIn("bootstrap", suite.LAYER_STEP_SETS["faults"])
        self.assertNotIn("send_message", suite.LAYER_STEP_SETS["faults"])

    def test_a_failed_fault_step_fails_the_layer(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            steps = [{"id": step, "status": "PASS"} for step in suite.LAYER_STEP_SETS["faults"]]
            steps[-1]["status"] = "FAIL"
            (Path(tmp) / "report.json").write_text(json.dumps({"steps": steps}))
            self.assertEqual("FAIL", suite.layer_outcome(Path(tmp), step_id=None, rc=1,
                                                         step_ids=suite.LAYER_STEP_SETS["faults"])[0])
            steps[-1]["status"] = "PASS"
            (Path(tmp) / "report.json").write_text(json.dumps({"steps": steps}))
            self.assertEqual("PASS", suite.layer_outcome(Path(tmp), step_id=None, rc=0,
                                                         step_ids=suite.LAYER_STEP_SETS["faults"])[0])


class PluginHopTests(unittest.TestCase):
    def test_off_by_default_the_plugin_talks_to_the_backend_directly(self):
        scenario = load_scenario()
        self.assertEqual(0, scenario.stack.fault_proxy_port)
        with PluginHop(scenario) as hop:
            self.assertIsNone(hop.proxy)
            self.assertEqual(scenario.base_url, hop.url)

    def test_on_it_listens_on_its_port_and_forwards_to_base_url(self):
        import socket

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        scenario = load_scenario(overrides=[f"stack.fault_proxy_port={port}"])
        with PluginHop(scenario) as hop:
            self.assertEqual(f"http://127.0.0.1:{port}", hop.url)
            self.assertEqual((scenario.base_url.split("//")[1].split(":")[0], scenario.stack.backend_port),
                             (hop.proxy.upstream_host, hop.proxy.upstream_port))
        self.assertIsNone(hop.proxy)

    def test_the_hop_port_must_be_free_of_the_stack_ports(self):
        with self.assertRaises(ScenarioError):
            load_scenario(overrides=["stack.fault_proxy_port=28008"])
        with self.assertRaises(ScenarioError):
            load_scenario(overrides=["stack.fault_proxy_port=70000"])


if __name__ == "__main__":
    unittest.main()
