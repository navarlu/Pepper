"""Offline regression checks for Pepper's onboard scripts and tablet boxes."""
import importlib.util
import sys
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
CTU = "demo_czc-10cb16/behavior_1"


def load_box(package, name):
    path = ROOT / "robot/onboard" / package / "behavior_1/behavior.xar"
    box = ET.parse(path).find(".//{*}Box[@name='%s']" % name)
    namespace = {"GeneratedClass": object}
    exec(box.find("{*}script/{*}content").text, namespace)
    instance = namespace["MyClass"]()
    instance.session = Mock()
    instance.logger = Mock()
    instance.packageUid = Mock(return_value=CTU.split("/")[0])
    instance.onSuccess = Mock()
    instance.onFailure = Mock()
    instance.onLoad()
    return instance


class BootTests(unittest.TestCase):
    def test_bridge_only_acknowledges_full_charge(self):
        with patch.object(sys, "path", [str(ROOT / "robot/src")] + sys.path), \
                patch.dict(sys.modules, {"qi": Mock()}):
            import bridge
        manager = Mock()
        full = dict(message="My battery is now fully charged.", severity="info",
                    removeOnRead=True, id=2)
        manager.notifications.return_value.value.return_value = [
            list(full.items()), dict(full, id=3, severity="error"),
            dict(full, id=4, message="Low battery"), dict(full, id=5, removeOnRead=False),
        ]
        bridge._acknowledge_full_charge(manager)
        manager.remove.assert_called_once_with(2, _async=True)

    def test_ctu_boot_focus_and_repeated_presses(self):
        box = load_box("ctu_demo_pkg", "Show App")
        memory, tablet = Mock(), Mock()
        callbacks = {}

        def subscribe(event):
            sub = Mock()
            sub.signal.connect.side_effect = lambda fn: callbacks.update({event: fn})
            return sub

        memory.subscriber.side_effect = subscribe
        memory.getData.return_value = CTU
        box.session().service.side_effect = {"ALMemory": memory, "ALTabletService": tablet}.get
        box.onInput_onStart()
        callbacks["AutonomousLife/FocusedActivity"](CTU)
        callbacks["LeftBumperPressed"](1)
        callbacks["LeftBumperPressed"](0)
        callbacks["RightBumperPressed"](1)
        self.assertEqual(tablet.showWebview.call_count, 4)
        tablet.loadApplication.side_effect = [RuntimeError("unavailable"), True]
        callbacks["LeftBumperPressed"](1)
        callbacks["LeftBumperPressed"](1)
        self.assertEqual(tablet.showWebview.call_count, 5)
        memory.getData.return_value = "other"
        callbacks["RightBumperPressed"](1)
        box.onUnload()
        callbacks["AutonomousLife/FocusedActivity"](CTU)
        self.assertEqual(tablet.loadApplication.call_count, 6)

    def test_receptionist_can_retry_until_unloaded(self):
        box = load_box("fel_receptionist_pkg", "Receptionist")
        box.life = Mock()
        for value in (1, 0, 1):
            box.bumper(value)
        box.onUnload()
        box.bumper(1)
        self.assertEqual(box.life.switchFocus.call_args_list, [call(CTU, _async=True)] * 2)


class StartupTests(unittest.TestCase):
    def setUp(self):
        path = ROOT / "tools/pepper-safe-startup/package/safe_startup_onboard.py"
        spec = importlib.util.spec_from_file_location("startup", path)
        self.startup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.startup)

    def test_acknowledge_after_diagnostics_and_wait_before_restoring_volume(self):
        session, audio, motion, life, posture, diagnosis = [Mock() for _ in range(6)]
        self.startup.connect_session = Mock(return_value=session)
        self.startup.wait_service = Mock(side_effect=[audio, motion, life, posture, diagnosis])
        audio.getOutputVolume.return_value.value.side_effect = [0, 60]
        life.getState.return_value.value.return_value = "disabled"
        life.getAutonomousAbilityEnabled.return_value.value.return_value = False
        motion.getDiagnosisEffectEnabled.return_value.value.return_value = False
        motion.robotIsWakeUp.return_value.value.return_value = True
        posture.getPosture.return_value.value.return_value = "StandInit"
        events = Mock()
        audio.setOutputVolume = events.volume
        diagnosis.getActiveDiagnosis = events.diagnose
        self.startup.acknowledge_boot_laser = events.acknowledge
        with patch.object(self.startup.time, "sleep", events.wait):
            self.startup.run_safe_startup()
        self.assertEqual(events.method_calls, [
            call.volume(0, _async=True), call.diagnose(_async=True),
            call.wait(35.0), call.acknowledge(session), call.volume(60, _async=True),
        ])

    def test_restore_even_when_motion_service_fails(self):
        audio, session = Mock(), Mock()
        audio.getOutputVolume.return_value.value.side_effect = [0, 60]
        self.startup.connect_session = Mock(return_value=session)
        self.startup.wait_service = Mock(side_effect=[audio, RuntimeError("no motion")])
        self.startup.acknowledge_boot_laser = Mock()
        with patch.object(self.startup.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "no motion"):
                self.startup.run_safe_startup()
        sleep.assert_called_once_with(35.0)
        self.startup.acknowledge_boot_laser.assert_not_called()
        self.assertEqual(audio.setOutputVolume.call_args_list,
                         [call(0, _async=True), call(60, _async=True)])
        session.close.assert_called_once()

    def test_only_known_laser_alert_is_acknowledged(self):
        manager = Mock()
        session = Mock()
        session.service.return_value.value.return_value = manager
        manager.notifications.return_value.value.return_value = [
            {"id": 1, "severity": "error", "message": "Error 713: different device"},
            [["id", 7], ["severity", "error"], ["message", self.startup.LASER_BOOT_MESSAGE]],
            {"id": 8, "severity": "error", "message": "Overheating"},
        ]
        with self.assertLogs(level="WARNING"):
            self.startup.acknowledge_boot_laser(session)
        manager.remove.assert_called_once_with(7, _async=True)


if __name__ == "__main__":
    unittest.main()
