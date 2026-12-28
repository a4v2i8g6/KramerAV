"""Device identification and live video routing for Protocol 3000 matrices."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from datetime import datetime, timezone

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_COMMAND_FAMILY,
    CONF_INPUTS,
    CONF_OUTPUTS,
    CONF_PROFILE_MODE,
    PROFILE_GENERIC,
    CONF_POLL_INTERVAL,
    CONF_TRANSPORT,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    FAMILY_AUTO,
    FAMILY_ROUTE,
    FAMILY_VID,
    FAMILY_X_ROUTE,
    TRANSPORT_TCP,
)
from .profiles import VPProfile, profile_for_model
from .capabilities import ControlSpec, candidate_controls
from .presets import parse_saved_presets, parse_recalled_preset
from .protocol import (
    KramerClient,
    KramerConnectionError,
    KramerError,
    KramerMessage,
    SignalId,
    parse_io_count,
    parse_route,
    parse_signals_list,
    parse_x_route,
)

_LOGGER = logging.getLogger(__name__)


class KramerCoordinator(DataUpdateCoordinator[dict[int, int]]):
    """One coordinator per Kramer device; one select entity per output."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.entry = entry
        self.inputs = int(entry.data[CONF_INPUTS])
        self.outputs = int(entry.data[CONF_OUTPUTS])
        self.model = "Kramer Protocol 3000"
        self.protocol_version = ""
        self.firmware_version = ""
        self.family = entry.data[CONF_COMMAND_FAMILY]
        self.profile: VPProfile | None = None
        self.capabilities: dict[str, ControlSpec] = {}
        self.control_values: dict[str, int] = {}
        self.saved_presets: tuple[int, ...] = ()
        self.audio_inputs = 0
        self.audio_outputs = 0
        self.audio_routes: dict[int, int] = {}
        self.last_success: str | None = None
        self.last_error: str | None = None
        self.last_failure: str | None = None
        self.last_recovery: str | None = None
        self.last_poll_duration_ms: int | None = None
        self.poll_success_count = 0
        self.poll_failure_count = 0
        self.consecutive_poll_failures = 0
        self._device_responding = False
        # Extended Protocol 3000 uses typed signal IDs, not contiguous port numbers.
        self.x_inputs: list[SignalId] = []
        self.x_outputs: list[SignalId] = []
        self._x_input_index: dict[SignalId, int] = {}
        self._x_output_index: dict[SignalId, int] = {}
        self.client = KramerClient(
            entry.data["host"],
            int(entry.data["port"]),
            entry.data.get(CONF_TRANSPORT, TRANSPORT_TCP),
            on_message=self._handle_message,
            on_disconnect=self._handle_disconnect,
        )
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=int(entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL))),
        )

    async def async_initialize(self) -> None:
        """Discover identity and matrix capabilities using read-only queries."""
        await self.client.connect()
        model = await self.client.command("MODEL?")
        if not model.payload or model.command != "MODEL":
            raise KramerConnectionError("Device did not return a Protocol 3000 model")
        self.model = model.payload

        try:
            version = await self.client.command("PROT-VER?")
            self.protocol_version = version.payload
        except KramerError:
            _LOGGER.debug("PROT-VER? unavailable for %s", self.model)

        try:
            version = await self.client.command("VERSION?")
            self.firmware_version = version.payload
        except KramerError:
            _LOGGER.debug("VERSION? unavailable for %s", self.model)

        if self.family in (FAMILY_AUTO, FAMILY_X_ROUTE):
            await self._discover_extended_routing()

        # A matching VP profile must be verified by a read-only route query.
        # Never silently assume generic 1-based numbering for a known VP model.
        if (self.family in (FAMILY_AUTO, FAMILY_ROUTE)
                and self.entry.data.get(CONF_PROFILE_MODE, "auto") != PROFILE_GENERIC):
            profile = profile_for_model(self.model)
            if profile is not None:
                await self._activate_vp_profile(profile)

        if self.family != FAMILY_X_ROUTE and self.profile is None:
            if not self.inputs or not self.outputs:
                try:
                    count_msg = await self.client.command("INFO-IO?")
                    counts = parse_io_count(count_msg)
                    if counts:
                        if not self.inputs:
                            self.inputs = counts[0]
                        if not self.outputs:
                            self.outputs = counts[1]
                except KramerError:
                    _LOGGER.debug("INFO-IO? unavailable for %s", self.model)

            if not (1 <= self.inputs <= 256 and 1 <= self.outputs <= 256):
                raise KramerConnectionError(
                    "Unable to detect input/output count. Re-add this device with manual input/output counts."
                )

            if self.family == FAMILY_AUTO:
                for family in (FAMILY_ROUTE, FAMILY_VID):
                    try:
                        response = await self.client.command(
                            self._query(family, 1),
                            matcher=lambda msg, f=family: 1 in parse_route(msg, f),
                        )
                        if 1 in parse_route(response, family):
                            self.family = family
                            break
                    except KramerError:
                        continue
                if self.family == FAMILY_AUTO:
                    raise KramerConnectionError(
                        "No supported routing query (X-ROUTE?/ROUTE?/VID?). "
                        "Select a command family manually or provide a device-specific profile."
                    )
        await self._discover_audio_routing()
        await self._discover_controls()
        await self._discover_presets()
        _LOGGER.info(
            "Kramer %s connected over %s; %d inputs, %d outputs; routing family %s",
            self.model,
            self.client.transport,
            self.inputs,
            self.outputs,
            self.family,
        )

    @property
    def device_responding(self) -> bool:
        """A successful full routing poll, not just an open UDP socket."""
        return self._device_responding and self.client.connected and self.last_update_success

    def _poll_succeeded(self, started: float) -> None:
        now = datetime.now(timezone.utc).isoformat()
        if self.consecutive_poll_failures:
            self.last_recovery = now
        self.poll_success_count += 1
        self.consecutive_poll_failures = 0
        self.last_poll_duration_ms = round((asyncio.get_running_loop().time() - started) * 1000)
        self.last_success = now
        self.last_error = None
        self._device_responding = True

    def _poll_failed(self, started: float, exc: Exception) -> None:
        self.poll_failure_count += 1
        self.consecutive_poll_failures += 1
        self.last_poll_duration_ms = round((asyncio.get_running_loop().time() - started) * 1000)
        self.last_failure = datetime.now(timezone.utc).isoformat()
        self.last_error = type(exc).__name__
        self._device_responding = False
        self.async_update_listeners()

    async def _discover_audio_routing(self) -> None:
        """Probe layer 2 only for generic ROUTE matrices, never a VP profile.

        VP and extended machines can use non-contiguous signal IDs or distinct
        physical audio ports; those need verified per-model mappings.
        """
        if self.family != FAMILY_ROUTE or self.profile is not None:
            return
        try:
            result = await self.client.command(
                "ROUTE? 2,1", timeout=1.5,
                matcher=lambda msg: 1 in parse_route(msg, FAMILY_ROUTE, layer=2))
            first = parse_route(result, FAMILY_ROUTE, layer=2).get(1)
            if first is None or not 0 <= first <= self.inputs:
                return
            self.audio_inputs = self.inputs
            self.audio_outputs = self.outputs
            self.audio_routes[1] = first
        except KramerError:
            _LOGGER.debug("Generic ROUTE layer 2 audio routing unavailable")

    async def async_set_audio_route(self, output: int, source: int) -> None:
        """Change a read-confirmed layer 2 audio route, without guessing ports."""
        if not 1 <= output <= self.audio_outputs or not 0 <= source <= self.audio_inputs:
            raise ValueError("Audio source/output outside discovered range")
        command = f"ROUTE 2,{output},{source}"
        reply = await self.client.command(
            command,
            matcher=lambda msg: parse_route(msg, FAMILY_ROUTE, layer=2).get(output) == source)
        if parse_route(reply, FAMILY_ROUTE, layer=2).get(output) != source:
            raise KramerError("Unconfirmed audio route")
        await self.async_request_refresh()

    async def _discover_controls(self) -> None:
        """Enable optional entities only after confirmed read-only queries.

        To limit unsupported-command timeouts, the first output is used as a
        capability probe for generic MUTE/VMUTE/VFRZ commands. If that fails,
        higher output numbers in that family are skipped.
        """
        rejected: set[str] = set()
        for spec in candidate_controls(self.model, self.outputs):
            if spec.command in rejected:
                continue
            try:
                response = await self.client.command(
                    spec.get_command(), matcher=lambda msg, s=spec: s.decode(msg) is not None,
                    timeout=1.5,
                )
                value = spec.decode(response)
                if value is None:
                    continue
            except KramerError as exc:
                rejected.add(spec.command)
                _LOGGER.debug("Optional control %s unavailable on %s: %s", spec.key, self.model, exc)
                continue
            self.capabilities[spec.key] = spec
            self.control_values[spec.key] = value
        _LOGGER.debug("Detected %d optional controls on %s: %s", len(self.capabilities),
                      self.model, list(self.capabilities))

    async def _discover_presets(self) -> None:
        """Probe stored presets; never create or overwrite presets at startup."""
        # VP-444's published command table has no preset commands.
        if self.model.strip().upper() in ("VP-444", "VP-440", "VP-440X"):
            return
        try:
            reply = await self.client.command(
                "PRST-LST?",
                matcher=lambda msg: parse_saved_presets(msg) is not None,
                timeout=1.5,
            )
            result = parse_saved_presets(reply)
            if result is not None:
                self.saved_presets = result
        except KramerError as exc:
            _LOGGER.debug("Preset list not supported by %s: %s", self.model, exc)

    async def async_recall_preset(self, preset: int) -> None:
        """Recall only a slot observed in the read-only saved-preset list."""
        if type(preset) is not int or preset not in self.saved_presets:
            raise ValueError(f"Preset {preset} was not confirmed as saved")
        reply = await self.client.command(
            f"PRST-RCL {preset}",
            matcher=lambda msg: parse_recalled_preset(msg) == preset,
        )
        if parse_recalled_preset(reply) != preset:
            raise KramerError("Device did not acknowledge the preset recall")
        await self.async_request_refresh()

    async def async_set_control(self, key: str, value: int) -> None:
        """Write only a previously verified capability with a valid value."""
        spec = self.capabilities[key]
        if not spec.accepts(value):
            raise ValueError(f"Invalid value for {key}: {value}")
        response = await self.client.command(
            spec.set_command(value), matcher=lambda msg: spec.decode(msg) == value
        )
        if spec.decode(response) != value:
            raise KramerError(f"No matching feedback for {key}")
        self.control_values[key] = value
        # A VP-444 can link blanking and freezing in hardware. Refresh both
        # command states after either write, without guessing their polarity.
        if key.startswith(("video_enabled_", "video_freeze_")):
            suffix = key.rsplit("_", 1)[-1]
            for related_key in (f"video_enabled_{suffix}", f"video_freeze_{suffix}"):
                peer = self.capabilities.get(related_key)
                if peer is None:
                    continue
                try:
                    feedback = await self.client.command(
                        peer.get_command(), timeout=1.5,
                        matcher=lambda msg, s=peer: s.decode(msg) is not None,
                    )
                    decoded = peer.decode(feedback)
                    if decoded is not None:
                        self.control_values[related_key] = decoded
                except (KramerError, OSError, asyncio.TimeoutError) as exc:
                    if related_key != key:
                        # Hardware may have changed the peer's state; do not
                        # display an old value as if it were confirmed.
                        self.control_values.pop(related_key, None)
                    _LOGGER.debug("Video state readback failed for %s: %s", related_key, exc)
        self.async_update_listeners()

    async def _activate_vp_profile(self, profile: VPProfile) -> None:
        """Verify the exact model's physical routing IDs without changing it."""
        if self.inputs not in (0, len(profile.input_ids)) or self.outputs not in (
            0, len(profile.output_ids)
        ):
            raise KramerConnectionError(
                f"{profile.model} profile expects {len(profile.input_ids)} inputs and "
                f"{len(profile.output_ids)} logical outputs. Use automatic counts "
                "(0), or select Generic profile mode for explicit overrides."
            )

        destination = profile.output_ids[0]
        try:
            response = await self.client.command(
                f"ROUTE? {profile.route_layer},{destination}",
                matcher=lambda msg: (
                    (routes := parse_route(msg, FAMILY_ROUTE, layer=profile.route_layer))
                    .get(destination) in profile.input_ids
                ),
            )
        except KramerError as exc:
            raise KramerConnectionError(
                f"The documented ROUTE query for {profile.model} was not confirmed: {exc}. "
                "Check firmware/manual or select Generic profile mode to use manual routing settings."
            ) from exc
        if parse_route(response, FAMILY_ROUTE, layer=profile.route_layer).get(destination) not in profile.input_ids:
            raise KramerConnectionError("Profile ROUTE query returned an unrecognized source")

        self.profile = profile
        self.inputs = len(profile.input_ids)
        self.outputs = len(profile.output_ids)
        self.family = FAMILY_ROUTE
        _LOGGER.info("Verified %s VP routing profile (layer %s)", profile.model, profile.route_layer)

    async def _discover_extended_routing(self) -> None:
        """Probe X-ROUTE read-only; do not assume every listed signal is routable."""
        try:
            reply = await self.client.command("SIGNALS-LIST?")
            signals = parse_signals_list(reply)
            inputs = [
                signal for signal in signals
                if signal.direction == "IN" and signal.signal_type == "VIDEO"
            ]
            outputs = [
                signal for signal in signals
                if signal.direction == "OUT" and signal.signal_type == "VIDEO"
            ]
            if not (1 <= len(inputs) <= 256 and 1 <= len(outputs) <= 256):
                raise KramerConnectionError("SIGNALS-LIST? returned no usable video input/output pairs")

            # Verify one actual X-ROUTE query before committing to this family.
            candidate_output = outputs[0]
            response = await self.client.command(
                f"X-ROUTE? {candidate_output}",
                matcher=lambda msg: (
                    (pair := parse_x_route(msg)) is not None
                    and pair[0] == candidate_output
                    and pair[1] in inputs
                ),
            )
            if parse_x_route(response) is None:
                raise KramerConnectionError("X-ROUTE? did not return a valid video crosspoint")
        except KramerError as exc:
            if self.family == FAMILY_X_ROUTE:
                raise KramerConnectionError(f"X-ROUTE unsupported or unavailable: {exc}") from exc
            _LOGGER.debug("Extended routing unavailable for %s: %s", self.model, exc)
            return

        self.x_inputs = inputs
        self.x_outputs = outputs
        self._x_input_index = {signal: index for index, signal in enumerate(inputs, 1)}
        self._x_output_index = {signal: index for index, signal in enumerate(outputs, 1)}
        self.inputs, self.outputs = len(inputs), len(outputs)
        self.family = FAMILY_X_ROUTE
        _LOGGER.debug(
            "Detected X-ROUTE with video inputs %s and outputs %s",
            [str(s) for s in inputs],
            [str(s) for s in outputs],
        )

    def _query(self, family: str, output: int) -> str:
        if family == FAMILY_X_ROUTE:
            return f"X-ROUTE? {self.x_outputs[output - 1]}"
        if family == FAMILY_ROUTE:
            if self.profile:
                return f"ROUTE? {self.profile.route_layer},{self.profile.output_ids[output - 1]}"
            return f"ROUTE? 1,{output}"
        return f"VID? {output}"

    def _routes_from_message(self, message: KramerMessage, family: str) -> dict[int, int]:
        if family == FAMILY_X_ROUTE:
            pair = parse_x_route(message)
            if pair is None:
                return {}
            destination, source = pair
            output = self._x_output_index.get(destination)
            input_id = self._x_input_index.get(source)
            if output is None or input_id is None:
                return {}
            return {output: input_id}
        if family == FAMILY_ROUTE and self.profile:
            physical = parse_route(message, family, layer=self.profile.route_layer)
            input_lookup = {port: number for number, port in enumerate(self.profile.input_ids, 1)}
            output_lookup = {port: number for number, port in enumerate(self.profile.output_ids, 1)}
            return {
                output_lookup[dest]: input_lookup[source]
                for dest, source in physical.items()
                if dest in output_lookup and source in input_lookup
            }
        return parse_route(message, family)

    def _handle_message(self, message: KramerMessage) -> None:
        if self.audio_outputs and self.family == FAMILY_ROUTE:
            audio = parse_route(message, FAMILY_ROUTE, layer=2)
            for output, source in audio.items():
                if 1 <= output <= self.audio_outputs and 0 <= source <= self.audio_inputs:
                    self.audio_routes[output] = source
                    self.async_update_listeners()
        updated = False
        for key, spec in self.capabilities.items():
            value = spec.decode(message)
            if value is not None and self.control_values.get(key) != value:
                self.control_values[key] = value
                updated = True
        if updated:
            self.async_update_listeners()
        if self.family not in (FAMILY_ROUTE, FAMILY_VID, FAMILY_X_ROUTE):
            return
        routes = self._routes_from_message(message, self.family)
        if not routes:
            return
        valid = {
            out: src
            for out, src in routes.items()
            if 1 <= out <= self.outputs and 0 <= src <= self.inputs
        }
        if valid:
            self.async_set_updated_data({**(self.data or {}), **valid})

    def _handle_disconnect(self) -> None:
        # A stale TCP stream or a timed-out UDP endpoint is not responsive.
        # Keep the last known routing data for recovery, but mark entities
        # unavailable until a complete routing poll succeeds again.
        self._device_responding = False
        self.async_update_listeners()

    async def _async_update_data(self) -> dict[int, int]:
        started = asyncio.get_running_loop().time()
        routes: dict[int, int] = {}
        try:
            for output in range(1, self.outputs + 1):
                message = await self.client.command(
                    self._query(self.family, output),
                    matcher=lambda msg, out=output: out in self._routes_from_message(msg, self.family),
                )
                result = self._routes_from_message(message, self.family)
                routes[output] = result[output]
        except (KramerError, OSError, asyncio.TimeoutError) as exc:
            self._poll_failed(started, exc)
            raise UpdateFailed(f"Kramer routing poll failed: {exc}") from exc
        # Independent layer 2 audio routes are optional and do not block video.
        if self.audio_outputs:
            for output in range(1, self.audio_outputs + 1):
                try:
                    msg = await self.client.command(
                        f"ROUTE? 2,{output}", timeout=1.5,
                        matcher=lambda m, out=output: out in parse_route(m, FAMILY_ROUTE, layer=2))
                    source = parse_route(msg, FAMILY_ROUTE, layer=2)[output]
                    if 0 <= source <= self.audio_inputs:
                        self.audio_routes[output] = source
                    else:
                        self.audio_routes.pop(output, None)
                except (KramerError, OSError, asyncio.TimeoutError):
                    self.audio_routes.pop(output, None)
        # Optional capabilities must not bring down otherwise functional video
        # routing. Mark only the failed control unavailable until it recovers.
        for key, spec in self.capabilities.items():
            try:
                message = await self.client.command(
                    spec.get_command(), matcher=lambda msg, s=spec: s.decode(msg) is not None
                )
                value = spec.decode(message)
                if value is not None:
                    self.control_values[key] = value
            except (KramerError, OSError, asyncio.TimeoutError) as exc:
                self.control_values.pop(key, None)
                _LOGGER.debug("Optional control poll failed for %s: %s", key, exc)
        self._poll_succeeded(started)
        self.async_update_listeners()
        return routes

    async def async_set_route(self, output: int, source: int) -> None:
        """Set one crosspoint and verify from feedback, never assume success."""
        if output < 1 or output > self.outputs or source < 0 or source > self.inputs:
            raise ValueError("Output/input number is outside the matrix layout")
        if self.family != FAMILY_VID and source == 0:
            raise ValueError("Disconnect is only supported with the VID command family")
        if self.family == FAMILY_ROUTE:
            if self.profile:
                physical_output = self.profile.output_ids[output - 1]
                physical_source = self.profile.input_ids[source - 1]
                command = f"ROUTE {self.profile.route_layer},{physical_output},{physical_source}"
            else:
                command = f"ROUTE 1,{output},{source}"
        elif self.family == FAMILY_X_ROUTE:
            command = f"X-ROUTE {self.x_outputs[output - 1]},{self.x_inputs[source - 1]}"
        else:
            command = f"VID {source}>{output}"
        reply = await self.client.command(
            command,
            matcher=lambda msg: self._routes_from_message(msg, self.family).get(output) == source,
        )
        if self._routes_from_message(reply, self.family).get(output) != source:
            raise KramerError(f"Device did not confirm {command}")
        await self.async_request_refresh()

    async def async_close(self) -> None:
        await self.client.close()
