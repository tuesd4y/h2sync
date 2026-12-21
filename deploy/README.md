# Running H2Sync on a NAS

The container (see `compose.example.yaml`, or the ansible-nas role `h2sync`)
serves the web interface and syncs players found under `/devices`. The host
does the parts a container shouldn't: mounting players and unmounting them.

| File | Goes to | Does |
|---|---|---|
| `host/90-h2sync.rules` | `/etc/udev/rules.d/` | mounts listed players at `/srv/h2sync/devices/<UUID>` when plugged in |
| `host/h2sync-eject` | `/usr/local/sbin/` | unmounts players the container asked to eject |
| `host/h2sync-eject.path`, `.service` | `/etc/systemd/system/` | run `h2sync-eject` when a request appears |
| `host/h2sync-identify` | `/usr/local/bin/` | prints the UUID of a plugged-in player |

Steps:

1. Plug in the player (Rockbox shows its USB screen) and run `h2sync-identify`.
   Put the UUID of its music partition in `90-h2sync.rules`.
2. Install the files, then `udevadm control --reload` and
   `systemctl enable --now h2sync-eject.path`.
3. Start the container with `/srv/h2sync/devices` bound to `/devices` with
   `rslave` propagation, so mounts made later show up inside it.
4. Open the page, add your Navidrome server, and turn on "Sync automatically
   when plugged in" for the player.

When a player with automatic sync is plugged in, H2Sync sends its plays,
copies what changed and ejects it, unless the sync would remove a large part
of the player, doesn't fit, or uses choices made for another server. Then it
waits on the page for you to check the changes.
