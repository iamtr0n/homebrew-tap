#!/usr/bin/env python3
"""
sidekick-rescue  —  USB data recovery for T-Mobile Sidekick / Danger OS devices
Supports ADB extraction (Sidekick 4G), MTP file pull, and USB raw detection.
Launches a local web UI for browsing and exporting recovered data.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from datetime import datetime

# ──────────────────────────────────────────────────────────────────────────────
# Known Sidekick USB device identifiers
# ──────────────────────────────────────────────────────────────────────────────
SIDEKICK_DEVICES = [
    # Danger OS devices (Sharp-manufactured)
    {"vid": 0x04DD, "pid": 0x9378, "name": "T-Mobile Sidekick II",      "os": "danger"},
    {"vid": 0x04DD, "pid": 0x9386, "name": "T-Mobile Sidekick 3",       "os": "danger"},
    {"vid": 0x04DD, "pid": 0x938A, "name": "T-Mobile Sidekick LX 2007", "os": "danger"},
    {"vid": 0x04DD, "pid": 0x938C, "name": "T-Mobile Sidekick 2008",    "os": "danger"},
    {"vid": 0x04DD, "pid": 0x938E, "name": "T-Mobile Sidekick LX 2009", "os": "danger"},
    # PV200 is a Sharp internal board revision used in the Sidekick LX / Slide era
    {"vid": 0x04DD, "pid": 0x9390, "name": "T-Mobile Sidekick Slide / PV200", "os": "danger"},
    # Android-based (Samsung)
    {"vid": 0x04E8, "pid": 0x6860, "name": "T-Mobile Sidekick 4G",      "os": "android"},
    {"vid": 0x04E8, "pid": 0x685E, "name": "T-Mobile Sidekick 4G (MTP)","os": "android"},
]

OUTPUT_DIR = Path.home() / "sidekick-rescue-output"

# ──────────────────────────────────────────────────────────────────────────────
# Sidekick 3 (Danger OS) — blind navigation sequences
# These assume the device is powered on and sitting at the lock screen or home.
# All navigation uses the physical keyboard + D-pad + trackball.
# ──────────────────────────────────────────────────────────────────────────────
SK3_STEPS = {
    "unlock": {
        "title": "Unlock the device (if lock code set)",
        "note": "The Sidekick 3 lock screen shows a numeric keypad. Default lock code was 0000. Enter your 4-digit code using the number keys on the keyboard, then press the trackball/center button to confirm.",
        "steps": [
            "Make sure the screen is on — press the power button once if needed.",
            "Type your 4-digit lock code on the keyboard (e.g. 0-0-0-0).",
            "Press the trackball (center button) to confirm.",
            "If the code is wrong, wait 3 seconds and try again — no wipe limit on SK3.",
            "If you don't know the code, see the 'Reset Lock Code' section below.",
        ],
    },
    "copy_to_sd": {
        "title": "Copy all photos & media to SD card (blind)",
        "note": "Navigate by feel using the D-pad and Jumplist key. The Jumplist key is the top-left hardware button (the one with the grid/arrow icon).",
        "steps": [
            "Press the JUMPLIST key (top-left button) to open the app menu.",
            "Press D-pad DOWN 5 times to highlight 'Settings'.",
            "Press the trackball (center) to open Settings.",
            "Press D-pad DOWN 3 times to reach 'Memory Card'.",
            "Press the trackball to open Memory Card settings.",
            "Press D-pad DOWN once to highlight 'Copy All Photos to Card'.",
            "Press the trackball to start the copy.",
            "Wait ~60 seconds for the copy to complete (no feedback needed).",
            "Power off the device, remove the SD card, read it in a card reader.",
        ],
    },
    "reset_lock": {
        "title": "Reset lock code via master reset (WIPES device — last resort)",
        "note": "This erases all local data. Only do this if you only care about SD card content and have already run the copy-to-SD steps above, OR if you have no other way in.",
        "steps": [
            "Power the device OFF completely.",
            "Hold ALT + MENU + BACK simultaneously.",
            "While holding those three keys, press the power button.",
            "Keep holding until you see a recovery menu (you will feel the screen activate).",
            "Release all keys.",
            "Press D-pad DOWN once to select 'Wipe data / factory reset'.",
            "Press the trackball to confirm.",
            "Wait ~2 minutes for the wipe to complete.",
            "Device boots to setup screen — lock code is now cleared.",
        ],
    },
    "tvout": {
        "title": "Connect to a TV via the 3.5mm A/V output",
        "note": "The Sidekick 3 headphone jack is a 4-pole TRRS connector that also outputs composite video. This lets you see the screen on any TV with a composite (yellow RCA) input.",
        "steps": [
            "Get a 3.5mm TRRS to 3-RCA cable (same type used for old camcorders).",
            "Plug the 3.5mm end into the Sidekick 3 headphone jack.",
            "Plug the YELLOW RCA plug into your TV's composite video input.",
            "Set your TV to the correct composite input channel.",
            "Power on the Sidekick — the screen output mirrors to the TV.",
            "You can now see and navigate normally using the TV as your display.",
            "Go to Settings → Memory Card → Copy All Photos to Card.",
        ],
    },
    "passcode_bruteforce": {
        "title": "Try all 4-digit PINs (0000–9999)",
        "note": "The Sidekick 3 does NOT wipe after failed attempts. You can try all 10,000 combinations. The default factory PIN is 0000. Most common user PINs to try first are listed below.",
        "steps": [
            "Common PINs to try first: 0000, 1234, 1111, 2222, 0123, 9999, 1212, 6969, 1122, your birth year.",
            "Enter PIN on the keyboard, press trackball to confirm.",
            "If wrong, the screen will shake/flash — wait 3 seconds, try next.",
            "If you still can't unlock after common PINs, use the TV-out method to see the screen clearly.",
            "Brute force (all 10,000 combos) takes ~8 hours manually — TV-out is strongly recommended instead.",
        ],
    },
}

# ──────────────────────────────────────────────────────────────────────────────
# USB / Device detection
# ──────────────────────────────────────────────────────────────────────────────

def detect_usb_devices():
    """Return list of connected USB devices, flagging known Sidekick matches."""
    try:
        import usb.core
        import usb.util
    except ImportError:
        return _detect_via_lsusb()

    results = []
    for dev in usb.core.find(find_all=True):
        vid, pid = dev.idVendor, dev.idProduct
        match = next((d for d in SIDEKICK_DEVICES if d["vid"] == vid and d["pid"] == pid), None)
        entry = {
            "vid": f"0x{vid:04X}",
            "pid": f"0x{pid:04X}",
            "name": match["name"] if match else f"USB Device {vid:04X}:{pid:04X}",
            "os": match["os"] if match else "unknown",
            "is_sidekick": match is not None,
        }
        if match or _might_be_phone(dev):
            results.append(entry)
    return results


def _might_be_phone(dev):
    try:
        for cfg in dev:
            for intf in cfg:
                if intf.bInterfaceClass in (0x02, 0x06, 0x08, 0x0A, 0xFF):
                    return True
    except Exception:
        pass
    return False


def _detect_via_lsusb():
    """Fallback: parse lsusb output."""
    try:
        out = subprocess.check_output(["lsusb"], text=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        return []
    results = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        vidpid = parts[5]
        vid_str, pid_str = vidpid.split(":")
        vid, pid = int(vid_str, 16), int(pid_str, 16)
        match = next((d for d in SIDEKICK_DEVICES if d["vid"] == vid and d["pid"] == pid), None)
        if match:
            results.append({
                "vid": f"0x{vid:04X}",
                "pid": f"0x{pid:04X}",
                "name": match["name"],
                "os": match["os"],
                "is_sidekick": True,
            })
    return results


# ──────────────────────────────────────────────────────────────────────────────
# ADB extraction  (works for Sidekick 4G and any Android device)
# ──────────────────────────────────────────────────────────────────────────────

def adb(*args, timeout=30):
    return subprocess.run(["adb", *args], capture_output=True, text=True, timeout=timeout)


def adb_check():
    """Return True if adb is on PATH and a device is connected."""
    if not shutil.which("adb"):
        return False, "adb not found — install android-platform-tools"
    r = adb("devices")
    lines = [l for l in r.stdout.splitlines() if l.strip() and "daemon" not in l.lower()]
    if len(lines) <= 1:
        return False, "No ADB device detected (is USB debugging enabled?)"
    return True, lines[1].split()[0]  # serial


def adb_device_info():
    props = {}
    r = adb("shell", "getprop")
    for line in r.stdout.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            props[k.strip("[]").strip()] = v.strip("[] \r")
    return {
        "manufacturer": props.get("ro.product.manufacturer", "?"),
        "model":        props.get("ro.product.model", "?"),
        "android":      props.get("ro.build.version.release", "?"),
        "serial":       props.get("ro.serialno", "?"),
    }


def adb_pull_data(dest: Path, progress_cb=None):
    """Pull the most valuable data directories from the device."""
    dest.mkdir(parents=True, exist_ok=True)
    targets = [
        "/sdcard/DCIM",
        "/sdcard/Pictures",
        "/sdcard/Movies",
        "/sdcard/Music",
        "/sdcard/Download",
        "/sdcard/Documents",
        "/sdcard/WhatsApp",
        "/sdcard/Backups",
        "/data/data/com.android.providers.contacts",  # needs root
        "/data/data/com.android.providers.telephony",  # needs root
    ]
    pulled = []
    for path in targets:
        if progress_cb:
            progress_cb(f"Pulling {path} …")
        r = adb("pull", path, str(dest / Path(path).name), timeout=300)
        if r.returncode == 0:
            pulled.append(path)
    return pulled


def adb_export_contacts(dest: Path):
    """Use content provider to dump contacts to JSON."""
    dest.mkdir(parents=True, exist_ok=True)
    r = adb("shell", "content", "query", "--uri", "content://contacts/phones/")
    if r.returncode == 0 and r.stdout.strip():
        (dest / "contacts_raw.txt").write_text(r.stdout)
        return True
    return False


def adb_screenshot(dest: Path):
    dest.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    remote = f"/sdcard/sidekick_rescue_{ts}.png"
    r = adb("shell", "screencap", "-p", remote)
    if r.returncode != 0:
        return None
    local = dest / f"screenshot_{ts}.png"
    r2 = adb("pull", remote, str(local))
    adb("shell", "rm", remote)
    if r2.returncode == 0:
        return local
    return None


# ──────────────────────────────────────────────────────────────────────────────
# MTP extraction  (uses gio / gvfs-copy on Linux, or AppleScript on macOS)
# ──────────────────────────────────────────────────────────────────────────────

def mtp_check():
    """Return True if an MTP device is visible via gio."""
    if shutil.which("gio"):
        r = subprocess.run(["gio", "mount", "-l"], capture_output=True, text=True)
        if "mtp" in r.stdout.lower() or "gphoto" in r.stdout.lower():
            return True, r.stdout
    return False, "No MTP device found (try: Settings → USB → File Transfer on your device)"


def mtp_pull(dest: Path, progress_cb=None):
    """Copy files from first MTP mount."""
    r = subprocess.run(["gio", "mount", "-l"], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        if "mtp://" in line or "gphoto2://" in line:
            uri = line.strip().split()[-1]
            if progress_cb:
                progress_cb(f"Copying from {uri} …")
            dest.mkdir(parents=True, exist_ok=True)
            subprocess.run(["gio", "copy", "-r", uri, str(dest)], capture_output=True)
            return True
    return False


# ──────────────────────────────────────────────────────────────────────────────
# Danger OS note  (pre-Android Sidekicks — data is cloud-side)
# ──────────────────────────────────────────────────────────────────────────────

DANGER_OS_NOTES = """
Your device appears to be running Danger OS (the original Sidekick platform).

