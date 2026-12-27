# Kiwibit for Home Assistant

Brings **Kiwibit** bird feeder cameras into Home Assistant through the Kiwibit cloud (the A4x/Addx platform):
still image and WebRTC live view, bird and event statistics, an event entity for automations, and a local copy
of every recording on the Home Assistant host. Two dashboard cards come with it.

## Requirements

- A **Kiwibit account for Home Assistant**, separate from the one you use in the app, with the feeder shared to
  it. Each login signs other sessions of the same account out; see *Limitations*.
- `ffmpeg` on the Home Assistant host, for the local archive and for playing recordings. Home Assistant OS and
  the container image include it.
- For live view: a browser that plays **H.265 over WebRTC**.
- Only for recording live views: `go2rtc` on the Home Assistant host. Home Assistant OS and the container image
  include it as well; see *go2rtc*.

## Install

Copy `custom_components/kiwibit/` into your HA configuration directory, so that you have
`/config/custom_components/kiwibit/manifest.json`, then restart Home Assistant. Use the Samba, SSH or Studio
Code Server app.

Or take the archive attached to each [GitHub release](https://github.com/longsleep/ha-kiwibit/releases), or
build it yourself, and unpack it there. Its files are owned by 0:0 and carry their path from
`custom_components/` down:

```sh
make        # dist/kiwibit-<version>-<commits since tag>.tar.gz, or -g<short ref> without a tag
tar -xzf kiwibit-0.10.3-0.tar.gz -C /config    # on the HA host
```

Or with HACS: add this repository as a custom repository, category *Integration*, install, restart.

To update, replace the folder and restart; the account and the recordings stay.

## Add the account

*Settings → Devices & services → Add integration → Kiwibit*, then:

| Field | Value |
|---|---|
| Email, Password | of the account for Home Assistant |
| Cloud region | `eu` or `us`, where the account lives |
| Country code | the country the account was registered in, e.g. `DE` |
| Language | for bird names and texts from the cloud, e.g. `de` |

Setup fails with *No cameras in this account* until the feeder is shared to it. When the password changes,
Home Assistant asks for the new one.

## What you get

One device per camera, polled every 20 s. Reading the device list, cover images and the event library does not
wake the camera. After failed polls the interval backs off to 10 min.

| Entity | Notes |
|---|---|
| Camera | cloud still image; native WebRTC live view |
| Activity (event) | fires on every new cloud event: bird, ring, person, vehicle, pet, package, motion, live |
| Battery | % |
| Battery trend | %/h over the last 3 h; first value after about 30 min |
| Charging | |
| Last event, Last bird | the bird name often arrives about a minute after the event |
| Bird visits today, Species today, Events today | *Species today* has the counts per species in its `species` attribute |
| Recent event | on for 2 min after an event |
| Ambient light | lx, only on models that report it |
| Online, Awake, Wi-Fi signal, Firmware, SD card free/used, Wi-Fi channel | diagnostic |
| IP address, Wi-Fi network | diagnostic, **disabled by default** |

Everything else the cloud reports about a camera becomes a diagnostic entity as well, made from the data since
the fields differ by model. Empty fields and the many "is supported" flags are created disabled; switch them on
from the device page.

## Recordings

About a minute after an event ends, the recording is copied from the cloud to `/config/kiwibit/<entry id>/`
as MP4 (remuxed, not re-encoded) with its thumbnail. The copy stays when the cloud deletes the event. Browse
them under *Media → Kiwibit* or in the events card.

*Settings → Devices & services → Kiwibit → Configure* sets:

- **What to record**: event types, plus *Camera started* for live views (off by default). It records only live
  views opened with Home Assistant's own camera player, not those of the live card below, and with Kiwibit cameras
  that player may then stay black: the video goes through go2rtc, which cannot tell the camera to start sending.
- **Keep recordings for**: 7 days by default, or *Forever*.
- **Storage limit**: 10 GB by default; above it the oldest recordings go first. 0 = no limit.

Locked recordings (padlock in the events card) are never deleted automatically and count towards the limit.

### go2rtc

[go2rtc](https://github.com/AlexxIT/go2rtc) is an open source streaming server, a single program file. This
integration neither contains, downloads nor builds it. It runs the `go2rtc` it finds on the host:

- **Home Assistant OS and the container image** include it: the Home Assistant project copies the program from
  go2rtc's own container image into its image, at a version it pins (1.9.14 in Home Assistant 2026.10.4). It is
  updated together with Home Assistant.
- **Home Assistant in a Python environment of your own** does not. To record live views there, put the program
  from the [go2rtc releases](https://github.com/AlexxIT/go2rtc/releases) on the `PATH` of Home Assistant.

It is used only while *Camera started* is among the things to record. The integration then starts a go2rtc of its
own at the first live view, apart from the one Home Assistant runs, and ends it when the integration is unloaded or
Home Assistant stops. Its control interface is reachable only from the host itself and needs a password made up at each
start of Home Assistant; port 18575 is open to the network for the video. Without go2rtc, live view works but is
not recorded.

## Dashboard cards

Both cards are registered when the integration loads and show up in *Add card*. If the dashboard reports
*Configuration error* or *Custom element doesn't exist* after installing, reload the page **twice**: the first time
the browser may still show its stored copy of the page, without the cards. In the mobile app, close and reopen it
twice. Home Assistant's safe mode loads no custom cards.

Replace `camera.garden_feeder` with your camera's entity ID.

[docs/dashboard.yaml](docs/dashboard.yaml) is a complete dashboard to paste, with both cards, statistics and the
species of the day.

**Live view.** Still image; a tap starts the live view. Unlike the stock camera player it sends the `startLive`
command on the WebRTC data channel, which the camera waits for before it sends pictures.

```yaml
type: custom:kiwibit-live-card
camera: camera.garden_feeder
```

The live view starts only with the button; until then the card shows the newest picture from the cloud. With
`auto: true` the card opens the live view by itself for a few seconds every 5 minutes while the dashboard is
visible, for a fresh still image. That wakes the camera and costs battery; `refresh_minutes: 30` makes it rarer.

**Events.** Recordings with their photo, as a list grouped by day or as a grid; filters by period and type, a tap
plays the video. *Share* makes a 720p H.264 copy on the HA host that messengers and older phones accept. The card
plays that copy by itself on devices that cannot play the original, which is H.265 in up to 4K; preparing it takes
a moment. This needs the recording in the local archive.

```yaml
type: custom:kiwibit-events-card
camera: camera.garden_feeder
event_entity: event.garden_feeder_activity
layout: grid      # or list
columns: 2
```

With `event_entity`, recorded live views show up at once rather than at the next refresh, up to 5 minutes later.

**Species today**, with a stock Markdown card:

```yaml
type: markdown
title: Species today
content: |-
  {% for name, n in (state_attr('sensor.garden_feeder_species_today', 'species') or {}).items() %}
  - **{{ name }}**: {{ n }}{% endfor %}
```

The cards speak English and German, following the user's Home Assistant language.

## Limitations

- **One session per account.** Logging in signs the same account out elsewhere, hence the separate account.
  Do not run two Home Assistant instances on one account; they sign each other out.
- **Cloud only.** Everything goes through the Kiwibit cloud; the camera is not reached locally.
- **Live view needs H.265 over WebRTC** in the browser or app showing it.
- **Battery.** Live view wakes the camera, and so does the live card with `auto: true`.
- **Small hosts.** The copy for sharing, and for devices that cannot play the original, is re-encoded. That can take
  much longer on a Raspberry Pi than on a desktop. Only one copy is made at a time.

## Security and privacy

- **Password.** Home Assistant stores it unencrypted in `/config/.storage`, as it does for its other integrations.
  Use a separate Kiwibit account with a password of its own and only the feeder shared to it, and encrypt your
  backups. The password goes to `api-eu.kiwibit.com` or `api-us.kiwibit.com` only, over HTTPS.
- **Recordings** are open to every Home Assistant user who may see the camera entity; without special permissions
  that is every user. They are part of backups, as is everything in `/config`.
- **Links to the cloud.** The attributes `image_url`, `video_url` and `last_event_video` hold signed links that open
  without a login until the cloud lets them expire. They are there for automations, and Home Assistant does not
  write them to its history. Do not pass them on.
- **Copies** made for playing and sharing are in `/config/.cache/kiwibit`, outside the backups, for a day at most.
- **Live view** connects the browser with the camera, directly or through a relay server of the cloud. While Home
  Assistant records one, other programs on its host can watch it too.

## Removing

Delete the integration under *Devices & services*, delete `custom_components/kiwibit`, restart. The recordings
in `/config/kiwibit` stay until you delete them.

## Debugging

```yaml
logger:
  logs:
    custom_components.kiwibit: debug
```

*Download diagnostics* on the integration or device page gives the raw cloud payloads, with credentials, tokens,
addresses and media URLs redacted. The fields differ by model: look through the file, and through any log, before
you publish it.

## Acknowledgements

- [maxeo/ha-vicohome](https://github.com/maxeo/ha-vicohome) (MIT): the cloud API client was adapted from it.
- [averagenative/vicolocal](https://github.com/averagenative/vicolocal) (MIT): the live-view signaling was
  ported from it, and its compressed-SDP codec is included unchanged.
- [dydx/vico-cli](https://github.com/dydx/vico-cli) (MIT): cloud endpoints.

## Licence

MIT — see [LICENSE](LICENSE), which carries the copyright of this project and of the projects above.

Not affiliated with or endorsed by Kiwibit or Addx. "Kiwibit" is a trademark of its owner and is used here only
to identify the hardware this software works with.
