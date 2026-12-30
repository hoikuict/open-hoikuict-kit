"""Offline simulation. No SSH process, HTTP listener or application."""

import sys
import tempfile
import threading
import unittest
from email.message import Message
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

PROJECT = Path(__file__).resolve().parents[1]
if sys.platform.startswith("linux"):
    # Never import the operator's hostname or .env. The storage format binds
    # all generations to this synthetic build, unrelated to any deployment.
    fixture = ModuleType("kit")
    fixture.ROOT = PROJECT
    fixture.APP = PROJECT / "app"
    fixture.BUILD = "0" * 40
    fixture.DB = "sample.db"
    fixture.ENV = ".env.g5s"
    fixture.new_pair_alerts = lambda: None
    with patch.object(sys, "path", [str(PROJECT), *sys.path]), patch.dict(sys.modules, kit=fixture):
        for dependency in ("twin", "twin_store", "auto_store", "duo_node", "auto_pair", "duo_gate"):
            sys.modules.pop(dependency, None)
        import twin
        from pair_alert import PairAlerts


@unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux file locks and /proc")
class TwinTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        # Use short byte strings instead of application archives in protocol tests.
        for item in (
            patch.object(twin.Store, "_inspect", return_value={"messages": 0, "attachments": 0}),
            patch.object(twin, "record"),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.a, self.b = [self.load(n) for n in "ab"]
        for node in (self.a, self.b):
            node.store.seed(b"initial")

    def load(self, role):
        with patch.object(twin, "ROOT", self.root / role):
            return twin.Pair(role, None)

    def exchange(self):
        with self.a.lock, self.b.lock:
            reply = self.b.receive(self.a.packet())
            self.a.reconcile(reply, False)

    def tick(self, node, now):
        # One watchdog iteration, without starting an application process.
        with (
            patch.object(node.end, "wait", side_effect=[False, True]),
            patch.object(twin.time, "monotonic", return_value=now),
            patch.object(twin.threading, "Thread") as warm,
        ):
            node.watch()
            return warm

    def enable_alerts(self):
        factory = patch.object(twin.kit, "new_pair_alerts", PairAlerts, create=True)
        factory.start()
        self.addCleanup(factory.stop)
        self.a, self.b = [self.load(n) for n in "ab"]

    def test_controller_rejects_nonlocal_binding_and_ambiguous_requests(self):
        # Do not create a socket. Simulate parsed headers on the internal adapter.
        with self.assertRaises(ValueError):
            twin.ThreadingHTTPServer(("node-b.example.invalid", 18181), twin.Handler)
        for host, method, fields in (
            ("other.example.invalid", "POST", []),
            ("127.0.0.1:18181", "GET", [("Content-Length", "1")]),
            ("127.0.0.1:18181", "POST", [("Content-Length", "0"), ("Content-Length", "0")]),
            ("127.0.0.1:18181", "POST", [("Transfer-Encoding", "chunked")]),
            ("127.0.0.1:18181", "POST", [("Content-Length", str(6 * 1024 * 1024 + 1))]),
        ):
            with self.subTest(host=host, method=method, fields=fields):
                request = Mock(path="/", command=method, headers=Message())
                request.server.server_port = 18181
                request.headers["Host"] = host
                for name, value in fields:
                    request.headers[name] = value
                twin.Handler.route(request)
                request.send_error.assert_called_once_with(400)
                request.rfile.read.assert_not_called()
                request.server.pair.relay.assert_not_called()

    def test_legacy_pair_never_adds_alert_fields(self):
        self.exchange()
        self.assertIsNone(self.a.alerts)
        self.assertNotIn("mirrored", self.a.packet())
        self.tick(self.a, self.a.seen + twin.QUIET + 1)
        self.a.app = Mock()
        with self.a.lock:
            self.a.app.ask.return_value = {
                "state": dict(blob=twin.encode(b"initial"), sha=twin.digest(b"initial"))
            }
            self.a.local({"method": "GET"})
        self.a.app.ask.assert_called_once_with("relay", method="GET")

    def test_standby_waits_for_serving_heartbeat(self):
        self.exchange()
        self.a.app = Mock()
        self.assertTrue(self.a.sample["accepting"])
        self.assertFalse(self.b.sample["accepting"])
        self.exchange()
        self.assertTrue(self.b.sample["accepting"])

    def test_first_connection_and_routine_save_are_not_outages(self):
        self.enable_alerts()
        for node in (self.a, self.b):
            self.tick(node, 1000)
            self.assertEqual(node.alerts.kind, "normal")
        self.exchange()
        self.a.app = Mock()
        self.a.store.save(b"routine")
        self.assertFalse(self.a.sample["mirrored"])
        self.exchange()
        self.exchange()
        for node in (self.a, self.b):
            self.assertTrue(node.sample["mirrored"])
            self.assertEqual(node.alerts.kind, "normal")

    def test_alerts_follow_survivor_and_confirm_rejoin_both_ways(self):
        self.enable_alerts()
        self.exchange()
        for name, lost in (("b", "a"), ("a", "b")):
            survivor = getattr(self, name)
            self.tick(survivor, survivor.seen + twin.QUIET - 0.01)
            self.assertEqual(survivor.alerts.kind, "normal")
            self.tick(survivor, survivor.seen + twin.QUIET + 0.01)
            self.assertEqual(survivor.alerts.kind, "lost")
            self.assertEqual(survivor.active, name)
            survivor.app = Mock()
            item = ("offline-" + name).encode()
            snapshot = dict(blob=twin.encode(item), sha=twin.digest(item))
            survivor.app.ask.side_effect = [{"state": snapshot}, {"state": snapshot}]
            with survivor.lock:
                survivor.local({"method": "GET"})
            status = survivor.app.ask.call_args.kwargs["ha_status"]
            self.assertEqual((status["node"], status["kind"]), (name, "lost"))
            setattr(self, lost, self.load(lost))
            # A returning node may have caught up but not reported matching
            # active/mirrored state in its first packet.
            self.exchange()
            if name == "b":
                # B selects the owner before A has reported the new tip.
                self.assertEqual(survivor.alerts.kind, "sync")
            self.exchange()
            self.assertEqual(survivor.alerts.kind, "ok")
            standby = getattr(self, lost)
            self.assertEqual(standby.store.data(), item)
            self.assertTrue(standby.sample["mirrored"])
            self.assertTrue(survivor.sample["mirrored"])
            self.assertEqual(standby.alerts.kind, "normal")
            # A forwarded request uses the active controller's facts.
            standby.queue["id"] = {"request": {"method": "GET", "ha_status": {"kind": "lost"}}}
            survivor.app.ask.reset_mock()
            self.exchange()
            status = survivor.app.ask.call_args.kwargs["ha_status"]
            self.assertEqual((status["node"], status["kind"]), (name, "ok"))

    def test_recovery_waits_for_remote_confirmation_and_single_owner(self):
        self.enable_alerts()
        self.exchange()
        self.a.app = Mock()
        self.a.app.p.poll.return_value = None
        self.tick(self.a, self.a.seen + twin.QUIET + 1)
        self.assertEqual(self.a.alerts.kind, "lost")
        with self.a.lock:
            reply = self.b.packet()
            self.assertTrue(reply["mirrored"])
            for change in ({"mirrored": False}, {"serving": True}):
                self.a.reconcile({**reply, **change}, False)
                self.assertEqual(self.a.alerts.kind, "sync")
            self.a.reconcile(reply, False)
            self.assertEqual(self.a.alerts.kind, "ok")

    def test_cold_start_waits_for_peer(self):
        for node in (self.a, self.b):
            self.tick(node, 1000).assert_not_called()
            self.assertIsNone(node.active)
            self.assertFalse(node.sample["mirrored"])

    def test_election_on_each_outage_and_rejoin_with_new_data(self):
        self.exchange()
        for survivor_name, lost in (("b", "a"), ("a", "b")):
            survivor = getattr(self, survivor_name)
            self.assertEqual(survivor.active, lost)
            self.tick(survivor, survivor.seen + twin.QUIET + 1).assert_called_once()
            self.assertEqual(survivor.active, survivor.me)
            self.assertFalse(survivor.connected)
            item = ("offline-" + survivor.me).encode()
            survivor.store.save(item)
            setattr(self, lost, self.load(lost))
            self.exchange()
            self.exchange()
            for node in (self.a, self.b):
                self.assertEqual(node.active, survivor.me)
                self.assertEqual(node.store.data(), item)
                self.assertTrue(node.sample["mirrored"])

    def test_divergent_heads_frozen_and_preserved_after_restart(self):
        self.exchange()
        for node in (self.a, self.b):
            self.tick(node, node.seen + twin.QUIET + 1)
            node.store.save(node.me.encode())
        self.exchange()
        for node in (self.a, self.b):
            self.assertIsNone(node.active)
            recovered = self.load(node.me).store
            self.assertEqual(recovered.data(), node.me.encode())
            self.assertTrue(recovered.blocked)
            for blob in (b"a", b"b"):
                path = recovered.root / (twin.digest(blob) + ".zip")
                self.assertEqual(path.read_bytes(), blob)
            with self.assertRaises(ValueError):
                recovered.save(b"overwrite")

    def test_no_idle_restart_and_no_probe_writes(self):
        node = self.a
        node.active = node.me
        node.app = Mock()
        node.app.p.poll.return_value = None
        node.probe_due = twin.PROBE_INTERVAL
        old_head = node.store.tip
        for second in range(1, 91):
            self.tick(node, second).assert_not_called()
        self.assertEqual(node.app.ask.call_count, 6)
        node.app.ask.assert_called_with("probe", limit=3)
        node.app.close.assert_not_called()
        self.assertEqual(node.store.tip, old_head)

    def test_failed_probe_discards_worker(self):
        node = self.a
        node.active = node.me
        worker = node.app = Mock()
        worker.p.poll.return_value = None
        worker.ask.side_effect = twin.LinkError()
        self.tick(node, 1).assert_called_once()
        worker.close.assert_called_once()
        self.assertIsNone(node.app)
        self.assertEqual(node.store.data(), b"initial")

    def test_invalid_replica_cannot_advance_head(self):
        self.a.store.save(b"new")
        with self.assertRaises(ValueError):
            self.b.store.adopt(self.a.store.chain, b"bad")
        self.assertEqual(self.load("b").store.data(), b"initial")

    def test_peer_requires_pinned_keys_without_agent_or_forwarding(self):
        for filename in ("peer", "known_hosts", "host"):
            path = self.root / filename
            path.write_text("demo@node-b.example.invalid")
            path.chmod(0o600)
        with patch.object(twin, "ROOT", self.root), patch.object(twin, "Pipe") as pipe:
            twin.peer_link()
            argv = pipe.call_args.args[0]
            self.assertEqual(argv[-1], twin.PROTO)
            for arg in (
                "StrictHostKeyChecking=yes",
                "IdentitiesOnly=yes",
                "IdentityAgent=none",
                "ClearAllForwardings=yes",
                "HostKeyAlgorithms=ssh-ed25519",
                "BatchMode=yes",
            ):
                self.assertIn(arg, argv)
            pipe.reset_mock()
            (self.root / "peer").chmod(0o644)
            with self.assertRaises(ValueError):
                twin.peer_link()
            (self.root / "peer").chmod(0o600)
            (self.root / "host").write_text("-bad@node-b.example.invalid")
            with self.assertRaises(ValueError):
                twin.peer_link()
            pipe.assert_not_called()

    def test_invalid_fork_frame_still_blocks_both_local_and_restart_writes(self):
        self.exchange()
        self.a.store.save(b"a")
        self.b.store.save(b"b")
        self.b.app = Mock()
        request = self.a.packet()
        request["blob"] = "!"
        with self.b.lock:
            self.b.receive(request)
        self.assertIsNone(self.b.app)
        self.assertIsNone(self.b.active)
        self.assertTrue(self.load("b").store.blocked)
        self.assertEqual(self.b.store.data(), b"b")

    def test_disconnected_dial_does_not_block_local_requests(self):
        node = self.a
        node.active = "a"
        pending, finish = threading.Event(), threading.Event()
        link = Mock()

        def stalled(action, **opts):
            pending.set()
            finish.wait(3)
            raise twin.LinkError()

        link.ask.side_effect = stalled
        with patch.object(twin, "peer_link", return_value=link):
            thread = threading.Thread(target=node.dial, daemon=True)
            thread.start()
            try:
                self.assertTrue(pending.wait(1))
                self.assertTrue(node.lock.acquire(timeout=0.2))
                try:
                    self.assertFalse(node.connected)
                    self.assertIsNone(node.seen)
                    self.assertEqual(node.active, "a")
                    link.ask.assert_called_once_with("ready", limit=5, protocol=twin.PROTO)
                finally:
                    node.lock.release()
            finally:
                node.end.set()
                finish.set()
                thread.join(2)
        link.close.assert_called_once()
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
