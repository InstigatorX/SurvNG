# Access

This page shows how to make people sign in to SurvNG, manage their accounts, and serve SurvNG over HTTPS. All of it is under **Admin → Users & Access**.

## Is my SurvNG open?

When sign-in is off, anyone who can open SurvNG's address can watch your cameras and change settings. That is acceptable only on a home network you fully trust. Turn sign-in on before you let anyone else on the network, and always before you reach SurvNG from the internet.

If SurvNG will not start while sign-in and API tokens are both off, a safety check has stopped it. It is not a replacement for sign-in. See [Access and security reference](../access-security.md#network-binding) for how to fix it.

## Roles

| Role | Can do |
| --- | --- |
| **Admin** | Everything, including settings, users, exports, People, the assistant and the Classifier |
| **Viewer** | Watch live video and look through Incidents, Timeline, Exports, Search and Property. A viewer cannot change anything, and does not see Admin, the Classifier or the assistant. People is only for administrators: a viewer who opens it sees just a message saying so |

Home Assistant and other automations do not use these accounts. They use API tokens; see [Integrations](integrations.md).

## Turn on sign-in

1. Open **Admin → Users & Access → Users & sign-in**.
2. Under the user list, enter a **Username**, **Display name** and **Password** (at least 8 characters), choose **Admin** as the **Role**, and click **Add user**.
3. Check **Require sign-in for the browser console**.
4. Click **Save changes**.

**Session length (days)** sets how long a browser stays signed in. The default is 14 days.

## The first administrator

If you turn on sign-in before adding any user, SurvNG shows **Create the administrator** the next time it is opened. From a browser on the SurvNG computer itself, using the address `127.0.0.1`, just fill it in. From any other computer, SurvNG also asks for a **Setup token**, so a stranger cannot claim your system first. The token is in a file named `bootstrap.token` in the recordings folder you chose when installing (`/srv/survng/media` unless you changed it). For example:

```bash
sudo cat /srv/survng/media/bootstrap.token
```

Paste it into **Setup token**. SurvNG deletes the file once the administrator exists.

## Manage users

- Add users at any time with **Add user**. New users, role changes, new passwords and deleted users take effect at once.
- To change a password, type the new one in the user's row and click **Set password**. Changing a password signs that user out of their other browsers.
- While sign-in is required, the last administrator cannot be made a Viewer. Deleting the last administrator turns sign-in off.

## See who is signed in

**Sessions** lists every signed-in browser, with its address and when it was last seen. **End session** signs that browser out on its next request.

## Sign-out and cached pictures

To keep the incident gallery fast, your browser keeps copies of incident pictures for up to 30 days. **Sign out** asks the browser to delete those copies. Browsers do this only over HTTPS (or on the SurvNG computer itself), so on a shared computer use HTTPS and sign out, or use a private window. Details: [Access and security reference](../access-security.md#sign-out-and-the-browser-cache).

## Serve SurvNG over HTTPS

HTTPS encrypts everything between the browser and SurvNG. On a home network you can do this without any other software:

1. Open **Admin → Users & Access → HTTPS certificates**.
2. Enter the **Hostname** people use to reach SurvNG, for example `survng.local`.
3. Click **Generate self-signed**, or under **Upload certificate** choose your certificate and private key files (or paste them) and click **Store uploaded certificate**.
4. Check **Serve SurvNG over HTTPS**.
5. Click **Restart with HTTPS**. Live view and playback pause briefly. If the address changes (to `https://` or another port), SurvNG shows the new address as a link. The page opens it by itself only when your browser already trusts the certificate; with a self-signed certificate, or when switching from `https://` back to `http://`, click the link once the old address stops answering, and accept the certificate warning if one appears.

A self-signed certificate makes the browser warn you until you tell it to trust the certificate. That is expected on a home network.

If SurvNG shows an error instead of restarting, read it first. If it mentions storage work (a storage check or a media export), wait for that work to finish or cancel it (storage checks are under **Admin → Storage Maintenance**), then click **Restart with HTTPS** again. If it says SurvNG is already restarting, wait for it. If the error says SurvNG cannot restart itself, or SurvNG still opens over plain HTTP after the restart, your server starts SurvNG in a way that cannot use this button or built-in HTTPS. Whoever installed SurvNG (you or someone else) needs to change how it is started: see [Restarting from the web interface](../operations.md#restarting-from-the-web-interface) and [Access and security reference](../access-security.md#network-binding).

To reach SurvNG from the internet, put it behind a reverse proxy instead: [Reverse proxy](reverse-proxy.md).

## Trusted proxies

**Trusted proxies** lists the reverse proxies SurvNG believes about the visitor's real address and whether they used HTTPS. Leave it at the default unless you set up a reverse proxy on another computer; [Reverse proxy](reverse-proxy.md) explains what to enter.

More detail: [Access and security reference](../access-security.md).
