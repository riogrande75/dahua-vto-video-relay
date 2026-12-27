#!/usr/bin/env python3
# door_video_relay.py
# Lightweight "video injector" for Dahua VTO door calls through Asterisk.
#
# Your VTO streams the door camera as MULTICAST (Group-Call header,
# e.g. 224.0.2.14:30000, H.264) instead of unicast, so Asterisk can't relay it
# into the SIP call and softphones show no video. This daemon runs on the
# Asterisk host, passively watches SIP, and when a client accepts the video
# stream it forwards the multicast to the client's negotiated video port as
# normal unicast RTP (with payload-type rewrite). Works with ANY video-capable
# SIP client. Asterisk/chan_sip stays completely untouched.
#
# Flow:  VTO --(multicast H.264)--> LAN
#        VTO --INVITE(Group-Call)--> Asterisk --INVITE(video)--> client
#        client --200 OK(m=video PORT)--> Asterisk           [we sniff this]
#        this daemon: gstreamer  multicast -> client:PORT (unicast, PT rewrite)
#
# Requires (Debian):  apt install gstreamer1.0-tools gstreamer1.0-plugins-good \
#                                 gstreamer1.0-plugins-bad python3-scapy
# Run as root (raw socket sniffing):  sudo python3 door_video_relay.py
#
import os, re, subprocess, sys, time, signal
from scapy.all import sniff, UDP, IP, Raw

# ----------------------------- config -----------------------------
SIP_PORT       = 5060                 # Asterisk SIP port to watch
MCAST_DEFAULT  = ("224.0.2.14", 30000)  # fallback; auto-learned from Group-Call
MCAST_SRC_PT   = 96                   # H.264 payload type on the VTO multicast
IFACE          = None                 # None = scapy auto; or e.g. "eth0"
RELAY          = "gstreamer"          # "gstreamer" (recommended) or "ffmpeg"
# Never inject video toward these (Asterisk itself and the VTO) — only real
# softphone clients. Asterisk is a B2BUA, so each door call shows several SDPs
# (VTO leg, Asterisk leg, client leg); without this the daemon would relay to
# all of them and thrash.
ASTERISK_IP    = "192.168.1.1"
VTO_IP         = "192.168.1.39"
EXCLUDE_IPS    = {ASTERISK_IP, VTO_IP}
# Only relay to this client IP (None = any IP that is not excluded):
CLIENT_IP_FILTER = None
# ------------------------------------------------------------------

mcast = dict(addr=MCAST_DEFAULT[0], port=MCAST_DEFAULT[1])
relays = {}   # call_id -> {"proc":Popen, "ip":..., "port":..., "pt":...}

def log(*a): print(time.strftime("[%H:%M:%S]"), *a, flush=True)

def sip_headers(txt):
    first, _, rest = txt.partition("\r\n")
    hdr, _, body = rest.partition("\r\n\r\n")
    h = {}
    for line in hdr.split("\r\n"):
        if ":" in line:
            k, _, v = line.partition(":")
            h.setdefault(k.strip().lower(), v.strip())
    return first, h, body

def parse_video_answer(body):
    """Return (client_ip, port, pt) if the SDP accepts video (port>0), else None."""
    cip = None; vport = 0; pts = []
    sess_c = None
    in_video = False
    rtpmap = {}
    for line in body.split("\r\n"):
        if line.startswith("c="):
            m = re.search(r"IN IP4 ([\d.]+)", line)
            if m:
                if in_video: cip = m.group(1)
                elif sess_c is None: sess_c = m.group(1)
        elif line.startswith("m=video"):
            in_video = True
            parts = line.split()
            vport = int(parts[1]); pts = parts[3:]
        elif line.startswith("m=audio"):
            in_video = False
        elif line.startswith("a=rtpmap:") and in_video:
            m = re.match(r"a=rtpmap:(\d+)\s+([A-Za-z0-9-]+)/", line)
            if m: rtpmap[m.group(1)] = m.group(2).upper()
    if vport == 0:
        return None
    cip = cip or sess_c
    # pick the H.264 payload type the client offered on the video m-line
    pt = None
    for p in pts:
        if rtpmap.get(p) == "H264": pt = int(p); break
    if pt is None and pts: pt = int(pts[0])
    return (cip, vport, pt)

