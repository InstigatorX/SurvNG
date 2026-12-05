# Zones

Zones tell SurvNG which parts of a camera's picture matter. Use them to watch a doorway or a driveway and to ignore a busy street or a tree that never stops moving.

## How zones work

A zone is a shape you draw on the camera's picture. An object is in a zone when the middle of the bottom edge of its box, roughly where it stands, is inside the shape.

| Behavior | What it does |
| --- | --- |
| **Incident** | Objects here can become incidents |
| **Ignore** | Objects here never become incidents |
| **No object effect** | The zone does nothing for objects. Use it with **Exclude from EMA**. |

**Exclude from EMA** works separately from the behavior: SurvNG's own motion analysis ignores movement inside the zone (see [Motion & detection](motion-detection.md)). Use it for a flag, a tree or a road at the edge of the picture.

Once a camera has at least one **Incident** zone, only objects inside an Incident zone count. A camera without zones uses the whole picture. To count objects anywhere while still using zones, set the camera's **Incident eligibility** on its **Motion/Object** tab to **Zones + Full Frame**.

## Draw a zone

![The zone editor with a driveway zone and an ignored tree](images/zones-editor.png)

1. Open **Admin → Cameras**, pick the camera, and open its **Zones** tab.
2. Choose **Add Zone**.
3. Click on the picture to place at least three corners. After that, each click adds a corner on the nearest edge. Drag a corner to move it. **Undo Point** removes the last corner you added.
4. Give the zone a **Name** and choose its **Behavior**.
5. Choose **Save changes**. Zone changes apply without restarting the camera.

Scroll or use the zoom buttons to place corners precisely.

## Zone settings

| Setting | Meaning |
| --- | --- |
| **Object Classes** | Which kinds of object the zone applies to. **All classes** is the default. |
| **Confidence** | A different confidence for objects in this zone. Leave it empty to use the site setting. |
| **HA/MQTT Notifications** | Whether incidents in this zone are sent to Home Assistant and MQTT |
| **Enabled** | Turn the zone off without deleting it |

## Examples

- Porch: an **Incident** zone over the porch floor, with **Object Classes** set to `person`.
- Driveway: an **Incident** zone over your driveway only, not the street beyond it.
- Waving tree: a **No object effect** zone over the tree, with **Exclude from EMA** ticked.
- Neighbour's parked cars: an **Ignore** zone over their drive, with **Object Classes** set to `car`.

## Tips

- Start with one simple zone per camera and add more only when you see a need.
- Draw where people and vehicles stand, not where their heads or roofs are.
- Look at zones again when the seasons change the foliage.
- Zones do not change how the camera looks on **Live**.

**More detail:** [Motion triggers and validation](../adaptive-motion.md#ema-exclusion-zones) · [Detection settings](../detection-settings.md#zone-rules)
