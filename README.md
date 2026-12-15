# SurvNG

SurvNG is a video recorder for network cameras that runs on your own
computer. It records your cameras around the clock, notices when a person,
vehicle or animal appears, and helps you find that moment again. You use it
from a browser on a computer or phone; your video stays on your server.

![SurvNG Live view](docs/guide/images/live-command-center.png)

## What it does

- Live view of all cameras, on a desktop or a phone, and a property map.
- Continuous recording, with a timeline you can scrub and clips you can
  export.
- Incidents: when motion and a detected object qualify, SurvNG keeps a
  picture and the recording, so you can review what happened.
- Motion from the camera's own ONVIF alerts, SurvNG's video motion check, or
  both.
- Object detection on your own hardware with OpenVINO, including Intel GPUs;
  zones decide which parts of the picture count.
- Search by description ("person in a red jacket"), face recognition for
  people you name, and a vehicle classifier you can teach.
- Optional AI assistant that answers questions about your cameras and
  incidents.
- Home Assistant and MQTT, an HTTP API with scoped tokens, and Apple HomeKit.
- Sign-in with administrator and viewer accounts, HTTPS, and retention rules
  across one or more recording disks.

## Install

SurvNG runs on Linux, either as a Docker container or natively under systemd.
Start at [README.install](README.install):

- [Docker install](README.install.docker.md) (recommended for a dedicated
  recorder)
- [Native systemd install](README.install.systemd.md)

Then follow [Getting started](docs/guide/getting-started.md) to add your
first camera.

## Documentation

| For | Where |
| --- | --- |
| Using SurvNG | [User guide](docs/guide/index.md). It is also built into the app: select **Help**, or open `/survng/help`. |
| Settings, limits, APIs and how things work | [Technical addendum](docs/guide/addendum.md), the pages in [docs/](docs/) |
| Running the server | [Operations](docs/operations.md), [Docker deployment](docs/docker.md), [container image](docker/README.md) |
| Developing SurvNG | [VIDEO_PIPELINE.md](VIDEO_PIPELINE.md) (end-to-end pipeline), [docs/engineering/](docs/engineering/) (designs, reviews, testing) |
| What changed | [CHANGELOG.md](CHANGELOG.md) |

## Getting help

In the app, **Admin → Diagnostics → Download support bundle** saves a
redacted report you can attach to a support request. It never contains video,
images, passwords, tokens or camera addresses. See
[Operations](docs/operations.md#support-bundle).

## License

SurvNG is licensed under the [MIT License](LICENSE). Notices for bundled and
notable third-party software are in [NOTICE](NOTICE) and
[THIRD_PARTY.md](THIRD_PARTY.md). Optional detection and search models have
their own licences, listed in
[THIRD_PARTY_MODELS.md](docker/model-installer/THIRD_PARTY_MODELS.md).
