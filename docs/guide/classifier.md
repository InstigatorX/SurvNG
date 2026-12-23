# Classifier

**Classifier** teaches SurvNG to name detected objects more exactly: for example, which delivery company a car belongs to. Only administrators see this page.

SurvNG comes with one classifier, **Delivery vehicle**, which names FedEx, UPS, USPS and Amazon vehicles. It works from the start and gets better as you tag examples. Named vehicles show on incidents, for example "FedEx vehicle observed", and you can filter the [Incidents](incidents.md) gallery by **Class**.

The classifier uses Smart Search's pictures, so [Smart Search](search.md) must be on.

For each object, SurvNG prefers a name from the recorded main stream. If those
pictures yield no name, it can use a live picture. If main-stream pictures
give conflicting names, the object stays unnamed. Your tags always take priority.

**Delivery vehicle** identifies carriers. A pickup without a recognizable
carrier can still appear as **Car**. The Incidents gallery marks automatic
names with **auto**. A name belongs to the incident, which can contain
several vehicles even when its cover shows just one.

## What you see

![The Classifier with the Delivery vehicle classifier open](images/classifier.png)

- The list on the left shows every classifier, grouped by the kind of object it names (such as **car**). **New classifier** adds one.
- A row of classes along the top shows, for each class, an example picture, how many visits you have tagged and how many objects it has named. A tick means the class has enough tags to learn from. The search icon on a class finds more examples of it.
- The status line says whether SurvNG is waiting to train, updating past visits, or **Up to date**. **Train now** starts training straight away instead of waiting.

A visit is one incident's worth of the same vehicle. Each class learns once it has tags from at least 2 visits, at least 20 minutes apart.

## Tag examples

1. Open **To review**. It shows vehicles SurvNG thinks are almost, but not quite, one of the classes, most likely first.
2. On each card, select the right class, **Not** (not any of these), or **Ignore** (you cannot tell).
3. To find more examples, open **Search**, describe what you are looking for, such as "a brown UPS truck", and press **Search**. Untick the wrong cards, then tag the rest together with the bar at the top.
4. **Tagged** lists what you have tagged for each class. Remove a wrong tag there.

Select a card's picture to preview the incident.

You can also tag a single vehicle from its incident page: select the sighting, choose **Correct this object**, and pick the class.

## Change a classifier

- **Classes**: add a class (for example DHL), change its text prompts, add a logo, or **Archive** a class you no longer want. Archived classes keep their tags and can be restored.
- **Settings**: the name, which detected objects it applies to, the smallest picture size it will name, and descriptions of things that are none of the classes.
- **Turn off** stops a classifier naming anything but keeps its tags. **Remove** deletes it with all its tags. **Clone** starts a new classifier from a copy.

## Make a new classifier

**New classifier** walks you through four steps: what it names, its classes with a few descriptions of each, how it learns "not any of these", and a final check. While you type a description, a preview shows what Smart Search finds for it. A new class names nothing until it has tags from 2 visits.

## More detail

[Object classifiers](../object-classifiers.md) explains how naming works, its limits, and the settings and API.
