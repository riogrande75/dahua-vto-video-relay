# Dahua VTO Video Relay

**Get the door camera video of a Dahua VTO intercom into a standard SIP softphone
behind Asterisk — without patching anything.**

Dahua VTO door stations (VTO2000A and many others) stream their camera over
**multicast**, not unicast, during a SIP call. Their own indoor monitors (VTH) join
the multicast group and show the picture, but when you put an **Asterisk** PBX in the
middle, a normal softphone (Linphone, a hardware SIP video phone, …) gets **audio but
no video** — because the video never arrives as unicast and Asterisk has nothing to
relay.

This is a tiny daemon that runs **on the Asterisk host** and fixes exactly that: it
watches SIP passively and, whenever a client accepts the video stream, forwards the
VTO multicast to that client's negotiated video port as ordinary unicast RTP. Audio
and everything else stay on the normal SIP call. **Asterisk is never reconfigured.**

```
VTO ──(multicast H.264  e.g. 224.0.2.14:30000)──► LAN
VTO ──INVITE (Group-Call header)──► Asterisk ──INVITE (video)──► SIP client
client ──200 OK (m=video <PORT>)──► Asterisk            ◄─ sniffed by this daemon
daemon:  gstreamer   multicast  ──►  client:<PORT>   (unicast, payload-type rewritten)
```

## Why
When a Dahua VTO calls through a 3rd-party SIP server it still sets up an IGMP
multicast group for the video and advertises it in a proprietary `Group-Call` SIP
header; only Dahua devices know to join it. This project was born from debugging that
exact behaviour (see **Credits**). Instead of patching the firmware, the PBX, or the
client, it just injects the missing video as unicast — so it works with **any
video-capable SIP client**, including ones that can't even receive multicast
(different subnet, Wi-Fi with IGMP snooping, VPN).

## Features
- Works with **any H.264-capable SIP client** (Linphone, hardware phones, …).
- **Zero changes to Asterisk** — fully passive, read-only on the signaling.
- Auto-learns the multicast address from the VTO's `Group-Call` header.
- Per-call, automatic start/stop; payload-type rewrite to match the client.
- Single small Python file, systemd unit included.

## Requirements
- The PBX host is **Linux** (Debian/Ubuntu/RPi) and sees the VTO multicast on its LAN.
- `python3` with **scapy**, and **GStreamer** (or ffmpeg) for the relay:
  ```
  sudo apt install gstreamer1.0-tools gstreamer1.0-plugins-good \
                   gstreamer1.0-plugins-bad python3-scapy
  ```
- Run as **root** (raw-socket sniffing) — the systemd unit grants `CAP_NET_RAW`.

## Install
```
sudo install -d /opt/doorrelay
sudo install -m 755 door_video_relay.py /opt/doorrelay/
```
Edit the config block at the top of `door_video_relay.py`:
```python
ASTERISK_IP = "192.168.1.xx"    # your PBX IP  (never relayed to)
VTO_IP      = "192.168.1.yy"   # your VTO IP  (never relayed to)
```
Everything else (multicast address/port, SIP port, payload type) is auto-detected or
has sane defaults.

## Run
Test in the foreground first:
```
sudo python3 /opt/doorrelay/door_video_relay.py
```
Ring the doorbell and answer in your softphone (with video enabled). You should see
one line like:
```
RELAY START  call=1b4d530e…  224.0.2.14:30000 -> 192.168.1.137:61869  pt=99 (gstreamer)
```
and the picture appears within ~1 s. `BYE` → `RELAY STOP`.

Run it permanently:
```
sudo cp door-video-relay.service /etc/systemd/system/
sudo systemctl enable --now door-video-relay
journalctl -u door-video-relay -f
```

## Configuration (top of the script)
| Setting | Meaning |
|---|---|
| `ASTERISK_IP`, `VTO_IP` | never inject video toward these (PBX / door station) |
| `CLIENT_IP_FILTER` | restrict to one client IP (`None` = any) |
| `MCAST_DEFAULT`, `MCAST_SRC_PT` | fallback multicast addr/port and H.264 PT (addr/port auto-learned from `Group-Call`) |
| `SIP_PORT` | Asterisk SIP port (default 5060) |
| `RELAY` | `gstreamer` (recommended) or `ffmpeg` |
| `IFACE` | pin the capture interface if the host has several |

## How it works (details)
1. The daemon sniffs UDP/5060 and reads the VTO's `Group-Call: <mcast>;<p1>;<p2>`
   header to learn the video multicast (`<mcast>:<p2>`).
2. It only acts on an SDP whose **packet source IP equals its `c=` address** — i.e.
   the endpoint describing *its own* receive port. That uniquely picks the client's
   real video port and payload type and ignores Asterisk `directmedia` re-INVITEs
   that would otherwise point the wrong stream at the client.
3. It launches a GStreamer pipeline that joins the multicast, re-payloads H.264 to
   the client's negotiated payload type (re-inserting SPS/PPS via `config-interval`)
   and sends it unicast to the client's `ip:port`. The relay's source IP is the PBX,
   so clients that validate the media source IP are happy.
4. On `BYE`/`CANCEL` the relay for that dialog is stopped; stray relays from previous
   runs are cleaned up on start.

## Limitations
- The client must **accept** the video m-line (open a port; not `m=video 0`). A client
  with video disabled gives nothing to relay.
- Only **H.264** (that's all the VTO sends).
- A client that strictly validates the RTP source **port** (symmetric RTP/ICE) may
  need the relay bound to a fixed source port — open an issue.
- Tested with a VTO2000A (2021 firmware) + Asterisk (chan_sip) + Linphone. Other VTO
  models use the same `Group-Call`/multicast scheme and should work.

## Credits
The multicast / `Group-Call` behaviour of Dahua VTOs was documented by the community
(ipcamtalk / Asterisk & FreePBX forums). This tool turns that knowledge into a
drop-in, client-agnostic video injector.

## License
MIT — see [LICENSE](LICENSE).