def start_relay(call_id, ip, port, pt):
    stop_relay(call_id)
    if CLIENT_IP_FILTER and ip != CLIENT_IP_FILTER:
        return
    if RELAY == "gstreamer":
        cmd = ["gst-launch-1.0", "-q",
            "udpsrc", "address=%s" % mcast["addr"], "port=%d" % mcast["port"],
            "auto-multicast=true",
            'caps=application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,payload=%d' % MCAST_SRC_PT,
            "!", "rtph264depay", "!", "rtph264pay", "pt=%d" % pt, "config-interval=1",
            "!", "udpsink", "host=%s" % ip, "port=%d" % port, "sync=false"]
    else:  # ffmpeg fallback (writes a tiny sdp, then forwards)
        sdp = "/tmp/door_%s.sdp" % port
        open(sdp, "w").write(
            "v=0\r\no=- 0 0 IN IP4 %s\r\ns=d\r\nc=IN IP4 %s\r\nt=0 0\r\n"
            "m=video %d RTP/AVP %d\r\na=rtpmap:%d H264/90000\r\n"
            % (mcast["addr"], mcast["addr"], mcast["port"], MCAST_SRC_PT, MCAST_SRC_PT))
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file,rtp,udp", "-i", sdp,
            "-c:v", "copy", "-payload_type", str(pt),
            "-f", "rtp", "rtp://%s:%d" % (ip, port)]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)   # own process group -> clean kill
    relays[call_id] = dict(proc=proc, ip=ip, port=port, pt=pt)
    log("RELAY START  call=%s  %s:%d  ->  %s:%d  pt=%d  (%s)"
        % (call_id[:12], mcast["addr"], mcast["port"], ip, port, pt, RELAY))

def stop_relay(call_id):
    r = relays.pop(call_id, None)
    if r and r["proc"].poll() is None:
        try: os.killpg(os.getpgid(r["proc"].pid), signal.SIGTERM)   # kill the whole group
        except Exception:
            try: r["proc"].terminate()
            except Exception: pass
        try: r["proc"].wait(2)
        except Exception:
            try: os.killpg(os.getpgid(r["proc"].pid), signal.SIGKILL)
            except Exception: pass
        log("RELAY STOP   call=%s  ->  %s:%d" % (call_id[:12], r["ip"], r["port"]))

def kill_strays():
    """Remove leftover relay gstreamer/ffmpeg from previous runs."""
    subprocess.run(["pkill", "-f", "address=%s" % mcast["addr"]],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["pkill", "-f", "door_%s" % "rtp"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def on_pkt(pkt):
    if not pkt.haslayer(Raw): return
    src_ip = pkt[IP].src if pkt.haslayer(IP) else None
    try: txt = bytes(pkt[Raw].load).decode("utf-8", "ignore")
    except Exception: return
    if not (txt.startswith(("INVITE","ACK","BYE","CANCEL","SIP/2.0","UPDATE"))): return
    first, h, body = sip_headers(txt)
    call_id = h.get("call-id", "")
    if not call_id: return

    # learn the multicast address/port from the VTO's Group-Call header
    gc = h.get("group-call")
    if gc:
        m = re.match(r"\s*([\d.]+)\s*;\s*(\d+)\s*;\s*(\d+)", gc)
        if m:
            # format observed: <mcast>;<rtcp/other port>;<video rtp port>
            mcast["addr"] = m.group(1); mcast["port"] = int(m.group(3))

    # call teardown -> stop any relay for this dialog
    if first.startswith(("BYE", "CANCEL")):
        stop_relay(call_id); return

    # a client's answer (2xx) or offer carrying an accepted video stream
    has_sdp = h.get("content-type", "").lower().startswith("application/sdp") and body.strip()
    is_answer = first.startswith("SIP/2.0 2") or first.startswith("INVITE")
    if has_sdp and is_answer:
        res = parse_video_answer(body)
        if res:
            ip, port, pt = res
            # Only act when the SENDER describes its OWN receive address
            # (packet source IP == SDP c= IP). This uses the client's real
            # negotiated port/PT and ignores Asterisk directmedia re-INVITEs
            # that point a 3rd party's SDP (wrong PT) at the same client port.
            if not ip or ip != src_ip:
                return
            # never inject toward Asterisk itself or the VTO
            if ip in EXCLUDE_IPS:
                return
            if CLIENT_IP_FILTER and ip != CLIENT_IP_FILTER:
                return
            # one relay per client destination (avoid duplicates across dialogs)
            for cid, r in list(relays.items()):
                if (r["ip"], r["port"]) == (ip, port) and cid != call_id:
                    stop_relay(cid)
            cur = relays.get(call_id)
            if not cur or (cur["ip"], cur["port"], cur["pt"]) != (ip, port, pt):
                start_relay(call_id, ip, port, pt)

def main():
    signal.signal(signal.SIGTERM, lambda *a: (_cleanup(), sys.exit(0)))
    signal.signal(signal.SIGINT,  lambda *a: (_cleanup(), sys.exit(0)))
    kill_strays()   # clear any leftover relays from a previous run
    log("door_video_relay watching udp/%d  (multicast default %s:%d)"
        % (SIP_PORT, mcast["addr"], mcast["port"]))
    sniff(filter="udp port %d" % SIP_PORT, prn=on_pkt, store=0, iface=IFACE)

def _cleanup():
    for cid in list(relays): stop_relay(cid)
    kill_strays()

if __name__ == "__main__":
    main()