Danger OS stored nearly all user data — contacts, calendar, email, AIM messages —
on Danger's servers, NOT locally on the device. When you sync or register,
data flows through Danger/Microsoft's cloud.

What IS stored locally:
  • Photos taken with the camera  →  on the SD card
  • Ringtones / wallpapers        →  on the SD card
  • Downloaded media              →  on the SD card

Recovery options:
  1. Remove the SD card and read it in a card reader (fastest).
  2. Try the Sidekick Data Service export if your account is still active.
  3. If the screen backlight is the problem (not the panel), attach an
     external monitor via the TV-out cable, navigate to:
     Jumplist → Settings → Memory Card → Copy All to Card
     then remove the SD card.

USB data extraction is NOT possible on Danger OS without custom firmware —
the USB port is charge-only on all production Danger devices.
"""


# ──────────────────────────────────────────────────────────────────────────────
# File tree helper
# ──────────────────────────────────────────────────────────────────────────────

def build_file_tree(root: Path):
    if not root.exists():
        return []
    tree = []
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = str(p.relative_to(root))
            tree.append({
                "path": rel,
                "size": p.stat().st_size,
                "mtime": datetime.fromtimestamp(p.stat().st_mtime).isoformat(),
            })
    return tree


def make_zip(src: Path, dest: Path):
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in src.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(src))
    return dest


# ──────────────────────────────────────────────────────────────────────────────
# Web UI  (Flask)
# ──────────────────────────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sidekick Rescue</title>
<style>
  :root{--bg:#0d1117;--card:#161b22;--border:#30363d;--accent:#58a6ff;
        --green:#3fb950;--red:#f85149;--yellow:#d29922;--text:#e6edf3;--muted:#8b949e}
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--text);font-family:'Segoe UI',system-ui,sans-serif;
       font-size:14px;line-height:1.5}
  header{background:var(--card);border-bottom:1px solid var(--border);
         padding:14px 24px;display:flex;align-items:center;gap:12px}
  header h1{font-size:18px;font-weight:600}
  header .badge{font-size:11px;background:#21262d;border:1px solid var(--border);
                border-radius:12px;padding:2px 10px;color:var(--muted)}
  main{max-width:1100px;margin:0 auto;padding:24px}
  .grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:24px}
  @media(max-width:700px){.grid{grid-template-columns:1fr}}
  .card{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:20px}
  .card h2{font-size:13px;font-weight:600;color:var(--muted);text-transform:uppercase;
           letter-spacing:.05em;margin-bottom:14px}
  .status-row{display:flex;align-items:center;gap:8px;margin-bottom:8px}
  .dot{width:8px;height:8px;border-radius:50%;flex-shrink:0}
  .dot.green{background:var(--green)} .dot.red{background:var(--red)}
  .dot.yellow{background:var(--yellow)}
  .label{color:var(--muted);min-width:110px;font-size:12px}
  .value{font-weight:500}
  .btn{display:inline-flex;align-items:center;gap:6px;background:var(--accent);
       color:#0d1117;border:none;border-radius:6px;padding:8px 16px;font-size:13px;
       font-weight:600;cursor:pointer;text-decoration:none;transition:opacity .15s}
  .btn:hover{opacity:.85}
  .btn.secondary{background:#21262d;color:var(--text);border:1px solid var(--border)}
  .btn.danger{background:#da3633;color:#fff}
  .btn-row{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
  .log{background:#010409;border:1px solid var(--border);border-radius:6px;
       padding:12px;font-family:monospace;font-size:12px;height:160px;
       overflow-y:auto;color:#7ee787}
  .file-table{width:100%;border-collapse:collapse;font-size:12px}
  .file-table th{text-align:left;color:var(--muted);font-weight:500;
                 padding:6px 8px;border-bottom:1px solid var(--border)}
  .file-table td{padding:5px 8px;border-bottom:1px solid #21262d;
                 font-family:monospace;word-break:break-all}
  .file-table tr:hover td{background:#161b22}
  a{color:var(--accent);text-decoration:none}
  a:hover{text-decoration:underline}
  .note-box{background:#161b22;border:1px solid var(--yellow);border-radius:8px;
            padding:16px;margin-bottom:20px;font-size:13px;line-height:1.7;
            color:#e3b341;white-space:pre-wrap;font-family:monospace}
  .section-title{font-size:16px;font-weight:600;margin-bottom:12px}
  #screenshot-img{max-width:100%;border-radius:6px;border:1px solid var(--border)}
  .empty-state{color:var(--muted);font-size:13px;padding:20px 0;text-align:center}
  .spinner{display:inline-block;width:14px;height:14px;border:2px solid var(--border);
           border-top-color:var(--accent);border-radius:50%;animation:spin .7s linear infinite}
  @keyframes spin{to{transform:rotate(360deg)}}
  .guide-tabs{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:16px}
  .guide-tab{background:#21262d;border:1px solid var(--border);border-radius:6px;
             padding:6px 12px;font-size:12px;cursor:pointer;color:var(--text)}
  .guide-tab.active{background:var(--accent);color:#0d1117;border-color:var(--accent)}
  .guide-panel{display:none}
  .guide-panel.active{display:block}
  .guide-note{background:#0d1117;border-left:3px solid var(--yellow);padding:10px 12px;
              border-radius:0 4px 4px 0;margin-bottom:14px;font-size:12px;color:#e3b341;line-height:1.6}
  .step-list{list-style:none;counter-reset:steps}
  .step-list li{counter-increment:steps;display:flex;gap:12px;margin-bottom:10px;
                font-size:13px;line-height:1.5;align-items:flex-start}
  .step-list li::before{content:counter(steps);background:var(--accent);color:#0d1117;
                         border-radius:50%;width:20px;height:20px;display:flex;align-items:center;
                         justify-content:center;font-size:11px;font-weight:700;flex-shrink:0;margin-top:1px}
  .step-list li.done{opacity:.45;text-decoration:line-through}
  .step-list li.done::before{background:var(--green)}
  kbd{background:#21262d;border:1px solid var(--border);border-radius:3px;
      padding:1px 5px;font-family:monospace;font-size:12px}
</style>
</head>
<body>
<header>
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#58a6ff"
       stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
    <rect x="2" y="7" width="20" height="14" rx="2"/><path d="M16 7V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v2"/>
    <line x1="12" y1="12" x2="12" y2="16"/><line x1="10" y1="14" x2="14" y2="14"/>
  </svg>
  <h1>Sidekick Rescue</h1>
  <span class="badge">v1.1.0 · Sidekick 3</span>
</header>

<main>
  <div id="danger-note" style="display:none" class="note-box"></div>

  <div class="grid">
    <!-- Device Status -->
    <div class="card">
      <h2>Device Status</h2>
      <div id="device-status"><span class="spinner"></span> Scanning…</div>
      <div class="btn-row">
        <button class="btn secondary" onclick="refresh()">⟳ Rescan</button>
        <button class="btn" id="btn-screenshot" onclick="takeScreenshot()" style="display:none">
          📷 Screenshot
        </button>
      </div>
    </div>

    <!-- Extraction -->
    <div class="card">
      <h2>Data Extraction</h2>
      <p style="color:var(--muted);font-size:12px;margin-bottom:12px">
        Output: <code id="output-path">~/sidekick-rescue-output</code>
      </p>
      <div class="btn-row">
        <button class="btn" id="btn-pull" onclick="pullData()" disabled>⬇ Pull All Data</button>
        <button class="btn secondary" id="btn-contacts" onclick="pullContacts()" disabled>
          👤 Contacts Only
        </button>
        <a id="btn-zip" class="btn secondary" href="/api/export-zip" style="display:none">
          📦 Download ZIP
        </a>
      </div>
      <div class="log" id="pull-log" style="margin-top:12px;display:none"></div>
    </div>
  </div>

  <!-- Screenshot viewer -->
  <div class="card" id="screenshot-card" style="display:none;margin-bottom:16px">
    <h2>Screen Capture</h2>
    <p style="color:var(--muted);font-size:12px;margin-bottom:10px">
      Live screenshots via ADB — click "Screenshot" to refresh.
      For a live mirror, run: <code>scrcpy</code> in a terminal.
    </p>
    <img id="screenshot-img" src="" alt="screenshot">
  </div>

  <!-- Sidekick 3 Blind Navigation Guide -->
  <div class="card" style="margin-bottom:16px">
    <h2>Sidekick 3 — Blind Navigation Guide</h2>
    <p style="color:var(--muted);font-size:12px;margin-bottom:14px">
      Step-by-step sequences for navigating the SK3 by feel. Click a step to mark it done.
    </p>
    <div class="guide-tabs" id="guide-tabs"></div>
    <div id="guide-panels"></div>
  </div>

  <!-- File browser -->
  <div class="card">
    <h2>Recovered Files</h2>
    <div id="file-browser"><p class="empty-state">No files pulled yet — click "Pull All Data" above.</p></div>
  </div>
</main>

<script>
let _adbOk = false;

async function api(path, opts={}) {
  const r = await fetch(path, opts);
  return r.json();
}

async function refresh() {
  document.getElementById('device-status').innerHTML = '<span class="spinner"></span> Scanning…';
  const data = await api('/api/status');
  renderStatus(data);
  refreshFiles();
}

function renderStatus(data) {
  const el = document.getElementById('device-status');
  let html = '';

  if (data.usb_devices && data.usb_devices.length) {
    for (const d of data.usb_devices) {
      html += `<div class="status-row">
        <div class="dot ${d.is_sidekick ? 'green' : 'yellow'}"></div>
        <span class="label">USB</span>
        <span class="value">${d.name}</span>
      </div>`;
      if (d.os === 'danger') {
        document.getElementById('danger-note').style.display = 'block';
        document.getElementById('danger-note').textContent = data.danger_note;
      }
    }
  } else {
    html += `<div class="status-row">
      <div class="dot red"></div>
      <span class="label">USB</span>
      <span class="value" style="color:var(--muted)">No device detected</span>
    </div>`;
  }

  html += `<div class="status-row" style="margin-top:8px">
    <div class="dot ${data.adb_ok ? 'green' : 'red'}"></div>
    <span class="label">ADB</span>
    <span class="value">${data.adb_ok ? data.adb_serial : data.adb_msg}</span>
  </div>`;

  html += `<div class="status-row">
    <div class="dot ${data.mtp_ok ? 'green' : 'red'}"></div>
    <span class="label">MTP</span>
    <span class="value">${data.mtp_ok ? 'Device mounted' : data.mtp_msg}</span>
  </div>`;

  if (data.device_info) {
    const info = data.device_info;
    html += `<div style="margin-top:10px;font-size:12px;color:var(--muted)">
      ${info.manufacturer} ${info.model} · Android ${info.android}
    </div>`;
  }

  el.innerHTML = html;
  _adbOk = data.adb_ok;
  document.getElementById('btn-pull').disabled = !data.adb_ok && !data.mtp_ok;
  document.getElementById('btn-contacts').disabled = !data.adb_ok;
  document.getElementById('btn-screenshot').style.display = data.adb_ok ? '' : 'none';
}

async function pullData() {
  const log = document.getElementById('pull-log');
  log.style.display = 'block';
  log.textContent = 'Starting extraction…\n';
  document.getElementById('btn-pull').disabled = true;

  const es = new EventSource('/api/pull-stream');
  es.onmessage = e => {
    if (e.data === '__done__') {
      es.close();
      log.textContent += 'Done.\n';
      document.getElementById('btn-pull').disabled = false;
      document.getElementById('btn-zip').style.display = '';
      refreshFiles();
    } else {
      log.textContent += e.data + '\n';
      log.scrollTop = log.scrollHeight;
    }
  };
  es.onerror = () => { es.close(); log.textContent += '[stream error]\n'; };
}

async function pullContacts() {
  const data = await api('/api/contacts');
  alert(data.ok ? 'Contacts saved to output folder.' : 'Failed: ' + data.msg);
  refreshFiles();
}

async function takeScreenshot() {
  const data = await api('/api/screenshot');
  if (data.ok) {
    document.getElementById('screenshot-card').style.display = '';
    document.getElementById('screenshot-img').src = '/api/screenshot-image?' + Date.now();
  } else {
    alert('Screenshot failed: ' + data.msg);
  }
}

async function refreshFiles() {
  const data = await api('/api/files');
  const el = document.getElementById('file-browser');
  if (!data.files || data.files.length === 0) {
    el.innerHTML = '<p class="empty-state">No files recovered yet.</p>';
    return;
  }
  const fmt = n => n < 1024 ? n+'B' : n < 1048576 ? (n/1024).toFixed(1)+'KB'
                                                    : (n/1048576).toFixed(1)+'MB';
  let rows = data.files.map(f => `<tr>
    <td><a href="/api/file?path=${encodeURIComponent(f.path)}" target="_blank">${f.path}</a></td>
    <td style="white-space:nowrap;color:var(--muted)">${fmt(f.size)}</td>
    <td style="white-space:nowrap;color:var(--muted)">${f.mtime.slice(0,16)}</td>
  </tr>`).join('');
  el.innerHTML = `<p style="color:var(--muted);font-size:12px;margin-bottom:8px">
    ${data.files.length} files · <a href="/api/export-zip">Download all as ZIP</a></p>
    <table class="file-table">
      <thead><tr><th>Path</th><th>Size</th><th>Modified</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
}

// ── Blind Navigation Guide ──────────────────────────────────────────────────
async function loadGuide() {
  const data = await api('/api/sk3-guide');
  const tabs = document.getElementById('guide-tabs');
  const panels = document.getElementById('guide-panels');
  if (!data.guides) return;

  const keys = Object.keys(data.guides);
  const labels = {
    unlock:            '🔓 Unlock Device',
    tvout:             '📺 TV-Out Setup',
    copy_to_sd:        '💾 Copy to SD',
    passcode_bruteforce:'🔑 Try PINs',
    reset_lock:        '⚠️ Factory Reset',
  };

  // Load saved step progress from localStorage
  const progress = JSON.parse(localStorage.getItem('sk3_progress') || '{}');

  keys.forEach((key, i) => {
    const g = data.guides[key];
    const tab = document.createElement('button');
    tab.className = 'guide-tab' + (i === 0 ? ' active' : '');
    tab.textContent = labels[key] || g.title;
    tab.onclick = () => {
      document.querySelectorAll('.guide-tab').forEach(t => t.classList.remove('active'));
      document.querySelectorAll('.guide-panel').forEach(p => p.classList.remove('active'));
      tab.classList.add('active');
      document.getElementById('panel-' + key).classList.add('active');
    };
    tabs.appendChild(tab);

    const done = progress[key] || [];
    const stepItems = g.steps.map((s, si) => {
      const isDone = done.includes(si);
      return `<li class="${isDone ? 'done' : ''}" onclick="toggleStep('${key}', ${si}, this)">${s}</li>`;
    }).join('');

    const panel = document.createElement('div');
    panel.className = 'guide-panel' + (i === 0 ? ' active' : '');
    panel.id = 'panel-' + key;
    panel.innerHTML = `
      <div class="guide-note">${g.note}</div>
      <ol class="step-list">${stepItems}</ol>
      <div class="btn-row" style="margin-top:8px">
        <button class="btn secondary" style="font-size:12px" onclick="clearSteps('${key}')">
          Reset checklist
        </button>
      </div>`;
    panels.appendChild(panel);
  });
}

function toggleStep(key, idx, el) {
  el.classList.toggle('done');
  const progress = JSON.parse(localStorage.getItem('sk3_progress') || '{}');
  progress[key] = progress[key] || [];
  const i = progress[key].indexOf(idx);
  if (i === -1) progress[key].push(idx); else progress[key].splice(i, 1);
  localStorage.setItem('sk3_progress', JSON.stringify(progress));
}

function clearSteps(key) {
  const progress = JSON.parse(localStorage.getItem('sk3_progress') || '{}');
  delete progress[key];
  localStorage.setItem('sk3_progress', JSON.stringify(progress));
  document.querySelectorAll(`#panel-${key} .step-list li`).forEach(li => li.classList.remove('done'));
}

document.addEventListener('DOMContentLoaded', () => { refresh(); loadGuide(); });
</script>
</body>
</html>
"""


