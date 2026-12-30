# AI assistant

The SurvNG Assistant answers questions about your cameras and incidents in plain language. It uses an AI service you choose, such as OpenAI or Google Gemini, with your own API key. Only administrators can use it.

## What it can do

- Tell you whether everything is healthy and which cameras need attention.
- Find and summarize incidents, for example "people at the gate after 8 pm yesterday".
- Look at an incident's picture and explain what it shows.
- Follow an incident across cameras.
- Make a clip or timelapse export when you ask for one.
- Suggest small motion-setting changes for one camera, which you can review and apply.

It cannot run commands on your server, delete anything, or change a setting without your confirmation.

## Set it up

1. Open **Admin → Integrations → AI Provider**.
2. Check **Enabled** and, under **Uses**, select **SurvNG Assistant**.
3. Choose a **Provider** and paste your **API key**. For **OpenAI compatible**, also enter the service's **Base URL**.
4. Enter the **Everyday AI model**, used for quick questions and searches.
5. Optionally enter a **Detailed analysis model** for picture reviews and harder questions.
6. Click **Save changes**.

The same provider also powers Motion Audit reviews and the system review. Turning off **SurvNG Assistant** disables chat. The provider can still receive evidence for incident titles and reviews. To stop using the provider for all AI features, clear **Enabled** and save.

## Use it

1. Click the sparkle button in the corner of any page.
2. Type a question, or click one of the suggestions. The assistant knows which page, camera or incident you are looking at (shown after **Using**).
3. Click a picture or link in an answer to open that incident.

On an incident page, the sparkle button offers questions about the trigger, the incident image, and related activity on other cameras. Select a question to send it. The bin button starts a new conversation.

Example questions:

- "Is everything healthy?"
- "Summarize activity on the driveway since 6 pm."
- "Analyze this incident."
- "Trace this incident across cameras."
- "Create a timelapse of the garden for this morning."

## Apply a suggested change

When the assistant suggests a setting change, it shows the current and proposed values. Nothing changes until you confirm.

1. Turn on **Allow confirmed changes** under **Admin → Integrations → AI Provider** and save. Leave it off if you only want advice.
2. In the answer, review the proposed values and click **Apply proposed changes**.
3. Check the summary and click **Confirm and apply**.

SurvNG works out the exact values itself and refuses a suggestion that is out of date.

## AI incident titles (optional)

**AI incident titles**, on the same settings page, is off by default. When it is on, select the sparkle button beside an incident’s title to generate an AI title from its current evidence. SurvNG sends the configured provider up to eight available evidence images in time order, with camera names, relative times, movement and zone changes. This can include up to two images from possible matches on other cameras, marked separately from the incident’s own evidence. The provider can use visible details to describe the action. If the images have expired, it uses the scene facts alone.

Once saved, the AI title appears when you open the incident or browse the incident list. Until then, SurvNG uses the title built from objects, cameras and zones.

## AI incident review

With an AI provider enabled, open an incident and select **Generate review** below **Observed objects**. The review describes the sequence of events and what other cameras contribute. It also generates a title in the same request. The saved AI title replaces the built-in heading for that incident. Turn on **Automatic AI incident reviews** under **Admin → Integrations → AI Provider** to generate the review when you open an incident. SurvNG saves successful AI titles and reviews in the incident database. Reopening the incident restores them, including after a restart. After the evidence changes, the saved analysis stays visible while a new review is generated.

## Privacy

- The AI service receives summaries of your system and, for picture reviews, incident pictures. Incident titles and reviews also send object classifications and names already associated with the incident. The provider receives the confirmation status of each classification and name. Choose a provider you trust with this data.
- Passwords, keys, camera stream addresses and file locations are never sent.
- Your conversation is kept in this browser and cleared after 24 hours without use.

More detail: [HTTP API](../http-api.md#motion-intelligence-and-assistant).
