# Upgrade to v0.7.0-alpha (from v0.6.4 or earlier)

1. Keep a backup of the working `/config/custom_components/kramer_av_routing/` folder, particularly if your VP-444 setup is in production.
2. Replace that folder with `custom_components/kramer_av_routing/` from the full v0.7.0-alpha ZIP, then restart Home Assistant.
3. **Do not remove or re-add the integration**: `kramer_av_routing` domain, config entries, physical routing profiles, and control unique IDs remain unchanged.
4. Check **Video disable** still shows **ON = video disabled**, **OFF = video enabled**. **Video freeze** stays ON = frozen, OFF = normal.
5. Observe the existing **Connection** binary sensor if you restart the Kramer device or interrupt its network. It should become disconnected and recover after the next successful scheduled poll. TCP/UDP transports are replaced after timeouts; no command is retried without the user explicitly initiating it.
6. If reporting a problem, use **Settings → Devices & services → Kramer AV → three-dot menu → Download diagnostics**. The export now contains failure and recovery counters without the device's IP address or credentials.

**If using Gitea:** extract the full ZIP into an existing local `git clone` of your Gitea KramerAV repository, preserving `.git`, then run `git add -A`, `git commit -m "Kramer AV v0.7.0-alpha"`, and `git push origin main` (replace `main` with your repository branch). The v0.6.4→v0.7.0 patch is also provided for source-level updates using `git apply`, after verifying your working tree is clean.

New failure-recovery logic is simulator-tested only. If you need the previously field-tested behavior, reinstall v0.6.4 from the original ZIP and restart Home Assistant. In-place downgrades of this custom integration do not change your Home Assistant config entry format.

---

## Upgrading to v0.6.4

Replace `/config/custom_components/kramer_av_routing` with the updated folder,
then restart Home Assistant. The display name becomes **Video disable**;
commands return to v0.6.2 behavior. `Video freeze` does not change.

The previous internal `video_enabled_<output>` key and unique ID stay intact,
so the existing entity IDs should remain valid. If you manually renamed the
entity in Home Assistant, clear or update that custom name to see the new label.

# Upgrade to 0.6.0-alpha

Backup the existing integration folder first. Copy the new `custom_components/kramer_av_routing/`
over the old folder, then restart Home Assistant. The internal integration ID is
unchanged, so **existing Protocol 3000 entries should not need to be re-added**.

For new Protocol 2000 devices, select **Protocol 2000** or **Auto** and choose TCP.
Port **0** applies the selected transport's default (TCP 5000; UDP 50000), and
machine ID defaults to 1. Serial-only Protocol 2000 units are not supported.

Use **Reconfigure** in the integration menu to change a connection's IP/port.
Changing an existing entry's protocol deliberately requires removing and re-adding.

Download sanitized diagnostics from the integration's menu if the setup or
routing query fails. No IP/hostname is included in exported diagnostics.

This version was validated against simulated devices, not a physical Protocol 2000
matrix or a complete Home Assistant runtime. See `DUAL_PROTOCOL.md` for limitations.

---

# Upgrade to KramerAV v0.5.0-alpha

## From v0.4.0-alpha or earlier

1. Back up the Home Assistant folder `/config/custom_components/kramer_av_routing/` and your automation configuration.
2. Copy `custom_components/kramer_av_routing/` from this release **over the existing integration directory**, not over `/config/` itself.
3. Restart Home Assistant. Existing device entries and routing entity unique IDs are retained.
4. The integration now also sets up the `binary_sensor` and `button` platforms. Look in **Settings → Devices & services → Kramer AV → Devices** for new entities.
5. HDCP-mode controls and VP-558 audio EQ controls are **disabled in the entity registry by default** to prevent accidental disruption; open the device's entity list and enable only the ones you intend to test.
6. For the VP-444, continue using **UDP / port 50000**. The shared video selector remains one logical output, while `DISPLAY?` monitors the two physical HDMI output connectors independently.
7. Verify microphones and display controls while physically near the hardware. Preset recall changes multiple audio/video routes; do not test during a live presentation.
8. If features are missing, check debug logs for skipped read-only probes. A read-only query confirms an address/value but does not guarantee write permissions.

### Limitations

- No EDID configuration or automatic EDID overwrite. This requires per-model-safe commands and validation.
- Only *saved* presets discovered at setup appear as recall buttons. The integration does not create/delete/save presets; reload after editing saved presets on the device.
- No hardware validation for the new controls. Simulated tests and Python test stubs do not replace a Home Assistant runtime check.
- Protocol 3000 devices differ in command IDs/ranges; HDCP, EQ, and microphone options are restricted to the documented model profiles.
- The current v0.5.0 release was packaged locally and is not automatically uploaded to GitHub.

To run the local test suite:

```bash
python -m unittest discover -s tests -v
```
