# My Ride K-12 Home Assistant Integration

A custom Home Assistant integration for **My Ride K-12** (by Tyler Technologies) that allows tracking school buses in real-time and bringing student route, schedule, and stop information into your Home Assistant instance.

This integration has been reverse-engineered from the My Ride K-12 API and authentication flows.

---

## Features

* **Real-time Bus tracking (`device_tracker`):** Shows the live location, heading, speed, and last reporting time of the active school bus assigned to your student's routes. Plot them directly on your Home Assistant Map cards.
* **Student Route Sensors (`sensor`):** 
  * **Next Bus Stop:** Reports the name of the next scheduled stop, along with attributes for planned arrival time, actual arrival time, eta, and bus number.
  * **Bus Status:** Reports status (e.g., *On Time*, *Late*, *Early*, *Completed*, *Not Active*) and attributes like the driver's name.
* **Dynamic Polling:** Uses a smart update coordinator that polls bus locations every **30 seconds** only when a route is scheduled to run today and the current time is active. Otherwise, it scales back to **15 minutes** (passive mode) to prevent API rate-limiting or account lockout.
* **Self-Healing Auth:** Signs in once through the My Ride K-12 website, then renews the Cognito access token with the refresh token in the background. If the refresh token is rejected, Home Assistant asks you to re-authenticate.

---

## Installation

### Method 1: HACS (Recommended)

1. Open **HACS** in your Home Assistant instance.
2. Click the three dots `...` in the top right corner and select **Custom repositories**.
3. Paste the URL of this repository: `https://git.52203.net/jrittenh/ha-myride` (or your public git mirror).
4. Select **Integration** as the Category and click **Add**.
5. Once added, click **Download** on the My Ride K-12 integration card.
6. **Restart Home Assistant** to load the integration.

### Method 2: Manual

1. Download the repository source code zip file.
2. Extract and copy the `custom_components/myride` folder into your Home Assistant directory under `config/custom_components/`.
   The final path should look like: `config/custom_components/myride/manifest.json`.
3. **Restart Home Assistant** to load the integration.

---

## Configuration

1. In Home Assistant, navigate to **Settings** -> **Devices & Services**.
2. Click **Add Integration** in the bottom right corner.
3. Search for **My Ride K-12** and select it.
4. Choose the **sign-in site**. Most districts use the generic site (**My Ride K-12 (generic site)**); districts whose sign-in goes through their own SSO use their own site — for example **FCPS My Ride** for FCPS (`fcps.myridek12.tylerapp.com`).
5. Sign in through the My Ride K-12 website. My Ride K-12 only allows sign-in through its hosted login page, and the only place it can send you afterwards is its own website, so this takes a copy and paste:
   1. In your browser, press F12, open the **Network** tab and tick **Preserve log**.
   2. In that tab, open the sign-in link shown in the form and sign in (the same email and password as the mobile app / website).
   3. The website shows its own page. In the Network list, right-click the row that starts with `login-callback?code=` and choose **Copy URL**. (Or open the `authorize` row and copy its `location` response header.)
   4. Paste it into the form within 5 minutes. The code works once.
6. If your account is associated with multiple school districts (tenants), you will be presented with a dropdown list to choose which district to track.
7. Click submit to complete setup. Your students, sensors, and bus trackers will be automatically discovered.

### Automatic sign-in (FCPS only, optional)

FCPS My Ride sign-ins last 5 days, and refreshing doesn't extend them, so normally Home Assistant asks you to sign in again every few days. With automatic sign-in, Home Assistant signs in to FCPS again by itself before the sign-in runs out.

To set it up, go to **Settings** -> **Devices & Services** -> **My Ride K-12** -> **Configure**, and enter your FCPS user name and password. FCPS then asks for the 6-digit code from your authenticator app, once. After that, FCPS remembers Home Assistant and doesn't ask for a code again. **Configure** also lets you change the sign-in or turn automatic sign-in off.

* **What's stored:** your FCPS user name and password, and a random device ID, in the config entry (Home Assistant's `.storage`, in plain text, so also in your backups). Turning automatic sign-in off removes them. No authenticator secret is stored; the code is entered by you, once. **Download diagnostics** on the entry hides them, along with the refresh token and district.
* **Your FCPS account** lists Home Assistant as a trusted device named "Home Assistant". If you remove it there, automatic sign-in stops until you set it up again with a new code.
* **The risk, before you turn it on:** the stored password plus the device ID is a complete FCPS sign-in that **skips your authenticator code**. The rest of the device profile is the same for everyone and is in this repository's code. Anyone with a copy of your Home Assistant config folder or an unencrypted backup could sign in to your whole FCPS account (not just My Ride) as your trusted device, until you change the password or remove the device. This is how Home Assistant integrations usually store credentials, since Home Assistant has no secret store, but here it also gets around two-factor sign-in. To reduce the risk:
  * Keep Home Assistant on your own network, not exposed to the internet, and keep your backups encrypted (the default in recent versions). Don't share or upload `.storage` or an unencrypted backup.
  * Use a password for FCPS that you don't use anywhere else.
  * If a copy may have leaked, remove "Home Assistant" from your FCPS trusted devices and change your FCPS password, then set up automatic sign-in again.
  * If that's more risk than you want, leave it off and sign in by hand when Home Assistant asks, every 5 days.
* **If it fails** (for example, after you change your FCPS password), Home Assistant shows a repair, **Automatic sign-in needs attention**, saying why, and you sign in by hand as before. It tries at most once an hour, and doesn't retry a rejected password until you fix it in **Configure**.

### Upgrading from 0.2.x

My Ride K-12 turned off the username/password sign-in (`USER_PASSWORD_AUTH`) that 0.2.x used, so 0.2.x fails with `USER_PASSWORD_AUTH flow not enabled for this client`. After upgrading, Home Assistant shows **Re-authenticate** on the existing My Ride K-12 entry. Sign in as above; your entities stay as they are, and the stored password is removed.

---

## Security & Privacy

* **100% Local Execution:** All network communication goes directly from your local Home Assistant instance to the official Tyler Tech endpoints (`https://myridek12.tylerapi.com` and Cognito). No intermediate servers, proxies, or analytics trackers are used.
* **Storage:** Your password is never seen or stored by Home Assistant; you type it only on the My Ride K-12 login page. (The one exception is FCPS [automatic sign-in](#automatic-sign-in-fcps-only-optional), which you turn on yourself and which stores your FCPS user name and password.) The Cognito refresh token is stored in the config entry (Home Assistant's `.storage`, in plain text like other integrations' credentials, so it is also in your backups), so the integration can renew access after a restart. Access and ID tokens are held in memory. If the refresh token is rejected, Home Assistant asks you to re-authenticate.
* **Recorded data:** The entities hold student names, stop locations, the driver's name and bus positions, and each live bus position fires a `myride_telemetry_updated` event; Home Assistant's recorder keeps both by default. To keep the events out of the database, add `myride_telemetry_updated` to `recorder: exclude: event_types:`.
* **Log Sanitization:** Sensitive private data (e.g., student names, home addresses, coordinates, and Cognito Bearer headers) are filtered and never logged to `homeassistant.log`, even when debug logging is active.

---

## Development

This project uses `uv` for python virtualenv and package management.

### Run Tests locally

Install dev dependencies and run the `pytest` test suite:
```bash
uv run pytest
```

### CI/CD

Forgejo Actions CI configurations are located in `.forgejo/workflows/ci.yml` and execute automatically on pushes/PRs to the `main` branch to run the test suite.

---

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
