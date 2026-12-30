# Concepts

The words SurvNG uses, in plain terms.

| Term | Meaning |
| --- | --- |
| **Camera** | A network camera that sends video to SurvNG. |
| **Stream** | A camera's video feed. Most cameras have two: **main** (full quality, used for recording) and **sub** (lighter, used for watching live). |
| **Recording** | SurvNG records continuously, not only when something happens. You scrub this history in **Timeline**. |
| **Motion** | Something in the picture changed. The camera can report it, or SurvNG can notice it itself. Validated motion can become a motion-only incident where your [zones](zones.md) allow it. |
| **Object detection** | An optional step where SurvNG looks at the picture and names what it sees, such as a person, car or dog. |
| **Incident** | A period of activity you can review across cameras. Objects, motion, a doorbell press or speech can start one. The incident can outlast its recording. |
| **Observation** | Something SurvNG noticed but did not (or not yet) turn into an incident. You rarely need these; open them with **Review observations** on an incident that was not confirmed. |
| **Zone** | An area you draw on a camera's picture, such as a doorway or driveway, to watch it closely or to ignore it. |
| **Export** | A clip or timelapse made from recordings. Download or protect it to keep it past its expiry. |
| **Smart Search** | Finding video by describing it in words, such as "person with a red jacket". |
| **People** | Where you name the faces SurvNG has seen, so it can recognise them later. |
| **Classifier** | Teaches SurvNG to tell kinds of an object apart, such as a UPS van from a FedEx van. |
| **Admin** and **Viewer** | The two sign-in roles. Admins change settings and mark incidents reviewed; viewers can watch and search. |
| **Assistant** | The sparkle button. An AI helper that answers questions about your cameras and incidents. It cannot change settings by itself. |

## How the pieces fit

1. Cameras send video. SurvNG records all of it.
2. When something moves, SurvNG takes a closer look.
3. If it finds real activity, such as a person or a car arriving, it creates an **incident** and can notify you.
4. You review incidents, scrub the recordings around them, and export clips you want to keep.
