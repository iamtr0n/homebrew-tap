class SidekickRescue < Formula
  desc "USB data recovery and screen visualizer for T-Mobile Sidekick / Danger OS devices"
  homepage "https://github.com/iamtr0n/homebrew-tap"
  url "https://raw.githubusercontent.com/iamtr0n/homebrew-tap/main/scripts/sidekick_rescue.py"
  version "1.0.0"
  sha256 "8e8933e9825adc0e30243d3fcc3e1dbd85ccebd0c31f363dff636e8ebae5a0b3"

  depends_on "python@3.12"
  depends_on "libusb"
  # android-platform-tools provides adb — needed for Sidekick 4G / Android devices
  depends_on "android-platform-tools" => :optional

  def install
    # Install the recovery script into libexec
    libexec.mkpath
    libexec.install "sidekick_rescue.py"

    # Create a virtualenv and install Python deps
    python = Formula["python@3.12"].opt_bin/"python3.12"
    system python, "-m", "venv", libexec/".venv"
    pip = libexec/".venv/bin/pip"
    system pip, "install", "--quiet", "--upgrade", "pip"
    system pip, "install", "--quiet", "flask>=3.0", "pyusb>=1.2"

    # Wrapper script
    (bin/"sidekick-rescue").write <<~EOS
      #!/bin/bash
      exec "#{libexec}/.venv/bin/python" "#{libexec}/sidekick_rescue.py" "$@"
    EOS
    chmod 0755, bin/"sidekick-rescue"
  end

  def caveats
    <<~EOS
      Sidekick Rescue is installed!

      ─────────────────────────────────────────────────────────────────
      IMPORTANT — Danger OS devices (Sidekick I/II/3/LX/Slide/PV200):
      ─────────────────────────────────────────────────────────────────
      Pre-Android Sidekick devices stored user data on Danger's cloud
      servers (contacts, calendar, email, AIM). Those servers were shut
      down by Microsoft in 2011 — that cloud data is no longer accessible.

      What CAN still be recovered:
        • Photos, ringtones, wallpapers  →  stored on the SD card
        • Anything you manually copied to the SD card

      USB is charge-only on all production Danger OS Sidekick firmware.
      There is NO standard USB data protocol — the official Sidekick
      Desktop Interface software used a proprietary USB HID channel that
      was never publicly documented.

      Workarounds when the screen is dead:
        1. TV-out cable: Sidekick 3/LX/Slide have a 3.5mm A/V output.
           Plug into a TV (composite), then navigate:
             Jumplist → Settings → Memory Card → Copy All to Card
        2. Bluetooth: pair a phone as a Bluetooth peripheral and use
           OBEX to pull the vCard/vCal data (device must be on and
           showing Bluetooth prompt — limited without the screen).
        3. Hardware: the board has a UART debug header. With a 3.3V
           USB-serial adapter and the right baud rate (115200) you can
           reach a shell on some firmware builds.

      ─────────────────────────────────────────────────────────────────
      Android Sidekick 4G:
      ─────────────────────────────────────────────────────────────────
      Enable USB Debugging on the device, then:

        sidekick-rescue serve     # web UI at http://127.0.0.1:8765
        sidekick-rescue pull      # CLI extraction to ~/sidekick-rescue-output
        sidekick-rescue mirror    # live screen mirror (requires scrcpy)

      ─────────────────────────────────────────────────────────────────
      Screen mirror (Sidekick 4G only):
        brew install scrcpy
        sidekick-rescue mirror

    EOS
  end

  test do
    assert_match "sidekick-rescue", shell_output("#{bin}/sidekick-rescue --help 2>&1 || true")
    system bin/"sidekick-rescue", "detect"
  end
end
