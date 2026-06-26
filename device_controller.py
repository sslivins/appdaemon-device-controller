"""DeviceController - single-writer arbitration app for on/off devices.

Feature apps never call ``turn_off`` directly on a managed device. Instead they
ask this controller (via :class:`home_lib.ControllerClient`) to place **holds**
("keep it on") and **off-requests** ("turn it off at time T, valid until U").
This app owns the actual HA service calls so conflicting intents from multiple
apps resolve in exactly one place.

Decision logic lives in the pure :class:`home_lib.ControllerCore`; this app only
wires that core to AppDaemon: timers, HA service calls, JSON persistence, a lock,
and a health sensor.
"""
import json
import os
import threading
import time
import uuid

import hassapi as hass

from home_lib import ControllerCore


class DeviceController(hass.Hass):
    def initialize(self):
        self.lock = threading.RLock()
        self.state_path = self.args.get(
            "state_path", os.path.join(os.path.dirname(__file__), "state.json")
        )
        self.catchup_max_age = int(self.args.get("catchup_max_age_seconds", 1800))
        self.health_entity = self.args.get(
            "health_entity", "sensor.light_controller_health"
        )
        self._wakeup_handle = None

        self.core = self._load_state()

        # Reconcile freshly-loaded state, then apply any catch-up offs for
        # devices that are still ON and whose off is recent enough to trust.
        now = self._now()
        catchup = self.core.load_cleanup(
            now, catchup_max_age=self.catchup_max_age, drop_indefinite_holds=True
        )
        self._persist()
        for device in catchup:
            if self._is_on(device):
                self.log("catch-up off for %s (missed during downtime)" % device)
                self._do_turn_off(device)
                with self.lock:
                    self.core.clear_offs_for(device)
            else:
                with self.lock:
                    self.core.clear_offs_for(device)
        self._persist()

        self._reschedule()
        self._publish_health("ok")
        # Periodic heartbeat so a wedged controller is visible in HA.
        self.run_every(self._heartbeat, "now+60", 60)
        self.log("DeviceController initialized (state=%s)" % self.state_path)

    # ------------------------------------------------------------------ #
    # Public API (called in-process by ControllerClient via get_app)
    # ------------------------------------------------------------------ #
    def api_turn_on(self, device, **kwargs):
        self._do_turn_on(device, **kwargs)

    def api_hold(self, device, hold_id, until=None, source=None):
        with self.lock:
            self.core.place_hold(device, hold_id, until)
            self._persist()
        self.log("hold+ %s id=%s until=%s src=%s" % (device, hold_id, until, source))
        self._reschedule()

    def api_release(self, device, hold_id):
        with self.lock:
            self.core.release_hold(device, hold_id)
            self._persist()
        self.log("hold- %s id=%s" % (device, hold_id))
        self._evaluate()

    def api_schedule_off(self, device, request_id, delay, valid_for=None, source=None):
        at = self._now() + float(delay)
        self._place_off(device, request_id, at, valid_for, source)

    def api_request_off(self, device, request_id, valid_for=None, source=None):
        self._place_off(device, request_id, self._now(), valid_for, source)

    def api_cancel_off(self, device, request_id):
        with self.lock:
            self.core.cancel_off(device, request_id)
            self._persist()
        self.log("off- %s id=%s" % (device, request_id))
        self._reschedule()

    def api_is_held(self, device):
        with self.lock:
            return self.core.is_held(device, self._now())

    def api_force_off(self, device):
        """Unconditional override: clear all holds/offs for the device and turn
        it off now. Used by the nightly failsafe."""
        with self.lock:
            self.core.clear_offs_for(device)
            self.core.holds.pop(device, None)
            self._persist()
        self.log("force-off %s (override; holds+offs cleared)" % device)
        if self._is_on(device):
            self._do_turn_off(device)
        self._reschedule()

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #
    def _place_off(self, device, request_id, at, valid_for, source):
        valid_until = None if valid_for is None else at + float(valid_for)
        with self.lock:
            self.core.place_off(device, request_id, at, valid_until)
            self._persist()
        self.log("off+ %s id=%s at=%s ttl=%s src=%s"
                 % (device, request_id, at, valid_for, source))
        self._evaluate()

    def _evaluate(self):
        """Apply any due offs now, then reschedule the next wakeup.

        Decision happens under the lock; HA service calls happen outside it.
        """
        now = self._now()
        with self.lock:
            self.core.prune_holds(now)
            self.core.prune_stale_offs(now)
            due = self.core.due_offs(now)
        for device in due:
            if self._is_on(device):
                self._do_turn_off(device)
            with self.lock:
                self.core.clear_offs_for(device)
        if due:
            self._persist()
        self._reschedule()

    def _on_wakeup(self, kwargs):
        self._wakeup_handle = None
        self._evaluate()

    def _reschedule(self):
        with self.lock:
            nxt = self.core.next_wakeup(self._now())
        if self._wakeup_handle is not None:
            try:
                self.cancel_timer(self._wakeup_handle)
            except Exception:  # noqa: BLE001
                pass
            self._wakeup_handle = None
        if nxt is None:
            return
        delay = max(1.0, nxt - self._now())
        self._wakeup_handle = self.run_in(self._on_wakeup, delay)

    # ------- HA service calls (must be outside the lock) ------- #
    def _do_turn_on(self, device, **kwargs):
        self.turn_on(device, **kwargs)

    def _do_turn_off(self, device):
        self.log("OFF -> %s" % device)
        self.turn_off(device)

    def _is_on(self, device):
        return self.get_state(device) == "on"

    # ------- persistence ------- #
    def _load_state(self):
        try:
            with open(self.state_path, "r") as f:
                return ControllerCore.from_dict(json.load(f))
        except FileNotFoundError:
            return ControllerCore()
        except Exception as e:  # noqa: BLE001
            self.log("state load failed (%s); starting fresh" % e, level="WARNING")
            return ControllerCore()

    def _persist(self):
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.core.to_dict(), f)
            os.replace(tmp, self.state_path)
        except Exception as e:  # noqa: BLE001
            self.log("state persist failed: %s" % e, level="ERROR")

    # ------- health ------- #
    def _heartbeat(self, kwargs):
        self._publish_health("ok")

    def _publish_health(self, status):
        with self.lock:
            n_holds = sum(len(h) for h in self.core.holds.values())
            n_offs = sum(len(o) for o in self.core.offs.values())
        try:
            self.set_state(
                self.health_entity,
                state=status,
                attributes={
                    "holds": n_holds,
                    "pending_offs": n_offs,
                    "last_heartbeat": int(self._now()),
                },
            )
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _now():
        return time.time()
