# RM Lab Field (Android)

Companion app for Samsung Galaxy (Android 10+) for **Remote Monitor Lab**:

- **Capture / Upload**: take a photo or pick from gallery, attach GPS coordinates (Fused Location Provider with EXIF fallback), notes, tags, and an optional **Pin on map** marker. Uploads that fail while offline are kept in a local queue (`filesDir/queue/`) and synced on demand.
- **Dashboard**: embedded `WebView` (plus "Open in browser") pointed at your LAN URL when on-site or the local SSH tunnel when away.
- **SSH Tunnel**: foreground service (`TunnelService`) running a key-only local port forward (`127.0.0.1:18080 -> hub:127.0.0.1:8080`) using `mwiede:jsch` with `ed25519` keys and TOFU host-key pinning.

## Build the APK

### Option 1: GitHub Actions (recommended)
Push changes under `apps/android/` (or manually run **Build Android APK** in the repo's **Actions** tab). Download the `rmlab-field-debug-apk` artifact and sideload `app-debug.apk` onto your Galaxy phone.

### Option 2: Android Studio
Open `apps/android/` in Android Studio (JDK 17, Android SDK 35) and run or build the debug APK.

## Hub SSH tunnel setup

1. In the app, open **Tunnel → Generate SSH key** and tap **Copy public key**.
2. On the hub, create the locked-down tunnel user (can only forward `127.0.0.1:8080`, no shell, no password auth):
   ```bash
   sudo ./scripts/setup-tunnel-user.sh "ssh-ed25519 AAAA... rmlab-field"
   ```
3. On your property router, give the hub a DHCP reservation (`192.168.1.12`) and forward an external port (e.g. `22` or `22222`) to `192.168.1.12:22`.
4. In the app's **Tunnel** tab, enter your public IP or DDNS hostname, SSH user (`rmlab-tunnel`), and external port, tap **Save settings**, then **Connect tunnel**.
