# People

**People** lets you put names to the faces your cameras see, so incidents can say who was there. Only administrators can use it, because faces are personal information; other accounts see a notice instead.

![People: groups of faces waiting for a name](images/people-workspace.png)

## Turn it on

Face capture is off until an administrator turns it on:

1. Open **Admin**, then **Detection**, then **Faces**.
2. Tick **Face capture enabled** and save.
3. To include older recordings, use **Process previous incidents** and pick the dates and cameras.

From then on SurvNG looks through recorded person events in the background, keeps each person's best faces, and groups faces that look like the same person.

The label next to the **People** title shows whether face capture is **Capturing**, **Stopped** or **Off**. The line at the right of the tabs says what it is doing, such as how far it has got through previous incidents. **Catching up** means the oldest person event waiting for a face check is at least an hour old. A recent visit may still be waiting for a name.

## Name people

**People** has three tabs:

- **To name**: groups of faces nobody has named yet.
- **People**: everyone you have named.
- **Ignored**: groups you set aside.

To name a group, type the name under its faces and choose **Name**. If SurvNG thinks it recognises someone, the card asks **This is ... ?**; select it to agree. Typing a name that already exists adds the group to that person.

Once a person is named, SurvNG names their new faces automatically when it is confident.

## Fix mistakes

- **Ignore** a group that is not a face, or someone you do not need to name.
- Open **Details** on a group and choose **Not this person** under a face that does not belong. It moves to a group of its own.
- On a named group, **Not** followed by the name takes the name off that group.
- Open a person on the **People** tab to **Rename** them or **Remove name**. Their faces go back to **To name**.
- **Visits** in the details lists when the person was seen, with links to the **Incident** and the **Recording**.

## People on incidents

On an incident page, **People** under **Observed objects** shows named people. Select a name to find other incidents featuring that person or to open **People**. To identify an unnamed face, go to **People → To name**. The **People** filter in [Incidents](incidents.md) narrows the gallery to the people you select.

## Privacy

SurvNG processes faces locally. If you use [AI incident titles or reviews](assistant.md#privacy), the provider can receive evidence images and names associated with the incident. Treat them as sensitive household or workplace information, and check the rules that apply where you live before naming people.

## More detail

[People and face capture](../people-rebuild.md) describes the settings, how faces are grouped and named, and tools for checking face capture on your cameras.
