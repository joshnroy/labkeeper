# labkeeper (prototype 0.2.0)

labkeeper keeps a small group of Linux machines on, with no central server.
One small program runs on every machine. Every part can be turned on or off
on its own (see [Features](#features)):

- **Off or asleep:** every machine checks the others once a minute. If one has
  not answered for 3 minutes, the first live machine on its subnet (by name)
  sends it a Wake-on-LAN packet, then again after 5, 10, 20 and 40 minutes,
  then hourly. After 2 wakes it is marked "needs a person".
- **Frozen kernel:** labkeeper keeps the motherboard's watchdog chip armed with a
  5-minute timer. If the kernel freezes, nothing resets the timer and the chip
  reboots the machine. A kernel panic or hard CPU lockup reboots after 10 s.
- **Hung but not frozen** (memory thrashing, SSH dead): if its own SSH, process
  and disk checks fail for 10 minutes, the machine reboots itself cleanly.
  Never in the first 15 minutes after boot, at most once an hour, at most 3
  times a day. A check that has never passed (no SSH server) doesn't count.
- **On but its network is dead** (no SSH, no internet): when neither the gateway, nor any other lab machine, nor
  1.1.1.1 or 8.8.8.8 answers, labkeeper restarts networking at 5 and 10
  minutes, then reboots at 20 minutes, with the same pause, boot grace and
  limits as above. An outage beyond the router never counts, because the
  gateway still answers.
- **Stuck beyond all that** (hung at the BIOS screen, firmware stuck, or still
  off after 3 wakes): with smart plugs, another machine cuts its power for
  15 s and turns it back on. Off by default. See [Smart plugs](#smart-plugs).
- **Sleep:** `labkeeper setup` turns sleep off.
- **Status page:** every machine serves it at `http://<machine>:7171/`.
  Wake, Pause, Resume and Power cycle buttons ask for the lab password.
- **Pause:** before you shut a machine down on purpose, pause it, or it will be
  woken. Every pause has an end time, at most 30 days.

There is no central server. All machines share one config file and one secret.
Machines never reboot each other over the network: each one recovers itself,
and the others only wake it or, with plugs, power-cycle it.

Linux only for now (tested on Ubuntu-style systems with systemd).

## 1. BIOS, on each machine (in person, once)

Press Del or F2 at boot. Menu names differ by board and BIOS version, so look
for these settings:

| Setting | Set to | Why |
|---|---|---|
| Restore on AC power loss | Power On (Always On) | comes back after a power cut |
| ErP Ready / Deep S5 / Deep Sleep | Disabled | keeps the network card powered when off, so Wake-on-LAN works |
| Wake on LAN / Power On by PCI-E / Resume by PCI-E | Enabled | lets the network card turn the machine on |

Usual places:

- **ASUS:** Advanced mode (F7) > Advanced > APM
  Configuration: Restore AC Power Loss = Power On, ErP Ready = Disabled,
  Power On By PCI-E = Enabled.
- **MSI:** Settings > Advanced > Power Management Setup (Restore after AC Power
  Loss, ErP Ready); Settings > Advanced > Wake Up Event Setup (Resume By PCI-E Device).
- **Gigabyte:** Settings > Platform Power (AC BACK = Always On, ErP = Disabled,
  Wake on LAN = Enabled).
- **ASRock:** Advanced > ACPI Configuration (Restore on AC/Power Loss = Power On,
  PCIE Devices Power On = Enabled).

Save and exit (F10). The watchdog chip needs no BIOS setting on most boards.

## 2. Install the package (each machine)

```
sudo apt install ./labkeeper_0.2.0~prototype_amd64.deb
```

Build the .deb on the machine itself (see Building below):

```
git clone https://github.com/joshnroy/labkeeper && cd labkeeper
make build      # writes dist/labkeeper_<version>_amd64.deb
```

It installs `/usr/bin/labkeeper` and a systemd service, but doesn't start until
it has a config and a secret.

## 3. Check the machine (each machine)

```
sudo modprobe iTCO_wdt      # Intel. On AMD: sudo modprobe sp5100_tco
sudo labkeeper check
```

Note the `mac` and `broadcast` lines for the config. `watchdog chip` should say
ok once the driver is loaded. Machines can only wake each other if they show
the same broadcast.

## 4. Make the secret and the lab password (once, then copy)

On one machine:

```
sudo sh -c 'labkeeper secret > /etc/labkeeper/secret; chmod 600 /etc/labkeeper/secret'
sudo sh -c 'printf "%s\n" "pick-a-lab-password" > /etc/labkeeper/ui-password; chmod 600 /etc/labkeeper/ui-password'
```

Copy both files, unchanged, to `/etc/labkeeper/` on every other machine (mode 600).

## 5. Write the config (once, same file everywhere)

```
sudo cp /usr/share/labkeeper/config.example.yaml /etc/labkeeper/config.yaml
sudo nano /etc/labkeeper/config.yaml
```

Fill in each machine's name, mac, address and broadcast. A Tailscale address
(100.x) is a good `address` because it doesn't change; a LAN address from
DHCP can change. Turn off any part you don't want under `features:`. Leave `dry_run: true` for now. Copy the file
to every machine.

## 6. Prepare the machine (each machine)

```
sudo labkeeper setup -print   # shows what it will change; changes nothing
sudo labkeeper setup
```

It turns Wake-on-LAN on now and at every boot, tells NetworkManager to keep it
on, turns sleep off, and sets reboot-after-panic. It skips any of these whose
feature is off in the config. `sudo labkeeper setup -undo`
puts it all back.

If the firewall (ufw) is on, allow the status page:
`sudo ufw allow 7171/tcp`.

## 7. Start it

```
sudo systemctl enable --now labkeeper
labkeeper status
```

Open `http://<any machine>:7171/`. Each machine shows the whole lab as it sees it.

## 8. Dry run for a day or two

In dry run labkeeper only watches: no automatic wakes, reboots or power
cycles, and the watchdog chip is not armed. The event log shows "would send
wake", "would reboot" and "would power-cycle" instead. Buttons pressed by a
person still work. Try it: pause a machine, shut it down, and check that
the page shows it paused; then shut one down without a pause and check that
the log shows "would send wake".

## 9. Go live

Set `dry_run: false` in the config on every machine, then
`sudo systemctl restart labkeeper` on each. Test on an idle machine:

- **Wake:** `sudo shutdown now` without a pause. It should be back within about 4 minutes.
- **Pause:** `sudo labkeeper pause gpu-server-2 -for 1h -reason "test"`, shut it
  down, and check nothing wakes it. `sudo labkeeper resume gpu-server-2` and
  it is woken within a minute or so.
- **Watchdog chip:** `sudo systemctl kill -s SIGSTOP labkeeper` freezes labkeeper
  so nothing resets the chip; the machine should reset by itself within 5
  minutes.
- **Kernel panic:** `echo c | sudo tee /proc/sysrq-trigger` crashes the kernel on
  purpose; it should reboot about 10 s later.

## Everyday use

```
sudo labkeeper pause gpu-server-1 -for 8h -reason "moving it"
sudo labkeeper resume gpu-server-1
sudo labkeeper wake gpu-server-1
sudo labkeeper power-cycle gpu-server-1   # needs features.power_cycle and a plug
labkeeper status
journalctl -u labkeeper -f
```

Or use the buttons on the status page.

## Removing it

```
sudo labkeeper setup -undo
sudo apt remove labkeeper
```

## Limits of this prototype

- Linux only. Windows would need its own service and has no watchdog chip access.
- Plain HTTP on port 7171: anyone who can reach the port can read the status
  page. Buttons need the lab password; machine-to-machine changes are signed
  with the shared secret.
- Wake packets don't cross routers: a machine can only be woken by a machine
  with the same broadcast address.
- Without smart plugs, a machine that answers ping but nothing else for 15
  minutes is marked "needs a person".
- Smart plugs: only WiZ for now. Each agent keeps its own count of power
  cycles, so after a restart of labkeeper the daily limit starts again.
- Wi-Fi: a machine on Wi-Fi can be watched and have its network restarted,
  but Wake-on-LAN almost never works over Wi-Fi, so it can only be woken over
  a cable. `labkeeper check` says which kind its card is.
- If the router itself dies, every machine loses its network at once and
  reboots after 20 minutes (at most once an hour, 3 times a day).
- Slack alerts: put an incoming-webhook URL in a file and set
  `alerts.slack_webhook_file`. Off by default.

## Features

Each part has one switch under `features:` in the config. Turning one off
leaves the others as they are. Pause can't be turned off, because it is how
you stop the rest.

| Switch | What it does | Default |
|---|---|---|
| `wake` | Wakes machines that are off or asleep with Wake-on-LAN; the Wake button | on |
| `watchdog` | Keeps the motherboard watchdog chip armed (resets a frozen kernel after 5 min) | on |
| `health_reboot` | Reboots this machine when SSH, starting programs or the disk fail for 10 min | on |
| `network_recovery` | Restarts networking at 5 and 10 min without network, reboots at 20 min | on |
| `power_cycle` | Power-cycles a stuck machine through its smart plug; the Power cycle button | off |
| `status_page` | Serves the web page on port 7171 (machines talk to each other either way) | on |
| `buttons` | Allows the page's buttons with the lab password (the command line works either way) | on |
| `slack_alerts` | Posts alerts to Slack (also needs `alerts.slack_webhook_file`) | on |
| `panic_reboot` | `labkeeper setup` sets reboot 10 s after a kernel panic or hard lockup | on |
| `no_sleep` | `labkeeper setup` stops the machine from ever sleeping | on |

`labkeeper check` shows turned-off parts as `off`, and every machine logs
which parts are on when it starts. Since 0.2 the old `enabled:` keys under
`health:`, `network:` and `watchdog:` are gone; labkeeper refuses a config
that still has them, so nothing is turned off by mistake.

## Smart plugs

With `features.power_cycle: true`, a machine that has a `plug:` in the config
can be power-cycled by another machine: plug off for 15 s, then on again,
checking that the plug really is back on. It happens when the machine:

- answers ping but nothing else for 20 minutes (its own watchdog and health
  reboot should have acted long before), or
- is still off after 3 wakes, or, with `wake` off, after 30 minutes.

Safety rules:

- Never while the machine is paused, and never in dry run (only logged).
- A machine never cycles its own plug, since it couldn't turn it back on.
- Only one machine acts: the first live one by name.
- If the plug reads off, someone may have turned it off on purpose, so
  labkeeper leaves it off and says so.
- If a machine reaches none of the others, or its own network is down, it
  cycles no one: the problem is more likely its own network.
- At most once an hour per machine and 3 times a day, then "needs a person".

To set up a WiZ plug:

1. Add the plug in the WiZ app, then turn on Settings > Security > Allow
   local communication.
2. Give the plug a fixed address in the router (it uses 2.4 GHz Wi-Fi).
3. In each plugged machine's BIOS, set Restore on AC Power Loss = Power On,
   so it boots when power comes back.
4. Add to the machine in the config:
   ```
   plug:
     type: wiz
     address: 192.168.0.50
   ```
5. Run `labkeeper check`: each plug should read `on`.

Check that the plug's rating covers the machine (WiZ US plugs: 15 A, 1875 W).
Never put the router, or anything the plugs need, on a plug.

## Building

```
make build    # same as: sh packaging/build.sh
make test
```

Works on Linux and macOS. The first build downloads the Go version named in
`go.mod` into `.toolchain/` inside the repo and uses only that, so nothing is
installed system-wide and the system Go (if any) doesn't matter. Needs `curl`,
`tar` and `make`. The output is always a Linux binary (`GOARCH=arm64` for ARM).
On Debian or Ubuntu you also get a .deb; on a Mac you get the tarball, which
you copy to the Linux machine. Delete `.toolchain/` to remove the toolchain.
