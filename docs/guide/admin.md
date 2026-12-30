# Admin

**Admin** is where you set SurvNG up and check that it is working. Only administrators see it. Its sections are grouped into Setup, Observe and Maintain.

## Overview

![Admin Overview](images/admin-overview.png)

**Overview** is the first section. Admin then reopens whichever section you used last. Overview shows what needs attention, how many cameras are recording, and recently saved changes. It also has **Add camera** and **Download support bundle**.

## Setup

| Section | What you do there | Read more |
| --- | --- | --- |
| **Cameras** | Add cameras, set their video, motion behavior and zones | [Cameras](cameras.md), [Zones](zones.md) |
| **Detection** | Object detection, camera routes, depth, Smart Search, motion validation, faces and speech | [Motion & detection](motion-detection.md) |
| **Storage & Retention** | Where recordings go and how long they are kept | [Recordings & storage](storage.md) |
| **Integrations** | API tokens, MQTT, Home Assistant and the AI provider | [Integrations](integrations.md), [AI assistant](assistant.md) |
| **HomeKit** | Pair cameras with Apple Home | [HomeKit](homekit.md) |
| **Users & Access** | Accounts, sessions, HTTPS and trusted proxies | [Access](access.md), [Reverse proxy](reverse-proxy.md) |
| **Server** | Time zone, appearance, the Live weather tile and updates | [Weather](weather.md) |

## Saving changes

Settings are not applied until you save. The bar at the bottom of Admin shows unsaved changes and has **Discard**, **Review changes** and **Save changes**. Most changes apply without interrupting cameras; a few reconnect the affected cameras or services, and the bar says so.

## Observe

- **Activity** shows object incidents by camera, object, zone, hour and [priority](incidents.md#incident-priority). Select a day on the chart to open the matching incidents.
- **Health** shares its tabs with **Activity**. **Telemetry** lists findings and each camera's reliability over the last 2 hours or 7 days, with **Detailed telemetry** below. **Detection at a glance** summarises the last seven days of detection and links to the setting to change.
- **Motion Audit** lists motion SurvNG checked without creating an incident. Filter by **Category** (**Visual backup**, **Active-event follow-up**, **Filtered motion**) and **Outcome** (**Object found**, **No object**, **Detection skipped**), and open a sample to see the picture.
- **Logs** shows recent server messages. Use it when something fails and the reason is not shown elsewhere.

## Maintain

- **System review** reads how detection has been doing and lists a few suggested changes, each with **Apply** or **Not now**, and lets you **Roll back** a change later. Set its **Cadence** to **Weekly**, **Daily** or **Off**, or choose **Review now**. The weekly review also samples pictures from each camera and needs an AI provider (see [AI assistant](assistant.md)). **Let SurvNG make small motion adjustments on its own** applies allowed changes on the weekly run and undoes them if results get worse.
- **Diagnostics** shows **Models & Hardware**, has **Download support bundle** (a redacted report to share when you need help, with no video or pictures), and can start **Temporary diagnostics** for the whole system, the object detector, storage or one camera, for a limited time.
- **Storage Maintenance** compares the files on disk with SurvNG's records. **Quick Check** looks at recent media, **Full Scan** checks everything, and **Repair Recent Findings** or **Repair Full Findings** clears records of files that are confirmed missing. It never deletes recordings or incident history.

## A good first pass

1. **Cameras**: add each camera and check it appears on **Live**.
2. **Storage & Retention**: set how many days you can afford to keep.
3. **Detection**: turn on object detection.
4. **Health**: check that cameras are online and recording.
5. After a day, skim **Motion Audit** and **Detection at a glance** to see whether zones or settings need a nudge.

**More detail:** [Admin operations](../admin-operations.md) · [Configuration application](../configuration-application.md)
