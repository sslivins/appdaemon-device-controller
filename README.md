# appdaemon-device-controller

An [AppDaemon](https://appdaemon.readthedocs.io/) app that acts as the
**single-writer arbitration layer** for on/off devices (lights, switches) shared
by several automation apps.

> Personal project, shared as-is.

## How it works

Feature apps never call `turn_off` directly on a managed device. Instead they ask
this controller (via `home_lib.ControllerClient`) to place:

- **holds** - "keep this device on" (e.g. someone is still outside), and
- **off-requests** - "turn this device off at time T, valid until U".

This app owns the actual Home Assistant service calls, so conflicting intents
from multiple apps resolve in exactly one place: a device turns off only when an
off-request is due *and* still valid *and* no holds remain.

The decision logic itself lives in the pure, unit-tested
`home_lib.ControllerCore`; this app just wires that core to AppDaemon - timers,
HA service calls, JSON persistence (so holds/offs survive a restart), a lock, and
a health sensor.

## Dependencies

Requires the shared library
[`appdaemon-home-lib`](https://github.com/sslivins/appdaemon-home-lib) deployed
as a global module (`from home_lib import ControllerCore`).

## Deploy

```sh
cd conf/apps
git clone https://github.com/sslivins/appdaemon-device-controller device_controller
```

Adjust `device_controller.yaml` (state path, catch-up window, health entity) to
your setup.
