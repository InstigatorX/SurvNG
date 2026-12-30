# Admin operations

Use [Admin](guide/admin.md) to check activity and camera health, investigate motion, run diagnostics and manage updates.

## Activity

**Admin → Activity** and **Admin → Health** share three tabs. **Activity** counts incidents with qualifying objects. A visit with several events counts once. Motion-only, doorbell-only and speech-only incidents and parked vehicles in the background do not add to the totals.

Select a priority above the chart to filter the page. Select a day to open the matching incidents, or a colour within the bar to see only that priority. See [Incident priority](guide/incidents.md#incident-priority) for rules and examples.

## Health

**Health → Telemetry** lists findings (only checks that are not within their normal range), each camera's reliability over 2 hours or 7 days, and **Detailed telemetry** with raw counters. **Refresh** reloads it; the camera picker narrows it to one camera.

**Health → Detection at a glance** combines the last seven days of incidents with live detector health, per site and per camera. Its cards include:

| Card | What it reports |
| --- | --- |
| **What starts an incident** | Whether incidents started from camera notices or visual backup. A high backup share alone does not mean ONVIF has failed; the card also checks that notices still arrive and correlate. |
| **Detection engine** | Configured and running detector workers, queue pressure and failures |
| **Visual analysis** and **Visual analysis capacity** | Whether **Simultaneous EMA cameras** is delaying EMA analysis |
| **Visual backup results**, **Extra check on filtered motion**, **Extra detector checks** | What backup and double-check passes found |
| **What can become an incident** | The effective incident eligibility |

Each card links to the setting that owns it. Change one setting, then watch the summary again before changing another.

## Motion Audit

Motion Audit lists motion that was analyzed without creating an incident, with its saved picture. **Category** filters by **Visual backup** (EMA backup attempts), **Active-event follow-up**, or **Filtered motion** (EMA rejections, saved at the **Save rejected motion images** rate, latest 100 per camera). **Outcome** filters by **Object found**, **No object** or **Detection skipped**. Audit rows not linked to an incident are removed by [database cleanup](storage-retention.md#database-cleanup).

## System review

System review is configured by `system_review` in `config.json`.

| Interface label | Key | Default | Meaning |
| --- | --- | --- | --- |
| **Cadence** | `cadence` | `off` | `daily`, `weekly` or `off` |
| **Let SurvNG make small motion adjustments on its own** and **Advanced** | `automatic_classes` | empty | Kinds of change the weekly pass may apply without asking |

- The daily pass reads stored evidence and adds site notes; it does not propose setting changes. It needs no AI provider.
- The weekly pass samples every detection-enabled camera and ranks a few suggestions against site load and zone policy. It uses the configured AI provider and can upload retained images to it; without a provider, only the daily pass runs. **Review now** starts a pass at once.
- Nothing changes until you **Apply** a suggestion, unless its kind is allowed to run automatically. **Roll back** puts an applied change back. A dismissed (**Not now**) suggestion cannot be applied.
- Automatic changes are watched; if results get worse, the old values are restored and that kind of change is turned off.

Kinds of change that can be automatic:

| Kind | Settings |
| --- | --- |
| How easily motion counts | Sensitivity, Stationary object policy |
| Picture size for motion checks | Analysis size |
| Backup alerts from the video | Visual backup grace, confidence, strong samples, cooldown and limit |
| A second look at close calls | Borderline rescue and margin |
| Follow the site setting | Return a camera to the site value when that does not change what it does today |

## Diagnostics

**Diagnostics** shows **Models & Hardware** (model evaluation and accelerator readiness), **Support bundle**, and **Temporary diagnostics**.

- **Download support bundle** (also on **Overview**) saves one redacted JSON report to share when asking for help. Contents, limits and the API are in [Operations](operations.md#support-bundle).
- **Temporary diagnostics** captures detailed data for 15 minutes, 1 hour, 6 hours or 24 hours, scoped to the entire system, the object detector, storage or one camera. Sessions stop on their own and never include images, video or credentials.

## Storage Maintenance

Storage Maintenance compares media on disk with SurvNG's databases.

- **Quick Check** covers recent media and the newest index rows, so it does not saturate network storage.
- **Full Scan** checks the whole library, shows progress and can be cancelled.
- **Repair Recent Findings** or **Repair Full Findings** clears index rows and media links that are confirmed missing, and checks a small batch of older recording metadata. Flaky or offline storage never causes valid records to be removed, and repair never deletes media or incident history.
- API: `GET`, `POST` (`{"apply": bool, "full": bool}`) and `DELETE /api/maintenance/storage`.

A configuration change that reloads all cameras is refused while storage work is running. See [Storage retention](storage-retention.md) and [Multi-disk media storage](storage.md).

## Updates

**Server → Update branch** chooses the Git branch used by **Check for Updates** and **Update**. It is available only on a Git checkout that has the branch; Docker installations update by pulling a new image.

## Host runtime status

On the server, `./survngctl status` prints a read-only snapshot of the running service. Socket path, access and options are in [Local status: survngctl](operations.md#local-status-survngctl).
