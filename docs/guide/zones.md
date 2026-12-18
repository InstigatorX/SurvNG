# Zones

Zones tell SurvNG which parts of a camera's picture matter. Use them to watch a doorway or a driveway and to ignore a busy street or a tree that never stops moving.

## How zones work

A zone is a shape you draw on the camera's picture. An object is in a zone when the middle of the bottom edge of its box, roughly where it stands, is inside the shape.

Each zone has two switches:

| Switch | Choice | What it does |
| --- | --- | --- |
| **Motion** | **Report** | Movement here can become a motion incident when no object explains it |
| | **Detect** | Movement here still makes SurvNG look for objects, but never becomes a motion incident by itself. Use it where movement is too noisy to matter alone, like a lawn in wind or snow. |
| | **Ignore** | SurvNG's own motion analysis ignores movement here, and it never becomes a motion incident (see [Motion & detection](motion-detection.md)). Objects here are only found through movement elsewhere. Use it for a flag, a tree, a pulsing light or a road at the edge of the picture. |
| **Objects** | **Report** | Objects here can become object incidents |
| | **Ignore** | Objects here never become object incidents, even where another zone reports them. Their movement can still count as motion. |
| | **No Effect** | This zone doesn't judge objects; other zones, or the rest of the picture, decide. Use it for a zone that exists only for its **Motion** switch. |

**Ignore** and **No Effect** only differ where something else would report the object. A zone over a garden light on a lawn that reports people shows the difference: with **No Effect**, a person standing by the light still makes an object incident; with **Ignore**, they don't.

An incident is an object incident when an object counts, otherwise a motion incident when motion counts. See [Object and motion incidents](../detection-settings.md#object-and-motion-incidents) for every combination.

Once a camera has at least one zone that reports objects, only objects and motion inside such a zone count. A camera without zones uses the whole picture. To count objects anywhere while still using zones, set the camera's **Incident eligibility** on its **Motion/Object** tab to **Zones + Full Frame**.

## Draw a zone

![The zone editor with a driveway zone and an ignored tree](images/zones-editor.png)

1. Open **Admin → Cameras**, pick the camera, and open its **Zones** tab.
2. Choose **Add Zone**.
3. Click on the picture to place at least three corners. After that, each click adds a corner on the nearest edge. Drag a corner to move it. **Undo Point** removes the last corner you added.
4. Give the zone a **Name** and choose its **Motion** and **Objects** switches.
5. Choose **Save changes**. Zone changes apply without restarting the camera.

Scroll or use the zoom buttons to place corners precisely.

## Zone settings

| Setting | Meaning |
| --- | --- |
| **Object Classes** | Which kinds of object **Objects** applies to. **All classes** is the default. |
| **Confidence** | A different confidence for objects in this zone. Leave it empty to use the site setting. |
| **HA/MQTT Notifications** | Whether incidents in this zone are sent to Home Assistant and MQTT |
| **Enabled** | Turn the zone off without deleting it |

## Examples

- Porch: a zone over the porch floor that reports objects, with **Object Classes** set to `person`.
- Driveway: a zone that reports objects over your driveway only, not the street beyond it.
- Waving tree or pulsing garden light: a zone over it with **Motion** set to **Ignore** and **Objects** set to **No Effect**.
- Lawn that moves in wind or snow: **Motion** set to **Detect** and **Objects** set to **Report** for `person`, `cat` and `dog`.
- Neighbour's parked cars: a zone over their drive with **Objects** set to **Ignore** and **Object Classes** set to `car`.
- Pets on the lawn: **Objects** set to **Ignore** for `cat` and `dog`. Set **Motion** to **Detect** too if a pet's movement should not make a motion incident either; people there are still found.

## Tips

- Start with one simple zone per camera and add more only when you see a need.
- Draw where people and vehicles stand, not where their heads or roofs are.
- Look at zones again when the seasons change the foliage.
- Zones do not change how the camera looks on **Live**.

**More detail:** [Motion triggers and validation](../adaptive-motion.md#ema-exclusion-zones) · [Detection settings](../detection-settings.md#zone-rules)
