# Troubleshooting

Start with **Admin → Overview**. It lists what needs attention, each camera's status and recent activity. **Admin → Health** has more detail, and **Admin → Logs** shows recent messages.

## A camera shows no picture

1. Check the camera has power and is on the network: open its stream address in another player, such as VLC.
2. In **Admin → Cameras**, check the stream addresses, user name and password.
3. Check the camera's live status: on its tile in **Live** (when the tile is wide enough), in **Admin → Overview**, or on the camera's page in **Admin → Cameras**. **RECON** or **Reconnecting** means SurvNG cannot get a picture but keeps trying on its own. Steps 1 and 2 usually fix this. **OFFLINE** or **Offline** means SurvNG has stopped trying. **Admin → Health** and **Admin → Logs** show why.

## Timeline is empty

- Give a new camera a few minutes, then look near "now".
- In **Admin → Cameras**, check the camera is enabled and recording.
- In **Admin → Storage & Retention**, check the recordings disk has free space.

## No incidents appear

- Walk past the camera, then wait a minute. Incidents appear once SurvNG has had a closer look.
- Check object detection is on in **Admin → Detection**.
- Check **Objects** and **Motion** separately in your zones. Ignoring an object can still allow its movement to create a motion incident. See [Zones](zones.md).
- **Admin → Motion Audit** shows what SurvNG looked at and why it did not keep it.

## Too many incidents

- Draw a zone over trees, a busy road or a flag. Set **Motion** to **Ignore** to exclude movement there and **Objects** to **Ignore** for any object classes you want to exclude. See [Zones](zones.md).
- Raise **Incident confidence** in **Admin → Detection**. See [Motion & detection](motion-detection.md).
- **Admin → System review** suggests site-wide changes based on what it has seen.

## Disk is filling up

Automatic media cleanup is off by default. Open **Admin → Storage & Retention → Retention & Cleanup** and select **Recalculate** to preview what would be removed. Check the plan before choosing **Clean up now** for a single run. For ongoing cleanup, enable **Automatically remove expired recordings and snapshots** and save. See [Recordings & storage](storage.md).

## I cannot sign in

Ask an administrator to reset your password in **Admin → Users & Access**. If no administrator can sign in, the person who installed SurvNG can turn sign-in off on the server and set a new password; see [Access and security reference](../access-security.md#first-administrator).

## Asking for help

**Download support bundle** (in **Admin → Overview** and **Admin → Diagnostics**) saves one report to send with your question. It contains status, safe settings and logs, never video, pictures, passwords or camera addresses.

More detail for administrators: [Operations](../operations.md).
