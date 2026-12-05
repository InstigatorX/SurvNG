# Search

**Search** finds incidents by describing what you remember, such as "person in a red jacket". It can also search what people said near cameras that listen for speech.

![Smart Search results for a description](images/search-workspace.png)

Search needs **Smart Search** turned on by an administrator (see Setup below). To filter incidents by camera, object, zone or date instead, use [Incidents](incidents.md).

## Search by description

1. Open **Search**.
2. Type what you saw in **Describe what to find**, for example `white delivery truck` or `dog near the fence`.
3. Pick how far back to look: **Last 7 days**, **Last 30 days**, **Last 90 days**, **Last year** or **All time**.
4. Choose **Search**.

Each result shows the camera, time and how close the match is: **Strong match**, **Possible match** or **Visually similar**. **Open incident** shows the incident, and **Timeline** plays the recording at that moment.

Choose a camera on the left to narrow the results. **Recent searches** repeats an earlier search. **Reset** clears everything.

Searching recent weeks is fast. If you search further back than SurvNG keeps ready, a note says the search will take longer.

## Filter by what a person wears

When your administrator has set them up, **Person attributes** appear on the left, such as hat, short or long sleeves, or shorts.

- Ticks in the same group widen the search: hat or helmet.
- Ticks in different groups narrow it: hat and shorts.
- You can search with ticks alone, without a description.

Matching results show the attributes found. These are a visual guess, not a fact about a person. The same filters appear in [Incidents](incidents.md).

## Search speech

If speech detection is on, **Visual** and **Speech** buttons appear at the top. Choose **Speech** to search transcripts.

1. Type words that were said, such as `package` or `front door`, and choose **Search**. With no words, you see **Recent speech**.
2. Each result shows the camera, time, length and the words heard.
3. **Play recording** opens the moment in Timeline. **Open incident** appears when the speech belongs to an incident.

Only administrators can see transcripts.

## Find similar

You can also start from a picture instead of words:

- On an incident's page, choose **Find similar** on an object.
- In [Timeline](timeline.md#find-similar), pause, choose **Find similar** and drag a box around the subject.

When you start from a person or vehicle on an incident's page, results marked **Appearance** are probably the same person or vehicle, seen at around the same time. Results marked **Visual** only look alike.

## Tips

- Describe what can be seen: colours, clothing, vehicle type. Words like "suspicious" do not work, because Search compares appearance, not intent.
- Search looks at incident pictures, not every moment of recorded video.
- Results are likely matches. Check the incident or recording before you rely on one.
- If results look random, Smart Search may still be indexing older incidents. The count of indexed incidents is shown at the top right.

## Setup

An administrator turns on Smart Search under **Admin → Detection → Smart Search**, ticks **Smart Search enabled**, and chooses a **Provider**. SurvNG then indexes existing incidents in the background. Person attributes are optional. They need a one-time calibration on your own cameras, done from the command line; see [Smart Search](../semantic-search.md#person-attributes). Speech search needs speech detection, under **Admin → Detection → Speech**.

Pictures stay on your server. The one exception: if an administrator sets **Provider** to **Ollama** and points the **Ollama URL** at another computer, pictures are sent to that computer. They are never sent to the AI assistant's provider.

More detail: [Smart Search](../semantic-search.md), [Forensic visual search](../forensic-visual-search.md) and [Speech detection](../speech-detection.md).