def create_app(output_dir: Path):
    try:
        from flask import Flask, Response, jsonify, request, send_file
    except ImportError:
        print("Flask not found. Run: pip install flask pyusb", file=sys.stderr)
        sys.exit(1)

    app = Flask(__name__)
    _screenshot_path = {"latest": None}

    @app.route("/")
    def index():
        return HTML

    @app.route("/api/status")
    def status():
        usb_devs = detect_usb_devices()
        adb_ok, adb_info = adb_check()
        mtp_ok, mtp_info = mtp_check()
        device_info = None
        if adb_ok:
            try:
                device_info = adb_device_info()
            except Exception:
                pass
        return jsonify(
            usb_devices=usb_devs,
            adb_ok=adb_ok,
            adb_serial=adb_info if adb_ok else None,
            adb_msg=adb_info if not adb_ok else None,
            mtp_ok=mtp_ok,
            mtp_msg=mtp_info if not mtp_ok else None,
            device_info=device_info,
            danger_note=DANGER_OS_NOTES,
        )

    @app.route("/api/pull-stream")
    def pull_stream():
        dest = output_dir / "files"

        def generate():
            messages = []
            lock = threading.Lock()

            def cb(msg):
                with lock:
                    messages.append(msg)

            def run():
                adb_ok, _ = adb_check()
                mtp_ok, _ = mtp_check()
                if adb_ok:
                    adb_pull_data(dest, progress_cb=cb)
                elif mtp_ok:
                    mtp_pull(dest, progress_cb=cb)
                else:
                    cb("No compatible device found for extraction.")
                cb("__done__")

            t = threading.Thread(target=run, daemon=True)
            t.start()

            while t.is_alive() or messages:
                with lock:
                    batch = messages[:]
                    messages.clear()
                for msg in batch:
                    yield f"data: {msg}\n\n"
                if not batch:
                    time.sleep(0.2)

            yield "data: __done__\n\n"

        return Response(generate(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.route("/api/contacts")
    def contacts():
        ok = adb_export_contacts(output_dir / "contacts")
        return jsonify(ok=ok, msg="" if ok else "ADB not available or contacts not accessible")

    @app.route("/api/screenshot")
    def screenshot():
        p = adb_screenshot(output_dir / "screenshots")
        if p:
            _screenshot_path["latest"] = p
            return jsonify(ok=True)
        return jsonify(ok=False, msg="screencap failed — check ADB connection")

    @app.route("/api/screenshot-image")
    def screenshot_image():
        p = _screenshot_path.get("latest")
        if p and Path(p).exists():
            return send_file(p, mimetype="image/png")
        return "No screenshot", 404

    @app.route("/api/files")
    def files():
        return jsonify(files=build_file_tree(output_dir))

    @app.route("/api/file")
    def file_dl():
        rel = request.args.get("path", "")
        target = output_dir / rel
        target = target.resolve()
        if not str(target).startswith(str(output_dir.resolve())):
            return "Forbidden", 403
        if not target.exists():
            return "Not found", 404
        return send_file(target, as_attachment=True)

    @app.route("/api/sk3-guide")
    def sk3_guide():
        return jsonify(guides=SK3_STEPS)

    @app.route("/api/export-zip")
    def export_zip():
        if not output_dir.exists():
            return "No data pulled yet", 404
        tmp = Path(tempfile.mktemp(suffix=".zip"))
        make_zip(output_dir, tmp)
        return send_file(tmp, as_attachment=True,
                         download_name=f"sidekick-rescue-{datetime.now().strftime('%Y%m%d')}.zip")

    return app


# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────

def cmd_detect(_args):
    print("Scanning USB bus…")
    devs = detect_usb_devices()
    if not devs:
        print("No devices found.")
        return
    for d in devs:
        tag = " ← SIDEKICK" if d["is_sidekick"] else ""
        print(f"  {d['vid']}:{d['pid']}  {d['name']}{tag}")


def cmd_pull(args):
    dest = Path(args.output) if args.output else OUTPUT_DIR / "files"
    adb_ok, adb_info = adb_check()
    if adb_ok:
        print(f"ADB device: {adb_info}")
        pulled = adb_pull_data(dest, progress_cb=print)
        print(f"Pulled {len(pulled)} path(s) → {dest}")
    else:
        mtp_ok, mtp_info = mtp_check()
        if mtp_ok:
            print("MTP device detected, copying files…")
            mtp_pull(dest, progress_cb=print)
            print(f"Done → {dest}")
        else:
            print(f"No extraction method available.\nADB: {adb_info}")
            usb_devs = detect_usb_devices()
            danger = any(d["os"] == "danger" for d in usb_devs if d["is_sidekick"])
            if danger:
                print(DANGER_OS_NOTES)


def cmd_serve(args):
    port = args.port
    output_dir = Path(args.output) if args.output else OUTPUT_DIR
    output_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(output_dir)
    print(f"sidekick-rescue UI → http://127.0.0.1:{port}")
    print(f"Output directory   → {output_dir}")
    print("Press Ctrl-C to stop.\n")
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)


def cmd_mirror(_args):
    if not shutil.which("scrcpy"):
        print("scrcpy not installed.  Install it with:  brew install scrcpy")
        print("scrcpy provides a live screen mirror over ADB.")
        sys.exit(1)
    adb_ok, info = adb_check()
    if not adb_ok:
        print(f"No ADB device: {info}")
        sys.exit(1)
    print("Launching scrcpy screen mirror…")
    subprocess.run(["scrcpy", "--window-title", "Sidekick Rescue – Screen Mirror"])


def main():
    p = argparse.ArgumentParser(
        prog="sidekick-rescue",
        description="USB data recovery for T-Mobile Sidekick / Danger OS devices",
    )
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("detect", help="Detect connected USB devices")

    pull_p = sub.add_parser("pull", help="Pull all data from connected device")
    pull_p.add_argument("-o", "--output", help="Destination directory")

    serve_p = sub.add_parser("serve", help="Launch web UI (default)")
    serve_p.add_argument("-p", "--port", type=int, default=8765)
    serve_p.add_argument("-o", "--output", help="Directory for recovered files")

    sub.add_parser("mirror", help="Live screen mirror via scrcpy (ADB devices only)")

    args = p.parse_args()

    if args.cmd == "detect":
        cmd_detect(args)
    elif args.cmd == "pull":
        cmd_pull(args)
    elif args.cmd == "mirror":
        cmd_mirror(args)
    else:
        # Default: serve
        args.port = getattr(args, "port", 8765)
        args.output = getattr(args, "output", None)
        cmd_serve(args)


if __name__ == "__main__":
    main()
