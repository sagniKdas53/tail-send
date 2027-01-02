# Tail Send

Send files with Tailscale's Taildrop from your Linux file manager, and have incoming files
appear in Downloads by themselves. No `sudo` each time. A tray icon shows your devices and what
has arrived.

## Install

Needs Tailscale, systemd and, for the window, `python3-gi` with GTK 3 (`gir1.2-gtk-3.0`).

    ./install.sh                  # desktop
    ./install.sh --headless       # only receive, for a server
    ./install.sh --no-tray        # no tray icon
    ./install.sh --no-open-with   # leave "Open With" alone

Run it as yourself. It asks for sudo once. Run it again to update. Then restart the file managers:
`thunar -q; killall dolphin`. Remove everything with `./uninstall.sh`.

## Use

- **Thunar:** right-click, Send To, Tail Send
- **Dolphin:** right-click, Tail Send
- **Others:** right-click, Open With, Tail Send

Pick a device and press Send. Folders are sent as a zip. Taildrop refuses names with
`: * " < > | \`, so those characters become `-`.

The tray icon starts when you log in. Its menu has:

- your devices with their addresses. Each can be copied, pinged or sent files
- **Ping all**, which shows how long each device took and if it's a direct connection
- the files you received last, and a percentage while one is arriving
- connecting and disconnecting Tailscale
- an optional notification when a device comes online or goes offline
- **Change icon…**, to use a picture of your own. It's copied to `~/.config/tail-send`, so it
  survives updates and reinstalls

![connected](icons/tail-send-on.svg) ![disconnected](icons/tail-send-off.svg)
![ping](icons/tail-send-ping.svg) ![receiving](icons/tail-send-receive.svg)
![sending](icons/tail-send-send.svg)

The icon is the Big Dipper, used as a gauge. The more of your devices are online, the more of its
stars are lit. It glows when every one is, and as long as one is missing, at least one star is dim.

- a **ping** spreads through the stars in purple
- a file coming in is a **blue comet** falling towards the end of the handle
- a file going out is an **amber comet** leaving from there
- without a connection, all the stars are grey

Devices are checked every 30 seconds.

It's all drawn by `tailsend/icons.py` during installation. The files in `icons/` are only previews.

Received files go to Downloads and never replace an existing file. To use another folder, put
this in `~/.config/tail-send/config.ini`:

    [receive]
    folder = ~/Taildrop

## How receiving works

`tailscaled` already accepts files and keeps them in an inbox only root can read.
`tail-receive.path` has systemd watch that folder. When a file starts to arrive, systemd starts
`tail-receive`, which waits until it's complete, moves it to Downloads, shows a notification
and exits soon after. The tray icon only displays this, so files also arrive without it.

A file is deleted from the inbox only once it's complete and written to your disk.

## How it talks to Tailscale

Through `tailscaled`'s local socket, like the `tailscale` command does. Tailscale doesn't promise
to keep that interface the same, so if a request isn't understood, Tail Send runs the command for it
instead. Connecting and disconnecting always use the command.

## What the installer changes

- Makes you Tailscale's *operator*. That gives your user control of all of Tailscale on this
  computer, not only file sharing.
- Adds `tail-receive.path` and `tail-receive.service` to `/etc/systemd/system`.
- Pins your current default apps in `~/.config/mimeapps.list`, so that Tail Send shows up in
  Open With but never becomes the app for a double-click.

`uninstall.sh` reverts all three.

## Limits

- Taildrop only works between your own devices, and not with tagged ones. Send Files has to be
  on in the Tailscale admin console.
- There's no file size limit in Taildrop's code. A received file briefly exists twice, in the
  inbox and in Downloads, so a 1.5 GB video needs 3 GB free (1.5 GB on each disk if `/var`
  and your home are separate).
- If you switch this computer to another Tailscale account, run `install.sh` again.

## If something doesn't arrive

    systemctl status tail-receive.path
    journalctl -u tail-receive.service -e

## Not affiliated

Tail Send is an independent project. Tailscale and Taildrop are trademarks of Tailscale Inc.,
which hasn't made or endorsed it.

## Tests

    /usr/bin/python3 -m unittest discover tests
    BIG=1 /usr/bin/python3 -m unittest discover tests    # adds a 1.5 GB file

They use stand-ins for the `tailscale` command and for `tailscaled`'s socket, not a real tailnet.
