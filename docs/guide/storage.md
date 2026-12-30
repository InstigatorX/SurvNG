# Recordings & storage

SurvNG records your cameras around the clock and keeps pictures of each incident. This page shows how to choose how long that media is kept and where it is stored.

## What SurvNG keeps

| Kind | What it is |
| --- | --- |
| Main stream recordings | Full-quality continuous video |
| Substream recordings | Lighter continuous video from the camera's second stream |
| Incident snapshots | The pictures saved as evidence for each incident |
| Clips | Short videos made around incidents |
| Motion audits | Sample pictures of motion that did not become an incident |
| Exports | Videos you saved on purpose (see [Exports](exports.md)) |

## Where the settings are

Open **Admin → Storage & Retention** and choose a tab.

- **Locations** lists the disks or folders SurvNG writes media to.
- **Media** controls picture format and quality, clip length and playback options.
- **Retention & Cleanup** controls how long media is kept and when old media is removed.
- **Databases** shows database sizes, growth, write times and cleanup results. This report is read-only.

## Choose how long to keep video

1. Open **Admin → Storage & Retention → Retention & Cleanup**.
2. Set **Main stream (days)** and **Substream (days)**. The defaults are 7 and 21 days.
3. Set **Incident snapshots (days)**. The default is 1,095 days (three years).
4. Set **SurvNG storage limit**, the most space continuous recordings may use.
5. Leave **Start cleanup below** and **Clean back to** at their defaults (15% and 20% free) unless you have a reason to change them.
6. Click **Save changes** at the bottom of the page.

Automatic cleanup is off until you turn it on. The page shows a projection: how fast recordings grow, how much space is left, and what cleanup would remove. Click **Recalculate** to refresh it; nothing is deleted.

When the projection looks right, check **Automatically remove expired recordings and snapshots** and save. To remove expired media once, click **Clean up now** and confirm.

To keep one camera's video for a different time, open **Admin → Cameras**, choose the camera, open **Settings → Camera recording retention**, and enter its own number of days. Leave a field blank to use the global value.

An incident can still appear in the gallery after its video expires. To keep the whole visit, [export a clip](exports.md) before cleanup, then download it or select **Protect** in Exports.

## What cleanup never removes

- The newest five minutes of every recording.
- The single recording segment linked directly to an incident, if it has one. Other segments from the same visit can expire.
- Incident clips, the People page's face pictures and SurvNG's databases.
- Exports. They expire on their own schedule unless you protect them; see [Exports](exports.md).

Incident snapshots are removed only when they are older than **Incident snapshots (days)**, never to make room.

## More than one disk

Under **Locations** you can click **Add location** to use another disk. For each location you choose which kinds of media it accepts (**Media roles**). Turn on **Require a real mount** for network or removable disks, so SurvNG never writes into an empty folder when the disk is missing. Saving a location change briefly restarts cameras and recording.

SurvNG does not copy media between disks. Spreading media over several disks adds space, not a backup.

## Picture format

Under **Media → Evidence images**, **WebP (recommended)** is the default. You can switch to **JPEG** and change **Quality**. The change applies to new pictures only.

## Database cleanup

Under **Retention & Cleanup → Database cleanup**, leave **Remove unused database rows** off to count eligible rows without removing them. Turn it on and save to remove old working data that no incident needs. Check the results on **Databases**. This setting is separate from automatic media cleanup.

## Repair after a disk problem

**Admin → Storage Maintenance** checks that SurvNG's records still match the files on disk. **Quick Check** looks at recent media; **Full Scan** checks everything and can take a long time on network storage. **Repair Recent Findings** or **Repair Full Findings** clears records of files that are confirmed missing. Repairs never delete video or incident history.

## Tips

- Watch the projection for a few days before turning on automatic cleanup.
- Busy scenes, more cameras and higher resolution all use space faster.

More detail: [Storage retention](../storage-retention.md) and [Multi-disk media storage](../storage.md).
