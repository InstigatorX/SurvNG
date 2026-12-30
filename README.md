# SurvNG

SurvNG is a self-hosted video recorder for network cameras. Record continuously
on your Linux server, watch live video from a computer or phone, and find a
visit across several cameras without scrubbing through hours of footage.

[Install SurvNG](README.install) · [Connect your first camera](docs/guide/getting-started.md) · [User guide](docs/guide/index.md) · [Changelog](CHANGELOG.md)

![SurvNG Live with six camera feeds and the Recent Activity list](docs/guide/images/live-command-center.png)

*Screenshots show the SurvNG interface with simulated activity and AI-generated camera images.*

## From live video to a saved clip

- **Watch your cameras.** Arrange the [Live grid](docs/guide/live.md), bring one
  camera into focus, or open an incident from **Recent Activity**. The
  [property map](docs/guide/property.md) shows where each camera points.
- **Choose what matters.** Combine ONVIF alerts with video motion analysis.
  Draw [zones](docs/guide/zones.md) and set [priority rules](docs/guide/incidents.md#incident-priority)
  so a car arriving in the driveway gets more attention than one passing on the street.
- **Find a moment.** Filter [Incidents](docs/guide/incidents.md) by camera,
  date, object or person. With [Smart Search](docs/guide/search.md) enabled,
  try a description such as `person in a blue jacket`.

![An incident showing a car and a person in the driveway, with detection boxes and sightings from multiple cameras](docs/guide/images/incident-page.png)

Open an incident to see what each camera captured. **View in Timeline** takes
you to the recording, where you can step through frames and
[export a clip or timelapse](docs/guide/exports.md). Download or protect exports
you want to keep. An incident can stay in the gallery after
[cleanup](docs/guide/storage.md) removes its video.

## Detection and integrations

- Run [object detection](docs/guide/motion-detection.md) locally with OpenVINO
  on a CPU or Intel GPU. Optionally [name familiar faces](docs/guide/people.md),
  [teach a classifier](docs/guide/classifier.md) to recognize delivery vehicles,
  or [search speech](docs/speech-detection.md).
- Connect [Home Assistant and MQTT](docs/guide/integrations.md), pair cameras
  with [Apple Home](docs/guide/homekit.md), or use the [HTTP API](docs/http-api.md)
  with scoped tokens.
- Set up [administrator and viewer accounts](docs/guide/access.md), HTTPS,
  and [multiple recording disks](docs/storage.md).

Recordings stay on your server. The optional [AI assistant](docs/guide/assistant.md)
can answer questions about cameras and incidents. Generating
[AI titles or reviews](docs/guide/assistant.md#privacy) can send evidence images, names and
other details to your configured provider even when assistant chat is off.

## Install

Choose one installation method for your Linux server.

- [Docker install](README.install.docker.md) (recommended for a dedicated
  recorder)
- [Native systemd install](README.install.systemd.md)

Then follow [Getting started](docs/guide/getting-started.md) to add your
first camera.

## Documentation

| For | Where |
| --- | --- |
| Using SurvNG | [User guide](docs/guide/index.md). In the app, choose **Help** from the account menu or **More** on a phone. |
| Settings, limits, APIs and how things work | [Technical addendum](docs/guide/addendum.md), the pages in [docs/](docs/) |
| Running the server | [Operations](docs/operations.md), [Docker deployment](docs/docker.md), [container image](docker/README.md) |
| Developing SurvNG | [VIDEO_PIPELINE.md](VIDEO_PIPELINE.md) (end-to-end pipeline), [docs/engineering/](docs/engineering/) (designs, reviews, testing) |
| What changed | [CHANGELOG.md](CHANGELOG.md) |

## Getting help

In the app, **Admin → Overview → Download support bundle** saves a
redacted report you can attach to a support request. It never contains video,
images, passwords, tokens or camera stream URLs. See
[Operations](docs/operations.md#support-bundle).

## License

SurvNG is licensed under the [MIT License](LICENSE). Notices for bundled and
notable third-party software are in [NOTICE](NOTICE) and
[THIRD_PARTY.md](THIRD_PARTY.md). Optional detection and search models have
their own licences, listed in
[THIRD_PARTY_MODELS.md](docker/model-installer/THIRD_PARTY_MODELS.md).
